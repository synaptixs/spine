"""Independent document hits and real bounded traversal, with no model or network."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

import pytest

from orchestrator.pkg import Edge, EdgeKind, FactBatch, FactStore, Node, NodeKind, Provenance
from orchestrator.pkg.doc_link import link_docs
from orchestrator.pkg.doc_source import read_doc_pages
from orchestrator.pkg.extractor import RepoCodeExtractor
from orchestrator.pkg.hybrid import HybridRetriever
from orchestrator.pkg.unified_retrieval import (
    RetrievalCancelledError,
    RetrievalLimits,
    UnifiedRetriever,
)


def _snapshot(nodes: list[Node], edges: list[Edge]) -> tuple[FactStore, dict[tuple[str, str], str]]:
    batch = FactBatch()
    sources = {}
    for node in nodes:
        batch.add_node(node)
        if node.provenance:
            sources[(node.provenance.repo, node.provenance.file)] = "pass\n"
    for edge in edges:
        batch.add_edge(edge)
    return FactStore(batch), sources


def _node(nid: str, *, name: str | None = None, test: bool = False, file: str = "m.py") -> Node:
    return Node(nid, NodeKind.FUNCTION, name or nid, "python", Provenance(file, 1, 1), test=test)


def _edge(a: str, b: str, kind: EdgeKind = EdgeKind.CALLS) -> Edge:
    return Edge(a, b, kind, Provenance("m.py", 1))


def test_doc_only_body_phrase_is_a_first_class_hit_and_legacy_search_stays_code_only(tmp_path: Path) -> None:
    (tmp_path / "billing.py").write_text(
        'def persist(row):\n    """Append an accounting ledger row."""\n    return row\n'
    )
    guide = (
        "# Guide\n\n## Writing\n\nUse `persist` for rows.\n\n"
        "## Recovery\n\nZephyr handoff resumes a paused transfer.\n"
    )
    (tmp_path / "GUIDE.md").write_text(guide)
    batch = link_docs(RepoCodeExtractor().extract(tmp_path), tmp_path, pages=read_doc_pages(tmp_path))
    store = FactStore(batch)
    sources = {("", p): (tmp_path / p).read_text() for p in ["billing.py", "GUIDE.md"]}
    scope = {n.id for n in store.nodes if n.grounded}
    retriever = UnifiedRetriever(store, sources, allowed_ids=scope)
    docs = retriever.search("zephyr handoff")
    assert docs.hits[0].node.id == "doc:GUIDE.md#recovery"
    assert docs.hits[0].node.kind is NodeKind.DOC
    assert "content" in dict(docs.hits[0].legs)
    assert docs.model is None and docs.legs_used == ("name", "content", "graph")
    assert docs.complete and docs.total == 1 and docs.truncated is False
    assert any(h.node.id == "py:billing.persist" for h in retriever.search("accounting ledger").hits)
    assert HybridRetriever(store, tmp_path).search("zephyr handoff") == []
    assert all(h.node.kind is not NodeKind.DOC for h in HybridRetriever(store, tmp_path).search("persist"))
    # Omitting Recovery from entity scope must not make Writing swallow its body.
    writing = UnifiedRetriever(store, sources, allowed_ids=["doc:GUIDE.md#writing"])
    assert writing.search("zephyr handoff").hits == ()


def test_immutable_text_is_copied_and_no_live_checkout_is_consulted(tmp_path: Path) -> None:
    node = _node("n", name="persist")
    store, source = _snapshot([node], [])
    source[("", "m.py")] = "frozen_ledger\n"
    retriever = UnifiedRetriever(store, source, allowed_ids=["n"])
    source[("", "m.py")] = "changed_version\n"
    (tmp_path / "m.py").write_text("changed_version\n")
    assert retriever.search("frozen ledger").hits[0].node.id == "n"
    assert retriever.search("changed version").hits == ()


def test_hop_radius_is_enforced_before_pagerank_not_just_in_the_explanation() -> None:
    nodes = [_node("a", name="needle"), _node("b"), _node("c"), _node("d")]
    store, sources = _snapshot(nodes, [_edge("a", "b"), _edge("b", "c"), _edge("c", "d")])
    retriever = UnifiedRetriever(store, sources, allowed_ids=[n.id for n in nodes])
    one = retriever.search("needle", limits=RetrievalLimits(max_hops=1))
    assert {h.node.id for h in one.hits} == {"a", "b"}
    assert one.visited == 2 and one.hop_limited and one.total is None and one.truncated is None
    two = retriever.search("needle")
    assert {h.node.id for h in two.hits} == {"a", "b", "c"}
    assert two.visited == 3 and two.hop_limited and not two.complete
    trace = next(h.path for h in two.hits if h.node.id == "c")
    assert [(hop.start, hop.end) for hop in trace] == [("a", "b"), ("b", "c")]
    assert len(trace) == 2 and all(hop.edge.provenance == Provenance("m.py", 1) for hop in trace)


def test_reverse_paths_preserve_native_edge_direction_and_cycles_do_not_expand_forever() -> None:
    store, sources = _snapshot([_node("a"), _node("b", name="needle")], [_edge("a", "b"), _edge("b", "a")])
    result = UnifiedRetriever(store, sources, allowed_ids=["a", "b"]).search("needle")
    assert result.visited == 2 and result.complete
    trace = next(h.path for h in result.hits if h.node.id == "a")
    assert len(trace) == 1
    assert trace[0].edge.src == "a" and trace[0].edge.dst == "b" and trace[0].forward is False
    assert trace[0].start == "b" and trace[0].end == "a"


def test_high_fanout_visit_cap_and_zero_hop_cap_are_honest_and_deterministic() -> None:
    nodes = [_node("seed", name="needle")] + [_node(f"n{i:03}") for i in range(150)]
    edges = [_edge("seed", n.id) for n in nodes[1:]]
    store, sources = _snapshot(nodes, edges)
    retriever = UnifiedRetriever(store, sources, allowed_ids=[n.id for n in nodes])
    capped = retriever.search("needle", limits=RetrievalLimits(max_visited=5))
    assert capped.visited == 5 and capped.visit_limited and capped.total is None
    assert {h.node.id for h in capped.hits} == {"seed", "n000", "n001", "n002", "n003"}
    zero = retriever.search("needle", limits=RetrievalLimits(max_hops=0))
    assert zero.visited == 1 and zero.hop_limited and [h.node.id for h in zero.hits] == ["seed"]
    reversed_store, _ = _snapshot(list(reversed(nodes)), list(reversed(edges)))
    other = UnifiedRetriever(reversed_store, sources, allowed_ids=list(reversed([n.id for n in nodes])))
    assert asdict(capped) == asdict(other.search("needle", limits=RetrievalLimits(max_visited=5)))


def test_scope_exclusion_blocks_lexical_hits_and_graph_bridges_before_ranking() -> None:
    store, sources = _snapshot(
        [_node("seed", name="needle"), _node("denied", name="secret"), _node("far")],
        [_edge("seed", "denied"), _edge("denied", "far")],
    )
    retriever = UnifiedRetriever(store, sources, allowed_ids=["seed", "far"])
    result = retriever.search("needle")
    assert [h.node.id for h in result.hits] == ["seed"] and result.visited == 1
    assert retriever.search("secret").hits == ()
    with pytest.raises(ValueError, match="scope"):
        retriever.search("needle", extra_seeds=["denied"])


def test_canonical_test_flags_and_source_repository_keys_decide_scope_not_paths() -> None:
    first = _node("a", name="needle", test=True)
    second = _node("b", name="needle", file="tests/looks_like_test.py")
    external = Node("external", NodeKind.FUNCTION, "needle", external=True)
    store, sources = _snapshot([first, second, external], [])
    assert [
        h.node.id
        for h in UnifiedRetriever(store, sources, allowed_ids=["a", "b", "external"]).search("needle").hits
    ] == ["b"]
    assert {
        h.node.id
        for h in UnifiedRetriever(store, sources, allowed_ids=["a", "b"], include_tests=True)
        .search("needle")
        .hits
    } == {"a", "b"}
    batch = FactBatch()
    for repo in ["alpha", "beta"]:
        batch.add_node(Node(repo, NodeKind.DOC, "Guide", "doc", Provenance("GUIDE.md", 1, repo=repo)))
    texts = {("alpha", "GUIDE.md"): "alpha_unique\n", ("beta", "GUIDE.md"): "beta_unique\n"}
    api = UnifiedRetriever(FactStore(batch), texts, allowed_ids=["alpha", "beta"])
    assert [h.node.id for h in api.search("alpha unique").hits][:1] == ["alpha"]
    assert [h.node.id for h in api.search("beta unique").hits][:1] == ["beta"]


def test_top_k_truncation_has_exact_total_only_without_coverage_limits() -> None:
    nodes = [_node(f"n{i}", name="needle") for i in range(3)]
    store, sources = _snapshot(nodes, [])
    api = UnifiedRetriever(store, sources, allowed_ids=[n.id for n in nodes])
    result = api.search("needle", limits=RetrievalLimits(top_k=1))
    assert len(result.hits) == 1 and result.total == 3 and result.truncated and result.complete
    huge = [_node(f"n{i}", name="needle") for i in range(201)]
    large, sources = _snapshot(huge, [])
    limited = UnifiedRetriever(large, sources, allowed_ids=[n.id for n in huge]).search("needle")
    assert limited.pool_limited and limited.total is None and limited.truncated is None


def test_missing_or_invalid_sources_refuse_instead_of_falling_back_to_names() -> None:
    node = _node("n", name="needle")
    store, _ = _snapshot([node], [])
    with pytest.raises(ValueError, match="source"):
        UnifiedRetriever(store, {}, allowed_ids=["n"])
    with pytest.raises(ValueError, match="span"):
        UnifiedRetriever(store, {("", "m.py"): ""}, allowed_ids=["n"])
    with pytest.raises(ValueError, match="Unknown"):
        UnifiedRetriever(store, {}, allowed_ids=["unknown"])


def test_missing_edge_provenance_is_reported_and_not_fabricated() -> None:
    store, sources = _snapshot([_node("a", name="needle"), _node("b")], [Edge("a", "b", EdgeKind.CALLS)])
    result = UnifiedRetriever(store, sources, allowed_ids=["a", "b"]).search("needle")
    assert result.unresolved_edges == 1 and not result.complete and result.total is None
    assert [h.node.id for h in result.hits] == ["a"]


def test_deadline_and_cancellation_fail_without_partial_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import orchestrator.pkg.unified_retrieval as unified

    store, sources = _snapshot([_node("a", name="needle")], [])
    api = UnifiedRetriever(store, sources, allowed_ids=["a"])
    with pytest.raises(RetrievalCancelledError):
        api.search("needle", cancelled=lambda: True)
    times = iter([0.0, 0.0, 0.0, 0.002])
    monkeypatch.setattr(unified, "_clock", lambda: next(times))
    with pytest.raises(TimeoutError):
        api.search("needle", limits=RetrievalLimits(timeout_ms=1))


@pytest.mark.parametrize(
    "kwargs",
    [{"max_hops": 3}, {"max_visited": 101}, {"top_k": 21}, {"timeout_ms": 10001}, {"max_hops": True}],
)
def test_invalid_or_raised_limits_are_rejected(kwargs: dict[str, int]) -> None:
    with pytest.raises(ValueError):
        RetrievalLimits(**kwargs)


def test_dense_graph_edge_work_is_capped_even_when_all_nodes_fit_the_visit_budget() -> None:
    nodes = [_node(f"n{i:02}", name="needle" if i == 0 else f"other{i}") for i in range(80)]
    edges = [
        _edge(a.id, b.id, kind)
        for i, a in enumerate(nodes)
        for b in nodes[i + 1 :]
        for kind in (EdgeKind.CALLS, EdgeKind.CONTAINS)
    ]
    store, sources = _snapshot(nodes, edges)
    result = UnifiedRetriever(store, sources, allowed_ids=[n.id for n in nodes]).search("needle")
    assert result.visited == 80 and result.edge_limited and not result.complete
    assert result.total is None and result.truncated is None
    assert all(len(hit.path) <= 2 for hit in result.hits)


def test_shared_ranking_hooks_interrupt_postings_and_pagerank() -> None:
    from orchestrator.pkg.bm25 import BM25Index
    from orchestrator.pkg.hybrid import personalized_pagerank

    calls = 0

    def stop() -> None:
        nonlocal calls
        calls += 1
        if calls == 4:
            raise TimeoutError("fixture deadline")

    with pytest.raises(TimeoutError):
        BM25Index({str(i): ["needle"] for i in range(100)}).ranked(["needle"], check=stop)
    assert calls == 4
    calls = 0
    store, _ = _snapshot([_node("a"), _node("b")], [_edge("a", "b")])
    with pytest.raises(TimeoutError):
        personalized_pagerank(store, {"a": 1.0}, check=stop)
    assert calls == 4


def test_complete_body_match_is_not_buried_by_partial_name_graph_votes() -> None:
    # A disconnected authored statement answers all terms; connected names share only
    # one generic term. This does not assert that lexical support proves correctness.
    doc = Node("doc:GUIDE.md", NodeKind.DOC, "Guide", "doc", Provenance("GUIDE.md", 1))
    nodes = [doc] + [_node(f"n{i}", name="directory") for i in range(12)]
    store, sources = _snapshot(nodes, [_edge(f"n{i}", f"n{i + 1}") for i in range(11)])
    sources[("", "GUIDE.md")] = "parent directory privacy\n"
    result = UnifiedRetriever(store, sources, allowed_ids=[n.id for n in nodes]).search(
        "parent directory privacy"
    )
    assert result.hits[0].node.id == doc.id and result.hits[0].all_terms
    assert result.hits[0].matched_terms
    assert "name" not in dict(result.hits[0].legs)


def test_unselected_adjacent_code_does_not_supply_a_selected_nodes_matching_text() -> None:
    batch = FactBatch()
    batch.add_node(Node("a", NodeKind.FUNCTION, "first", "python", Provenance("m.py", 1)))
    batch.add_node(Node("b", NodeKind.FUNCTION, "second", "python", Provenance("m.py", 3, 4)))
    sources = {("", "m.py"): "def first(): pass\n\ndef second():\n    secret_zephyr()\n"}
    api = UnifiedRetriever(FactStore(batch), sources, allowed_ids=["a"])
    assert api.search("secret zephyr").hits == ()
    assert api.search("first").hits[0].node.id == "a"


def test_seed_budget_does_not_claim_complete_coverage_of_an_unexpanded_lexical_hit() -> None:
    nodes = [_node(f"n{i:03}", name="needle") for i in range(21)] + [_node("tail")]
    store, sources = _snapshot(nodes, [_edge("n020", "tail")])
    result = UnifiedRetriever(store, sources, allowed_ids=[n.id for n in nodes]).search("needle")
    assert result.visited == 20
    assert result.seed_limited and not result.complete
    assert result.total is None and result.truncated is None
    assert not result.pool_limited and not result.visit_limited
    assert "tail" not in {h.node.id for h in result.hits}


@pytest.mark.parametrize("end_line", [0, 2])
def test_invalid_edge_end_span_refuses_snapshot_construction(end_line: int) -> None:
    edge = Edge("a", "b", EdgeKind.CALLS, Provenance("m.py", 1, end_line))
    store, sources = _snapshot([_node("a"), _node("b")], [edge])
    with pytest.raises(ValueError, match="edge provenance"):
        UnifiedRetriever(store, sources, allowed_ids=["a", "b"])
