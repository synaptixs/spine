"""Reusable single-intent SDLC feature runner.

Extracted from the ``sdlc feature`` CLI so the same pipeline is callable from
the CLI, the MCP plugin, and elsewhere: source → spec → (Jira) → worktree →
grounded codegen → test/refine → commit → (push + PR). Emits progress via a
``log`` callback and returns a ``FeatureRunResult``; raises ``FeatureRunError``
(carrying a CLI-style exit ``code``) instead of printing/exiting, so callers
own presentation and error mapping.

``live=False`` (safe) makes **no external writes** — dry-run Jira, a local
commit, no push. ``live=True`` creates a real Jira issue, pushes a branch, and
opens a PR — unless ``issue`` names one that already exists, in which case the
run adopts it and creates nothing.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import os
import re
import subprocess
import time
import uuid
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

from orchestrator.pkg.test_rule import is_test_path
from orchestrator.sdlc import own_tests
from orchestrator.sdlc.attempt_record import enabled as attempt_record_enabled
from orchestrator.sdlc.attempt_record import failure_summary, record_test_run
from orchestrator.sdlc.attempt_record import scrub as _scrub
from orchestrator.sdlc.baseline import repo_has_module
from orchestrator.sdlc.diagnostics import missing_modules
from orchestrator.sdlc.escalate import OWN_TEST_CHOICES
from orchestrator.sdlc.own_test_ask import AskOwnTests, OwnTestQuestion
from orchestrator.sdlc.own_test_cause import diagnose
from orchestrator.sdlc.proof_bundle import (
    BaselineFacts,
    CostFacts,
    JudgeFacts,
    ReviewFacts,
    RiskFacts,
    RunFacts,
    assess_risk,
    build_bundle,
    code_span,
    neutralise_ticket_text,
    render_markdown,
    write_bundle,
)
from orchestrator.sdlc.proof_bundle import enabled as proof_bundle_enabled
from orchestrator.sdlc.scope import EditScope
from orchestrator.sdlc.toolchains import TOOLCHAINS

# Test-run byproducts that should never appear in a feature's changed-files
# summary (or, ideally, its commit) regardless of the repo's .gitignore.
_BUILD_DIRS = {
    "target",
    "build",
    "dist",
    "node_modules",
    "__pycache__",
    ".gradle",
    ".idea",
    ".pytest_cache",
    ".mypy_cache",
    ".benchmark-tmp",
}


# A tracker key: project part, hyphen, number ("SSPN-9"). Checked before intake
# runs so a typo costs nothing — the *existence* check needs the tracker and
# happens at the Jira step, still ahead of the workspace, codegen and any tests.
_ISSUE_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9_]*-\d+$")


class FeatureRunError(RuntimeError):
    """A feature run can't proceed. ``code`` mirrors the CLI exit code."""

    def __init__(self, message: str, *, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def _validated_issue_key(issue_key: str | None) -> str:
    """Normalize an adopted issue key, or "" when the run should create one."""
    key = (issue_key or "").strip().upper()
    if key and not _ISSUE_KEY.match(key):
        raise FeatureRunError(f"{issue_key!r} is not an issue key (expected e.g. PROJ-123).", code=2)
    return key


def _check_test_command() -> list[str] | None:
    """The caller's ``SDLC_TEST_COMMAND``, validated up front, or ``None`` when unset.

    Read before a workspace is made or a model is called: a typo in a JSON array should cost
    nothing, not surface as a confusing failure from deep inside the refine loop.
    """
    from orchestrator.sdlc.testrunner import custom_test_command

    try:
        return custom_test_command()
    except ValueError as exc:
        raise FeatureRunError(str(exc), code=2) from exc


def _needs_pytest(lang: str, toolchain: Any) -> bool:
    """Whether the host must have pytest importable before the test loop starts.

    Not when the caller supplied the test command: the tests then run wherever that command
    says (a container, another interpreter), so what the host has installed is beside the point.
    """
    from orchestrator.sdlc.testrunner import custom_test_command

    return bool(lang in TOOLCHAINS and toolchain.requires_pytest and custom_test_command() is None)


@dataclass
class FeatureRunResult:
    passed: bool
    intent_id: str
    issue_key: str
    title: str
    branch: str
    worktree: str
    grounding_chars: int
    iterations: int
    live: bool
    files: list[str] = field(default_factory=list)
    pr_url: str | None = None
    # The adapter and runner that built this change, so a later stage can fix what review
    # finds *with the same tools* — same layout, same conventions, same test environment.
    # Rebuilding them elsewhere would review one change and fix a differently-configured one.
    codegen: Any = None
    tests: Any = None
    # Test files the cover stage wrote and the run withdrew because no refine could satisfy
    # them. Empty on a run whose coverage stands. Rendered into the journey, never silent: a
    # withdrawn test means the change is *less* proven than a green suite implies.
    coverage_withdrawn: list[str] = field(default_factory=list)
    # Production files the run took out because, after the cover attempts, no test exercised their
    # change (SSPN-195 / B91). A sibling of ``coverage_withdrawn``, which names *tests*: the patch
    # is smaller than the model wrote, and the journey, the PR body and the log all say which.
    coverage_withdrawn_production: list[str] = field(default_factory=list)
    # Test files the run itself wrote and withdrew because they were the only red tests when the loop
    # would have stopped (SSPN-227). The change was released *unproven by its own tests*: the journey, the
    # proof bundle, the PR body (opened as a draft) and the log all say so. Empty on every other run.
    own_tests_withdrawn: list[str] = field(default_factory=list)
    # True when, besides, no test written before this run executed alongside the withdrawn ones (D10), or the
    # command had nothing left to select once they were withdrawn (B104): nothing could be run to support the
    # change, and a re-run with nothing left to run was not held against it.
    own_tests_unsupported: bool = False
    # Test files the run wrote that failed the same way across several edits and that the model then rewrote
    # until they passed (test-trust C2, SSPN-228). They stand in the change, and a test that was changed to
    # pass proves less than one that passed untouched: every surface that reports a withdrawal says so too.
    own_tests_repaired: list[str] = field(default_factory=list)
    # What a person decided about the run's own tests when asked (P4a): ``"<choice> by <who>"``, empty
    # when nobody was asked or nobody answered. The label of the change itself is carried by the fields above.
    own_tests_decision: str = ""
    # With ``publish=False`` on a live run: the step that pushes, opens the PR and moves the
    # ticket, handed back so a supervisor can review first (B13). ``await publish(draft=…,
    # note=…)`` returns the PR's URL. None when the run published itself, or is safe.
    publish: Callable[..., Awaitable[str]] | None = None
    # What the run recorded about itself for the PR's proof bundle: the judge's verdict per
    # criterion, the baseline, the risk reading, the cost. None when the bundle is switched off
    # (``SDLC_PROOF_BUNDLE=0``). Gathered once the change has passed, before anything is
    # committed; the cost is a snapshot of that moment.
    facts: RunFacts | None = None


def _pr_body(
    spec: dict[str, Any], withdrawn: list[str], withdrawn_production: list[str] | None = None
) -> str:
    """What the PR says about itself — the ticket, and anything that makes the green weaker.

    A run that withdrew its own coverage test opens a PR whose suite is green and whose
    coverage is not proven. The log and the journey both say so; the reviewer reads neither.
    """
    note = ""
    if withdrawn:
        note = (
            "\n\n**Coverage withdrawn:** "
            + ", ".join(code_span(f) for f in withdrawn)
            + " — written by this run to cover a gap, then withdrawn because no refine could "
            "satisfy it. That coverage is not proven."
        )
    if withdrawn_production:
        note += (
            "\n\n**Production change withdrawn:** "
            + ", ".join(code_span(f) for f in withdrawn_production)
            + " — no test exercised it after the cover attempts, so the run took it out and kept the "
            "rest; the suite and type check pass without it. What it would have done is not proven."
        )
    return (
        f"{neutralise_ticket_text(spec['summary'])}\n\nAcceptance criteria:\n"
        + "\n".join(f"- {neutralise_ticket_text(c)}" for c in spec["acceptance_criteria"])
        + note
        + f"\n\nGenerated by the SDLC orchestrator (intent {spec['intent_id']})."
    )


def _own_tests_note(own_tests_withdrawn: list[str], unsupported: bool = False) -> str:
    """What the PR says when the tests the run wrote were withdrawn to let the change through (SSPN-227)."""
    if not own_tests_withdrawn:
        return ""
    backing = (
        "No test could be run once they were withdrawn (none written before this run executed alongside "
        "them, or the command had no file left to select), so no test supports this change at all."
        if unsupported
        else "The existing tests pass; nothing in this change is covered by a test the run wrote."
    )
    return (
        "\n\n**Unproven by its own tests:** "
        + ", ".join(code_span(f) for f in own_tests_withdrawn)
        + " — written by this run, then withdrawn because they were the only red tests when the run would "
        f"have stopped. {backing} A person should read the diff before trusting it."
    )


def _own_tests_repaired_note(own_tests_repaired: list[str]) -> str:
    """What the PR says when the green rests on a test the model rewrote after it failed (test-trust C2)."""
    if not own_tests_repaired:
        return ""
    return (
        "\n\n**Repaired by the model, not proof:** "
        + ", ".join(code_span(f) for f in own_tests_repaired)
        + " — written by this run, failed the same way across several edits, then rewritten by the model "
        "until it passed. It proves less than a test that passed untouched. A person should read the diff "
        "before trusting it."
    )


def _own_tests_decision_note(decision: str) -> str:
    """What the PR says when a person, asked after the automatic repair failed, decided about the tests."""
    if not decision:
        return ""
    return (
        f"\n\n**Decided by a person:** {code_span(decision)} — asked what to do with the run's tests "
        "after the automatic repair of them had not made the suite pass."
    )


def _attempt_outcome(spent: dict[str, int]) -> str:
    """Which of the roadmap's "distinct outcomes" this successful run was (SSPN-121/D28).

    Two of the three: an initial generated candidate needed no correction at all, or the
    run reached "first completed autonomous workflow" only after one or more internal
    repairs. (The third, a later human-assisted continuation, happens in a separate call —
    see ``ReviewResponse.required_behavior_note``.) Derived from ``spent``, which the loop
    already tracks; no new bookkeeping.
    """
    refines = spent.get("tests", 0) + spent.get("types", 0) + spent.get("required_behavior", 0)
    coverage = spent.get("coverage", 0)
    if refines == 0 and coverage == 0:
        return "initial generated candidate passed with no correction needed"
    if refines == 0:
        return f"initial candidate passed after {coverage} coverage-authoring pass(es), no refine needed"
    parts = ", ".join(f"{v} {k}" for k, v in spent.items() if v)
    return f"first completed autonomous workflow after {refines} refine(s) ({parts})"


def _named_in_failures(rel: str, failures: str) -> bool:
    """Whether the runner blamed *this* file — its full path, on a line that reports a failure.

    Matching a basename anywhere in the output withdraws the wrong test: a cover-written
    `tests/unit/test_models.py` and a spec-authored `tests/integration/test_models.py` share a
    name, and pytest's `FAILED tests/integration/test_models.py::…` line contains it. A
    warnings summary naming a file that passed would do the same.
    """
    posix = rel.replace("\\", "/")
    windows = posix.replace("/", "\\")
    for line in failures.splitlines():
        low = line.lower()
        if ("fail" in low or "error" in low) and (posix in line or windows in line):
            return True
    return False


def _clip(text: str, limit: int = 120) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _stall_headline(repeats: int) -> str:
    return (
        f"[refine] stopping — the last {repeats + 1} test runs failed identically after {repeats} "
        "edits that did not change the failure"
    )


def _stall_lines(
    repeats: int,
    result: Any,
    failures: str,
    authored: set[str],
    spec: dict[str, Any],
    *,
    root: Path | None = None,
) -> list[str]:
    """What a stalled refine loop says: the evidence, and nothing about whether a criterion covers it (B80).

    The test the run wrote is named, and the spec's stated and proposed criteria are listed, so a person
    can see whether anything asked for what the test demands. Matching a test to a criterion needs natural
    language, which a deterministic stop cannot do honestly, so it makes no claim either way.

    ``authored`` holds the adapter's absolute paths; they are read relative to ``root``, the worktree,
    so a checkout under a folder named like a test folder (``MyApp.Tests/``) does not make every file
    the run wrote read as a test (B149, D31).
    """
    lines = [_stall_headline(repeats)]
    named = [str(p) for p in (getattr(result, "problems", ()) or ())]
    if not named:
        marked = [
            ln for ln in failures.splitlines() if re.search(r"\b(FAIL|FAILED|ERROR|Error|assert)\b", ln)
        ]
        named = marked or [ln for ln in failures.splitlines() if ln.strip()][:1]
    if named:
        # Bounded honestly: say how many more there are rather than let three stand for all.
        more = f" | … ({len(named) - 3} more)" if len(named) > 3 else ""
        lines.append("[refine]   failing: " + " | ".join(_clip(n) for n in named[:3]) + more)
    mine = {_repo_relative(root, f) for f in authored} if root is not None else set(authored)
    written = sorted(f for f in mine if is_test_path(f) and _named_in_failures(f, failures))
    if written:
        lines.append("[refine]   written by this run: " + ", ".join(written))
        for label, key in (("stated", "acceptance_criteria"), ("proposed", "proposed_criteria")):
            items = [str(c) for c in (spec.get(key) or []) if str(c).strip()]
            if items:
                more = f" | … ({len(items) - 5} more)" if len(items) > 5 else ""
                lines.append(
                    f"[refine]   {label} criteria: " + " | ".join(_clip(c) for c in items[:5]) + more
                )
    return lines


async def _withdraw_cover_tests(
    path: Path, files: list[str], emit: Callable[[str], None], *, attempts: int
) -> None:
    """Undo the tests the run's own cover stage wrote — narrowly, and saying so.

    CB-760: the cover stage wrote `test_main_stdout`, a test asserting `__main__`-guarded
    output under a monkeypatch, and five refines edited the module chasing it until the
    budget ran out — FAILED after nine test runs, for a test the ticket never asked for. A
    cover-authored test is the run's own guess at coverage, not the spec's contract; when the
    refine budget is spent on it, withdrawing it is honest, and only that: the spec's tests
    and the run's `author_tests` tests are never touched here.
    """
    for rel in files:
        # A tracked test the cover stage edited goes back to HEAD; a new one has no HEAD to
        # go back to and is removed.
        ok, _ = await _git_out(path, "checkout", "--", rel)
        if not ok:
            with contextlib.suppress(OSError):
                (path / rel).unlink()
    names = ", ".join(Path(f).name for f in files)
    emit(
        f"[cover] withdrawn: {names} — the run's own coverage test could not be satisfied after "
        f"{attempts} refine(s); coverage not proven"
    )


@dataclass(frozen=True)
class _OwnRescue:
    """What a rescue did: the files withdrawn (with their text), and whether nothing existing backs it."""

    saved: dict[str, str] = field(default_factory=dict)
    unsupported: bool = False


class _NothingLeftToRun:
    """The run's runner, once its only tests are gone: an empty or zero-test run is not a red suite (D10a).

    Installed after every rescue. The command that selects the run's own files (``{files}``) refuses an empty
    selection with exit 5, which would make the rescue undo itself: when no test written before the run
    executed (D10), and also when existing tests did run but lived in a file the run modified, which the
    withdrawal puts back so it is no longer selected (B104: django-16661, xarray-4687). Every other result
    passes through, so a test that is red after the withdrawal still fails the run. ``fired`` says an empty
    selection was turned into "not red", which is what the release label reads.
    """

    def __init__(self, inner: Any, emit: Callable[[str], None]) -> None:
        self._inner = inner
        self._emit = emit
        self.fired = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def run(self, *, path: str) -> Any:
        result = await self._inner.run(path=path)
        output = str(getattr(result, "output", "") or "")
        if getattr(result, "passed", False) or not own_tests.nothing_left_to_run(
            int(getattr(result, "returncode", 1)), output
        ):
            return result
        self.fired = True
        self._emit(
            "[rescue] nothing left to run — no file is left to select once the run's own tests are "
            "withdrawn, so no test backs the change; it goes on unproven"
        )
        note = (
            "\n[spine] no test is left to run after the run's own tests were withdrawn; treated as not red.\n"
        )
        try:
            return replace(result, passed=True, returncode=0, output=output + note)
        except TypeError:  # not a dataclass (a test double): hand back the same fields
            return type(result)(passed=True, returncode=0, output=output + note)


def _cover_created_tests(path: Path, files: Collection[str], authored: Collection[str]) -> list[str]:
    """The test files the cover stage created, as the adapter spelled them: the only ones it may withdraw.

    The rule reads each one relative to the worktree ``path``: whole, an absolute path under a
    checkout in ``MyApp.Tests/`` or ``__tests__/`` made a *product* file the cover stage wrote read
    as a test, and so a candidate for withdrawal (B149, D31).
    """
    return [f for f in files if is_test_path(_repo_relative(path, f)) and f not in authored]


def _repo_relative(path: Path, name: str) -> str:
    """``name`` as a path inside ``path``, however the adapter spelled it.

    The adapter reports the files it wrote as ``str(worktree / rel)``, so ``authored`` holds absolute paths.
    ``git show HEAD:/abs/path`` fails and a pytest node id (``tests/test_x.py::t``) never equals an absolute
    path, so both quietly went wrong live (MECH1, django-14349) while every test that fed relative paths
    passed. A path outside ``path`` is left as it is.
    """
    if not Path(name).is_absolute():
        return name.replace("\\", "/")
    try:
        return Path(name).resolve().relative_to(path.resolve()).as_posix()
    except (OSError, ValueError):
        return name


@dataclass(frozen=True)
class _OwnRead:
    """What a failing run's output says about the tests the run wrote (``own_tests.classify`` and inputs)."""

    verdict: own_tests.OwnTestVerdict
    texts: dict[str, str]
    #: "N test(s) ran, M added by this run": the two numbers a decision rests on, for the log line.
    counts: str


async def _read_own_tests(path: Path, result: Any, authored: set[str]) -> _OwnRead:
    """Classify a failing run's output against the test files this run wrote (repair and rescue share it)."""
    texts: dict[str, str] = {}
    for rel in sorted({_repo_relative(path, f) for f in authored}):
        if is_test_path(rel):
            with contextlib.suppress(OSError, UnicodeDecodeError):
                texts[rel] = (path / rel).read_text(encoding="utf-8")
    added = 0
    for rel, text in texts.items():
        # What HEAD held is not the run's: a test file the run only edited already had tests, and they ran.
        shown = await _git_bytes(path, "show", f"HEAD:{rel}")
        before = shown.decode("utf-8", "replace") if shown is not None else ""
        added += own_tests.added_test_functions(text, before)
    output = str(getattr(result, "output", "") or "")
    verdict = own_tests.classify(
        output=output,
        problems=tuple(getattr(result, "problems", ()) or ()),
        authored=texts,
        own_test_count=added,
    )
    ran = own_tests.executed_tests(output)
    counts = f"{ran if ran is not None else 'an unknown number of'} test(s) ran, {added} added by this run"
    return _OwnRead(verdict, texts, counts)


async def _repair_own_tests(
    *,
    path: Path,
    result: Any,
    authored: set[str],
    codegen: Any,
    llm: Any,
    spec: dict[str, Any],
    issue_key: str,
    failures: str,
    emit: Callable[[str], None],
    guidance: str = "",
) -> list[str] | None:
    """Give the model one move on a stalled test it wrote itself, before the rescue takes the test away (C2).

    Refine may not change a test to make it pass, and is right not to; but for a test the model invented and
    got wrong that is the one edit that fixes the run (23 of 41 failed P6 runs were lost on such tests). The
    turn is offered only when every failing test is one a test file this run wrote defines
    (``own_tests.classify``), and the adapter further limits the reply to files the session created.

    Returns ``None`` when no repair was attempted (switched off, no such capability on this codegen, or a
    failure that is not the run's own), ``[]`` when the model changed nothing or the call failed, and
    otherwise the repository-relative files it rewrote. The caller labels them: never proof.
    """
    if not guidance and not own_tests.repair_enabled():  # a person's request is not the automatic turn
        return None
    repair = getattr(codegen, "repair_own_tests", None)
    if repair is None:
        return None
    own = await _read_own_tests(path, result, authored)
    if not own.verdict.own_only or not own.verdict.files:
        return None
    from orchestrator.core.llm import BudgetExceededError

    extra = {"guidance": guidance} if guidance else {}
    try:
        with llm.stage("repair_tests"):
            change = await repair(
                spec=spec,
                path=str(path),
                issue_key=issue_key,
                failures=failures,
                tests=list(own.verdict.files),
                **extra,
            )
    except BudgetExceededError:
        raise
    except Exception as exc:  # noqa: BLE001 - the repair is an extra move; the rescue and the stop do not depend on it
        emit(f"[repair] failed: {type(exc).__name__}: {_scrub(str(exc))} — the rescue is what is left")
        return []
    changed = sorted({_repo_relative(path, str(f)) for f in change.files})
    if not changed:
        emit("[repair] the model changed no test — the rescue is what is left")
        return []
    emit(
        f"[repair] rewrote {', '.join(Path(f).name for f in changed)} — a test this run wrote failed the "
        f"same way across several edits; if it now passes it is not proof of the change ({own.counts})"
    )
    return changed


async def _own_environment_fault(path: Path, result: Any, authored: set[str]) -> list[str]:
    """The libraries, when the only red tests are files this run wrote that import ones the environment lacks.

    django-14349 wrote ``import pytest`` for Django's unittest runner and spent three refines on an import no
    edit can add. Every failing test must be a file the run wrote (``own_tests.classify``), the output must
    say ``No module named 'X'`` for an ``X`` the repository does not itself contain, and every such file must
    import one of those modules. Anything else is an ordinary failure and keeps its refines (empty list).
    """
    own = await _read_own_tests(path, result, authored)
    if not own.verdict.own_only or not own.verdict.files:
        return []
    absent = [
        m for m in missing_modules(str(getattr(result, "output", "") or "")) if not repo_has_module(path, m)
    ]
    if not absent:
        return []
    for rel in own.verdict.files:
        text = own.texts.get(rel, "")
        if not any(
            re.search(
                rf"(?m)^\s*(?:import\s+(?:[\w.]+\s*,\s*)*{re.escape(m)}\b|from\s+{re.escape(m)}\b)", text
            )
            for m in absent
        ):
            return []
    return absent


async def _rescue_own_tests(
    path: Path, result: Any, authored: set[str], emit: Callable[[str], None], *, by_person: bool = False
) -> _OwnRescue:
    """Withdraw the tests this run wrote when they are the only red tests — once, and saying so (SSPN-227).

    Called where the loop would otherwise stop (a stall, an exhausted allowance, a refine that edits
    nothing). REPLAY1 found that for 14 of 23 runs lost this way the model's *first* patch already
    resolved; the loop was rewriting correct code to satisfy a test that asserted something false or could
    not run. The rescue needs both facts the output can show: every failing test is one a test file this run
    wrote defines, and a test the run did not write ran too (``own_tests.classify``). Anything less and
    nothing is touched, so a run that fails today fails the same way.

    Returns the withdrawn files with their text (so a still-red suite can have them back), empty when
    nothing was withdrawn, and whether no test written before the run executed alongside (D10).

    ``by_person``: a person chose to delete the tests (P4a). The automatic rule's extra conditions (the
    switch, strict mode, a test having run) are the machine's caution, not theirs; what stays is that every
    failing test is one the run wrote.
    """
    if not by_person and not own_tests.enabled():
        return _OwnRescue()
    own = await _read_own_tests(path, result, authored)
    verdict, texts, counts = own.verdict, own.texts, own.counts
    person_ok = by_person and verdict.own_only and bool(verdict.files)
    if not person_ok and not verdict.rescuable:
        emit(f"[rescue] not applied — {verdict.reason} ({counts})")
        return _OwnRescue()
    saved = {rel: texts[rel] for rel in verdict.files}
    for rel in saved:
        # A tracked test the run edited goes back to HEAD; a new one has no HEAD and is removed.
        ok, _ = await _git_out(path, "checkout", "--", rel)
        if not ok:
            with contextlib.suppress(OSError):
                (path / rel).unlink()
    names = ", ".join(Path(f).name for f in saved)
    backing = (
        "no test written before this run executed alongside them"
        if not verdict.existing_executed
        else "existing tests ran"
    )
    emit(
        f"[rescue] own tests withdrawn: {names} — the only red tests were ones this run wrote, and "
        f"{backing}; the change goes on unproven by its own tests ({counts})"
    )
    return _OwnRescue(saved, unsupported=not verdict.existing_executed)


def _restore_own_tests(path: Path, saved: dict[str, str], emit: Callable[[str], None]) -> None:
    """Give the run's tests back, byte for byte, when the withdrawal did not make the suite green."""
    for rel, text in saved.items():
        with contextlib.suppress(OSError):
            (path / rel).parent.mkdir(parents=True, exist_ok=True)
            (path / rel).write_text(text, encoding="utf-8")
    emit(
        "[rescue] undone — the suite is still red without the run's own tests: "
        + ", ".join(Path(f).name for f in saved)
    )


def _without_docstrings(tree: ast.AST) -> ast.AST:
    """The tree with every docstring dropped (a body left empty keeps a `pass`)."""
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        first = node.body[0] if node.body else None
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            node.body = node.body[1:] or [ast.Pass()]
    return tree


def _changed_only_in_comments(path: Path, rel: str) -> bool:
    """True when a Python file's change against ``HEAD`` cannot alter what the program does.

    Compares the syntax tree of the committed file with the file on disk, docstrings dropped:
    comments, blank lines, formatting and docstring wording do not appear in it. Only Python
    can be compared this exactly, so any other suffix answers False. So does every case where
    the comparison cannot be made — a new file with no ``HEAD`` version, a file that does not
    parse on either side, a path git cannot read — because a gate that waves a file through on
    a guess is worse than one that probes it. django-14404 ended FAILED at the coverage gate
    over two comment lines added to a file the fix never needed (SSPN-193 / B91).
    """
    if Path(rel).suffix.lower() != ".py":
        return False
    try:
        shown = subprocess.run(
            ["git", "show", f"HEAD:{rel}"], cwd=str(path), capture_output=True, text=True, timeout=30
        )
        if shown.returncode != 0:
            return False
        before = _without_docstrings(ast.parse(shown.stdout))
        after = _without_docstrings(ast.parse((path / rel).read_text(encoding="utf-8")))
    except (OSError, SyntaxError, ValueError, subprocess.SubprocessError):
        return False
    return ast.dump(before) == ast.dump(after)


def _testable_production(path: Path, files: list[str]) -> tuple[list[str], list[str]]:
    """The changed files a test could exercise, and the ones it never could, each with why.

    The probes reverted every non-test file and asked whether the suite went red. A scaffold
    writes `.gitignore`, `pyproject.toml` and an empty `__init__.py`; reverting those reddens
    nothing, so every greenfield run reported them as "nothing exercises the change" and burned
    its cover attempts on files no test can reach (CB-686, CB-760: FAILED by construction).
    Testable means a source suffix a test can import — `codegen._TESTABLE_SUFFIXES`, the same
    set the cover stage writes tests for — a body that is not empty, and a change that is more
    than comments or docstrings (`_changed_only_in_comments`, Python only).
    """
    from orchestrator.sdlc.codegen import _TESTABLE_SUFFIXES

    probe: list[str] = []
    excluded: list[str] = []
    for f in files:
        if is_test_path(f):
            continue
        name = Path(f).name
        if Path(f).suffix.lower() not in _TESTABLE_SUFFIXES:
            excluded.append(f"{name} (not source)")
            continue
        try:
            body = (path / f).read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            body = ""
        if not body:
            excluded.append(f"{name} (empty)")
            continue
        if _changed_only_in_comments(path, f):
            excluded.append(f"{name} (comment-only)")
            continue
        probe.append(f)
    return probe, excluded


async def _prove_the_tests_test_something(
    path: Path, files: list[str], runner: Any, emit: Callable[[str], None]
) -> None:
    """Revert the production change and re-run the model's own tests. They must fail.

    The model writes the tests that judge its work, so "tests pass" proves only that its
    tests agree with its code. A suite that passes *without* the change proves nothing at
    all — and a run that produced no behaviour change would sail through it.

    Deterministic and free: one test run, no model call. A check that cannot be performed
    (nothing stashable, a stash that will not apply) is reported and skipped rather than
    failing the run — an unproven suite is a weaker claim, not a broken change.
    """
    production, excluded = _testable_production(path, files)
    if excluded:
        emit(f"[proof] excluded (not testable): {', '.join(excluded)}")
    if not production or not any(is_test_path(f) for f in files):
        return

    stashed, why = await _git_out(path, "stash", "push", "--include-untracked", "--quiet", "--", *production)
    if not stashed:
        emit(f"[proof] could not set the change aside — skipping the without-it test run: {why}")
        return
    try:
        result = await runner.run(path=str(path))
        if getattr(result, "passed", False):
            emit(
                "[proof] WARNING: the generated tests pass without the change — they do not "
                "exercise it, so a green suite says nothing about this work"
            )
        else:
            emit("[proof] the tests fail without the change, as they must")
    finally:
        await _git(path, "stash", "pop", "--quiet")


_ASK_FAILURES_LIMIT = 6000  # the tail of the runner's output a person is shown
_MAX_COVERAGE_PROBES = 4  # files this check may probe in one pass
_MAX_COVERAGE_FIXES = 2  # attempts at writing the missing test before giving up


async def _files_no_test_exercises(
    path: Path, files: list[str], runner: Any, emit: Callable[[str], None]
) -> list[str]:
    """Revert each changed production file **on its own**. Any that leaves the suite green
    is a file nothing tests.

    ``_prove_the_tests_test_something`` reverts the whole change at once, which only proves
    the tests depend on *some* part of it. That passed on a change whose helper was correct,
    fully tested, and wired into the CLI through ``hasattr(t.handler, "tool")`` — a guard
    that is always False, so every argument printed ``any``. Reverting everything broke the
    helper's import and the suite went red, so the proof "held" while the line that mattered
    was covered by nothing.

    Per-file is the version that catches it: revert ``cli.py`` alone, and if the tests still
    pass, the wiring in ``cli.py`` is untested — which is exactly what "the criteria are
    behavioural and nothing runs the command" looks like from the outside.
    """
    production, excluded = _testable_production(path, files)
    if excluded:
        emit(f"[coverage] excluded (not testable): {', '.join(excluded)}")
    if not production or not any(is_test_path(f) for f in files):
        return []
    if len(production) > _MAX_COVERAGE_PROBES:
        emit(f"[coverage] {len(production)} production files — probing the first {_MAX_COVERAGE_PROBES}")
        production = production[:_MAX_COVERAGE_PROBES]

    unexercised: list[str] = []
    unprobed: list[str] = []
    for target in production:
        stashed, why = await _git_out(path, "stash", "push", "--include-untracked", "--quiet", "--", target)
        if not stashed:
            # Never a silent skip. This exact path reported "every changed file is
            # exercised" for a whole run while stashing nothing, because an earlier
            # stage had left intent-to-add entries in the index and every push failed.
            unprobed.append(f"{Path(target).name} ({why.splitlines()[0] if why else 'stash failed'})")
            continue
        try:
            result = await runner.run(path=str(path))
        finally:
            await _git(path, "stash", "pop", "--quiet")
        if getattr(result, "passed", False):
            unexercised.append(target)
    if unprobed:
        emit(f"[coverage] COULD NOT probe {len(unprobed)} file(s) — not a pass: {'; '.join(unprobed)}")
    if unexercised:
        names = ", ".join(Path(f).name for f in unexercised)
        emit(f"[coverage] nothing exercises the change in: {names}")
    elif not unprobed:
        emit("[coverage] every changed file is exercised by a test")
    return unexercised


def coverage_withdraw_enabled() -> bool:
    """``SDLC_COVERAGE_WITHDRAW=0`` (or false, no, off) restores the old verdict: a change the
    probe finds untested after the cover attempts fails the run. On by default (SSPN-195)."""
    return (os.getenv("SDLC_COVERAGE_WITHDRAW") or "1").strip().lower() not in {"0", "false", "no", "off"}


async def _withdraw_untested_production(
    path: Path,
    changed: list[str],
    gaps: list[str],
    runner: Any,
    testenv: Any,
    emit: Callable[[str], None],
    *,
    forget: Callable[[Path, list[str]], list[str]] | None = None,
) -> list[str]:
    """Take the production files nothing exercises out of the change, if the rest stands.

    The gate ended django-14404 and sympy-11618 FAILED over edits the tests never touched — a
    comment, and unrequested checks in two other files — while the tested fix, graded later,
    resolved. Once the cover attempts are spent, withdrawing those files and shipping what is
    proven is the honest middle: less than the model wrote, said so, never more than the suite
    backs. Whole files, not hunks: the probe measured files, and nothing here can say which hunk
    a test reached.

    Withdrawn only when (a) a tested production file remains, and (b) every testable file was
    inside the probe's four-file window — past it "the rest is tested" cannot be claimed. The
    files are stashed, the suite and the type check re-run once, and the stash is dropped only
    if both hold; otherwise it is popped and the run fails exactly as it would have. Returns the
    files withdrawn, ``[]`` when nothing was.

    ``forget`` is the toolchain's ``forget_files``: once the drop has made the withdrawal final,
    it takes the files out of any list the language keeps of them (B211, a gem's file list).
    """
    from orchestrator.sdlc.testenv import run_with_autoheal

    testable, _ = _testable_production(path, changed)
    remaining = [f for f in testable if f not in gaps]
    if not gaps or not remaining:
        emit("[coverage] not withdrawing — no tested production file would remain")
        return []
    if len(testable) > _MAX_COVERAGE_PROBES:
        emit(
            f"[coverage] not withdrawing — {len(testable)} production files, the probe looked at "
            f"{_MAX_COVERAGE_PROBES}; the rest cannot be called tested"
        )
        return []
    names = ", ".join(Path(f).name for f in gaps)
    stashed, why = await _git_out(path, "stash", "push", "--include-untracked", "--quiet", "--", *gaps)
    if not stashed:
        first_line = why.splitlines()[0] if why else "stash failed"
        emit(f"[coverage] could not set {names} aside — not withdrawing: {first_line}")
        return []
    held = False
    reason = ""
    try:
        result = await run_with_autoheal(runner, testenv, str(path), emit=emit)
        if not getattr(result, "passed", False):
            reason = "the suite fails without it"
        elif await _typecheck_the_change(path, testenv, await _changed_files(path), emit):
            reason = "it no longer type-checks without it"
        else:
            held = True
    finally:
        await _git(path, "stash", "drop" if held else "pop", "--quiet")
    if not held:
        emit(f"[coverage] withdrawal did not hold ({reason}) — {names} restored; the change stays unproven")
        return []
    emit(
        f"[coverage] withdrawn: {names} — no test exercises it after the cover attempts; the suite "
        "and type check pass without it, so the run keeps the rest"
    )
    if forget is not None:
        try:
            for note in forget(path, list(gaps)):
                emit(f"[coverage] {note}")
        except (OSError, ValueError) as exc:  # the withdrawal stands; say what is left listed
            emit(f"[coverage] could not take {names} out of the project's file list: {exc}")
    return list(gaps)


async def _release_the_ticket(move: Callable[[str], Any], emit: Callable[[str], None]) -> None:
    """Hand a ticket back after a run that produced nothing.

    Best-effort and never fatal, like every other transition: a board that has no "To Do"
    to return to is a fact about the board, not a reason to fail work that already failed.
    Says plainly when it could not, so nobody assumes the ticket was tidied up.
    """
    try:
        await move("To Do")
    except Exception as exc:  # noqa: BLE001 — a tracker quirk must not mask the real failure
        emit(f"[jira] left In Progress — could not hand the ticket back: {exc}")


async def _typecheck_the_change(
    path: Path, testenv: Any, files: list[str], emit: Callable[[str], None]
) -> str:
    """Run the target repo's own type checker over the lines this change touched.

    The pipeline generated code for a repo whose stated gate is ``mypy src tests`` and never
    ran it. Two separate runs committed a file missing ``from typing import Any``, and a
    third wired the display through ``t.handler.input_schema`` on a class that has no such
    attribute — every one of them a single deterministic line of mypy output, and every one
    of them shipped past green tests, because the generated tests exercise new helpers
    directly and never import the CLI path they were supposed to change.

    Scoped to **changed lines**, not the repo. A worktree's venv carries runtime deps only,
    so a whole-project run there reports hundreds of pre-existing errors that no generated
    change caused and no refine pass could fix — a gate that fails every run is a gate that
    gets removed. Returns "" when the change is clean or the check cannot be made.
    """
    if not any(f.endswith(".py") for f in files):
        return ""
    from orchestrator.sdlc.testrunner import custom_test_command

    if custom_test_command() is not None:
        # The host interpreter is not the repository's: its imports would fail to resolve, and the
        # refine loop would chase errors this change did not cause.
        emit(
            "[typecheck] skipped — tests run through SDLC_TEST_COMMAND, "
            "so the host interpreter is not the repo's"
        )
        return ""
    ok, _ = await _exec(path, testenv.python, "-c", "import mypy")
    if not ok:
        # The worktree venv is built from runtime deps only, so the repo's own checker is
        # never in it — which made the first version of this check skip on every real run
        # and catch precisely nothing. Install it once, the way a missing test dep is
        # installed, rather than quietly doing nothing.
        emit("[typecheck] installing mypy into the worktree env")
        await testenv.install(["mypy"])
        ok, _ = await _exec(path, testenv.python, "-c", "import mypy")
    if not ok:
        emit("[typecheck] mypy unavailable — skipping (not failing) the check")
        return ""

    touched = await _changed_line_ranges(path)
    if not touched:
        return ""
    _, output = await _exec(path, testenv.python, "-m", "mypy", *sorted(touched))
    hits = [
        line
        for line in output.splitlines()
        if ": error:" in line and _error_is_on_a_changed_line(line, touched) and not _is_typing_hygiene(line)
    ]
    if not hits:
        emit("[typecheck] clean on the changed lines")
        return ""
    emit(f"[typecheck] {len(hits)} error(s) introduced by this change")
    return "TYPE ERRORS introduced by this change (fix these):\n" + "\n".join(hits)


async def _exec(path: Path, *argv: str) -> tuple[bool, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=str(path), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    out, _ = await proc.communicate()
    return proc.returncode == 0, out.decode("utf-8", "replace")


async def _changed_line_ranges(path: Path) -> dict[str, set[int]]:
    """``{relative path: {line numbers this change added}}``, from the worktree diff.

    Reads the index; never writes it. The first version ran ``git add -N -A`` so untracked
    files would appear in ``git diff``, and intent-to-add entries make every subsequent
    ``git stash push`` fail with *"Entry ... not uptodate. Cannot merge."* That silently
    disabled both checks that stash — the proof pass reported "could not set the change
    aside" for three runs, and the coverage probe skipped every file and announced that all
    of them were exercised. A check that cannot run must never look like a check that
    passed, and the surest way to avoid it is not to touch shared state at all.
    """
    untracked = await _untracked_python_files(path)
    proc = await asyncio.create_subprocess_exec(
        "git",
        "diff",
        "-U0",
        # Against HEAD, not the index: the proof check stashes and pops, and the gate may run
        # after something has been staged. Plain `git diff` would see none of that and report
        # an empty change, which reads as "nothing to check" rather than "checked nothing".
        "HEAD",
        cwd=str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    ranges: dict[str, set[int]] = {}
    current = ""
    for line in out.decode("utf-8", "replace").splitlines():
        if line.startswith("+++ b/"):
            current = line[6:]
            if current.endswith(".py"):
                ranges.setdefault(current, set())
        elif line.startswith("@@") and current in ranges:
            match = re.search(r"\+(\d+)(?:,(\d+))?", line)
            if match:
                start = int(match.group(1))
                ranges[current].update(range(start, start + int(match.group(2) or 1)))
    # A brand-new file has no diff against HEAD, and it is exactly where generated code
    # lands — so every line of it counts as changed.
    for rel in untracked:
        try:
            total = len((path / rel).read_text(encoding="utf-8").splitlines())
        except (OSError, UnicodeDecodeError):
            continue
        if total:
            ranges[rel] = set(range(1, total + 1))
    return {k: v for k, v in ranges.items() if v}


async def _untracked_python_files(path: Path) -> list[str]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        "ls-files",
        "--others",
        "--exclude-standard",
        cwd=str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    return [f for f in out.decode("utf-8", "replace").split("\n") if f.endswith(".py")]


# Codes that report the *worktree environment* rather than the change. The generated venv
# carries runtime deps only, so a changed import line can fail to resolve here and resolve
# perfectly in CI — that is noise about the sandbox, not a defect.
#
# Nothing else belongs here. The list used to hold `unused-ignore`, `no-untyped-def`,
# `type-arg`, `no-any-return` and `misc` as "hygiene", and the cost was immediate: a live
# run shipped a PR that CI rejected with
#
#     tests/test_mcp_schema_types.py:49: error: Unused "type: ignore"  [unused-ignore]
#
# The pipeline had seen that error, discarded it, printed "clean on the changed lines", and
# opened the PR. Whether a code is enforced is the target repo's policy, expressed in its
# own mypy config; deciding here that some of its rules do not count makes green mean less
# than CI green, which is the only definition that matters.
#
# The noise this list originally guarded against is already handled by scoping to changed
# lines — pre-existing errors elsewhere never reach the filter.
_TYPING_HYGIENE = frozenset(
    {
        "import-not-found",
        "import-untyped",
    }
)


def _is_typing_hygiene(line: str) -> bool:
    match = re.search(r"\[([a-z-]+)\]\s*$", line)
    return match is not None and match.group(1) in _TYPING_HYGIENE


def _error_is_on_a_changed_line(line: str, touched: dict[str, set[int]]) -> bool:
    match = re.match(r"^([^:]+):(\d+):", line)
    if not match:
        return False
    return int(match.group(2)) in touched.get(match.group(1), set())


async def _judge_against_the_criteria(
    llm: Any, *, path: Path, issue_key: str, spec: dict[str, Any], emit: Callable[[str], None]
) -> Any:
    """Does the change satisfy the ticket — not merely its own tests?

    Regex verifiers check for secrets and style; the test suite checks the code against tests
    the same model wrote. Neither asks the only question that matters to the person who filed
    the ticket. A run once shipped a green, reviewed change that touched the wrong module
    entirely and left the requested behaviour exactly as it was.

    The judge reads spec and code, never the codegen conversation, so it cannot rationalise
    the generator's choices. Returns the verdict; acting on it is the caller's job.
    """
    from orchestrator.sdlc.review import SemanticReviewAdapter

    with llm.stage("semantic_review"):
        verdict = await SemanticReviewAdapter(llm).review(path=str(path), issue_key=issue_key, spec=spec)
    if verdict.uncertain:
        emit(f"[judge] uncertain on {len(verdict.uncertain)}: {'; '.join(verdict.uncertain[:2])}")
    if verdict.verdict == "request_changes":
        emit(f"[judge] REQUEST_CHANGES — {'; '.join(verdict.blockers) or verdict.summary}")
    else:
        emit(f"[judge] {verdict.verdict} — {verdict.summary or 'criteria met'}")
    return verdict


async def _satisfy_the_ticket(
    llm: Any,
    *,
    codegen: Any,
    runner: Any,
    testenv: Any,
    path: Path,
    issue_key: str,
    spec: dict[str, Any],
    max_revisions: int,
    max_repairs: int,
    emit: Callable[[str], None],
) -> JudgeFacts:
    """Judge the change, and give it a bounded chance to answer.

    The judge arrived able only to veto: a rejection ended the run outright. That made any
    criterion the generator was never told to satisfy an unwinnable ticket — most visibly a
    request for documentation, which every implement prompt forbids ("write source files
    only") and which the judge then failed the run for missing. Re-running walked into the
    same wall, deterministically, forever.

    A red suite already had this: failures go back to ``refine``. This is the same shape for
    the other kind of failure, with two conditions a test-failure loop does not need — the
    suite is re-run after each revision, because a change made to satisfy a reviewer must not
    break the code, and a revision that edits nothing stops the loop, because the next judge
    call would be asked about byte-identical files.

    A revision that *does* break the suite is repaired rather than fatal (see
    ``_repair_after_revision``); only a break that survives repair ends the run.
    """
    from orchestrator.sdlc.testenv import run_with_autoheal

    blockers: list[str] = []
    for attempt in range(max_revisions + 1):
        verdict = await _judge_against_the_criteria(llm, path=path, issue_key=issue_key, spec=spec, emit=emit)
        if getattr(verdict, "unreviewed", False):
            # No verdict at all is not a pass. This ran: the judge's reply was unreadable,
            # mapped to `comment`, and the run committed a change whose only new function
            # was never called. Revising cannot help — there is nothing to revise toward —
            # so it stops here for a human rather than looping.
            raise FeatureRunError(
                "VERDICT: FAILED — the acceptance judge returned no readable verdict, so "
                "this change is unreviewed. Not proceeding.",
                code=1,
            )
        # `request_changes` means a criterion is unmet. `comment` with blockers means one
        # could not be *verified* — and that is not a pass either.
        #
        # A run shipped a PR whose single doubt was "all existing output fields remain
        # unchanged in format", on a change that had rewritten `inputs` from `["name"]` to
        # `["name (type)"]`. The judge saw it, said so, and the verdict mapping sent it
        # straight through because `comment` is not `request_changes`. The doubt was the
        # finding.
        #
        # Both now enter the same loop. An unverified criterion is usually the most
        # actionable feedback in the run — the judge says what it could not confirm and
        # why — so it gets the same bounded chance to be answered, and if it survives, the
        # run stops rather than shipping acceptance nobody established.
        if verdict.verdict != "request_changes" and not verdict.blockers:
            # ``attempt`` is how many corrections it took: 0 is approval on the first look.
            return JudgeFacts.from_verdict(verdict, revisions=attempt)
        blockers = list(verdict.blockers) or [verdict.summary]
        if attempt >= max_revisions:
            break
        with llm.stage("revise"):
            change = await codegen.revise(spec=spec, path=str(path), issue_key=issue_key, blockers=blockers)
        emit(f"[revise] {[Path(f).name for f in change.files]} - {change.summary}")
        if not change.files:
            emit("[revise] no file changes — the judge's points are not answerable by editing; stopping")
            break
        result = await run_with_autoheal(runner, testenv, str(path), emit=emit)
        emit(f"[run_tests after revise] passed={result.passed} rc={result.returncode}")
        if not result.passed:
            # Shipping here would trade a documentation gap for broken code — but ending
            # the run is not the only alternative. A red suite after a revision is the
            # ordinary refine case, and refine is right there: the live failure was one
            # stray keyword argument to a model that forbids extras, a one-line repair
            # the run had every tool to make and no path to making.
            repaired = await _repair_after_revision(
                llm,
                codegen=codegen,
                runner=runner,
                testenv=testenv,
                path=path,
                issue_key=issue_key,
                spec=spec,
                failures=result.output,
                max_passes=max_repairs,
                emit=emit,
            )
            if not repaired:
                raise FeatureRunError(
                    "VERDICT: FAILED — the revision answering the reviewer broke the test "
                    "suite and could not be repaired.",
                    code=1,
                )
    raise FeatureRunError(
        f"VERDICT: FAILED — the change does not satisfy the ticket: {'; '.join(blockers)}", code=1
    )


async def _repair_after_revision(
    llm: Any,
    *,
    codegen: Any,
    runner: Any,
    testenv: Any,
    path: Path,
    issue_key: str,
    spec: dict[str, Any],
    failures: str,
    max_passes: int,
    emit: Callable[[str], None],
) -> bool:
    """Get the suite green again after a revision broke it. True if it recovered.

    Deliberately ``refine`` and not another ``revise``: the reviewer's point is already
    addressed in the worktree, and what is wrong now is that the code does not run. Asking
    the acceptance-criteria prompt to fix a stack trace aims the model at the wrong problem
    — and refine already forbids editing tests to make a broken implementation look right,
    which is the failure mode that matters when a model is under pressure to stay green.
    """
    from orchestrator.sdlc.testenv import run_with_autoheal

    for _ in range(max_passes):
        with llm.stage("refine"):
            change = await codegen.refine(spec=spec, path=str(path), issue_key=issue_key, failures=failures)
        emit(f"[repair] {[Path(f).name for f in change.files]} - {change.summary}")
        if not change.files:
            emit("[repair] no file changes — the break is not fixable by editing; stopping")
            return False
        result = await run_with_autoheal(runner, testenv, str(path), emit=emit)
        emit(f"[run_tests after repair] passed={result.passed} rc={result.returncode}")
        if result.passed:
            return True
        failures = result.output
    return False


#: What Spine itself writes into a checkout: plans and approvals, and the backlog ledger. Never
#: committed by design, so never evidence that a clone is missing someone's work.
_SPINE_WRITES = (".spine/", "BACKLOG.md")


async def _uncommitted_in(repo: str | None) -> list[str]:
    """Paths ``git status`` reports in ``repo`` when it is a local checkout; ``[]`` otherwise."""
    if not repo or "://" in repo or not Path(repo).is_dir():
        return []
    proc = await asyncio.create_subprocess_exec(
        "git",
        "status",
        "--porcelain",
        "--untracked-files=normal",
        cwd=repo,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    if proc.returncode != 0:
        return []  # not a git checkout: nothing to compare a clone against
    paths = [
        line[3:].strip().strip('"') for line in out.decode("utf-8", "replace").splitlines() if line.strip()
    ]
    return [p for p in paths if not p.startswith(_SPINE_WRITES)]


async def _git(path: Path, *args: str) -> bool:
    ok, _ = await _git_out(path, *args)
    return ok


async def _git_out(path: Path, *args: str) -> tuple[bool, str]:
    """Run git, and keep what it said when it failed.

    stderr used to go to ``DEVNULL``, so "could not set the change aside" was the whole
    diagnosis for three runs. Git's own message named the cause in one line.
    """
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(path),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    return proc.returncode == 0, err.decode("utf-8", "replace").strip()


async def _local_commit(path: Path, message: str) -> None:
    """Stage + commit everything in the worktree via exec (no shell)."""
    for argv in (["git", "add", "-A"], ["git", "commit", "-m", message]):
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(path), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        await proc.communicate()


async def _changed_files(path: Path) -> list[str]:
    """Files this run actually added/changed in the worktree (scaffold + generated),
    via ``git status`` — so the summary excludes pre-existing repo content that a
    whole-tree scan would surface (e.g. loose files already in the target repo).
    Falls back to a ``*.py`` scan when ``path`` isn't a git repo."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        "status",
        "--porcelain",
        "--untracked-files=all",  # expand new dirs to individual files, not just "src/"
        cwd=str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    if proc.returncode == 0:
        changed: set[str] = set()
        for line in out.decode("utf-8", "replace").splitlines():
            if len(line) <= 3:
                continue
            rel = line[3:]  # strip the two-char status + space
            if " -> " in rel:  # a rename reports "old -> new"; keep the new path
                rel = rel.split(" -> ", 1)[1]
            rel = rel.strip().strip('"')
            # Drop build/cache/venv output — these are test-run byproducts, not the
            # change (e.g. Maven target/, a stray .sdlc-venv when a repo's .gitignore
            # doesn't cover them, or .NET bin/ obj/ nested under a project dir).
            segments = rel.split("/")
            if segments[0] in _BUILD_DIRS or "bin" in segments or "obj" in segments:
                continue
            changed.add(rel)
        return sorted(changed)
    # Not a git repo (e.g. a stubbed test worktree): best-effort source scan.
    return [str(p.relative_to(path)) for p in sorted(path.rglob("*.py"))]


# Languages the codegen pipeline supports (each has a layout resolver, scaffold, prompt
# set, test env + runner). `--language auto` detects from the worktree. Anything outside
# this set is rejected at the CLI — historically an unknown value silently fell through
# to the Python branch and scaffolded a Python project.
SUPPORTED_LANGUAGES = frozenset(TOOLCHAINS)


def unsupported_language_error(language: str) -> str | None:
    """A user-facing error message if ``language`` is neither ``auto`` nor supported, else
    ``None``. Lives here (next to ``SUPPORTED_LANGUAGES``) so the constant is *used* within
    this module — the CLI calls this rather than importing the raw frozenset."""
    if language == "auto" or language in SUPPORTED_LANGUAGES:
        return None
    return (
        f"--language '{language}' is not supported. "
        f"Choose auto or one of: {', '.join(sorted(SUPPORTED_LANGUAGES))}."
    )


def _resolve_language(path: Path, requested: str) -> str:
    """``toolchains.resolve_language`` under the name this module's callers and tests import.

    The rule lives there — one resolver for the plan, autorun and this runner — so the
    approved document and the scaffold cannot disagree about what the repository is."""
    from orchestrator.sdlc.toolchains import resolve_language

    return resolve_language(path, requested)


async def run_feature(
    source: str,
    *,
    intent_id: str | None = None,
    repo: str | None = None,
    model: str | None = None,
    # Raised from 3 when the type checker joined this loop: a red suite and a type error now
    # draw on the same budget, and a run that fixed its tests on the first pass used to be
    # done where it now still has the checker to satisfy. Three was exactly one short.
    max_refine: int = 5,
    # Answering a reviewer is a smaller job than debugging a red suite, and each pass costs a
    # codegen call plus a full test run. Two is enough for the common case (one missed
    # criterion, one correction) without letting a model argue with the judge indefinitely.
    max_judge_revisions: int = 2,
    # A revision that reddens the suite gets a repair pass rather than ending the run. Small
    # on purpose: this is "undo the one thing you just broke", not a second debugging budget,
    # and it is spent inside a revision that has already cost a codegen call and a test run.
    max_revision_repairs: int = 2,
    # Asked once, after every automatic check has passed and before the first write. Returning
    # False stops the run with nothing committed. ``None`` keeps the pipeline unattended.
    gate: Callable[[Path, list[str]], Awaitable[bool]] | None = None,
    # Asked at most once, when every failing test is one the run wrote and the automatic repair did not make
    # the suite pass (SSPN-228, P4a). ``None`` (the default) means no person is reachable: the loop never
    # asks and the labelled rescue is what follows, exactly as before. See ``own_test_ask``.
    ask: AskOwnTests | None = None,
    live: bool = False,
    issue: str | None = None,
    design: str = "",
    budget: Any = None,
    ledger: Any = None,
    post_worklog: bool = True,
    base_branch: str | None = None,
    layout_mode: str = "auto",
    package_name: str | None = None,
    language: str = "auto",
    refresh: bool = False,
    spec: dict[str, Any] | None = None,
    log: Callable[[str], None] | None = None,
    publish: bool = True,
    edit_scope: EditScope | None = None,
    record_dir: Path | None = None,
) -> FeatureRunResult:
    """Build one intent end to end. See module docstring for safe vs live.

    ``publish=False`` builds, tests and commits, but on a live run does **not** push, open the
    PR or move the ticket: the result carries that step as ``publish`` for a supervisor to call
    once it has reviewed the change (`sdlc autorun`, B13). Every other caller keeps the default.

    ``spec`` injects a pre-built spec (title / summary / acceptance_criteria) and
    skips intake — used by Spine remediation (drift → governed run from a task spec).

    ``issue`` adopts an issue that already exists instead of creating one, so
    a run can be pointed at the ticket the work is actually for. Without it the
    issue is created as before.

    ``design`` is what an earlier stage already produced (`sdlc autorun`), carried
    into every codegen prompt. Empty by default: a standalone run builds exactly the
    prompt it builds today.
    """
    emit: Callable[[str], None] = log or (lambda _m: None)
    adopt_key = _validated_issue_key(issue)

    from orchestrator.core.env import load_local_env
    from orchestrator.core.llm import LiteLLMClient, RecordingLLMClient
    from orchestrator.intake.backlog_doc import backlog_path, write_backlog
    from orchestrator.intake.cache import analyze_cached, load_progress, set_progress
    from orchestrator.intake.factory import IntakeNotConfiguredError, build_service_for
    from orchestrator.intake.jira import IssueTrackerError, JiraAdapter, JiraConfig
    from orchestrator.intake.service import parse_source_uri
    from orchestrator.sdlc.baseline import (
        BaselineAwareRunner,
        baseline_enabled,
        check_baseline,
        environment_blocker,
        midrun_blocker,
        names_problems,
    )
    from orchestrator.sdlc.codegen import LLMCodegenAdapter, resolve_codegen_model
    from orchestrator.sdlc.forge import GhPRAdapter
    from orchestrator.sdlc.grounding import PKGCodegenGrounder
    from orchestrator.sdlc.layout import (
        LOOKED_FOR,
        TargetLayout,
        auto_layout_refusal,
        existing_source_count,
        is_effectively_empty,
        resolve_layout,
    )
    from orchestrator.sdlc.refine_progress import StallTracker, comparable, failure_signature
    from orchestrator.sdlc.refine_progress import enabled as refine_progress_enabled
    from orchestrator.sdlc.required_behavior import SubprocessRequiredBehaviorRunner
    from orchestrator.sdlc.scaffold import scaffold
    from orchestrator.sdlc.telemetry import jira_duration, render_worklog
    from orchestrator.sdlc.testenv import (
        make_test_environment,
        make_test_runner,
        run_with_autoheal,
    )
    from orchestrator.sdlc.testrunner import pytest_available
    from orchestrator.sdlc.workspace import WorkspaceManager, default_workspace_root

    started_at = time.monotonic()
    load_local_env()
    test_command = _check_test_command()
    # Wrap in RecordingLLMClient — the OTel chokepoint (emits an llm.complete span
    # per call) + per-stage token ledger. Drop-in (implements LLMClient), so the
    # linear CLI path is now traced like the worker path.
    # A supervisor may hand us a spend cap. Wrapping *under* the recorder keeps the ledger
    # and the OTel spans intact — the budget refuses the call, the recorder still sees every
    # call that happened. Without a budget this is exactly the client it always was.
    inner: Any = LiteLLMClient()
    if budget is not None:
        from orchestrator.core.llm import BudgetedLLMClient

        inner = BudgetedLLMClient(inner, budget)
    # A supervisor may own the ledger across several stages — the review loop's fixes are
    # LLM calls too, and they happen after this function returns. Sharing the ledger is what
    # lets one worklog account for the whole run instead of the middle of it.
    llm = RecordingLLMClient(inner, ledger=ledger) if ledger is not None else RecordingLLMClient(inner)

    # 1. Obtain the spec. Normally: source → intents → specs (intake, cached +
    #    temperature-0 so a pinned --intent stays addressable). When a spec is
    #    injected (Spine remediation: drift → governed run), skip intake entirely.
    # Bound before the branch, because the live path below reads them either way. An
    # injected spec (Spine remediation, `sdlc autorun`) skips intake entirely, so there is no
    # backlog *plan* behind it — the ledger is an intake artifact, and refreshing it from
    # nothing would be inventing one.
    local_backlog = backlog_path()
    plan: Any = None

    if spec is None:
        parse_source_uri(source)  # validate the source URI early
        # Intake calls the model too, so it goes through the run's own client: under its budget (B32)
        # and into its ledger, where it was a separate unbudgeted client before.
        try:
            service = build_service_for(source, dry_run=True, llm=llm)
        except IntakeNotConfiguredError as exc:
            raise FeatureRunError(str(exc), code=2) from exc
        with llm.stage("intake"):
            plan = await analyze_cached(service, source, refresh=refresh, log=emit)
        if not plan.specs:
            raise FeatureRunError("No specs derived from the source — nothing to implement.", code=3)
        # Refresh the local canonical backlog ledger (BACKLOG.md) with progress.
        write_backlog(local_backlog, source, plan, load_progress(source))
        emit(f"[backlog] {local_backlog}")
        spec_obj = (
            next((s for s in plan.specs if s.intent_id == intent_id), None) if intent_id else plan.specs[0]
        )
        if spec_obj is None:
            ids = ", ".join(s.intent_id for s in plan.specs)
            raise FeatureRunError(f"Intent {intent_id!r} not found. Available: {ids}", code=3)
        spec = spec_obj.model_dump()
    else:
        spec = dict(spec)
        spec.setdefault("intent_id", intent_id or "remediation")
        spec.setdefault("summary", "")
        spec.setdefault("acceptance_criteria", [])
        emit(f"[spec] injected (intake skipped): {spec.get('title', '')}")

    # Fail fast BEFORE creating a Jira issue we couldn't follow through on
    # (a live run with no repo to push to would otherwise orphan the issue).
    repo_url = repo or os.getenv("SDLC_REPO_URL") or None
    if live and not repo_url:
        raise FeatureRunError("live needs a repo to push to (pass repo or set SDLC_REPO_URL).", code=2)

    emit("=" * 70)
    emit(f"SPEC: {spec['title']}")
    emit(f"  intent: {spec['intent_id']}")
    emit(f"  summary: {spec['summary']}")
    for criterion in spec["acceptance_criteria"]:
        emit(f"    - {criterion}")
    # Proposed criteria are still built — printing only the stated set would silently
    # shrink what a run delivers — but they are labelled, so the reader can tell the
    # contract from what the spec writer inferred. No heading when there are none.
    proposed_criteria = [str(c) for c in (spec.get("proposed_criteria") or []) if str(c).strip()]
    if proposed_criteria:
        emit("  proposed (inferred by the spec writer, not stated by the source):")
        for criterion in proposed_criteria:
            emit(f"    - {criterion}")
    emit("=" * 70)

    # 2. Jira issue (real only with live; otherwise a synthetic dry-run key).
    #    With an adopted key the run creates nothing: the branch, PR, comment and
    #    transition all land on the ticket the work is already tracked under.
    #    Creating unconditionally is what minted duplicate, epic-less issues — and
    #    stranded a real one whenever a run failed after the create.
    jira = JiraAdapter(JiraConfig(dry_run=not live))
    # Same renderer the intake path uses, so a spec produces the same issue body
    # whichever command created it (this used to hand-roll a summary-plus-criteria
    # version that dropped technical notes, NFRs and dependencies on the floor).
    from orchestrator.intake.service import spec_to_issue_request

    if adopt_key:
        try:
            tracker_issue = await jira.get_issue(adopt_key)
        except IssueTrackerError as exc:
            # Before the workspace, before codegen, before a test run: an
            # unreachable ticket is a wrong run, not a late surprise.
            raise FeatureRunError(f"cannot adopt {adopt_key}: {exc}", code=2) from exc
        emit(
            f"[jira] adopted issue: {tracker_issue.key} {tracker_issue.url}".rstrip()
            if live
            else f"[jira] adopted issue (safe — not verified): {tracker_issue.key}"
        )
    else:
        tracker_issue = await jira.create_issue(spec_to_issue_request(spec))
        emit(
            f"[jira] {'created' if live else 'dry-run'} issue: "
            f"{tracker_issue.key} {tracker_issue.url}".rstrip()
        )
    issue_key = tracker_issue.key

    async def move(status: str) -> None:
        """Drive the ticket's status. Never fatal: a tracker's workflow is not the run's to
        fail on, and a missing status says something about the board rather than the work."""
        if not live:
            return
        try:
            moved = await jira.transition_issue(issue_key, status)
            if moved:
                emit(f"[jira] moved {issue_key} → {moved}")
        except IssueTrackerError as exc:
            emit(f"[jira] could not move {issue_key} to {status}: {exc}")

    # In Progress *now*, not when the work is finished. A ticket that sits in To Do through
    # design, codegen and the whole test loop tells nobody that anything is happening — and
    # a run that dies at codegen leaves no sign it was ever picked up.
    await move("In Progress")

    async def log_run_cost(verdict: str, *, outcome: str = "") -> None:
        """Post what this run spent onto the issue it was working.

        Telemetry never fails the work: a tracker that rejects the worklog leaves a line in
        the log and nothing else. Safe mode posts nothing — ``add_worklog`` honors dry-run,
        and the guard keeps even the render off the path.

        ``outcome`` (SSPN-121/D28) distinguishes an initial candidate from a first completed
        autonomous workflow that needed internal repairs — see ``render_worklog``.
        """
        if not live or not post_worklog:
            # A supervisor that owns the ledger posts once, at the end of the whole run.
            # Posting here as well would bill the ticket twice for the same tokens.
            return
        try:
            await jira.add_worklog(
                issue_key,
                time_spent=jira_duration(time.monotonic() - started_at),
                comment=render_worklog(
                    llm.ledger, seconds=time.monotonic() - started_at, verdict=verdict, outcome=outcome
                ),
            )
            total = llm.ledger.total()
            emit(f"[jira] worklog on {issue_key}: {total.total_tokens:,} tokens, {total.calls} call(s)")
        except (IssueTrackerError, OSError) as exc:
            emit(f"[jira] could not log run cost on {issue_key}: {exc}")

    # 3a. A local checkout's uncommitted work is not in the build. The base is a clone, and a
    # clone carries commits only — while `sdlc plan` read the working tree (NSS-1231's plan says
    # `Derived at: 949a568c-dirty`). Said before the clone, so nobody reads a result built without
    # their edits as a result built with them.
    uncommitted = await _uncommitted_in(repo_url)
    if uncommitted:
        shown = ", ".join(uncommitted[:5]) + (
            f" (+{len(uncommitted) - 5} more)" if len(uncommitted) > 5 else ""
        )
        emit(
            f"[workspace] WARNING: {len(uncommitted)} uncommitted file(s) in {repo_url} are not in "
            f"this build — it clones committed history only: {shown}. Commit or stash them if the "
            "change depends on them."
        )

    # 3. worktree branch off the real repo (or a scratch repo in safe/no-repo mode).
    sdlc_id = uuid.uuid4().hex[:16]
    ws_root = default_workspace_root()
    # Branch from the PR target, not the remote's default: a run opening a PR into
    # `develop` must build on `develop`, or it is written against a tree that predates
    # everything merged there since the last release.
    work_base = base_branch or os.getenv("SDLC_PR_BASE") or None
    path = await WorkspaceManager(root=ws_root, repo_url=repo_url, base_branch=work_base).create(
        sdlc_id, issue_key
    )
    branch = f"feat/{sdlc_id}/{issue_key}"
    emit(f"[workspace] worktree {path} on {branch}")
    # The commit the change is measured from: the proof bundle hashes the diff against it.
    start_sha = await _head_sha(path)

    # 3b. Resolve the target layout; scaffold a fresh structure for greenfield
    #     repos (auto/new) so generated files land coherently. Brownfield
    #     (existing package) is detected and reused — never scaffolded.
    lang = _resolve_language(path, language)
    # The files the ticket and its approved design name, resolved against this worktree. A
    # repository with more than one project of the same language used to take whichever sorted
    # first, so NSS-1239 — whose design named five files under `WebApp/` — built into
    # `ApiClient` and could not compile. `design` is read alongside the spec because that file
    # list lived in the build document, not in the ticket's own prose.
    from orchestrator.sdlc.codegen import _paths_from

    design_paths = _paths_from(spec, design, path)
    layout = resolve_layout(
        path,
        mode=layout_mode,
        package_name=package_name,
        repo=repo_url,
        language=lang,
        prefer_paths=design_paths,
    )
    from orchestrator.sdlc.toolchains import get_toolchain

    toolchain = get_toolchain(lang)
    layout = cast(TargetLayout, toolchain.prepare_layout(layout))
    # Every language whose scaffold writes a build file — all but SQL (`LOOKED_FOR`). The
    # TypeScript, Go, C and C++ resolvers look below the root for their build file first, so a
    # monorepo's `frontend/package.json` is followed rather than refused.
    if layout.mode == "new" and layout_mode == "auto" and lang in LOOKED_FOR:
        # `auto` means "scaffold only an empty repository" — its own --help says so — yet it
        # scaffolded any repository whose code it did not recognise. CB-764: a new
        # `src/<repo>_crud_apis/` and root `pyproject.toml` landed in a deployed SAM repo,
        # beside code nothing would ever import it from. Recognising more layouts is the fix;
        # refusing is the guard for the ones still unrecognised. A `.csproj` or `go.mod`
        # scaffolded beside loose code builds only itself, so every language refuses alike.
        already = existing_source_count(path, lang)
        if already:
            raise FeatureRunError(auto_layout_refusal(lang, already, layout.source_dir), code=2)
    if layout.mode == "new":
        was_empty = is_effectively_empty(path)
        created = scaffold(path, layout)
        layout = replace(layout, scaffolded=bool(created))
        emit(
            f"[scaffold] created {created}" if created else "[scaffold] skeleton already present — no changes"
        )
        if created and not was_empty:
            emit(
                f"[scaffold] note: added a new '{layout.source_dir}/' structure into a non-empty "
                "repo; existing files were left untouched"
            )
    chosen = f" (project chosen: {layout.chosen_reason})" if layout.chosen_reason else ""
    # The namespace the prompt will carry, and where it came from — the value NSS-1243 got wrong
    # was invisible here, so nothing on screen showed the model being told a file name.
    ns_shown = (
        f" namespace={layout.namespace} ({layout.namespace_note})"
        if layout.namespace and layout.namespace != layout.package_name
        else ""
    )
    emit(
        f"[layout] mode={layout.mode} package={layout.package_name}{ns_shown} src={layout.source_dir}{chosen}"
    )

    # Build an isolated test environment for the worktree — a per-project venv
    # with the project's own deps — so generated tests don't depend on (or run
    # in) the orchestrator's interpreter. SDLC_TEST_ISOLATION=local opts out.
    testenv = make_test_environment(lang, build_tool=layout.build_tool, project_dir=layout.project_dir)
    toolchain_error = toolchain.availability_error(path, layout)
    if toolchain_error is not None:
        raise FeatureRunError(toolchain_error, code=2)
    # ``ensure`` may install deps (Node ``<pm> install``); run it after the
    # toolchain preflight so a missing toolchain fails fast with a clear message.
    try:
        await testenv.ensure(path)
    except RuntimeError as exc:
        raise FeatureRunError(str(exc), code=2) from exc
    emit(f"[testenv] {testenv.describe()}")
    if test_command is not None:
        if lang == "python":
            # Only the program is named: an argument can carry a credential (`docker exec -e TOKEN=…`).
            emit(
                f"[testenv] tests run through SDLC_TEST_COMMAND: {test_command[0]} "
                f"({len(test_command) - 1} more argument(s), not shown)"
            )
        else:
            emit(
                "[testenv] SDLC_TEST_COMMAND is set but only the Python toolchain uses it — "
                f"ignored for {lang}"
            )
    if _needs_pytest(lang, toolchain) and not await pytest_available(testenv.python):
        raise FeatureRunError(
            "pytest is required to run the generated tests but isn't available in the test "
            "environment. Install it: pip install 'synaptixs-spine[sdlc]' (or pip install pytest).",
            code=2,
        )

    # 4. grounded code generation + 5. test/refine loop.
    # Spine Seam 1: domain-true ontomesh grounding composed with code-true PKG
    # grounding when SPINE_ONTOMESH_URL is set (else just the PKG grounder).
    from orchestrator.spine.grounder import compose_with_ontomesh

    grounder = compose_with_ontomesh(PKGCodegenGrounder.from_repo(path))
    grounding_chars = len(grounder.context_for_spec(spec))
    emit(
        f"[grounding] target-KG context: {grounding_chars} chars"
        + ("  (greenfield — nothing relevant yet)" if not grounding_chars else "")
    )
    # Drive the run as the software-engineer persona: its role leads the prompt and
    # its skills are resolved through the vetting gate, scoped to the capability plan
    # selected from this project's profile (so the single-shot CLI run is persona- and
    # profile-aware, matching the agentic/Temporal path).
    from orchestrator.catalog import ProjectProfile, plan_capabilities
    from orchestrator.personas.software_engineer import SOFTWARE_ENGINEER

    profile = ProjectProfile.from_repo(path, intent_title=spec.get("title", ""))
    capability_plan = plan_capabilities(profile)
    emit(f"[persona] software_engineer · skills: {', '.join(capability_plan.skills) or '(none selected)'}")

    codegen_model = resolve_codegen_model(model)
    codegen_kwargs: dict[str, Any] = {
        "grounder": grounder,
        "layout": layout,
        "persona": SOFTWARE_ENGINEER,
        # Research and design are worthless to a model that never sees them.
        "design": design,
        # The files the design lists to edit; enforced only when the list is sure (B44).
        "edit_scope": edit_scope,
    }
    if design:
        emit(f"[design] carrying {len(design)} chars of agreed design into codegen")
    if codegen_model:
        codegen_kwargs["model"] = codegen_model
    if record_dir is not None:
        # B72: what each model call returned and what became of it, and every test run in full.
        # Added only when given, so an adapter built without one is built exactly as before.
        codegen_kwargs["record_dir"] = record_dir
        if attempt_record_enabled():
            emit(f"[record] attempts and test runs in {record_dir}")
    codegen = LLMCodegenAdapter(llm, **codegen_kwargs)
    runner = make_test_runner(lang, testenv)
    # A runner that selects "this run's test files" needs the commit the run started from, before
    # the build is committed and the review loop re-runs it.
    pin_base = getattr(runner, "pin_base", None)
    if pin_base is not None:
        await pin_base(str(path))
    # SSPN-118/119: a project's own required-behavior manifest, if it has one. Language-
    # agnostic (the manifest carries argv, not code), so there is one implementation, not
    # a per-toolchain factory like `make_test_runner`'s. Self-skips without a manifest.
    required_behavior_runner = SubprocessRequiredBehaviorRunner()
    # What already fails, measured before anything is generated, so it is never counted against
    # this run (CB-764: four pre-existing test files that could not import in a fresh env failed
    # six runs of six while the new test passed). One extra suite run; SDLC_TEST_BASELINE=0 skips.
    baseline_facts = BaselineFacts.not_taken()
    if names_problems(runner) and baseline_enabled():
        check = await check_baseline(runner, str(path), emit)
        if check.stop:
            # B73: a build that is red before any change cannot be judged, and a machine that
            # cannot build it is not the change's to fix. Nothing has been spent; hand the ticket
            # back (the release guard below has not started) and say so.
            await _release_the_ticket(move, emit)
            raise FeatureRunError(check.stop, code=2)
        baseline_facts = BaselineFacts.from_check(check)
        if check.problems:
            runner = BaselineAwareRunner(runner, check.problems)

    # Attribute each leg's LLM spans + token ledger to a named stage, so the trace
    # reads implement / author_tests / refine instead of "unattributed".
    #
    # Everything from here to the PR runs inside the ticket-release guard. Handing the
    # ticket back was wired only into the "tests stayed red" path, so a codegen error —
    # the thing most likely to end a run early — sailed past it and left the ticket
    # In Progress anyway. A live run did exactly that, twice.
    # Every path a stage before the cover stage wrote. The cover stage's own test is the only
    # thing D3 may withdraw, and only when the cover stage created it.
    authored: set[str] = set()
    # SSPN-227: the run's own test files withdrawn when they were the only red tests, with their text.
    own_saved: dict[str, str] = {}
    judge_facts: JudgeFacts | None = None
    # ``not_reached`` until the manifest check runs green; "passed" would overstate a project that
    # has no manifest, where the check self-skips with ``passed=True`` and no items.
    required_behavior_state = "not_reached"
    try:
        with llm.stage("implement"):
            impl = await codegen.implement(
                spec=spec, path=str(path), issue_key=issue_key, skills=capability_plan.skills
            )
        emit(f"[implement] {[Path(f).name for f in impl.files]} - {impl.summary}")
        authored.update(impl.files)
        # SQL is single-phase: the migration IS the artifact and is validated by applying
        # it to an ephemeral database, so there is no separate test-authoring leg.
        if toolchain.author_tests:
            with llm.stage("author_tests"):
                tests = await codegen.author_tests(spec=spec, path=str(path), issue_key=issue_key)
            emit(f"[author_tests] {[Path(f).name for f in tests.files]} - {tests.summary}")
            authored.update(tests.files)
    except Exception:
        # Release and re-raise: the caller still sees the real failure, and the board no
        # longer claims someone is working the ticket.
        await _release_the_ticket(move, emit)
        raise

    from orchestrator.core.llm import BudgetExceededError

    try:
        passed = False
        iterations = 0
        # The last test run and the file its output went to, for what a failed run says (SSPN-407).
        last_run: Any = None
        last_log: Path | None = None
        # One allowance per kind of problem, not one pool for all three. A live run spent
        # iterations 1-2 on real test failures and 3-4 on type errors, so when the coverage
        # probe found its gap on iteration 5 there was nothing left to answer it with — the
        # change was fixable and the run reported FAILED. Each check now gets guaranteed room,
        # with a hard ceiling so a pathological run still terminates.
        spent = {"tests": 0, "types": 0, "coverage": 0, "required_behavior": 0}
        cover_written: list[str] = []
        withdrawn: list[str] = []
        withdrawn_production: list[str] = []
        rescue_pending = False  # the suite has not yet been run without the run's own tests
        own_unsupported = False  # D10: the rescue was made with no pre-existing test having run
        own_repaired: set[str] = set()  # C2: test files the model rewrote after they stalled the run
        repair_done = False  # the repair turn is offered once per run
        asked = False  # P4a: a person is asked once per run
        early_tried = False  # the environment-fault withdrawal is tried once per run
        own_decision = ""
        # SSPN-119: required_behavior gets its own pool rather than sharing tests'/types' —
        # the same reasoning as the comment above, applied to a fourth check.
        budgets = {
            "tests": max_refine,
            "types": max_refine,
            "coverage": _MAX_COVERAGE_FIXES,
            "required_behavior": max_refine,
        }
        ceiling = sum(budgets.values()) + 1
        # B80: failing `tests` runs that read exactly alike, twice in a row, mean the edits between
        # them did not change what fails. Only this pool is watched; SDLC_REFINE_PROGRESS=0 turns it off.
        tracker = StallTracker() if refine_progress_enabled() else None

        async def try_repair(failed: Any, failures: str) -> bool:
            """Offer the repair turn (C2); True when a test was rewritten, so the suite is run again."""
            nonlocal repair_done, ceiling
            repaired = await _repair_own_tests(
                path=path,
                result=failed,
                authored=authored,
                codegen=codegen,
                llm=llm,
                spec=spec,
                issue_key=issue_key,
                failures=failures,
                emit=emit,
            )
            repair_done = repaired is not None
            if not repaired:
                return False
            own_repaired.update(repaired)
            authored.update(repaired)
            ceiling += 1  # the run that follows must not run out of room
            return True

        async def try_ask(failed: Any, failures: str) -> str:
            """Ask a person about the failing tests (P4a). ``"continue"`` re-runs the suite, ``"stop"`` ends
            the run, and ``""`` leaves the rescue to do what it does today."""
            nonlocal asked, ceiling, repair_done, rescue_pending, runner, own_unsupported, own_decision
            if ask is None or asked or own_saved:
                return ""
            own = await _read_own_tests(path, failed, authored)
            if not own.verdict.own_only or not own.verdict.files:
                return ""
            asked = True
            diagnosis = diagnose(failures)
            question = OwnTestQuestion(
                files=own.verdict.files,
                names=own.verdict.names,
                cause=diagnosis.cause,
                evidence=diagnosis.evidence,
                suggestion=diagnosis.suggestion,
                failures=failures[-_ASK_FAILURES_LIMIT:],
            )
            emit(
                f"[ask] the run's own tests are failing ({diagnosis.cause}): "
                + ", ".join(Path(f).name for f in own.verdict.files)
                + " — waiting for a person"
            )
            try:
                answer = await ask(question)
            except BudgetExceededError:
                raise
            except Exception as exc:  # noqa: BLE001 - asking is an extra move; the rescue does not depend on it
                emit(f"[ask] failed: {type(exc).__name__}: {_scrub(str(exc))} — the rescue is what is left")
                return ""
            if answer is None or answer.choice not in OWN_TEST_CHOICES:
                emit("[ask] no usable answer — the rescue is what is left")
                return ""
            who = answer.by or "a person"
            own_decision = f"{answer.choice} by {who}"
            emit(f"[ask] {own_decision}")
            if answer.choice == "stop":
                return "stop"
            if answer.choice == "delete":
                rescue = await _rescue_own_tests(path, failed, authored, emit, by_person=True)
                own_saved.update(rescue.saved)
                if not own_saved:
                    return ""
                rescue_pending = True
                ceiling += 1
                own_unsupported = own_unsupported or rescue.unsupported
                runner = _NothingLeftToRun(runner, emit)
                return "continue"
            if answer.choice in ("suggest", "explain"):
                words = diagnosis.suggestion if answer.choice == "suggest" else answer.note
                repaired = await _repair_own_tests(
                    path=path,
                    result=failed,
                    authored=authored,
                    codegen=codegen,
                    llm=llm,
                    spec=spec,
                    issue_key=issue_key,
                    failures=failures,
                    emit=emit,
                    guidance=words,
                )
                if repaired:
                    own_repaired.update(repaired)
                    authored.update(repaired)
                    ceiling += 1
                    return "continue"
            return ""  # release: the rescue follows, as it does without a person

        while iterations < ceiling:
            result = await run_with_autoheal(runner, testenv, str(path), emit=emit)
            iterations += 1
            emit(f"[run_tests #{iterations}] passed={result.passed} rc={result.returncode}")
            last_run, last_log = result, record_test_run(record_dir, iterations, result.output)
            failures = result.output
            kind = "tests"
            if result.passed:
                rescue_pending = False
                if tracker is not None:
                    tracker.reset("tests")
                # Green is necessary and not sufficient. The generated tests are written by the
                # same model as the code and routinely exercise a new helper directly while never
                # importing the module the ticket was about — so they pass over a NameError or a
                # wrong attribute sitting on the line that matters. The type checker does not.
                changed = await _changed_files(path)
                failures = await _typecheck_the_change(path, testenv, changed, emit)
                kind = "types"
                if not failures:
                    # Type-clean and green still allows a change nothing tests. Probe each
                    # production file on its own; a gap is answered by writing the missing
                    # test, not by editing the implementation, so it goes to author_tests.
                    gaps = await _files_no_test_exercises(path, changed, runner, emit)
                    if gaps and own_saved:
                        # The gap is the withdrawn tests' own doing; failing the run over it would make the
                        # rescue empty. The label says so (SSPN-227).
                        emit(
                            "[cover] coverage gate waived — the run's own tests were withdrawn, so "
                            + ", ".join(Path(f).name for f in gaps)
                            + " is not proven tested"
                        )
                        gaps = []
                    if not gaps:
                        # SSPN-118/119: the last, most specific gate — a project's own
                        # required-behavior manifest, run after every cheaper check has
                        # already cleared. Self-skips (passed=True) without a manifest.
                        rb_started = time.monotonic()
                        rb_result = await required_behavior_runner.run(path=str(path))
                        # SSPN-121/D27: zero LLM calls here, but real wall-clock cost —
                        # recorded explicitly so the worklog doesn't read as "didn't run".
                        llm.ledger.record_deterministic("required_behavior", time.monotonic() - rb_started)
                        emit(f"[required_behavior] passed={rb_result.passed}")
                        if rb_result.passed:
                            required_behavior_state = (
                                "passed" if getattr(rb_result, "items", ()) else "no_manifest"
                            )
                            passed = True
                            break
                        if any(item.environment_blocked for item in rb_result.items):
                            # Same reasoning as the `tests` environment_blocker below:
                            # refine cannot edit its way out of a missing fixture/command.
                            emit("[required_behavior] stopping — environment-blocked, not a code problem")
                            break
                        kind = "required_behavior"
                        failures = rb_result.output
                    else:
                        if spent["coverage"] >= budgets["coverage"]:
                            # SSPN-195: the gaps outlived the cover attempts. Before failing a run
                            # whose tested change stands, try taking the untested files out — once.
                            if coverage_withdraw_enabled() and not withdrawn_production:
                                gone = await _withdraw_untested_production(
                                    path, changed, gaps, runner, testenv, emit, forget=toolchain.forget_files
                                )
                                if gone:
                                    withdrawn_production = gone
                                    ceiling += 1  # the pass that follows must not run out of room
                                    continue
                            emit("[cover] out of coverage attempts — the change is not proven tested")
                            break
                        spent["coverage"] += 1
                        with llm.stage("author_tests"):
                            covered = await codegen.author_tests(
                                spec=spec, path=str(path), issue_key=issue_key, gaps=gaps
                            )
                        emit(f"[cover] {[Path(f).name for f in covered.files]} - {covered.summary}")
                        # Only what the cover stage *created*. Nothing is committed until the
                        # run ends, so every generated test is untracked and `git checkout`
                        # cannot bring one back: withdrawing a file an earlier stage wrote —
                        # the spec's tests, or the file `author_tests` created and the cover
                        # stage appended to — would delete the ticket's own tests and open a
                        # PR with none of them.
                        cover_written.extend(_cover_created_tests(path, covered.files, authored))
                        authored.update(covered.files)
                        if not covered.files:
                            emit("[cover] no tests written for the gap — stopping rather than looping")
                            break
                        continue
            if kind == "tests":
                # Not a code problem: files this run never wrote cannot import a dependency the
                # environment lacks. Refine cannot edit its way out, and CB-764 watched it try.
                blocked = environment_blocker(result, authored, path)
                if blocked:
                    emit(f"[tests] stopping — {blocked}")
                    break
                # B73/D10: the machine or the feed failed, not the change.
                # ... and `SDLC_TEST_BASELINE=0` restores the old behaviour entirely, so refine is asked.
                blocked = midrun_blocker(result) if baseline_enabled() else ""
                if blocked:
                    emit(f"[tests] stopping — {blocked}")
                    break
            if (
                kind == "tests"
                and not own_saved
                and not rescue_pending
                and not early_tried
                and own_tests.enabled()
                and (missing_libs := await _own_environment_fault(path, result, authored))
            ):
                # No edit can add the library; withdraw the run's test now and let the suite decide, once.
                early_tried = True
                emit(
                    f"[rescue] early: the run's test imports {', '.join(missing_libs)}, which this "
                    "environment lacks and no edit can add; withdrawing it without a refine"
                )
                rescue = await _rescue_own_tests(path, result, authored, emit)
                own_saved.update(rescue.saved)
                if own_saved:
                    rescue_pending = True
                    ceiling += 1
                    own_unsupported = own_unsupported or rescue.unsupported
                    runner = _NothingLeftToRun(runner, emit)
                    continue
            if kind == "tests" and rescue_pending:
                # One withdrawal, one re-run. Red anyway: the cause was never only the run's own tests.
                break
            stalled = False
            if tracker is not None and kind == "tests":
                if comparable(result):
                    tracker.observe("tests", failure_signature(result))
                    stalled = tracker.stalled("tests")
                else:
                    # Killed, timed out, or an output clipped to the runner's limit: it cannot show that
                    # nothing changed, so it is neither a repeat nor the start of one.
                    tracker.reset("tests")
                if stalled:
                    repeats = tracker.repeats("tests")
                    try:
                        report = _stall_lines(repeats, result, failures, authored, spec, root=path)
                    except Exception:  # noqa: BLE001 - the evidence is advice; the stop does not depend on it
                        report = [_stall_headline(repeats)]
                    for line in report:
                        emit(line)
            if spent[kind] >= budgets[kind] or stalled:
                # The tests budget died on a test the cover stage itself wrote (CB-760). Withdraw
                # it — once, only those files — and let the suite the ticket actually asked for
                # decide. A red test the output does not attribute to a cover file is still fatal.
                culprits = (
                    [f for f in cover_written if _named_in_failures(f, failures)] if kind == "tests" else []
                )
                if culprits and not withdrawn:
                    await _withdraw_cover_tests(path, culprits, emit, attempts=spent["tests"])
                    withdrawn = list(culprits)
                    result = await run_with_autoheal(runner, testenv, str(path), emit=emit)
                    iterations += 1
                    emit(f"[run_tests #{iterations}] passed={result.passed} rc={result.returncode}")
                    last_run, last_log = result, record_test_run(record_dir, iterations, result.output)
                    if result.passed:
                        changed = await _changed_files(path)
                        passed = not await _typecheck_the_change(path, testenv, changed, emit)
                    break
                if (
                    kind == "tests"
                    and not own_saved
                    and not repair_done
                    and await try_repair(result, failures)
                ):
                    continue
                if kind == "tests" and not own_saved and not asked and ask is not None:
                    after_ask = await try_ask(result, failures)
                    if after_ask == "continue":
                        continue
                    if after_ask == "stop":
                        emit("[refine] stopped by the person's answer")
                        break
                if kind == "tests" and not own_saved:
                    rescue = await _rescue_own_tests(path, result, authored, emit)
                    own_saved.update(rescue.saved)
                    if own_saved:
                        rescue_pending = True
                        ceiling += 1  # the run that follows must not run out of room
                        own_unsupported = own_unsupported or rescue.unsupported
                        runner = _NothingLeftToRun(runner, emit)
                        continue
                if not stalled:  # a stall has already said why, with the evidence
                    emit(f"[refine] out of {kind} attempts — stopping")
                break
            spent[kind] += 1
            with llm.stage("refine"):
                change = await codegen.refine(
                    spec=spec, path=str(path), issue_key=issue_key, failures=failures
                )
            emit(f"[refine] {[Path(f).name for f in change.files]} - {change.summary}")
            authored.update(change.files)
            if not change.files:
                # Refine only edits files. Having changed none, the next run is
                # byte-identical to the one that just failed, so another iteration
                # cannot change the verdict — it just spends an LLM call to watch the
                # same error. The classic case is an environment fault the model
                # diagnoses correctly and structurally cannot act on ("install the
                # missing dependency"): left alone it burns every remaining iteration.
                if (
                    kind == "tests"
                    and not own_saved
                    and not repair_done
                    and await try_repair(result, failures)
                ):
                    continue
                if kind == "tests" and not own_saved and not asked and ask is not None:
                    after_ask = await try_ask(result, failures)
                    if after_ask == "continue":
                        continue
                    if after_ask == "stop":
                        emit("[refine] stopped by the person's answer")
                        break
                if kind == "tests" and not own_saved:
                    rescue = await _rescue_own_tests(path, result, authored, emit)
                    own_saved.update(rescue.saved)
                    if own_saved:
                        rescue_pending = True
                        ceiling += 1
                        own_unsupported = own_unsupported or rescue.unsupported
                        runner = _NothingLeftToRun(runner, emit)
                        continue
                emit("[refine] no file changes — not fixable by editing code; stopping early")
                break

        files = await _changed_files(path)

        if passed:
            await _prove_the_tests_test_something(path, files, runner, emit)
            judge_facts = await _satisfy_the_ticket(
                llm,
                codegen=codegen,
                runner=runner,
                testenv=testenv,
                path=path,
                issue_key=issue_key,
                spec=spec,
                max_revisions=max_judge_revisions,
                max_repairs=max_revision_repairs,
                emit=emit,
            )
            # A revision may have added a file no earlier stage touched (a doc, most often),
            # so the PR's file list has to be taken after the judge is satisfied, not before.
            files = await _changed_files(path)
    except BudgetExceededError:
        # The run's spend cap (SDLC_RUN_BUDGET_USD by default, B14) ran out mid-change. A
        # standalone run hands the ticket back, as a failed run does; a supervisor that asked
        # not to publish (`sdlc autorun`) parks the run with the work on its branch instead.
        if publish:
            await _release_the_ticket(move, emit)
        raise

    # B104: an empty selection that was let through means nothing was run after the withdrawal, whether or not
    # an existing test ran before it.
    if isinstance(runner, _NothingLeftToRun) and runner.fired:
        own_unsupported = True

    if not passed:
        if own_saved:
            _restore_own_tests(path, own_saved, emit)
        # A failed run is where the spend most needs explaining — it bought no PR.
        await log_run_cost("FAILED")
        # Put the ticket back. It was moved to In Progress before codegen so the board would
        # show the work being picked up; a run that then fails has produced no branch and no
        # PR, and leaving the ticket In Progress tells everyone looking at the board that
        # someone is on it. A live run did exactly this and the ticket sat there afterwards.
        await _release_the_ticket(move, emit)
        # Which tests, and where the whole output is; "tests failed" alone sent one to $TMPDIR (SSPN-407).
        why = failure_summary(last_run, last_log)
        raise FeatureRunError(
            f"VERDICT: FAILED after {iterations} test run(s) — not opening a PR."
            + (f" {why}" if why else ""),
            code=1,
        )

    # A rewritten test the rescue then withdrew no longer stands in the change: the withdrawal says it all.
    repaired_standing = sorted(f for f in own_repaired if f not in own_saved)

    # The last gate before anything is written, and the only one that is not a model. Every
    # automatic check upstream can be satisfied by a change that does nothing — a run reached
    # this line having committed a helper function it never called, with green tests, a passing
    # proof check and a judge whose reply was unreadable. A person reading the diff is the one
    # check none of that can fool.
    if gate is not None:
        emit("[gate] waiting for human approval — nothing has been committed yet")
        if not await gate(path, files):
            await log_run_cost("DECLINED")
            raise FeatureRunError(
                "VERDICT: DECLINED at the human gate — nothing committed, nothing pushed.", code=1
            )
        emit("[gate] approved")

    # What the run established, taken while the change is still uncommitted: the risk reading
    # re-extracts the worktree from `git status`, which a commit would empty.
    facts: RunFacts | None = None
    bundle_unavailable = ""
    if proof_bundle_enabled():
        try:
            facts = await _gather_facts(
                issue_key=issue_key,
                spec=spec,
                path=path,
                files=files,
                judge=judge_facts,
                baseline=baseline_facts,
                required_behavior=required_behavior_state,
                iterations=iterations,
                live=live,
                llm=llm,
                withdrawn=withdrawn,
                withdrawn_production=withdrawn_production,
                own_tests_withdrawn=sorted(own_saved),
                own_tests_unsupported=own_unsupported,
                own_tests_repaired=repaired_standing,
                own_tests_decision=own_decision,
            )
        except Exception as exc:  # noqa: BLE001 — recording must not change how a paid run ends
            bundle_unavailable = type(exc).__name__
            emit(f"[proof-bundle] unavailable: {bundle_unavailable}: {_scrub(str(exc))}")

    # 6. commit + 7. push + PR.
    title = f"{issue_key}: {spec['title']}"
    body = (
        _pr_body(spec, withdrawn, withdrawn_production)
        + _own_tests_note(sorted(own_saved), own_unsupported)
        + _own_tests_repaired_note(repaired_standing)
        + _own_tests_decision_note(own_decision)
    )
    pr_url: str | None = None
    publish_step: Callable[..., Awaitable[str]] | None = None
    # The build's own commit, when a supervisor reviews before the PR opens: what the review loop
    # commits after it is what the judge did not see. None until (and unless) that commit exists.
    build_sha: str | None = None
    if live:

        async def _publish(*, draft: bool = False, note: str = "", review: Any = None) -> str:
            # Mark in-progress and drop BACKLOG.md into the worktree BEFORE open_pr so
            # the PR carries the updated progress ledger (the "both locations" rule).
            set_progress(source, spec["intent_id"], status="in_progress", issue_key=issue_key)
            if plan is not None:
                write_backlog(path / local_backlog.name, source, plan, load_progress(source))
            # After the ledger is written (it is part of the diff) and before the PR opens (the
            # body is fixed then). Cost, fixes and the diff hash are taken now, not at the end of
            # the build: a supervisor's review loop spends and commits in between.
            bundle_md = await _proof_bundle_section(
                facts=facts,
                llm=llm,
                path=path,
                start_sha=start_sha,
                build_sha=build_sha,
                direct=bool(publish),
                review=review,
                unavailable=bundle_unavailable,
                record_dir=record_dir,
                emit=emit,
            )
            pr_body = f"{body}\n\n{bundle_md}" if bundle_md else body
            # Without an explicit base, ``gh`` targets the repo's *default* branch — which
            # for a repo whose contributing guide says "work off develop, never commit to
            # main" is precisely the wrong branch, with no way to say so from the CLI.
            # A change nothing the run wrote proves is not offered for merging as it stands (D9).
            draft = draft or bool(own_saved) or bool(repaired_standing)
            pr = await GhPRAdapter(
                commit_prefix=f"{issue_key}: ",
                base_branch=base_branch or os.getenv("SDLC_PR_BASE") or None,
            ).open_pr(
                issue_key=issue_key,
                path=str(path),
                branch=branch,
                title=title,
                body=f"{pr_body}\n\n{note}" if note else pr_body,
                draft=draft,
            )
            emit(f"[pr] opened{' as a draft' if draft else ''}: {pr.url}")
            # Now that the PR URL is known, record it and refresh the local ledger.
            set_progress(source, spec["intent_id"], status="in_progress", issue_key=issue_key, pr_url=pr.url)
            if plan is not None:
                write_backlog(local_backlog, source, plan, load_progress(source))
            await jira.comment_issue(
                issue_key, f"{'Draft PR' if draft else 'PR'} opened for this story: {pr.url}"
            )
            emit(f"[jira] commented PR link on {issue_key}")
            if not draft:
                # The work is done and waiting on a human. Done is never the agent's to set —
                # that is `sdlc complete`, after someone has actually looked at the change. A
                # draft is not waiting on a reviewer: the ticket stays In Progress.
                await move("In Review")
            await log_run_cost("PASSED", outcome=_attempt_outcome(spent))
            return str(pr.url)

        if publish:
            pr_url = await _publish()
        else:
            # The supervisor reviews first. Commit the build so its review sees a clean base.
            await _local_commit(path, title)
            build_sha = await _head_sha(path)
            emit("[commit] committed locally — the PR opens after the review")
            publish_step = _publish
    else:
        await _local_commit(path, title)
        emit("[commit] committed locally (safe mode — no push/PR)")

    return FeatureRunResult(
        passed=True,
        intent_id=spec["intent_id"],
        issue_key=issue_key,
        title=spec["title"],
        branch=branch,
        worktree=str(path),
        grounding_chars=grounding_chars,
        iterations=iterations,
        live=live,
        files=files,
        pr_url=pr_url,
        codegen=codegen,
        tests=runner,
        coverage_withdrawn=withdrawn,
        coverage_withdrawn_production=withdrawn_production,
        own_tests_withdrawn=sorted(own_saved),
        own_tests_unsupported=own_unsupported,
        own_tests_repaired=repaired_standing,
        own_tests_decision=own_decision,
        publish=publish_step,
        facts=facts,
    )


async def _git_bytes(path: Path, *args: str) -> bytes | None:
    """``git`` output in ``path``, or None when git fails or ``path`` is not a repository."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    return out if proc.returncode == 0 else None


async def _head_sha(path: Path) -> str | None:
    out = await _git_bytes(path, "rev-parse", "HEAD")
    return out.decode("utf-8", "replace").strip() or None if out is not None else None


async def _commits_since(path: Path, sha: str | None) -> int | None:
    """Commits on HEAD that ``sha`` does not have; None when that cannot be told."""
    if not sha:
        return None
    out = await _git_bytes(path, "rev-list", "--count", f"{sha}..HEAD")
    try:
        return int(out.decode().strip()) if out is not None else None
    except ValueError:
        return None


async def _diff_sha256(path: Path, start_sha: str | None) -> str | None:
    """SHA-256 of everything the branch changes against ``start_sha``, committed or staged.

    Stages the worktree first (``open_pr`` does the same a moment later), so the hash covers
    the files a commit would add. None when the start commit is unknown or git fails.
    """
    import hashlib

    if not start_sha or await _git_bytes(path, "add", "-A") is None:
        return None
    diff = await _git_bytes(path, "diff", "--cached", "--binary", "--no-color", "--no-ext-diff", start_sha)
    return hashlib.sha256(diff).hexdigest() if diff is not None else None


async def _proof_bundle_section(
    *,
    facts: RunFacts | None,
    llm: Any,
    path: Path,
    start_sha: str | None,
    build_sha: str | None,
    direct: bool,
    review: Any,
    unavailable: str,
    record_dir: Path | None,
    emit: Callable[[str], None],
) -> str:
    """The proof-bundle section for the PR body, and ``proof-bundle.json`` beside the run.

    Empty when the bundle is switched off. A bundle that cannot be built is one line saying so,
    never a failed PR: recording must not change how a run ends. ``direct`` is a publish with no
    review loop between the build and the PR, so no fix can have followed the judge; otherwise
    the fixes are the commits made since the build's own. ``review`` is the loop's result as the
    supervisor hands it back; a direct publish has none, a supervised one is expected to.
    """
    if facts is None:
        return f"> Spine proof bundle unavailable: {unavailable}." if unavailable else ""
    try:
        from orchestrator import __version__

        facts = replace(facts, cost=CostFacts.from_ledger(llm.ledger))
        bundle = build_bundle(
            facts,
            diff_sha256=await _diff_sha256(path, start_sha),
            spine_version=__version__,
            fixes_after_judge=0 if direct else await _commits_since(path, build_sha),
            review=ReviewFacts.from_loop(review) if review is not None else None,
            review_expected=not direct,
        )
        saved = write_bundle(record_dir, bundle)
        if saved is not None:
            emit(f"[proof-bundle] {saved}")
        return render_markdown(bundle)
    except Exception as exc:  # noqa: BLE001 — a bundle that cannot be built must not stop the PR
        emit(f"[proof-bundle] unavailable: {type(exc).__name__}: {_scrub(str(exc))}")
        return f"> Spine proof bundle unavailable: {type(exc).__name__}."


async def _gather_facts(
    *,
    issue_key: str,
    spec: dict[str, Any],
    path: Path,
    files: list[str],
    judge: JudgeFacts | None,
    baseline: BaselineFacts,
    required_behavior: str,
    iterations: int,
    live: bool,
    llm: Any,
    withdrawn: list[str],
    withdrawn_production: list[str],
    own_tests_withdrawn: list[str],
    own_tests_unsupported: bool = False,
    own_tests_repaired: list[str] | None = None,
    own_tests_decision: str = "",
) -> RunFacts:
    """What this run recorded about itself, for the PR's proof bundle.

    Safe mode opens no PR, so nothing would show a risk figure, and measuring one re-extracts
    the whole worktree: it is recorded as not computed, with the reason.
    """
    if live:
        risk = await assess_risk(
            str(path), files, uncertain=list(judge.uncertain) if judge else [], iterations=iterations
        )
    else:
        risk = RiskFacts.not_computed("safe mode — no PR is opened")
    return RunFacts(
        issue_key=issue_key,
        intent_id=str(spec.get("intent_id") or ""),
        title=str(spec.get("title") or ""),
        summary=str(spec.get("summary") or ""),
        acceptance_criteria=tuple(str(c) for c in (spec.get("acceptance_criteria") or [])),
        files=tuple(files),
        judge=judge,
        baseline=baseline,
        risk=risk,
        required_behavior=required_behavior,
        iterations=iterations,
        cost=CostFacts.from_ledger(llm.ledger),
        coverage_withdrawn=tuple(withdrawn),
        coverage_withdrawn_production=tuple(withdrawn_production),
        own_tests_withdrawn=tuple(own_tests_withdrawn),
        own_tests_unsupported=own_tests_unsupported,
        own_tests_repaired=tuple(own_tests_repaired or ()),
        own_tests_decision=own_tests_decision,
    )


async def commit_worktree(path: Path | str, message: str) -> bool:
    """Stage and commit everything in a worktree — the review loop's fixes, for `autorun`.

    True when a commit was made, False when there was nothing to commit. Raises RuntimeError
    with git's own words when git refuses (a pre-commit hook, a locked index): unlike the
    build's best-effort commit, a fix that silently failed to commit would be swept into the
    PR later by ``open_pr``'s ``add -A``, reviewed by nobody."""
    for argv in (["git", "add", "-A"], ["git", "commit", "-m", message]):
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(path), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        out, _ = await proc.communicate()
        text = out.decode("utf-8", "replace").strip()
        if proc.returncode != 0:
            if argv[1] == "commit" and "nothing to commit" in text:
                return False
            raise RuntimeError(text.splitlines()[-1] if text else f"git {argv[1]} failed")
    return True


__all__ = ["FeatureRunError", "FeatureRunResult", "commit_worktree", "run_feature"]
