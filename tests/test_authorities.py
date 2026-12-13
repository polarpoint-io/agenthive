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


# ---- the verb and the subject must belong to each other ---------------

def test_an_unrelated_defining_verb_does_not_refuse_the_note():
    """The false positive that review caught, and my first guard missed.

    The title mentions revenue, the body says "means" about something
    else entirely. Both matches are real; the connection between them
    is not. Matching them anywhere in the note refused an ordinary
    operational write.
    """
    assert governance.owned_elsewhere(
        "Revenue dashboard connection resets",
        "ECONNRESET means the peer closed the connection. "
        "Set pool_recycle=300.", SEMANTIC) is None


def test_a_subject_in_a_later_sentence_does_not_qualify_an_earlier_verb():
    assert governance.owned_elsewhere(
        "Pipeline retries",
        "A retry means the upstream job failed. Revenue data lands late.",
        SEMANTIC) is None


def test_a_title_can_still_define_on_its_own():
    assert governance.owned_elsewhere(
        "ARR is defined as closing balance", "Unrelated body text here.",
        SEMANTIC)["domain"] == "metric"


def test_a_distant_subject_in_the_same_sentence_does_not_qualify():
    """Same sentence is necessary but not sufficient - it has to read
    like the subject of the definition."""
    assert governance.owned_elsewhere(
        "Notes",
        "Revenue was fine all week and the thing nobody checked, the "
        "queue depth on the shipping worker, means we lost events.",
        SEMANTIC) is None


# ---- private content must not refuse a write it would never reach -----

def test_a_definition_sealed_in_a_private_block_does_not_refuse_the_write(
        live_server_authorities, client_lib):
    """The author already said this part is not for sharing.

    It gets redacted and never stored, so refusing the whole note over
    it refuses somebody for content nobody was going to see.
    """
    c, _, _ = _team(client_lib, live_server_authorities)
    node = c.log_session(
        title="Pgbouncer transaction mode breaks prepared statements",
        body="Set statement_cache_mode=none. "
             "<private>ARR is defined as net new plus expansion.</private>")
    assert node["status"] == "pending"
    assert "ARR is defined" not in node["body"]
    assert "[redacted]" in node["body"]
