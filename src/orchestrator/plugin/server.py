"""Expose the orchestrator *as* an MCP server (the plugin surface).

This is the inverse of ``orchestrator.mcp`` (which *consumes* MCP servers):
here the orchestrator is the server, so Claude Code / Codex / Claude Desktop can
call its capabilities as tools. The MCP server is a thin façade — each tool runs
the real engine (intake, PKG grounding, readiness).

**Three tiers, separated by what a tool can cost you if it is wrong.**

**1. Read-only comprehension** — ``doctor``, ``pkg_grounding``, ``read_memory_bank``,
``ingest_preview`` (dry-run), and the graph-query set ``map_repo`` / ``blast_radius`` /
``explain_symbol`` / ``investigate`` / ``localize`` / ``regression_gaps`` / ``root_cause`` /
``docs_for``. Hands an assistant Spine's *engineering decisions* (what breaks, what's
untested, where a change lands, which docs describe it) with ``file:line`` provenance.
Deterministic, no credentials — except ``root_cause``'s opt-in ``use_llm`` enrichment; with hybrid
search on and the semantic extra, a ranking also depends on the pinned embedding model, which each
output names (``investigate``, ``root_cause``, ``search_graph``). These
take a local path **or a git URL** (shallow-cloned behind the CLI's SSRF/host-allow-list
guard).

``blast_radius`` and ``investigate`` additionally take ``repos`` — a ``.spine/repos.yaml`` —
and answer across every declared repository, reporting the dependents a change reaches in
*other* repos. ``pkg_joins`` proposes or checks the topology that makes those edges possible;
it is read-only and never writes a config. Every multi-repo answer carries a ``standing``
block, because a merged graph built over a dirty tree looks identical to one that is
reproducible.

**2. Plan and decide** — ``sdlc_plan`` and ``sdlc_approve``. These *write*, but only under
``.spine/`` in the repo, and they still need no model and no credentials: ``build_plan``
passes ``llm=None`` throughout, so the twelve-section document is rendered from the graph,
git and the tree alone. That property is the point of this tier rather than an accident of
it — it is what lets a host with its own model and its own tracker credentials drive Spine
on a machine where Spine itself has neither.

**3. The gated ``sdlc`` run** — ``sdlc_feature`` and the ``sdlc_start_run`` / ``_status`` /
``_decide_gate`` / ``_result`` set. **Gated means two things, and both matter.** It spends
real money: every call drives a model through codegen, tests and review. And with
``live=true`` it writes where you cannot take it back — a tracker issue, a pushed branch, an
open PR — which is why ``live`` additionally requires ``confirm=true``, an explicit human
authorization on top of whatever confirmation the host already asks for. Safe mode
(``live=false``) still costs tokens; it just keeps every write local.

**The free half of the back half** — ``understand_repo`` (build or check the ``episteme/``
bank; the one write, under the repo), ``profile_repo``, ``design_change`` and
``sdlc_baseline``. Deterministic, no credentials, apart from ``design_change``'s opt-in
``use_llm`` (and, with hybrid search on and the semantic extra, its ranking's pinned embedding
model). ``state`` has no tool of its own because ``map_repo`` already is it.

**The gated half of the back half** — ``sdlc_address_review`` (push a fix for review
comments to the PR branch), ``sdlc_complete`` (transition the merged PR's ticket),
``sdlc_remediate`` (drift report → remediation runs; ``live`` opens PRs) and ``audit_repo``
(a persona reads the repo on a model, writes nothing). The first two have no local mode and
need ``confirm=true`` on every call; ``remediate`` gates ``live`` like ``sdlc_feature``.

**Operator tools** — ``registry_runs`` / ``registry_approvals`` / ``registry_decide`` /
``registry_trace``. "What is running, what is waiting on me", over HTTP to the registry
(``orchestrator up``) — the successor to the removed terminal UI. Observing is read-only;
deciding a gate is destructive, because a rejection ends a run.

An assistant should work down the tiers, not up: comprehend, then plan and get the plan
approved, then build. A run that starts at tier 3 is one nobody reviewed.

**The tiers are metadata, not only prose.** Every tool is registered with MCP
``ToolAnnotations`` derived from its tier (``_TIER`` → ``tool_annotations``): read-only,
destructive, idempotent, open-world. A host uses those for its confirmation UX, so the
tier model is enforced by the client rather than by a docstring a model may not read.
A tool without a tier does not register — ``_register_tools`` raises, and a test says so
before a host does.

**And the tiers are scopes, on HTTP.** Each tier names the OAuth scope a bearer token needs
(``spine:read`` / ``spine:plan`` / ``spine:run``, in ``orchestrator.plugin.auth``), and every
registered tool is wrapped in a guard that reads the verified token at call time and
refuses — naming the scope it needed and the scopes the token has — when it is missing.
The SDK only checks scopes server-wide, so the per-tool check has to live here. Over stdio
there is no token, and the guard passes: a local subprocess a host launched already holds
the user's ``.env``.

**And the tiers are adoption levels** (``LEVELS``). ``ORCHESTRATOR_MCP_LEVEL`` — ``pkg``
(the default: comprehension only), ``plan`` (+ plan and decide) or ``build`` (every tool) —
decides which tiers are registered at all, so a developer who wants the code and docs graph
gets a short list, and adopts planning and the gated run when they choose to. ``doctor``
reports the level and how to raise it.

**Every tool advertises what it returns** (``plugin/outputs.py``): a ``TypedDict`` per tool,
attached to the registered function so the SDK derives an output schema and validates the
result, while the tool keeps returning a plain ``dict``. The test suite's drift guard fails
on any returned key the type does not declare.

**Prompts and resources, for hosts that are not Claude Code** (``plugin/prompts.py``,
``plugin/resources.py``). The ``understand-codebase`` skill's "which tool, in which order"
ships as five MCP prompts; the committed ``episteme/`` bank, the build documents and the
state report are readable as ``spine://`` resources. Both register beside the tools.

Tool *implementations* are module-level functions (unit-testable without the ``mcp``
extra); ``build_server`` lazy-imports the SDK's server class and registers them.
"""

from __future__ import annotations

import functools
import inspect
import os
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, overload

from orchestrator.plugin.auth import SCOPE_PLAN, SCOPE_READ, SCOPE_RUN
from orchestrator.plugin.progress import Reporter
from orchestrator.plugin.repo_access import open_repo as _open_repo

if TYPE_CHECKING:
    # Annotation only. The PKG is imported lazily in this module on purpose, so this stays out of module
    # load — but naming the class lets the graph bind `store.method()` calls to `FactStore` (B60).
    from orchestrator.pkg import FactStore

    # The lookup lives in `pkg.untraced`, shared with the CLI (SSPN-303); built where it is used.
    from orchestrator.pkg.untraced import UntracedLookup as _Untraced

# The SDK injects its ``Context`` into a parameter annotated with this class and keeps it
# out of the input schema — but it resolves the annotation through this module's globals
# at registration, so the name must exist at runtime. Without the ``mcp`` extra (the tool
# implementations stay importable without it) it aliases to ``Any`` and nothing changes.
try:
    from mcp.server.mcpserver import Context
except ImportError:  # pragma: no cover - only without the extra
    Context = Any  # type: ignore[assignment,misc]


def doctor() -> dict[str, Any]:
    """Report environment readiness (LLM provider, Confluence/Jira, MCP, …) and which
    install is answering: ``server`` carries the package version, the interpreter, the
    MCP SDK version and the extras present — so a stale console script on a host's PATH
    is visible from the host, not just from a shell."""
    from orchestrator.doctor import run_env_checks, server_identity

    results = run_env_checks()
    return {
        "all_passed": all(r.passed for r in results),
        "server": server_identity(),
        "level": _level_report(),
        "checks": [{"name": r.name, "passed": r.passed, "detail": r.detail} for r in results],
    }


async def ingest_preview(source: str) -> dict[str, Any]:
    """Preview the backlog for a requirements source — dry-run, writes nothing.

    ``source`` is a ``<kind>://<root>`` URI: ``file://./spec.md``,
    ``confluence://<id>``, ``notion://<id>``, or ``mcp-confluence://<id>``.
    Returns the derived intents + gap summary.
    """
    from orchestrator.intake.factory import build_service_for
    from orchestrator.intake.service import parse_source_uri

    _, root_id = parse_source_uri(source)
    plan = await build_service_for(source, dry_run=True).analyze(root_id)
    return {
        "documents": len(plan.documents),
        "intent_count": len(plan.intents),
        "intents": [{"id": i.id, "title": i.title} for i in plan.intents],
        "gap_count": len(plan.gaps),
        "blocked": plan.blocked,
    }


async def sdlc_feature(
    source: str,
    intent_id: str | None = None,
    repo: str | None = None,
    language: str = "auto",
    layout: str = "auto",
    package_name: str | None = None,
    live: bool = False,
    confirm: bool = False,
    max_refine: int = 3,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Build ONE intent end to end: spec → grounded codegen → tests → branch. Reports
    progress per stage (spec, layout, design, implement, tests, refine, judge, PR) when the
    host asks for it.

    Works for **greenfield and brownfield**:
    - ``repo`` — a git URL/owner-slug to branch from (e.g. ``https://github.com/me/app``
      or ``me/app``). Omit for a throwaway scratch repo (pure greenfield demo).
    - ``layout`` — ``auto`` (scaffold only empty repos), ``new`` (always scaffold a
      fresh ``src/<pkg>/`` skeleton — greenfield into an existing repo), or
      ``existing`` (follow the repo's own structure — **brownfield**).
    - ``language`` — ``auto`` (detect from the repo) or an explicit
      ``python|java|kotlin|typescript|csharp|c|cpp|go|rust|php|perl|ruby|sql``.
    - ``package_name`` — the target project/package. A .NET project name selects which project
      the change is built in; otherwise it overrides the scaffold package name (greenfield).

    Safe by default (``live=False``): a local branch + diff, dry-run Jira, NO
    external writes. ``live=True`` creates a real Jira issue, pushes a branch,
    and opens a PR — and is **gated**: it requires ``confirm=true`` (an explicit
    human authorization, on top of the host's own tool-use confirmation).
    """
    if live and not confirm:
        raise PermissionError(
            "live=true creates a real Jira issue + PR; pass confirm=true to authorize the write."
        )
    from orchestrator.core.env import load_local_env
    from orchestrator.core.llm import BudgetExceededError, run_budget_from_env
    from orchestrator.sdlc.feature_runner import FeatureRunError, run_feature

    # The same per-run cap as `sdlc feature` (B33): SDLC_RUN_BUDGET_USD, $25 by default, 0 to
    # disable. One budget per call, so a long-lived server does not pool two runs into one cap.
    load_local_env()
    try:
        budget = run_budget_from_env()
    except ValueError as exc:
        return {"passed": False, "error": str(exc)}
    progress = Reporter(ctx)
    try:
        result = await run_feature(
            source,
            intent_id=intent_id,
            repo=repo,
            language=language,
            layout_mode=layout,
            package_name=package_name,
            live=live,
            max_refine=max_refine,
            log=progress.as_log(),
            budget=budget,
        )
    except FeatureRunError as exc:
        return {"passed": False, "error": str(exc)}
    except BudgetExceededError as exc:
        return {
            "passed": False,
            "error": f"{exc} — raise SDLC_RUN_BUDGET_USD for this run, or set it to 0 to disable the cap.",
        }
    return {
        "passed": result.passed,
        "intent_id": result.intent_id,
        "issue_key": result.issue_key,
        "branch": result.branch,
        "files": result.files,
        "iterations": result.iterations,
        "grounding_chars": result.grounding_chars,
        "live": result.live,
        "pr_url": result.pr_url,
    }


def pkg_grounding(repo_path: str, spec_text: str) -> dict[str, Any]:
    """Existing-code context a repo's Product Knowledge Graph surfaces for a spec.

    Deterministic, read-only (no LLM): the real APIs/types the codegen would
    reuse, with ``file:line`` provenance. Empty for an unrelated/greenfield repo.
    """
    from orchestrator.sdlc.grounding import PKGCodegenGrounder

    grounder = PKGCodegenGrounder.from_repo(repo_path)
    context = grounder.context_for_spec({"title": spec_text, "summary": spec_text})
    return {"chars": len(context), "context": context}


def read_memory_bank(repo_path: str, section: str | None = None) -> dict[str, Any]:
    """Read a repo's committed memory bank (``memory-bank/``) — code-true project
    knowledge built by ``orchestrator understand``.

    Without ``section``: the section list + the index. With ``section`` (e.g.
    ``architecture`` / ``domain-model`` / ``conventions``): that section's markdown.
    Lets an external agent ground on the project's real structure + conventions.
    """
    from orchestrator.knowledge.access import read_memory_bank as _read

    return _read(repo_path, section)


# --- comprehension / graph-query tools --------------------------------------------------
# Thin façades over the same engine the `state` / `investigate` / `localize` / `regression`
# / `pkg` / `rca` CLI commands use. Each returns structured fields an assistant reasons over,
# plus a ``markdown`` rendering. ``repo_path`` is a local path OR a git URL (shallow-cloned
# behind the same SSRF/host-allow-list guard as the CLI). Read-only + deterministic + no
# credentials — except ``root_cause``'s opt-in ``use_llm`` enrichment.


#: What the walk behind this call's graph skipped or could not read (D9; B107, B108, B125), set where
#: the graph is loaded and attached to the answer by :func:`_with_walk_health`. Per call, so one tool
#: call's partial graph cannot leak into the next answer.
_WALK_HEALTH: ContextVar[dict[str, Any] | None] = ContextVar("spine_walk_health", default=None)


def _note_walk_health(batch: Any, repo: str | None = None) -> None:
    """Record ``batch``'s walk health for the answer being built; a clean walk records nothing."""
    health = getattr(batch, "walk_health", None)
    if health is None or health.clean:
        return
    report = health.as_dict()
    current = _WALK_HEALTH.get()
    if repo is not None:
        merged = dict(current or {})
        merged.setdefault("repos", {})[repo] = report
        _WALK_HEALTH.set(merged)
    elif current is None:
        _WALK_HEALTH.set(report)


def _with_walk_health(fn: Callable[..., Any]) -> Callable[..., Any]:
    """A tool that answers from a graph says when that graph is partial or thin (D9): a ``walk_health``
    block beside the answer, present only when the walk could not read something — an unreadable
    folder (B108), a language whose grammar is not installed (B107), a gitignore rule that was off
    (B125). Without it, "no callers" from a graph that could not see the callers reads as a fact."""
    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def run_async(*args: Any, **kwargs: Any) -> Any:
            token = _WALK_HEALTH.set(None)
            try:
                return _attach_walk_health(await fn(*args, **kwargs))
            finally:
                _WALK_HEALTH.reset(token)

        return run_async

    @functools.wraps(fn)
    def run(*args: Any, **kwargs: Any) -> Any:
        token = _WALK_HEALTH.set(None)
        try:
            return _attach_walk_health(fn(*args, **kwargs))
        finally:
            _WALK_HEALTH.reset(token)

    return run


def _attach_walk_health(answer: Any) -> Any:
    report = _WALK_HEALTH.get()
    if report and isinstance(answer, dict) and "walk_health" not in answer:
        answer = {**answer, "walk_health": report}
    return answer


@contextmanager
def _repo_store(
    repo_path: str, *, with_docs: bool = False, with_unbound: bool = False
) -> Iterator[tuple[Any, Any, _Docs | None, _Untraced | None]]:
    """Yield ``(FactStore, repo Path, docs, untraced)`` for a local path or git URL.

    The store is always the code-only graph. ``with_docs`` adds a doc lookup beside it (D14,
    SSPN-79) — ``link_docs`` on the same batch, after the store has taken its snapshot of the
    edges, so no tool that queries the store ever sees a ``MENTIONS`` edge. ``with_unbound`` adds
    the calls the graph could not bind (B62), loaded *with* the graph so a cold call extracts once;
    that list is extra evidence, so a failure to load it leaves the graph answer and says why.

    The graph is kept for the next call while the tree holds still (B110, ``graph_memo``): the
    store may be shared between calls, the batch is this call's own copy."""
    from orchestrator.plugin import graph_memo

    with _open_repo(repo_path) as repo:

        def load() -> graph_memo.Loaded:
            from orchestrator.pkg import load_or_extract

            if not with_unbound:
                return load_or_extract(repo), None, None
            from orchestrator.pkg import persistence

            try:
                batch, index = persistence.load_with_unbound(repo)
            except Exception as exc:  # noqa: BLE001 — extra evidence; the code answer must survive
                return load_or_extract(repo), None, type(exc).__name__
            return batch, index, None

        batch, store, (_, index, why), kept_docs = graph_memo.load(
            Path(repo).resolve(), with_unbound=with_unbound, loader=load
        )
        _note_walk_health(batch)
        from orchestrator.pkg.untraced import UntracedLookup

        untraced = (
            UntracedLookup(store, {"": index} if index is not None else None, why) if with_unbound else None
        )
        yield store, repo, (_Docs.single(batch, repo, keep=kept_docs) if with_docs else None), untraced


_VIA_RANK = {"symbol": 0, "class": 1, "module": 2}


class _Docs:
    """The doc pages describing a symbol, looked up in a doc-linked view kept apart from the
    code graph a tool queries. In the same store, ``MENTIONS`` edges would make every page that
    names a symbol one of its ``touches`` and every section title a ``find`` hit.

    ``resolve(node_id)`` answers which doc-linked store to ask, and by which id. One repository:
    its own batch, linked on first use — a symbol that is not found never pays for the doc pass.
    Several (D26): the node's own repository, from the batch the merge already extracted, asked by
    unscoped id — a document describes the repository it lives in, so a web README naming
    ``create_order`` never lands on billing's handler, and a neighbour in another repository is
    never a reason to read that repository's docs.

    Docs are extra evidence. Linking that fails leaves every match with no docs and ``error``
    set, and the tool still returns its code answer.

    **External docs join the same view** (SSPN-80). When the repository declares ``docs:``
    sources in ``.spine/repos.yaml``, their cached pages are bound against the same linked store
    at link time — never stored as edges, so a rename drops a stale mention without a re-pull —
    and ``external`` collects each source's standing (age, failure) for the answer to carry. A
    source that cannot be bound becomes a ``failed`` standing; the repository's docs stand."""

    def __init__(
        self,
        resolve: Callable[[_Docs, str], tuple[Any, str] | None],
        scope: Callable[[str], str] = lambda _node_id: "",
    ) -> None:
        self._resolve_with = resolve
        self._scope = scope
        self._indexes: dict[int, tuple[dict[str, list[str]], dict[str, list[str]]]] = {}
        self._bindings: dict[int, Any] = {}
        self.error: str | None = None
        #: One standing per external doc source a linked repository declares (D17, D21).
        self.external: list[dict[str, Any]] = []

    def _resolve(self, node_id: str) -> tuple[Any, str] | None:
        return self._resolve_with(self, node_id)

    def _link(self, batch: Any, root: Any, key: str | None = None, sources: tuple[Any, ...] = ()) -> Any:
        """A doc-linked store over ``batch`` — plus ``key``'s external ``sources``, bound at read
        time — or ``None`` with ``error`` recorded."""
        from orchestrator.pkg import FactStore
        from orchestrator.pkg.doc_link import link_docs

        try:
            if not sources or key is None:
                return FactStore(link_docs(batch, root))
            from orchestrator.pkg.doc_source import read_doc_pages

            pages = read_doc_pages(root)
            link_docs(batch, root, pages=pages)
            binding, standings = _bind_external(batch, root, key, sources, pages)
            store = FactStore(binding.apply(batch) if binding is not None else batch)
            if binding is not None:
                self._bindings[id(store)] = binding
            self.external.extend(standings)
            return store
        except Exception as exc:  # noqa: BLE001 — docs are extra evidence; the code answer must survive
            self.error = f"{type(exc).__name__}: {exc}"
            return None

    @classmethod
    def single(cls, batch: Any, repo: Any, keep: list[Any] | None = None) -> _Docs:
        """One repository's docs. ``keep`` is the graph memo's slot for this tree's doc-linked store
        (B110): filled by the first call that links, reused by the next — only for the repository's
        own docs, which are part of the tree the memo is keyed on; external sources bind live."""
        linked: list[Any] = []

        def resolve(docs: _Docs, node_id: str) -> tuple[Any, str] | None:
            if not linked:
                key, external = _local_doc_sources(repo)
                own_docs_only = not external or key is None  # the rule `_link` applies
                if keep and own_docs_only:
                    linked.append(keep[0])
                else:
                    store = docs._link(batch, repo, key, external)
                    if keep is not None and own_docs_only and store is not None and docs.error is None:
                        keep[:] = [store]
                    linked.append(store)
            return (linked[0], node_id) if linked[0] is not None else None

        return cls(resolve)

    @classmethod
    def per_repo(cls, repo_set: Any, repo_batches: Mapping[str, Any]) -> _Docs:
        from orchestrator.pkg import load_or_extract
        from orchestrator.pkg.scoping import unscope_id

        linked: dict[str, Any] = {}

        def resolve(docs: _Docs, node_id: str) -> tuple[Any, str] | None:
            repo, unscoped = unscope_id(node_id)
            if not repo or repo not in repo_set.keys:
                return None
            if repo not in linked:
                root = repo_set.path(repo)
                batch = repo_batches.get(repo)
                linked[repo] = docs._link(
                    batch if batch is not None else load_or_extract(root),
                    root,
                    repo,
                    repo_set.doc_sources(repo),
                )
            return (linked[repo], unscoped) if linked[repo] is not None else None

        return cls(resolve, scope=lambda node_id: unscope_id(node_id)[0])

    def _index(self, store: FactStore) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        """``(symbol id → the doc ids naming it, child → every parent)`` for one linked store, built once."""
        from orchestrator.pkg.facts import EdgeKind

        key = id(store)
        if key not in self._indexes:
            named: dict[str, list[str]] = {}
            for e in store.edges_of_kind(EdgeKind.MENTIONS):
                named.setdefault(e.dst, []).append(e.src)
            self._indexes[key] = (named, store.all_parents_index())
        return self._indexes[key]

    def refs(self, node_id: str, neighbours: list[str]) -> dict[str, Any]:
        """``docs`` naming the symbol or its owning class/module (D3), and a count of the other
        docs naming its callers or the code it touches — counted, not listed: a caller's docs
        describe the caller."""
        from orchestrator.pkg.facts import NodeKind

        empty: dict[str, Any] = {"doc_count": 0, "docs": [], "related_doc_count": 0}
        found = self._resolve(node_id)
        if found is None:
            return empty
        store, own = found
        named, parent_of = self._index(store)
        binding = self._bindings.get(id(store))
        chain: list[tuple[str, str]] = [(own, "symbol")]
        # Every owner, nearest first: a symbol can sit under several (a C function declared in a
        # header and defined in a source file), and an ORM entity owns its columns as a class does.
        seen_up = {own}
        frontier = [own]
        while frontier:
            nxt: list[str] = []
            for child in frontier:
                for up in parent_of.get(child, ()):
                    if up in seen_up:
                        continue
                    seen_up.add(up)
                    nxt.append(up)
                    owner = store.node(up)
                    if owner is not None and owner.kind in (NodeKind.TYPE, NodeKind.ENTITY):
                        chain.append((up, "class"))
                    elif owner is not None and owner.kind is NodeKind.MODULE:
                        chain.append((up, "module"))
            frontier = nxt
        refs: dict[str, dict[str, Any]] = {}
        for sym, via in chain:
            for doc_id in named.get(sym, ()):
                doc = store.node(doc_id)
                if doc is None or doc_id in refs:
                    continue
                ref: dict[str, Any] = {
                    "doc": doc.name,
                    "via": via,
                    "origin": "repo",
                    "where": str(doc.provenance) if doc.provenance else None,
                }
                if binding is not None:
                    ref.update(_external_ref_fields(binding, doc_id))
                refs[doc_id] = ref
        related: set[str] = set()
        home = self._scope(node_id)
        for other in neighbours:
            if self._scope(other) != home:
                continue
            local = self._resolve(other)
            if local is not None and local[0] is store:
                related.update(d for d in named.get(local[1], ()) if d not in refs)
        # the repository's own docs first at each distance: they are reviewed with the code
        listed = sorted(refs.values(), key=lambda r: (_VIA_RANK[r["via"]], r["origin"] != "repo", r["doc"]))
        out: dict[str, Any] = {
            "doc_count": len(listed),
            "docs": listed[:25],
            "related_doc_count": len(related),
        }
        if binding is not None:
            out.update(_retrieval_fields(binding, store.node(own), own))
        return out


def _local_doc_sources(repo: Any) -> tuple[str | None, tuple[Any, ...]]:
    """``(repo key, docs: sources)`` for a single repository — from its own
    ``.spine/repos.yaml``, the entry whose path is this checkout. ``(None, ())`` without one; a
    config too broken to read is reported by ``multi_repo_available`` and contributes nothing."""
    from orchestrator.pkg.repos import RepoConfigError, find_repo_config, load_repo_config

    config = find_repo_config(repo)
    if config is None:
        return None, ()
    try:
        repo_set = load_repo_config(config)
    except RepoConfigError:
        return None, ()
    key = repo_set.key_for(repo)
    return (key, repo_set.doc_sources(key)) if key is not None else (None, ())


def _bind_external(
    batch: Any, root: Any, key: str, sources: tuple[Any, ...], pages: Any = None
) -> tuple[Any, list[dict[str, Any]]]:
    """``(ExternalBinding | None, standings)`` for ``key``'s cached external docs. A binding that
    raises becomes a ``failed`` standing per source — external docs are extra evidence too."""
    from orchestrator.pkg.external_docs import bind_external

    try:
        binding = bind_external(batch, root, key, sources, repo_pages=pages)
    except Exception as exc:  # noqa: BLE001 — the repository's own docs must survive a bad cache
        reason = f"external docs could not be bound: {type(exc).__name__}: {exc}"
        failed = {"status": "failed", "pulled_at": None, "age_days": None, "stale": False, "error": reason}
        return None, [{"repo": key, "source": s.name, "server": s.server, **failed} for s in sources]
    return binding, [{"repo": key, **row} for row in binding.standings]


def _external_ref_fields(binding: Any, doc_id: str) -> dict[str, Any]:
    """What a ``DocRef`` adds for an external doc (``origin``, ``source``, ``title``, ``url``) or
    for a repository doc an external source holds an identical copy of (``also_in``)."""
    out: dict[str, Any] = {}
    meta = binding.meta.get(doc_id)
    if meta is not None:
        out.update({"origin": meta["origin"], "source": meta["source"], "title": meta["title"]})
        if meta["url"]:
            out["url"] = meta["url"]
        if meta.get("source_path"):
            out["source_path"] = meta["source_path"]
    also = binding.also_in.get(doc_id)
    if also:
        out["also_in"] = list(also)
    return out


def _retrieval_fields(binding: Any, node: Any, node_id: str) -> dict[str, int]:
    """``external_retrieved_count`` / ``external_unverified_count`` for a symbol a query-driven
    ``rag`` pull asked about (SSPN-82, D9): what the servers returned for its query, and how many
    of those the binder could not tie to it — counted, never listed, because a retrieved chunk
    is not a mention. Empty when no pull asked about this symbol."""
    counted = binding.retrieval(node, node_id) if node is not None else None
    if counted is None:
        return {}
    retrieved, naming = counted
    return {"external_retrieved_count": retrieved, "external_unverified_count": retrieved - naming}


def _retrieval_line(match: dict[str, Any]) -> str | None:
    """ "N retrieved, K name the symbol" — the markdown for :func:`_retrieval_fields`."""
    if "external_retrieved_count" not in match:
        return None
    retrieved = match["external_retrieved_count"]
    naming = retrieved - match["external_unverified_count"]
    return (
        f"- **RAG retrieval:** {retrieved} retrieved, {naming} name the symbol"
        + (" (listed above)" if naming else "")
        + (f"; {retrieved - naming} counted, not listed — no unique anchor" if retrieved - naming else "")
    )


def _external_markdown(standings: list[dict[str, Any]]) -> list[str]:
    """One line per external doc source: where its pages came from and how far to trust them."""
    lines: list[str] = []
    for row in standings:
        label = f"`{row['source']}` (mcp:{row['server']})"
        if row["status"] == "never_pulled":
            state = "never pulled — run `orchestrator mcp ingest-docs`"
        elif row["status"] == "failed":
            state = str(row.get("error") or "last pull failed")
        else:
            state = f"pulled {row['pulled_at']} ({row['age_days']} d ago)"
        if row.get("pull_bound"):
            how = f"{row['strategy']}: " if row.get("strategy") else ""
            state += f"; {how}{row['pull_bound']}"
        if row.get("stale"):
            state += " — **stale** (over 7 days)"
        lines.append(f"- **External docs** {label}: {state}")
    return lines


def _doc_neighbours(callers: list[Any], through: list[Any], touched: list[Any]) -> list[str]:
    """What a symbol's ``related_doc_count`` looks at — one definition for both tools that report it."""
    return [cs.caller.id for cs in callers] + [c.caller.id for c in through] + [t.id for t in touched]


def _repos_note(repo: Any) -> dict[str, Any] | None:
    """A ``.spine/repos.yaml`` sitting in the repo we were pointed at — which this answer ignored.

    The single-repo path has no way to fail loudly here. Point a tool at a directory and it
    extracts that directory; there is no error to raise, and the result looks like every other
    answer. But if the project declares siblings, the honest reading of ``0 caller(s)`` is
    "none *in this repository*", and nothing in the payload would have said so.

    A note, not a behaviour change: it never switches the caller to the merged graph on their
    behalf, because which repositories an answer covers is the caller's decision to make.
    """
    from orchestrator.pkg.repos import RepoConfigError, find_repo_config, load_repo_config

    config = find_repo_config(repo)
    if config is None:
        return None
    try:
        declared = [key for key, _root in load_repo_config(config)]
    except RepoConfigError:
        # A config too broken to read is still evidence that this is a multi-repo project, and
        # staying quiet about it would be the exact silence this note exists to break.
        return {
            "config": str(config),
            "note": (
                f"{config} exists but could not be read. This answer covers one repository; "
                "fix the config and pass repos= to include the others."
            ),
        }
    return {
        "config": str(config),
        "declares": declared,
        "note": (
            f"This answer covers one repository. {config} declares {len(declared)} "
            f"({', '.join(declared)}) — pass repos='{config}' to include dependents in the others."
        ),
    }


def _with_repos_note(out: dict[str, Any], repo: Any, *, hint: bool) -> dict[str, Any]:
    """Attach the multi-repo note, unless the tool opted out or already said something."""
    if not hint or "error" in out:
        return out
    note = _repos_note(repo)
    if note is not None:
        out.setdefault("multi_repo_available", note)
    return out


def _in_repo(repo_path: str, fn: Callable[[Any], dict[str, Any]], *, hint: bool = True) -> dict[str, Any]:
    """Run ``fn(repo)`` inside a resolved repo; a bad path / URL returns ``{"error": …}``."""
    from orchestrator.registry.api.workspace import RepoPathError, RepoSourceError

    try:
        with _open_repo(repo_path) as repo:
            return _with_repos_note(fn(repo), repo, hint=hint)
    except (RepoSourceError, RepoPathError) as exc:
        return {"error": str(exc)}


@overload
def _in_repo_store(
    repo_path: str,
    fn: Callable[[FactStore, Any], dict[str, Any]],
    *,
    hint: bool = ...,
    docs: Literal[False] = ...,
    unbound: Literal[False] = ...,
) -> dict[str, Any]: ...


@overload
def _in_repo_store(
    repo_path: str,
    fn: Callable[[FactStore, Any, _Docs], dict[str, Any]],
    *,
    hint: bool = ...,
    docs: Literal[True],
    unbound: Literal[False] = ...,
) -> dict[str, Any]: ...


@overload
def _in_repo_store(
    repo_path: str,
    fn: Callable[[FactStore, Any, _Docs, _Untraced], dict[str, Any]],
    *,
    hint: bool = ...,
    docs: bool = ...,
    unbound: Literal[True],
) -> dict[str, Any]: ...


def _in_repo_store(
    repo_path: str,
    fn: Callable[..., dict[str, Any]],
    *,
    hint: bool = True,
    docs: bool = False,
    unbound: bool = False,
) -> dict[str, Any]:
    """Run ``fn(store, repo)`` inside a resolved repo — ``fn(store, repo, docs)`` with
    ``docs=True``, and ``fn(store, repo, docs, untraced)`` with ``unbound=True`` — and a bad path /
    URL returns ``{"error": …}``."""
    from orchestrator.registry.api.workspace import RepoPathError, RepoSourceError

    try:
        with _repo_store(repo_path, with_docs=docs or unbound, with_unbound=unbound) as (
            store,
            repo,
            lookup,
            untraced,
        ):
            if unbound:
                out = fn(store, repo, lookup, untraced)
            else:
                out = fn(store, repo, lookup) if docs else fn(store, repo)
            return _with_repos_note(out, repo, hint=hint)
    except (RepoSourceError, RepoPathError) as exc:
        return {"error": str(exc)}


def _merged_store(repos: str) -> tuple[Any, Any, Any]:
    """``(FactStore, MergedFacts, RepoSet)`` for a ``.spine/repos.yaml`` — every declared
    repository extracted, scoped and merged into one graph with its declared joins applied."""
    from orchestrator.pkg import FactStore
    from orchestrator.pkg.persistence import load_or_extract_repos
    from orchestrator.pkg.repos import load_repo_config

    repo_set = load_repo_config(repos)
    merged = load_or_extract_repos(repo_set)
    for key, repo_batch in sorted(merged.repo_batches.items()):
        _note_walk_health(repo_batch, repo=key)
    return FactStore(merged.batch), merged, repo_set


def _standing(merged: Any) -> dict[str, Any]:
    """The merged graph's standing, attached to every multi-repo answer.

    A merged graph assembled from a repository with uncommitted work cannot be reproduced at a
    commit, and looks identical to a clean one. The CLI prints that on stderr; a tool has to
    return it, or the caller quotes a number that nothing can reproduce.
    """
    return {
        "repos": [r.key for r in merged.repos],
        "reproducible": merged.trusted,
        "untrusted": list(merged.untrusted_keys),
    }


@overload
def _in_repos_store(
    repos: str,
    fn: Callable[[FactStore, Any], dict[str, Any]],
    *,
    docs: Literal[False] = ...,
    unbound: Literal[False] = ...,
) -> dict[str, Any]: ...


@overload
def _in_repos_store(
    repos: str,
    fn: Callable[[FactStore, Any, _Docs], dict[str, Any]],
    *,
    docs: Literal[True],
    unbound: Literal[False] = ...,
) -> dict[str, Any]: ...


@overload
def _in_repos_store(
    repos: str,
    fn: Callable[[FactStore, Any, _Docs, _Untraced], dict[str, Any]],
    *,
    docs: bool = ...,
    unbound: Literal[True],
) -> dict[str, Any]: ...


def _in_repos_store(
    repos: str, fn: Callable[..., dict[str, Any]], *, docs: bool = False, unbound: bool = False
) -> dict[str, Any]:
    """Run ``fn(store, merged)`` over a merged multi-repo graph — ``fn(store, merged, docs)``
    with ``docs=True``, and ``fn(store, merged, docs, untraced)`` with ``unbound=True`` — and a bad
    config returns ``{"error": …}``."""
    from orchestrator.pkg.repos import RepoConfigError

    indexes, why = None, None
    try:
        if unbound:
            # Before the merge: a cold call extracts each repository once and fills the graph
            # caches the merge then reads warm, instead of extracting everything twice.
            from orchestrator.pkg.persistence import load_unbound_repos
            from orchestrator.pkg.repos import load_repo_config

            try:
                indexes = load_unbound_repos(load_repo_config(repos))
            except RepoConfigError:
                raise
            except Exception as exc:  # noqa: BLE001 — extra evidence; the code answer must survive
                why = type(exc).__name__
        store, merged, repo_set = _merged_store(repos)
    except RepoConfigError as exc:
        return {"error": str(exc)}
    lookup = _Docs.per_repo(repo_set, merged.repo_batches) if (docs or unbound) else None
    if unbound:
        from orchestrator.pkg.untraced import UntracedLookup

        out = fn(store, merged, lookup, UntracedLookup(store, indexes, why))
    else:
        out = fn(store, merged, lookup) if docs else fn(store, merged)
    out.setdefault("standing", _standing(merged))
    return out


def _cross_repo_reach(store: FactStore, node_id: str) -> list[dict[str, Any]]:
    """The symbols in *other* repositories that a change to this one reaches.

    This is the whole point of a merged graph. An HTTP handler with ``0 caller(s)`` is telling
    the truth — nothing in its own source calls it — and on its own that is the most dangerous
    answer the graph can give.
    """
    from orchestrator.pkg.scoping import unscope_id

    owner, _ = unscope_id(node_id)
    if not owner:
        return []
    out: list[dict[str, Any]] = []
    for node, hops in store.impact_of(node_id):
        repo, _unscoped = unscope_id(node.id)
        if repo and repo != owner:
            out.append(
                {
                    "id": node.id,
                    "repo": repo,
                    "hops": hops,
                    "where": str(node.provenance) if node.provenance else None,
                }
            )
    return out


def map_repo(repo_path: str, lens: str = "developer") -> dict[str, Any]:
    """A skim-first map of a repo: languages, components, **call-hotspots**, **test-coverage
    gaps**, and prioritized **recommendations**. Deterministic (no LLM). ``lens`` is
    ``developer`` (technical) or ``stakeholder`` (plain language). ``repo_path`` is a local path
    or a git URL."""
    if lens not in ("developer", "stakeholder"):
        return {"error": "lens must be 'developer' or 'stakeholder'"}

    def run(repo: Any) -> dict[str, Any]:
        from orchestrator.knowledge.current_state import load_current_state, render_current_state

        state, _batch = load_current_state(repo)
        return {
            "languages": state.languages,
            "counts": state.counts,
            "areas": state.areas,
            "files": state.modules,
            "has_call_graph": state.has_calls,
            "call_hotspots": [{"function": n, "call_sites": c} for n, c in state.call_hotspots],
            "coverage": {
                "tested_areas": state.tested_areas,
                "total_areas": state.areas,
                "largest_untested": [{"area": a, "types": c} for a, c in state.untested_top],
            },
            "recommendations": [{"priority": p, "action": t} for p, t in state.recommendations],
            "markdown": render_current_state(state, lens=lens),
        }

    return _in_repo(repo_path, run)


# How many same-named symbols a comprehension tool details. The rest are *counted*, never dropped
# silently (B52, CLAUDE.md invariant 7): every answer carries `match_count` and `truncated`.
_MAX_MATCHES = 7


def _pick_matches(store: FactStore, symbol: str) -> tuple[list[Any], int]:
    """The matches to detail for ``symbol``, and how many there were in all.

    ``resolve`` rather than ``find``, so a qualified name (``Store.summary``) or a full node id picks
    one symbol out of many; the order is deterministic, so the same graph clips the same way."""
    found = store.resolve(symbol)
    return found[:_MAX_MATCHES], len(found)


def _match_report(shown: int, total: int) -> dict[str, Any]:
    return {"match_count": total, "truncated": total > shown}


def _truncation_note(shown: int, total: int) -> str | None:
    if total <= shown:
        return None
    return (
        f"_Showing {shown} of {total} matches — pass a qualified name (`Class.name`) "
        "or a full node id to select one._"
    )


# Sites printed in the markdown; `pkg.untraced.MAX_UNTRACED_SITES` are returned in the JSON.
_MAX_UNTRACED_SHOWN = 10


def _untraced_lines(m: dict[str, Any]) -> list[str]:
    """The markdown for ``m["unresolved_calls"]``: what was not traced, how sure that is, and the
    receivers, so a reader can tell ``store.find`` from ``stmt.find`` without opening a file."""
    u = m["unresolved_calls"]
    if u is None:
        return [f"- **Untraced calls:** {m['unresolved_calls_note']}."]
    name = m["id"].rpartition(".")[2]
    if not u["count"]:
        return [f"- No untraced calls named `{name}` were recorded in function bodies."]
    shown = u["sites"][:_MAX_UNTRACED_SHOWN]
    listed = ", ".join(f"`{s['receiver']}.{name}` @ {s['at']}" for s in shown)
    clip = f" — {len(shown)} of {u['count']} shown" if u["count"] > len(shown) else ""
    return [
        f"- **Possible untraced callers ({u['count']} sites; unverified — same name, receiver type unknown; "
        f"`{name}` is declared {u['declared']}×):** {listed}{clip}"
    ]


def blast_radius(repo_path: str = "", symbol: str = "", repos: str | None = None) -> dict[str, Any]:
    """ "What breaks if I change X" — a symbol's direct callers, the callers that reach it
    through an interface member it implements (``interface_callers``, each with its ``via``
    member — they may reach it, not must), plus ``touches``: every node one edge away, in either
    direction and of any kind (calls, containment, imports, references), each with ``file:line``.
    ``touches`` is a one-hop neighbourhood, not a transitive ripple set. A type's callers are the
    code that creates it; a Java/C# constructor reports those creators as ``instantiated_via_type``.
    Also the repository's docs that describe it (``docs``, each with ``via``). Deterministic.
    Callers are the calls the graph can bind to a receiver's declared type: a call whose receiver's
    type the source does not declare is not listed, so ``caller_count`` is a floor, not a total (in
    Python, e.g. an ``Any`` or unannotated parameter, a name bound twice, a local assigned from a
    call's result, a closure over an enclosing local, a chain such as ``a.b.m()``). Python calls it
    could not trace to a same-named function are reported apart as ``unresolved_calls`` — a hint,
    never part of ``caller_count``: the number of call sites in function bodies of the symbol's own
    repository, a bounded list with each receiver's text, and how many functions in that repository
    share the name (``null`` and a note for a language that does not record them).
    A name shared by many symbols details the first 7 and reports ``match_count`` and
    ``truncated``; pass a qualified name (``Class.name``) or a full node id to select one.

    Pass ``repos`` (a ``.spine/repos.yaml``) instead of ``repo_path`` to answer across every
    declared repository: each match then also reports the dependents a change reaches **in
    other repositories** — a transitive walk, up to 4 hops — which is what a single-repo graph
    cannot see. An HTTP handler with zero callers in its own source is the case this exists for.
    In that merged graph ids carry their repository (``java:lib@shared.Money``): select by short
    name, ``Class.name``, or that scoped id.

    Each match also lists the repository's own **docs** that describe it — pages naming the
    symbol, its class or its module (``via``) — with ``doc_count``, and counts
    (``related_doc_count``) the other pages naming its callers or the code it touches. A public
    class nothing in the repo calls can still be what twenty pages of docs tell users to use."""
    if not symbol:
        return {"error": "provide a symbol"}
    if bool(repo_path) == bool(repos):
        return {"error": "provide exactly one of repo_path or repos"}

    def run(store: FactStore, _ctx: Any, docs: _Docs, untraced: _Untraced) -> dict[str, Any]:
        matches, total = _pick_matches(store, symbol)
        if not matches:
            return {"symbol": symbol, "found": False, "matches": [], **_match_report(0, 0)}
        out: list[dict[str, Any]] = []
        for node in matches:
            callers = store.callers_of(node.id)
            through = store.interface_callers_of(node.id)
            touched = store.touches(node.id)
            entry: dict[str, Any] = {
                "id": node.id,
                "kind": node.kind.value,
                "where": str(node.provenance) if node.provenance else None,
                "caller_count": len(callers),
                "callers": [{"id": cs.caller.id, "at": cs.at} for cs in callers[:25]],
                # Callers of a member this one implements (D14): they *may* reach it, so they
                # are counted apart from direct callers, each with the member they went through.
                "interface_caller_count": len(through),
                "interface_callers": [{"id": c.caller.id, "at": c.at, "via": c.via} for c in through[:25]],
                "touch_count": len(touched),
                "touches": [
                    {"id": t.id, "where": str(t.provenance) if t.provenance else None} for t in touched[:25]
                ],
            }
            entry.update(docs.refs(node.id, _doc_neighbours(callers, through, touched)))
            entry.update(untraced.for_node(node))
            owner = _constructed_type(store, node)
            if owner is not None:
                # A Java/C# `new Foo(…)` lands on the Type (B22, D1), so its constructor node has no
                # callers of its own; every creation runs one of the overloads this node stands for.
                made = store.callers_of(owner)
                entry["instantiated_via_type_count"] = len(made)
                entry["instantiated_via_type"] = [{"id": cs.caller.id, "at": cs.at} for cs in made[:25]]
            if repos:
                # a constructor's reach is its type's: no edge targets the constructor itself (B22)
                reach = _cross_repo_reach(store, owner or node.id)
                entry["cross_repo_count"] = len(reach)
                entry["cross_repo"] = reach[:25]
            out.append(entry)
        markdown = _blast_markdown(out, total)
        if docs.external:
            markdown = "\n".join([markdown, *_external_markdown(docs.external)])
        result: dict[str, Any] = {
            "symbol": symbol,
            "found": True,
            "matches": out,
            **_match_report(len(out), total),
            "markdown": markdown,
        }
        if docs.error:
            result["docs_unavailable"] = docs.error
        if docs.external:
            result["external_docs"] = docs.external
        return result

    if repos:
        return _in_repos_store(repos, run, unbound=True)
    return _in_repo_store(repo_path, run, unbound=True)


def explain_symbol(repo_path: str = "", symbol: str = "", repos: str | None = None) -> dict[str, Any]:
    """What a symbol is and how it connects: kind, location, who calls it (and who calls it
    through an interface member it implements, with the ``via`` member; for a Java/C#
    constructor, who creates its type), what it calls, what it contains, and the docs that
    describe it. Deterministic (no LLM). Callers are those the graph can type, as for
    ``blast_radius``: a call whose receiver's type the source does not declare is not listed, and
    the untraced Python calls to a same-named function are reported apart as ``unresolved_calls``.

    Pass ``repos`` (a ``.spine/repos.yaml``) instead of ``repo_path`` to explain it across every
    declared repository: each match then says which repository it lives in and lists the
    symbols in *other* repositories a change to it reaches — the callers a single-repo graph
    cannot see.

    Each match also lists the docs that describe it (``docs``, ``doc_count``,
    ``related_doc_count``) — the same doc radius ``blast_radius`` reports. Every list is clipped
    (15 entries, ``contains`` 25) and carries its total beside it (``called_by_count``,
    ``called_through_interface_count``, ``calls_count``, ``contains_count``, and
    ``instantiated_via_type_count`` for a constructor), so a symbol with 40 callers does not read
    as having 15. A name shared by many symbols details the first 7 and reports ``match_count`` and
    ``truncated``; pass a qualified name (``Class.name``) or a full node id to select one."""
    if not symbol:
        return {"error": "provide a symbol"}
    if bool(repo_path) == bool(repos):
        return {"error": "provide exactly one of repo_path or repos"}

    def run(store: FactStore, _repo: Any, docs: _Docs, untraced: _Untraced) -> dict[str, Any]:
        matches, total = _pick_matches(store, symbol)
        if not matches:
            return {"symbol": symbol, "found": False, "matches": [], **_match_report(0, 0)}
        out: list[dict[str, Any]] = []
        for node in matches:
            callers = store.callers_of(node.id)
            through = store.interface_callers_of(node.id)
            callees = store.callees_of(node.id)
            children = store.children_of(node.id)
            entry: dict[str, Any] = {
                "id": node.id,
                "kind": node.kind.value,
                "name": node.name,
                "language": node.language,
                "where": str(node.provenance) if node.provenance else None,
                # Each list is clipped, so each carries the total beside it (B59): a symbol with 40
                # callers must not read as having 15. `blast_radius` does the same with `caller_count`.
                "called_by_count": len(callers),
                "called_by": [cs.caller.id for cs in callers[:15]],
                "called_through_interface_count": len(through),
                "called_through_interface": [{"id": c.caller.id, "via": c.via} for c in through[:15]],
                "calls_count": len(callees),
                "calls": [n.id for n in callees[:15]],
                "contains_count": len(children),
                "contains": [n.id for n in children[:25]],
            }
            entry.update(docs.refs(node.id, _doc_neighbours(callers, through, store.touches(node.id))))
            entry.update(untraced.for_node(node))
            owner = _constructed_type(store, node)
            if owner is not None:  # a constructor: who creates its type (B22, D8)
                made = store.callers_of(owner)
                entry["instantiated_via_type_count"] = len(made)
                entry["instantiated_via_type"] = [cs.caller.id for cs in made[:15]]
            if repos:
                entry["repo"] = _repo_of_node(node)
                # a constructor's reach is its type's: no edge targets the constructor itself (B22)
                reach = _cross_repo_reach(store, owner or node.id)
                entry["cross_repo_count"] = len(reach)
                entry["cross_repo"] = reach[:25]
            out.append(entry)
        result: dict[str, Any] = {
            "symbol": symbol,
            "found": True,
            "matches": out,
            **_match_report(len(out), total),
        }
        if docs.error:
            result["docs_unavailable"] = docs.error
        if docs.external:
            result["external_docs"] = docs.external
        return result

    if repos:
        return _in_repos_store(repos, run, unbound=True)
    return _in_repo_store(repo_path, run, unbound=True)


def _repo_of_node(node: Any) -> str:
    """Which repository a merged-graph node belongs to: its provenance, else its scoped id."""
    from orchestrator.pkg.scoping import unscope_id

    return (node.provenance.repo if node.provenance else "") or unscope_id(node.id)[0]


def investigate(
    repo_path: str = "", title: str = "", problem: str = "", repos: str | None = None
) -> dict[str, Any]:
    """Where a ticket lands in the code: the real symbols to start from (``file:line`` + caller
    counts), the owning areas, and any committed ``episteme/`` knowledge. Deterministic (no LLM). With
    hybrid search on and the semantic extra, ranks depend on the pinned embedding model, which the brief
    names.

    Pass ``repos`` (a ``.spine/repos.yaml``) instead of ``repo_path`` to research across every
    declared repository: a landing site then carries its repository and reports the dependents
    it has in others, so a ticket landing in two services says so. The ``episteme/`` section is
    omitted on a merged graph — a knowledge base belongs to one repository, and filling it from
    an arbitrary one would be the brief inventing an owner."""
    if not title and not problem:
        return {"error": "provide a ticket title (and optionally a problem description)"}
    if bool(repo_path) == bool(repos):
        return {"error": "provide exactly one of repo_path or repos"}

    def build(store: FactStore, root: Any) -> dict[str, Any]:
        from orchestrator.sdlc.investigate import build_investigation, render_investigation_md

        inv = build_investigation(
            title, problem, store=store, root=root, rank_on_title=True, stage="investigate"
        )
        return {
            "title": inv.title,
            "landing": [
                {
                    "name": h.name,
                    "kind": h.kind,
                    "where": h.where,
                    "callers": h.callers,
                    "cross_repo": h.cross_repo,
                    "module": h.module,
                    "score": h.score,
                    "matched": list(h.matched),
                    "weak": h.weak,
                }
                for h in inv.landing
            ],
            "areas": inv.areas,
            "has_knowledge": bool(inv.knowledge),
            "markdown": render_investigation_md(inv),
        }

    if repos:
        # `root=None`: see the docstring — a merged brief has no single owner for `episteme/`.
        return _in_repos_store(repos, lambda store, _merged: build(store, None))
    return _in_repo_store(repo_path, build)


#: The most symbols ``search_graph`` returns; the docs list is capped the same way and says its total.
_SEARCH_MAX = 50


def search_graph(repo_path: str = "", query: str = "", limit: int = 20) -> dict[str, Any]:
    """Free-text search over the knowledge graph: the symbols a description matches, ranked by **hybrid
    search**
    — symbol names, each symbol's own source text (BM25), meaning (only with the ``semantic`` extra) and graph
    links (personalized PageRank from the best matches), fused by reciprocal rank. Each symbol says which of
    those found it (``found_by``); also the files they sit in and the docs that describe them. Code only: a
    doc section is never returned as a symbol, test code never as a match. Deterministic (no LLM). With
    the semantic extra, ranks depend on the pinned embedding model, which ``model`` names (``null`` when
    the meaning leg did not run). Read-only."""
    if not query.strip():
        return {"error": "provide a query"}
    if not repo_path:
        return {"error": "provide repo_path"}
    limit = max(1, min(int(limit), _SEARCH_MAX))

    def build(store: FactStore, root: Any, docs: _Docs) -> dict[str, Any]:
        from orchestrator.pkg.embed import default_embedder
        from orchestrator.pkg.hybrid import HybridRetriever

        retriever = HybridRetriever(store, root, embedder=default_embedder())
        hits = retriever.search(query, limit=limit)
        symbols = [
            {
                "id": h.node.id,
                "name": h.node.name,
                "kind": h.node.kind.value,
                "where": str(h.node.provenance) if h.node.provenance else "",
                "legs": dict(h.legs),
                "found_by": h.found_by,
                "weak": h.weak,
            }
            for h in hits
        ]
        files: list[str] = []
        for h in hits:
            file = h.node.provenance.file if h.node.provenance else ""
            if file and file not in files:
                files.append(file)
        seen: dict[str, dict[str, Any]] = {}
        for h in hits[:10]:
            for ref in docs.refs(h.node.id, []).get("docs", []):
                seen.setdefault(str(ref.get("doc")), {**ref, "for": h.node.id})
        doc_list = [seen[k] for k in sorted(seen)]
        return {
            "query": query,
            "legs_used": list(retriever.legs_used),
            "model": retriever.model,
            "symbols": symbols,
            "files": files,
            "docs": doc_list[:_SEARCH_MAX],
            "doc_count": len(doc_list),
            "truncated": len(hits) >= limit,
        }

    return _in_repo_store(repo_path, build, docs=True)


def pkg_joins(config: str = ".spine/repos.yaml", mode: str = "check") -> dict[str, Any]:
    """Propose or check cross-repository joins. Read-only — it never writes a config.

    ``mode="propose"`` derives a ``joins:`` block from the evidence (calls a repo makes to paths
    it does not serve, matched against its neighbours' endpoints; shared tables; imports another
    repo defines), each candidate carrying the number of edges it would create — a join
    producing zero is noise.

    ``mode="check"`` reports what the declared joins could not place. This is the countermeasure
    for a quiet failure: a repository nobody listed is loud (no nodes, a visibly narrower
    graph), but a missing ``joins:`` entry looks exactly like two services that are not coupled,
    which reads as health."""
    if mode not in ("propose", "check"):
        return {"error": "mode must be 'propose' or 'check'"}
    from orchestrator.pkg.repos import RepoConfigError

    try:
        _store, merged, repo_set = _merged_store(config)
    except RepoConfigError as exc:
        return {"error": str(exc)}

    if mode == "propose":
        return {"mode": "propose", "standing": _standing(merged), **_joins_proposal(repo_set, merged)}
    return {"mode": "check", "standing": _standing(merged), **_joins_report(merged)}


def _joins_proposal(repo_set: Any, merged: Any) -> dict[str, Any]:
    from orchestrator.pkg.joins_propose import propose as propose_joins
    from orchestrator.pkg.joins_propose import unresolved_by_repo

    unresolved = unresolved_by_repo(repo_set)
    declared = {(j.kind, j.consumer, j.provider) for j in repo_set.joins}
    candidates = [
        {
            "kind": c.kind,
            "consumer": c.consumer,
            "provider": c.provider,
            "base": c.base,
            "edges": c.edges,
            "examples": list(c.examples),
            "already_declared": (c.kind, c.consumer, c.provider) in declared,
        }
        for c in propose_joins(merged.batch, unresolved)
    ]
    return {"candidates": candidates}


def _joins_report(merged: Any) -> dict[str, Any]:
    report = merged.joins
    if report is None:
        # Not the same as "everything joined". A config with no `joins:` block has nothing to
        # report against, and "0 unplaced" here would be the silence this tool exists to prevent.
        return {
            "declared": 0,
            "note": "no joins declared — run with mode='propose' to see what the evidence supports",
        }
    return {
        "declared": len(report.per_join),
        "joined": report.joined,
        "examined": report.examined,
        "recall": report.recall,
        "per_join": [{"join": k, "edges": v} for k, v in report.per_join],
        "unjoined": [
            {"repo": u.repo, "verb": u.verb, "path": u.path, "at": u.where, "reason": u.reason}
            for u in report.unjoined
        ],
    }


def localize(repo_path: str = "", trace: str = "", repos: str | None = None) -> dict[str, Any]:
    """Resolve a stack trace / traceback to the repo symbols it names, pointing at the likely
    fault site and its callers. Deterministic (no LLM).

    Pass ``repos`` (a ``.spine/repos.yaml``) instead of ``repo_path`` for a trace that crosses
    services: each resolved frame then says which repository it landed in, and a frame whose
    path exists in more than one repository is reported as **ambiguous** with the candidates —
    the first match does not win silently."""
    if not trace.strip():
        return {"error": "provide a stack trace / traceback text"}
    if bool(repo_path) == bool(repos):
        return {"error": "provide exactly one of repo_path or repos"}

    def run(store: FactStore, _repo: Any) -> dict[str, Any]:
        from orchestrator.sdlc.localize import localize_trace, render_localization_md

        loc = localize_trace(trace, store=store)
        return {
            "exception": loc.exception,
            "grounded": loc.grounded,
            "fault": (
                {"func": loc.fault.func, "where": loc.fault.where, "id": loc.fault.node_id}
                if loc.fault
                else None
            ),
            "frames": [
                {
                    "func": f.func,
                    "trace_at": f"{f.file}:{f.line}",
                    "resolved": f.resolved,
                    "id": f.node_id,
                    "where": f.where,
                    **({"repo": f.repo, "candidates": f.candidates} if repos else {}),
                }
                for f in loc.frames
            ],
            "callers": loc.callers,
            **(
                {
                    "ambiguous_frames": [
                        {"trace_at": f"{f.file}:{f.line}", "resolved": f.node_id, "also": f.candidates}
                        for f in loc.frames
                        if f.candidates
                    ]
                }
                if repos
                else {}
            ),
            "markdown": render_localization_md(loc),
        }

    if repos:
        return _in_repos_store(repos, run)
    return _in_repo_store(repo_path, run)


def regression_gaps(
    repo_path: str = "", symbol: str = "", trace: str = "", repos: str | None = None
) -> dict[str, Any]:
    """Blast-radius test-coverage gaps for a change: the production symbols a change to
    ``symbol`` (or the fault site in ``trace``) reaches that **no test covers**. Deterministic.

    Pass ``repos`` (a ``.spine/repos.yaml``) instead of ``repo_path`` to answer across every
    declared repository: each impacted symbol then names its repository, and ``uncovered_elsewhere``
    is the headline — a change reaching a *different* service that has no test for it.

    ``symbol`` takes a full node id, a qualified name (``Class.name``) or a bare name, as
    ``blast_radius`` does. A bare name several functions or types share is refused: the answer
    carries ``ambiguous``, ``match_count`` and up to 7 ``candidates`` instead of coverage numbers. A
    class and its own constructor, the one candidate in the letter case typed, or one product symbol
    beside same-named test doubles still answer."""
    if not symbol and not trace.strip():
        return {"error": "provide a symbol name or a stack trace"}
    if bool(repo_path) == bool(repos):
        return {"error": "provide exactly one of repo_path or repos"}

    def run(store: FactStore, _repo: Any) -> dict[str, Any]:
        from orchestrator.sdlc.coverage import (
            build_regression_plan,
            render_ambiguous_target_md,
            render_regression_plan_md,
            resolve_change_target,
        )

        if trace.strip():
            from orchestrator.sdlc.localize import localize_trace

            loc = localize_trace(trace, store=store)
            target_id = loc.fault.node_id if (loc.fault and loc.fault.node_id) else None
        else:
            # The rule `blast_radius` uses: a full id or `Class.name` picks one (B185); a bare name
            # shared by several symbols is refused with its candidates, never answered for one (B140).
            res = resolve_change_target(store, symbol)
            if res.ambiguous:
                return {
                    "target": symbol,
                    "found": True,
                    "ambiguous": True,
                    "match_count": res.match_count,
                    "candidates": [{"id": n.id, "where": str(n.provenance or "")} for n in res.candidates],
                    "truncated": res.truncated,
                    "markdown": render_ambiguous_target_md(symbol, res),
                }
            target_id = res.id
        if not target_id:
            return {"target": symbol or "(trace)", "found": False}
        plan = build_regression_plan(store, target_id)
        out: dict[str, Any] = {
            "target": plan.target,
            "found": True,
            "target_covered": plan.target_covered,
            "call_graph_available": plan.call_graph_available,
            "impacted_count": len(plan.impacted),
            "uncovered": [
                {"name": i.name, "where": i.where, **({"repo": i.repo} if repos else {})}
                for i in plan.impacted
                if i.gap
            ],
            "covering_tests": plan.covering_tests,
            # B130: run by a test through a CLI command — neither covered nor a gap (D22).
            "target_dispatch_reached": plan.target_dispatch_reached,
            "dispatch_tests": plan.dispatch_tests[:_MAX_DISPATCH_TESTS],
            "dispatch_tests_count": len(plan.dispatch_tests),
            "dispatch_reached": [
                {
                    "name": i.name,
                    "where": i.where,
                    "command": i.command,
                    **({"repo": i.repo} if repos else {}),
                }
                for i in plan.impacted
                if i.dispatch_reached
            ],
            "truncated": plan.truncated,
            "markdown": render_regression_plan_md(plan),
        }
        if repos:
            home = _repo_of_node(store.node(target_id)) if store.node(target_id) else ""
            out["target_repo"] = home
            out["uncovered_elsewhere"] = [
                {"name": i.name, "where": i.where, "repo": i.repo}
                for i in plan.impacted
                if i.gap and i.repo and i.repo != home
            ]
        return out

    if repos:
        return _in_repos_store(repos, run)
    return _in_repo_store(repo_path, run)


#: `regression_gaps` lists at most this many tests that reach the target only through a CLI
#: command; `dispatch_tests_count` says how many there were (bound honestly).
_MAX_DISPATCH_TESTS = 20


def _spend_fields(budget: Any) -> dict[str, Any]:
    """``spent_usd`` / ``spent_estimated`` for an answer that used the model, as `sdlc_plan` gives them;
    nothing for a deterministic one, which spent nothing and claims nothing (B169)."""
    if budget is None:
        return {}
    return {"spent_usd": round(budget.spent(), 6), "spent_estimated": budget.estimated() > 0}


async def root_cause(repo_path: str, bug: str, use_llm: bool = False) -> dict[str, Any]:
    """A grounded root-cause report for a bug (a stack trace, an error message, or a
    description): the fault site, ranked root-cause **hypotheses** with evidence, the regression
    surface a fix must cover, and a scoped fix approach. **Deterministic by default** (no LLM,
    no credentials); ``use_llm=true`` opts into LLM-enriched hypotheses (needs a model), and the
    answer then carries ``spent_usd`` and ``spent_estimated``. With hybrid search on and the
    semantic extra, ranks depend on the pinned embedding model, which the report names. Stops at
    analysis — it never changes code."""
    if not bug.strip():
        return {"error": "provide the bug: a stack trace, an error message, or a description"}
    from orchestrator.registry.api.workspace import RepoPathError, RepoSourceError
    from orchestrator.sdlc.rca import build_rca, render_rca_md

    client: Any = None
    budget: Any = None
    if use_llm:
        from orchestrator.core.env import load_local_env
        from orchestrator.core.llm import LiteLLMClient
        from orchestrator.sdlc.codegen import resolve_codegen_model

        load_local_env()
        if not resolve_codegen_model():
            return {
                "error": "use_llm=true needs a model — set ORCHESTRATOR_INTAKE_MODEL (or SDLC_CODEGEN_MODEL)."
            }
        # Metered, uncapped, as `sdlc_plan` meters intake (B169): the answer says what it spent.
        from orchestrator.core.llm import BudgetedLLMClient, RunBudget

        budget = RunBudget(max_cost_usd=0.0)
        try:
            client = BudgetedLLMClient(LiteLLMClient(), budget)
        except ValueError as exc:  # a malformed SDLC_UNPRICED_USD_PER_MTOK, read at construction
            return {"error": str(exc)}

    try:
        with _repo_store(repo_path) as (store, repo, _docs, _untraced):
            report = await build_rca(bug, store=store, root=repo, llm=client)
    except (RepoSourceError, RepoPathError) as exc:
        return {"error": str(exc)}
    out: dict[str, Any] = {
        "fault_site": report.fault_site,
        "used_llm": bool(client),
        "hypotheses": [{"claim": h.claim, "evidence": list(h.evidence)} for h in report.hypotheses],
        "regression_surface": report.regression_surface,
        "fix_approach": report.fix_approach,
        "markdown": render_rca_md(report),
    }
    return out | _spend_fields(budget)


async def sdlc_plan(
    repo_path: str,
    spec: dict[str, Any] | None = None,
    persist_plan: bool = True,
    source: str | None = None,
    intent_id: str | None = None,
    follow_links: bool = False,
    extract: bool = True,
) -> dict[str, Any]:
    """The twelve-section **build document** for one ticket: requirement, intent, root cause,
    what the graph knows, blast radius, design, files, acceptance criteria, the codegen prompt,
    cost and confidence. Every section says where it came from. Stops at the document — it never
    changes code. With hybrid search on and the semantic extra, ranks depend on the pinned
    embedding model, which is bge-small-en-v1.5 unless ``SPINE_EMBED_MODEL`` names another. Give
    exactly one of:

    - ``spec``: an object (title, summary, acceptance_criteria, and optionally met_criteria mapping
      a criterion already satisfied by existing code to the evidence). **Deterministic — no LLM, no
      credentials, nothing spent.**
    - ``source``: a requirement, ``file://…``, ``jira://…``, ``confluence://…`` or ``notion://…``,
      planned exactly as ``orchestrator sdlc plan --source`` plans it (same spec, same document,
      the ticket's text saved for §8). Its spec is derived by Spine's intake **model, on the key in
      the repository's ``.env``** — unless it was derived before and the source is unchanged, which
      spends nothing. ``extract=False`` only says whether it is cached (``cached``) and its intents,
      spending nothing and writing nothing; a source kind no extraction reads is refused there too,
      with the extraction's own words. A source holding several intents and no ``intent_id``
      returns them (``intents``) and plans nothing. Every answer has ``spent_usd``.

    ``follow_links=True`` also reads the Confluence pages a Jira ticket links to, into the spec and
    the ticket text §8 checks; any other source has no links to follow, and the document's Linked
    pages line says so."""
    from orchestrator.intake.specs import FeatureSpec
    from orchestrator.sdlc.spec_file import SpecFileError, validate_spec

    if (spec is None) == (source is None):
        return {
            "error": "give exactly one of spec (an object) or source (file://, jira://, confluence://, notion://)"
        }
    if source is not None:
        return await _plan_from_source(
            repo_path,
            source,
            intent_id=intent_id,
            follow_links=follow_links,
            extract=extract,
            persist_plan=persist_plan,
        )
    if not isinstance(spec, dict):
        return {"error": f"spec must be an object, got {type(spec).__name__}"}
    try:
        # The same validator the CLI uses. A host's model drafts this spec, and
        # ``FeatureSpec`` forbids extra keys — so an invented field is refused here, naming
        # the valid ones, rather than rendering a document from a spec that is wrong.
        resolved = validate_spec(spec, where="spec")
    except SpecFileError as exc:
        # Returned rather than raised: the caller is a model that can read this and fix the
        # spec, which a stack trace on the host's side does not let it do.
        return {"error": str(exc), "valid_fields": sorted(FeatureSpec.model_fields)}

    from orchestrator.sdlc.builddoc import (
        build_plan,
        load_approval,
        load_journey,
        load_source_text,
        persist,
        plan_file,
        planned_issue_type,
        planned_labels,
        save_spec,
    )

    intent = str(resolved.get("intent_id") or "spec")
    try:
        plan_file(intent, "build.md")  # the id names files; it must not choose their directory
    except ValueError as exc:
        return {"error": str(exc)}

    async def run(repo: Any) -> dict[str, Any]:
        approval = load_approval(intent, root=repo)
        # The type this intent was planned with: the approval's, else the saved plan's header. A
        # spec carries none, and re-planning a Story untyped wrote a different body — §3 runs for
        # an untyped ticket — so the editor showed the approval stale while the gate, re-deriving
        # with the approval's type, passed (B161 review).
        if approval is not None:
            issue_type, labels = approval.issue_type, approval.labels
        else:
            saved = plan_file(intent, "build.md", root=repo)
            saved_text = saved.read_text(encoding="utf-8") if saved.is_file() else ""
            issue_type, labels = planned_issue_type(saved_text), planned_labels(saved_text)
        document = await build_plan(
            resolved,
            root=repo,
            approval=approval,
            journey=load_journey(intent, root=repo),
            issue_type=issue_type,
            labels=labels,
            # Whatever ticket this intent was planned from, if anything. Section 8 checks each
            # filed criterion against it, and the approval gate re-derives the document with the
            # same file — so reading it is what keeps this tool's document and the gate in
            # agreement. Clearing it instead would agree just as well and cost a ticket nobody
            # here can fetch again: this tool is annotated non-destructive, and a host that
            # trusts that annotation would delete it without asking.
            source_text=load_source_text(intent, root=repo),
        )
        out: dict[str, Any] = {"intent_id": intent, "document": document}
        if persist_plan:
            written, superseded = persist(document, intent_id=intent, root=repo)
            # Beside the plan: a build started later (`sdlc_build`) hands this spec to the gate.
            save_spec(intent, resolved, root=repo)
            out["path"] = str(written)
            if superseded is not None:
                out["superseded"] = str(superseded)
        return out

    from orchestrator.registry.api.workspace import RepoPathError, RepoSourceError

    try:
        with _open_repo(repo_path) as repo:
            return await run(repo)
    except (RepoSourceError, RepoPathError) as exc:
        return {"error": str(exc)}


#: The setting that names the site each source kind is read from (SSPN-404).
_SOURCE_SITE_ENV = {"jira": "JIRA_BASE_URL", "confluence": "CONFLUENCE_BASE_URL"}


def _source_site(source: str) -> str:
    """The host a ``jira://`` or ``confluence://`` source is read from, from the settings now loaded; ``""``
    for any other kind or when none is set. The host only: never a path, a user or a secret.

    A malformed setting (``https://[bad``) is ``""`` too: ``urlsplit`` raises on it, and this runs before
    the plan's own error handling, so a broken ``JIRA_BASE_URL`` would crash ``sdlc_plan``."""
    from urllib.parse import urlsplit

    kind = source.split("://", 1)[0].lower() if "://" in source else ""
    setting = _SOURCE_SITE_ENV.get(kind)
    url = os.getenv(setting, "") if setting else ""
    try:
        return (urlsplit(url).hostname or "") if url else ""
    except ValueError:
        return ""


async def _plan_from_source(
    repo_path: str,
    source: str,
    *,
    intent_id: str | None,
    follow_links: bool,
    extract: bool,
    persist_plan: bool,
) -> dict[str, Any]:
    """``sdlc_plan`` with a ``source``: the CLI's own path (`sdlc/plan_source.py`, SSPN-279)."""
    from orchestrator.core.env import load_local_env
    from orchestrator.intake.factory import IntakeNotConfiguredError
    from orchestrator.intake.service import SourceUriError
    from orchestrator.registry.api.workspace import RepoPathError, RepoSourceError
    from orchestrator.sdlc.plan_source import PlanSourceError, derive, persist_rendered, render, source_state

    if not extract:
        try:
            return source_state(source, follow_links=follow_links)
        except (SourceUriError, IntakeNotConfiguredError) as exc:
            return {"error": str(exc)}

    async def run(repo: Any) -> dict[str, Any]:
        # The repository's own key, as `sdlc plan` run in it reads its `.env`; never overwrites one set.
        load_local_env(Path(repo) / ".env")
        # Which checkout and site this used, said even on a refusal: with several folders open, the wrong
        # checkout's `.env` was read and nothing said which (SSPN-404).
        where = {"checkout": str(Path(repo).resolve()), "source_site": _source_site(source)}
        try:
            derived = await derive(
                source, root=repo, intent=intent_id, follow_links=follow_links, choose_first=False
            )
        except PlanSourceError as exc:
            return {"error": str(exc), **where}
        out: dict[str, Any] = {
            **where,
            "source": source,
            "cached": not derived.extracted,
            "spent_usd": round(derived.spent_usd, 6),
            "spent_estimated": derived.spent_estimated,
            "warnings": list(derived.warnings),
        }
        if derived.spec is None:
            out["intents"] = [{"id": s.intent_id, "title": s.title} for s in derived.plan.specs]
            out["next"] = "several intents: plan one with intent_id"
            return out
        rendered = await render(
            derived.spec,
            root=repo,
            issue_type=derived.issue_type,
            documents=derived.documents,
            fetched=derived.fetched,
            extraction=derived.extraction,
            hand_written=False,
            source_given=True,
            spend=derived.spend(),
            follows_links=derived.follows_links,
            labels=derived.labels,
        )
        out.update(intent_id=rendered.intent_key, document=rendered.document)
        out["warnings"] += rendered.warnings
        if persist_plan:
            written, superseded = persist_rendered(rendered, derived.spec, root=repo)
            out["path"] = str(written)
            if superseded is not None:
                out["superseded"] = str(superseded)
        return out

    try:
        with _open_repo(repo_path) as repo:
            return await run(repo)
    except (RepoSourceError, RepoPathError) as exc:
        return {"error": str(exc)}


def sdlc_approve(
    repo_path: str,
    intent_id: str,
    decided_by: str = "",
    note: str = "",
    reject: bool = False,
    expected_digest: str = "",
) -> dict[str, Any]:
    """Record that a **human** read a build document and decided. Binds the decision to a
    digest of the document body, so a plan that changes afterwards reads as *stale* rather
    than silently still approved — and `sdlc autorun` refuses to build without a current one.
    Needs `sdlc_plan` to have produced the document first. ``decided_by`` defaults to the
    repo's git identity; a decision nobody is named for is not recorded. Behind a company
    login the signed-in person is the approver: leave ``decided_by`` empty, since naming anyone
    else is refused. Pass ``expected_digest`` (from `sdlc_plan_document`) to decide only on the
    plan that was read: if it has changed since, nothing is recorded."""
    import datetime as _dt

    from orchestrator.sdlc.builddoc import (
        PlanApproval,
        decided_by_default,
        derived_at,
        plan_digest,
        plan_file,
        planned_issue_type,
        planned_labels,
        save_approval,
    )

    try:
        plan_file(intent_id, "build.md")  # the id names files; it must not choose their directory
    except ValueError as exc:
        return {"error": str(exc)}

    # Behind a company login the token names the person, and the decision is theirs: the
    # approval file is what the gate and the document show, so a name the caller types must
    # not stand in for the one the login proved (B114). A token naming no person (static,
    # introspected) and stdio (no token) keep the caller's name or the git identity.
    signed_in = _signed_in_person(current_token())
    if signed_in is not None:
        person, also_known_as = signed_in
        named = decided_by.strip()
        if named and named not in also_known_as:
            return {
                "error": f"signed in as {person}: the decision is recorded under the signed-in "
                f"person, not {named!r} — leave decided_by empty"
            }
        decided_by = person

    def run(repo: Any) -> dict[str, Any]:
        document = plan_file(intent_id, "build.md", root=repo)
        if not document.is_file():
            return {
                "error": f"no plan at {document} — run sdlc_plan for {intent_id} first",
            }
        # The tool cannot invent an approver. A host may know who its user is, but this
        # process does not, and an approval attributed to nobody is a rumour.
        who = decided_by or decided_by_default(repo)
        if not who:
            return {"error": "cannot tell who is approving — pass decided_by"}
        text = document.read_text(encoding="utf-8")
        digest = plan_digest(text)
        # The digest is computed here, at decision time, from what is on disk now. A reviewer
        # who read an earlier copy would otherwise approve text they never saw (SSPN-272).
        if expected_digest and expected_digest != digest:
            return {
                "error": f"the plan for {intent_id} has changed since it was read — read it again, "
                "then decide",
                "expected_digest": expected_digest,
                "digest": digest,
            }
        approval = PlanApproval(
            intent_id=intent_id,
            decision="REJECTED" if reject else "APPROVED",
            decided_by=who,
            decided_at=_dt.date.today().isoformat(),
            digest=digest,
            commit=derived_at(repo),
            note=note,
            issue_type=planned_issue_type(text),
            labels=planned_labels(text),
        )
        return {
            "intent_id": intent_id,
            "decision": approval.decision,
            "decided_by": who,
            "decided_at": approval.decided_at,
            "path": str(save_approval(approval, root=repo)),
        }

    # No multi-repo note: an approval is a decision about one repository's plan, and a
    # nudge toward a merged graph here would be answering a question nobody asked.
    return _in_repo(repo_path, run, hint=False)


#: ``sdlc_plan_document`` lists at most this many plans; ``count`` counts them all.
_MAX_PLANS_LISTED = 50


def _plan_state(text: str, approval: Any) -> str:
    """``none``, ``stale`` (decided on other text), ``approved`` or ``rejected``."""
    from orchestrator.sdlc.builddoc import plan_digest

    if approval is None:
        return "none"
    if approval.digest != plan_digest(text):
        return "stale"
    return str(approval.decision).lower()


def _may_approve() -> tuple[bool, str]:
    """Whether this caller could approve now, and if not why — advice for a reader's button,
    not a gate: ``sdlc_approve``'s own scope check, and its not being served below ``plan``,
    are the enforcement."""
    try:
        level = _SERVED_LEVEL.get() or resolve_level()
    except ValueError as exc:
        return False, str(exc)
    tier = _TIER["sdlc_approve"]
    if tier.name not in LEVELS[level]:
        return False, f"this server shows level {level!r}; approving needs {LEVEL_ENV}=plan or build"
    denied = scope_denial("sdlc_approve", tier.scope)
    if denied is not None:
        return False, f"approving needs scope {tier.scope!r}; this sign-in has {denied['has']}"
    return True, ""


def sdlc_plan_document(repo_path: str = "", intent_id: str = "") -> dict[str, Any]:
    """A build document **as it stands**, for a person to read before deciding on it: its
    text, the ``digest`` an approval would bind to, and its ``state`` — ``none``, ``approved``,
    ``rejected``, or ``stale`` when it changed after the decision. Pass that ``digest`` to
    `sdlc_approve` as ``expected_digest`` to decide only on what was read. ``can_approve`` and
    ``reason`` say whether this caller could approve it now. ``derived_at`` is the commit the document
    was derived at, ``derived_now`` the checkout's now, and ``fresh`` whether they are the same clean
    commit. ``fresh`` is false when they differ (the build, which derives the plan again, will refuse
    the approval) or when either is dirty (the plan is not reproducible from a commit, and a build clones
    committed history only, so it does not describe what will be built). Without
    ``intent_id``, lists the repository's plans with their state (bounded; ``count`` is the total).
    Read-only."""
    from orchestrator.sdlc.builddoc import (
        derived_at,
        load_approval,
        plan_derived_at,
        plan_digest,
        plan_dir,
        plan_file,
    )

    if intent_id:
        try:
            plan_file(intent_id, "build.md")  # the id names files; it must not choose their directory
        except ValueError as exc:
            return {"error": str(exc)}

    def listing(repo: Any) -> dict[str, Any]:
        plans = plan_dir(repo)
        docs = sorted(plans.glob("*-build.md")) if plans.is_dir() else []
        shown = []
        for doc in docs[:_MAX_PLANS_LISTED]:
            iid = doc.name[: -len("-build.md")]
            approval = load_approval(iid, root=repo)
            shown.append(
                {
                    "intent_id": iid,
                    "state": _plan_state(doc.read_text(encoding="utf-8"), approval),
                    "decided_by": approval.decided_by if approval else "",
                }
            )
        return {"plans": shown, "count": len(docs), "truncated": len(docs) > _MAX_PLANS_LISTED}

    def one(repo: Any) -> dict[str, Any]:
        document = plan_file(intent_id, "build.md", root=repo)
        if not document.is_file():
            return {"error": f"no plan at {document} — run sdlc_plan for {intent_id} first"}
        text = document.read_text(encoding="utf-8")
        approval = load_approval(intent_id, root=repo)
        may, reason = _may_approve()
        # SSPN-408: the stamp is in the approved body and the build gate re-derives it, so a plan read at
        # another commit is refused. A dirty plan still dirty at build time has equal stamps and passes
        # the gate, but describes changes the build's clone of committed history does not have.
        stamped, now = plan_derived_at(text), derived_at(repo)
        return {
            "intent_id": intent_id,
            "document": text,
            "digest": plan_digest(text),
            "state": _plan_state(text, approval),
            "derived_at": stamped,
            "derived_now": now,
            "fresh": bool(stamped) and stamped == now and not now.endswith("-dirty") and now != "unknown",
            "approval": None
            if approval is None
            else {
                "decision": approval.decision,
                "decided_by": approval.decided_by,
                "decided_at": approval.decided_at,
                "note": approval.note,
                "digest": approval.digest,
            },
            "can_approve": may,
            "reason": reason,
        }

    return _in_repo(repo_path, one if intent_id else listing, hint=False)


def _local_checkout(repo_path: str) -> dict[str, Any] | None:
    """``None`` when ``repo_path`` is a directory on this machine; otherwise the refusal.

    Builds start from the open checkout (D72), so a URL — which every read-only tool would clone — is
    refused rather than built from a copy nobody has open.
    """
    if repo_path and Path(repo_path).expanduser().is_dir():
        return None
    return {"error": f"builds start from a local checkout: {repo_path!r} is not a directory on this machine"}


def _decider(decided_by: str, repo: Any) -> tuple[str, dict[str, Any] | None]:
    """Who a decision is recorded under: the signed-in person behind a company login, else the name
    given, else the checkout's git identity (B114, as for ``sdlc_approve``)."""
    from orchestrator.sdlc.builddoc import decided_by_default

    signed_in = _signed_in_person(current_token())
    if signed_in is not None:
        person, also_known_as = signed_in
        named = decided_by.strip()
        if named and named not in also_known_as:
            return "", {
                "error": f"signed in as {person}: the decision is recorded under the signed-in person, not "
                f"{named!r} — leave decided_by empty"
            }
        return person, None
    return decided_by.strip() or decided_by_default(repo), None


def sdlc_build(
    repo_path: str, action: str = "start", intent_id: str = "", run_id: str = ""
) -> dict[str, Any]:
    """Build an **approved** plan from the open checkout, in the background, and control that build.
    ``action``: ``start`` (needs ``intent_id``; refused unless its plan is approved and unchanged since)
    returns the ``run_id`` at once while the build runs detached; ``resume`` (``run_id``) continues a
    stopped run once what it waited on is decided; ``cancel`` (``run_id``) stops a running one, keeping
    its branch; ``discard`` (``run_id``) clears a run whose process is gone and that has not ended:
    what it waits on is rejected and it reads ``abandoned``, so its plan can be built again (a ``done``,
    ``failed`` or ``abandoned`` run is refused; a failed one blocks no new build). Always
    **safe**: the change is committed on a local branch in Spine's own worktree, never pushed, and the
    checkout is not written to. The build parks for a person to review its diff (`sdlc_builds`, then
    `sdlc_build_decide`). Spends model tokens. Local checkouts only."""
    from orchestrator.sdlc import editor_builds

    refused = _local_checkout(repo_path)
    if refused is not None:
        return refused

    def run(repo: Any) -> dict[str, Any]:
        root = Path(repo).resolve()
        if action == "start":
            return editor_builds.start_build(root, intent_id)
        if action == "resume":
            return editor_builds.resume_build(root, run_id)
        if action == "cancel":
            who, denied = _decider("", root)
            if denied is not None:
                return denied
            return editor_builds.cancel_build(root, run_id, by=who or "the editor")
        if action == "discard":
            who, denied = _decider("", root)
            if denied is not None:
                return denied
            return editor_builds.discard_build(root, run_id, by=who or "the editor")
        return {"error": f"unknown action {action!r}: use start, resume, cancel or discard"}

    return _in_repo(repo_path, run, hint=False)


def sdlc_builds(repo_path: str, run_id: str = "") -> dict[str, Any]:
    """This checkout's builds (`sdlc_build`, `sdlc autorun`), newest first and bounded, with
    ``not_shown`` counting other repositories' runs. ``from_editor`` says whether `sdlc_build` started a
    run: only those resume from an editor. With ``run_id``: that run's record, its stages, and what it is
    waiting on — for a review, the diff (bounded, with ``diff_truncated``) and the ``digest`` to pass to
    `sdlc_build_decide` as ``expected_digest``. Read-only."""
    from orchestrator.sdlc import editor_builds

    refused = _local_checkout(repo_path)
    if refused is not None:
        return refused

    def run(repo: Any) -> dict[str, Any]:
        root = Path(repo).resolve()
        return editor_builds.show_build(root, run_id) if run_id else editor_builds.list_builds(root)

    return _in_repo(repo_path, run, hint=False)


def sdlc_build_decide(
    repo_path: str,
    run_id: str,
    approval_id: str,
    approve: bool,
    expected_digest: str = "",
    note: str = "",
    decided_by: str = "",
) -> dict[str, Any]:
    """Answer what a parked build waits on — a review of its diff, a "build anyway?", a budget — as a
    **human**. Pass the ``digest`` `sdlc_builds` showed as ``expected_digest``: an approval bound to a
    digest is decided only for the diff that was read, and otherwise nothing is recorded. A rejection
    needs a ``note``. ``decided_by`` defaults to the checkout's git identity; behind a company login the
    signed-in person decides and naming anyone else is refused. Only this checkout's runs. A rejection of a
    park whose process is gone marks the run ``abandoned``; ``status`` is the run's after the decision."""
    from orchestrator.sdlc import editor_builds

    refused = _local_checkout(repo_path)
    if refused is not None:
        return refused

    def run(repo: Any) -> dict[str, Any]:
        root = Path(repo).resolve()
        who, denied = _decider(decided_by, root)
        if denied is not None:
            return denied
        return editor_builds.decide_build(
            root, run_id, approval_id, approve=approve, expected_digest=expected_digest, note=note, by=who
        )

    return _in_repo(repo_path, run, hint=False)


#: ``file_insights`` lists this many symbols of one file, by line; ``symbol_count`` counts them all.
_MAX_FILE_SYMBOLS = 200


def _repo_file(repo: Any, path: str) -> str | None:
    """``path`` (relative to the repository, or absolute inside it) as the repo-relative POSIX path
    provenance uses — ``None`` when it points outside the repository."""
    root = Path(repo).resolve()
    given = Path(path)
    try:
        return (given if given.is_absolute() else root / given).resolve().relative_to(root).as_posix()
    except ValueError:
        return None


def file_insights(repo_path: str = "", path: str = "") -> dict[str, Any]:
    """Every function and class one file declares, each with what the graph knows about it — the
    one call an editor makes per open file to show counts above the code (SSPN-242).

    Per symbol: its ``line``; ``caller_count``, the callers the graph can type (a floor, as for
    ``blast_radius``) and ``interface_caller_count``; for a Python function ``unresolved_calls``,
    the same-named calls it could not type (``None`` and a note for a language that does not track
    them; absent for a class, where the question does not apply); and from the regression plan
    ``target_covered`` and ``untested_in_reach``, the production symbols in its blast radius that
    no test reaches (``untested_truncated`` when that list was clipped, so the count is a floor).
    These are the numbers ``blast_radius`` and ``regression_gaps`` give for the same node, asked
    by file and by node id, so two functions sharing a name are never confused.

    ``path`` is relative to the repository or absolute inside it. Bounded: ``symbols`` holds the
    first 200 by line and ``symbol_count`` all of them. Deterministic (no LLM)."""
    if not path.strip():
        return {"error": "provide a path"}

    def run(store: FactStore, repo: Any, _docs: _Docs, untraced: _Untraced) -> dict[str, Any]:
        from orchestrator.pkg.facts import NodeKind
        from orchestrator.sdlc.coverage import build_regression_plan

        rel = _repo_file(repo, path)
        if rel is None:
            return {"error": f"{path} is outside the repository {repo}"}
        declared = sorted(
            (
                n
                for n in store.nodes
                if n.grounded
                and n.kind in (NodeKind.FUNCTION, NodeKind.TYPE)
                and n.provenance is not None
                and n.provenance.file == rel
            ),
            key=lambda n: (n.provenance.line if n.provenance else 0, n.id),
        )
        symbols: list[dict[str, Any]] = []
        for node in declared[:_MAX_FILE_SYMBOLS]:
            plan = build_regression_plan(store, node.id)
            entry: dict[str, Any] = {
                "id": node.id,
                "name": node.name,
                "kind": node.kind.value,
                "line": node.provenance.line if node.provenance else None,
                "caller_count": len(store.callers_of(node.id)),
                "interface_caller_count": len(store.interface_callers_of(node.id)),
                "target_covered": plan.target_covered,
                "untested_in_reach": sum(1 for item in plan.impacted if item.gap),
                "untested_truncated": plan.truncated,
            }
            entry.update(untraced.for_node(node))
            owner = _constructed_type(store, node)
            if owner is not None:
                # a Java/C# `new Foo(…)` lands on the type, as in blast_radius (B22)
                entry["instantiated_via_type_count"] = len(store.callers_of(owner))
            symbols.append(entry)
        out: dict[str, Any] = {
            "file": rel,
            "found": bool(declared),
            "symbol_count": len(declared),
            "shown": len(symbols),
            "truncated": len(declared) > len(symbols),
            "symbols": symbols,
        }
        if not declared:
            out["note"] = f"the graph holds no function or class declared in {rel}"
        return out

    return _in_repo_store(repo_path, run, unbound=True)


def docs_for(repo_path: str = "", symbol: str = "", repos: str | None = None) -> dict[str, Any]:
    """Which docs describe the code — the doc-ingestion surface. With a ``symbol``, the doc pages
    that **MENTION** it (grounded to the repo's docs). Without one, a doc-coverage summary: how many
    docs are ingested, how many symbols they name, and the top **potential drift** (doc claims the
    graph can't resolve — renamed/removed code). Deterministic (no LLM). ``repo_path`` is a local
    path or a git URL.

    Pass ``repos`` (a ``.spine/repos.yaml``) instead of ``repo_path`` to ask every declared
    repository — **each on its own**, keyed by repository. Docs are not merged across repos: a
    document describes the repository it lives in, and binding one repo's docs to another's
    symbols by name would be a false edge. Each entry carries its own ``reproducible`` flag.

    A repository declaring ``docs:`` sources in ``.spine/repos.yaml`` (pulled by ``orchestrator
    mcp ingest-docs``) also gets its **external** docs: per match ``external`` (with ``origin``
    ``mcp:<server>``), and in the summary their own coverage and drift lines — kept apart from the
    repository's numbers, which ``understand``/``state`` report and never include them in. Every
    answer that read them carries ``external_docs``: each source's age, staleness and failures.

    With a ``symbol``, a name shared by many symbols details the first 7 and reports ``match_count``
    and ``truncated``; pass a qualified name (``Class.name``) or a full node id to select one. A
    repository with no docs answers before resolving the symbol, so it carries neither key."""
    if bool(repo_path) == bool(repos):
        return {"error": "provide exactly one of repo_path or repos"}

    declared: dict[Path, tuple[str, tuple[Any, ...]]] = {}
    if repos:
        from orchestrator.pkg.repos import RepoConfigError, load_repo_config

        try:
            repo_set = load_repo_config(repos)
            declared = {root: (key, repo_set.doc_sources(key)) for key, root in repo_set.roots}
        except RepoConfigError:
            pass  # `_per_repo` reports the broken config

    def run(repo: Any) -> dict[str, Any]:
        from orchestrator.knowledge.current_state import load_current_state
        from orchestrator.pkg import FactStore

        state, batch = load_current_state(repo)
        key, sources = declared.get(Path(repo).resolve(), (None, ())) if repos else _local_doc_sources(repo)
        binding, standings = _bind_external(batch, repo, key, sources) if key and sources else (None, [])
        external_nodes = binding.nodes if binding is not None else []
        if not state.docs and not external_nodes:
            empty: dict[str, Any] = {
                "repo": str(repo),
                "docs": 0,
                "note": "no docs ingested (no .md/.rst/.txt/.html/.pdf/.docx/.xlsx found)",
            }
            if standings:
                empty["external_docs"] = standings
            return empty
        if symbol:
            store = FactStore(batch)
            matches, total = _pick_matches(store, symbol)
            if not matches:
                return {"symbol": symbol, "found": False, "matches": [], **_match_report(0, 0)}
            out: list[dict[str, Any]] = []
            lines = [f"# Docs describing `{symbol}`", ""]
            if (note := _truncation_note(len(matches), total)) is not None:
                lines += [note, ""]
            for node in matches:
                repo_docs = store.docs_for(node.id)
                doc_names = [d.name for d in repo_docs]
                where = str(node.provenance) if node.provenance else None
                match: dict[str, Any] = {
                    "id": node.id,
                    "kind": node.kind.value,
                    "where": where,
                    "docs": doc_names,
                }
                loc = f" @ {where}" if where else ""
                shown = ", ".join(f"`{d}`" for d in doc_names) or "_no docs mention this symbol_"
                lines += [f"### `{node.id}` — {node.kind.value}{loc}", f"- {shown}"]
                if binding is not None:
                    external = _external_refs(binding, node.id)
                    match["external"] = external
                    also = {d.name: list(binding.also_in[d.id]) for d in repo_docs if d.id in binding.also_in}
                    if also:
                        match["also_in"] = also
                    if external:
                        lines.append(
                            f"- external ({len(external)}): "
                            + ", ".join(f"`{r['doc']}` ({r['origin']}/{r['source']})" for r in external[:10])
                        )
                    match.update(_retrieval_fields(binding, node, node.id))
                    if (retrieval := _retrieval_line(match)) is not None:
                        lines.append(retrieval)
                out.append(match)
            answer: dict[str, Any] = {
                "symbol": symbol,
                "found": True,
                "matches": out,
                **_match_report(len(out), total),
            }
            if standings:
                answer["external_docs"] = standings
                lines += ["", *_external_markdown(standings)]
            answer["markdown"] = "\n".join(lines)
            return answer

        pct = (
            round(100 * state.documented_symbols / state.coverable_symbols) if state.coverable_symbols else 0
        )
        drift_top = [{"claim": c, "doc": d} for c, d in state.doc_drift_top]
        lines = [
            "# Documentation coverage",
            "",
            f"- **{state.docs} docs** ingested; they name **{state.documented_symbols} of "
            f"{state.coverable_symbols} symbols** ({pct}% coverage).",
        ]
        if state.doc_drift_total:
            lines.append(
                f"- **{state.doc_drift_total} potential drift** — doc claims the graph can't resolve."
            )
            lines += ["", "| Doc claims… | …in |", "|---|---|"]
            lines += [f"| `{d['claim']}` | {d['doc']} |" for d in drift_top]
        summary: dict[str, Any] = {
            "symbol": None,
            "docs": state.docs,
            "documented_symbols": state.documented_symbols,
            "coverable_symbols": state.coverable_symbols,
            "coverage_pct": pct,
            "drift_total": state.doc_drift_total,
            "drift_top": drift_top,
        }
        if binding is not None:
            summary.update(_external_summary(binding, FactStore(batch)))
            lines += [
                "",
                f"- **{summary['external_doc_count']} external doc section(s)** (pulled over MCP) name "
                f"**{summary['external_documented_symbols']} symbols** — counted apart from the "
                "numbers above.",
            ]
            if summary["external_drift"]:
                lines.append(
                    f"- **{summary['external_drift']} potential drift in external docs** (enumerated "
                    "sources only) — never part of the repository's drift."
                )
                lines += ["", "| External doc claims… | …in |", "|---|---|"]
                lines += [f"| `{d['claim']}` | {d['doc']} |" for d in summary["external_drift_top"]]
        if standings:
            summary["external_docs"] = standings
            lines += ["", *_external_markdown(standings)]
        summary["markdown"] = "\n".join(lines)
        return summary

    if repos:
        return _per_repo(repos, run)
    return _in_repo(repo_path, run)


def _external_refs(binding: Any, node_id: str) -> list[dict[str, Any]]:
    """The external docs naming ``node_id`` directly, as ``DocRef`` entries — ``docs_for``'s
    ``external``, alongside the repository docs it lists by name."""
    nodes = {n.id: n for n in binding.nodes}
    refs: list[dict[str, Any]] = []
    for edge in binding.edges:
        node = nodes.get(edge.src) if edge.dst == node_id else None
        if node is None or any(r["doc"] == node.name for r in refs):
            continue
        ref: dict[str, Any] = {
            "doc": node.name,
            "via": "symbol",
            "origin": "repo",
            "where": str(node.provenance) if node.provenance else None,
        }
        ref.update(_external_ref_fields(binding, node.id))
        refs.append(ref)
    return sorted(refs, key=lambda r: r["doc"])


def _external_summary(binding: Any, store: FactStore) -> dict[str, Any]:
    """External coverage and drift for ``docs_for``'s summary — its own lines (D20, D25)."""
    from orchestrator.pkg.facts import NodeKind

    coverable = (NodeKind.TYPE, NodeKind.FUNCTION, NodeKind.MODULE)
    named = {e.dst for e in binding.edges if (n := store.node(e.dst)) is not None and n.kind in coverable}
    return {
        "external_doc_count": binding.doc_count,
        "external_documented_symbols": len(named),
        "external_drift": len(binding.drift),
        "external_drift_top": [{"claim": f.mention, "doc": f.page_title} for f in binding.drift[:8]],
    }


def _per_repo(repos: str, fn: Callable[[Any], dict[str, Any]]) -> dict[str, Any]:
    """Run ``fn(root)`` for every repository a ``repos.yaml`` declares, keyed by repository —
    for questions that do not merge (docs describe their own repo). Each entry says whether
    that checkout is reproducible, the way a merged graph's ``standing`` does for all of them."""
    from orchestrator.pkg.persistence import repo_state
    from orchestrator.pkg.repos import RepoConfigError, load_repo_config

    try:
        repo_set = load_repo_config(repos)
    except RepoConfigError as exc:
        return {"error": str(exc)}
    out: dict[str, Any] = {}
    for key, root in repo_set.roots:
        sha, dirty = repo_state(root)
        entry = fn(root)
        entry["reproducible"] = sha is not None and not dirty
        out[key] = entry
    return {
        "repos": out,
        "standing": {
            "repos": [k for k, _ in repo_set.roots],
            "reproducible": all(v["reproducible"] for v in out.values()),
            "untrusted": [k for k, v in out.items() if not v["reproducible"]],
        },
        "markdown": "\n\n".join(
            f"## {key}\n\n{v.get('markdown') or v.get('note') or ''}" for key, v in out.items()
        ),
    }


def _constructed_type(store: FactStore, node: Any) -> str | None:
    """The Type a Java/C# constructor node constructs, else None. A constructor is a Function its
    Type contains under the Type's own name (``Foo.Foo``) — one node for every overload. A Java
    method spelled like its class, or a C# static constructor, mints the same id (member ids carry
    no kind or signature — ledger B25), so the node stands for them too; its creators are still
    the type's."""
    from orchestrator.pkg.facts import NodeKind

    if node.kind is not NodeKind.FUNCTION or node.language not in ("java", "csharp") or "." not in node.id:
        return None
    owner = store.node(node.id.rsplit(".", 1)[0])
    if owner is None or owner.kind is not NodeKind.TYPE or owner.name != node.name:
        return None
    return str(owner.id) if any(c.id == node.id for c in store.children_of(owner.id)) else None


def _blast_markdown(matches: list[dict[str, Any]], total: int) -> str:
    lines: list[str] = []
    if (note := _truncation_note(len(matches), total)) is not None:
        lines += [note, ""]
    for m in matches:
        lines.append(f"### `{m['id']}` — {m['kind']}" + (f" @ {m['where']}" if m["where"] else ""))
        lines.append(
            f"- **Called by ({m['caller_count']}, at least — callers the graph can type):** "
            + ", ".join(c["id"] for c in m["callers"][:10])
        )
        if m.get("interface_caller_count"):
            reached = ", ".join(f"{c['id']} (via `{c['via']}`)" for c in m["interface_callers"][:10])
            count = m["interface_caller_count"]
            lines.append(f"- **Called through an interface ({count}) — may reach this:** {reached}")
        if "instantiated_via_type_count" in m:
            made = ", ".join(c["id"] for c in m["instantiated_via_type"][:10]) or "none"
            count = m["instantiated_via_type_count"]
            lines.append(
                f"- **Instantiated through its type ({count}) — each runs one of these overloads:** {made}"
            )
        lines.append(f"- **Touches ({m['touch_count']}):** " + ", ".join(t["id"] for t in m["touches"][:10]))
        if "unresolved_calls" in m:
            lines += _untraced_lines(m)
        if m.get("doc_count"):
            named = ", ".join(
                d["doc"] + ("" if d["via"] == "symbol" else f" (via {d['via']})") for d in m["docs"][:10]
            )
            shown = f"{m['doc_count']}" if m["doc_count"] <= 10 else f"{m['doc_count']}, top 10 shown"
            lines.append(f"- **Documented in ({shown}):** {named}")
        if m.get("related_doc_count"):
            lines.append(
                f"- **{m['related_doc_count']} more doc(s)** name its callers or the code it touches"
            )
        if (retrieval := _retrieval_line(m)) is not None:
            lines.append(retrieval)
        # Only on a merged graph. Rendered even at zero: "no dependents in other repos" is an
        # answer, and its absence would read the same as never having looked.
        if "cross_repo_count" in m:
            reached = ", ".join(f"{c['repo']}·`{c['id']}`" for c in m["cross_repo"][:10]) or "none"
            lines.append(f"- **Dependents in other repos ({m['cross_repo_count']}):** {reached}")
    return "\n".join(lines)


# ---- job-style autonomous run (the full gated SDLC workflow) ----------------
#
# Unlike ``sdlc_feature`` (one intent, runs to completion in a single call), the
# autonomous ``sdlc run`` is long and pauses at two human gates, so it can't be a
# single blocking tool call. These four tools drive it as a *job*: start → poll
# status → decide each gate → fetch result. They need Mode-B infra (a running
# Temporal worker on ``sdlc-tasks`` + Postgres).


async def sdlc_start_run(
    source: str,
    create_jira: bool = False,
    confirm: bool = False,
    max_features: int = 0,
    max_parallel: int = 2,
) -> dict[str, Any]:
    """Start the autonomous, gated SDLC workflow. Returns a run id immediately.

    Safe by default (``create_jira=False``): dry-run Jira, no external writes.
    ``create_jira=True`` writes real Jira issues and is **gated** — it requires
    ``confirm=true``. The run then pauses at two gates (``intents`` then
    ``merge``); poll ``sdlc_run_status`` and act with ``sdlc_decide_gate``.
    ``max_features=0`` means no cap.
    """
    if create_jira and not confirm:
        raise PermissionError(
            "create_jira=true writes real Jira issues; pass confirm=true to authorize the write."
        )
    from orchestrator.sdlc.run_control import start_run

    return await start_run(
        source=source, create_jira=create_jira, max_features=max_features, max_parallel=max_parallel
    )


async def sdlc_run_status(sdlc_id: str) -> dict[str, Any]:
    """Poll a run: Temporal workflow status + the gate (if any) awaiting a decision."""
    from orchestrator.sdlc.run_control import run_status

    return await run_status(sdlc_id)


async def sdlc_decide_gate(
    sdlc_id: str,
    gate: str,
    action: str,
    rationale: str | None = None,
) -> dict[str, Any]:
    """Decide a pending gate so the run can continue (or stop).

    ``gate`` is ``"intents"``, ``"merge"``, or a raw approval id. ``action`` is
    ``"approve"``, ``"reject"``, or ``"modify_input"``. The decision is recorded
    (with audit) and signaled to the workflow.
    """
    from orchestrator.sdlc.run_control import decide_gate

    return await decide_gate(sdlc_id, gate, action, rationale=rationale)


async def sdlc_run_result(sdlc_id: str) -> dict[str, Any]:
    """Fetch a run's final result once it has COMPLETED (status only otherwise)."""
    from orchestrator.sdlc.run_control import run_result

    return await run_result(sdlc_id)


# ---- the free half of the back half: understand, profile, design, baseline -----------
#
# Commands that existed only in the CLI (gap 5 of docs/specs/mcp-plugin-surface.md). These
# four are deterministic and need no credentials; the gated half — address-review,
# complete, remediate, audit — is its own step, because each of those spends money or
# writes outside the repo. ``state`` is not here because ``map_repo`` already is it.

#: The three pages a reader starts from. Named rather than "N files written", the way the
#: CLI reports it — an index is not a place to start.
_BANK_ENTRY_PAGES = ("README.md", "architecture.md", "domain-model.md")


async def understand_repo(
    repo_path: str,
    check: bool = False,
    refresh: bool = False,
    out: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Build a repo's ``episteme/`` knowledge base — or, with ``check=true``, verify the
    committed one still matches the code. **Deterministic, no LLM, no credentials**: the
    same pages ``orchestrator understand`` writes, so an assistant can bootstrap a repo
    that has no bank yet, then ``read_memory_bank`` it. Writes only under ``episteme/``
    (or ``out``). ``check`` writes nothing and reports the pages that are missing, stale
    (the code moved on) or orphaned (describing code that is gone). ``refresh`` re-extracts
    the graph instead of using the commit cache. A **build on a git URL is refused** unless
    ``out`` is an absolute directory — the clone vanishes, and a bank written into it with
    it; ``check`` on a URL is fine. Returns the three entry pages and the counts, not every
    path."""
    from orchestrator.knowledge.understand import build_memory_bank, check_memory_bank
    from orchestrator.registry.api.config import Settings
    from orchestrator.registry.api.workspace import RepoSourceError, resolve_repo_source

    try:
        source = resolve_repo_source(repo_path, Settings(repo_allow_any_local=True))
    except RepoSourceError as exc:
        return {"error": str(exc)}
    out_dir = Path(out).expanduser() if out else None
    if source.kind == "git" and not check and (out_dir is None or not out_dir.is_absolute()):
        return {
            "error": "understand_repo writes into the repo, and a git URL is a clone that vanishes — "
            "pass a local repo_path, or out=<absolute directory> to keep the bank.",
        }

    progress = Reporter(ctx, phases=("extract", "understand"))
    await progress.step(1, 2, "[extract] extracting the graph and rendering the pages")

    def run(repo: Any) -> dict[str, Any]:
        if check:
            report = check_memory_bank(repo, out_dir=out_dir, refresh=refresh, log=progress.as_log())
            return {
                "ok": report.ok,
                "absent": report.absent,
                "bank_dir": str(report.bank_dir),
                "missing": list(report.missing),
                "stale": list(report.stale),
                "orphaned": list(report.orphaned),
                "commit": report.commit,
                "dirty": report.dirty,
                "summary": report.summary_line(),
            }
        result = build_memory_bank(repo, out_dir=out_dir, refresh=refresh, log=progress.as_log())
        files = list(result.get("files") or [])
        return {
            "dir": result["dir"],
            "greenfield": result.get("greenfield", False),
            "entry_pages": [f for f in _BANK_ENTRY_PAGES if f in files],
            "files_written": len(files),
            "summary": result.get("summary") or {},
            "profile": result.get("profile") or {},
            "markdown": f"Wrote {len(files)} pages to `{result['dir']}`. Start with "
            + ", ".join(f"`{f}`" for f in _BANK_ENTRY_PAGES if f in files)
            + ". Read them with `read_memory_bank`.",
        }

    return _in_repo(repo_path, run, hint=False)


def profile_repo(repo_path: str, intent: str | None = None) -> dict[str, Any]:
    """Profile a project: languages, framework, database and migrations, test runner, and
    — given an ``intent`` title — the task type Spine would classify it as. Read-only,
    deterministic; the same profile the catalog uses to pick skills. ``repo_path`` is a
    local path or a git URL."""

    def run(repo: Any) -> dict[str, Any]:
        from orchestrator.catalog import ProjectProfile

        prof = ProjectProfile.from_repo(repo, intent_title=intent)
        data = prof.to_dict()
        lines = [
            f"languages: {', '.join(sorted(prof.languages)) or '(none detected)'}",
            f"framework: {prof.framework or '-'}",
            f"database: {'yes' if prof.has_db else 'no'} "
            f"(migrations: {'yes' if prof.has_migrations else 'no'})",
            f"test runner: {prof.test_runner or '-'}",
            f"task type: {prof.task_type}",
        ]
        return {**data, "markdown": "\n".join(f"- {ln}" for ln in lines)}

    return _in_repo(repo_path, run, hint=False)


async def design_change(repo_path: str, spec: dict[str, Any], use_llm: bool = False) -> dict[str, Any]:
    """A grounded design for one feature: the spec × the knowledge graph → an approach
    anchored to the repo's real structure, its **blast radius** (modules touched, who
    depends on them, call hotspots) and any **unverified references** (paths the spec names
    that the graph does not have). Takes the same ``spec`` object as ``sdlc_plan``
    (``intent_id``, ``title``, ``summary``, ``acceptance_criteria``), validated the same way.
    **Deterministic by default**; ``use_llm=true`` runs research first and lets a model write the
    design from its landing sites and the code, with the rules design as the floor (needs
    ``ORCHESTRATOR_INTAKE_MODEL``), and the answer then carries ``spent_usd`` and ``spent_estimated``.
    With hybrid search on and the semantic extra, ranks depend on
    the pinned embedding model, which is bge-small-en-v1.5 unless ``SPINE_EMBED_MODEL`` names
    another. Returns the design and its markdown — it never writes.
    For the full twelve-section build document, use ``sdlc_plan``."""
    from orchestrator.intake.specs import FeatureSpec
    from orchestrator.sdlc.spec_file import SpecFileError, validate_spec

    if not isinstance(spec, dict):
        return {"error": f"spec must be an object, got {type(spec).__name__}"}
    try:
        resolved = validate_spec(spec, where="spec")
    except SpecFileError as exc:
        return {"error": str(exc), "valid_fields": sorted(FeatureSpec.model_fields)}

    client: Any = None
    budget: Any = None
    if use_llm:
        from orchestrator.core.env import load_local_env
        from orchestrator.sdlc.codegen import resolve_codegen_model

        load_local_env()
        if not resolve_codegen_model():
            return {
                "error": "use_llm=true needs a model — set ORCHESTRATOR_INTAKE_MODEL (or SDLC_CODEGEN_MODEL)."
            }
        from orchestrator.core.llm import BudgetedLLMClient, LiteLLMClient, RunBudget
        from orchestrator.sdlc.model_design import DESIGN_TIMEOUT_SECONDS

        budget = RunBudget(max_cost_usd=0.0)
        try:
            # The design prompt carries whole files, as autorun's does, so it gets the same timeout.
            client = BudgetedLLMClient(LiteLLMClient(request_timeout_seconds=DESIGN_TIMEOUT_SECONDS), budget)
        except ValueError as exc:  # a malformed SDLC_UNPRICED_USD_PER_MTOK, read at construction
            return {"error": str(exc)}

    async def run(repo: Any) -> dict[str, Any]:
        from orchestrator.pkg import FactStore, load_or_extract
        from orchestrator.pkg.overview import build_overview
        from orchestrator.sdlc.design import design_bank, produce_design, render_design_md

        model_record: list[dict[str, Any]] = []
        batch = load_or_extract(repo)
        _note_walk_health(batch)
        design = await produce_design(
            resolved,
            overview=build_overview(batch),
            memory_bank=design_bank(repo),
            store=FactStore(batch),
            llm=client,
            root=repo,
            model_record=model_record if client is not None else None,
        )
        unverified = (design.get("blast_radius") or {}).get("unverified_references") or []
        # `used_llm` says a model was asked; these say whether its design was used, and why not when it was
        # not, so a fallback to the rules design is never read as the model's work.
        outcome: dict[str, Any] = {}
        if model_record:
            outcome["model_design_outcome"] = model_record[0].get("outcome", "")
            if model_record[0].get("error"):
                outcome["model_design_error"] = model_record[0]["error"]
        return (
            {
                "title": resolved.get("title"),
                "design": design,
                "unverified_references": unverified,
                "used_llm": client is not None,
                "markdown": render_design_md(resolved, design),
            }
            | outcome
            | _spend_fields(budget)
        )

    from orchestrator.registry.api.workspace import RepoPathError, RepoSourceError

    try:
        with _open_repo(repo_path) as repo:
            return await run(repo)
    except (RepoSourceError, RepoPathError) as exc:
        return {"error": str(exc)}


def sdlc_baseline(repo_path: str) -> dict[str, Any]:
    """Score the run agent against a corpus of tickets whose right answer is known, and
    summarize the durable run records. **Deterministic and free**: the validity gate reads
    each ticket and this repo's real graph; run metrics are observations of what ran.
    False refusals and missed refusals are counted separately — one accuracy number would
    let each hide behind the other. ``repo_path`` is a local path or a git URL."""

    def run(repo: Any) -> dict[str, Any]:
        from orchestrator.evals.agent_corpus import baseline_summary, render_report, score_gate, score_runs
        from orchestrator.pkg import FactStore, load_or_extract
        from orchestrator.sdlc.runstate import RunStore

        graph = load_or_extract(repo)
        _note_walk_health(graph)
        gate = score_gate(FactStore(graph))
        runs = score_runs(RunStore().all())
        return {**baseline_summary(gate, runs), "markdown": render_report(gate, runs)}

    return _in_repo(repo_path, run, hint=False)


# ---- the gated half of the back half: address-review, complete, remediate, audit ------
#
# Each spends money or writes outside the repo — a push to a PR branch, a ticket
# transition, opened PRs, a model run — so each is run scope. The two that have no local
# mode (address-review pushes, complete transitions) need ``confirm=true`` on every call;
# ``remediate`` has a safe mode and gates ``live`` the way ``sdlc_feature`` does.

_CONFIRM_HINT = (
    "pass confirm=true to authorize it — an explicit human authorization, on top of the host's own."
)


async def sdlc_address_review(
    pr: str,
    repo: str | None = None,
    bot_login: str | None = None,
    max_refines: int = 3,
    confirm: bool = False,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Address the human review comments on an open PR and **push a fix to its branch**:
    clone the repo, check the PR out, feed the comments to codegen, re-drive the change to
    green (tests + preflight), push. **Gated — needs ``confirm=true``**: there is no local
    mode, a successful call writes to the PR. Spends tokens. Needs ``git``, an authenticated
    ``gh``, a model, and the run backend's database. ``repo`` defaults to ``SDLC_REPO_URL``;
    ``bot_login`` skips the agent's own comments."""
    if not confirm:
        return {"error": f"sdlc_address_review pushes to the PR branch; {_CONFIRM_HINT}"}
    import os

    from orchestrator.core.env import load_local_env

    load_local_env()
    repo_url = repo or os.getenv("SDLC_REPO_URL")
    if not repo_url:
        return {"error": "pass repo, or set SDLC_REPO_URL to the repo clone URL."}

    from orchestrator.sdlc.review_response import (
        PRCheckoutError,
        checkout_pr_worktree,
        respond_to_pr_feedback,
    )
    from orchestrator.sdlc.worker import build_deps

    progress = Reporter(ctx, phases=("checkout", "respond", "done"))
    await progress.step(1, 3, f"[checkout] cloning and checking out {pr}")
    try:
        workdir, branch = await checkout_pr_worktree(repo_url, pr)
    except PRCheckoutError as exc:
        return {"error": str(exc), "step": exc.step}
    await progress.step(2, 3, f"[respond] addressing review comments on {branch}")
    result = await respond_to_pr_feedback(
        build_deps(),
        pr_url=pr,
        branch=branch,
        path=str(workdir),
        bot_login=bot_login,
        max_refines=max_refines,
    )
    await progress.step(
        3, 3, f"[done] {result.detail or ('pushed' if result.addressed else 'nothing to push')}"
    )
    return {"pr": pr, "branch": branch, **result.__dict__}


async def sdlc_complete(
    pr: str,
    issue: str | None = None,
    status: str = "Done",
    allow_unmerged: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    """Close the tracker issue for a **merged** PR — the merge → Done bookend. Verifies the
    PR is merged (``gh``), derives the issue key from its head branch
    (``feat/<sdlc_id>/<KEY>``) unless ``issue`` is given, transitions the issue to
    ``status``, comments the merge, and marks the backlog intent done. **Gated — needs
    ``confirm=true``**: it writes to the tracker for real, never dry-run. Needs an
    authenticated ``gh`` and Jira credentials."""
    if not confirm:
        return {"error": f"sdlc_complete transitions a real tracker issue; {_CONFIRM_HINT}"}
    from orchestrator.core.env import load_local_env
    from orchestrator.sdlc.complete import CompleteError, complete_issue_for_pr

    load_local_env()
    try:
        result = await complete_issue_for_pr(pr, issue=issue, status=status, allow_unmerged=allow_unmerged)
    except CompleteError as exc:
        return {"error": str(exc), "code": exc.code}
    return dict(result.__dict__)


async def sdlc_remediate(
    report_path: str,
    mappings_path: str,
    repo: str | None = None,
    min_severity: str = "warning",
    live: bool = False,
    confirm: bool = False,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Turn an infodrift drift report into remediation feature runs, one per material
    finding at or above ``min_severity`` (``warning`` | ``critical``). ``report_path`` is
    the ``full_report`` JSON, ``mappings_path`` the confirmed code↔ontology mapping store —
    both on this machine. Spends tokens: each task is its own run under ``SDLC_RUN_BUDGET_USD``
    ($25 by default, ``0`` disables), so a batch of N tasks can spend up to N times it. Safe by
    default (``live=false``): each task leaves a local branch + diff; ``live=true`` opens PRs
    and is **gated on ``confirm=true``**, like ``sdlc_feature``. ``repo`` defaults to
    ``SDLC_REPO_URL``."""
    if live and not confirm:
        return {"error": f"live=true opens real PRs; {_CONFIRM_HINT}"}
    if min_severity not in ("warning", "critical"):
        return {"error": "min_severity must be 'warning' or 'critical'"}
    import json

    from orchestrator.core.env import load_local_env
    from orchestrator.core.llm import run_budget_from_env
    from orchestrator.sdlc.feature_runner import FeatureRunError, run_feature
    from orchestrator.spine import (
        DriftReport,
        MappingStore,
        RemediationTask,
        execute_remediations,
        infer_entity_iris,
    )

    # Each task is its own run with its own cap (B33): SDLC_RUN_BUDGET_USD per task, so a batch of
    # N tasks can spend up to N times it. Read once here so an unreadable value refuses the whole
    # batch before any task starts, not the first task and then the rest.
    load_local_env()
    try:
        run_budget_from_env()
    except ValueError as exc:
        return {"error": str(exc)}
    try:
        payload = json.loads(Path(report_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"error": f"could not read the drift report at {report_path!r}: {exc}"}
    report = DriftReport.from_infodrift(payload)
    try:
        store = MappingStore(mappings_path)
        mappings = store.load()
    except (OSError, ValueError) as exc:
        return {"error": f"could not read the mapping store at {mappings_path!r}: {exc}"}
    entity_iris = infer_entity_iris(report, mappings)

    progress = Reporter(ctx)
    done = 0

    async def runner(task: RemediationTask) -> str:
        nonlocal done
        done += 1
        await progress.step(done, done, f"[remediate #{done}] {task.spec.get('title', task.entity_key)}")
        result = await run_feature(
            source="spine://remediation", spec=task.spec, repo=repo, live=live, budget=run_budget_from_env()
        )
        return result.branch

    try:
        outcomes = await execute_remediations(
            report,
            runner=runner,
            entity_iris=entity_iris,
            code_for_iri=store.code_for_iri(),
            min_severity=min_severity,
        )
    except FeatureRunError as exc:
        return {"error": str(exc), "code": exc.code}
    return {
        "live": live,
        "tasks": len(outcomes),
        "ok": sum(1 for o in outcomes if o.ok),
        "outcomes": [
            {"entity": o.entity_key, "title": o.title, "ok": o.ok, "detail": o.detail, "result": o.result}
            for o in outcomes
        ],
        "markdown": "_No material drift findings — nothing to remediate._"
        if not outcomes
        else "\n".join(
            f"- [{'OK' if o.ok else 'FAILED'}] `{o.entity_key}`: {o.detail}"
            + (f" → {o.result}" if o.result else "")
            for o in outcomes
        ),
    }


def _finding_dict(f: Any) -> dict[str, Any]:
    return {"title": f.title, "file": f.file, "line": f.line, "severity": f.severity, "detail": f.detail}


async def audit_repo(
    repo_path: str,
    focus: str = "general code quality, correctness risks, and security",
    ctx: Context | None = None,
) -> dict[str, Any]:
    """A codebase-auditor persona reads the repo — the graph plus file reads, **no writes**
    — and reports findings anchored to a real ``file:line`` (claims that resolve to nothing
    are listed separately as ``unresolved``). **Spends tokens**: needs a tool-calling model
    (``ORCHESTRATOR_INTAKE_MODEL``). ``repo_path`` is a local path or a git URL; ``focus``
    says what to look for. Progress is start and done only — the audit loop has no
    per-step hook."""
    from orchestrator.core.env import load_local_env
    from orchestrator.sdlc.codegen import resolve_codegen_model

    load_local_env()
    model = resolve_codegen_model()
    if not model:
        return {
            "error": "audit_repo needs a tool-calling model — "
            "set ORCHESTRATOR_INTAKE_MODEL (or SDLC_CODEGEN_MODEL)."
        }

    async def run(repo: Any) -> dict[str, Any]:
        from orchestrator.core.llm import LiteLLMClient
        from orchestrator.personas import render_findings_markdown, run_audit

        progress = Reporter(ctx, phases=("audit", "done"))
        await progress.step(1, 2, f"[audit] reading the repo with focus: {focus}")
        result = await run_audit(repo, llm=LiteLLMClient(), model=model, focus=focus)
        await progress.step(2, 2, f"[done] {len(result.findings)} finding(s); {result.stopped_reason}")
        return {
            "summary": result.summary,
            "findings": [_finding_dict(f) for f in result.findings],
            "unresolved": [_finding_dict(f) for f in result.unresolved],
            "steps": result.steps,
            "stopped_reason": result.stopped_reason,
            "markdown": render_findings_markdown(result, title=f"Audit — {Path(repo).resolve().name}"),
        }

    from orchestrator.registry.api.workspace import RepoPathError, RepoSourceError

    try:
        with _open_repo(repo_path) as repo:
            return await run(repo)
    except (RepoSourceError, RepoPathError) as exc:
        return {"error": str(exc)}


# ---- operator tools: what is running, what is waiting on me — over the registry -------
#
# The successor to the terminal UI removed in #316. These go over HTTP to the registry
# (``plugin/registry_client.py`` says why), so they need ``orchestrator up`` — or a
# ``ORCHESTRATOR_API_URL`` pointing at a running one — and nothing else.


async def _registry(fn: Callable[[Any], Any]) -> dict[str, Any]:
    """Run ``fn(client)`` against the registry; an unreachable or refusing registry returns
    ``{"error": …, "hint": …}`` rather than raising, like a bad ``repo_path`` does."""
    from orchestrator.plugin.registry_client import RegistryError, registry_client

    client = registry_client()
    try:
        out = await fn(client)
        return dict(out)
    except RegistryError as exc:
        return {"error": str(exc), "hint": exc.hint, "registry": client.base_url}
    finally:
        await client.aclose()


async def registry_runs(limit: int = 20) -> dict[str, Any]:
    """Recent SDLC runs at the registry, most recently active first: id, state
    (``running`` / ``merged`` / ``failed`` / ``denied`` / ``cancelled``), last action and
    timestamps. Read-only; scoped to the API key's tenant. Needs the registry up
    (``orchestrator up``). ``limit`` is capped at 200 by the server."""

    async def go(client: Any) -> dict[str, Any]:
        items = await client.runs(limit=limit)
        return {"count": len(items), "items": items, "markdown": _runs_markdown(items)}

    return await _registry(go)


async def registry_approvals(limit: int = 50) -> dict[str, Any]:
    """Pending approvals at the registry — the gates waiting on a human — latest first,
    each with its id, title, risk classification and the run it belongs to. Read-only.
    Decide one with ``registry_decide``. Needs the registry up."""

    async def go(client: Any) -> dict[str, Any]:
        items = await client.approvals(limit=limit)
        return {"count": len(items), "items": items, "markdown": _approvals_markdown(items)}

    return await _registry(go)


async def registry_decide(
    approval_id: str,
    action: str,
    rationale: str = "",
    modified_input: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Decide a pending approval at the registry so its run continues (or stops).

    ``action`` is ``approve``, ``reject`` or ``modify_input`` (which requires
    ``modified_input``, the patch the run should continue with). A rejection ends the
    run, which is why a host treats this as destructive. The registry records the API-key
    principal as the actor and signals the workflow — the same path as the web inbox.
    ``sdlc_decide_gate`` does the same in-process for a run this plugin started; use that
    when there is no registry, and this when there is."""
    if action not in ("approve", "reject", "modify_input"):
        return {"error": f"action must be approve, reject or modify_input, not {action!r}"}
    if action == "modify_input" and not modified_input:
        return {"error": "modify_input needs a non-empty modified_input patch"}

    async def go(client: Any) -> dict[str, Any]:
        record = await client.decide(
            approval_id, action, rationale=rationale or None, modified_input=modified_input
        )
        return {"approval_id": approval_id, "action": action, "approval": record}

    return await _registry(go)


async def registry_trace(sdlc_id: str, tail: int = 50) -> dict[str, Any]:
    """A run's trace at the registry: the newest ``tail`` audit entries and tool
    invocations, the verifier outcome, and the replan count against its budget. Bounded —
    ``truncated`` says how many older entries were left out. Read-only. Pass the run id as
    ``registry_runs`` lists it — the same id the web console links its trace with."""

    async def go(client: Any) -> dict[str, Any]:
        # The audit rows of an SDLC run carry the run id itself (`trace_id == resource_id ==
        # sdlc_id`); `task-<id>` is the *Temporal workflow* id, and the trace endpoint does
        # not know it. The console fetches `/v1/tasks/<sdlc_id>/trace`, so do the same.
        task_id = sdlc_id
        trace = await client.trace(task_id)
        audit = list(trace.get("audit") or [])
        tools = list(trace.get("tool_invocations") or [])
        kept_audit, kept_tools = audit[-tail:] if tail > 0 else [], tools[-tail:] if tail > 0 else []
        return {
            "sdlc_id": sdlc_id,
            "task_id": task_id,
            "verifier_outcome": trace.get("verifier_outcome"),
            "workflow_pattern": trace.get("workflow_pattern"),
            "replan_count": trace.get("replan_count", 0),
            "replan_budget": trace.get("replan_budget", 0),
            "audit": kept_audit,
            "tool_invocations": kept_tools,
            "truncated": {
                "audit": max(len(audit) - len(kept_audit), 0),
                "tool_invocations": max(len(tools) - len(kept_tools), 0),
            },
            "markdown": _trace_markdown(task_id, trace, kept_audit, len(audit)),
        }

    return await _registry(go)


def _runs_markdown(items: list[dict[str, Any]]) -> str:
    if not items:
        return "_No runs recorded at this registry._"
    lines = ["| run | state | last action | updated |", "|---|---|---|---|"]
    for r in items:
        lines.append(
            f"| `{r.get('sdlc_id', '')}` | {r.get('state', '')} | {r.get('last_action', '')} | "
            f"{r.get('updated_at', '')} |"
        )
    return "\n".join(lines)


def _approvals_markdown(items: list[dict[str, Any]]) -> str:
    if not items:
        return "_Nothing is waiting on a decision._"
    lines = ["| approval | risk | run | title |", "|---|---|---|---|"]
    for a in items:
        lines.append(
            f"| `{a.get('id', '')}` | {a.get('risk_classification', '')} | `{a.get('task_id', '')}` | "
            f"{a.get('title', '')} |"
        )
    return "\n".join(lines)


def _trace_markdown(task_id: str, trace: dict[str, Any], audit: list[dict[str, Any]], total: int) -> str:
    head = [
        f"**{task_id}** — verifier: {trace.get('verifier_outcome') or '—'} · "
        f"replans: {trace.get('replan_count', 0)}/{trace.get('replan_budget', 0)}",
    ]
    if not audit:
        return head[0] + "\n\n_No audit entries._"
    shown = f"last {len(audit)} of {total}" if total > len(audit) else f"all {total}"
    lines = [*head, "", f"Audit ({shown}):", "", "| when | actor | action | resource |", "|---|---|---|---|"]
    for e in audit:
        lines.append(
            f"| {e.get('timestamp', '')} | {e.get('actor', '')} | {e.get('action', '')} | "
            f"{e.get('resource_type', '')}:{e.get('resource_id', '')} |"
        )
    return "\n".join(lines)


def requirements_check(change_path: str, repo_path: str = "") -> dict[str, Any]:
    """Check a requirements change: the strict clarity gate (problem, users, outcome, every open
    question answered or deferred to a named owner), and — with a ``repo_path`` — which of its
    criteria already name code that exists. Works on any OpenSpec change, however it was drafted.
    Deterministic and model-free, so the same change answers the same way twice. ``passes`` is
    the gate; the open items come blockers first, and a failing why-rule (problem, users, outcome,
    non-goals) carries a ``fix``: the question to answer with ``requirements_answer``, and the same
    step as a CLI line. Without a repository the code half says ``ungrounded`` rather than
    reporting nothing found."""
    from orchestrator.plugin.requirements_tools import check

    return check(change_path, repo_path)


def requirements_answer(
    change_path: str, question: str, answer: str = "", defer_to: str = ""
) -> dict[str, Any]:
    """Record one answer under an open question of a requirements change — or, with ``defer_to``,
    name who will answer it. Written into ``proposal.md`` as a nested bullet and recorded with
    channel ``mcp`` and origin ``relayed``: Spine cannot see who typed an answer that arrives
    through a tool, so it never claims a person. Give exactly one of ``answer`` or ``defer_to``;
    ``question`` is an open question's text, as ``requirements_check`` lists it, or one of the
    four fixed why-questions, which is added to the change first when it is not open. Returns
    the gate's new standing."""
    from orchestrator.plugin.requirements_tools import answer as record

    return record(change_path, question, answer, defer_to)


def requirements_options(change_path: str, repo_path: str = "") -> dict[str, Any]:
    """The candidate solutions in a change's ``design.md`` ``## Options``, each measured against the
    code graph — anchors resolved, callers (a floor), untraced same-name calls beside them, untested
    code reached, docs, areas, reuse — and the option a printed rule recommends (fewest unresolved
    anchors, then fewest untested, then fewest callers, then most reuse; it favours the smallest
    change, not the best product). Deterministic and model-free; works on options anyone wrote.
    Record the choice with ``requirements_answer`` and the question "Which option do we take?".
    Without a repository every option is ``ungrounded`` and nothing is ranked."""
    from orchestrator.plugin.requirements_tools import options

    return options(change_path, repo_path)


async def requirements_generate_options(
    change_path: str, repo_path: str = "", approve_usd: float = 0.0
) -> dict[str, Any]:
    """**Spends**: one model call (the ``ideation`` stage, ``ORCHESTRATOR_IDEATION_MODEL``) that
    proposes 2–4 options for a change from its why-fields, the code it lands in and the docs bound
    to that code, appended to ``design.md`` ``## Options`` with their model and cost — then the
    same table as ``requirements_options``. Refused before the call when the estimate is over $0.10
    or would take the change past $0.59 of ideation: the answer's ``generation.refusal`` says the
    estimate and the limit; pass that estimate as ``approve_usd`` to approve it, or stop. A reply
    that does not parse writes nothing. Never records the choice."""
    from orchestrator.plugin.requirements_tools import generate_options

    return await generate_options(change_path, repo_path, approve_usd)


def requirements_frame(
    openspec_root: str, idea: str = "", framing: str = "", capabilities: list[str] | None = None
) -> dict[str, Any]:
    """Frame a greenfield product idea once, then draft one OpenSpec change per capability. No model.

    With ``idea``: write the **framing change** ``<idea>-framing`` under ``openspec_root/changes/``,
    which asks the four why-questions — answer them with ``requirements_answer``. With ``framing``
    (that change's id) once it passes ``requirements_check``: draft one change per entry in
    ``capabilities`` — or, when none are given, per line of the framing's ``design.md``
    ``## Capabilities`` — each inheriting the framing's problem, users and non-goal (recorded as
    *inherited*, never as a person's answer) and asking only its own outcome. At most 8 per framing,
    counting those already drafted from it; all or nothing: if any already exists, none is
    written. An unanswered framing is an error with ``not_ready``."""
    from orchestrator.plugin.requirements_tools import frame

    return frame(openspec_root, idea, framing, capabilities)


async def requirements_generate_capabilities(
    openspec_root: str, framing: str, approve_usd: float = 0.0
) -> dict[str, Any]:
    """**Spends**: one model call (the ``ideation`` stage) that proposes 3–6 capabilities —
    no more than the framing has room for under 8, listed or drafted — for a framing change from
    its why-answers, appended to its ``design.md`` ``## Capabilities`` with their model and cost.
    Drafts no change: the person edits the list, then ``requirements_frame`` drafts it. Refused
    before the call when the framing does not pass ``check`` (``not_ready``), or when the
    estimate is over $0.10 or would take the framing past $0.59 of ideation — ``refusal``
    says the estimate; pass exactly that as ``approve_usd`` to approve it, or stop. A reply that
    cannot be written writes nothing and is kept in the framing's ledger."""
    from orchestrator.plugin.requirements_tools import generate_capabilities

    return await generate_capabilities(openspec_root, framing, approve_usd)


_TOOLS = (
    doctor,
    ingest_preview,
    pkg_grounding,
    read_memory_bank,
    # comprehension / graph-query (read-only; deterministic, except root_cause's opt-in LLM)
    map_repo,
    blast_radius,
    explain_symbol,
    investigate,
    search_graph,
    localize,
    regression_gaps,
    root_cause,
    file_insights,
    # multi-repo: one graph across several repositories (`.spine/repos.yaml`)
    pkg_joins,
    sdlc_plan,
    sdlc_approve,
    sdlc_plan_document,
    docs_for,
    # requirements: check a change, record an answer, compare its options (deterministic, no
    # model) — and generate options, the one that spends
    requirements_check,
    requirements_answer,
    requirements_options,
    requirements_generate_options,
    # greenfield: frame an idea once, then one change per capability — and propose the list, the
    # one that spends
    requirements_frame,
    requirements_generate_capabilities,
    # gated codegen / run control
    sdlc_feature,
    # an approved plan built from the editor: detached, safe, parked for a review of its diff
    sdlc_build,
    sdlc_builds,
    sdlc_build_decide,
    sdlc_start_run,
    sdlc_run_status,
    sdlc_decide_gate,
    sdlc_run_result,
    # the free half of the back half (gap 5): understand, profile, design, baseline
    understand_repo,
    profile_repo,
    design_change,
    sdlc_baseline,
    # the gated half of the back half (gap 5): each spends money or writes externally
    sdlc_address_review,
    sdlc_complete,
    sdlc_remediate,
    audit_repo,
    # operator: what is running, what is waiting on me — over the registry
    registry_runs,
    registry_approvals,
    registry_decide,
    registry_trace,
)


@dataclass(frozen=True)
class Tier:
    """What a tool can cost you if it is wrong — the four hints MCP hosts understand, and
    the OAuth scope a bearer token needs on the HTTP transport."""

    name: str
    read_only: bool
    destructive: bool
    idempotent: bool
    open_world: bool
    scope: str


#: Read-only comprehension. ``open_world`` because ``repo_path`` may be a git URL (a
#: shallow clone) and a requirements ``source`` may be Confluence or Notion.
COMPREHEND = Tier(
    "comprehend", read_only=True, destructive=False, idempotent=True, open_world=True, scope=SCOPE_READ
)
#: The same, for tools that only ever read this machine.
COMPREHEND_LOCAL = Tier(
    "comprehend", read_only=True, destructive=False, idempotent=True, open_world=False, scope=SCOPE_READ
)
#: Plan and decide: writes under ``.spine/`` only, re-running rewrites the same document.
PLAN = Tier("plan", read_only=False, destructive=False, idempotent=True, open_world=False, scope=SCOPE_PLAN)
#: Plan-tier semantics for a local write that may follow a clone: ``understand_repo``
#: writes under ``episteme/`` (or ``out``) and nowhere else, but its ``repo_path`` may be a
#: URL, so it is not local-only the way ``sdlc_plan`` is.
PLAN_REMOTE = Tier(
    "plan", read_only=False, destructive=False, idempotent=True, open_world=True, scope=SCOPE_PLAN
)
#: Observing a run: reads Temporal state, changes nothing.
RUN_OBSERVE = Tier(
    "run", read_only=True, destructive=False, idempotent=True, open_world=True, scope=SCOPE_READ
)
#: An agent that only reads, on a model: ``audit_repo`` writes nothing, but it spends
#: tokens and no two runs are the same — read-only for the host, run scope for the token.
AUDIT = Tier("audit", read_only=True, destructive=False, idempotent=False, open_world=True, scope=SCOPE_RUN)
#: Driving a run: spends money, and with ``live``/``confirm`` writes where it cannot be
#: taken back. A rejected gate ends a run, which is why deciding one is destructive too.
RUN = Tier("run", read_only=False, destructive=True, idempotent=False, open_world=True, scope=SCOPE_RUN)
#: Plan-tier, but on a model: ``requirements_generate_options`` writes one change's ``design.md``
#: and spends a capped amount, and a second call appends more — so it is not idempotent (P6-d).
#: Shown at the plan level, but it spends, so the token needs ``spine:run`` as ``AUDIT``'s does: a
#: planning-only token could otherwise spend (SSPN-312).
PLAN_SPEND = Tier(
    "plan", read_only=False, destructive=False, idempotent=False, open_world=True, scope=SCOPE_RUN
)

#: Adoption levels: which tiers a host is shown, chosen by ``ORCHESTRATOR_MCP_LEVEL`` (or
#: ``orchestrator-mcp --level``). ``pkg`` is comprehension only — the code and docs graph —
#: ``plan`` adds plan-and-decide, ``build`` adds the run and audit tiers: every tool, the
#: list a host saw before levels existed. A filter on ``_TIER``, never a second
#: classification: re-tiering a tool moves it between levels. A tool outside the level is
#: not registered at all, so a host neither lists it nor can call it; on the HTTP transport
#: a token's scopes narrow what is left further. ``pkg`` is the default because a short
#: list is one the host model chooses from well, and because nothing it shows spends money.
LEVEL_ENV = "ORCHESTRATOR_MCP_LEVEL"
DEFAULT_LEVEL = "pkg"
LEVELS: dict[str, frozenset[str]] = {
    "pkg": frozenset({"comprehend"}),
    "plan": frozenset({"comprehend", "plan"}),
    "build": frozenset({"comprehend", "plan", "run", "audit"}),
}


def resolve_level(level: str | None = None) -> str:
    """The level to serve: ``level`` if given, else ``ORCHESTRATOR_MCP_LEVEL``, else ``pkg``.

    An unknown value is refused, never mapped to a default: ``bulid`` silently becoming
    ``pkg`` would hide the run tools from the one person who asked for all of them.
    """
    raw = level if level is not None else os.getenv(LEVEL_ENV, "")
    name = raw.strip().lower() or DEFAULT_LEVEL
    if name not in LEVELS:
        raise ValueError(f"unknown Spine MCP level {raw!r}: set {LEVEL_ENV} to one of {', '.join(LEVELS)}")
    return name


#: The level the server answering this call was built with — set around ``doctor`` by
#: ``_register_tools``. Unset when ``doctor`` is called directly, which then reads the env.
_SERVED_LEVEL: ContextVar[str | None] = ContextVar("spine_served_level", default=None)


def _level_report() -> dict[str, Any]:
    """``doctor``'s view of the level: which one, how many tools it shows, how to change it.
    A bad value is reported, not raised — ``doctor`` is what you call when something is wrong.

    The served level wins over the env: ``build_server(level="build")`` with the env at
    ``pkg`` serves every tool, and a ``doctor`` that said ``pkg`` would tell the host to raise
    a level it already has."""
    total = len(_TOOLS)
    try:
        name = _SERVED_LEVEL.get() or resolve_level()
    except ValueError as exc:
        return {"name": os.getenv(LEVEL_ENV, "").strip(), "tools": 0, "of": total, "hint": str(exc)}
    shown = sum(1 for fn in _TOOLS if _TIER[fn.__name__].name in LEVELS[name])
    raise_to = {
        "pkg": f"{LEVEL_ENV}=plan to add planning, {LEVEL_ENV}=build for every tool",
        "plan": f"{LEVEL_ENV}=build for every tool",
    }
    if name in raise_to:
        hint = (
            f"Shows {shown} of {total} tools. Set {raise_to[name]} "
            "(the list before levels existed), then restart the server."
        )
    else:
        hint = "Every tool is shown."
    return {"name": name, "tools": shown, "of": total, "hint": hint}


#: Every registered tool's tier, by function name. Keep it total: registration refuses a
#: tool that is missing here, and ``tests/plugin`` asserts the two stay in step.
_TIER: dict[str, Tier] = {
    "doctor": COMPREHEND_LOCAL,
    "ingest_preview": COMPREHEND,
    "pkg_grounding": COMPREHEND,
    "read_memory_bank": COMPREHEND,
    "map_repo": COMPREHEND,
    "blast_radius": COMPREHEND,
    "explain_symbol": COMPREHEND,
    "investigate": COMPREHEND,
    "search_graph": COMPREHEND,
    "localize": COMPREHEND,
    "regression_gaps": COMPREHEND,
    "file_insights": COMPREHEND,
    "root_cause": COMPREHEND,  # `use_llm` spends tokens; it still never changes code
    "pkg_joins": COMPREHEND_LOCAL,
    "sdlc_plan": PLAN,
    "sdlc_approve": PLAN,
    "sdlc_plan_document": COMPREHEND,
    "docs_for": COMPREHEND,
    "requirements_check": COMPREHEND,
    "requirements_answer": PLAN,  # edits one change's proposal.md; the same answer twice is the same file
    "requirements_options": COMPREHEND,
    "requirements_generate_options": PLAN_SPEND,  # one capped model call; appends to design.md
    "requirements_frame": PLAN,  # new changes under one OpenSpec root; a second call writes none
    "requirements_generate_capabilities": PLAN_SPEND,  # one capped call; appends to a framing's list
    "sdlc_feature": RUN,
    "sdlc_build": RUN,  # spends tokens; commits on a local branch, never pushes
    "sdlc_builds": RUN_OBSERVE,
    "sdlc_build_decide": RUN,  # a rejection ends a run
    "sdlc_start_run": RUN,
    "sdlc_run_status": RUN_OBSERVE,
    "sdlc_decide_gate": RUN,
    "sdlc_run_result": RUN_OBSERVE,
    "understand_repo": PLAN_REMOTE,
    "profile_repo": COMPREHEND,
    "design_change": COMPREHEND,  # `use_llm` spends tokens; it still never writes
    "sdlc_baseline": COMPREHEND,
    "sdlc_address_review": RUN,  # pushes to the PR branch
    "sdlc_complete": RUN,  # transitions a real tracker issue
    "sdlc_remediate": RUN,  # spends tokens; live opens PRs
    "audit_repo": AUDIT,
    "registry_runs": RUN_OBSERVE,
    "registry_approvals": RUN_OBSERVE,
    "registry_decide": RUN,  # a rejection ends a run
    "registry_trace": RUN_OBSERVE,
}


def tool_annotations(name: str) -> dict[str, bool]:
    """The MCP ``ToolAnnotations`` fields for a registered tool, as plain data.

    Plain so it is testable without the ``mcp`` extra; ``_register_tools`` wraps it in
    the SDK type. Raises ``KeyError`` for a tool with no tier — deliberately, so a new
    tool cannot reach a host with its cost unstated.
    """
    tier = _TIER[name]
    return {
        "read_only_hint": tier.read_only,
        "destructive_hint": tier.destructive,
        "idempotent_hint": tier.idempotent,
        "open_world_hint": tier.open_world,
    }


#: Every tool's arguments that name something on the server's disk, by kind (see
#: ``plugin.shared``). On a shared server each is checked against the admin's repository list
#: before the tool runs. Total, like ``_TIER``: a tool with a path-like parameter it does not
#: declare here does not register, so a tool added later cannot open a door the list misses.
_PATH_ARGS: dict[str, dict[str, str]] = {
    "audit_repo": {"repo_path": "repo"},
    "blast_radius": {"repo_path": "repo", "repos": "repos_file"},
    "design_change": {"repo_path": "repo"},
    "docs_for": {"repo_path": "repo", "repos": "repos_file"},
    "doctor": {},
    "explain_symbol": {"repo_path": "repo", "repos": "repos_file"},
    "file_insights": {"repo_path": "repo", "path": "repo_relative"},
    "ingest_preview": {"source": "source"},
    "investigate": {"repo_path": "repo", "repos": "repos_file"},
    "search_graph": {"repo_path": "repo"},
    "localize": {"repo_path": "repo", "repos": "repos_file"},
    "map_repo": {"repo_path": "repo"},
    "pkg_grounding": {"repo_path": "repo"},
    "pkg_joins": {"config": "repos_file"},
    "profile_repo": {"repo_path": "repo"},
    "read_memory_bank": {"repo_path": "repo"},
    "registry_approvals": {},
    "registry_decide": {},
    "registry_runs": {},
    "registry_trace": {},
    "regression_gaps": {"repo_path": "repo", "repos": "repos_file"},
    "requirements_answer": {"change_path": "inside"},
    "requirements_check": {"change_path": "inside", "repo_path": "repo_optional"},
    "requirements_options": {"change_path": "inside", "repo_path": "repo_optional"},
    "requirements_generate_options": {"change_path": "inside", "repo_path": "repo_optional"},
    "requirements_frame": {"openspec_root": "inside"},
    "requirements_generate_capabilities": {"openspec_root": "inside"},
    "root_cause": {"repo_path": "repo"},
    "sdlc_address_review": {"repo": "repo"},
    "sdlc_approve": {"repo_path": "repo"},
    "sdlc_plan_document": {"repo_path": "repo"},
    "sdlc_baseline": {"repo_path": "repo"},
    "sdlc_build": {"repo_path": "repo"},
    "sdlc_build_decide": {"repo_path": "repo"},
    "sdlc_builds": {"repo_path": "repo"},
    "sdlc_complete": {},
    "sdlc_decide_gate": {},
    "sdlc_feature": {"source": "source", "repo": "repo"},
    "sdlc_plan": {"repo_path": "repo", "source": "source"},
    "sdlc_remediate": {"report_path": "inside", "mappings_path": "inside", "repo": "repo"},
    "sdlc_run_result": {},
    "sdlc_run_status": {},
    "sdlc_start_run": {"source": "source"},
    "understand_repo": {"repo_path": "repo", "out": "inside"},
}

#: A parameter name that suggests a location. Matching it without a ``_PATH_ARGS`` entry stops
#: registration; a false match (``spec_text``) is declared nowhere because it does not match.
PATH_LIKE = re.compile(r"path|repo|config|source|file|dir|url|dest|target|(?:^|_)out(?:$|_)", re.IGNORECASE)


def path_like_parameters(fn: Callable[..., Any]) -> set[str]:
    """The parameters of ``fn`` whose names say they may point at the disk."""
    return {name for name in inspect.signature(fn).parameters if PATH_LIKE.search(name)}


def _path_args(fn: Callable[..., Any]) -> dict[str, str]:
    """``fn``'s declared path arguments; ``RuntimeError`` when the declaration misses one."""
    name = fn.__name__
    try:
        declared = _PATH_ARGS[name]
    except KeyError as exc:
        raise RuntimeError(
            f"tool {name!r} has no entry in _PATH_ARGS — say which arguments name a path"
        ) from exc
    missing = path_like_parameters(fn) - set(declared)
    if missing:
        raise RuntimeError(
            f"tool {name!r} has path-like parameter(s) {sorted(missing)} not declared in _PATH_ARGS — "
            "a shared server would not check them against its repository list"
        )
    return declared


def tool_scope(name: str) -> str:
    """The OAuth scope a bearer token needs to call ``name`` over HTTP. ``KeyError`` for a
    tool with no tier — the same refusal as ``tool_annotations``."""
    return _TIER[name].scope


def current_token() -> Any:
    """The verified bearer token the SDK put in its auth context for this request, or
    ``None`` — stdio, an unauthenticated loopback bind, or no ``mcp`` extra at all."""
    try:
        from mcp.server.auth.middleware.auth_context import get_access_token
    except ImportError:  # pragma: no cover - without the `mcp` extra nothing is served
        return None
    return get_access_token()


def _signed_in_person(token: Any) -> tuple[str, frozenset[str]] | None:
    """``(name to record, every name that is the same person)`` for a token that names a
    person — its email, else its subject — or ``None`` when it names nobody (no token too)."""
    from orchestrator.plugin.audit import principal_of

    principal = principal_of(token)
    names = [n for n in (principal["email"], principal["subject"]) if isinstance(n, str) and n]
    return (names[0], frozenset(names)) if names else None


def scope_denial(name: str, scope: str, token: Any = None) -> dict[str, Any] | None:
    """``None`` when the current caller may call ``name``; otherwise the error to return.

    The caller is the verified bearer token for this request (looked up when not given).
    No token — stdio, or an unauthenticated loopback bind — means no check.
    """
    token = token if token is not None else current_token()
    if token is None or scope in token.scopes:
        return None
    return {
        "error": f"{name} needs scope {scope!r}; this token has {sorted(token.scopes)}",
        "needs": scope,
        "has": sorted(token.scopes),
        "hint": "Ask for a token that carries the scope, or use a tier this token is allowed.",
    }


def _scoped(fn: Callable[..., Any], scope: str) -> Callable[..., Any]:
    """Wrap a tool so the scope guard runs before it. ``functools.wraps`` carries the
    signature, annotations and docstring across, which is what the SDK builds the input
    schema and description from — a guarded tool advertises exactly what the bare one did."""

    from orchestrator.plugin.outputs import OUTPUTS

    signature = inspect.signature(fn)

    @functools.wraps(fn)
    async def guarded(*args: Any, **kwargs: Any) -> Any:
        from orchestrator.plugin.audit import record_invocation

        token = current_token()
        denied = scope_denial(fn.__name__, scope, token)
        if denied is not None:
            # Every denial is recorded: a token probing above its tier is worth knowing about.
            await record_invocation(
                token=token,
                tool=fn.__name__,
                scope=scope,
                arguments=kwargs,
                outcome="denied",
                denied_scope=scope,
            )
            return denied
        refused = _repo_refusal(path_args, signature, args, kwargs)
        if refused is not None:
            argument = refused.pop("_argument", None)
            if token is not None:
                await record_invocation(
                    token=token,
                    tool=fn.__name__,
                    scope=scope,
                    arguments=kwargs,
                    outcome="refused",
                    refused_argument=argument,
                )
            return refused
        try:
            out = fn(*args, **kwargs)
            result = await out if inspect.isawaitable(out) else out
        except Exception:
            # The host gets an error; the audit must not get silence (B113).
            if token is not None:
                await record_invocation(
                    token=token, tool=fn.__name__, scope=scope, arguments=kwargs, outcome="error"
                )
            raise
        if token is not None:
            await record_invocation(
                token=token,
                tool=fn.__name__,
                scope=scope,
                arguments=kwargs,
                outcome=_outcome(result, out_type),
            )
        return result

    # The tool's declared output type rides on the registered function, so the SDK derives
    # an output schema from it and validates the result — while the tool itself keeps its
    # plain `dict` signature. A tool without a type does not register, like one without a tier.
    try:
        out_type = OUTPUTS[fn.__name__]
    except KeyError as exc:
        raise RuntimeError(
            f"tool {fn.__name__!r} has no output type in OUTPUTS — say what it returns"
        ) from exc
    path_args = _path_args(fn)  # read by `guarded` at call time
    guarded.__annotations__ = {**fn.__annotations__, "return": out_type}
    # The SDK takes the return type from `inspect.signature`, which follows `__wrapped__` to
    # the tool's own `dict[str, Any]` — so the wrapper carries an explicit signature.
    guarded.__signature__ = inspect.signature(fn).replace(return_annotation=out_type)  # type: ignore[attr-defined]
    return guarded


@functools.cache
def _output_adapter(out_type: type) -> Any:
    from pydantic import TypeAdapter

    return TypeAdapter(out_type)


def _outcome(result: Any, out_type: type) -> str:
    """``ok`` only for a result the host will receive. The SDK validates a result against the
    tool's declared type *after* the guard returns it, and a value the type refuses reaches
    the host as "Error executing tool" — recorded ``ok``, that crash read as a success (B113)."""
    from pydantic import ValidationError

    if isinstance(result, dict) and "error" in result:
        return "error"
    try:
        _output_adapter(out_type).validate_python(result)
    except ValidationError:
        return "error"
    return "ok"


def _repo_refusal(
    path_args: Mapping[str, str], signature: inspect.Signature, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> dict[str, Any] | None:
    """The refusal for a call that names something outside the admin's repository list, or
    ``None`` — always ``None`` without a list (a laptop). A list that cannot be read refuses
    everything: a shared server must not fall open because its admin file broke."""
    import logging

    from orchestrator.plugin.shared import current_allow_list, refusal, refused_argument

    try:
        allow = current_allow_list()
    except ValueError as exc:
        logging.getLogger("orchestrator.plugin.shared").error("plugin.shared.list_unusable: %s", exc)
        return {
            "error": "this server's repository list cannot be read, so it serves nothing until it is fixed",
            "hint": "Ask the server's admin; the server log says what is wrong with the list.",
            "_argument": "*",
        }
    if allow is None or not path_args:
        return None
    try:
        bound = signature.bind_partial(*args, **kwargs)
    except TypeError:
        return None  # the SDK reports a bad call itself
    bound.apply_defaults()
    message = refusal(allow, path_args, bound.arguments)
    if message is None:
        return None
    return {
        "error": message,
        "allowed": list(allow.keys),
        "hint": "Call the tool again with one of the listed repositories.",
        "_argument": refused_argument(allow, path_args, bound.arguments),
    }


def _import_server_class() -> Any:
    """The SDK's server class — ``MCPServer`` since v2 (was ``mcp.server.fastmcp.FastMCP``).

    It keeps the same surface this plugin uses: ``.tool()`` to register, ``.run()`` to
    serve. What moved is transport configuration — see :class:`HttpServer`.
    """
    try:
        from mcp.server import MCPServer
    except ImportError as exc:  # pragma: no cover - only without the extra
        raise RuntimeError(
            "The orchestrator MCP plugin needs the 'mcp' extra: pip install 'synaptixs-spine[mcp]'"
        ) from exc
    return MCPServer


def _register_tools(server: Any, level: str) -> Any:
    from mcp.types import ToolAnnotations

    shown = LEVELS[level]
    for fn in _TOOLS:
        # The tier check runs for every tool, shown or not: a level must not be a way
        # around the rule that nothing reaches a host with its cost unstated.
        try:
            hints = tool_annotations(fn.__name__)
        except KeyError as exc:
            raise RuntimeError(f"tool {fn.__name__!r} has no tier in _TIER — say what it can cost") from exc
        if _TIER[fn.__name__].name not in shown:
            continue
        fn = _with_walk_health(fn)
        if fn.__name__ == "doctor":
            fn = _reporting_level(fn, level)
        server.tool(
            annotations=ToolAnnotations(
                read_only_hint=hints["read_only_hint"],
                destructive_hint=hints["destructive_hint"],
                idempotent_hint=hints["idempotent_hint"],
                open_world_hint=hints["open_world_hint"],
            )
        )(_scoped(fn, tool_scope(fn.__name__)))
    return server


def _reporting_level(fn: Callable[..., Any], level: str) -> Callable[..., Any]:
    """``doctor`` as this server registers it: the same tool, run with the served level in
    ``_SERVED_LEVEL``. It wraps whatever ``fn`` is, so a wrapper already around it still runs."""

    @functools.wraps(fn)
    def bound(*args: Any, **kwargs: Any) -> Any:
        token = _SERVED_LEVEL.set(level)
        try:
            return fn(*args, **kwargs)
        finally:
            _SERVED_LEVEL.reset(token)

    return bound


def _register_prompts(server: Any, level: str) -> Any:
    """The skill's workflow as MCP prompts — ``plugin.prompts`` says why they live there.

    A prompt is offered only when the level shows every tool it walks through: a workflow
    whose last step is a tool the host cannot see is a prompt that ends in an error."""
    from orchestrator.plugin.prompts import _PROMPTS, PROMPT_TOOLS

    shown = {name for name, tier in _TIER.items() if tier.name in LEVELS[level]}
    for name, fn in _PROMPTS:
        if not set(PROMPT_TOOLS[name]) <= shown:
            continue
        first_line = (fn.__doc__ or "").strip().splitlines()[0] if fn.__doc__ else None
        server.prompt(name=name, description=first_line)(fn)
    return server


def _register_resources(server: Any) -> Any:
    """The committed bank, the build documents and the state report as MCP resources —
    ``plugin.resources`` says why they address the default repository."""
    from orchestrator.plugin.resources import _RESOURCES

    for spec in _RESOURCES:
        server.resource(spec.uri, name=spec.name, description=spec.description, mime_type="text/markdown")(
            spec.fn
        )
    return server


def _register_all(server: Any, level: str | None) -> Any:
    name = resolve_level(level)
    return _register_resources(_register_prompts(_register_tools(server, name), name))


def _check_repo_list() -> Any:
    """The admin's repository list, read at start so a broken one stops the server instead of
    refusing every call; ``None`` when none is set."""
    from orchestrator.plugin.shared import allow_list_from_env

    return allow_list_from_env()


def build_server(level: str | None = None) -> Any:
    """Build the FastMCP server with the orchestrator's plugin tools, prompts and
    resources registered — the tools and prompts of ``level`` (see ``LEVELS``; ``None``
    reads ``ORCHESTRATOR_MCP_LEVEL``, default ``pkg``).

    Stdio transport (Phase A): the local plugin a desktop host launches as a
    subprocess. For the remote HTTP transport see ``build_http_server``.
    """
    _check_repo_list()
    return _register_all(_import_server_class()("synaptixs-spine"), level)


@dataclass(frozen=True)
class HttpServer:
    """A built server plus the transport settings the SDK takes at run time.

    v1 accepted ``host``/``port``/``streamable_http_path``/``stateless_http`` on the
    constructor, so a built server was self-contained. v2 moved them to
    ``run_streamable_http_async``, so they have to travel with it.
    """

    server: Any
    transport: dict[str, Any]

    def run(self) -> None:
        self.server.run("streamable-http", **self.transport)


def _advertise_scopes(server: Any, auth_settings: Any, scopes: list[str]) -> None:
    """Make the server's protected-resource metadata list ``scopes``, not the floor.

    The SDK fills ``scopes_supported`` from ``AuthSettings.required_scopes``, the same list its
    middleware enforces, and mounts custom routes after its own, so a route of ours at the same
    path would never be reached. Instead the built app's metadata route is swapped for one the
    SDK's own factory makes with the advertised list. If the SDK stops serving that route the
    swap refuses: a server that silently advertised the floor would fail every Entra sign-in.
    """
    from urllib.parse import urlparse

    from mcp.server.auth.routes import build_resource_metadata_url, create_protected_resource_routes

    metadata_path = urlparse(str(build_resource_metadata_url(auth_settings.resource_server_url))).path
    replacement = create_protected_resource_routes(
        resource_url=auth_settings.resource_server_url,
        authorization_servers=[auth_settings.issuer_url],
        scopes_supported=scopes,
    )
    build = server.streamable_http_app

    def streamable_http_app(**kwargs: Any) -> Any:
        app = build(**kwargs)
        routes = app.router.routes
        for i, route in enumerate(routes):
            if getattr(route, "path", None) == metadata_path:
                routes[i : i + 1] = replacement
                return app
        raise RuntimeError(f"the SDK no longer serves {metadata_path}; cannot advertise {scopes}")

    server.streamable_http_app = streamable_http_app


def build_http_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8080,
    path: str = "/mcp",
    stateless: bool = False,
    allow_unauthenticated: bool = False,
    level: str | None = None,
    allow_any_repo: bool = False,
) -> HttpServer:
    """Build the FastMCP server for the remote ``streamable-http`` transport (Phase C).

    Auth is derived from env (``orchestrator.plugin.auth.build_auth_from_env``):
    a verified bearer token (OAuth introspection or a static secret). Binding a
    non-loopback host **without** auth is refused unless ``allow_unauthenticated``
    is set — a public, unauthenticated SDLC control plane is never a default.
    ``level`` is the same ceiling as on stdio; a token's scopes narrow it per call.

    A non-loopback bind also needs the admin's repository list (``ORCHESTRATOR_MCP_REPOS``,
    see ``plugin.shared``) unless ``allow_any_repo`` is set: a server other people reach must
    not map whatever directory a caller names.

    ``ORCHESTRATOR_MCP_ADVERTISED_SCOPES`` renames the scope the metadata advertises (Entra
    needs ``<App ID URI>/Spine.Access``) without changing the floor the server requires. It
    needs ``ORCHESTRATOR_MCP_RESOURCE_URL``, which is what serves that metadata; set without
    it, the server refuses to start rather than ignore it.
    """
    from orchestrator.plugin.auth import advertised_scopes_from_env, build_auth_from_env

    server_cls = _import_server_class()
    auth_settings, verifier = build_auth_from_env()

    is_loopback = host in ("127.0.0.1", "localhost", "::1")
    if auth_settings is None and not is_loopback and not allow_unauthenticated:
        raise RuntimeError(
            f"Refusing to serve on {host!r} without auth. Configure a bearer token "
            "(ORCHESTRATOR_MCP_TOKEN or ORCHESTRATOR_MCP_INTROSPECTION_URL), bind to "
            "127.0.0.1, or pass --allow-unauthenticated for a trusted private network."
        )
    allow_list = _check_repo_list()
    if allow_list is None and not is_loopback and not allow_any_repo:
        raise RuntimeError(
            f"Refusing to serve on {host!r} without a repository list. Set ORCHESTRATOR_MCP_REPOS to "
            "a repos.yaml naming the checkouts this server may read, bind to 127.0.0.1, or pass "
            "--allow-any-repo for a server only you use."
        )

    # SDK v2 takes transport settings at *run* time, not on the constructor — only auth
    # stays on the server object. Carrying them together keeps the binding rule enforced
    # here (where the refusal above lives) rather than at the call site.
    server = server_cls("synaptixs-spine", auth=auth_settings, token_verifier=verifier)
    advertised = advertised_scopes_from_env()
    if advertised:
        if auth_settings is None or not auth_settings.resource_server_url:
            # No resource URL, no protected-resource metadata: the setting would do nothing,
            # and every Entra sign-in would fail with AADSTS9010010 and no hint why.
            raise RuntimeError(
                "ORCHESTRATOR_MCP_ADVERTISED_SCOPES is set, but there is no protected-resource "
                "metadata to advertise it in. Set ORCHESTRATOR_MCP_RESOURCE_URL to this server's "
                "public MCP URL (for Entra, the App ID URI), or unset ADVERTISED_SCOPES."
            )
        _advertise_scopes(server, auth_settings, advertised)
    return HttpServer(
        server=_register_all(server, level),
        transport={
            "host": host,
            "port": port,
            "streamable_http_path": path,
            "stateless_http": stateless,
        },
    )


__all__ = [
    "audit_repo",
    "blast_radius",
    "build_http_server",
    "build_server",
    "DEFAULT_LEVEL",
    "design_change",
    "docs_for",
    "doctor",
    "explain_symbol",
    "file_insights",
    "HttpServer",
    "ingest_preview",
    "investigate",
    "LEVEL_ENV",
    "LEVELS",
    "localize",
    "map_repo",
    "pkg_grounding",
    "pkg_joins",
    "profile_repo",
    "read_memory_bank",
    "registry_approvals",
    "registry_decide",
    "registry_runs",
    "registry_trace",
    "regression_gaps",
    "requirements_answer",
    "requirements_check",
    "requirements_frame",
    "requirements_generate_capabilities",
    "requirements_generate_options",
    "requirements_options",
    "resolve_level",
    "root_cause",
    "scope_denial",
    "sdlc_address_review",
    "sdlc_approve",
    "sdlc_baseline",
    "sdlc_build",
    "sdlc_build_decide",
    "sdlc_builds",
    "sdlc_complete",
    "sdlc_decide_gate",
    "sdlc_feature",
    "sdlc_plan",
    "sdlc_plan_document",
    "sdlc_remediate",
    "sdlc_run_result",
    "sdlc_run_status",
    "sdlc_start_run",
    "search_graph",
    "Tier",
    "tool_annotations",
    "tool_scope",
    "understand_repo",
]
