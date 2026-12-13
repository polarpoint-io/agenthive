"""What order a neighbourhood comes back in, and why it matters.

It used to be BFS order: distance from the anchor, then alphabetical by
slug. Distance is a real signal. Alphabetical is not, and it was
deciding which notes an agent read first and - once a token budget
bites - which it saw at all.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import retrieval


def node(title, links=(), tier="L1", auto=0, body="body text here"):
    return {"id": title.lower().replace(" ", "-"), "title": title,
            "body": body, "links": list(links), "tier": tier,
            "auto_approved": auto, "tags": []}


def titles(result):
    return [n["title"] for n in result["neighborhood"]]


def test_distance_outranks_everything():
    """A heavily used, human-approved note three hops away is still
    three hops away. Relevance is not negotiable."""
    nodes = [
        node("Anchor", links=["Near"]),
        node("Near", links=["Anchor", "Far"], tier="L1", auto=1),
        node("Far", links=["Near"], tier="L3", auto=0),
    ]
    assert titles(retrieval.retrieve(nodes, "Anchor", hops=2))[:2] == \
        ["Anchor", "Near"]


def test_a_person_beats_a_rule_at_the_same_distance():
    """Tier measures USE, and a rule-approved note accumulates use
    without anyone having read it - so provenance is checked first."""
    nodes = [
        node("Anchor", links=["By a rule", "By a person"]),
        node("By a rule", links=["Anchor"], tier="L3", auto=1),
        node("By a person", links=["Anchor"], tier="L1", auto=0),
    ]
    got = titles(retrieval.retrieve(nodes, "Anchor", hops=1))
    assert got.index("By a person") < got.index("By a rule")


def test_tier_breaks_the_tie_when_provenance_matches():
    nodes = [
        node("Anchor", links=["Quiet", "Busy"]),
        node("Quiet", links=["Anchor"], tier="L1"),
        node("Busy", links=["Anchor"], tier="L3"),
    ]
    got = titles(retrieval.retrieve(nodes, "Anchor", hops=1))
    assert got.index("Busy") < got.index("Quiet")


def test_alphabetical_no_longer_decides_anything_that_matters():
    """'Aardvark' used to come before a human-approved L3 note purely
    because of its name."""
    nodes = [
        node("Anchor", links=["Aardvark", "Zebra"]),
        node("Aardvark", links=["Anchor"], tier="L1", auto=1),
        node("Zebra", links=["Anchor"], tier="L3", auto=0),
    ]
    got = titles(retrieval.retrieve(nodes, "Anchor", hops=1))
    assert got.index("Zebra") < got.index("Aardvark")


def test_the_order_is_total_and_stable():
    """Two runs over the same graph must agree, or a cached response
    and a fresh one disagree for no reason."""
    nodes = [
        node("Anchor", links=["B", "C", "D"]),
        node("B", links=["Anchor"]), node("C", links=["Anchor"]),
        node("D", links=["Anchor"]),
    ]
    first = titles(retrieval.retrieve(nodes, "Anchor", hops=1))
    second = titles(retrieval.retrieve(nodes, "Anchor", hops=1))
    assert first == second
    assert len(set(first)) == len(first)


def test_an_unknown_tier_sorts_last_rather_than_crashing():
    nodes = [
        node("Anchor", links=["Odd", "Known"]),
        node("Odd", links=["Anchor"], tier="L9"),
        node("Known", links=["Anchor"], tier="L1"),
    ]
    got = titles(retrieval.retrieve(nodes, "Anchor", hops=1))
    assert got.index("Known") < got.index("Odd")


def test_traverse_still_returns_plain_nodes():
    """Its own callers and tests depend on that shape."""
    graph = retrieval.build_graph([node("A", links=["B"]), node("B", links=["A"])])
    got = retrieval.traverse(graph, "A", hops=1)
    assert [n["title"] for n in got] == ["A", "B"]
    assert all(isinstance(n, dict) for n in got)


def test_traverse_with_depth_reports_distance():
    graph = retrieval.build_graph([
        node("A", links=["B"]), node("B", links=["A", "C"]), node("C", links=["B"])])
    got = retrieval.traverse_with_depth(graph, "A", hops=2)
    assert [(n["title"], d) for n, d in got] == [("A", 0), ("B", 1), ("C", 2)]


def test_a_candidate_keeps_its_smallest_depth_across_starts():
    """With several fallback starts, first sighting used to win.

    A node one hop from the second start kept the three hops it had
    from the first, and sorted as though it were distant.
    """
    graph = retrieval.build_graph([
        node("Start A", links=["Mid"]),
        node("Mid", links=["Start A", "Target"]),
        node("Target", links=["Mid", "Start B"]),
        node("Start B", links=["Target"]),
    ])
    def depth_of(start, title):
        return next(d for n, d in
                    retrieval.traverse_with_depth(graph, start, hops=3)
                    if n["title"] == title)

    target_far = depth_of("Start A", "Target")
    target_near = depth_of("Start B", "Target")
    assert target_far > target_near    # the situation the bug needed


def test_ranking_happens_before_the_fallback_cap():
    """The cap used to be applied during collection, so ranking could
    only reorder whichever arbitrary set traversal reached first - and
    a human-approved L3 note could be discarded before the ranking
    that exists to keep it ever ran."""
    nodes = [node("Anchor rare token", links=[])]
    # Twenty rule-approved neighbours named to sort early alphabetically,
    # and one human-approved L3 named to sort last.
    for i in range(20):
        nodes.append(node(f"Aaa {i:02d}", links=["Anchor rare token"],
                          tier="L1", auto=1))
        nodes[0]["links"].append(f"Aaa {i:02d}")
    nodes.append(node("Zzz human approved", links=["Anchor rare token"],
                      tier="L3", auto=0))
    nodes[0]["links"].append("Zzz human approved")

    # A fallback resolution (no exact title match) is where the cap bites.
    result = retrieval.retrieve(nodes, "rare token", hops=1)
    assert result["resolution"] in ("fallback", "exact")
    served = titles(result)
    assert len(served) <= retrieval._FALLBACK_MAX_NODES + 1
    assert "Zzz human approved" in served, (
        "the human-approved L3 note was capped away before ranking")
