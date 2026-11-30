"""Feature/Issue design milestone (M2): spec × knowledge graph → a grounded design.

For each issue, consumes the M1 comprehension artifacts (the module-level
knowledge-graph overview + the memory bank) and the spec, and produces a
**design** — approach, files to edit and to read, interfaces, data changes, risks, test
strategy — anchored to the repo's real structure. An LLM writes it when one is
configured; otherwise a deterministic heuristic design is produced from the graph
+ acceptance criteria. Persisted under ``run/<sdlc_id>/feature/<issue_key>/``.
"""

from __future__ import annotations

import contextlib
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from orchestrator.runtime import ArtifactStore
from orchestrator.sdlc.scope import READ_HEADING

if TYPE_CHECKING:
    from orchestrator.pkg import FactStore
    from orchestrator.pkg.hybrid import HybridRetriever


def _key(run_id: str, issue_key: str, name: str) -> str:
    return f"run/{run_id}/feature/{issue_key}/{name}"


async def _load_context(comprehension: dict[str, Any], store: ArtifactStore) -> dict[str, Any]:
    """The structural + conventional context from the M1 comprehension artifacts."""
    arts = (comprehension or {}).get("artifacts")
    ctx: dict[str, Any] = {"overview": None, "memory_bank": {}}
    if not isinstance(arts, dict):
        return ctx
    ov_key = arts.get("graph-overview.json")
    if ov_key:
        with contextlib.suppress(Exception):  # best-effort; design degrades without it
            ctx["overview"] = json.loads((await store.get_bytes(str(ov_key))).decode("utf-8"))
    for name in ("domain-model.md", "tech-context.md", "conventions.md"):
        k = arts.get(f"memory-bank/{name}")
        if k:
            with contextlib.suppress(Exception):
                ctx["memory_bank"][name] = (await store.get_bytes(str(k))).decode("utf-8")
    return ctx


def _stated_paths(spec: dict[str, Any], root: Path | None = None) -> list[str]:
    """Paths the spec *states*, which outrank paths inferred from its words.

    ``_landing_files`` matches the ticket's language against the graph. A ticket about "the
    registry API" whose criteria name
    ``src/orchestrator/cli.py`` therefore came back proposing the registry *server* modules
    — the wrong side of the wire — while the file the spec named twice was absent. Codegen
    is then handed a design that contradicts its own spec, and on SSPN-49 it submitted
    nothing at all rather than choose between them.

    The criteria and technical notes are where a spec says which file it means, so they are
    read here for the same reason ``codegen._paths_from`` reads them. A stated path that
    resolves to no existing file (as written, or by its one package-relative location) is
    dropped: naming a file to create is a job for the approach, not for a list of files to open.

    Any source suffix, either separator, and a bare basename — ``EBSOrderApiClient.cs`` with
    no directory is how NSS-1231 wrote it, and it resolves to its one location under ``root``
    (two locations is a guess and is dropped). Until it did, this lever was Python-only, and
    on a .NET repository the design fell through to the keyword guess however precisely the
    ticket had named its file. Without a ``root`` paths are taken as written.
    """
    from orchestrator.sdlc.source_paths import basename_index, named_paths, resolve

    out: list[str] = []
    index: dict[str, list[str]] | None = None
    for rel in named_paths(_query_text(spec, title=False)):
        if root is not None and index is None and not (root / rel).is_file():
            index = basename_index(root)  # one walk for every name not found as written, not one each
        resolved = resolve(rel, root, index=index) if root is not None else rel
        if resolved and resolved not in out:
            out.append(resolved)
    return out


#: A dotted name as tickets write one — ``orchestrator.codereview.verifiers``, optionally followed
#: by a word (``the orchestrator.pkg docs module``). The lookbehind keeps it off path fragments.
_DOTTED_RE = re.compile(r"(?<![\w./\\])([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+)(?=(?:\s+([A-Za-z_]\w*)(?![\w.]))?)")


def _stated_modules(spec: dict[str, Any], store: FactStore | None) -> list[str]:
    """The files of the modules a spec names by dotted name, read from the graph.

    ``_stated_paths`` sees file paths only, so a ticket saying "reuse the helpers from
    orchestrator.codereview.verifiers" stated nothing, and the design fell back to matching its
    words — five unrelated files that GPT models then edited (B44). The graph already holds
    every module with its file; this is a lookup, not a guess.

    A symbol path resolves to the module that defines it (``…verifiers.Finding`` → ``verifiers``).
    A package followed by a word resolves to the child module of that name when there is one
    (``orchestrator.pkg docs`` → ``pkg/docs.py``); otherwise to the package itself. A name the
    graph does not hold is dropped — prose like ``e.g.`` never becomes a file, and a module the
    ticket wants created never becomes its parent package. Python only (see below).
    """
    if store is None:
        return []
    from orchestrator.pkg.facts import NodeKind

    # Python only: a Java/C#/Kotlin/PHP package is one Module node shared by every file in it,
    # and its provenance is whichever file the extractor met first — not the one a ticket means.
    modules = {
        n.name: n.provenance.file
        for n in store.nodes
        if n.kind is NodeKind.MODULE
        and n.language == "python"
        and not n.external
        and n.provenance is not None
        and n.provenance.file
    }
    ids = {n.id for n in store.nodes}
    out: list[str] = []
    for match in _DOTTED_RE.finditer(_query_text(spec, title=False)):
        dotted, word = match.group(1), match.group(2)
        parts = dotted.split(".")
        # The longest module prefix only — never a shorter one: `orchestrator.core.llm.TokenLedger`
        # walked past `core.llm` to `orchestrator.core` and sent a new module there (B44 P4).
        k = next((k for k in range(len(parts), 1, -1) if ".".join(parts[:k]) in modules), 0)
        if not k:
            continue
        name = ".".join(parts[:k])
        if k < len(parts):
            # What follows the module must be something it holds: a symbol it defines, or a class
            # name (`TokenLedger` is re-exported by `orchestrator.core.llm`, defined elsewhere). A
            # lower-case name the module lacks (`orchestrator.sdlc.new_mod`) is a module to create,
            # and resolving it to the package would say "the change lives here" about the wrong file.
            following = parts[k]
            if f"py:{name}.{following}" not in ids and not following[:1].isupper():
                continue
        found = modules[name]
        child = f"{name}.{word}" if word else ""
        if name == dotted and found.endswith("__init__.py") and child in modules:
            found = modules[child]
        if found not in out:
            out.append(found)
    return out


def _query_text(spec: dict[str, Any], *, title: bool = True) -> str:
    """Every field of a spec that can carry an identifier, as one string to search with.

    ``summary`` is the spec writer's paraphrase; ``description``/``scope`` are the intent's,
    under the extractor's verbatim rule; ``technical_notes`` carries whatever the source named
    and the paraphrase dropped; the criteria are the contract. Searching the paraphrase alone
    is how NSS-1231 proposed three database models for an OAuth2 change: the summary had
    invented "system", and the file the ticket named was in a field nothing read.
    """
    parts = [str(spec.get("title") or "")] if title else []
    parts += [
        str(spec.get("summary") or ""),
        str(spec.get("description") or ""),
        str(spec.get("scope") or ""),
        str(spec.get("technical_notes") or ""),
        *[str(a) for a in (spec.get("acceptance_criteria") or [])],
        *[str(a) for a in (spec.get("reproduction") or [])],
    ]
    return " ".join(p for p in parts if p)


def _landing_files(
    spec: dict[str, Any],
    store: FactStore | None,
    root: Path | None = None,
    hybrid: HybridRetriever | None = None,
) -> list[str]:
    """The files the ticket lands in, weak hits dropped. See :func:`_landing_state`."""
    return _landing_state(spec, store, root, hybrid)[0]


def _landing_state(
    spec: dict[str, Any],
    store: FactStore | None,
    root: Path | None = None,
    hybrid: HybridRetriever | None = None,
) -> tuple[list[str], bool]:
    """Where this *ticket* lands, from the same reading `investigate` does.

    The previous heuristic listed the overview's biggest modules, which is a fact about the
    repo rather than about the ticket: a request to add a CLI flag came back as "touch
    registry/db/models.py, sdlc/testenv.py, sdlc/codegen.py". Plausible-looking and wrong is
    the worst thing a design can be, and once the design is carried into codegen it is an
    instruction to edit the wrong files.

    Reusing the investigation keeps the two stages agreeing with each other instead of
    contradicting each other — they now answer "where does this land" the same way, because
    it is the same code answering.
    """
    if store is None:
        return [], False
    from orchestrator.sdlc.investigate import build_investigation

    investigation = build_investigation(
        str(spec.get("title", "")),
        _query_text(spec, title=False),
        store=store,
        max_symbols=8,
        root=root,
        stage="design",
        hybrid=hybrid,
    )
    files: list[str] = []
    for landing in investigation.landing:
        # The floor. A hit on one shared word is a reason to look, not a file to edit; five of
        # them was NSS-1231's whole design. Dropped here, an all-weak ticket falls through to
        # "no files are proposed" — the honest answer, and one this function's caller already
        # knew how to give.
        if landing.weak:
            continue
        path = landing.where.split(":", 1)[0]
        if path and path not in files:
            files.append(path)
    all_weak = bool(investigation.landing) and all(land.weak for land in investigation.landing)
    return files[:5], all_weak


def _overview_files(spec: dict[str, Any], overview: dict[str, Any] | None) -> list[str]:
    """Ticket words matched against module and symbol names, for callers with no graph.

    The SDLC activity path carries a persisted overview, not a ``FactStore``. Matching the
    ticket's own words against what the overview names is weaker than the graph reading, but
    it is still *about the ticket* — where ranking modules by size was only ever about the
    repo. A module nothing in the ticket mentions is not proposed at all.
    """
    modules = (overview or {}).get("modules") or []
    if not modules:
        return []
    text = _query_text(spec).lower()
    tokens = {t for t in re.split(r"[^a-z0-9]+", text) if len(t) > 3}
    if not tokens:
        return []

    symbols_by_module: dict[str, list[str]] = {}
    for sym in (overview or {}).get("top_symbols") or []:
        symbols_by_module.setdefault(str(sym.get("module", "")), []).append(str(sym.get("name", "")).lower())

    scored: list[tuple[int, str]] = []
    for module in modules:
        name = str(module.get("module", ""))
        haystack = {*re.split(r"[^a-z0-9]+", name.lower()), *symbols_by_module.get(name, [])}
        hits = len(tokens & haystack)
        if hits:
            scored.append((hits, name))
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    return [name for _, name in scored[:5]]


def plan_test_strategy(spec: dict[str, Any], *, criteria_from_prose: bool = False) -> str:
    """The heuristic's test strategy, which never ends on a bare colon.

    It listed ``acceptance_criteria`` only, so a ticket whose criteria were all *proposed* by
    the spec writer read "Add tests covering each acceptance criterion: " and stopped (NSS-1231,
    NSS-1243).

    ``criteria_from_prose``: the ticket has no acceptance-criteria section, so the filed criteria are
    sentences intake lifted from its prose (B166 — "So the containment sentence is false." became a
    test). The proposed Given/When/Then are then the better basis, under "confirm first". Only the
    plan can tell (it has the ticket text); with nothing proposed the filed ones stay.
    """
    stated = [str(a) for a in (spec.get("acceptance_criteria") or [])]
    proposed = [
        str(p.get("criterion") or p.get("text") or "") if isinstance(p, dict) else str(p)
        for p in (spec.get("proposed_criteria") or [])
    ]
    proposed = [p for p in proposed if p]
    if stated and criteria_from_prose and proposed:
        return (
            "The ticket has no acceptance-criteria section Spine recognises, so the filed criteria are "
            "not known to be criteria it stated; add tests for the ones the spec writer proposed — "
            "confirm them first: " + "; ".join(proposed[:6])
        )
    if stated:
        return "Add tests covering each acceptance criterion: " + "; ".join(stated[:6])
    if proposed:
        return (
            "The ticket states no criteria; add tests for the ones the spec writer proposed — "
            "confirm them first: " + "; ".join(proposed[:6])
        )
    return "The ticket states no criteria and none were proposed — derive the tests from the requirement."


def template_approach(title: Any) -> str:
    """The fallback design's fixed approach sentence — the one §12 caps on (D5, B176).

    One definition, so the document can tell "the heuristic said nothing specific" from a written
    approach without matching prose it does not own.
    """
    return f"Implement '{title}' following the repo's existing structure and conventions."


#: Words that make a ticket UI work (D6). Read from the ticket's own words, never from file paths.
#: ``loader``, ``placeholder`` and a bare ``screens`` were dropped: "the config loader", "SQL placeholders"
#: and "screens applicants" are backend wording (review of #701). A screen counts as a noun only — after
#: an article, a preposition or a screen's name.
_UI_WORDS = re.compile(
    r"\b(spinners?|buttons?|modals?|dialogs?|loading (?:indicators?|states?|spinners?)|"
    r"tooltips?|toasts?|dropdowns?|checkbox(?:es)?|navbar|sidebar)\b"
    r"|\b(?:the|this|that|a|each|every|on|sign-?in|sign-?up|log-?in|login|home|settings|details?|profile|"
    r"checkout|onboarding|splash|error|loading|main|welcome) screens?\b",
    re.IGNORECASE,
)


def ui_kind_ticket(text: str) -> bool:
    """Does the ticket read as UI work, by its words (spinner, screen, button, modal, …)? D6."""
    return bool(_UI_WORDS.search(text) or re.search(r"\bUI\b", text))


def _fallback_design(
    spec: dict[str, Any],
    overview: dict[str, Any] | None,
    store: FactStore | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    # What the spec *says* first; then the graph reading; then the overview's names; nothing
    # at all rather than a guess. A path the ticket names is not a heuristic — inferring
    # around it is how a design ends up contradicting the spec it was built from.
    stated = _stated_paths(spec, root)
    # A module the ticket names by its dotted name says where the change lives as surely as a
    # path does. Missing it sent three benchmark tickets to the keyword guess (B44).
    modules = [m for m in _stated_modules(spec, store) if m not in stated]
    kind = str(spec.get("kind") or "").strip().lower()
    landed, all_weak = _landing_state(spec, store, root)
    # An all-weak reading is an answer — "this does not localize" — not a miss to paper over
    # with the overview's own keyword guess, which has no floor at all.
    guess = landed or ([] if all_weak else _overview_files(spec, overview))
    reads: list[str] = []
    if kind == "create":
        # A create ticket adds code. What it names is what it reuses, and what its words match
        # is context: listing either as files to change is how GPT models came to give every
        # listed file a justifying edit (B44). Only a stated path stays an edit target.
        files = list(stated)
        reads = [m for m in (modules or ([] if stated else guess)) if m not in files]
    elif stated:
        files = stated + modules
    elif modules:
        # No production spec says whether it creates or edits (`FeatureSpec` has no kind), so a
        # named module is an edit target here — a bug ticket naming `orchestrator.pkg.docs` is
        # naming the file to fix. The word matches stay beside it: a module named in passing
        # must not replace the file the ticket actually lands in.
        files = modules + [g for g in guess if g not in modules]
    else:
        files = guess
    # Which reading produced the list, for the build document's §12 and for the edit scope. The
    # brief is the same `build_investigation` call, so a design that took its files from
    # `landed` agrees with the brief by construction — and NSS-1231 scored "4 of 4" on that
    # agreement while naming four unrelated files. Only a stated path or a model's design can
    # *independently* agree with the brief. "module" is named by the ticket but resolved by the
    # graph, so it is never treated as sure enough to enforce (``scope.EditScope``).
    listed = files or reads
    origin = (
        "stated"
        if stated
        else "module"
        if modules
        else "landing"
        if landed
        else "overview"
        if listed
        else "none"
    )
    # Say which it is. A consumer — a human reading design.md, or the codegen prompt now
    # carrying it — has to be able to tell a grounded reading from a shrug.
    risks = ["Heuristic design (no LLM) — confirm the affected files before building."]
    if stated:
        # Worth saying which reading produced the list: a reader who knows these paths came
        # from the ticket itself does not need to second-guess them the way a keyword match
        # deserves to be second-guessed.
        risks = ["Files taken from the paths this ticket names, not inferred from its words."]
    elif modules:
        risks = ["Files taken from the modules this ticket names, resolved through the graph."]
    elif reads:
        risks = [
            "Heuristic design (no LLM): this ticket creates code, so the files its words match are "
            "listed to read, not to change."
        ]
    if not listed and all_weak:
        risks = [
            "Heuristic design (no LLM): every symbol matching this ticket's words rests only on "
            "words other files use too, so no files are proposed. Name the file, class or endpoint "
            "involved rather than trusting this list."
        ]
    elif not listed:
        risks = [
            "Heuristic design (no LLM) and nothing in the graph matched this ticket's words, "
            "so no files are proposed. Locate the change before building rather than trusting "
            "this list."
        ]
    title = spec.get("title", "the feature")
    approach = template_approach(title)
    if kind == "create" and modules:
        # No file and no package: codegen reads paths out of this section, and a package inferred
        # from the first reuse module is a placement the ticket never gave (it sent one to the
        # wrong package, B44 P4). Where the new module goes is the grounding's call.
        approach = (
            f"Create a new module for '{title}', reusing what the ticket names from the files listed "
            "to read, without changing them."
        )
    return {
        "approach": approach,
        # Edit targets only (B44). The key keeps its name: seven consumers and every stored
        # design read it.
        "files_to_touch": files,
        "files_to_read": reads,
        "interfaces": [],
        "data_changes": [],
        "risks": risks,
        "test_strategy": plan_test_strategy(spec),
        "grounded": bool(listed),
        "llm": False,
        "files_origin": origin,
    }


def gate_file_set(
    spec: dict[str, Any],
    *,
    store: FactStore | None,
    root: Path | None,
    overview: dict[str, Any] | None = None,
) -> tuple[str, ...]:
    """The files the design will propose, for the validity gate's context-budget check (SSPN-231).

    Codegen is shown the design's files, and in the autorun path the design is deterministic
    (`_stage_design` passes ``llm=None`` unless ``SDLC_MODEL_DESIGN`` is on, so `produce_design`
    takes `_fallback_design`). The gate
    runs just before that stage with the same spec, graph and root, so it can ask the same
    function and weigh exactly what codegen will be shown, instead of estimating it from the
    ranked landing rows (`landings.design_file_set`). The estimate counted files the fix does not
    need and never counted a path the ticket names; on 40 fresh benchmark runs it parked five
    tickets at 1.5x-2.6x the budget, four of them for files outside the design.

    Exact only while the design is deterministic. A model-written design (`produce_design` with
    an ``llm``; autorun with ``SDLC_MODEL_DESIGN=1``) can add files, and then this weighs the rules'
    files only — what SSPN-442's stage 1 measured (decision N2), not what codegen is finally shown.
    ``overview`` matters only to the last-resort keyword guess `_fallback_design` makes when nothing
    localizes.
    """
    design = _fallback_design(spec, overview, store, root)
    return tuple(str(f) for f in (design.get("files_to_touch") or []))


def _evidence_dict(evidence: Any) -> dict[str, Any]:
    """Research as the prompt reads it: an ``Evidence``, its ``to_dict`` form, or nothing."""
    if evidence is None:
        return {}
    if isinstance(evidence, dict):
        return evidence
    from orchestrator.sdlc.evidence import to_dict

    return to_dict(evidence)


async def _llm_design(
    spec: dict[str, Any],
    *,
    rules: dict[str, Any],
    evidence: Any,
    root: Path | str | None,
    llm: Any,
    memory_bank: dict[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The model writes the design from research and code (SSPN-442; see `model_design`).

    Returns ``(design, record)``. On any failure the design is ``rules`` itself and the record says why;
    the one exception it lets through is ``BudgetExceededError``, which belongs to the run. The record
    has the shape stage 1 wrote as ``md-design.json`` — the rules' files, the prompt's shortlist, size
    and sha256, the model, its raw reply, the change to the file list and the outcome.

    This replaced a prompt that saw only the repository's structure and the bank's conventions, never research
    or code — the variant 3.20.0 measured and declined (`docs/specs/design-promotion-ab-results.md`).
    """
    from orchestrator.core.llm.client import Message
    from orchestrator.sdlc import model_design
    from orchestrator.sdlc.codegen import _loads_json_object, resolve_codegen_model

    record: dict[str, Any] = {
        "rules": {k: rules.get(k) for k in ("files_to_touch", "files_origin", "approach")}
    }
    try:
        model = resolve_codegen_model()
        if not model:
            raise RuntimeError("no model configured (set SDLC_CODEGEN_MODEL or ORCHESTRATOR_INTAKE_MODEL)")
        repo = Path(root) if root is not None else None
        conventions = "\n\n".join(f"## {n}\n{c[:1500]}" for n, c in (memory_bank or {}).items())
        prompt, meta = model_design.build_prompt(
            spec, _evidence_dict(evidence), rules, repo, conventions=conventions
        )
        record.update(meta=meta, model=model)
        result = await llm.complete(
            [Message(role="system", content=model_design.SYSTEM), Message(role="user", content=prompt)],
            model=model,
            json_object=True,
            temperature=0.2,
        )
        record["raw"] = result.text
        # `_loads_json_object` rather than `json.loads`: models answer inside a markdown fence or after a
        # sentence, and strict parsing once made this path fail silently on its first real call.
        data = _loads_json_object(result.text)
        if data is None:
            raise ValueError("the design model returned no parseable JSON object")
        design, change = model_design.merge(rules, data, repo)
    except Exception as exc:  # noqa: BLE001 — any failure is the rules design, never a blocked run
        from orchestrator.core.llm import BudgetExceededError

        if isinstance(exc, BudgetExceededError):
            # The run's cap refused the call. That is the run's to decide (autorun parks, as it does
            # when intake spends the cap), not a model failure to paper over with the rules design.
            raise
        record.update(outcome="fallback to rules design", error=f"{type(exc).__name__}: {exc}"[:500])
        return rules, record
    record.update(change=change, outcome="model design used")
    return design, record


def render_design_md(spec: dict[str, Any], design: dict[str, Any]) -> str:
    from orchestrator.sdlc import brief
    from orchestrator.sdlc.impact import render_md as _render_blast

    def _list(title: str, items: list[str]) -> str:
        if not items:
            return ""
        body = "\n".join(f"- {i}" for i in items)
        return f"\n## {title}\n{body}\n"

    # The shared provenance vocabulary rather than this module's own prose. A design is the
    # JUDGEMENT-tier document in this family — it is an argument about what to build — and
    # whether a model or the heuristic produced that argument is the single most useful fact
    # about it. "LLM-generated" and "derived · model" said the same thing in two dialects.
    origin = brief.MODEL if design.get("llm") else brief.DETERMINISTIC
    return (
        f"# Design — {spec.get('title', 'feature')}\n\n"
        f"_{origin}, grounded in the knowledge graph: {design.get('grounded')}_\n\n"
        f"## Approach\n{design.get('approach', '')}\n"
        # "Files to edit", not "to touch": GPT models read "touch" as an instruction and gave
        # every listed file a justifying edit (B44). Reference files are listed apart, and say so.
        + _list("Files to edit", design.get("files_to_touch") or [])
        + _list(READ_HEADING, design.get("files_to_read") or [])
        + _list("Interfaces", design.get("interfaces") or [])
        + _list("Data changes", design.get("data_changes") or [])
        + _list("Risks", design.get("risks") or [])
        + f"\n## Test strategy\n{design.get('test_strategy', '')}\n"
        + _render_blast(design.get("blast_radius") or {})
    )


async def produce_design(
    spec: dict[str, Any],
    *,
    overview: dict[str, Any] | None,
    memory_bank: dict[str, str] | None = None,
    store: FactStore | None = None,
    llm: Any = None,
    root: Path | None = None,
    blast_radius: dict[str, Any] | None = None,
    evidence: Any = None,
    model_record: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Produce a grounded design dict for one spec — the pure core, no I/O.

    ``root`` is the repo the design is for. It is used only to drop a path the spec names
    that does not exist — naming a file to *create* belongs in the approach, not in a list
    of files to open. Without it, stated paths are taken as written.

    The rules design (`_fallback_design`) is built first, always. With ``llm`` a model then writes the
    design from research and code (`_llm_design`, SSPN-442): ``evidence`` is research's result (an
    ``Evidence`` or its dict); without it, and with a ``store``, research runs here first. The model may add
    files and drop a rules file only with a reason; any failure returns the rules design. ``model_record``,
    when given, receives the record of what was asked and what came back. Without ``llm`` nothing reaches a
    model and the result is the rules design, byte for byte.

    **``blast_radius`` is supplied, not computed — that is defect 2 of
    ``docs/specs/graphir-sdlc-workflow.md``.** This function used to call
    ``impact.blast_radius`` on its own ``files_to_touch``, so the impact analysis described the
    files the design *guessed at*. When the guess was wrong the result was a faithful analysis
    of a fiction, and it read as verification. Phase 1 computes the real one in ``Evidence``,
    keyed off where the ticket lands; Phase 2a passes it in here. The fallback path — computing
    it from ``files_to_touch`` when no caller supplies one — is retained **only** for callers
    that have no Evidence (the standalone `design` CLI command); every SDLC run supplies it.
    """
    # The rules design first, always: it is the shortlist's first source and the floor any failure returns to.
    design = _fallback_design(spec, overview, store, root)
    if llm is not None:
        # B3: research before the model, so it always reads what search found. Autorun hands its Evidence in;
        # the entry points that have not researched (`design --llm`, MCP) run the same tool-only pass here.
        if evidence is None and store is not None:
            from orchestrator.sdlc import evidence as _evidence

            with contextlib.suppress(Exception):  # no research is a thinner prompt, not a failed design
                evidence = await _evidence.build_evidence(
                    str(spec.get("title") or ""), str(spec.get("summary") or ""), store=store, root=root
                )
        design, record = await _llm_design(
            spec, rules=design, evidence=evidence, root=root, llm=llm, memory_bank=memory_bank
        )
        if model_record is not None:
            model_record.append(record)
    if blast_radius is not None:
        design["blast_radius"] = dict(blast_radius)
    elif store is not None:
        with contextlib.suppress(Exception):  # impact is an annotation; never fail the design
            from orchestrator.sdlc.impact import blast_radius as _compute
            from orchestrator.sdlc.impact import to_dict

            design["blast_radius"] = to_dict(_compute(store, design.get("files_to_touch") or []))
    return design


async def design_feature(
    spec: dict[str, Any],
    *,
    comprehension: dict[str, Any],
    artifact_store: ArtifactStore,
    run_id: str,
    issue_key: str,
    llm: Any = None,
    store: FactStore | None = None,
) -> dict[str, Any]:
    """Produce + persist a grounded design for one issue; return a summary + refs."""
    ctx = await _load_context(comprehension, artifact_store)
    design = await produce_design(
        spec, overview=ctx["overview"], memory_bank=ctx["memory_bank"], store=store, llm=llm
    )

    artifacts: dict[str, str] = {}

    async def _put(name: str, data: bytes, content_type: str) -> None:
        k = _key(run_id, issue_key, name)
        await artifact_store.put_bytes(k, data, content_type)
        artifacts[name] = k

    await _put(
        "design.json", json.dumps(design, default=str, ensure_ascii=False).encode("utf-8"), "application/json"
    )
    await _put("design.md", render_design_md(spec, design).encode("utf-8"), "text/markdown")
    return {
        "issue_key": issue_key,
        "summary": design.get("approach", ""),
        "files_to_touch": design.get("files_to_touch") or [],
        "unverified_references": (design.get("blast_radius") or {}).get("unverified_references") or [],
        "llm": design.get("llm", False),
        "design": design,
        "artifacts": artifacts,
    }


def design_bank(repo: Path | str) -> dict[str, str]:
    """The committed ``episteme/`` pages a design draws conventions and domain context from,
    when present — ``domain-model``, ``tech-context``, ``conventions``. Empty when there is
    no bank; never raises. One reader, shared by ``orchestrator design`` and the plugin's
    ``design_change``, so the two cannot drift on which pages count."""
    import contextlib

    from orchestrator.knowledge.access import bank_read_root, inside_root
    from orchestrator.knowledge.understand import existing_bank_dir

    out: dict[str, str] = {}
    with contextlib.suppress(Exception):
        bank = existing_bank_dir(repo)
        for name in ("domain-model.md", "tech-context.md", "conventions.md"):
            page = bank / name
            if page.exists() and inside_root(page, bank_read_root(repo)):
                out[name] = page.read_text(encoding="utf-8")
    return out


__all__ = ["design_bank", "design_feature", "plan_test_strategy", "produce_design", "render_design_md"]
