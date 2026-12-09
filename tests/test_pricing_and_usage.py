"""Cost, not tokens; and measured usage, not self-reported.

These two ideas are why the rest of this release exists, so they get
tests that would fail loudly if either quietly regressed to counting
tokens or to trusting what AgentHive says about itself.
"""

import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import governance
import insights
import pricing


# ---- prices -------------------------------------------------------------

def test_a_cache_read_costs_far_less_than_fresh_input():
    """The ratio the whole cost argument rests on."""
    rates = pricing.rates_for("claude-opus-5")
    assert rates["cache_read"] < rates["input"] / 5
    assert rates["cache_write"] > rates["input"]


def test_a_date_suffixed_model_resolves_without_a_catalogue_edit():
    assert pricing.resolve("claude-sonnet-5-20251101") == ("anthropic", "claude-sonnet-5")


def test_a_model_never_borrows_another_providers_price():
    """Falling through to a similar name is how you silently misprice."""
    assert pricing.resolve("claude-sonnet-5", provider="openai") is None
    assert pricing.rates_for("claude-sonnet-5", provider="openai") is None


def test_an_unknown_model_is_unknown_not_free():
    assert pricing.rates_for("llama-nonesuch") is None
    assert pricing.cost_usd({"input": 10_000_000}, "llama-nonesuch") is None


def test_a_price_does_not_back_date_before_it_existed():
    assert pricing.rates_for("claude-opus-5", on=date(2025, 6, 1)) is not None
    assert pricing.rates_for("claude-opus-5", on=date(2024, 6, 1)) is None


def test_unknown_usage_keys_are_ignored_rather_than_priced_as_input():
    priced = pricing.cost_usd({"input": 1000, "mystery_tokens": 10 ** 9},
                              "claude-haiku-5")
    assert priced == pytest.approx(pricing.cost_usd({"input": 1000},
                                                    "claude-haiku-5"))


# ---- the preamble -------------------------------------------------------

def test_a_preamble_costs_more_than_once_and_grows_with_turns():
    """The correction this release is built around.

    Context injected at session start is written to cache once and
    re-read every turn after. Counting it once is the error that made
    every previous saving figure optimistic.
    """
    one = pricing.session_prefix_cost(400, 1, "claude-opus-5")
    fifty = pricing.session_prefix_cost(400, 50, "claude-opus-5")
    assert fifty > one * 4
    assert pricing.session_prefix_cost(0, 50, "claude-opus-5") == 0.0
    assert pricing.session_prefix_cost(400, 0, "claude-opus-5") == 0.0


def test_prefix_cost_of_an_unknown_model_is_none_not_zero():
    assert pricing.session_prefix_cost(400, 10, "llama-nonesuch") is None


# ---- findable titles ----------------------------------------------------

@pytest.mark.parametrize("title", [
    "", "Notes", "Session summary 2026-11-02", "update", "misc things",
])
def test_titles_nobody_would_search_are_refused(title):
    assert not governance.title_quality(title)["findable"]


@pytest.mark.parametrize("title", [
    "Postgres connection pooling exhausts under pgbouncer transaction mode",
    "How retries work in the payments worker",
    "Kafka consumer rebalance storm",
])
def test_titles_naming_a_subject_are_accepted(title):
    quality = governance.title_quality(title)
    assert quality["findable"]
    assert quality["score"] >= 80


def test_a_refusal_explains_itself_and_suggests_something():
    quality = governance.title_quality("Fixed it on 2026-11-02")
    assert not quality["findable"]
    assert quality["reasons"]
    # Written for the person who typed it, not as a rule number.
    assert any("search" in r or "date" in r for r in quality["reasons"])


def test_a_date_is_not_mistaken_for_the_subject():
    """Regression: the date token was scoring as a meaningful word, so
    "Session summary 2026-11-02" passed as findable."""
    assert not governance.title_quality("Session summary 2026-11-02")["findable"]


# ---- right-sizing -------------------------------------------------------

ROWS = [
    {"work_kind": "refactor", "model": "claude-sonnet-5", "runs": 12,
     "avg_cost_usd": 0.40, "succeeded": 11, "reported": 12},
    {"work_kind": "refactor", "model": "claude-opus-5", "runs": 9,
     "avg_cost_usd": 2.10, "succeeded": 8, "reported": 9},
]


def test_right_sizing_proposes_a_cheaper_model_that_did_as_well():
    (proposal,) = insights.propose_right_sizing(ROWS)
    assert proposal["cheaper"] == "claude-sonnet-5"
    assert proposal["saving_pct"] > 50
    assert "claude-sonnet-5" in proposal["suggested_fact"]


def test_right_sizing_stays_quiet_when_the_cheaper_model_is_worse():
    """The expensive mistake here is telling somebody to use a model
    that cannot do the job, so the bar is high on purpose."""
    rows = [
        {"work_kind": "incident", "model": "claude-haiku-5", "runs": 6,
         "avg_cost_usd": 0.05, "succeeded": 2, "reported": 6},
        {"work_kind": "incident", "model": "claude-opus-5", "runs": 7,
         "avg_cost_usd": 1.90, "succeeded": 7, "reported": 7},
    ]
    assert insights.propose_right_sizing(rows) == []


def test_a_model_with_no_reported_outcomes_is_not_evidence():
    rows = [dict(r, succeeded=0, reported=0) for r in ROWS]
    assert insights.propose_right_sizing(rows) == []


def test_a_small_saving_is_not_worth_a_proposal():
    rows = [dict(ROWS[0]), dict(ROWS[1], avg_cost_usd=0.44)]
    assert insights.propose_right_sizing(rows) == []


def test_models_are_never_compared_across_different_kinds_of_work():
    rows = [dict(ROWS[0]), dict(ROWS[1], work_kind="incident")]
    assert insights.propose_right_sizing(rows) == []
