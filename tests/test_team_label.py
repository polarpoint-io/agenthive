"""Every per-team series carries `team`, and the label is bounded.

A team label is what makes a Grafana panel filterable per team. It is
also the classic way a metrics endpoint turns into a memory leak, so
the cap is tested as carefully as the label itself.
"""

import os
import re
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import metrics


def _scrape(base_url):
    with urllib.request.urlopen(base_url + "/metrics", timeout=10) as resp:
        return resp.read().decode()


def _series(text, name):
    out = []
    for line in text.splitlines():
        if line.startswith("#") or not line.startswith(name):
            continue
        rest = line[len(name):]
        if rest.startswith("{"):
            out.append(dict(re.findall(r'(\w+)="([^"]*)"', rest.split("}")[0])))
        elif rest.startswith(" "):
            out.append({})
    return out


def _team(client_lib, live_server, name="Platform Team"):
    team, admin = client_lib.create_team(live_server, name).values()
    return (client_lib.TeamMemoryClient(live_server, admin["token"], team["id"]),
            team, admin)


def test_counters_are_labelled_with_the_team(live_server, client_lib):
    c, team, _ = _team(client_lib, live_server)
    c.log_session(title="Kafka consumer rebalance storm", body="body text here")

    (series,) = _series(_scrape(live_server), "agenthive_memory_writes_total")
    assert series["team"] == team["id"]
    assert series["status"] == "pending"


def test_two_teams_are_separate_series(live_server, client_lib):
    """The whole point: a panel can be filtered to one team."""
    a, team_a, _ = _team(client_lib, live_server, "Team A")
    b, team_b, _ = _team(client_lib, live_server, "Team B")
    a.log_session(title="Kafka consumer rebalance storm", body="body text here")
    b.log_session(title="Redis eviction under memory pressure", body="body text")
    b.log_session(title="Postgres pool exhaustion on deploy", body="body text")

    counts = {s["team"]: s for s in
              _series(_scrape(live_server), "agenthive_memory_writes_total")}
    assert set(counts) == {team_a["id"], team_b["id"]}


def test_db_backed_gauges_are_labelled_too(live_server, client_lib):
    c, team, _ = _team(client_lib, live_server)
    c.log_session(title="Kafka consumer rebalance storm", body="body text here")

    series = _series(_scrape(live_server), "agenthive_memory_nodes")
    assert any(s.get("team") == team["id"] for s in series)


def test_infrastructure_metrics_stay_global(live_server, client_lib):
    """HTTP and db_up describe the process, not a team. Labelling them
    would multiply series for no question anybody asks."""
    text = _scrape(live_server)
    for name in ("agenthive_http_requests_total", "agenthive_db_up"):
        for s in _series(text, name):
            assert "team" not in s


def test_an_unknown_team_is_none_not_blank():
    assert metrics.team_label("") == "none"
    assert metrics.team_label(None) == "none"


def test_the_label_is_capped_so_it_cannot_grow_without_bound(monkeypatch):
    """Teams are usually tens, but 'usually' is not 'always'.

    Past the cap the rest share one bucket: totals stay correct, the
    dashboard keeps working, and memory stops growing. Trusting that
    nobody creates ten thousand teams is the assumption that makes this
    failure mode famous.
    """
    monkeypatch.setattr(metrics, "MAX_TEAM_LABELS", 3)
    monkeypatch.setattr(metrics, "_SEEN_TEAMS", set())

    assert [metrics.team_label(f"t{i}") for i in range(3)] == ["t0", "t1", "t2"]
    assert metrics.team_label("t3") == "other"
    assert metrics.team_label("t4") == "other"
    # A team already seen keeps its own label even once the cap is hit.
    assert metrics.team_label("t1") == "t1"


def test_the_label_can_be_switched_off_without_losing_the_series(monkeypatch):
    """Off collapses to one stable value rather than dropping the label.

    A panel that was filtering on team then shows one line, instead of
    nothing at all.
    """
    monkeypatch.setattr(metrics, "TEAM_LABEL_ENABLED", False)
    assert metrics.team_label("team-abc") == "all"


def test_a_missed_call_site_degrades_instead_of_raising():
    """A metrics bug must never 500 a write, so team defaults to empty."""
    metrics.record_holdout()          # no team passed
    metrics.record_auto_index()
