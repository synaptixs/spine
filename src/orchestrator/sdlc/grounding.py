"""PKG-grounded codegen context — the seam between the codegen adapter and the PKG.

``LLMCodegenAdapter`` generates into a fresh worktree and knows nothing about
the codebase it is extending: it reinvents types that already exist and ignores
the conventions around them. ``PKGCodegenGrounder`` closes that gap. It scores
the spec's text against the repo's grounded symbols (``relevant_symbols``),
reads the *actual source* of the best matches off disk via their provenance
spans, and renders a context block the adapter prepends to its prompts — so
generated code imports the real APIs instead of guessing at them.

It also folds in **documentation**: when a reused symbol is described by a repo
doc (a ``MENTIONS`` edge from doc ingestion), the human prose for that symbol's
section is attached to its block — so the model gets not just the code but *what
it's for*. Deterministic and read-only: lexical retrieval + file reads, no LLM.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from orchestrator.pkg import FactStore, GroundedRetriever, Node, RepoCodeExtractor, load_or_extract
from orchestrator.pkg.docs import DocPage
from orchestrator.sdlc.required_behavior import Requirement

_MAX_SNIPPET_LINES = 24  # per-symbol source excerpt
_MAX_CONTEXT_CHARS = 8_000  # total context budget
_MAX_DOC_CHARS = 500  # per-symbol documentation excerpt
_MAX_NAMED_SYMBOLS = 6  # definitions pulled in to answer a type error
_MAX_EXPLICIT_SYMBOLS = 4  # exact identifiers in a verbose ticket take precedence
_MAX_COVERED_SYMBOLS = 40  # symbols in the touched files whose callers are walked for covering tests


class PKGCodegenGrounder:
    """Builds an existing-codebase context block for a feature spec."""

    def __init__(
        self,
        retriever: GroundedRetriever,
        *,
        root: Path,
        store: FactStore | None = None,
        doc_pages: dict[str, DocPage] | None = None,
    ) -> None:
        self._retriever = retriever
        self._root = root
        self._store = store
        self._doc_pages = doc_pages or {}

    @classmethod
    def from_repo(
        cls, root: Path | str, *, use_cache: bool = True, cache_dir: Path | None = None
    ) -> PKGCodegenGrounder:
        from orchestrator.pkg.doc_link import link_docs
        from orchestrator.pkg.doc_source import read_doc_pages

        root_path = Path(root)
        batch = (
            load_or_extract(root_path, cache_dir=cache_dir)
            if use_cache
            else RepoCodeExtractor().extract(root_path)
        )
        # Fold the repo's docs into the graph so reused symbols carry their prose. Keep the
        # section pages so a MENTIONS edge can be rendered back to the text it came from.
        doc_pages = {p.title: p for p in read_doc_pages(root_path)}
        batch = link_docs(batch, root_path)
        store = FactStore(batch)
        return cls(GroundedRetriever(store), root=root_path, store=store, doc_pages=doc_pages)

    def context_for_spec(self, spec: dict[str, Any]) -> str:
        """The codebase-context block, or '' when nothing in the repo is relevant.

        Leads with the committed memory bank's domain knowledge (if present), then
        the lexically-relevant PKG symbols. The memory bank shows even when no
        symbols match (e.g. a greenfield repo that's been `understand`-ed)."""
        from orchestrator.knowledge.access import memory_bank_grounding

        sections: list[str] = []
        mb = memory_bank_grounding(self._root)
        if mb:
            sections.append(mb)

        query = _spec_query(spec)
        explicit = self._explicit_symbols(query)
        explicit_ids = {node.id for node in explicit}
        symbols = explicit + [node for node in self._ranked(query) if node.id not in explicit_ids]
        blocks: list[str] = []
        budget = _MAX_CONTEXT_CHARS
        # Skip what does not fit; never stop. `break` here means one oversized symbol
        # hides every symbol ranked below it — the same silent-drop that cost three
        # separate runs in the codegen context builders.
        skipped = 0
        for symbol in symbols:
            block = self._symbol_block(symbol)
            if len(block) > budget:
                skipped += 1
                continue
            budget -= len(block)
            blocks.append(block)
        if skipped:
            blocks.append(
                f"\n[{skipped} further symbol(s) omitted for size — their absence is not "
                "evidence they do not exist.]\n"
            )
        if blocks:
            sections.append(
                "EXISTING CODEBASE CONTEXT (from the Product Knowledge Graph — real "
                "code, with file:line provenance). Reuse these APIs instead of "
                "reinventing them; import them by the module paths shown; match "
                "their naming and style conventions:\n\n" + "\n".join(blocks)
            )
        return "\n\n".join(sections)

    def _ranked(self, query: str) -> list[Node]:
        """The lexical API surface, or hybrid search's code hits with ``SPINE_HYBRID_CODEGEN=1``.

        Opt-in (D11): the sealed read measured where a change lands, not whether a patch resolves.
        """
        from orchestrator.pkg.hybrid import HybridRetriever, hybrid_codegen_enabled

        if not hybrid_codegen_enabled() or self._store is None:
            return self._retriever.api_surface(query)
        from orchestrator.pkg.embed import default_embedder

        hits = HybridRetriever(self._store, self._root, embedder=default_embedder()).search(query, limit=8)
        return [hit.node for hit in hits if not hit.weak]

    def _explicit_symbols(self, query: str) -> list[Node]:
        """Prioritize exact PKG identifiers named in a ticket, even amid broad prose.

        Long issue descriptions can rank generic graph/export symbols above an
        explicitly named entry point. Match only grounded facts, never guessed
        paths or substrings; retain the lexical retriever for all other cases.
        """
        if self._store is None:
            return []
        mentioned: set[str] = set()
        for match in re.finditer(r"\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\b", query):
            token = match.group()
            first = token.split(".", 1)[0]
            mixed_case = any(ch.islower() for ch in first) and any(ch.isupper() for ch in first[1:])
            # A qualified identifier is also explicit, even when every segment is
            # lowercase (for example, wizard.app.api_search_stream). Bare lowercase
            # words remain with lexical retrieval rather than consuming this budget.
            if not mixed_case and "." not in token:
                continue
            mentioned.add(token)
            if mixed_case and "." in token:
                mentioned.add(first)
        if not mentioned:
            return []
        ranked: list[tuple[int, str, Node]] = []
        for node in self._store.nodes:
            if not node.grounded or node.external:
                continue
            matches = [
                name for name in mentioned if node.name == name or node.id.endswith((":" + name, "." + name))
            ]
            if matches:
                ranked.append((max(map(len, matches)), node.id, node))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        return [node for _, _, node in ranked[:_MAX_EXPLICIT_SYMBOLS]]

    def context_for_symbols(self, names: list[str], *, intro: str = "") -> str:
        """Definitions of specific named symbols, for when something says one is wrong.

        The lexical retrieval behind ``context_for_spec`` answers "what is this ticket
        about". This answers a narrower question the type checker asks by name: *what does
        ``MCPToolHandler`` actually have on it?* A run wired a display through
        ``handler.input_schema``, was told no such attribute exists, guessed ``handler.tool``,
        and was told the same — because the class lives in a file no stage ever showed it. The
        graph knows where it is defined; nothing was asking.
        """
        if self._store is None or not names:
            return ""
        wanted = {n for n in names if n}
        blocks: list[str] = []
        seen: set[str] = set()
        for node in self._store.nodes:
            if node.external or node.id in seen:
                continue
            # Match the last dotted segment: mypy reports `MCPToolHandler`, the graph may
            # hold `orchestrator.mcp.handler.MCPToolHandler`.
            if node.name in wanted or node.name.rsplit(".", 1)[-1] in wanted:
                seen.add(node.id)
                blocks.append(self._symbol_block(node))
            if len(blocks) >= _MAX_NAMED_SYMBOLS:
                break
        if not blocks:
            return ""
        return (
            intro
            or (
                "DEFINITIONS of the symbols named in the errors above — read these before "
                "changing the call. If the attribute you want is not on the class, it is not "
                "there to be reached; take a different route rather than guessing another "
                "name:\n"
            )
        ) + "\n".join(blocks)

    def covering_test_files(self, paths: Sequence[str]) -> list[str]:
        """Test files that reach code defined in ``paths`` through the call graph (SSPN-223).

        An optional capability, reached with ``getattr`` like ``context_for_required_entry_points``:
        the ``CodegenGrounder`` Protocol is not extended, so other grounders and test doubles stay
        valid. Files that exercise the most touched symbols come first, then by path. Bounded: only
        the first ``_MAX_COVERED_SYMBOLS`` symbols of the touched files are walked, so a very large
        module gives a floor, not a total. Empty without a store, for a path the graph does not
        hold, or for code no test reaches.
        """
        if self._store is None:
            return []
        from collections import Counter

        from orchestrator.pkg.facts import EdgeKind, NodeKind

        wanted = {p.replace("\\", "/") for p in paths}
        targets = sorted(
            (
                n
                for n in self._store.nodes
                if n.provenance is not None
                and n.provenance.file in wanted
                and n.kind in (NodeKind.FUNCTION, NodeKind.TYPE)
                and not n.test
            ),
            key=lambda n: (n.provenance.file, n.provenance.line, n.id),  # type: ignore[union-attr]
        )[:_MAX_COVERED_SYMBOLS]
        files: Counter[str] = Counter()
        for target in targets:
            reached = {
                node.provenance.file
                for node, _ in self._store.impact_across(target.id, kinds=(EdgeKind.CALLS,), max_depth=4)
                if node.test and node.provenance is not None
            }
            files.update(reached)
        return [f for f, _ in sorted(files.items(), key=lambda kv: (-kv[1], kv[0]))]

    def context_for_required_entry_points(self, requirements: Sequence[Requirement]) -> str:
        """Sibling implementations of each requirement's declared entry point, if any.

        SSPN-120 (D26). ``context_for_spec``'s lexical match would, for a requirement
        whose entry point is the buggy symbol itself, just show that same (missing-a-call)
        source back — proving nothing, since the bug is an absence. What actually helps is
        a sibling implementation that wires correctly: a different rule type's loader that
        does call its compiler. Uses only facts the graph already captures (``IMPLEMENTS``
        edges via ``implements_of``/``implementors_of`` — no new PKG fact type, no extractor
        change, per D25). Empty whenever nothing resolves, same as every other empty-result
        case in this file.
        """
        if self._store is None:
            return ""
        blocks: list[str] = []
        budget = _MAX_CONTEXT_CHARS
        seen: set[str] = set()
        skipped = 0
        for req in requirements:
            if not req.entry_point:
                continue
            target = self._resolve_entry_point(req.entry_point)
            if target is None:
                continue
            bases = self._store.implements_of(target.id)
            siblings = {
                sibling.id: sibling
                for base in bases
                for sibling in self._store.implementors_of(base.id)
                if sibling.id != target.id
            }
            for sibling in siblings.values():
                if sibling.id in seen:
                    continue
                block = self._symbol_block(sibling)
                if len(block) > budget:
                    skipped += 1
                    continue
                budget -= len(block)
                seen.add(sibling.id)
                blocks.append(block)
        if not blocks:
            return ""
        if skipped:
            blocks.append(
                f"\n[{skipped} further sibling implementation(s) omitted for size — their "
                "absence is not evidence they do not exist.]\n"
            )
        return (
            "SIBLING IMPLEMENTATIONS that wire correctly (from the Product Knowledge Graph) — "
            "each required-behavior check below names an entry point; these are OTHER "
            "implementations of the same base type. If the one you are changing is missing "
            "a call one of these already makes, that is very likely the gap:\n\n" + "\n".join(blocks)
        )

    def _resolve_entry_point(self, entry_point: str) -> Node | None:
        """The grounded node a manifest's dotted-path or short-name entry point names."""
        short_name = entry_point.rsplit(".", 1)[-1]
        for node in self._store.find(short_name) if self._store else ():
            if node.grounded:
                return node
        return None

    def _symbol_block(self, symbol: Node) -> str:
        prov = symbol.provenance
        header = f"### {symbol.kind.value} `{symbol.id}`" + (f"  @ {prov}" if prov else "")
        snippet = self._read_span(symbol)
        language = symbol.language or {
            "py": "python",
            "ts": "typescript",
            "cs": "csharp",
            "go": "go",
            "rust": "rust",
            "perl": "perl",
            "rb": "ruby",
            "kt": "kotlin",
        }.get(symbol.id.split(":", 1)[0], "python")
        body = f"{header}\n```{language}\n{snippet}\n```\n" if snippet else f"{header}\n"
        return body + self._doc_block(symbol)

    def _doc_block(self, symbol: Node) -> str:
        """The human documentation for a symbol — the prose of the doc section that MENTIONS it,
        bounded. Empty when nothing documents it (or docs weren't ingested)."""
        if self._store is None:
            return ""
        for doc in self._store.docs_for(symbol.id):
            page = self._doc_pages.get(doc.name)
            if page is None:
                continue
            excerpt = page.text.strip()
            if len(excerpt) > _MAX_DOC_CHARS:
                excerpt = excerpt[:_MAX_DOC_CHARS].rstrip() + " …"
            return f"Documented in `{doc.name}`:\n> " + excerpt.replace("\n", "\n> ") + "\n"
        return ""

    def _read_span(self, symbol: Node) -> str:
        prov = symbol.provenance
        if prov is None:
            return ""
        try:
            lines = (self._root / prov.file).read_text(encoding="utf-8").splitlines()
        except OSError:
            return ""
        start = prov.line - 1
        end = prov.end_line if prov.end_line is not None else prov.line
        excerpt = lines[start : min(end, start + _MAX_SNIPPET_LINES)]
        if end - start > _MAX_SNIPPET_LINES:
            excerpt.append("    # … truncated …")
        return "\n".join(excerpt)


def _spec_query(spec: dict[str, Any]) -> str:
    """Concatenate the spec's prose fields into one retrieval query."""
    parts = [
        str(spec.get(k) or "")
        for k in ("title", "summary", "description", "scope", "user_story", "technical_notes")
    ]
    for key in ("acceptance_criteria", "reproduction"):
        items = spec.get(key)
        if isinstance(items, list):
            parts.extend(str(c) for c in items)
    return " ".join(p for p in parts if p)


__all__ = ["PKGCodegenGrounder"]
