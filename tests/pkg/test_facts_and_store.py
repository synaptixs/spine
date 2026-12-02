"""PKG Layer 1: fact de-dup + the grounded-query surface."""

from __future__ import annotations

from orchestrator.pkg import (
    CallSite,
    Edge,
    EdgeKind,
    FactBatch,
    FactStore,
    Node,
    NodeKind,
    Provenance,
)


def _grounded(node_id: str, name: str) -> Node:
    return Node(node_id, NodeKind.FUNCTION, name, "python", Provenance("a.py", 3))


def test_grounded_node_upgrades_external_placeholder() -> None:
    batch = FactBatch()
    batch.add_node(Node("py:a.f", NodeKind.FUNCTION, "f", external=True))
    batch.add_node(_grounded("py:a.f", "f"))  # later, grounded
    assert len(batch.nodes) == 1
    assert batch.nodes[0].grounded


def test_external_does_not_clobber_grounded() -> None:
    batch = FactBatch()
    batch.add_node(_grounded("py:a.f", "f"))
    batch.add_node(Node("py:a.f", NodeKind.FUNCTION, "f", external=True))  # later, weaker
    assert batch.nodes[0].grounded


def test_edges_dedup_on_key() -> None:
    batch = FactBatch()
    e = Edge("a", "b", EdgeKind.CALLS, Provenance("a.py", 1))
    batch.add_edge(e)
    batch.add_edge(e)
    assert len(batch.edges) == 1


def _store() -> FactStore:
    batch = FactBatch()
    batch.add_node(_grounded("py:m.caller", "caller"))
    batch.add_node(_grounded("py:m.target", "target"))
    batch.add_node(_grounded("py:m.other", "other"))
    batch.add_edge(Edge("py:m.caller", "py:m.target", EdgeKind.CALLS, Provenance("m.py", 9)))
    batch.add_edge(Edge("py:m.other", "py:m.target", EdgeKind.CALLS, Provenance("m.py", 14)))
    return FactStore(batch)


def test_callers_of_returns_callsites_with_lines() -> None:
    callers = _store().callers_of("py:m.target")
    assert {c.caller.id for c in callers} == {"py:m.caller", "py:m.other"}
    assert all(isinstance(c, CallSite) for c in callers)
    assert {c.at for c in callers} == {"m.py:9", "m.py:14"}


def test_touches_is_bidirectional_blast_radius() -> None:
    store = _store()
    # target is called by both → touches both callers
    assert {n.id for n in store.touches("py:m.target")} == {"py:m.caller", "py:m.other"}
    # caller only points at target
    assert {n.id for n in store.touches("py:m.caller")} == {"py:m.target"}


def test_find_prefers_grounded() -> None:
    store = _store()
    assert store.find("TARGET")[0].id == "py:m.target"  # case-insensitive


def _resolver_store(*ids_and_names: tuple[str, str]) -> FactStore:
    batch = FactBatch()
    for node_id, name in ids_and_names:
        batch.add_node(_grounded(node_id, name))
    return FactStore(batch)


_SUMMARIES = (
    ("py:m.Store.summary", "summary"),
    ("py:n.Store.summary", "summary"),
    ("py:m.Other.summary", "summary"),
    ("py:m.MyStore.summary", "summary"),
    ("py:m.summary", "summary"),
)


def test_resolve_an_exact_id_returns_just_that_node() -> None:
    store = _resolver_store(*_SUMMARIES)
    assert [n.id for n in store.resolve("py:n.Store.summary")] == ["py:n.Store.summary"]


def test_resolve_a_qualified_name_selects_only_that_class_s_members() -> None:
    store = _resolver_store(*_SUMMARIES)
    # both `Store.summary` match, in id order; `Other.summary` and `MyStore.summary` do not
    assert [n.id for n in store.resolve("Store.summary")] == ["py:m.Store.summary", "py:n.Store.summary"]


def test_resolve_a_qualified_name_needs_a_boundary_before_it() -> None:
    store = _resolver_store(*_SUMMARIES)
    assert "py:m.MyStore.summary" not in [n.id for n in store.resolve("Store.summary")]


def test_resolve_a_qualified_name_ignores_case_like_find_does() -> None:
    store = _resolver_store(*_SUMMARIES)
    assert [n.id for n in store.resolve("store.SUMMARY")] == ["py:m.Store.summary", "py:n.Store.summary"]


def test_resolve_a_colon_boundary_covers_c_style_ids() -> None:
    store = _resolver_store(("c:Point.x", "x"), ("c:Point.y", "y"), ("cpp:HSL2RGB", "HSL2RGB"))
    assert [n.id for n in store.resolve("Point.x")] == ["c:Point.x"]
    assert [n.id for n in store.resolve("cpp:HSL2RGB")] == ["cpp:HSL2RGB"]  # an exact id
    assert [n.id for n in store.resolve("c:Point.y")] == ["c:Point.y"]


def test_resolve_a_hash_qualified_ruby_name_selects_the_instance_method() -> None:
    """D16 of the Ruby track: users type `User#save`, and `#` is the instance-method boundary."""
    store = _resolver_store(
        ("rb:Admin::User#save", "save"),
        ("rb:Admin::User.find", "find"),
        ("rb:Post#save", "save"),
        ("rb:SuperUser#save", "save"),
    )
    assert [n.id for n in store.resolve("User#save")] == ["rb:Admin::User#save"]
    assert [n.id for n in store.resolve("Admin::User#save")] == ["rb:Admin::User#save"]
    assert [n.id for n in store.resolve("User.find")] == ["rb:Admin::User.find"]


def test_a_query_without_a_hash_resolves_exactly_as_before() -> None:
    """The `#` boundary must change no query that has no `#` in it (D16)."""
    store = _resolver_store(("rb:Admin::User#save", "save"), ("py:m.Store.summary", "summary"))
    assert [n.id for n in store.resolve("save")] == ["rb:Admin::User#save"]  # `find` by short name
    assert [n.id for n in store.resolve("Store.summary")] == ["py:m.Store.summary"]


def test_resolve_a_qualified_name_covers_java_and_go_ids() -> None:
    store = _resolver_store(
        ("java:a.Car.run", "run"),
        ("java:a.Bike.run", "run"),
        ("go:trace.recordingSpan.End", "End"),
        ("go:trace.Tracer", "Tracer"),
    )
    assert [n.id for n in store.resolve("Car.run")] == ["java:a.Car.run"]
    assert [n.id for n in store.resolve("recordingSpan.End")] == ["go:trace.recordingSpan.End"]


def test_resolve_a_dotted_name_also_matches_ids_that_end_with_it() -> None:
    # Unlike `find`, which matches short names only: a dotted query is a suffix of more than one id.
    # It can only gain results over `find` — and a plain name never takes this branch.
    store = _resolver_store(("py:orchestrator.notify", "notify"), ("py:tests.orchestrator.notify", "notify"))
    assert [n.id for n in store.resolve("orchestrator.notify")] == [
        "py:orchestrator.notify",
        "py:tests.orchestrator.notify",
    ]
    assert store.find("orchestrator.notify") == []


def test_resolve_a_plain_name_is_exactly_find() -> None:
    store = _resolver_store(*_SUMMARIES)
    assert [n.id for n in store.resolve("summary")] == [n.id for n in store.find("summary")]
    assert len(store.resolve("summary")) == 5  # nothing is clipped here — the caller decides


def test_resolve_a_name_nothing_matches_is_empty() -> None:
    store = _resolver_store(*_SUMMARIES)
    assert store.resolve("Nope.summary") == []
    assert store.resolve("nope") == []


def test_resolve_is_independent_of_insertion_order() -> None:
    forward = _resolver_store(*_SUMMARIES)
    backward = _resolver_store(*reversed(_SUMMARIES))
    for query in ("Store.summary", "summary", "py:m.summary"):
        assert [n.id for n in forward.resolve(query)] == [n.id for n in backward.resolve(query)]


def test_summary_counts_grounded_vs_external() -> None:
    batch = FactBatch()
    batch.add_node(_grounded("py:a.f", "f"))
    batch.add_node(Node("py:ext", NodeKind.MODULE, "ext", external=True))
    s = FactStore(batch).summary()
    assert s["grounded_nodes"] == 1 and s["external_nodes"] == 1 and s["nodes"] == 2


# ---- EXPOSES in blast radius (a handler's callers are outside the language) ----


def _route_graph() -> FactBatch:
    """``GET /v1/runs`` routes to ``list_runs``, which calls ``_summarize``.

    ``list_runs`` has no in-language caller, which is the whole point: the framework
    invokes it through the decorator.
    """
    b = FactBatch()
    b.add_node(Node("py:api", NodeKind.MODULE, "api", "python", Provenance("api.py", 1)))
    b.add_node(Node("py:api.list_runs", NodeKind.FUNCTION, "list_runs", "python", Provenance("api.py", 10)))
    b.add_node(Node("py:api._summarize", NodeKind.FUNCTION, "_summarize", "python", Provenance("api.py", 30)))
    b.add_node(
        Node("py:endpoint:GET /v1/runs", NodeKind.ENDPOINT, "GET /v1/runs", "python", Provenance("api.py", 9))
    )
    b.add_edge(Edge("py:api", "py:api.list_runs", EdgeKind.CONTAINS))
    b.add_edge(Edge("py:api", "py:api._summarize", EdgeKind.CONTAINS))
    b.add_edge(
        Edge("py:endpoint:GET /v1/runs", "py:api.list_runs", EdgeKind.EXPOSES, Provenance("api.py", 9))
    )
    b.add_edge(Edge("py:api.list_runs", "py:api._summarize", EdgeKind.CALLS, Provenance("api.py", 12)))
    return b


def test_exposers_of_returns_the_routing_endpoints() -> None:
    store = FactStore(_route_graph())
    assert [n.name for n in store.exposers_of("py:api.list_runs")] == ["GET /v1/runs"]
    assert store.exposers_of("py:api._summarize") == []


def test_impact_of_a_handler_names_its_endpoint() -> None:
    """The regression: this returned [] and read as 'nothing depends on this handler',
    which for a public route is the most dangerous answer the graph can give."""
    store = FactStore(_route_graph())
    assert [(n.name, d) for n, d in store.impact_of("py:api.list_runs")] == [("GET /v1/runs", 1)]


def test_the_endpoint_is_transitively_reachable() -> None:
    """Changing what the handler calls also changes what the route serves — at 2 hops."""
    store = FactStore(_route_graph())
    radius = {n.name: d for n, d in store.impact_of("py:api._summarize")}
    assert radius == {"list_runs": 1, "GET /v1/runs": 2}


def test_callers_of_still_means_call_sites() -> None:
    """``EXPOSES`` joins blast radius, not the call graph: a handler has no call sites,
    and anything counting call sites must keep saying zero."""
    store = FactStore(_route_graph())
    assert store.callers_of("py:api.list_runs") == []


def test_impact_across_includes_exposes_by_default() -> None:
    store = FactStore(_route_graph())
    default = {n.name for n, _ in store.impact_across("py:api.list_runs")}
    explicit = {n.name for n, _ in store.impact_across("py:api.list_runs", kinds=(EdgeKind.CALLS,))}
    assert "GET /v1/runs" in default
    assert explicit == set()  # a caller that asks for CALLS only still gets the old reading


def test_summary_counts_edges_by_kind() -> None:
    """One total cannot show a kind that stopped being emitted.

    `edges: 31073` reads identically whether the call graph resolved or collapsed to zero
    while imports doubled. A kind silently going missing is the completeness failure
    `pkg verify` exists for, arriving from the other side: the edge is not dangling, it was
    never emitted at all.
    """
    batch = FactBatch()
    a = Node("py:mod:a", NodeKind.MODULE, "a", "python", Provenance("a.py", 1))
    b = Node("py:mod:b", NodeKind.MODULE, "b", "python", Provenance("b.py", 1))
    batch.add_node(a)
    batch.add_node(b)
    c = Node("py:mod:c", NodeKind.MODULE, "c", "python", Provenance("c.py", 1))
    batch.add_node(c)
    batch.add_edge(Edge(a.id, b.id, EdgeKind.IMPORTS))
    batch.add_edge(Edge(a.id, b.id, EdgeKind.CALLS))
    # A distinct pair, since `FactBatch.add_edge` de-duplicates on (src, dst, kind).
    batch.add_edge(Edge(a.id, c.id, EdgeKind.CALLS))

    summary = FactStore(batch).summary()

    assert summary["edges"] == 3
    assert summary["edges_calls"] == 2
    assert summary["edges_imports"] == 1
    assert summary["edges_reads"] == 0


def test_summary_reports_a_kind_with_no_edges_as_zero() -> None:
    """`REFERENCES: 0` is the line worth reading; a missing key looks unasked."""
    summary = FactStore(FactBatch()).summary()

    # Asserted over the summary's own keys rather than by looping the enum: `EdgeKind` is
    # `(str, Enum)`, and CodeQL reads the `str` base without seeing that the Enum metaclass
    # supplies `__iter__` — a false positive, but an error-severity one. Checking the keys
    # the method actually produced is the better assertion anyway: it catches a kind that
    # was dropped from the output, which looping the enum and indexing would too, and also
    # catches a stray extra key, which it would not.
    per_kind = {k: v for k, v in summary.items() if k.startswith("edges_")}
    assert len(per_kind) == len(EdgeKind.__members__), "one count per kind, no more, no less"
    assert set(per_kind.values()) == {0}, f"an empty graph has no edges of any kind: {per_kind}"


def test_summary_keeps_its_existing_keys() -> None:
    """Ten callers read this dict; adding keys must not move the ones already there."""
    summary = FactStore(FactBatch()).summary()

    assert set(summary) >= {"nodes", "grounded_nodes", "external_nodes", "edges"}
