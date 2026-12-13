"""
governance.py - write-path policy: what a memory node is allowed to say,
and what it is allowed to skip.

Three small rules that all belong to the moment a node is written, before
it reaches storage or the review queue:

1. RESERVED_TAGS is a fixed vocabulary layered on top of the free-form
   tags a caller can already send. Nothing rejects an unreserved tag -
   this is a convention with teeth, not a schema. Its value is that the
   index layer (see retrieval.project_index) returns tags, so an agent
   can decide which bodies are worth fetching without reading any of
   them, and a reviewer can filter the queue by kind rather than by eye.

2. NEVER_AUTO_APPROVE is the guardrail that makes the vocabulary worth
   having. An auto-approve rule exists to skip review for things a team
   has learned it never rejects (see db.find_matching_rule). A node
   tagged security_alert or sensitive is the opposite case by
   definition, so rule matching is skipped for it entirely - including
   when the rule matched on agent_id rather than on a tag, which is the
   case a tag-only check would miss. Fail closed: an admin can still
   approve it by hand in a second, but nothing auto-approves it by
   accident.

3. strip_private() removes <private>...</private> blocks before the node
   is stored. This is NOT a replacement for the approval gate - the gate
   is a human reading the thing. It is a different control at a
   different moment: the gate catches a leaked secret after it is
   already in the database and rendered in an admin's browser, whereas
   this never writes it down. Both, not either.

   An unclosed <private> strips to the end of the text on purpose. The
   alternative - treating a malformed tag as literal text - stores
   exactly the content the author was trying to withhold, which is the
   wrong way round for a failure nobody will notice.
"""

import re

RESERVED_TAGS = frozenset({"decision", "bugfix", "security_alert", "sensitive",
                           "env-fact"})

# An environment fact is injected into EVERY session for this team,
# unconditionally, without an anchor and without the agent asking. That
# is what makes it worth tokens - it substitutes for exploration the
# agent would otherwise pay for - and also what makes it dangerous, so
# it is held to a length no ordinary note is.
#
# "tests: python -m pytest -q" is a fact. Three paragraphs about why the
# test runner was changed is a note, and belongs in the graph the normal
# way, reachable by anchor.
MAX_FACT_CHARS = 200

# An env-fact is here for a different reason from the other two, and a
# more mechanical one: it is the only write whose blast radius is every
# session on the team. Facts are injected unasked, with no anchor, into
# the cached prefix of every conversation - so one wrong fact is served
# to everybody, repeatedly, until somebody notices and traces it back.
#
# Grade-based auto-approval made that reachable. A rule saying "approve
# anything graded B or better" would happily wave through a fact, and
# the grade measures whether a note is well formed, not whether it is
# true. A note force-fed to the whole team has to have had a person
# look at it; that is the entire premise of the gate, and the one place
# it must not be negotiable.
NEVER_AUTO_APPROVE = frozenset({"security_alert", "sensitive", "env-fact"})

# The same set, named for what it means on the rejection side. A
# security_alert must reach a human whichever direction the automation
# would have sent it: auto-approving one hides it, and auto-rejecting one
# discards it, and both are worse than a slow queue.
ALWAYS_HUMAN = NEVER_AUTO_APPROVE

_PRIVATE_BLOCK = re.compile(r"<private>.*?</private>", re.DOTALL | re.IGNORECASE)
_PRIVATE_UNCLOSED = re.compile(r"<private>.*\Z", re.DOTALL | re.IGNORECASE)

REDACTION_MARKER = "[redacted]"


def blocks_auto_approve(tags) -> bool:
    """True when this node's tags forbid auto-approval, whatever rule
    would otherwise have matched it."""
    return bool(NEVER_AUTO_APPROVE & {str(t).strip().lower() for t in (tags or [])})


def strip_private(text: str) -> tuple:
    """Return (cleaned_text, blocks_removed).

    Leaves a visible marker rather than deleting silently: a reviewer
    seeing '[redacted]' knows something was withheld on purpose and can
    ask, where a seamless gap reads as the whole story."""
    if not text or "<private" not in text.lower():
        return text, 0

    cleaned, closed = _PRIVATE_BLOCK.subn(REDACTION_MARKER, text)
    cleaned, unclosed = _PRIVATE_UNCLOSED.subn(REDACTION_MARKER, cleaned)
    return cleaned, closed + unclosed


def needs_human(tags) -> bool:
    """True when this node's tags put it beyond any automatic decision,
    in either direction. See ALWAYS_HUMAN."""
    return bool(ALWAYS_HUMAN & {str(t).strip().lower() for t in (tags or [])})


def trivial_body(body: str, min_chars: int) -> bool:
    """True when there is not enough here to be worth a reviewer's time.

    Measured after stripping whitespace and redaction markers, so a node
    whose entire content was <private> does not pass as substantial on
    the strength of the marker left behind."""
    if not min_chars or min_chars <= 0:
        return False
    cleaned = (body or "").replace(REDACTION_MARKER, "").strip()
    return len(cleaned) < min_chars


def normalise_for_duplicate(title: str, body: str) -> str:
    """Key for exact-duplicate detection.

    Title AND body, both normalised for case and surrounding whitespace.
    Title alone would be wrong: an agent relogging the same title with a
    better body is an improvement, and discarding it as a duplicate
    would lose the improvement and leave the weaker note in place."""
    return (title or "").strip().lower() + "\x00" + " ".join((body or "").split()).lower()


def is_fact(tags) -> bool:
    return "env-fact" in {str(t).strip().lower() for t in (tags or [])}


def fact_too_long(body: str) -> bool:
    return len((body or "").strip()) > MAX_FACT_CHARS


# ---------------------------------------------------------------------------
# Is this title findable?
#
# Retrieval matches an anchor against node TITLES, as whole-word tokens,
# and never searches the body (retrieval.py). A note's entire chance of
# ever being served therefore rests on its title - and until now nothing
# checked titles at all. Everything above validates tags, length,
# duplication and secrets; a note titled "Session summary" passed all of
# it and then sat in the graph forever, unreachable, costing review time
# on the way in and nothing but noise afterwards.
#
# These checks are the cheapest quality gate available: they run on one
# short string, need no model, and catch the failure that makes memory
# feel useless even when it is full.
# ---------------------------------------------------------------------------

#: Words that carry no search intent. A title made only of these cannot
#: be matched by anyone who does not already know it exists.
_EMPTY_WORDS = frozenset({
    "a", "an", "and", "the", "of", "for", "to", "in", "on", "with", "from",
    "about", "some", "misc", "miscellaneous", "notes", "note", "summary",
    "session", "update", "updates", "changes", "change", "work", "stuff",
    "things", "thing", "fix", "fixes", "fixed", "various", "general",
    "today", "yesterday", "wip", "tmp", "temp", "test", "testing", "todo",
    "draft", "untitled", "new", "old", "final", "latest", "current",
})

#: Narrative openers. "Fixed the login bug" reads naturally and is
#: unfindable: nobody searching later types the past tense of what
#: somebody else did.
_NARRATIVE_START = re.compile(
    r"^\s*(i|we|you|they|it)\b|"
    r"^\s*(fixed|added|removed|updated|changed|refactored|investigated|"
    r"tried|attempted|started|finished|completed|did|made|wrote)\b",
    re.IGNORECASE)

#: A bare date or timestamp anywhere in a title. Nobody searches a date.
_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2}|\d{2}/\d{2}/\d{2,4}|"
                   r"\d{4}\d{2}\d{2}T?\d{0,6})\b")

#: A file path or a path-shaped fragment. Every slash-separated part
#: becomes a token retrieval has to cover, so a path title is actively
#: harder to match than the same words without it.
_PATHLIKE = re.compile(r"[/\\]|\.(md|py|ts|tsx|js|yaml|yml|json|tf|sh|go|rs)\b",
                       re.IGNORECASE)

#: Beyond this many words, extra tokens dilute the match: retrieval
#: ranks a covering title by how few spare words it carries.
MAX_TITLE_WORDS = 10

#: Below this, there is not enough to match against.
MIN_TITLE_WORDS = 2

_WORD = re.compile(r"[a-z0-9][a-z0-9_-]*")


def title_quality(title: str) -> dict:
    """Score a title on whether retrieval could ever find it.

    Returns ``{"findable": bool, "score": 0-100, "reasons": [...],
    "suggestion": str}``. Reasons are written to be shown to whoever
    wrote the note, so each one says what is wrong and what would fix
    it, rather than naming a rule.

    This judges findability only. A findable title on a worthless note
    is still a worthless note, and that is what review is for.
    """
    raw = (title or "").strip()
    words = _WORD.findall(raw.lower())
    reasons = []
    score = 100

    if not words:
        return {"findable": False, "score": 0,
                "reasons": ["The title is empty. Retrieval matches titles "
                            "and nothing else, so this note can never be "
                            "served."],
                "suggestion": ""}

    # A date or a path fragment is a token, but not a token anybody
    # searches for, so it must not count toward the title carrying
    # meaning. Leaving them in was scoring "Session summary 2026-11-02"
    # as though the date were the subject.
    meaningful = [w for w in words
                  if w not in _EMPTY_WORDS
                  and not _DATE.search(w)
                  and not _PATHLIKE.search(w)
                  and not w.isdigit()]

    if not meaningful:
        score -= 80
        reasons.append(
            "Every word here is one people use to describe writing something "
            "down, not the thing itself. Name the subject: what would a "
            "teammate type when they hit this problem next year?")
    elif len(meaningful) < MIN_TITLE_WORDS:
        score -= 35
        reasons.append(
            f"Only '{meaningful[0]}' carries any search meaning. One word "
            "rarely matches how somebody phrases a question.")

    if _NARRATIVE_START.match(raw):
        score -= 35
        reasons.append(
            "This describes what someone did, in the past tense. Searches "
            "are about subjects, not events - 'Postgres connection pooling' "
            "gets found, 'Fixed the pooling bug' does not.")

    if _DATE.search(raw):
        score -= 30
        reasons.append(
            "There is a date in the title. Nobody searches for a date, and "
            "it is a spare token every real query then has to carry.")

    if _PATHLIKE.search(raw):
        score -= 35
        reasons.append(
            "This looks like a file path. Each slash-separated part becomes "
            "a word the search has to cover, so a path makes a note harder "
            "to find, not easier. Put the path in the body.")

    if len(words) > MAX_TITLE_WORDS:
        score -= 15
        reasons.append(
            f"At {len(words)} words this is long. Retrieval prefers the "
            "title with fewest spare words, so a shorter one about the same "
            "subject will always beat it.")

    score = max(0, min(100, score))
    return {
        "findable": score >= 50,
        "score": score,
        "reasons": reasons,
        "suggestion": " ".join(meaningful[:6]) if meaningful else "",
    }


def title_unfindable(title: str) -> bool:
    """True when a title is bad enough to be worth refusing."""
    return not title_quality(title)["findable"]


# ---------------------------------------------------------------------------
# How useful is this note to an AGENT?
#
# Not to a human reading the review queue - to the thing that will be
# served it, alone, in six weeks, with none of the conversation that
# produced it. That is a different question, and the answer is mostly
# mechanical:
#
#   findable       can retrieval match it at all (titles only)
#   actionable     does the body contain something to act on, or only
#                  something to feel - a command, a path, a setting, an
#                  error string, a number
#   self-contained does it still mean anything with the conversation
#                  gone. "As discussed above" is the single most common
#                  way a note becomes useless, and it is invisible at
#                  write time because the context is still there
#   durable        will it still be true next quarter
#   corroborated   has anybody confirmed or contradicted it in practice
#
# No model, here or anywhere else in AgentHive. These are string tests
# on one short note, which means the grade is free, deterministic, and
# explainable - a reviewer can be told exactly why something scored
# badly rather than being handed a number from a black box.
#
# This is advisory, not a gate. Unlike a title, which retrieval either
# matches or does not, body quality is a judgement, and refusing a write
# on a heuristic would lose real knowledge over a missing backtick.
# ---------------------------------------------------------------------------

#: Specifics an agent can actually do something with.
_ACTIONABLE = (
    re.compile(r"`[^`]+`"),                        # inline code
    re.compile(r"^\s{4,}\S", re.MULTILINE),        # indented block
    re.compile(r"\b[\w.-]+\.(py|ts|tsx|js|go|rs|yaml|yml|json|tf|sh|sql|toml|ini|conf)\b"),
    re.compile(r"\b[A-Z][A-Z0-9_]{3,}\b"),         # ENV_VARS, CONSTANTS
    re.compile(r"--[a-z][\w-]+"),                  # --flags
    re.compile(r"\b[\w.]+\s*=\s*[\w./\-]+"),         # setting=value
    re.compile(r"\b[a-z][a-z0-9_]*(\.[a-z0-9_]+){2,}\b"),  # dotted.config.keys
    re.compile(r"\b\d+(\.\d+)?\s?(ms|s|m|h|kb|mb|gb|%|x)\b", re.IGNORECASE),
    re.compile(r"\bhttps?://\S+"),
    re.compile(r"\b\d+\.\d+\.\d+\b"),              # versions
)

#: References to context the agent will not have. A note is served
#: alone; anything pointing "up" at a conversation points at nothing.
_DANGLING = re.compile(
    r"\b(as (discussed|mentioned|noted|above|below)|see above|see below|"
    r"the above|the below|as agreed|per our|this (pr|mr|ticket|thread|chat|"
    r"conversation|issue)\b|that (file|function|change)\b|earlier today|"
    r"the attached|see the (ticket|thread|chat))",
    re.IGNORECASE)

#: Language that dates a note: it describes a moment, not a fact.
_TRANSIENT = re.compile(
    r"\b(currently|right now|at the moment|for now|temporar(y|ily)|"
    r"today|yesterday|this (week|sprint|morning|afternoon)|"
    r"still (investigating|broken|failing)|wip|work in progress|"
    r"will (fix|investigate|look)|todo|tbd|pending investigation)\b",
    re.IGNORECASE)

#: Hedging with no payload. A note that is unsure about everything
#: cannot be acted on, whatever it is unsure about.
_HEDGE = re.compile(
    r"\b(maybe|possibly|might be|could be|not sure|unclear|seems to|"
    r"i think|probably|apparently|presumably)\b", re.IGNORECASE)

#: Below this a body has no room to say anything an agent can use.
USEFUL_MIN_BODY_CHARS = 60

#: A is deliberately out of reach for a brand-new note. A perfect one
#: written today tops out in the low 80s, and only corroboration - a
#: later session saying it held up in practice - carries it to A. That
#: is the honest shape: nothing has been shown to work until it has
#: worked for somebody other than its author.
GRADES = (
    (85, "A", "Proven in practice - serve it without hesitation"),
    (70, "B", "Well formed. Confirmation from a later session makes it an A"),
    (55, "C", "Usable, but an agent may not get much from it"),
    (35, "D", "Thin - likely to cost tokens and return nothing"),
    (0, "E", "An agent served this would be no better off"),
)


def _grade_for(score: int) -> tuple:
    for threshold, letter, meaning in GRADES:
        if score >= threshold:
            return letter, meaning
    return "E", GRADES[-1][2]


def usefulness(title: str, body: str, tags=None, confirmations: int = 0,
               contradictions: int = 0) -> dict:
    """Grade one note on how much use it would be to an agent.

    Returns ``{"score", "grade", "meaning", "reasons", "signals"}``.
    ``reasons`` are addressed to whoever wrote or is reviewing the note,
    so each says what is missing rather than naming a rule.

    ``confirmations`` and ``contradictions`` are optional: pass them to
    get the live grade, leave them out for the write-time grade. A note
    is never graded down for being new.
    """
    text = (body or "").strip()
    tags = set(tags or [])
    reasons = []
    signals = {}

    # --- findable: retrieval matches titles and nothing else ---
    title_score = title_quality(title)["score"]
    signals["findable"] = title_score
    score = title_score * 0.30

    if title_score < 80:
        reasons.append(
            "The title is weaker than the note deserves. Retrieval matches "
            "titles only, so this is the whole chance of it ever being "
            "served.")

    # --- actionable ---
    hits = sum(1 for pattern in _ACTIONABLE if pattern.search(text))
    signals["actionable_signals"] = hits
    score += min(hits, 2) / 2 * 25
    if hits == 0:
        reasons.append(
            "Nothing here an agent can act on - no command, path, setting, "
            "error string or number. A note that describes a feeling about "
            "the system costs tokens and changes nothing.")

    # --- self-contained ---
    dangling = _DANGLING.findall(text)
    signals["dangling_references"] = len(dangling)
    if dangling:
        score -= 20
        reasons.append(
            "It refers to context that will not be there. A note is served "
            "on its own, months later, with the conversation gone - "
            "'as discussed' and 'this PR' point at nothing by then.")
    else:
        score += 15

    # --- durable ---
    transient = _TRANSIENT.findall(text)
    signals["transient_language"] = len(transient)
    if transient:
        score -= 15
        reasons.append(
            "This describes a moment rather than a fact. Anything true "
            "only 'currently' will be quietly wrong later, and a wrong "
            "note is worse than a missing one.")
    else:
        score += 10

    hedges = len(_HEDGE.findall(text))
    signals["hedges"] = hedges
    if hedges >= 2 and hits == 0:
        score -= 10
        reasons.append(
            "Hedged throughout with nothing concrete under it. Either "
            "what was actually tried, or nothing.")

    # --- enough to say anything ---
    if len(text) < USEFUL_MIN_BODY_CHARS and "env-fact" not in tags:
        score -= 15
        reasons.append(
            f"At {len(text)} characters there is not room to be useful. "
            "What was the symptom, and what actually fixed it?")

    # --- scope: a fact is served unasked, so it earns its own weight ---
    if "env-fact" in tags:
        score += 10

    # --- corroboration, when asked for ---
    signals["confirmations"] = confirmations
    signals["contradictions"] = contradictions
    if contradictions:
        score -= 25 * min(contradictions, 2)
        reasons.append(
            f"Contradicted by {contradictions} later session(s). Until "
            "somebody resolves that, serving this is actively misleading.")
    elif confirmations:
        score += min(confirmations, 3) * 5

    score = max(0, min(100, round(score)))
    letter, meaning = _grade_for(score)
    return {"score": score, "grade": letter, "meaning": meaning,
            "reasons": reasons, "signals": signals}


# ---------------------------------------------------------------------------
# Facts that belong to another system.
#
# Some things have an owner, and it is not this one. A metric definition
# lives in the semantic layer; a schema lives in the migration; an SLO
# lives wherever the alerts are configured. When AgentHive stores a copy,
# three things follow, all bad:
#
#   it is a SECOND definition, so the two can disagree;
#   nothing updates it when the real one changes, so it goes stale
#   silently;
#   and an agent served the copy cannot tell it is a copy, so it will
#   cheerfully act on last quarter's definition of revenue.
#
# A wrong note is worse than a missing one, and a stale copy of an
# authoritative fact is the most reliable way to produce one. So notes
# that look like definitions are refused with a pointer to where the real
# thing lives, rather than stored.
#
# Off unless a team configures its authorities. AgentHive cannot guess
# that you run a semantic layer, and refusing writes on a guess would be
# worse than storing them.
# ---------------------------------------------------------------------------

#: Shapes that say "this is a definition of a thing owned elsewhere".
#: Matching the verb and the subject anywhere in the note was not narrow
#: enough: a note titled "Revenue dashboard connection resets" whose body
#: said "ECONNRESET means the peer closed the connection" was refused as
#: a metric definition. The verb and the subject were real and unrelated.
#:
#: They now have to sit in the same sentence, with the subject BEFORE the
#: verb and close to it - which is what "X is defined as Y" looks like,
#: and what an operational note about a revenue dashboard does not.
_DEFINITION = re.compile(
    r"\b(is (defined|calculated|computed) as|means|is the (sum|count|total|"
    r"ratio|number) of|equals)\b", re.IGNORECASE)

_OWNED_SUBJECT = {
    "metric": re.compile(
        r"\b(arr|mrr|ltv|cac|churn|revenue|bookings|dau|mau|nps|"
        r"conversion rate|retention|run rate|kpi|metric)\b", re.IGNORECASE),
    "schema": re.compile(
        r"\b(column|table|field|schema|primary key|foreign key)\b",
        re.IGNORECASE),
    "slo": re.compile(r"\b(slo|sla|error budget|availability target)\b",
                      re.IGNORECASE),
}


#: A subject this far ahead of the defining verb is probably its
#: subject. Beyond it, the two are most likely unrelated clauses that
#: happen to share a sentence.
_SUBJECT_WINDOW_WORDS = 8

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?;:])\s+|\n+")


def _definitions_in(title: str, body: str):
    """Yield (domain, sentence) for each sentence that defines something.

    A sentence qualifies when a defining verb has an owned subject
    shortly before it. The title is treated as its own sentence, so
    "How ARR is calculated" still counts, while a subject in the title
    cannot reach down and qualify a verb three sentences into the body.
    """
    sentences = [title or ""]
    sentences += _SENTENCE_SPLIT.split(body or "")

    for sentence in sentences:
        if not sentence.strip():
            continue
        verb = _DEFINITION.search(sentence)
        if not verb:
            continue
        before = sentence[:verb.start()]
        # Only the words immediately preceding the verb: its subject.
        window = " ".join(before.split()[-_SUBJECT_WINDOW_WORDS:])
        for domain, pattern in _OWNED_SUBJECT.items():
            if pattern.search(window):
                yield domain, sentence.strip()


def owned_elsewhere(title: str, body: str, authorities: dict):
    """Is this note a copy of something another system owns?

    ``authorities`` maps a domain ("metric", "schema", "slo") to where
    the real definition lives, as a string a human wrote - a URL, a repo
    path, a tool name. An empty mapping disables this entirely.

    Returns ``{"domain", "authority", "reason"}`` or None. It judges the
    note, never the author, and it says where to go instead: a refusal
    that does not tell you where the real thing lives just moves the
    problem.
    """
    if not authorities:
        return None

    for domain, sentence in _definitions_in(title, body):
        authority = authorities.get(domain)
        if authority:
            return {
                "domain": domain,
                "authority": authority,
                "reason": (
                    f"this reads like a {domain} definition, and {domain} "
                    f"definitions are owned by {authority}. A copy here "
                    "becomes a second definition that nothing updates: it "
                    "goes stale, an agent served it cannot tell it is a "
                    "copy, and a wrong note is worse than a missing one. "
                    "Record what you LEARNED - why it mattered here, what "
                    f"broke - and point at {authority} for the definition "
                    "itself."),
            }
    return None
