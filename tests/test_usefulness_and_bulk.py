"""The usefulness grade, and clearing a queue without forty round trips.

The grade answers a question nothing else here asks: not "is this note
well formed" but "would the thing that gets served it, alone, months
later, be any better off".
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import governance

GOOD_TITLE = "Pgbouncer transaction mode breaks prepared statements"
GOOD_BODY = ("Set `statement_cache_mode=none` on the client. In transaction "
             "mode pgbouncer hands back a different backend per transaction, "
             "so the prepared statement from the last one is gone.")


# ---- the grade ----------------------------------------------------------

def test_a_well_formed_note_grades_well():
    r = governance.usefulness(GOOD_TITLE, GOOD_BODY, ["postgres"])
    assert r["grade"] in ("A", "B")
    assert r["reasons"] == []


def test_an_a_has_to_be_earned_by_corroboration():
    """Nothing is proven until it worked for somebody other than its author."""
    fresh = governance.usefulness(GOOD_TITLE, GOOD_BODY, ["postgres"])
    confirmed = governance.usefulness(GOOD_TITLE, GOOD_BODY, ["postgres"],
                                       confirmations=2)
    assert fresh["grade"] == "B"
    assert confirmed["score"] > fresh["score"]


def test_a_note_pointing_at_a_vanished_conversation_is_marked_down():
    """A note is served alone. 'As discussed above' points at nothing."""
    r = governance.usefulness("Redis eviction policy",
                              "As discussed above, we changed it. "
                              "See the ticket for the rest.")
    assert r["grade"] in ("D", "E")
    assert any("not be there" in x or "served on its own" in x
               for x in r["reasons"])
    assert r["signals"]["dangling_references"] >= 1


def test_a_note_describing_a_moment_is_marked_down():
    r = governance.usefulness("Deploy pipeline latency",
                              "Currently investigating why it is slow. "
                              "Might be the cache, not sure yet.")
    assert r["signals"]["transient_language"] >= 1
    assert r["grade"] in ("D", "E")


def test_a_note_with_nothing_to_act_on_is_marked_down():
    r = governance.usefulness("Postgres connection behaviour",
                              "It is a bit flaky sometimes and we should "
                              "probably look at it at some point soon.")
    assert r["signals"]["actionable_signals"] == 0
    assert any("act on" in x for x in r["reasons"])


@pytest.mark.parametrize("body", [
    "Run `make deploy` first.",                      # inline code
    "Set statement_cache_mode=none to fix it.",      # setting=value
    "Raised max.poll.interval.ms to 900000.",        # dotted config key
    "Edit charts/consumer/values.yaml and redeploy.",  # path
    "The p99 dropped from 420ms to 30ms after.",     # measurement
])
def test_each_kind_of_specific_counts_as_actionable(body):
    r = governance.usefulness("Kafka consumer rebalance storm", body)
    assert r["signals"]["actionable_signals"] >= 1


def test_an_env_fact_is_not_punished_for_being_short():
    """env-facts are capped at 200 characters by design, so docking them
    for brevity would mark them against a rule this module enforces."""
    short = "`python -m pytest -q` works; bare `pytest` does not."
    as_fact = governance.usefulness("How to run tests here", short, ["env-fact"])
    as_note = governance.usefulness("How to run tests here", short, [])
    assert as_fact["score"] > as_note["score"]
    assert not any("characters" in x for x in as_fact["reasons"])


def test_a_contradiction_outweighs_confirmations():
    """A note several people confirmed and one contradicted is still a
    note nobody has resolved, and it is being served."""
    r = governance.usefulness(GOOD_TITLE, GOOD_BODY, ["postgres"],
                              confirmations=3, contradictions=1)
    assert r["grade"] in ("C", "D", "E")
    assert any("Contradicted" in x for x in r["reasons"])


def test_the_grade_is_deterministic():
    """No model anywhere, so the same note always grades the same."""
    a = governance.usefulness(GOOD_TITLE, GOOD_BODY, ["postgres"])
    b = governance.usefulness(GOOD_TITLE, GOOD_BODY, ["postgres"])
    assert a == b


def test_reasons_are_addressed_to_a_person():
    r = governance.usefulness("Deploy notes", "Currently broken, will fix.")
    assert r["reasons"]
    for reason in r["reasons"]:
        assert reason[0].isupper()
        assert reason.endswith((".", "?"))   # a question is fine; a fragment is not


# ---- bulk review and undo ----------------------------------------------

def _team(client_lib, live_server):
    team, admin = client_lib.create_team(live_server, "Platform Team").values()
    return (client_lib.TeamMemoryClient(live_server, admin["token"], team["id"]),
            team, admin)


def _log(c, n):
    out = []
    for i in range(n):
        out.append(c.log_session(title=f"Kafka consumer rebalance storm {i}",
                                 body=GOOD_BODY)["id"])
    return out


def test_a_batch_decides_everything_in_one_call(live_server, client_lib):
    c, _, _ = _team(client_lib, live_server)
    ids = _log(c, 5)
    r = c._request("POST", f"/teams/{c.team_id}/memory/review-batch",
                   {"node_ids": ids, "approve": True})
    assert r["decided"] == 5
    assert c.list_pending()["pending"] == []


def test_a_batch_reports_what_changed_not_what_was_asked(live_server, client_lib):
    """A double-submit must decide nothing twice."""
    c, _, _ = _team(client_lib, live_server)
    ids = _log(c, 3)
    c._request("POST", f"/teams/{c.team_id}/memory/review-batch",
               {"node_ids": ids, "approve": True})
    again = c._request("POST", f"/teams/{c.team_id}/memory/review-batch",
                       {"node_ids": ids, "approve": True})
    assert again["decided"] == 0


def test_a_batch_cannot_reach_into_another_team(live_server, client_lib):
    """Team scope is in the WHERE clause, not a check before the update."""
    mine, _, _ = _team(client_lib, live_server)
    theirs, _, _ = _team(client_lib, live_server)
    their_ids = _log(theirs, 2)

    r = mine._request("POST", f"/teams/{mine.team_id}/memory/review-batch",
                      {"node_ids": their_ids, "approve": True})
    assert r["decided"] == 0
    assert len(theirs.list_pending()["pending"]) == 2


def test_undo_puts_a_decision_back_in_the_queue(live_server, client_lib):
    """Without a way back, nobody will risk the batch."""
    c, _, _ = _team(client_lib, live_server)
    (node_id,) = _log(c, 1)
    c.approve(node_id)
    assert c.list_pending()["pending"] == []

    c._request("POST", f"/teams/{c.team_id}/memory/{node_id}/undo", {})
    assert [n["id"] for n in c.list_pending()["pending"]] == [node_id]


def test_undo_refuses_a_node_a_rule_approved(live_server, client_lib):
    """Re-queueing it would just be approved again on the next write."""
    c, _, _ = _team(client_lib, live_server)
    c.create_auto_approve_rule(match_tag="safe")
    node = c.log_session(title="Kafka consumer rebalance storm",
                         body=GOOD_BODY, tags=["safe"])
    assert node["status"] == "approved"

    with pytest.raises(RuntimeError, match="400"):
        c._request("POST", f"/teams/{c.team_id}/memory/{node['id']}/undo", {})


def test_the_queue_can_be_ordered_by_usefulness(live_server, client_lib):
    c, _, _ = _team(client_lib, live_server)
    c.log_session(title="Redis eviction policy under memory pressure",
                  body="As discussed above, we changed it. See the ticket.")
    c.log_session(title="Kafka consumer rebalance storm", body=GOOD_BODY)

    ordered = c._request(
        "GET", f"/teams/{c.team_id}/memory/pending?order=usefulness")["pending"]
    grades = [n["usefulness"]["grade"] for n in ordered]
    assert grades == sorted(grades)


def test_the_queue_carries_the_live_grade(live_server, client_lib):
    c, _, _ = _team(client_lib, live_server)
    c.log_session(title="Kafka consumer rebalance storm", body=GOOD_BODY)
    (node,) = c.list_pending()["pending"]
    assert node["usefulness"]["grade"]
    assert "reasons" in node["usefulness"]


# ---- grade-based auto-approval -----------------------------------------

THIN_BODY = "As discussed above, we changed it. See the ticket for the rest."


def test_a_grade_rule_approves_a_good_note_without_review(live_server, client_lib):
    c, _, _ = _team(client_lib, live_server)
    c.create_auto_approve_rule(min_grade="B")

    node = c.log_session(title="Kafka consumer rebalance storm", body=GOOD_BODY)
    assert node["status"] == "approved"
    assert node["auto_approved"] == 1


def test_a_grade_rule_leaves_a_thin_note_in_the_queue(live_server, client_lib):
    """The whole point: the bar is what decides, not the fact of a rule."""
    c, _, _ = _team(client_lib, live_server)
    c.create_auto_approve_rule(min_grade="B")

    node = c.log_session(title="Redis eviction policy under pressure",
                         body=THIN_BODY)
    assert node["status"] == "pending"


def test_no_grade_is_high_enough_for_a_reserved_tag(live_server, client_lib):
    """A security_alert reaches a human whatever it scores.

    Auto-approving one hides it; the reserved-tag check runs before any
    rule is consulted, and this pins that ordering.
    """
    c, _, _ = _team(client_lib, live_server)
    c.create_auto_approve_rule(min_grade="D")   # approve almost anything

    node = c.log_session(title="Rotated the Stripe webhook signing secret",
                         body=GOOD_BODY, tags=["security_alert"])
    assert node["status"] == "pending"


def test_grade_a_is_refused_because_the_rule_could_never_fire(live_server, client_lib):
    """A needs corroboration a brand-new note cannot have.

    Accepting it would create a rule that silently never fires while
    somebody believes the queue is being drained.
    """
    c, _, _ = _team(client_lib, live_server)
    with pytest.raises(RuntimeError, match="400"):
        c.create_auto_approve_rule(min_grade="A")


def test_an_unknown_grade_is_refused(live_server, client_lib):
    c, _, _ = _team(client_lib, live_server)
    with pytest.raises(RuntimeError, match="400"):
        c.create_auto_approve_rule(min_grade="Z")


def test_a_rule_with_a_tag_and_a_grade_needs_both(live_server, client_lib):
    """Conditions are ANDed. Adding one must narrow a rule, not widen it."""
    c, _, _ = _team(client_lib, live_server)
    c.create_auto_approve_rule(match_tag="postgres", min_grade="B")

    right_tag_thin = c.log_session(title="Redis eviction policy under pressure",
                                   body=THIN_BODY, tags=["postgres"])
    assert right_tag_thin["status"] == "pending"

    good_wrong_tag = c.log_session(title="Kafka consumer rebalance storm",
                                   body=GOOD_BODY, tags=["kafka"])
    assert good_wrong_tag["status"] == "pending"

    both = c.log_session(title="Pgbouncer pool exhaustion on deploy",
                         body=GOOD_BODY, tags=["postgres"])
    assert both["status"] == "approved"


def test_a_tag_only_rule_still_works_unchanged(live_server, client_lib):
    """Existing rules have no min_grade and must behave as they did."""
    c, _, _ = _team(client_lib, live_server)
    c.create_auto_approve_rule(match_tag="safe")

    node = c.log_session(title="Redis eviction policy under pressure",
                         body=THIN_BODY, tags=["safe"])
    assert node["status"] == "approved"


# ---- the one write nothing may auto-approve --------------------------

def test_no_rule_can_auto_approve_an_environment_fact(live_server, client_lib):
    """A fact is injected into every session, unasked, with no anchor.

    It is the only write whose blast radius is the whole team, so one
    wrong fact is served to everybody until somebody traces it back.
    Grade-based rules made that reachable - a grade says a note is well
    formed, not that it is true - so env-fact joined security_alert and
    sensitive in NEVER_AUTO_APPROVE.
    """
    c, _, _ = _team(client_lib, live_server)
    c.create_auto_approve_rule(min_grade="D")   # approve almost anything

    node = c.log_session(title="How to run the test suite here",
                         body="`python -m pytest -q` works; bare `pytest` does not.",
                         tags=["env-fact"])
    assert node["status"] == "pending"


def test_a_tag_rule_cannot_auto_approve_a_fact_either(live_server, client_lib):
    """Not just grade rules - the guard is on the tag, not the rule kind."""
    c, _, _ = _team(client_lib, live_server)
    c.create_auto_approve_rule(match_tag="env-fact")

    node = c.log_session(title="How to run the test suite here",
                         body="`python -m pytest -q` works.", tags=["env-fact"])
    assert node["status"] == "pending"


def test_facts_endpoint_refuses_to_serve_an_auto_approved_note(live_server, client_lib):
    """Defence in depth on the unlimited-blast-radius path.

    Even if some future rule reaches past the guard above, the endpoint
    that force-feeds facts to every session will not serve a note a
    person did not personally approve.
    """
    c, team, _ = _team(client_lib, live_server)
    # Approved by a rule, under a tag that is not reserved, then tagged
    # as a fact afterwards is not reachable through the API - so assert
    # the query's own condition instead, against a node a rule approved.
    c.create_auto_approve_rule(match_tag="routine")
    node = c.log_session(title="Redis eviction policy under memory pressure",
                         body=GOOD_BODY, tags=["routine"])
    assert node["auto_approved"] == 1

    served = c._request("GET", f"/teams/{c.team_id}/facts")
    assert all(f["id"] != node["id"] for f in served["facts"])


def test_a_human_can_take_over_a_note_a_rule_approved(live_server, client_lib):
    """A rule-approved note has two disadvantages a human can lift.

    It is never served as a fact, and it ranks below human-approved
    notes. Approving it used to return success and change neither, so
    there was no way back for a note a rule let in - and no sign that
    nothing had happened.
    """
    c, _, _ = _team(client_lib, live_server)
    c.create_auto_approve_rule(match_tag="routine")
    node = c.log_session(title="Redis eviction policy under memory pressure",
                         body=GOOD_BODY, tags=["routine"])
    assert node["auto_approved"] == 1

    after = c.approve(node["id"])
    assert after["auto_approved"] == 0, "a human vouching for it must count"
    # The trail of which rule originally let it in survives.
    assert after["rule_id"]


def test_rejecting_does_not_invent_a_rule(live_server, client_lib):
    """Only an approval changes who vouches for a note."""
    c, _, _ = _team(client_lib, live_server)
    node = c.log_session(title="Kafka consumer rebalance storm", body=GOOD_BODY)
    assert node["auto_approved"] == 0

    after = c.reject(node["id"], reason="not useful")
    assert after["auto_approved"] == 0
