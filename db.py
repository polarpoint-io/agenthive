"""
db.py - storage layer for AgentHive.

Two backends share one schema (see SCHEMA below):

- SqliteBackend: zero-dependency, one file. Still the default - good for a
  single team / single node running this on a laptop or one small VM.
- PostgresBackend: used automatically when DATABASE_URL is set (see
  config.py). Needed once multiple teams are writing concurrently at real
  volume - see ADR.md "Open questions". psycopg2 is only imported when this
  backend is actually selected, so a SQLite-only install never needs it.

The schema is written to be valid SQL in both databases (TEXT-typed
columns, app-generated ids, "CREATE TABLE/INDEX IF NOT EXISTS") so no
per-backend DDL branching is needed - this is the "the schema translates
directly" migration path the original ADR called out.
"""
import json
import governance
import sqlite3
import time
import uuid
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS teams (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    team_id TEXT NOT NULL REFERENCES teams(id),
    name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'member',
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    created_by TEXT,
    last_used_at TEXT,
    revoked_at TEXT,
    token_expires_at TEXT,
    azure_oid TEXT
);

CREATE INDEX IF NOT EXISTS idx_users_team ON users(team_id);

-- The unique index on users.azure_oid is NOT created here, deliberately -
-- see the "Only one AgentHive user per Azure AD object id" comment in
-- SqliteBackend/PostgresBackend.__init__ below for why it has to run
-- after the additive azure_oid migration instead of inline with the rest
-- of this schema.

CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,
    team_id TEXT NOT NULL REFERENCES teams(id),
    name TEXT NOT NULL,
    description TEXT,
    system_prompt TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    team_id TEXT NOT NULL REFERENCES teams(id),
    name TEXT NOT NULL,
    description TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS auto_approve_rules (
    id TEXT PRIMARY KEY,
    team_id TEXT NOT NULL REFERENCES teams(id),
    match_tag TEXT,
    match_agent_id TEXT,
    -- Auto-approve anything graded at least this well. A rule may use
    -- this alone (grade is its only condition) or alongside a tag or
    -- an agent, in which case every condition must hold.
    min_grade TEXT,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_rules_team ON auto_approve_rules(team_id, active);

CREATE TABLE IF NOT EXISTS memory_nodes (
    id TEXT PRIMARY KEY,
    team_id TEXT NOT NULL REFERENCES teams(id),
    agent_id TEXT REFERENCES agents(id),
    task_id TEXT REFERENCES tasks(id),
    tier TEXT NOT NULL DEFAULT 'L1',
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    tags TEXT NOT NULL DEFAULT '[]',
    links TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    reviewed_at TEXT,
    reviewed_by TEXT,
    reject_reason TEXT,
    auto_approved INTEGER NOT NULL DEFAULT 0,
    rule_id TEXT,
    -- How much use this note would be to an AGENT, graded at write time
    -- from the title and body alone (governance.usefulness). Stored
    -- rather than computed on read so the review queue can order by it
    -- without re-scoring the whole table on every page load. The live
    -- grade recombines this with corroboration, which changes after
    -- the write.
    usefulness_score INTEGER,
    usefulness_grade TEXT
);

CREATE INDEX IF NOT EXISTS idx_memory_team_status
    ON memory_nodes(team_id, status);
CREATE INDEX IF NOT EXISTS idx_memory_team_title
    ON memory_nodes(team_id, title);

-- One row per (retrieval, node) pair: which node a retrieve_context call
-- actually returned, to whom, and when. This is what lets the metrics
-- summary answer "is the graph being reused across team members" with a
-- number (distinct users per node) instead of an assertion. retrieval_id
-- groups the rows from one call so "total retrievals" is a COUNT(DISTINCT),
-- not a row count.
-- Mirror of auto_approve_rules, for the other direction. A separate
-- table rather than a `decision` column on that one: this schema has no
-- migration runner beyond a couple of hand-written ALTERs in
-- SqliteBackend, and CREATE TABLE IF NOT EXISTS is the only change that
-- applies cleanly to an existing database on BOTH backends.
CREATE TABLE IF NOT EXISTS auto_reject_rules (
    id TEXT PRIMARY KEY,
    team_id TEXT NOT NULL REFERENCES teams(id),
    match_tag TEXT,
    match_agent_id TEXT,
    reason TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);

-- A phrasing a human has mapped to a node, almost always while clearing
-- it off the gap list. This is the cheap approximation of semantic
-- search: no embeddings, no model, because a person did the matching
-- once and everybody gets the answer afterwards.
--
-- PK on (team_id, anchor_key) so one phrasing resolves to one node and
-- re-aliasing replaces rather than accumulating ambiguity.
CREATE TABLE IF NOT EXISTS anchor_aliases (
    team_id TEXT NOT NULL REFERENCES teams(id),
    anchor_key TEXT NOT NULL,
    anchor TEXT NOT NULL,
    node_id TEXT NOT NULL REFERENCES memory_nodes(id),
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (team_id, anchor_key)
);

-- What later sessions said about a node that already exists.
--
-- Tiers measure whether a note is READ. They say nothing about whether
-- it is still TRUE, so a wrong note people keep pulling up looks
-- healthy and gets promoted. This is the missing half: corroboration.
--
-- One verdict per (node, user), not per call. A single agent confirming
-- the same note fifty times across one afternoon is one person's
-- opinion fifty times; three different teammates is evidence. Same
-- reasoning as the tier rules counting distinct users rather than
-- repeat hits. An upsert, so changing your mind replaces rather than
-- accumulates both.
CREATE TABLE IF NOT EXISTS memory_feedback (
    node_id TEXT NOT NULL REFERENCES memory_nodes(id),
    user_id TEXT NOT NULL REFERENCES users(id),
    team_id TEXT NOT NULL REFERENCES teams(id),
    verdict TEXT NOT NULL,              -- confirmed | contradicted
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (node_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_feedback_team_verdict
    ON memory_feedback(team_id, verdict);

-- One row per agent session, so "did memory help?" becomes a question
-- the data can answer.
--
-- AgentHive had no concept of a session at all. Retrievals and writes
-- were independent events with no thread between them, which meant the
-- one comparison that matters - sessions that got memory against
-- sessions that did not - could not be computed from anything stored.
--
-- session_id comes from the caller and is opaque here. agenthive-mcp is
-- spawned once per session over stdio, so a value generated at import
-- is a session identifier without anyone having to invent one.
CREATE TABLE IF NOT EXISTS agent_sessions (
    session_id TEXT NOT NULL,
    team_id TEXT NOT NULL REFERENCES teams(id),
    user_id TEXT NOT NULL REFERENCES users(id),
    started_at TEXT NOT NULL,
    -- the retrieval side
    retrievals INTEGER NOT NULL DEFAULT 0,
    nodes_served INTEGER NOT NULL DEFAULT 0,
    tokens_served INTEGER NOT NULL DEFAULT 0,
    held_out INTEGER NOT NULL DEFAULT 0,
    -- the outcome side, all nullable: a session that never reports one
    -- is not a failure, it is an unknown, and the evidence endpoint
    -- counts it as such rather than quietly as a success
    outcome TEXT,
    turns INTEGER,
    logged_at TEXT,
    commit_sha TEXT,
    work_survived INTEGER,
    verified_at TEXT,
    PRIMARY KEY (team_id, session_id)
);

CREATE INDEX IF NOT EXISTS idx_sessions_team_outcome
    ON agent_sessions(team_id, outcome);

-- Measured usage, read from the harness's own trace files by the plugin.
--
-- Everything else in this schema is what AgentHive observed about
-- itself. This table is the opposite: the real numbers the provider
-- actually billed, read from the local transcript the runtime wrote,
-- and reported by a hook that has no stake in the answer. It exists
-- because a memory layer that scores its own savings against a
-- baseline it chose is not evidence, and the first honest question -
-- "what did sessions cost before any of this?" - could not previously
-- be answered at all.
--
-- Content-free by construction. Numbers, enums, model and runtime
-- identifiers only: no prompts, responses, tool arguments, paths, or
-- titles. The plugin enforces this on the way out and the endpoint
-- enforces it again on the way in.
CREATE TABLE IF NOT EXISTS session_usage (
    team_id TEXT NOT NULL REFERENCES teams(id),
    user_id TEXT NOT NULL REFERENCES users(id),
    session_id TEXT NOT NULL,
    runtime TEXT NOT NULL,            -- claude | codex | cursor
    model TEXT NOT NULL DEFAULT '',
    -- token counts by kind. Kept apart rather than summed because the
    -- price of a token depends entirely on which of these it was.
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    turns INTEGER NOT NULL DEFAULT 0,
    -- tool definitions present in the prompt vs ones actually called.
    -- Measured from the trace, so it sees definitions the hook never
    -- hears about - MCP servers and skills that loaded and never ran.
    tools_loaded INTEGER NOT NULL DEFAULT 0,
    tools_called INTEGER NOT NULL DEFAULT 0,
    tool_def_tokens INTEGER NOT NULL DEFAULT 0,
    -- did AgentHive touch this session at all? the control arm for
    -- every comparison this table makes possible
    agenthive_used INTEGER NOT NULL DEFAULT 0,
    held_out INTEGER NOT NULL DEFAULT 0,
    -- what kind of work, when the session said so. Free text from a
    -- reserved vocabulary, never inferred here.
    work_kind TEXT NOT NULL DEFAULT '',
    cost_usd REAL,                    -- NULL when the model is unpriced
    observed_at TEXT NOT NULL,
    PRIMARY KEY (team_id, session_id, runtime)
);

CREATE INDEX IF NOT EXISTS idx_session_usage_team_observed
    ON session_usage(team_id, observed_at);
CREATE INDEX IF NOT EXISTS idx_session_usage_team_kind
    ON session_usage(team_id, work_kind);

-- Which tools a team's sessions actually load and use.
--
-- Pooled across the team rather than kept per machine: five engineers'
-- evidence beats one engineer's, and a new joiner inherits the answer
-- instead of spending five sessions re-deriving it.
CREATE TABLE IF NOT EXISTS tool_usage (
    team_id TEXT NOT NULL REFERENCES teams(id),
    tool TEXT NOT NULL,
    user_id TEXT NOT NULL REFERENCES users(id),
    uses INTEGER NOT NULL DEFAULT 0,
    sessions INTEGER NOT NULL DEFAULT 0,
    last_seen_at TEXT NOT NULL,
    PRIMARY KEY (team_id, tool, user_id)
);

CREATE TABLE IF NOT EXISTS memory_access_log (
    id TEXT PRIMARY KEY,
    team_id TEXT NOT NULL REFERENCES teams(id),
    retrieval_id TEXT NOT NULL,
    node_id TEXT NOT NULL REFERENCES memory_nodes(id),
    user_id TEXT NOT NULL REFERENCES users(id),
    accessed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_access_team ON memory_access_log(team_id);
CREATE INDEX IF NOT EXISTS idx_access_node ON memory_access_log(node_id);

-- One row per (team, normalised anchor) that returned no approved note.
-- Aggregated on purpose: the review UI needs "what do people keep
-- missing" without a row per call, and the anchor text must not become
-- a Prometheus label. anchor_key is the trimmed lower-case anchor.
CREATE TABLE IF NOT EXISTS retrieval_misses (
    team_id TEXT NOT NULL REFERENCES teams(id),
    anchor_key TEXT NOT NULL,
    anchor TEXT NOT NULL,
    miss_count INTEGER NOT NULL,
    last_user_id TEXT NOT NULL REFERENCES users(id),
    last_missed_at TEXT NOT NULL,
    PRIMARY KEY (team_id, anchor_key)
);

CREATE INDEX IF NOT EXISTS idx_miss_team ON retrieval_misses(team_id, miss_count);

-- Short-lived, single-use: one row per in-flight Azure AD login attempt,
-- created at GET /auth/azure/login and deleted the moment GET
-- /auth/azure/callback consumes it (success or failure - never replayed).
-- The PKCE code_verifier lives here, server-side, rather than in the
-- browser - see oidc.py / config.py.
CREATE TABLE IF NOT EXISTS oidc_states (
    state TEXT PRIMARY KEY,
    code_verifier TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- A session minted by a successful Azure AD sign-in, bound to an existing
-- AgentHive user (see users.azure_oid). Functions exactly like the opaque
-- per-user token from an auth standpoint (see auth.py's user_by_token /
-- this file's session_by_token) but is short-lived on purpose - see
-- config.py's AGENTHIVE_AZURE_SESSION_TTL_SECONDS.
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id),
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
"""


def new_id() -> str:
    return uuid.uuid4().hex[:12]


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# An alias key is stored and looked up verbatim, so it cannot be
# truncated. Bounded instead, with a refusal rather than a silent cut.
MAX_ANCHOR_KEY = 500

# What a session may say about itself. "unknown" is explicit rather than
# implied by absence, so a caller can distinguish "did not finish" from
# "did not say".
SESSION_OUTCOMES = frozenset({"succeeded", "partial", "failed", "unknown"})


def _as_int(value) -> int:
    """Best-effort int, never an exception. A malformed count in a usage
    report becomes zero rather than rejecting the whole report: the rest
    of the numbers are still worth having."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _enum(value, allowed, default: str = "") -> str:
    """Value if it is one of `allowed`, else the default. Keeps an
    unexpected string out of a column other code branches on."""
    text = str(value or "").strip().lower()
    return text if text in allowed else default


def _median(values):
    """Median of a sorted sequence, or None when empty."""
    if not values:
        return None
    mid = len(values) // 2
    if len(values) % 2:
        return values[mid]
    return (values[mid - 1] + values[mid]) / 2


def _age_seconds(stamp: str) -> float:
    """Seconds between an ISO stamp written by now() and the present.

    now() emits a trailing "Z", which fromisoformat only parses from
    3.11 - the replace keeps this working on 3.10 too. Returns 0.0
    rather than raising on anything unparseable: a metric must never be
    the reason a request or a scrape fails."""
    import datetime

    try:
        parsed = datetime.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return (datetime.datetime.now(datetime.timezone.utc) - parsed).total_seconds()


def _token_expiry() -> str | None:
    """None if AGENTHIVE_TOKEN_TTL_SECONDS is unset/0 (tokens never expire
    on their own - see config.py), else an ISO-8601 UTC timestamp at least
    `token_ttl_seconds` from now. Same sortable string format as now(), so
    expiry is just a string comparison (see user_by_token) - no datetime
    parsing, no timezone-across-backends concerns.

    The ceiling matters. This format has whole-second precision and
    `now()` floors, so computing the expiry from the raw clock threw
    away the fractional part and shortened every token: issued at
    10.9s with a 2s TTL, the stamp floored to 12 and `now()` reached
    12 after only 1.1 seconds. A TTL could expire in as little as one
    second more than zero of its nominal value, at random, depending
    on where in the second it happened to be issued.

    Rounding the base up instead makes the TTL a floor rather than a
    coin flip: the token is good for at least `token_ttl_seconds` and
    at most one second longer. A lifetime guarantee that is sometimes
    half of what it says is the wrong way round for an auth token, and
    it made anything testing expiry timing flaky by construction.
    """
    import math

    from config import CONFIG

    if CONFIG.token_ttl_seconds and CONFIG.token_ttl_seconds > 0:
        base = math.ceil(time.time())
        return time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(base + CONFIG.token_ttl_seconds)
        )
    return None


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------

class SqliteBackend:
    paramstyle = "?"

    def __init__(self, path: str):
        self.path = path
        with self._conn() as conn:
            conn.executescript(SCHEMA)
            # Additive migration for databases created before token_expires_at
            # existed - CREATE TABLE IF NOT EXISTS above is a no-op against
            # them. Safe to run on every startup: SQLite has no "ADD COLUMN
            # IF NOT EXISTS", so the duplicate-column case is just ignored.
            try:
                conn.execute("ALTER TABLE users ADD COLUMN token_expires_at TEXT")
            except sqlite3.OperationalError:
                pass  # already has the column
            try:
                conn.execute("ALTER TABLE users ADD COLUMN azure_oid TEXT")
            except sqlite3.OperationalError:
                pass  # already has the column
            for column, kind in (("usefulness_score", "INTEGER"),
                                 ("usefulness_grade", "TEXT")):
                try:
                    conn.execute(
                        f"ALTER TABLE memory_nodes ADD COLUMN {column} {kind}")
                except sqlite3.OperationalError:
                    pass  # already has the column
            try:
                conn.execute(
                    "ALTER TABLE auto_approve_rules ADD COLUMN min_grade TEXT")
            except sqlite3.OperationalError:
                pass  # already has the column
                # Existing rows keep NULL rather than being back-filled
                # with a guess. An ungraded node is ungraded, and the
                # UI says so instead of showing it a fabricated E.
            # Only one AgentHive user per Azure AD object id - a partial
            # index (NULLs excluded) rather than a plain UNIQUE column
            # constraint, since most rows never get linked. Created here,
            # after the ALTER TABLE above, rather than inline in SCHEMA:
            # on a pre-existing database SCHEMA's own "CREATE TABLE IF NOT
            # EXISTS users" is a no-op (the table already exists without
            # this column), so an index on azure_oid would fail with "no
            # such column" if it ran before this migration added it.
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_azure_oid "
                "ON users(azure_oid) WHERE azure_oid IS NOT NULL"
            )

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def execute(self, sql: str, params: tuple = ()):
        with self._conn() as conn:
            conn.execute(sql, params)

    def query_one(self, sql: str, params: tuple = ()):
        with self._conn() as conn:
            row = conn.execute(sql, params).fetchone()
            return dict(row) if row else None

    def query_all(self, sql: str, params: tuple = ()):
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def healthcheck(self) -> bool:
        try:
            with self._conn() as conn:
                conn.execute("SELECT 1")
            return True
        except Exception:
            return False


class PostgresBackend:
    paramstyle = "%s"

    def __init__(self, database_url: str):
        try:
            import psycopg2
            import psycopg2.extras
        except ImportError as e:  # pragma: no cover
            raise RuntimeError(
                "DATABASE_URL points at Postgres but psycopg2 is not "
                "installed. `pip install psycopg2-binary` (see requirements.txt)."
            ) from e
        self._psycopg2 = psycopg2
        self._extras = psycopg2.extras
        self.database_url = database_url
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(SCHEMA)
                # Same additive migration as SqliteBackend - Postgres does
                # support IF NOT EXISTS here, so no try/except needed.
                cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS token_expires_at TEXT")
                cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS azure_oid TEXT")
                cur.execute("ALTER TABLE memory_nodes ADD COLUMN IF NOT EXISTS "
                            "usefulness_score INTEGER")
                cur.execute("ALTER TABLE memory_nodes ADD COLUMN IF NOT EXISTS "
                            "usefulness_grade TEXT")
                cur.execute("ALTER TABLE auto_approve_rules ADD COLUMN "
                            "IF NOT EXISTS min_grade TEXT")
                # See the matching comment in SqliteBackend.__init__ for
                # why this index is created here rather than inline in
                # SCHEMA.
                cur.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_azure_oid "
                    "ON users(azure_oid) WHERE azure_oid IS NOT NULL"
                )

    @contextmanager
    def _conn(self):
        conn = self._psycopg2.connect(self.database_url)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _to_pg(self, sql: str) -> str:
        # Our SQL never contains a literal "?" outside of placeholders, nor
        # a literal "%": psycopg2 reads it as a format directive. Pass LIKE
        # patterns as parameters.
        return sql.replace("?", "%s")

    def execute(self, sql: str, params: tuple = ()):
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(self._to_pg(sql), params)

    def query_one(self, sql: str, params: tuple = ()):
        with self._conn() as conn:
            with conn.cursor(cursor_factory=self._extras.RealDictCursor) as cur:
                cur.execute(self._to_pg(sql), params)
                row = cur.fetchone()
                return dict(row) if row else None

    def query_all(self, sql: str, params: tuple = ()):
        with self._conn() as conn:
            with conn.cursor(cursor_factory=self._extras.RealDictCursor) as cur:
                cur.execute(self._to_pg(sql), params)
                return [dict(r) for r in cur.fetchall()]

    def healthcheck(self) -> bool:
        try:
            with self._conn() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
            return True
        except Exception:
            return False


def make_backend(database_url: str = "", db_path: str = "agenthive.db"):
    if database_url and database_url.startswith(("postgres://", "postgresql://")):
        return PostgresBackend(database_url)
    return SqliteBackend(db_path)


# ---------------------------------------------------------------------------
# Store - the high-level API server.py talks to
# ---------------------------------------------------------------------------

class Store:
    def __init__(self, database_url: str = "", db_path: str = "agenthive.db", backend=None):
        self.backend = backend or make_backend(database_url, db_path)

    def healthcheck(self) -> bool:
        return self.backend.healthcheck()

    # ---- teams + bootstrap admin user ----

    def create_team(self, name: str, owner_name: str = "owner"):
        """Creates a team and its first user (role=admin). Returns
        (team_dict, user_dict_with_token). The token is only ever returned
        here and at explicit create/rotate calls - it is never stored or
        returned in plaintext again."""
        from auth import generate_token, hash_token

        team_id = new_id()
        self.backend.execute(
            "INSERT INTO teams (id, name, created_at) VALUES (?, ?, ?)",
            (team_id, name, now()),
        )
        token = generate_token()
        user_id = new_id()
        expires_at = _token_expiry()
        self.backend.execute(
            "INSERT INTO users (id, team_id, name, role, token_hash, created_at, created_by, token_expires_at) "
            "VALUES (?, ?, ?, 'admin', ?, ?, 'bootstrap', ?)",
            (user_id, team_id, owner_name, hash_token(token), now(), expires_at),
        )
        team = {"id": team_id, "name": name}
        user = {"id": user_id, "team_id": team_id, "name": owner_name,
                "role": "admin", "token": token, "token_expires_at": expires_at}
        return team, user

    def team_by_id(self, team_id: str):
        return self.backend.query_one("SELECT * FROM teams WHERE id = ?", (team_id,))

    # ---- users / auth ----

    def create_user(self, team_id: str, name: str, role: str, created_by: str):
        from auth import generate_token, hash_token

        if role not in ("admin", "member"):
            raise ValueError("role must be 'admin' or 'member'")
        token = generate_token()
        user_id = new_id()
        expires_at = _token_expiry()
        self.backend.execute(
            "INSERT INTO users (id, team_id, name, role, token_hash, created_at, created_by, token_expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (user_id, team_id, name, role, hash_token(token), now(), created_by, expires_at),
        )
        return {"id": user_id, "team_id": team_id, "name": name, "role": role,
                "token": token, "token_expires_at": expires_at}

    def list_users(self, team_id: str):
        rows = self.backend.query_all(
            "SELECT id, team_id, name, role, created_at, created_by, last_used_at, "
            "revoked_at, token_expires_at, azure_oid "
            "FROM users WHERE team_id = ? ORDER BY created_at",
            (team_id,),
        )
        return rows

    def get_user(self, user_id: str):
        row = self.backend.query_one(
            "SELECT id, team_id, name, role, created_at, created_by, last_used_at, "
            "revoked_at, token_expires_at, azure_oid "
            "FROM users WHERE id = ?",
            (user_id,),
        )
        return row

    def user_by_token(self, token: str):
        """Returns the active user matching this token, else None: not
        revoked, AND (no expiry set OR expiry is still in the future - see
        config.py's AGENTHIVE_TOKEN_TTL_SECONDS). An expired token fails
        auth exactly like a revoked one, on purpose - server.py doesn't
        need to know the difference, and not distinguishing the two in the
        response avoids leaking which case applies to an attacker probing
        a stolen token. Updates last_used_at on success. Constant-time-ish
        because we hash first and compare by unique index, not by
        scanning."""
        from auth import hash_token

        token_hash = hash_token(token)
        row = self.backend.query_one(
            "SELECT * FROM users WHERE token_hash = ? AND revoked_at IS NULL",
            (token_hash,),
        )
        if row and row["token_expires_at"] and row["token_expires_at"] <= now():
            return None
        if row:
            self.backend.execute(
                "UPDATE users SET last_used_at = ? WHERE id = ?", (now(), row["id"])
            )
        return row

    def rotate_user_token(self, user_id: str):
        from auth import generate_token, hash_token

        token = generate_token()
        expires_at = _token_expiry()
        self.backend.execute(
            "UPDATE users SET token_hash = ?, revoked_at = NULL, token_expires_at = ? WHERE id = ?",
            (hash_token(token), expires_at, user_id),
        )
        return token, expires_at

    def revoke_user(self, user_id: str):
        self.backend.execute(
            "UPDATE users SET revoked_at = ? WHERE id = ?", (now(), user_id)
        )

    # ---- Azure AD linking + sessions (see oidc.py / ADR.md "Authentication") ----

    def user_by_azure_oid(self, azure_oid: str):
        return self.backend.query_one(
            "SELECT * FROM users WHERE azure_oid = ? AND revoked_at IS NULL",
            (azure_oid,),
        )

    def link_azure_user(self, team_id: str, user_id: str, azure_oid: str):
        """Admin-only, explicit action - see ADR.md's "No auto-provisioning"
        reasoning. Raises ValueError if this Azure AD object id is already
        linked to a different user (the partial unique index on
        users.azure_oid enforces this at the DB level; both backends raise
        their own integrity-error type here, so we catch broadly)."""
        target = self.get_user(user_id)
        if not target or target["team_id"] != team_id:
            raise ValueError("user not found for this team")
        try:
            self.backend.execute(
                "UPDATE users SET azure_oid = ? WHERE id = ?", (azure_oid, user_id)
            )
        except Exception as e:
            raise ValueError(
                "this Azure AD account is already linked to a different user"
            ) from e

    def unlink_azure_user(self, team_id: str, user_id: str):
        target = self.get_user(user_id)
        if not target or target["team_id"] != team_id:
            raise ValueError("user not found for this team")
        self.backend.execute(
            "UPDATE users SET azure_oid = NULL WHERE id = ?", (user_id,)
        )

    def create_oidc_state(self, state: str, code_verifier: str):
        """One row per in-flight Azure AD login attempt - see
        oidc_states in db.py's SCHEMA."""
        self.backend.execute(
            "INSERT INTO oidc_states (state, code_verifier, created_at) VALUES (?, ?, ?)",
            (state, code_verifier, now()),
        )

    def consume_oidc_state(self, state: str, max_age_seconds: int = 600):
        """Single-use: the row is deleted whether or not it was found or
        still fresh, so a state value is never usable twice (replay
        protection) - only the first callback with a given state can
        possibly succeed. Returns the code_verifier, or None if the state
        is unknown or older than max_age_seconds (an abandoned/expired
        login attempt)."""
        row = self.backend.query_one(
            "SELECT * FROM oidc_states WHERE state = ?", (state,)
        )
        if not row:
            return None
        self.backend.execute("DELETE FROM oidc_states WHERE state = ?", (state,))
        cutoff = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - max_age_seconds)
        )
        if row["created_at"] < cutoff:
            return None
        return row["code_verifier"]

    def create_session(self, user_id: str):
        """Mints a session token for a human who just signed in via Azure
        AD - functions exactly like a personal API token from server.py's
        point of view (see session_by_token) but expires automatically
        after CONFIG.oidc_session_ttl_seconds, unlike an agent's token.
        Returns (token, expires_at)."""
        from auth import generate_token, hash_token
        from config import CONFIG

        token = generate_token()
        session_id = new_id()
        expires_at = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ",
            time.gmtime(time.time() + CONFIG.oidc_session_ttl_seconds),
        )
        self.backend.execute(
            "INSERT INTO sessions (id, user_id, token_hash, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (session_id, user_id, hash_token(token), now(), expires_at),
        )
        return token, expires_at

    def session_by_token(self, token: str):
        """Returns the active user dict for a session token, or None - same
        shape/contract as user_by_token, so server.py's _authenticate can
        try both without caring which one matched. An expired session
        fails exactly like a missing one (see user_by_token's docstring
        for the same not-leaking-which-case reasoning)."""
        from auth import hash_token

        token_hash = hash_token(token)
        row = self.backend.query_one(
            "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token_hash = ? AND s.expires_at > ? AND u.revoked_at IS NULL",
            (token_hash, now()),
        )
        if row:
            self.backend.execute(
                "UPDATE users SET last_used_at = ? WHERE id = ?", (now(), row["id"])
            )
        return row

    # ---- agents ----

    def create_agent(self, team_id: str, name: str, description: str = "",
                      system_prompt: str = "") -> dict:
        agent_id = new_id()
        self.backend.execute(
            "INSERT INTO agents (id, team_id, name, description, system_prompt, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (agent_id, team_id, name, description, system_prompt, now()),
        )
        return {"id": agent_id, "team_id": team_id, "name": name,
                "description": description, "system_prompt": system_prompt}

    def list_agents(self, team_id: str):
        return self.backend.query_all(
            "SELECT * FROM agents WHERE team_id = ? ORDER BY created_at", (team_id,)
        )

    # ---- tasks ----

    def create_task(self, team_id: str, name: str, description: str = "") -> dict:
        task_id = new_id()
        self.backend.execute(
            "INSERT INTO tasks (id, team_id, name, description, status, created_at) "
            "VALUES (?, ?, ?, ?, 'open', ?)",
            (task_id, team_id, name, description, now()),
        )
        return {"id": task_id, "team_id": team_id, "name": name, "description": description}

    def list_tasks(self, team_id: str):
        return self.backend.query_all(
            "SELECT * FROM tasks WHERE team_id = ? ORDER BY created_at", (team_id,)
        )

    # ---- auto-approve rules ----

    #: Grades a rule may require. "A" is deliberately absent: it needs
    #: corroboration from a later session, which a note being written
    #: cannot have, so a rule asking for it would never fire. A rule
    #: that can never fire is a bug, and a silent one - the queue keeps
    #: filling while somebody believes it is being drained.
    AUTO_APPROVE_GRADES = ("B", "C", "D")

    def create_auto_approve_rule(self, team_id: str, created_by: str,
                                  match_tag: str = None,
                                  match_agent_id: str = None,
                                  min_grade: str = None) -> dict:
        min_grade = (min_grade or "").strip().upper() or None
        if not match_tag and not match_agent_id and not min_grade:
            raise ValueError("rule needs match_tag, match_agent_id or min_grade")
        if min_grade and min_grade not in self.AUTO_APPROVE_GRADES:
            if min_grade == "A":
                raise ValueError(
                    "grade A needs corroboration from a later session, which "
                    "a note being written cannot have, so this rule would "
                    "never fire. Use B for 'well formed', and let A stay the "
                    "mark of something confirmed in practice.")
            raise ValueError("min_grade must be one of "
                             + ", ".join(self.AUTO_APPROVE_GRADES))
        rule_id = new_id()
        self.backend.execute(
            "INSERT INTO auto_approve_rules "
            "(id, team_id, match_tag, match_agent_id, min_grade, created_by, "
            " created_at, active) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
            (rule_id, team_id, match_tag, match_agent_id, min_grade,
             created_by, now()),
        )
        return self.backend.query_one(
            "SELECT * FROM auto_approve_rules WHERE id = ?", (rule_id,)
        )

    def list_auto_approve_rules(self, team_id: str, active_only: bool = True):
        if active_only:
            return self.backend.query_all(
                "SELECT * FROM auto_approve_rules WHERE team_id = ? AND active = 1 "
                "ORDER BY created_at",
                (team_id,),
            )
        return self.backend.query_all(
            "SELECT * FROM auto_approve_rules WHERE team_id = ? ORDER BY created_at",
            (team_id,),
        )

    def deactivate_auto_approve_rule(self, team_id: str, rule_id: str):
        self.backend.execute(
            "UPDATE auto_approve_rules SET active = 0 WHERE id = ? AND team_id = ?",
            (rule_id, team_id),
        )

    def create_auto_reject_rule(self, team_id: str, created_by: str,
                                 match_tag: str = None, match_agent_id: str = None,
                                 reason: str = "") -> dict:
        if not match_tag and not match_agent_id:
            raise ValueError("an auto-reject rule needs match_tag or match_agent_id")
        rule_id = new_id()
        self.backend.execute(
            "INSERT INTO auto_reject_rules "
            "(id, team_id, match_tag, match_agent_id, reason, created_by, created_at, active) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
            (rule_id, team_id, match_tag, match_agent_id, reason or "", created_by, now()),
        )
        return self.get_auto_reject_rule(rule_id)

    def get_auto_reject_rule(self, rule_id: str):
        row = self.backend.query_one("SELECT * FROM auto_reject_rules WHERE id = ?", (rule_id,))
        return dict(row) if row else None

    def list_auto_reject_rules(self, team_id: str, active_only: bool = True):
        sql = "SELECT * FROM auto_reject_rules WHERE team_id = ?"
        if active_only:
            sql += " AND active = 1"
        return [dict(r) for r in self.backend.query_all(sql + " ORDER BY created_at", (team_id,))]

    def deactivate_auto_reject_rule(self, team_id: str, rule_id: str) -> None:
        self.backend.execute(
            "UPDATE auto_reject_rules SET active = 0 WHERE id = ? AND team_id = ?",
            (rule_id, team_id),
        )

    def find_matching_reject_rule(self, team_id: str, tags, agent_id):
        tags = {str(t).strip().lower() for t in (tags or [])}
        for rule in self.list_auto_reject_rules(team_id):
            if rule["match_tag"] and str(rule["match_tag"]).strip().lower() in tags:
                return rule
            if rule["match_agent_id"] and rule["match_agent_id"] == agent_id:
                return rule
        return None

    def find_approved_duplicate(self, team_id: str, title: str, body: str):
        """An approved node with identical title AND body.

        Narrowed in SQL, decided in Python. The first version loaded and
        normalised EVERY approved node on EVERY write, which is an O(n)
        scan with full body hydration on the hot write path - it roughly
        doubled the test suite's runtime before anybody noticed, and on a
        real graph it would have been far worse.

        SQL only filters by normalised title, which it can do exactly:
        governance normalises a title with .strip().lower(), and
        LOWER(TRIM(title)) is the same operation on both backends. The
        authoritative comparison, including the body's whitespace
        collapsing, still happens in Python against the handful of rows
        that survive - so the two cannot drift apart on the part that is
        actually subtle.

        idx_memory_team_title already covers (team_id, title), so this is
        an index lookup rather than the scan it replaced."""
        title_key = (title or "").strip().lower()
        if not title_key:
            return None

        rows = self.backend.query_all(
            "SELECT * FROM memory_nodes "
            "WHERE team_id = ? AND status = 'approved' AND LOWER(TRIM(title)) = ?",
            (team_id, title_key),
        )
        key = governance.normalise_for_duplicate(title, body)
        for row in rows:
            node = _row_to_node(row)
            if governance.normalise_for_duplicate(node["title"], node["body"]) == key:
                return node
        return None

    def find_matching_rule(self, team_id: str, tags, agent_id, grade: str = ""):
        """The first active rule whose conditions all hold.

        Conditions are ANDed, not ORed: a rule saying "tag postgres,
        grade B or better" means both. The alternative would make
        adding a condition widen a rule instead of narrowing it, which
        is the opposite of what anybody writing one expects.

        Reserved tags are checked before this is ever called, so no
        grade is high enough to auto-approve a security_alert.
        """
        tags = set(tags or [])
        for rule in self.list_auto_approve_rules(team_id, active_only=True):
            conditions = []
            if rule["match_tag"]:
                conditions.append(rule["match_tag"] in tags)
            if rule["match_agent_id"]:
                conditions.append(rule["match_agent_id"] == agent_id)
            threshold = _rule_min_grade(rule)
            if threshold:
                conditions.append(_grade_at_least(grade, threshold))
            if conditions and all(conditions):
                return rule
        return None

    # ---- memory nodes ----

    def create_memory(self, team_id: str, title: str, body: str,
                       agent_id: str = None, task_id: str = None,
                       tier: str = "L1", tags=None, links=None) -> dict:
        node_id = new_id()
        tags = tags or []
        links_list = links or []

        # Graded before the automatic decision below, so an auto-approve
        # rule cannot wave through a note nothing could ever use. The
        # grade does not block the write - body quality is a judgement,
        # and refusing one over a missing backtick would lose real
        # knowledge - but it is recorded, surfaced in review and
        # orderable, which is what makes a bad note cheap to spot.
        graded = governance.usefulness(title, body, tags)

        # ---- the automatic decision, in strict precedence order ----
        #
        # 1. A reserved tag outranks everything. security_alert and
        #    sensitive reach a human whichever way automation would have
        #    sent them: auto-approving one hides it, auto-rejecting one
        #    discards it, and both beat a slow queue only in the sense
        #    that nobody notices.
        # 2. Rejection beats approval when both match. That is a config
        #    error either way, and resolving it toward "does not enter
        #    the graph" is the conservative reading.
        # 3. Deterministic checks (duplicate, trivial) before rules, so a
        #    redundant node is rejected for the reason that is actually
        #    true rather than whichever rule happened to catch it.
        #
        # Checked here rather than inside the matchers so a rule that
        # matched on agent_id is caught too - a tag-only check inside
        # find_matching_rule would have waved that through.
        from config import CONFIG

        self.last_auto_approve_blocked = False
        self.last_auto_reject_reason = None
        human_only = governance.needs_human(tags)

        reject_reason = None
        if not human_only:
            if CONFIG.auto_reject_duplicates:
                duplicate = self.find_approved_duplicate(team_id, title, body)
                if duplicate is not None:
                    reject_reason = f"auto: identical to approved node {duplicate['id']}"
            if reject_reason is None and governance.trivial_body(
                    body, CONFIG.auto_reject_body_under):
                reject_reason = (
                    f"auto: body under {CONFIG.auto_reject_body_under} characters")
            if reject_reason is None:
                reject_rule = self.find_matching_reject_rule(team_id, tags, agent_id)
                if reject_rule is not None:
                    detail = reject_rule["reason"] or "matched an auto-reject rule"
                    reject_reason = f"auto-reject:{reject_rule['id']} {detail}"

        rule = None
        if reject_reason is None:
            rule = self.find_matching_rule(team_id, tags, agent_id,
                                           grade=graded["grade"])
            if rule is not None and human_only:
                rule = None
                self.last_auto_approve_blocked = True

        if reject_reason is not None:
            self.last_auto_reject_reason = reject_reason
            status = "rejected"
            reviewed_at = now()
            reviewed_by = "auto"
        else:
            status = "approved" if rule else "pending"
            reviewed_at = now() if rule else None
            reviewed_by = f"auto-approve:{rule['id']}" if rule else None

        self.backend.execute(
            "INSERT INTO memory_nodes "
            "(id, team_id, agent_id, task_id, tier, title, body, tags, links, status, "
            " created_at, reviewed_at, reviewed_by, auto_approved, rule_id, reject_reason, "
            " usefulness_score, usefulness_grade) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (node_id, team_id, agent_id, task_id, tier, title, body,
             json.dumps(tags), json.dumps(links_list), status,
             now(), reviewed_at, reviewed_by,
             1 if rule else 0, rule["id"] if rule else None,
             reject_reason or "",
             graded["score"], graded["grade"]),
        )
        return self.get_memory(node_id)

    def get_memory(self, node_id: str):
        row = self.backend.query_one("SELECT * FROM memory_nodes WHERE id = ?", (node_id,))
        return _row_to_node(row) if row else None

    def list_pending(self, team_id: str, order: str = "created"):
        """Everything waiting on a human.

        `order="usefulness"` puts the notes worth approving at the top
        and the ones worth rejecting at the bottom, which is the order
        a queue is actually worked in: the obvious yeses and the
        obvious noes are both fast, and the middle is where the
        thinking goes. NULL scores (written before grading existed)
        sort with the middle rather than the bottom, because ungraded
        is not the same as bad.
        """
        clause = "ORDER BY created_at"
        if order == "usefulness":
            clause = ("ORDER BY COALESCE(usefulness_score, 55) DESC, "
                      "created_at ASC")
        rows = self.backend.query_all(
            "SELECT * FROM memory_nodes WHERE team_id = ? AND status = 'pending' "
            + clause,
            (team_id,),
        )
        return [_row_to_node(r) for r in rows]

    def live_usefulness(self, node: dict) -> dict:
        """The grade as it stands now, corroboration included.

        The stored score is what the note looked like when it was
        written. This re-runs it with the verdicts later sessions
        actually recorded, which is the only part that can move after
        the write - and the part that carries a note to an A or drags a
        contradicted one down.
        """
        counts = self.backend.query_all(
            "SELECT verdict, COUNT(*) AS n FROM memory_feedback "
            "WHERE node_id = ? GROUP BY verdict",
            (node["id"],),
        )
        tally = {r["verdict"]: int(r["n"]) for r in counts}
        return governance.usefulness(
            node.get("title", ""), node.get("body", ""), node.get("tags"),
            confirmations=tally.get("confirmed", 0),
            contradictions=tally.get("contradicted", 0))

    def global_usefulness_histogram(self) -> dict:
        """The same histogram across every team, for the /metrics gauge.

        No team label: unbounded label cardinality is how a metrics
        endpoint turns into a memory leak. Per-team detail lives on the
        team's own endpoint.
        """
        rows = self.backend.query_all(
            "SELECT usefulness_grade AS grade, COUNT(*) AS n "
            "FROM memory_nodes WHERE status = 'approved' "
            "GROUP BY usefulness_grade", ())
        out = {letter: 0 for _, letter, _ in governance.GRADES}
        out["ungraded"] = 0
        for row in rows:
            key = row["grade"] if row["grade"] in out else "ungraded"
            out[key] += int(row["n"])
        return out

    def usefulness_histogram(self, team_id: str) -> dict:
        """How many approved notes sit at each grade.

        The answer to "is this graph worth anything", in five numbers.
        """
        rows = self.backend.query_all(
            "SELECT usefulness_grade AS grade, COUNT(*) AS n "
            "FROM memory_nodes WHERE team_id = ? AND status = 'approved' "
            "GROUP BY usefulness_grade",
            (team_id,),
        )
        out = {letter: 0 for _, letter, _ in governance.GRADES}
        out["ungraded"] = 0
        for row in rows:
            key = row["grade"] if row["grade"] in out else "ungraded"
            out[key] += int(row["n"])
        return out

    def review_many(self, team_id: str, node_ids, approve: bool,
                     reviewed_by: str, reason: str = "") -> dict:
        """Decide a batch in one statement.

        A reviewer clearing forty obvious rejects should not pay forty
        round trips, and forty separate decisions is also forty chances
        to lose their place in the list.

        Scoped to the team in the WHERE clause, not checked first and
        updated after: a node id from another team simply matches
        nothing, so a crafted batch cannot reach across teams even if
        the handler above were wrong. Ids already reviewed are skipped
        for the same reason - the clause requires 'pending' - so a
        double-submit decides nothing twice.
        """
        ids = [str(i) for i in node_ids if i][:200]
        if not ids:
            return {"decided": 0, "ids": []}
        status = "approved" if approve else "rejected"
        placeholders = ",".join("?" for _ in ids)

        # Which of these are actually still pending, read BEFORE the
        # update. Counting rows in the target status afterwards looked
        # equivalent and was not: it also counts ids that were already
        # approved, so a double-submit reported deciding everything a
        # second time. `decided` has to mean "what this call changed",
        # or the undo offered next to it is undoing the wrong set.
        targets = [r["id"] for r in self.backend.query_all(
            f"SELECT id FROM memory_nodes WHERE team_id = ? "
            f"AND status = 'pending' AND id IN ({placeholders})",
            (team_id, *ids))]
        if not targets:
            return {"decided": 0, "ids": [], "status": status}

        marks = ",".join("?" for _ in targets)
        self.backend.execute(
            f"UPDATE memory_nodes SET status = ?, reviewed_at = ?, "
            f"reviewed_by = ?, reject_reason = ? "
            f"WHERE team_id = ? AND status = 'pending' AND id IN ({marks})",
            (status, now(), reviewed_by, reason, team_id, *targets),
        )
        return {"decided": len(targets), "ids": targets, "status": status}

    def unreview(self, team_id: str, node_id: str) -> dict | None:
        """Put a decided node back in the queue.

        Undo, and the reason bulk actions are safe to offer at all. A
        reviewer who approves forty things and then spots one that
        should not have gone through needs a way back that is not a
        database console.

        Only reverses a decision - it never deletes, and it never
        touches a node that was auto-approved by a rule, because that
        would silently re-queue something a rule will approve again on
        the next write.
        """
        node = self.get_memory(node_id)
        if not node or node["team_id"] != team_id:
            return None
        if node["status"] == "pending":
            return node
        if node.get("auto_approved"):
            raise ValueError(
                "this was approved by an auto-approve rule, not by a person. "
                "Delete or narrow the rule instead, or it will approve the "
                "same thing again on the next write.")
        self.backend.execute(
            "UPDATE memory_nodes SET status = 'pending', reviewed_at = NULL, "
            "reviewed_by = NULL, reject_reason = '' WHERE id = ?",
            (node_id,),
        )
        return self.get_memory(node_id)

    def review(self, node_id: str, approve: bool, reviewed_by: str, reason: str = ""):
        """A person rules on a node.

        Approving clears `auto_approved`, which matters in two places
        that are easy to miss. A fact a rule approved is never served
        (the facts endpoint refuses them), and a rule-approved note
        ranks below a human-approved one in retrieval. Without this,
        an admin approving such a node got a success response and no
        change in behaviour: the fact stayed unserved and the note
        stayed ranked low, with nothing to say why.

        `rule_id` is kept, so the trail still shows which rule let it
        in originally. What changes is who vouches for it now.
        """
        status = "approved" if approve else "rejected"
        # Only an approval changes who vouches for it. A rejection must
        # leave auto_approved exactly as it was - writing a 1 there on
        # every human rejection would invent a rule that never existed.
        clear_auto = ", auto_approved = 0" if approve else ""
        self.backend.execute(
            "UPDATE memory_nodes SET status = ?, reviewed_at = ?, reviewed_by = ?, "
            f"reject_reason = ?{clear_auto} WHERE id = ?",
            (status, now(), reviewed_by, reason, node_id),
        )
        node = self.get_memory(node_id)
        if node:
            node["review_latency_seconds"] = _age_seconds(node.get("created_at"))
        return node

    def list_rejected(self, team_id: str, limit: int = 200):
        """Rejected nodes, newest first, with the reason.

        Without this, "an auto-rejected node is recoverable, an admin can
        still approve it" is a claim with no way to act on it - the node
        is invisible to retrieval and absent from the pending queue, so
        nothing in the product can show it to anyone. Recoverability you
        cannot reach is deletion with extra steps."""
        rows = self.backend.query_all(
            "SELECT * FROM memory_nodes WHERE team_id = ? AND status = 'rejected' "
            "ORDER BY reviewed_at DESC LIMIT ?",
            (team_id, limit),
        )
        return [_row_to_node(r) for r in rows]

    def approved_nodes(self, team_id: str):
        rows = self.backend.query_all(
            "SELECT * FROM memory_nodes WHERE team_id = ? AND status = 'approved'",
            (team_id,),
        )
        return [_row_to_node(r) for r in rows]

    # ---- access logging + metrics ----

    def record_access(self, team_id: str, node_ids, user_id: str) -> str:
        """Logs one retrieval touching `node_ids`, all under one
        retrieval_id so downstream queries can COUNT(DISTINCT retrieval_id)
        for 'how many retrievals' instead of 'how many node rows'."""
        retrieval_id = new_id()
        ts = now()
        for node_id in node_ids:
            self.backend.execute(
                "INSERT INTO memory_access_log (id, team_id, retrieval_id, node_id, user_id, accessed_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (new_id(), team_id, retrieval_id, node_id, user_id, ts),
            )
        return retrieval_id

    def record_retrieval_miss(self, team_id: str, anchor: str, user_id: str) -> None:
        """Count one empty retrieve_context for this anchor. Repeated
        misses of the same phrase (ignoring case and surrounding space)
        increment one row so the review UI can show what to title next."""
        from retrieval import slug

        key = slug(anchor)
        display = anchor.strip()
        if not key:
            return
        self.backend.execute(
            "INSERT INTO retrieval_misses "
            "(team_id, anchor_key, anchor, miss_count, last_user_id, last_missed_at) "
            "VALUES (?, ?, ?, 1, ?, ?) "
            "ON CONFLICT (team_id, anchor_key) DO UPDATE SET "
            "miss_count = retrieval_misses.miss_count + 1, "
            "anchor = excluded.anchor, "
            "last_user_id = excluded.last_user_id, "
            "last_missed_at = excluded.last_missed_at",
            (team_id, key, display, user_id, now()),
        )

    # ---- anchor aliases ----

    def create_alias(self, team_id: str, anchor: str, node_id: str,
                      created_by: str) -> dict:
        """Map a phrasing to a node. Upsert, because re-aliasing is a
        correction rather than a second opinion.

        The key is stored WHOLE. It used to be truncated to 200
        characters while retrieval looked up the full slug, so any longer
        phrase was accepted and then never resolved - and two different
        phrases sharing a 200-character prefix silently overwrote each
        other. Storage and lookup have to agree exactly or the feature
        fails in the one case nobody tests by hand.

        Over-long anchors are now refused rather than quietly cut down:
        an explicit error is better than an alias that looks saved and
        never fires."""
        from retrieval import slug

        key = slug(anchor)
        if not key:
            raise ValueError("anchor must contain something to match on")
        if len(key) > MAX_ANCHOR_KEY:
            raise ValueError(
                f"anchor is {len(key)} characters; the limit is {MAX_ANCHOR_KEY}. "
                "An anchor this long is a paragraph, not a phrasing - alias the "
                "phrase people actually search for.")

        node = self.get_memory(node_id)
        if not node or node["team_id"] != team_id:
            # Same shape as every other cross-team read here: an id from
            # elsewhere is simply not found, with no way to tell that
            # apart from a typo.
            raise ValueError("node not found in this team")
        if node["status"] != "approved":
            raise ValueError(
                "can only alias to an approved node - a pending one is "
                "invisible to retrieval, so the alias would resolve to nothing")

        self.backend.execute(
            "INSERT INTO anchor_aliases "
            "(team_id, anchor_key, anchor, node_id, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (team_id, anchor_key) DO UPDATE SET "
            "node_id = excluded.node_id, anchor = excluded.anchor, "
            "created_by = excluded.created_by, created_at = excluded.created_at",
            (team_id, key, anchor.strip()[:200], node_id, created_by, now()),
        )
        return self.get_alias(team_id, key)

    def get_alias(self, team_id: str, anchor_key: str):
        row = self.backend.query_one(
            "SELECT * FROM anchor_aliases WHERE team_id = ? AND anchor_key = ?",
            (team_id, anchor_key),
        )
        return dict(row) if row else None

    def list_aliases(self, team_id: str):
        """Aliases with the title each one points at, so the review UI can
        show what it means rather than an opaque id."""
        rows = self.backend.query_all(
            "SELECT a.*, n.title as node_title, n.status as node_status "
            "FROM anchor_aliases a JOIN memory_nodes n ON n.id = a.node_id "
            "WHERE a.team_id = ? ORDER BY a.created_at DESC",
            (team_id,),
        )
        return [dict(r) for r in rows]

    def alias_map(self, team_id: str) -> dict:
        """{anchor_key: node_id} for the retrieval path. One small query
        per uncached retrieval; the table has one row per phrasing a human
        has bothered to record, so it stays small by construction."""
        rows = self.backend.query_all(
            "SELECT anchor_key, node_id FROM anchor_aliases WHERE team_id = ?",
            (team_id,),
        )
        return {r["anchor_key"]: r["node_id"] for r in rows}

    def delete_alias(self, team_id: str, anchor_key: str) -> None:
        self.backend.execute(
            "DELETE FROM anchor_aliases WHERE team_id = ? AND anchor_key = ?",
            (team_id, anchor_key),
        )

    def global_alias_count(self) -> int:
        row = self.backend.query_one("SELECT COUNT(*) as n FROM anchor_aliases")
        return row["n"] if row else 0

    def list_env_facts(self, team_id: str, limit: int = 25):
        """Short, approved facts about how this repository works.

        Injected into every session for this team without an anchor,
        which puts this block in the provider's **prompt-cache prefix**.
        That makes ordering a cost decision, not a presentation one.

        Corroboration decides MEMBERSHIP: a fact three people have
        confirmed earns one of the limited slots ahead of one nobody has
        touched. It deliberately does NOT decide ORDER. Sorting the
        output by a live counter meant that every confirmation anyone
        recorded reshuffled the block, changed the prefix, and
        invalidated the cache for every session that followed - paying
        a cache write at roughly 1.25x fresh input to reorder text whose
        content had not changed. Membership is ranked; output is sorted
        by creation, which only changes when a fact is actually added,
        removed, approved or contradicted.

        Contradicted facts are excluded entirely - an unconditionally
        injected falsehood is the worst thing this system can do.
        """
        rows = self.backend.query_all(
            "SELECT n.id, n.title, n.body, n.created_at, "
            "       (SELECT COUNT(*) FROM memory_feedback f "
            "         WHERE f.node_id = n.id AND f.verdict = 'confirmed') as confirmations "
            "FROM memory_nodes n "
            "WHERE n.team_id = ? AND n.status = 'approved' "
            "  AND n.tags LIKE ? "
            # Belt and braces with governance.NEVER_AUTO_APPROVE, which
            # already stops a rule approving a fact. This path is the one
            # with unlimited blast radius - every session, unasked - so it
            # refuses to serve anything a person did not personally
            # approve, whatever some future rule decides it is allowed to
            # wave through.
            "  AND n.auto_approved = 0 "
            "  AND NOT EXISTS (SELECT 1 FROM memory_feedback f "
            "                   WHERE f.node_id = n.id AND f.verdict = 'contradicted') "
            "ORDER BY confirmations DESC, n.created_at ASC LIMIT ?",
            (team_id, "%env-fact%", limit),
        )
        chosen = [dict(r) for r in rows]
        # Stable output order. created_at is not unique under a coarse
        # clock, so id breaks ties and keeps this total.
        chosen.sort(key=lambda r: (r.get("created_at") or "", r.get("id") or ""))
        return chosen

    @staticmethod
    def facts_fingerprint(facts) -> str:
        """A short digest of the fact block exactly as it will be rendered.

        Published so a caller can tell a real change from a reshuffle,
        and so the server can count how often the cached prefix was
        genuinely invalidated. Covers id and body only: a title change
        that does not reach the rendered block must not read as a
        cache-invalidating edit.
        """
        import hashlib

        h = hashlib.sha256()
        for fact in facts:
            h.update((fact.get("id") or "").encode())
            h.update(b"\x00")
            h.update(" ".join((fact.get("body") or "").split()).encode())
            h.update(b"\x1e")
        return h.hexdigest()[:16]

    #: Used when a team has reported too few sessions to have a median.
    #: Deliberately not 1: assuming a preamble is paid for once is the
    #: error this whole path exists to correct, so the fallback errs
    #: toward the cost being real.
    DEFAULT_ASSUMED_TURNS = 8

    def median_session_turns(self, team_id: str, minimum_samples: int = 5) -> int:
        """Median turns per session for this team, from reported sessions.

        The multiplier on every token injected into a session prefix.
        Median rather than mean because one 400-turn session should not
        decide what a typical preamble is assumed to cost.

        Below `minimum_samples` the answer is a default rather than a
        number computed from two data points and presented as if it
        meant something.
        """
        rows = self.backend.query_all(
            "SELECT turns FROM agent_sessions "
            "WHERE team_id = ? AND turns IS NOT NULL AND turns > 0 "
            "ORDER BY turns ASC",
            (team_id,),
        )
        values = [int(r["turns"]) for r in rows]
        if len(values) < minimum_samples:
            return self.DEFAULT_ASSUMED_TURNS
        mid = len(values) // 2
        if len(values) % 2:
            return values[mid]
        return (values[mid - 1] + values[mid]) // 2 or 1

    # ---- measured usage, read from the harness's own traces ----

    #: Fields a usage report may carry. Anything else is dropped rather
    #: than stored, so a future plugin version cannot quietly introduce
    #: a field nobody reviewed into a content-free table.
    USAGE_COUNTS = (
        "input_tokens", "output_tokens", "cache_write_tokens",
        "cache_read_tokens", "turns", "tools_loaded", "tools_called",
        "tool_def_tokens",
    )

    def record_session_usage(self, team_id: str, user_id: str, report: dict) -> dict:
        """Store one session's measured usage, replacing any earlier report.

        Replace rather than accumulate: the plugin re-reads the whole
        trace each time, so the newest report is the complete one.
        Adding them would double-count a session reported twice, which
        is the normal case for a session still running.

        Costs are priced here, on the server, rather than trusted from
        the client - a number a laptop computed is a number a laptop
        can get wrong, and the catalogue lives here anyway.
        """
        import pricing

        clean = {k: max(0, _as_int(report.get(k))) for k in self.USAGE_COUNTS}
        runtime = _enum(report.get("runtime"), ("claude", "codex", "cursor"), "")
        if not runtime:
            raise ValueError("runtime must be one of claude, codex, cursor")
        session_id = str(report.get("session_id") or "").strip()[:128]
        if not session_id:
            raise ValueError("session_id is required")
        model = str(report.get("model") or "").strip()[:120]
        work_kind = str(report.get("work_kind") or "").strip().lower()[:40]

        cost = pricing.cost_usd(
            {
                "input": clean["input_tokens"],
                "output": clean["output_tokens"],
                "cache_write": clean["cache_write_tokens"],
                "cache_read": clean["cache_read_tokens"],
            },
            model,
        ) if model else None

        self.backend.execute(
            "INSERT INTO session_usage "
            "(team_id, user_id, session_id, runtime, model, input_tokens, "
            " output_tokens, cache_write_tokens, cache_read_tokens, turns, "
            " tools_loaded, tools_called, tool_def_tokens, agenthive_used, "
            " held_out, work_kind, cost_usd, observed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(team_id, session_id, runtime) DO UPDATE SET "
            "  user_id = excluded.user_id, model = excluded.model, "
            "  input_tokens = excluded.input_tokens, "
            "  output_tokens = excluded.output_tokens, "
            "  cache_write_tokens = excluded.cache_write_tokens, "
            "  cache_read_tokens = excluded.cache_read_tokens, "
            "  turns = excluded.turns, tools_loaded = excluded.tools_loaded, "
            "  tools_called = excluded.tools_called, "
            "  tool_def_tokens = excluded.tool_def_tokens, "
            "  agenthive_used = excluded.agenthive_used, "
            "  held_out = excluded.held_out, work_kind = excluded.work_kind, "
            "  cost_usd = excluded.cost_usd, observed_at = excluded.observed_at",
            (team_id, user_id, session_id, runtime, model,
             clean["input_tokens"], clean["output_tokens"],
             clean["cache_write_tokens"], clean["cache_read_tokens"],
             clean["turns"], clean["tools_loaded"], clean["tools_called"],
             clean["tool_def_tokens"],
             1 if report.get("agenthive_used") else 0,
             1 if report.get("held_out") else 0,
             work_kind, cost, now()),
        )
        return {"session_id": session_id, "runtime": runtime,
                "cost_usd": cost, "priced": cost is not None}

    def usage_totals(self, team_id: str, since: str = "") -> dict:
        """Team totals by token kind, with and without AgentHive.

        The comparison the rest of the system could not previously make.
        `with_agenthive` and `without_agenthive` are the two arms; the
        second is not a synthetic baseline, it is sessions that really
        ran without memory, measured the same way.
        """
        where = "WHERE team_id = ?"
        args = [team_id]
        if since:
            where += " AND observed_at >= ?"
            args.append(since)

        rows = self.backend.query_all(
            "SELECT agenthive_used, COUNT(*) AS sessions, "
            "       SUM(input_tokens) AS input_tokens, "
            "       SUM(output_tokens) AS output_tokens, "
            "       SUM(cache_write_tokens) AS cache_write_tokens, "
            "       SUM(cache_read_tokens) AS cache_read_tokens, "
            "       SUM(turns) AS turns, "
            "       SUM(tool_def_tokens) AS tool_def_tokens, "
            "       SUM(tools_loaded) AS tools_loaded, "
            "       SUM(tools_called) AS tools_called, "
            "       SUM(cost_usd) AS cost_usd, "
            "       SUM(CASE WHEN cost_usd IS NULL THEN 1 ELSE 0 END) AS unpriced "
            f"FROM session_usage {where} GROUP BY agenthive_used",
            tuple(args),
        )
        arms = {"with_agenthive": {}, "without_agenthive": {}}
        for row in rows:
            key = "with_agenthive" if row["agenthive_used"] else "without_agenthive"
            arms[key] = {k: row[k] for k in row.keys() if k != "agenthive_used"}
        return arms

    def usage_by_day(self, team_id: str, days: int = 30) -> list:
        """Daily spend and tokens, for the Grafana spend view."""
        rows = self.backend.query_all(
            "SELECT SUBSTR(observed_at, 1, 10) AS day, "
            "       COUNT(*) AS sessions, "
            "       SUM(cost_usd) AS cost_usd, "
            "       SUM(input_tokens + output_tokens + cache_write_tokens "
            "           + cache_read_tokens) AS tokens "
            "FROM session_usage WHERE team_id = ? "
            "GROUP BY day ORDER BY day DESC LIMIT ?",
            (team_id, max(1, min(days, 365))),
        )
        return [dict(r) for r in rows]

    def usage_by_model(self, team_id: str) -> list:
        """Spend and observed efficiency per model."""
        rows = self.backend.query_all(
            "SELECT model, runtime, COUNT(*) AS sessions, "
            "       SUM(cost_usd) AS cost_usd, "
            "       SUM(output_tokens) AS output_tokens, "
            "       SUM(input_tokens) AS input_tokens, "
            "       SUM(cache_read_tokens) AS cache_read_tokens, "
            "       SUM(cache_write_tokens) AS cache_write_tokens "
            "FROM session_usage WHERE team_id = ? AND model != '' "
            "GROUP BY model, runtime ORDER BY cost_usd DESC LIMIT 100",
            (team_id,),
        )
        return [dict(r) for r in rows]

    def cost_norms(self, team_id: str, minimum_samples: int = 5) -> list:
        """Median cost and turns per kind of work.

        Only AgentHive can compute this: it needs a team. One person's
        expensive afternoon is noise, the team's median for the same
        kind of work is a norm, and a session four times over it is
        worth saying something about.

        Kinds below `minimum_samples` are returned with `enough: False`
        rather than omitted, so the caller can tell "no norm yet" from
        "no such work".
        """
        rows = self.backend.query_all(
            "SELECT work_kind, cost_usd, turns FROM session_usage "
            "WHERE team_id = ? AND work_kind != '' AND cost_usd IS NOT NULL "
            "ORDER BY work_kind",
            (team_id,),
        )
        grouped: dict = {}
        for row in rows:
            grouped.setdefault(row["work_kind"], []).append(
                (float(row["cost_usd"] or 0.0), int(row["turns"] or 0)))

        out = []
        for kind, samples in sorted(grouped.items()):
            costs = sorted(s[0] for s in samples)
            turns = sorted(s[1] for s in samples)
            out.append({
                "work_kind": kind,
                "samples": len(samples),
                "enough": len(samples) >= minimum_samples,
                "median_cost_usd": _median(costs),
                "median_turns": _median(turns),
            })
        return out

    def model_fit(self, team_id: str, minimum_samples: int = 3) -> list:
        """Observed outcome by model, for one kind of work.

        The evidence behind right-sizing, pooled. It reports what
        happened - this kind of work resolved on this model, this often,
        at this cost - and stops there. Turning that into "use the
        cheaper one" is a proposal a human approves, not a conclusion
        this function draws.
        """
        rows = self.backend.query_all(
            "SELECT u.work_kind, u.model, COUNT(*) AS runs, "
            "       AVG(u.cost_usd) AS avg_cost_usd, "
            "       SUM(CASE WHEN s.outcome = 'succeeded' THEN 1 ELSE 0 END) AS succeeded, "
            "       SUM(CASE WHEN s.outcome IS NOT NULL THEN 1 ELSE 0 END) AS reported "
            "FROM session_usage u "
            "LEFT JOIN agent_sessions s "
            "  ON s.team_id = u.team_id AND s.session_id = u.session_id "
            "WHERE u.team_id = ? AND u.work_kind != '' AND u.model != '' "
            "  AND u.cost_usd IS NOT NULL "
            "GROUP BY u.work_kind, u.model "
            # COUNT(*), not the `runs` alias: SQLite resolves an output
            # alias in HAVING and Postgres does not, so the alias form
            # passed every local test and failed only on the Postgres
            # job.
            "HAVING COUNT(*) >= ? "
            "ORDER BY u.work_kind, avg_cost_usd ASC",
            (team_id, max(1, minimum_samples)),
        )
        return [dict(r) for r in rows]

    # ---- tool usage, pooled across the team ----

    def record_tool_usage(self, team_id: str, user_id: str, tool: str,
                           used: bool, session_id: str = "") -> None:
        """One row per (team, tool, user). Pooled on purpose.

        Keeping this per-machine - the obvious design - means every
        engineer spends their own five sessions re-deriving the same
        deny list, and a new joiner starts from nothing. A team has the
        evidence already; it just had nowhere to put it."""
        self.backend.execute(
            "INSERT INTO tool_usage "
            "(team_id, tool, user_id, uses, last_seen_at, sessions) "
            "VALUES (?, ?, ?, ?, ?, 1) "
            "ON CONFLICT (team_id, tool, user_id) DO UPDATE SET "
            "uses = tool_usage.uses + excluded.uses, "
            "sessions = tool_usage.sessions + 1, "
            "last_seen_at = excluded.last_seen_at",
            (team_id, tool, user_id, 1 if used else 0, now()),
        )

    def tool_usage(self, team_id: str):
        rows = self.backend.query_all(
            "SELECT tool, SUM(uses) as uses, SUM(sessions) as sessions, "
            "       COUNT(DISTINCT user_id) as users, MAX(last_seen_at) as last_seen_at "
            "FROM tool_usage WHERE team_id = ? GROUP BY tool "
            "ORDER BY uses ASC, sessions DESC",
            (team_id,),
        )
        return [dict(r) for r in rows]

    # ---- sessions: the unit the evidence is computed over ----

    def touch_session(self, team_id: str, session_id: str, user_id: str,
                       nodes: int = 0, tokens: int = 0, held_out: bool = False) -> None:
        """Record that a session asked for memory. Upsert: a session
        retrieving ten times is one session, with ten retrievals."""
        if not session_id:
            return
        self.backend.execute(
            "INSERT INTO agent_sessions "
            "(session_id, team_id, user_id, started_at, retrievals, nodes_served, "
            " tokens_served, held_out) "
            "VALUES (?, ?, ?, ?, 1, ?, ?, ?) "
            "ON CONFLICT (team_id, session_id) DO UPDATE SET "
            "retrievals = agent_sessions.retrievals + 1, "
            "nodes_served = agent_sessions.nodes_served + excluded.nodes_served, "
            "tokens_served = agent_sessions.tokens_served + excluded.tokens_served, "
            "held_out = CASE WHEN excluded.held_out = 1 THEN 1 "
            "               ELSE agent_sessions.held_out END",
            (session_id, team_id, user_id, now(), nodes, tokens, 1 if held_out else 0),
        )

    def record_session_outcome(self, team_id: str, session_id: str, user_id: str,
                                outcome: str = None, turns: int = None,
                                commit_sha: str = None) -> dict:
        """What the session reported about itself at the end.

        Creates the row if the session never retrieved - that case is the
        whole point of the comparison, so it must be counted, not
        skipped."""
        if outcome is not None and outcome not in SESSION_OUTCOMES:
            raise ValueError(
                f"outcome must be one of {sorted(SESSION_OUTCOMES)}")
        if not session_id:
            return {}

        self.backend.execute(
            "INSERT INTO agent_sessions "
            "(session_id, team_id, user_id, started_at, outcome, turns, "
            " commit_sha, logged_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (team_id, session_id) DO UPDATE SET "
            "outcome = COALESCE(excluded.outcome, agent_sessions.outcome), "
            "turns = COALESCE(excluded.turns, agent_sessions.turns), "
            "commit_sha = COALESCE(excluded.commit_sha, agent_sessions.commit_sha), "
            "logged_at = excluded.logged_at",
            (session_id, team_id, user_id, now(), outcome, turns, commit_sha, now()),
        )
        return self.get_session(team_id, session_id)

    def get_session(self, team_id: str, session_id: str):
        row = self.backend.query_one(
            "SELECT * FROM agent_sessions WHERE team_id = ? AND session_id = ?",
            (team_id, session_id),
        )
        return dict(row) if row else None

    def list_sessions(self, team_id: str, limit: int = 1000):
        rows = self.backend.query_all(
            "SELECT * FROM agent_sessions WHERE team_id = ? "
            "ORDER BY started_at DESC LIMIT ?",
            (team_id, limit),
        )
        return [dict(r) for r in rows]

    def sessions_awaiting_verification(self, team_id: str, limit: int = 50):
        """Sessions that recorded a commit and have not been checked for
        survival yet - what the hook asks for at session start."""
        rows = self.backend.query_all(
            "SELECT session_id, commit_sha FROM agent_sessions "
            "WHERE team_id = ? AND commit_sha IS NOT NULL AND commit_sha != '' "
            "  AND work_survived IS NULL "
            "ORDER BY logged_at DESC LIMIT ?",
            (team_id, limit),
        )
        return [dict(r) for r in rows]

    def record_work_survival(self, team_id: str, session_id: str, survived: bool) -> None:
        self.backend.execute(
            "UPDATE agent_sessions SET work_survived = ?, verified_at = ? "
            "WHERE team_id = ? AND session_id = ?",
            (1 if survived else 0, now(), team_id, session_id),
        )

    # ---- corroboration: what later sessions said about a node ----

    def record_feedback(self, team_id: str, node_id: str, user_id: str,
                         verdict: str, reason: str = "") -> dict:
        """One session's verdict on an existing node.

        Only approved nodes can be judged: a pending one is invisible to
        retrieval, so nobody can have used it, and a verdict on it would
        be an opinion rather than experience.

        A contradiction does NOT remove anything. It raises a flag a
        human resolves. Letting a report pull a node out of retrieval
        would hand every caller a way to blank the graph one verdict at
        a time, which is precisely the attack the approval gate exists
        to prevent - and the gate would have been bypassed in the
        direction nobody watches."""
        if verdict not in ("confirmed", "contradicted"):
            raise ValueError("verdict must be 'confirmed' or 'contradicted'")

        node = self.get_memory(node_id)
        if not node or node["team_id"] != team_id:
            raise ValueError("node not found in this team")
        if node["status"] != "approved":
            raise ValueError(
                "only an approved node can be confirmed or contradicted - a "
                "pending one was never visible, so nobody has used it")

        self.backend.execute(
            "INSERT INTO memory_feedback "
            "(node_id, user_id, team_id, verdict, reason, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (node_id, user_id) DO UPDATE SET "
            "verdict = excluded.verdict, reason = excluded.reason, "
            "created_at = excluded.created_at",
            (node_id, user_id, team_id, verdict, reason or "", now()),
        )
        return self.feedback_for(node_id)

    def feedback_for(self, node_id: str) -> dict:
        rows = self.backend.query_all(
            "SELECT verdict, COUNT(*) as n FROM memory_feedback "
            "WHERE node_id = ? GROUP BY verdict",
            (node_id,),
        )
        counts = {r["verdict"]: r["n"] for r in rows}
        return {
            "node_id": node_id,
            "confirmations": counts.get("confirmed", 0),
            "contradictions": counts.get("contradicted", 0),
        }

    def feedback_counts(self, team_id: str) -> dict:
        """{node_id: {confirmations, contradictions}} for a whole team,
        in one query - the retrieval path needs it per node and must not
        issue a query each."""
        rows = self.backend.query_all(
            "SELECT node_id, verdict, COUNT(*) as n FROM memory_feedback "
            "WHERE team_id = ? GROUP BY node_id, verdict",
            (team_id,),
        )
        out = {}
        for row in rows:
            entry = out.setdefault(row["node_id"], {"confirmations": 0, "contradictions": 0})
            key = "confirmations" if row["verdict"] == "confirmed" else "contradictions"
            entry[key] = row["n"]
        return out

    def list_disputed(self, team_id: str, limit: int = 100):
        """Approved nodes a later session has contradicted, with who said
        so and why. The review queue for things already in the graph -
        the gate currently only looks at what is trying to get IN."""
        rows = self.backend.query_all(
            "SELECT f.node_id, f.reason, f.created_at, u.name as reported_by, "
            "       n.title, n.tier "
            "FROM memory_feedback f "
            "JOIN memory_nodes n ON n.id = f.node_id "
            "JOIN users u ON u.id = f.user_id "
            "WHERE f.team_id = ? AND f.verdict = 'contradicted' "
            "  AND n.status = 'approved' "
            "ORDER BY f.created_at DESC LIMIT ?",
            (team_id, limit),
        )
        return [dict(r) for r in rows]

    def global_disputed_count(self) -> int:
        row = self.backend.query_one(
            "SELECT COUNT(DISTINCT f.node_id) as n FROM memory_feedback f "
            "JOIN memory_nodes n ON n.id = f.node_id "
            "WHERE f.verdict = 'contradicted' AND n.status = 'approved'"
        )
        return row["n"] if row else 0

    def close_retrieval_miss(self, team_id: str, anchor: str) -> int:
        """A previously-missing anchor just returned something. Clear the
        gap and report how many misses it had accumulated.

        Without this, retrieval_misses only ever grows: an anchor stays
        on the gap list after somebody fills it, report_gaps keeps
        telling agents to write a note that now exists, and the headline
        "is this loop working" question has no answer because closure is
        never observed.

        A SELECT before the DELETE on purpose. This runs on every
        successful retrieval, and the overwhelmingly common case is "no
        miss row", which should cost one indexed PK read and no write at
        all rather than a lock on the hot read path."""
        from retrieval import slug

        key = slug(anchor)
        if not key:
            return 0
        row = self.backend.query_one(
            "SELECT miss_count FROM retrieval_misses WHERE team_id = ? AND anchor_key = ?",
            (team_id, key),
        )
        if not row:
            return 0
        self.backend.execute(
            "DELETE FROM retrieval_misses WHERE team_id = ? AND anchor_key = ?",
            (team_id, key),
        )
        return row["miss_count"] or 0

    # ---- signals for the memory-processing layer (see insights.py) ----
    #
    # All read-only, all plain SQL that runs identically on SQLite and
    # Postgres. The analysis itself lives in insights.py as pure
    # functions over these rows, so it can be tested without a database.

    def list_retrieval_misses(self, team_id: str, min_count: int = 1, limit: int = 50,
                              exclude_aliased: bool = False):
        """Anchors that returned nothing, most-missed first.

        Already aggregated per (team, anchor_key) by
        record_retrieval_miss, so this is the gap signal in its final
        form - no scan of a per-call log."""
        alias_filter = ""
        if exclude_aliased:
            alias_filter = (
                "AND NOT EXISTS (SELECT 1 FROM anchor_aliases a "
                "WHERE a.team_id = m.team_id AND a.anchor_key = m.anchor_key) "
            )
        return self.backend.query_all(
            "SELECT m.anchor, m.anchor_key, m.miss_count, m.last_missed_at "
            "FROM retrieval_misses m WHERE m.team_id = ? AND m.miss_count >= ? "
            + alias_filter +
            "ORDER BY m.miss_count DESC, m.last_missed_at DESC LIMIT ?",
            (team_id, min_count, limit),
        )

    def co_access_pairs(self, team_id: str, min_shared: int = 2, limit: int = 100):
        """Pairs of nodes returned by the SAME retrieval, N times or more.

        record_access writes one row per node under a shared
        retrieval_id precisely so this self-join is possible. The
        `a.node_id < b.node_id` predicate both dedupes the pair and
        drops the self-match, so each unordered pair appears once."""
        return self.backend.query_all(
            "SELECT a.node_id as a_id, b.node_id as b_id, "
            "       COUNT(DISTINCT a.retrieval_id) as shared "
            "FROM memory_access_log a "
            "JOIN memory_access_log b "
            "  ON a.retrieval_id = b.retrieval_id AND a.node_id < b.node_id "
            "WHERE a.team_id = ? AND b.team_id = ? "
            "GROUP BY a.node_id, b.node_id "
            "HAVING COUNT(DISTINCT a.retrieval_id) >= ? "
            "ORDER BY shared DESC LIMIT ?",
            (team_id, team_id, min_shared, limit),
        )

    def node_access_stats(self, team_id: str):
        """Per approved node: how often, by how many people, how recently.

        LEFT JOIN on purpose - a node nobody has ever retrieved is the
        most interesting row here, and an INNER JOIN would hide exactly
        those. Every non-aggregated column is in GROUP BY so this is
        valid on Postgres as well as SQLite."""
        return self.backend.query_all(
            "SELECT n.id, n.title, n.tier, n.created_at, "
            "       COUNT(DISTINCT a.retrieval_id) as access_count, "
            "       COUNT(DISTINCT a.user_id) as distinct_users, "
            "       MAX(a.accessed_at) as last_accessed_at, "
            "       (SELECT COUNT(*) FROM memory_feedback f "
            "         WHERE f.node_id = n.id AND f.verdict = 'confirmed') as confirmations, "
            "       (SELECT COUNT(*) FROM memory_feedback f "
            "         WHERE f.node_id = n.id AND f.verdict = 'contradicted') as contradictions "
            "FROM memory_nodes n "
            "LEFT JOIN memory_access_log a ON a.node_id = n.id "
            "WHERE n.team_id = ? AND n.status = 'approved' "
            "GROUP BY n.id, n.title, n.tier, n.created_at",
            (team_id,),
        )

    def review_decisions(self, team_id: str):
        """Every node a human (or a rule) has already ruled on.

        This is the labelled data the approval gate produces for free and
        nothing currently reads. auto_approved is carried so rule mining
        can exclude decisions a rule already made - counting those as
        evidence for the rule that made them is circular."""
        rows = self.backend.query_all(
            "SELECT id, agent_id, tags, status, auto_approved, rule_id "
            "FROM memory_nodes WHERE team_id = ? AND status IN ('approved', 'rejected')",
            (team_id,),
        )
        out = []
        for row in rows:
            out.append({
                "id": row["id"],
                "agent_id": row["agent_id"],
                "tags": json.loads(row["tags"]) if row["tags"] else [],
                "status": row["status"],
                "auto_approved": bool(row["auto_approved"]),
                "rule_id": row["rule_id"],
            })
        return out

    def set_node_tier(self, team_id: str, node_id: str, tier: str) -> None:
        """Tier is metadata about how a node is USED, never its content.
        Scoped by team_id as well as id so a stray id cannot reach
        across a team boundary."""
        self.backend.execute(
            "UPDATE memory_nodes SET tier = ? WHERE id = ? AND team_id = ?",
            (tier, node_id, team_id),
        )

    def team_metrics_summary(self, team_id: str) -> dict:
        node_rows = self.backend.query_all(
            "SELECT status, COUNT(*) as n FROM memory_nodes WHERE team_id = ? GROUP BY status",
            (team_id,),
        )
        node_counts = {r["status"]: r["n"] for r in node_rows}

        retrievals_row = self.backend.query_one(
            "SELECT COUNT(DISTINCT retrieval_id) as n FROM memory_access_log WHERE team_id = ?",
            (team_id,),
        )
        total_retrievals = retrievals_row["n"] if retrievals_row else 0

        active_users_row = self.backend.query_one(
            "SELECT COUNT(*) as n FROM users WHERE team_id = ? AND revoked_at IS NULL",
            (team_id,),
        )
        active_users = active_users_row["n"] if active_users_row else 0

        top_nodes = self.backend.query_all(
            "SELECT n.id, n.title, "
            "       COUNT(DISTINCT a.user_id) as distinct_users, "
            "       COUNT(DISTINCT a.retrieval_id) as access_count "
            "FROM memory_access_log a "
            "JOIN memory_nodes n ON n.id = a.node_id "
            "WHERE a.team_id = ? "
            "GROUP BY n.id, n.title "
            "ORDER BY distinct_users DESC, access_count DESC "
            "LIMIT 10",
            (team_id,),
        )

        rule_count_row = self.backend.query_one(
            "SELECT COUNT(*) as n FROM auto_approve_rules WHERE team_id = ? AND active = 1",
            (team_id,),
        )

        miss_row = self.backend.query_one(
            "SELECT COALESCE(SUM(miss_count), 0) as n FROM retrieval_misses WHERE team_id = ?",
            (team_id,),
        )
        retrieval_misses = miss_row["n"] if miss_row else 0

        miss_rows = self.backend.query_all(
            "SELECT anchor, miss_count, last_missed_at FROM retrieval_misses "
            "WHERE team_id = ? ORDER BY miss_count DESC, last_missed_at DESC LIMIT 10",
            (team_id,),
        )
        from retrieval import pending_title_match

        pending = self.list_pending(team_id)
        top_missed = []
        for row in miss_rows:
            match = pending_title_match(pending, row["anchor"])
            top_missed.append({
                "anchor": row["anchor"],
                "miss_count": row["miss_count"],
                "last_missed_at": row["last_missed_at"],
                "pending_id": match["id"] if match else None,
                "pending_title": match["title"] if match else None,
            })

        return {
            "node_counts": node_counts,
            "total_retrievals": total_retrievals,
            "retrieval_hits": total_retrievals,
            "retrieval_misses": retrieval_misses,
            "active_users": active_users,
            "active_auto_approve_rules": rule_count_row["n"] if rule_count_row else 0,
            "top_reused_nodes": top_nodes,
            "top_missed_anchors": top_missed,
        }

    # ---- global (cross-team) stats for the /metrics gauges ----
    # No team_id in the Prometheus labels (see metrics.py) - these three
    # are the only cross-team numbers exposed there.

    # ---- per-team gauges, for the `team` label on /metrics ----
    #
    # One grouped query each rather than one query per team: a scrape
    # must not get slower as teams are added, and N+1 at scrape time is
    # the classic way a metrics endpoint starts timing out.

    def team_node_status_counts(self) -> list:
        rows = self.backend.query_all(
            "SELECT team_id, status, COUNT(*) AS n FROM memory_nodes "
            "GROUP BY team_id, status", ())
        return [(r["team_id"], r["status"], int(r["n"])) for r in rows]

    def team_tier_counts(self) -> list:
        rows = self.backend.query_all(
            "SELECT team_id, tier, COUNT(*) AS n FROM memory_nodes "
            "WHERE status = 'approved' GROUP BY team_id, tier", ())
        return [(r["team_id"], r["tier"], int(r["n"])) for r in rows]

    def team_usefulness_histogram(self) -> list:
        rows = self.backend.query_all(
            "SELECT team_id, usefulness_grade AS grade, COUNT(*) AS n "
            "FROM memory_nodes WHERE status = 'approved' "
            "GROUP BY team_id, usefulness_grade", ())
        known = {letter for _, letter, _ in governance.GRADES}
        return [(r["team_id"], r["grade"] if r["grade"] in known else "ungraded",
                 int(r["n"])) for r in rows]

    def team_disputed_counts(self) -> list:
        rows = self.backend.query_all(
            "SELECT n.team_id, COUNT(DISTINCT n.id) AS n FROM memory_nodes n "
            "JOIN memory_feedback f ON f.node_id = n.id "
            "WHERE n.status = 'approved' AND f.verdict = 'contradicted' "
            "GROUP BY n.team_id", ())
        return [(r["team_id"], int(r["n"])) for r in rows]

    def team_oldest_pending_age_seconds(self) -> list:
        rows = self.backend.query_all(
            "SELECT team_id, MIN(created_at) AS oldest FROM memory_nodes "
            "WHERE status = 'pending' GROUP BY team_id", ())
        return [(r["team_id"], _age_seconds(r["oldest"])) for r in rows
                if r["oldest"]]

    def global_node_status_counts(self) -> dict:
        rows = self.backend.query_all(
            "SELECT status, COUNT(*) as n FROM memory_nodes GROUP BY status"
        )
        return {r["status"]: r["n"] for r in rows}

    def global_oldest_pending_age_seconds(self) -> float:
        """Age of the longest-waiting unreviewed node, across all teams.

        The single most important operational number in this system and
        it has never been exposed. Pending memory is INVISIBLE to
        retrieval, so a backed-up queue degrades every agent's context
        silently - no error, no failed request, just worse answers. This
        is what you alert on."""
        row = self.backend.query_one(
            "SELECT MIN(created_at) as oldest FROM memory_nodes WHERE status = 'pending'"
        )
        if not row or not row["oldest"]:
            return 0.0
        return max(_age_seconds(row["oldest"]), 0.0)

    def classify_token_failure(self, token: str) -> str:
        """Why a token was rejected: revoked | expired | unknown.

        Called ONLY on the failure path, so the extra query costs nothing
        on a healthy request. The distinction deliberately never reaches
        the HTTP response - user_by_token keeps returning a single opaque
        failure so an attacker probing a stolen token learns nothing (see
        its docstring). A metric is a different audience: it is on the
        metrics port, scraped by Prometheus, and a spike in `expired`
        versus `revoked` is the difference between a TTL rollout biting
        and someone using a token you killed."""
        from auth import hash_token

        row = self.backend.query_one(
            "SELECT revoked_at, token_expires_at FROM users WHERE token_hash = ?",
            (hash_token(token),),
        )
        if not row:
            return "unknown"
        if row["revoked_at"]:
            return "revoked"
        if row["token_expires_at"] and row["token_expires_at"] <= now():
            return "expired"
        return "unknown"

    def global_tier_counts(self) -> dict:
        """Approved nodes by tier. The slope of this is what "the graph
        is stratifying by use" looks like; a flat all-L1 line means the
        tier proposals are being generated and ignored."""
        rows = self.backend.query_all(
            "SELECT tier, COUNT(*) as n FROM memory_nodes "
            "WHERE status = 'approved' GROUP BY tier"
        )
        return {r["tier"] or "L1": r["n"] for r in rows}

    def global_open_gap_count(self) -> int:
        """Distinct anchors currently missing, across all teams."""
        row = self.backend.query_one("SELECT COUNT(*) as n FROM retrieval_misses")
        return row["n"] if row else 0

    def global_active_user_count(self) -> int:
        row = self.backend.query_one("SELECT COUNT(*) as n FROM users WHERE revoked_at IS NULL")
        return row["n"] if row else 0

    def global_team_count(self) -> int:
        row = self.backend.query_one("SELECT COUNT(*) as n FROM teams")
        return row["n"] if row else 0


#: Grades best to worst, for threshold comparisons.
_GRADE_ORDER = ("A", "B", "C", "D", "E")


def _rule_min_grade(rule):
    """A rule's min_grade, tolerating rows written before the column existed."""
    try:
        return rule["min_grade"]
    except (KeyError, IndexError, TypeError):
        return None


def _grade_at_least(grade: str, threshold: str) -> bool:
    """True when `grade` is at least as good as `threshold`.

    An ungraded or unrecognised grade never qualifies. Treating "no
    grade" as passing would auto-approve precisely the notes nothing
    has judged.
    """
    if grade not in _GRADE_ORDER or threshold not in _GRADE_ORDER:
        return False
    return _GRADE_ORDER.index(grade) <= _GRADE_ORDER.index(threshold)


def _row_to_node(row) -> dict:
    d = dict(row)
    d["tags"] = json.loads(d["tags"]) if isinstance(d["tags"], str) else d["tags"]
    d["links"] = json.loads(d["links"]) if isinstance(d["links"], str) else d["links"]
    return d
