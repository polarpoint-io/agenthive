"""
pricing.py - what a token actually costs, as data rather than a constant.

AgentHive counted tokens and called the result a saving. Tokens are not
dollars. On current frontier models a cache read costs about a tenth of
fresh input and a cache write about a quarter more than it, so the same
token count can be a saving or an increase depending entirely on which
kind of token it was. A layer that injects context into a cached prefix
is on the expensive side of that ratio by default, which is why this
module exists before any of the counters that use it.

Three rules this file follows, all learned the hard way elsewhere:

1. **Prices are effective-dated.** A price that changed in March must
   not reprice February. Each entry carries the date it took effect and
   lookups take the date of the thing being priced, not today.
2. **Prices are provider-scoped.** The same model name served by two
   providers is two prices. Nothing here ever falls through to another
   provider's table because a name looked similar.
3. **Unknown is unknown.** A model this file does not recognise prices
   as ``None``, never as zero. Zero is a measurement; ``None`` is an
   admission, and the metrics layer keeps them apart.

Rates are US dollars per million tokens, at public list prices. They are
estimates: a team on a negotiated rate should set
``AGENTHIVE_PRICE_SCALE`` rather than edit this table, and anyone whose
bill must reconcile exactly should read it from their provider.
"""

from __future__ import annotations

import os
from datetime import date

# Per million tokens, in USD.
#
# Each model maps to a list of (effective_from, rates) newest last. A
# lookup walks backwards and takes the first entry at or before the date
# being priced, so adding a price change means appending one tuple and
# leaving history alone.
#
# "cache_write" is the premium path: writing a prefix into the cache
# costs more than sending it fresh, and you pay it once per distinct
# prefix. "cache_read" is what every subsequent turn pays to re-read
# that prefix, and it is the number that makes a long session cheap or
# expensive.
Rates = dict[str, float]

_CATALOG: dict[str, dict[str, list[tuple[date, Rates]]]] = {
    "anthropic": {
        "claude-opus-4": [
            (date(2024, 1, 1),
             {"input": 15.0, "output": 75.0, "cache_write": 18.75, "cache_read": 1.5}),
        ],
        "claude-sonnet-4": [
            (date(2024, 1, 1),
             {"input": 3.0, "output": 15.0, "cache_write": 3.75, "cache_read": 0.3}),
        ],
        "claude-haiku-4": [
            (date(2024, 1, 1),
             {"input": 0.8, "output": 4.0, "cache_write": 1.0, "cache_read": 0.08}),
        ],
        "claude-opus-5": [
            (date(2025, 1, 1),
             {"input": 15.0, "output": 75.0, "cache_write": 18.75, "cache_read": 1.5}),
        ],
        "claude-sonnet-5": [
            (date(2025, 1, 1),
             {"input": 3.0, "output": 15.0, "cache_write": 3.75, "cache_read": 0.3}),
        ],
        "claude-haiku-5": [
            (date(2025, 1, 1),
             {"input": 1.0, "output": 5.0, "cache_write": 1.25, "cache_read": 0.1}),
        ],
    },
    "openai": {
        "gpt-5": [
            (date(2025, 1, 1),
             {"input": 1.25, "output": 10.0, "cache_write": 1.25, "cache_read": 0.125}),
        ],
        "gpt-5-mini": [
            (date(2025, 1, 1),
             {"input": 0.25, "output": 2.0, "cache_write": 0.25, "cache_read": 0.025}),
        ],
        "o3": [
            (date(2025, 1, 1),
             {"input": 2.0, "output": 8.0, "cache_write": 2.0, "cache_read": 0.5}),
        ],
    },
    "google": {
        "gemini-2.5-pro": [
            (date(2025, 1, 1),
             {"input": 1.25, "output": 10.0, "cache_write": 1.625, "cache_read": 0.31}),
        ],
        "gemini-2.5-flash": [
            (date(2025, 1, 1),
             {"input": 0.3, "output": 2.5, "cache_write": 0.3833, "cache_read": 0.075}),
        ],
    },
}

#: What a team pays relative to list, for a negotiated rate. 1.0 is list.
PRICE_SCALE = max(0.0, min(1.0, float(os.environ.get("AGENTHIVE_PRICE_SCALE") or 1.0)))

#: Which kinds of token a usage record may carry. Anything else is dropped
#: rather than guessed at, so an unrecognised field cannot silently price
#: as input.
KINDS = ("input", "output", "cache_write", "cache_read")


def resolve(model: str, provider: str = "") -> tuple[str, str] | None:
    """Find the catalogue entry for a model name.

    Matching is longest-valid-prefix within one provider, because
    runtimes report names like ``claude-sonnet-5-20251101`` and a date
    suffix should not need a catalogue edit. It never crosses providers:
    an unknown ``openai`` model stays unknown rather than borrowing an
    Anthropic rate that happens to share a word.

    Returns ``(provider, catalog_key)`` or ``None``.
    """
    if not model:
        return None
    name = model.strip().lower()

    providers = [provider.strip().lower()] if provider else list(_CATALOG)
    for prov in providers:
        table = _CATALOG.get(prov)
        if not table:
            continue
        # Longest key first, so claude-opus-5 wins over any shorter prefix.
        for key in sorted(table, key=len, reverse=True):
            if name.startswith(key):
                return prov, key

    # No provider given and no prefix matched: try the other direction,
    # where a runtime reports a bare family name we know under a vendor
    # prefix (for example "sonnet-5" from a harness that strips it).
    if not provider:
        for prov, table in _CATALOG.items():
            for key in sorted(table, key=len, reverse=True):
                if key.endswith(name) or name in key:
                    return prov, key
    return None


def rates_for(model: str, provider: str = "", on: date | None = None) -> Rates | None:
    """Rates per million tokens for this model on this date, or None.

    ``None`` means "this model is not in the catalogue", which is a
    different statement from "this model is free" and is kept distinct
    all the way out to the metrics.
    """
    found = resolve(model, provider)
    if not found:
        return None
    prov, key = found
    when = on or date.today()

    chosen: Rates | None = None
    for effective_from, rates in _CATALOG[prov][key]:
        if effective_from <= when:
            chosen = rates
        else:
            break
    if chosen is None:
        # Priced before this model existed. Refuse rather than
        # back-date a rate that was never charged.
        return None
    if PRICE_SCALE == 1.0:
        return dict(chosen)
    return {k: v * PRICE_SCALE for k, v in chosen.items()}


def cost_usd(usage: dict, model: str, provider: str = "",
             on: date | None = None) -> float | None:
    """Dollar cost of one usage record, or None when the model is unknown.

    ``usage`` maps the kinds in :data:`KINDS` to token counts. Unknown
    keys are ignored: a provider adding a new token kind should show up
    as a catalogue change, not as tokens silently priced as input.
    """
    rates = rates_for(model, provider, on)
    if rates is None:
        return None
    total = 0.0
    for kind in KINDS:
        count = usage.get(kind) or 0
        if count > 0:
            total += (count / 1_000_000.0) * rates.get(kind, 0.0)
    return total


def session_prefix_cost(prefix_tokens: int, turns: int, model: str,
                        provider: str = "", on: date | None = None) -> float | None:
    """What injecting ``prefix_tokens`` into a session's prefix really costs.

    This is the function the rest of AgentHive was missing. Context
    added at session start is not paid for once: it is written into the
    cache once and then **re-read on every subsequent turn**. A 400-token
    preamble in a fifty-turn session is not 400 tokens of cost, it is one
    cache write plus forty-nine cache reads - several times the figure a
    naive counter reports.

    Any claim that memory saves tokens has to clear this bar, so it is
    computed explicitly rather than left as an exercise in Grafana.
    """
    if prefix_tokens <= 0 or turns <= 0:
        return 0.0
    rates = rates_for(model, provider, on)
    if rates is None:
        return None
    per_million = prefix_tokens / 1_000_000.0
    write = per_million * rates.get("cache_write", rates.get("input", 0.0))
    reads = per_million * rates.get("cache_read", 0.0) * max(0, turns - 1)
    return write + reads


def known_models() -> list[tuple[str, str]]:
    """Every (provider, model) the catalogue prices. Used by tests and /evidence."""
    return [(prov, key) for prov, table in _CATALOG.items() for key in table]
