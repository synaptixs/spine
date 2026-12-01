"""The walking skeleton: stages in order, state carried, and honest about where it stops.

These tests stub the stages' *entry points*, not their internals — the skeleton's job is
sequencing and state, and that is what should break a test when it regresses.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from orchestrator.sdlc.autorun import (
    STAGES,
    AutorunError,
    RunContext,
    autorun,
    default_artifacts_dir,
    render_summary,
)
from orchestrator.sdlc.runstate import RunRecord, RunStore


@pytest.fixture(autouse=True)
def _isolate_intake_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The intake plan is cached by source uri, and every test here uses the same uri —
    without this, the second test reads the first one's specs."""
    monkeypatch.setenv("ORCHESTRATOR_INTAKE_CACHE_DIR", str(tmp_path / "intake-cache"))
    monkeypatch.setenv("SDLC_TEST_ISOLATION", "local")


class _Spec:
    def __init__(self, intent_id: str = "intent-a", criteria: list[str] | None = None) -> None:
        self.open_questions: list[str] = []
        self.intent_id = intent_id
        self.criteria = criteria if criteria is not None else ["exports a csv"]

    def model_dump(self) -> dict[str, Any]:
        return {
            "title": "Add CSV export",
            "intent_id": self.intent_id,
            "summary": "Users need their data out",
            "acceptance_criteria": self.criteria,
        }


class _Plan:
    def __init__(
        self,
        specs: list[_Spec],
        *,
        documents: list[Any] | None = None,
        intents: list[Any] | None = None,
    ) -> None:
        self.specs = specs
        self.documents: list[Any] = documents or []
        self.intents: list[Any] = intents or []
        self.gaps: list[Any] = []
        self.blocked = False
        self.truncated = False


class _Service:
    def __init__(
        self,
        specs: list[_Spec],
        *,
        documents: list[Any] | None = None,
        intents: list[Any] | None = None,
    ) -> None:
        self._specs = specs
        self._documents = documents
        self._intents = intents

    async def analyze(self, root_id: str) -> _Plan:
        return _Plan(self._specs, documents=self._documents, intents=self._intents)


def _install(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    specs: list[_Spec] | None = None,
    documents: list[Any] | None = None,
    intents: list[Any] | None = None,
    feature: Any = None,
    calls: list[str] | None = None,
) -> dict[str, Any]:
    """Stub every stage boundary; record what the implement stage was handed."""
    seen: dict[str, Any] = {}
    monkeypatch.setattr("orchestrator.core.env.load_local_env", lambda *a, **k: 0)
    monkeypatch.setattr(
        "orchestrator.intake.factory.build_service_for",
        lambda *a, **k: _Service(
            specs if specs is not None else [_Spec()], documents=documents, intents=intents
        ),
    )

    async def _feature(source: str, **kwargs: Any) -> Any:  # noqa: ARG001
        seen["feature_kwargs"] = kwargs
        if calls is not None:
            calls.append("implement")
        if feature is not None:
            raise feature
        return SimpleNamespace(
            passed=True,
            issue_key="SSPN-42",
            branch="feat/abc/SSPN-42",
            worktree=str(tmp_path / "repo"),
            files=["src/x.py"],
            iterations=1,
            pr_url=None,
            # The implement stage hands its adapter and runner on, so review fixes the change
            # with the same tools that built it. None here: these tests stub the loop out.
            codegen=None,
            tests=None,
            coverage_withdrawn=list(seen.get("coverage_withdrawn") or []),
            coverage_withdrawn_production=list(seen.get("coverage_withdrawn_production") or []),
            own_tests_withdrawn=list(seen.get("own_tests_withdrawn") or []),
            own_tests_unsupported=bool(seen.get("own_tests_unsupported")),
            own_tests_repaired=list(seen.get("own_tests_repaired") or []),
            own_tests_decision=str(seen.get("own_tests_decision") or ""),
        )

    monkeypatch.setattr("orchestrator.sdlc.feature_runner.run_feature", _feature)
    return seen


def test_stages_run_in_order_and_record_themselves(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _install(monkeypatch, tmp_path)

    ctx = _run(tmp_path)

    assert [s.name for s in ctx.stages] == list(STAGES)
    # Review runs for real now: the stub worktree is not a git repo, so there is no diff to
    # review and the loop says so rather than pretending it reviewed something.
    assert [s.status for s in ctx.stages] == ["ok"] * 6 + ["skipped"]  # safe mode publishes nothing
    assert ctx.verdict == "PROCEED"
    assert ctx.passed


def test_one_spec_is_resolved_once_and_injected_downstream(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Intake happens here, not again inside the feature runner — otherwise the brief and
    design describe a spec the implementation might re-derive differently."""
    seen = _install(monkeypatch, tmp_path)

    ctx = _run(tmp_path)

    assert ctx.spec is not None and ctx.spec["title"] == "Add CSV export"
    assert seen["feature_kwargs"]["spec"] == ctx.spec


def test_the_design_is_handed_to_the_implement_stage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Chaining commands is not connecting them: before this the design was written to disk
    and codegen never saw it, so the agent researched, designed, then implemented as if
    neither had happened."""
    seen = _install(monkeypatch, tmp_path)

    ctx = _run(tmp_path)

    assert ctx.plan.startswith("# Design")
    assert seen["feature_kwargs"]["design"] == ctx.plan
    # ...and it is the same text the artifact holds, so what a human reads is what the model got.
    design_artifact = next(s.artifact for s in ctx.stages if s.name == "design")
    assert Path(design_artifact).read_text(encoding="utf-8") == ctx.plan


def test_the_artifacts_dir_is_handed_to_the_implement_stage_for_the_attempt_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """B72: the run's artifacts directory is where the attempt record belongs; `run_feature`
    is not given it any other way."""
    seen = _install(monkeypatch, tmp_path)

    ctx = _run(tmp_path)

    assert seen["feature_kwargs"]["record_dir"] == ctx.artifacts_dir


def test_the_design_s_edit_scope_is_handed_to_the_implement_stage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """B44: the scope the design implies reaches codegen through `run_feature`."""
    from orchestrator.sdlc.scope import EditScope

    seen = _install(monkeypatch, tmp_path)

    ctx = _run(tmp_path)

    assert isinstance(ctx.edit_scope, EditScope)
    assert seen["feature_kwargs"]["edit_scope"] is ctx.edit_scope


def test_artifacts_are_written_outside_the_repo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``understand`` ingests markdown from disk regardless of git, so a brief written into
    the working tree would become a Doc node and change the graph the next stage reads."""
    _install(monkeypatch, tmp_path)

    ctx = _run(tmp_path)

    written = [Path(s.artifact) for s in ctx.stages if s.artifact]
    # `evidence.md` where `investigation.md` used to be: since Phase 2a the investigate stage
    # reads what the graph's research nodes produced instead of rendering a second brief from a
    # second derivation of the same question.
    assert {p.name for p in written} == {
        "evidence.md",
        "validity.md",
        "design.md",
        "review.md",
    }
    repo = tmp_path / "repo"
    for path in written:
        assert path.is_file()
        assert repo not in path.parents  # never inside the repo under analysis


def test_the_default_artifact_dir_is_not_the_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPINE_RUN_ARTIFACTS", raising=False)
    assert Path.cwd() not in default_artifacts_dir("abc123").parents


def test_safe_mode_opens_no_pr_and_says_why(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The skeleton must be honest about where it stops rather than quietly doing nothing."""
    seen = _install(monkeypatch, tmp_path)

    ctx = _run(tmp_path)

    assert seen["feature_kwargs"]["live"] is False
    # Review still runs in safe mode — it reads the worktree, not a pull request, which is
    # the point: findings get fixed *before* anyone is asked to look at the change.
    review = next(s for s in ctx.stages if s.name == "review")
    assert review.status == "ok"
    assert ctx.pr_url is None


def test_a_failing_stage_stops_the_chain(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No stage runs on the back of a failed one, and the failure is recorded before raising."""
    from orchestrator.sdlc.feature_runner import FeatureRunError

    calls: list[str] = []
    _install(monkeypatch, tmp_path, feature=FeatureRunError("VERDICT: FAILED", code=1), calls=calls)

    with pytest.raises(AutorunError, match="VERDICT: FAILED") as exc:
        _run(tmp_path)

    assert exc.value.code == 1
    assert calls == ["implement"]


def test_no_specs_fails_before_any_graph_work(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _install(monkeypatch, tmp_path, specs=[])

    with pytest.raises(AutorunError, match="No specs") as exc:
        _run(tmp_path)

    assert exc.value.code == 3


def test_an_unknown_intent_names_what_is_available(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _install(monkeypatch, tmp_path, specs=[_Spec("intent-a"), _Spec("intent-b")])

    with pytest.raises(AutorunError, match="intent-a, intent-b") as exc:
        _run(tmp_path, intent_id="nope")

    assert exc.value.code == 3


def test_the_summary_reports_every_stage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _install(monkeypatch, tmp_path)

    summary = render_summary(_run(tmp_path))

    for stage in STAGES:
        assert f"| {stage} |" in summary
    assert "SSPN-42" in summary


# ---- supervisor: state, resume, one-run-per-ticket, budget (SSPN-22) --------


def test_a_run_records_itself_as_it_goes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A kill at any point must leave a findable run, not a mystery worktree."""
    _install(monkeypatch, tmp_path)
    store = RunStore(root=tmp_path / "state")

    ctx = _run(tmp_path, store=store)

    saved = store.load(ctx.run_id)
    assert saved is not None
    assert saved.status == "done" and saved.phase == "done"
    assert saved.issue_key == "SSPN-42"
    assert saved.branch == "feat/abc/SSPN-42"
    assert saved.worktree == str(tmp_path / "repo")


def test_resume_adopts_the_issue_the_previous_attempt_created(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The half that must never happen twice. A crashed run that already created a ticket is
    exactly how a duplicate got minted before `--issue` adoption existed."""
    seen = _install(monkeypatch, tmp_path)
    store = RunStore(root=tmp_path / "state")
    store.save(RunRecord(run_id="prev", source="file://./spec.md", issue_key="SSPN-77", status="running"))

    ctx = _run(tmp_path, store=store, resume="prev")

    assert ctx.run_id == "prev"
    assert seen["feature_kwargs"]["issue"] == "SSPN-77"


def test_resuming_a_run_that_does_not_exist_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install(monkeypatch, tmp_path)

    with pytest.raises(AutorunError, match="no run 'nope'") as exc:
        _run(tmp_path, store=RunStore(root=tmp_path / "state"), resume="nope")

    assert exc.value.code == 2


def test_a_second_run_cannot_take_a_held_ticket(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Two live runs on one ticket race for the same branch and the same issue."""
    import os

    _install(monkeypatch, tmp_path)
    store = RunStore(root=tmp_path / "state")
    store.save(RunRecord(run_id="held", source="s", issue_key="SSPN-5", status="running", pid=os.getpid()))

    with pytest.raises(AutorunError, match="already held by run held") as exc:
        _run(tmp_path, store=store, issue="SSPN-5")

    assert exc.value.code == 2
    assert "--resume held" in str(exc.value)  # says how to continue it


def test_an_abandoned_run_does_not_block_the_ticket(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A dead process must not hold a ticket hostage."""
    _install(monkeypatch, tmp_path)
    store = RunStore(root=tmp_path / "state")
    store.save(RunRecord(run_id="dead", source="s", issue_key="SSPN-5", status="running", pid=999_999))

    ctx = _run(tmp_path, store=store, issue="SSPN-5")

    assert ctx.passed


def test_budget_exhaustion_parks_the_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Out of money mid-change: park it with the work on a branch. Shipping half a change
    because the wallet ran dry is worse than stopping."""
    from orchestrator.core.llm import BudgetExceededError

    _install(monkeypatch, tmp_path, feature=BudgetExceededError("run cap $1.00 exhausted"))
    store = RunStore(root=tmp_path / "state")

    with pytest.raises(AutorunError, match="budget exhausted") as exc:
        _run(tmp_path, store=store, max_cost_usd=1.0)

    assert exc.value.code == 4
    parked = [r for r in store.all() if r.status == "parked"]
    assert len(parked) == 1
    assert "exhausted" in parked[0].parked_reason


def test_a_failed_run_is_recorded_as_failed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from orchestrator.sdlc.feature_runner import FeatureRunError

    _install(monkeypatch, tmp_path, feature=FeatureRunError("VERDICT: FAILED", code=1))
    store = RunStore(root=tmp_path / "state")

    with pytest.raises(AutorunError):
        _run(tmp_path, store=store)

    assert [r.status for r in store.all()] == ["failed"]


# ---- parking against a human decision (SSPN-25) ----------------------------


def test_budget_exhaustion_raises_an_approval(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from orchestrator.core.llm import BudgetExceededError
    from orchestrator.sdlc.escalate import ApprovalStore

    _install(monkeypatch, tmp_path, feature=BudgetExceededError("cap $1.00 exhausted"))
    store = RunStore(root=tmp_path / "state")

    with pytest.raises(AutorunError):
        _run(tmp_path, store=store, max_cost_usd=1.0)

    approvals = ApprovalStore(root=tmp_path / "approvals").all()
    assert len(approvals) == 1
    assert approvals[0].pending and "exhausted" in approvals[0].reason
    # The run record points at the approval, so `runs list` and `runs approvals` agree.
    assert store.all()[0].approval_id == approvals[0].approval_id


def test_a_refused_ticket_raises_an_approval(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A verdict is a decision a human owes — it parks rather than just failing."""
    from orchestrator.sdlc.escalate import ApprovalStore

    _install(
        monkeypatch,
        tmp_path,
        specs=[_Spec(criteria=["11 `Entity` nodes on this repo, one per `__tablename__`."])],
    )
    store = RunStore(root=tmp_path / "state")

    with pytest.raises(AutorunError, match="CRITERIA_WRONG"):
        _run(tmp_path, store=store)

    (approval,) = ApprovalStore(root=tmp_path / "approvals").all()
    assert approval.pending and "CRITERIA_WRONG" in approval.title


def test_an_undecided_approval_blocks_a_resume(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Without this, parking is decorative: the run stops, asks, and carries on the moment
    anyone retries it."""
    from orchestrator.sdlc.escalate import Approval, ApprovalStore

    _install(monkeypatch, tmp_path)
    runs = RunStore(root=tmp_path / "state")
    runs.save(RunRecord(run_id="parked", source="s", status="parked"))
    ApprovalStore(root=tmp_path / "approvals").save(
        Approval(approval_id="a1", run_id="parked", issue_key="", title="t", reason="budget", raised_at=1)
    )

    with pytest.raises(AutorunError, match="waiting on approval a1") as exc:
        _run(tmp_path, store=runs, resume="parked")

    assert exc.value.code == 6
    assert "sdlc runs approve a1" in str(exc.value)  # says how to unblock it


def test_an_approved_run_resumes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from orchestrator.sdlc.escalate import Approval, ApprovalStore, Decision

    _install(monkeypatch, tmp_path)
    runs = RunStore(root=tmp_path / "state")
    runs.save(RunRecord(run_id="parked", source="s", status="parked"))
    ApprovalStore(root=tmp_path / "approvals").save(
        Approval(
            approval_id="a1",
            run_id="parked",
            issue_key="",
            title="t",
            reason="budget",
            raised_at=1,
            decision=Decision.APPROVED.value,
        )
    )

    ctx = _run(tmp_path, store=runs, resume="parked")

    assert ctx.run_id == "parked" and ctx.passed


def test_a_rejected_run_does_not_resume(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Rejected means no, not "ask again later"."""
    from orchestrator.sdlc.escalate import Approval, ApprovalStore, Decision

    _install(monkeypatch, tmp_path)
    runs = RunStore(root=tmp_path / "state")
    runs.save(RunRecord(run_id="parked", source="s", status="parked"))
    ApprovalStore(root=tmp_path / "approvals").save(
        Approval(
            approval_id="a1",
            run_id="parked",
            issue_key="",
            title="t",
            reason="budget",
            raised_at=1,
            decision=Decision.REJECTED.value,
            decided_by="alice",
            note="not worth it",
        )
    )

    with pytest.raises(AutorunError, match="rejected by alice") as exc:
        _run(tmp_path, store=runs, resume="parked")

    assert exc.value.code == 6
    assert "not worth it" in str(exc.value)


# ---- a yes to "build anyway?" is read on resume (SSPN-55, B12) -------------
#
# The park asked "build anyway?", saved the answer, and nothing read it: a resume re-ran every
# stage from intake, met the same verdict and parked again. A yes now counts for the exact
# refusal it was given — and for nothing else.

_COUNT_CLAIM = "11 `Entity` nodes on this repo, one per `__tablename__`."


def _park_then_say_yes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    criteria: list[str] | None = None,
    runs: RunStore | None = None,
    issue: str | None = None,
    by: str = "alice",
) -> tuple[RunStore, str]:
    """Park a run on a refusal, then say yes to the approval it raised. Returns (runs, run id)."""
    from orchestrator.sdlc.escalate import ApprovalStore, decide

    _install(monkeypatch, tmp_path, specs=[_Spec(criteria=criteria or [_COUNT_CLAIM])])
    runs = runs or RunStore(root=tmp_path / "state")
    with pytest.raises(AutorunError):
        _run(tmp_path, store=runs, issue=issue)
    record = next(r for r in runs.all() if r.status == "parked")
    approvals = ApprovalStore(root=tmp_path / "approvals")
    (approval,) = [a for a in approvals.all() if a.run_id == record.run_id]
    decide(approval.approval_id, approved=True, store=approvals, by=by, note="reviewed the refusal")
    return runs, record.run_id


def test_a_yes_to_a_refusal_is_read_on_resume(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The defect itself: before this, the second run met the same CRITERIA_WRONG and parked
    again, whatever the answer was."""
    runs, run_id = _park_then_say_yes(monkeypatch, tmp_path)

    ctx = _run(tmp_path, store=runs, resume=run_id)

    assert ctx.passed
    (override,) = ctx.overrides
    assert override["kind"] == "verdict" and override["verdict"] == "CRITERIA_WRONG"
    assert override["decided_by"] == "alice" and override["note"] == "reviewed the refusal"
    assert override["digest"]
    validity = next(s for s in ctx.stages if s.name == "validity")
    assert "overridden by alice" in Path(validity.artifact).read_text(encoding="utf-8")
    record = runs.load(run_id)
    assert record is not None and record.overrides == [override]


def test_a_yes_does_not_carry_to_a_refusal_that_changed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The yes is bound to the exact refusal. A spec that changed between the park and the
    resume is a different refusal: it parks again, and says why the earlier yes did not apply."""
    from orchestrator.sdlc.escalate import ApprovalStore

    runs, run_id = _park_then_say_yes(monkeypatch, tmp_path)
    monkeypatch.setenv("ORCHESTRATOR_INTAKE_CACHE_DIR", str(tmp_path / "intake-cache-2"))
    _install(
        monkeypatch,
        tmp_path,
        specs=[_Spec(criteria=["12 `Entity` nodes on this repo, one per `__tablename__`."])],
    )

    with pytest.raises(AutorunError, match="CRITERIA_WRONG"):
        _run(tmp_path, store=runs, resume=run_id)

    (pending,) = [a for a in ApprovalStore(root=tmp_path / "approvals").all() if a.pending]
    assert "different refusal" in pending.reason


def test_an_approval_without_a_digest_never_counts_as_an_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Approvals saved before B12 carry no kind and no digest, so they cannot prove which refusal
    they answered. The run parks once more. (Passes before the change too: it guards the
    migration rule, not the new behaviour.)"""
    import json

    from orchestrator.sdlc.escalate import ApprovalStore

    runs, run_id = _park_then_say_yes(monkeypatch, tmp_path)
    approvals = ApprovalStore(root=tmp_path / "approvals")
    (saved,) = approvals.all()
    path = approvals.path_for(saved.approval_id)
    legacy = json.loads(path.read_text(encoding="utf-8"))
    legacy.pop("kind", None)
    legacy.pop("digest", None)
    path.write_text(json.dumps(legacy), encoding="utf-8")

    with pytest.raises(AutorunError, match="CRITERIA_WRONG"):
        _run(tmp_path, store=runs, resume=run_id)

    assert len([a for a in approvals.all() if a.pending]) == 1


def test_a_duplicate_is_never_overridden(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A second PR for a ticket that already has one is not what "build anyway" means. (Passes
    before the change too: it guards the exclusion, not the new behaviour.)"""
    from orchestrator.sdlc.escalate import ApprovalStore

    runs = RunStore(root=tmp_path / "state")
    runs.save(
        RunRecord(
            run_id="old", source="s", status="done", issue_key="SSPN-42", pr_url="https://example.test/pr/1"
        )
    )
    _, run_id = _park_then_say_yes(
        monkeypatch, tmp_path, criteria=["exports a csv"], runs=runs, issue="SSPN-42"
    )

    with pytest.raises(AutorunError, match="DUPLICATE"):
        _run(tmp_path, store=runs, resume=run_id, issue="SSPN-42")

    assert len([a for a in ApprovalStore(root=tmp_path / "approvals").all() if a.pending]) == 1
    # The gate would refuse a duplicate again whatever it was told, so the park alone cannot tell
    # "never overridden" from "overridden, then refused anyway". The record can: it must say nothing
    # was overridden, or the PR of a later run would claim an override that never happened.
    record = runs.load(run_id)
    assert record is not None and record.overrides == []


def test_a_yes_covers_only_the_refusal_it_was_given(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The gate stops at its first refusal, so a yes that skipped the gate would also skip every
    refusal behind it. Here the criteria are over the size cap *and* contain a false count: the
    first yes gets past the count and meets the size, which needs a yes of its own."""
    from orchestrator.sdlc.escalate import ApprovalStore, decide

    criteria = [_COUNT_CLAIM] + [f"behaviour {n} holds" for n in range(13)]
    runs, run_id = _park_then_say_yes(monkeypatch, tmp_path, criteria=criteria)

    with pytest.raises(AutorunError, match="TOO_BIG"):
        _run(tmp_path, store=runs, resume=run_id)

    approvals = ApprovalStore(root=tmp_path / "approvals")
    (pending,) = [a for a in approvals.all() if a.pending]
    assert "TOO_BIG" in pending.title
    decide(pending.approval_id, approved=True, store=approvals, by="alice", note="split it later")

    ctx = _run(tmp_path, store=runs, resume=run_id)

    assert [o["verdict"] for o in ctx.overrides] == ["CRITERIA_WRONG", "TOO_BIG"]


# ---- one account of the run (SSPN-26) --------------------------------------


def test_the_implement_stage_does_not_post_its_own_worklog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The supervisor owns the ledger across stages and posts once at the end. Letting the
    implement stage also post would bill the ticket twice for the same tokens — and would
    miss the review loop's fixes, which happen after it returns."""
    seen = _install(monkeypatch, tmp_path)

    _run(tmp_path)

    assert seen["feature_kwargs"]["post_worklog"] is False
    assert seen["feature_kwargs"]["ledger"] is not None


def test_the_run_shares_one_ledger_with_the_implement_stage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A ledger per stage would produce a worklog per stage, or a total that is really a
    fragment. One ledger is what makes the account whole."""
    from orchestrator.core.llm.recording import TokenLedger

    seen = _install(monkeypatch, tmp_path)

    _run(tmp_path)

    assert isinstance(seen["feature_kwargs"]["ledger"], TokenLedger)


def test_a_safe_run_posts_no_worklog(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Safe mode makes no external write, and telemetry is no exception."""
    posted: list[str] = []

    class _Jira:
        def __init__(self, *a: Any, **k: Any) -> None:
            pass

        async def add_worklog(self, issue_key: str, **kwargs: Any) -> None:
            posted.append(issue_key)

        async def aclose(self) -> None:
            return None

    _install(monkeypatch, tmp_path)
    monkeypatch.setattr("orchestrator.intake.jira.JiraAdapter", _Jira)

    _run(tmp_path)

    assert posted == []


# ---- a stage failure must reach the supervisor (SSPN-32) -------------------


def test_an_unanticipated_error_is_recorded_not_lost(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The first real run died on `CodegenError`, which no handler caught: the stage was
    never recorded, the run stayed `running` for a reaper to find hours later, and the
    operator got a traceback where a verdict belongs.

    The supervisor's promise is that a crash is recoverable. This is the case where it wasn't.
    """
    _install(monkeypatch, tmp_path, feature=RuntimeError("model output was not a JSON object"))
    store = RunStore(root=tmp_path / "state")

    with pytest.raises(AutorunError, match="RuntimeError: model output") as exc:
        _run(tmp_path, store=store)

    assert exc.value.code == 1
    (record,) = store.all()
    assert record.status == "failed"  # never left claiming to be running for a reaper to find


def test_a_recorded_failure_names_the_phase_it_died_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A run that failed somewhere is far less useful than one that failed *here*."""
    _install(monkeypatch, tmp_path, feature=RuntimeError("boom"))
    store = RunStore(root=tmp_path / "state")

    with pytest.raises(AutorunError):
        _run(tmp_path, store=store)

    (record,) = store.all()
    # The stage it *died in*, not the last one that managed to finish. The record used to say
    # `design` for a run that failed inside `implement`.
    assert record.phase == "implement"


def test_errors_that_already_carry_meaning_keep_their_handling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The catch-all must not swallow the specific handlers: a budget exhaustion still
    parks and still exits 4, rather than becoming a generic failure."""
    from orchestrator.core.llm import BudgetExceededError

    _install(monkeypatch, tmp_path, feature=BudgetExceededError("cap exhausted"))
    store = RunStore(root=tmp_path / "state")

    with pytest.raises(AutorunError, match="budget exhausted") as exc:
        _run(tmp_path, store=store, max_cost_usd=1.0)

    assert exc.value.code == 4
    assert store.all()[0].status == "parked"


# ---- helper ----------------------------------------------------------------


def _run(
    tmp_path: Path,
    *,
    intent_id: str | None = None,
    live: bool = False,
    store: Any = None,
    resume: str | None = None,
    issue: str | None = None,
    max_cost_usd: float | None = None,
    spec: dict[str, Any] | None = None,
    issue_type: str = "",
    log: Any = None,
    source: str = "file://./spec.md",
    follow_links: bool = False,
    ask_minutes: float | None = None,
) -> RunContext:
    """Run the skeleton against a tiny real repo, so the graph stages do real work."""
    import asyncio

    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    (repo / "mod.py").write_text("def export_csv(rows):\n    return rows\n", encoding="utf-8")

    return asyncio.run(
        autorun(
            source,
            intent_id=intent_id,
            root=repo,
            live=live,
            artifacts_dir=tmp_path / "artifacts",
            store=store or RunStore(root=tmp_path / "state"),
            approvals_dir=tmp_path / "approvals",
            resume=resume,
            issue=issue,
            max_cost_usd=max_cost_usd,
            spec=spec,
            issue_type=issue_type,
            log=log,
            # These tests exercise the rest of the run; the plan gate has its own below.
            plan_gate=False,
            follow_links=follow_links,
            ask_minutes=ask_minutes,
        )
    )


# --- the ticket's issue type reaches the run ----------------------------------------
#
# It did not, for the whole life of the issue-type-shaped pipeline: `FeatureSpec` forbids
# extra keys and has no field for a type, so `spec.get("issue_type")` was always "" and the
# CLI passed nothing. Every run took the `default` profile and the localization check never
# fired. These are the assertions that would have caught it — they exercise the real
# resolution, not a stubbed one.


def _typed_source(issue_type: str = "Bug", *, labels: tuple[str, ...] = ()) -> dict[str, Any]:
    """A plan shaped like a real Jira ingest: one document, one intent that links to it."""
    from orchestrator.intake.intents import Intent
    from orchestrator.intake.source import SourceDocument

    return {
        "documents": [
            SourceDocument(
                id="PROJ-1", title="Add CSV export", body="text", issue_type=issue_type, labels=labels
            )
        ],
        "intents": [Intent(id="intent-a", title="X", description="do x", source_doc_ids=["PROJ-1"])],
    }


def test_the_issue_type_travels_from_the_ticket_to_the_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install(monkeypatch, tmp_path, **_typed_source("Bug"))

    ctx = _run(tmp_path)

    assert ctx.issue_type == "Bug"
    assert ctx.case is not None and ctx.case.issue_type == "Bug"


def test_the_labels_travel_with_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Fetched by the Jira adapter since it was written, and read by nothing until now."""
    _install(monkeypatch, tmp_path, **_typed_source("Bug", labels=("sev1", "backend")))

    ctx = _run(tmp_path)

    assert ctx.labels == ("backend", "sev1"), "sorted — `select_profile` matches over this set"


def test_a_label_selects_the_profile_when_the_ticket_has_no_type(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """End of the second half of the plumbing: labels were fetched by the Jira adapter and read
    by nothing. A tracker with no type field, or a renamed dropdown, still gets its profile."""
    _install(monkeypatch, tmp_path, **_typed_source("", labels=("customer", "type:bug")))

    ctx = _run(tmp_path)

    assert ctx.issue_type == ""
    assert ctx.case is not None and ctx.case.profile == "sdlc.bug"


def test_the_tickets_own_type_still_beats_its_labels(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _install(monkeypatch, tmp_path, **_typed_source("Story", labels=("bug",)))

    ctx = _run(tmp_path)

    assert ctx.case is not None and ctx.case.profile == "sdlc.enhancement"


def test_a_typed_ticket_selects_the_matching_profile(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The point of the plumbing: `bug`/`enhancement` were unreachable in every real run."""
    _install(monkeypatch, tmp_path, **_typed_source("Story"))

    ctx = _run(tmp_path)

    assert ctx.case is not None and ctx.case.profile == "sdlc.enhancement"


def test_an_untyped_ticket_still_takes_the_default_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Unchanged behaviour for a source with no such notion — a file:// spec, a wiki page."""
    _install(monkeypatch, tmp_path)

    ctx = _run(tmp_path)

    assert ctx.issue_type == ""
    assert ctx.case is not None and ctx.case.profile == "sdlc.default"


def test_the_operator_flag_overrides_what_the_ticket_says(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install(monkeypatch, tmp_path, **_typed_source("Story"))

    ctx = _run(tmp_path, issue_type="Bug")

    assert ctx.issue_type == "Bug"
    assert ctx.case is not None and ctx.case.profile == "sdlc.bug"


def test_the_flag_is_the_only_way_to_type_an_injected_spec(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`--spec` skips intake entirely, so there is no ticket to ask."""
    _install(monkeypatch, tmp_path)
    # Words that land in the test repo (`mod.py` defines `export_csv`): typing a spec as a
    # Bug now makes the localization check live, and it refuses a bug it cannot localize.
    injected = {**_INJECTED, "title": "Add CSV export", "summary": "export_csv drops rows"}

    assert _run(tmp_path, spec=injected).issue_type == ""
    assert _run(tmp_path, spec=injected, issue_type="Bug").issue_type == "Bug"


def test_typing_a_ticket_as_a_bug_makes_the_localization_check_live(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The check has existed since Phase 3 and never once fired: it is guarded on an issue
    type nothing supplied. A Bug whose words match nothing in the graph has no fault site to
    work from, and guessing one is the failure RCA exists to avoid."""
    _install(monkeypatch, tmp_path)
    unrelated = {**_INJECTED, "title": "Keep invented criteria separable", "summary": "quarantine them"}

    with pytest.raises(AutorunError, match="UNLOCALIZED"):
        _run(tmp_path, spec=unrelated, issue_type="Bug")

    # …and the same ticket, untyped, still proceeds exactly as it did before this branch.
    assert _run(tmp_path, spec=unrelated).passed


def test_the_run_says_where_the_issue_type_came_from(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """ "Why did this run take the `default` profile?" has to be answerable from the output —
    an untyped run that says nothing is how this sat unreachable without anyone noticing."""
    _install(monkeypatch, tmp_path, **_typed_source("Bug"))
    lines: list[str] = []

    _run(tmp_path, log=lines.append)

    assert any("issue type `Bug`" in line and "PROJ-1" in line for line in lines)


def test_an_untyped_run_says_that_too(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _install(monkeypatch, tmp_path)
    lines: list[str] = []

    _run(tmp_path, log=lines.append)

    assert any("no issue type" in line for line in lines)


# --- A hand-written spec replaces intake (--spec) -----------------------------------
#
# Intake derives a spec from a source document. When the ticket's repair is a defect in
# intake itself, letting it write the specification for its own fix is circular — so the
# stage has to be skippable, and visibly so.

_INJECTED = {
    "title": "Keep invented criteria separable",
    "intent_id": "SSPN-31",
    "summary": "Intake appends inferred criteria to the stated ones.",
    "acceptance_criteria": ["A criterion the source did not state is emitted as proposed."],
}


def test_an_injected_spec_is_what_every_later_stage_sees(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen = _install(monkeypatch, tmp_path)

    ctx = _run(tmp_path, spec=dict(_INJECTED))

    assert ctx.spec is not None and ctx.spec["title"] == _INJECTED["title"]
    assert ctx.spec["acceptance_criteria"] == _INJECTED["acceptance_criteria"]
    assert seen["feature_kwargs"]["spec"] == ctx.spec, "the implement stage gets the same spec"


def test_an_injected_spec_records_intake_as_skipped_not_ok(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A run summary must never imply a source document was read when none was."""
    _install(monkeypatch, tmp_path)

    ctx = _run(tmp_path, spec=dict(_INJECTED))

    intake = next(s for s in ctx.stages if s.name == "intake")
    assert intake.status == "skipped"
    assert "spec supplied" in (intake.detail or "")


def test_a_spec_naming_another_ticket_than_its_source_is_said_not_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """D13 of Track D: the spec keys the plan gate, the run is filed against the source. When
    they name different tickets the run still proceeds as the spec — and says so, the same
    line `sdlc plan` prints for the pair."""
    _install(monkeypatch, tmp_path)
    lines: list[str] = []

    ctx = _run(tmp_path, spec=dict(_INJECTED), source="jira://SSPN-32", log=lines.append)

    assert ctx.spec is not None and ctx.spec["intent_id"] == "SSPN-31"
    assert any("WARNING" in line and "SSPN-31" in line and "SSPN-32" in line for line in lines)

    lines.clear()
    _run(tmp_path, spec=dict(_INJECTED), source="jira://SSPN-31", log=lines.append)
    assert not any("WARNING" in line for line in lines)


def test_follow_links_reaches_intake_as_its_own_analysis(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Track E, D6: `autorun --follow-links` analyses the ticket *with* its linked pages — its own
    cache entry — and without the flag nothing about the analysis changes."""
    _install(monkeypatch, tmp_path)
    import orchestrator.intake.cache as intake_cache

    seen: list[bool] = []
    real = intake_cache.analyze_cached

    async def _spy(*args: Any, follow_links: bool = False, **kwargs: Any) -> Any:
        seen.append(follow_links)
        return await real(*args, follow_links=False, **kwargs)  # the fake service takes no flag

    monkeypatch.setattr(intake_cache, "analyze_cached", _spy)
    _run(tmp_path)
    _run(tmp_path, follow_links=True)
    assert seen == [False, True]


@pytest.mark.parametrize("follow", [False, True])
def test_a_cache_hit_names_sdlc_plan_refresh_for_the_source(
    follow: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """B37, review pass 1: `autorun` has no `--refresh`, so its cache-hit line names the command
    that re-extracts that entry — with the source, and `--follow-links` for that one."""
    _install(monkeypatch, tmp_path)
    import orchestrator.intake.cache as intake_cache
    from orchestrator.intake.intents import Intent
    from orchestrator.intake.service import BacklogPlan
    from orchestrator.intake.specs import FeatureSpec

    real = intake_cache.analyze_cached
    cached = BacklogPlan(
        intents=[Intent(id="intent-a", title="t", description="d")],
        specs=[FeatureSpec(intent_id="intent-a", title="t")],
    )
    intake_cache.save_plan("file://./spec.md", cached, variant=intake_cache.FOLLOW_LINKS if follow else "")

    async def _hit(service: Any, source: str, **kwargs: Any) -> Any:
        await real(service, source, **kwargs)  # a hit: says its line through autorun's log
        return await service.analyze(source)  # the fake plan, for the stages after intake

    monkeypatch.setattr(intake_cache, "analyze_cached", _hit)
    lines: list[str] = []
    _run(tmp_path, follow_links=follow, log=lines.append)
    hint = "`sdlc plan --source file://./spec.md --refresh" + (" --follow-links" if follow else "") + "`"
    assert any("reusing cached backlog" in line and f"({hint} re-extracts)" in line for line in lines)


def test_follow_links_with_a_spec_says_it_has_nothing_to_follow(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install(monkeypatch, tmp_path)
    lines: list[str] = []
    _run(tmp_path, spec=dict(_INJECTED), follow_links=True, log=lines.append)
    assert any("--follow-links has no effect with --spec" in line for line in lines)


def test_intake_does_not_run_at_all_when_a_spec_is_given(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The point of --spec for SSPN-31: the defective stage must not execute."""
    _install(monkeypatch, tmp_path)

    def _boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("intake ran despite an injected spec")

    monkeypatch.setattr("orchestrator.intake.cache.analyze_cached", _boom)

    ctx = _run(tmp_path, spec=dict(_INJECTED))
    assert ctx.passed


def test_an_injected_spec_without_an_intent_id_still_gets_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install(monkeypatch, tmp_path)
    spec = {k: v for k, v in _INJECTED.items() if k != "intent_id"}

    ctx = _run(tmp_path, spec=spec)

    assert ctx.spec is not None and ctx.spec["intent_id"] == "injected"


# --- the journey: what happened, appended beside the plan --------------------------


def test_every_stage_appends_to_the_ticket_journey(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The run record dies with the process; the journey is what outlives it."""
    from orchestrator.sdlc.builddoc import load_journey

    _install(monkeypatch, tmp_path)
    _run(tmp_path, spec=dict(_INJECTED))

    entries = load_journey(str(_INJECTED["intent_id"]), root=tmp_path / "repo")
    stages = [e.stage for e in entries]
    assert "investigate" in stages and "design" in stages
    assert all(e.at and e.run_id for e in entries)


def test_a_withdrawn_cover_test_is_on_the_journey_outcome_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """D3 of the build-loop track: a run that withdrew its own cover test is green and less
    proven than green implies. The journey says so where the outcome is read, not in a log."""
    from orchestrator.sdlc.builddoc import load_journey

    seen = _install(monkeypatch, tmp_path)
    seen["coverage_withdrawn"] = ["tests/test_main_stdout.py"]
    _run(tmp_path, spec=dict(_INJECTED))

    implement = [
        e for e in load_journey(str(_INJECTED["intent_id"]), root=tmp_path / "repo") if e.stage == "implement"
    ]
    assert any("coverage withdrawn: test_main_stdout.py" in e.detail for e in implement), implement


def test_a_withdrawn_production_file_is_on_the_journey_outcome_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """SSPN-195: a run that took an untested production file out ships less than the model wrote.
    The journey says so where the outcome is read, beside the withdrawn tests, not in a log."""
    from orchestrator.sdlc.builddoc import load_journey

    seen = _install(monkeypatch, tmp_path)
    seen["coverage_withdrawn_production"] = ["src/geometry/line.py"]
    _run(tmp_path, spec=dict(_INJECTED))

    implement = [
        e for e in load_journey(str(_INJECTED["intent_id"]), root=tmp_path / "repo") if e.stage == "implement"
    ]
    assert any("production change withdrawn (untested): line.py" in e.detail for e in implement), implement


def test_a_change_released_with_its_own_tests_withdrawn_is_on_the_journey_outcome_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """SSPN-227: the run passed because the tests it wrote were taken out. Whoever reads the outcome later
    must see that in the same place as the other withdrawals, not only in a log."""
    from orchestrator.sdlc.builddoc import load_journey

    seen = _install(monkeypatch, tmp_path)
    seen["own_tests_withdrawn"] = ["tests/test_own.py"]
    _run(tmp_path, spec=dict(_INJECTED))

    implement = [
        e for e in load_journey(str(_INJECTED["intent_id"]), root=tmp_path / "repo") if e.stage == "implement"
    ]
    assert any("own tests withdrawn (unproven): test_own.py" in e.detail for e in implement), implement


def test_a_rescue_with_no_existing_test_behind_it_is_said_so_on_the_outcome_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from orchestrator.sdlc.builddoc import load_journey

    seen = _install(monkeypatch, tmp_path)
    seen["own_tests_withdrawn"] = ["tests/test_own.py"]
    seen["own_tests_unsupported"] = True
    _run(tmp_path, spec=dict(_INJECTED))

    implement = [
        e for e in load_journey(str(_INJECTED["intent_id"]), root=tmp_path / "repo") if e.stage == "implement"
    ]
    assert any(
        "no test could be run after they were withdrawn" in e.detail and "test_own.py" in e.detail
        for e in implement
    ), implement


def test_a_change_whose_own_test_was_repaired_is_on_the_journey_outcome_line_as_not_proof(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """SSPN-228 (C2): green because the model rewrote the test it had written; said where it is read."""
    from orchestrator.sdlc.builddoc import load_journey

    seen = _install(monkeypatch, tmp_path)
    seen["own_tests_repaired"] = ["tests/test_own.py"]
    _run(tmp_path, spec=dict(_INJECTED))

    implement = [
        e for e in load_journey(str(_INJECTED["intent_id"]), root=tmp_path / "repo") if e.stage == "implement"
    ]
    assert any("own tests repaired (not proof): test_own.py" in e.detail for e in implement), implement


def test_a_persons_decision_about_the_runs_own_tests_is_on_the_journey_outcome_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from orchestrator.sdlc.builddoc import load_journey

    seen = _install(monkeypatch, tmp_path)
    seen["own_tests_withdrawn"] = ["tests/test_own.py"]
    seen["own_tests_decision"] = "delete by alice"
    _run(tmp_path, spec=dict(_INJECTED))

    implement = [
        e for e in load_journey(str(_INJECTED["intent_id"]), root=tmp_path / "repo") if e.stage == "implement"
    ]
    assert any("decided by a person: delete by alice" in e.detail for e in implement), implement


def test_no_ask_is_handed_to_the_build_unless_a_window_was_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A person is reachable only when the operator said so: the default run never asks."""
    monkeypatch.delenv("SDLC_ASK_OWN_TESTS_MINUTES", raising=False)
    seen = _install(monkeypatch, tmp_path)

    _run(tmp_path, spec=dict(_INJECTED))

    assert seen["feature_kwargs"]["ask"] is None


def test_a_window_hands_the_build_an_ask_that_raises_an_own_test_approval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import asyncio

    from orchestrator.sdlc.escalate import ApprovalStore
    from orchestrator.sdlc.own_test_ask import OwnTestQuestion

    seen = _install(monkeypatch, tmp_path)
    real_sleep = asyncio.sleep
    monkeypatch.setattr("orchestrator.sdlc.own_test_ask.asyncio.sleep", lambda _s: real_sleep(0))
    _run(tmp_path, spec=dict(_INJECTED), ask_minutes=0.001)

    ask = seen["feature_kwargs"]["ask"]
    assert ask is not None
    question = OwnTestQuestion(("tests/test_own.py",), ("test_a",), "other", "", "read it", "FAIL: test_a")
    assert asyncio.run(ask(question)) is None  # nobody answers inside the (tiny) window

    [approval] = ApprovalStore(root=tmp_path / "approvals").all()
    assert approval.kind == "own_tests" and "tests/test_own.py" in approval.reason


def test_an_answer_is_recorded_and_the_runs_outcome_is_joined_to_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import asyncio

    from orchestrator.sdlc.escalate import ApprovalStore, decide
    from orchestrator.sdlc.own_test_ask import OwnTestQuestion
    from orchestrator.sdlc.own_test_record import load_records

    seen = _install(monkeypatch, tmp_path)
    seen["own_tests_withdrawn"] = ["tests/test_own.py"]
    real_sleep = asyncio.sleep
    answered = {"n": 0}

    async def _answer_on_first_poll(_s: float) -> None:
        if not answered["n"]:
            answered["n"] = 1
            store = ApprovalStore(root=tmp_path / "approvals")
            [pending] = [a for a in store.all() if a.pending]
            decide(pending.approval_id, approved=True, store=store, by="alice", note="", choice="delete")
        await real_sleep(0)

    monkeypatch.setattr("orchestrator.sdlc.own_test_ask.asyncio.sleep", _answer_on_first_poll)
    _run(tmp_path, spec=dict(_INJECTED), ask_minutes=1)
    question = OwnTestQuestion(
        ("tests/test_own.py",), ("test_a",), "other", "boom", "read it", "FAIL: test_a"
    )
    answer = asyncio.run(seen["feature_kwargs"]["ask"](question))
    assert answer is not None and answer.choice == "delete"

    records = load_records(tmp_path / "_interventions.jsonl")
    [rec] = records
    assert rec.choice == "delete" and rec.by == "alice" and rec.cause == "other" and rec.repo == "repo"
    assert rec.files == ("tests/test_own.py",) and rec.waited_seconds >= 0


def test_a_run_that_fails_after_a_person_was_asked_records_that_it_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import asyncio

    from orchestrator.sdlc.autorun import AutorunError
    from orchestrator.sdlc.feature_runner import FeatureRunError
    from orchestrator.sdlc.own_test_ask import OwnTestQuestion
    from orchestrator.sdlc.own_test_record import load_records

    _install(monkeypatch, tmp_path)
    real_sleep = asyncio.sleep
    monkeypatch.setattr("orchestrator.sdlc.own_test_ask.asyncio.sleep", lambda _s: real_sleep(0))

    async def _asks_then_fails(source: str, **kwargs: Any) -> Any:  # noqa: ARG001
        question = OwnTestQuestion(("tests/test_own.py",), ("test_a",), "other", "boom", "read it", "FAIL")
        await kwargs["ask"](question)  # nobody answers in the (tiny) window
        raise FeatureRunError("VERDICT: FAILED after 3 test run(s)", code=1)

    monkeypatch.setattr("orchestrator.sdlc.feature_runner.run_feature", _asks_then_fails)

    with pytest.raises(AutorunError):
        _run(tmp_path, spec=dict(_INJECTED), ask_minutes=0.001)

    [rec] = load_records(tmp_path / "_interventions.jsonl")
    assert rec.answered is False and rec.passed is False


def test_a_run_that_was_never_asked_leaves_no_outcome_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install(monkeypatch, tmp_path)

    _run(tmp_path, spec=dict(_INJECTED), ask_minutes=1)

    assert not (tmp_path / "_interventions.jsonl").exists()


def test_the_environment_sets_the_window_when_no_flag_does(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SDLC_ASK_OWN_TESTS_MINUTES", "10")
    seen = _install(monkeypatch, tmp_path)

    _run(tmp_path, spec=dict(_INJECTED))

    assert seen["feature_kwargs"]["ask"] is not None


def test_a_second_run_appends_rather_than_replacing_the_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from orchestrator.sdlc.builddoc import load_journey

    _install(monkeypatch, tmp_path)
    _run(tmp_path, spec=dict(_INJECTED))
    first = len(load_journey(str(_INJECTED["intent_id"]), root=tmp_path / "repo"))
    _run(tmp_path, spec=dict(_INJECTED))
    entries = load_journey(str(_INJECTED["intent_id"]), root=tmp_path / "repo")

    assert len(entries) > first
    assert len({e.run_id for e in entries}) == 2


def test_a_ticket_with_no_intent_id_journals_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Nothing to key it by, so nothing is written — rather than a file called '-journey'."""
    from orchestrator.sdlc.builddoc import plan_dir

    _install(monkeypatch, tmp_path)
    _run(tmp_path, spec={k: v for k, v in _INJECTED.items() if k != "intent_id"})

    written = list(plan_dir(tmp_path / "repo").glob("*-journey.jsonl"))
    assert [p.name for p in written] == ["injected-journey.jsonl"]


# ---- what the spec was derived from (N14) --------------------------------------------------


class _Overriding:
    """A service whose answers to a few questions are overridden; everything else is the real one."""

    def __init__(self, inner: Any, **answers: Any) -> None:
        self._inner, self._answers = inner, answers

    def __getattr__(self, name: str) -> Any:
        return self._answers[name] if name in self._answers else getattr(self._inner, name)


def _extracted_from(monkeypatch: pytest.MonkeyPatch, documents: list[Any]) -> None:
    """The real analysis, with the cached extraction's documents replaced by ``documents``."""
    import orchestrator.intake.cache as intake_cache

    real = intake_cache.analyze_cached

    async def _with(*args: Any, follow_links: bool = False, **kwargs: Any) -> Any:
        plan = await real(*args, follow_links=False, **kwargs)  # the fake service takes no flag
        plan.documents = documents
        return plan

    monkeypatch.setattr(intake_cache, "analyze_cached", _with)


def test_follow_links_says_which_linked_pages_the_spec_was_derived_from(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """N14 (D4, D5): autorun said nothing about linked pages, however many the budget left out."""
    from orchestrator.intake.source import SourceDocument

    _install(monkeypatch, tmp_path)
    url = "https://acme.atlassian.net/wiki/spaces/ENG/pages"
    pages = [
        SourceDocument(id=f"confluence:{i}", title=f"Linked page: P{i}", body="p" * 30_000, url=f"{url}/{i}")
        for i in range(3)
    ]
    _extracted_from(monkeypatch, [SourceDocument(id="SPEC", title="SPEC", body="t" * 32_000), *pages])
    lines: list[str] = []
    _run(tmp_path, follow_links=True, log=lines.append)
    assert (
        f"[intake] linked pages: 3 in the spec's extraction — 1 cut ({url}/0), "
        f"2 did not fit the 60,000-char budget ({url}/1, {url}/2)"
    ) in lines
    assert any(
        line.startswith("[intake] WARNING: the spec was extracted from part of the source") for line in lines
    )


def test_without_follow_links_only_a_cut_ticket_is_worth_a_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from orchestrator.intake.source import SourceDocument

    _install(monkeypatch, tmp_path)
    _extracted_from(monkeypatch, [SourceDocument(id="SPEC", title="SPEC", body="t" * 70_000)])
    lines: list[str] = []
    _run(tmp_path, log=lines.append)
    assert not any("linked pages" in line for line in lines)
    assert (
        "[intake] WARNING: the spec was extracted from part of the source — "
        "SPEC cut at the 60,000-char budget"
    ) in lines

    _extracted_from(monkeypatch, [SourceDocument(id="SPEC", title="SPEC", body="short")])
    lines.clear()
    _run(tmp_path, log=lines.append)
    assert not any("WARNING" in line for line in lines)


def test_a_source_that_holds_no_links_says_so_rather_than_counting_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Review: autorun said "none in the spec's extraction" for a source that cannot hold links,
    where `sdlc plan` says why nothing was followed."""
    import orchestrator.intake.factory as factory
    from orchestrator.intake.source import SourceDocument

    _install(monkeypatch, tmp_path)
    _extracted_from(monkeypatch, [SourceDocument(id="SPEC", title="SPEC", body="short")])
    real = factory.build_service_for

    def _no_links(*a: Any, **k: Any) -> Any:
        return _Overriding(real(*a, **k), follows_links=False)

    monkeypatch.setattr(factory, "build_service_for", _no_links)
    lines: list[str] = []
    _run(tmp_path, follow_links=True, log=lines.append)
    assert "[intake] linked pages: not followed — links are followed only for Jira tickets" in lines


def test_a_structured_source_warns_about_nothing_it_did_not_cut(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An OpenSpec change is parsed, not extracted: no model, no budget, nothing cut."""
    import orchestrator.intake.factory as factory
    from orchestrator.intake.source import SourceDocument

    _install(monkeypatch, tmp_path)
    _extracted_from(monkeypatch, [SourceDocument(id="SPEC", title="SPEC", body="t" * 70_000)])
    real = factory.build_service_for

    def _structured(*a: Any, **k: Any) -> Any:
        return _Overriding(real(*a, **k), uses_the_extractor=False)

    monkeypatch.setattr(factory, "build_service_for", _structured)
    lines: list[str] = []
    _run(tmp_path, log=lines.append)
    assert not any("WARNING" in line for line in lines)


# --- intake spend is under the run's cap and in the run's account (B32, SSPN-56) ----------------------
#
# Intake is the only planning stage that can reach a model: research runs tools that "reach no model" and
# design is called with `llm=None`. It built its own unbudgeted client, so a cap bounded the build and the
# review but not the stage that runs first, and the run record reported $0.00 for a run that had spent.


class _CostlyLLM:
    def __init__(self, cost: float = 0.30) -> None:
        self.cost, self.calls = cost, 0

    async def complete(self, messages: Any, *, model: str, **kw: Any) -> Any:  # noqa: ARG002
        from orchestrator.core.llm import CompletionResult

        self.calls += 1
        return CompletionResult(
            text="{}",
            model=model,
            prompt_tokens=100,
            completion_tokens=10,
            cost_usd=self.cost,
            latency_ms=1.0,
        )


class _SpendingService(_Service):
    def __init__(self, llm: Any, n: int) -> None:
        super().__init__([_Spec()])
        self._llm, self._n = llm, n

    async def analyze(self, root_id: str) -> _Plan:
        from orchestrator.core.llm import Message

        for _ in range(self._n):
            await self._llm.complete([Message(role="user", content="extract")], model="m")
        return await super().analyze(root_id)


def _spending_intake(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, cost: float = 0.30, n: int = 1
) -> _CostlyLLM:
    _install(monkeypatch, tmp_path)
    inner = _CostlyLLM(cost)
    monkeypatch.setattr("orchestrator.core.llm.LiteLLMClient", lambda *a, **k: inner)
    monkeypatch.setattr(
        "orchestrator.intake.factory.build_service_for",
        lambda *a, llm=None, **k: _SpendingService(llm, n),
    )
    return inner


def test_what_intake_spends_counts_toward_the_run_and_is_recorded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    inner = _spending_intake(monkeypatch, tmp_path)
    store = RunStore(root=tmp_path / "state")

    _run(tmp_path, store=store, max_cost_usd=5.0)

    assert inner.calls == 1
    (record,) = store.all()
    assert record.spent_usd == pytest.approx(0.30)


def test_a_cap_spent_during_intake_parks_the_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    inner = _spending_intake(monkeypatch, tmp_path, cost=0.30, n=3)
    store = RunStore(root=tmp_path / "state")

    with pytest.raises(AutorunError, match="budget exhausted") as exc:
        _run(tmp_path, store=store, max_cost_usd=0.25)

    assert exc.value.code == 4
    assert inner.calls == 1  # the call that crossed the cap finished; the next was refused unspent
    (record,) = store.all()
    assert record.status == "parked" and "exhausted" in record.parked_reason
    assert record.spent_usd == pytest.approx(0.30)


def test_research_and_design_never_reach_a_model(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The premise of B32's scope: intake is the only planning stage that spends. If research or design
    ever call a model, they need the budget too -- and this fails so that someone notices.

    With ``SDLC_MODEL_DESIGN`` unset, which is the default (SSPN-442); the next test is the switch on."""
    monkeypatch.delenv("SDLC_MODEL_DESIGN", raising=False)
    inner = _spending_intake(monkeypatch, tmp_path, n=0)

    ctx = _run(tmp_path, max_cost_usd=5.0)

    assert [s.name for s in ctx.stages][:1] == ["intake"] and ctx.passed
    assert inner.calls == 0


def test_with_model_design_on_design_makes_one_call_counted_in_the_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """SSPN-442 (N1, B4): with ``SDLC_MODEL_DESIGN=1`` the design stage makes exactly one model call,
    through a client on the run's own budget and ledger with a 600 s timeout -- so it counts toward the cap
    and the run's spend, like intake's. The fake answers ``{}``, which is no design, so the run falls back
    and still passes."""
    import json

    monkeypatch.setenv("SDLC_MODEL_DESIGN", "1")
    inner = _spending_intake(monkeypatch, tmp_path, n=0)
    made: list[dict[str, Any]] = []

    def _client(*_a: Any, **k: Any) -> Any:
        made.append(dict(k))
        return inner

    monkeypatch.setattr("orchestrator.core.llm.LiteLLMClient", _client)
    store = RunStore(root=tmp_path / "state")
    lines: list[str] = []

    ctx = _run(tmp_path, store=store, max_cost_usd=5.0, log=lines.append)

    assert ctx.passed
    assert inner.calls == 1
    # N4(a): `sdlc plan` keeps the rules design, so the run says the approved plan is not what it builds from.
    assert any("[design]" in line and "approved plan shows the rules design" in line for line in lines)
    assert {"request_timeout_seconds": 600} in made
    (record,) = store.all()
    assert record.spent_usd == pytest.approx(0.30)
    md = json.loads((ctx.artifacts_dir / "model-design.json").read_text(encoding="utf-8"))
    assert md["outcome"] == "fallback to rules design"


def test_a_cap_spent_before_design_parks_the_run_in_design(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """SSPN-442 N1: with ``SDLC_MODEL_DESIGN=1`` the design call is refused once the cap is spent, and the run
    parks there for a human, as it does when intake spends the cap."""
    monkeypatch.setenv("SDLC_MODEL_DESIGN", "1")
    inner = _spending_intake(monkeypatch, tmp_path, cost=0.30, n=1)
    store = RunStore(root=tmp_path / "state")

    with pytest.raises(AutorunError, match="budget exhausted") as exc:
        _run(tmp_path, store=store, max_cost_usd=0.25)

    assert exc.value.code == 4
    assert inner.calls == 1  # intake's call crossed the cap; design's was refused unspent
    (record,) = store.all()
    assert record.status == "parked" and record.phase == "design"


def test_a_used_model_design_is_what_the_build_gets(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """SSPN-442: when the model's design is used, the implement stage is handed it -- its files, its edit
    scope and its text -- and the case record says a model wrote it."""
    import json

    from orchestrator.core.llm import CompletionResult

    monkeypatch.setenv("SDLC_MODEL_DESIGN", "1")
    seen = _install(monkeypatch, tmp_path)
    reply = {
        "root_cause": "export_csv returns the rows unformatted.",
        "approach": "Write the rows as CSV inside export_csv.",
        "files_to_touch": ["mod.py"],
        "files_dropped": [],
        "interfaces": [],
        "data_changes": [],
        "risks": [],
        "test_strategy": "Assert the CSV text.",
    }

    class _Designer:
        calls = 0

        async def complete(self, messages: Any, *, model: str, **kw: Any) -> Any:  # noqa: ARG002
            _Designer.calls += 1
            return CompletionResult(
                text=json.dumps(reply),
                model=model,
                prompt_tokens=10,
                completion_tokens=5,
                cost_usd=0.01,
                latency_ms=1.0,
            )

    monkeypatch.setattr("orchestrator.core.llm.LiteLLMClient", lambda *a, **k: _Designer())
    monkeypatch.setattr("orchestrator.sdlc.codegen.resolve_codegen_model", lambda *a, **k: "claude-opus-5")

    ctx = _run(tmp_path, max_cost_usd=5.0)

    assert _Designer.calls == 1 and ctx.passed
    assert ctx.design_files == ["mod.py"]
    assert ctx.edit_scope is not None and ctx.edit_scope.allows("mod.py")
    assert "Write the rows as CSV inside export_csv." in (ctx.plan or "")
    md = json.loads((ctx.artifacts_dir / "model-design.json").read_text(encoding="utf-8"))
    assert md["outcome"] == "model design used"
    design_node = ctx.case.result("n_design") if ctx.case is not None else None
    assert design_node is not None and "model design" in design_node.detail
    assert seen is not None
