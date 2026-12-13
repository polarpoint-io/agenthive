---
title: "AgentHive - shared memory for a team of coding agents"
marp: true
theme: agenthive
transition: fade
size: "16:9"
lang: en-GB
paginate: true
header: "AgentHive"
footer: "polarpoint-io/agenthive"
---

<!-- _class: lead -->
<!-- _paginate: false -->

# AgentHive

## Shared, reviewed memory for a team of coding agents

### How it works, and where the time and tokens actually go

---

# The problem it solves

Every agent session starts from nothing.

One engineer's agent spends forty minutes finding that pgbouncer's
`max_client_conn` was the cause. Next week, a teammate's agent spends
forty minutes finding the same thing.

The knowledge existed. It just had nowhere to live that the second
agent could reach.

> Per-agent memory makes an agent better at repeating itself.
> Team memory makes the **team** better.

---

# What it is

A **team / agent / task graph** of memory nodes, retrieved by walking
outward from an anchor.

Three properties that follow from that shape:

- **Scoped.** Memory never crosses a team boundary — enforced at the query layer.
- **Reviewed.** Everything an agent writes lands `pending` and is invisible until a human approves it.
- **Bounded.** Retrieval returns a neighbourhood and tells you what it costs, rather than a dump.

---

# Two calls, not every call

```python
# at the start of a session
context = client.retrieve_context("Postgres connection pool exhaustion")

# at the end
client.log_session(title="...", body="...", tags=["bugfix"])
```

There is **no proxy** in front of your LLM traffic. Nothing intercepts
or enriches every request.

That is a deliberate design decision, not a missing feature — it is
what keeps the system auditable and keeps its cost predictable.

---

# The gate is the point

Every write starts `pending`. It is invisible to every other agent, in
every session, until an admin approves it.

That sounds like friction. It is the thing that makes shared memory
safe to use:

- An agent cannot poison what every other agent will read.
- A wrong note is caught once, by a person, instead of silently
  compounding across a team.
- `auto_approve_rules` skip review for the categories you have learned
  you never reject.

---

<!-- _class: stat -->

# 2,300 → 500

## tokens for the same retrieval, when the agent only needs one of five notes

---

# Where the tokens go

![center w:900](../diagrams/retrieval-disclosure.svg)

---

# Progressive disclosure

`retrieve_context` answers *"what is near this anchor, and here is all
of it"* — one round trip, nothing wasted on a second call.

`mode=index` runs the **same traversal** and withholds the bodies:
ids, titles, tiers, tags, and what each body would cost. The agent
picks; `fetch_nodes` returns only those.

One cache entry serves both modes, so an index call and a full call
share cache hits — including **cross-user** hits, which is the figure
that evidences shared rather than per-agent memory.

---

<!-- _class: caveat -->

# When it saves nothing

An agent that indexes five nodes and then fetches all five has saved
**nothing** and spent an extra round trip.

So the metrics do not pretend otherwise:

- `tokens_avoided_total` is computed against the full neighbourhood in **both** modes.
- `index_tokens_withheld_total` minus `fetch_tokens_served_total` is the real saving.
- If that difference trends to zero, the layer is costing a round trip and buying nothing — and the dashboard says so.

A number that can only go up is not a measurement.

---

# The additive problem

Everything so far **adds** to a context window. Retrieval injects notes;
notes cost tokens; tokens are the thing we claimed to reduce.

Memory only reduces a bill if it **replaces** something — if a session
that would have spent fifteen turns discovering which build command
works instead reads one line and starts.

That is one feature, not a side effect of the others:

**Environment facts.** Tagged `env-fact`, capped at 200 characters,
injected at session start with no anchor and no tool call. The session
never runs the exploration.

`tokens_injected_total` sits next to `tokens_avoided_total` in Grafana
so the subtraction is visible, including when it comes out negative.

---

# Four things that cannot wait for the model

An MCP tool runs when the model decides to call it. These four cannot:

| | |
|---|---|
| **Facts** | must land before the first turn |
| **Tool pruning** | measures tools the model never mentions |
| **Loop guard** | fires precisely when the model is not noticing |
| **Session backstop** | runs when the session already crashed |

So they are hooks, not tools — spawned by the harness, outside the loop.
**A hook cannot call an MCP tool**, which is why the plugin talks to the
API directly rather than through the server next door.

One implementation, three manifests: Claude Code, VS Code, Cursor.

---

# Tool pruning

Loaded tool definitions are billed on every request of every session,
whether or not anything calls them.

The plugin records which ones a session actually used, pools that
**across the team**, and proposes a deny list once several people agree.

One person not using a tool is a preference. Six people not using it
across unrelated sessions is evidence.

Nothing is removed without an explicit `agenthive toolprune apply`, and
`restore` takes back exactly what was written — never a rule you added.

---

# Where the time goes

Tokens are the visible cost. The expensive one is a retrieval that
returns **nothing**.

A miss costs a round trip, then the agent does the work from scratch,
then it often logs a note duplicating one already in the graph under a
different title. Three costs, one failed lookup.

```python
client.report_gaps()   # what this team keeps looking for and never finds
```

Called at session start, it turns "nobody wrote this" into a known,
countable, closeable thing.

---

# Aliases: the cheap half of semantic search

Resolution is exact title, then token overlap. "pg pool dying" finds
nothing even when a note answers it exactly.

```python
admin.create_alias("pg pool dying", node_id)
```

Recorded once, by the reviewer who was already clearing that gap. Every
later session phrasing it that way gets an exact hit.

No embeddings, no model, no dependency — a **person** did the matching,
and the answer is reusable. Order is exact title → alias → fallback,
because a recorded answer should always beat a guess.

---

# Sessions that never log

`log_session` only runs when the model remembers to call it. The
sessions most worth recording are the ones that **crashed**, hit the
context limit, or ended when someone closed the terminal.

A lifecycle hook fires regardless — but a hook cannot call an MCP tool,
so it needs its own route to the API. That is `agenthive-log`.

It is a **backstop, not a second writer**: when the agent logged
properly, it writes nothing. When it did not, it records that the gap
exists so a human can see it.

---

# The graph improves itself

![center w:860](../diagrams/improvement-loop.svg)

---

# Four proposals, no model

| From | Proposal |
|---|---|
| Nodes co-retrieved but not linked | the edge the graph is missing |
| Who retrieves what, how often | tier promotion and demotion |
| Anchors that keep missing | gaps worth filling |
| Your own approve / reject history | auto-approve rules you already justified |

Everything here is **arithmetic over rows**. Nothing calls an LLM —
memory that rewrites itself with a model is memory you can no longer
audit.

And nothing applies itself. The system proposes; a human disposes.

---

# Automating the gate — half of it

**Rejection is safe to automate.** Its failure mode is a lost note
somebody can write again.

**Approval is not.** Its failure mode is a bad memory visible to every
agent for as long as it stays approved.

So: duplicates and rule-matched writes are rejected outright, the queue
is **triaged** by what is waiting on it rather than by age, and approval
still needs a rule a human wrote.

A reserved tag like `security_alert` is beyond automation in *both*
directions — auto-approving one hides it, auto-rejecting one discards it.

---

# Is this note worth anything?

Not to you, reading the queue. To the agent served it **alone**, months
later, with the conversation gone.

| | |
|---|---|
| **Findable** | retrieval matches titles and nothing else |
| **Actionable** | a command, a path, a setting — or a feeling about the system |
| **Self-contained** | "as discussed above" points at nothing by then |
| **Durable** | a fact, or a moment |
| **Corroborated** | did it hold up for somebody else |

Graded A–E at write time. No model — five string tests on one short
note, so it is free, deterministic, and explainable.

**A has to be earned.** A perfect note written today is a B. Only a
later session confirming it carries it to A.

---

# The write gate, in order

![The write gate](../diagrams/write-gate.svg)

Each step refuses for a different reason, and the order is the
argument: findable before owned, owned before graded, and a reserved
tag before any rule at all.

---

# The grade opens the gate, carefully

An auto-approve rule can require a minimum grade — alone, or with a tag
or an agent.

Three bounds, because this loosens the only guarantee we make:

- **Reserved tags win.** Checked before any rule. No grade publishes a
  `security_alert` unreviewed.
- **Conditions are ANDed.** Adding a grade *narrows* a rule. The safe
  direction to be wrong in.
- **Grade A is refused.** It needs corroboration a new note cannot
  have, so the rule would never fire — and a silently dead rule is
  worse than none.

The grade says an agent **could use** this note. It does not say the
note is **true**. Turning this on trades review for speed, knowingly.

---

# Proving it, including when it fails

| Metric | Answers |
|---|---|
| `gaps_closed_total` | did the graph learn what people kept asking for |
| `index_tokens_withheld` − `fetch_tokens_served` | the real token saving, net |
| `cross_user_cache_hits_total` | is this shared memory or per-agent memory |
| `oldest_pending_age_seconds` | is the review queue silently degrading everyone |
| `anchor_resolution_total{fallback}` | do titles match how people actually phrase things |

The second-most-likely failure is proposals raised and ignored. It
errors nowhere, so there is a query for it.

---

# What it deliberately is not

- **No LLM-request proxy.** Two calls per session, not every call.
- **No model anywhere.** Not in the write path, not in the review path, not in the plugin — the loop guard counts repeated failures locally.
- **No cross-team sharing.** Not configurable, enforced at the query layer.
- **No automatic approval.** Only on a rule a human wrote.

Each of these is a decision recorded in `ADR.md`, not a gap in the
roadmap.

---

# Running it

```bash
python3 server.py --port 8790 --db agenthive.db   # that's the whole deploy
docker compose up -d --build                       # single host
helm install agenthive helm/agenthive              # Kubernetes
```

SQLite by default, Postgres when you need concurrent writers, Redis once
you run more than one replica. Same schema, same code path.

Cursor and Claude Code get the tools natively through
[`agenthive-mcp`](https://github.com/polarpoint-io/agenthive-mcp).

---

<!-- _class: lead -->
<!-- _paginate: false -->

# Start here

## `ONBOARDING.md` — zero to a team using it

### github.com/polarpoint-io/agenthive
