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

NEVER_AUTO_APPROVE = frozenset({"security_alert", "sensitive"})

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
