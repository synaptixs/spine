"""Read-only code/document retrieval over one explicitly scoped frozen snapshot.

This additive API does not change HybridRetriever/search_graph's code-only contract
or inherit their benchmark claims. Callers supply admitted native IDs and immutable
(repo, file) text; this module never walks a checkout, installs, embeds or authenticates.
Index construction is separate from the query deadline. Names/path labels and code
recipe B within its canonical span/full Doc sections use Spine BM25, then shared RRF
and PageRank. PageRank runs only on the bounded visited subgraph, not an unbounded
graph followed by output clipping.
Native edge direction and provenance survive reverse walks. Counts describe method
candidates, not correctness, exhaustive system coverage or a causal explanation.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from orchestrator.pkg.bm25 import index_symbol_texts
from orchestrator.pkg.facts import Edge, FactBatch, Node, NodeKind
from orchestrator.pkg.hybrid import (
    TRAVERSAL_EDGES,
    HybridConfig,
    personalized_pagerank,
    reciprocal_rank_fusion,
)
from orchestrator.pkg.retrieval import word_tokens
from orchestrator.pkg.store import FactStore
from orchestrator.pkg.symbol_text import CODE_KINDS, SourceLines, symbol_text

SourceKey = tuple[str, str]
_MAX_EDGES = 10_000
_clock = time.monotonic


class RetrievalCancelledError(RuntimeError):
    """A caller cancelled before a complete result could be returned."""


@dataclass(frozen=True)
class RetrievalLimits:
    top_k: int = 8
    max_hops: int = 2
    max_visited: int = 100
    timeout_ms: int = 10_000

    def __post_init__(self) -> None:
        for value, low, high in (
            (self.top_k, 1, 20),
            (self.max_hops, 0, 2),
            (self.max_visited, 1, 100),
            (self.timeout_ms, 1, 10_000),
        ):
            if type(value) is not int or not low <= value <= high:
                raise ValueError("Invalid retrieval bounds")


@dataclass(frozen=True)
class TraversalHop:
    edge: Edge
    forward: bool

    @property
    def start(self) -> str:
        return self.edge.src if self.forward else self.edge.dst

    @property
    def end(self) -> str:
        return self.edge.dst if self.forward else self.edge.src


@dataclass(frozen=True)
class UnifiedHit:
    node: Node
    score: float
    legs: tuple[tuple[str, int], ...]
    path: tuple[TraversalHop, ...] = ()
    matched_terms: tuple[str, ...] = ()
    all_terms: bool = False


@dataclass(frozen=True)
class UnifiedResult:
    hits: tuple[UnifiedHit, ...]
    visited: int
    total: int | None
    truncated: bool | None
    pool_limited: bool
    hop_limited: bool
    visit_limited: bool
    edge_limited: bool
    unresolved_edges: int
    seed_limited: bool = False
    legs_used: tuple[str, ...] = ("name", "content", "graph")
    model: None = None

    @property
    def complete(self) -> bool:
        return not (
            self.pool_limited
            or self.seed_limited
            or self.hop_limited
            or self.visit_limited
            or self.edge_limited
            or self.unresolved_edges
        )


class _FrozenLines(SourceLines):
    """Use the existing code text recipe without any live filesystem reads."""

    def __init__(self, sources: Mapping[SourceKey, str]) -> None:
        super().__init__(Path("."))
        self._frozen = {key: value.splitlines() for key, value in sources.items()}

    def lines(self, file: str, repo: str = "") -> list[str] | None:
        return self._frozen.get((repo, file))


def _edge_key(edge: Edge) -> tuple[str, str, str, str, str, int, int]:
    prov = edge.provenance
    return (
        edge.src,
        edge.dst,
        edge.kind.value,
        prov.repo if prov else "",
        prov.file if prov else "",
        prov.line if prov else 0,
        prov.end_line or 0 if prov else 0,
    )


class UnifiedRetriever:
    """Prepared snapshot index. Explicit scope is applied before text/index/graph work.

    ``sources`` keys come from native Provenance.repo/file, not guessed symbol paths.
    Test/external/Intent nodes do not enter the default scope. Missing or malformed
    admitted source spans refuse construction; names-only fallback would hide a gap.
    The optional include_tests flag uses the canonical Node.test fact. Semantic search
    is unavailable here: there is deliberately no embedder/model parameter.
    """

    def __init__(
        self,
        store: FactStore,
        sources: Mapping[SourceKey, str],
        *,
        allowed_ids: Collection[str],
        include_tests: bool = False,
    ) -> None:
        nodes: dict[str, Node] = {}
        for nid in sorted(set(allowed_ids)):
            node = store.node(nid)
            if node is None:
                raise ValueError("Unknown snapshot entity in scope")
            if (
                node.grounded
                and node.kind in CODE_KINDS | {NodeKind.DOC}
                and (include_tests or not node.test)
            ):
                nodes[nid] = node
        # Do not retain or tokenize unrelated source entries.
        selected: dict[SourceKey, str] = {}
        for node in nodes.values():
            if node.provenance is None:
                raise ValueError("Missing admitted provenance")
            key = (node.provenance.repo, node.provenance.file)
            text = sources.get(key)
            if text is None or len(text.encode("utf-8")) > 2_000_000:
                raise ValueError("Missing or oversized admitted source")
            selected[key] = text
        lines = _FrozenLines(selected)
        docs: dict[SourceKey, list[int]] = {}
        # Scope exclusions must not stretch a section into its unselected neighbour.
        for node in store.nodes:
            if node.kind is NodeKind.DOC and node.grounded and node.provenance is not None:
                key = (node.provenance.repo, node.provenance.file)
                docs.setdefault(key, []).append(node.provenance.line)
        texts, labels = {}, {}
        cfg = HybridConfig()
        for nid, node in nodes.items():
            prov = node.provenance
            if prov is None:
                raise ValueError("Missing admitted provenance")
            body = lines.lines(prov.file, prov.repo)
            if body is None or not 1 <= prov.line <= len(body):
                raise ValueError("Invalid admitted source span")
            if prov.end_line is not None and not prov.line <= prov.end_line <= len(body):
                raise ValueError("Invalid admitted source span")
            labels[nid] = node.name + " " + prov.file
            if node.kind is NodeKind.DOC:
                later = [n for n in docs[(prov.repo, prov.file)] if n > prov.line]
                end = min(later) - 1 if later else len(body)
                if prov.end_line is not None:
                    end = min(end, prov.end_line)
                texts[nid] = "\n".join(body[prov.line - 1 : end])
            else:
                # Feed the shared recipe only the canonical admitted span. Unknown
                # end_line permits the declaration line, not an adjacent function.
                stop = prov.end_line or prov.line
                admitted = [""] * (prov.line - 1) + body[prov.line - 1 : stop]
                bounded = _FrozenLines({(prov.repo, prov.file): "\n".join(admitted)})
                texts[nid] = symbol_text(node, bounded, cfg.recipe)
        self._nodes = nodes
        self._name = index_symbol_texts(labels)
        self._content = index_symbol_texts(texts)
        self._terms = {nid: frozenset(word_tokens(text)) for nid, text in texts.items()}
        self._adj: dict[str, list[TraversalHop]] = {nid: [] for nid in nodes}
        self._edges: list[Edge] = []
        self._unresolved = 0
        # One canonical real edge per src/dst/kind; parallel call sites do not change ranks.
        chosen: dict[tuple[str, str, str], Edge] = {}
        for kind in sorted(TRAVERSAL_EDGES, key=lambda k: k.value):
            for edge in sorted(store.edges_of_kind(kind), key=_edge_key):
                if edge.src not in nodes or edge.dst not in nodes or edge.src == edge.dst:
                    continue
                prov = edge.provenance
                if prov is None or (prov.repo, prov.file) not in selected:
                    self._unresolved += 1
                    continue
                body = lines.lines(prov.file, prov.repo)
                if body is None or not 1 <= prov.line <= len(body):
                    raise ValueError("Invalid admitted edge provenance")
                if prov.end_line is not None and not prov.line <= prov.end_line <= len(body):
                    raise ValueError("Invalid admitted edge provenance")
                chosen.setdefault((edge.src, edge.dst, edge.kind.value), edge)
        self._edges = list(chosen.values())
        for edge in self._edges:
            self._adj[edge.src].append(TraversalHop(edge, True))
            self._adj[edge.dst].append(TraversalHop(edge, False))
        for hops in self._adj.values():
            hops.sort(key=lambda h: (h.end, _edge_key(h.edge), h.forward))

    def search(
        self,
        query: str,
        *,
        limits: RetrievalLimits | None = None,
        extra_seeds: Sequence[str] = (),
        cancelled: Callable[[], bool] | None = None,
    ) -> UnifiedResult:
        if not query.strip() or len(query) > 6000:
            raise ValueError("Invalid retrieval query")
        if any(nid not in self._nodes for nid in extra_seeds):
            raise ValueError("Seed outside admitted scope")
        bounds, cfg = limits or RetrievalLimits(), HybridConfig()
        deadline = _clock() + bounds.timeout_ms / 1000

        def check() -> None:
            if cancelled is not None and cancelled():
                raise RetrievalCancelledError("Retrieval cancelled")
            if _clock() >= deadline:
                raise TimeoutError("Retrieval deadline exceeded")

        check()
        words = word_tokens(query)
        named = self._name.ranked(words, limit=cfg.pool + 1, check=check)
        content = self._content.ranked(words, limit=cfg.pool + 1, check=check)
        pool_limited = len(named) > cfg.pool or len(content) > cfg.pool
        legs = {
            "name": [nid for nid, _ in named[: cfg.pool]],
            "content": [nid for nid, _ in content[: cfg.pool]],
        }
        primary = reciprocal_rank_fusion(legs, k=cfg.rrf_k)
        seed_limited = len(primary) > cfg.seeds
        seed_ids = [nid for nid, _ in primary[: cfg.seeds]]
        seed_ids += sorted(set(extra_seeds) - set(seed_ids))
        visit_limited = len(seed_ids) > bounds.max_visited
        seed_ids = seed_ids[: bounds.max_visited]
        paths: dict[str, tuple[TraversalHop, ...]] = {nid: () for nid in seed_ids}
        queue = deque(seed_ids)
        hop_limited = edge_limited = False
        edges_read = 0
        walked_edges: dict[tuple[str, str, str, str, str, int, int], Edge] = {}
        while queue:
            check()
            nid = queue.popleft()
            path = paths[nid]
            for hop in self._adj[nid]:
                check()
                edges_read += 1
                if edges_read > _MAX_EDGES:
                    edge_limited = True
                    break
                walked_edges[_edge_key(hop.edge)] = hop.edge
                if hop.end in paths:
                    continue
                if len(path) >= bounds.max_hops:
                    hop_limited = True
                    continue
                if len(paths) >= bounds.max_visited:
                    visit_limited = True
                    continue
                paths[hop.end] = (*path, hop)
                queue.append(hop.end)
            if edge_limited:
                break
        check()
        batch = FactBatch()
        for nid in sorted(paths):
            batch.add_node(self._nodes[nid])
        # Only visited endpoints may carry PageRank; preserve native directed facts.
        for edge in walked_edges.values():
            check()
            if edge.src in paths and edge.dst in paths:
                batch.add_edge(edge)
        seeds = {nid: 1.0 / (cfg.rrf_k + rank) for rank, nid in enumerate(seed_ids, start=1)}
        ppr = personalized_pagerank(
            FactStore(batch), seeds, restart=cfg.restart, iterations=cfg.iterations, check=check
        )
        legs["graph"] = [nid for nid, _ in sorted(ppr.items(), key=lambda row: (-row[1], row[0]))]
        fused = reciprocal_rank_fusion(legs, k=cfg.rrf_k)
        check()
        # A connected generic one-word hit must not bury an independent source
        # matching every query term. RRF orders within this explicit lexical tier;
        # term coverage is a ranking explanation, never a factual-support score.
        terms = frozenset(words)
        fused.sort(key=lambda row: (not (bool(terms) and terms <= self._terms[row[0]]), -row[1], row[0]))
        total = (
            None
            if (
                pool_limited
                or seed_limited
                or hop_limited
                or visit_limited
                or edge_limited
                or self._unresolved
            )
            else len(fused)
        )
        ranks = {leg: {nid: rank for rank, nid in enumerate(ids, 1)} for leg, ids in legs.items()}
        hits = tuple(
            UnifiedHit(
                self._nodes[nid],
                score,
                tuple((leg, ranks[leg][nid]) for leg in sorted(ranks) if nid in ranks[leg]),
                paths.get(nid, ()),
                tuple(sorted(terms & self._terms[nid])),
                bool(terms) and terms <= self._terms[nid],
            )
            for nid, score in fused[: bounds.top_k]
        )
        check()
        return UnifiedResult(
            hits,
            len(paths),
            total,
            total > len(hits) if total is not None else None,
            pool_limited,
            hop_limited,
            visit_limited,
            edge_limited,
            self._unresolved,
            seed_limited=seed_limited,
        )
