# ADR: AgentHive

Status: in use.

A "shared memory across agents" design that avoids three tradeoffs common
to proxy-based agent memory systems: no LLM-intercepting proxy, no
per-request token tax, and a hard approval gate before anything becomes
shared memory.

## What this is for

Three goals, in order of how load-bearing they are to the design:

1. **Guardrails and structured context first.** Memory is scoped to a
   `team / agent / task` graph, and nothing an
   agent writes becomes visible to other agents until an admin (or an
   explicit auto-approve policy) approves it. This is the part that matters
   even if the token story turns out to be a wash.
2. **Token reduction, not token addition.** Retrieval works by traversing
   the approved memory graph outward from an anchor, with a hub-cutoff so
   one heavily-linked node can't pull in the whole team's history. Nothing
   is injected by default; an agent asks for a bounded neighborhood and
   gets exactly that.
3. **No excessive calls.** There is deliberately no proxy sitting in front
   of every LLM request. An agent's session makes at most two extra HTTP
   calls: one at the start (retrieve context for this team/agent/task) and
   one at the end (log what happened, into the pending queue unless an
   auto-approve rule applies). Compare to a proxy-injection design, where
   every single turn passes through an auth -> session-init -> injection
   pipeline before it ever reaches the model.

## Why not build an LLM-request proxy

A proxy-injection model is the more powerful design on paper: it can work
across many different agent clients without each one needing custom
integration code, and it enriches every turn automatically. I considered
that shape and decided not to build it, for three reasons:

- **It's the hardest part to get right, and the least necessary.**
  Different agent clients disagree on session identity, tool-call
  rendering, and how eagerly they auto-execute a tool call versus wait for
  a picker - so a proxy has to special-case each one. Protocol translation
  across Anthropic Messages / OpenAI Chat / OpenAI Responses is real,
  ongoing surface area, not a solved problem.
- **It hides the token cost.** Injection happens on every turn whether or
  not that turn needed the extra context. An explicit retrieve-at-start
  call means the token cost is visible and the agent (or the human running
  it) decided to pay it.
- **It's harder to build correctly in the time I have.** A proxy that
  needs to stay wire-compatible with three different LLM API shapes is a
  much bigger, longer-lived engineering commitment than a small HTTP API
  a client calls explicitly. Explicit calls are also just easier to reason
  about when something goes wrong.

The [agenthive-mcp](https://github.com/polarpoint-io/agenthive-mcp)
server (see README.md's "Hooking up Cursor / Claude Code via MCP")
doesn't change this: it's a thin local MCP stdio wrapper, in its own
repo, exposing the exact same two explicit calls as tools an IDE can
discover, not a proxy that intercepts or injects anything. It holds no
state, makes no decisions, and runs on the calling user's own machine
using their own personal token - the member/admin split and the approval
gate are still enforced entirely server-side, same as every other client
of the API.

## Core entities

- **Team** — owns everything. Memory never crosses a team boundary; this
  is enforced at the query layer, not by convention.
- **User** — a person or agent with a personal token and a role (`admin`
  or `member`), scoped to one team.
- **Agent** — a role under a team (name, description, system prompt).
  Memory can optionally be filtered/attributed by agent, but any user
  under a team can retrieve any approved memory under that team by
  default (that's the "hive mind" property this was built for).
- **Task** — optional. A memory written without a task still works; it
  just has no Task-level filter available later.
- **MemoryNode** — the actual content. Has a tier (L0 raw / L1 extracted /
  L2 scene / L3 persona - a common tiering scheme for agent memory: raw
  capture, extracted facts, summarized scenes, persona-level distillation
  - though this still only really uses L0/L1 — nothing here does the
  LLM-driven L1->L2->L3
  promotion, see Open Questions), a status (`pending` / `approved` /
  `rejected`), and a set of typed links to other node titles (unresolved
  links are allowed but never become traversable graph edges).
- **AutoApproveRule** — an admin-configured rule (match by tag or by
  agent) that causes a newly-written node to skip the pending queue
  entirely. Every auto-approved node keeps `auto_approved` and `rule_id`
  set, so the audit trail says *why* it was approved and by which rule.

## The write path

1. A user's agent session ends. The client library posts a `MemoryNode`
   — title, body, tags, links, which team/agent/task it belongs to.
2. If an active auto-approve rule matches (by tag or by agent), the node
   is immediately `approved` and visible to retrieval, with the audit
   trail pointing at the rule.
3. Otherwise it is `pending`, invisible to retrieval, until an admin
   calls approve or reject.
4. Only `approved` nodes are ever returned by traversal.

This is the guardrail. A team of engineers can't be trusted to all
remember the same standing instruction the way one person's AI sessions
can, so the gate is structural rather than a memory-encoded instruction.

## The retrieve path

`GET /teams/{id}/memory/retrieve?anchor=<title>&hops=2&hub_cutoff=15`

BFS outward from an anchor node's resolved links, stopping traversal
(but not visitation) through any node whose out-degree exceeds
`hub_cutoff`, restricted to `status=approved` and the given `team_id`.
The anchor is an exact title slug when that note exists. Otherwise
retrieval starts from the shortest approved title whose tokens cover the
query (or the most specific shorter title whose tokens all appear in the
query), and that fallback neighborhood is capped so a broad phrase cannot
return the whole graph. Returns the neighborhood plus an approximate
token count.

## Authentication

Two independent login paths, because agents and humans have different
needs here:

**Personal API tokens (agents and humans alike).** A per-user token
(`X-API-Key` header), hashed at rest (SHA-256, since tokens are
high-entropy random values from `secrets`, not low-entropy passwords, so a
fast hash is the right tradeoff here). Every user has a role: `admin`
(review pending memory, manage users, configure auto-approve rules) or
`member` (log/retrieve memory, manage agents/tasks). Tokens can be rotated
(old one stops working immediately) or revoked. Optional expiry
(`AGENTHIVE_TOKEN_TTL_SECONDS`, 0 = never expires, the default): set it and
every token minted or rotated from then on carries a `token_expires_at`;
`user_by_token` rejects an expired token exactly like a revoked one (same
401, no distinguishing message - deliberate, so a stolen token doesn't
tell whoever holds it "this existed and expired" versus "this never
existed"). Only applies going forward - an existing token keeps working
until it's next rotated, so turning this on doesn't retroactively lock out
a team. See `auth.py`, `db.py`, `tests/test_auth.py`.

**Azure AD (Microsoft Entra ID) sign-in, humans only.** The review UI
(`GET /ui`) additionally supports signing in with Azure AD via the
standard OAuth2 Authorization Code flow with PKCE
(`GET /auth/azure/login` / `GET /auth/azure/callback`, `oidc.py`). This is
a second login path bolted onto the same user model, not a replacement for
personal tokens - agents keep using their existing opaque tokens
unchanged, since Azure AD sign-in is meaningless for a non-interactive
client. Design choices worth calling out:

- **Server-side token exchange.** The authorization code exchange and the
  PKCE `code_verifier` both stay server-side (`db.py`'s `oidc_states`
  table holds the verifier between the login and callback requests) rather
  than in browser JavaScript - a more standard confidential-client pattern
  for a backend service than a public-client SPA flow, and it keeps the
  client secret out of anything the browser can read.
- **No auto-provisioning.** A successful Azure sign-in only ever produces
  a session for an AgentHive user that already exists and has been
  explicitly linked to that Azure AD object id (`oid` claim - stable per
  user, unlike `email`) by an admin, via `POST
  /teams/{id}/users/{id}/link-azure`. Signing in with an Azure account
  that isn't linked to anything gets a clear "not linked yet, here's your
  object id, ask an admin" response rather than silently creating an
  account. This keeps team membership an explicit, auditable admin action
  regardless of which login path a human used, and avoids reproducing
  Azure AD's whole tenant membership as an auto-provisioning surface this
  service would then have to trust.
- **Sessions, not tokens.** A successful sign-in mints a row in a new
  `sessions` table - functionally identical to a personal token from
  `server.py`'s point of view (the same `X-API-Key` header, the same
  `_authenticate` path) but short-lived on purpose
  (`AGENTHIVE_AZURE_SESSION_TTL_SECONDS`, default 1 hour) and revoked
  wholesale by deleting the row rather than living forever like an agent's
  token. A human re-authenticating against Azure AD periodically is normal
  and expected; an agent doing so is not, which is the whole reason these
  are two different mechanisms instead of one.
- **JWKS-verified, not trust-on-first-use.** The `id_token` Azure AD
  returns is verified against Microsoft's published signing keys
  (`https://login.microsoftonline.com/{tenant}/discovery/v2.0/keys`,
  cached and refreshed on a key-id miss or after 24h) before any claim in
  it is trusted - issuer, audience, expiry, and the presence of `oid` are
  all checked before a session is minted.
- **One new optional dependency.** PyJWT (with its `[crypto]` extra) is
  lazily imported (`oidc.py`), same pattern as `psycopg2`/`redis` - a
  deployment that never sets `AGENTHIVE_AZURE_*` never needs it installed.
- **The review UI doesn't have to share this server's origin.** The
  redirects above originally hardcoded `/ui` on this same process, which
  is fine until you want the UI on a different host (its own Ingress,
  its own scaling - see `ui/Dockerfile`, README.md's "Splitting the
  review UI into its own container"). `AGENTHIVE_UI_URL` overrides where
  they point, `AGENTHIVE_CORS_ORIGIN` opts the API into answering
  cross-origin browser requests (default `*` - safe here specifically
  because auth is `X-API-Key`, a header a browser only sends when code on
  the page adds it, never a cookie it attaches automatically; wildcard
  CORS is a real risk for cookie auth, not this). Both default to the
  same-origin behavior above, so a deployment that never sets them is
  unaffected.

## Storage

Two backends share one schema: SQLite (default - single file, zero
dependencies, correct for a single-node deployment) and Postgres (used
automatically when `DATABASE_URL` is set - needed once multiple replicas
are writing concurrently). The schema is written to be valid SQL in both
(`TEXT`-typed columns, app-generated ids, `CREATE TABLE/INDEX IF NOT
EXISTS`), and every column added after the original schema (`token_expires_at`,
`azure_oid`, plus the new `oidc_states`/`sessions` tables) migrates on
additively via `ALTER TABLE ... ADD COLUMN` on every backend startup,
rather than requiring a fresh database. See `db.py`.

## Reliability and observability

- **TLS.** `server.py` wraps its socket in an `ssl.SSLContext` when
  `AGENTHIVE_TLS_CERT_FILE`/`AGENTHIVE_TLS_KEY_FILE` are set (see
  `tests/test_tls.py`). Most deployments should still terminate TLS at a
  reverse proxy or the Helm chart's Ingress - native support exists for
  the deployments that have neither in front of them.
- **Shared rate limiting.** A sliding-window limiter, per API key,
  in-memory by default (correct for a single node). `auth.RedisRateLimiter`
  replaces it with a fixed-window counter (`INCR` + `EXPIRE`) shared across
  every replica when `REDIS_URL` is set, proven with two real server
  processes in `tests/test_redis_backends.py::test_redis_rate_limit_shared_state`.
  Redis being unreachable degrades to "allow" rather than failing requests
  - a rate limiter should never be a new outage cause.
- **Retrieval cache.** `cache.py` caches `retrieve()`'s result per
  `(team, anchor, hops, hub_cutoff)`, in-memory by default or in Redis
  when `REDIS_URL` is set (same flag as the rate limiter — one Redis, two
  uses). A write or review for a team invalidates that team's entries
  immediately; the TTL (`AGENTHIVE_CACHE_TTL_SECONDS`) is a backstop, not
  the primary invalidation path. The reason this exists isn't raw
  performance - it's that a cache hit served to a *different* user than
  the one who populated it is direct, countable proof the graph is shared
  memory rather than N private copies. See
  `agenthive_cross_user_cache_hits_total` below.
- **Metrics.** `GET /metrics` (Prometheus format, `metrics.py`), no
  team_id or user_id labels (unbounded cardinality on a metrics endpoint
  is its own incident waiting to happen). Headline series:
  `agenthive_tokens_avoided_total` (the running sum of full-team tokens
  minus what was actually returned, only when the retrieval returned a
  note - an empty result is a miss and adds nothing; read it as
  "tokens not sent because retrieval was scoped," not as a real LLM
  billing number, since this service never calls a model - see
  `observability/README.md`'s "what's actually measured" section for the
  full honesty pass on this), `agenthive_retrieval_hits_total` /
  `agenthive_retrieval_empty_total` (did the anchor match an approved
  title), `agenthive_cache_hits_total` /
  `agenthive_cross_user_cache_hits_total` (shared-reuse evidence), and
  DB-backed gauges (`agenthive_memory_nodes`, `agenthive_active_users`,
  `agenthive_teams`) computed fresh at scrape time via a custom collector
  rather than kept in sync by hand. Per-team detail (which nodes get
  reused across the most teammates, this team's retrieval count) lives in
  `GET /teams/{id}/metrics/summary` instead, backed by a
  `memory_access_log` table (`db.py`) - one row per (retrieval, node,
  user). Repeated empty anchors for that team are aggregated in
  `retrieval_misses` and returned as `top_missed_anchors`, with a
  pending title when approving it would make the next search hit.
  "How this improves over time" is answered by graphing these in
  Grafana (`observability/grafana-dashboard.json`), not by a number this
  service computes for you.
- **Distributed tracing (`tracing.py`).** Off by default -
  `OTEL_EXPORTER_OTLP_ENDPOINT`/`AGENTHIVE_TRACING_CONSOLE` both unset
  means zero cost, same pattern as `REDIS_URL`/`DATABASE_URL` being unset.
  Instrumented at the `server.py` handler layer only (not inside
  `db.py`/`cache.py`/`retrieval.py` internals) so those modules stay free
  of a cross-cutting concern - the root span per request plus child spans
  for the rate-limit check, auth lookup, cache lookup, graph traversal,
  the memory write, and the approval-gate review together already show
  the whole journey without needing tracing wired through every layer.
  `client.py` propagates the current span's W3C `traceparent` header on
  every call; wrapping `retrieve_context`+`log_session` in
  `client.traced_session(...)` links a whole agent session into one
  trace. `opentelemetry-api`/`-sdk`/`-exporter-otlp-proto-http` are
  lazily imported (same pattern as `psycopg2`/`redis`) - a plain `python3
  server.py` with none of them installed still runs, with `TRACER`
  becoming a tiny local no-op shim. SIGTERM is converted into the same
  graceful-shutdown path as Ctrl+C and flushes the OTLP exporter's batch
  on the way out, so a container being stopped doesn't silently drop
  whatever hadn't been exported yet.
- **Trace sampling (`AGENTHIVE_TRACE_SAMPLE_RATIO`, `tracing.py`).** 1.0
  (default) traces every request. Set below 1.0 and
  `ParentBased(TraceIdRatioBased(ratio))` makes the sampling decision once
  at the root span; every child span inherits it, so a sampled-in trace is
  never left with only some of its spans exported. Head-based, not
  tail-based - the decision is made before the request runs, so it can't
  react to "actually this one was slow, keep it" the way a tail sampler
  could. Fine for the stated goal (control cost/volume at high throughput,
  not surface anomalies) - a team that needs the latter should put a
  tail-sampling collector (Jaeger, an OTel Collector) in front of the OTLP
  endpoint rather than rebuilding that logic here.
- **Containerization.** The Dockerfile installs `prometheus_client` (hard
  dependency), plus `psycopg2-binary`, `redis`, the OpenTelemetry
  packages, and `PyJWT[crypto]` (all optional, lazily imported) at build
  time, and its `HEALTHCHECK` is TLS-aware. `docker-compose.yml` has
  `postgres`, `redis`, and `jaeger` Compose profiles alongside the default
  (SQLite only, single container).
- **Helm chart.** `helm/agenthive/` — SQLite+single-replica or
  Postgres+N-replicas (the chart refuses to render SQLite with more than
  one replica, and refuses `autoscaling.enabled` without Postgres, rather
  than let either fail confusingly at runtime — see
  `templates/_helpers.tpl`'s `agenthive.validate`), optional Redis wiring,
  Ingress or native TLS, optional Azure AD, and either a `ServiceMonitor`
  (Prometheus Operator) or plain `prometheus.io/*` pod annotations for
  metrics scraping. See `helm/agenthive/README.md`.

## Disclosure is adaptive, not opt-in

Progressive disclosure shipped as an opt-in mode and saved almost
nothing, because an agent cannot know a neighbourhood is wide *before*
retrieving it. It took the documented default every time and the
mechanism never ran.

The server already knows the size — it has just computed it. Over
`AGENTHIVE_AUTO_INDEX_OVER` a retrieval that expressed no preference
gets the index and is told why. An explicit `mode` is always honoured.

The general lesson, which applies to anything added here next: a
mechanism that needs the agent to choose correctly, on information it
does not have, will not run.

## A contradiction reports; it never removes

Tiers measure whether a note is *read*, which is popularity rather than
truth, so a note that is wrong but useful-looking climbs and ends up
ranked canonical. Sessions can now confirm or contradict a note they
used.

A contradiction does **not** withdraw the note. It holds it at its tier,
lists it on `/disputed`, and a human decides. Anything stronger hands
every caller a way to blank the graph one verdict at a time — the attack
the approval gate exists to prevent, arriving from the direction nobody
watches.

Two contradictions propose demotion where one only stops promotion: it
should take more to push a note down than to stop it climbing, because
a single objection must not override a team that relies on it.

Verdicts count once per `(node, user)`. Fifty confirmations from one
agent is one opinion fifty times.

## Environment facts are injected unasked, and capped for it

Most memory here is retrieved by anchor. An `env-fact` is not: it is
injected into every session for the team with no anchor and no tool
call.

That is deliberate and it is the only path that **replaces** work rather
than adding to context — an agent told the test command in fifty tokens
does not read fifteen files to find it. It is also the most dangerous
path in the system, so facts are capped at 200 characters at write time,
ordered by corroboration, and **anything contradicted is excluded
outright**. An unconditionally injected falsehood is the worst thing
AgentHive can do.

## Tool-usage evidence is pooled across the team

Kept per machine — the obvious design — every engineer spends their own
five sessions deriving the same deny list and a new joiner starts from
nothing. A team already has the evidence; it had nowhere to put it.

A tool is only proposed for pruning on evidence from more than one
person. One engineer who never uses a tool is a preference; a whole team
is a fact.

## No model, including in the plugin

The no-proxy decision above is about the service. When the plugin
arrived it would have been easy to treat that as satisfied and put a
judge model in the hook instead — the loop guard is the obvious place
for one, and it would still be true that AgentHive never called an LLM.

It would also have missed the point. The rule is that nothing in this
system decides what memory means by asking a model, because memory you
cannot audit is worse than memory you do not have. The loop guard counts
repeated failures locally, with error fingerprints that ignore line
numbers and quoted strings. It is cruder than a judge and it is
auditable.

The guard never stops a turn either. It redirects once, then tells the
human how to stop it. Interrupting somebody's agent on a heuristic is
not a call this gets to make.

## Measuring whether any of this helps

`tokens_avoided_total` was the headline number and it compares against
dumping the whole team graph — a baseline nobody would ever run. It can
look excellent while real spend is flat, and it did.

The honest baseline is **not running AgentHive at all**. Against that,
memory *adds* tokens and has to earn them back in work avoided. So
`tokens_injected_total` records the cost side, and the question moved to
whether sessions go better.

AgentHive never sees the task, so it cannot judge that alone. A session
can report an outcome, and git can be asked whether the work survived —
which nobody has to remember to do. `/evidence` compares sessions that
got memory against those that did not, and refuses two things: a silent
session counts as *unknown* rather than entering the denominator, and a
comparison on thin data is refused outright rather than printed with a
caveat nobody reads.

Without a holdout that comparison is correlation, and it says so.
`AGENTHIVE_HOLDOUT_PERCENT` withholds memory from a deterministic share
of sessions and tells each one, because a silently empty result is
indistinguishable from an empty graph. It is off by default: it buys
evidence by making real sessions worse, and only the team living with
that can consent to it.

## Open questions

- **No L1→L2→L3 promotion worker.** Everything sits at whatever tier it
  was written at. This needs an LLM-driven summarization policy designed
  against real usage data this service doesn't have yet - building it now
  means guessing at what a good summary looks like. Revisit once there's
  enough real L1 volume to know what a good policy looks like.
- **No LLM-request proxy.** Not a missing feature - see "Why not build an
  LLM-request proxy" above. Building one would reverse the central
  decision this whole document argues for; closing it as a checklist item
  would mean undoing the reason AgentHive is shaped the way it is, not
  finishing it.

Both are deliberately deferred until there's real usage data to design
against, rather than built speculatively now.

- **Does it actually help?** Unanswered, and now at least measurable.
  `/evidence` compares arms, but no team has run a holdout long enough
  to produce a causal answer, and `experiments/` has never driven a real
  agent.

- **The plugin has never touched a live IDE.** Its logic is covered by
  offline tests; its contact with each harness is not.


## A token is not a unit of money

AgentHive counted tokens and called the difference a saving. That was
wrong in a way that mattered: on current frontier models a cache read
costs about a tenth of fresh input and a cache write about a quarter
more than it, so the same token count can be a saving or an increase
depending entirely on which kind of token it was. A layer whose whole
job is to put context into a cached prefix sits on the expensive side
of that ratio by default.

So `pricing.py` holds provider-scoped, effective-dated rates per token
kind, and the cost counters price what the token counters total. A model
the catalogue does not know prices as unavailable, never as zero -
pricing an unknown model at zero would make the saving look better the
less AgentHive understood about what it was measuring.

## A session preamble is not paid for once

Environment facts are injected at session start, which puts them in the
provider's prompt-cache prefix. They are written to cache once and then
re-read on **every turn after**. A 400-token preamble in a fifty-turn
session is charged roughly six times over; `fact_tokens_total` counted
it once.

Two consequences, both now implemented. `agenthive_prefix_cost_usd_total`
prices the injection over the turns it was actually re-read, and
`agenthive_prefix_turn_multiplier` publishes the size of the old error
rather than quietly correcting it.

And the fact block is now ordered stably. It used to be sorted by live
corroboration count, so every confirmation anyone recorded reshuffled
the block, changed the prefix and invalidated the cache for every
session that followed - paying a cache write to reorder text whose
content had not changed. Corroboration still decides **membership**; it
no longer decides **order**.

## Measurement that AgentHive did not produce about itself

Every number this service had was one it generated about its own
behaviour, scored against a baseline it chose. That is not evidence, and
it could not answer the first honest question: what did sessions cost
before any of this?

The plugin now reads the harness's own transcripts - read-only,
content-free - and posts counts to `POST /teams/{id}/usage`. Sessions
where AgentHive was involved and sessions where it was not are both real,
measured the same way, by something with no stake in the answer. Where
those numbers and AgentHive's own disagree, believe the transcripts.

Cursor is deliberately not read. It stores sessions in a SQLite state
database whose schema is undocumented and changes between releases, and
a reader that guessed at it would produce confident wrong numbers.
Reporting nothing is the honest option until that format is pinned down.

## A note nobody can find is worse than no note

Retrieval matches an anchor against node **titles**, as whole-word
tokens, and never searches the body. A note's entire chance of ever
being served therefore rests on its title - and nothing checked titles.
A note called "Session summary" passed every guard, consumed a
reviewer's attention, and was then never served to anyone.

`governance.title_quality()` scores a title for findability and
`AGENTHIVE_REJECT_UNFINDABLE_TITLES` (on by default) refuses the
hopeless ones. On by default, unlike most guards here, because the
failure it prevents is silent: nothing downstream ever reports that a
note is unreachable. Refusing costs one retry while the author is still
present and knows what the note was about.

The same reasoning applies to import. `docshape` already knew what makes
a node retrievable and shipped with all of it switched off, which is the
opt-in failure we had already diagnosed for progressive disclosure:
turning on an option requires already knowing the default was wrong.
Shaping is now the default, and `ImportOptions.legacy()` reproduces the
old behaviour for anyone mid-migration.

## Right-sizing is evidence, not a recommender

The largest lever on an agent bill is not sending fewer tokens, it is
not reaching for the dearest model by reflex. It is also the proposal
most likely to be wrong and most expensive when it is - an engineer
losing an afternoon to a model that cannot do the job costs far more
than the tokens it saved.

So `propose_right_sizing` requires the same kind of work, reported
outcomes on both sides, a success rate within 95% of the dearer model's,
and a saving over 30%; and it emits a sentence a human can read, not a
switch anything flips.


## A grade can open the gate, but a reserved tag can always close it

Grade-based auto-approval lets a team skip review for notes the scorer
rates well. It is a real loosening of the one guarantee this system
makes, so it is bounded in three ways.

Reserved tags are checked **before** any rule is consulted, so no grade
is high enough to publish a `security_alert` unreviewed. Conditions on
a rule are ANDed rather than ORed, so adding a grade to an existing tag
rule narrows it - the reading somebody writing the rule expects, and
the safe direction to be wrong in. And grade A is refused outright,
because A requires corroboration a note being written cannot have: the
rule would never fire, and a silently dead rule is worse than none
while somebody believes the queue is draining.

The honest caveat is in the README rather than hidden here: the grade
is heuristic, computed from the title and body. It measures whether an
agent could *use* a note, not whether the note is *true*. A team
turning this on is trading review for speed knowingly.


## No grade is high enough to force-feed the team

Grade-based auto-approval opened a hole I did not see when I added it.
`env-fact` was a reserved tag - tracked and counted - but it was not in
`NEVER_AUTO_APPROVE`, which held only `security_alert` and `sensitive`.
So a rule saying "approve anything graded B or better" would happily
wave through a fact, and a fact is the one write whose blast radius is
the entire team: injected unasked, with no anchor, into the cached
prefix of every conversation, until somebody notices and traces it
back.

The grade says a note is well formed. It does not say the note is
true. Something served to everybody has to have had a person look at
it, which is the whole premise of the gate and the one place it cannot
be negotiable. `env-fact` is now in `NEVER_AUTO_APPROVE`, and the facts
endpoint independently refuses to serve anything a rule approved -
belt and braces, because this is the path where being wrong is most
expensive and least visible.

## Some facts have an owner, and it is not this service

A metric definition belongs to the semantic layer. A copy in AgentHive
is a second definition that nothing updates: it goes stale silently,
the two can disagree, and an agent served the copy has no way to tell
it is a copy.

`AGENTHIVE_AUTHORITIES` lets a team name who owns what, and notes that
*define* something in a declared domain are refused with a pointer to
the real thing. Off by default, because AgentHive cannot know your
stack and refusing writes on a guess is worse than storing them; and
narrow by construction, because an engineering note that merely
mentions revenue must still write normally. A refusal that does not say
where the real definition lives only moves the problem, so the message
names it.


## Tier was descriptive; now it decides something

Tiers existed and were computed - L1 to L3, promoted by distinct users
and retrievals - and then nothing read them. Retrieval returned a
neighbourhood in raw traversal order: distance from the anchor, then
alphabetical by slug.

Distance is a genuine relevance signal and keeps its place at the
front. Alphabetical is not a signal at all, and it was doing real
work: deciding reading order, and deciding what survived a token
budget. A note called "Aardvark" outranked a human-approved L3 note
called "Zebra" on the strength of its first letter.

The tie-break is now provenance, then tier. Provenance comes first
deliberately: tier measures *use*, and a rule-approved note can
accumulate use without a person ever having read it, so "popular"
cannot stand in for "vouched for".

That ordering is the answer to a question left open when grade-based
auto-approval went in - how to widen it without widening the risk. A
rule-approved note now sorts below a human-approved one at equal
distance, so it is first off the end of a budget. Being wrong costs
ranking rather than correctness, which is a better place for the risk
than an ever-stricter filter on the way in.
