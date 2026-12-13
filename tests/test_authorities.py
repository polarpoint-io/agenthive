"""Facts that belong to another system are refused, not copied.

A metric definition lives in the semantic layer. A copy here becomes a
second definition that nothing updates: it goes stale, an agent served
it cannot tell it is a copy, and a wrong note is worse than a missing
one.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import governance

SEMANTIC = {"metric": "the dbt semantic layer (models/semantic/)"}
BOTH = dict(SEMANTIC, slo="the SLO repo")


def test_a_metric_definition_is_refused_with_somewhere_to_go():
    found = governance.owned_elsewhere(
        "How ARR is calculated",
        "ARR is defined as net new plus expansion minus churn.", SEMANTIC)
    assert found["domain"] == "metric"
    # A refusal that does not say where the real thing lives just moves
    # the problem onto the person being refused.
    assert SEMANTIC["metric"] in found["reason"]
    assert "stale" in found["reason"]


def test_merely_mentioning_a_metric_is_fine():
    """The false positive that would make this unusable.

    Engineering notes talk about revenue dashboards all the time. Only
    a note that DEFINES one is a competing definition.
    """
    assert governance.owned_elsewhere(
        "Pgbouncer transaction mode breaks prepared statements",
        "Set statement_cache_mode=none. The revenue dashboard was down "
        "for an hour before we found it.", SEMANTIC) is None


def test_an_ordinary_engineering_note_is_untouched():
    assert governance.owned_elsewhere(
        "Kafka consumer rebalance storm",
        "max.poll.interval.ms was 300000 but the slowest handler took 420s.",
        BOTH) is None


def test_only_configured_domains_are_enforced():
    """A team that has no SLO authority keeps writing about SLOs here."""
    slo_note = ("Checkout availability target",
                "Our SLO means 99.9% availability over 30 days.")
    assert governance.owned_elsewhere(*slo_note, BOTH)["domain"] == "slo"
    assert governance.owned_elsewhere(*slo_note, SEMANTIC) is None


def test_it_is_off_entirely_with_no_authorities():
    """AgentHive cannot guess that you run a semantic layer, and
    refusing writes on a guess is worse than storing them."""
    assert governance.owned_elsewhere(
        "How ARR is calculated",
        "ARR is defined as net new plus expansion minus churn.", {}) is None
    assert governance.owned_elsewhere("x", "y", None) is None


@pytest.mark.parametrize("body", [
    "ARR is defined as net new plus expansion.",
    "Churn means cancellations over starting count.",
    "MRR equals the sum of active subscription value.",
    "Our conversion rate is the ratio of orders to sessions.",
])
def test_the_common_ways_people_write_a_definition(body):
    assert governance.owned_elsewhere("Metrics", body, SEMANTIC)


# ---- end to end --------------------------------------------------------

def _team(client_lib, live_server):
    team, admin = client_lib.create_team(live_server, "Platform Team").values()
    return (client_lib.TeamMemoryClient(live_server, admin["token"], team["id"]),
            team, admin)


def test_the_write_is_refused_and_says_where_to_go(live_server_authorities,
                                                    client_lib):
    c, _, _ = _team(client_lib, live_server_authorities)
    with pytest.raises(RuntimeError, match="semantic layer"):
        c.log_session(title="How ARR is calculated",
                      body="ARR is defined as net new plus expansion minus churn.")


def test_a_normal_note_still_writes_with_authorities_configured(
        live_server_authorities, client_lib):
    c, _, _ = _team(client_lib, live_server_authorities)
    node = c.log_session(
        title="Kafka consumer rebalance storm",
        body="max.poll.interval.ms was 300000 but the handler took 420s.")
    assert node["status"] == "pending"
