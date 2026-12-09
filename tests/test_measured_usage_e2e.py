"""Measured usage, end to end against a real server.

The point of this endpoint is that the numbers arrive from outside:
the plugin reads the harness's own transcript and posts counts
AgentHive had no hand in producing. These tests check the server
stores them, prices them, keeps the two arms apart, and refuses to
treat a model it cannot price as free.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest


def _team(client_lib, live_server):
    team, admin = client_lib.create_team(live_server, "Platform Team").values()
    return (client_lib.TeamMemoryClient(live_server, admin["token"], team["id"]),
            team, admin)


def _usage(client, **kw):
    report = {
        "session_id": "s1", "runtime": "claude", "model": "claude-opus-5",
        "input_tokens": 1000, "output_tokens": 500,
        "cache_write_tokens": 2000, "cache_read_tokens": 40000,
        "turns": 20, "tools_loaded": 40, "tools_called": 6,
        "tool_def_tokens": 12000, "agenthive_used": True,
    }
    report.update(kw)
    return client._request("POST", f"/teams/{client.team_id}/usage", report)


def _summary(client):
    return client._request("GET", f"/teams/{client.team_id}/usage")


def test_a_reported_session_is_stored_and_priced(live_server, client_lib):
    c, _, _ = _team(client_lib, live_server)
    result = _usage(c)

    assert result["stored"] == 1
    assert result["unpriced"] == 0
    assert result["sessions"][0]["cost_usd"] > 0


def test_the_two_arms_are_kept_apart(live_server, client_lib):
    """With and without AgentHive are both real sessions.

    This is the comparison the evidence endpoint could only ever
    approximate, because it had no way to see a session memory never
    touched.
    """
    c, _, _ = _team(client_lib, live_server)
    _usage(c, session_id="with-1", agenthive_used=True)
    _usage(c, session_id="without-1", agenthive_used=False)

    arms = _summary(c)["arms"]
    assert arms["with_agenthive"]["sessions"] == 1
    assert arms["without_agenthive"]["sessions"] == 1


def test_resending_a_session_replaces_rather_than_doubles_it(live_server, client_lib):
    """A running session is reported repeatedly; adding would inflate it."""
    c, _, _ = _team(client_lib, live_server)
    _usage(c, session_id="live", input_tokens=1000)
    _usage(c, session_id="live", input_tokens=3000)

    arms = _summary(c)["arms"]
    assert arms["with_agenthive"]["sessions"] == 1
    assert arms["with_agenthive"]["input_tokens"] == 3000


def test_an_unpriced_model_is_counted_as_unknown_not_free(live_server, client_lib):
    """Pricing an unknown model at zero would make the saving look
    better the less AgentHive understood about what it was measuring."""
    c, _, _ = _team(client_lib, live_server)
    result = _usage(c, model="some-model-we-do-not-know")

    assert result["stored"] == 1
    assert result["unpriced"] == 1
    assert result["sessions"][0]["cost_usd"] is None


def test_token_kinds_are_stored_separately(live_server, client_lib):
    """Summing them would destroy the distinction that decides cost."""
    c, _, _ = _team(client_lib, live_server)
    _usage(c)

    totals = _summary(c)["arms"]["with_agenthive"]
    assert totals["cache_read_tokens"] == 40000
    assert totals["cache_write_tokens"] == 2000
    assert totals["input_tokens"] == 1000


def test_a_batch_is_accepted(live_server, client_lib):
    c, _, _ = _team(client_lib, live_server)
    result = c._request("POST", f"/teams/{c.team_id}/usage", {
        "sessions": [
            {"session_id": "a", "runtime": "claude", "model": "claude-haiku-5",
             "input_tokens": 10, "turns": 1},
            {"session_id": "b", "runtime": "codex", "model": "gpt-5",
             "input_tokens": 20, "turns": 2},
        ]})
    assert result["stored"] == 2


def test_an_unknown_runtime_is_refused(live_server, client_lib):
    c, _, _ = _team(client_lib, live_server)
    with pytest.raises(RuntimeError, match="400"):
        _usage(c, runtime="emacs")


def test_a_session_without_an_id_is_refused(live_server, client_lib):
    c, _, _ = _team(client_lib, live_server)
    with pytest.raises(RuntimeError, match="400"):
        _usage(c, session_id="")


def test_cost_norms_need_enough_samples_before_they_are_a_norm(live_server, client_lib):
    """Two data points are not a median worth telling anyone about."""
    c, _, _ = _team(client_lib, live_server)
    for i in range(2):
        _usage(c, session_id=f"r{i}", work_kind="refactor")

    norms = c._request("GET", f"/teams/{c.team_id}/cost-norms")
    refactor = next(n for n in norms["norms"] if n["work_kind"] == "refactor")
    assert refactor["samples"] == 2
    assert refactor["enough"] is False
    assert norms["established"] == []


def test_cost_norms_appear_once_there_are_enough(live_server, client_lib):
    c, _, _ = _team(client_lib, live_server)
    for i in range(6):
        _usage(c, session_id=f"r{i}", work_kind="refactor")

    norms = c._request("GET", f"/teams/{c.team_id}/cost-norms")
    refactor = next(n for n in norms["norms"] if n["work_kind"] == "refactor")
    assert refactor["enough"] is True
    assert refactor["median_cost_usd"] > 0
    assert refactor["median_turns"] == 20


def test_usage_is_member_scoped_not_admin_only(live_server, client_lib):
    """Every engineer's laptop reports its own sessions, so a member
    token has to be enough - an admin-only endpoint would collect
    nothing."""
    c, team, _ = _team(client_lib, live_server)
    member = c.create_user("alice", role="member")
    mc = client_lib.TeamMemoryClient(live_server, member["token"], team["id"])

    assert _usage(mc, session_id="from-a-member")["stored"] == 1


def test_model_fit_runs_against_the_real_database(live_server, client_lib):
    """Exercises the /model-fit aggregate end to end.

    This query had `HAVING runs >= ?`, referring to its own output
    alias. SQLite resolves that; Postgres does not. Nothing called the
    endpoint, so it passed every local run and would only ever have
    failed on the Postgres job - which is exactly the kind of gap an
    endpoint with no test leaves.
    """
    c, _, _ = _team(client_lib, live_server)
    for i in range(4):
        _usage(c, session_id=f"fit-{i}", work_kind="refactor",
               model="claude-sonnet-5")

    result = c._request("GET", f"/teams/{c.team_id}/model-fit")
    assert "observed" in result
    assert "proposals" in result
    rows = {r["model"] for r in result["observed"]}
    assert "claude-sonnet-5" in rows


def test_model_fit_honours_its_minimum_run_count(live_server, client_lib):
    """One run of a model is not evidence about that model."""
    c, _, _ = _team(client_lib, live_server)
    _usage(c, session_id="only-one", work_kind="refactor",
           model="claude-haiku-5")

    result = c._request("GET", f"/teams/{c.team_id}/model-fit")
    assert result["observed"] == []


def test_cost_norms_and_usage_summary_run_against_the_real_database(
        live_server, client_lib):
    """Same reasoning: every aggregate gets touched by at least one test."""
    c, _, _ = _team(client_lib, live_server)
    _usage(c, session_id="n1", work_kind="refactor")

    assert "norms" in c._request("GET", f"/teams/{c.team_id}/cost-norms")
    summary = c._request("GET", f"/teams/{c.team_id}/usage")
    assert set(summary) == {"arms", "by_day", "by_model"}
    assert summary["by_day"] and summary["by_model"]
