"""A9 Iteration-2 adversarial wave — INTEREST-GRAPH attack class.

Deterministic: no real clock, no LLM."""

from __future__ import annotations


from harness.interests import (
    MAX_ADJACENCY_HOPS,
    build_catalog,
)

SEED = 4242


def _all_pairs(nodes: list[str]) -> list[tuple[str, str]]:
    return [(a, b) for a in nodes for b in nodes]


# --------------------------------------------------------------------------- #


def test_b2_adjacency_boundary_not_gameable_via_duplicate_edges():
    """Duplicate edges never shorten a distance and never duplicate hubs."""
    graph = build_catalog()
    before = {
        (a, b): graph.distance(a, b)
        for a in graph.nodes()
        for b in graph.nodes()
        if a != b
    }
    # Duplicate edges and duplicate hub markings are added repeatedly.
    for a in graph.nodes():
        for b in graph.neighbors(a):
            for _ in range(5):
                graph.add_relation(a, b, 0.6)
    for hub in graph.hubs():
        for _ in range(5):
            graph.add_hub(hub)
    after = {
        (a, b): graph.distance(a, b)
        for a in graph.nodes()
        for b in graph.nodes()
        if a != b
    }
    assert before == after, "duplicate edges changed graph distances"
    assert len(graph.hubs()) == len(set(graph.hubs())), "duplicate hubs in the pool"
    # A 4-hop pair stays outside the 3-hop adjacency boundary.
    assert graph.distance("rock music", "mathematics") == 4  # rock music->guitar->programming
    assert not graph.path_exists("rock music", "mathematics", MAX_ADJACENCY_HOPS)
    for _ in range(5):
        graph.add_relation("guitar", "programming", 0.2)
    assert graph.distance("rock music", "mathematics") == 4, (
        "duplicating a path edge shortened the adjacency distance"
    )
