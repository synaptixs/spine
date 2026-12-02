"""The build document renders the shape the record specifies, and says what it lacks."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from orchestrator.sdlc.builddoc import (
    _criteria_block,
    _mermaid_blast,
    build_plan,
    persist,
    plan_dir,
    render_build_md,
)

# The twelve titles of docs/specs/build-document.md §3, in order. This list is the
# contract: a section renamed or reordered here is renamed for every ticket.
SECTIONS = [
    "1. Requirement",
    "2. Intent",
    "3. Root cause",
    "4. PKG — what the graph knows",
    "5. Blast radius",
    "6. Design",
    "7. Files",
    "8. Acceptance criteria",
    "9. Facts the generator needs",
    "10. Codegen prompt",
    "11. Token usage & cost",
    "12. Confidence",
]


class _Landing:
    def __init__(self, name: str, where: str) -> None:
        self.name, self.where = name, where
        self.kind, self.callers, self.module = "Function", 3, "pkg.mod"


class _Investigation:
    def __init__(self, landing: list[_Landing] | None = None) -> None:
        self.landing = landing or []
        self.areas = ["pkg.mod"]


class _Assessment:
    def __init__(self, verdict: Any = "PROCEED") -> None:
        self.verdict = verdict
        self.findings: list[Any] = []


def _spec(**over: Any) -> dict[str, Any]:
    spec = {
        "intent_id": "TCK-1",
        "title": "A ticket",
        "summary": "Something is broken.",
        "user_story": "As a user I want it fixed.",
        "acceptance_criteria": ["It stops crashing.", "It says why."],
        "proposed_criteria": [],
        "met_criteria": {},
    }
    spec.update(over)
    return spec


def _design(**over: Any) -> dict[str, Any]:
    design = {
        "approach": "Wrap the call.",
        "files_to_touch": ["src/a.py"],
        "risks": ["Heuristic design."],
        "test_strategy": "Cover each criterion.",
        "llm": False,
        "blast_radius": {
            "grounded": True,
            "call_graph_available": True,
            "modules": [
                {
                    "ref": "src/a.py",
                    "importers": 1,
                    "importer_names": ["pkg.b"],
                    "hotspots": [{"name": "helper", "where": "src/a.py:10", "callers": 4, "transitive": 6}],
                }
            ],
            "unverified_references": [],
        },
    }
    design.update(over)
    return design


def _render(tmp_path: Path, spec: dict[str, Any] | None = None, **over: Any) -> str:
    return render_build_md(
        spec or _spec(),
        investigation=over.pop("investigation", _Investigation()),
        design=over.pop("design", _design()),
        validity=over.pop("validity", _Assessment()),
        root=tmp_path,
        commit="abc1234",
        context_budget=200_000,
        **over,
    )


def test_all_twelve_sections_render_in_order(tmp_path: Path) -> None:
    md = _render(tmp_path)
    found = re.findall(r"^## (.+)$", md, flags=re.MULTILINE)
    assert found == SECTIONS


def test_every_section_carries_a_provenance_label(tmp_path: Path) -> None:
    """§1 is decorative unless the label is actually on the page, under every heading."""
    md = _render(tmp_path)
    for block in md.split("\n## ")[1:]:
        heading, rest = block.split("\n", 1)
        assert rest.lstrip().startswith("*"), f"section {heading!r} has no provenance label"


def test_unbuilt_sections_say_so_rather_than_vanishing(tmp_path: Path) -> None:
    """Section 9 has no phase, and section 3 has nothing to localize in this fixture."""
    md = _render(tmp_path)
    for section in ("3. Root cause", "9. Facts"):
        body = md.split(f"## {section}", 1)[1].split("\n## ", 1)[0]
        assert "not established" in body


def test_header_stamps_the_commit_it_was_derived_at(tmp_path: Path) -> None:
    """A plan approved at one commit and built at another is a document that *was* true."""
    assert "**Derived at:** `abc1234`" in _render(tmp_path)


def test_verdict_renders_its_value_not_its_repr(tmp_path: Path) -> None:
    from orchestrator.sdlc.validity import Verdict

    md = _render(tmp_path, validity=_Assessment(Verdict.PROCEED))
    assert "**Validity:** PROCEED" in md
    assert "Verdict.PROCEED" not in md


# ---- section 8: three states ----------------------------------------------


def test_already_met_criterion_keeps_its_place_and_its_evidence() -> None:
    spec = _spec(
        description="- It stops crashing.\n- It says why.",
        met_criteria={"It says why.": "a.py:10 already prints it"},
    )
    block = _criteria_block(spec)
    assert "**stated · already met**" in block
    assert "a.py:10 already prints it" in block
    # It is not deleted: a narrowed list is how six criteria became four unnoticed.
    assert "It says why." in block
    assert "1 of 2 filed criteria already satisfied" in block


def test_stated_is_earned_by_a_verbatim_match_against_the_ticket_text() -> None:
    """The spec writer is told to copy filed criteria verbatim; NSS-1231 is the measured case
    of a model not doing it. `stated` is checked against the intent's own text, not trusted:
    a re-spaced, re-cased copy is still stated; a paraphrase is the model's and says so."""
    spec = _spec(
        description="Acceptance:\n- it STOPS   crashing.\n- the error is logged with its cause.",
        acceptance_criteria=["It stops crashing.", "It says why."],
    )
    block = _criteria_block(spec)
    assert "| 1 | It stops crashing. | stated | — |" in block
    assert "| 2 | It says why. | derived · model | — |" in block
    assert "**1 of 2 filed criteria match no line or sentence of the ticket's text**" in block


def test_the_source_document_is_what_stated_is_checked_against() -> None:
    """`sdlc plan --source` has the ticket as intake read it — description, comments,
    attachments. A criterion copied from the ticket's own criteria block is stated even when
    the intent's description does not repeat it (the CB-686 reproduction rendered all three
    filed criteria `derived · model` before this)."""
    ticket = "# CB-686\n\nAs a user I want a reason.\n\n## Acceptance criteria\n- It stops crashing.\n"
    block = _criteria_block(_spec(description="As a user I want a reason."), source_text=ticket)
    assert "| 1 | It stops crashing. | stated | — |" in block
    assert "| 2 | It says why. | derived · model | — |" in block


def test_with_no_ticket_text_nothing_is_labelled_stated_and_the_block_says_why() -> None:
    """A hand-written `--spec` file carries no ticket text, so no criterion can be checked."""
    block = _criteria_block(_spec())
    assert "**Source not available.**" in block
    assert "| stated |" not in block
    assert block.count("| derived · model |") == 2


def test_proposed_criteria_are_labelled_model() -> None:
    block = _criteria_block(_spec(proposed_criteria=["Also log it."]))
    assert "proposed *(model)*" in block


def test_met_criteria_naming_an_unknown_criterion_is_surfaced() -> None:
    """A typo'd key must not silently mark nothing — that reads as 'no criteria are met'."""
    block = _criteria_block(_spec(met_criteria={"not a real criterion": "somewhere"}))
    assert "Warning:" in block


def test_spec_with_no_criteria_says_the_judge_has_nothing_to_verify() -> None:
    assert "nothing for the acceptance judge" in _criteria_block(_spec(acceptance_criteria=[]))


# ---- section 4: the brief's own trustworthiness ---------------------------


def test_brief_that_names_none_of_the_changed_files_is_called_noise(tmp_path: Path) -> None:
    """The SSPN-49 finding, made deterministic: lexical retrieval that missed the work."""
    inv = _Investigation([_Landing("elsewhere", "src/registry/api.py:1")])
    md = _render(tmp_path, investigation=inv)
    assert "names none of the files this ticket will change" in md


def test_brief_that_agrees_with_the_design_says_so(tmp_path: Path) -> None:
    inv = _Investigation([_Landing("helper", "src/a.py:10")])
    md = _render(tmp_path, investigation=inv)
    assert "agrees with the design" in md


def test_a_design_that_took_its_files_from_the_brief_cannot_agree_with_it(tmp_path: Path) -> None:
    """NSS-1231 scored "4 of 4" on the brief agreeing with a design whose files *were* the
    brief's retrieval — the same reading twice, naming four unrelated files. Agreement is
    evidence only between independent readings; otherwise §4 says so and §12 does not count it."""
    inv = _Investigation([_Landing("helper", "src/a.py:10")])
    md = _render(tmp_path, investigation=inv, design=_design(files_origin="landing"))
    assert "**The design's files are this brief's own reading.**" in md
    assert "agrees with the design" not in md
    assert "the same reading twice is not agreement | n/a |" in md
    # Named paths is n/a too: files taken *from* the graph are always found in it. With the
    # location its own keyword reading, the plan is capped below high (NSS-1231, NSS-1243).
    assert "finding them there proves nothing | n/a |" in md
    assert "**Is the analysis right? — medium** (2 of 2 applicable checks" in md
    assert "**Capped at medium:** no file was located independently" in md


def test_a_stated_path_still_earns_the_agreement(tmp_path: Path) -> None:
    inv = _Investigation([_Landing("helper", "src/a.py:10")])
    md = _render(tmp_path, investigation=inv, design=_design(files_origin="stated"))
    assert "agrees with the design" in md
    assert "of 4 applicable checks" in md


# ---- section 5: the diagram -----------------------------------------------


def test_mermaid_keeps_paths_readable() -> None:
    """Sanitising labels turned `src/orchestrator/cli.py` into words nobody recognises."""
    diagram = _mermaid_blast(_design()["blast_radius"])
    assert '"src/a.py"' in diagram
    assert "src a py" not in diagram


def test_mermaid_declares_every_node_before_its_edges() -> None:
    """md.js renders a subset: a node first declared inside an edge line falls back to <pre>."""
    diagram = _mermaid_blast(_design()["blast_radius"])
    lines = [ln.strip() for ln in diagram.splitlines()]
    declared: set[str] = set()
    for line in lines:
        decl = re.match(r"^(n\d+)\[", line)
        if decl:
            declared.add(decl.group(1))
            continue
        edge = re.match(r"^(n\d+) --> (n\d+)$", line)
        if edge:
            assert {edge.group(1), edge.group(2)} <= declared, f"undeclared node in {line!r}"


def test_no_diagram_rather_than_a_wrong_one() -> None:
    assert _mermaid_blast({"modules": []}) == ""


def test_containment_reports_test_only_importers(tmp_path: Path) -> None:
    md = _render(
        tmp_path,
        design=_design(
            blast_radius={
                "grounded": True,
                "call_graph_available": True,
                "modules": [
                    {
                        "ref": "src/a.py",
                        "importers": 1,
                        "importer_names": ["tests.test_a"],
                        "test_importer_names": ["tests.test_a"],
                        "hotspots": [],
                    }
                ],
                "unverified_references": [],
            }
        ),
    )
    assert "only importers are tests" in md


def test_missing_call_graph_is_stated_not_implied_zero(tmp_path: Path) -> None:
    md = _render(
        tmp_path,
        design=_design(
            blast_radius={
                "grounded": True,
                "call_graph_available": False,
                "modules": [{"ref": "src/a.py", "importers": 0, "importer_names": [], "hotspots": []}],
                "unverified_references": [],
            }
        ),
    )
    assert "module-level impact only" in md


# ---- section 3: root cause -------------------------------------------------


class _Hypothesis:
    def __init__(self, claim: str, confidence: str = "medium") -> None:
        self.claim, self.confidence, self.evidence = claim, confidence, ("because",)


class _RCA:
    def __init__(self, **over: Any) -> None:
        self.exception = over.get("exception", "ConnectError: refused")
        self.fault_site = over.get("fault_site", "")
        self.fault_module = over.get("fault_module", "src/a.py")
        self.recently_changed = over.get("recently_changed", False)
        self.hypotheses = over.get("hypotheses", [_Hypothesis("something broke")])


def test_root_cause_renders_the_exception_and_ranked_hypotheses(tmp_path: Path) -> None:
    md = _render(tmp_path, rca=_RCA())
    assert "`ConnectError: refused`" in md
    assert "**[medium]** something broke" in md
    assert "hypotheses, not a verdict" in md


def test_root_cause_is_omitted_when_nothing_localized(tmp_path: Path) -> None:
    """A feature ticket, or a bug with no failure text — omitted rather than padded."""
    md = _render(tmp_path, rca=_RCA(exception="", fault_module="", hypotheses=[]))
    body = md.split("## 3. Root cause", 1)[1].split("\n## ", 1)[0]
    assert "not established" in body
    assert "Hypotheses" not in body


def test_a_stated_file_does_not_claim_a_fault_site(tmp_path: Path) -> None:
    md = _render(tmp_path, rca=_RCA())
    assert "named by the ticket, not localized to a line" in md


def test_consequence_rules_things_out_only_when_a_site_resolved(tmp_path: Path) -> None:
    """The template requires a Consequence line; narrowing scope on a guess is worse."""
    located = _render(tmp_path, rca=_RCA(fault_site="f at src/a.py:10"))
    assert "A change elsewhere is out of scope" in located

    named_only = _render(tmp_path, rca=_RCA())
    assert "nothing inside `src/a.py` is ruled out yet" in named_only


def test_recent_change_is_flagged(tmp_path: Path) -> None:
    traced = _RCA(recently_changed=True, fault_site="connect at src/a.py:12")
    assert "changed recently" in _render(tmp_path, rca=traced)
    # B161: a module named in prose that every release touches is not a leading hypothesis.
    assert "changed recently" not in _render(tmp_path, rca=_RCA(recently_changed=True))


# ---- section 5, fourth block: the evidence --------------------------------


def _evidence(**over: Any) -> dict[str, Any]:
    ev = {
        "call_graph_available": True,
        "symbols": 3,
        "covered": ["kept"],
        "uncovered": ["gap_a", "gap_b"],
        "endpoints": [("fetch", "calls GET /v1/runs")],
        "regression": ["tests.test_a"],
        "docs": ["README.md"],
        "history": ["abc1234 2026-08-01 did a thing"],
    }
    ev.update(over)
    return ev


def test_evidence_reports_coverage_endpoints_regression_history_and_docs(tmp_path: Path) -> None:
    md = _render(tmp_path, evidence=_evidence())
    assert "2 of 3 symbol(s) in the files this ticket changes are reached by no test" in md
    assert "calls GET /v1/runs" in md
    assert "`tests.test_a`" in md
    assert "did a thing" in md
    assert "`README.md`" in md


def test_evidence_lands_inside_section_5(tmp_path: Path) -> None:
    """05b is part of the blast radius, not a thirteenth section."""
    md = _render(tmp_path, evidence=_evidence())
    section5 = md.split("## 5. Blast radius", 1)[1].split("\n## ", 1)[0]
    assert "**Evidence:**" in section5


def test_evidence_comes_after_the_three_prose_blocks(tmp_path: Path) -> None:
    md = _render(tmp_path, evidence=_evidence())
    order = [md.index(m) for m in ("**Reading it:**", "**Containment:**", "**Caveat:**", "**Evidence:**")]
    assert order == sorted(order)


def test_missing_call_graph_makes_coverage_unknown_not_zero(tmp_path: Path) -> None:
    md = _render(tmp_path, evidence=_evidence(call_graph_available=False, covered=[], uncovered=[]))
    assert "unknown, not zero" in md


def test_no_joined_endpoint_is_reported_as_silence(tmp_path: Path) -> None:
    """An f-string path yields no edge; that is not the same as calling nothing."""
    md = _render(tmp_path, evidence=_evidence(endpoints=[]))
    assert "silence rather than absence" in md


def test_repeated_symbol_names_are_shown_once(tmp_path: Path) -> None:
    md = _render(tmp_path, evidence=_evidence(uncovered=["_go", "_go", "other"]))
    assert md.count("`_go`") == 1
    assert "3 of 4 symbol(s)" in md


def test_backticks_in_a_commit_subject_do_not_break_the_list(tmp_path: Path) -> None:
    md = _render(tmp_path, evidence=_evidence(history=["abc1234 2026-08-01 feat: `sdlc plan` ships"]))
    assert "feat: sdlc plan ships" in md


def test_evidence_is_absent_when_nothing_was_collected(tmp_path: Path) -> None:
    assert "**Evidence:**" not in _render(tmp_path)


def test_collect_evidence_reads_the_graph_for_the_changed_files(tmp_path: Path) -> None:
    from orchestrator.pkg import FactStore
    from orchestrator.pkg.extractor import RepoCodeExtractor
    from orchestrator.sdlc.builddoc import collect_evidence

    (tmp_path / "src.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    (tmp_path / "test_src.py").write_text(
        "import src\n\n\ndef test_helper():\n    assert src.helper() == 1\n", encoding="utf-8"
    )
    store = FactStore(RepoCodeExtractor().extract(tmp_path))
    ev = collect_evidence(store, files=["src.py"], root=tmp_path)
    assert "test_src" in " ".join(ev["regression"])
    assert ev["covered"] or ev["uncovered"]


# ---- sections 7 and 10 -----------------------------------------------------


def test_named_file_that_exists_is_changed_and_one_that_does_not_is_created(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    md = _render(tmp_path, design=_design(files_to_touch=["src/a.py", "src/new.py"]))
    assert "**Changed**" in md and "**Created**" in md
    assert "`src/new.py`" in md


def test_context_budget_is_stated_in_bytes_and_percent(tmp_path: Path) -> None:
    assert re.search(r"\*\*Context:\*\* [\d,]+ b of 200,000 — \d+%", _render(tmp_path))


# ---- persistence -----------------------------------------------------------


def test_persist_writes_to_a_stable_path_per_ticket(tmp_path: Path) -> None:
    path, superseded = persist("doc\n", intent_id="TCK-1", root=tmp_path)
    assert path == plan_dir(tmp_path) / "TCK-1-build.md"
    assert path.read_text(encoding="utf-8") == "doc\n"
    assert superseded is None


def test_persist_is_hidden_from_doc_ingestion(tmp_path: Path) -> None:
    """`understand` ingests markdown from disk regardless of git; doc_source skips dotdirs.

    A live plan in the working tree would become a `Doc` node and change the graph the
    next stage reads — the plan would alter the thing it is describing.
    """
    from orchestrator.pkg.doc_source import read_doc_pages

    persist("# plan\n", intent_id="TCK-1", root=tmp_path)
    (tmp_path / "README.md").write_text("# readme\n", encoding="utf-8")
    seen = " ".join(str(getattr(p, "path", p)) for p in read_doc_pages(tmp_path))
    assert "README.md" in seen
    assert "TCK-1-build.md" not in seen


def test_rewriting_an_unchanged_document_keeps_no_history(tmp_path: Path) -> None:
    persist("same\n", intent_id="TCK-1", root=tmp_path)
    _, superseded = persist("same\n", intent_id="TCK-1", root=tmp_path)
    assert superseded is None
    assert not (plan_dir(tmp_path) / "history").exists()


def test_a_changed_document_keeps_what_it_replaced_keyed_by_commit(tmp_path: Path) -> None:
    persist("**Derived at:** `aaa1111`\nold\n", intent_id="TCK-1", root=tmp_path)
    _, superseded = persist("**Derived at:** `bbb2222`\nnew\n", intent_id="TCK-1", root=tmp_path)
    assert superseded is not None
    assert superseded.name == "TCK-1-aaa1111.md"
    assert "old" in superseded.read_text(encoding="utf-8")


# ---- the approval gate -----------------------------------------------------


def _approval(digest: str, **over: Any) -> Any:
    from orchestrator.sdlc.builddoc import PlanApproval

    fields: dict[str, Any] = {
        "intent_id": "TCK-1",
        "decision": "APPROVED",
        "decided_by": "falcon",
        "decided_at": "2026-08-10",
        "digest": digest,
        "commit": "abc1234",
        "note": "",
    }
    fields.update(over)
    return PlanApproval(**fields)


def test_a_plan_is_proposed_until_somebody_decides(tmp_path: Path) -> None:
    assert "**Status:** proposed" in _render(tmp_path)


def test_an_approval_names_who_and_when(tmp_path: Path) -> None:
    from orchestrator.sdlc.builddoc import plan_digest

    digest = plan_digest(_render(tmp_path))
    md = _render(tmp_path, approval=_approval(digest))
    assert "**approved** by falcon on 2026-08-10" in md
    assert "*(human)*" in md


def test_approving_does_not_change_what_was_approved(tmp_path: Path) -> None:
    """The digest covers the body only — otherwise the status line invalidates itself."""
    from orchestrator.sdlc.builddoc import plan_digest

    before = plan_digest(_render(tmp_path))
    after = plan_digest(_render(tmp_path, approval=_approval(before)))
    assert before == after


def test_a_plan_that_changed_since_approval_reads_as_stale(tmp_path: Path) -> None:
    md = _render(tmp_path, approval=_approval("a-digest-of-something-else"))
    assert "**stale**" in md and "changed since" in md


def test_a_rejection_is_rendered_with_its_reason(tmp_path: Path) -> None:
    from orchestrator.sdlc.builddoc import plan_digest

    digest = plan_digest(_render(tmp_path))
    md = _render(tmp_path, approval=_approval(digest, decision="REJECTED", note="wrong files"))
    assert "**rejected** by falcon" in md and "wrong files" in md


def test_an_approval_round_trips_through_disk(tmp_path: Path) -> None:
    from orchestrator.sdlc.builddoc import load_approval, save_approval

    save_approval(_approval("d1"), root=tmp_path)
    loaded = load_approval("TCK-1", root=tmp_path)
    assert loaded is not None and loaded.decided_by == "falcon" and loaded.digest == "d1"


def test_a_corrupt_approval_is_not_an_approval(tmp_path: Path) -> None:
    """A gate must fail closed: unreadable evidence is no evidence."""
    from orchestrator.sdlc.builddoc import approval_path, load_approval

    path = approval_path("TCK-1", root=tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert load_approval("TCK-1", root=tmp_path) is None


@pytest.mark.asyncio
async def test_the_gate_refuses_when_no_plan_was_approved(tmp_path: Path) -> None:
    from orchestrator.sdlc.builddoc import PlanNotApprovedError, require_approved_plan

    (tmp_path / "src.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    with pytest.raises(PlanNotApprovedError, match="no approved plan"):
        await require_approved_plan(_spec(), root=tmp_path)


@pytest.mark.asyncio
async def test_the_gate_refuses_a_rejected_plan(tmp_path: Path) -> None:
    from orchestrator.sdlc.builddoc import PlanNotApprovedError, require_approved_plan, save_approval

    (tmp_path / "src.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    save_approval(_approval("whatever", decision="REJECTED", note="not yet"), root=tmp_path)
    with pytest.raises(PlanNotApprovedError, match="rejected"):
        await require_approved_plan(_spec(), root=tmp_path)


@pytest.mark.asyncio
async def test_the_gate_passes_for_the_plan_that_was_read(tmp_path: Path) -> None:
    from orchestrator.sdlc.builddoc import build_plan, plan_digest, require_approved_plan, save_approval

    (tmp_path / "src.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    digest = plan_digest(await build_plan(_spec(), root=tmp_path))
    save_approval(_approval(digest), root=tmp_path)
    assert (await require_approved_plan(_spec(), root=tmp_path)).decided_by == "falcon"


@pytest.mark.asyncio
async def test_the_gate_refuses_once_the_plan_has_moved_underneath_it(tmp_path: Path) -> None:
    """An approval that survives the code changing approves a document nobody read."""
    from orchestrator.sdlc.builddoc import (
        PlanNotApprovedError,
        build_plan,
        plan_digest,
        require_approved_plan,
        save_approval,
    )

    src = tmp_path / "src.py"
    src.write_text("def helper():\n    return 1\n", encoding="utf-8")
    # The spec has to name the file, or the plan does not depend on it and nothing about
    # the code could make the document stale.
    spec = _spec(summary="Something is broken in src.py.")
    save_approval(_approval(plan_digest(await build_plan(spec, root=tmp_path))), root=tmp_path)

    src.write_text("def helper():\n    return 1\n\n\ndef added():\n    return 2\n", encoding="utf-8")
    with pytest.raises(PlanNotApprovedError, match="changed since"):
        await require_approved_plan(spec, root=tmp_path)


# ---- the journey -----------------------------------------------------------


def _entry(**over: Any) -> Any:
    from orchestrator.sdlc.builddoc import JourneyEntry

    fields: dict[str, Any] = {
        "run_id": "run-1",
        "stage": "design",
        "status": "ok",
        "detail": "2 file(s) proposed",
        "at": "2026-08-10T09:00:00+00:00",
    }
    fields.update(over)
    return JourneyEntry(**fields)


def test_the_journey_renders_below_the_twelve_sections(tmp_path: Path) -> None:
    md = _render(tmp_path, journey=[_entry()])
    assert md.index("## 12. Confidence") < md.index("## Journey")
    assert "**design** — 2 file(s) proposed" in md


def test_a_run_appending_does_not_invalidate_its_own_approval(tmp_path: Path) -> None:
    """The gate would otherwise refuse the very next run after the one it permitted."""
    from orchestrator.sdlc.builddoc import plan_digest

    before = plan_digest(_render(tmp_path))
    after = plan_digest(_render(tmp_path, journey=[_entry(), _entry(stage="implement")]))
    assert before == after


def test_entries_are_grouped_by_run(tmp_path: Path) -> None:
    md = _render(tmp_path, journey=[_entry(), _entry(run_id="run-2", stage="implement")])
    assert "**Run `run-1`**" in md and "**Run `run-2`**" in md


def test_a_failure_is_marked_as_one(tmp_path: Path) -> None:
    md = _render(tmp_path, journey=[_entry(status="failed", detail="tests red")])
    assert "✗ **design** — tests red" in md


def test_no_journey_no_section(tmp_path: Path) -> None:
    assert "## Journey" not in _render(tmp_path)


def test_the_journey_is_append_only_on_disk(tmp_path: Path) -> None:
    """No update, no delete: a later stage that could tidy an earlier one removes evidence."""
    from orchestrator.sdlc import builddoc
    from orchestrator.sdlc.builddoc import append_journey, load_journey

    append_journey(_entry(), intent_id="TCK-1", root=tmp_path)
    append_journey(_entry(stage="implement", detail="3 files"), intent_id="TCK-1", root=tmp_path)
    entries = load_journey("TCK-1", root=tmp_path)
    assert [e.stage for e in entries] == ["design", "implement"]
    assert not any(name.startswith(("update_", "delete_", "rewrite_")) for name in dir(builddoc))


def test_a_malformed_journey_line_is_skipped_not_fatal(tmp_path: Path) -> None:
    from orchestrator.sdlc.builddoc import append_journey, journey_path, load_journey

    append_journey(_entry(), intent_id="TCK-1", root=tmp_path)
    with journey_path("TCK-1", root=tmp_path).open("a", encoding="utf-8") as handle:
        handle.write("{not json\n")
    assert len(load_journey("TCK-1", root=tmp_path)) == 1


def test_disagreement_names_both_directions() -> None:
    from orchestrator.sdlc.builddoc import design_disagreement

    drift = design_disagreement(["a.py", "b.py"], ["a.py", "c.py"])
    assert "changed but not planned: `c.py`" in drift
    assert "planned but not changed: `b.py`" in drift


def test_agreement_says_nothing() -> None:
    from orchestrator.sdlc.builddoc import design_disagreement

    assert design_disagreement(["a.py"], ["a.py"]) == ""


# ---- sections 11 and 12: cost and confidence -------------------------------


def _run_entry(**over: Any) -> Any:
    fields: dict[str, Any] = {
        "stage": "run",
        "status": "ok",
        "detail": "PASSED",
        "tokens": 100_000,
        "usd": 1.10,
    }
    fields.update(over)
    return _entry(**fields)


def test_cost_says_it_is_an_estimate_when_nothing_has_run(tmp_path: Path) -> None:
    md = _render(tmp_path)
    assert "No measured history for this ticket" in md
    assert "(estimate)" in md


def test_cost_uses_measured_runs_when_there_are_any(tmp_path: Path) -> None:
    md = _render(tmp_path, journey=[_run_entry(), _run_entry(tokens=200_000, usd=2.20)])
    assert "Measured** over 2 run(s)" in md
    assert "150,000 tokens mean" in md
    assert "$3.30 across all runs" in md


def test_a_failed_run_is_reported_as_costing_the_same(tmp_path: Path) -> None:
    md = _render(tmp_path, journey=[_run_entry(status="failed", detail="FAILED")])
    assert "1 of 1 run(s) produced nothing, and cost the same" in md


def test_the_estimate_is_a_band_not_a_number(tmp_path: Path) -> None:
    """The output cap is the honest width: nobody has measured this ticket yet."""
    md = _render(tmp_path)
    assert "between 0 and 32,000 output" in md
    assert re.search(r"\$\d+\.\d\d–\d+\.\d\d", md)


def test_the_model_table_names_the_resolved_model_once(tmp_path: Path) -> None:
    md = _render(tmp_path)
    assert md.count("*(resolved)*") == 1


def test_the_cost_table_prices_a_swap_across_providers(tmp_path: Path) -> None:
    """ "What would switching cost" is unanswerable from the resolved model's neighbours."""
    from orchestrator.sdlc.builddoc import _COMPARE_PROVIDERS

    md = _render(tmp_path)
    table = md.split("| model | provider |", 1)[1].split("\n\n", 1)[0]
    assert {p for p in _COMPARE_PROVIDERS if f"| {p} |" in table} == set(_COMPARE_PROVIDERS)


def test_the_cost_table_does_not_claim_recency(tmp_path: Path) -> None:
    """The catalog carries no release date, so "latest" is not a fact available here."""
    md = _render(tmp_path)
    assert "like-for-like swap, not a ranking" in md
    # Prose only: `chatgpt-4o-latest` is a model id, not a claim about recency.
    section = md.split("## 11.", 1)[1].split("## 12.", 1)[0]
    prose = " ".join(line for line in section.splitlines() if not line.startswith("|"))
    assert "latest" not in prose and "newest" not in prose


def test_confidence_is_a_band_with_its_basis(tmp_path: Path) -> None:
    md = _render(tmp_path)
    assert re.search(r"\*\*Is the analysis right\? — (high|medium|low)\*\*", md)
    assert "A band, not a percentage" in md
    assert "| what the plan established | reading | weight |" in md


def test_a_plan_that_established_everything_scores_high(tmp_path: Path) -> None:
    from orchestrator.sdlc.validity import Verdict

    inv = _Investigation([_Landing("helper", "src/a.py:10")])
    md = _render(
        tmp_path,
        investigation=inv,
        validity=_Assessment(Verdict.PROCEED),
        rca=_RCA(fault_site="f at src/a.py:10"),
    )
    assert "**Is the analysis right? — high** (5 of 5 applicable checks" in md


def test_a_plan_that_established_little_scores_low(tmp_path: Path) -> None:
    md = _render(
        tmp_path,
        investigation=_Investigation([_Landing("elsewhere", "src/zzz.py:1")]),
        validity=_Assessment("REFUSE"),
        design=_design(
            blast_radius={
                "grounded": True,
                "call_graph_available": True,
                "modules": [],
                "unverified_references": ["src/ghost.py"],
            }
        ),
    )
    assert re.search(r"\*\*Is the analysis right\? — low\*\* \([012] of \d applicable", md)


def test_a_feature_is_not_docked_for_having_no_root_cause(tmp_path: Path) -> None:
    """A check that cannot apply is not a check this ticket failed.

    Scoring an omitted section 3 as a failure capped every enhancement a point below
    every bug, and said "a file at best" about a ticket that named no file at all.
    """
    md = _render(tmp_path, rca=_RCA(exception="", fault_module="", hypotheses=[]))
    assert "| Root cause | nothing to localize — not a bug, so nothing is owed | n/a |" in md
    assert "of 4 applicable checks" in md
    assert "a file at best" not in md


def test_the_completion_number_is_a_base_rate_not_a_guess(tmp_path: Path) -> None:
    md = _render(tmp_path, journey=[_run_entry(status="failed"), _run_entry(status="failed")])
    assert "**0 of 2 run(s)** of this ticket completed" in md
    assert "**Will an unattended run complete? — low.**" in md


def test_no_runs_means_unestablished_not_optimistic(tmp_path: Path) -> None:
    md = _render(tmp_path)
    assert "**Will an unattended run complete? — unestablished.**" in md
    assert "should be read as optimism" in md


def test_confidence_does_not_move_the_digest_between_renders(tmp_path: Path) -> None:
    """A model-written score would restamp the digest and stale every approval."""
    from orchestrator.sdlc.builddoc import plan_digest

    assert plan_digest(_render(tmp_path)) == plan_digest(_render(tmp_path))


# ---- the whole path --------------------------------------------------------


@pytest.mark.asyncio
async def test_build_plan_is_deterministic_and_touches_no_tracker(tmp_path: Path) -> None:
    """Same spec, same tree, byte-identical document — the property the history relies on."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("def helper():\n    return 1\n", encoding="utf-8")

    spec = _spec()
    first = await build_plan(spec, root=tmp_path)
    second = await build_plan(spec, root=tmp_path)
    assert first == second
    assert re.findall(r"^## (.+)$", first, flags=re.MULTILINE) == SECTIONS


@pytest.mark.asyncio
async def test_the_plan_is_the_same_document_whether_model_design_is_on_or_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SSPN-442 N4(a): the approval gate re-derives the plan and compares digests, so the plan keeps the rules
    design and makes no model call with ``SDLC_MODEL_DESIGN=1``. It does not mention the switch either: a line
    that depended on the environment would make a plan approved with the switch off fail a run with it on."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("def helper():\n    return 1\n", encoding="utf-8")

    calls: list[object] = []

    async def _no_model(*a: object, **_k: object) -> object:
        calls.append(a)  # recorded, not raised: `_llm_design` would swallow a raise and hide the call
        raise RuntimeError("sdlc plan must not call a model to write its design")

    monkeypatch.setattr("orchestrator.core.llm.litellm_client.LiteLLMClient.complete", _no_model)
    spec = _spec()
    monkeypatch.delenv("SDLC_MODEL_DESIGN", raising=False)
    off = await build_plan(spec, root=tmp_path)
    monkeypatch.setenv("SDLC_MODEL_DESIGN", "1")
    on = await build_plan(spec, root=tmp_path)

    assert on == off
    assert calls == []


# ---- the measured caveat (phase 6) ---------------------------------------


def test_the_caveat_names_the_language_that_built_the_graph() -> None:
    """The reported defect: a C# repository told its reader Python's recall figure.

    `--language` picks the *codegen* target and `sdlc plan` defaulted it to the literal
    "python", so planning a C# repo without the flag published 0.73 — a number measured
    against a front-end that produced none of these nodes. The graph knows better: every
    module node carries the front-end that emitted it.
    """
    from orchestrator.sdlc.builddoc import _blast_prose

    prose = _blast_prose({"call_graph_available": True, "modules": [], "languages": ["csharp"]}, "python")
    from orchestrator.pkg.accuracy import measured_recall

    # The corpus number, not a literal: every C# case that adds a CALLS edge moved this test.
    csharp = measured_recall("csharp")
    assert csharp is not None
    assert f"recall for csharp is **{csharp:.2f}**" in prose
    assert "python" not in prose


def test_a_polyglot_blast_radius_scores_each_language() -> None:
    """Naming only the dominant one would state a figure that is wrong for half the modules."""
    from orchestrator.sdlc.builddoc import _blast_prose

    prose = _blast_prose(
        {"call_graph_available": True, "modules": [], "languages": ["csharp", "typescript"]}, "python"
    )
    from orchestrator.pkg.accuracy import measured_recall

    csharp, ts = measured_recall("csharp"), measured_recall("typescript")
    assert csharp is not None and ts is not None
    assert f"recall: csharp **{csharp:.2f}**, typescript **{ts:.2f}**" in prose


def test_an_unmeasured_language_is_named_rather_than_dropped() -> None:
    """Silence reads as "no gap here". Unmeasured is not zero, and it is not perfect either."""
    from orchestrator.sdlc.builddoc import _blast_prose

    prose = _blast_prose({"call_graph_available": True, "modules": [], "languages": ["elixir"]}, "python")
    assert "No corpus measurement exists for elixir" in prose
    assert "unknown, not perfect" in prose
    assert "0.00" not in prose


def test_a_blast_radius_from_before_languages_existed_falls_back_to_the_flag() -> None:
    """An old `design.json` replayed today has no `languages` key.

    The flag is a poor source for this — that is the whole defect — but on a document
    serialised before the graph carried the answer it is the only source there is.
    """
    from orchestrator.sdlc.builddoc import _blast_prose

    prose = _blast_prose({"call_graph_available": True, "modules": []}, "go")
    assert "recall for go is" in prose


def test_the_caveat_states_measured_recall_for_a_measured_language() -> None:
    """Five phases of measurement only change an outcome if a reader sees the number.

    "counts under-report" tells a reader to be vaguely careful. "recall is 0.73" tells them
    roughly one call in four is missing, and lets them judge whether that matters here.
    """
    from orchestrator.sdlc.builddoc import _blast_prose

    prose = _blast_prose({"call_graph_available": True, "modules": []}, "python")
    assert "Measured `CALLS` recall for python is" in prose
    assert "lower bound" in prose


def test_the_caveat_says_what_the_number_was_measured_against() -> None:
    """Load-bearing: the figure comes from the extractor's fixtures, not the repo described.

    A reader who takes it as a statement about their own code has been misled by us.
    """
    from orchestrator.sdlc.builddoc import _blast_prose

    prose = _blast_prose({"call_graph_available": True, "modules": []}, "python")
    assert "not this repository" in prose


def test_the_caveat_cites_no_tracker_key() -> None:
    """A reader outside this project cannot resolve our Jira keys.

    The caveat carried `(SSPN-48)` into every build document, including documents describing
    repositories whose owners have never seen that tracker. The sentence already states the
    limitation in words, so the key was telling a reader to look something up they cannot.
    """
    from orchestrator.sdlc.builddoc import _blast_prose

    prose = _blast_prose({"call_graph_available": True, "modules": []}, "python")
    assert "SSPN" not in prose
    assert "emit no `CALLS` edge" in prose


def test_containment_says_how_many_importers_it_did_not_list() -> None:
    """Invariant 7: a clipped list must not read as a complete one.

    The sentence printed the true count and then listed eight names, so a reader who counted
    got a different number from the one we had just printed.
    """
    from orchestrator.sdlc.builddoc import _blast_prose

    names = [f"pkg.mod{i}" for i in range(13)]
    module = {"ref": "a.py", "importers": 13, "importer_names": names}
    prose = _blast_prose({"call_graph_available": True, "modules": [module]}, "python")
    assert "reaches 13 non-test module(s)" in prose
    assert "(+5 more)" in prose


def test_containment_says_at_least_when_names_were_capped_upstream() -> None:
    """`impact.py` caps importer names per module *before* this renderer sees them.

    So the count here is of names that survived, not of modules that import — and the
    sentence presented that floor as a total. The renderer cannot lift the cap, but it can
    see it: a module reporting 20 importers and carrying 8 names has been truncated.
    """
    from orchestrator.sdlc.builddoc import _blast_prose

    capped = {"ref": "a.py", "importers": 20, "importer_names": [f"pkg.mod{i}" for i in range(8)]}
    prose = _blast_prose({"call_graph_available": True, "modules": [capped]}, "python")
    assert "reaches at least 8 non-test module(s)" in prose

    whole = {"ref": "a.py", "importers": 2, "importer_names": ["pkg.a", "pkg.b"]}
    exact = _blast_prose({"call_graph_available": True, "modules": [whole]}, "python")
    assert "reaches 2 non-test module(s)" in exact
    assert "at least" not in exact


def test_containment_does_not_count_dotnet_tests_as_product_code() -> None:
    """The prose is language-neutral; the test-detection rule was not.

    On a .NET repository `UnitTests/Functions/GetProductsFunctionTests.cs` was counted among
    the *product* modules a change is visible to — inflating the one number in the paragraph
    a reader uses to judge containment.
    """
    from orchestrator.sdlc.builddoc import _blast_prose

    names = [
        "Acme.Order.Portal.Functions.Repositories",
        "UnitTests/Functions/GetProductsFunctionTests.cs",
    ]
    module = {"ref": "a.cs", "importers": 2, "importer_names": names, "test_importer_names": names[1:]}
    prose = _blast_prose({"call_graph_available": True, "modules": [module]}, "csharp")
    assert "reaches 1 non-test module(s)" in prose
    assert "GetProductsFunctionTests" not in prose


def _module_file(name: str) -> str:
    """The file a module name denotes, for the one test rule (it reads paths, not names)."""
    return name if "/" in name else name.replace(".", "/") + ".py"


def test_test_detection_does_not_fire_on_ordinary_words() -> None:
    """`Contests` is not a test class, and an auction product may well have one.

    The build document no longer keeps a rule of its own: which importers are tests is the
    graph's fact, from `pkg.test_rule.is_test_path` (KG track P4). These pin that rule on the
    names this file has always guarded.
    """
    from orchestrator.pkg.test_rule import is_test_path

    assert not is_test_path(_module_file("Auctions.Contests"))
    assert not is_test_path(_module_file("latest_run"))
    assert is_test_path("UnitTests/Functions/GetProductsFunctionTests.cs")
    assert is_test_path("src/test/java/com/x/FooTest.java")
    assert is_test_path("app/foo.spec.ts")
    assert is_test_path(_module_file("tests.sdlc.test_builddoc")) and is_test_path(_module_file("foo_test"))


def test_an_unmeasured_language_keeps_the_original_wording() -> None:
    """None is not zero — a language nobody measured has not scored badly, it has not scored.

    This used `go` until the corpus grew to cover all eight front-ends, at which point the
    test's premise disappeared and it failed. That is the corpus working. The stand-in is now
    a language Spine has no front-end for at all, which keeps the None path covered however
    far corpus coverage extends. (It was `ruby` until Ruby's corpus arrived — the same premise
    disappearing a second time.)
    """
    from orchestrator.sdlc.builddoc import _blast_prose

    prose = _blast_prose({"call_graph_available": True, "modules": []}, "elixir")
    assert "per-method counts can under-report" in prose
    assert "Measured `CALLS` recall" not in prose
    assert "0.00" not in prose


@pytest.mark.asyncio
async def test_php_plan_approval_uses_php_language(tmp_path: Path) -> None:
    from orchestrator.sdlc.builddoc import build_plan, plan_digest, require_approved_plan, save_approval

    (tmp_path / "Foo.php").write_text("<?php class Foo {}")
    digest = plan_digest(await build_plan(_spec(), root=tmp_path, language="php"))
    save_approval(_approval(digest), root=tmp_path)
    assert (await require_approved_plan(_spec(), root=tmp_path, language="php")).decided_by == "falcon"


async def test_approval_revalidation_includes_measured_run_history(tmp_path: Path) -> None:
    from orchestrator.sdlc.builddoc import (
        append_journey,
        build_plan,
        load_journey,
        plan_digest,
        require_approved_plan,
        save_approval,
    )

    (tmp_path / "Foo.php").write_text("<?php class Foo {}")
    append_journey(_run_entry(), intent_id="TCK-1", root=tmp_path)
    document = await build_plan(
        _spec(), root=tmp_path, language="php", journey=load_journey("TCK-1", root=tmp_path)
    )
    save_approval(_approval(digest=plan_digest(document)), root=tmp_path)
    assert (await require_approved_plan(_spec(), root=tmp_path, language="php")).decided_by == "falcon"


@pytest.mark.asyncio
async def test_the_gate_passes_for_a_plan_built_from_a_ticket(tmp_path: Path) -> None:
    """Section 8 reads the ticket text, and the gate proves an approval by re-deriving the
    document — so the text has to survive the process that wrote it. When it did not, every
    plan built from `--source` rendered `stated` at plan time and `derived · model` at gate
    time, and no re-approval could converge: the gate refused every source-derived ticket."""
    from orchestrator.sdlc.builddoc import (
        build_plan,
        plan_digest,
        require_approved_plan,
        save_approval,
        save_source_text,
    )

    (tmp_path / "src.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    ticket = "# TCK-1\n\n## Acceptance criteria\n- It stops crashing.\n- It says why.\n"
    document = await build_plan(_spec(), root=tmp_path, source_text=ticket)
    assert "| 1 | It stops crashing. | stated | — |" in document  # the label under test
    save_source_text("TCK-1", ticket, root=tmp_path)
    save_approval(_approval(plan_digest(document)), root=tmp_path)

    assert (await require_approved_plan(_spec(), root=tmp_path)).decided_by == "falcon"


@pytest.mark.asyncio
async def test_a_spec_only_plan_clears_the_ticket_text_it_replaces(tmp_path: Path) -> None:
    """A later `--spec` plan for the same intent must not be checked against a ticket that is
    no longer in play — the stale text would label criteria nobody filed."""
    from orchestrator.sdlc.builddoc import load_source_text, save_source_text

    save_source_text("TCK-1", "- It stops crashing.\n", root=tmp_path)
    assert load_source_text("TCK-1", root=tmp_path)
    save_source_text("TCK-1", "", root=tmp_path)
    assert load_source_text("TCK-1", root=tmp_path) == ""


def test_a_narrowed_criterion_is_not_stated_just_because_the_ticket_contains_it() -> None:
    """Containment certifies the rewrite that drops the qualifier — exactly what the check
    exists to catch. `stated` is a whole line of the ticket, bullet stripped."""
    ticket = "## Acceptance criteria\n- Deletion is cancellable only for admins.\n- It says why.\n"
    block = _criteria_block(
        _spec(acceptance_criteria=["Deletion is cancellable", "It says why."]), source_text=ticket
    )
    assert "| 1 | Deletion is cancellable | derived · model | — |" in block
    assert "| 2 | It says why. | stated | — |" in block


# ---- what the plan spent (B116) ----------------------------------------------


_ASSEMBLED = (
    "Assembled by `orchestrator sdlc plan`. No code was written and nothing was "
    "spent. Every section carries where it came from.\n"
)


@pytest.mark.asyncio
async def test_a_spec_plan_still_says_nothing_was_spent(tmp_path: Path) -> None:
    """A plan from a spec spends nothing, and its sentence is the one every older document carries."""
    from orchestrator.sdlc.builddoc import build_plan

    (tmp_path / "src.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    document = await build_plan(_spec(), root=tmp_path)
    assert _ASSEMBLED in document.partition("\n---\n")[0]


@pytest.mark.asyncio
async def test_the_spend_line_moves_no_approval(tmp_path: Path) -> None:
    """The spend is said in the header, outside the digest: the gate re-derives the plan with no
    spend, and a plan approved from the paid render must still match it."""
    from orchestrator.sdlc.builddoc import PlanSpend, build_plan, plan_digest

    (tmp_path / "src.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    paid = await build_plan(_spec(), root=tmp_path, spend=PlanSpend(extracted=True, usd=0.05))
    cached = await build_plan(_spec(), root=tmp_path, spend=PlanSpend(extracted=False, usd=0.0))
    rederived = await build_plan(_spec(), root=tmp_path)
    assert "spent $0.0500 on the intake model" in paid.partition("\n---\n")[0]
    assert "reused from the intake cache" in cached.partition("\n---\n")[0]
    assert plan_digest(paid) == plan_digest(cached) == plan_digest(rederived)


@pytest.mark.parametrize(
    ("spend", "said"),
    [
        ((True, 0.0653, False), "deriving the spec from the source spent $0.0653 on the intake model."),
        (
            (True, 0.00004, False),
            "deriving the spec from the source spent under $0.0001 on the intake model.",
        ),
        ((True, 0.0, False), "deriving the spec from the source spent nothing."),
        (
            (True, 0.0653, True),
            "deriving the spec from the source spent about $0.0653 on the intake model "
            "(estimated: part of the model's price is unknown).",
        ),
        ((False, 0.0, False), "the spec was reused from the intake cache, so nothing was spent."),
    ],
)
def test_the_spend_sentence(spend: tuple[bool, float, bool], said: str) -> None:
    from orchestrator.sdlc.builddoc import PlanSpend, _assembled_line

    extracted, usd, estimated = spend
    line = _assembled_line(PlanSpend(extracted=extracted, usd=usd, estimated=estimated))
    assert line == f"Assembled by `orchestrator sdlc plan`. No code was written; {said} " + (
        "Every section carries where it came from.\n"
    )
    assert _assembled_line(None) == _ASSEMBLED


# ---- the issue type a plan was derived with (Track D, D14 / B18) -------------


@pytest.mark.asyncio
async def test_the_header_says_which_issue_type_the_plan_was_derived_with(tmp_path: Path) -> None:
    """The type changes the verdict — a Bug that lands nowhere is UNLOCALIZED, a Story is not — so
    "not a bug" and "nobody said" must read differently, and neither may sit inside the digest."""
    from orchestrator.sdlc.builddoc import build_plan, plan_digest, planned_issue_type

    (tmp_path / "src.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    untyped = await build_plan(_spec(), root=tmp_path)
    assert "**Issue type:** untyped — none was given or found" in untyped
    assert "--issue-type" not in untyped, "the editor reads this document too, and has no such flag"
    assert planned_issue_type(untyped) == "", "an untyped line must never read back as a type"

    story = await build_plan(_spec(), root=tmp_path, issue_type="Story")
    assert "**Issue type:** `Story`" in story
    assert planned_issue_type(story) == "Story"
    # Two types that plan alike differ only in that line. (Untyped and Story no longer plan alike: a
    # Story gets no root-cause analysis, B161. The approval re-derives with its own type, so that is
    # safe.)
    task = await build_plan(_spec(), root=tmp_path, issue_type="Task")
    assert plan_digest(story) == plan_digest(task), "a header line, not approved content"


def test_an_issue_type_in_the_body_is_not_read_as_the_plans_own() -> None:
    from orchestrator.sdlc.builddoc import planned_issue_type

    assert planned_issue_type("# X\n\n---\n\n**Issue type:** `Bug`\n") == ""


# ---- auto-layout-guard D8: a plan for a repository the Build would stop in -------------------


@pytest.mark.asyncio
async def test_the_plan_warns_a_build_would_stop_and_stays_deterministic(tmp_path: Path) -> None:
    (tmp_path / "Legacy").mkdir()
    (tmp_path / "Legacy" / "Billing.cs").write_text("class Billing {}\n", encoding="utf-8")

    first = await build_plan(_spec(), root=tmp_path, language="csharp")
    second = await build_plan(_spec(), root=tmp_path, language="csharp")

    assert first == second
    assert "Build will stop under `--layout auto`" in first  # the Validity section's finding
    assert "| Build layout | `--layout auto` will stop" in first  # §12's penalty row


def test_the_build_layout_row_is_a_penalty_only() -> None:
    """Its absence proves nothing about the analysis, so it counts only when it fails."""
    from orchestrator.sdlc.builddoc import _confidence_block

    clean = _confidence_block(signals={"verdict": "PROCEED"}, journey=[])
    stopped = _confidence_block(signals={"verdict": "PROCEED", "layout_would_stop": True}, journey=[])

    def possible(block: str) -> int:
        return int(re.search(r"of (\d+) applicable", block).group(1))  # type: ignore[union-attr]

    assert "Build layout" not in clean
    assert "| Build layout |" in stopped
    assert possible(stopped) == possible(clean) + 1


# --- a module is a test by a whole segment of its name, never by a substring (B78, SSPN-162) -----------
#
# The containment sentence "Nothing in the product depends on what changes" is only true if every importer
# really is a test. The rule that decides that used to match `test` anywhere inside a name, so production
# code called `system_test`, `testimonials`, `latest_tests_runner` -- or, in Spine itself, `sdlc.testenv`,
# `sdlc.testpaths`, `sdlc.testrunner` -- made the sentence false. The harmful error is calling production code
# a test (a false "contained"); calling a test product only inflates a count the caveat already hedges.


@pytest.mark.parametrize(
    "name",
    [
        "app.system_test.cli",  # a package that merely ends in `_test`: only a file name is read that way
        "app.testing.utils",  # `testing` is not on its own a test segment
        "testimonials.views",
        "app.latest_tests_runner",
        "app.cli",
        "app.contest",
        "app.attestation",
        "orchestrator.sdlc.testenv",  # Spine's own production modules
        "orchestrator.sdlc.testpaths",
        "orchestrator.sdlc.testrunner",
        "app/system_test/cli.py",
        "src/protests/views.py",
        "orchestrator.intake.specs",  # B139: a `specs` segment is not a test outside Ruby
        "orchestrator.sdlc.own_tests",  # B139: `*_tests` names a module about tests
        "pkg.foo_tests",
    ],
)
def test_production_code_with_test_inside_its_name_is_not_test_code(name: str) -> None:
    from orchestrator.pkg.test_rule import is_test_path

    assert not is_test_path(_module_file(name))


@pytest.mark.parametrize(
    "name",
    [
        "tests",
        "tests.test_cli",
        "tests.pkg.foo",
        "test_foo",
        "pkg.test_utils",
        "pkg.foo_test",
        "pkg.conftest",
        "pkg/foo_test.go",
        "app/foo.test.ts",
        "app/foo.spec.ts",
        "pkg/__tests__/x.js",
        "com.x.FooTest",
        "src/test/java/com/x/FooTest.java",
        "UnitTests/Functions/GetProductsFunctionTests.cs",
        "MyAppTests/Controllers/OrdersController.cs",
    ],
)
def test_the_conventions_that_name_test_code_still_do(name: str) -> None:
    from orchestrator.pkg.test_rule import is_test_path

    assert is_test_path(_module_file(name))


def test_containment_is_not_claimed_when_a_product_module_with_test_in_its_name_imports_it() -> None:
    """The user-visible half: the sentence a reader acts on."""
    from orchestrator.sdlc.builddoc import _blast_prose

    module = {
        "ref": "a.py",
        "importers": 2,
        "importer_names": ["tests.test_cli", "app.system_test.cli"],
        "test_importer_names": ["tests.test_cli"],
    }
    prose = _blast_prose({"call_graph_available": True, "modules": [module]}, "python")
    assert "Nothing in the product depends" not in prose
    assert "reaches 1 non-test module(s): app.system_test.cli" in prose


# ---- B161 / SSPN-377: section 3 says where its fault module came from ------------------------


def test_b161_section_3_says_a_spec_named_module_is_the_specs() -> None:
    from orchestrator.sdlc.builddoc import _root_cause_block
    from orchestrator.sdlc.rca import RCAReport

    block = _root_cause_block(
        RCAReport(fault_module="src/server.py", fault_origin="spec", recently_changed=True)
    )

    assert "named by the ticket" not in block
    assert "intake spec" in block
    assert "⚠" not in block  # busy is not a regression signal without a traced fault


def test_b161_section_3_says_a_ranked_module_was_ranked() -> None:
    from orchestrator.sdlc.builddoc import _root_cause_block
    from orchestrator.sdlc.rca import RCAReport

    block = _root_cause_block(RCAReport(fault_module="src/loc_worker.py", fault_origin="ranked"))

    assert "named by the ticket" not in block
    assert "ranked by search" in block


def test_b161_section_3_keeps_the_banner_for_a_traced_fault() -> None:
    from orchestrator.sdlc.builddoc import _root_cause_block
    from orchestrator.sdlc.rca import RCAReport

    block = _root_cause_block(
        RCAReport(
            fault_site="authenticate at auth.py:12",
            fault_module="auth",
            fault_origin="traced",
            recently_changed=True,
        )
    )

    assert "⚠ This module changed recently" in block


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("issue_type", "runs"), [("Story", False), ("Task", False), ("Bug", True), ("", True)]
)
async def test_b161_a_story_gets_no_root_cause_section(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, issue_type: str, runs: bool
) -> None:
    """A story has no fault. A bug, or a ticket whose type nobody stated, still gets one."""
    from orchestrator.sdlc.builddoc import build_plan
    from orchestrator.sdlc.rca import build_rca as real

    calls: list[dict[str, Any]] = []

    async def _spy(*a: Any, **k: Any) -> Any:
        calls.append(k)
        return await real(*a, **k)

    # Patched by dotted path: one import style for this module across the file (CodeQL
    # py/import-and-import-from). `build_plan` imports `build_rca` at call time, so it sees the spy.
    monkeypatch.setattr("orchestrator.sdlc.rca.build_rca", _spy)
    (tmp_path / "src.py").write_text("def helper():\n    return 1\n", encoding="utf-8")

    doc = await build_plan(
        _spec(summary="It breaks in src.py."), root=tmp_path, issue_type=issue_type, source_text="It breaks."
    )

    assert bool(calls) is runs
    if runs:
        assert calls[0]["source_text"] == "It breaks."
    else:
        assert "Hypotheses, ranked" not in doc
        assert "not a bug — root-cause analysis runs for bugs" in doc


def test_b161_the_consequence_line_does_not_credit_the_ticket_for_a_spec_or_ranked_file() -> None:
    from orchestrator.sdlc.builddoc import _root_cause_block
    from orchestrator.sdlc.rca import RCAReport

    for origin in ("spec", "ranked", "unchecked"):
        block = _root_cause_block(RCAReport(fault_module="src/server.py", fault_origin=origin))
        consequence = next(line for line in block.splitlines() if line.startswith("**Consequence:**"))
        assert "the ticket establishes" not in consequence, origin
        assert "nothing inside `src/server.py` is ruled out" in consequence, origin


def test_b161_section_3_says_when_no_ticket_text_was_kept() -> None:
    from orchestrator.sdlc.builddoc import _root_cause_block
    from orchestrator.sdlc.rca import RCAReport

    block = _root_cause_block(RCAReport(fault_module="src/server.py", fault_origin="unchecked"))

    assert "named by the ticket" not in block
    assert "no ticket text" in block


@pytest.mark.asyncio
async def test_b161_a_plan_with_no_ticket_text_does_not_credit_the_ticket(tmp_path: Path) -> None:
    """`build_plan` turned "" into "the text read is the ticket's", so a hand-written spec's file was
    labelled "named by the ticket" (B161 review)."""
    from orchestrator.sdlc.builddoc import build_plan

    (tmp_path / "src.py").write_text("def helper():\n    return 1\n", encoding="utf-8")

    doc = await build_plan(
        _spec(summary="It breaks in src.py."), root=tmp_path, issue_type="Bug", source_text=""
    )

    assert "no ticket text was kept" in doc
    assert "named by the ticket" not in doc


def test_the_band_is_the_models_own_cap_when_it_allows_less(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B172: `gpt-4o` allows 16,384 output tokens, so codegen asks for 16,384 — and §11 prices that."""
    monkeypatch.setenv("SDLC_CODEGEN_MODEL", "gpt-4o")
    md = _render(tmp_path)
    assert "between 0 and 16,384 output" in md
    assert "`gpt-4o` allows 16,384 output tokens" in md


def test_the_band_follows_the_codegen_max_tokens_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SDLC_CODEGEN_MAX_TOKENS", "8000")
    md = _render(tmp_path)
    assert "between 0 and 8,000 output" in md
    assert "SDLC_CODEGEN_MAX_TOKENS=8000" in md


def _cost_section(md: str) -> str:
    return md.split("## 11.", 1)[1].split("\n## ", 1)[0]


def test_a_prefixed_model_is_priced_as_itself(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """B183: `openai/gpt-4o` is the table's `gpt-4o`, not an unknown model priced at $0."""
    from orchestrator.core.llm import catalog

    monkeypatch.setenv("SDLC_CODEGEN_MODEL", "openai/gpt-4o")
    section = _cost_section(_render(tmp_path))
    info = catalog.describe("gpt-4o")
    assert info is not None and info.input_usd_per_mtok is not None
    assert f"| `gpt-4o` *(resolved)* | openai | {info.input_usd_per_mtok:.2f} |" in section
    assert "listed in the installed catalog as `gpt-4o`" in section
    assert "No dollar estimate" not in section


def test_a_swap_is_anchored_on_the_resolved_price_not_on_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The nine unrelated rows were "nearest to $0": the three cheapest of each provider."""
    from orchestrator.core.llm import catalog
    from orchestrator.sdlc.builddoc import _MAX_MODELS_PER_PROVIDER

    monkeypatch.setenv("SDLC_CODEGEN_MODEL", "openai/gpt-4o")
    section = _cost_section(_render(tmp_path))
    priced = [
        m
        for m in catalog.catalog()
        if m.provider == "anthropic" and m.supports_tools and (m.input_usd_per_mtok or m.output_usd_per_mtok)
    ]
    cheapest = sorted(priced, key=lambda m: (float(m.input_usd_per_mtok or 0.0), m.id))
    shown = re.findall(r"^\| `([^`]+)` \| anthropic \|", section, flags=re.MULTILINE)
    assert len(shown) == _MAX_MODELS_PER_PROVIDER
    assert shown != [m.id for m in cheapest[:_MAX_MODELS_PER_PROVIDER]]


def test_an_unknown_model_gets_no_estimate_and_no_unrelated_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SDLC_CODEGEN_MODEL", "claude-does-not-exist-9")
    section = _cost_section(_render(tmp_path))
    assert "**No dollar estimate:** `claude-does-not-exist-9` is not in the installed catalog" in section
    assert "| model | provider |" not in section
    # The token estimate needs no price, so it stays.
    assert "input tokens" in section


def test_a_priced_model_missing_from_the_chat_listing_is_still_priced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`catalog()` lists chat models by provider; a model `describe` prices but that listing omits
    is still the resolved row, not "no estimate"."""
    from orchestrator.core.llm import catalog

    monkeypatch.setenv("SDLC_CODEGEN_MODEL", "gpt-4o")
    monkeypatch.setattr(catalog, "catalog", lambda *a, **k: [])
    section = _cost_section(_render(tmp_path))
    assert "| `gpt-4o` *(resolved)* |" in section
    assert "No dollar estimate" not in section


def test_a_free_model_is_priced_at_zero_not_called_unpriced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The table lists `ollama/llama3:8b` at $0; that is a price, and ideation already reads it so."""
    monkeypatch.setenv("SDLC_CODEGEN_MODEL", "ollama/llama3:8b")
    section = _cost_section(_render(tmp_path))
    assert "No dollar estimate" not in section
    assert "*(resolved)* | ollama | 0.00 | 0.00 | $0.00–0.00 |" in section


def test_containment_does_not_fold_test_importers_across_repos() -> None:
    """B152 #2: in a merged multi-repo design two modules can share an importer *name*. In repo A it is
    a test; in repo B it is product code. The global name set called B's importer a test and claimed
    "contained"; each module's importers are now judged against that module's own test list."""
    from orchestrator.sdlc.builddoc import _blast_prose

    modules = [
        {
            "ref": "a/src/models.py",
            "module": "App.Models",
            "where": "repo-a",
            "importers": 1,
            "importer_names": ["App.Client"],
            "test_importer_names": ["App.Client"],
            "hotspots": [],
        },
        {
            "ref": "b/src/models.py",
            "module": "App.Models",
            "where": "repo-b",
            "importers": 1,
            "importer_names": ["App.Client"],
            "test_importer_names": [],
            "hotspots": [],
        },
    ]
    prose = _blast_prose({"call_graph_available": True, "modules": modules, "languages": ["python"]})
    assert "only importers are tests" not in prose
    assert "non-test module(s): App.Client" in prose
