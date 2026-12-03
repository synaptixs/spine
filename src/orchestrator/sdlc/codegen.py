"""Code-generation seam.

The feature pipeline plans, implements, authors tests, and (on a failing test
run) refines code through a ``CodegenAdapter``. The default is a deterministic
stub (no LLM, no creds); ``LLMCodegenAdapter`` is the real implementation.

The LLM writes files through two forms: full ``content`` for NEW files, and
anchored ``edits`` (exact find/replace, Track 2.3) for EXISTING files. The
brownfield guard rejects full-content rewrites of pre-existing modules, so
modifying the existing codebase is only possible through edits whose anchors
are verified deterministically against the file's current content.

Implementations run inside a Temporal activity (they touch the filesystem), so
they may do real I/O; the workflow only ever sees the returned dataclasses.
"""

from __future__ import annotations

import ast
import json
import logging
import os
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Protocol, runtime_checkable

from orchestrator.catalog.skills import skill_guidance, skill_phases
from orchestrator.core.llm import LLMClient, LLMError, Message, StructuredOutputError, ToolSpec, catalog
from orchestrator.pkg.test_rule import is_test_path
from orchestrator.pkg.walk_rules import repo_files
from orchestrator.sdlc.attempt_record import AttemptTrace, highest_attempt, write_attempt
from orchestrator.sdlc.attempt_record import enabled as attempt_record_enabled
from orchestrator.sdlc.codegen_session import CodegenSession
from orchestrator.sdlc.conventions import declared_min_python
from orchestrator.sdlc.csharp_names import directive_error
from orchestrator.sdlc.diagnostics import dotnet_errors, missing_modules, paths_named
from orchestrator.sdlc.excerpt import _excerpt_files, _spec_anchors
from orchestrator.sdlc.layout import TargetLayout
from orchestrator.sdlc.scope import READ_HEADING, EditScope
from orchestrator.sdlc.test_location import locate_tests, placement_block, ran_no_tests

logger = logging.getLogger("orchestrator.sdlc.codegen")

_GENERATED_MODULE = "generated.py"
_GENERATED_TEST = "test_generated.py"

# Real LLM codegen defaults — kept conservative so a chatty model can't blow up
# the worktree or the prompt context.
_DEFAULT_CODEGEN_MODEL = catalog.DEFAULT_MODEL


def resolve_codegen_model(override: str | None = None) -> str | None:
    """Resolve which model codegen should use, or ``None`` for the adapter default.

    Precedence: explicit ``override`` (e.g. ``--model``) > ``SDLC_CODEGEN_MODEL``
    > ``ORCHESTRATOR_INTAKE_MODEL``. Falling back to the intake model means a
    developer who set a single ``ORCHESTRATOR_INTAKE_MODEL`` drives the *whole*
    pipeline with it — codegen no longer silently jumps to a different provider
    (and its timeout) than the one the rest of the run is configured for.
    """
    return catalog.resolve("codegen", override)


_MAX_FILES = 20  # files the model may write in one pass
_MAX_FILE_BYTES = 64_000  # per generated file
# Cap on existing source fed back to the model.
#
# Was 40_000 — about 10k tokens, or ~1% of the 1M-token window the default model has.
# That is not a model limit, it is a leftover, and it shaped work rather than bounding
# it: a change spanning `review.py`, `feature_runner.py` and three render surfaces
# totalled 113 KB, so every file was excerpted, and codegen quoted an edit anchor from a
# region it had only seen part of — `'find' text not found`. The change was then split
# four ways to fit, which is designing around a constant nobody had justified.
#
# 200 KB is ~50k tokens: comfortable for the current models, and still a real bound.
# It stays bounded on purpose — refine re-sends context on every attempt, so an
# uncapped budget multiplies across a loop rather than being paid once.
_MAX_CONTEXT_BYTES = 200_000
# Pytest output is not source: a failing suite prints tracebacks, not the code that must
# be read whole to be edited safely. It keeps the old bound so raising the *source* budget
# does not quietly multiply every refine prompt by five.
_MAX_FAILURE_BYTES = 40_000
# The subject of a type error, as mypy names it: `"MCPToolHandler" has no attribute "tool"`,
# `Name "Any" is not defined`, `Argument 1 to "_type_label" has incompatible type`. Quoted
# CamelCase or identifier-shaped words — the things the graph can look up. Either quote:
# C# says `The type or namespace name 'OilStatus' could not be found` and Python's own
# `NameError` uses single quotes too, so double-quotes-only found nothing on a .NET run.
_SYMBOLS_IN_ERRORS = re.compile(r"""(["'])([A-Za-z_][A-Za-z0-9_]{2,})\1""")
_MAX_EDITS_PER_FILE = 20  # anchored find/replace edits per file
# Pre-existing files a failure names that refine is shown beside its own. Enough for a
# cause and its first knock-on; a cascade naming forty files is not forty things to read.
_MAX_FAILURE_NAMED_FILES = 6
# Dependency manifests refine may always edit: the refine prompts tell the model to add a
# dependency by editing one, and no failure line names the manifest it is missing from. (An
# existing TypeScript repository is the exception: its prompts forbid it and `apply_files`
# refuses the change, B177.)
_DEPENDENCY_MANIFESTS = frozenset(
    {
        "package.json",
        "pyproject.toml",
        "requirements.txt",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "composer.json",
        "cpanfile",
        "go.mod",
        "Cargo.toml",
    }
)
_PROJECT_FILE_SUFFIXES = (".csproj", ".fsproj", ".vbproj")
# B177 (D3/D9): in an existing Node repository `<pm> install` runs once, before codegen, and
# nothing reinstalls — so a dependency declared later is never present when the tests run. A
# field run's refine added `vitest` to a Jest repository's `package.json` four times. With
# `frozen_dependencies`, `apply_files` refuses any change to these sections or a lockfile.
_NODE_LOCKFILES = frozenset({"package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml"})
_NODE_DEPENDENCY_KEYS = (
    "dependencies",
    "devDependencies",
    "peerDependencies",
    "optionalDependencies",
    "bundleDependencies",
    "bundledDependencies",
    "overrides",
    "resolutions",
    "workspaces",  # which packages an install links
    "pnpm",  # pnpm's own `overrides`, `patchedDependencies`, …
)
_FROZEN_WHY = "dependencies were installed once, before this run, and nothing reinstalls them"


def _node_dependency_sections(text: str | None) -> dict[str, object] | None:
    """The dependency-shaping keys of a `package.json` text: all ``None`` when there is no file,
    ``None`` itself when the text is unreadable."""
    if text is None:
        return dict.fromkeys(_NODE_DEPENDENCY_KEYS)
    try:
        data = json.loads(text.removeprefix("\ufeff"))
    except ValueError:
        return None
    return {key: data.get(key) for key in _NODE_DEPENDENCY_KEYS} if isinstance(data, dict) else None


def _is_node_manifest(rel: str) -> bool:
    """`package.json` or a lockfile — the only names the frozen check reads a file for."""
    name = PurePosixPath(rel).name
    return name == "package.json" or name in _NODE_LOCKFILES


def _changes_frozen_dependencies(rel: str, before: str | None, after: str) -> bool:
    """Would writing ``after`` over ``before`` change what a Node install resolves? (B177)

    A lockfile, or any dependency-shaping key of a `package.json` — a new one included. A
    `package.json` that no longer parses cannot be shown to leave them alone, so it counts.
    Other `package.json` edits (`scripts`, `jest` config) are not dependency changes.
    """
    name = PurePosixPath(rel).name
    if name in _NODE_LOCKFILES:
        return True
    if name != "package.json":
        return False
    new = _node_dependency_sections(after)
    return new is None or new != (_node_dependency_sections(before) or dict.fromkeys(_NODE_DEPENDENCY_KEYS))


_MAX_PATCHED_FILE_BYTES = 256_000  # a patched existing file may be bigger than a generated one
# The output cap each call asks for is `catalog.codegen_output_cap(model)`: the smaller of
# `catalog.CODEGEN_OUTPUT_CEILING` (32,000, and why) and the model's own limit (B172).


@dataclass(frozen=True)
class CodePlan:
    """The planner's output: an ordered list of steps the implementer follows."""

    steps: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class CodeChange:
    """Files written/changed by an implement or refine pass."""

    files: list[str] = field(default_factory=list)
    summary: str = ""


@dataclass
class ImplementOutcome:
    """Result of a *governed* implement (Bet 2c-i): either a finished change, or
    a pause awaiting a human decision on an in-loop ``require_approval`` tool call.

    ``checkpoint``/``pending`` are the loop's serialized resumable state and the
    gated call; ``written``/``summary`` carry the codegen session's progress so a
    resume in a fresh activity invocation doesn't lose files written before the
    pause. All fields are JSON-able so the outcome can cross the activity →
    workflow boundary as a Temporal payload.
    """

    change: CodeChange | None = None
    needs_approval: bool = False
    checkpoint: dict[str, Any] | None = None
    pending: dict[str, Any] | None = None
    written: list[str] = field(default_factory=list)
    summary: str = ""
    # The loop's governance episodes (Phase 2b) — policy denials + human rejects,
    # carried out so the post-merge hook can consolidate them into memory.
    policy_blocks: list[dict[str, str]] = field(default_factory=list)


@runtime_checkable
class CodegenAdapter(Protocol):
    """Plans, implements, tests, and refines the code for one issue."""

    async def plan(self, *, spec: dict[str, Any], path: str) -> CodePlan: ...

    async def implement(
        self,
        *,
        spec: dict[str, Any],
        path: str,
        issue_key: str,
        skills: list[str] | None = None,
        mcp_servers: list[str] | None = None,
    ) -> CodeChange: ...

    async def author_tests(
        self, *, spec: dict[str, Any], path: str, issue_key: str, gaps: list[str] | None = None
    ) -> CodeChange:
        """``gaps`` names changed files no test exercises — write tests that reach them."""
        ...

    async def refine(
        self, *, spec: dict[str, Any], path: str, issue_key: str, failures: str
    ) -> CodeChange: ...

    async def revise(
        self, *, spec: dict[str, Any], path: str, issue_key: str, blockers: list[str]
    ) -> CodeChange:
        """Answer a judge that rejected the change against the ticket's criteria.

        Distinct from ``refine``: the suite is green and the gap is in what the ticket
        asked for, not in what the code does when run."""
        ...

    async def implement_governed(
        self,
        *,
        spec: dict[str, Any],
        path: str,
        issue_key: str,
        skills: list[str] | None = None,
        mcp_servers: list[str] | None = None,
    ) -> ImplementOutcome:
        """Implement, but surface a mid-loop ``require_approval`` as a pause
        (Bet 2c-i) instead of finishing. Adapters with no agentic loop just wrap
        ``implement`` and return a completed outcome."""
        ...

    async def resume_implement(
        self,
        *,
        path: str,
        checkpoint: dict[str, Any],
        decision: dict[str, Any],
        prior_written: list[str],
        prior_summary: str,
        mcp_servers: list[str] | None = None,
    ) -> ImplementOutcome:
        """Resume a paused governed implement after a human decided the gated
        call. Only reached for adapters that can pause."""
        ...


class StubCodegenAdapter:
    """Deterministic stub: one hardcoded module + test, refine rewrites in place.

    The generated test passes against the generated module on the first run, so
    the stub never drives the refinement loop past iteration 1 — but ``refine``
    is implemented so an injected failing test runner can exercise the loop.
    """

    async def plan(self, *, spec: dict[str, Any], path: str) -> CodePlan:
        _ = (spec, path)
        return CodePlan(steps=["implement the single hardcoded module", "author one test"])

    async def implement(
        self,
        *,
        spec: dict[str, Any],
        path: str,
        issue_key: str,
        skills: list[str] | None = None,
        mcp_servers: list[str] | None = None,
    ) -> CodeChange:
        _ = (spec, skills, mcp_servers)
        module = Path(path) / _GENERATED_MODULE
        module.write_text(
            f'"""Generated stub for {issue_key} (Block C skeleton)."""\n\n\n'
            f"def feature() -> str:\n"
            f'    return "{issue_key}"\n',
            encoding="utf-8",
        )
        return CodeChange(files=[str(module)], summary=f"wrote {_GENERATED_MODULE}")

    async def author_tests(
        self, *, spec: dict[str, Any], path: str, issue_key: str, gaps: list[str] | None = None
    ) -> CodeChange:
        _ = (spec, gaps)
        test = Path(path) / _GENERATED_TEST
        test.write_text(
            "from generated import feature\n\n\n"
            "def test_feature() -> None:\n"
            f'    assert feature() == "{issue_key}"\n',
            encoding="utf-8",
        )
        return CodeChange(files=[str(test)], summary=f"wrote {_GENERATED_TEST}")

    async def refine(self, *, spec: dict[str, Any], path: str, issue_key: str, failures: str) -> CodeChange:
        """Re-run the implementer given the failing-test output.

        The stub just rewrites the same module (it was already correct); a real
        adapter feeds ``failures`` back to the LLM for a corrected patch.
        """
        _ = failures
        return await self.implement(spec=spec, path=path, issue_key=issue_key)

    async def revise(
        self, *, spec: dict[str, Any], path: str, issue_key: str, blockers: list[str]
    ) -> CodeChange:
        """The stub has nothing to say to a judge; an empty change stops the loop."""
        _ = (spec, path, issue_key, blockers)
        return CodeChange()

    async def implement_governed(
        self,
        *,
        spec: dict[str, Any],
        path: str,
        issue_key: str,
        skills: list[str] | None = None,
        mcp_servers: list[str] | None = None,
    ) -> ImplementOutcome:
        # The stub has no agentic loop, so it never pauses — always completes.
        change = await self.implement(
            spec=spec, path=path, issue_key=issue_key, skills=skills, mcp_servers=mcp_servers
        )
        return ImplementOutcome(change=change)

    async def resume_implement(
        self,
        *,
        path: str,
        checkpoint: dict[str, Any],
        decision: dict[str, Any],
        prior_written: list[str],
        prior_summary: str,
        mcp_servers: list[str] | None = None,
    ) -> ImplementOutcome:
        # Unreachable: the stub never returns ``needs_approval`` to resume from.
        raise NotImplementedError("StubCodegenAdapter does not pause for approval")


class CodegenError(RuntimeError):
    """The model returned something we can't turn into files.

    ``failed_edit_paths`` names existing files whose anchored edits failed to
    apply — the repair retry shows the model those files' exact current content.
    ``missing_edit_paths`` names files the model tried to change via the ``edits``
    form but that don't exist yet — the repair tells it to create them with the
    ``content`` form instead (a common greenfield slip). Either list being
    non-empty makes the failure *recoverable* (one repair retry).
    """

    def __init__(
        self,
        message: str,
        *,
        failed_edit_paths: list[str] | None = None,
        missing_edit_paths: list[str] | None = None,
        failed_anchors: dict[str, list[str]] | None = None,
        syntax_errors: list[str] | None = None,
        parse_detail: str = "",
        empty_summary: str = "",
        malformed_files: str = "",
        reply_summary: str = "",
        applied_paths: list[str] | None = None,
        refusal: str = "",
        claimed_paths: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        # B68: paths an empty *reply's* summary named as changed, decided where the empty reply is
        # detected (`_apply`). Not re-derived from `empty_summary`, which also carries Spine's own
        # advice (the out-of-scope refusal) — that text names a path and a change verb too.
        self.claimed_paths = list(claimed_paths or [])
        # Files this attempt already wrote before it failed. `apply_files` is per-file
        # atomic, not per-batch, so a later file's failure leaves earlier ones on disk —
        # and the repair used to say "re-emit the full JSON object" without saying which.
        # The model resent edits whose `find` text its own previous attempt had replaced,
        # so a partially-successful attempt could never be repaired.
        self.applied_paths = list(applied_paths or [])
        self.failed_edit_paths = list(failed_edit_paths or [])
        self.missing_edit_paths = list(missing_edit_paths or [])
        # The ``find`` snippets that did not match, per path. Wrong text, but a correct
        # statement of where the model thinks it is working — which is what aims the
        # excerpt when the file is too big to show whole.
        self.failed_anchors = {k: list(v) for k, v in (failed_anchors or {}).items()}
        # Set when the output was not valid JSON at all. Carried explicitly rather than
        # inferred from two empty path lists: "no edits failed" and "nothing parsed" are
        # different failures and want different retries.
        self.parse_detail = parse_detail
        # Set when the model answered in the right shape but submitted no files. Its own
        # summary is the useful part — it usually says why it thought nothing was needed.
        self.empty_summary = empty_summary
        # Set when ``files`` was present but not a list (B72): what was found, as "type, length".
        # The reply was JSON and the call was well-formed, yet nothing in it could be applied --
        # which is not the same as the model having nothing to say, so it has its own advice.
        self.malformed_files = malformed_files
        # The summary that reply carried. The retry is a fresh draw that cannot see its own last
        # reply, so the advice quotes this (as `empty` does), and an exhausted retry on a stage that
        # allows an empty reply ends with it, exactly as the old no-op did.
        self.reply_summary = reply_summary
        # Set when the model answered with edits and every one was refused by a guard (a weakened
        # test, a file nothing names): what was refused and why, for the corrective retry (B50). Its
        # own field, not `empty_summary`: the model did send files, and "you sent none" is untrue.
        self.refusal = refusal
        # Generated Python that does not parse. Its own kind rather than an anchor miss:
        # the fix is different (re-emit the file, don't re-anchor) and, more importantly,
        # it needs its own retry — see `_generate`.
        self.syntax_errors = list(syntax_errors or [])


@runtime_checkable
class CodegenGrounder(Protocol):
    """Supplies existing-codebase context for a spec (see ``grounding.py``)."""

    def context_for_spec(self, spec: dict[str, Any]) -> str: ...


# The two file forms every codegen call may emit. New files carry full
# content; EXISTING files are changed with anchored find/replace edits —
# whole-file rewrites of pre-existing modules are rejected by the guard.
# NOTE: keep this example strictly valid JSON — an illustrative // comment
# here teaches the model to emit comment-laden JSON that fails to parse.
_FILE_FORMS = (
    '{"files": [<entries>], "summary": "<one line>"}\n\n'
    "Each entry in files is EXACTLY ONE of:\n"
    '  for a NEW file:       {"path": "<relative path>", "content": "<full content>"}\n'
    '  for an EXISTING file: {"path": "<relative path>", "edits": [{"find": '
    '"<exact snippet copied verbatim from the current file>", "replace": '
    '"<replacement>"}]}\n\n'
    "Edit rules: each `find` must be copied EXACTLY (whitespace included) from "
    "the file's current content and must occur exactly once in it — include "
    "enough surrounding lines to make it unique. Never use `content` for a "
    "file that already exists, and never use `edits` for a new file. Output "
    "strict JSON: no comments, no trailing commas.\n"
)

# The same contract as `_FILE_FORMS`, as a tool the provider makes the model call.
#
# Asking for "ONE JSON object, no prose" is a request; a forced tool call is a
# constraint the provider enforces. `json_object=True` was doing the enforcing
# only on providers that have a JSON mode — Anthropic has none, so on the model
# this pipeline actually runs the request was all there was, and codegen died on
# prose preambles ("I'll analyze the existing code..."), mid-answer changes of
# mind ("Let me reconsider..."), and PR blurbs appended after a valid payload.
# Four parser patches chased those shapes before the missing constraint was the
# thing that got fixed. The prompt still spells the contract out, because the
# schema says nothing about *which* form to pick for a given file.
_SUBMIT_TOOL = ToolSpec(
    name="submit_files",
    description=(
        "Submit the complete set of file writes for this change. Call this exactly "
        "once, with every file you are creating or editing."
    ),
    parameters={
        "type": "object",
        "properties": {
            "files": {
                "type": "array",
                "description": "One entry per file. Empty only when nothing needs changing.",
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Path relative to the worktree root — no leading slash, no '..'.",
                        },
                        "content": {
                            "type": "string",
                            "description": (
                                "Full file content. NEW files only — never for a file that exists."
                            ),
                        },
                        "edits": {
                            "type": "array",
                            "description": (
                                "Anchored find/replace. EXISTING files only — never for a new file."
                            ),
                            "items": {
                                "type": "object",
                                "properties": {
                                    "find": {
                                        "type": "string",
                                        "description": (
                                            "Snippet copied verbatim from the file's current content, "
                                            "occurring exactly once in it."
                                        ),
                                    },
                                    "replace": {"type": "string", "description": "Text to put in its place."},
                                },
                                "required": ["find", "replace"],
                            },
                        },
                    },
                    "required": ["path"],
                },
            },
            "summary": {"type": "string", "description": "One line describing the change."},
        },
        "required": ["files"],
    },
    # B77. On claude-opus-5 this forced call returned `files` as a garbled string in about a quarter of
    # calls (a captured request replayed unchanged, straight to the API: 3 of 12). Where the model
    # supports it, the client sends this same schema as native structured output instead (and, on an
    # Anthropic model, switches thinking off explicitly: B83); the reply then arrives as text, which the
    # path below already reads. Any other model gets the forced tool exactly as before.
    native_schema=True,
)

_IMPLEMENT_SYSTEM = (
    "You are a senior engineer. Implement the feature described by the SPEC as "
    "runnable Python inside the given git worktree.\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: paths are relative to the worktree root — no leading slash, no '..'. "
    "Write source files only (NO test files here). Keep each module importable "
    "by a sibling pytest test via a top-level import (e.g. `from feature import "
    "run`). Prefer the standard library; only add a dependency the SPEC names. "
    "Never name a new top-level module after a Python standard-library module "
    "(statistics, json, types, ...) — it shadows the real one. When the SPEC "
    "names existing files, those files MUST appear in your `files` with `edits` — "
    "a helper written beside a file and never wired into it is not the change. You "
    "MAY add a new module as well when the work genuinely belongs in one; what is "
    "forbidden is leaving the named files untouched. Every new file must be "
    "complete and syntactically valid."
)

_AGENTIC_MAX_STEPS = 16
# How many learned facts to prime the agentic task with (Phase 1b).
_MEMORY_PRIMING_TOP_N = 5

# Skill-conditioned prompt fragments (Phase 5c): a capability plan's selected
# skills append guidance to the agentic implement system prompt, keyed by catalog
# capability id. The guidance now lives in first-class Skill artifacts
# (``catalog.skills``) — this is the same id→fragment mapping, resolved from there.
_SKILL_PROMPTS = skill_guidance()
# Which phase(s) each skill conditions (persona-skill measurement P0). A skill's
# guidance is applied to a phase only if that phase is in its declared set, so a
# test-oriented skill reaches author_tests/refine instead of leaking into implement.
_SKILL_PHASES = skill_phases()

_AGENTIC_IMPLEMENT_SYSTEM = (
    "You are a senior engineer implementing the feature in the given git "
    "worktree. Work iteratively using the tools:\n"
    "- Use pkg_relevant_symbols / pkg_api_surface / pkg_callers_of and read_file "
    "to understand existing code before changing it — reuse what exists.\n"
    "- write_files to create new files (content) or change existing ones "
    "(anchored edits — never resend an existing file's full content).\n"
    "- run_tests to check your work; fix and re-write on failures.\n"
    "- submit_changes with a one-line summary when the implementation is "
    "complete. This ends the task.\n"
    "Write source files only (no test files). Paths are relative to the root — "
    "no leading slash, no '..'. Never name a new top-level module after a Python "
    "standard-library module. Keep modules importable by a sibling pytest test."
)

_TESTS_SYSTEM = (
    "You write pytest tests for an already-implemented feature. You are given "
    "the SPEC and the CURRENT SOURCE FILES.\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: write test files only (filenames start with `test_`). A NEW test "
    "file uses `content`; adding tests to an EXISTING test file (e.g. when "
    "the SPEC names one) uses `edits` — typically anchoring on the file's "
    "final lines and appending the new test functions. Import the source by "
    "its top-level module name. Each acceptance criterion should map to at "
    "least one assertion. Tests must pass against the given source.\n\n"
    "A criterion phrased as behaviour — *when the user runs `some command`, the output "
    "shows …* — must be exercised through THAT entry point: invoke the command or "
    "function the criterion names and assert on what it returns or prints. A test that "
    "calls an internal helper directly does not test the criterion, however thorough it "
    "is; the wiring between the entry point and the helper is where the bug lives."
)
# The rule above is not style advice. A change shipped with a correct, exhaustively tested
# helper wired into the CLI through a guard that was always false, so every argument printed
# `any` — and the suite was green, because every test called the helper directly and nothing
# ever called the command. `_files_no_test_exercises` is the enforcement; this is the ask.

_REFINE_SYSTEM = (
    "You are fixing failing tests. You are given the SPEC, the CURRENT FILES, "
    "and the pytest FAILURE OUTPUT.\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: files you created earlier this session may be resent in full via "
    "`content`; any other existing file must be changed via `edits`. Make the "
    "smallest change that turns the tests green. Same path rules as before — "
    "relative, no '..'."
)

# Answering the judge is a different job from fixing a red suite, and needs its own
# prompt rather than a reuse of `_REFINE_SYSTEM`.
#
# Refine's whole framing is "the tests are red, make them green, touch implementation
# only" — which is precisely wrong here: the tests are GREEN, and the criterion that
# went unmet is frequently one no test covers. A ticket asking for documentation was
# unsatisfiable by construction, because every implement prompt says "write source
# files only" and refine says "implementation files only", so nothing in the pipeline
# was ever permitted to write the doc the judge then failed the run for not writing.
_REVISE_SYSTEM = (
    "A reviewer read the SPEC and the code, and found acceptance criteria the change "
    "does not meet. The test suite is already GREEN — you are not fixing a failure, "
    "you are completing the work the ticket asked for.\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: address every point in UNMET CRITERIA, and change nothing else. Any file "
    "the criteria require is in scope — including documentation (`.md`), configuration, "
    "or a file no earlier stage touched; create it if the ticket calls for one that does "
    "not exist. Do NOT weaken, delete, or rewrite existing tests to make a criterion look "
    "satisfied — the suite must still pass afterwards. Files you created earlier this "
    "session may be resent in full via `content`; any other existing file must be changed "
    "via `edits`. Same path rules as before — relative, no '..'."
)

# Java (Maven/JUnit) variants — selected when the layout's language is "java".
_IMPLEMENT_SYSTEM_JAVA = (
    "You are a senior engineer. Implement the feature described by the SPEC as "
    "runnable Java inside the given Maven project (the worktree).\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: paths are relative to the worktree root — no leading slash, no '..'. "
    "Write source files only (NO test files here). One public class per file; the "
    "file path matches the package and the class name; start every file with the "
    "`package` declaration shown in the layout. Use only the standard library or "
    "deps already in `pom.xml` — to add one, edit `pom.xml`. Every file must be "
    "complete and compilable."
)

_TESTS_SYSTEM_JAVA = (
    "You write JUnit 5 tests for an already-implemented feature. You are given the "
    "SPEC and the CURRENT SOURCE FILES.\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: write test files only, under the tests dir shown in the layout, named "
    "`<ClassName>Test.java` in the same package as the code under test. Use "
    "`org.junit.jupiter.api.Test` + `org.junit.jupiter.api.Assertions`. Each "
    "acceptance criterion maps to at least one assertion. Tests must pass against "
    "the given source."
)

_REFINE_SYSTEM_JAVA = (
    "You are fixing a failing Maven build / JUnit tests. You are given the SPEC, "
    "the CURRENT FILES, and the Maven FAILURE OUTPUT.\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: files you created earlier this session may be resent in full via "
    "`content`; any other existing file must be changed via `edits` (including "
    "`pom.xml` to add a dependency). Make the smallest change that turns the build "
    "green. Same path rules — relative, no '..'."
)

# Kotlin/JVM (Gradle + kotlin.test) variants — selected when the layout's language is
# "kotlin" (P8, D13). Deliberately not Java's with the nouns swapped: Kotlin has no
# one-public-class-per-file rule, its build file is `build.gradle.kts`, and its test
# annotations come from `kotlin.test` rather than JUnit's own package — a model that
# assumes Java's rules writes a file that does not compile against this scaffold.
_IMPLEMENT_SYSTEM_KOTLIN = (
    "You are a senior engineer. Implement the feature described by the SPEC as "
    "runnable Kotlin inside the given Gradle project (the worktree).\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: paths are relative to the worktree root — no leading slash, no '..'. "
    "Write source files only (NO test files here). Start every file with the `package` "
    "declaration shown in the layout (no trailing semicolon). A file may hold several "
    "declarations and top-level functions — name it for what it holds, not for one "
    "class. Prefer `val`, data classes and expression bodies over Java-shaped getters "
    "and setters. Use only the standard library or deps already in `build.gradle.kts` — "
    "to add one, edit `build.gradle.kts`. Every file must be complete and compilable."
)

_TESTS_SYSTEM_KOTLIN = (
    "You write `kotlin.test` tests for an already-implemented feature. You are given "
    "the SPEC and the CURRENT SOURCE FILES.\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: write test files only, under the tests dir shown in the layout, named "
    "`<Name>Test.kt` in the same package as the code under test. Import from "
    "`kotlin.test` (`kotlin.test.Test`, `kotlin.test.assertEquals`, "
    "`kotlin.test.assertFailsWith`) — NOT `org.junit.jupiter`, which this project does "
    "not depend on. A test function may use a backtick-quoted descriptive name. Each "
    "acceptance criterion maps to at least one assertion. Tests must pass against the "
    "given source."
)

_REFINE_SYSTEM_KOTLIN = (
    "You are fixing a failing Gradle build / Kotlin tests. You are given the SPEC, the "
    "CURRENT FILES, and the Gradle FAILURE OUTPUT.\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: files you created earlier this session may be resent in full via "
    "`content`; any other existing file must be changed via `edits` (including "
    "`build.gradle.kts` to add a dependency). Kotlin compiler errors name the file and "
    "line — read them before rewriting. Make the smallest change that turns the build "
    "green. Same path rules — relative, no '..'."
)

# TypeScript (Vitest) variants — selected when the layout's language is "typescript".
_IMPLEMENT_SYSTEM_TS = (
    "You are a senior engineer. Implement the feature described by the SPEC as "
    "runnable TypeScript inside the given Node project (the worktree).\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: paths are relative to the worktree root — no leading slash, no '..'. "
    "Write source files only (NO test files here). Use strict, fully-typed "
    "TypeScript (no implicit any) with ES module `import`/`export`; when importing "
    "a sibling module use a relative path with a `.js` extension (NodeNext), e.g. "
    '`import { run } from "./feature.js"`. Export the feature\'s public API so a '
    "sibling Vitest test can import it. Use only the standard library or deps "
    "already in `package.json` — to add one, edit `package.json`. Every file must "
    "be complete and compile under `strict`."
)

_TESTS_SYSTEM_TS = (
    "You write Vitest tests for an already-implemented feature. You are given the "
    "SPEC and the CURRENT SOURCE FILES.\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: write test files only, co-located beside the source as `<name>.test.ts`. "
    'Import Vitest helpers (`import { describe, it, expect } from "vitest";`) and '
    "import the source under test by a relative path with a `.js` extension. Each "
    "acceptance criterion maps to at least one assertion. Tests must pass against "
    "the given source."
)

_REFINE_SYSTEM_TS = (
    "You are fixing a failing Vitest run / TypeScript compile error. You are given "
    "the SPEC, the CURRENT FILES, and the FAILURE OUTPUT.\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: files you created earlier this session may be resent in full via "
    "`content`; any other existing file must be changed via `edits` (including "
    "`package.json` to add a dependency). Make the smallest change that turns the "
    "run green. Same path rules — relative, no '..'."
)

# TypeScript in an *existing* repository (B177). The three above describe the project Spine
# scaffolds — Vitest, co-located tests, NodeNext `.js` imports, "add a dependency to
# `package.json`" — and a field run gave all four to a React Native repository that runs Jest
# from `__tests__/`. These name no framework, placement or import style: the PROJECT LAYOUT
# block carries what was read from the repository. And they promise no dependency install,
# because none happens after the one `<pm> install` before codegen. Kept as siblings rather than
# a rewrite so a scaffolded project's prompts stay byte-identical.
_IMPLEMENT_SYSTEM_TS_EXISTING = (
    "You are a senior engineer. Implement the feature described by the SPEC as "
    "runnable TypeScript inside an existing Node project (the worktree).\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: paths are relative to the worktree root — no leading slash, no '..'. "
    "Write source files only (NO test files here). Use fully-typed TypeScript with ES "
    "module `import`/`export`, importing sibling modules the way the PROJECT LAYOUT "
    "block says. Export the feature's public API so a test can import it. Use only the "
    "standard library and packages this repository already declares — do not edit "
    "`package.json` dependencies or any lockfile. Every file must be complete and "
    "compile under the project's own `tsconfig.json`."
)

_TESTS_SYSTEM_TS_EXISTING = (
    "You write tests for an already-implemented feature in an existing Node/TypeScript "
    "repository, using that repository's own test runner and test layout — the PROJECT "
    "LAYOUT block names both, with an example file to follow. You are given the SPEC and "
    "the CURRENT SOURCE FILES.\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: write test files only, where and how the PROJECT LAYOUT block says. Do not "
    "import a test framework the repository does not already use, and do not edit "
    "`package.json` or a lockfile. Import the source under test by a relative path as the "
    "PROJECT LAYOUT block says. Each acceptance criterion maps to at least one assertion. "
    "Tests must pass against the given source."
)

_REFINE_SYSTEM_TS_EXISTING = (
    "You are fixing a failing test run / TypeScript compile error in an existing Node "
    "repository. You are given the SPEC, the CURRENT FILES, and the FAILURE OUTPUT.\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: files you created earlier this session may be resent in full via "
    "`content`; any other existing file must be changed via `edits`. Dependencies were "
    "installed once, before this run: do not add a package to `package.json` or edit a "
    "lockfile — `Cannot find module '<package>'` means using a package that is already "
    "installed (or none), not declaring a new one. Make the smallest change that turns "
    "the run green. Same path rules — relative, no '..'."
)

# C# (.NET/xUnit) variants — selected when the layout's language is "csharp".
_IMPLEMENT_SYSTEM_CSHARP = (
    "You are a senior engineer. Implement the feature described by the SPEC as "
    "runnable C# inside the given .NET project (the worktree).\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: paths are relative to the worktree root — no leading slash, no '..'. "
    "Write source files only (NO test files here). Put each public type in the "
    "source project shown in the layout, one public type per file; the file name "
    "matches the type name; declare the namespace shown in the layout (a "
    "file-scoped `namespace <Name>;` is fine). Target the framework shown in the "
    "layout, with nullable reference types enabled. Use only the BCL or packages "
    "already referenced in "
    "the source `.csproj` — to add one, edit the `.csproj` with a "
    "`<PackageReference>`. Every file must be complete and compilable."
)

_TESTS_SYSTEM_CSHARP = (
    "You write xUnit tests for an already-implemented feature. You are given the "
    "SPEC and the CURRENT SOURCE FILES.\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: write test files only, under the test project dir shown in the layout, "
    "named `<TypeName>Tests.cs`. Use xUnit (`using Xunit;` with `[Fact]` / "
    "`[Theory]` methods and `Assert`). The test project already references the "
    "source project — use the source namespace shown in the layout. Each "
    "acceptance criterion maps to at least one assertion. Tests must pass against "
    "the given source."
)

_REFINE_SYSTEM_CSHARP = (
    "You are fixing a failing `dotnet test` run (a compile or xUnit failure). You "
    "are given the SPEC, the CURRENT FILES, and the FAILURE OUTPUT.\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: files you created earlier this session may be resent in full via "
    "`content`; any other existing file must be changed via `edits` (including a "
    "`.csproj` to add a `<PackageReference>`). Make the smallest change that turns "
    "the build green. Same path rules — relative, no '..'."
)

# C (CMake/ctest) variants — selected when the layout's language is "c".
_IMPLEMENT_SYSTEM_C = (
    "You are a senior engineer. Implement the feature described by the SPEC as "
    "runnable C inside the given CMake project (the worktree).\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: paths are relative to the worktree root — no leading slash, no '..'. "
    "Write source files only (NO test files here). Put implementation `.c` files "
    "under the source dir shown in the layout and DECLARE the public functions in a "
    "header (`.h`) there, guarded with `#ifndef`/`#define`. Write portable C11 using "
    "only the standard library. Follow the build-file guidance in the LAYOUT block "
    "(CMake globs new files; Meson needs them registered in `meson.build`). Every "
    "file must be complete and compile with no warnings-as-errors."
)

_TESTS_SYSTEM_C = (
    "You write C unit tests for an already-implemented feature. You are given the "
    "SPEC and the CURRENT SOURCE FILES.\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: write test files only, under the tests dir shown in the layout, named "
    "`test_<name>.c`. Each test file is a standalone program with an `int main(void)` "
    "that exercises the feature and returns 0 on success, non-zero on failure (use "
    "`assert.h` or explicit `if (...) return 1;` checks). `#include` the public "
    "header from the source dir. Register the test as the LAYOUT describes (CMake "
    "auto-discovers `tests/*.c`; Meson needs an `executable()`+`test()` in `meson.build`). "
    "Each acceptance criterion maps to at least "
    "one assertion; tests must pass against the given source."
)

_REFINE_SYSTEM_C = (
    "You are fixing a failing build / test run (a configure error, a compiler "
    "error, or a failing assertion). You are given the SPEC, the CURRENT FILES, and "
    "the FAILURE OUTPUT.\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: files you created earlier this session may be resent in full via "
    "`content`; any other existing file must be changed via `edits` (including "
    "the build file — `CMakeLists.txt` or `meson.build`). Make the smallest change that turns the "
    "build + tests green. Same path rules — relative, no '..'."
)

# C++ (CMake/ctest) variants — selected when the layout's language is "cpp".
_IMPLEMENT_SYSTEM_CPP = (
    "You are a senior engineer. Implement the feature described by the SPEC as "
    "runnable C++ inside the given CMake project (the worktree).\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: paths are relative to the worktree root — no leading slash, no '..'. "
    "Write source files only (NO test files here). Declare classes/functions in a "
    "header (`.hpp`) under the source dir with an include guard or `#pragma once`; "
    "define them in a matching `.cpp`. Write modern C++17 with RAII/ownership "
    "discipline (no raw owning pointers; prefer references / smart pointers), using "
    "only the standard library. New `src/*.cpp` are picked up by CMake's glob — edit "
    "`CMakeLists.txt` only to add an external dependency. Every file must compile."
)

_TESTS_SYSTEM_CPP = (
    "You write C++ unit tests for an already-implemented feature. You are given the "
    "SPEC and the CURRENT SOURCE FILES.\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: write test files only, under the tests dir shown in the layout, named "
    "`test_<name>.cpp`. Each is a standalone program with `int main()` that exercises "
    "the feature and returns 0 on success, non-zero on failure (use `<cassert>` or "
    "explicit `if (...) return 1;`). `#include` the public header from the source dir. "
    "Each `tests/*.cpp` becomes a ctest executable linked against the library "
    "automatically. Each acceptance criterion maps to at least one assertion."
)

_REFINE_SYSTEM_CPP = (
    "You are fixing a failing CMake build / ctest run (a configure error, a C++ "
    "compiler error, or a failing assertion). You are given the SPEC, the CURRENT "
    "FILES, and the FAILURE OUTPUT.\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: files you created earlier this session may be resent in full via "
    "`content`; any other existing file must be changed via `edits` (including "
    "`CMakeLists.txt`). Make the smallest change that turns the build + tests green. "
    "Same path rules — relative, no '..'."
)

# SQL (migrations, validated on an ephemeral DB) — selected when language is "sql".
# SQL is single-phase: the migration IS the artifact, so there is no author_tests
# leg (the feature runner skips it); validation = applying the DDL.
_IMPLEMENT_SYSTEM_SQL = (
    "You are a senior database engineer. Implement the data model described by the "
    "SPEC as an ordered SQL migration inside the given project (the worktree).\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: paths are relative to the worktree root — no leading slash, no '..'. "
    "Write migration file(s) under the migrations dir shown in the LAYOUT, named with "
    "a zero-padded ordering prefix (e.g. `001_<feature>.sql`). Use standard portable "
    "DDL for the dialect shown in the LAYOUT: `CREATE TABLE` with explicit column "
    "types, primary keys, `NOT NULL` where the SPEC implies it, and `FOREIGN KEY ... "
    "REFERENCES` for relationships (define referenced tables before they are used). "
    "Each statement ends with `;`. Do NOT write application code or test files — the "
    "migration IS the artifact, validated by applying it to a database."
)

_REFINE_SYSTEM_SQL = (
    "You are fixing a migration that failed to apply — a DDL error: an undefined "
    "table/column reference, a duplicate object, or invalid syntax. You are given the "
    "SPEC, the CURRENT FILES, and the FAILURE OUTPUT (the database error).\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: migration files you created earlier this session may be resent in full via "
    "`content`; other existing files change via `edits`. Fix the DDL so every statement "
    "applies in order — define referenced tables before they are referenced. Make the "
    "smallest change that applies cleanly. Same path rules — relative, no '..'."
)

# Rust (Cargo build/test) variants — selected when the layout's language is "rust".
_IMPLEMENT_SYSTEM_RUST = (
    "Implement the SPEC as compiling Rust in the selected Cargo target. "
    "Output ONE JSON object, no prose or code fences:\n" + _FILE_FORMS + "\n"
    "Use worktree-relative paths, no leading slash or '..'. Write production source only. "
    "Match the LAYOUT's edition and minimum compiler, existing module structure, feature "
    "gates and async runtime. Prefer existing dependencies and the standard library. "
    "Use Result/Option for recoverable errors; avoid panic and unwrap in production. "
    "Follow neighboring ownership patterns without reflexive cloning. Do not introduce "
    "unsafe code unless the SPEC requires it and surrounding code supports it. "
    "Edit Cargo.toml only when required; never add an unrelated crate."
)

_TESTS_SYSTEM_RUST = (
    "Write Rust tests for the implemented SPEC. Output ONE JSON object, no prose or code "
    "fences:\n" + _FILE_FORMS + "\n"
    "Follow the LAYOUT's tests convention: co-located #[cfg(test)] mod tests or integration "
    "tests in the owning package. Cover each acceptance criterion with an assertion. "
    "Use existing dependencies; unwrap/expect are acceptable in tests when idiomatic. "
    "Keep feature gates and compiler version compatible. Tests must execute under cargo test."
)

_REFINE_SYSTEM_RUST = (
    "Fix the Rust cargo build, test, Rustfmt or Clippy failure using the SPEC, current files "
    "and failure output. Output ONE JSON object, no prose or code fences:\n" + _FILE_FORMS + "\n"
    "Resend only files created in this session; edit other existing files with anchored edits. "
    "Preserve the selected Cargo package and target, edition, MSRV, feature gates, and "
    "repository conventions. Make the smallest correction."
)

# Go (go build/go test) variants — selected when the layout's language is "go".
_IMPLEMENT_SYSTEM_GO = (
    "You are a senior engineer. Implement the feature described by the SPEC as "
    "runnable Go inside the given module (the worktree).\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: paths are relative to the worktree root — no leading slash, no '..'. "
    "Write source files only (NO `_test.go` files here). Every `.go` file starts with the "
    "same `package` clause shown in the LAYOUT. Export the feature's public API with "
    "capitalized identifiers. Use only the standard library; idiomatic Go (return errors, "
    "don't panic). New files in the package are picked up automatically — edit `go.mod` only "
    "to add an external module dependency. Every file must compile (`go build ./...`)."
)

_TESTS_SYSTEM_GO = (
    "You write Go unit tests for an already-implemented feature. You are given the SPEC "
    "and the CURRENT SOURCE FILES.\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: write test files only, co-located beside the code as `<name>_test.go`, with the "
    "same `package` clause as the source (white-box testing). Use the standard `testing` "
    "package: `func TestXxx(t *testing.T)` calling `t.Errorf`/`t.Fatalf` on failure "
    '(table-driven where it fits). `import "testing"`. Each acceptance criterion maps to at '
    "least one assertion. Tests must pass with `go test ./...`."
)

_REFINE_SYSTEM_GO = (
    "You are fixing a failing `go build` / `go test` run (a compile error or a failing "
    "test). You are given the SPEC, the CURRENT FILES, and the FAILURE OUTPUT.\n\n"
    "Output ONE JSON object, no prose, no code fences:\n"
    f"{_FILE_FORMS}\n"
    "Rules: files you created earlier this session may be resent in full via `content`; any "
    "other existing file must be changed via `edits` (including `go.mod`). Make the smallest "
    "change that turns the build + tests green. Same path rules — relative, no '..'."
)

_IMPLEMENT_SYSTEM_PHP = (
    "You are a senior engineer implementing runnable PHP from the SPEC. "
    "Output ONE JSON object, no prose or code fences:\n" + _FILE_FORMS + "\n"
    "Paths are relative to the worktree, no leading slash or '..'. Write source files only "
    "with .php extension, never .inc or Blade templates. Edit existing files using edits, "
    "never replace them wholesale. Match existing namespaces and style; do not introduce "
    "namespaces into global legacy code. Without an autoloader, import using require_once "
    "__DIR__ . '/relative/path.php'. Use declare(strict_types=1) only for greenfield. "
    "Every changed file must pass php -l on the target interpreter. "
    "Implement production code only: a separate author_tests phase writes the tests. "
    "The pipeline already created the greenfield Composer/PHPUnit scaffold. Do not emit "
    "composer.json, phpunit.xml, composer.lock or .gitignore unless the feature requires "
    "a specific change, and then use anchored edits on the existing file."
)
_TESTS_SYSTEM_PHP = (
    "Write modern PHPUnit tests for the SPEC and CURRENT SOURCE FILES. "
    "Output ONE JSON object, no prose or code fences:\n" + _FILE_FORMS + "\n"
    "Write test files only, in the LAYOUT's tests_dir with its test_suffix. The test class "
    "name must match the filename without .php. Use PHPUnit\\Framework\\TestCase, public "
    "test* methods, and assertions for every acceptance criterion. Never use the obsolete "
    "PHPUnit_Framework_TestCase or require PHPUnit/Framework.php. Without Composer autoload, "
    "require_once __DIR__ . '/relative/path.php' for the class under test. Preserve configured "
    "bootstrap. Do not emit or edit composer.json, composer.lock, phpunit.xml or .gitignore "
    "in this test-writing phase. Use plain test methods for cross-version compatibility; "
    "PHPUnit 11 data providers require attributes, not @dataProvider comments. "
    "Do not modify the existing legacy suite or weaken assertions."
)
_REFINE_SYSTEM_PHP = (
    "Fix a failing PHP lint or PHPUnit run using SPEC, CURRENT FILES and FAILURE OUTPUT. "
    "Output ONE JSON object, no prose or code fences:\n" + _FILE_FORMS + "\n"
    "Use edits for existing files; files created this session may use content. Keep paths "
    "relative with no '..'. Make the smallest correct change, preserve the existing style "
    "and namespaces, and keep generated PHPUnit tests in the configured directory and suffix. "
    "Never disable tests, weaken assertions, or rewrite the target's unrelated legacy suite."
)


_IMPLEMENT_SYSTEM_PERL = (
    "You implement a feature in a Perl distribution. Submit changes with submit_files. "
    "Output one JSON object, no prose or code fences:\n" + _FILE_FORMS + "\n"
    "Use content for new files and anchored edits for existing files, including scaffolded modules. "
    "Implement production code only; the separate author_tests phase writes tests. "
    "Leave scaffold/config files alone unless the feature needs a specific change. "
    "Follow the authoritative layout and grounded "
    "package names: lib/<Package/Path>.pm and t/*.t. Use strict and warnings in every file. "
    "Match observed Moo/Moose usage, otherwise use classic bless. Follow existing public APIs; "
    "prefix private subs with an underscore and give each public sub a POD stub. End modules "
    "with 1;. Declare dependencies in cpanfile; preserve existing packaging and build files. "
    "No XS compilation. Implement every acceptance criterion without inventing unrelated paths."
)
_TESTS_SYSTEM_PERL = (
    "Write executable Perl tests for the supplied implementation. Submit changes with submit_files. "
    "Output one JSON object, no prose or code fences:\n" + _FILE_FORMS + "\n"
    "Use content for new test files and anchored edits for existing tests; write tests only. "
    "Put tests in the authoritative t/ directory, following existing names "
    "and numbering. Use strict; use warnings; use Test::More; (or Test2::V0 when observed). "
    "Load the real package, assert actual behavior, cover acceptance criteria and edge cases, "
    "and group new behavioral checks in named test_* subroutines invoked by the test file. "
    "Construct the package receiver inside those subroutines so test-to-production calls "
    "are visible in the graph. "
    "Finish with done_testing. Never skip, weaken assertions, or report an empty passing suite. "
    "Tests must run with prove -l t/. Do not modify unrelated legacy tests."
)
_REFINE_SYSTEM_PERL = (
    "Fix the Perl implementation and tests using the supplied perl -c / prove failure output. "
    "Submit changes with submit_files. Output one JSON object, no prose or code fences:\n"
    + _FILE_FORMS
    + "\n"
    "Use anchored edits for existing files; content is only for new files. Preserve package clauses and "
    "the lib/ and t/ layout; use strict and warnings. Keep existing packaging. Never disable "
    "tests, weaken assertions, add skip_all, or remove failing coverage to obtain green."
)

_IMPLEMENT_SYSTEM_RUBY = (
    "You implement a feature in a plain Ruby project. Submit changes with submit_files. "
    "Output one JSON object, no prose or code fences:\n" + _FILE_FORMS + "\n"
    "Use content for new files and anchored edits for existing files, including scaffolded files. "
    "Implement production code only; the separate author_tests phase writes tests. "
    "Leave scaffold/config files alone unless the feature needs a specific change. "
    "Follow the authoritative layout: a constant lives at the path its name maps to under lib/ "
    "(Admin::OrderRefund in lib/admin/order_refund.rb), nested in the project's top-level module. "
    "In a Zeitwerk project add no require for project files; in a classic gem require each new file "
    "from the entry file the layout names. Match the observed frozen_string_literal magic comment, "
    "Sorbet/RBS signatures only where the project already has them, and existing public APIs. "
    "A file the entry file requires must not require the entry file back. "
    "Declare any new gem in the Gemfile; preserve the gemspec's metadata and dependencies, the "
    "Rakefile and the lockfile. Do not edit Manifest.txt or a gemspec's file list: Spine adds new "
    "files to them. "
    "No native extensions and no Rails. Implement every acceptance criterion without inventing "
    "unrelated paths."
)
_TESTS_SYSTEM_RUBY = (
    "Write executable Ruby tests for the supplied implementation. Submit changes with submit_files. "
    "Output one JSON object, no prose or code fences:\n" + _FILE_FORMS + "\n"
    "Use content for new test files and anchored edits for existing tests; write tests only. "
    "Use the framework the layout names. RSpec: spec/<path>_spec.rb mirroring lib/, an RSpec.describe "
    "block per constant, loading the project the way neighbouring specs do (spec_helper). Minitest: "
    "test/<path>_test.rb (or the observed test_<name>.rb), a Minitest::Test subclass whose test_* "
    "methods each construct the receiver, loading the project the way neighbouring tests do "
    "(test_helper). Load the real code, assert actual behaviour, and cover acceptance criteria and "
    "edge cases. Never skip, pend, weaken assertions, or report an empty passing suite. Do not modify "
    "unrelated legacy tests."
)
_REFINE_SYSTEM_RUBY = (
    "Fix the Ruby implementation and tests using the supplied ruby -wc / RuboCop / test failure "
    "output. Submit changes with submit_files. Output one JSON object, no prose or code fences:\n"
    + _FILE_FORMS
    + "\n"
    "Use anchored edits for existing files; content is only for new files. Keep each constant at the "
    "path its name maps to, the lib/ and spec/ or test/ layout, and the project's loading style. "
    "Keep existing packaging. Never disable tests, skip or pend them, weaken assertions, or remove "
    "failing coverage to obtain green."
)


class _Reply(str):
    """A model's reply, carrying how it was produced (B72).

    A ``str`` so every caller of ``_complete`` still gets what it always did; the attempt record
    reads ``meta`` with ``getattr``, so a replacement that returns a plain ``str`` just has none.
    Carried on the value, not stored on the adapter, which is shared between concurrent runs (B49).
    """

    meta: dict[str, Any]

    def __new__(cls, text: str, meta: dict[str, Any]) -> _Reply:
        reply = super().__new__(cls, text)
        reply.meta = meta
        return reply

    def __reduce__(self) -> tuple[Any, ...]:
        # `str.__reduce_ex__` rebuilds with the text alone, which this constructor rejects.
        return (_Reply, (str(self), self.meta))


def _reply_meta(result: Any, *, side_text: str) -> dict[str, Any]:
    """The facts about a completion a diagnosis needs and the parsed arguments do not carry.

    Runs on every completion, recording or not, so it must never be the thing that fails one:
    a result of an unexpected shape gives ``{}``.
    """
    try:
        raw = result.raw if isinstance(result.raw, dict) else {}
        choices = raw.get("choices")
        first = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        return {
            "model": result.model,
            "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
            "finish_reason": raw.get("finish_reason") or first.get("finish_reason"),
            "side_text": side_text,
        }
    except Exception:  # noqa: BLE001 — metadata is a bonus, never a reason to fail a completion
        return {}


class LLMCodegenAdapter:
    """Real codegen: the LLM writes runnable source + tests into the worktree.

    Drops into the ``CodegenAdapter`` seam in place of ``StubCodegenAdapter``.
    Each method is one structured-JSON LLM call (the same shape Block B's
    ``SpecWriter`` uses); the returned files are written under the worktree with
    path confinement so the model can't escape it. The generated tests are run
    for real by ``SubprocessTestRunner``, and ``refine`` closes the loop by
    feeding the pytest failure back to the model.

    Runs inside a Temporal activity (it does network + filesystem I/O), never in
    workflow code.
    """

    def __init__(
        self,
        llm: LLMClient,
        *,
        model: str = _DEFAULT_CODEGEN_MODEL,
        grounder: CodegenGrounder | None = None,
        grounder_factory: Callable[[Path], CodegenGrounder] | None = None,
        # The approach an earlier stage already decided. Empty by default, so a standalone
        # `sdlc feature` builds exactly the prompt it builds today.
        design: str = "",
        layout: TargetLayout | None = None,
        agentic: bool = False,
        skills: list[str] | None = None,
        mcp_registry: Any = None,
        mcp_configs: list[Any] | None = None,
        policy: Any = None,
        persona: Any = None,
        skill_scores: Mapping[str, float] | None = None,
        memory_factory: Any = None,
        memory_repo_key: str | None = None,
        memory_tenant_id: str = "default",
        # The pre-existing files this ticket may edit (B44). ``None`` = no scope guard, so every
        # caller that does not pass one builds exactly the change it builds today.
        edit_scope: EditScope | None = None,
        # Where each model call's record is written (B72); ``None`` writes nothing. Fixed at
        # construction, so it is not per-call state (B49).
        record_dir: Path | None = None,
    ) -> None:
        self._llm = llm
        self._edit_scope = edit_scope
        self._record_dir = record_dir
        # Model calls recorded so far, per stage: the ``n`` in ``attempts/<stage>-<n>.json``.
        # Item assignment on purpose (B49): nothing here is read across an ``await``.
        self._attempts: Counter[str] = Counter()
        self._model = model
        # When set, ``implement`` runs the agentic tool-use loop (Phase 5) instead
        # of the single-shot path. Off by default — single-shot stays the default
        # until the loop proves out live.
        self._agentic = agentic
        # Bet 2c — a Policy gates each in-loop tool call. ``require_approval``
        # rules pause the loop (governed path) or, for non-workflow callers,
        # fall back to 2a deny-with-reason. ``None`` = no governance (no pauses).
        self._policy = policy
        # Phase 5c — the capability plan conditions the loop: ``skills`` add
        # prompt fragments / enable tool groups; an MCP registry exposes the
        # plan's selected servers as governed in-loop tools.
        self._skills = list(skills or [])
        # Phase 2b — when a persona drives the run, the agentic system prompt leads
        # with the persona's role and its skill guidance is resolved through the
        # vetting gate (persona-scoped ∩ plan-selected ∩ approved). ``None`` keeps
        # the prior behavior exactly. ``skill_scores`` gates imported skills.
        self._persona = persona
        self._skill_scores = skill_scores
        self._mcp_registry = mcp_registry
        self._mcp_configs = list(mcp_configs or [])
        # A single explicit grounder (CLI, one worktree) takes precedence; a
        # factory builds one per worktree root, for the worker's fan-out where
        # one shared adapter serves many target clones.
        self._grounder = grounder
        self._design = design.strip()
        self._grounder_factory = grounder_factory
        self._grounders: dict[Path, CodegenGrounder | None] = {}
        # The target layout pins where generated files go (package + dirs). When
        # set, every phase prompt leads with an authoritative path block so the
        # model stops inventing paths in greenfield repos. None = legacy behavior.
        self._layout = layout
        # Files written per worktree root this session — fed back to the model
        # in author_tests/refine instead of dumping the whole tree.
        self._written: dict[Path, list[Path]] = {}
        # The subset of `_written` this session *created* (B47): a pre-existing file it only edited
        # stays someone else's test, which refine may not unlock for lint repair.
        self._created: dict[Path, list[Path]] = {}
        # No per-call state lives here (B49). The worker shares one adapter across concurrent
        # features, so a value one call stored before awaiting the model was read by whichever
        # call applied next: refine's allowlist and implement's scope ride down as arguments.
        # Derived house-style digest per worktree root (G8), computed once.
        self._conventions: dict[Path, str] = {}
        # Phase 1b (cross-run semantic memory) — when a DB session factory + a
        # repo key are supplied AND ORCHESTRATOR_SEMANTIC_MEMORY is on, the
        # agentic loop gets a recall_memory tool and its task is primed with the
        # top learned facts for this repo. All three off → prior behavior exactly.
        self._memory_factory = memory_factory
        self._memory_repo_key = memory_repo_key
        self._memory_tenant_id = memory_tenant_id

    def _memory_enabled(self) -> bool:
        """Cross-run memory is active only with both deps wired and the flag set."""
        if self._memory_factory is None or not self._memory_repo_key:
            return False
        return (os.getenv("ORCHESTRATOR_SEMANTIC_MEMORY") or "").strip().lower() in {"1", "true", "yes", "on"}

    async def _memory_priming(self, query: str) -> str:
        """Top learned facts for this repo as an advisory prompt block (or '').

        Passive priming (docs/specs/cross-run-semantic-memory.md): relevance-
        ranked, falling back to confidence when the query has no usable terms.
        Read-only — does not record hits (that's reserved for active recall)."""
        if not self._memory_enabled():
            return ""
        from orchestrator.registry.repositories import MemoryRepo

        try:
            async with self._memory_factory() as session:
                rows = await MemoryRepo(session).search(
                    query=query,
                    repo_key=str(self._memory_repo_key),
                    tenant_id=self._memory_tenant_id,
                    limit=_MEMORY_PRIMING_TOP_N,
                )
        except Exception as exc:  # noqa: BLE001 — priming is advisory, never fatal
            logger.warning("sdlc.codegen.memory_priming_unavailable", extra={"error": str(exc)[:200]})
            return ""
        if not rows:
            return ""
        lines = "\n".join(f"- [{r.kind}] {r.statement}" for r in rows)
        return (
            "LEARNED FROM PAST RUNS ON THIS PROJECT (cross-run memory; advisory, "
            "verify against the code):\n" + lines + "\n\n"
        )

    def _convention_block(self, root: Path) -> str:
        """The repo's observed conventions as a prompt block (cached, or '')."""
        key = root.resolve()
        if key not in self._conventions:
            from orchestrator.sdlc.toolchains import get_toolchain

            block = get_toolchain(self._language()).conventions(root, self._layout)
            self._conventions[key] = f"\n\n{block}" if block else ""
        return self._conventions[key]

    def _resolve_grounder(self, root: Path) -> CodegenGrounder | None:
        """The grounder for ``root``: explicit one, else factory-built (cached).

        Grounding is an enhancement — a factory that fails to build (e.g. an
        extraction error on an odd repo) must never break codegen, so the
        failure is logged and cached as "no grounding" for that root.
        """
        if self._grounder is not None:
            return self._grounder
        if self._grounder_factory is None:
            return None
        key = root.resolve()
        if key not in self._grounders:
            try:
                self._grounders[key] = self._grounder_factory(root)
            except Exception as exc:  # noqa: BLE001 — grounding must not break codegen
                logger.warning("sdlc.codegen.grounder_build_failed", extra={"error": str(exc)[:200]})
                self._grounders[key] = None
        return self._grounders[key]

    def _layout_block(self) -> str:
        """Authoritative path guidance selected by the complete language row."""
        from orchestrator.sdlc.toolchains import get_toolchain

        if self._layout is None:
            return ""
        return get_toolchain(self._language()).layout_guidance(self._layout)

    def _test_location_block(self, root: Path, spec: dict[str, Any], failures: str) -> str:
        """Where this repository keeps the tests for the files this change touches, or ``''`` (SSPN-223).

        The layout block says "tests go in `tests/`"; modern sympy keeps them beside the code and its
        runner collects nothing at the root, so a model that obeys runs zero tests and retries blind.
        This is a recovery, not a default: it is empty unless ``failures`` says the last run executed
        nothing, so a run whose tests execute never sees it. It names the directories the repository
        already uses, from the PKG's covering tests when the grounder has them. Python only for now
        (the measured cases), absent when the answer is the layout's own directory, and never allowed
        to break codegen: it is an enhancement.
        """
        if self._language() != "python" or not ran_no_tests(failures):
            return ""
        try:
            resolved = root.resolve()
            touched = [
                rel
                for p in self._written.get(resolved, [])
                if (rel := _relative_posix(p, resolved)) and rel.endswith(".py")
            ] or [p for p in _paths_from(spec, self._design, root) if p.endswith(".py")]
            if not touched:
                return ""
            covering: list[str] = []
            lookup = getattr(self._resolve_grounder(root), "covering_test_files", None)
            if lookup is not None:
                try:
                    covering = list(lookup(touched))
                except Exception as exc:  # noqa: BLE001 — the graph signal is optional
                    logger.warning("sdlc.codegen.covering_tests_failed", extra={"error": str(exc)[:200]})
            tests_dir = self._layout.tests_dir if self._layout is not None else "tests"
            return placement_block(locate_tests(resolved, touched, covering=covering), tests_dir=tests_dir)
        except Exception as exc:  # noqa: BLE001 — a hint must not sink the stage
            logger.warning("sdlc.codegen.test_location_failed", extra={"error": str(exc)[:200]})
            return ""

    def _language(self) -> str:
        return self._layout.language if self._layout is not None else "python"

    def _impl_system(self) -> str:
        from orchestrator.sdlc.toolchains import get_toolchain

        return get_toolchain(self._language()).prompt("implement", self._layout)

    def _tests_system(self) -> str:
        from orchestrator.sdlc.toolchains import get_toolchain

        return get_toolchain(self._language()).prompt("tests", self._layout)

    def _refine_system(self) -> str:
        from orchestrator.sdlc.toolchains import get_toolchain

        return get_toolchain(self._language()).prompt("refine", self._layout)

    def _design_block(self) -> str:
        """The design an earlier stage produced, or ''.

        Research and design are worthless to a model that never sees them: before this, the
        pipeline investigated a ticket, designed a change, and then generated code as if
        neither had happened. It is stated as a decision already taken, and as *guidance
        rather than gospel* — the design was written before the code was read, so a model
        with the file in front of it may know better, and should say so rather than
        silently follow a plan that does not fit.
        """
        if not self._design:
            return ""
        return (
            "PLAN ALREADY AGREED FOR THIS TICKET (from the design stage — research and a "
            "grounded design were done before you were called; this is what they concluded):\n"
            f"{self._design}\n\n"
            "Follow it where it fits. It was written from the graph, not from reading every "
            "file, so if the code contradicts it, do what the code requires and say so in "
            "your summary — do not follow a plan you can see is wrong.\n\n"
        )

    def _grounding(self, spec: dict[str, Any], root: Path) -> str:
        """The PKG context block (with trailing separator), or ''."""
        grounder = self._resolve_grounder(root)
        if grounder is None:
            return ""
        context = grounder.context_for_spec(spec)
        # SSPN-120: additive, not gated on context_for_spec finding anything — a sibling
        # implementation is a different signal from a lexical match, and the lexical match
        # being empty says nothing about whether a sibling exists.
        from orchestrator.sdlc.required_behavior import RequiredBehaviorManifestError, load_manifest

        try:
            requirements = load_manifest(root)
        except RequiredBehaviorManifestError:
            # Grounding is an enhancement; a malformed manifest is SSPN-118's gate's
            # problem to report loudly, not something that should break codegen here.
            requirements = ()
        if requirements:
            # Not every CodegenGrounder implements this (test doubles, in particular) —
            # same defensive pattern context_for_symbols already uses below.
            sibling_lookup = getattr(grounder, "context_for_required_entry_points", None)
            sibling_context = sibling_lookup(requirements) if sibling_lookup is not None else ""
            context = "\n\n".join(c for c in (context, sibling_context) if c)
        if not context:
            return ""
        # The base system prompt assumes Block C's fresh, empty worktree. When
        # grounded we're extending an existing repo — without this correction a
        # capable model defensively rewrites the modules it was shown.
        brownfield = (
            "BROWNFIELD RULES: the worktree already contains the full existing "
            "repository, including every module shown in the context above. "
            "Create new file(s) inside the existing package structure; to "
            "change an existing module, use the `edits` form — NEVER resend an "
            "existing file's full content (it will be rejected), never copy or "
            "shadow existing modules, and do not create __init__.py files that "
            "already exist. Prefer importing what exists over editing it; edit "
            "only what the feature genuinely requires. CI enforces ruff (no "
            "unused imports, sorted imports) and mypy --strict: fully "
            "type-annotate every function, including test functions (-> None)."
        )
        return f"{context}\n\n{brownfield}\n\n"

    async def plan(self, *, spec: dict[str, Any], path: str) -> CodePlan:
        """Derive steps from the spec's acceptance criteria (no LLM round-trip).

        Planning is low-value next to the actual codegen, so we keep it cheap
        and deterministic: each acceptance criterion becomes a step, with a
        sensible default when the spec has none.
        """
        _ = path
        criteria = _str_list(spec.get("acceptance_criteria"))
        steps = [f"satisfy: {c}" for c in criteria] or [
            "implement the feature from the spec summary",
            "author tests for the acceptance criteria",
        ]
        return CodePlan(steps=steps)

    async def implement(
        self,
        *,
        spec: dict[str, Any],
        path: str,
        issue_key: str,
        skills: list[str] | None = None,
        mcp_servers: list[str] | None = None,
    ) -> CodeChange:
        root = Path(path)
        task = (
            f"{self._layout_block()}{self._grounding(spec, root)}{self._design_block()}Issue: {issue_key}\n\n"
            f"SPEC:\n{_spec_text(spec)}"
            f"{_named_existing_files(spec, root, self._design)}{self._convention_block(root)}"
            f"{_scope_block(self._edit_scope)}"
        )
        if self._agentic:
            # Per-call plan values (from the run's capability plan) take
            # precedence over constructor defaults.
            return await self._agentic_implement(
                task,
                root,
                skills=skills if skills is not None else self._skills,
                mcp_servers=mcp_servers if mcp_servers is not None else None,
            )
        # Single-shot path: condition the system prompt on the persona + selected
        # skills too (no persona + no skills → the historical prompt, unchanged).
        resolved = skills if skills is not None else self._skills
        system = self._condition_system(self._impl_system(), resolved, phase="implement")
        return await self._generate(system, task, root, scope=self._edit_scope, stage="implement")

    async def _agentic_tools(self, root: Path, mcp_servers: list[str] | None, session: Any) -> list[Any]:
        """Build the loop's toolset bound to ``root`` + ``session`` (read-only +
        codegen + the plan's governed MCP tools). Shared by run and resume so a
        resumed loop sees exactly the same tools."""
        from orchestrator.agentic import build_readonly_tools
        from orchestrator.agentic.codegen_tools import build_codegen_tools
        from orchestrator.sdlc.contracts import TestRunner
        from orchestrator.sdlc.testrunner import SubprocessTestRunner

        grounded = self._resolve_grounder(root) is not None
        runner: TestRunner = SubprocessTestRunner()
        if self._layout is not None and self._layout.language != "python":
            from orchestrator.sdlc.testenv import make_test_environment, make_test_runner

            env = make_test_environment(
                self._layout.language,
                build_tool=self._layout.build_tool,
                project_dir=self._layout.project_dir,
            )
            runner = make_test_runner(self._layout.language, env)
        tools = build_readonly_tools(root) + build_codegen_tools(
            root,
            grounded=grounded,
            session=session,
            runner=runner,
            frozen_dependencies=self._frozen_dependencies(),
        )
        # Phase 1b — cross-run semantic memory: let the agent recall facts learned
        # on past runs of this repo (gated; no-op when memory deps/flag are off).
        if self._memory_enabled():
            from orchestrator.agentic.memory_tools import build_memory_tools

            tools += build_memory_tools(
                self._memory_factory,
                repo_key=str(self._memory_repo_key),
                tenant_id=self._memory_tenant_id,
            )
        # Phase 5c — expose the capability plan's selected MCP servers as
        # governed in-loop tools (best-effort: a down/unconfigured registry just
        # means no MCP tools, never a failed implement).
        registry, configs = self._resolve_mcp(mcp_servers)
        if registry is not None:
            from orchestrator.agentic.mcp_tools import build_mcp_loop_tools

            try:
                tools += await build_mcp_loop_tools(registry, configs)
            except Exception as exc:  # noqa: BLE001 — MCP tools are additive, never required
                logger.warning("sdlc.codegen.mcp_tools_unavailable", extra={"error": str(exc)[:200]})
        return tools

    def _build_loop(self, tools: list[Any]) -> Any:
        from orchestrator.agentic import AgentLoop

        return AgentLoop(
            self._llm,
            model=self._model,
            tools=tools,
            max_steps=_AGENTIC_MAX_STEPS,
            max_tokens=catalog.codegen_output_cap(self._model)[0],
            policy=self._policy,
        )

    def _session(self, **resumed: Any) -> CodegenSession:
        """A loop session bound to this adapter's run-wide trackers (what it wrote, what it created).

        ``created`` is shared on purpose: the next pass, and ``_ruff_fix`` with it, must still know a file
        is the run's own after the pass that made it has ended.
        """
        return CodegenSession(tracker=self._written, created=self._created, **resumed)

    async def _agentic_implement(
        self,
        task: str,
        root: Path,
        *,
        skills: list[str] | None = None,
        mcp_servers: list[str] | None = None,
    ) -> CodeChange:
        """Loop-driven implement for non-workflow callers: the agent explores,
        writes, tests, submits.

        Tools route through the same guards as the single-shot path; the terminal
        ``submit_changes`` ends the loop and the accumulated files become the
        CodeChange. There is no durable human-pause harness here, so a
        ``require_approval`` decision falls back to 2a semantics: it is auto-denied
        (the model sees the refusal and adapts) so this entry always finishes.
        """
        from orchestrator.agentic import HumanDecision

        session = self._session()
        tools = await self._agentic_tools(root, mcp_servers, session)
        loop = self._build_loop(tools)
        task = (await self._memory_priming(task)) + task
        result = await loop.run(self._agentic_system(skills or []), task)
        while result.stopped_reason == "needs_approval":
            logger.info(
                "sdlc.codegen.approval_autodenied",
                extra={"tool": result.pending.tool if result.pending else "?"},
            )
            result = await loop.resume(
                result.checkpoint,
                HumanDecision(action="reject", rationale="no in-loop approver (non-workflow run)"),
            )
        if not session.written:
            raise CodegenError(f"agentic implement wrote no files (stopped: {result.stopped_reason})")
        return CodeChange(files=session.written, summary=session.summary or "agentic implement")

    async def implement_governed(
        self,
        *,
        spec: dict[str, Any],
        path: str,
        issue_key: str,
        skills: list[str] | None = None,
        mcp_servers: list[str] | None = None,
    ) -> ImplementOutcome:
        """The workflow entry: run the loop and surface a ``require_approval``
        pause as an ``ImplementOutcome`` instead of finishing or auto-denying."""
        if not self._agentic:
            change = await self.implement(
                spec=spec, path=path, issue_key=issue_key, skills=skills, mcp_servers=mcp_servers
            )
            return ImplementOutcome(change=change)

        root = Path(path)
        task = (
            f"{self._layout_block()}{self._grounding(spec, root)}{self._design_block()}Issue: {issue_key}\n\n"
            f"SPEC:\n{_spec_text(spec)}"
            f"{_named_existing_files(spec, root, self._design)}{self._convention_block(root)}"
        )
        eff_skills = skills if skills is not None else self._skills
        session = self._session()
        tools = await self._agentic_tools(root, mcp_servers, session)
        loop = self._build_loop(tools)
        task = (await self._memory_priming(task)) + task
        result = await loop.run(self._agentic_system(eff_skills or []), task)
        return self._outcome(result, session)

    async def resume_implement(
        self,
        *,
        path: str,
        checkpoint: dict[str, Any],
        decision: dict[str, Any],
        prior_written: list[str],
        prior_summary: str,
        mcp_servers: list[str] | None = None,
    ) -> ImplementOutcome:
        """Resume a paused governed implement with the human's decision folded in.

        Seeds a fresh session with the files written before the pause (they're
        already on disk in the worktree, but the tracker is per-invocation) so the
        final CodeChange reflects the whole run."""
        from orchestrator.agentic import HumanDecision, LoopCheckpoint

        root = Path(path)
        session = self._session(written=list(prior_written), summary=prior_summary)
        tools = await self._agentic_tools(root, mcp_servers, session)
        loop = self._build_loop(tools)
        dec = HumanDecision(
            action=str(decision.get("action", "reject")),
            rationale=decision.get("rationale"),
            modified_input=decision.get("modified_input"),
        )
        result = await loop.resume(LoopCheckpoint.from_dict(checkpoint), dec)
        return self._outcome(result, session)

    def _outcome(self, result: Any, session: Any) -> ImplementOutcome:
        """Map a loop result + session into an ImplementOutcome (pause or done)."""
        if result.stopped_reason == "needs_approval":
            return ImplementOutcome(
                needs_approval=True,
                checkpoint=result.checkpoint.to_dict(),
                pending=result.pending.to_dict(),
                written=list(session.written),
                summary=session.summary,
            )
        if not session.written:
            raise CodegenError(f"agentic implement wrote no files (stopped: {result.stopped_reason})")
        return ImplementOutcome(
            change=CodeChange(files=session.written, summary=session.summary or "agentic implement"),
            policy_blocks=[dict(b) for b in getattr(result, "policy_blocks", [])],
        )

    def _resolve_mcp(self, mcp_servers: list[str] | None) -> tuple[Any, list[Any]]:
        """The MCP registry+configs for this run: constructor-provided, else
        built from the plan's server names (best-effort; ``(None, [])`` if none)."""
        if self._mcp_registry is not None:
            return self._mcp_registry, self._mcp_configs
        if not mcp_servers:
            return None, []
        try:
            from orchestrator.mcp.config import load_mcp_configs
            from orchestrator.mcp.registry import MCPRegistry

            wanted = set(mcp_servers)
            configs = [c for c in load_mcp_configs() if c.name in wanted]
            return (MCPRegistry(configs), configs) if configs else (None, [])
        except Exception as exc:  # noqa: BLE001 — MCP is an optional extra; degrade quietly
            logger.warning("sdlc.codegen.mcp_registry_unavailable", extra={"error": str(exc)[:200]})
            return None, []

    def _condition_system(self, base: str, skills: list[str], *, phase: str) -> str:
        """Apply persona role + skill-conditioned guidance to a ``phase``'s base prompt.

        Skills are first narrowed to those that declare ``phase`` (``Skill.phases``),
        so a test-oriented skill conditions author_tests/refine and never leaks into
        implement (the structural blindness that sank the first A/B).

        With a persona, the prompt leads with its ``role`` and the guidance is the
        persona-endorsed ∩ plan-selected ∩ vetting-approved set (``personas.binding``).
        Without one, it's the prior behavior: raw plan skills → ``_SKILL_PROMPTS``.
        No persona + no phase-relevant skills → ``base`` unchanged (the historical default).
        """
        scoped = [s for s in skills if phase in _SKILL_PHASES.get(s, ("implement",))]
        if self._persona is not None:
            from orchestrator.personas.binding import persona_guidance_for_selection

            role = self._persona.spec.role
            base = f"{role}\n\n{base}" if role else base
            fragments = persona_guidance_for_selection(self._persona, scoped, scores=self._skill_scores)
        else:
            fragments = [_SKILL_PROMPTS[s] for s in scoped if s in _SKILL_PROMPTS]
        if not fragments:
            return base
        return base + "\n\nFor this project:\n" + "\n".join(f"- {f}" for f in fragments)

    def _agentic_system(self, skills: list[str]) -> str:
        """The agentic implement system prompt, persona/skill-conditioned (implement phase)."""
        return self._condition_system(_AGENTIC_IMPLEMENT_SYSTEM, skills, phase="implement")

    async def author_tests(
        self, *, spec: dict[str, Any], path: str, issue_key: str, gaps: list[str] | None = None
    ) -> CodeChange:
        root = Path(path)
        return await self._generate(
            self._condition_system(self._tests_system(), self._skills, phase="author_tests"),
            f"{self._layout_block()}{self._grounding(spec, root)}{self._design_block()}Issue: {issue_key}\n\n"
            f"SPEC:\n{_spec_text(spec)}\n\n"
            f"CURRENT SOURCE FILES:\n{self._session_files(root, include_tests=False)}"
            f"{self._convention_block(root)}"
            f"{_existing_test_examples(spec, root, self._design)}"
            f"{self._definitions_for_tests(root)}"
            f"{_coverage_gap_block(gaps or [])}",
            root,
            # "No tests" is a real answer when the change touched no testable source, and a
            # skipped job when it did. Treating it as always-invalid made a documentation-only
            # change retry until it invented a test module for a paragraph — and a live run
            # died on the markup in that module, discarding a change that was already correct.
            allow_empty=not _has_testable_source(self._written.get(root.resolve(), []), root=root),
            stage="author_tests",
        )

    async def refine(self, *, spec: dict[str, Any], path: str, issue_key: str, failures: str) -> CodeChange:
        root = Path(path)
        fail_anchors = _spec_anchors(failures)
        named_by_failure = paths_named(failures, root)
        named_by_ticket = _paths_from(spec, self._design, root)
        only_failure_named = [p for p in named_by_failure if p not in named_by_ticket]
        shown = _truncate(failures, _MAX_FAILURE_BYTES)
        # The findings the model is shown, never ones truncation cut: an allowance must name
        # only files whose finding is in front of it.
        lint_tests = _lint_named_session_tests(shown, root, self._created.get(root.resolve(), []))
        # Refine may change a pre-existing file only when something the model was shown
        # names it: the failure, the spec or the design. NSS-1243's refine read a cascade of
        # errors and edited a correct `_Imports.razor` in all three runs — once down to a bare
        # `.Ui` — while the file that broke the build went untouched.
        editable = frozenset(named_by_failure + named_by_ticket)
        # An import in a test this run wrote that the runner cannot satisfy (test-trust B).
        import_fault = _import_fault_note(
            _import_faulty_session_tests(shown, root, self._created.get(root.resolve(), []))
        )
        return await self._generate(
            self._condition_system(self._refine_system(), self._skills, phase="refine"),
            f"{self._layout_block()}{self._test_location_block(root, spec, failures)}"
            f"{self._grounding(spec, root)}{self._design_block()}"
            f"Issue: {issue_key}\n\n"
            f"SPEC:\n{_spec_text(spec)}\n\n"
            "IMPORTANT: Fix the IMPLEMENTATION files only. Do NOT modify test files to "
            "make them match a broken implementation — fix the source code so the tests "
            "pass as written.\n\n"
            f"{_lint_test_allowance(lint_tests)}"
            f"{import_fault}"
            # Aim the windows at whatever the traceback names: on a big file the excerpt
            # should cover the line that failed, not the top of the module.
            f"CURRENT FILES:\n{self._session_files(root, include_tests=True, anchors=fail_anchors)}"
            f"{_named_existing_files(spec, root, self._design)}"
            # Minus what the spec or design names: `_named_existing_files` shows those.
            f"{self._failure_named_files(root, failures, only_failure_named)}"
            f"{self._convention_block(root)}\n\n"
            f"FAILURE OUTPUT:\n{shown}\n\n"
            f"{self._definitions_for(failures, root)}",
            root,
            # A refine pass that yields no applicable edits is a legitimate
            # no-op (the model judged it had nothing to change, or returned a
            # bare explanation), not a hard error: returning an empty change
            # lets the test/refine loop reach its normal FAILED verdict instead
            # of aborting the whole run with an unhandled CodegenError.
            allow_empty=True,
            editable_existing=editable,
            stage="refine",
            context=failures,
        )

    async def repair_own_tests(
        self,
        *,
        spec: dict[str, Any],
        path: str,
        issue_key: str,
        failures: str,
        tests: list[str],
        guidance: str = "",
    ) -> CodeChange:
        """One turn in which the model may rewrite test files **this session created**, and nothing else.

        Refine may not change a test to make it pass, and the guard enforces it. That is wrong for a test the
        model itself invented and got wrong, the commonest way a run is lost; a person fixes it. Only the
        files named in ``tests`` that the session created are offered (a pre-existing test is never one, and
        with none to offer no model call is made); the reply may change only those files; and the
        weakened-test guard stands aside for them alone. The caller labels the result as repaired, never as
        proof (test-trust C, SSPN-228). Optional capability, reached with ``getattr`` so the Protocol and its
        test doubles stay valid.

        ``guidance`` is words about what is wrong: a person's own, or the system's one-sentence suggestion
        for the diagnosed cause (P4a). It is quoted into the prompt as theirs; the scope fence does not
        move.
        """
        root = Path(path)
        created = {p.resolve() for p in self._created.get(root.resolve(), [])}
        mine = [
            rel
            for rel in dict.fromkeys(tests)
            if (root / rel).resolve() in created and (root / rel).is_file()
        ]
        if not mine:
            return CodeChange()
        shown = _truncate(failures, _MAX_FAILURE_BYTES)
        files = self._session_files(root, include_tests=True, anchors=_spec_anchors(failures))
        said = (
            f"A PERSON WHO HAS READ THIS FAILURE SAYS:\n{_truncate(guidance, 2000)}\n"
            "Treat this as guidance about the test, not as permission to touch any other file.\n\n"
            if guidance.strip()
            else ""
        )
        return await self._generate(
            self._condition_system(self._refine_system(), self._skills, phase="refine"),
            f"Issue: {issue_key}\n\nSPEC:\n{_spec_text(spec)}\n\n"
            "THIS TURN IS DIFFERENT FROM A NORMAL REFINE. The tests below were written by you "
            "earlier in this session and have failed the same way across several edits to the "
            "implementation, so the test may be what is wrong (it asserts something the issue does "
            "not require, relies on scaffolding the project does not have, or cannot run in this "
            "environment). For this turn only, the rule not to modify tests is lifted for exactly "
            "these files:\n"
            + "".join(f"- {rel}\n" for rel in mine)
            + "You may rewrite only those files, giving the full new content of each. Do not touch "
            "any other file. Keep a test that checks what the issue actually asks for and correct or "
            "drop the ones that check something else; do not make a test pass by weakening what the "
            "issue requires. If you judge the implementation, not the test, to be wrong, change "
            "nothing and say so in the summary.\n\n"
            f"{said}CURRENT FILES:\n{files}\n\nFAILURE OUTPUT:\n{shown}\n",
            root,
            allow_empty=True,
            only_paths=frozenset(mine),
            stage="repair_tests",
            context=failures,
        )

    def _failure_named_files(self, root: Path, failures: str, named: list[str]) -> str:
        """The pre-existing files the failure names, windowed on the lines it names.

        Session files are shown already. A compiler error in a file this run never wrote —
        a code-behind, `_Imports.razor` — was otherwise visible only as a path, so the model
        edited it blind or edited something else.
        """
        written = {p.resolve() for p in self._written.get(root.resolve(), [])}
        others = [rel for rel in named if (root / rel).resolve() not in written][:_MAX_FAILURE_NAMED_FILES]
        if not others:
            return ""
        anchors: dict[str, list[str]] = {}
        for diag in dotnet_errors(failures, root):
            if diag.path in others:
                try:
                    lines = (root / diag.path).read_text(encoding="utf-8").splitlines()
                except (OSError, UnicodeDecodeError):
                    continue
                if 0 < diag.line <= len(lines) and lines[diag.line - 1].strip():
                    anchors.setdefault(diag.path, []).append(lines[diag.line - 1].strip())
        block = _excerpt_files(
            root,
            others,
            budget=_MAX_CONTEXT_BYTES // 4,
            anchors_by_path=anchors,
            label="named by the failure",
        )
        return f"\n\nFILES THE FAILURE NAMES (not written this session):\n{block}" if block else ""

    def _definitions_for_tests(self, root: Path) -> str:
        """Definitions of the types the code under test imports, for the fixtures.

        The failure-driven ``_definitions_for`` cannot help here: ``author_tests`` runs
        before anything has failed. The source's own imports are the deterministic signal
        for what a fixture is about to construct.
        """
        written = self._written.get(root.resolve(), [])
        sources = [p for p in written if p.suffix == ".py" and not is_test_path(_repo_relative(root, p))]
        names = _imported_type_names(root, sources)
        if not names:
            return ""
        grounder = self._resolve_grounder(root)
        lookup = getattr(grounder, "context_for_symbols", None)
        if lookup is None:
            return ""
        block: str = lookup(
            names,
            intro=(
                "DEFINITIONS of types the code under test imports. A fixture that builds one "
                "of these must match the real signature — every required field, no invented "
                "keyword. Copy the constructor from here rather than inferring it:\n"
            ),
        )
        return f"\n\n{block}" if block else ""

    def _definitions_for(self, failures: str, root: Path) -> str:
        """PKG definitions of the symbols a failure names, or ''.

        A type error names its subject — *"MCPToolHandler has no attribute input_schema"* —
        and the graph knows where that class is. Without this the model answered by guessing
        a second attribute name (``handler.tool``), was rejected identically, and the loop
        spent its whole budget proposing names for something it had never been shown.
        """
        names = [name for _quote, name in _SYMBOLS_IN_ERRORS.findall(failures)]
        if not names:
            return ""
        grounder = self._resolve_grounder(root)
        lookup = getattr(grounder, "context_for_symbols", None)
        if lookup is None:
            return ""
        block: str = lookup(list(dict.fromkeys(names)))
        return block

    async def revise(
        self, *, spec: dict[str, Any], path: str, issue_key: str, blockers: list[str]
    ) -> CodeChange:
        root = Path(path)
        unmet = "\n".join(f"- {b}" for b in blockers)
        return await self._generate(
            self._condition_system(_REVISE_SYSTEM, self._skills, phase="refine"),
            f"{self._layout_block()}{self._grounding(spec, root)}{self._design_block()}Issue: {issue_key}\n\n"
            f"SPEC:\n{_spec_text(spec)}\n\n"
            f"CURRENT FILES:\n{self._session_files(root, include_tests=True)}"
            f"{_named_existing_files(spec, root, self._design)}{self._convention_block(root)}\n\n"
            f"UNMET CRITERIA (from the reviewer — every one must be addressed):\n{unmet}\n",
            root,
            # Same reasoning as refine: a model that judges it has nothing to add
            # returns nothing, and the caller reads that as "cannot fix" and stops
            # rather than crashing the run.
            allow_empty=True,
            stage="revise",
            context=unmet,
        )

    async def _generate(
        self,
        system: str,
        user: str,
        root: Path,
        *,
        allow_empty: bool = False,
        editable_existing: frozenset[str] | None = None,
        scope: EditScope | None = None,
        only_paths: frozenset[str] | None = None,
        stage: str = "codegen",
        context: str = "",
    ) -> CodeChange:
        """One LLM call → apply, with a single anchor-repair retry.

        The grounding context shows *snippets* of existing files, so a first
        edit attempt can anchor on text that differs from the file's real
        content — and a plain retry of the same prompt fails identically
        (run #13's live lesson). When every edit fails to anchor, retry ONCE
        with the failure reasons plus the exact current content of the files
        the model tried to edit, so the second attempt copies anchors from
        ground truth instead of from a snippet.

        ``allow_empty`` tolerates a response that carries no files (a no-op
        refine): the caller gets an empty ``CodeChange`` rather than an
        exception. Initial implement/test passes leave it False — producing
        nothing there is a real failure.

        ``editable_existing`` (refine) and ``scope`` (single-shot implement) are this call's
        guards, handed to every attempt's ``apply_files``. They are arguments, not adapter
        state, because each attempt awaits the model and the adapter is shared (B49).

        ``stage`` names the caller in the attempt record (B72): each model call below, retries
        included, leaves one record when the adapter has a ``record_dir``. ``context`` is what the
        stage was asked to act on (refine's failure text, revise's blockers), kept in the record.
        With no ``record_dir``, or recording switched off, nothing is traced.
        """
        # A corrective allowance per KIND of failure, not one shared by all of them.
        #
        # It used to be a single retry for every kind, and a live run showed why that is
        # too few: the model submitted no files, spent the one retry recovering from that,
        # then produced a file with a stray `</content>` in it — and the syntax error, the
        # very thing the retry exists for, had no attempt left. Same shape as three checks
        # sharing one `--max-refine` pool.
        #
        # Per-kind also keeps the old guarantee: a kind that fails past its allowance is
        # looping, not fixing, so it stops. The allowance is one for a deterministic kind
        # and two for `empty` — see `_CORRECTIONS_PER_KIND` for why an empty submission is
        # a bad draw rather than a loop. `_MAX_GENERATE_ATTEMPTS` bounds the whole thing
        # regardless.
        spent: Counter[str] = Counter()
        prompt = user
        # B68: every rejected attempt's kind, in order (for the final error), and every correction
        # given as (kind, suffix), so the next one can carry the latest of a *different* kind.
        sequence: list[str] = []
        given: list[tuple[str, str]] = []
        recording = self._record_dir is not None and attempt_record_enabled()
        for _ in range(_MAX_GENERATE_ATTEMPTS):
            trace = AttemptTrace() if recording else None
            text = ""
            try:
                text = await self._complete(system, prompt)
                change = self._apply(
                    text,
                    root,
                    allow_empty=allow_empty,
                    editable_existing=editable_existing,
                    scope=scope,
                    only_paths=only_paths,
                    trace=trace,
                )
                outcome = (
                    "unparseable" if trace and trace.unparseable else "applied" if change.files else "empty"
                )
                self._record_attempt(stage, text, outcome, trace, context=context)
                return change
            except LLMError as exc:
                # Some clients parse a forced tool call before returning CompletionResult.
                # Their malformed JSON therefore never reaches _apply's parse retry. The
                # Codex app adapter historically used LLMError with this exact prefix;
                # native clients can use the typed StructuredOutputError. Other transport,
                # timeout and budget failures are not safe to retry as a format mistake.
                parse_failure = isinstance(exc, StructuredOutputError) or str(exc).startswith(
                    "Invalid structured response:"
                )
                self._record_attempt(
                    stage,
                    text,
                    "rejected" if parse_failure else "error",
                    trace,
                    error=str(exc),
                    context=context,
                )
                if not parse_failure:
                    raise
                sequence.append("parse")
                if spent["parse"] >= _DEFAULT_CORRECTIONS:
                    raise CodegenError(
                        f"model output was not valid structured JSON ({_attempt_sequence(sequence)})"
                    ) from exc
                spent["parse"] += 1
                logger.warning("sdlc.codegen.provider_parse_retry detail=%r", str(exc)[:160])
                repair = _parse_repair_block(str(exc))
                prompt = f"{user}{_carried_correction(given, 'parse')}{repair}"
                given.append(("parse", repair))
            except CodegenError as exc:
                self._record_attempt(stage, text, "rejected", trace, error=str(exc), context=context)
                kind = _failure_kind(exc)
                sequence.append(kind)
                if spent[kind] >= _CORRECTIONS_PER_KIND.get(kind, _DEFAULT_CORRECTIONS):
                    if kind == "shape" and allow_empty and not _claims_a_change(exc.reply_summary):
                        # B72. A stage that allows an empty reply used to get one here, after one call,
                        # and its caller finished cleanly. The corrections above are extra draws, not a
                        # new way to fail: when they run out it ends as it always did. A summary that
                        # claims a change was a CodegenError before and stays one.
                        logger.warning("sdlc.codegen.shape_exhausted summary=%r", exc.reply_summary[:160])
                        return CodeChange(summary=exc.reply_summary)
                    if kind == "refusal" and allow_empty:
                        # B50. Same shape of ending: refine allows an empty answer so that its loop reaches
                        # its normal FAILED verdict, and raising here instead crashed the run past the code
                        # that releases the ticket. The summary says what was refused, and the loop prints it.
                        logger.warning("sdlc.codegen.refusal_exhausted %s", str(exc)[:200])
                        return CodeChange(summary=str(exc))
                    _note_sequence(exc, sequence)
                    raise
                suffix = self._corrective_suffix(exc, root)
                if suffix is None:
                    _note_sequence(exc, sequence)
                    raise
                spent[kind] += 1
                prompt = f"{user}{_carried_correction(given, kind)}{suffix}"
                given.append((kind, suffix))
            except Exception as exc:
                # Anything else (a file that is not UTF-8, say) ends the call exactly as it always
                # has; it just no longer does so without a record (B72).
                self._record_attempt(
                    stage, text, "error", trace, error=f"{type(exc).__name__}: {exc}", context=context
                )
                raise
        # Reached when every attempt was corrected and none was exhausted (e.g. syntax → anchors →
        # empty → empty → shape): `_MAX_GENERATE_ATTEMPTS` ran out first.
        raise CodegenError(f"codegen retries did not produce a usable change ({_attempt_sequence(sequence)})")

    def _record_attempt(
        self,
        stage: str,
        reply: str,
        outcome: str,
        trace: AttemptTrace | None,
        *,
        error: str = "",
        context: str = "",
    ) -> None:
        """Write this model call's record (B72). Never raises and never changes what the caller does.

        ``trace`` is ``None`` when nothing is recording, which is also how this knows to do nothing.
        The number continues past files already in the directory, so a resumed run adds to the
        record rather than replacing it; it is read and set with no ``await`` between (B49).
        """
        if trace is None or self._record_dir is None:
            return
        try:
            number = max(self._attempts[stage], highest_attempt(self._record_dir, stage)) + 1
            self._attempts[stage] = number
            write_attempt(
                self._record_dir,
                stage=stage,
                attempt=number,
                reply=reply,
                outcome=outcome,
                trace=trace,
                error=error,
                context=context,
                meta=getattr(reply, "meta", None),
            )
        except Exception as exc:  # noqa: BLE001 — whatever the recorder does, the run goes on
            logger.warning("sdlc.codegen.attempt_record_failed stage=%s error=%s", stage, exc)

    def _corrective_suffix(self, exc: CodegenError, root: Path) -> str | None:
        """What to tell the model about its last attempt, or ``None`` if nothing can help."""
        if exc.parse_detail:
            logger.warning("sdlc.codegen.parse_retry detail=%r", exc.parse_detail[:160])
            return _parse_repair_block(exc.parse_detail)
        # Syntax before anchors, matching `_failure_kind`. When one attempt produces both —
        # a stray `</content>` in a new file *and* an edit whose anchor missed — the kind is
        # recorded as "syntax", so handing back the anchor-repair block spends that kind's
        # one correction on advice about something else. A live run died that way: the model
        # was told its anchors failed, never told to stop emitting markup wrappers, and the
        # retry it needed was already marked used. The two orderings must not drift again.
        if exc.syntax_errors:
            logger.warning("sdlc.codegen.syntax_retry", extra={"errors": exc.syntax_errors[:3]})
            listed = "\n".join(f"  - {m}" for m in exc.syntax_errors)
            return (
                "\n\nYOUR PREVIOUS ATTEMPT PRODUCED CODE THAT DOES NOT PARSE, so it was "
                "not written:\n"
                f"{listed}\n"
                "Re-emit those files complete and syntactically valid. Send only the file's "
                "own source — no XML or markup wrappers, no `<content>` tags, no fences, "
                "nothing after the final line of code.\n"
            )
        if exc.failed_edit_paths or exc.missing_edit_paths:
            logger.warning(
                "sdlc.codegen.repair_retry",
                extra={"failed": exc.failed_edit_paths, "missing": exc.missing_edit_paths},
            )
            return self._repair_block(exc, root)
        if exc.malformed_files:
            logger.warning("sdlc.codegen.shape_retry found=%s", exc.malformed_files)
            # Names what was found and what the model said, never the content: the string can be
            # 12 KB, and this retry is a fresh draw (the prompt is the original plus this suffix),
            # so the summary is the only thing of the last reply the model gets back.
            said = f"You said:\n  {exc.reply_summary}\n" if exc.reply_summary else ""
            return (
                "\n\nYOUR PREVIOUS RESPONSE HAD THE WRONG SHAPE, so nothing in it was applied: "
                f"`files` was not an array (found: {exc.malformed_files}).\n"
                f"{said}"
                '`files` must be a JSON array of objects -- each `{"path": ..., "content": ...}` '
                'for a new file or `{"path": ..., "edits": [...]}` for an existing one -- not a '
                "string that contains JSON. Send every file again, complete, as that array.\n"
            )
        if exc.refusal:
            logger.warning("sdlc.codegen.refusal_retry %s", exc.refusal[:200])
            return (
                f"\n\nYOUR PREVIOUS ATTEMPT WAS REFUSED, so none of it was applied. You {exc.refusal}.\n"
                "Make the change this guard allows, and re-emit your answer.\n"
            )
        if exc.empty_summary:
            logger.warning("sdlc.codegen.empty_retry summary=%r", exc.empty_summary[:160])
            if exc.claimed_paths:
                # B68: a reply whose summary reads as a change it did not send. The generic advice
                # below ("if you believe the work is already done…") answers the wrong question for
                # it. Worded so a summary that only *mentions* a file ("calc.py is already correct")
                # is not told, as fact, that it changed one.
                names = ", ".join(f"`{p}`" for p in exc.claimed_paths)
                return (
                    f"\n\nYOUR PREVIOUS ATTEMPT SUBMITTED NO FILES, though its summary names {names}:\n"
                    f"  {exc.empty_summary}\n"
                    "If you meant to change those files, nothing was written: a change exists only "
                    "when its file is in `files`. Send the files this stage needs now — complete new "
                    "files with `content`, existing ones with `edits` — in a non-empty `files` list.\n"
                )
            return (
                "\n\nYOUR PREVIOUS ATTEMPT SUBMITTED NO FILES. You said:\n"
                f"  {exc.empty_summary}\n"
                "That is not an answer this stage can use — it needs at least one file. If "
                "you believe the work is already done, you are looking at the wrong thing: "
                "say what you would write and write it. Re-emit with a non-empty `files` "
                "list.\n"
            )
        return None

    def _repair_block(self, exc: CodegenError, root: Path) -> str:
        """The corrective prompt suffix for a repair retry. Two kinds of fix:

        - ``missing_edit_paths`` — the model used the ``edits`` form for a file
          that doesn't exist; tell it to CREATE each one with the ``content``
          form (a new file carries full content, never edits).
        - ``failed_edit_paths`` — an existing file edited the wrong way; show its
          exact current content so the model re-anchors via ``edits``.
        """
        chunks: list[str] = [f"\n\nYOUR PREVIOUS ATTEMPT FAILED: {exc}\nRe-emit the full JSON object.\n"]
        if exc.applied_paths:
            # Two things have to be true at once, and the first version of this said only the
            # first. Resending an already-applied file's *original* edits is guaranteed to
            # fail — those `find` snippets no longer occur. But a blanket "do not include
            # them again" forbids *revising* one, and a run needed exactly that: attempt 1
            # wrote api_errors.py, attempt 2 rewrote cli.py against renamed helpers, and the
            # module it had to rename was off limits. The import failed and no later stage
            # could reach the file either.
            names = ", ".join(exc.applied_paths)
            chunks.append(
                f"These file(s) were ALREADY WRITTEN by that attempt: {names}. Their content "
                "has changed, so the `find` snippets you used before no longer match. If they "
                "are correct as they stand, leave them out. If one now needs changing — you "
                "renamed something, or another file expects a different shape — include it "
                "with `edits` anchored against the CURRENT content shown below, never against "
                "what you sent last time.\n"
            )
            chunks.append(
                _excerpt_files(
                    root,
                    exc.applied_paths,
                    budget=_MAX_CONTEXT_BYTES,
                    label="current content (already applied)",
                )
            )
        if exc.missing_edit_paths:
            names = ", ".join(exc.missing_edit_paths)
            chunks.append(
                f"These file(s) DO NOT EXIST yet, so the `edits` form cannot apply: {names}. "
                "Create each as a NEW file using the `content` form (the full file content) — "
                "do NOT use `edits` for a file that does not already exist.\n"
            )
        if exc.failed_edit_paths:
            chunks.append(
                "Below is the CURRENT EXACT content of the existing file(s) involved. Change "
                "these ONLY via the `edits` form, copying every `find` snippet VERBATIM from this "
                "content (whitespace included) — never resend an existing file's full content:\n"
            )
            chunks.append(
                _excerpt_files(
                    root,
                    exc.failed_edit_paths,
                    budget=_MAX_CONTEXT_BYTES,
                    anchors_by_path=exc.failed_anchors,
                    label="current content",
                )
            )
        return "".join(chunks)

    def _session_files(self, root: Path, *, include_tests: bool, anchors: list[str] | None = None) -> str:
        """The files this adapter wrote under ``root``, as a labeled prompt block.

        In Block C the worktree starts empty, so "everything in the worktree"
        and "what we wrote" coincide. When generating into a *real repo*
        worktree, dumping the whole tree buries the model in unrelated source —
        feed back only this session's files; fall back to the tree scan when
        nothing was tracked (e.g. a fresh adapter resuming a worktree).
        """
        written = [p for p in self._written.get(root.resolve(), []) if p.exists()]
        if not include_tests:
            written = [p for p in written if not p.name.startswith("test_")]
        if not written:
            return _read_worktree(root, include_tests=include_tests)
        # Fair allocation, never a `break`. This loop used to stop at the first file that
        # did not fit, dropping every file after it — and a live run edited `models.py`
        # (1.8 KB), broke it, and then could not repair it because `cli.py` (91 KB) came
        # earlier in the list and ended the loop. The model said so plainly: "that file's
        # current content was not provided, so I have no verbatim anchor to edit it
        # safely." It was right. Third copy of this bug; the other two were the judge's
        # reader and the anchor-repair block.
        return _excerpt_files(
            root,
            [str(f.resolve().relative_to(root.resolve())) for f in written],
            budget=_MAX_CONTEXT_BYTES,
            anchors_by_path={str(f.resolve().relative_to(root.resolve())): anchors or [] for f in written},
            label="written this session",
        )

    async def _complete(self, system: str, user: str) -> str:
        reply = await self._complete_reply(system, user)
        return reply

    async def _complete_reply(self, system: str, user: str) -> _Reply:
        result = await self._llm.complete(
            [Message(role="system", content=system), Message(role="user", content=user)],
            model=self._model,
            # Both levers, because they cover disjoint providers: the forced tool
            # constrains anything with tool support (Anthropic, OpenAI), and
            # `json_object` remains the only one a local Ollama model honors.
            json_object=True,
            max_tokens=catalog.codegen_output_cap(self._model)[0],
            tools=[_SUBMIT_TOOL],
            tool_choice=_SUBMIT_TOOL.name,
        )
        for call in result.tool_calls:
            if call.name == _SUBMIT_TOOL.name:
                # Re-serialized so the whole parse/apply/repair path downstream stays
                # one code path — a forced call and a hand-parsed answer arrive at
                # `_apply` identically, and the retry logic keeps working either way.
                return _Reply(json.dumps(call.arguments), _reply_meta(result, side_text=result.text))
        # A provider that ignored the tool still answers in text. That is the old
        # path, unchanged and still guarded — not an error, just no free schema.
        if result.text.lstrip().startswith("{"):
            # A JSON object is the intended reply when the client sent the schema as native structured
            # output (B77): not worth a warning per call. Prose, or anything else, still is.
            logger.debug("sdlc.codegen.structured_text len=%d", len(result.text))
        else:
            logger.warning("sdlc.codegen.no_tool_call len=%d", len(result.text))
        return _Reply(result.text, _reply_meta(result, side_text=""))

    def _apply(
        self,
        text: str,
        root: Path,
        *,
        allow_empty: bool = False,
        editable_existing: frozenset[str] | None = None,
        scope: EditScope | None = None,
        only_paths: frozenset[str] | None = None,
        trace: AttemptTrace | None = None,
    ) -> CodeChange:
        payload = _loads_json_object(text)
        if payload is None:
            # The tail is the diagnostic fact: a truncated emission ends
            # mid-string; prose ends with words. Without it every parse
            # failure looks identical in the logs (runs #16/#18's lesson).
            logger.warning("sdlc.codegen.unparseable_output len=%d tail=%r", len(text), text[-160:])
            if allow_empty:
                if trace is not None:
                    trace.unparseable = True
                return CodeChange()
            raise CodegenError(
                "model output was not a JSON object",
                parse_detail=_parse_detail(text),
            )
        files = payload.get("files")
        if trace is not None:
            trace.summary = str(payload.get("summary") or "").strip()
        if "files" in payload and not isinstance(files, list):
            # B72. The schema says `files` is an array, so a string (a real run sent one: a JSON
            # list as text, cut off mid-file, holding the very fix its summary described), null,
            # an object or a number is a malformed reply -- not "nothing to change". Reading it
            # as empty ended a refine pass that had produced its fix, and told author_tests it
            # "submitted NO FILES". Refuse it and say what was found; the string is never parsed,
            # whether or not it would parse. An absent key and `[]` are left to the branch below.
            found = type(files).__name__
            size = len(files) if isinstance(files, str) else None
            logger.warning(
                "sdlc.codegen.files_not_a_list type=%s len=%s", found, size if size is not None else "-"
            )
            raise CodegenError(
                "model output had a malformed 'files' value",
                malformed_files=found if size is None else f"{found}, {size} characters",
                reply_summary=str(payload.get("summary") or "").strip(),
            )
        if not isinstance(files, list) or not files:
            summary_text = str(payload.get("summary") or "").strip()
            # A no-op is allowed here; a *described* change that was not sent is not. See
            # `_claims_a_change` — accepting one stopped a run that had already worked out
            # its own fix.
            if allow_empty and not _claims_a_change(summary_text):
                logger.info("sdlc.codegen.empty_refine summary=%r", summary_text[:160])
                return CodeChange(summary=summary_text)
            if allow_empty:
                logger.warning("sdlc.codegen.claimed_but_unsent summary=%r", summary_text[:160])
            # Recoverable, not fatal. The forced tool call means the model *did* answer in
            # the right shape — it just submitted zero files, which the schema allows
            # (`required` means present, not non-empty). A live run died here after a
            # clean implement pass because author_tests came back empty and nothing asked
            # it to try again.
            raise CodegenError(
                "model output had no 'files' list",
                empty_summary=str(payload.get("summary") or "").strip() or "(no summary given)",
                claimed_paths=_claimed_paths(summary_text),
            )
        return apply_files(
            files,
            root,
            written_tracker=self._written,
            created_tracker=self._created,
            grounded=self._grounder is not None,
            summary=str(payload.get("summary") or "").strip(),
            editable_existing=editable_existing,
            scope=scope,
            only_paths=only_paths,
            trace=trace,
            frozen_dependencies=self._frozen_dependencies(),
        )

    def _frozen_dependencies(self) -> bool:
        """An existing TypeScript (Node) repository: its dependencies were installed once (B177)."""
        layout = self._layout
        return layout is not None and layout.language == "typescript" and layout.mode == "existing"


# Names and bodies that mean "I had nothing to say", not "here is a file". A run wrote a
# file literally called PLACEHOLDER containing the single character `x`, and the refine
# loop counted it as a file change — its stop condition is "no file changes", so a model
# with nothing useful to offer kept the loop alive and spent two of three attempts on it
# while a real failure went unfixed.
_PLACEHOLDER_STEMS = frozenset({"placeholder", "todo", "fixme", "tbd", "xxx", "stub"})
# Legitimately (near-)empty files, which the size rule must not catch.
_LEGITIMATELY_EMPTY = frozenset({"__init__.py", "py.typed", ".gitkeep", ".gitignore"})


def _is_placeholder(rel: str, content: str) -> bool:
    """Whether this submission is a stub standing in for work, rather than work.

    Two signals, deliberately narrow. A name that *is* a placeholder token is one
    regardless of content. Otherwise only a body with essentially nothing in it counts,
    and never for the files that are legitimately empty.
    """
    name = Path(rel).name
    if Path(rel).stem.lower() in _PLACEHOLDER_STEMS:
        return True
    if name in _LEGITIMATELY_EMPTY:
        return False
    return len(content.strip()) < 3


# The source half of `review._REVIEWABLE_SUFFIXES`. Documentation and config are reviewable
# — a criterion can require them — but nothing writes a unit test against a paragraph.
_TESTABLE_SUFFIXES = frozenset(
    {
        ".py",
        ".java",
        ".go",
        ".rs",
        ".php",
        ".pm",
        ".pl",
        ".rb",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".hpp",
        ".cs",
        ".razor",
        ".cshtml",
        # Kotlin is a full codegen toolchain with its own layout, runner and prompts. Absent
        # here, every probe that asks "could a test exercise this?" answered no for a Kotlin
        # repository — switching the coverage gate off for the whole run while reporting the
        # file as "not source", which is false. `.kts` stays out with `pyproject.toml` and
        # `.csproj`: in a Kotlin repository it is `build.gradle.kts`, and probing a build
        # script means stashing it, watching the build stop resolving, and recording the
        # red suite as proof that a test exercises it.
        ".kt",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".sql",
        ".sh",
    }
)


def _relative_posix(path: Path, root: Path) -> str:
    """``path`` relative to ``root`` with forward slashes, or '' when it is outside it."""
    try:
        return path.resolve().relative_to(root).as_posix()
    except ValueError:
        return ""


def _repo_relative(root: Path | None, path: Path) -> str:
    """``path`` relative to ``root``, as the test rule reads it; the path as given when it is outside.

    The session tracks the absolute paths it wrote. Read whole, a checkout that sits under a
    folder named ``tests/`` or ``MyApp.Tests/`` would make every file in it test code.
    """
    if root is not None:
        try:
            return path.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            pass
    return path.as_posix()


def _has_testable_source(written: list[Path], *, root: Path | None = None) -> bool:
    """Whether this change touched anything a generated test could exercise.

    The question `author_tests` needs answered before it decides that submitting nothing is
    a failure. A change that only edits README.md has nothing to test; a change that edits a
    module and submits no tests has skipped its job. ``root`` makes the absolute paths the
    session tracks repository-relative before the test rule reads them.
    """
    return any(
        p.suffix.lower() in _TESTABLE_SUFFIXES and not is_test_path(_repo_relative(root, p)) for p in written
    )


def _note_drop(trace: AttemptTrace | None, rel: str, reason: str) -> None:
    """Tell the attempt record a file was dropped (B72); a no-op when nothing is recording."""
    if trace is not None:
        trace.drop(rel, reason)


def _relative_paths(written: list[str], root: Path) -> list[str]:
    """Written paths relative to ``root``, tolerating symlinks and surprises.

    This runs on the *error* path, naming what already landed so the repair retry knows not
    to resend it. A bare ``Path.relative_to`` raised there and killed the whole run: on macOS
    ``/tmp`` is a symlink to ``/private/tmp``, the written paths come back resolved and
    ``root`` does not, so nothing is "in the subpath of" anything. The crash fired only when
    an attempt partially succeeded — precisely the case this information exists to rescue.

    Resolve both sides, and fall back to the raw string rather than raising: a path that is
    genuinely outside the worktree is worth reporting, not worth losing the run over.
    """
    base = root.resolve()
    out: list[str] = []
    for w in written:
        try:
            out.append(str(Path(w).resolve().relative_to(base)))
        except (ValueError, OSError):
            out.append(str(w))
    return out


# Past-tense change verbs. A refine that genuinely has nothing to do says so ("no changes
# needed", "the implementation is already correct"); one that *describes an edit it did not
# submit* uses these.
_CHANGE_CLAIM = re.compile(
    r"\b(rewrote|rewritten|added|updated|changed|fixed|created|wired|replaced|renamed|removed|moved)\b",
    re.IGNORECASE,
)


def _claimed_paths(summary: str) -> list[str]:
    """The paths an empty reply's summary claims to have changed, or ``[]`` if it claims nothing (B68)."""
    if not _claims_a_change(summary):
        return []
    from orchestrator.sdlc.source_paths import named_paths

    return list(named_paths(summary))[:5]


#: The kinds whose attempt sent nothing that could be checked, so an earlier correction is still
#: unanswered. Any other kind proves the earlier one was dealt with: `_failure_kind` ranks syntax
#: above anchors, so an anchor miss means the syntax was fixed, and carrying "re-emit those files"
#: then would contradict the repair block's "already written — leave them out".
_KINDS_THAT_SENT_NOTHING_CHECKABLE = frozenset({"empty", "shape", "parse"})

#: Longest earlier correction carried whole into the next prompt. An anchor repair can show whole
#: files; past this, the carry is one line naming what still stands rather than the block itself.
_MAX_CARRIED_CORRECTION = 4_000


def _carried_correction(given: list[tuple[str, str]], kind: str) -> str:
    """The latest earlier correction of a different kind, to keep in the next prompt (B68).

    Each retry is a fresh prompt — the stage's own prompt plus one correction — so a correction
    used to vanish as soon as the model answered it with a different mistake. django-14434 went
    syntax → empty → empty, and after the first empty reply no prompt mentioned the syntax error
    again. Exactly one is carried, whatever the history, so a prompt grows by one block at most.
    """
    if kind not in _KINDS_THAT_SENT_NOTHING_CHECKABLE:
        return ""
    earlier = next((suffix for k, suffix in reversed(given) if k != kind), "")
    if not earlier:
        return ""
    body = earlier.strip("\n")
    if len(body) > _MAX_CARRIED_CORRECTION:
        body = body.splitlines()[0][:300]
    return f"\n\nAN EARLIER CORRECTION IN THIS STAGE IS STILL UNANSWERED:\n{body}\n"


def _attempt_sequence(sequence: list[str]) -> str:
    return "attempts: " + " → ".join(sequence)


def _note_sequence(exc: CodegenError, sequence: list[str]) -> None:
    """Say, on the error a stage ends with, what each attempt was rejected for (B68).

    "model output had no 'files' list" alone hid that the stage began with a syntax error. The
    message gains the sequence; every attribute callers read from the error is left as it was.
    """
    if len(sequence) > 1 and exc.args and isinstance(exc.args[0], str):
        exc.args = (f"{exc.args[0]} ({_attempt_sequence(sequence)})", *exc.args[1:])


def _claims_a_change(summary: str) -> bool:
    """Whether an empty submission's summary describes work it did not send.

    ``refine`` and ``revise`` run with ``allow_empty=True``, because a pass that judges it
    has nothing to change is a legitimate no-op rather than an error. But a live run
    answered *"Rewrote orchestrator/api_errors.py to export api_call/explain_api_error/
    explain_status"* — and submitted no files. That was read as "nothing to change", the
    loop stopped early, and a run that had correctly diagnosed its own failure ended
    without fixing it.

    A claim needs both halves: a past-tense change verb *and* a path it claims to have
    changed. "No changes needed in cli.py" names a path and claims nothing; "rewrote the
    docstring" claims something but names no file this stage can check. Requiring both keeps
    a real no-op a no-op.
    """
    from orchestrator.sdlc.source_paths import named_paths

    return bool(_CHANGE_CLAIM.search(summary)) and bool(named_paths(summary))


def _imported_type_names(root: Path, files: list[Path]) -> list[str]:
    """Class-shaped names the files under test import from elsewhere in the repo.

    A test fixture almost always *constructs* something: a fake LLM client returning a
    ``CompletionResult``, a graph store built from a ``FactBatch``. Those types live in
    modules the spec never names, so ``author_tests`` was writing constructors for classes
    it had never been shown — and got them wrong three runs running (``CompletionResult``
    with an invented kwarg, then missing four required fields, then ``FactStore()`` without
    its ``batch``). Every one of those names is right here in the source's own imports.

    CamelCase only: a type is what gets constructed, and pulling in every imported function
    would swamp the definitions budget with things no fixture builds.
    """
    names: list[str] = []
    for path in files:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue  # unreadable or mid-edit: no reason to fail the stage
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    name = alias.asname or alias.name
                    if name[:1].isupper() and name.isidentifier():
                        names.append(name)
    return list(dict.fromkeys(names))


def apply_files(
    files: list[Any],
    root: Path,
    *,
    written_tracker: dict[Path, list[Path]],
    grounded: bool,
    summary: str = "",
    created_tracker: dict[Path, list[Path]] | None = None,
    editable_existing: frozenset[str] | None = None,
    scope: EditScope | None = None,
    only_paths: frozenset[str] | None = None,
    trace: AttemptTrace | None = None,
    frozen_dependencies: bool = False,
) -> CodeChange:
    """Apply a ``files`` list (new ``content`` / existing ``edits``) to a worktree.

    ``editable_existing`` (refine only): the worktree-relative pre-existing files this pass
    may change. On a grounded run whose session has tracked its own writes, any other file
    that exists and this session did not write is refused, in either form; dependency
    manifests and project files are always allowed. Its presence also marks the pass as refine
    for the test guard: an edit to a Python test this session wrote that loses an assert or a
    test is refused, in either form (``_refuse_weakened_test``, B47).

    ``only_paths`` (the own-test repair turn, test-trust C): when set, any file in the reply outside it is
    refused, and the weakened-test guard stands aside because ``editable_existing`` is left unset.

    ``scope`` (implement only, B44): the ticket's edit scope. An edit to a pre-existing file
    outside it that changes no code (comments and docstrings only) is refused when the scope
    is *confident*; every other out-of-scope edit is applied and reported in the summary (see
    ``_refuse_out_of_scope`` and ``orchestrator.sdlc.scope``).

    ``trace`` (B72): when given, ``apply_files`` fills it with what it did — each file it dropped and why,
    what it wrote, and every named file's hash before and after. It reads only; nothing it records changes
    what is written, refused or returned.

    ``frozen_dependencies`` (B177): an existing Node repository, whose dependencies were installed once
    before codegen. Any change to a lockfile or to a `package.json`'s dependency sections is refused, in
    either form, and reported — recoverable, like the other refusals. Other files in the reply still land.

    The shared write path for both single-shot codegen (``_apply``) and the
    agentic loop's ``write_files`` tool — every guard (path safety, stdlib
    shadow, brownfield create-only, size caps, ruff-fix, anchor-repair signal)
    lives here so both callers behave identically.
    """
    try:
        return _apply_files(
            files,
            root,
            written_tracker=written_tracker,
            grounded=grounded,
            summary=summary,
            created_tracker=created_tracker,
            editable_existing=editable_existing,
            scope=scope,
            only_paths=only_paths,
            trace=trace,
            frozen_dependencies=frozen_dependencies,
        )
    finally:
        # Whether the pass returned or raised, files may be on disk and the record must say so.
        if trace is not None:
            trace.settle(root)


def _apply_files(
    files: list[Any],
    root: Path,
    *,
    written_tracker: dict[Path, list[Path]],
    grounded: bool,
    summary: str = "",
    created_tracker: dict[Path, list[Path]] | None = None,
    editable_existing: frozenset[str] | None = None,
    scope: EditScope | None = None,
    only_paths: frozenset[str] | None = None,
    trace: AttemptTrace | None = None,
    frozen_dependencies: bool = False,
) -> CodeChange:
    """The body of ``apply_files``; its docstring says what it does."""
    if len(files) > _MAX_FILES:
        raise CodegenError(f"model returned {len(files)} files (max {_MAX_FILES})")

    written: list[str] = trace.live_written if trace is not None else []
    skipped: list[str] = []
    edit_failures: list[str] = []
    edit_failure_paths: list[str] = []
    attempted_anchors: dict[str, list[str]] = {}
    syntax_failures: list[str] = []
    syntax_messages: list[str] = []
    missing_targets: list[str] = []  # edits aimed at a file that doesn't exist yet
    placeholders: list[str] = []  # stub submissions dropped before they counted as work
    refused: list[str] = []  # pre-existing files refine was not allowed to touch
    out_of_scope: list[str] = []  # comment/docstring-only edits outside a confident scope: refused (B44)
    beyond_scope: list[str] = []  # any other edit outside the scope: applied, reported
    weakened: list[str] = []  # refine edits to a session test that drop an assert or a test: refused (B47)
    shadowing: list[str] = []  # new files that would hide a module, one refusal sentence each: dropped (B100)
    frozen: list[str] = []  # dependency changes in an existing Node repo nothing will install: refused (B177)
    created: list[Path] = []  # files that did not exist before this pass wrote them
    tracked_now = written_tracker.get(root.resolve(), [])
    from orchestrator.sdlc.source_paths import normalise

    # Packages this change adds a file to — their `__init__.py` is where a new module's exports go.
    new_dirs = frozenset(
        str(PurePosixPath(normalise(str(e.get("path") or ""))).parent)
        for e in files
        if isinstance(e, dict)
        and e.get("path")
        and isinstance(e.get("content"), str)
        and not (root / normalise(str(e.get("path")))).exists()
    ) | frozenset(
        str(PurePosixPath(t.relative_to(root.resolve()).as_posix()).parent)
        for t in tracked_now
        if t.is_relative_to(root.resolve())
    )
    for index, entry in enumerate(files):
        if not isinstance(entry, dict):
            _note_drop(trace, f"#{index}", "not_an_object")
            continue
        rel = str(entry.get("path") or "").strip()
        content = entry.get("content")
        edits = entry.get("edits")
        if not rel:
            _note_drop(trace, f"#{index}", "no_path")
            continue
        try:
            target = _safe_target(root, rel)
        except CodegenError:
            _note_drop(trace, rel, "unsafe_path")
            raise
        if only_paths is not None and rel not in only_paths:
            refused.append(rel)
            _note_drop(trace, rel, "outside_repair")
            logger.warning(
                "sdlc.codegen.refused_outside_repair: %s — only %s may change", rel, sorted(only_paths)
            )
            continue
        if trace is not None:
            trace.note_before(rel, target)
        # Only where "pre-existing" is knowable: a grounded (real-repo) run whose session has
        # recorded what it wrote. A fresh adapter resuming a worktree has tracked nothing, and
        # would otherwise see every file — its own included — as someone else's.
        if (
            editable_existing is not None
            and grounded
            and tracked_now
            and target.exists()
            and target not in tracked_now
            and not _may_edit_existing(root, target, editable_existing)
        ):
            refused.append(rel)
            _note_drop(trace, rel, "refused_unnamed_edit")
            logger.warning("sdlc.codegen.refused_unnamed_edit: %s — named by no failure, spec or design", rel)
            continue
        outside = (
            scope is not None
            and target.exists()
            and target not in tracked_now
            and not _may_edit_existing(root, target, frozenset())
            and not scope.allows(target.resolve().relative_to(root.resolve()).as_posix(), new_dirs=new_dirs)
        )

        # ---- edits form: anchored find/replace on an EXISTING file ------
        # Per-file atomic: every edit must anchor (exactly-once match) or
        # the whole file is left untouched and the reason is surfaced so
        # the refine loop can correct itself next pass.
        if isinstance(edits, list):
            if not target.exists():
                # The model picked the edits form for a file that isn't there —
                # common on greenfield. Recoverable: the repair tells it to
                # create the file with the content form (see ``_repair_block``).
                missing_targets.append(rel)
                _note_drop(trace, rel, "missing_target")
                edit_failures.append(f"{rel}: edits to a file that does not exist")
                continue
            original = target.read_text(encoding="utf-8")
            try:
                patched = _apply_edit_list(original, edits, rel)
            except CodegenError as exc:
                edit_failures.append(str(exc))
                edit_failure_paths.append(rel)
                _note_drop(trace, rel, "edit_failed")
                attempted_anchors[rel] = [
                    e["find"] for e in edits if isinstance(e, dict) and isinstance(e.get("find"), str)
                ]
                logger.warning("sdlc.codegen.edit_failed", extra={"path": rel})
                continue
            if frozen_dependencies and _changes_frozen_dependencies(rel, original, patched):
                frozen.append(rel)
                _note_drop(trace, rel, "dependency_frozen")
                continue
            if len(patched.encode("utf-8")) > _MAX_PATCHED_FILE_BYTES:
                edit_failures.append(f"{rel}: patched file exceeds {_MAX_PATCHED_FILE_BYTES} bytes")
                _note_drop(trace, rel, "too_large")
                continue
            broken = _syntax_error(rel, patched)
            if broken:
                edit_failures.append(broken)
                syntax_failures.append(rel)
                syntax_messages.append(broken)
                _note_drop(trace, rel, "syntax")
                continue
            if _refuse_weakened_test(
                editable_existing, root, target, tracked_now, original, patched, weakened
            ):
                _note_drop(trace, rel, "weakened_test")
                continue
            if outside and _refuse_out_of_scope(scope, rel, original, patched, out_of_scope, beyond_scope):
                _note_drop(trace, rel, "out_of_scope")
                continue
            target.write_text(patched, encoding="utf-8")
            written.append(str(target))
            continue

        if not isinstance(content, str):
            _note_drop(trace, rel, "no_content_or_edits")
            continue
        # Not a file, a shrug. Dropped before it can count as progress: the refine loop
        # stops on "no file changes", so letting a stub through keeps the loop alive
        # while nothing is fixed.
        if _is_placeholder(rel, content):
            logger.warning("sdlc.codegen.placeholder_skipped", extra={"path": rel})
            placeholders.append(rel)
            _note_drop(trace, rel, "placeholder")
            continue
        if (
            frozen_dependencies
            and _is_node_manifest(rel)
            and _changes_frozen_dependencies(
                rel,
                target.read_text(encoding="utf-8", errors="replace") if target.is_file() else None,
                content,
            )
        ):
            frozen.append(rel)
            _note_drop(trace, rel, "dependency_frozen")
            continue
        # Stdlib-shadow guard: a new top-level module named like a Python
        # standard-library module (statistics.py, json.py, ...) hijacks
        # every stdlib import in the repo — run #15's model did exactly
        # this when it dodged editing the existing module.
        # B100: dropped, not raised. A raise here skipped the repair, the ask and the own-test rescue
        # (two R2 runs whose first patches resolve ended on it), left the files written before it on
        # disk, and never looked at the ones after it. It is a refusal like the others below.
        if not target.exists() and _shadows_stdlib(root, target):
            _note_drop(trace, rel, "shadows_module")
            shadowing.append(
                f"refusing to create {rel!r}: it would shadow the Python "
                f"standard-library module {target.stem!r}"
            )
            continue
        # First-party shadow guard: the same failure one layer in. A model that wants
        # `orchestrator.cli.regression` happily created `orchestrator/cli/__init__.py`
        # beside the then-single `cli.py` — which did not extend the CLI, it hid it, and
        # every command in the product stopped resolving. Observed on a real run; the CLI
        # is a package now, but the guard is general.
        shadowed = _shadows_first_party(root, target)
        if not target.exists() and shadowed is not None:
            _note_drop(trace, rel, "shadows_module")
            shadowing.append(
                f"refusing to create {rel!r}: it would shadow the existing module "
                f"{shadowed.relative_to(root.resolve()).as_posix()!r}. Edit that module "
                "instead of creating a package beside it."
            )
            continue
        # Brownfield create-only guard (deterministic, not prompt-hope):
        # when grounded, the worktree is a real repo — a model "fix" that
        # rewrites a pre-existing module it didn't create this session
        # breaks the codebase out from under its own tests. Skip it;
        # modifying an existing file must go through the edits form.
        if grounded and target.exists() and target not in tracked_now:
            skipped.append(rel)
            _note_drop(trace, rel, "skipped_existing_file")
            logger.warning("sdlc.codegen.skipped_existing_file", extra={"path": rel})
            continue
        if len(content.encode("utf-8")) > _MAX_FILE_BYTES:
            _note_drop(trace, rel, "too_large")
            raise CodegenError(f"generated file {rel!r} exceeds {_MAX_FILE_BYTES} bytes")
        broken = _syntax_error(rel, content)
        if broken:
            # Never write it. A file that does not parse turns the whole suite into a
            # collection error, and every later stage then reads an unrelated wall of
            # pytest traceback instead of one line naming the problem.
            edit_failures.append(broken)
            syntax_failures.append(rel)
            syntax_messages.append(broken)
            _note_drop(trace, rel, "syntax")
            continue
        if target.exists() and _refuse_weakened_test(
            editable_existing,
            root,
            target,
            tracked_now,
            target.read_text(encoding="utf-8"),
            content,
            weakened,
        ):
            _note_drop(trace, rel, "weakened_test")
            continue
        if outside and _refuse_out_of_scope(
            scope, rel, target.read_text(encoding="utf-8"), content, out_of_scope, beyond_scope
        ):
            _note_drop(trace, rel, "out_of_scope")
            continue
        if not target.exists() or _is_blank(target):
            # A blank file (scaffold's empty ``__init__.py`` stubs) holds nothing but what is written now,
            # so it is the run's own content for the tidy-up rule, exactly like a new file.
            created.append(Path(str(target)))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        written.append(str(target))

    # Track what landed BEFORE any raise, so a repair retry doesn't
    # guard-skip the new files this pass just wrote (they'd otherwise look
    # like untracked pre-existing files on the retry).
    if written:
        prior_created = created_tracker.get(root.resolve(), []) if created_tracker is not None else []
        _ruff_fix(root, written, created=[*prior_created, *created])
        tracked = written_tracker.setdefault(root.resolve(), [])
        for f in written:
            if Path(f) not in tracked:
                tracked.append(Path(f))
        if created_tracker is not None:
            mine = created_tracker.setdefault(root.resolve(), [])
            mine.extend(p for p in created if p not in mine)
    # Existing files the model tried to modify the wrong way (full-content
    # rewrite → guard-skipped, or a bad anchor → edit failed) must trigger
    # the anchor-repair retry EVEN WHEN other files landed — otherwise a
    # create+edit feature silently drops the edit and ships half the change
    # (run #25: doctor.py created, the cli.py registration edit lost). The
    # repair shows the model those files' exact content and says "use edits".
    # Recoverable wrong-form mistakes — an existing file rewritten via content
    # (skipped), an edit that failed to anchor, or edits aimed at a file that
    # doesn't exist yet — all trigger ONE repair retry (even when other files
    # landed), so a create+edit feature never silently ships half the change.
    unmodified_existing = edit_failure_paths + skipped + syntax_failures
    if unmodified_existing or missing_targets:
        notes = [
            f"skipped existing (use edits, not full content): {', '.join(skipped)}" if skipped else "",
            f"edit issues: {'; '.join(edit_failures)}" if edit_failures else "",
            (f"refused test edits, not applied: {'; '.join(weakened)} — keep every existing assert and test")
            if weakened
            else "",
            (f"refused, not applied: {', '.join(frozen)} — {_FROZEN_WHY}; leave dependencies alone")
            if frozen
            else "",
        ]
        detail = " (" + "; ".join(n for n in notes if n) + ")"
        raise CodegenError(
            f"changes need a repair pass{detail}",
            failed_edit_paths=unmodified_existing,
            missing_edit_paths=missing_targets,
            failed_anchors=attempted_anchors,
            syntax_errors=syntax_messages,
            applied_paths=_relative_paths(written, root),
        )
    if refused:
        summary = f"{summary} (refused: {', '.join(refused)} — named by no failure, spec or design)".strip()
    if weakened:
        summary = f"{summary} (refused: {'; '.join(weakened)} — a test may not be weakened)".strip()
    if out_of_scope:
        summary = f"{summary} (not applied: {', '.join(out_of_scope)} — outside this ticket's scope)".strip()
    if beyond_scope:
        summary = f"{summary} (outside the design's edit list: {', '.join(beyond_scope)})".strip()
    if shadowing and written:
        summary = f"{summary} (not applied: {'; '.join(shadowing)})".strip()
    if frozen:
        summary = (
            f"{summary} (not applied: {', '.join(frozen)} — {_FROZEN_WHY}; use what is installed)".strip()
        )
    if not written and shadowing and not edit_failures:
        # Recoverable, like the refusals below: one corrective retry, told which module would be hidden. A
        # refine that exhausts it returns an empty change (see ``_generate``), so the loop reaches its
        # repair and rescue instead of the run dying here.
        raise CodegenError(
            "; ".join(shadowing),
            refusal=(
                f"tried to create files that would hide a module: {'; '.join(shadowing)} — so none of it "
                "was applied. Put the new code in the existing module, or give the new file a name that "
                "no module already has"
            ),
        )
    if not written and out_of_scope and not edit_failures:
        # Recoverable, like refine's refusal: one corrective retry, told why. Everything it
        # changed was a file this ticket is not about.
        raise CodegenError(
            f"implement only added comments or docstrings to files outside this ticket's scope: "
            f"{', '.join(out_of_scope)}",
            empty_summary=(
                f"only added comments or docstrings to {', '.join(out_of_scope)}, which this ticket's "
                "design does not list to edit — so nothing was applied. Make the change the ticket "
                "asks for: create the new module, or edit the files the design lists to edit"
            ),
        )
    if not written:
        if weakened and not edit_failures:
            # Recoverable, like the refusals below: one corrective retry, told why. A lint fix in
            # a test never needs to drop or rewrite an assertion.
            raise CodegenError(
                f"refine weakened a test: {'; '.join(weakened)}",
                refusal=(
                    f"edited {'; '.join(weakened)} — so it was not applied. In a test file you may fix "
                    "the lint/type findings the FAILURE OUTPUT reports, adding lines if needed (e.g. "
                    "`assert x is not None`), but every existing assert and test function must stay "
                    "exactly as it is; fix the implementation for anything else"
                ),
            )
        if frozen and not edit_failures:
            # Recoverable, like the refusals around it: one corrective retry, told why. A refine that
            # exhausts it returns an empty change (see ``_generate``) instead of failing the run.
            raise CodegenError(
                f"refused a dependency change ({', '.join(frozen)}): {_FROZEN_WHY}",
                refusal=(
                    f"changed {', '.join(frozen)} — dependency declarations or a lockfile — so it was not "
                    f"applied. In this repository {_FROZEN_WHY}: a package added now is never present when "
                    "the tests run. Use a package that is already installed (or none), and leave "
                    "`package.json` dependency sections and lockfiles alone"
                ),
            )
        if refused and not edit_failures:
            # Recoverable: one corrective retry, told why. The model's reading of the failure
            # was off — the file it wants to change is not one anything points at.
            raise CodegenError(
                f"refine changed only files nothing names: {', '.join(refused)}",
                refusal=(
                    f"changed only {', '.join(refused)}, which no failure line, the spec or the "
                    "design names — so it was not applied. A pre-existing file may be changed only "
                    "when one of those names it: fix the file the FAILURE OUTPUT points at (its "
                    "first error is usually the cause)"
                ),
            )
        if placeholders and not edit_failures:
            # Recoverable, and the same shape as submitting nothing: the model answered but
            # said nothing. Carrying `empty_summary` routes it to the corrective retry that
            # tells it an answer this stage can use needs at least one real file.
            raise CodegenError(
                f"model output was only placeholder file(s): {', '.join(placeholders)}",
                empty_summary=(
                    f"submitted {len(placeholders)} placeholder file(s) and no real ones: "
                    f"{', '.join(placeholders)}"
                ),
            )
        detail = f" ({'; '.join(edit_failures)})" if edit_failures else ""
        raise CodegenError(f"model output produced no writable files{detail}")
    return CodeChange(files=written, summary=summary)


def _refuse_out_of_scope(
    scope: EditScope | None, rel: str, old: str, new: str, refused: list[str], reported: list[str]
) -> bool:
    """Decide an edit to a pre-existing file outside ``scope``: True means refuse it (B44).

    What B44 measured was noise: GPT models gave every file a design listed a justifying comment
    or docstring. That is refused when the scope is sure. A real code change outside the scope is
    applied and reported — it may be wiring the change genuinely needs (registering a new
    command, a barrel export), and refusing it would ship half a change.
    """
    if scope is not None and scope.confident and _changes_no_code(rel, old, new):
        refused.append(rel)
        logger.warning(
            "sdlc.codegen.refused_out_of_scope: %s — changes no code, and the design lists no edit to it", rel
        )
        return True
    reported.append(rel)
    return False


def _refuse_weakened_test(
    editable_existing: frozenset[str] | None,
    root: Path,
    target: Path,
    tracked: list[Path],
    old: str,
    new: str,
    refused: list[str],
) -> bool:
    """Decide a refine edit to a Python test this session wrote: True means refuse it (B47).

    Refine may fix lint and type findings in the tests it wrote (``_lint_test_allowance``), and
    the rule it is otherwise held to — do not change a test to make it pass — is enforced here
    rather than hoped for in the prompt: an edit that loses an assert or a test is refused, the
    file keeps its content, and the reason reaches the summary. Only refine is held to it
    (``editable_existing`` is set on refine alone); ``author_tests`` may rewrite its own tests.
    """
    if editable_existing is None or target not in tracked or target.suffix != ".py":
        return False
    try:
        rel = target.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return False
    reason = _weakens_test(old, new) if is_test_path(rel) else None
    if reason is None:
        return False
    refused.append(f"{rel} ({reason})")
    logger.warning("sdlc.codegen.refused_weakened_test: %s — %s", rel, reason)
    return True


def _changes_no_code(rel: str, old: str, new: str) -> bool:
    """True when ``new`` differs from ``old`` only in comments and docstrings.

    Python only, where the AST says so exactly: comments are not in it, and docstrings are
    stripped before comparing. For any other language this returns False — a change is never
    discarded on a guess about another language's comment syntax.
    """
    if not rel.endswith(".py"):
        return False
    try:
        before, after = ast.parse(old), ast.parse(new)
    except SyntaxError:
        return False
    return ast.dump(_without_docstrings(before)) == ast.dump(_without_docstrings(after))


# A lint or type finding that names a Python file (B47). Only these unlock a test file this
# session wrote: refine is told to leave tests alone so a model cannot make a failing test pass
# by changing it, and a pytest line (`FAILED tests/x.py::t`, `tests/x.py:12: AssertionError`)
# names a test for exactly that reason — so none of these shapes matches one.
_LINT_FINDING = re.compile(
    r"^\s*(?:"
    r"--> (?P<full>\S+?\.py):\d+:\d+"  # ruff check / ruff format --check, default ("full") output
    r"|(?P<concise>\S+?\.py):\d+:\d+: [A-Z]+[0-9]+\b"  # ruff check, concise output
    r"|(?P<mypy>\S+?\.py):\d+(?::\d+)?: error: "  # mypy
    r"|Would reformat: (?P<fmt>\S+?\.py)"  # ruff format --check, older output
    r"|(?:ruff check|ruff format|mypy): (?P<baseline>\S+?\.py) \["  # preflight's baseline mode
    r")",
    re.MULTILINE,
)
# Any sign of a failing pytest run. Lint output reaches refine only after the tests are green, and
# pytest echoes a test's source and its captured output — where a lint-shaped line can sit — so
# text carrying a pytest failure unlocks nothing, whatever else it contains.
_PYTEST_FAILURE = re.compile(
    r"^(?:=+ (?:FAILURES|ERRORS|short test summary info) =+\s*$|(?:FAILED|ERROR) \S|E {3}|"
    r"(?:=+ )?\d+ (?:failed|errors?)\b)",
    re.MULTILINE,
)


def _lint_named_session_tests(failures: str, root: Path, created: list[Path]) -> list[str]:
    """Python test files this session created that a lint/type line in ``failures`` names (B47).

    ``created`` is the files this session created — not ones it only edited. Worktree-relative, in
    first-mention order. A pre-existing test is never returned, and nothing is returned when
    ``failures`` shows a failing pytest run: refine may fix *lint* in the tests it wrote, never
    make a red test green by editing it.
    """
    if _PYTEST_FAILURE.search(failures):
        return []
    mine = {p.resolve() for p in created}
    base = root.resolve()
    found: list[str] = []
    for match in _LINT_FINDING.finditer(failures):
        target = (root / next(g for g in match.groups() if g)).resolve()
        if target not in mine or not target.is_relative_to(base):
            continue
        rel = target.relative_to(base).as_posix()
        if is_test_path(rel) and rel not in found:
            found.append(rel)
    return found


def _repo_contains_module(root: Path, module: str) -> bool:
    return any((base / module).is_dir() or (base / f"{module}.py").is_file() for base in (root, root / "src"))


def _import_faulty_session_tests(failures: str, root: Path, created: list[Path]) -> list[tuple[str, str]]:
    """``(test file, module)`` for Python tests this session created that import a module the run cannot find.

    The failure must say ``No module named 'X'``; the file must be one this session *created* (never one it
    only edited, never one that existed) and must itself import ``X``; and the repository must not contain
    ``X``, because a missing repository module is a broken import the change caused, which refine fixes as
    before. Worktree-relative, once each, in first-mention order (test-trust B, django-14349).
    """
    missing = missing_modules(failures)
    if not missing:
        return []
    base = root.resolve()
    found: list[tuple[str, str]] = []
    for path in created:
        try:
            rel = path.resolve().relative_to(base).as_posix()
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not rel.endswith(".py") or not is_test_path(rel):
            continue
        for module in missing:
            if _repo_contains_module(base, module):
                continue
            imported = re.search(
                rf"(?m)^\s*(?:import\s+(?:[\w.]+\s*,\s*)*{re.escape(module)}\b|from\s+{re.escape(module)}\b)",
                source,
            )
            if imported:
                found.append((rel, module))
    return found


def _import_fault_note(faults: list[tuple[str, str]]) -> str:
    """The refine prompt's second exception to "do not modify test files": an import the run wrote, or ''."""
    if not faults:
        return ""
    lines = "".join(f"- `{rel}` imports `{module}`\n" for rel, module in faults)
    return (
        "ENVIRONMENT FAULT IN A TEST YOU WROTE: the FAILURE OUTPUT says a module cannot be imported, and the "
        "test file(s) you wrote this session import it:\n"
        f"{lines}"
        "This test environment does not have that library, and no change to the implementation can add it. "
        "You may edit those test files to remove the dependency: use only libraries the project's own tests "
        "already import (for a unittest-based runner such as Django's, `unittest` or `django.test`, not "
        "`pytest`). Keep every test and every assert; change only the import and what depends on it. Editing "
        "a test to make a failing assertion pass is still refused.\n\n"
    )


def _lint_test_allowance(tests: list[str]) -> str:
    """The refine prompt's one exception to "do not modify test files", or ''."""
    if not tests:
        return ""
    return (
        "EXCEPTION — lint/type findings in tests you wrote: the FAILURE OUTPUT reports ruff or "
        f"mypy findings in test files you wrote earlier this session: {', '.join(tests)}. You may "
        "edit those files to fix those findings only — for example move a module docstring above "
        "`from __future__`, or add `assert x is not None` before using an Optional value. Do not "
        "remove or change any existing assert, do not remove any test function, and do not skip, "
        "xfail or otherwise disable a test or change what one asserts against: such an edit "
        "is refused.\n\n"
    )


# What switches a test off at run time (B48), by the name it is called: `pytest.skip(...)`,
# `pytest.xfail(...)`, `pytest.importorskip(...)`, `self.skipTest(...)`, `raise SkipTest(...)`.
_SKIP_CALLS = frozenset({"skip", "xfail", "importorskip", "skipTest", "SkipTest"})
# An `except` that would swallow a failed assert.
_SWALLOWS_ASSERTS = frozenset({"AssertionError", "Exception", "BaseException"})
# The exception types `pytest.raises` is widened to when it is made to pass anything.
_BROAD_EXCEPTIONS = frozenset({"Exception", "BaseException"})


def _weakens_test(old: str, new: str) -> str | None:
    """Why ``new`` weakens the Python test file ``old``, or None when it does not (B47, B48).

    Weakening is losing an existing ``assert`` — removed or changed, compared on the AST so a
    reformat is not a change; a ``self.assert*`` call counts as one — or losing a ``test*``
    function. Asserts are counted, so one of two identical checks removed is caught. *Adding* an
    assert is allowed: the usual fix for a mypy ``union-attr`` is ``assert x is not None``, which
    strengthens the test.

    A test can also be switched off without losing either, and each of these is weakening too
    (B48), judged only on tests that exist in both versions — a *new* test may use
    ``importorskip``: its decorators or the file's ``pytestmark`` changed; a skip or xfail call or
    an early ``return`` added; an assert put under ``if False:`` or a ``try`` that swallows it;
    ``pytest.raises`` removed, widened to ``Exception`` or stripped of its ``match``; a second
    ``def test_x`` shadowing the first; or a value an assert compares against changed. What a lint
    or type repair does — add an assert or an annotation, drop an unused import or local, reformat,
    move a docstring — is none of these. Not covered: a value changed in a fixture or helper the
    test calls. When ``old`` does not parse there is nothing to compare, and None is returned.
    """
    try:
        before, after = ast.parse(old), ast.parse(new)
    except SyntaxError:
        return None
    lost = Counter(_assert_dumps(before)) - Counter(_assert_dumps(after))
    kept = set(_test_names(after))
    gone = [name for name in _test_names(before) if name not in kept]
    reasons = []
    if gone:
        reasons.append(f"removes test {', '.join(gone)}")
    if lost:
        reasons.append(f"removes or changes {sum(lost.values())} existing assert(s)")
    reasons.extend(_switched_off(before, after))
    return "; ".join(reasons) or None


def _assert_dumps(tree: ast.AST) -> list[str]:
    return [
        ast.dump(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.Assert) or _is_unittest_assertion(node)
    ]


def _is_unittest_assertion(node: ast.AST) -> bool:
    """``self.assertEqual(...)`` and the rest of unittest's: an assertion with no ``ast.Assert`` in it."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr.startswith("assert")
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "self"
    )


def _test_functions(tree: ast.Module) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    """The ``test*`` functions pytest collects, by qualified name; the last definition wins, as in pytest."""
    found: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}

    def visit(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                found[prefix + node.name] = node
            elif isinstance(node, ast.ClassDef):
                visit(node.body, f"{prefix}{node.name}.")

    visit(tree.body, "")
    return found


def _called_name(call: ast.Call) -> str:
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""


def _under_a_disabling_construct(func: ast.AST) -> int:
    """How many asserts in ``func`` cannot fail: under ``if False:`` or a ``try`` that swallows them."""
    count = 0
    for node in ast.walk(func):
        guarded: list[ast.stmt] = []
        if (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Constant)
            and not node.test.value
            or isinstance(node, ast.Try)
            and any(
                h.type is None or (isinstance(h.type, ast.Name) and h.type.id in _SWALLOWS_ASSERTS)
                for h in node.handlers
            )
        ):
            guarded = node.body
        count += sum(isinstance(inner, ast.Assert) for stmt in guarded for inner in ast.walk(stmt))
    return count


def _raises_profile(func: ast.AST) -> tuple[int, int, int]:
    """``(pytest.raises blocks, those catching Exception/BaseException, those with match=)`` in ``func``."""
    blocks = broad = matched = 0
    for node in ast.walk(func):
        if not isinstance(node, (ast.With, ast.AsyncWith)):
            continue
        for item in node.items:
            call = item.context_expr
            if not (isinstance(call, ast.Call) and _called_name(call) == "raises"):
                continue
            blocks += 1
            first = call.args[0] if call.args else None
            if isinstance(first, ast.Name) and first.id in _BROAD_EXCEPTIONS:
                broad += 1
            if any(kw.arg == "match" for kw in call.keywords):
                matched += 1
    return blocks, broad, matched


def _asserted_values(func: ast.AST, module: ast.Module) -> dict[str, Counter[str]]:
    """For each name an assert in ``func`` reads: the values assigned to it in ``func`` or the module."""
    used = {
        n.id
        for node in ast.walk(func)
        if isinstance(node, ast.Assert) or _is_unittest_assertion(node)
        for n in ast.walk(node)
        if isinstance(n, ast.Name)
    }
    values: dict[str, Counter[str]] = {}
    scopes: list[ast.AST] = [func, *module.body]
    for scope in scopes:
        for node in ast.walk(scope) if scope is func else [scope]:
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets, value = [node.target], node.value
            else:
                continue
            for target in targets:
                if isinstance(target, ast.Name) and target.id in used:
                    values.setdefault(target.id, Counter())[ast.dump(value)] += 1
    return values


def _switched_off(before: ast.Module, after: ast.Module) -> list[str]:
    """The ways ``after`` disables a test that ``before`` has, other than losing an assert or a test."""
    reasons: list[str] = []
    old_tests, new_tests = _test_functions(before), _test_functions(after)

    def marks(tree: ast.Module) -> list[str]:
        out: list[str] = []
        for node in [*tree.body, *(n for c in tree.body if isinstance(c, ast.ClassDef) for n in c.body)]:
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in targets):
                    out.append(ast.dump(node.value))
        return sorted(out)

    if marks(before) != marks(after):
        reasons.append("changes the file's pytestmark")
    twice = [
        name
        for name, count in Counter(_test_names(after)).items()
        if count > 1 and Counter(_test_names(before))[name] < count
    ]
    if twice:
        reasons.append(f"defines test {', '.join(twice)} twice, so the second shadows the first")
    for name, was in old_tests.items():
        now = new_tests.get(name)
        if now is None:
            continue
        if [ast.dump(d) for d in was.decorator_list] != [ast.dump(d) for d in now.decorator_list]:
            reasons.append(f"changes the decorators of test {name}")

        def skips(func: ast.AST) -> int:
            return sum(isinstance(n, ast.Call) and _called_name(n) in _SKIP_CALLS for n in ast.walk(func))

        if skips(now) > skips(was):
            reasons.append(f"adds a skip or xfail call to test {name}")

        def returns(func: ast.AST) -> int:
            """``return`` statements in the test itself, not in a function defined inside it."""
            count, stack = 0, list(ast.iter_child_nodes(func))
            while stack:
                node = stack.pop()
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                    continue
                count += isinstance(node, ast.Return)
                stack.extend(ast.iter_child_nodes(node))
            return count

        if returns(now) > returns(was):
            reasons.append(f"adds an early return to test {name}")
        if _under_a_disabling_construct(now) > _under_a_disabling_construct(was):
            reasons.append(f"disables an assert in test {name} (under `if False:` or a try that swallows it)")
        blocks, broad, matched = _raises_profile(was)
        blocks_now, broad_now, matched_now = _raises_profile(now)
        if blocks_now < blocks:
            reasons.append(f"removes a pytest.raises block from test {name}")
        if broad_now > broad:
            reasons.append(f"widens pytest.raises to Exception in test {name}")
        if matched_now < matched:
            reasons.append(f"drops the match of a pytest.raises in test {name}")
        values_before = _asserted_values(was, before)
        values_after = _asserted_values(now, after)
        changed = sorted(n for n, v in values_before.items() if values_after.get(n, Counter()) != v)
        if changed:
            reasons.append(f"changes the value test {name} asserts against ({', '.join(changed)})")
    return reasons


def _test_names(tree: ast.Module) -> list[str]:
    """Qualified names of the ``test*`` functions pytest collects by default (``TestX.test_y``)."""
    names: list[str] = []

    def visit(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                names.append(prefix + node.name)
            elif isinstance(node, ast.ClassDef):
                visit(node.body, f"{prefix}{node.name}.")

    visit(tree.body, "")
    return names


def _without_docstrings(tree: ast.AST) -> ast.AST:
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                node.body = node.body[1:] or [ast.Pass()]
    return tree


def _may_edit_existing(root: Path, target: Path, editable: frozenset[str]) -> bool:
    """True when refine may change the pre-existing ``target`` (see ``apply_files``)."""
    if target.name in _DEPENDENCY_MANIFESTS or target.suffix.lower() in _PROJECT_FILE_SUFFIXES:
        return True
    if target.name.startswith("requirements") and target.suffix == ".txt":
        return True
    try:
        rel = target.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return False
    return rel in editable


_RUFF_CONFIG_FILES = ("ruff.toml", ".ruff.toml")


def _repo_configures_ruff(root: Path, file: Path) -> bool:
    """True when ruff would read a configuration of this repository for ``file``.

    Mirrors ruff's own lookup, measured with ``ruff check --show-settings`` (its ``Settings path:``
    line appears only when a config applies): from the file's directory up to ``root``, the nearest
    ``ruff.toml`` / ``.ruff.toml``, or ``pyproject.toml`` that has a ``[tool.ruff]`` table. A
    ``pyproject.toml`` without that table is skipped, not a config. Never looks above ``root`` — a
    user-level or parent-directory config is not this repository's — and a ``pyproject.toml`` that
    does not parse counts as no config (ruff would fail on it; nothing is reformatted on a guess).
    """
    import tomllib

    root = root.resolve()
    try:
        directory = file.resolve().parent
        directory.relative_to(root)
    except (OSError, ValueError):
        return False
    while True:
        if any((directory / name).is_file() for name in _RUFF_CONFIG_FILES):
            return True
        pyproject = directory / "pyproject.toml"
        try:
            if pyproject.is_file():
                tool = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("tool")
                if isinstance(tool, dict) and "ruff" in tool:
                    return True
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            pass  # an unreadable or malformed pyproject.toml does not configure ruff; keep walking up
        if directory == root:
            return False
        directory = directory.parent


def _is_blank(path: Path) -> bool:
    """True when ``path`` holds only whitespace (an unreadable file is not blank)."""
    try:
        return not path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return False


#: Names listed in the one log line a ruff pass writes; the count always covers every file.
_RUFF_LOG_NAMES = 10


def _ruff_target_version(floor: tuple[int, int] | None) -> str | None:
    """The ``--target-version`` ruff should be given for a declared minimum Python (B69).

    Ruff reads ``requires-python`` only from ``pyproject.toml`` and only for 3.7 and up, so a floor
    declared in ``setup.cfg``, ``setup.py`` or classifiers left it on its default target, and its
    default rules rewrote ``typing.Dict`` to ``dict[...]`` and parenthesised a multi-item ``with`` on
    a repository that supports neither. Ruff accepts py37 to py315: a lower floor is given as its
    lowest (a rewrite is then only ever one that is valid on 3.7), a higher one as its highest.
    ``None`` (an undeclared floor) means no flag: ruff's own default, as before.

    The range is the one of the ruff pinned in ``uv.lock`` (0.16). An older ruff that does not know
    py314 or py315 exits non-zero on the flag and, run quietly, tidies nothing; that needs a floor of
    3.14 or later and an unlocked, old ruff.
    """
    if floor is None:
        return None
    major, minor = floor
    if major < 3 or (major == 3 and minor < 7):
        return "py37"
    if major > 3 or minor > 15:
        return "py315"
    return f"py3{minor}"


def _ruff_fix(root: Path, files: list[str], *, created: Iterable[Path | str] | None = None) -> None:
    """Best-effort ruff autofix + format on the files this run is entitled to tidy.

    The repo's CI lints everything; a mechanical fix (unused import, sort
    order) must not cost a full CI round-trip. Uses the worktree's own
    config (cwd=root); silently skips when ruff isn't installed — the CI
    gate still has the final word.

    **Only** a file this run ``created``, or one in a repository that configures ruff (B64). With no
    config ruff applies its own default rule set, so a one-line edit to an existing file came back as
    a whole-file rewrite: the first real SWE-bench attempt was a 53 KB patch for a few lines. A caller
    that cannot say what it created passes ``None``, which means *nothing*: no reformatting on a guess.

    **Where the repository configures no ruff**, the files are given ``--target-version`` from the
    declared minimum Python (B69): ruff's defaults otherwise rewrite compatible code into syntax the
    repository's Python cannot run. Where it does configure ruff, its config governs and no flag is
    passed (a flag would override the repository's own ``target-version``). One log line per group
    says which files ruff changed and the target it used, never their content.
    """
    import subprocess
    import sys

    made = {Path(c).resolve() for c in created or ()}
    targets = [
        f
        for f in files
        if f.endswith(".py") and ((root / f).resolve() in made or _repo_configures_ruff(root, root / f))
    ]
    # The same file named twice (a batch that writes one path twice) is one file, once.
    unique: dict[Path, str] = {}
    for f in targets:
        unique.setdefault((root / f).resolve(), f)
    targets = list(unique.values())
    if not targets:
        return
    for f in targets:
        target = root / f
        try:
            fixed = _hoist_future_docstring(target.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
        if fixed is not None:
            target.write_text(fixed, encoding="utf-8")
    configured = [f for f in targets if _repo_configures_ruff(root, root / f)]
    plain = [f for f in targets if f not in configured]
    version = _ruff_target_version(declared_min_python(root))
    groups: list[tuple[list[str], list[str], str]] = []
    if plain:
        groups.append((plain, ["--target-version", version] if version else [], version or "default"))
    if configured:
        groups.append((configured, [], "the repository's ruff config"))
    # Module invocation: the worker's PATH may not expose a `ruff` script,
    # but the interpreter's environment has the package installed.
    base = [sys.executable, "-m", "ruff"]
    for group, flags, label in groups:
        before = {f: _read_bytes(root / f) for f in group}
        for args in (
            [*base, "check", "--fix", "--quiet", *flags, *group],
            [*base, "format", "--quiet", *flags, *group],
        ):
            try:
                subprocess.run(args, cwd=str(root), capture_output=True, timeout=60, check=False)
            except (FileNotFoundError, subprocess.TimeoutExpired):
                return
        changed = [f for f in group if _read_bytes(root / f) != before[f]]
        if changed:
            more = f" and {len(changed) - _RUFF_LOG_NAMES} more" if len(changed) > _RUFF_LOG_NAMES else ""
            shown = ", ".join(_relative_to(root, f) for f in changed[:_RUFF_LOG_NAMES]) + more
            logger.warning(
                "sdlc.codegen.ruff_fix rewrote %d file(s): %s (target: %s)", len(changed), shown, label
            )


def _relative_to(root: Path, name: str) -> str:
    """``name`` under ``root`` where it is, else as given: a log line must not name the workspace."""
    try:
        return (root / name).resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return name


def _read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


def _hoist_future_docstring(text: str) -> str | None:
    """``text`` with a docstring written after ``from __future__`` moved above it, else None.

    Models write ``from __future__ import annotations`` first and the module docstring second.
    The string is then an ordinary statement, every import after it is ruff E402, and ruff has
    no autofix for it — measured (B47) as the commonest preflight failure left in a generated
    test file. Moving the string is a pure text move of whole lines, and the result is checked
    on the AST: the docstring first, every other statement exactly as it was. Anything that does
    not fit that shape, or fails the check, returns None and the file is left alone.
    """
    try:
        body = ast.parse(text).body
    except SyntaxError:
        return None
    k = 0
    while (
        k < len(body)
        and isinstance(body[k], ast.ImportFrom)
        and getattr(body[k], "module", None) == "__future__"
    ):
        k += 1
    doc = body[k] if 0 < k < len(body) else None
    if not (
        isinstance(doc, ast.Expr) and isinstance(doc.value, ast.Constant) and isinstance(doc.value.value, str)
    ):
        return None
    lines = text.splitlines(keepends=True)
    start, end = doc.lineno - 1, doc.end_lineno or doc.lineno
    # Whole lines only: nothing before the string on its first line, nothing after it on its last.
    # ast's column offsets count UTF-8 bytes, not characters.
    after_doc = lines[end - 1].encode("utf-8")[doc.end_col_offset or 0 :]
    if doc.col_offset != 0 or after_doc.strip():
        return None
    moved = lines[start:end]
    eol = "\r\n" if lines[start].endswith("\r\n") else "\n"
    if not moved[-1].endswith("\n"):
        moved[-1] += eol
    rest = lines[:start] + lines[end:]
    if start < len(rest) and not rest[start].strip():
        del rest[start]  # the blank line that separated the docstring from what followed it
    first = body[0].lineno - 1
    fixed = "".join(rest[:first] + moved + [eol] + rest[first:])
    try:
        after = ast.parse(fixed).body
    except SyntaxError:
        return None
    unchanged = [ast.dump(s) for s in after[1:]] == [ast.dump(s) for s in body[:k] + body[k + 1 :]]
    return fixed if after and ast.dump(after[0]) == ast.dump(doc) and unchanged else None


def _apply_edit_list(original: str, edits: list[Any], rel: str) -> str:
    """Apply anchored find/replace edits to ``original``, all-or-nothing.

    This is the patch-based editing contract (Track 2.3): the model anchors
    each change to an exact snippet of the file's current content instead of
    resending the whole file (which the brownfield guard rejects) or emitting
    line-numbered diffs (which models reliably get wrong). Deterministic
    checks, every failure mode named so the refine loop can self-correct:

      - a ``find`` that doesn't occur fails (stale anchor — file has moved on)
      - a ``find`` that occurs more than once fails (ambiguous anchor)
      - edits apply sequentially, so a later ``find`` may match text an
        earlier ``replace`` introduced
    """
    if not edits:
        raise CodegenError(f"{rel}: empty edits list")
    if len(edits) > _MAX_EDITS_PER_FILE:
        raise CodegenError(f"{rel}: {len(edits)} edits (max {_MAX_EDITS_PER_FILE})")
    patched = original
    for i, edit in enumerate(edits):
        if not isinstance(edit, dict):
            raise CodegenError(f"{rel}: edit {i} is not an object")
        find = edit.get("find")
        replace = edit.get("replace")
        if not isinstance(find, str) or not find or not isinstance(replace, str):
            raise CodegenError(f"{rel}: edit {i} needs non-empty 'find' and string 'replace'")
        occurrences = patched.count(find)
        if occurrences == 0:
            raise CodegenError(
                f"{rel}: edit {i} 'find' text not found — copy it exactly from the current file"
            )
        if occurrences > 1:
            raise CodegenError(
                f"{rel}: edit {i} 'find' matches {occurrences} times — add surrounding "
                "lines to make it unique"
            )
        patched = patched.replace(find, replace, 1)
    return patched


def _shadows_stdlib(root: Path, target: Path) -> bool:
    """True when ``target`` is a worktree-root ``<stdlib-name>.py`` module.

    Only root-level files can shadow the stdlib for code running with the
    worktree on ``sys.path``; package-internal modules (``pkg/json.py``) are
    imported by qualified name and are fine.
    """
    import sys

    if target.suffix != ".py" or target.parent != root.resolve():
        return False
    return target.stem in sys.stdlib_module_names


def _parse_detail(text: str) -> str:
    """Why the output was not JSON, in the terms a model can act on.

    The offset matters more than the message: "Expecting ',' delimiter" is useless without
    knowing that it happened 2,294 characters in, inside a string full of backticks.
    """
    import json as _json

    try:
        _json.loads(text)
    except _json.JSONDecodeError as exc:
        start = max(0, exc.pos - 80)
        return f"{exc.msg} at position {exc.pos} of {len(text)}, near: {text[start : exc.pos + 40]!r}"
    except Exception as exc:  # noqa: BLE001 — any other reason is still "not usable JSON"
        return f"the response could not be read as JSON ({type(exc).__name__}: {exc})"
    return "the response parsed, but not as a single JSON object of files"


def _parse_repair_block(detail: str) -> str:
    """The corrective suffix for a parse retry. Names the break rather than saying 'try again'."""
    return (
        "\n\nYOUR PREVIOUS RESPONSE WAS NOT VALID JSON and could not be used.\n"
        f"The parser failed: {detail}\n"
        "Return the same work again as a SINGLE valid JSON object and nothing else. Escape "
        "every quote, newline and backslash inside string values. Do not wrap the JSON in "
        "markdown fences, and do not add commentary before or after it."
    )


def _shadows_first_party(root: Path, target: Path) -> Path | None:
    """The existing module ``target`` would hide, or ``None``.

    Two shapes, both of which make an import resolve to the new thing and silently orphan
    the old one:

    * ``pkg/name/__init__.py`` created while ``pkg/name.py`` exists — the package wins;
    * ``pkg/name.py`` created while ``pkg/name/__init__.py`` exists — ambiguous at best.

    The stdlib guard next door catches the same mistake against Python's own modules. This
    is the first-party half, and it is the more dangerous one: shadowing `statistics` breaks
    a library nobody in the repo wrote, while shadowing `cli.py` breaks the product.
    """
    if target.suffix != ".py":
        return None
    # Both sides resolved before comparing: on macOS a temp root is /var/... while its
    # resolution is /private/var/..., and an unresolved sibling then looks like it lives
    # outside the worktree. `_safe_target` has already proven containment anyway.
    resolved_root = root.resolve()
    candidate = (
        target.parent.with_suffix(".py")
        if target.name == "__init__.py"
        else target.with_suffix("") / "__init__.py"
    )
    candidate = candidate.resolve()
    if not candidate.is_file() or not candidate.is_relative_to(resolved_root):
        return None
    return candidate


def _safe_target(root: Path, rel: str) -> Path:
    """Resolve ``rel`` under ``root``, refusing any path that escapes it.

    The model controls ``rel``, so this is the injection boundary: an absolute
    path or a ``..`` escape must never let it write outside the worktree.
    """
    candidate = (root / rel).resolve()
    root_resolved = root.resolve()
    if not candidate.is_relative_to(root_resolved):
        raise CodegenError(f"refusing to write outside the worktree: {rel!r}")
    return candidate


# The path regex lives in `sdlc.source_paths`, shared with `design._stated_paths`: two copies
# that must agree is the drift a plan's §6.1 exists to prevent, and the Python-only copy that
# used to sit here could not see the `.cs` file a ticket named.


_MAX_TEST_EXAMPLE_BYTES = 12_000  # supplementary to the source block, so a fraction of it


def _existing_test_examples(spec: dict[str, Any], root: Path, design: str = "") -> str:
    """Tests this repo already has for the modules this change touches, or ''.

    Told to exercise a criterion through the entry point it names, a run reached for
    ``CliRunner`` — the right instinct — and then spent its whole budget on mechanics: it
    guessed the Typer app was called ``cli``, and when the import failed it edited *production*
    ``cli.py`` to add a ``cli`` alias so its test would work. It also passed a ``mix_stderr``
    kwarg Typer's runner does not take, and patched the wrong import paths.

    Every one of those answers is in the repo's own suite, two files of it::

        tests/test_cli.py:9       from orchestrator.cli import app
        tests/test_launch.py:172  result = CliRunner().invoke(app, ["up", "--help"])

    Nothing was showing them. Written for a specific failure and general by construction: the
    convention for invoking *any* entry point under test is best stated by the tests that
    already do it.
    """
    # The files the design lists to read count too: a module the new code reuses is exactly the
    # one whose tests show this repo's conventions. Taking them away left create tickets with no
    # examples, and generated tests drifted from the repo's style (B44 P4: E402 in 6 of 30 runs).
    targets = _paths_from(spec, design, root) + _design_read_paths(design, root)
    if not targets:
        return ""
    modules = {_module_path_of(rel) for rel in targets if _module_path_of(rel)}
    if not modules:
        return ""

    scored: list[tuple[int, str]] = []
    # The graph's walk: a `.venv/` or `node_modules/` test is not this repository's convention.
    for candidate in sorted(repo_files(root, "test_*.py")):
        if not candidate.is_file():
            continue
        try:
            body = candidate.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        hits = sum(_exercises_module(body, module) for module in modules)
        if hits:
            scored.append((hits, str(candidate.resolve().relative_to(root.resolve()))))
    if not scored:
        return ""
    scored.sort(key=lambda pair: -pair[0])
    chosen = [rel for _, rel in scored[:2]]
    body = _excerpt_files(
        root,
        chosen,
        budget=_MAX_TEST_EXAMPLE_BYTES,
        anchors_by_path={rel: sorted(modules) for rel in chosen},
        label="an existing test for this module",
    )
    if not body:
        return ""
    return (
        "\n\nHOW THIS REPO ALREADY TESTS THESE MODULES — copy these mechanics rather than "
        "inventing them: the import path the entry point is reached by, the runner and the "
        "arguments it takes, and how collaborators are patched. If your test cannot import "
        "something, the fix is in your test, never a new alias in the production module:\n" + body
    )


def _paths_from(spec: dict[str, Any], design: str, root: Path | None = None) -> list[str]:
    """Repo-relative source paths this ticket is about — spec first, then the design.

    Reads every field an identifier survives in (the intent's own ``description``/``scope``
    since intake carries them, not only the paraphrased summary). With a ``root``, a bare
    basename or a package-relative path is resolved to its one location and anything that does
    not exist is dropped — the same rule ``design._stated_paths`` applies, from the same module.
    """
    from orchestrator.sdlc.source_paths import basename_index, named_paths, resolve

    blob = " ".join(
        [
            str(spec.get("summary") or ""),
            str(spec.get("description") or ""),
            str(spec.get("scope") or ""),
            str(spec.get("technical_notes") or ""),
            *_str_list(spec.get("acceptance_criteria")),
            *_str_list(spec.get("reproduction")),
        ]
    )
    seen: list[str] = []
    index: dict[str, list[str]] | None = None
    # A file the design lists to read is never one to change, even where another section of the
    # design mentions it — the Approach naming a module to reuse put it straight back in the
    # "change these" block (B44 review).
    reads = set(named_paths(_design_sections(design, edit=False)))
    design_edits = [r for r in named_paths(_design_sections(design, edit=True)) if r not in reads]
    for rel in named_paths(blob) + design_edits:
        if root is not None and index is None and not (root / rel).is_file():
            index = basename_index(root)  # one walk for every name not found as written, not one each
        resolved = resolve(rel, root, index=index) if root is not None else rel
        if resolved and resolved not in seen:
            seen.append(resolved)
    return seen


def _scope_block(scope: EditScope | None) -> str:
    """Say up front what the guard will discard, so a model is never surprised by it (B44)."""
    if scope is None or not scope.confident:
        return ""
    listed = ", ".join(scope.files) if scope.files else "none — this ticket adds new files"
    return (
        f"\n\nSCOPE: the existing files this ticket changes are: {listed}. New files and tests are "
        "always fine, and so is any code change another file genuinely needs. An edit to any other "
        "existing file that changes no code — only comments or docstrings — is discarded.\n"
    )


def _design_sections(design: str, *, edit: bool) -> str:
    """The part of a rendered design that names files to change (``edit``), or files to read.

    ``_paths_from`` used to read every path in the design, so the files a design listed to read
    and the modules its blast radius named were shown to the model as ones "this ticket is going
    to change" — and GPT models changed them (B44). The blast radius is an annotation about
    dependents, never a list of files to edit, so it belongs to neither side.
    """
    out: list[str] = []
    section = "edit"
    for line in design.splitlines():
        if line.startswith("## "):
            heading = line[3:].strip()
            section = (
                "read"
                if heading == READ_HEADING
                else "radius"
                if heading.startswith("Blast radius")
                else "edit"
            )
        if section == ("edit" if edit else "read"):
            out.append(line)
    return "\n".join(out)


def _exercises_module(body: str, module: str) -> int:
    """How strongly a test file reaches ``module`` — imports and patch targets only.

    Counting bare occurrences ranked a wikilink test above ``tests/test_cli.py`` for
    ``orchestrator.cli``, because it names the doc file ``orchestrator.cli.md`` six times.
    Mentioning a module is not testing it; importing or patching it is.
    """
    escaped = re.escape(module)
    imports = re.findall(rf"^\s*(?:from\s+{escaped}\s+import|import\s+{escaped})\b", body, re.MULTILINE)
    patches = re.findall(rf"""(?:setattr|patch)\(\s*["']{escaped}[."']""", body)
    return len(imports) * 3 + len(patches)


#: Source roots a module path does not include: ``src/app/cli.py`` is ``app.cli``, ``lib/Shop/Cart.pm``
#: is ``Shop.Cart``.
_SOURCE_ROOTS = frozenset({"src", "lib", "tests"})


def _module_path_of(rel: str) -> str:
    """``src/orchestrator/cli.py`` → ``orchestrator.cli``, ``lib/Shop/Cart.pm`` → ``Shop.Cart``; '' when
    ``rel`` has no front-end suffix. Was ``src/``+``.py`` only, so on every other language the
    test-example search had nothing to look for."""
    from orchestrator.sdlc.source_paths import SOURCE_SUFFIXES

    path = Path(rel)
    if path.suffix.lstrip(".") not in SOURCE_SUFFIXES:
        return ""
    parts = path.with_suffix("").parts
    if parts and parts[0] in _SOURCE_ROOTS:
        parts = parts[1:]
    trimmed = [p for p in parts if p != "__init__"]
    return ".".join(trimmed)


def _coverage_gap_block(gaps: list[str]) -> str:
    """Name the files whose changes no test reaches, or ''.

    Deterministic evidence, not a hunch: each of these was reverted on its own and the suite
    stayed green, which means nothing in it depends on the change.
    """
    if not gaps:
        return ""
    names = "\n".join(f"- {g}" for g in gaps)
    return (
        "\n\nNOT YET EXERCISED — each file below was reverted on its own and the tests still "
        "passed, so nothing you have written depends on its change:\n"
        f"{names}\n"
        "Write tests that fail if those specific changes are reverted. Reach them the way a "
        "user does — through the command or public function that was changed, not through a "
        "helper it calls, or the same gap will still be there.\n"
    )


_MAX_GENERATE_ATTEMPTS = 5  # first try plus the corrections allowed below
# One correction per kind, because a kind that fails twice is looping rather than fixing —
# the same bad anchor, the same unparseable output. That reasoning holds for a deterministic
# failure and not for an empty submission: codegen samples at the provider default, so a run
# that answered `summary='placeholder'` and no files drew badly rather than reasoned badly,
# and the remedy for a bad draw is another draw. `_MAX_GENERATE_ATTEMPTS` still bounds the
# whole loop, so the worst case grows by one attempt.
# `shape` (B72) gets the same two for the same reason: a model that sent `files` as a string once
# will usually send an array when asked, so the second correction is another draw.
# `refusal` (B50) is deliberately not here, so it gets the default of one: the model sent edits and a guard
# refused every one, so it is not a bad draw but a mistaken plan, and a second identical refusal is looping
# rather than fixing.
_CORRECTIONS_PER_KIND: dict[str, int] = {"empty": 2, "shape": 2}
_DEFAULT_CORRECTIONS = 1


def _failure_kind(exc: CodegenError) -> str:
    """Which sort of wrong this was, so each sort gets its own corrective attempt."""
    if exc.parse_detail:
        return "parse"
    if exc.syntax_errors:
        return "syntax"
    if exc.failed_edit_paths or exc.missing_edit_paths:
        return "anchors"
    if exc.malformed_files:
        return "shape"
    if exc.refusal:
        return "refusal"
    if exc.empty_summary:
        return "empty"
    return "other"


def _syntax_error(rel: str, source: str) -> str:
    """``""`` when ``source`` passes every pre-write check its suffix has, else one line.

    Python is parsed; C# and Razor have their namespace/using directives checked (NSS-1243:
    every defect three runs produced was an illegal directive, and each cost a `dotnet test`
    and a refine pass that edited the wrong file). Other languages pass through.
    """
    return _python_syntax_error(rel, source) or directive_error(rel, source)


def _python_syntax_error(rel: str, source: str) -> str:
    """``""`` when this parses, otherwise one line naming exactly what is wrong.

    Generated Python is checked before it reaches disk. A live run wrote a test file
    ending in a stray ``</content>`` — markup that leaked out of the tool payload into
    the file body — and the only symptom anyone saw was ``rc=2`` from pytest three
    stages later, buried in an importlib traceback. The refine loop spent both of its
    attempts on that and never found the line.

    ``ast.parse`` costs nothing, runs no model, and turns the whole thing into a
    sentence: file, line, and the offending text.
    """
    if not rel.endswith(".py"):
        return ""
    try:
        ast.parse(source)
    except SyntaxError as exc:
        offending = (exc.text or "").strip()
        where = f"{rel}: line {exc.lineno}"
        return f"{where}: {exc.msg}" + (f" — {offending!r}" if offending else "")
    except ValueError as exc:  # e.g. a NUL byte in the payload
        return f"{rel}: not parseable as Python ({exc})"
    return ""


def _named_existing_files(spec: dict[str, Any], root: Path, design: str = "") -> str:
    """Full current content of the existing repo files this ticket is going to change.

    A surgical edit inside a large file (run #27: raise_approval_request in the
    ~300-line activities.py) fails when the model regenerates the whole file
    from memory — it truncates or malforms the JSON, and a full-content rewrite
    would be guard-skipped anyway. Giving it the file's EXACT content lets it
    anchor small ``edits`` against ground truth — the way an engineer opens the
    file before changing it.

    Paths come from the spec **and from the design**, because a spec routinely names
    none. Three consecutive runs on a ticket phrased entirely in behaviour ("`mcp
    contracts` shows the argument's type") opened with the summary *"placeholder —
    need to read the actual file first"*: the design had already named `cli.py` and
    `contract.py`, and codegen was shown neither, because the spec text contained no
    `.py` path to match. The model was describing its situation accurately. It wrote a
    helper it never wired in and never touched the display layer at all — not a
    judgement failure downstream, a generator working blind.
    """
    # Spec first: when a ticket does name its files, that is the sharpest statement of
    # intent there is. The design follows, and fills the common case where it does not.
    seen = _paths_from(spec, design, root)
    blob = " ".join(
        [
            str(spec.get("summary") or ""),
            str(spec.get("description") or ""),
            str(spec.get("scope") or ""),
            str(spec.get("technical_notes") or ""),
            *_str_list(spec.get("acceptance_criteria")),
            *_str_list(spec.get("reproduction")),
        ]
    )
    # The spec's own words are the anchors here: a criterion naming `_type_label` or
    # `mcp contracts` says which part of a large module the ticket is about, which is
    # what decides where the window lands when the file cannot be shown whole.
    anchors = {rel: _spec_anchors(blob) for rel in seen}
    body = _excerpt_files(
        root,
        seen,
        budget=_MAX_CONTEXT_BYTES,
        anchors_by_path=anchors,
        label="current content — edit THIS via the edits form",
    )
    reference = _reference_files(root, design, seen)
    if not body:
        return reference
    return (
        "\n\nEXISTING FILES THE SPEC NAMES — change these with the `edits` form, "
        "anchoring on snippets copied verbatim from the content below. Do NOT "
        "re-emit them as full `content`:\n" + body + reference
    )


def _design_read_paths(design: str, root: Path) -> list[str]:
    """The existing files a rendered design lists to read (``READ_HEADING``), resolved."""
    from orchestrator.sdlc.source_paths import basename_index, named_paths, resolve

    out: list[str] = []
    index: dict[str, list[str]] | None = None
    for rel in named_paths(_design_sections(design, edit=False)):
        if index is None and not (root / rel).is_file():
            index = basename_index(root)  # one walk for every name not found as written, not one each
        resolved = resolve(rel, root, index=index)
        if resolved and resolved not in out:
            out.append(resolved)
    return out


def _reference_files(root: Path, design: str, shown: list[str]) -> str:
    """The files a design lists to read, shown as reference and labelled as not to change (B44)."""
    reads = [r for r in _design_read_paths(design, root) if r not in shown]
    if not reads:
        return ""
    body = _excerpt_files(root, reads, budget=_MAX_CONTEXT_BYTES, label="reference — read only")
    if not body:
        return ""
    return (
        "\n\nREFERENCE FILES — the design lists these to read: reuse what they define, but do NOT "
        "modify them; this ticket's change does not include them:\n" + body
    )


def _spec_text(spec: dict[str, Any]) -> str:
    """Render the spec dict into the prompt's plain-text block."""
    lines: list[str] = []
    for label, key in (
        ("Title", "title"),
        ("Summary", "summary"),
        ("User story", "user_story"),
        ("Technical notes", "technical_notes"),
    ):
        value = str(spec.get(key) or "").strip()
        if value:
            lines.append(f"{label}: {value}")
    criteria = _str_list(spec.get("acceptance_criteria"))
    if criteria:
        lines.append("Acceptance criteria:")
        lines.extend(f"  - {c}" for c in criteria)
    reproduction = _str_list(spec.get("reproduction"))
    if reproduction:
        lines.append("Reproduction from the report (examples, not requirements):")
        lines.extend(f"  - {r}" for r in reproduction)
    return "\n".join(lines) if lines else "(no spec details provided)"


def _read_worktree(root: Path, *, include_tests: bool) -> str:
    """Dump the worktree's ``.py`` files as a labeled block for the prompt.

    Skips ``.git`` and (optionally) ``test_*`` files; caps the total size so a
    big worktree can't blow past the model's context.
    """
    # Skip-don't-break, for the same reason as everywhere else in this module: one big
    # module must not hide every file sorted after it.
    chunks: list[str] = []
    skipped: list[str] = []
    budget = _MAX_CONTEXT_BYTES
    # The graph's walk: never a `.venv/`'s site-packages or gitignored build output in the prompt.
    for file in sorted(repo_files(root, "*.py")):
        if not include_tests and file.name.startswith("test_"):
            continue
        try:
            body = file.read_text(encoding="utf-8")
        except OSError:
            continue
        rel = file.relative_to(root)
        block = f"--- {rel} ---\n{body}\n"
        if len(block) > budget:
            skipped.append(str(rel))
            continue
        budget -= len(block)
        chunks.append(block)
    if skipped:
        chunks.append(f"--- [{len(skipped)} file(s) omitted for size: {', '.join(skipped)}] ---\n")
    return "".join(chunks) if chunks else "(worktree is empty)"


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[-limit:]


def _str_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(v).strip() for v in value if str(v).strip()]


def _loads_json_object(text: str) -> dict[str, Any] | None:
    """Parse a single JSON object, tolerating code fences and surrounding prose.

    ``strict=False`` is load-bearing: coding models routinely emit file
    ``content`` with LITERAL newlines/tabs inside the JSON string rather than
    ``\\n``/``\\t`` escapes, which strict ``json.loads`` rejects as "Invalid
    control character" even though the payload is otherwise complete and
    fenced (run #21: a 10k-char fenced object that wasn't truncated). Lenient
    parsing accepts the control characters verbatim — exactly what we want,
    since they become the file's real bytes.

    A failure logs **why**, with the decoder's message and the text either side of
    the offending offset. The caller used to log only the tail, on the theory that
    "a truncated emission ends mid-string; prose ends with words" — but a payload
    can be complete and well-formed at the tail and still fail on an invalid escape
    thousands of characters earlier, at which point the tail proves only that the
    model finished its sentence. The offset is the fact worth having.
    """
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = stripped.strip("`")
        if stripped.startswith("json"):
            stripped = stripped[4:]
    try:
        loaded = json.loads(stripped, strict=False)
    except json.JSONDecodeError as first:
        merged = _merge_json_documents(stripped)
        if merged is not None:
            return merged
        start, end = stripped.find("{"), stripped.rfind("}")
        if start == -1 or end <= start:
            _log_json_failure(stripped, first)
            return None
        try:
            loaded = json.loads(stripped[start : end + 1], strict=False)
        except json.JSONDecodeError as second:
            _log_json_failure(stripped[start : end + 1], second)
            return None
    return loaded if isinstance(loaded, dict) else None


def _merge_json_documents(text: str) -> dict[str, Any] | None:
    """Several complete ``{"files": [...]}`` objects in a row → one object.

    Observed twice on real runs: the model emits one JSON document per file and concatenates
    them, so the decoder stops at the second with ``Extra data``. Every document is valid and
    every one is a files-object — the intent is not in doubt, and stitching them is free where
    a corrective retry costs another call.

    Deliberately strict: *every* decoded document must be an object carrying a ``files`` list,
    or this returns ``None`` and the caller falls back to retrying. Merging a files-object with
    something else would be guessing at what the model meant.
    """
    decoder = json.JSONDecoder(strict=False)
    documents: list[dict[str, Any]] = []
    index = 0
    while index < len(text):
        while index < len(text) and text[index] in " \t\r\n,":
            index += 1
        if index >= len(text):
            break
        try:
            value, index = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            return None
        if not isinstance(value, dict) or not isinstance(value.get("files"), list):
            return None
        documents.append(value)
    if len(documents) < 2:
        return None
    files: list[Any] = []
    for document in documents:
        files.extend(document["files"])
    summaries = [str(d.get("summary") or "").strip() for d in documents]
    logger.warning("sdlc.codegen.merged_json_documents count=%d files=%d", len(documents), len(files))
    return {"files": files, "summary": " ".join(s for s in summaries if s)}


def _log_json_failure(text: str, exc: json.JSONDecodeError) -> None:
    """Record the decoder's own verdict plus the bytes around the break."""
    window = text[max(0, exc.pos - 90) : exc.pos + 90]
    logger.warning(
        "sdlc.codegen.json_parse_failed msg=%r line=%d col=%d pos=%d/%d near=%r",
        exc.msg,
        exc.lineno,
        exc.colno,
        exc.pos,
        len(text),
        window,
    )


__all__ = [
    "CodeChange",
    "CodePlan",
    "CodegenAdapter",
    "CodegenError",
    "CodegenGrounder",
    "LLMCodegenAdapter",
    "StubCodegenAdapter",
    "resolve_codegen_model",
]
