# Using Spine from an agent

Spine exposes the same MCP tools to Claude Code, Codex, and other MCP hosts: understand
a repository, plan a change, generate and test code, and open a pull request when authorized.
The host-specific installation and configuration are in sections 3 and 4; the workflow is shared.

New to Spine? Start with the [worked example](EXAMPLE.md). The [user guide](USER_GUIDE.md)
covers the everyday CLI workflow.

## Contents

1. [How it fits together](#1-how-it-fits-together)
2. [Prerequisites](#2-prerequisites)
3. [Install](#3-install)
4. [Credentials](#4-credentials)
5. [Verify the connection](#5-verify-the-connection)
6. [The tools Spine exposes](#6-the-tools-spine-exposes)
7. [Walkthrough — greenfield](#7-walkthrough--greenfield)
8. [Walkthrough — brownfield](#8-walkthrough--brownfield)
9. [Safe vs. live (the write gate)](#9-safe-vs-live-the-write-gate)
10. [Language support & toolchains](#10-language-support--toolchains)
11. [Troubleshooting](#11-troubleshooting)
12. [Updating & uninstalling](#12-updating--uninstalling)

## 1. How it fits together

Your host talks to Spine over MCP (Model Context Protocol). It launches the local
`orchestrator-mcp` server as a subprocess and calls its capabilities as tools. Each tool
runs the real engine: PKG grounding, codegen, tests and refinement. Generated changes land
in a scratch workspace before you choose to push.

Use either a packaged plugin, which bundles the MCP server configuration, or a raw MCP
entry for direct control over its command, environment and paths. Both expose the same tools.

## 2. Prerequisites

- An MCP host installed; host-specific notes are in [Install](#3-install).
- [uv](https://docs.astral.sh/uv/), which fetches a suitable Python itself. For an installed engine instead, Python 3.12+ and the [Spine prerequisites](SETUP.md).
- A model provider key or local Ollama endpoint for generation. Read-only comprehension
  and deterministic planning work without a model key.
- Language build tools only when building/testing generated code: see [toolchains](#10-language-support--toolchains).
- GitHub access for live PRs; tracker credentials when creating real tickets.

## 3. Install

One step per app, with nothing to install first. Every recipe below starts the server with
[`uvx`](https://docs.astral.sh/uv/) (install uv once: `brew install uv`, or
`curl -LsSf https://astral.sh/uv/install.sh | sh`), and they all run the same line:

```bash
uvx --python '>=3.12' --from 'synaptixs-spine[mcp,docs,c,cpp,csharp,go,java,kotlin,perl,php,ruby,sql,typescript]@latest' orchestrator-mcp
```

- **`--python '>=3.12'` matters.** Spine needs Python 3.12 or newer, and `uvx` otherwise uses the
  first interpreter it finds: on a machine whose default is 3.11 the line failed to resolve the
  package (some uv versions name the Python version in the error, some do not). With it, uv finds a 3.12+ or
  downloads one.
- **`@latest` matters.** Without it, `uvx` reuses any copy of Spine an
  earlier `uv tool install` left behind, and serves that old version with no warning.
  With it, each start checks PyPI (about 2 s warm; it still starts offline from the cache).
- **The extras are every language that ships prebuilt wheels**, plus the server and doc
  ingestion: no compiler needed. `[mcp]` alone maps only Python; a Java or Go repository
  would map to zero nodes. Rust is left out because its grammar builds from source: add
  `,rust` to the list if you have a working C compiler. `[all]` includes Rust, so it fails
  to install where the compiler or SDK is broken.
- **The first start downloads everything** (about 9 s and 750 MB on a fresh Mac); later
  starts take about 2 s. If a host gives up on the first start, run the line once in a
  terminal to warm the cache, then reconnect.
- **On macOS, a repository under Desktop, Documents or Downloads** needs the host app to
  have access to that folder (System Settings → Privacy & Security → Files and Folders);
  the server inherits the app's access. Without it `map_repo` reports
  `PermissionError: Operation not permitted`.
- **How much of Spine the host sees** is the [adoption level](#adoption-levels--how-much-of-spine-a-host-sees):
  `pkg` by default (comprehension only). Append `--level plan` or `--level build` to the
  line, or set `ORCHESTRATOR_MCP_LEVEL`, to switch on more.
- **Installed as a plugin?** The Claude Code and Codex plugins run this exact line from
  their own manifest, which you cannot edit. To add Rust, pick a level, pin a version or use
  an installed engine, remove the plugin and add Spine with your app's recipe below: the
  same server, with a line you own. A plugin also picks up each new release at its next start.

**Pinned variant.** To hold every machine on one release, replace `@latest` with an exact
version, e.g. `'synaptixs-spine[mcp,docs,c,cpp,csharp,go,java,kotlin,perl,php,ruby,sql,typescript]==3.75.0'`. Or install first and point the host at the console script:
`uv tool install --python '>=3.12' 'synaptixs-spine[mcp,docs,c,cpp,csharp,go,java,kotlin,perl,php,ruby,sql,typescript]==3.75.0'`, then use `orchestrator-mcp` as the command (see
[SETUP.md](SETUP.md) for every install option).

After adding Spine, ask the assistant: **"Use Spine's `doctor` tool"** ([Verify](#5-verify-the-connection)).

### Claude Code

```bash
claude mcp add spine -- uvx --python '>=3.12' --from 'synaptixs-spine[mcp,docs,c,cpp,csharp,go,java,kotlin,perl,php,ruby,sql,typescript]@latest' orchestrator-mcp
```

That registers Spine for the current project; add `--scope user` for every project, or
`--scope project` to write a shared `.mcp.json`. Check with `claude mcp list` or `/mcp`.
Remove with `claude mcp remove spine`.

**Or as a plugin**, which adds the `understand-codebase` skill and runs the same line:

```text
/plugin marketplace add synaptixs/spine
/plugin install spine@spine
```

For a local checkout, use `/plugin marketplace add ./` instead. Restart or run
`/reload-plugins`. Refresh with `/plugin marketplace update spine`; remove with
`/plugin uninstall spine@spine` and `/plugin marketplace remove spine`.

### Codex

```bash
codex mcp add spine -- uvx --python '>=3.12' --from 'synaptixs-spine[mcp,docs,c,cpp,csharp,go,java,kotlin,perl,php,ruby,sql,typescript]@latest' orchestrator-mcp
```

This writes `[mcp_servers.spine]` to `~/.codex/config.toml`. Check with `codex mcp list`;
remove with `codex mcp remove spine`. For codegen and builds, raise the tool timeout in that
block (see [Codex configuration](#codex-configuration)). On macOS the app bundles its CLI at
`/Applications/Codex.app/Contents/Resources/codex`.

**Or as a plugin**, which runs the same line:

```bash
codex plugin marketplace add synaptixs/spine
codex plugin add spine@spine
```

For a local checkout, use `codex plugin marketplace add ./codex-marketplace`. Refresh with
`codex plugin marketplace upgrade`; remove with `codex plugin remove spine@spine` and
`codex plugin marketplace remove spine`.

### VS Code (GitHub Copilot)

```bash
code --add-mcp '{"name":"spine","command":"uvx","args":["--python",">=3.12","--from","synaptixs-spine[mcp,docs,c,cpp,csharp,go,java,kotlin,perl,php,ruby,sql,typescript]@latest","orchestrator-mcp"]}'
```

That adds Spine to your user profile. If `code` is not on PATH, run **Shell Command: Install
'code' command in PATH** from the Command Palette, or use **MCP: Add Server** there instead.
For one workspace, put the same entry under `"servers"` in `.vscode/mcp.json`. Use the tools
from Copilot Chat in **Agent** mode; **MCP: List Servers** shows, restarts or removes Spine.

### Gemini CLI

```bash
gemini mcp add spine uvx -- --python '>=3.12' --from 'synaptixs-spine[mcp,docs,c,cpp,csharp,go,java,kotlin,perl,php,ruby,sql,typescript]@latest' orchestrator-mcp
```

The `--` keeps Gemini from reading `--python` and `--from` as its own options (the form its
[MCP docs](https://geminicli.com/docs/tools/mcp-server/) give for server arguments that start
with a dash). That writes the server to the project's `.gemini/settings.json`; add
`--scope user` for every project. Check with `gemini mcp list` or `/mcp` in a session; remove with
`gemini mcp remove spine`.

### Cursor

Add Spine to `~/.cursor/mcp.json` for every project, or to `.cursor/mcp.json` for one:

```json
{
  "mcpServers": {
    "spine": {
      "command": "uvx",
      "args": ["--python", ">=3.12", "--from", "synaptixs-spine[mcp,docs,c,cpp,csharp,go,java,kotlin,perl,php,ruby,sql,typescript]@latest", "orchestrator-mcp"]
    }
  }
}
```

Or open Cursor's install link, which writes the same entry after you click **Install**
(on macOS: `open '<link>'`):

```text
cursor://anysphere.cursor-deeplink/mcp/install?name=spine&config=eyJjb21tYW5kIjoidXZ4IiwiYXJncyI6WyItLXB5dGhvbiIsIj49My4xMiIsIi0tZnJvbSIsInN5bmFwdGl4cy1zcGluZVttY3AsZG9jcyxjLGNwcCxjc2hhcnAsZ28samF2YSxrb3RsaW4scGVybCxwaHAscnVieSxzcWwsdHlwZXNjcmlwdF1AbGF0ZXN0Iiwib3JjaGVzdHJhdG9yLW1jcCJdfQ==
```

Merge into an existing `mcpServers` block rather than replacing it. Turn Spine on under
**Customize** in the sidebar (Cursor 3; earlier versions: **Settings → MCP**), or for the
`cursor-agent` CLI with `cursor-agent mcp enable spine`; turn it off or remove it there.
Cursor asks before each tool call unless you allow-list the tool. If Spine does not appear
there from a project's `.cursor/mcp.json` (Cursor 3.27's Customize list showed only the
global file's servers when we tested), use `~/.cursor/mcp.json`. `cursor --add-mcp` does **not** work for this: it writes a VS Code-style
`mcp.servers` entry to Cursor's `settings.json`, which Cursor's agent does not load
(measured on Cursor 3.27.14).

## 4. Credentials

Follow [SETUP → Credentials and model selection](SETUP.md#credentials-and-model-selection)
for `.env` values. When the host starts from another directory, set
`ORCHESTRATOR_DOTENV` to the **absolute** `.env` path as shown below.
Read-only comprehension and deterministic planning need no provider key.

### Claude Code configuration

Use a project-scoped `.mcp.json` at the repository root:

```json
{
  "mcpServers": {
    "spine": {
      "command": "uvx",
      "args": ["--python", ">=3.12", "--from", "synaptixs-spine[mcp,docs,c,cpp,csharp,go,java,kotlin,perl,php,ruby,sql,typescript]@latest", "orchestrator-mcp"],
      "env": {"ORCHESTRATOR_DOTENV": "/abs/path/to/your/.env"}
    }
  }
}
```

Or add `--env ORCHESTRATOR_DOTENV=/abs/path/to/your/.env` to the `claude mcp add` line in [Install](#claude-code).
Launching Claude Code from the project containing `.env` also supplies the default path.
Restart or use `/reload-plugins`, then verify with `/mcp`.
Remove the `spine` entry from `.mcp.json` to uninstall a raw server.

### Codex configuration

Add this to `~/.codex/config.toml`:

```toml
[mcp_servers.spine]
command = "uvx"
args = ["--python", ">=3.12", "--from", "synaptixs-spine[mcp,docs,c,cpp,csharp,go,java,kotlin,perl,php,ruby,sql,typescript]@latest", "orchestrator-mcp"]
startup_timeout_sec = 60
tool_timeout_sec = 600

[mcp_servers.spine.env]
ORCHESTRATOR_DOTENV = "/abs/path/to/your/.env"
```

`codex mcp add` writes the first three lines; add the timeouts and `env` by hand. For an installed engine (`uv tool install`, the pinned variant's second form), use `orchestrator-mcp` (or its absolute path) as the `command`. The longer tool timeout
allows codegen and builds to finish. Restart Codex and verify with `codex mcp list`.
Remove the `[mcp_servers.spine]` block to uninstall a raw server.

## 5. Verify the connection

Ask your assistant: **"Use Spine's `doctor` tool and show me what's ready."**

The report identifies the server version, interpreter and MCP SDK, plus provider, source,
tracker and GitHub readiness. Missing provider credentials do not prevent read-only use.
If the server is missing, follow your host's checks in [Install](#3-install).
For other failures, see [Troubleshooting](#11-troubleshooting).

## 6. The tools Spine exposes

The inventory below is generated from the registered tools, their access tiers and
output schemas. Workflow examples follow the table.

<!-- BEGIN GENERATED MCP TOOLS -->
<!-- Generated by scripts/mcp-tools.py; edit registration metadata, not this table. -->

| Tool | What it does | Level | Read-only hint | HTTP scope | Output schema |
|---|---|---|---|---|---|
| `doctor` | Report environment readiness (LLM provider, Confluence/Jira, MCP, …) and which install is answering: `server` carries the package version, the interpreter, the MCP SDK version and the extras present — so a stale console script on a host's PATH is visible from the host, not just from a shell. | `pkg` | yes | `spine:read` | `DoctorOut` |
| `ingest_preview` | Preview the backlog for a requirements source — dry-run, writes nothing. | `pkg` | yes | `spine:read` | `IngestPreviewOut` |
| `pkg_grounding` | Existing-code context a repo's Product Knowledge Graph surfaces for a spec. | `pkg` | yes | `spine:read` | `PkgGroundingOut` |
| `read_memory_bank` | Read a repo's committed memory bank (`memory-bank/`) — code-true project knowledge built by `orchestrator understand`. | `pkg` | yes | `spine:read` | `ReadMemoryBankOut` |
| `map_repo` | A skim-first map of a repo: languages, components, **call-hotspots**, **test-coverage gaps**, and prioritized **recommendations**. Deterministic (no LLM). `lens` is `developer` (technical) or `stakeholder` (plain language). `repo_path` is a local path or a git URL. | `pkg` | yes | `spine:read` | `MapRepoOut` |
| `blast_radius` | "What breaks if I change X" — a symbol's direct callers, the callers that reach it through an interface member it implements (`interface_callers`, each with its `via` member — they may reach it, not must), plus `touches`: every node one edge away, in either direction and of any kind (calls, containment, imports, references), each with `file:line`. `touches` is a one-hop neighbourhood, not a transitive ripple set. A type's callers are the code that creates it; a Java/C# constructor reports those creators as `instantiated_via_type`. Also the repository's docs that describe it (`docs`, each with `via`). Deterministic. Callers are the calls the graph can bind to a receiver's declared type: a call whose receiver's type the source does not declare is not listed, so `caller_count` is a floor, not a total (in Python, e.g. an `Any` or unannotated parameter, a name bound twice, a local assigned from a call's result, a closure over an enclosing local, a chain such as `a.b.m()`). Python calls it could not trace to a same-named function are reported apart as `unresolved_calls` — a hint, never part of `caller_count`: the number of call sites in function bodies of the symbol's own repository, a bounded list with each receiver's text, and how many functions in that repository share the name (`null` and a note for a language that does not record them). A name shared by many symbols details the first 7 and reports `match_count` and `truncated`; pass a qualified name (`Class.name`) or a full node id to select one. | `pkg` | yes | `spine:read` | `BlastRadiusOut` |
| `explain_symbol` | What a symbol is and how it connects: kind, location, who calls it (and who calls it through an interface member it implements, with the `via` member; for a Java/C# constructor, who creates its type), what it calls, what it contains, and the docs that describe it. Deterministic (no LLM). Callers are those the graph can type, as for `blast_radius`: a call whose receiver's type the source does not declare is not listed, and the untraced Python calls to a same-named function are reported apart as `unresolved_calls`. | `pkg` | yes | `spine:read` | `ExplainSymbolOut` |
| `investigate` | Where a ticket lands in the code: the real symbols to start from (`file:line` + caller counts), the owning areas, and any committed `episteme/` knowledge. Deterministic (no LLM). With hybrid search on and the semantic extra, ranks depend on the pinned embedding model, which the brief names. | `pkg` | yes | `spine:read` | `InvestigateOut` |
| `search_graph` | Free-text search over the knowledge graph: the symbols a description matches, ranked by **hybrid search** — symbol names, each symbol's own source text (BM25), meaning (only with the `semantic` extra) and graph links (personalized PageRank from the best matches), fused by reciprocal rank. Each symbol says which of those found it (`found_by`); also the files they sit in and the docs that describe them. Code only: a doc section is never returned as a symbol, test code never as a match. Deterministic (no LLM). With the semantic extra, ranks depend on the pinned embedding model, which `model` names (`null` when the meaning leg did not run). Read-only. | `pkg` | yes | `spine:read` | `SearchGraphOut` |
| `localize` | Resolve a stack trace / traceback to the repo symbols it names, pointing at the likely fault site and its callers. Deterministic (no LLM). | `pkg` | yes | `spine:read` | `LocalizeOut` |
| `regression_gaps` | Blast-radius test-coverage gaps for a change: the production symbols a change to `symbol` (or the fault site in `trace`) reaches that **no test covers**. Deterministic. | `pkg` | yes | `spine:read` | `RegressionGapsOut` |
| `root_cause` | A grounded root-cause report for a bug (a stack trace, an error message, or a description): the fault site, ranked root-cause **hypotheses** with evidence, the regression surface a fix must cover, and a scoped fix approach. **Deterministic by default** (no LLM, no credentials); `use_llm=true` opts into LLM-enriched hypotheses (needs a model), and the answer then carries `spent_usd` and `spent_estimated`. With hybrid search on and the semantic extra, ranks depend on the pinned embedding model, which the report names. Stops at analysis — it never changes code. | `pkg` | yes | `spine:read` | `RootCauseOut` |
| `file_insights` | Every function and class one file declares, each with what the graph knows about it — the one call an editor makes per open file to show counts above the code (SSPN-242). | `pkg` | yes | `spine:read` | `FileInsightsOut` |
| `pkg_joins` | Propose or check cross-repository joins. Read-only — it never writes a config. | `pkg` | yes | `spine:read` | `PkgJoinsOut` |
| `sdlc_plan` | The twelve-section **build document** for one ticket: requirement, intent, root cause, what the graph knows, blast radius, design, files, acceptance criteria, the codegen prompt, cost and confidence. Every section says where it came from. Stops at the document — it never changes code. With hybrid search on and the semantic extra, ranks depend on the pinned embedding model, which is bge-small-en-v1.5 unless `SPINE_EMBED_MODEL` names another. Give exactly one of: | `plan` | no | `spine:plan` | `SdlcPlanOut` |
| `sdlc_approve` | Record that a **human** read a build document and decided. Binds the decision to a digest of the document body, so a plan that changes afterwards reads as *stale* rather than silently still approved — and `sdlc autorun` refuses to build without a current one. Needs `sdlc_plan` to have produced the document first. `decided_by` defaults to the repo's git identity; a decision nobody is named for is not recorded. Behind a company login the signed-in person is the approver: leave `decided_by` empty, since naming anyone else is refused. Pass `expected_digest` (from `sdlc_plan_document`) to decide only on the plan that was read: if it has changed since, nothing is recorded. | `plan` | no | `spine:plan` | `SdlcApproveOut` |
| `sdlc_plan_document` | A build document **as it stands**, for a person to read before deciding on it: its text, the `digest` an approval would bind to, and its `state` — `none`, `approved`, `rejected`, or `stale` when it changed after the decision. Pass that `digest` to `sdlc_approve` as `expected_digest` to decide only on what was read. `can_approve` and `reason` say whether this caller could approve it now. `derived_at` is the commit the document was derived at, `derived_now` the checkout's now, and `fresh` whether they are the same clean commit. `fresh` is false when they differ (the build, which derives the plan again, will refuse the approval) or when either is dirty (the plan is not reproducible from a commit, and a build clones committed history only, so it does not describe what will be built). Without `intent_id`, lists the repository's plans with their state (bounded; `count` is the total). Read-only. | `pkg` | yes | `spine:read` | `SdlcPlanDocumentOut` |
| `docs_for` | Which docs describe the code — the doc-ingestion surface. With a `symbol`, the doc pages that **MENTION** it (grounded to the repo's docs). Without one, a doc-coverage summary: how many docs are ingested, how many symbols they name, and the top **potential drift** (doc claims the graph can't resolve — renamed/removed code). Deterministic (no LLM). `repo_path` is a local path or a git URL. | `pkg` | yes | `spine:read` | `DocsForOut` |
| `requirements_check` | Check a requirements change: the strict clarity gate (problem, users, outcome, every open question answered or deferred to a named owner), and — with a `repo_path` — which of its criteria already name code that exists. Works on any OpenSpec change, however it was drafted. Deterministic and model-free, so the same change answers the same way twice. `passes` is the gate; the open items come blockers first, and a failing why-rule (problem, users, outcome, non-goals) carries a `fix`: the question to answer with `requirements_answer`, and the same step as a CLI line. Without a repository the code half says `ungrounded` rather than reporting nothing found. | `pkg` | yes | `spine:read` | `RequirementsCheckOut` |
| `requirements_answer` | Record one answer under an open question of a requirements change — or, with `defer_to`, name who will answer it. Written into `proposal.md` as a nested bullet and recorded with channel `mcp` and origin `relayed`: Spine cannot see who typed an answer that arrives through a tool, so it never claims a person. Give exactly one of `answer` or `defer_to`; `question` is an open question's text, as `requirements_check` lists it, or one of the four fixed why-questions, which is added to the change first when it is not open. Returns the gate's new standing. | `plan` | no | `spine:plan` | `RequirementsAnswerOut` |
| `requirements_options` | The candidate solutions in a change's `design.md` `## Options`, each measured against the code graph — anchors resolved, callers (a floor), untraced same-name calls beside them, untested code reached, docs, areas, reuse — and the option a printed rule recommends (fewest unresolved anchors, then fewest untested, then fewest callers, then most reuse; it favours the smallest change, not the best product). Deterministic and model-free; works on options anyone wrote. Record the choice with `requirements_answer` and the question "Which option do we take?". Without a repository every option is `ungrounded` and nothing is ranked. | `pkg` | yes | `spine:read` | `RequirementsOptionsOut` |
| `requirements_generate_options` | **Spends**: one model call (the `ideation` stage, `ORCHESTRATOR_IDEATION_MODEL`) that proposes 2–4 options for a change from its why-fields, the code it lands in and the docs bound to that code, appended to `design.md` `## Options` with their model and cost — then the same table as `requirements_options`. Refused before the call when the estimate is over $0.10 or would take the change past $0.59 of ideation: the answer's `generation.refusal` says the estimate and the limit; pass that estimate as `approve_usd` to approve it, or stop. A reply that does not parse writes nothing. Never records the choice. | `plan` | no | `spine:run` | `RequirementsOptionsOut` |
| `requirements_frame` | Frame a greenfield product idea once, then draft one OpenSpec change per capability. No model. | `plan` | no | `spine:plan` | `RequirementsFrameOut` |
| `requirements_generate_capabilities` | **Spends**: one model call (the `ideation` stage) that proposes 3–6 capabilities — no more than the framing has room for under 8, listed or drafted — for a framing change from its why-answers, appended to its `design.md` `## Capabilities` with their model and cost. Drafts no change: the person edits the list, then `requirements_frame` drafts it. Refused before the call when the framing does not pass `check` (`not_ready`), or when the estimate is over $0.10 or would take the framing past $0.59 of ideation — `refusal` says the estimate; pass exactly that as `approve_usd` to approve it, or stop. A reply that cannot be written writes nothing and is kept in the framing's ledger. | `plan` | no | `spine:run` | `RequirementsGenerateCapabilitiesOut` |
| `sdlc_feature` | Build ONE intent end to end: spec → grounded codegen → tests → branch. Reports progress per stage (spec, layout, design, implement, tests, refine, judge, PR) when the host asks for it. | `build` | no | `spine:run` | `SdlcFeatureOut` |
| `sdlc_build` | Build an **approved** plan from the open checkout, in the background, and control that build. `action`: `start` (needs `intent_id`; refused unless its plan is approved and unchanged since) returns the `run_id` at once while the build runs detached; `resume` (`run_id`) continues a stopped run once what it waited on is decided; `cancel` (`run_id`) stops a running one, keeping its branch; `discard` (`run_id`) clears a run whose process is gone and that has not ended: what it waits on is rejected and it reads `abandoned`, so its plan can be built again (a `done`, `failed` or `abandoned` run is refused; a failed one blocks no new build). Always **safe**: the change is committed on a local branch in Spine's own worktree, never pushed, and the checkout is not written to. The build parks for a person to review its diff (`sdlc_builds`, then `sdlc_build_decide`). Spends model tokens. Local checkouts only. | `build` | no | `spine:run` | `SdlcBuildOut` |
| `sdlc_builds` | This checkout's builds (`sdlc_build`, `sdlc autorun`), newest first and bounded, with `not_shown` counting other repositories' runs. `from_editor` says whether `sdlc_build` started a run: only those resume from an editor. With `run_id`: that run's record, its stages, and what it is waiting on — for a review, the diff (bounded, with `diff_truncated`) and the `digest` to pass to `sdlc_build_decide` as `expected_digest`. Read-only. | `build` | yes | `spine:read` | `SdlcBuildsOut` |
| `sdlc_build_decide` | Answer what a parked build waits on — a review of its diff, a "build anyway?", a budget — as a **human**. Pass the `digest` `sdlc_builds` showed as `expected_digest`: an approval bound to a digest is decided only for the diff that was read, and otherwise nothing is recorded. A rejection needs a `note`. `decided_by` defaults to the checkout's git identity; behind a company login the signed-in person decides and naming anyone else is refused. Only this checkout's runs. A rejection of a park whose process is gone marks the run `abandoned`; `status` is the run's after the decision. | `build` | no | `spine:run` | `SdlcBuildDecideOut` |
| `sdlc_start_run` | Start the autonomous, gated SDLC workflow. Returns a run id immediately. | `build` | no | `spine:run` | `SdlcStartRunOut` |
| `sdlc_run_status` | Poll a run: Temporal workflow status + the gate (if any) awaiting a decision. | `build` | yes | `spine:read` | `SdlcRunStatusOut` |
| `sdlc_decide_gate` | Decide a pending gate so the run can continue (or stop). | `build` | no | `spine:run` | `SdlcDecideGateOut` |
| `sdlc_run_result` | Fetch a run's final result once it has COMPLETED (status only otherwise). | `build` | yes | `spine:read` | `SdlcRunResultOut` |
| `understand_repo` | Build a repo's `episteme/` knowledge base — or, with `check=true`, verify the committed one still matches the code. **Deterministic, no LLM, no credentials**: the same pages `orchestrator understand` writes, so an assistant can bootstrap a repo that has no bank yet, then `read_memory_bank` it. Writes only under `episteme/` (or `out`). `check` writes nothing and reports the pages that are missing, stale (the code moved on) or orphaned (describing code that is gone). `refresh` re-extracts the graph instead of using the commit cache. A **build on a git URL is refused** unless `out` is an absolute directory — the clone vanishes, and a bank written into it with it; `check` on a URL is fine. Returns the three entry pages and the counts, not every path. | `plan` | no | `spine:plan` | `UnderstandRepoOut` |
| `profile_repo` | Profile a project: languages, framework, database and migrations, test runner, and — given an `intent` title — the task type Spine would classify it as. Read-only, deterministic; the same profile the catalog uses to pick skills. `repo_path` is a local path or a git URL. | `pkg` | yes | `spine:read` | `ProfileRepoOut` |
| `design_change` | A grounded design for one feature: the spec × the knowledge graph → an approach anchored to the repo's real structure, its **blast radius** (modules touched, who depends on them, call hotspots) and any **unverified references** (paths the spec names that the graph does not have). Takes the same `spec` object as `sdlc_plan` (`intent_id`, `title`, `summary`, `acceptance_criteria`), validated the same way. **Deterministic by default**; `use_llm=true` runs research first and lets a model write the design from its landing sites and the code, with the rules design as the floor (needs `ORCHESTRATOR_INTAKE_MODEL`), and the answer then carries `spent_usd` and `spent_estimated`. With hybrid search on and the semantic extra, ranks depend on the pinned embedding model, which is bge-small-en-v1.5 unless `SPINE_EMBED_MODEL` names another. Returns the design and its markdown — it never writes. For the full twelve-section build document, use `sdlc_plan`. | `pkg` | yes | `spine:read` | `DesignChangeOut` |
| `sdlc_baseline` | Score the run agent against a corpus of tickets whose right answer is known, and summarize the durable run records. **Deterministic and free**: the validity gate reads each ticket and this repo's real graph; run metrics are observations of what ran. False refusals and missed refusals are counted separately — one accuracy number would let each hide behind the other. `repo_path` is a local path or a git URL. | `pkg` | yes | `spine:read` | `SdlcBaselineOut` |
| `sdlc_address_review` | Address the human review comments on an open PR and **push a fix to its branch**: clone the repo, check the PR out, feed the comments to codegen, re-drive the change to green (tests + preflight), push. **Gated — needs `confirm=true`**: there is no local mode, a successful call writes to the PR. Spends tokens. Needs `git`, an authenticated `gh`, a model, and the run backend's database. `repo` defaults to `SDLC_REPO_URL`; `bot_login` skips the agent's own comments. | `build` | no | `spine:run` | `SdlcAddressReviewOut` |
| `sdlc_complete` | Close the tracker issue for a **merged** PR — the merge → Done bookend. Verifies the PR is merged (`gh`), derives the issue key from its head branch (`feat/<sdlc_id>/<KEY>`) unless `issue` is given, transitions the issue to `status`, comments the merge, and marks the backlog intent done. **Gated — needs `confirm=true`**: it writes to the tracker for real, never dry-run. Needs an authenticated `gh` and Jira credentials. | `build` | no | `spine:run` | `SdlcCompleteOut` |
| `sdlc_remediate` | Turn an infodrift drift report into remediation feature runs, one per material finding at or above `min_severity` (`warning` &#124; `critical`). `report_path` is the `full_report` JSON, `mappings_path` the confirmed code↔ontology mapping store — both on this machine. Spends tokens: each task is its own run under `SDLC_RUN_BUDGET_USD` ($25 by default, `0` disables), so a batch of N tasks can spend up to N times it. Safe by default (`live=false`): each task leaves a local branch + diff; `live=true` opens PRs and is **gated on `confirm=true`**, like `sdlc_feature`. `repo` defaults to `SDLC_REPO_URL`. | `build` | no | `spine:run` | `SdlcRemediateOut` |
| `audit_repo` | A codebase-auditor persona reads the repo — the graph plus file reads, **no writes** — and reports findings anchored to a real `file:line` (claims that resolve to nothing are listed separately as `unresolved`). **Spends tokens**: needs a tool-calling model (`ORCHESTRATOR_INTAKE_MODEL`). `repo_path` is a local path or a git URL; `focus` says what to look for. Progress is start and done only — the audit loop has no per-step hook. | `build` | yes | `spine:run` | `AuditRepoOut` |
| `registry_runs` | Recent SDLC runs at the registry, most recently active first: id, state (`running` / `merged` / `failed` / `denied` / `cancelled`), last action and timestamps. Read-only; scoped to the API key's tenant. Needs the registry up (`orchestrator up`). `limit` is capped at 200 by the server. | `build` | yes | `spine:read` | `RegistryRunsOut` |
| `registry_approvals` | Pending approvals at the registry — the gates waiting on a human — latest first, each with its id, title, risk classification and the run it belongs to. Read-only. Decide one with `registry_decide`. Needs the registry up. | `build` | yes | `spine:read` | `RegistryApprovalsOut` |
| `registry_decide` | Decide a pending approval at the registry so its run continues (or stops). | `build` | no | `spine:run` | `RegistryDecideOut` |
| `registry_trace` | A run's trace at the registry: the newest `tail` audit entries and tool invocations, the verifier outcome, and the replan count against its budget. Bounded — `truncated` says how many older entries were left out. Read-only. Pass the run id as `registry_runs` lists it — the same id the web console links its trace with. | `build` | yes | `spine:read` | `RegistryTraceOut` |

<!-- END GENERATED MCP TOOLS -->

> **Graph queries are read-only, credential-free and deterministic** (only
> `root_cause`'s and `design_change`'s opt-in `use_llm` use a model).
> `understand_repo` writes the knowledge base; its tier and scope are shown above. There is no `state` tool
> because `map_repo` *is* `orchestrator state` — same engine, same rendering. They ship with an **`understand-codebase` skill**
> that tells the assistant *when* to reach for each — so you can just ask in plain language and the assistant picks
> the tool. Try: *"Map this repo and tell me what's untested,"* or *"What breaks if I change
> `create_app`?"* `repo_path` is a **local path or a git URL** (shallow‑cloned behind the CLI's host
> allow‑list); each returns structured fields **plus** a `markdown` rendering, bounded (top‑N +
> `file:line`). To serve them to a **remote** host over HTTP, run the streamable‑HTTP server
> (`orchestrator-mcp --http`, bearer/OAuth auth from env) — it registers the same tools, and
> **checks a scope per tier** on each call: `spine:read` (comprehension, observing a run),
> `spine:plan` (`sdlc_plan`, `sdlc_approve`), `spine:run` (`sdlc_feature`, `sdlc_start_run`,
> `sdlc_decide_gate`, `registry_decide`, and the tools that spend on a model: `audit_repo`,
> `requirements_generate_options`, `requirements_generate_capabilities`). A token missing the tier's scope gets `error` + `needs`
> + `has` back, not a 403. A static token carries all three unless
> `ORCHESTRATOR_MCP_REQUIRED_SCOPES` narrows it (`spine:read` = a read-only token); the legacy
> `sdlc` scope is retired — grant the three. Over stdio there is no token and no check.
> A server other people share takes the **company login** and serves only the checkouts its admin
> lists: a tool pointed elsewhere answers "not a repository this server serves" with the list's
> keys. Running one: [`deploy/README.md`](deploy/README.md).

### Adoption levels — how much of Spine a host sees

The **Level** column above is the smallest level that shows the tool. One setting picks it, for
stdio and HTTP alike:

| `ORCHESTRATOR_MCP_LEVEL` (or `orchestrator-mcp --level`) | Shows | Tools |
|---|---|---|
| `pkg` (**default**) | the code + docs graph: map, blast radius, a file's symbols, locate, explain, docs, requirements check, comparing a change's options, reading a plan | 20 |
| `plan` | + the build document and its approval, recording a requirements answer, generating options (one capped model call), framing a greenfield idea into one change per capability (and proposing its capabilities, one capped model call), building `episteme/` | 27 |
| `build` | + Spine's own gated pipeline, building an approved plan from the editor, the operator tools and the audit (they spend tokens; needs model keys) | all 43 |

A tool outside the level is not registered, so the host neither lists nor calls it, and an MCP
prompt is offered only when every tool it walks through is shown. On HTTP the level is a ceiling
and a token's scopes narrow it further. `doctor` reports the level served (`level.name`,
`level.tools` of `level.of`) and how to raise it; an unknown value stops the server at start
with the valid ones named. **In 3.63.1 and earlier every tool was always shown** — set
`ORCHESTRATOR_MCP_LEVEL=build` in the host's MCP server `env` for that list back. A plugin's
server has no `env` you can edit: add Spine with your app's [recipe](#3-install) instead and
append `--level build` to its line.

### Checking a requirement before you build it

Spine does not write requirements; whoever drafts them — you, the user, a wiki page — can have
Spine check them. Two tools, no model call in either:

1. `requirements_check(change_path="openspec/changes/<id>", repo_path=".")` — `passes` is the
   strict gate; `open_items` come blockers first; `questions.unresolved` lists what is still
   open; `code_check` names the criteria that already reference code that exists (confirm before
   building them) and those naming code the graph cannot find. Without `repo_path` it says
   `ungrounded`.
2. `requirements_answer(change_path, question, answer=…)` for each open question — **or**
   `defer_to="@owner"` when the user says someone else decides. Ask the user; do not answer for
   them. It only writes into an OpenSpec change directory (`<root>/changes/<id>`, not a symlink). Over MCP the answer is recorded as `relayed`, not as the user, because Spine cannot see
   who typed it. A failing why-rule's open item carries `fix.mcp.question` — the question to ask
   the user and pass here; the four why-questions are accepted even when the change does not list
   them, and `check`'s `notes` then names the why that came by relay. Record through this tool,
   not `fix.cli`: that line is the user's own command, and an answer run through it is recorded
   as the user's.

When the change's `design.md` has `## Options` — candidate solutions, each with `Anchors` naming
the existing code it changes or reuses — compare them before choosing:

3. `requirements_options(change_path, repo_path=".")` — each option measured against the graph
   (anchors resolved, callers as a floor, untraced calls beside them, untested code reached, docs,
   areas, reuse) and `recommendation`, a printed rule that favours the smallest, safest change.
   No model. Show the user `markdown`; an `ungrounded` option is unmeasured, never the safe one.
   Then `requirements_answer(change_path, "Which option do we take?", answer="2")` with **the
   user's** choice — `check` does not pass until a change with options has one.
4. Only if the user asks Spine to propose options: `requirements_generate_options(change_path,
   repo_path)` (plan level). It makes one capped model call and appends 2–4 options. If
   `generation.status` is `refused`, tell the user the estimate and the limit and ask; pass
   `approve_usd` only with the number they approved. You can also write options yourself into
   `## Options` with `Source: relayed` — the comparison is the same.

**A greenfield idea** — a product, not one change — is framed once, then split:

5. `requirements_frame(openspec_root, idea="…")` drafts a *framing change* asking the four
   why-questions; record the user's answers with `requirements_answer`. Once it passes
   `requirements_check`, `requirements_frame(openspec_root, framing="<id>", capabilities=[…])`
   drafts one change per capability (at most 8 per framing, counting those already drafted; all
   or nothing). Each inherits the framing's
   problem, users and non-goal — recorded as *inherited*, not as the user's answer — and asks
   only its own outcome. Only if the user asks Spine to propose the list:
   `requirements_generate_capabilities(openspec_root, framing)` (plan level, `spine:run`) makes
   one capped call that appends 3–6 (no more than the room left under 8) to the framing's
   `## Capabilities` and drafts nothing — the user edits the list, then `requirements_frame`
   with no `capabilities` drafts what it has not drafted yet (`already_drafted` lists the
   rest). A refusal carries `approve_usd`, the exact number that approves it. Ask
   before approving a refused estimate, as for options.

Repeat until `passes` is true, then build from the change (`sdlc_feature` with
`source="openspec://<id>"`). A question left open is not guessed: the spec writer lists it as an
*unanswered assumption*. From a shell the same flow is `orchestrator openspec draft --idea`,
`check`, `options`, `answer` and `frame`.

### Prompts and resources — the workflow and the documents, through the protocol

Two things the plugin exposes besides tools, for any MCP host:

**Prompts** carry the *which tool, in which order* workflow the `understand-codebase` skill
describes, so a host without skill support gets the same ordered
guidance. A host lists them and fills the arguments in its own UI.

| Prompt | Arguments | Walks the host through |
|---|---|---|
| `orient` | `repo_path` (optional) | `map_repo` → `read_memory_bank` |
| `investigate-ticket` | `title`, `problem` | `investigate` → `blast_radius` → `regression_gaps` — change nothing |
| `triage-bug` | `bug` | `localize` → `regression_gaps` → `root_cause` — analysis only |
| `plan-then-approve` | `title`, `summary`, `criteria` | `sdlc_plan` → a **human** reads → `sdlc_approve` → only then `sdlc_feature` |
| `whats-waiting-on-me` | — | `registry_approvals` → `registry_trace` → `registry_decide` (a rejection ends the run) |

**Resources** are the documents Spine has already written, readable by URI and attachable as
context — a tool result scrolls away; a resource can be read again.

| URI | Content |
|---|---|
| `spine://bank` | The committed `episteme/` index and section list — or a note that `understand_repo` builds one |
| `spine://bank/{section}` | One page: `architecture`, `domain-model`, `conventions`, … |
| `spine://plans` | The build documents under `.spine/plans`, each with its approval state |
| `spine://plan/{intent_id}` | One build document, approval state on top |
| `spine://state` | The current‑state report (developer lens), from the commit‑keyed cache |

Resources describe the **default repository**: the process working directory, or
`SPINE_REPO_ROOT` when set — a stdio plugin is launched per project, so that is the repo the host
is in. The tools keep taking `repo_path` as before. All read‑only; over HTTP the `spine:read` floor
covers them.

### Progress from the long tools

`sdlc_feature`, `understand_repo`, `sdlc_remediate`, `sdlc_address_review` and `audit_repo` run for
seconds to minutes. When the host asks for progress (an MCP progress token on the call — most
hosts send one), each reports it as it goes: `sdlc_feature` per stage in the runner's own order
(spec, layout, design, implement, tests, refine, judge, PR), `sdlc_remediate` per task,
`sdlc_address_review` at checkout / respond / done, `understand_repo` at extract / write, and
`audit_repo` at start / done (its loop has no per‑step hook). The bar is monotonic — a second test
run after a refine does not move it backwards — and a line the stage table does not know rides
on the current step as its message. Nothing changes in the tools' schemas, and a client that sends
no token sees exactly what it saw before.

### What each tool returns, as a schema

Every tool advertises an **output schema** — a type per tool, with no required key, because
every tool has an error path (`error` + `hint`) and most have several shapes (found / not
found; single‑repo / multi‑repo). A host reads the fields — `found`, `matches[].where`,
`uncovered_elsewhere` — before it calls, and the structured result validates against them. A key
the type happens to miss still reaches the host (the types allow extras); the test suite's drift
guard is what keeps the declarations honest. Open shapes — the twelve‑section build document, a
run's Temporal status, the engine's design dict — stay untyped objects on purpose.

### Who did what, over HTTP

Over stdio a local subprocess acts for one user; nothing to attribute. Over HTTP several people
may share one server, so every **run‑scope** call (`sdlc_feature`, `sdlc_start_run`,
`sdlc_decide_gate`, `registry_decide`, `sdlc_address_review`, `sdlc_complete`, `sdlc_remediate`,
`audit_repo`) and every **scope denial** is recorded against the token's principal in the
registry's audit log (`POST /v1/audit`, with the plugin's own `ORCHESTRATOR_API_KEY` as the
writer): the principal, the tool, its scope, the argument *names* and a digest of the values —
never the values — and the outcome. `registry_trace` and `GET /v1/audit?resource_type=mcp_tool`
read it back. A registry that is down degrades to a log line; the audit never fails the call.

> **The tiers are metadata your host can act on.** Every tool is registered with MCP tool
> annotations derived from its tier — *read‑only*, *destructive*, *idempotent*, *open‑world* — so a
> host that asks before destructive calls asks before `sdlc_feature`, `sdlc_start_run` and
> `sdlc_decide_gate`, and not before `map_repo`. The comprehension tools are read‑only and
> idempotent; `sdlc_plan`/`sdlc_approve` write (under `.spine/`) but destroy nothing; only
> `doctor`, `pkg_joins`, `sdlc_plan` and `sdlc_approve` never leave the machine — everything else
> may clone a URL or read a remote source. See [`docs/specs/mcp-plugin-surface.md`](docs/specs/mcp-plugin-surface.md).

### Asking across several repositories

The comprehension tools take **one** repository by default, and for a service that is called
over HTTP that is a trap rather than a limitation. `blast_radius` on a route handler reports
**`0 caller(s)`** — which is *true*, nothing in its own source calls it — and reads as safe to
change.

Declare your services in a **`.spine/repos.yaml`** and pass it as `repos=` — to `blast_radius`,
`investigate`, `explain_symbol`, `regression_gaps`, `localize` or `docs_for` — instead of `repo_path`:

```yaml
repos:
  billing: ../billing
  web: ../web
joins:
  - kind: http
    consumer: web
    provider: billing
```

**An Android app can be the consumer.** Retrofit interfaces are read as HTTP *calls*, not
routes — an app serves nothing, it calls something — so a Kotlin mobile repo joins to a
provider in any front-end that emits endpoints — Java, Kotlin, C#, Go, PHP, Perl, Python,
Ruby (Rails), TypeScript or JavaScript (Express) — by verb and path like any other consumer. That makes
"which screens break if this service drops `GET /topics`" answerable, which no front-end
could do before. The path comes from the annotation; a `baseUrl(...)` that is not a string
literal (the usual case, since it comes from build config) leaves the call path-only.

**And a Kotlin service can be the provider.** Ktor `routing { get("/topics") { … } }` and
Spring MVC controllers become `Endpoint`s in the same namespace, so both ends of that join
can now be Kotlin — the shape a team shipping an app and its backend in one language
actually has. The Spring half is shared with the Java front-end, which read JAX-RS only.

The same question then crosses the boundary:

```
- **billing** · `create_order` (Function, 0 caller(s), **1 dependent(s) in other repos**) — billing:app/routes.py:7
```

Three things worth knowing:

- **The topology is declared, not guessed.** A `joins:` entry *narrows* the search; it does not
  create the edge — matching `POST /v1/orders/42` against `POST /v1/orders/{id}` is still
  resolution, done segment by segment, and refused outright when two endpoints match.
- **A forgotten join is quiet.** A repository nobody listed is loud (no nodes, a visibly
  narrower graph); a missing `joins:` entry looks exactly like two services that are not
  coupled — which reads as health. Run `pkg_joins` with `mode="check"` before trusting a clean
  result, and `mode="propose"` to see what the evidence supports. Neither writes anything.
- **A single‑repo answer will tell you when it is one.** Point a tool at a repo that declares
  siblings in its own `.spine/repos.yaml` and the result carries a `multi_repo_available` note
  naming the config and the repos it declares. Nothing errors — extracting one directory always
  succeeds — so without the note a partial answer would be indistinguishable from a complete
  one. It is a note, never a switch: which repositories an answer covers stays your decision.
- **Every multi‑repo answer carries a `standing` block** — the repos it covers, and whether the
  result is `reproducible`. A merged graph built over a repo with uncommitted work looks
  identical to one built over clean trees, so the answer says which it was.
- **An answer from a partial or thin graph carries a `walk_health` block.** It lists folders the
  walk could not list (`unreadable`, with `partial: true`), files the extractor could not read
  (`unreadable_files` and `unreadable_files_count`, also `partial: true`), files of a language whose extra is not
  installed (`missing_grammars`, e.g. `{"typescript": 2}`) and why git could not say what it
  ignores (`gitignore_off`). With none of those the block is absent. A graph missing a folder
  otherwise answers exactly like a smaller repository — `blast_radius` would say "no callers"
  with confidence — so read the block before trusting an empty result. A partial graph is never
  cached, on disk or in the server's memory: fix the permissions and the next call walks again.

`map_repo` stays single‑repo: there is no merged profile behind it. Call it per repository.

### Using the `understand-codebase` skill

Where the host supports the bundled skill, ask naturally: "Map this repo and tell me
what's untested," "What breaks if I change `create_app`?", or paste a traceback.
The skill sequences the comprehension tools; MCP prompts provide the same workflow to
other hosts. It reads code; generation uses the gated `sdlc_feature` tool.

Each tool below shows the **assistant prompt** (what you type), the **tool call** it maps to
(the literal arguments — handy if you call it programmatically or want to be precise), and
**returns** (the shape of the result). Arguments not shown use their defaults.

---

#### `doctor`

Checks what's wired up. Run this first.

> **Ask your assistant:** "Use spine's `doctor` and summarize what's ready."

```jsonc
// tool: doctor   (no arguments)
{}
```
**Returns:** `{ "all_passed": false, "checks": [ { "name": "llm", "passed": true, "detail": "anthropic/claude-opus-5" }, … ] }`

---

#### `pkg_grounding`

Read‑only preview of what Spine would *reuse* in an existing repo for a given idea — the
real symbols, with `file:line`. Great for "what will it build on?" before you commit.

> **Ask your assistant:** "Use spine's `pkg_grounding` on `repo_path=/path/to/my/repo` for the spec
> 'add rate limiting to the public API', and summarize what it found."

```jsonc
// tool: pkg_grounding
{
  "repo_path": "/path/to/my/repo",
  "spec_text": "add rate limiting to the public API"
}
```
**Returns:** `{ "chars": 6099, "context": "…ranked APIs/types with file:line provenance…" }`
(empty `context` ⇒ greenfield / nothing relevant.)

---

#### `read_memory_bank`

Reads a repo's committed `episteme/` (the code‑true knowledge `orchestrator understand`
writes). Omit `section` for the index; pass one to read it.

> **Ask your assistant:** "Use spine's `read_memory_bank` on `repo_path=/path/to/my/repo`, section
> `architecture`."

```jsonc
// tool: read_memory_bank
{
  "repo_path": "/path/to/my/repo",
  "section": "architecture"          // optional; omit to list sections + index
}
```
**Returns:** the section list + index (no `section`), or that section's markdown.

---

#### `ingest_preview`

Turns a requirements source into a backlog **without writing anything** — see the intents
Spine derives and any gaps, before running a feature.

> **Ask your assistant:** "Use spine's `ingest_preview` on `file://./roadmap.md` and list the intents."

```jsonc
// tool: ingest_preview
{
  "source": "file://./roadmap.md"    // or confluence://<id>, notion://<id>
}
```
**Returns:** `{ "documents": 1, "intent_count": 3, "intents": [ { "id": "intent-1", "title": "…" } ], "gap_count": 0, "blocked": false }`

---

#### `sdlc_plan`

**The build document for one ticket, before anything is built.** Twelve sections in fixed
order, each labelled with where it came from — quoted from the ticket, computed from the
graph, inferred by a model, or decided by a person. **No model call, no credentials,
nothing spent.**

```jsonc
// tool: sdlc_plan
{
  "repo_path": ".",                  // local path or git URL
  "spec": {
    "intent_id": "PROJ-14",
    "title": "CLI crashes when the registry API is down",
    "summary": "Quote the actual error and name the real files; known paths identify the fault module.",
    "acceptance_criteria": ["…one independently checkable statement per entry…"],
    "met_criteria": {
      "Any other non-success HTTP status surfaces the status code…":
        "src/orchestrator/cli.py:134 — _check() already does this"
    }
  }
}
```

**Returns** the rendered `document` **and** the `path` it was persisted to
(`.spine/plans/<INTENT>-build.md`), plus `superseded` when it replaced an older version.

**A spec it cannot validate is refused**, with the specific problem and the valid field
names — so if you drafted the spec, read the error and fix it rather than working around it.

> **`met_criteria` is the field worth your attention.** It maps a stated criterion to the
> evidence that existing code *already satisfies it*. No deterministic pass can make that
> call — but you can: read the ticket, then check with `explain_symbol` or `blast_radius`
> before filling it in. On the ticket this was built from, two of six criteria described
> behaviour that already existed, and a run would have reported them met having changed
> nothing. That is the single most valuable thing you can add to a plan.

**Where this matters most:** a machine with no model API key. You have the model and the
tracker credentials; Spine has the graph. Read the ticket yourself, draft the spec, and call
this — the document comes back grounded, and Spine never needed a key.

#### `sdlc_approve`

Records that a **human** read the document and decided. Binds to a digest of it, so a plan
that changes afterwards reads as *stale* rather than still approved, and `sdlc autorun`
refuses to build without a current one.

```jsonc
// tool: sdlc_approve
{ "repo_path": ".", "intent_id": "PROJ-14", "decided_by": "alice", "note": "why",
  "expected_digest": "<digest from sdlc_plan_document>" }
// add "reject": true to record a rejection instead
```

Pass `expected_digest` (the `digest` that `sdlc_plan_document` returned with the text the person
read) so the decision binds to exactly that text: if the plan changed since, nothing is recorded
and the error gives both digests. Without it, the decision binds to whatever is on disk now.

**Do not call this on the user's behalf without being asked.** It records a human decision;
`decided_by` defaults to the repo's git identity, and the tool refuses rather than inventing
an approver when it cannot tell who decided. On a shared server with a company login, the
signed-in person is the approver: leave `decided_by` empty. Naming anyone else is refused, and
nothing is recorded.

---

#### `sdlc_plan_document`

Reads a build document **as it stands**, for a person to review before deciding: the `document`
text, the `digest` an approval binds to, and its `state` — `none`, `approved`, `rejected`, or
`stale` (it changed after the decision). `can_approve` and `reason` say whether this caller could
approve it now (the served level, and on a shared server the sign-in's scopes) — advice for a
button, not the gate. Without `intent_id` it lists the repository's plans with their state,
bounded (`count` is the total, `truncated` says whether some were left out). Read-only, so it is
in the `pkg` level.

```jsonc
// tool: sdlc_plan_document
{ "repo_path": ".", "intent_id": "PROJ-14" }
```

---

#### `sdlc_feature`

**The main tool** — builds one intent end to end. Safe by default (local branch + diff, no
external writes). **Prefer `sdlc_plan` first**: it costs nothing, and it is the only way the
user sees what would be built before the money is spent. Parameters:

| Param | Meaning |
|---|---|
| `source` | Where the requirement lives: `file://./spec.md`, `confluence://<id>`, `notion://<id>`. **(required)** |
| `intent_id` | Which derived intent to build (default: the first one). |
| `repo` | Git URL or `owner/repo` to branch from. Omit for a throwaway scratch repo (pure demo). |
| `layout` | `new` = **greenfield** (scaffold a fresh structure), `existing` = **brownfield** (follow the repo), `auto` = scaffold only if the repo is empty. |
| `language` | `auto` (detect) or `python` / `java` / `kotlin` / `typescript` / `csharp` / `c` / `cpp` / `go` / `rust` / `php` / `perl` / `ruby` / `sql`. |
| `package_name` | Override the scaffold package name (greenfield). |
| `live` | `false` (default) = local branch + diff, no external writes. `true` = real Jira + push + PR. |
| `confirm` | Must be `true` alongside `live=true` — the explicit authorization for writes. |
| `max_refine` | How many implement→test→refine iterations to allow (default 3). A run also stops early when two edits in a row leave the failing tests unchanged. |

**Example A — greenfield (safe):**

> **Ask your assistant:** "Use spine's `sdlc_feature` with `source=file://~/specs/slugify.md`,
> `language=python`, `layout=new`. Keep it safe. Show me the files and test result."

```jsonc
// tool: sdlc_feature
{
  "source": "file://~/specs/slugify.md",
  "language": "python",
  "layout": "new"
  // live defaults to false → nothing is pushed
}
```

**Example B — brownfield (safe):**

> **Ask your assistant:** "Use spine's `sdlc_feature` with `source=file://./rate-limit.md`,
> `repo=my-org/my-service`, `layout=existing`, `language=auto`. Keep it safe; show the diff."

```jsonc
// tool: sdlc_feature
{
  "source": "file://./rate-limit.md",
  "repo": "my-org/my-service",
  "layout": "existing",
  "language": "auto"
}
```

**Example C — brownfield, open a real PR (gated):**

> **Ask your assistant:** "Use spine's `sdlc_feature` with `source=file://./rate-limit.md`,
> `repo=my-org/my-service`, `layout=existing`, **`live=true`, `confirm=true`**. Open the PR."

```jsonc
// tool: sdlc_feature
{
  "source": "file://./rate-limit.md",
  "repo": "my-org/my-service",
  "layout": "existing",
  "live": true,
  "confirm": true                    // required with live=true, or Spine refuses
}
```

**Returns:**
```jsonc
{
  "passed": true,
  "intent_id": "intent-1",
  "issue_key": "DRY-1",              // a dry-run key when live=false; a real Jira key when live=true
  "branch": "feat/<id>/DRY-1",
  "files": ["src/<pkg>/utils.py", "tests/test_utils.py"],
  "iterations": 1,                   // implement→test→refine passes it took
  "grounding_chars": 0,             // size of the PKG context used (0 ⇒ greenfield)
  "live": false,
  "pr_url": null                     // the PR URL when live=true
}
```

---

#### The autonomous run (`sdlc_start_run` + friends)

For a **whole backlog**, not one intent: a long, gated run that pauses for human decisions.
This needs the **Mode‑B backend** (a running Temporal worker + Postgres) — see
[OPERATIONS.md](OPERATIONS.md). You start it, poll status, decide each gate, then fetch the
result.

**1. Start (safe — dry‑run Jira):**

> **Ask your assistant:** "Use spine's `sdlc_start_run` on `file://./roadmap.md`, max 3 features."

```jsonc
// tool: sdlc_start_run
{
  "source": "file://./roadmap.md",
  "create_jira": false,             // true writes real issues → needs confirm: true
  "max_features": 3,
  "max_parallel": 2
}
// → { "sdlc_id": "…", "status": "RUNNING", … }
```

**2. Poll status** (returns the gate awaiting you, if any):

```jsonc
// tool: sdlc_run_status
{ "sdlc_id": "<id from step 1>" }
```

**3. Decide a gate** (the run pauses at `intents`, then `merge`):

```jsonc
// tool: sdlc_decide_gate
{
  "sdlc_id": "<id>",
  "gate": "intents",                // "intents" | "merge" | a raw approval id
  "action": "approve",              // "approve" | "reject" | "modify_input"
  "rationale": "looks good"          // optional
}
```

**4. Fetch the result** once it has COMPLETED:

```jsonc
// tool: sdlc_run_result
{ "sdlc_id": "<id>" }
```

#### Operating runs (`registry_runs` + friends)

"What is running, and what is waiting on me?" — the operator questions the web inbox answers,
for an assistant. These go **over HTTP to the registry** (`orchestrator up`, or
`ORCHESTRATOR_API_URL` pointing at a running one, with `ORCHESTRATOR_API_KEY`), so the plugin
needs no database or Temporal access of its own; the registry scopes what you see to your key's
tenant and records your key as the actor, exactly as it does for the inbox. If the registry is
down, each returns `error` + a `hint` instead of failing.

> **Ask your assistant:** "What's waiting on me?" · "Show me the trace for run `<id>`." · "Approve
> `sdlc-<id>-0`, rationale: reviewed the intents."

```jsonc
// tool: registry_runs        → { count, items: [{ sdlc_id, state, last_action, updated_at, … }], markdown }
{ "limit": 20 }

// tool: registry_approvals   → { count, items: [{ id, title, risk_classification, task_id, … }], markdown }
{ "limit": 50 }

// tool: registry_trace       → newest `tail` audit entries + tool invocations; `truncated` says what was left out
{ "sdlc_id": "<id>", "tail": 50 }

// tool: registry_decide      → destructive: a rejection ends the run
{
  "approval_id": "sdlc-<id>-0",
  "action": "approve",              // "approve" | "reject" | "modify_input" (needs modified_input)
  "rationale": "reviewed the intents"
}
```

`sdlc_decide_gate` decides the same gates **in‑process** (no registry, but Temporal + Postgres
access from the plugin); use it for a run this plugin started when there is no registry, and
`registry_decide` when there is.

---

## 7. Walkthrough — greenfield

Goal: generate a brand‑new, tested utility from a one‑line spec — no existing repo.

**1. Write a spec file** (anywhere on disk), e.g. `~/specs/slugify.md`:

```markdown
# String utilities

## Feature: slugify
Provide a `slugify(text)` helper that lowercases, trims, and replaces runs of
non-alphanumeric characters with single hyphens.

### Acceptance criteria
- slugify('Hello, World!') == 'hello-world'
- slugify('  A__B  ') == 'a-b'
```

**2. Ask your assistant:**

> **"Use spine's `sdlc_feature` with `source=file://~/specs/slugify.md`, `language=python`,
> `layout=new`. Keep it safe (don't open a PR). Then show me the generated files and the
> test result."**

**3. What you get back:** a JSON result with `passed: true`, the `branch`, the generated
`files` (implementation + tests), and `iterations` (how many refine passes it took).
Spine scaffolded a project, wrote `slugify`, wrote tests, and ran them green — all in a
scratch workspace. Nothing was pushed.

**4. Iterate** by editing the acceptance criteria and re‑running, or ask your assistant to read the
generated files and explain them.

> Swap `language=cpp` (and add a spec for, say, a small math utility) to watch Spine
> scaffold a CMake project and drive it to a green `ctest` — same flow, different toolchain.

---

## 8. Walkthrough — brownfield

Goal: deliver a change into an **existing** repo, grounded in its real conventions.

**1. Preview the grounding first** (read‑only — see what Spine will reuse):

> **"Use spine's `pkg_grounding` with `repo_path=/path/to/my/repo` and
> `spec_text='add rate limiting to the public API'`. Summarize what it found."**

You'll see the real types/functions/endpoints Spine would build on, with `file:line`.

**2. Deliver the feature, safely:**

> **"Use spine's `sdlc_feature` with `source=file://./rate-limit.md`,
> `repo=my-org/my-service`, `layout=existing`, `language=auto`. Keep it safe. Show me the
> branch and the diff."**

`layout=existing` tells Spine to **follow the repo's own structure** (its package layout,
build system, test framework) instead of scaffolding. It clones the repo, branches,
generates code that fits, runs the repo's tests, and commits locally — no push.

**3. Review**, then promote to a real PR when you're satisfied — see [§9](#9-safe-vs-live-the-write-gate).

> **Heads‑up on big native repos.** For very large C/C++ projects whose *full* build is
> heavy (system deps, hundreds of targets), Spine generates and grounds correctly, but the
> in‑pipeline build/test may be too heavy to finish in one call. Prefer a self‑contained
> slice, or verify the build of just the touched component.

---

## 9. Safe vs. live (the write gate)

**Three tiers, separated by what a tool costs you if it is wrong** — work down them, never up.

| Tier | Tools | Costs | Writes |
|---|---|---|---|
| **Comprehend** | `map_repo`, `blast_radius`, `investigate`, `localize`, `root_cause`, … | nothing | nothing |
| **Plan and decide** | `sdlc_plan`, `sdlc_approve` | nothing | `.spine/` only |
| **Build** — *gated* | `sdlc_feature`, `sdlc_start_run` + gate tools | **real money, every call** | local, or a PR with `live=true` |

**"Gated" means two separate things.** It spends: every call drives a model through codegen,
tests and review, and a failed run costs what a successful one costs. And with `live=true` it
writes where you cannot take it back — a tracker issue, a pushed branch, an open PR.

**Safe mode still costs tokens.** `live=false` keeps every write local; it does not make the
run free. The tier above it — `sdlc_plan` — is the one that costs nothing at all, which is
why it belongs before anything is built rather than after.

Spine is **safe by default**. `sdlc_feature` with `live` unset only ever creates a *local*
branch, commits, and shows a diff — **no external writes**, Jira runs dry.

To actually open a PR (and create the Jira issue), you must pass **both** `live=true` **and**
`confirm=true`:

> **"Use spine's `sdlc_feature` with `source=file://./rate-limit.md`, `repo=my-org/my-service`,
> `layout=existing`, **`live=true`, `confirm=true`**. Open the PR."**

The `confirm=true` is a deliberate second authorization on top of the host's own tool‑use
approval — Spine refuses a live write without it. `live=true` needs a reachable repo
(`repo` or `SDLC_REPO_URL`) and a GitHub token. The same gate guards `sdlc_start_run`'s
`create_jira=true`.

---

## 10. Language support & toolchains

Comprehension covers **fifteen front-ends** — fourteen languages, plus a Gradle reader
that turns `.kts` build scripts into a module dependency graph (it is not a language
and has no toolchain row). Kotlin reads structure, calls, Room entities, Retrofit
calls, Compose routes and Hilt wiring, and is a **codegen target** for both plain
Kotlin/JVM and Android projects.
Spine only needs a language's toolchain when it **builds/tests** generated code in that
language:

Rust comprehension uses the optional `[rust]` grammar and a static Cargo index; it does not
invoke Cargo or require a Rust toolchain. Rust codegen is on a validation branch and requires
the toolchain listed below; the installed grammar fix remains a release gate.

| Language | Build/test needs on PATH |
|---|---|
| Python | nothing extra (pytest ships with the engine's `sdlc` extra) |
| Java | a JDK + **Maven**, or **Gradle** (a committed `./gradlew` counts) |
| TypeScript | **Node.js** + a package manager (npm/pnpm/yarn) |
| C# | the **.NET SDK** (`dotnet`) |
| C | **CMake** (or **Meson + Ninja**) + a C compiler |
| C++ | **CMake** (or **Meson + Ninja**) + a C++ compiler |
| Go | the **`go`** toolchain (`go build` / `go test`); multi-module aware |
| Rust | **Cargo**, **rustc** at the repository's edition/MSRV, and **Rustfmt**; Clippy when configured, otherwise its absence is reported as a skip |
| PHP | **PHP** (8.3 recommended); **Composer** when `composer.json` exists, otherwise a verified PHPUnit PHAR is downloaded outside the worktree |
| Kotlin | a JDK + **Gradle** — a committed `./gradlew` is enough, since it downloads the version the project pins; no Kotlin install is needed, as `kotlin("jvm")` brings the compiler |
| Kotlin (Android) | the above **plus an Android SDK** (`ANDROID_HOME`). Unit tests only — no emulator and no device, ever |
| Perl | **perl** + **prove**; **cpanm** optional for `cpanfile` dependencies |
| Ruby | **ruby** 3.1 or later first on PATH, plus **Bundler** when a `Gemfile` exists — missing gems install into the run's worktree, never the machine. Plain Ruby only: a Rails application or engine is refused |
| SQL | nothing extra — schema, queries, stored procedures, ordered-migration folding |

Comprehension front-ends beyond Python install as extras — one at a time
([SETUP extras](SETUP.md#optional-extras)) or all at once with `[languages]`, which `[all]`
already includes.

`language=auto` detects from the repo. For C#, Spine additionally lifts ASP.NET Core
endpoints and EF Core entities into the graph; for C/C++ it builds the `#include` graph and
merges header declarations with their definitions; for Go it computes **interface
satisfaction** (`IMPLEMENTS`) by matching method sets.

C++ translation units route the `.h` headers they reach through literal includes
to the C++ parser. With `[clang]` installed alongside the language extras, the
optional semantic pass adds member-call edges only between grounded symbols.
Overloads retain one name-based ID; virtual calls use the static target. Read the
`resolved N of M ... in K of T TUs` extraction summary as a coverage bound.
Missing headers, unsupported declarations and ungrounded targets remain misses;
[real-repository recovery is limited](docs/evals/clang-semantic-validation.md).

Perl codegen uses `perl -c` followed by owning tests and the whole `prove` suite.
Nested suites run recursively; `cpanm` is optional and its absence is logged.
A repository with `.perlcriticrc` additionally requires `Perl::Critic` for preflight.
See [Perl code generation](USER_GUIDE.md#perl-code-generation).

Ruby codegen follows the repository: RSpec or Minitest, and placement by its loading style —
the path Zeitwerk expects with no `require`, or `lib/<gem>/` required from the entry file.
Changed files pass `ruby -wc` (and RuboCop when the repository configures it), then the
owning tests and the whole suite run. A gem's explicit file list (`Manifest.txt`, a literal
gemspec `files`) gains the new files. See [Ruby code generation](USER_GUIDE.md#ruby-code-generation).

For measured graph precision and recall, see [BENCHMARK.md](BENCHMARK.md) or run
`orchestrator pkg accuracy` for the current numbers.

> Use `--language php` for PHP delivery. Existing PHPUnit layout and bootstrap settings
> are preserved; only changed PHP files are linted and changed tests executed. See the
> [PHP workflow](USER_GUIDE.md#php-code-generation) for Composer and legacy setup.

---

## 11. Troubleshooting

See [SETUP → Troubleshooting](SETUP.md#10-troubleshooting), then run
`orchestrator doctor` from the folder containing `.env`. For host discovery and
configuration paths, use [Install](#3-install) and [Credentials](#4-credentials).

---

## 12. Updating & uninstalling

The `uvx` line updates itself: `@latest` picks up each release on the next start. For the pinned variant, change the version in the line, or use [SETUP](SETUP.md#updating-and-uninstalling) for an installed engine. Refresh or remove the
plugin using your host's commands in [Install](#3-install); remove a raw server using
[its configuration entry](#4-credentials). Restart the host after either change.

Report issues at <https://github.com/synaptixs/spine>.
