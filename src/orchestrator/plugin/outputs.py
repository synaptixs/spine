"""What each tool returns, as a type a host can read before it calls.

Every tool returns a plain ``dict``; that does not change here. What changes is that the
server advertises an **output schema** per tool, derived from these ``TypedDict``s, so a host
knows the fields — ``found``, ``matches[].where``, ``uncovered_elsewhere`` — without parsing
markdown or guessing. The SDK builds the schema from the type and validates a result
against it.

**Two properties the types are built around.**

- *No key is required.* Every tool has an error path (``{"error": …, "hint": …}``) and most
  have several shapes (found / not found; single-repo / multi-repo). ``total=False`` lets one
  type describe them all, and the shared :class:`Failure` keys sit on every type.
- *An undeclared key would be dropped silently.* Pydantic validates a ``TypedDict`` by
  keeping the declared keys and discarding the rest — the text copy of the result keeps
  them, the structured copy does not. So the types carry ``extra="allow"`` (nothing is
  lost at runtime even if a key is missing here), and ``tests/plugin/conftest.py`` wraps
  every tool during the test run and fails on any returned key the type does not declare —
  the drift guard. Adding a key to a tool means adding it here, on one screen.

Open shapes — a run's Temporal status, the engine's design dict — stay ``dict[str, Any]``:
typing them would mean re-declaring another module's contract here and letting the two
drift.

*A wrong type is a crash, not a dropped key.* The SDK validates every result against its
type, and a value it refuses reaches the host as "Error executing tool" with nothing else.
``sdlc_plan`` declared its build document — markdown — a dict, and failed every MCP call
from 3.32.0 to 3.64.0 (B112) while its tests passed, because they called it directly. So the
drift guard also runs that validation on every result the tests produce, and the audit
records a result its type refuses as ``error`` (B113).
"""

from __future__ import annotations

from typing import Any, TypedDict

from pydantic import ConfigDict, with_config

#: Every type carries this so an undeclared-but-present key survives into the structured
#: result; the drift guard, not the runtime, is what keeps the declarations honest.
_OPEN = ConfigDict(extra="allow")


@with_config(_OPEN)
class WalkHealthOut(TypedDict, total=False):
    """What the walk behind a graph answer could not read (D9; B107, B108, B125) — present only then.

    ``unreadable`` names up to 20 folders that could not be listed (``unreadable_count`` is the
    total, ``partial`` is set), ``unreadable_files`` up to 20 files that could not be read
    (``unreadable_files_count``, ``partial`` set too; B153), ``missing_grammars`` counts files per
    install extra no front-end read, ``gitignore_off`` says why git could not filter build output.
    ``repos`` holds one such block per repository on a multi-repo (``repos=``) answer.
    """

    unreadable: list[str]
    unreadable_count: int
    unreadable_files: list[str]
    unreadable_files_count: int
    partial: bool
    missing_grammars: dict[str, int]
    gitignore_off: str
    repos: dict[str, Any]


@with_config(_OPEN)
class Failure(TypedDict, total=False):
    """The keys any tool may return instead of a result — and ``walk_health``, which any graph
    answer may carry beside its result when the graph is partial or thin."""

    error: str
    hint: str
    registry: str  # registry_* tools: which base URL did not answer
    code: int  # sdlc_complete / sdlc_remediate: the engine's exit code
    step: str  # sdlc_address_review: which checkout step failed
    needs: str  # scope guard: the scope the token lacked
    has: list[str]  # scope guard: the scopes the token has
    allowed: list[str]  # repository allow-list: the repositories this shared server serves
    valid_fields: list[str]  # sdlc_plan / design_change: the spec's valid fields
    walk_health: WalkHealthOut  # any graph tool: what its walk could not read (D9)


@with_config(_OPEN)
class Standing(TypedDict, total=False):
    repos: list[str]
    reproducible: bool
    untrusted: list[str]


@with_config(_OPEN)
class ReposNote(TypedDict, total=False):
    config: str
    declares: list[str]
    note: str


# ---- doctor ---------------------------------------------------------------------------


@with_config(_OPEN)
class Check(TypedDict, total=False):
    name: str
    passed: bool
    detail: str


@with_config(_OPEN)
class ServerIdentity(TypedDict, total=False):
    package: str
    version: str | None
    python: str
    interpreter: str
    mcp_sdk: str | None
    extras: dict[str, bool]


@with_config(_OPEN)
class LevelReport(TypedDict, total=False):
    name: str
    tools: int
    of: int
    hint: str


@with_config(_OPEN)
class DoctorOut(Failure, total=False):
    all_passed: bool
    server: ServerIdentity
    level: LevelReport
    checks: list[Check]


# ---- intake -----------------------------------------------------------------------------


@with_config(_OPEN)
class IntentSummary(TypedDict, total=False):
    id: str
    title: str


@with_config(_OPEN)
class IngestPreviewOut(Failure, total=False):
    documents: int
    intent_count: int
    intents: list[IntentSummary]
    gap_count: int
    blocked: bool


# ---- codegen --------------------------------------------------------------------------


@with_config(_OPEN)
class SdlcFeatureOut(Failure, total=False):
    passed: bool
    intent_id: str
    issue_key: str
    branch: str
    files: list[str]
    iterations: int
    grounding_chars: int
    live: bool
    pr_url: str | None


@with_config(_OPEN)
class PkgGroundingOut(Failure, total=False):
    chars: int
    context: str
    summary: dict[str, Any]
    title: str


@with_config(_OPEN)
class ReadMemoryBankOut(Failure, total=False):
    exists: bool
    dir: str
    sections: list[str]
    index: str
    section: str
    content: str | None


# ---- comprehension --------------------------------------------------------------------


@with_config(_OPEN)
class Hotspot(TypedDict, total=False):
    function: str
    call_sites: int


@with_config(_OPEN)
class UntestedArea(TypedDict, total=False):
    area: str
    types: int


@with_config(_OPEN)
class Coverage(TypedDict, total=False):
    tested_areas: int
    total_areas: int
    largest_untested: list[UntestedArea]


@with_config(_OPEN)
class Recommendation(TypedDict, total=False):
    priority: str
    action: str


@with_config(_OPEN)
class MapRepoOut(Failure, total=False):
    languages: list[str]
    counts: dict[str, int]
    areas: int
    files: int
    has_call_graph: bool
    call_hotspots: list[Hotspot]
    coverage: Coverage
    recommendations: list[Recommendation]
    markdown: str
    multi_repo_available: ReposNote


@with_config(_OPEN)
class CallSite(TypedDict, total=False):
    id: str
    at: str


@with_config(_OPEN)
class InterfaceCallSite(TypedDict, total=False):
    """A caller of a member this symbol implements — it *may* reach this implementation."""

    id: str
    at: str
    via: str


@with_config(_OPEN)
class InterfaceCaller(TypedDict, total=False):
    id: str
    via: str


@with_config(_OPEN)
class Touched(TypedDict, total=False):
    id: str
    where: str | None


@with_config(_OPEN)
class CrossRepoReach(TypedDict, total=False):
    id: str
    repo: str
    hops: int
    where: str | None


@with_config(_OPEN)
class DocRef(TypedDict, total=False):
    doc: str
    via: str  # symbol | class | module — what the page names
    origin: str  # "repo" — the repository's own docs; "mcp:<server>" — pulled by `mcp ingest-docs`
    where: str | None
    source: str  # external only: the repos.yaml `docs:` source name
    title: str  # external only: the page or issue title
    url: str  # external only: where the page lives
    source_path: str  # a RAG chunk: the path or uri its server's metadata names
    # a repository doc an external source holds verbatim — or, a RAG source, indexes from this
    # very file — as "mcp:<server>/<source>"
    also_in: list[str]


@with_config(_OPEN)
class ExternalDocStanding(TypedDict, total=False):
    """How far to trust one external doc source's cached pages (SSPN-80, D17/D21)."""

    repo: str
    source: str
    server: str
    status: str  # ok | failed | never_pulled
    pulled_at: str | None
    age_days: float | None
    stale: bool  # older than seven days
    error: str  # failed: why, and the date of the data still shown
    note: str
    pages: int
    sections: int
    bound_sections: int
    collapsed_into_repo_docs: int  # identical to a repository doc section, listed there as also_in
    strategy: str  # a rag source: "enumerate" (walked the corpus) or "query" (one query per symbol)
    pull_bound: str  # what the pull covered: "N of M", "queried N of M symbols (cap reached) → K chunk(s)"


@with_config(_OPEN)
class UnresolvedSite(TypedDict):
    caller: str
    at: str  # "file:line"
    receiver: str  # the receiver's source text — the evidence for judging whether this is a real caller


@with_config(_OPEN)
class UnresolvedCalls(TypedDict):
    """Calls to a same-named function the graph could not bind to a receiver type (B62). A hint to
    look, never part of ``caller_count``: the name may be a ``str.find`` somewhere else."""

    # Every recorded call SITE with this name in this repository's function bodies — exact even when
    # ``sites`` is clipped. Module-level and class-body code is not scanned.
    count: int
    shown: int  # len(sites)
    declared: int  # how many functions in the graph share the name
    sites: list[UnresolvedSite]


@with_config(_OPEN)
class BlastMatch(TypedDict, total=False):
    id: str
    kind: str
    where: str | None
    caller_count: int
    callers: list[CallSite]
    interface_caller_count: int
    interface_callers: list[InterfaceCallSite]
    instantiated_via_type_count: int
    instantiated_via_type: list[CallSite]
    touch_count: int
    touches: list[Touched]
    doc_count: int
    docs: list[DocRef]
    related_doc_count: int
    external_retrieved_count: int  # chunks a query-driven rag pull got back for this symbol's query
    external_unverified_count: int  # … of which the binder ties none to this symbol: counted, not listed
    cross_repo_count: int
    cross_repo: list[CrossRepoReach]
    unresolved_calls: UnresolvedCalls | None  # None: not tracked for this language / not available
    unresolved_calls_note: str  # why it is None


@with_config(_OPEN)
class BlastRadiusOut(Failure, total=False):
    symbol: str
    found: bool
    matches: list[BlastMatch]
    match_count: int  # every symbol the name resolved to, before the cap (B52)
    truncated: bool  # match_count > len(matches): the rest were counted, not shown
    markdown: str
    docs_unavailable: str  # docs could not be linked; the code answer above still stands
    external_docs: list[ExternalDocStanding]
    standing: Standing
    multi_repo_available: ReposNote


@with_config(_OPEN)
class FileSymbol(TypedDict, total=False):
    id: str
    name: str
    kind: str
    line: int | None
    caller_count: int  # callers the graph can type: a floor
    interface_caller_count: int
    instantiated_via_type_count: int
    target_covered: bool
    untested_in_reach: int  # production symbols in its blast radius no test reaches
    untested_truncated: bool  # the reach was clipped: the count above is a floor
    unresolved_calls: UnresolvedCalls | None  # None: not tracked for this language / not available
    unresolved_calls_note: str


@with_config(_OPEN)
class FileInsightsOut(Failure, total=False):
    file: str
    found: bool
    symbol_count: int  # every function and class the file declares
    shown: int
    truncated: bool  # symbol_count > shown: the rest were counted, not listed
    symbols: list[FileSymbol]
    note: str
    multi_repo_available: ReposNote


@with_config(_OPEN)
class SymbolMatch(TypedDict, total=False):
    id: str
    kind: str
    name: str
    language: str
    where: str | None
    called_by_count: int  # each list below is clipped (15; contains 25): the count is the total (B59)
    called_by: list[str]
    called_through_interface_count: int
    called_through_interface: list[InterfaceCaller]
    instantiated_via_type_count: int
    instantiated_via_type: list[str]
    calls_count: int
    calls: list[str]
    contains_count: int
    contains: list[str]
    doc_count: int
    docs: list[DocRef]
    related_doc_count: int
    external_retrieved_count: int  # as BlastMatch
    external_unverified_count: int
    repo: str
    cross_repo_count: int
    cross_repo: list[CrossRepoReach]
    unresolved_calls: UnresolvedCalls | None  # None: not tracked for this language / not available
    unresolved_calls_note: str  # why it is None


@with_config(_OPEN)
class ExplainSymbolOut(Failure, total=False):
    symbol: str
    found: bool
    matches: list[SymbolMatch]
    match_count: int  # every symbol the name resolved to, before the cap (B52)
    truncated: bool  # match_count > len(matches): the rest were counted, not shown
    docs_unavailable: str  # docs could not be linked; the code answer above still stands
    external_docs: list[ExternalDocStanding]
    standing: Standing
    multi_repo_available: ReposNote


@with_config(_OPEN)
class Landing(TypedDict, total=False):
    name: str
    kind: str
    where: str | None
    module: str
    callers: int
    repo: str
    # A count here, where `blast_radius` returns a list under the same key.
    cross_repo: int
    # The evidence a hit rests on. `weak` means every word it shares with the query, taken
    # together, also names symbols in other files — a reason to look, not a file to edit.
    score: float
    matched: list[str]
    weak: bool


@with_config(_OPEN)
class InvestigateOut(Failure, total=False):
    title: str
    landing: list[Landing]
    areas: list[str]
    has_knowledge: bool
    knowledge: dict[str, Any]
    markdown: str
    standing: Standing
    multi_repo_available: ReposNote


@with_config(_OPEN)
class SearchGraphOut(Failure, total=False):
    query: str
    # Which ranking legs ran ("name", "content", "meaning", "graph"); "meaning" only with the semantic extra.
    legs_used: list[str]
    # The embedding model the meaning leg ranked with ("repo@revision"), or None when it did not run (D17).
    model: str | None
    # Each symbol: id, name, kind, where, legs (leg -> 1-based rank), found_by, weak.
    symbols: list[dict[str, Any]]
    files: list[str]
    docs: list[dict[str, Any]]
    doc_count: int
    truncated: bool


@with_config(_OPEN)
class PkgJoinsOut(Failure, total=False):
    mode: str
    config: str
    candidates: list[dict[str, Any]]
    declared: int  # how many joins the config declares; 0 with a `note` when it has no block
    already_declared: list[dict[str, Any]]
    joined: int
    unjoined: list[dict[str, Any]]
    per_join: list[dict[str, Any]]
    examined: int
    recall: float | None
    note: str
    markdown: str
    standing: Standing


@with_config(_OPEN)
class Fault(TypedDict, total=False):
    func: str
    where: str
    id: str


@with_config(_OPEN)
class TraceFrame(TypedDict, total=False):
    func: str
    trace_at: str
    resolved: bool
    id: str
    where: str
    repo: str
    candidates: list[str]


@with_config(_OPEN)
class AmbiguousFrame(TypedDict, total=False):
    trace_at: str
    resolved: str
    also: list[str]


@with_config(_OPEN)
class LocalizeOut(Failure, total=False):
    exception: str
    grounded: bool
    fault: Fault | None
    frames: list[TraceFrame]
    callers: list[str]
    ambiguous_frames: list[AmbiguousFrame]
    markdown: str
    standing: Standing
    multi_repo_available: ReposNote


@with_config(_OPEN)
class Uncovered(TypedDict, total=False):
    name: str
    where: str
    repo: str
    command: str  # in `dispatch_reached` only: the CLI endpoint a test runs, e.g. "CLI sdlc plan"


@with_config(_OPEN)
class Candidate(TypedDict, total=False):
    """One symbol an ambiguous name matched: its node id and where it is defined."""

    id: str
    where: str


@with_config(_OPEN)
class RegressionGapsOut(Failure, total=False):
    """``ambiguous`` (with ``match_count`` and up to 7 ``candidates``, ``truncated`` when there were
    more) answers a bare name several symbols share: no coverage numbers, which would be for a symbol
    the caller did not name (B140). Pass a full node id or ``Class.name`` instead.

    ``dispatch_reached`` (B130) lists what a test runs through a CLI command — ``CliRunner().invoke``
    of a typer/click app — and so is neither covered nor a gap: it is not in ``uncovered``.
    ``target_dispatch_reached`` says the same of the target, with up to 20 ``dispatch_tests``
    (``dispatch_tests_count`` is the total)."""

    target: str
    found: bool
    ambiguous: bool
    match_count: int
    candidates: list[Candidate]
    target_covered: bool
    call_graph_available: bool
    impacted_count: int
    uncovered: list[Uncovered]
    covering_tests: list[str]
    target_dispatch_reached: bool
    dispatch_tests: list[str]
    dispatch_tests_count: int
    dispatch_reached: list[Uncovered]
    truncated: bool
    target_repo: str
    uncovered_elsewhere: list[Uncovered]
    markdown: str
    standing: Standing
    multi_repo_available: ReposNote


@with_config(_OPEN)
class HypothesisOut(TypedDict, total=False):
    claim: str
    evidence: list[str]
    confidence: str


@with_config(_OPEN)
class RootCauseOut(Failure, total=False):
    problem: str
    exception: str
    fault_site: str
    hypotheses: list[HypothesisOut]
    regression_surface: list[str]
    fix_approach: str
    used_llm: bool
    # With `use_llm` only (B169): what the model calls cost, and whether part of it is an estimate.
    spent_usd: float
    spent_estimated: bool
    markdown: str
    multi_repo_available: ReposNote


@with_config(_OPEN)
class DocMatch(TypedDict, total=False):
    id: str
    kind: str
    where: str | None
    docs: list[str]
    external: list[DocRef]  # docs pulled over MCP that name it (origin "mcp:<server>")
    also_in: dict[str, list[str]]  # repository doc → the external sources holding it verbatim
    external_retrieved_count: int  # as BlastMatch
    external_unverified_count: int


@with_config(_OPEN)
class Drift(TypedDict, total=False):
    claim: str
    doc: str


@with_config(_OPEN)
class DocsForOut(Failure, total=False):
    repo: str
    symbol: str | None
    found: bool
    matches: list[DocMatch]
    match_count: int  # every symbol the name resolved to, before the cap (B52)
    truncated: bool  # match_count > len(matches): the rest were counted, not shown
    docs: int
    note: str
    documented_symbols: int
    coverable_symbols: int
    coverage_pct: int
    drift_total: int
    drift_top: list[Drift]
    external_doc_count: int  # external doc sections admitted — never part of `docs`
    external_documented_symbols: int
    external_drift: int  # enumerated external sources only — never part of `drift_total`
    external_drift_top: list[Drift]
    external_docs: list[ExternalDocStanding]
    reproducible: bool
    repos: dict[str, Any]  # the per-repository fan-out: each value is a DocsForOut
    standing: Standing
    markdown: str
    multi_repo_available: ReposNote


# ---- plan and decide ------------------------------------------------------------------


@with_config(_OPEN)
class SdlcPlanOut(Failure, total=False):
    intent_id: str
    document: str  # the build document, as markdown
    path: str
    superseded: str
    # From a `source` (SSPN-279): whether its spec was reused, what deriving it spent, and the intents
    # when it holds several and none was named (then nothing is planned).
    source: str
    cached: bool
    spent_usd: float
    spent_estimated: bool
    warnings: list[str]
    intents: list[dict[str, str]]
    next: str
    checkout: str  # the checkout whose `.env` was read (SSPN-404)
    source_site: str  # the host a jira:// or confluence:// source is read from; "" otherwise


@with_config(_OPEN)
class SdlcApproveOut(Failure, total=False):
    intent_id: str
    decision: str
    decided_by: str
    decided_at: str
    path: str
    expected_digest: str  # a refusal: the digest the caller read…
    digest: str  # …and the plan's digest now


class PlanListed(TypedDict):
    intent_id: str
    state: str  # none | approved | rejected | stale
    decided_by: str


class PlanDecision(TypedDict):
    decision: str
    decided_by: str
    decided_at: str
    note: str
    digest: str


@with_config(_OPEN)
class SdlcPlanDocumentOut(Failure, total=False):
    intent_id: str
    document: str  # the build document, as markdown
    digest: str  # what an approval binds to; `sdlc_approve(expected_digest=)`
    derived_at: str  # the commit the document was derived at, `<sha>-dirty` from a dirty tree
    derived_now: str  # the checkout's commit now, by the same rule
    # Same clean commit. False when the stamps differ (the build gate will refuse the approval) or when
    # either is dirty (the plan is not reproducible from a commit; the build clones committed history).
    fresh: bool
    state: str  # none | approved | rejected | stale
    approval: PlanDecision | None
    can_approve: bool
    reason: str
    plans: list[PlanListed]  # without an intent_id
    count: int
    truncated: bool


@with_config(_OPEN)
class SdlcBuildOut(Failure, total=False):
    run_id: str
    status: str  # running | abandoned
    pid: int
    branch_from: str  # the checkout's branch the build starts from
    artifacts_dir: str
    log: str  # the detached run's output
    branch: str  # cancel, discard: kept
    worktree: str  # cancel, discard: kept
    state: str  # a refused start: the plan's state (none | stale | rejected)


@with_config(_OPEN)
class BuildTestRun(TypedDict, total=False):
    n: int  # the test run's number, as `[run_tests #n]` in the log
    k: int  # 1, or the `.<k>` of a later file with the same `n` (a resumed run counts from 1 again)
    path: str  # `run-tests-<n>[.<k>].txt` in the run's artifacts
    bytes: int


@with_config(_OPEN)
class BuildRow(TypedDict, total=False):
    run_id: str
    intent_id: str
    status: str  # running | parked | done | failed | abandoned
    phase: str
    alive: bool
    spent_usd: float
    started_at: float
    heartbeat_at: float
    branch: str
    worktree: str
    parked_reason: str
    approval_id: str
    from_editor: bool  # started by sdlc_build: only these resume from an editor


@with_config(_OPEN)
class BuildStage(TypedDict, total=False):
    stage: str
    status: str
    detail: str
    at: str


@with_config(_OPEN)
class BuildWaitingOn(TypedDict, total=False):
    approval_id: str
    kind: str  # review | validity | design | budget | own_tests
    title: str
    reason: str
    digest: str  # pass as `sdlc_build_decide(expected_digest=)`
    raised_at: float


@with_config(_OPEN)
class SdlcBuildsOut(Failure, total=False):
    runs: list[BuildRow]
    count: int
    truncated: bool
    not_shown: int  # other repositories' runs, and records that name no checkout
    run: BuildRow
    stages: list[BuildStage]
    waiting_on: BuildWaitingOn | None
    diff: str  # a review park's diff, bounded
    diff_bytes: int
    diff_truncated: bool
    artifacts_dir: str  # where the run's logs are (SSPN-407)
    test_runs: list[BuildTestRun]  # each test run's kept output, in run order: the latest, bounded
    test_runs_count: int  # every kept test run, listed or not
    test_runs_truncated: bool


@with_config(_OPEN)
class SdlcBuildDecideOut(Failure, total=False):
    run_id: str
    approval_id: str
    decision: str
    decided_by: str
    note: str
    status: str  # the run's, after the decision: a rejected park whose process is gone is abandoned
    next: str
    digest: str  # a refused decision: what the approval is bound to
    expected_digest: str


@with_config(_OPEN)
class RequirementsCheckOut(Failure, total=False):
    change: str
    passes: bool
    open_items: list[dict[str, Any]]
    questions: dict[str, list[str]]
    orphaned_resolutions: list[str]
    code_check: dict[str, Any] | None
    notes: list[str]


@with_config(_OPEN)
class RequirementsAnswerOut(Failure, total=False):
    change: str
    recorded: list[dict[str, Any]]
    passes: bool
    unresolved: list[str]


@with_config(_OPEN)
class RequirementsOptionsOut(Failure, total=False):
    change: str
    grounding: str
    options_present: bool
    problems: list[str]
    options: list[dict[str, Any]]
    recommendation: dict[str, Any] | None
    question: str
    next: str
    docs: dict[str, Any]
    generation: dict[str, Any] | None
    markdown: str


@with_config(_OPEN)
class RequirementsFrameOut(Failure, total=False):
    root: str
    framing: str
    written: list[str]
    drafted: list[str]
    already_drafted: list[str]
    next: str
    not_ready: bool


@with_config(_OPEN)
class RequirementsGenerateCapabilitiesOut(Failure, total=False):
    root: str
    framing: str
    status: str
    capabilities: list[str]
    cost_usd: float
    estimate_usd: float | None
    problems: list[str]
    refusal: str | None
    approve_usd: float
    next: str
    not_ready: bool


# ---- the run ----------------------------------------------------------------------------


@with_config(_OPEN)
class SdlcStartRunOut(Failure, total=False):
    sdlc_id: str
    workflow_id: str
    task_queue: str
    gates: dict[str, str]
    status: str


@with_config(_OPEN)
class SdlcRunStatusOut(Failure, total=False):
    sdlc_id: str
    status: str
    awaiting_gate: str | None
    gate_title: str | None
    gate_description: str | None


@with_config(_OPEN)
class SdlcDecideGateOut(Failure, total=False):
    sdlc_id: str
    gate: str
    approval_id: str
    action: str
    state: str
    status: str


@with_config(_OPEN)
class SdlcRunResultOut(Failure, total=False):
    sdlc_id: str
    status: str
    result: dict[str, Any] | None


# ---- the back half ----------------------------------------------------------------------


@with_config(_OPEN)
class BankCheck(TypedDict, total=False):
    ok: bool
    absent: bool
    bank_dir: str
    missing: list[str]
    stale: list[str]
    orphaned: list[str]
    commit: str | None
    dirty: bool
    # One line from a check; the graph's counts (`nodes`, `edges_*`, …) from a build.
    summary: str | dict[str, Any]


@with_config(_OPEN)
class UnderstandRepoOut(BankCheck, Failure, total=False):
    dir: str
    greenfield: bool
    entry_pages: list[str]
    files_written: int
    profile: dict[str, Any]
    markdown: str


@with_config(_OPEN)
class ProfileRepoOut(Failure, total=False):
    languages: list[str]
    framework: str | None
    has_db: bool
    has_migrations: bool
    test_runner: str | None
    task_type: str
    markdown: str


@with_config(_OPEN)
class DesignChangeOut(Failure, total=False):
    title: str
    design: dict[str, Any]
    unverified_references: list[str]
    used_llm: bool
    # With `use_llm` only (SSPN-442): whether the model's design was used, and why not when it fell back.
    model_design_outcome: str
    model_design_error: str
    # With `use_llm` only (B169), as `root_cause` gives them.
    spent_usd: float
    spent_estimated: bool
    markdown: str


@with_config(_OPEN)
class GateScoreOut(TypedDict, total=False):
    accuracy: float
    cases: int
    false_refusals: int
    missed_refusals: int


@with_config(_OPEN)
class RunMetricsOut(TypedDict, total=False):
    runs: int
    completed: int
    parked: int
    failed: int
    completion_rate: float
    intervention_rate: float
    mean_cost_usd: float


@with_config(_OPEN)
class SdlcBaselineOut(Failure, total=False):
    gate: GateScoreOut
    runs: RunMetricsOut
    markdown: str


@with_config(_OPEN)
class SdlcAddressReviewOut(Failure, total=False):
    pr: str
    branch: str
    comments: int
    addressed: bool
    green: bool
    refines: int
    detail: str
    # SSPN-121/D28: this loop never re-verifies a required-behavior manifest (it only
    # re-runs tests + preflight) -- a documented, standing fact on every ReviewResponse,
    # not a blank field, so MCP callers see it too.
    required_behavior_note: str


@with_config(_OPEN)
class SdlcCompleteOut(Failure, total=False):
    issue: str
    pr: str
    merged: bool
    status: str
    backlog_done: bool


@with_config(_OPEN)
class RemediationOutcome(TypedDict, total=False):
    entity: str
    title: str
    ok: bool
    detail: str
    result: str | None


@with_config(_OPEN)
class SdlcRemediateOut(Failure, total=False):
    live: bool
    tasks: int
    ok: int
    outcomes: list[RemediationOutcome]
    markdown: str


@with_config(_OPEN)
class Finding(TypedDict, total=False):
    title: str
    file: str
    line: int
    severity: str
    detail: str


@with_config(_OPEN)
class AuditRepoOut(Failure, total=False):
    summary: str
    findings: list[Finding]
    unresolved: list[Finding]
    steps: int
    stopped_reason: str
    markdown: str


# ---- operate ------------------------------------------------------------------------------


@with_config(_OPEN)
class RegistryRunsOut(Failure, total=False):
    count: int
    items: list[dict[str, Any]]  # the registry's RunSummary rows
    markdown: str


@with_config(_OPEN)
class RegistryApprovalsOut(Failure, total=False):
    count: int
    items: list[dict[str, Any]]  # the registry's ApprovalRequest rows
    markdown: str


@with_config(_OPEN)
class RegistryDecideOut(Failure, total=False):
    approval_id: str
    action: str
    approval: dict[str, Any]


@with_config(_OPEN)
class Truncation(TypedDict, total=False):
    audit: int
    tool_invocations: int


@with_config(_OPEN)
class RegistryTraceOut(Failure, total=False):
    sdlc_id: str
    task_id: str
    verifier_outcome: str | None
    workflow_pattern: str | None
    replan_count: int
    replan_budget: int
    audit: list[dict[str, Any]]
    tool_invocations: list[dict[str, Any]]
    truncated: Truncation
    markdown: str


#: The type each registered tool returns, by name. Total by construction: registration
#: refuses a tool it does not list, the way ``_TIER`` does for tiers.
OUTPUTS: dict[str, type] = {
    "doctor": DoctorOut,
    "ingest_preview": IngestPreviewOut,
    "sdlc_feature": SdlcFeatureOut,
    "pkg_grounding": PkgGroundingOut,
    "read_memory_bank": ReadMemoryBankOut,
    "map_repo": MapRepoOut,
    "blast_radius": BlastRadiusOut,
    "file_insights": FileInsightsOut,
    "explain_symbol": ExplainSymbolOut,
    "investigate": InvestigateOut,
    "search_graph": SearchGraphOut,
    "pkg_joins": PkgJoinsOut,
    "localize": LocalizeOut,
    "regression_gaps": RegressionGapsOut,
    "root_cause": RootCauseOut,
    "sdlc_plan": SdlcPlanOut,
    "sdlc_approve": SdlcApproveOut,
    "sdlc_plan_document": SdlcPlanDocumentOut,
    "docs_for": DocsForOut,
    "requirements_check": RequirementsCheckOut,
    "requirements_answer": RequirementsAnswerOut,
    "requirements_options": RequirementsOptionsOut,
    "requirements_generate_options": RequirementsOptionsOut,
    "requirements_frame": RequirementsFrameOut,
    "requirements_generate_capabilities": RequirementsGenerateCapabilitiesOut,
    "sdlc_build": SdlcBuildOut,
    "sdlc_builds": SdlcBuildsOut,
    "sdlc_build_decide": SdlcBuildDecideOut,
    "sdlc_start_run": SdlcStartRunOut,
    "sdlc_run_status": SdlcRunStatusOut,
    "sdlc_decide_gate": SdlcDecideGateOut,
    "sdlc_run_result": SdlcRunResultOut,
    "understand_repo": UnderstandRepoOut,
    "profile_repo": ProfileRepoOut,
    "design_change": DesignChangeOut,
    "sdlc_baseline": SdlcBaselineOut,
    "sdlc_address_review": SdlcAddressReviewOut,
    "sdlc_complete": SdlcCompleteOut,
    "sdlc_remediate": SdlcRemediateOut,
    "audit_repo": AuditRepoOut,
    "registry_runs": RegistryRunsOut,
    "registry_approvals": RegistryApprovalsOut,
    "registry_decide": RegistryDecideOut,
    "registry_trace": RegistryTraceOut,
}


def undeclared_keys(value: Any, declared: type, path: str = "") -> list[str]:
    """Every key in ``value`` (a tool result) that ``declared`` (its TypedDict) does not
    name, recursing into declared nested TypedDicts and lists of them. The drift guard."""
    import typing

    if not isinstance(value, dict):
        return []
    try:
        hints = typing.get_type_hints(declared)
    except Exception:  # pragma: no cover - a hint we cannot resolve is not a drift
        return []
    out: list[str] = []
    for key, item in value.items():
        here = f"{path}.{key}" if path else key
        if key not in hints:
            out.append(here)
            continue
        out.extend(_undeclared_in(item, hints[key], here))
    return out


def _undeclared_in(item: Any, hint: Any, path: str) -> list[str]:
    import typing

    origin = typing.get_origin(hint)
    if origin is None and isinstance(hint, type) and hasattr(hint, "__required_keys__"):
        return undeclared_keys(item, hint, path)
    if origin in (list, tuple) and isinstance(item, list):
        (inner,) = typing.get_args(hint)[:1] or (Any,)
        return [k for i, el in enumerate(item) for k in _undeclared_in(el, inner, f"{path}[{i}]")]
    if origin is typing.Union or str(origin) == "types.UnionType":
        for arg in typing.get_args(hint):
            if isinstance(arg, type) and hasattr(arg, "__required_keys__"):
                return undeclared_keys(item, arg, path)
    return []


__all__ = ["OUTPUTS", "Failure", "Standing", "undeclared_keys"]
