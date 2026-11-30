"""One ticket, driven through the stages Spine already has — the walking skeleton.

Every stage of this loop exists as a command: `investigate`, `design`, `sdlc feature`,
`codereview`. Nothing called them in order or carried state between them, so a human was the
connective tissue. This is the connective tissue, and nothing more: the happy path, in order,
with each stage's result recorded.

**What makes it safe to leave alone** (phases 3–5 of `docs/specs/autonomous-run-agent.md`):
the `validity` stage judges whether the ticket is worth building, and it and the design
validator park the run if not; a file-backed run record (`runstate.py`) lets `resume` pick a
run back up and adopt the issue it already created; `max_cost_usd` caps spend and parks on
exhaustion; and the `review` stage loops on its own findings. A park is an approval a human
answers, and every stage records `skipped` with a reason rather than quietly doing nothing.

**A yes to "build anyway?" is read on resume** (B12). A resume re-runs every stage from intake —
``record.phase`` is reported, not used to skip — and the validity and design stages now look for
an APPROVED approval of this run, of their own kind, whose digest is the digest of the refusal in
front of them. Such a yes is recorded as an override and the run goes on; the gate's later checks
still run, so a refusal nobody was shown needs its own yes. A refusal that changed since the yes
(a different spec, a file that moved the evidence) parks again and says so, and ``DUPLICATE`` is
never overridden. The override is written into ``validity.md``, the run record and the PR
description, with who decided and when.

**Review, then publish** (B13). The build commits locally and hands back its publishing step;
the review loop runs on that branch, its fixes are committed as their own commit, and only then
does a live run push and open the PR. A review that leaves findings unresolved opens a *draft*
listing them, leaves the ticket In Progress, and fails the run. **The budget** (B14) is
``max_cost_usd`` when given, else ``SDLC_RUN_BUDGET_USD`` ($25 by default, 0 disables); it covers
intake, the build and the review (research and design call no model, B32), and a resume
continues from what the run already spent.

**Additive by construction.** Every stage is a call into an existing entry point, unchanged: a
human can still run any of them by hand and get exactly what they get today. This module owns
sequencing and state, never behaviour.

**Artifacts go outside the repo.** The brief and design are markdown, and `understand` ingests
markdown from disk whether or not git tracks it — so writing them into the working tree would
turn a run's own notes into `Doc` nodes and change the graph the next stage reads. They land
under a run directory in the system temp dir unless ``SPINE_RUN_ARTIFACTS`` says otherwise.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, NoReturn

from orchestrator.core.digest import digest_of
from orchestrator.sdlc.proof_bundle import code_span, inert_text
from orchestrator.sdlc.proof_bundle import enabled as proof_bundle_enabled
from orchestrator.sdlc.scope import EditScope

StageStatus = Literal["ok", "skipped", "failed"]

# The order is the contract: research before design, design before code, code before review.
STAGES: tuple[str, ...] = ("intake", "investigate", "validity", "design", "implement", "review", "publish")


class AutorunError(RuntimeError):
    """The run cannot continue. ``code`` mirrors the CLI exit code."""

    def __init__(self, message: str, *, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class StageResult:
    """What one stage did — including, explicitly, when it did nothing."""

    name: str
    status: StageStatus
    detail: str
    artifact: str = ""


@dataclass
class RunContext:
    """State carried between stages, checkpointed to a ``RunRecord`` as the run goes.

    The context itself lives for one process; what survives it is the record ``checkpoint``
    writes through ``RunStore`` — phase, status, issue, spend — which is what ``resume`` loads.
    """

    run_id: str
    source: str
    live: bool
    root: Path
    artifacts_dir: Path
    issue_key: str = ""
    branch: str = ""
    worktree: str = ""
    pr_url: str | None = None
    spec: dict[str, Any] | None = None
    # What the tracker says about this ticket, resolved once at intake and read by everything
    # that is issue-type shaped: which profile runs, whether the ticket must localize, whether
    # an unbound criterion parks the run. It is *not* on the spec — a spec is written by a
    # model, and a model choosing which research a ticket gets is the one thing
    # `profile_select` exists to prevent. Empty is a legitimate answer and behaves as it
    # always did: the `default` profile, and a reason printed at intake.
    issue_type: str = ""
    labels: tuple[str, ...] = ()
    # The ticket as its source wrote it (B94). Criteria are bound one at a time, but who owns a
    # name — the reporter, defining it in their own example — is shown by the whole ticket.
    ticket_text: str = ""
    # The design, rendered — handed to codegen so the implement stage acts on what the
    # design stage decided rather than re-deriving its own view of the ticket.
    plan: str = ""
    # Where the investigation says this ticket lands. Shared with the validity gate so the
    # two cannot disagree about what the ticket is even about.
    landing: list[str] = field(default_factory=list)
    # What the design said to touch — kept structured so implement can be compared against
    # it. The rendered design (``plan``) is prose and cannot be diffed.
    design_files: list[str] = field(default_factory=list)
    # The same list as codegen's edit scope, with whether it is sure enough to enforce (B44).
    edit_scope: EditScope | None = None
    verdict: str = ""
    # Refusals a human overrode on this run (B12): one dict per yes that was read — kind,
    # verdict, digest, approval_id, decided_by, note. Said in `validity.md`, on the run record
    # and in the PR description, so a reviewer never has to ask whether the gate was bypassed.
    overrides: list[dict[str, Any]] = field(default_factory=list)
    # Set by the implement stage: the same adapter and runner that built the change also fix
    # what review finds, so the fixer knows the repo's conventions and the layout it chose.
    fixer: Any = None
    tests: Any = None
    # Set by the implement stage on a live run: the build's own publishing step (push, PR,
    # ticket), called by the publish stage once the review has had its say (B13).
    publish: Any = None
    # What the review loop left behind — clean or not, and what it could not resolve.
    review: Any = None
    # The `--review` gate, asked again about the review loop's own fixes before they are
    # committed: approving the build's diff is not approving code written after it (B13).
    gate: Any = None
    # What a resumed run had already spent when this attempt began (B14).
    spent_seed: float = 0.0
    # What the run has spent so far, for a gate that parks mid-stage (SSPN-274): the record learns the
    # spend only when a stage ends, and a person deciding a review needs it before then.
    spend: Any = None
    approvals_dir: Path | None = None
    stages: list[StageResult] = field(default_factory=list)
    # Durable state. Written after every stage, so a crash leaves a findable run rather than
    # a mystery worktree and a ticket stuck In Progress.
    record: Any = None
    store: Any = None
    # What the graph's research nodes computed. `Evidence` is the deterministic answer to
    # "what does the graph know about this ticket"; `criteria` binds each acceptance criterion
    # to a symbol in it. Both are produced before validity so a parked run keeps its evidence.
    evidence: Any = None
    criteria: Any = None
    # The run as the graph executed it — a row per node with the digest of what it produced.
    case: Any = None
    # Where the ticket lands, in full: symbol, file:line, kind, callers, owning module. `landing`
    # above keeps only the file paths, which is what the stages used to receive and the reason
    # design and codegen saw filenames where the research had proved symbols.
    landing_facts: list[Any] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(stage.status != "failed" for stage in self.stages)

    @contextlib.contextmanager
    def stage_span(self, name: str) -> Any:
        """One span per stage, under the run's own span.

        Every LLM call already emits a span; what was missing is the thing that joins them.
        Without a parent, a run that went wrong is a scatter of calls with no story — which
        stage was slow, which one failed, and what the run was doing at the time.
        """
        from orchestrator.obs import tracing

        # The phase is stamped on entry, not on result: a run that died inside `implement`
        # reported `design` — the last stage that managed to *finish* — so the record named
        # the wrong stage for the failure and nobody could tell where the money went.
        self.checkpoint(phase=name)
        with tracing.span(
            "autorun.stage",
            **{"autorun.run_id": self.run_id, "autorun.stage": name, "autorun.issue": self.issue_key},
        ):
            yield

    def record_stage(self, name: str, status: StageStatus, detail: str, artifact: str = "") -> StageResult:
        result = StageResult(name=name, status=status, detail=detail, artifact=artifact)
        self.stages.append(result)
        self.checkpoint(phase=name, status="failed" if status == "failed" else None)
        self.journal(name, status, detail)
        return result

    def journal(self, stage: str, status: str, detail: str, *, tokens: int = 0, usd: float = 0.0) -> None:
        """Append one line to this ticket's journey, beside its plan.

        Never fatal. A run that failed because it could not write its own diary would be
        the diary costing more than it is worth — and the run record already holds the
        same facts for the length of the process.
        """
        intent = str((self.spec or {}).get("intent_id") or "")
        if not intent:
            return
        try:
            from datetime import UTC, datetime

            from orchestrator.sdlc.builddoc import JourneyEntry, append_journey

            append_journey(
                JourneyEntry(
                    run_id=self.run_id,
                    stage=stage,
                    status=status,
                    detail=detail,
                    at=datetime.now(UTC).isoformat(timespec="seconds"),
                    tokens=tokens,
                    usd=usd,
                ),
                intent_id=intent,
                root=self.root,
            )
        except (OSError, ValueError):
            return

    def park(self, *, kind: str, title: str, reason: str, digest: str = "") -> Any:
        """Stop, and put the decision in front of a human.

        A parked run that nobody is told about is just a stopped run, so raising the approval
        and notifying are the same step. Notification failure never propagates: the run has
        already stopped, and an un-notified approval is still findable in `sdlc runs list`.
        """
        from orchestrator.sdlc.escalate import ApprovalStore, default_approval_dir, raise_approval

        approval = raise_approval(
            run_id=self.run_id,
            issue_key=self.issue_key,
            title=title,
            reason=reason,
            store=ApprovalStore(root=self.approvals_dir or default_approval_dir()),
            kind=kind,
            digest=digest,
        )
        self.checkpoint(status="parked", parked_reason=reason, approval_id=approval.approval_id)
        return approval

    def yes_for(self, kind: str, digest: str) -> Any:
        """The human's yes to *this exact refusal*, or ``None`` (B12).

        A yes counts when it is an APPROVED approval of this run, for this kind of park, whose
        digest is the digest of the refusal in front of us now. Not "the newest approval", and
        not any approval for the run: a yes that matched on less would carry from the refusal
        it was given to whatever the gate says next.
        """
        from orchestrator.sdlc.escalate import ApprovalStore, default_approval_dir

        store = ApprovalStore(root=self.approvals_dir or default_approval_dir())
        return next((a for a in store.decided_for(self.run_id, kind) if a.digest == digest), None)

    def stale_yes_note(self, kind: str, used: set[str], digest: str) -> str:
        """Why an earlier yes did not apply, when there is one that did not (B12).

        Empty when there is nothing to explain. A yes that *was* used on the way here (an earlier
        refusal in the same run) is not stale, so it is not mentioned.
        """
        from orchestrator.sdlc.escalate import ApprovalStore, default_approval_dir

        store = ApprovalStore(root=self.approvals_dir or default_approval_dir())
        stale = [a for a in store.decided_for(self.run_id, kind) if a.digest and a.digest not in used]
        if not stale:
            return ""
        return (
            f"Your earlier approval ({stale[0].approval_id}, refusal {stale[0].digest[:12]}) was for a "
            f"different refusal; this one is {digest[:12]}. "
        )

    def record_override(self, *, kind: str, verdict: str, digest: str, approval: Any) -> dict[str, Any]:
        """Remember that a refusal was overridden, once per refusal however often the run resumes."""
        entry = {
            "kind": kind,
            "verdict": verdict,
            "digest": digest,
            "approval_id": approval.approval_id,
            "decided_by": approval.decided_by,
            "decided_at": approval.decided_at,
            "note": approval.note,
        }
        if not any(o["kind"] == kind and o["digest"] == digest for o in self.overrides):
            self.overrides.append(entry)
        self.checkpoint(overrides=self.overrides)
        return entry

    def checkpoint(self, *, phase: str | None = None, status: str | None = None, **fields: Any) -> None:
        """Persist what we know. Cheap, and the only thing standing between a kill -9 and an
        orphaned worktree nobody can attribute."""
        if self.record is None or self.store is None:
            return
        if phase is not None:
            self.record.phase = phase
        if status is not None:
            self.record.status = status
        self.record.issue_key = self.issue_key or self.record.issue_key
        self.record.branch = self.branch or self.record.branch
        self.record.worktree = self.worktree or self.record.worktree
        self.record.pr_url = self.pr_url or self.record.pr_url
        for key, value in fields.items():
            setattr(self.record, key, value)
        self.store.save(self.record)

    def write_artifact(self, name: str, body: str) -> str:
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        path = self.artifacts_dir / name
        path.write_text(body, encoding="utf-8")
        return str(path)


def default_artifacts_dir(run_id: str) -> Path:
    """Where a run's markdown goes — outside the repo, on purpose.

    ``understand`` reads markdown from disk regardless of git, so a brief written into the
    working tree becomes a ``Doc`` node and changes the graph the next stage reads.
    """
    from orchestrator.sdlc.run_base import artifacts_base

    # Not the temp dir any more: macOS clears it on a restart, and the test logs went with it (SSPN-407).
    return artifacts_base() / run_id


async def autorun(
    source: str,
    *,
    issue: str | None = None,
    intent_id: str | None = None,
    repo: str | None = None,
    root: Path | str = ".",
    live: bool = False,
    max_refine: int = 5,
    gate: Any = None,
    review_rounds: int = 2,
    base_branch: str | None = None,
    language: str = "auto",
    issue_type: str = "",
    artifacts_dir: Path | None = None,
    approvals_dir: Path | None = None,
    resume: str | None = None,
    max_cost_usd: float | None = None,
    spec: dict[str, Any] | None = None,
    plan_gate: bool = True,
    store: Any = None,
    log: Callable[[str], None] | None = None,
    follow_links: bool = False,
    ask_minutes: float | None = None,
) -> RunContext:
    """Drive one ticket through the happy path. Safe mode by default.

    ``--safe`` makes no external write anywhere in the chain, exactly as `sdlc feature --safe`
    does today: the brief and design are written to the run directory, the code is committed
    locally, and no tracker or forge is touched.

    ``issue_type`` **overrides** what intake resolves from the ticket, and is the only way the
    ``spec=`` path can be typed at all — an injected spec has no source document behind it.
    Empty means "ask the ticket", which is the normal case.

    ``resume`` continues a run that already exists: it keeps the run id, and adopts the
    tracker issue that run already created rather than creating a second one. ``max_cost_usd``
    caps LLM spend for the run; exhausting it parks the run instead of shipping half a change.

    ``plan_gate`` refuses to build a ticket whose build document nobody approved. On by
    default: the whole point of the document is that it is read *before* code, and a gate
    that must be switched on is one nobody switches on.

    ``ask_minutes`` (default ``SDLC_ASK_OWN_TESTS_MINUTES``, else 0) is how long the build waits for a
    person when every failing test is one the run wrote and the automatic repair did not make the suite pass
    (SSPN-228). Zero, the default, means nobody is reachable: the build never asks and the labelled rescue
    applies as before.
    """
    from orchestrator.core.llm import RunBudget
    from orchestrator.sdlc.runstate import RunRecord, RunStore

    emit: Callable[[str], None] = log or (lambda _m: None)
    started = time.monotonic()
    store = store or RunStore()

    # The documented cap (B14): `--max-cost` when given, else SDLC_RUN_BUDGET_USD — $25 by
    # default, 0 to switch enforcement off. Read first: `.env` is where the docs say to set it,
    # so it is loaded before the read, and a malformed value refuses the run before any record
    # is written for it (review 1, blocker 2).
    from orchestrator.core.env import load_local_env
    from orchestrator.core.llm import run_budget_from_env

    load_local_env()
    try:
        budget = RunBudget(max_cost_usd=max_cost_usd) if max_cost_usd is not None else run_budget_from_env()
    except ValueError as exc:
        raise AutorunError(str(exc), code=2) from exc
    cap_source = "--max-cost" if max_cost_usd is not None else "SDLC_RUN_BUDGET_USD"
    # A caller-supplied test command, if any. Intake, research and design all run before the
    # feature runner would reject a malformed one, so a typo found there would cost those model
    # calls first.
    from orchestrator.sdlc.testrunner import custom_test_command

    try:
        custom_test_command()
    except ValueError as exc:
        raise AutorunError(str(exc), code=2) from exc

    record = store.load(resume) if resume else None
    if resume and record is None:
        raise AutorunError(f"no run {resume!r} to resume", code=2)
    if record is not None:
        _refuse_undecided_resume(record, approvals_dir, emit)
        emit(f"[autorun] resuming {record.run_id} · phase {record.phase or 'start'}")
        if record.issue_key:
            # The half that must not happen twice. A crashed run that had already created a
            # ticket is why `--issue` adoption exists at all.
            issue = issue or record.issue_key
            emit(f"[autorun] adopting {record.issue_key} from the previous attempt")
        record.status = "running"
        record.pid = os.getpid()
    run_id = record.run_id if record else uuid.uuid4().hex[:16]

    ctx = RunContext(
        run_id=run_id,
        source=source,
        live=live,
        root=Path(root),
        artifacts_dir=artifacts_dir or default_artifacts_dir(run_id),
    )
    if record is None:
        record = RunRecord(
            run_id=run_id,
            source=source,
            live=live,
            started_at=time.time(),
            pid=os.getpid(),
            artifacts_dir=str(ctx.artifacts_dir),
        )
    record.repo = record.repo or str(ctx.root.resolve())
    record.intent_id = record.intent_id or intent_id or str((spec or {}).get("intent_id") or "")
    # One run owns one ticket. A second run against a ticket someone else is driving would
    # race it for the same branch and the same issue — the duplicate-ticket failure again,
    # this time with two live processes.
    if issue:
        held = store.active_for_issue(issue)
        if held is not None and held.run_id != run_id:
            raise AutorunError(
                f"{issue} is already held by run {held.run_id} ({held.status}). "
                f"Resume it with --resume {held.run_id}, or reap it if its process is gone.",
                code=2,
            )
        record.issue_key = issue

    ctx.approvals_dir = approvals_dir
    ctx.gate = gate
    ctx.record, ctx.store = record, store
    ctx.issue_key = record.issue_key
    ctx.checkpoint(phase="start", status="running")
    # A gate that parks for an approval (`--gate park`, SSPN-274) asks on this run's behalf: it needs
    # the run's id, approvals and record, which exist only from here.
    ctx.spend = lambda: _spent(budget, run_id)
    attach = getattr(gate, "attach", None)
    if callable(attach):
        attach(ctx)

    from orchestrator.core.llm.recording import TokenLedger

    # One ledger for the run. The implement stage fills most of it and the review loop adds
    # to it afterwards, so the account is of the whole run rather than its middle.
    ledger = TokenLedger()
    # A resume continues from what the run already spent: a cap that resets on every resume is
    # not a cap. The journal records only this attempt's share, so section 11 does not count
    # the earlier attempt twice.
    if record.spent_usd:
        budget.spent_usd[run_id] = record.spent_usd
        ctx.spent_seed = record.spent_usd
    emit(f"[autorun] run {run_id} · source {source} · {'live' if live else 'safe'}")
    if budget.max_cost_usd > 0:
        carried = f" (${record.spent_usd:.2f} already spent)" if record.spent_usd else ""
        emit(f"[budget] cap ${budget.max_cost_usd:.2f} for this run{carried}")
    else:
        emit(f"[budget] no cap ({cap_source}=0) — spend is tracked, not enforced")

    from orchestrator.obs import tracing

    # One span for the run, one per stage beneath it. Every LLM call already emitted a span;
    # what was missing was the thing that joins them — without a parent, a run that went
    # wrong is a scatter of calls with no story.
    with tracing.span(
        "autorun.run", **{"autorun.run_id": run_id, "autorun.source": source, "autorun.live": live}
    ):
        try:
            with ctx.stage_span("intake"):
                await _stage_intake(
                    ctx,
                    intent_id=intent_id,
                    spec=spec,
                    issue_type=issue_type,
                    emit=emit,
                    follow_links=follow_links,
                    budget=budget,
                    ledger=ledger,
                )
            # Before the graph, before any spend: was this plan read and approved? The gate
            # is here rather than before intake because it needs the spec to know which plan
            # it is asking about.
            await _require_plan(ctx, enabled=plan_gate, emit=emit, language=language)
            store_graph, overview = _load_graph(ctx, emit=emit)
            # Research first, and before validity: a run that parks still leaves its Evidence
            # behind, which is the artifact a human is asked to judge the park on.
            # `ctx.issue_type`, not the parameter: intake resolved it from the ticket, and the
            # parameter is only the operator's override into that resolution.
            await _research_pass(ctx, store=store_graph, issue_type=ctx.issue_type, emit=emit)
            with ctx.stage_span("investigate"):
                _stage_investigate(ctx, store=store_graph, emit=emit)
            with ctx.stage_span("validity"):
                _stage_validity(
                    ctx, store=store_graph, issue_type=ctx.issue_type, emit=emit, overview=overview
                )
            with ctx.stage_span("design"):
                await _stage_design(
                    ctx,
                    store=store_graph,
                    overview=overview,
                    emit=emit,
                    llm=_design_client(budget, ledger),
                    budget=budget,
                )
            with ctx.stage_span("implement"):
                await _stage_implement(
                    ctx,
                    issue=issue,
                    intent_id=intent_id,
                    repo=repo,
                    max_refine=max_refine,
                    gate=gate,
                    base_branch=base_branch,
                    language=language,
                    budget=budget,
                    ledger=ledger,
                    emit=emit,
                    ask_minutes=ask_minutes,
                )
            with ctx.stage_span("review"):
                await _stage_review(
                    ctx,
                    fixer=ctx.fixer,
                    tests=ctx.tests,
                    max_rounds=review_rounds,
                    budget=budget,
                    emit=emit,
                )
            with ctx.stage_span("publish"):
                await _stage_publish(ctx, emit=emit)
        except AutorunError:
            # Already recorded by the stage that raised it: re-raise untouched so exit codes,
            # parking and approvals survive.
            raise
        except Exception as exc:
            # Everything nobody anticipated — a model returning unparseable JSON, a git
            # failure, a network blip. Without this the error escapes the supervisor
            # entirely: no stage recorded, no checkpoint, a run left claiming to be running
            # for the reaper to find hours later, and a traceback where a verdict belongs.
            phase = ctx.record.phase if ctx.record is not None else "run"
            ctx.record_stage(phase or "run", "failed", f"unexpected {type(exc).__name__}: {exc}")
            # Spend, on the way out. A run that died is exactly the one whose cost you need:
            # the record used to say $0.00 for a run that had made three LLM calls, which
            # makes "what does this cost" unanswerable from the thing built to answer it.
            ctx.checkpoint(status="failed", spent_usd=_spent(budget, ctx.run_id))
            emit(f"[autorun] {type(exc).__name__}: {exc}")
            await _log_run_cost(ctx, ledger=ledger, started=started, verdict="FAILED", emit=emit)
            _journal_outcome(ctx, ledger=ledger, budget=budget, verdict="FAILED")
            raise AutorunError(f"{type(exc).__name__}: {exc}", code=1) from exc
        finally:
            # Written on every path — done, parked, or crashed. A record that only appears on
            # success cannot tell "clean" from "never ran".
            _write_case(ctx)

    # A run whose review left findings unresolved has published a draft at most; it did not
    # pass, and the record, the verdict and the exit code all say so (B13).
    verdict = "PASSED" if ctx.passed else "FAILED"
    ctx.checkpoint(phase="done", status="done" if ctx.passed else "failed", spent_usd=_spent(budget, run_id))
    await _log_run_cost(ctx, ledger=ledger, started=started, verdict=verdict, emit=emit)
    _journal_outcome(ctx, ledger=ledger, budget=budget, verdict=verdict)
    emit(f"[autorun] artifacts in {ctx.artifacts_dir}")
    return ctx


def _journal_outcome(ctx: RunContext, *, ledger: Any, budget: Any, verdict: str) -> None:
    """The line the estimate is eventually judged against: what this run cost, and where it got.

    Section 11 promises a cost *estimate*; this is the actual, recorded per run so the two
    can be compared later instead of the estimate being graded by the thing that produced it.
    """
    spent = max(_spent(budget, ctx.run_id) - ctx.spent_seed, 0.0)
    try:
        total = ledger.total()
        tokens, usage_note, cost_note = total.total_tokens, total.usage_note, total.cost_note
    except (AttributeError, TypeError):  # pragma: no cover — a ledger that cannot total
        tokens, usage_note, cost_note = 0, "", ""
    where = f" · {ctx.pr_url}" if ctx.pr_url else (f" · {ctx.branch}" if ctx.branch else "")
    # A 0 the provider did not report is not the same line as a 0 that was measured (B81).
    token_text = f"{tokens:,} tokens" + (f" ({usage_note})" if usage_note else "")
    usd_text = f"${spent:.2f}" + (f" ({cost_note})" if cost_note else "")
    ctx.journal(
        "run",
        "ok" if verdict == "PASSED" else "failed",
        f"{verdict} — {token_text}, {usd_text}{where}",
        tokens=tokens,
        usd=spent,
    )


async def _log_run_cost(
    ctx: RunContext, *, ledger: Any, started: float, verdict: str, emit: Callable[[str], None]
) -> None:
    """Post one worklog for the whole run. Live only, and never fatal.

    Telemetry is not the work: a tracker that rejects the worklog leaves a line in the log,
    not a failed run whose change was already built.
    """
    if not ctx.live or not ctx.issue_key:
        return
    from httpx import HTTPError

    from orchestrator.intake.jira import IssueTrackerError, JiraAdapter, JiraConfig
    from orchestrator.sdlc.telemetry import jira_duration, render_run_worklog

    elapsed = time.monotonic() - started
    body = render_run_worklog(
        ledger,
        seconds=elapsed,
        verdict=verdict,
        stages=[(s.name, s.status, s.detail) for s in ctx.stages],
        review=next((s.detail for s in ctx.stages if s.name == "review"), ""),
    )
    jira = JiraAdapter(JiraConfig(dry_run=False))
    try:
        await jira.add_worklog(ctx.issue_key, time_spent=jira_duration(elapsed), comment=body)
        total = ledger.total()
        gap = f" ({total.usage_note})" if total.usage_note else ""
        emit(f"[jira] worklog on {ctx.issue_key}: {total.total_tokens:,} tokens{gap} across the run")
    except (IssueTrackerError, HTTPError, OSError) as exc:
        emit(f"[jira] could not log run cost on {ctx.issue_key}: {exc}")
    finally:
        await jira.aclose()


def _spent(budget: Any, run_id: str) -> float:
    return float(budget.spent(run_id)) if budget is not None else 0.0


def _park_on_budget(
    ctx: RunContext, stage: str, exc: Exception, *, budget: Any, emit: Callable[[str], None]
) -> NoReturn:
    """The cap ran out in ``stage``: park the run for a human, and stop.

    Whatever was built so far is on its branch; whether to raise the cap or drop the run is not
    this code's call, and shipping half a change because the wallet ran dry would be worse.
    """
    ctx.record_stage(stage, "failed", f"budget exhausted: {exc}")
    ctx.checkpoint(spent_usd=_spent(budget, ctx.run_id))
    approval = ctx.park(
        kind="budget", title="budget exhausted — raise the cap or drop the run?", reason=str(exc)
    )
    emit(f"[approval] {approval.approval_id} raised{' and notified' if approval.notified else ''}")
    raise AutorunError(
        f"budget exhausted — run parked: {exc}. Resume it with --resume {ctx.run_id} and a "
        "higher --max-cost.",
        code=4,
    ) from exc


def _refuse_undecided_resume(record: Any, approvals_dir: Path | None, emit: Callable[[str], None]) -> None:
    """A parked run resumes when a human has answered, and not before.

    Resuming past an undecided approval would make parking decorative — the run would stop,
    ask, and then carry on regardless the moment anyone retried it.
    """
    from orchestrator.sdlc.escalate import OWN_TEST_KIND, ApprovalStore, Decision, default_approval_dir

    store = ApprovalStore(root=approvals_dir or default_approval_dir())
    # An own-test question is answered (or given up on) inside the run that asked it; it never gates a resume.
    approval = store.for_run(record.run_id, ignoring=OWN_TEST_KIND)
    if approval is None or not approval.pending:
        if approval is not None and approval.decision == Decision.REJECTED.value:
            raise AutorunError(
                f"run {record.run_id} was rejected by {approval.decided_by or 'a human'}"
                + (f": {approval.note}" if approval.note else ""),
                code=6,
            )
        return
    overdue = " (overdue)" if approval.overdue else ""
    raise AutorunError(
        f"run {record.run_id} is waiting on approval {approval.approval_id}{overdue}: "
        f"{approval.reason}. Decide it with `sdlc runs approve {approval.approval_id}` "
        "(or --reject) before resuming.",
        code=6,
    )


async def _require_plan(
    ctx: RunContext, *, enabled: bool, emit: Callable[[str], None], language: str = "auto"
) -> None:
    """Refuse to build a ticket whose plan nobody approved.

    On by default, because a gate that has to be switched on is one nobody switches on.
    ``--no-plan-gate`` exists for the flows that predate it and for a repo that has not
    adopted plans yet; skipping is said out loud rather than passing in silence.

    A refusal parks rather than fails: the ticket is fine, the review has not happened.
    """
    from orchestrator.sdlc.builddoc import PlanNotApprovedError, require_approved_plan

    if not enabled:
        # Said, not recorded: a skipped gate is not a stage that ran, and putting it in the
        # stage list would misreport the shape of every run that opts out.
        emit("[plan] gate skipped (--no-plan-gate) — nothing was reviewed before this run")
        return
    try:
        from orchestrator.sdlc.toolchains import resolve_language

        approval = await require_approved_plan(
            ctx.spec or {}, root=ctx.root, language=resolve_language(ctx.root, language)
        )
    except PlanNotApprovedError as exc:
        ctx.record_stage("plan", "failed", str(exc))
        ctx.checkpoint(status="parked", parked_reason=str(exc))
        emit(f"[plan] {exc}")
        raise AutorunError(str(exc), code=6) from exc
    ctx.record_stage("plan", "ok", f"approved by {approval.decided_by} on {approval.decided_at}")
    emit(f"[plan] approved by {approval.decided_by or 'a human'} on {approval.decided_at}")


# ---- stages ----------------------------------------------------------------


def _adopt_issue_type(
    ctx: RunContext, issue_type: str, *, origin: str, detail: str = "", emit: Callable[[str], None]
) -> None:
    """Record the resolved issue type on the run, and say where it came from.

    Always emits, including when nothing resolved. "Why did this run take the `default`
    profile?" has to be answerable from the run's own output; an untyped run that says
    nothing is how the whole issue-type-shaped pipeline sat unreachable without anyone
    noticing.
    """
    resolved = issue_type.strip()
    ctx.issue_type = resolved
    if resolved:
        emit(f"[intake] issue type `{resolved}`" + (f" (from {origin})" if origin else ""))
        return
    emit("[intake] no issue type" + (f" — {detail}" if detail else ""))


async def _stage_intake(
    ctx: RunContext,
    *,
    intent_id: str | None,
    spec: dict[str, Any] | None = None,
    issue_type: str = "",
    emit: Callable[[str], None],
    follow_links: bool = False,
    budget: Any = None,
    ledger: Any = None,
) -> None:
    """Resolve the source to one spec, once, and hand it to every later stage.

    ``run_feature`` can do its own intake, but then the brief and design would be written for
    a spec the implementation stage might re-derive differently. Resolving here and injecting
    it keeps all four stages talking about the same thing.

    A caller-supplied ``spec`` replaces that derivation outright: intake does not run, and
    the stage records *skipped* rather than *ok*, so the summary never implies a source
    document was read. The source URI is still what the run is filed against.

    It is also where the ticket's **issue type** is resolved, from the plan's own documents
    (:func:`orchestrator.intake.ticket_meta.resolve_ticket_meta`). Once, here, so every later
    stage reads one answer: the profile selector and the validity gate disagreeing about
    whether a ticket is a bug would be a defect visible from neither side alone.

    **This is the one planning stage that spends by default**: research runs tools that reach no
    model, and design calls one only with ``SDLC_MODEL_DESIGN=1`` (SSPN-442), through a client on
    the same budget and ledger. Its model calls go through the run's own client, so they count
    toward the cap, are refused once it is spent, and appear in the run's ledger (B32).
    """
    if spec is not None:
        ctx.spec = dict(spec)
        ctx.spec.setdefault("intent_id", intent_id or "injected")
        from orchestrator.sdlc.spec_file import spec_source_mismatch

        # The spec keys the plan gate and the run is filed against the source: say so when the
        # two name different tickets, the same line `sdlc plan` prints for the same pair.
        mismatch = spec_source_mismatch(ctx.spec, ctx.source)
        if mismatch:
            emit(f"[intake] WARNING: {mismatch}")
        # An injected spec has no source document behind it, so `--issue-type` is the only
        # way this path can reach the bug profile at all. Silence here is what made a
        # spec-file run untyped and unexplained.
        _adopt_issue_type(ctx, issue_type, origin="--issue-type", emit=emit)
        if follow_links:
            # Nothing to follow into: the spec is given, and the gate reads the ticket text the
            # plan saved — `sdlc plan --follow-links` is where linked pages are read.
            emit("[intake] --follow-links has no effect with --spec; plan with it instead")
        ctx.record_stage("intake", "skipped", "spec supplied by the caller")
        emit(f"[intake] skipped — spec supplied: {ctx.spec.get('title', '')}")
        return

    import contextlib

    from orchestrator.core.env import load_local_env
    from orchestrator.core.llm import BudgetedLLMClient, BudgetExceededError, LiteLLMClient
    from orchestrator.core.llm.recording import RecordingLLMClient
    from orchestrator.intake.cache import analyze_cached
    from orchestrator.intake.factory import IntakeNotConfiguredError, build_service_for, source_read_errors
    from orchestrator.intake.service import parse_source_uri
    from orchestrator.intake.ticket_meta import resolve_ticket_meta

    load_local_env()
    parse_source_uri(ctx.source)
    # The run's client: budgeted (when the run has a cap) and recording into the run's ledger.
    inner: Any = LiteLLMClient()
    if budget is not None:
        inner = BudgetedLLMClient(inner, budget)
    client = RecordingLLMClient(inner, ledger=ledger) if ledger is not None else RecordingLLMClient(inner)
    try:
        service = build_service_for(ctx.source, dry_run=True, llm=client)
    except IntakeNotConfiguredError as exc:
        ctx.record_stage("intake", "failed", str(exc))
        raise AutorunError(str(exc), code=2) from exc
    from orchestrator.sdlc.spec_context import attach_repo_context

    attach_repo_context(service, ctx.root)  # the same aid `sdlc plan` gives (NSS-1243)

    # `--follow-links` is a different extraction — the ticket *and* its linked pages — so it reads
    # and writes its own cache entry; the plan gate re-derives against the `source.txt` the plan
    # saved, so a run and a plan made with different flags are different plans, and say so.
    # Attribute the spend to this run, as the implement and review stages do: without the scope it
    # lands on the shared "unscoped" bucket and the run record reports $0.00.
    scope = budget.activate(ctx.run_id) if budget is not None else contextlib.nullcontext()
    try:
        with scope, client.stage("intake"):
            plan = await analyze_cached(
                service,
                ctx.source,
                refresh=False,
                log=emit,
                follow_links=follow_links,
                # `autorun` has no `--refresh` — it re-checks the approval right after intake, so a
                # refresh here could only park it — so its hint names the command that has (B37, D1).
                refresh_hint=f"`sdlc plan --source {ctx.source} --refresh"
                + (" --follow-links" if follow_links else "")
                + "` re-extracts",
            )
    except BudgetExceededError as exc:
        _park_on_budget(ctx, "intake", exc, budget=budget, emit=emit)
    except IntakeNotConfiguredError as exc:
        ctx.record_stage("intake", "failed", str(exc))
        raise AutorunError(str(exc), code=2) from exc
    except source_read_errors() as exc:
        why = f"could not read {ctx.source} — {type(exc).__name__}: {exc}"
        ctx.record_stage("intake", "failed", why)
        raise AutorunError(why, code=2) from exc
    if not plan.specs:
        ctx.record_stage("intake", "failed", "no specs derived from the source")
        raise AutorunError("No specs derived from the source — nothing to implement.", code=3)
    _say_what_the_spec_saw(plan.documents, service=service, follow_links=follow_links, emit=emit)

    chosen = next((s for s in plan.specs if s.intent_id == intent_id), None) if intent_id else plan.specs[0]
    if chosen is None:
        ids = ", ".join(s.intent_id for s in plan.specs)
        ctx.record_stage("intake", "failed", f"intent {intent_id!r} not found")
        raise AutorunError(f"Intent {intent_id!r} not found. Available: {ids}", code=3)

    # The same backfill `sdlc plan` applies to a spec cached before `open_questions` existed (B174):
    # the approval gate re-renders the plan from this spec, so without it the run parks forever.
    from orchestrator.intake.specs import with_open_questions

    chosen = with_open_questions(chosen, plan.intents)
    ctx.spec = chosen.model_dump()
    ctx.ticket_text = "\n\n".join(d.body for d in plan.documents if getattr(d, "body", ""))
    if issue_type.strip():
        _adopt_issue_type(ctx, issue_type, origin="--issue-type", emit=emit)
    else:
        meta = resolve_ticket_meta(plan, chosen)
        ctx.labels = meta.labels
        _adopt_issue_type(ctx, meta.issue_type, origin=meta.origin, detail=meta.detail, emit=emit)
    ctx.record_stage("intake", "ok", f"spec: {ctx.spec.get('title', '')}")
    emit(f"[intake] {ctx.spec.get('title', '')} (intent {ctx.spec.get('intent_id', '')})")


def _say_what_the_spec_saw(
    documents: list[Any], *, service: Any, follow_links: bool, emit: Callable[[str], None]
) -> None:
    """N14 (D4, D5): which linked pages, and how much of the ticket, the spec was derived from.

    Computed from the cached extraction's own documents — the bounded bodies the extractor was
    given — so it describes the spec this run builds, not a fresh read of the ticket. Pages that
    could not be read never reached the extraction; `sdlc plan --follow-links` names those. A
    structured source (OpenSpec) is parsed, never extracted: no budget, so nothing to report cut.
    """
    from orchestrator.intake.follow_links import extraction_warning, linked_in_extraction
    from orchestrator.intake.intents import extraction_fit

    if follow_links and not getattr(service, "follows_links", True):
        emit("[intake] linked pages: not followed — links are followed only for Jira tickets")
    if not getattr(service, "uses_the_extractor", True):
        return
    fit = extraction_fit(documents)
    if follow_links and getattr(service, "follows_links", True):
        emit(f"[intake] linked pages: {linked_in_extraction(fit)}")
    lost = extraction_warning(fit)
    if lost:
        emit(f"[intake] WARNING: {lost}")


# The imperative path, kept for one release. A migration with no way back is one nobody can
# roll back at 2am — see `docs/specs/graphir-sdlc-workflow.md`, Phase 2a.
_IMPERATIVE_ENV = "SPINE_SDLC_IMPERATIVE"

# Node ids in the profile, so the two paths agree on what to call each step.
_N_INVESTIGATE, _N_RCA, _N_BLAST, _N_CHURN, _N_VALIDITY = (
    "n_investigate",
    "n_rca",
    "n_blast_radius",
    "n_churn",
    "n_validity",
)


def _imperative() -> bool:
    """True when the operator has asked for the pre-graph path."""
    return (os.getenv(_IMPERATIVE_ENV) or "").strip().lower() in {"1", "true", "yes", "on"}


async def _research_pass(
    ctx: RunContext, *, store: Any, issue_type: str, emit: Callable[[str], None]
) -> None:
    """Run the graph's research nodes for real, and bind the ticket's criteria to what they found.

    Phase 1 ran these in shadow and threw the answers away. Here they *are* the run's research:
    `investigate`, `rca` and `blast_radius` execute through the tool registry, compose into
    `Evidence`, and every downstream stage reads that instead of re-deriving its own view.

    Nothing in here calls a language model, so it costs nothing. It is reproducible at a commit and,
    when hybrid search's meaning leg runs, at the pinned local embedding model the evidence names. It
    runs before validity so a parked run still leaves its Evidence behind — that artifact is what a
    human is being asked to judge the park on.
    """
    from orchestrator.pkg.criteria_binding import bind_criteria
    from orchestrator.runtime.tool_registry import default_registry
    from orchestrator.sdlc.case import Case
    from orchestrator.sdlc.evidence import (
        evidence_from_parts,
        landing_files,
        rca_problem,
        render_evidence_md,
        to_dict,
    )
    from orchestrator.sdlc.profile_select import select_profile
    from orchestrator.sdlc.profiles import load_profile, profile_names

    spec = ctx.spec or {}
    title, summary = str(spec.get("title", "")), str(spec.get("summary", ""))
    # No `spec.get("issue_type")` fallback: `FeatureSpec` forbids extra keys and has no such
    # field, so that read was always "" and made an unreachable path look supplied.
    resolved_type = issue_type
    ctx.case = Case(
        run_id=ctx.run_id,
        issue_key=ctx.issue_key,
        issue_type=resolved_type,
        title=title,
        mode="imperative" if _imperative() else "graph",
    )

    try:
        from orchestrator.ir.validator import IRValidator

        # Which research this ticket gets is a lookup on its issue type, not a judgement — and
        # it stays one. A model choosing would make the Evidence unreproducible at a commit,
        # which is the guarantee everything downstream rests on.
        # Labels are the fallback, not an override: `select_profile` reads them only where the
        # issue type maps to nothing. They have been fetched with every Jira issue since the
        # adapter was written and read by nothing until now.
        selection = select_profile(resolved_type, labels=ctx.labels, available=profile_names(ctx.root))
        emit(f"[research] {selection.reason}")
        ir = load_profile(selection.profile, ctx.root)
        report = await IRValidator().validate(ir)
        ctx.case.profile = ir.metadata.id
        if not report.ok:
            # A profile that does not validate is a packaging bug. Say so and fall through to
            # the imperative stages rather than running a graph nobody checked.
            emit(f"[research] profile {ir.metadata.id} failed validation — {len(report.failures)} rule(s)")
            ctx.case.record(_N_INVESTIGATE, kind="tool", status="failed", detail="profile invalid")
            return

        registry = default_registry()
        # Each node is timed. The clock is *reported*, never computed with — `Case.digest()`
        # excludes `seconds` precisely so that measuring a run cannot change what the run is.
        # Every node row read 0.00s before this, which made "where did the time go" a question
        # the artifact built to answer could not answer.
        started = time.monotonic()
        investigate = await registry.run(
            "sdlc.investigate", store=store, title=title, problem=summary, root=ctx.root
        )
        ctx.case.record(
            _N_INVESTIGATE,
            kind="tool",
            status="ok",
            digest=investigate.digest,
            tool=investigate.name,
            detail=f"{len(investigate.value.get('landing') or [])} landing site(s)",
            seconds=time.monotonic() - started,
        )

        # The enhancement profile has no `n_rca`: root-cause analysis localizes a symptom, and
        # a feature request has none, so it would resolve nothing and print "not localized" — an
        # empty section that reads as a finding. Recorded as *skipped for this issue type*,
        # which is a different statement from "we ran it and found nothing".
        rca_value: dict[str, Any] = {}
        if any(node.id == _N_RCA for node in ir.spec.nodes):
            started = time.monotonic()
            rca = await registry.run(
                "sdlc.rca", store=store, problem=rca_problem(title, summary), root=ctx.root
            )
            rca_value = rca.value
            ctx.case.record(
                _N_RCA,
                kind="tool",
                status="ok",
                digest=rca.digest,
                tool=rca.name,
                detail=rca.value.get("fault_site") or "not localized",
                seconds=time.monotonic() - started,
            )
        else:
            ctx.case.record(
                _N_RCA,
                kind="tool",
                status="skipped",
                detail=f"not run for issue type `{selection.issue_type or 'unset'}`",
            )

        files = landing_files(list(investigate.value.get("landing") or []))
        started = time.monotonic()
        blast = await registry.run("sdlc.blast_radius", store=store, files=list(files))
        ctx.case.record(
            _N_BLAST,
            kind="tool",
            status="ok",
            digest=blast.digest,
            tool=blast.name,
            detail=f"{len(blast.value.get('modules') or [])} module(s) from {len(files)} landing file(s)",
            seconds=time.monotonic() - started,
        )

        # The churn node, where the profile declares one. `bug` and `default` get the same
        # question answered inside `n_rca`, keyed to the fault site; this is the landing-site
        # reading, which is what an enhancement can have. One implementation behind both.
        churn_value: dict[str, Any] = {}
        if any(node.id == _N_CHURN for node in ir.spec.nodes):
            started = time.monotonic()
            churn = await registry.run("sdlc.churn", files=list(files), root=ctx.root)
            churn_value = churn.value
            ctx.case.record(
                _N_CHURN,
                kind="tool",
                status="ok",
                digest=churn.digest,
                tool=churn.name,
                detail=f"{len(churn.value.get('files') or [])} of {len(files)} landing file(s) "
                f"changed in the last {churn.value.get('commits', 0)} commits",
                seconds=time.monotonic() - started,
            )

        evidence = evidence_from_parts(
            title=title,
            problem=summary,
            issue_type=resolved_type,
            investigate=investigate.value,
            rca=rca_value,
            blast=blast.value,
            churn=churn_value,
        )
        ctx.evidence = evidence
        ctx.case.evidence = to_dict(evidence)
        ev_path = ctx.write_artifact("evidence.md", render_evidence_md(evidence))
        ctx.write_artifact("evidence.json", json.dumps(to_dict(evidence), indent=2, sort_keys=True))

        binding = bind_criteria(
            spec, store=store, evidence_files=evidence.files, root=ctx.root, ticket_text=ctx.ticket_text
        )
        ctx.criteria = binding
        ctx.case.criteria = binding.to_dict()
        ctx.write_artifact("criteria.md", binding.render())

        # Which ranking produced the landing sites, on the line a reader of the run sees first. A run with
        # no embedding model ranks with three legs, and saying so here is what stops that being silent.
        ranked = "ranked lexically"
        if evidence.retrieval:
            ranked = f"ranked by hybrid search ({evidence.retrieval})"
        emit(
            f"[research] {len(evidence.landing)} landing site(s), {len(evidence.files)} file(s), "
            f"{ranked}, rca {evidence.rca.get('fault_site') or 'not localized'} · {ev_path}"
        )
        emit(
            f"[criteria] {len(binding.bound)} bound · {len(binding.unbound)} unbound · "
            f"{len(binding.no_claim)} not a code claim"
        )
        if not evidence.grounded:
            emit("[research] the graph has no grounded nodes — evidence is empty, not clean")
    except Exception as exc:  # noqa: BLE001 — research must never take the run down with it
        ctx.case.record(_N_INVESTIGATE, kind="tool", status="failed", detail=f"{type(exc).__name__}: {exc}")
        emit(f"[research] skipped — {type(exc).__name__}: {exc}")


def _write_case(ctx: RunContext) -> None:
    """Persist the Case on every path — done, parked, or crashed.

    A file that only appears on success cannot tell "clean" from "never ran".
    """
    if ctx.case is None:
        return
    with contextlib.suppress(Exception):
        ctx.case.write(ctx.artifacts_dir / "case.json")


def _load_graph(ctx: RunContext, *, emit: Callable[[str], None]) -> tuple[Any, dict[str, Any]]:
    """One extraction, shared by investigate and design.

    Both stages want the same graph of the same commit; extracting twice would be slower and,
    on a tree that changed underneath, inconsistent.
    """
    from orchestrator.pkg import FactStore, load_or_extract
    from orchestrator.pkg.overview import build_overview

    batch = load_or_extract(ctx.root)
    emit(f"[graph] {len(batch.nodes)} nodes, {len(batch.edges)} edges")
    return FactStore(batch), build_overview(batch)


def _stage_investigate(ctx: RunContext, *, store: Any, emit: Callable[[str], None]) -> None:
    """Where this ticket lands in the code.

    In graph mode the `n_investigate` tool has already answered this and its answer is in
    `ctx.evidence`; the stage reads it rather than calling `build_investigation` a second time.
    Re-deriving would give the run two views of the same question and no way to know which one
    design was built on — the defect this phase closes, in miniature.
    """
    if ctx.evidence is not None and not _imperative():
        _adopt_evidence(ctx, emit=emit)
        return

    from orchestrator.sdlc.design import _query_text
    from orchestrator.sdlc.investigate import build_investigation, render_investigation_md
    from orchestrator.sdlc.landings import landing_set

    spec = ctx.spec or {}
    investigation = build_investigation(
        str(spec.get("title", "")),
        _query_text(spec, title=False),
        store=store,
        root=ctx.root,
        stage="autorun",
    )
    path = ctx.write_artifact("investigation.md", render_investigation_md(investigation))
    ctx.landing_facts = list(getattr(investigation, "landing", []) or [])
    # The landing *set*, not every file the brief lists: graph mode hands the gate the same set
    # (`evidence.landing_files`), so the two paths cannot disagree about a ticket's size (B88).
    ctx.landing = list(landing_set(ctx.landing_facts))
    landed = len(ctx.landing_facts)
    ctx.record_stage("investigate", "ok", f"{landed} symbol(s) this ticket lands on", path)
    emit(f"[investigate] {landed} symbol(s) · {path}")


def _adopt_evidence(ctx: RunContext, *, emit: Callable[[str], None]) -> None:
    """Take the research nodes' answer as the run's answer.

    `landing_facts` keeps the whole fact — symbol, `file:line`, kind, caller count, owning
    module — where `landing` keeps only file paths. Both exist because the file list is what
    `assess` and the context budget already consume; the facts are what design and codegen get
    instead of filenames. Defect 3.
    """
    evidence = ctx.evidence
    ctx.landing_facts = list(evidence.landing)
    ctx.landing = list(evidence.files)
    path = str(ctx.artifacts_dir / "evidence.md")
    ctx.record_stage(
        "investigate",
        "ok",
        f"{len(ctx.landing_facts)} symbol(s) this ticket lands on (from the graph)",
        path,
    )
    emit(f"[investigate] {len(ctx.landing_facts)} symbol(s) · {path}")


# Passes the validity stage makes at most: one per distinct refusal a yes can clear. The gate has
# six checks that a yes can clear (invariants, countable claims, unbound criteria, localization, size,
# context budget; a duplicate is never cleared), and each pass clears at least one, so this is never
# the limit in practice; it is here so a bug cannot turn the loop into a hang.
_MAX_OVERRIDES = 8


def _stage_validity(
    ctx: RunContext,
    *,
    store: Any,
    issue_type: str,
    emit: Callable[[str], None],
    overview: dict[str, Any] | None = None,
) -> None:
    """Is this ticket worth building, and is what it says about the code true?

    The only stage that can stop a run before any code is written, and the reason the agent
    is trustworthy at all: a ticket claiming eleven entities where the source has seven
    would otherwise be built to a false premise, pass its own tests, and be wrong.
    """
    from orchestrator.sdlc.codegen import _MAX_CONTEXT_BYTES
    from orchestrator.sdlc.design import gate_file_set
    from orchestrator.sdlc.landings import design_file_set
    from orchestrator.sdlc.validity import Finding, Verdict, assess, refusal_digest

    started = time.monotonic()
    # SSPN-231: codegen is shown the design's files, and the design that follows this stage is
    # deterministic, so the context budget is weighed against the files it will propose: stated paths
    # first, then the landing reading. B89's estimate (the files of the first eight landing rows) is the
    # fallback for a design that proposes nothing: it counted files the fix does not need and never
    # counted a path the ticket names. Both modes fill `landing_facts`, so one site serves them; with no
    # rows either there is nothing to estimate from, and the gate weighs the landing as before.
    context_files: tuple[str, ...] | None = gate_file_set(
        ctx.spec or {}, store=store, root=ctx.root, overview=overview
    ) or (design_file_set(ctx.landing_facts) if ctx.landing_facts else None)
    accepted: list[Finding] = []  # findings a human already said "build anyway" to (B12)
    used: set[str] = set()  # digests of the refusals this run got past on the way here
    overridden: list[tuple[Any, dict[str, Any]]] = []  # (the refusal as shown, its override)
    # Each pass either meets a refusal nobody has answered, and stops there, or one a human has
    # said yes to *in these exact words*, and goes on to the checks behind it. A yes therefore
    # covers the refusal it was given and no other: the gate stops at its first failing check, so
    # the one after it has never been shown to anyone.
    for _ in range(_MAX_OVERRIDES):
        assessment = assess(
            ctx.spec or {},
            store=store,
            landing=ctx.landing,
            issue_type=issue_type,
            issue_key=ctx.issue_key,
            prior_runs=ctx.store.all() if ctx.store is not None else [],
            # The gate can only weigh the context budget if it can measure the files. Passing
            # codegen's own constant keeps the two from drifting: raise the budget there and
            # the gate follows.
            root=ctx.root,
            context_budget=_MAX_CONTEXT_BYTES,
            context_files=context_files,
            # One gate, one verdict. An unbound criterion is a false premise in exactly the way a
            # false count is, and a second refusal path would give the parity gate two answers.
            criteria=None if _imperative() else ctx.criteria,
            accepted=accepted,
        )
        if assessment.verdict is Verdict.PROCEED or assessment.verdict is Verdict.DUPLICATE:
            break  # DUPLICATE is never overridden: a second PR is not what "build anyway" means
        digest = refusal_digest(assessment)
        yes = ctx.yes_for("verdict", digest)
        if yes is None:
            break
        used.add(digest)
        accepted.extend(assessment.findings)
        entry = ctx.record_override(
            kind="verdict", verdict=assessment.verdict.value, digest=digest, approval=yes
        )
        overridden.append((assessment, entry))
        emit(f"[validity] {assessment.verdict.value} overridden by {yes.decided_by} ({digest[:12]})")
    ctx.verdict = assessment.verdict.value
    if ctx.case is not None:
        ctx.case.record(
            _N_VALIDITY,
            kind="tool",
            status="ok" if assessment.verdict is Verdict.PROCEED else "failed",
            digest=digest_of(
                {
                    "verdict": assessment.verdict.value,
                    "findings": [
                        {"check": f.check, "detail": f.detail, "evidence": f.evidence}
                        for f in assessment.findings
                    ],
                }
            ),
            tool="sdlc.validity",
            detail=assessment.verdict.value,
            seconds=time.monotonic() - started,
        )
    body = assessment.render()
    if overridden:
        # The refusal as it was shown, and who said yes to it: validity.md is the first place a
        # reviewer looks, and the gate having been bypassed belongs there.
        body += "\n\n## Overridden refusals\n"
        for shown, entry in overridden:
            when = f" on {_utc_date(entry['decided_at'])}" if entry.get("decided_at") else ""
            body += (
                f"\n### {entry['verdict']} — overridden by {entry['decided_by'] or 'unknown'}{when}\n\n"
                f"{shown.render()}\n\n"
                f"- digest `{entry['digest']}`\n- approval `{entry['approval_id']}`\n"
                f"- note: {entry['note'] or '—'}\n"
            )
    path = ctx.write_artifact("validity.md", body)

    if assessment.verdict is Verdict.PROCEED:
        if overridden:
            names = ", ".join(entry["verdict"] for _, entry in overridden)
            ctx.record_stage(
                "validity", "ok", f"PROCEED over {len(overridden)} overridden refusal(s): {names}", path
            )
        else:
            ctx.record_stage("validity", "ok", "PROCEED — nothing contradicts the code", path)
        emit("[validity] PROCEED")
        return

    detail = "; ".join(f.detail for f in assessment.findings) or assessment.verdict.value
    ctx.record_stage("validity", "failed", f"{assessment.verdict.value}: {detail}", path)
    # Parked, not failed: a refused ticket is a decision waiting for a human, and the run
    # keeps its evidence so the human is not asked to take the agent's word for it.
    ctx.checkpoint(verdict=ctx.verdict)
    digest = refusal_digest(assessment)
    # If the human already answered a refusal that is not this one, say so rather than asking
    # again as if they never had.
    why = ctx.stale_yes_note("verdict", used, digest) if assessment.verdict is not Verdict.DUPLICATE else ""
    approval = ctx.park(
        kind="verdict",
        title=f"{assessment.verdict.value} — build anyway?",
        reason=why + detail,
        digest=digest,
    )
    emit(f"[validity] {assessment.verdict.value} — {detail}")
    if why:
        emit(f"[validity] {why.strip()}")
    emit(f"[approval] {approval.approval_id} raised{' and notified' if approval.notified else ''}")
    emit(f"[validity] evidence in {path}")
    raise AutorunError(f"{assessment.verdict.value}: {detail} — run parked, nothing was built.", code=5)


def _design_client(budget: Any, ledger: Any) -> Any:
    """The design stage's model client, or ``None`` while ``SDLC_MODEL_DESIGN`` is off (the default).

    On the run's own budget and ledger, like intake's, so the call counts toward the cap, is refused
    once it is spent, and appears in the run's account (SSPN-442 N1). Its own client only for the
    longer timeout: a design prompt carries whole files, and one timed out at the 300 s default.
    """
    from orchestrator.sdlc import model_design

    if not model_design.enabled():
        return None
    from orchestrator.core.llm import BudgetedLLMClient, LiteLLMClient
    from orchestrator.core.llm.recording import RecordingLLMClient

    inner: Any = LiteLLMClient(request_timeout_seconds=model_design.DESIGN_TIMEOUT_SECONDS)
    if budget is not None:
        inner = BudgetedLLMClient(inner, budget)
    return RecordingLLMClient(inner, ledger=ledger) if ledger is not None else RecordingLLMClient(inner)


async def _stage_design(
    ctx: RunContext,
    *,
    store: Any,
    overview: dict[str, Any],
    emit: Callable[[str], None],
    llm: Any = None,
    budget: Any = None,
) -> None:
    from orchestrator.core.llm import BudgetExceededError
    from orchestrator.sdlc.design import produce_design, render_design_md

    spec = ctx.spec or {}
    # A model writes the design only when `SDLC_MODEL_DESIGN` is on (`_design_client`, SSPN-442):
    # research's Evidence and the code go to it, the rules design is the floor, and any failure
    # returns the rules design. Off — the default — this stage calls no model and the design is
    # the deterministic one, runnable with no provider configured. The validator below runs on
    # either.
    #
    # The blast radius is **supplied, not computed**. `produce_design` used to call
    # `impact.blast_radius` on its own `files_to_touch`, so the impact analysis described the
    # files the design had guessed at — a faithful analysis of a fiction whenever the guess was
    # wrong, and it read as verification. Evidence computed the real one from where the ticket
    # lands. Defect 2.
    blast = (ctx.evidence.blast_radius if ctx.evidence is not None else None) if not _imperative() else None
    started = time.monotonic()
    model_record: list[dict[str, Any]] = []
    scope = (
        budget.activate(ctx.run_id) if (llm is not None and budget is not None) else contextlib.nullcontext()
    )
    label = llm.stage("design") if llm is not None and hasattr(llm, "stage") else contextlib.nullcontext()
    try:
        with scope, label:
            design = await produce_design(
                spec,
                overview=overview,
                store=store,
                llm=llm,
                root=ctx.root,
                blast_radius=blast,
                evidence=ctx.evidence if llm is not None else None,
                model_record=model_record if llm is not None else None,
            )
    except BudgetExceededError as exc:
        _park_on_budget(ctx, "design", exc, budget=budget, emit=emit)
    model_note = ""
    if model_record:
        record = model_record[0]
        ctx.write_artifact("model-design.json", json.dumps(record, indent=2, default=str))
        used = record.get("outcome") == "model design used"
        model_note = "; model design" if used else "; rules design (model fallback)"
        why = "" if used else f" — fell back to the rules design: {record.get('error', '')}"
        # N4(a): `sdlc plan` keeps the rules design, so say that what is built from differs from it.
        emit(f"[design] model design (SDLC_MODEL_DESIGN=1){why}; the approved plan shows the rules design")
    rendered = render_design_md(spec, design)
    path = ctx.write_artifact("design.md", rendered)
    ctx.design_files = [str(f) for f in (design.get("files_to_touch") or [])]
    ctx.edit_scope = EditScope.from_design(design, spec)
    touched = len(design.get("files_to_touch") or [])
    # The validator on design's output edge — the clause the promotion rule requires before this
    # node may ever call a model. It runs whether or not one wrote the design: a deterministic
    # design naming a directory that does not exist is wrong for the same reason a hallucinated
    # one is, and a guard that only switches on for model output has never been exercised by the
    # time it first matters.
    from orchestrator.sdlc.design_validator import reference_digest, validate_design

    validation = validate_design(design, store=store, root=ctx.root)
    digest = reference_digest(validation) if not validation.ok else ""
    # A human's "build anyway" to *these* invented references (B12), or nothing. With the switch off
    # the stage is deterministic, so the same design gives the same digest on a resume. With it on, a
    # resume asks the model again; a design naming different invented references is a different
    # digest, and the yes does not carry to it (`stale_yes_note` says so) — a yes covers what was read.
    yes = ctx.yes_for("design", digest) if digest else None
    body = validation.render()
    if yes is not None:
        entry = ctx.record_override(kind="design", verdict="DESIGN_UNGROUNDED", digest=digest, approval=yes)
        when = f" on {_utc_date(entry['decided_at'])}" if entry.get("decided_at") else ""
        body += (
            f"\n\n## Overridden refusal\n\nOverridden by {entry['decided_by'] or 'unknown'}{when}.\n\n"
            f"- digest `{digest}`\n- approval `{entry['approval_id']}`\n- note: {entry['note'] or '—'}\n"
        )
        emit(f"[design] invented reference(s) overridden by {yes.decided_by} ({digest[:12]})")
    ref_path = ctx.write_artifact("design-references.md", body)
    if ctx.case is not None:
        ctx.case.record(
            "n_design",
            kind="agent",
            status="ok" if validation.ok or yes is not None else "failed",
            digest=digest_of(design),
            detail=f"{touched} file(s) proposed"
            + model_note
            + ("" if blast is None else "; blast radius from Evidence")
            + (
                ""
                if validation.ok
                else f"; {len(validation.findings)} invented reference(s)"
                + (" (overridden)" if yes is not None else "")
            ),
            seconds=time.monotonic() - started,
        )
    if not validation.ok and yes is None:
        detail = "; ".join(f"{f.named} — {f.detail}" for f in validation.findings)
        ctx.record_stage("design", "failed", f"invented reference(s): {detail}", ref_path)
        # Parked rather than failed, like a refused ticket: the design may be salvageable and a
        # human is the one who can say. The evidence is on disk either way.
        ctx.checkpoint(verdict="DESIGN_UNGROUNDED")
        # If the human already answered a design that is not this one, say so rather than
        # asking again as if they never had.
        why = ctx.stale_yes_note("design", set(), digest)
        approval = ctx.park(
            kind="design",
            title="the design names code that does not exist — build anyway?",
            reason=why + detail,
            digest=digest,
        )
        emit(f"[design] {len(validation.findings)} invented reference(s) — {detail}")
        if why:
            emit(f"[design] {why.strip()}")
        emit(f"[approval] {approval.approval_id} raised")
        raise AutorunError(
            f"design names code that does not exist: {detail} — run parked, nothing was built.",
            code=5,
        )
    # Carried into the implement stage. Writing an artifact nobody reads is the difference
    # between chaining commands and connecting them.
    ctx.plan = rendered
    ctx.record_stage(
        "design",
        "ok",
        f"{touched} file(s) proposed"
        + (" — over overridden invented reference(s)" if yes is not None else ""),
        path,
    )
    emit(f"[design] {touched} file(s) proposed · {path}")


async def _stage_implement(
    ctx: RunContext,
    *,
    issue: str | None,
    intent_id: str | None,
    repo: str | None,
    max_refine: int,
    gate: Any,
    base_branch: str | None,
    language: str,
    budget: Any,
    ledger: Any,
    emit: Callable[[str], None],
    ask_minutes: float | None = None,
) -> None:
    """Codegen, tests and (live) the PR — `sdlc feature`, unchanged, with our spec injected."""
    import contextlib

    from orchestrator.core.llm import BudgetExceededError
    from orchestrator.sdlc.feature_runner import FeatureRunError, run_feature

    # Attribute spend to this run. Without it every charge lands on the shared "unscoped"
    # bucket, the cap is enforced against the wrong total, and the run record reports $0.00
    # for a run that spent real money.
    scope = budget.activate(ctx.run_id) if budget is not None else contextlib.nullcontext()
    from orchestrator.sdlc.escalate import ApprovalStore, default_approval_dir
    from orchestrator.sdlc.own_test_ask import ask_window_seconds, make_ask

    # SSPN-228: a person is reachable only when the operator set a window. None otherwise: the build
    # never asks.
    approvals = ApprovalStore(root=ctx.approvals_dir or default_approval_dir())
    interventions = approvals.root.parent / "_interventions.jsonl"  # P4b: what people answered, kept
    asked_here: list[bool] = []

    def _remember(question: Any, approval_id: str, answer: Any, waited: float) -> None:
        from orchestrator.sdlc.own_test_record import InterventionRecord, append_record

        asked_here.append(True)
        append_record(
            interventions,
            InterventionRecord(
                run_id=ctx.run_id,
                approval_id=approval_id,
                issue_key=ctx.issue_key or "",
                repo=ctx.root.name,
                cause=question.cause,
                evidence=question.evidence,
                files=tuple(question.files),
                names=tuple(question.names),
                choice=answer.choice if answer else "",
                note=answer.note if answer else "",
                by=answer.by if answer else "",
                waited_seconds=round(waited, 1),
            ),
        )

    def _outcome(passed: bool, label: str = "") -> None:
        if asked_here:
            from orchestrator.sdlc.own_test_record import append_outcome

            with contextlib.suppress(OSError):
                append_outcome(interventions, run_id=ctx.run_id, passed=passed, label=label)

    ask = make_ask(
        store=approvals,
        run_id=ctx.run_id,
        issue_key=ctx.issue_key or "",
        window_seconds=ask_window_seconds(ask_minutes),
        checkpoint=ctx.checkpoint,
        on_result=_remember,
    )
    try:
        with scope:
            result = await run_feature(
                ctx.source,
                intent_id=intent_id,
                repo=repo,
                max_refine=max_refine,
                gate=gate,
                ask=ask,
                live=ctx.live,
                issue=issue,
                design=ctx.plan,
                edit_scope=ctx.edit_scope,
                base_branch=base_branch,
                language=language,
                spec=ctx.spec,
                budget=budget,
                ledger=ledger,
                # This run's worklog covers every stage and is posted once, at the end.
                post_worklog=False,
                log=emit,
                # The review comes before the PR: the build hands its publishing step back
                # instead of opening the PR itself (B13).
                publish=False,
                # B72: the attempt record and the test runs are kept with the run's other artifacts.
                record_dir=ctx.artifacts_dir,
            )
    except BudgetExceededError as exc:
        # Out of money mid-change. Park it: the work so far is on a branch and a human can
        # decide whether to raise the cap or drop it. Shipping half a change would be worse.
        _park_on_budget(ctx, "implement", exc, budget=budget, emit=emit)
    except FeatureRunError as exc:
        _outcome(False)
        ctx.record_stage("implement", "failed", str(exc))
        # What it spent, so a resume continues from it rather than from $0 (B14).
        ctx.checkpoint(status="failed", spent_usd=_spent(budget, ctx.run_id))
        raise AutorunError(str(exc), code=exc.code) from exc

    _outcome(
        True,
        "withdrawn"
        if getattr(result, "own_tests_withdrawn", ())
        else "repaired"
        if getattr(result, "own_tests_repaired", ())
        else "",
    )
    ctx.issue_key = result.issue_key
    ctx.branch = result.branch
    ctx.worktree = result.worktree
    ctx.pr_url = result.pr_url
    ctx.fixer, ctx.tests = result.codegen, result.tests
    ctx.publish = getattr(result, "publish", None)
    # A withdrawn cover test rides on the outcome line: the run is green, and less proven than
    # green implies. Anyone reading the journey later must see that in the same place.
    withdrawn = ", ".join(Path(f).name for f in getattr(result, "coverage_withdrawn", ()))
    # SSPN-195: production files taken out because no test exercised them. The patch is smaller than
    # the model wrote; that is said here, beside the withdrawn tests, never only in the log.
    withdrawn_production = ", ".join(
        Path(f).name for f in getattr(result, "coverage_withdrawn_production", ())
    )
    # SSPN-227: the run is green because the tests it wrote were taken out; said where the outcome is read.
    own_withdrawn = ", ".join(Path(f).name for f in getattr(result, "own_tests_withdrawn", ()))
    own_basis = (
        ", no test could be run after they were withdrawn"
        if getattr(result, "own_tests_unsupported", False)
        else ""
    )
    # SSPN-228: green because the model rewrote a test it had written after it failed; the test is not proof.
    own_repaired = ", ".join(Path(f).name for f in getattr(result, "own_tests_repaired", ()))
    # SSPN-228 (P4a): a person was asked about the run's own tests and decided; their name goes where it
    # is read.
    own_decision = str(getattr(result, "own_tests_decision", "") or "")
    ctx.record_stage(
        "implement",
        "ok",
        f"{len(result.files)} file(s) changed on {result.branch} after {result.iterations} test run(s)"
        + (f"; own tests withdrawn (unproven{own_basis}): {own_withdrawn}" if own_withdrawn else "")
        + (f"; own tests repaired (not proof): {own_repaired}" if own_repaired else "")
        + (f"; own tests decided by a person: {own_decision}" if own_decision else "")
        + (f"; coverage withdrawn: {withdrawn}" if withdrawn else "")
        + (
            f"; production change withdrawn (untested): {withdrawn_production}"
            if withdrawn_production
            else ""
        ),
    )
    # The disagreement, if there is one, is the most valuable line in the journey: a run
    # that quietly edited three files nobody planned is visible today only by reading the
    # diff. It is journalled, never used to fail the run — implement may well be right.
    from orchestrator.sdlc.builddoc import design_disagreement

    drift = design_disagreement(ctx.design_files, [str(f) for f in result.files])
    if drift:
        ctx.journal("implement", "ok", drift)
        emit(f"[implement] {drift}")


async def _stage_review(
    ctx: RunContext,
    *,
    fixer: Any,
    tests: Any,
    max_rounds: int,
    emit: Callable[[str], None],
    budget: Any = None,
) -> None:
    """Review the change and fix what it finds, before anyone is asked to look at it.

    Runs on the worktree diff rather than a pull request: a loop that waited for a PR could
    never fix anything *before* opening one, which is the entire point. The fixes are
    committed as their own commit, so the PR opened next carries them and shows what the
    loop changed (B13). The fixer is the build's own adapter, so its calls are charged to
    this run's budget, not to a shared bucket (B14).
    """
    from orchestrator.core.llm import BudgetExceededError
    from orchestrator.sdlc import reviewloop
    from orchestrator.sdlc.feature_runner import _changed_files, commit_worktree

    if not ctx.worktree:
        ctx.record_stage("review", "skipped", "no worktree to review")
        emit("[review] skipped — nothing was built")
        return

    scope = budget.activate(ctx.run_id) if budget is not None else contextlib.nullcontext()
    try:
        with scope:
            outcome = await reviewloop.review_and_fix(
                path=ctx.worktree,
                spec=ctx.spec or {},
                issue_key=ctx.issue_key,
                fixer=fixer,
                tests=tests,
                max_rounds=max_rounds,
            )
    except BudgetExceededError as exc:
        # Same as a build that ran out: the change is on its branch, unpublished, and a human
        # decides whether to raise the cap or drop it.
        _park_on_budget(ctx, "review", exc, budget=budget, emit=emit)
    except Exception as exc:  # noqa: BLE001 — a crashed review must not strand a green build
        # The build was tested and committed before the review began. A review that crashed
        # leaves edits nobody tested: discard them and publish the build as a draft, rather
        # than failing a run whose change is sound and leaving no PR at all (review 1, S2).
        await _discard_review_edits(ctx.worktree)
        outcome = reviewloop.LoopResult(
            stopped=f"the review crashed ({type(exc).__name__}: {exc}) — its edits were discarded",
            clean=False,
        )
    ctx.review = outcome
    # What the review actually left in the worktree — not what the loop reported: the gate and
    # the commit are about every changed file, including one a fix created and did not name.
    edited = sorted(await _changed_files(Path(ctx.worktree))) if outcome.rounds else []
    if edited and outcome.rounds and outcome.rounds[-1].tests_passed is False:
        # The loop stopped because a fix turned the suite red. The build before it was green;
        # publish that, not a change nobody can run (review 1, S1).
        await _discard_review_edits(ctx.worktree)
        outcome.stopped += " — the review's edits were discarded; the PR carries the tested build"
        outcome.clean = False
        edited = []
    if edited and ctx.gate is not None:
        emit(f"[review] asking again — the review changed {', '.join(edited)} after you approved the build")
        if not await ctx.gate(Path(ctx.worktree), edited):
            await _discard_review_edits(ctx.worktree)
            outcome.stopped += " — its fixes were declined at the --review gate and discarded"
            outcome.clean = False
            edited = []
    if edited:
        try:
            committed = await commit_worktree(ctx.worktree, f"{ctx.issue_key}: review fixes")
        except RuntimeError as exc:
            await _discard_review_edits(ctx.worktree)
            outcome.stopped += f" — the fixes could not be committed ({exc}) and were discarded"
            outcome.clean = False
            committed = False
        if committed:
            emit(f"[review] committed the fixes to {', '.join(edited)}")
    path = ctx.write_artifact("review.md", outcome.render())
    detail = f"{outcome.stopped}"
    if outcome.remaining:
        detail += f" · {len(outcome.remaining)} unresolved"
    if outcome.deferred:
        detail += f" · {len(outcome.deferred)} for a human"
    ctx.record_stage("review", "ok" if outcome.clean else "failed", detail, path)
    emit(f"[review] {detail}")


async def _discard_review_edits(worktree: str | None) -> None:
    """Put the worktree back to the committed build: every edit the review loop made, tracked
    or new, is dropped. The worktree is the run's own; nothing else writes there."""
    if not worktree:
        return
    for argv in (["git", "reset", "--hard", "--quiet", "HEAD"], ["git", "clean", "-fdq"]):
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=worktree, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        await proc.wait()


def _utc_date(epoch: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(epoch))


# Run and operator text in the PR note is shown as typed (B97); this is the most of any one piece it keeps.
_NOTE_TEXT_CHARS = 4000


def _override_note(overrides: list[dict[str, Any]]) -> str:
    """The PR-description paragraph for refusals a person overrode, or nothing."""
    if not overrides:
        return ""
    lines = ["**Gate overridden — this change was built over a refusal a person approved:**"]
    for o in overrides:
        by = inert_text(o.get("decided_by") or "unknown", _NOTE_TEXT_CHARS)
        when = f" on {_utc_date(o['decided_at'])}" if o.get("decided_at") else ""
        why = f" — {inert_text(o['note'], _NOTE_TEXT_CHARS)}" if o.get("note") else ""
        lines.append(
            f"- {o['verdict']} ({o['kind']} gate), approved by {by}{when}, "
            f"refusal `{str(o['digest'])[:12]}`{why}"
        )
    return "\n".join(lines)


async def _stage_publish(ctx: RunContext, *, emit: Callable[[str], None]) -> None:
    """Open the PR — after the review, with its fixes committed (B13).

    A review that left findings unresolved publishes a **draft** whose body lists them: the
    change is there for a human to finish, not for a reviewer to approve, and the ticket stays
    In Progress. The run is not a pass either way — the review stage already said so.
    """
    if not ctx.live:
        ctx.record_stage("publish", "skipped", "safe mode — committed locally, nothing pushed")
        return
    if ctx.publish is None:
        ctx.record_stage("publish", "skipped", "nothing to publish — the build did not hand back a PR step")
        return
    review = ctx.review
    clean = review is None or bool(getattr(review, "clean", False))
    note = ""
    if not clean:
        unresolved = [
            f"- {f.severity.value} {code_span(f.path, tail=f':{f.line}')}"
            f" — {inert_text(f.message, _NOTE_TEXT_CHARS)}"
            for f in review.remaining
        ]
        # Why it stopped comes first: "a fix broke the tests", "the review crashed", "declined at
        # the gate" — the list alone would not say whether the tests are green.
        note = (
            "**Draft — the automated review did not finish clean:** "
            f"{inert_text(review.stopped, _NOTE_TEXT_CHARS)}"
        )
        if unresolved:
            note += "\n\n**Unresolved:**\n" + "\n".join(unresolved)
    elif review is not None and proof_bundle_enabled():
        # A clean review says so; one that never ran says nothing (no review is not a clean one).
        # The line belongs to the proof bundle: with it off the PR is as it was before it existed.
        rounds = len(getattr(review, "rounds", None) or [])
        note = "**Automated review:** clean" + (f" after {rounds} round(s)." if rounds else ".")
    # A change built over a refusal says so in its own description (B12): the reviewer who reads
    # only the PR must not have to ask whether the gate was bypassed, or by whom.
    note = "\n\n".join(part for part in (note, _override_note(ctx.overrides)) if part)
    ctx.pr_url = await ctx.publish(draft=not clean, note=note, review=review)
    detail = f"PR opened: {ctx.pr_url}" if clean else f"draft PR opened — {review.stopped}: {ctx.pr_url}"
    ctx.record_stage("publish", "ok", detail)
    emit(f"[publish] {detail}")


def render_summary(ctx: RunContext) -> str:
    """One table: what ran, what it did, where the artifact is."""
    lines = [
        f"run {ctx.run_id} · {'live' if ctx.live else 'safe'} · {ctx.source}",
        "",
        "| Stage | Status | Detail |",
        "|---|---|---|",
    ]
    for stage in ctx.stages:
        lines.append(f"| {stage.name} | {stage.status} | {stage.detail} |")
    if ctx.issue_key:
        lines += ["", f"issue: {ctx.issue_key}"]
    if ctx.pr_url:
        lines.append(f"PR: {ctx.pr_url}")
    lines.append(f"artifacts: {ctx.artifacts_dir}")
    return "\n".join(lines)


__all__ = [
    "STAGES",
    "AutorunError",
    "RunContext",
    "StageResult",
    "autorun",
    "default_artifacts_dir",
    "render_summary",
]
