"""
metrics.py - Prometheus metrics, exposed at GET /metrics.

This is the "prove it" module: AgentHive's whole pitch is that a bounded,
approved, shared memory graph (a) sends fewer tokens to the model than
dumping full team history would, and (b) gets reused across team members
instead of every agent re-deriving the same context alone. These metrics
make both claims checkable over time in Grafana instead of asserted in a
README:

- agenthive_tokens_avoided_total is the headline number: the running sum
  of (full-team tokens - what was actually returned) across retrievals
  that returned at least one note. An empty result is a miss: nothing
  was served, so nothing was avoided. Graph the hit counter as a rate()
  and it climbs with usage that actually returned memory.
- agenthive_cache_hits_total / agenthive_cross_user_cache_hits_total show
  the graph being used as SHARED memory: a hit is one fewer traversal;
  a cross-user hit is proof a different teammate benefited from context
  someone else's session already pulled.
- agenthive_memory_nodes / agenthive_active_users (gauges, computed at
  scrape time from the DB) show the graph growing and getting used -
  "how this improves over time" is this dashboard's slope, not a single
  number this service could compute itself.

No label carries a team_id or user_id - unbounded label cardinality is
how you turn a metrics endpoint into a memory leak. Anything broken down
by team lives in the per-team JSON summary endpoint instead
(GET /teams/{id}/metrics/summary) and the review UI's Metrics tab.
"""
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
)
from prometheus_client.core import GaugeMetricFamily

REGISTRY = CollectorRegistry()

HTTP_REQUESTS = Counter(
    "agenthive_http_requests_total", "Total HTTP requests",
    ["method", "route", "status"], registry=REGISTRY,
)
HTTP_DURATION = Histogram(
    "agenthive_http_request_duration_seconds", "HTTP request duration",
    ["method", "route"], registry=REGISTRY,
)

MEMORY_WRITES = Counter(
    "agenthive_memory_writes_total", "Memory nodes written, by initial status",
    ["status"], registry=REGISTRY,  # status: pending | auto_approved
)
MEMORY_REVIEWS = Counter(
    "agenthive_memory_reviews_total", "Manual review decisions",
    ["decision"], registry=REGISTRY,  # decision: approved | rejected
)
WRITES_BY_RESERVED_TAG = Counter(
    "agenthive_writes_by_reserved_tag_total",
    "Writes carrying each reserved tag, plus 'none'. Shows what the review "
    "queue is actually made of - a queue that is mostly one tag is a queue "
    "with one upstream cause.",
    ["tag"], registry=REGISTRY,
)

# ---------------------------------------------------------------------------
# Review queue health
# ---------------------------------------------------------------------------
# The approval gate is the mechanism this whole system rests on, and
# until now nothing measured whether it was keeping up. Pending memory is
# INVISIBLE to retrieval, so a backed-up queue degrades every agent's
# context silently: no error, no failed request, no alert, just steadily
# worse answers. These two are the ones to page on.

REVIEW_LATENCY = Histogram(
    "agenthive_review_latency_seconds",
    "Time from a node being written to a human (or a rule) ruling on it",
    buckets=(60, 300, 900, 3600, 6 * 3600, 24 * 3600, 3 * 24 * 3600,
             7 * 24 * 3600, 30 * 24 * 3600),
    registry=REGISTRY,
)

# ---------------------------------------------------------------------------
# Retrieval quality
# ---------------------------------------------------------------------------

ANCHOR_RESOLUTION = Counter(
    "agenthive_anchor_resolution_total",
    "How each retrieval's anchor matched: exact title, token fallback, or "
    "nothing, or an alias a human recorded. A high fallback share means "
    "titles don't match how people phrase things - a naming problem no "
    "traversal tuning will fix, but one an alias fixes permanently.",
    ["resolution"], registry=REGISTRY,  # exact | alias | fallback | none
)
NEIGHBORHOOD_SIZE = Histogram(
    "agenthive_retrieval_neighborhood_size",
    "Nodes returned per retrieval. The distribution to look at before "
    "changing hops or hub_cutoff: a long tail means traversal is pulling "
    "in more than anyone reads.",
    buckets=(0, 1, 2, 3, 5, 8, 13, 21, 34, 55),
    registry=REGISTRY,
)

AUTH_FAILURES = Counter(
    "agenthive_auth_failures_total",
    "Rejected requests by reason. The HTTP response stays deliberately "
    "opaque so a stolen-token probe learns nothing; this is the metrics "
    "port, where telling a TTL rollout from a revocation actually matters.",
    ["reason"], registry=REGISTRY,  # missing_header | unknown | revoked | expired
)

RETRIEVALS = Counter(
    "agenthive_retrievals_total", "retrieve_context calls served", registry=REGISTRY,
)
TOKENS_SERVED = Counter(
    "agenthive_tokens_served_total",
    "Approx tokens returned to callers across all retrievals", registry=REGISTRY,
)
TOKENS_AVOIDED = Counter(
    "agenthive_tokens_avoided_total",
    "Approx tokens NOT sent when a retrieval returned at least one note: "
    "full-team tokens minus the bounded neighborhood. Empty retrievals "
    "do not increment this.",
    registry=REGISTRY,
)
REDUCTION_PCT = Histogram(
    "agenthive_retrieval_reduction_pct",
    "Percentage reduction vs. a full-team dump, observed only when the "
    "retrieval returned at least one note",
    buckets=(0, 10, 25, 50, 75, 90, 95, 99, 100), registry=REGISTRY,
)
RETRIEVAL_HITS = Counter(
    "agenthive_retrieval_hits_total",
    "retrieve_context calls that returned at least one note",
    registry=REGISTRY,
)
RETRIEVAL_EMPTY = Counter(
    "agenthive_retrieval_empty_total",
    "retrieve_context calls that matched no approved note",
    registry=REGISTRY,
)

RETRIEVAL_MODE = Counter(
    "agenthive_retrievals_by_mode_total",
    "retrieve_context calls by disclosure mode: full returns bodies, index "
    "withholds them for a follow-up fetch",
    ["mode"], registry=REGISTRY,  # mode: full | index
)
INDEX_TOKENS_WITHHELD = Counter(
    "agenthive_index_tokens_withheld_total",
    "Approx body tokens NOT sent because the caller asked for the index "
    "instead of the full neighborhood. Gross, not net - subtract "
    "agenthive_fetch_tokens_served_total to get the real saving, because a "
    "caller that fetches every id back has saved nothing.",
    registry=REGISTRY,
)
FETCHES = Counter(
    "agenthive_fetches_total", "memory/fetch calls served", registry=REGISTRY,
)
FETCH_TOKENS_SERVED = Counter(
    "agenthive_fetch_tokens_served_total",
    "Approx tokens returned by memory/fetch - the half of the progressive-"
    "disclosure round trip that costs rather than saves",
    registry=REGISTRY,
)
FETCH_NODES = Counter(
    "agenthive_fetch_nodes_total",
    "Nodes returned by memory/fetch, by outcome. missing covers rejected, "
    "un-approved and other-team ids alike - the gate working, not an error.",
    ["outcome"], registry=REGISTRY,  # outcome: served | missing
)

PRIVATE_BLOCKS_STRIPPED = Counter(
    "agenthive_private_blocks_stripped_total",
    "<private> blocks removed from a memory node before it was stored",
    registry=REGISTRY,
)
AUTO_REJECTED = Counter(
    "agenthive_auto_rejected_total",
    "Writes rejected without a human, by cause: duplicate, trivial, or a "
    "rule. A spike is worth reading - auto-rejection is safe because a "
    "lost note can be rewritten, but a rule that is too broad discards "
    "knowledge quietly and nothing else would say so.",
    ["cause"], registry=REGISTRY,  # duplicate | trivial | rule
)
AUTO_APPROVE_BLOCKED = Counter(
    "agenthive_auto_approve_blocked_total",
    "Writes that matched an auto-approve rule but were held for human "
    "review anyway because of a reserved tag (security_alert/sensitive)",
    registry=REGISTRY,
)

# ---------------------------------------------------------------------------
# The learning loop
# ---------------------------------------------------------------------------
# A self-improvement layer that cannot be shown to improve anything is
# the same mistake as a retrieval layer that asserts a token saving
# without measuring it. These are the counters that answer "is it
# working", and they are built so they can also answer "no".
#
# agenthive_gaps_closed_total is the headline. A gap closes when an
# anchor that previously returned nothing returns something - i.e. the
# graph learned the thing people kept asking for. Rising = the loop
# works. Flat while agenthive_open_gaps climbs = proposals are being
# raised and ignored, which is worth knowing and would otherwise be
# invisible.

GAPS_CLOSED = Counter(
    "agenthive_gaps_closed_total",
    "Anchors that previously returned nothing and now return something - "
    "the memory-processing loop actually closing a known gap",
    registry=REGISTRY,
)
GAP_MISSES_RECOVERED = Counter(
    "agenthive_gap_misses_recovered_total",
    "Accumulated miss count of gaps at the moment they closed. Divided by "
    "gaps_closed_total it gives the average number of failed lookups a gap "
    "cost before somebody filled it - the latency of the loop, in pain.",
    registry=REGISTRY,
)
TIER_CHANGES = Counter(
    "agenthive_tier_changes_applied_total",
    "Tier proposals an admin actually applied, by direction. Promotions "
    "without demotions means the thresholds only ratchet; a high rate of "
    "both on the same nodes means they are set too tight and the graph is "
    "oscillating.",
    ["direction"], registry=REGISTRY,  # direction: promote | demote
)
# ---------------------------------------------------------------------------
# Evidence
# ---------------------------------------------------------------------------
SESSION_OUTCOMES = Counter(
    "agenthive_session_outcomes_total",
    "What sessions reported about themselves, by whether memory was served. "
    "Self-reported and voluntary: read it next to work_survival, which is not.",
    ["outcome", "arm"], registry=REGISTRY,  # arm: served | held_out | no_memory
)
SESSION_TURNS = Histogram(
    "agenthive_session_turns",
    "Turns per session. This is the multiplier on every token a retrieval "
    "put in the context: content sent once is re-read on every turn after, "
    "so the saving from sending less compounds with this number.",
    buckets=(1, 2, 3, 5, 8, 13, 21, 34, 55, 89), registry=REGISTRY,
)
WORK_SURVIVAL = Counter(
    "agenthive_work_survival_total",
    "Whether a session's commit was still an ancestor of HEAD when a later "
    "session checked. Objective, unlike the self-reported outcome, and "
    "nobody has to remember to send it.",
    ["survived"], registry=REGISTRY,
)
FACTS_SERVED = Counter(
    "agenthive_facts_served_total", "Session-start fact injections",
    registry=REGISTRY,
)
FACT_TOKENS = Counter(
    "agenthive_fact_tokens_total",
    "Tokens injected as environment facts. The one path where memory "
    "reaches an agent unasked - and the one most likely to substitute "
    "for exploration, which is where the real token saving lives.",
    registry=REGISTRY,
)
AUTO_INDEX = Counter(
    "agenthive_auto_index_total",
    "Retrievals the SERVER switched to index mode because the full "
    "neighbourhood was expensive. Opt-in index mode was never chosen by "
    "agents; this is the number that shows disclosure actually running.",
    registry=REGISTRY,
)
TOKENS_INJECTED = Counter(
    "agenthive_tokens_injected_total",
    "Tokens AgentHive put INTO an agent's context. The honest cost side: "
    "against the real baseline of not running AgentHive at all, memory "
    "adds tokens and has to earn them back in work avoided. Read this "
    "next to tokens_avoided_total, which is measured against dumping the "
    "whole graph - a baseline nobody would ever run.",
    registry=REGISTRY,
)
HOLDOUT = Counter(
    "agenthive_holdout_retrievals_total",
    "Retrievals deliberately served nothing to measure what memory is worth. "
    "Zero unless AGENTHIVE_HOLDOUT_PERCENT was turned on.",
    registry=REGISTRY,
)

FEEDBACK = Counter(
    "agenthive_memory_feedback_total",
    "Verdicts later sessions passed on notes they used. Contradictions "
    "rising while nothing lands on the disputed queue means people are "
    "reporting and nobody is resolving - the graph is knowingly wrong.",
    ["verdict"], registry=REGISTRY,  # confirmed | contradicted
)
PROPOSALS = Counter(
    "agenthive_proposals_raised_total",
    "Proposals computed by the memory-processing layer, by kind. Counted "
    "when an endpoint computes them, so this measures what the layer "
    "FOUND - compare against tier_changes_applied to see what was acted on.",
    ["kind"], registry=REGISTRY,  # kind: link | tier | rule | noisy | stale | gap
)

# ---------------------------------------------------------------------------
# Cost, as distinct from tokens.
#
# Everything above counts tokens. A token is not a unit of money: a cache
# read costs about a tenth of fresh input and a cache write about a
# quarter more, so a layer that moves tokens from one kind to another can
# cut the count and raise the bill, or the reverse. These counters price
# what the token counters merely total, using pricing.py.
#
# The split by `kind` is the whole point and is worth keeping even when it
# looks redundant: without it, "tokens injected" cannot be turned into
# money, and the net saving cannot be stated at all.
# ---------------------------------------------------------------------------

COST_INJECTED = Counter(
    "agenthive_cost_injected_usd_total",
    "Estimated dollars of context AgentHive put into agent windows, by "
    "token kind. The cost side of the ledger, at list prices.",
    ["kind"], registry=REGISTRY,  # input | output | cache_write | cache_read
)
COST_AVOIDED = Counter(
    "agenthive_cost_avoided_usd_total",
    "Estimated dollars of work not done because memory answered instead. "
    "Subtract cost_injected from this for the only saving figure that is "
    "denominated in money rather than in tokens.",
    registry=REGISTRY,
)
PREFIX_COST = Counter(
    "agenthive_prefix_cost_usd_total",
    "What session-start injection really cost, counting the cache re-read "
    "on every turn after the first. Session preambles are not paid for "
    "once; this is the counter that says so.",
    registry=REGISTRY,
)
PREFIX_TURN_MULTIPLIER = Histogram(
    "agenthive_prefix_turn_multiplier",
    "How many times over a session-start injection was actually charged: "
    "real prefix cost divided by the same tokens charged once. 1.0 would "
    "mean preambles are free after the first turn, which they are not.",
    buckets=(1, 1.5, 2, 3, 5, 8, 13, 21, 34), registry=REGISTRY,
)
FACTS_PREFIX_CHANGED = Counter(
    "agenthive_facts_prefix_changed_total",
    "Times the injected fact block differed from the one served before "
    "it. Each change invalidates the prompt-cache prefix for every "
    "session that follows, so this is a cost driver, not an activity "
    "measure. A rate well above the rate facts are actually edited "
    "means the block is reshuffling rather than changing.",
    registry=REGISTRY,
)
USEFULNESS = Histogram(
    "agenthive_usefulness_score",
    "How much use each written note would be to an AGENT - not to a "
    "human reading the queue, but to the thing that gets served it "
    "alone, months later, with the conversation gone. Scored from the "
    "title and body with no model. The distribution of this is the "
    "closest thing to an answer to 'is this graph worth anything'.",
    buckets=(20, 35, 45, 55, 65, 75, 85, 95, 100), registry=REGISTRY,
)
USEFULNESS_GRADE = Counter(
    "agenthive_usefulness_grade_total",
    "Written notes by grade. A rising share of D and E means the team "
    "is filling the queue with things nothing can use, which costs "
    "review time now and retrieval tokens later.",
    ["grade"], registry=REGISTRY,
)
TITLE_QUALITY = Histogram(
    "agenthive_title_quality_score",
    "How findable each written title was, 0-100. Retrieval matches "
    "titles and nothing else, so this is the single best predictor of "
    "whether a note will ever be served. A graph full of low scores "
    "explains a graph that feels useless.",
    buckets=(10, 20, 30, 40, 50, 65, 80, 90, 100), registry=REGISTRY,
)
TITLES_REFUSED = Counter(
    "agenthive_unfindable_titles_total",
    "Writes refused because retrieval could never have matched the "
    "title. Each one is a dead node that did not get created and a "
    "review that did not have to happen.",
    registry=REGISTRY,
)
UNPRICED = Counter(
    "agenthive_unpriced_records_total",
    "Usage records naming a model the price catalogue does not know. These "
    "are absent from every cost counter above, so a rising rate here means "
    "the dollar figures are an understatement, not a saving. Unknown "
    "prices as unavailable, never as zero.",
    ["reason"], registry=REGISTRY,  # unknown_model | no_usage
)


def record_cost(usage: dict, model: str, provider: str = "", on=None):
    """Price one usage record and add it to the injected-cost counters.

    Returns the dollar figure, or None when the model is unknown - in
    which case nothing is counted and the miss is recorded, because
    quietly pricing an unknown model at zero would make the saving look
    better the less AgentHive understood about what it was measuring.
    """
    import pricing

    rates = pricing.rates_for(model, provider, on)
    if rates is None:
        UNPRICED.labels(reason="unknown_model").inc()
        return None

    total = 0.0
    for kind in pricing.KINDS:
        count = usage.get(kind) or 0
        if count <= 0:
            continue
        amount = (count / 1_000_000.0) * rates.get(kind, 0.0)
        COST_INJECTED.labels(kind=kind).inc(amount)
        total += amount
    return total


def record_prefix_cost(prefix_tokens: int, turns: int, model: str,
                       provider: str = "", on=None):
    """Price a session-start injection over the turns it was actually re-read.

    This is the correction to the naive figure. `fact_tokens_total` counts
    the preamble once; the provider charges a cache write plus a read per
    later turn. The ratio between the two is published as a histogram so
    the size of the error is visible, not just the corrected number.
    """
    import pricing

    real = pricing.session_prefix_cost(prefix_tokens, turns, model, provider, on)
    if real is None:
        UNPRICED.labels(reason="unknown_model").inc()
        return None
    PREFIX_COST.inc(real)

    naive = pricing.cost_usd({"input": prefix_tokens}, model, provider, on)
    if naive and naive > 0:
        PREFIX_TURN_MULTIPLIER.observe(real / naive)
    return real


def record_cost_avoided(tokens: int, model: str, provider: str = "", on=None):
    """Price work that memory replaced, on the same catalogue as the cost side.

    Deliberately priced as fresh input rather than as a cache read:
    exploration AgentHive prevented would have been new content each time,
    not a re-read of a stable prefix.
    """
    import pricing

    amount = pricing.cost_usd({"input": max(tokens, 0)}, model, provider, on)
    if amount is None:
        UNPRICED.labels(reason="unknown_model").inc()
        return None
    COST_AVOIDED.inc(amount)
    return amount


# AgentHive's OWN response cache for retrievals. Renamed in 1.13: the
# old `agenthive_cache_*` names read as if they described the provider's
# prompt cache, which is a different thing costed on a different scale
# (see the cost counters above). Confusing the two makes a retrieval-cache
# hit look like a token saving it is not. The old names are still emitted
# so existing dashboards keep working, and will be removed in 2.0.
RETRIEVAL_CACHE_HITS = Counter(
    "agenthive_retrieval_cache_hits_total",
    "Hits on AgentHive's own response cache for retrievals - one fewer "
    "graph traversal. NOT the provider's prompt cache.",
    registry=REGISTRY,
)
RETRIEVAL_CACHE_MISSES = Counter(
    "agenthive_retrieval_cache_misses_total",
    "Misses on AgentHive's own response cache for retrievals.",
    registry=REGISTRY,
)
CROSS_USER_CACHE_HITS = Counter(
    "agenthive_cross_user_cache_hits_total",
    "Retrieval-cache hits served to a different user than the one who "
    "populated the entry - a different teammate benefiting from context "
    "someone else's session already pulled, i.e. the graph acting as "
    "shared (not per-user) memory.",
    registry=REGISTRY,
)

# Deprecated aliases, emitted for one major version.
# ---------------------------------------------------------------------------
# Measured usage: the numbers AgentHive did NOT produce about itself.
#
# Every other counter in this file is AgentHive reporting on its own
# behaviour. These come from the harness's transcript, read by a hook
# that has no stake in the answer, and they are labelled by arm so the
# only question that matters - did sessions cost less with this thing
# running - can be asked of real sessions rather than of a baseline
# AgentHive picked for itself.
# ---------------------------------------------------------------------------

MEASURED_TOKENS = Counter(
    "agenthive_measured_tokens_total",
    "Tokens the provider actually billed, read from the harness trace, "
    "split by kind and by whether AgentHive was involved.",
    ["kind", "arm"], registry=REGISTRY,  # arm: with_agenthive | without_agenthive
)
MEASURED_COST = Counter(
    "agenthive_measured_cost_usd_total",
    "Estimated dollars actually spent, by arm. The difference between "
    "the two arms is the whole claim, and it is allowed to come out "
    "negative.",
    ["arm"], registry=REGISTRY,
)
MEASURED_SESSIONS = Counter(
    "agenthive_measured_sessions_total",
    "Sessions with measured usage, by runtime and arm. The denominator "
    "for every per-session figure.",
    ["runtime", "arm"], registry=REGISTRY,
)
TOOL_DEF_TOKENS = Counter(
    "agenthive_tool_definition_tokens_total",
    "Tokens of tool definitions carried in prompts, and how many of "
    "those tools were ever called. Definitions are billed on every "
    "request of a session whether or not anything invokes them, so a "
    "large loaded/called gap is a standing charge, not a one-off.",
    ["called"], registry=REGISTRY,  # called: yes | no
)
MEASURED_SESSION_COST = Histogram(
    "agenthive_measured_session_cost_usd",
    "Cost per session, by arm. The distribution matters more than the "
    "mean: memory that helps typical sessions and wrecks a few is a "
    "different result from one that helps everything a little.",
    ["arm"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 25),
    registry=REGISTRY,
)


def record_measured_usage(report: dict, cost_usd=None):
    """One measured session, from the plugin's trace reader.

    Never raises: this runs inside a request handler and a malformed
    field in a usage report should cost that report, not the session
    that sent it.
    """
    arm = "with_agenthive" if report.get("agenthive_used") else "without_agenthive"
    runtime = str(report.get("runtime") or "unknown")[:20]

    for field, kind in (("input_tokens", "input"),
                        ("output_tokens", "output"),
                        ("cache_write_tokens", "cache_write"),
                        ("cache_read_tokens", "cache_read")):
        try:
            count = int(report.get(field) or 0)
        except (TypeError, ValueError):
            continue
        if count > 0:
            MEASURED_TOKENS.labels(kind=kind, arm=arm).inc(count)

    MEASURED_SESSIONS.labels(runtime=runtime, arm=arm).inc()

    try:
        loaded = int(report.get("tools_loaded") or 0)
        called = int(report.get("tools_called") or 0)
        def_tokens = int(report.get("tool_def_tokens") or 0)
    except (TypeError, ValueError):
        loaded = called = def_tokens = 0
    if loaded > 0 and def_tokens > 0:
        # Split the definition tokens by the called/uncalled ratio. An
        # approximation, but the useful one: the uncalled share is the
        # number worth acting on.
        called = min(called, loaded)
        used_share = def_tokens * called // loaded
        TOOL_DEF_TOKENS.labels(called="yes").inc(used_share)
        TOOL_DEF_TOKENS.labels(called="no").inc(def_tokens - used_share)

    if cost_usd is not None:
        MEASURED_COST.labels(arm=arm).inc(max(float(cost_usd), 0.0))
        MEASURED_SESSION_COST.labels(arm=arm).observe(max(float(cost_usd), 0.0))
    else:
        UNPRICED.labels(reason="unknown_model").inc()

CACHE_HITS = Counter(
    "agenthive_cache_hits_total",
    "DEPRECATED, use agenthive_retrieval_cache_hits_total. Named before "
    "prompt caching made the word ambiguous; removed in 2.0.",
    registry=REGISTRY,
)
CACHE_MISSES = Counter(
    "agenthive_cache_misses_total",
    "DEPRECATED, use agenthive_retrieval_cache_misses_total. Removed in 2.0.",
    registry=REGISTRY,
)

_STORE = None


def bind_store(store):
    """Called once from server.py after the Store is constructed, so the
    DB-backed gauges below have something to query at scrape time."""
    global _STORE
    _STORE = store


class DbStatsCollector:
    """A custom collector queries the DB fresh on every /metrics scrape,
    rather than us trying to keep gauges in sync on every write - simpler
    and always correct, at the cost of one cheap query per scrape."""

    def collect(self):
        nodes_by_status = GaugeMetricFamily(
            "agenthive_memory_nodes",
            "Current memory node count by status, across all teams",
            labels=["status"],
        )
        active_users = GaugeMetricFamily(
            "agenthive_active_users",
            "Non-revoked users, across all teams",
        )
        teams = GaugeMetricFamily("agenthive_teams", "Total teams")
        by_tier = GaugeMetricFamily(
            "agenthive_memory_nodes_by_tier",
            "Approved memory nodes by tier, across all teams",
            labels=["tier"],
        )
        open_gaps = GaugeMetricFamily(
            "agenthive_open_gaps",
            "Distinct anchors currently returning nothing, across all teams",
        )
        oldest_pending = GaugeMetricFamily(
            "agenthive_oldest_pending_age_seconds",
            "Age of the longest-waiting unreviewed node. Pending memory is "
            "invisible to retrieval, so this climbing is context quietly "
            "degrading for every agent on the team.",
        )
        aliases = GaugeMetricFamily(
            "agenthive_anchor_aliases",
            "Phrasings a human has mapped to a node, across all teams. Each "
            "one converts a repeat miss into a permanent exact hit.",
        )
        disputed = GaugeMetricFamily(
            "agenthive_disputed_nodes",
            "Approved nodes a later session has contradicted and nobody has "
            "resolved. Unlike a pending node, these are being SERVED.",
        )
        by_grade = GaugeMetricFamily(
            "agenthive_approved_nodes_by_usefulness",
            "Approved notes by how much use they would be to an agent "
            "(A-E, or ungraded for rows written before grading existed). "
            "This is the shape of the graph's actual worth: a thousand "
            "nodes that are mostly D and E is a thousand nodes nothing "
            "can use.",
            labels=["grade"],
        )
        db_up = GaugeMetricFamily(
            "agenthive_db_up", "1 when the storage backend answers, 0 when it does not"
        )

        if _STORE is not None:
            try:
                counts = _STORE.global_node_status_counts()
                for status, count in counts.items():
                    nodes_by_status.add_metric([status], count)
                active_users.add_metric([], _STORE.global_active_user_count())
                teams.add_metric([], _STORE.global_team_count())
                for tier, count in _STORE.global_tier_counts().items():
                    by_tier.add_metric([tier], count)
                open_gaps.add_metric([], _STORE.global_open_gap_count())
                oldest_pending.add_metric([], _STORE.global_oldest_pending_age_seconds())
                aliases.add_metric([], _STORE.global_alias_count())
                disputed.add_metric([], _STORE.global_disputed_count())
                for grade, count in _STORE.global_usefulness_histogram().items():
                    by_grade.add_metric([grade], count)
                db_up.add_metric([], 1 if _STORE.healthcheck() else 0)
            except Exception:
                # A metrics scrape must never 500 the process. db_up is
                # emitted here as well: if the queries above threw, the
                # backend is exactly what is wrong, and reporting nothing
                # would turn an outage into silence.
                db_up.add_metric([], 0)

        yield nodes_by_status
        yield active_users
        yield teams
        yield by_tier
        yield open_gaps
        yield oldest_pending
        yield aliases
        yield disputed
        yield by_grade
        yield db_up


REGISTRY.register(DbStatsCollector())


def record_write(auto_approved: bool, tags=None):
    MEMORY_WRITES.labels(status="auto_approved" if auto_approved else "pending").inc()
    # Reserved vocabulary only - free-form tags are caller-controlled and
    # would make this label unbounded, which is how a metrics endpoint
    # becomes a memory leak.
    from governance import RESERVED_TAGS

    present = RESERVED_TAGS & {str(t).strip().lower() for t in (tags or [])}
    for tag in present or {"none"}:
        WRITES_BY_RESERVED_TAG.labels(tag=tag).inc()


def record_review(approved: bool, latency_seconds: float = None):
    MEMORY_REVIEWS.labels(decision="approved" if approved else "rejected").inc()
    if latency_seconds is not None and latency_seconds >= 0:
        REVIEW_LATENCY.observe(latency_seconds)


def record_auth_failure(reason: str):
    if reason in ("missing_header", "unknown", "revoked", "expired"):
        AUTH_FAILURES.labels(reason=reason).inc()


def record_retrieval(result: dict, cache_status: str, cross_user: bool, mode: str = "full"):
    """cache_status: 'hit' | 'miss' | 'disabled'. mode: 'full' | 'index'.

    Token avoidance is counted only when a note was returned. An empty
    neighborhood did not spare the caller a full-graph dump; it spared
    them nothing, because there was nothing to fold into context.

    `mode` deliberately does NOT change tokens_avoided. In index mode the
    response really is tiny, so computing avoided from what was sent would
    make the headline number jump the moment a caller switches mode - and
    then jump again, in the same direction, when it fetches the bodies
    back. Avoidance stays defined against the full neighborhood either
    way, and the index/fetch pair is tracked on its own counters so the
    net can be worked out rather than assumed."""
    RETRIEVALS.inc()
    RETRIEVAL_MODE.labels(mode=mode).inc()
    resolution = result.get("resolution")
    if resolution in ("exact", "alias", "fallback", "none"):
        ANCHOR_RESOLUTION.labels(resolution=resolution).inc()
    NEIGHBORHOOD_SIZE.observe(result.get("neighborhood_count") or 0)
    served = result.get("approx_tokens", 0) or 0
    TOKENS_SERVED.inc(served)
    TOKENS_INJECTED.inc(served)

    # In index mode `served` is titles only, so the full-neighborhood cost
    # has to come from the field project_index() preserved for exactly this.
    full_neighborhood = (
        result.get("approx_tokens_full_neighborhood") if mode == "index" else served
    ) or 0

    if (result.get("neighborhood_count") or 0) > 0:
        RETRIEVAL_HITS.inc()
        avoided = max((result.get("approx_tokens_full_team", 0) or 0) - full_neighborhood, 0)
        TOKENS_AVOIDED.inc(avoided)
        REDUCTION_PCT.observe(result.get("reduction_pct", 0) or 0)
        if mode == "index":
            INDEX_TOKENS_WITHHELD.inc(max(full_neighborhood - served, 0))
    else:
        RETRIEVAL_EMPTY.inc()
    if cache_status == "hit":
        RETRIEVAL_CACHE_HITS.inc()
        CACHE_HITS.inc()  # deprecated alias
        if cross_user:
            CROSS_USER_CACHE_HITS.inc()
    elif cache_status == "miss":
        RETRIEVAL_CACHE_MISSES.inc()
        CACHE_MISSES.inc()  # deprecated alias


def render() -> bytes:
    return generate_latest(REGISTRY)


CONTENT_TYPE = CONTENT_TYPE_LATEST


def record_fetch(result: dict):
    """The paying half of progressive disclosure. Counted separately from
    retrievals so the two are never conflated in a dashboard."""
    FETCHES.inc()
    served = result.get("approx_tokens", 0) or 0
    FETCH_TOKENS_SERVED.inc(served)
    TOKENS_SERVED.inc(served)
    FETCH_NODES.labels(outcome="served").inc(result.get("node_count", 0) or 0)
    FETCH_NODES.labels(outcome="missing").inc(len(result.get("missing") or []))


def record_private_stripped(blocks: int):
    if blocks > 0:
        PRIVATE_BLOCKS_STRIPPED.inc(blocks)


def record_auto_approve_blocked():
    AUTO_APPROVE_BLOCKED.inc()


def record_gap_closed(misses_recovered: int):
    """One anchor that used to return nothing now returns something."""
    GAPS_CLOSED.inc()
    GAP_MISSES_RECOVERED.inc(max(misses_recovered, 0))


def record_tier_changes(applied):
    """applied: an iterable of {"direction": "promote"|"demote"}."""
    for change in applied:
        direction = change.get("direction")
        if direction in ("promote", "demote"):
            TIER_CHANGES.labels(direction=direction).inc()


def record_proposals(kind: str, count: int):
    if count > 0:
        PROPOSALS.labels(kind=kind).inc(count)


def record_auto_reject(reason: str):
    """Bucket the free-text reason into a bounded label. The reason
    string contains node and rule ids, which must never become one."""
    text = (reason or "").lower()
    if "identical to approved" in text:
        cause = "duplicate"
    elif "characters" in text:
        cause = "trivial"
    else:
        cause = "rule"
    AUTO_REJECTED.labels(cause=cause).inc()


def record_feedback(verdict: str):
    if verdict in ("confirmed", "contradicted"):
        FEEDBACK.labels(verdict=verdict).inc()


def record_session_report(outcome: str = None, turns=None, arm: str = "served"):
    if outcome in ("succeeded", "partial", "failed", "unknown"):
        SESSION_OUTCOMES.labels(outcome=outcome, arm=arm).inc()
    try:
        if turns:
            SESSION_TURNS.observe(int(turns))
    except (TypeError, ValueError):
        pass


def record_work_survival(survived: bool):
    WORK_SURVIVAL.labels(survived="yes" if survived else "no").inc()


def record_holdout():
    HOLDOUT.inc()


def record_auto_index():
    AUTO_INDEX.inc()


_LAST_FACTS_FINGERPRINT: dict[str, str] = {}


def record_facts_served(count: int, tokens: int, fingerprint: str = ""):
    """One session-start fact injection.

    `fingerprint` is what makes the cache story measurable. The block
    goes into the provider's cached prefix, so a change to it costs a
    cache write for every session that follows. Counting how often the
    block actually changed separates "memory is expensive" from
    "memory keeps reshuffling itself", which are different problems
    with different fixes.
    """
    FACTS_SERVED.inc()
    FACT_TOKENS.inc(max(tokens, 0))
    TOKENS_INJECTED.inc(max(tokens, 0))
    if not fingerprint:
        return
    previous = _LAST_FACTS_FINGERPRINT.get("value")
    if previous is None:
        _LAST_FACTS_FINGERPRINT["value"] = fingerprint
        return
    if previous != fingerprint:
        FACTS_PREFIX_CHANGED.inc()
        _LAST_FACTS_FINGERPRINT["value"] = fingerprint


def record_title_quality(quality: dict) -> None:
    """One title, scored for findability before it was stored."""
    TITLE_QUALITY.observe(quality.get("score", 0))
    if not quality.get("findable"):
        TITLES_REFUSED.inc()


def record_usefulness(graded: dict) -> None:
    """One note, graded for what an agent could do with it."""
    USEFULNESS.observe(graded.get("score", 0))
    grade = graded.get("grade")
    if grade:
        USEFULNESS_GRADE.labels(grade=grade).inc()
