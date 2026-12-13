#!/usr/bin/env python3
"""
server.py - AgentHive.

Endpoints
---------
Unauthenticated:
  POST /teams                                          {name, owner_name?}
                                                         -> {team, user (token shown once)}
  GET  /healthz                                         liveness probe
  GET  /readyz                                          readiness probe (checks DB)
  GET  /metrics                                         Prometheus exposition format
  GET  /ui                                              the review UI (static page) -
                                                         served here by default; can
                                                         instead be run as its own
                                                         container (see ui/Dockerfile,
                                                         AGENTHIVE_UI_URL in config.py)

  GET  /auth/azure/status                               {enabled} - whether Azure AD
                                                          login is configured (see config.py)
  GET  /auth/azure/login                                302 -> Microsoft's authorize page
                                                          (humans only - see ADR.md
                                                          "Authentication")
  GET  /auth/azure/callback                             Azure AD redirects here with
                                                          ?code&state; 302 -> /ui#... with
                                                          either a minted session or a
                                                          "not linked yet" message

Authenticated with  X-API-Key: <personal user token, OR a session token minted
by a successful Azure AD sign-in - see oidc.py>  (see auth.py):
  POST /teams/{team_id}/users                [admin]    {name, role} -> token shown once
  GET  /teams/{team_id}/users                [admin]
  POST /teams/{team_id}/users/{id}/rotate    [admin or self]
  POST /teams/{team_id}/users/{id}/revoke    [admin]
  POST /teams/{team_id}/users/{id}/link-azure    [admin]  {azure_oid} - links this user to
                                                            an Azure AD object id; no
                                                            auto-provisioning (see ADR.md)
  POST /teams/{team_id}/users/{id}/unlink-azure  [admin]

  POST /teams/{team_id}/agents               [member]
  GET  /teams/{team_id}/agents               [member]
  POST /teams/{team_id}/tasks                [member]
  GET  /teams/{team_id}/tasks                [member]

  POST /teams/{team_id}/memory               [member]   log_session write path
  GET  /teams/{team_id}/memory/pending       [member]
  POST /teams/{team_id}/memory/{id}/approve  [admin]
  POST /teams/{team_id}/memory/{id}/reject   [admin]
  POST /teams/{team_id}/auto-reject-rules    [admin]    the half of the gate safe to automate
  GET  /teams/{team_id}/memory/pending?order=triage [admin] queue ordered by what waits on it
  GET  /teams/{team_id}/memory/pending?order=usefulness [member] best-graded first
  POST /teams/{team_id}/memory/review-batch  [admin]   decide many at once
  POST /teams/{team_id}/memory/{id}/undo     [admin]   put a decision back in the queue
  GET  /teams/{team_id}/gaps                 [member]   what the team keeps failing to find
  GET  /teams/{team_id}/suggestions/links    [admin]    edges the graph is missing
  GET  /teams/{team_id}/suggestions/tiers    [admin]    promote/demote by actual use
  GET  /teams/{team_id}/suggestions/rules    [admin]    auto-approve rules the gate's own history justifies
  POST /teams/{team_id}/tiers/apply          [admin]    apply a tier proposal (the only write here)
  GET  /teams/{team_id}/memory/retrieve      [member]   retrieve_context read path
  POST /teams/{team_id}/memory/fetch         [member]   bodies for ids from an index retrieval

  POST /teams/{team_id}/usage                [member]   measured usage, read from
                                                        the harness's own traces
  GET  /teams/{team_id}/usage                [member]   totals by arm, day, model
  GET  /teams/{team_id}/cost-norms           [member]   median cost per kind of work
  GET  /teams/{team_id}/model-fit            [member]   outcome by model + right-sizing

  POST   /teams/{team_id}/auto-approve-rules      [admin]
  GET    /teams/{team_id}/auto-approve-rules      [admin]
  DELETE /teams/{team_id}/auto-approve-rules/{id} [admin]

  GET  /teams/{team_id}/metrics/summary      [admin]   node counts, retrieval
                                                        count, top reused nodes -
                                                        see metrics.py / db.py

Every user belongs to exactly one team and has a role of 'admin' or
'member'. 'member' can read/write memory and manage agents/tasks; only
'admin' can review pending memory, manage users, configure auto-approve
rules, or read the metrics summary. See ADR.md for why the approval gate
exists and README.md for the full request/response shapes.

Set AGENTHIVE_TLS_CERT_FILE + AGENTHIVE_TLS_KEY_FILE to serve HTTPS
directly (see config.py); otherwise terminate TLS in front of this
process (a reverse proxy, or the Helm chart's Ingress).

Set OTEL_EXPORTER_OTLP_ENDPOINT and/or AGENTHIVE_TRACING_CONSOLE to map
the write -> review -> retrieve journey as OpenTelemetry traces (see
tracing.py and ONBOARDING.md); off by default, zero cost when unset.
"""
import argparse
import hashlib
import json
import logging
import os
import re
import signal
import ssl
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote as urlquote

import metrics
import oidc
import tracing
from auth import RATE_LIMITER, AuthError, require_role
from cache import CACHE
from config import CONFIG
from db import Store
import governance
import insights
from retrieval import filter_by_tags, project_index, retrieve, select_nodes

STORE: Store = None  # set in main() / create_app()
UI_HTML: str = None  # loaded lazily from ui/index.html
UI_HTML_STAMP = None  # (mtime_ns, size) it was read at

log = logging.getLogger("agenthive")


class JsonLogFormatter(logging.Formatter):
    def format(self, record):
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%SZ"),
            "level": record.levelname,
            "msg": record.getMessage(),
        }
        if hasattr(record, "extra_fields"):
            payload.update(record.extra_fields)
        return json.dumps(payload)


def configure_logging():
    handler = logging.StreamHandler(sys.stdout)
    if CONFIG.log_json:
        handler.setFormatter(JsonLogFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.handlers = [handler]
    log.setLevel(getattr(logging, CONFIG.log_level.upper(), logging.INFO))
    log.propagate = False


def log_request(**fields):
    record = log.makeRecord(log.name, logging.INFO, __file__, 0,
                             "request", (), None)
    record.extra_fields = fields
    log.handle(record)


def _ui_base() -> str:
    """Where the review UI is hosted. Defaults to this server's own /ui
    for backward compatibility with an all-in-one deployment; set
    AGENTHIVE_UI_URL once the UI is split into its own container (see
    ui/Dockerfile) so Azure AD redirects land on the right host instead
    of a path this server no longer serves."""
    return CONFIG.ui_url or "/ui"


def _api_public_base() -> str:
    """Best-effort externally-reachable base URL for this API, derived
    from AGENTHIVE_AZURE_REDIRECT_URI (which is, by definition, already
    the correct external URL for this server - it has to exactly match
    the Azure AD App Registration). Only used to tell a cross-origin UI
    which API it just authenticated against; empty if Azure AD isn't
    configured, which is fine since nothing reads it then."""
    suffix = "/auth/azure/callback"
    uri = CONFIG.azure_ad_redirect_uri
    if uri.endswith(suffix):
        return uri[: -len(suffix)]
    return ""


ROUTES = [
    (re.compile(r"^/teams$"), "POST", "create_team", None),
    (re.compile(r"^/healthz$"), "GET", "healthz", None),
    (re.compile(r"^/readyz$"), "GET", "readyz", None),
    (re.compile(r"^/metrics$"), "GET", "metrics", None),
    (re.compile(r"^/ui/?$"), "GET", "ui", None),

    (re.compile(r"^/auth/azure/status$"), "GET", "azure_status", None),
    (re.compile(r"^/auth/azure/login$"), "GET", "azure_login", None),
    (re.compile(r"^/auth/azure/callback$"), "GET", "azure_callback", None),

    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/users$"), "POST", "create_user", "admin"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/users$"), "GET", "list_users", "admin"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/users/(?P<user_id>[\w-]+)/rotate$"), "POST", "rotate_user", "self_or_admin"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/users/(?P<user_id>[\w-]+)/revoke$"), "POST", "revoke_user", "admin"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/users/(?P<user_id>[\w-]+)/link-azure$"), "POST", "link_azure", "admin"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/users/(?P<user_id>[\w-]+)/unlink-azure$"), "POST", "unlink_azure", "admin"),

    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/agents$"), "POST", "create_agent", "member"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/agents$"), "GET", "list_agents", "member"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/tasks$"), "POST", "create_task", "member"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/tasks$"), "GET", "list_tasks", "member"),

    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/memory$"), "POST", "create_memory", "member"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/memory/pending$"), "GET", "list_pending", "member"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/memory/rejected$"), "GET", "list_rejected", "admin"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/memory/(?P<node_id>[\w-]+)/approve$"), "POST", "approve", "admin"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/memory/(?P<node_id>[\w-]+)/reject$"), "POST", "reject", "admin"),
    # Clearing a queue one round trip at a time is most of why queues
    # do not get cleared. Undo is what makes the batch safe to offer.
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/memory/review-batch$"), "POST", "review_batch", "admin"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/memory/(?P<node_id>[\w-]+)/undo$"), "POST", "undo_review", "admin"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/memory/retrieve$"), "GET", "retrieve_endpoint", "member"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/memory/fetch$"), "POST", "fetch_endpoint", "member"),

    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/auto-reject-rules$"), "POST", "create_reject_rule", "admin"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/auto-reject-rules$"), "GET", "list_reject_rules", "admin"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/auto-reject-rules/(?P<rule_id>[\w-]+)$"), "DELETE", "delete_reject_rule", "admin"),

    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/auto-approve-rules$"), "POST", "create_rule", "admin"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/auto-approve-rules$"), "GET", "list_rules", "admin"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/auto-approve-rules/(?P<rule_id>[\w-]+)$"), "DELETE", "delete_rule", "admin"),

    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/metrics/summary$"), "GET", "team_metrics_summary", "admin"),

    # The memory-processing layer (insights.py). Everything here is a
    # PROPOSAL - read-only, nothing applied. /tiers/apply is the single
    # exception and is admin-triggered, never automatic.
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/memory/(?P<node_id>[\w-]+)/feedback$"), "POST", "feedback", "member"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/disputed$"), "GET", "disputed", "admin"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/facts$"), "GET", "facts", "member"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/tool-usage$"), "POST", "tool_usage", "member"),
    # Measured usage, read from the harness's own traces by the plugin.
    # The only numbers in this system AgentHive did not produce about
    # itself, which is exactly what makes them worth having.
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/usage$"), "POST", "record_usage", "member"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/usage$"), "GET", "usage_summary", "member"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/cost-norms$"), "GET", "cost_norms", "member"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/model-fit$"), "GET", "model_fit", "member"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/tool-pruning$"), "GET", "tool_pruning", "member"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/evidence$"), "GET", "evidence", "member"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/sessions/unverified$"), "GET", "unverified", "member"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/sessions/(?P<session_id>[\w.-]+)/verify$"), "POST", "verify_session", "member"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/gaps$"), "GET", "gaps", "member"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/aliases$"), "POST", "create_alias", "admin"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/aliases$"), "GET", "list_aliases", "admin"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/aliases/(?P<anchor_key>[^/]+)$"), "DELETE", "delete_alias", "admin"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/suggestions/aliases$"), "GET", "suggest_aliases", "admin"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/suggestions/links$"), "GET", "suggest_links", "admin"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/suggestions/tiers$"), "GET", "suggest_tiers", "admin"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/suggestions/rules$"), "GET", "suggest_rules", "admin"),
    (re.compile(r"^/teams/(?P<team_id>[\w-]+)/tiers/apply$"), "POST", "apply_tiers", "admin"),
]


def _positive_int(raw, default: int) -> int:
    """First value of a query parameter as a positive int, or the default.

    Query parsing hands back lists; a caller sending `?turns=abc` gets
    the default rather than an error, because a bad hint on a metrics
    label is not worth failing a session-start call over.
    """
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # replaced by structured request logging in _dispatch

    # ---- plumbing ----

    def _cors_headers(self):
        """Access-Control-Allow-* headers, sent on every response (not just
        preflight) so a UI hosted on a different origin than this API (see
        config.py's ui_url/cors_origin) can read the response. Harmless for
        the default all-in-one deployment - a same-origin browser request
        ignores these headers entirely."""
        if not CONFIG.cors_origin:
            return
        self.send_header("Access-Control-Allow-Origin", CONFIG.cors_origin)
        self.send_header("Vary", "Origin")

    def _send(self, status: int, payload: dict, extra_headers: dict = None):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Request-Id", getattr(self, "_request_id", ""))
        self._cors_headers()
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, html: str, cache: bool = True):
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if not cache:
            # The review UI is one small file that changes every release
            # and talks to an API that changes with it. A browser holding
            # yesterday's copy presents as broken controls and counts that
            # never update, not as a stale page - the worst way for a
            # cache to fail, because it sends you debugging the wrong
            # thing.
            self.send_header("Cache-Control", "no-store, must-revalidate")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_raw(self, status: int, body: bytes, content_type: str):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_redirect(self, location: str):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self._cors_headers()
        self.end_headers()

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if not length:
            return {}
        raw = self.rfile.read(length) or b"{}"
        return json.loads(raw)

    def _rate_limit_key(self) -> str:
        api_key = self.headers.get("X-API-Key", "")
        if api_key:
            return "key:" + api_key
        return "ip:" + self.client_address[0]

    def _authenticate(self):
        """Returns the active user dict for X-API-Key, or raises AuthError.
        Accepts either a personal token (agents and humans, never expires
        unless AGENTHIVE_TOKEN_TTL_SECONDS is set) or a session token
        minted by a successful Azure AD sign-in (humans only, always
        short-lived - see oidc.py / db.py's session_by_token). Both live
        in the same header; trying the personal-token table first costs
        nothing extra since the common case (agents) always hits it."""
        api_key = self.headers.get("X-API-Key", "")
        if not api_key:
            metrics.record_auth_failure("missing_header")
            raise AuthError(401, "missing X-API-Key header")
        user = STORE.user_by_token(api_key) or STORE.session_by_token(api_key)
        if not user:
            # The response stays one opaque message on purpose (see
            # db.user_by_token). The reason goes to the metrics port
            # instead, where distinguishing a TTL rollout from someone
            # using a revoked token is the whole point.
            metrics.record_auth_failure(STORE.classify_token_failure(api_key))
            raise AuthError(401, "invalid, expired, or revoked API key")
        return user

    def _dispatch(self, method: str):
        start = time.monotonic()
        self._request_id = uuid.uuid4().hex[:12]
        parsed = urlparse(self.path)
        status = 500
        team_id_for_log = None
        route_name = "unmatched"
        exempt_paths = ("/healthz", "/readyz", "/metrics")
        incoming_headers = dict(self.headers.items())

        with tracing.start_server_span(f"{method} {parsed.path}", incoming_headers) as span:
            span.set_attribute("http.method", method)
            span.set_attribute("agenthive.request_id", self._request_id)
            try:
                if CONFIG.rate_limit_enabled and parsed.path not in exempt_paths:
                    with tracing.TRACER.start_as_current_span("ratelimit.check") as rl_span:
                        rl_span.set_attribute("agenthive.rate_limiter_kind", RATE_LIMITER.kind)
                        allowed, retry_after = RATE_LIMITER.allow(self._rate_limit_key())
                        rl_span.set_attribute("agenthive.rate_limit_allowed", allowed)
                    if not allowed:
                        status = 429
                        self._send(429, {"error": "rate limit exceeded"},
                                   {"Retry-After": str(retry_after)})
                        return

                for pattern, route_method, name, auth_level in ROUTES:
                    if route_method != method:
                        continue
                    m = pattern.match(parsed.path)
                    if not m:
                        continue
                    route_name = name
                    span.update_name(f"{method} {route_name}")
                    span.set_attribute("http.route", route_name)
                    params = m.groupdict()
                    query = parse_qs(parsed.query)
                    team_id_for_log = params.get("team_id")
                    if team_id_for_log:
                        span.set_attribute("agenthive.team_id", team_id_for_log)

                    user = None
                    if auth_level is not None:
                        try:
                            with tracing.TRACER.start_as_current_span("auth.authenticate"):
                                user = self._authenticate()
                        except AuthError as e:
                            status = e.status
                            self._send(e.status, {"error": e.message})
                            return
                        span.set_attribute("agenthive.user_id", user["id"])
                        if user["team_id"] != params.get("team_id"):
                            status = 403
                            self._send(403, {"error": "this API key does not belong to this team"})
                            return
                        try:
                            if auth_level == "admin":
                                require_role(user, "admin")
                            elif auth_level == "self_or_admin":
                                if user["role"] != "admin" and user["id"] != params.get("user_id"):
                                    raise AuthError(403, "can only rotate your own token (or be admin)")
                        except AuthError as e:
                            status = e.status
                            self._send(e.status, {"error": e.message})
                            return

                    handler = getattr(self, f"h_{name}")
                    try:
                        if user is not None:
                            status = handler(params, query, user) or 200
                        else:
                            status = handler(params, query) or 200
                    except ValueError as e:
                        status = 400
                        self._send(400, {"error": str(e)})
                    except Exception as e:  # pragma: no cover - safety net
                        status = 500
                        span.record_exception(e)
                        log.exception("unhandled error")
                        self._send(500, {"error": "internal error"})
                    return

                status = 404
                self._send(404, {"error": "no matching route"})
            finally:
                span.set_attribute("http.status_code", status)
                duration_s = time.monotonic() - start
                log_request(
                    request_id=getattr(self, "_request_id", ""),
                    method=method,
                    path=parsed.path,
                    status=status,
                    duration_ms=round(duration_s * 1000, 2),
                    team_id=team_id_for_log,
                    remote_addr=self.client_address[0],
                )
                if CONFIG.metrics_enabled and parsed.path != "/metrics":
                    metrics.HTTP_REQUESTS.labels(method=method, route=route_name, status=str(status)).inc()
                    metrics.HTTP_DURATION.labels(method=method, route=route_name).observe(duration_s)

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_OPTIONS(self):
        """CORS preflight. Every route here only ever needs GET/POST/DELETE
        plus the two headers a cross-origin UI would send (Content-Type for
        JSON bodies, X-API-Key for auth), so this can be one fixed response
        rather than checking Access-Control-Request-Method per route."""
        self.send_response(204)
        self._cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-API-Key")
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ---- unauthenticated routes ----

    def h_create_team(self, params, query):
        body = self._body()
        name = body.get("name")
        if not name:
            raise ValueError("name is required")
        team, user = STORE.create_team(name, body.get("owner_name", "owner"))
        self._send(201, {"team": team, "user": user})
        return 201

    def h_healthz(self, params, query):
        self._send(200, {"status": "ok"})
        return 200

    def h_readyz(self, params, query):
        if STORE.healthcheck():
            self._send(200, {"status": "ready"})
            return 200
        self._send(503, {"status": "not ready", "error": "database healthcheck failed"})
        return 503

    def h_metrics(self, params, query):
        self._send_raw(200, metrics.render(), metrics.CONTENT_TYPE)
        return 200

    def h_ui(self, params, query):
        """Serve the review UI, re-reading it when it changes on disk.

        It used to be read once into a process global and kept for the
        life of the process, so editing ui/index.html did nothing until
        the service was restarted. The page in the browser could then
        be arbitrarily older than the API answering it, which is an
        unpleasant class of bug: the code says one thing and the
        running system does another, and you go reading the wrong code.

        Keyed on (mtime, size), so the usual case is one stat() and no
        read.
        """
        global UI_HTML, UI_HTML_STAMP
        ui_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "ui", "index.html")
        try:
            info = os.stat(ui_path)
            stamp = (info.st_mtime_ns, info.st_size)
        except OSError:
            stamp = None
        if UI_HTML is None or stamp != UI_HTML_STAMP:
            with open(ui_path, "r", encoding="utf-8") as f:
                UI_HTML = f.read()
            UI_HTML_STAMP = stamp
        self._send_html(200, UI_HTML, cache=False)
        return 200

    # ---- Azure AD (humans only - see ADR.md "Authentication", oidc.py) ----

    def h_azure_status(self, params, query):
        self._send(200, {"enabled": CONFIG.oidc_enabled})
        return 200

    def h_azure_login(self, params, query):
        if not CONFIG.oidc_enabled:
            self._send(404, {"error": "Azure AD login is not configured"})
            return 404
        with tracing.TRACER.start_as_current_span("oidc.login"):
            state = oidc.new_state()
            verifier, challenge = oidc.new_pkce_pair()
            STORE.create_oidc_state(state, verifier)
            url = oidc.build_authorize_url(state, challenge)
        self._send_redirect(url)
        return 302

    def h_azure_callback(self, params, query):
        if not CONFIG.oidc_enabled:
            self._send(404, {"error": "Azure AD login is not configured"})
            return 404

        # All redirects below target the review UI, which may be this
        # server's own /ui (default) or a separately-hosted UI container
        # (AGENTHIVE_UI_URL - see _ui_base()). The final success redirect
        # additionally tells a cross-origin UI which API host it just
        # authenticated against (_api_public_base()), since it can no
        # longer assume that's window.location.origin.
        ui_base = _ui_base()

        error = (query.get("error_description") or query.get("error") or [None])[0]
        if error:
            self._send_redirect(ui_base + "#azure_error=" + urlquote(error))
            return 302

        state = (query.get("state") or [None])[0]
        code = (query.get("code") or [None])[0]
        if not state or not code:
            self._send_redirect(ui_base + "#azure_error=" + urlquote("missing code/state"))
            return 302

        with tracing.TRACER.start_as_current_span("oidc.callback") as span:
            verifier = STORE.consume_oidc_state(state)
            if not verifier:
                self._send_redirect(
                    ui_base + "#azure_error=" + urlquote("sign-in expired, please try again")
                )
                return 302

            try:
                claims = oidc.exchange_code_for_claims(code, verifier)
            except oidc.OidcError as e:
                span.record_exception(e)
                self._send_redirect(ui_base + "#azure_error=" + urlquote(str(e)))
                return 302

            azure_oid = claims["oid"]
            name = claims.get("name") or claims.get("preferred_username") or "Microsoft account"
            email = claims.get("email") or claims.get("preferred_username") or ""
            span.set_attribute("agenthive.azure_oid", azure_oid)

            user = STORE.user_by_azure_oid(azure_oid)
            if not user:
                span.set_attribute("agenthive.azure_link_needed", True)
                self._send_redirect(
                    ui_base + "#azure_link_needed=1"
                    "&oid=" + urlquote(azure_oid) +
                    "&email=" + urlquote(email) +
                    "&name=" + urlquote(name)
                )
                return 302

            token, expires_at = STORE.create_session(user["id"])
            span.set_attribute("agenthive.user_id", user["id"])

        self._send_redirect(
            ui_base + "#session=" + urlquote(token) +
            "&team=" + urlquote(user["team_id"]) +
            "&name=" + urlquote(user["name"]) +
            "&api=" + urlquote(_api_public_base())
        )
        return 302

    # ---- users ----

    def h_create_user(self, params, query, user):
        body = self._body()
        if not body.get("name"):
            raise ValueError("name is required")
        role = body.get("role", "member")
        new_user = STORE.create_user(params["team_id"], body["name"], role, created_by=user["id"])
        self._send(201, new_user)
        return 201

    def h_list_users(self, params, query, user):
        self._send(200, {"users": STORE.list_users(params["team_id"])})
        return 200

    def h_rotate_user(self, params, query, user):
        target = STORE.get_user(params["user_id"])
        if not target or target["team_id"] != params["team_id"]:
            raise ValueError("user not found for this team")
        token, expires_at = STORE.rotate_user_token(params["user_id"])
        self._send(200, {"id": params["user_id"], "token": token, "token_expires_at": expires_at})
        return 200

    def h_revoke_user(self, params, query, user):
        target = STORE.get_user(params["user_id"])
        if not target or target["team_id"] != params["team_id"]:
            raise ValueError("user not found for this team")
        STORE.revoke_user(params["user_id"])
        self._send(200, {"id": params["user_id"], "revoked": True})
        return 200

    def h_link_azure(self, params, query, user):
        body = self._body()
        azure_oid = body.get("azure_oid")
        if not azure_oid:
            raise ValueError("azure_oid is required")
        STORE.link_azure_user(params["team_id"], params["user_id"], azure_oid)
        self._send(200, {"id": params["user_id"], "azure_oid": azure_oid})
        return 200

    def h_unlink_azure(self, params, query, user):
        STORE.unlink_azure_user(params["team_id"], params["user_id"])
        self._send(200, {"id": params["user_id"], "azure_oid": None})
        return 200

    # ---- agents / tasks ----

    def h_create_agent(self, params, query, user):
        body = self._body()
        if not body.get("name"):
            raise ValueError("name is required")
        agent = STORE.create_agent(
            params["team_id"], body["name"],
            body.get("description", ""), body.get("system_prompt", ""),
        )
        self._send(201, agent)
        return 201

    def h_list_agents(self, params, query, user):
        self._send(200, {"agents": STORE.list_agents(params["team_id"])})
        return 200

    def h_create_task(self, params, query, user):
        body = self._body()
        if not body.get("name"):
            raise ValueError("name is required")
        task = STORE.create_task(params["team_id"], body["name"], body.get("description", ""))
        self._send(201, task)
        return 201

    def h_list_tasks(self, params, query, user):
        self._send(200, {"tasks": STORE.list_tasks(params["team_id"])})
        return 200

    # ---- memory ----

    def h_create_memory(self, params, query, user):
        body = self._body()
        if not body.get("title") or not body.get("body"):
            raise ValueError("title and body are required")

        # Before storage, not before review. The approval gate still sees
        # everything that survives this; what it will never see is a secret
        # the author already marked as not-for-sharing. Title is stripped
        # too - it is the one field the review queue renders in full.
        session_id = body.get("session_id") or ""
        if governance.is_fact(body.get("tags")) and governance.fact_too_long(body["body"]):
            raise ValueError(
                f"an env-fact is injected into every session unconditionally, so "
                f"it is capped at {governance.MAX_FACT_CHARS} characters. This is "
                f"{len(body['body'].strip())}. Log it as an ordinary note instead - "
                "it will still be reachable by anchor.")
        # Strip FIRST, then judge what is left.
        #
        # Everything below reads the note, and the author has already
        # said which parts of it are not for sharing. Judging the raw
        # text meant a definition sealed inside a <private> block - text
        # that would be redacted and never stored - could refuse the
        # whole write. The author is then refused over content nobody
        # was ever going to see.
        clean_title, t_stripped = governance.strip_private(body["title"])
        clean_body, b_stripped = governance.strip_private(body["body"])
        stripped = t_stripped + b_stripped
        metrics.record_private_stripped(stripped, team=params["team_id"])

        # Retrieval matches titles and nothing else, so a title nobody
        # would type is a note nobody will ever be served. Refusing it
        # here - while the author is still present and knows what the
        # note was about - costs one retry. Letting it through costs a
        # reviewer's attention now and produces a node that is dead
        # weight forever, which is most of why a full graph can still
        # feel useless.
        quality = governance.title_quality(clean_title)
        if not quality["findable"] and CONFIG.reject_unfindable_titles:
            raise ValueError(
                "this title cannot be found by retrieval. "
                + " ".join(quality["reasons"])
                + (f" Something like '{quality['suggestion']}' would work."
                   if quality["suggestion"] else "")
                + " (Set AGENTHIVE_REJECT_UNFINDABLE_TITLES=false to warn "
                  "instead of refusing.)")
        metrics.record_title_quality(quality, team=params["team_id"])

        # Some facts have an owner, and it is not this service. A copy of
        # a metric or SLO definition becomes a second definition that
        # nothing updates, and an agent served it cannot tell it is a
        # copy. Refused with a pointer to the real thing - and only for
        # domains this team has actually declared an authority for.
        owned = governance.owned_elsewhere(
            clean_title, clean_body, CONFIG.authorities)
        if owned:
            metrics.record_owned_elsewhere(owned["domain"],
                                            team=params["team_id"])
            raise ValueError(owned["reason"])

        # Graded, never gated. Retrieval either matches a title or it
        # does not, so a bad title is refused above; what an agent can
        # do with a body is a judgement, and refusing a write over a
        # missing backtick would lose real knowledge. It is recorded,
        # shown to the reviewer and orderable instead.
        graded = governance.usefulness(clean_title, clean_body,
                                        body.get("tags"))
        metrics.record_usefulness(graded, team=params["team_id"])

        with tracing.TRACER.start_as_current_span("memory.write") as span:
            span.set_attribute("agenthive.private_blocks_stripped", stripped)
            node = STORE.create_memory(
                team_id=params["team_id"],
                title=clean_title,
                body=clean_body,
                agent_id=body.get("agent_id"),
                task_id=body.get("task_id"),
                tier=body.get("tier", "L1"),
                tags=body.get("tags", []),
                links=body.get("links", []),
            )
            span.set_attribute("agenthive.memory_node_id", node["id"])
            span.set_attribute("agenthive.status", node["status"])
            span.set_attribute("agenthive.auto_approved", bool(node.get("auto_approved")))
            if getattr(STORE, "last_auto_approve_blocked", False):
                span.set_attribute("agenthive.auto_approve_blocked", True)
                metrics.record_auto_approve_blocked(team=params["team_id"])
            auto_rejected = getattr(STORE, "last_auto_reject_reason", None)
            if auto_rejected:
                span.set_attribute("agenthive.auto_rejected", True)
                metrics.record_auto_reject(auto_rejected, team=params["team_id"])
        metrics.record_write(auto_approved=bool(node.get("auto_approved")),
                             tags=node.get("tags"), team=params["team_id"])
        if session_id:
            outcome = body.get("outcome")
            turns = body.get("turns")
            STORE.record_session_outcome(
                params["team_id"], session_id, user["id"],
                outcome=outcome, turns=int(turns) if turns else None,
                commit_sha=body.get("commit_sha"),
            )
            metrics.record_session_report(outcome, turns, team=params["team_id"])
        if node["status"] == "approved" and CACHE is not None:
            with tracing.TRACER.start_as_current_span("cache.invalidate_team"):
                CACHE.invalidate_team(params["team_id"])  # a new approved node changes the graph
        self._send(201, node)
        return 201

    def h_list_rejected(self, params, query, user):
        """What automation turned away, and why.

        Auto-rejection is only defensible because nothing is destroyed -
        the row keeps its reject_reason and an admin can approve it after
        the fact. That is just a claim unless somewhere can show them,
        which is here."""
        self._send(200, {"rejected": STORE.list_rejected(params["team_id"])})
        return 200

    def h_list_pending(self, params, query, user):
        """`?order=triage` sorts by what is WAITING on each node rather
        than by age, and annotates each with the gap it would close.

        Opt-in, so the review UI, client.py and any admin script keep
        exactly the ordering they had. This automates the ORDER, which
        makes a reviewer faster; it does not touch the verdict, which is
        the part worth refusing to automate."""
        team_id = params["team_id"]
        order = ((query.get("order") or [""])[0] or "").lower()
        pending = STORE.list_pending(
            team_id, order="usefulness" if order == "usefulness" else "created")

        # The live grade, not the stored one: corroboration moves after
        # the write, and a contradicted note is the one a reviewer most
        # needs flagged.
        for node in pending:
            node["usefulness"] = STORE.live_usefulness(node)

        if order not in ("triage", "usefulness"):
            self._send(200, {"pending": pending})
            return 200
        if order == "usefulness":
            self._send(200, {"pending": pending, "order": "usefulness"})
            return 200

        with tracing.TRACER.start_as_current_span("insights.triage") as span:
            misses = STORE.list_retrieval_misses(team_id, min_count=1, limit=200)
            triaged = insights.triage_pending(pending, misses)
            urgent = sum(1 for n in triaged if n["closes_gap"])
            span.set_attribute("agenthive.pending_count", len(triaged))
            span.set_attribute("agenthive.closes_gap_count", urgent)
        metrics.record_proposals("triage", urgent, team=params["team_id"])
        self._send(200, {"pending": triaged, "closes_gap": urgent, "order": "triage"})
        return 200

    def h_review_batch(self, params, query, user):
        """Approve or reject many nodes at once.

        One statement, scoped to the team in its WHERE clause, so an id
        belonging to somebody else's team matches nothing rather than
        being checked and then trusted. Already-decided ids are skipped
        rather than re-decided, which makes a double-submit harmless.

        `decided` is what actually changed, not what was asked for - a
        caller that sends fifty and gets forty back knows ten were
        already gone.
        """
        body = self._body()
        ids = body.get("node_ids") or []
        if not isinstance(ids, list):
            raise ValueError("node_ids must be a list")
        if not ids:
            raise ValueError("node_ids is required")
        if len(ids) > 200:
            raise ValueError("at most 200 nodes per batch")
        if "approve" not in body:
            raise ValueError("approve must be true or false")
        approve = bool(body["approve"])
        reason = str(body.get("reason") or "")[:500]

        with tracing.TRACER.start_as_current_span("memory.review_batch") as span:
            span.set_attribute("agenthive.requested", len(ids))
            result = STORE.review_many(params["team_id"], ids, approve,
                                        user["id"], reason)
            span.set_attribute("agenthive.decided", result["decided"])
        for _ in range(result["decided"]):
            metrics.record_review(approved=approve, team=params["team_id"])
        CACHE.invalidate_team(params["team_id"])
        self._send(200, result)
        return 200

    def h_undo_review(self, params, query, user):
        """Put a decided node back in the queue.

        The safety net under the batch above. Without a way back, a
        reviewer who approves forty things and spots one mistake has no
        option but a database console, and the rational response to
        that is to stop using the batch.
        """
        node = STORE.unreview(params["team_id"], params["node_id"])
        if node is None:
            raise ValueError("memory node not found for this team")
        CACHE.invalidate_team(params["team_id"])
        self._send(200, {"node": node, "status": node["status"]})
        return 200

    def h_approve(self, params, query, user):
        body = self._body()
        node = STORE.get_memory(params["node_id"])
        if not node or node["team_id"] != params["team_id"]:
            raise ValueError("memory node not found for this team")
        with tracing.TRACER.start_as_current_span("memory.review") as span:
            span.set_attribute("agenthive.memory_node_id", params["node_id"])
            span.set_attribute("agenthive.decision", "approved")
            updated = STORE.review(params["node_id"], True, body.get("reviewed_by") or user["name"])
        metrics.record_review(approved=True,
                              latency_seconds=updated.get("review_latency_seconds"),
                              team=params["team_id"])
        if CACHE is not None:
            with tracing.TRACER.start_as_current_span("cache.invalidate_team"):
                CACHE.invalidate_team(params["team_id"])  # newly-approved node joins the graph
        self._send(200, updated)
        return 200

    def h_reject(self, params, query, user):
        body = self._body()
        node = STORE.get_memory(params["node_id"])
        if not node or node["team_id"] != params["team_id"]:
            raise ValueError("memory node not found for this team")
        with tracing.TRACER.start_as_current_span("memory.review") as span:
            span.set_attribute("agenthive.memory_node_id", params["node_id"])
            span.set_attribute("agenthive.decision", "rejected")
            updated = STORE.review(
                params["node_id"], False, body.get("reviewed_by") or user["name"], body.get("reason", "")
            )
        metrics.record_review(approved=False,
                              latency_seconds=updated.get("review_latency_seconds"),
                              team=params["team_id"])
        # Rejecting an ALREADY-APPROVED node changes the graph exactly as
        # much as approving one does, and for a more urgent reason:
        # somebody has decided this must stop being served. Without this,
        # it kept being served from cache for up to cache_ttl_seconds
        # (300 by default) - the gate deciding something is wrong, and
        # every agent on the team carrying on reading it anyway.
        #
        # Approving already invalidated. This is the other half.
        #
        # Unconditional, deliberately. Gating on the status READ BEFORE
        # the update was a race: a node seen as pending here, approved
        # and cached by a concurrent request, then rejected by this one,
        # would skip invalidation and stay served until the entry
        # expired. Invalidating after a rejection that changed nothing
        # costs one cheap cache clear on a rare admin action; getting it
        # wrong leaves a rejected note in everybody's context.
        if CACHE is not None:
            with tracing.TRACER.start_as_current_span("cache.invalidate_team"):
                CACHE.invalidate_team(params["team_id"])
        self._send(200, updated)
        return 200

    def h_retrieve_endpoint(self, params, query, user):
        anchor = (query.get("anchor") or [None])[0]
        if not anchor:
            raise ValueError("anchor query param is required")
        hops = int((query.get("hops") or [2])[0])
        hub_cutoff = int((query.get("hub_cutoff") or [15])[0])
        team_id = params["team_id"]

        # Default "full" keeps every existing caller - the MCP server, the
        # review UI, client.py, anyone's .cursor/rules - returning exactly
        # the bytes they returned before this route learned a second mode.
        session_id = (query.get("session_id") or [""])[0]
        # No mode given means "you decide" - see the adaptive branch
        # after the traversal. An explicit mode is always honoured.
        requested = ((query.get("mode") or [""])[0] or "").lower()
        if requested and requested not in ("full", "index"):
            raise ValueError("mode must be 'full' or 'index'")
        mode = requested or "full"
        tag_filter = [t for t in (query.get("tags") or [None])[0].split(",")] \
            if (query.get("tags") or [None])[0] else []

        # The holdout, if one is running. Deterministic on the session id
        # so a session is in or out for its whole life - flipping halfway
        # through would measure nothing. Off unless an admin turned it on.
        held_out = False
        if CONFIG.holdout_percent > 0 and session_id:
            digest = hashlib.sha256(f"{team_id}:{session_id}".encode()).hexdigest()
            held_out = (int(digest[:8], 16) % 100) < CONFIG.holdout_percent

        if held_out:
            with tracing.TRACER.start_as_current_span("retrieval.held_out") as span:
                span.set_attribute("agenthive.held_out", True)
                STORE.touch_session(team_id, session_id, user["id"], held_out=True)
            metrics.record_holdout(team=params["team_id"])
            # Said out loud. A silently empty result would look like a
            # graph with nothing in it, and the caller would have no way
            # to tell the difference.
            self._send(200, {
                "anchor": anchor, "resolution": "held_out",
                "team_node_count": 0, "neighborhood_count": 0, "neighborhood": [],
                "approx_tokens": 0, "approx_tokens_full_team": 0, "reduction_pct": 0,
                "held_out": True,
                "note": ("This session is in a measurement holdout, so memory was "
                         "withheld deliberately. Work as if the graph were empty. "
                         "See AGENTHIVE_HOLDOUT_PERCENT."),
            })
            return 200

        cache_status = "disabled"
        cross_user = False
        result = None
        with tracing.TRACER.start_as_current_span("cache.lookup") as span:
            span.set_attribute("agenthive.anchor", anchor)
            if CACHE is not None:
                cached_value, populated_by = CACHE.get(team_id, anchor, hops, hub_cutoff)
                if cached_value is not None:
                    result = cached_value
                    cache_status = "hit"
                    cross_user = populated_by is not None and populated_by != user["id"]
            span.set_attribute("agenthive.cache_status", cache_status if result is not None else "miss")
            span.set_attribute("agenthive.cache_cross_user", cross_user)

        if result is None:
            with tracing.TRACER.start_as_current_span("retrieval.traverse") as span:
                span.set_attribute("agenthive.anchor", anchor)
                span.set_attribute("agenthive.hops", hops)
                span.set_attribute("agenthive.hub_cutoff", hub_cutoff)
                approved = STORE.approved_nodes(team_id)
                result = retrieve(approved, anchor, hops=hops, hub_cutoff=hub_cutoff,
                                  aliases=STORE.alias_map(team_id),
                                  feedback=STORE.feedback_counts(team_id))
                span.set_attribute("agenthive.neighborhood_count", result["neighborhood_count"])
                span.set_attribute("agenthive.approx_tokens", result["approx_tokens"])
                span.set_attribute("agenthive.reduction_pct", result["reduction_pct"])
            if CACHE is not None:
                with tracing.TRACER.start_as_current_span("cache.set"):
                    CACHE.set(team_id, anchor, hops, hub_cutoff, result, user["id"])
                cache_status = "miss"

        # Everything above this line is mode-independent on purpose: the
        # cache holds the full result, so an index call and a full call for
        # the same anchor share one entry - and a cross-user hit still
        # counts as one. Splitting the cache by mode would have halved the
        # reuse figure that evidences shared memory.
        if tag_filter:
            result = filter_by_tags(result, tag_filter)

        node_ids = [n["id"] for n in result["neighborhood"]]
        if node_ids:
            with tracing.TRACER.start_as_current_span("access_log.record") as span:
                span.set_attribute("agenthive.node_count", len(node_ids))
                # Logged on the INDEX call, not deferred to the fetch. The
                # titles were disclosed here; that is the access.
                STORE.record_access(team_id, node_ids, user["id"])
                # This anchor used to return nothing and now doesn't, so the
                # gap is closed. Without this retrieval_misses only grows,
                # report_gaps keeps asking for a note that now exists, and
                # the loop can never be shown to have worked.
                recovered = STORE.close_retrieval_miss(team_id, anchor)
                if recovered:
                    span.set_attribute("agenthive.gap_closed", True)
                    span.set_attribute("agenthive.misses_recovered", recovered)
                    metrics.record_gap_closed(recovered, team=params["team_id"])
        else:
            with tracing.TRACER.start_as_current_span("access_log.record_miss") as span:
                span.set_attribute("agenthive.anchor", anchor)
                STORE.record_retrieval_miss(team_id, anchor, user["id"])
                # A miss costs a round trip either way. Spend it on
                # something: tell the caller this is now a recorded gap,
                # so the session that just failed to find anything knows
                # its log_session is the fix.
                result["gap_recorded"] = True
                result["note"] = (
                    "Nothing matched. This anchor is now on the team's gap "
                    "list - if you work it out, log_session closes it for "
                    "everyone.")

        # Adaptive: when the caller expressed no preference and the full
        # neighbourhood is expensive, send the index. This is the whole
        # reason progressive disclosure now saves anything - agents
        # followed the documented default and never chose it themselves.
        auto = False
        if not requested and CONFIG.auto_index_over_tokens > 0:
            if (result.get("approx_tokens") or 0) > CONFIG.auto_index_over_tokens:
                mode, auto = "index", True

        payload = project_index(result) if mode == "index" else result
        if auto:
            payload["auto_index"] = True
            payload["note"] = (
                f"This neighbourhood is {result['approx_tokens']} tokens, over "
                f"the {CONFIG.auto_index_over_tokens}-token threshold, so you "
                "have titles and per-node costs instead of bodies. Call "
                "fetch_nodes with the ids worth reading. Pass mode=full to "
                "override.")
        metrics.record_retrieval(payload, cache_status, cross_user, mode=mode, team=params["team_id"])
        if auto:
            metrics.record_auto_index(team=params["team_id"])
        STORE.touch_session(team_id, session_id, user["id"],
                            nodes=payload.get("neighborhood_count", 0),
                            tokens=payload.get("approx_tokens", 0))

        self._send(200, payload)
        return 200

    def h_fetch_endpoint(self, params, query, user):
        """Layer 3 of progressive disclosure: bodies for ids the caller
        already saw in an index retrieval.

        Reads from STORE.approved_nodes(team_id) - the same team-scoped,
        approved-only list retrieval walks - rather than looking each id up
        directly, so an id from another team or a rejected node is simply
        absent instead of being a permission check that could be got
        wrong. See retrieval.select_nodes."""
        body = self._body()
        ids = body.get("ids")
        if not isinstance(ids, list) or not ids:
            raise ValueError("ids must be a non-empty list of node ids")
        if len(ids) > 100:
            raise ValueError("at most 100 ids per fetch")
        team_id = params["team_id"]

        with tracing.TRACER.start_as_current_span("retrieval.fetch") as span:
            span.set_attribute("agenthive.requested_count", len(ids))
            approved = STORE.approved_nodes(team_id)
            result = select_nodes(approved, ids)
            span.set_attribute("agenthive.node_count", result["node_count"])
            span.set_attribute("agenthive.missing_count", len(result["missing"]))
            span.set_attribute("agenthive.approx_tokens", result["approx_tokens"])

        served_ids = [n["id"] for n in result["nodes"]]
        if served_ids:
            with tracing.TRACER.start_as_current_span("access_log.record"):
                STORE.record_access(team_id, served_ids, user["id"])
        metrics.record_fetch(result, team=params["team_id"])

        self._send(200, result)
        return 200

    # ---- memory processing: proposals from the graph's own use ----

    def h_feedback(self, params, query, user):
        """A later session's verdict on a note it actually used.

        Member-level: the people using the memory are the only ones who
        can tell you it was wrong, and routing that through an admin
        would mean the report never gets made.

        A contradiction raises a flag, never removes anything. The node
        stays retrievable, stops climbing the tiers, and lands on the
        disputed list for a human. Anything stronger would hand every
        caller a way to blank the graph one verdict at a time."""
        body = self._body()
        verdict = body.get("verdict")
        with tracing.TRACER.start_as_current_span("memory.feedback") as span:
            span.set_attribute("agenthive.memory_node_id", params["node_id"])
            span.set_attribute("agenthive.verdict", str(verdict))
            counts = STORE.record_feedback(
                params["team_id"], params["node_id"], user["id"],
                verdict, body.get("reason", ""),
            )
        metrics.record_feedback(verdict, team=params["team_id"])
        # Verdicts ride along in retrieval results, so a cached
        # neighbourhood now carries stale counts.
        if CACHE is not None:
            CACHE.invalidate_team(params["team_id"])
        self._send(200, counts)
        return 200

    def h_disputed(self, params, query, user):
        """Approved nodes a later session says are wrong.

        The review queue has only ever looked at what is trying to get
        IN. This is the other direction: what is already in and should
        probably come out."""
        disputed = STORE.list_disputed(params["team_id"])
        metrics.record_proposals("disputed", len(disputed), team=params["team_id"])
        self._send(200, {"disputed": disputed})
        return 200

    def h_facts(self, params, query, user):
        """Short facts about how this repository works, for injection at
        session start.

        This is the one path where memory reaches an agent without being
        asked for, which is both why it saves tokens - it substitutes
        for exploration the agent would otherwise pay for - and why it
        is capped hard and excludes anything contradicted."""
        facts = STORE.list_env_facts(params["team_id"])
        total = sum(len(f["body"]) for f in facts)
        tokens = total // 4
        fingerprint = STORE.facts_fingerprint(facts)

        # This block lands in the provider's prompt-cache prefix, so its
        # real cost is one cache write plus a read on every later turn -
        # several times the naive token count. Price it against the
        # team's observed median session length rather than pretending
        # it is paid for once. `turns` lets a caller that knows better
        # say so.
        turns = _positive_int(query.get("turns"), STORE.median_session_turns(
            params["team_id"]))
        model = (query.get("model") or [""])[0] if isinstance(
            query.get("model"), list) else (query.get("model") or "")
        if model:
            metrics.record_prefix_cost(tokens, turns, str(model), team=params["team_id"])

        metrics.record_facts_served(len(facts), tokens,
                                     fingerprint=fingerprint, team=params["team_id"])
        self._send(200, {
            "facts": facts,
            "approx_tokens": tokens,
            # Stable across calls while the facts themselves are
            # unchanged, so a client can skip re-sending an identical
            # preamble and keep its cached prefix warm.
            "fingerprint": fingerprint,
            "assumed_turns": turns,
        })
        return 200

    def h_tool_usage(self, params, query, user):
        """What this session loaded and what it actually used.

        Pooled across the team rather than kept per machine: five
        engineers' evidence beats one engineer's, and a new joiner
        inherits the answer."""
        body = self._body()
        loaded = body.get("loaded") or []
        used = {str(t) for t in (body.get("used") or [])}
        if not isinstance(loaded, list):
            raise ValueError("loaded must be a list of tool names")
        if len(loaded) > 200:
            raise ValueError("at most 200 tools per report")
        for tool in loaded:
            STORE.record_tool_usage(params["team_id"], user["id"], str(tool),
                                     used=str(tool) in used,
                                     session_id=body.get("session_id", ""))
        self._send(200, {"recorded": len(loaded), "used": len(used)})
        return 200

    def h_record_usage(self, params, query, user):
        """One session's measured usage, from the plugin's trace reader.

        Accepts a report, never a conclusion: counts, a model name, a
        runtime, and whether AgentHive was involved. No prompt text, no
        paths, no titles - the plugin strips those before sending and
        the store drops any field not on its allowlist, so a newer
        plugin cannot widen what is stored without a change here too.

        Costs are computed server-side from the price catalogue rather
        than accepted from the client.
        """
        body = self._body()
        reports = body.get("sessions")
        if reports is None:
            reports = [body]
        if not isinstance(reports, list):
            raise ValueError("sessions must be a list")
        if len(reports) > 100:
            raise ValueError("at most 100 sessions per report")

        stored, unpriced = [], 0
        for report in reports:
            if not isinstance(report, dict):
                raise ValueError("each session must be an object")
            result = STORE.record_session_usage(
                params["team_id"], user["id"], report)
            if not result["priced"]:
                unpriced += 1
            stored.append(result)
            metrics.record_measured_usage(report, result["cost_usd"], team=params["team_id"])

        self._send(200, {"stored": len(stored), "unpriced": unpriced,
                          "sessions": stored})
        return 200

    def h_usage_summary(self, params, query, user):
        """Measured spend for this team, by arm, day and model.

        `with_agenthive` against `without_agenthive` is the comparison
        the evidence endpoint could only ever approximate: both arms
        are real sessions, measured the same way, by something with no
        stake in the result.
        """
        team_id = params["team_id"]
        self._send(200, {
            "arms": STORE.usage_totals(team_id),
            "by_day": STORE.usage_by_day(team_id),
            "by_model": STORE.usage_by_model(team_id),
        })
        return 200

    def h_cost_norms(self, params, query, user):
        """Median cost and turns per kind of work, pooled across the team."""
        norms = STORE.cost_norms(params["team_id"])
        self._send(200, {"norms": norms,
                          "established": [n for n in norms if n["enough"]]})
        return 200

    def h_model_fit(self, params, query, user):
        """What each model actually did, per kind of work.

        Evidence, not a recommendation. A cheaper model resolving the
        same work as often is a fact worth writing down; deciding to
        switch is a proposal somebody approves.
        """
        rows = STORE.model_fit(params["team_id"])
        proposals = insights.propose_right_sizing(rows)
        metrics.record_proposals("model_fit", len(proposals), team=params["team_id"])
        self._send(200, {"observed": rows, "proposals": proposals})
        return 200

    def h_tool_pruning(self, params, query, user):
        proposal = insights.propose_tool_pruning(STORE.tool_usage(params["team_id"]))
        metrics.record_proposals("tool_prune", len(proposal["prune"]), team=params["team_id"])
        self._send(200, proposal)
        return 200

    def h_evidence(self, params, query, user):
        """Did memory help? The one question this never used to be able
        to answer, and the answer is allowed to be "not enough data"."""
        min_arm = int((query.get("min_per_arm") or [insights.MIN_SESSIONS_PER_ARM])[0])
        sessions = STORE.list_sessions(params["team_id"])
        report = insights.compare_sessions(
            sessions, min_per_arm=min_arm,
            holdout_running=CONFIG.holdout_percent > 0)
        report["holdout_percent"] = CONFIG.holdout_percent
        self._send(200, report)
        return 200

    def h_unverified(self, params, query, user):
        """Sessions that recorded a commit nobody has checked yet. The
        hook asks for these at session start and answers from git."""
        self._send(200, {"sessions": STORE.sessions_awaiting_verification(
            params["team_id"])})
        return 200

    def h_verify_session(self, params, query, user):
        """Did that session's work survive? Answered from git by the
        hook, not self-reported - nobody is grading their own homework."""
        body = self._body()
        survived = body.get("survived")
        if not isinstance(survived, bool):
            raise ValueError("survived must be true or false")
        STORE.record_work_survival(params["team_id"], params["session_id"], survived)
        metrics.record_work_survival(survived, team=params["team_id"])
        self._send(200, {"session_id": params["session_id"], "work_survived": survived})
        return 200

    def h_gaps(self, params, query, user):
        """Member-level on purpose. An agent starting work should be able
        to ask what this team keeps looking for and never finds - that is
        the one piece of self-knowledge that changes what it writes at the
        end of the session."""
        team_id = params["team_id"]
        min_count = int((query.get("min_count") or [2])[0])
        with tracing.TRACER.start_as_current_span("insights.gaps") as span:
            rows = STORE.list_retrieval_misses(team_id, min_count=1, limit=100)
            gaps = insights.rank_gaps(rows, STORE.list_pending(team_id), min_count=min_count)
            span.set_attribute("agenthive.gap_count", len(gaps))
        metrics.record_proposals("gap", len(gaps), team=params["team_id"])
        self._send(200, {
            "gaps": gaps,
            "awaiting_review": sum(1 for g in gaps if g["awaiting_review"]),
        })
        return 200

    def h_create_alias(self, params, query, user):
        """Record that a phrasing means a particular note.

        The natural moment for this is clearing something off the gap
        list: somebody searched for "pg pool dying", found nothing, and a
        reviewer knows which note answers it. One click, and every later
        session phrasing it that way gets an exact hit instead of a
        fallback guess or a miss.

        Admin-only because it changes what retrieval returns for everyone
        on the team."""
        body = self._body()
        anchor, node_id = body.get("anchor"), body.get("node_id")
        if not anchor or not node_id:
            raise ValueError("anchor and node_id are both required")
        team_id = params["team_id"]

        with tracing.TRACER.start_as_current_span("alias.create") as span:
            alias = STORE.create_alias(team_id, anchor, node_id, created_by=user["name"])
            span.set_attribute("agenthive.node_id", node_id)
        # Resolution just changed for this team, so cached traversals keyed
        # on the old behaviour are now wrong.
        if CACHE is not None:
            with tracing.TRACER.start_as_current_span("cache.invalidate_team"):
                CACHE.invalidate_team(team_id)
        self._send(201, alias)
        return 201

    def h_list_aliases(self, params, query, user):
        self._send(200, {"aliases": STORE.list_aliases(params["team_id"])})
        return 200

    def h_delete_alias(self, params, query, user):
        from urllib.parse import unquote

        key = unquote(params["anchor_key"])
        STORE.delete_alias(params["team_id"], key)
        if CACHE is not None:
            CACHE.invalidate_team(params["team_id"])
        self._send(200, {"anchor_key": key, "deleted": True})
        return 200

    def h_suggest_aliases(self, params, query, user):
        """Gaps that probably already have an answer under another name.
        Admin-only, same as every other proposal here - this one reads
        the gap list, not the approval gate, but it's still a step on the
        way to admin.create_alias, which is."""
        team_id = params["team_id"]
        min_overlap = int((query.get("min_overlap") or [insights.DEFAULT_MIN_ALIAS_OVERLAP])[0])
        min_score = float((query.get("min_score") or [insights.DEFAULT_MIN_ALIAS_SCORE])[0])
        with tracing.TRACER.start_as_current_span("insights.aliases") as span:
            rows = STORE.list_retrieval_misses(
                team_id, min_count=1, limit=100, exclude_aliased=True)
            candidates = insights.suggest_aliases(
                rows, STORE.approved_nodes(team_id),
                existing_alias_keys=STORE.alias_map(team_id).keys(),
                min_overlap=min_overlap, min_score=min_score,
            )
            span.set_attribute("agenthive.alias_candidate_count", len(candidates))
        metrics.record_proposals("alias", len(candidates), team=params["team_id"])
        self._send(200, {"aliases": candidates, "min_overlap": min_overlap, "min_score": min_score})
        return 200

    def h_suggest_links(self, params, query, user):
        team_id = params["team_id"]
        min_shared = int((query.get("min_shared") or [insights.DEFAULT_MIN_SHARED])[0])
        with tracing.TRACER.start_as_current_span("insights.links") as span:
            pairs = STORE.co_access_pairs(team_id, min_shared=min_shared)
            suggestions = insights.suggest_links(
                pairs, STORE.approved_nodes(team_id), min_shared=min_shared)
            span.set_attribute("agenthive.suggestion_count", len(suggestions))
        metrics.record_proposals("link", len(suggestions), team=params["team_id"])
        self._send(200, {"min_shared": min_shared, "links": suggestions})
        return 200

    def h_suggest_tiers(self, params, query, user):
        team_id = params["team_id"]
        min_age_days = int((query.get("stale_after_days") or [90])[0])
        with tracing.TRACER.start_as_current_span("insights.tiers") as span:
            stats = STORE.node_access_stats(team_id)
            changes = insights.propose_tiers(stats)
            stale = insights.find_stale(stats, min_age_days=min_age_days)
            span.set_attribute("agenthive.tier_changes", len(changes))
        metrics.record_proposals("tier", len(changes), team=params["team_id"])
        metrics.record_proposals("stale", len(stale), team=params["team_id"])
        self._send(200, {
            "changes": changes,
            "stale": stale,
            "stale_after_days": min_age_days,
        })
        return 200

    def h_suggest_rules(self, params, query, user):
        team_id = params["team_id"]
        with tracing.TRACER.start_as_current_span("insights.rules") as span:
            found = insights.mine_rules(
                STORE.review_decisions(team_id),
                STORE.list_auto_approve_rules(team_id, active_only=True),
            )
            span.set_attribute("agenthive.rule_candidates", len(found["rules"]))
        metrics.record_proposals("rule", len(found["rules"]), team=params["team_id"])
        metrics.record_proposals("noisy", len(found["noisy"]), team=params["team_id"])
        self._send(200, found)
        return 200

    def h_apply_tiers(self, params, query, user):
        """The only endpoint in this group that writes, and it writes
        metadata about USE - never a word of a node's content. An admin
        asks for it explicitly; nothing applies a proposal on its own."""
        body = self._body()
        changes = body.get("changes")
        if not isinstance(changes, list) or not changes:
            raise ValueError("changes must be a non-empty list of {id, proposed_tier}")
        if len(changes) > 500:
            raise ValueError("at most 500 tier changes per call")
        team_id = params["team_id"]

        allowed = {"L1", "L2", "L3"}
        applied, skipped = [], []
        with tracing.TRACER.start_as_current_span("insights.apply_tiers") as span:
            for change in changes:
                node_id = str(change.get("id") or "")
                tier = str(change.get("proposed_tier") or "")
                if not node_id or tier not in allowed:
                    skipped.append({"id": node_id, "reason": "invalid tier"})
                    continue
                # Direction is read from the proposal rather than recomputed:
                # the caller is applying a specific suggestion, and deriving
                # it here would need the node's current tier back out of the
                # database for a label the proposal already carries.
                direction = change.get("direction")
                if direction not in ("promote", "demote"):
                    direction = None
                # Scoped by team in the UPDATE itself, so an id belonging
                # to another team changes nothing and reports nothing.
                STORE.set_node_tier(team_id, node_id, tier)
                applied.append({"id": node_id, "tier": tier, "direction": direction})
            span.set_attribute("agenthive.tiers_applied", len(applied))
        metrics.record_tier_changes(applied, team=params["team_id"])

        if applied and CACHE is not None:
            with tracing.TRACER.start_as_current_span("cache.invalidate_team"):
                CACHE.invalidate_team(team_id)  # tier rides along in retrieval results
        self._send(200, {"applied": applied, "skipped": skipped})
        return 200

    # ---- auto-approve rules ----

    def h_create_reject_rule(self, params, query, user):
        """Rejection is the half of the gate safe to automate: its
        failure mode is a lost note somebody can write again, where
        approval's is a bad memory visible to every agent forever.

        Nothing is deleted - an auto-rejected node keeps its row and its
        reason, and an admin can still approve it afterwards."""
        body = self._body()
        rule = STORE.create_auto_reject_rule(
            params["team_id"], created_by=user["name"],
            match_tag=body.get("match_tag"), match_agent_id=body.get("match_agent_id"),
            reason=body.get("reason", ""),
        )
        self._send(201, rule)
        return 201

    def h_list_reject_rules(self, params, query, user):
        self._send(200, {"rules": STORE.list_auto_reject_rules(
            params["team_id"], active_only=False)})
        return 200

    def h_delete_reject_rule(self, params, query, user):
        STORE.deactivate_auto_reject_rule(params["team_id"], params["rule_id"])
        self._send(200, {"id": params["rule_id"], "active": False})
        return 200

    def h_create_rule(self, params, query, user):
        body = self._body()
        rule = STORE.create_auto_approve_rule(
            params["team_id"], created_by=user["name"],
            match_tag=body.get("match_tag"),
            match_agent_id=body.get("match_agent_id"),
            # Grade-based approval: skip the queue for anything the
            # usefulness scorer rates at least this well. Reserved tags
            # still hold regardless, so no grade is high enough to let
            # a security_alert through unreviewed.
            min_grade=body.get("min_grade"),
        )
        self._send(201, rule)
        return 201

    def h_list_rules(self, params, query, user):
        self._send(200, {"rules": STORE.list_auto_approve_rules(params["team_id"], active_only=False)})
        return 200

    def h_delete_rule(self, params, query, user):
        STORE.deactivate_auto_approve_rule(params["team_id"], params["rule_id"])
        self._send(200, {"id": params["rule_id"], "active": False})
        return 200

    # ---- per-team metrics summary ----

    def h_team_metrics_summary(self, params, query, user):
        self._send(200, STORE.team_metrics_summary(params["team_id"]))
        return 200


def create_app(database_url: str = None, db_path: str = None) -> Store:
    """Builds a Store from explicit args, falling back to CONFIG (env vars).
    Used by main() and by tests that want an isolated DB per test."""
    global STORE
    STORE = Store(
        database_url=database_url if database_url is not None else CONFIG.database_url,
        db_path=db_path if db_path is not None else CONFIG.db_path,
    )
    metrics.bind_store(STORE)
    return STORE


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=CONFIG.port)
    parser.add_argument("--host", default=CONFIG.host)
    parser.add_argument("--db", default=CONFIG.db_path,
                         help="SQLite path, ignored if DATABASE_URL is set")
    args = parser.parse_args()

    configure_logging()
    tracing_mode = tracing.init_tracing()
    create_app(db_path=args.db)

    server = ThreadingHTTPServer((args.host, args.port), Handler)

    scheme = "http"
    if CONFIG.tls_cert_file and CONFIG.tls_key_file:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=CONFIG.tls_cert_file, keyfile=CONFIG.tls_key_file)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        scheme = "https"

    backend_kind = "postgres" if CONFIG.database_url.startswith(("postgres://", "postgresql://")) else "sqlite"
    cache_kind = CACHE.kind if CACHE is not None else "disabled"
    log.info(
        f"AgentHive listening on {scheme}://{args.host}:{args.port} "
        f"(backend: {backend_kind}, cache: {cache_kind}, rate-limiter: {RATE_LIMITER.kind}, "
        f"tracing: {tracing_mode})"
    )
    # SIGTERM (how Docker/Kubernetes ask a container to stop) has no
    # default Python handler, so without this the process would die
    # immediately and skip the tracing shutdown below - silently dropping
    # whatever spans the OTLP exporter's batch processor hadn't flushed
    # yet (its default export interval is ~5s). Converting it into
    # KeyboardInterrupt reuses the same graceful-shutdown path as Ctrl+C.
    def _on_sigterm(signum, frame):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, _on_sigterm)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        tracing.shutdown_tracing()


if __name__ == "__main__":
    main()
