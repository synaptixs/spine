<p align="center">
  <img src="https://raw.githubusercontent.com/synaptixs/spine/main/assets/spine-banner.png" alt="Spine — governed, provenance-grounded autonomous delivery" width="820">
</p>

<!-- mcp-name: io.github.synaptixs/spine -->
# Spine

**Turn requirements into reviewed, tested pull requests, with a human in control.**

Spine reads requirements from Confluence, Notion, Markdown or
[OpenSpec](https://openspec.dev), builds a deterministic graph of your target repo,
and generates code grounded in its existing structure and conventions. You can
inspect the graph and a build plan before spending model tokens, build locally,
then choose when to push a pull request for human review.

The product is **Spine**, its package is **`synaptixs-spine`**, and its command is
**`orchestrator`**. Comprehension supports fifteen front-ends: Python, Java, TypeScript,
JavaScript, C#, C, C++, Go, Rust, PHP, Perl, Kotlin, Ruby and SQL — plus a Gradle reader that turns `.kts`
build scripts into the module graph an Android app is assembled from — with the
matching parser extras installed.

```bash
uv tool install --python '>=3.12' synaptixs-spine
```

[SETUP.md](https://github.com/synaptixs/spine/blob/main/SETUP.md) owns prerequisites,
extras, credentials and troubleshooting. The base install is enough for the
Python worked example; add `[sdlc]` for builds or `[all]` for every language parser.
The agent plugins need no install: they start Spine through `uvx`
([AGENT_GUIDE, Install](https://github.com/synaptixs/spine/blob/main/AGENT_GUIDE.md#3-install)).

## Start here

1. **[Run the worked example](https://github.com/synaptixs/spine/blob/main/EXAMPLE.md).**
   Follow one real ticket in a public codebase, with reproducible output. Its
   comprehension steps need no credentials; the model-dependent build is marked.
2. **[Build a feature locally](https://github.com/synaptixs/spine/blob/main/USER_GUIDE.md).**
   Configure a model, inspect the plan, and use `--safe` for a local branch and diff.
3. **[Go live after review](https://github.com/synaptixs/spine/blob/main/USER_GUIDE.md#step-4--go-live-a-real-issue--pull-request).**
   Use `--live` to open a PR, then close the tracker loop after a human merges it.

To look at your own repo first, run `orchestrator state /path/to/repo`. It writes
nothing unless you request an output file. `orchestrator understand` builds the
reviewable `episteme/` knowledge base; it is the comprehension command that writes.

The optional `[clang]` extra adds C/C++ member-call edges between existing
symbols. Installing it enables the pass automatically, including through `[all]`.
For extraction without clang, use a fresh environment with `[languages]` or
`[c,cpp]`. Installation details and limits are in
[SETUP.md](https://github.com/synaptixs/spine/blob/main/SETUP.md#optional-extras).

## What is measured

The graph comes from parsers, with `file:line` provenance. CI scores its precision
and recall against a hand-labelled corpus, and checks for regressions. Those
fixture scores are bounds on the tested cases, not a promise that arbitrary code
has no missing or incorrect edge.
On the corpus, TypeScript `CALLS` recall is **0.81**; CI re-derives this figure
from the committed scoreboard.

On a pinned five-project bug corpus, with hybrid search (the default since it beat the old ranking
on 250 unseen SWE-bench issues) the fixing file appears in the top ten for **32 of 38** tickets, in
the top three for **26**, and the first guess is right for **22**. The lexical ranking alone scores 27,
19 and 13 (3.57.0 scored 23, 16 and 9; four of the top-ten labels are the answer now listing ten files
where it listed ten symbols). Those 38 are the labels the changes were diagnosed on; on 40
further labels from seven other projects, written before the changes were tried and not
independently, the top three went from 18 to 23 — a consistent direction, not a statistically
significant one. On 500 public Python issues from SWE-bench Verified
the fixing file is in the top ten for **0.668**, but a plain BM25 text search scores **0.702**: Spine is
not measurably better than text search there (not significant, and the direction favours text search). Ranking `investigate` on the ticket's title raised the top-three rate on 250 fresh issues from 46% to 54% (p = 0.013), still level with text search there. End to end, on a random sample of 100 SWE-bench Verified issues, Spine resolved **26 of 100** (95% interval 18.4–35.4%), counting parked and failed runs as not resolved; 29 of the 100 were parked before any code was written. That is not a Verified score, not a leaderboard figure, and not compared with any other system. The method, confidence
intervals, graph accuracy and limits are in
[BENCHMARK.md](https://github.com/synaptixs/spine/blob/main/BENCHMARK.md).

Controlled codegen runs measure whether grounding improves integration, including
an arm without the graph and tickets that already name their target file. Read the
[internal results](https://github.com/synaptixs/spine/blob/main/docs/specs/codegen-model-comparison-results.md)
and [external replication](https://github.com/synaptixs/spine/blob/main/docs/specs/external-repo-grounding-results.md)
for the models, commands, counts and limits.

C/C++ semantic recovery and runtime vary widely by repository. Repository-local
include roots can improve resolution, while missing standard/generated headers
and unsupported identities still limit it. Recovered pending-site fractions are
not whole-repository recall. OpenCV's measured median extraction takes 300.296 s
with clang versus 29.501 s without it; this suits batch work only when that cost
is acceptable. Some measured profiles gain no useful relationships. See the
[support contract](https://github.com/synaptixs/spine/blob/main/docs/evals/clang-semantic-release-readiness.md#support-contract)
and [five-repository evaluation](https://github.com/synaptixs/spine/blob/main/docs/evals/clang-semantic-step3b.md).

## What's new

**3.76.0 (current)** — Ruby is now written as well as read: `sdlc feature --language ruby` builds
plain-Ruby features into a new Minitest project or an existing gem, following its RSpec or
Minitest suite and its loading style — the path Zeitwerk expects, or a `require` from the entry
file — and adds new files to a gem's explicit file list so the built gem ships them. A Rails
application or engine is refused. See [Ruby code generation](https://github.com/synaptixs/spine/blob/main/USER_GUIDE.md#ruby-code-generation).
Two Python call-graph fixes ship with it: an import through a namespace `src/` (`from src.stock import reserve`) now lands on the repository's own code, and a call through a dotted module path (`import app.stock; app.stock.reserve()`) gets the edge the `as m` form always had. See the CHANGELOG.

**3.75.0** — Ruby and Rails. `pkg extract` reads Ruby (`[ruby]` extra): classes, modules and methods, a call graph that follows Ruby's own method lookup, a Rails app's routes as endpoints linked to their controller actions, and its ActiveRecord models and `db/schema.rb` as a reconciled data layer. Measured on a large Rails app: 709 routes, 673 linked to their action; 155 of 159 models matched to their schema table.

**3.74.1** — The requirements check no longer stops a bug ticket on names from the reporter's own example code: a keyword argument (`filter(product_id="")`), an attribute their class reads, a table in the SQL they quote, a frame in their traceback, or a placeholder quoted after "e.g.". Such a name is matched exactly, and prose, labels, bullet lists, links and program output never count, so a criterion claiming code the example does not show still parks. On every past benchmark park replayed, 32 → 21; all 8 targeted runs proceed and the 11 that should park still do. One case no longer parks: an example calling a function the repository lacks, with a criterion claiming that same function. See the CHANGELOG.

**3.74.0** — A model can write the design: with `SDLC_MODEL_DESIGN=1`, `sdlc autorun` shows the configured coding model what research found — landing sites ranked by hybrid search, the root-cause analysis and the code — and the model writes the root cause, the smallest change, the files and the tests. Search finds where; the model decides what. The rules design stays the floor, and any failure falls back to it. It costs one model call per run, on the run's own budget (about $0.26 with claude-opus-5). It is **off by default**: in two tests on SWE-bench Verified it came out ahead (33 against 28 of 50 issues; then 4 to 2 with Claude and 2 to 1 with GPT on the 14 fresh issues run), but on too few issues to prove a gain. `orchestrator design --llm` and MCP `design_change(use_llm=true)` now use the same evidence-based design. See the CHANGELOG.

**3.73.0** — `sdlc autorun`'s research step now ranks with hybrid search, as every other stage has since 3.70: on 194 saved specs the first file it names is one the real fix changed for 135, against 75 before. The evidence says which search legs ranked it and what found each landing, and `orchestrator doctor` has a **Research search** row. This changes what research reports, not the files the design proposes; its effect on issues fixed is not measured. `SPINE_HYBRID_AUTORUN=0` restores the previous evidence byte for byte. See the CHANGELOG.

**3.72.0** — A command that a test runs through `CliRunner().invoke` is no longer reported as untested. Spine now records each typer or click command as a `CLI` endpoint with the handler behind it, and the test that runs it by name. `regression_gaps`, `orchestrator regression`, the `understand` pages and the build document call such code "reached through CLI dispatch — not traced": not a gap, and not claimed as covered either, since a usage error can stop the test before the handler runs. The `understand` API-surface page lists commands in their own section.

**3.71.0** — Codegen in an existing TypeScript repository works the way that repository does: its own test runner (Jest, Vitest, Mocha and others, read from `package.json` and its config files), its own test folder and file suffix, and its own import style; it can no longer add a dependency that nothing will install. Plans say only what Spine measured: a plan keeps the root cause its ticket states, labels the files it took from the ticket instead of trusting them, and §12 stops scoring a guessing plan high. The graph is more accurate: TypeScript and JavaScript calls through a barrel or a CommonJS re-export reach the declaration, an expression-bodied arrow draws its calls, and separate C/C++ programs keep same-named functions apart. `regression_gaps` answers for the symbol you named, the walkers ask git once per run, one unreadable file no longer loses the whole graph, and the graph cache is capped at 2 GB (`ORCHESTRATOR_PKG_CACHE_MAX_MB`). A first run is smoother: `orchestrator init` keeps `.env` git-ignored, `doctor` shows the model each stage will call, and codegen asks each model for no more output than it allows. Run records, approvals and test logs now live in `~/.local/state/spine/runs` rather than the temp directory, and an editor build shows its test logs. **Upgrade note:** approved plans read as stale once, so re-plan and re-approve; a terminal and an editor see the same runs only once both run 3.71.0. See the CHANGELOG.

**3.70.0** — Hybrid search is on by default. `investigate`, `rca`, `design`, the build plan and `autorun` rank a ticket's words against symbol names, their source text, their meaning (with the optional `semantic` extra and a pinned local model) and the graph around the best matches, and each result says what found it. It was switched on only after a pre-registered read of 250 unseen SWE-bench issues: `investigate` found a fixing file in its top 10 for 234 of 250, against 170 before. `orchestrator setup` registers Spine in Claude Code and Codex in one command, and the graph now records which symbols are test code, read the same way by every part of Spine. **Upgrade note:** a plan approved on 3.69.0 reads as stale once, so re-plan and re-approve; cached graphs rebuild once (cache format v5); the first hybrid run on a large repository embeds its symbols and can take minutes. See the CHANGELOG.

**3.69.0** — Compare solutions before you build. A change's `design.md` can list candidate options, and `openspec options` (MCP `requirements_options`) measures each against the code with no model: the anchors it resolves, the callers it reaches, the untested code it touches, and the docs bound to it. It recommends one by a printed rule that favours the smallest, safest change, and the choice you record is what a build from the change reads. `--generate` asks a model for 2–4 options in one call, capped and approved by its estimate. A greenfield idea is framed once with `openspec frame` and drafted as one change per capability, each inheriting the framing's why, and a change drafted from a ticket or written by hand now gets its why through `openspec answer`. Also fixed: a plan's header says what deriving its spec spent, the build document the editor and the terminal share names no command-line flag, and `sdlc_plan` with `extract: false` refuses a source kind it cannot read.

**3.68.1** — Tests now count as callers in TypeScript and JavaScript. Every call a mocha, jest or vitest test makes sits in top-level `describe`/`it` callbacks, which the graph never read, so `regression_gaps` called tested functions untested; the file is now their caller, and on one extension repository all 170 test call sites gained an edge (4 before) and the functions a test reaches went from 7 to 70 of 160. The graph also skips build output that git ignores (a compiled `out/` no longer doubles every symbol), and the knowledge base tells test code from product code by the same rule as `regression_gaps`. See the CHANGELOG's upgrade notes: a TS/JS plan approved earlier reads as stale once, and a committed `episteme/` changes on the next `understand`.

**3.68.0** — Plan from a requirement over MCP. `sdlc_plan` now takes a `source` — a Markdown file (`file://…`), a Jira ticket, or a Confluence or Notion page — instead of a spec, and plans it exactly as `orchestrator sdlc plan --source` does: the same spec, the same document, the source text saved for the criteria check. Deriving the spec runs Spine's intake model on the key in the repository's `.env`, unless it was derived before and the source is unchanged, and every answer says what it spent. `extract: false` only says whether the spec is cached and lists the source's intents, spending nothing; a source with several intents and no `intent_id` returns them and plans nothing. Callers that pass `spec` see no change.

**3.67.1** — A rejected build can be built again. When a build parked on its budget or on a "build anyway?" question (or a build waiting for review whose process has died) is rejected, the run is now marked `abandoned`, with who rejected it and why, and its plan can be built again. Before, the run stayed parked and that plan could not be built from the editor at all. Approving such a build now tells you to resume it. `sdlc_builds` rows also say whether the editor started the run (`from_editor`): only those can be resumed from the editor.

**3.67.0** — Build an approved plan from your editor. Three new MCP tools, at the `build` level, start a build of an approved plan in the background from the checkout you have open (`sdlc_build`), list its runs or show one with the diff it wants reviewed (`sdlc_builds`), and approve or reject that diff (`sdlc_build_decide`) — only the diff you were shown. A build is always safe: it commits on a local branch in Spine's own worktree, never pushes, and never writes to your checkout. `sdlc autorun --gate park` lets `--review` wait for that approval instead of a terminal prompt. The levels now show 19, 23 and all 39 tools.

**3.66.0** — Review a plan and approve exactly what you read. A new read-only tool, `sdlc_plan_document`, returns a build document as it stands: its text, the digest an approval binds to, whether it is approved, rejected or stale (changed after the decision), and whether you may approve it — or lists the repository's plans. Pass that digest to `sdlc_approve` as `expected_digest`, and a plan that changed after you read it is refused, with nothing recorded. This is what an editor needs to show a plan and its Approve button.

**3.65.0** — Company sign-in goes live, and four MCP tools work again. The shared server was signed in to with Entra and Okta from VS Code, the Claude app and the Codex app; Entra needs the new `ORCHESTRATOR_MCP_ADVERTISED_SCOPES`, a refused sign-in now says why in the container's log, and `deploy/` ships a tested app guide and central rollout files. Behind a company login a plan's approval is recorded under the signed-in person, never a name the app types. `sdlc_plan`, `investigate`, `understand_repo` and `pkg_joins` no longer fail on their own output types — `sdlc_plan` had failed on every MCP call since 3.32.0 — and the per-person audit no longer records such a failure as `ok`.

**3.64.0** — Choose how much of Spine an AI app sees, and add it in one step. The MCP server now shows the PKG tools only by default (`ORCHESTRATOR_MCP_LEVEL=pkg`; `plan` adds the build document and its approval, `build` everything — the old list), and every app — Claude Code, Codex, VS Code, Gemini CLI, Cursor — starts Spine with one `uvx` line, so nothing needs installing first. A new `file_insights` tool answers for every function and class in a file in one call (callers, untested reach, untraced calls), for editors showing counts above the code. The server also keeps the loaded graph between calls: on a ~1,000-file repository a call after the first takes 0.10 s instead of 2.9 s, and 0.21 s instead of 10–13 s while files are being edited. For a team, one shared server now takes company-login tokens (Entra, Okta, Google or any OpenID Connect provider), serves only the repositories its admin lists, records every call against the person, and ships as a container (`ghcr.io/synaptixs/spine-mcp`). **Behaviour changes:** a host that listed every tool now lists the PKG tools (set `ORCHESTRATOR_MCP_LEVEL=build` for the old list), and `orchestrator-mcp --http` on a non-loopback address refuses to start without `ORCHESTRATOR_MCP_REPOS` (`--allow-any-repo` for a server only you use). [Changelog](https://github.com/synaptixs/spine/blob/main/CHANGELOG.md).

**3.63.1** — Patch release of fixes found by re-measuring runs that ended with no patch because their own tests could not run or be read. A file the model creates that would hide a module is dropped and told why instead of ending the run; the own-test rescue reads coloured pytest output, a failed class fixture and sympy's own test runner, and no longer undoes itself when no test file is left to select; and the blast radius no longer rescans every edge for every node it reaches, which had left two sympy runs silent until the wall clock killed them. A change `openspec draft` wrote now reads back as the criteria it was drafted from. Measured: 6 of 13 such R2 runs resolved when run again (R2: 0 of 13), but only one of the six shows a fix acting; used instances, not a rate.

**3.63.0** — The context-budget check now weighs the files the design will actually propose, not an estimate of them, so a ticket is no longer refused for files the fix does not need. In the autorun path the design is deterministic, so the gate asks the same function the design stage uses (paths the ticket names, then modules it names, else the landing reading), and the build document gives the same verdict. The refusal line moves from 1.5x to 2.0x the 200,000-byte budget (300,000 to 400,000 bytes); between 1.5x and 2.0x the run proceeds with the existing "files will be excerpted" warning. Measured on used tickets, one run each, so counts and not a rate: of 40 fresh tickets the old estimate parked 5, four of them for files outside the fix; on a replay of 17 tickets earlier runs had parked, 15 passed the gate and the official grader resolved 9 of 17 (9 of 13 submitted), with no edit-anchor failures. It was uneven and costly: one ticket took four attempts ($20.46) because a resumed run restarts the pipeline, and the two largest designs (2.5x and 2.8x the budget) still produced no patch. Not a Verified score, and no overall improvement is claimed. Details in the [CHANGELOG](https://github.com/synaptixs/spine/blob/main/CHANGELOG.md).

**3.62.0** — A run that is lost on the tests it wrote itself no longer has to fail. When every failing test is one the run wrote, the run first gets one repair turn on those files (labelled "not proof"), then the rescue withdraws them and releases the change labelled unproven (a live PR opens as a draft); a test that imports a library the environment lacks is withdrawn on the first red run without a refine. A person can be asked once when the repair fails (`sdlc autorun --ask-minutes N`, answered with `sdlc runs approve <id> --choice …`; off by default), and `sdlc runs interventions` reports every answer per diagnosed cause. `SDLC_OWN_TEST_RESCUE=0` and `SDLC_OWN_TEST_REPAIR=0` restore the old stop. On 23 SWE-bench Verified instances already used in development whose runs had stopped on their own tests, one run each, the merged code released a patch in 17 and the official grader resolved 11 of those 17 — a count on a development set, not a rate; the rescue is a net, not a fix (untouched green 7 of 10, repaired 3 of 4, rescued 1 of 3). [CHANGELOG](https://github.com/synaptixs/spine/blob/main/CHANGELOG.md).

**3.61.0** — Every live PR now carries a proof bundle: a "Spine proof bundle" section says what the run checked (the acceptance judge's verdict per criterion, the tests and what failed before the change, the required behaviours, work the run withdrew, the risk reading, the automated review) and what it did not, with cost and three SHA-256 hashes, and `sdlc autorun` writes `proof-bundle.json` beside its other artifacts; nothing in it is blank or marked "verified". The text the run and the ticket put in the PR body can no longer act on someone else: on GitHub's render-only endpoint the old formulas produced 4 images and mention links to real accounts (a bare `@dataclass` is one), the fix produces none, and code spans and fenced blocks stay as written. Also: a name the repository cannot own (`None`, `os.getcwd`) no longer parks a bug ticket, the blast radius sees a moved file or one in a new directory, and a deterministic intake-quality score ships (no product behaviour change). **The 26 of 100 above was measured on 3.60.0 and has not been re-measured.** See the
[CHANGELOG](https://github.com/synaptixs/spine/blob/main/CHANGELOG.md).

**3.60.1** — Intake no longer writes the reporter's code as an acceptance criterion. On a bug report the extraction prompt now takes only the reporter's own "should" sentences as criteria and sends code, commands, sessions and tracebacks to a new `reproduction` field that codegen still reads; the spec writer proposes Given/When/Then criteria from the report's own words, each tagged with the sentence it rests on, and the service relabels any tag that is not a real quote of the report. In a replay on 25 of the 100 sampled issues (a diagnostic, not a resolving rate), the validity gate stopped parking 11 of the 17 issues it had parked on a name from the reporter's example. **The 26 of 100 above was measured on 3.60.0, before this change; it has not been re-measured.** A bug report with no stated expectation now has no stated criteria, and the acceptance judge skips when there are none. See the
[CHANGELOG](https://github.com/synaptixs/spine/blob/main/CHANGELOG.md).

**3.60.0** — The first end-to-end number is published: on a random sample of 100 SWE-bench Verified issues, Spine resolved **26 of 100** (95% interval 18.4–35.4%), counting parked and failed runs as not resolved. It is not a Verified score, not a leaderboard figure, and not compared with any other system; 29 of the 100 were parked before any code was written (`BENCHMARK.md`). Running it exposed four gate defects, fixed here: the validity gate weighs the files codegen is shown rather than the whole landing set (B89), the coverage gate ignores comment-only changes and withdraws an untested file instead of failing the run (B91), the acceptance judge no longer fails on a copied transcript (B92), and the validity gate no longer parks a bug over the reporter's own example (B93). `investigate` now ranks landing sites on the ticket's title with the body breaking ties (top-3 on 250 fresh issues 46% → 54%, p = 0.013; still level with a plain text search). A yes to "build anyway?" is read on `sdlc autorun --resume` (B12), and the refine loop stops after two edits that leave the failure unchanged (B80). The SWE-bench localization harness is in `scripts/swebench_localization/`. See the
[CHANGELOG](https://github.com/synaptixs/spine/blob/main/CHANGELOG.md).

**3.59.0** — Start-node search ranks the fixing file higher and shows ten files rather than ten symbols (top-3 on the 38 pinned labels 16 → 18, top-10 as shown 23 → 27). The run budget now counts a model whose price Spine does not know — GPT-6 and the Claude 5.5 family had recorded $0 and could never trip it — as an estimate (`SDLC_UNPRICED_USD_PER_MTOK`, default `5,25`), with `SDLC_MODEL_PRICES` for exact prices; the cap also covers intake and the MCP and remediate entry points. GPT-6 models route correctly, codegen's file list is requested as native structured output, and a localization gate runs in CI. Graph fixes: Java enums, C# statics, Python shadowed imports, Kotlin nested classes, cross-repo re-exports and `bin/` directories. **Upgrade note:** a plan approved on 3.58.0 reads as stale once — re-plan and re-approve. See the
[CHANGELOG](https://github.com/synaptixs/spine/blob/main/CHANGELOG.md).

**3.58.0** — A C# run now judges only what it caused. It takes a pre-change baseline, leaves failures the repository already had out of what refine reads, reads build errors that carry no position, and ends `VERDICT: BLOCKED` (exit code 2) before spending anything when the repository's build is red or the machine cannot build it. Codegen keeps every model call and test run of a run, runs a project's tests through `SDLC_TEST_COMMAND`, and no longer rewrites compatible Python into syntax the repository's declared Python cannot run. A SWE-bench Verified harness runs the pipeline on benchmark instances. See the
[CHANGELOG](https://github.com/synaptixs/spine/blob/main/CHANGELOG.md).

**3.57.1** — OpenSpec drafts preserve the stated problem, users, outcome, non-goals, and structured source title. The feature runner excludes benchmark test scratch from application coverage, and acceptance review sees the tracked changed lines before bounded source excerpts. See the
[CHANGELOG](https://github.com/synaptixs/spine/blob/main/CHANGELOG.md).

**3.57.0** — `blast_radius` and `explain_symbol` stop hiding what they cannot trace. A name shared by many symbols now details the first 7 and reports `match_count` and `truncated`, and a qualified name such as `FactStore.summary` selects one; the "Called by" line says it counts only callers the graph can type; and for a Python function both tools return `unresolved_calls` — same-named call sites the graph could not bind to a receiver type, each with its receiver's source text — a hint that never changes `caller_count`. Other languages report `null` and a note, never `0`. **Upgrade note:** the first run after upgrading re-extracts each cached repository, and the new data is a `.unbound.json` file beside each cache entry. See the
[CHANGELOG](https://github.com/synaptixs/spine/blob/main/CHANGELOG.md).

**3.56.0** — Spine checks requirements, not only builds from them. `orchestrator openspec check`
is a deterministic clarity gate (stated problem, named users, observable outcome, every open question
answered or deferred to a named owner) that also lists which criteria already name code that exists;
`openspec answer` records an answer under its question with the channel Spine observed; both are
available as MCP tools. No new model call anywhere in it. A malformed structured response from the
model now gets a bounded corrective retry instead of ending a codegen run. **Upgrade note:** a cache
entry written with why-fields is a miss for an older Spine, so an approval granted on that spec goes
stale there; caches without why-fields read and write exactly as before. See the
[CHANGELOG](https://github.com/synaptixs/spine/blob/main/CHANGELOG.md).

**3.55.0** — Extensive Rust support on supported hosts. Async/Tokio,
procedural-macro source boundaries, `no_std`, and one non-default Cargo feature
have pinned corpus and real-repository evidence; Rust facts retain 1.00 precision
across all 14 hand-labelled cases. Cargo codegen now identifies missing targets,
linkers, and custom JSON target files before running. The three known cross-module
`CALLS` misses, macro expansion, type-aware dispatch, full feature matrices, and
embedded firmware execution remain explicit limits. See the
[validation record](https://github.com/synaptixs/spine/blob/main/docs/evals/rust-extensive-validation.md).

**3.54.0** — required-behavior gates, and Core Rust support signed off. A project
opts in by committing `.spine/required-behavior.yaml`: checks the model does not author and
cannot edit away, re-verified after every refinement in `sdlc feature`'s native loop —
closing the ONTM-4 gap where a generated test passed without exercising a feature's real
default wiring. `[rust]` comprehension (Cargo topology, precision-safe local calls) and
Cargo-aware codegen/build/test are both signed off for supported hosts; the installed
parser's upstream grammar error is closed by pinning `tree-sitter-rust-orchard`.
**Upgrade notes:** a legacy project without a manifest takes the exact code path it took before —
opting in is additive, not a breaking change.

**3.53.0** — Python's call graph reaches through a typed variable, and a locked
`pyjwt` closes ten published advisories. A parameter annotation, a local assigned once from a
constructor, or a `self.attr` typed by a class annotation now gives a method a caller in the
graph (`blast_radius`, `impact_of`, `docs_for` and codegen's `refine` all see it): +2,077
`CALLS` edges on this repository, precision held at 1.00 with a decoy-backed corpus case.
Concurrent `sdlc` features on one worker no longer switch each other's codegen guards off.
**Upgrade notes:** a plan grounded in a method that gained callers can read as changed —
re-approve it; `pyjwt` moves to 2.15.1 (ten advisories against the old pin).

**3.52.0** — docs in the blast radius, and codegen that stays in scope.
`blast_radius`, `explain_symbol` and `docs_for` list the doc sections that describe a symbol: the
repository's own, plus Confluence and Jira pages and any RAG system's chunks pulled over MCP
(`orchestrator mcp ingest-docs`, a `docs:` block in `.spine/repos.yaml`). `${VAR}` in `mcp.json`
headers and urls is read from the environment, so a token need not sit in the file. Codegen no
longer edits files a ticket is not about (on OpenAI models it used to touch 6–9 per run), and refine
can fix lint and type errors in the tests it wrote without dropping their asserts. **Upgrade notes:**
a plan whose ticket names a module can read as changed and needs approving again; a literal
`${NAME}` in an `mcp.json` header or url now needs `NAME` set, or `$${NAME}`.

**3.51.1** — a sandbox fix. `run_python_analysis` on the local sandbox enforces its
time limit twice, as wall-clock time and as a CPU-time limit, and a busy loop reaches both at
once. When the CPU limit won, about one run in six, the tool raised `ProcessLookupError` or
returned exit `-24` with an empty stderr. It now reports exit `124` and `timeout after Ns` either
way, adding `of CPU time` when the CPU limit stopped it.

**3.51.0** — `--layout auto` never scaffolds a second project beside code it cannot
place, in any language but SQL. 3.50.0 stopped this for Python; C#, TypeScript, Java, Kotlin, Go, C
and C++ now stop too, with exit 2 and the build file they looked for (no `.csproj`, no `go.mod`, …).
A TypeScript, Go, C or C++ project below the root (`frontend/package.json`, `svc/go.mod`,
`native/CMakeLists.txt`) is followed rather than refused, and its dependencies install and tests
run in that directory. `sdlc plan` warns before the Build that it would stop. **Upgrade notes:** a
Build that used to scaffold beside existing code now exits 2 — pass `--layout existing` or
`--layout new`; plans for such repositories gain a finding and need approving again.

**3.50.0** — field fixes for .NET and Python builds. A workspace base that git can no
longer read is rebuilt instead of failing every run, and bases move from `/tmp` to
`~/.cache/orchestrator/sdlc-workspaces`, one per repository. C# code declares the project's own
namespace (its `<RootNamespace>`), an illegal `namespace`/`using` line is refused before it is
written, and refine leads with the compiler's first error. A Python run takes a test baseline first
and judges only the failures it caused, and follows AWS SAM and top-level-module repositories. Plans
report files the spec invents and criteria nobody stated, and stop rating a keyword guess "high".
**Upgrade notes:** `--layout auto` on Python now stops rather than scaffold beside existing code;
approvals made before the upgrade read as stale once; run `sdlc plan --refresh` for tickets cached
earlier.

**3.49.0** — plans that say what they were built from, and a way to rebuild them.
`--follow-links` now reports how many linked Confluence pages actually reached the spec — whole,
cut, or left out by the extractor's 60,000-char budget — instead of how many were fetched, with a
warning when any did not fit; `autorun` and `investigate` report it too. New `sdlc plan --refresh`
re-extracts a cached spec (ticket-only or `--follow-links`) and says when that stales an approval.
Past 20 attachments the extractor again reads exactly what 3.44.0 did. **Upgrade note:** Spine
3.44 or older deletes `--follow-links` cache entries if run on the same cache.

**3.48.0** — `sdlc autorun --live` opens its pull request *after* its own review,
with the review's fixes committed in it; a review that does not finish clean opens a **draft** PR
saying why and exits 1 instead of ending `done`. `SDLC_RUN_BUDGET_USD` now caps `sdlc feature` and
`sdlc autorun` too ($25 by default, `0` disables) — **upgrade note:** an uncapped run that spends
more now stops; set the variable to raise the cap. The Java/C# type lookup also sees every binding
closer than the one it used to find (local classes, anonymous-class bodies, qualified heads, member
types an external base declares) — on guava 16 edges moved, all 16 now right.

**3.47.0** — Java and C# graphs that say who calls what. A call through a typed
receiver — `_service.Do()` through a field, `repo.Load(id)` through a parameter, a typed local — now
lands on the member the declared type means (on a .NET service, 2,427 of 2,427 resolvable calls,
from 0), and `new Foo()` is a call to `Foo`, so a class's `blast_radius` lists who creates it.
ASP.NET Core DI registrations become `PROVIDES`, and `blast_radius` reaches an implementation's
callers through the interface it implements — reported apart, since they *may* reach it. Anything
the compiler would find ambiguous, or whose type is not written, is refused rather than guessed.

**3.46.0** — graphs that say who really calls what. A Python call through a re-export
(`from app import Store`) now lands on the symbol that defines it instead of a phantom
third-party twin — on Spine's own graph that moved 1,271 calls to their real targets — and
`pkg verify` warns on any `phantom-symbol` left. Kotlin: a file whose one-line body tripped the
parser is recovered instead of losing everything after it; wildcard-imported Room entities and
cross-file same-package extensions resolve; and a bare call inside `with(x) { }` is no longer
pinned on the enclosing class (17 invented self-calls gone from the Android validation app).

**3.45.0** — a plan's criteria are checked against the whole ticket. `sdlc plan
--source` now reads the ticket fresh at every plan with **every attachment in full** (up to 20),
while the AI that writes the spec still reads the same bounded summary — so nothing already
approved moves. `--follow-links` also reads the **Confluence pages a ticket links to** (at most
5, refusing without Confluence access rather than reading less than you asked for). A Jira ticket
read through an MCP server now carries its comments, links and attachments like one read over
REST. An unreadable ticket is a clean error, not a traceback. **Removed:** `sdlc plan --out` and
`sdlc approve --out`, as 3.44.0 announced.

**3.44.0** — an approved plan is the plan that builds. `sdlc plan` → `sdlc approve`
→ `sdlc autorun` could refuse a plan nobody had changed. Writing the plan into `.spine/plans/`
made the repo look modified, so the gate refused the approval it had just been given — the
exact sequence the `spine-sdlc.yml` build job runs. A Bug that matched no code lost its
approval because the gate forgot the issue type. `--spec` with `--source` crashed. All three
are fixed: the spec stays the requirements and the ticket is read, with no model call, for the
criteria check. A Jira ticket read through an MCP server now says it is the description only.
`sdlc plan --out` and `sdlc approve --out` are deprecated — a plan written elsewhere is one
`autorun` can never build — and go in 3.45.

**3.43.1** — a Python fix. A repository whose `src/` is a package — it has an
`__init__.py`, and the code imports `from src.services.x import …` — got a graph with no
in-repo imports: module ids dropped `src.`, the imports kept it, and nothing joined, so
`pkg verify` reported nearly every module as imported by nothing. `src/` is now stripped only
when it is a plain source root; a package `src/` keeps its name. The standard src layout is
unchanged.

**3.43.0** — JavaScript, the 13th front-end. `.js`, `.jsx`, `.mjs` and `.cjs` used to
reach the walker with no front-end and produce nothing: `express` and `react-boilerplate`
extracted to zero nodes. They now extract CommonJS `require` and exports, JSX, Express routes
and a Sequelize data layer, on the existing `typescript` extra — no new install. A `.ts` file
importing a `.js` one resolves across the pair.

The hard part is CommonJS: a module's exports are whatever its code assigns, so each module is
read into one of three tiers — **readable**, **names-known** or **opaque** — and a call into it
is trusted only as far as its own file says. Twenty hand-labelled corpus cases: precision **1.00**
on every node and edge kind, `CALLS` recall 0.97, and zero dangling edges on four real
repositories. Codegen for JavaScript is not part of this.

Also fixed, in TypeScript as well: `import './mod.js'` and `from '..'` no longer mint modules no
file declares, and a member call on a rebound name no longer resolves through the file's
namespace. `sdlc plan` now prices from the LiteLLM map that ships, so the same commit always
writes the same build document.

**3.42.0** — a round of Kotlin precision work, and a gate that was punishing
honesty. Six reported Kotlin defects are closed, including an extension call that resolved onto
an id nothing declares: comparing receiver *names* refused every subtype receiver, so
`fun NavController.navigateToSearch()` called on a `NavHostController` — the standard Compose
pattern — lost its real edge and gained an invented one. Four of those on the Android
validation app, with every gate green, because the fabricated edges *replaced* true ones rather
than adding to the count.

Alongside them, the accuracy gate no longer fails a build for **writing down a known
limitation**. Labelling a `known_gaps` entry lowered the recall ratio with nothing about the
extractor having changed, and the only remedy was regenerating the baseline — which accepts
everything that moved. Corpus recall is now gated on *unexplained* misses instead, the published
score is untouched, and enforcing that a gap must name an edge actually missed turned up four
dead entries, three of which were quietly paying for two real misses nobody could see.

`scoreboard.json` is version 2 as a result: run `orchestrator pkg accuracy --scoreboard` once
after upgrading.

**3.41.0** — a drafted spec now ships with the code's facts. `openspec draft` could
not see a repository: its whole signature was `--source/--out/--refresh/--overwrite`, so a draft
could only restate the ticket more formally, and its task list was the same two checkboxes for
every change ever drafted. Pass a repo path (or `--repos`) and the proposal carries where the
change lands with `file:line`, each stated criterion bound against the graph, and the criteria
that name code which **already exists** — evidence for a human, never a verdict, because a run
reporting a criterion met having changed nothing is the failure this is built to catch. The task
list becomes one checkbox per criterion, with the model's own suggestions kept in their own
labelled group. **It does not improve the prose:** the requirements are still written from the
source document alone, and the point is that you can now tell which half is which — a line with
no `file:line` has been checked by nothing. Absence is stated in four distinguishable ways,
because a reader who cannot tell *"we looked and found nothing"* from *"we never looked"* will
assume the flattering one: a language Spine has no front-end for yields zero nodes and looks
exactly like a repository with nothing to find, and a draft taken from an uncommitted tree says
so **in the file**, where a stderr warning would have scrolled away.

**3.40.0** — the briefs stop pointing at code and start showing it. `investigate` and
`root-cause` rendered the graph's index — symbol names, `file:line`, caller counts — and
contained **zero lines of source**, so a reader opened the files the brief had already located.
Each landing site now carries the code at its line and says whether a test reaches it; a
root-cause report quotes its fault site, so "ranked by evidence, not asserted" means the
evidence is on the page. A landing the brief itself calls **weak** gets neither — on a real
ticket the first attempt spent two excerpts on DTOs matched on a three-letter fragment and
printed "no test reaches this" in bold on all ten rows, which is a signal that has stopped being
one. Where the graph cannot answer, the brief says nothing rather than accusing: a front-end
that emits no call edges has not proven an absence of tests. And a merged multi-repo brief reads
each repository's own `episteme/` under its key, so the mode a cross-cutting ticket needs is no
longer the only one with no project knowledge.

**3.39.0** — a run now builds in the project the ticket is about. In a solution with
several projects the target used to be whichever one sorted first, so a WebApp ticket scaffolded
into an API client and failed six test runs against a type that project cannot even see. Spine
picks the project holding the files the plan names, else the one with the most source in that
language, and says which rule it used; `--package-name` now **retargets** rather than merely
renaming, so a human can overrule it. Java multi-module builds resolve at all — at any depth —
and Kotlin scope functions are refused by name *and* shape, so `r.run()` keeps its edge while
`m.let { }` stops inventing one. Two CI guards that could be skipped rather than passed are
closed.

**3.38.0** — two field reports from a React Native engagement, and the build document
stops flattering itself. A vendored `ios/Pods` is no longer walked, and a symlinked file keeps its
own path — so `node_modules` cannot return one header at a time through CocoaPods' public headers.
`--language auto` weighs what most of the source **is** rather than what merely exists, so one build
script no longer scaffolds a Python package into a React Native app. The coverage probe asks only
what a test could answer and names what it excluded; a test the run itself wrote to cover a gap is
**withdrawn and said so** rather than chased until the budget dies. Section 12 no longer scores the
brief agreeing with a design taken *from* that brief, and section 8's `stated` is earned by matching
a whole line of the ticket. Retrieval reads a ticket's inflections, so "account deletion" reaches
`DeleteAccountScreen`.

**3.37.0** — two field reports from a C#/.NET engagement, both diagnosed to defects
and both now fixtures. **Blazor components** enter the graph: `.razor` is read as line-aligned C#
through the C# front-end (no new grammar or extra), every symbol on its true line, with
`corpus/csharp/razor` at precision 1.00 / recall 1.00. A file in a shared namespace is no longer
reported "absent from the knowledge graph"; the spec writer no longer drops the identifiers a
ticket named, and a ticket can name its file in any language, by path or bare name. Retrieval
carries its evidence and floors weak hits, so an all-weak ticket says *locate the change before
building* instead of proposing five confident wrong paths. Jira attachments are read on intake,
not only named.

**3.36.0** — **Kotlin**, as the 11th language and the 12th front-end: `.kt`
comprehension and a typed-receiver call graph, Room entities and Retrofit calls (so an Android
app joins a backend as a cross-repo consumer), Compose navigation as routes, Hilt wiring through
a new `PROVIDES` edge kind, Ktor and Spring MVC routes — the Spring half shared with the Java
front-end, which had read JAX-RS only — Kotlin Multiplatform source sets, and codegen for both
Kotlin/JVM and Android on a new Gradle test runner that also gives *Java* codegen its first
Gradle support. `.kts` build scripts are read as a module graph rather than parsed as source.
Install with `pip install 'synaptixs-spine[kotlin]'`.

**3.35.0** — two additive features. An optional C/C++ semantic pass
(`pip install 'synaptixs-spine[clang]'`) resolves member calls the CST cannot, adding edges
only between symbols already in the graph — ids, nodes and determinism unchanged; the
standard library stays out of reach. And `pkg export --format cypher` loads the graph into
Neo4j, Memgraph or any openCypher store for the traversal questions the flat projections
cannot answer — transitive closure, cycles, shortest path.

**3.34.2** — maintainer tooling: a generic plan skeleton every development
plan starts from, and a roadmap-currency gate that can check a plan kept outside the
checkout. No engine changes.

**3.34.1** — documentation has one home per task: [AGENT_GUIDE.md](https://github.com/synaptixs/spine/blob/main/AGENT_GUIDE.md) replaces the two
host guides (its MCP tool inventory is generated and gated), [SETUP.md](https://github.com/synaptixs/spine/blob/main/SETUP.md) owns installation and
credentials, [USER_GUIDE.md](https://github.com/synaptixs/spine/blob/main/USER_GUIDE.md) the
everyday build, and [OPERATIONS.md](https://github.com/synaptixs/spine/blob/main/OPERATIONS.md)
the pipeline and dashboard walkthrough. No engine changes — the wheel is identical to 3.34.0.

**3.34.0** — Perl ships comprehension and codegen: packages, inheritance,
calls, Mojolicious/Dancer2 routes and DBIx::Class entities; builds use `perl -c`,
configured `Perl::Critic`, then `prove`, with optional `cpanm`. A single toolchain
registry now owns language dispatch, protected by **8 of 8** caught mutations.
Greenfield and brownfield validation is recorded in the
[Perl roadmap](https://github.com/synaptixs/spine/blob/main/docs/specs/perl-codegen-roadmap.md).

Full release history: [CHANGELOG](https://github.com/synaptixs/spine/blob/main/CHANGELOG.md).

## Capabilities

✅ shipped · 🟡 partial or operator-gated · 🔬 experimental, off by default.
Commands below use the `orchestrator` prefix. All flags and detailed behavior are
in [CLI_REFERENCE.md](https://github.com/synaptixs/spine/blob/main/CLI_REFERENCE.md).

| Capability | Status | Command or reference |
|---|---|---|
| Requirements → specs → tracked backlog; OpenSpec intake and write-back drafts; a deterministic clarity check on requirements, with recorded answers; candidate solutions compared against the code, with a rule-based recommendation and a recorded choice | ✅ | `ingest`, `backlog`, `openspec draft`, `openspec check`, `openspec options`, `openspec answer` |
| Reviewable build document; digest-bound human approval before code | ✅ | `sdlc plan`, `sdlc approve`, `sdlc autorun` |
| Research evidence, code-bound acceptance criteria, validated design references | ✅ | `sdlc autorun`; evidence persists even when a run parks |
| Local feature build, live PR, review feedback, post-merge tracker completion | ✅ | `sdlc feature --safe` / `--live`, `address-review`, `complete` |
| Durable multi-feature pipeline and approval dashboard | ✅ | `sdlc run`, `up`; [Operations](https://github.com/synaptixs/spine/blob/main/OPERATIONS.md) |
| Inspect the execution graph, node results and selected workflow | ✅ | `sdlc explain`, `sdlc workflow` |
| Python, Java, TypeScript, C#, C, C++, Go, Rust, PHP, Perl, Kotlin and Ruby comprehension/codegen | ✅ | `pkg extract`, `sdlc feature --language`; [toolchains](https://github.com/synaptixs/spine/blob/main/AGENT_GUIDE.md#10-language-support--toolchains) |
| Optional C/C++ member-call enrichment between grounded symbols; measured coverage limits | 🟡 | `[clang]` (also in `[all]`); [validation](https://github.com/synaptixs/spine/blob/main/docs/evals/clang-semantic-validation.md) |
| SQL schema/query/procedure comprehension, migration folding, UTF-16 and SQL Server `GO` batches | ✅ | `[sql]`; `pkg extract`, `understand` |
| SQL migration codegen validated in SQLite or opt-in Docker Postgres | ✅ | `sdlc feature --language sql`; `[sql-postgres]` |
| Framework endpoints and data-layer edges, including JAX-RS, Spring MVC, Ktor, ASP.NET Core and EF Core | ✅ | [Knowledge Graph](https://github.com/synaptixs/spine/blob/main/KNOWLEDGE_GRAPH.md) |
| Java and C# typed-receiver call graphs (fields, parameters, typed locals, `var x = new T()`), constructor calls, C# static calls and ASP.NET Core DI bindings; `blast_radius` through interfaces | ✅ | `pkg extract`, `blast_radius`; [Knowledge Graph](https://github.com/synaptixs/spine/blob/main/KNOWLEDGE_GRAPH.md) |
| C/C++ include graphs, C++ routing for included `.h` files and header/source merging; CMake or brownfield Meson builds | ✅ | `sdlc feature --language c` / `cpp` |
| Go packages, calls and interface satisfaction; multi-module build/test selection | ✅ | `sdlc feature --language go` |
| Rust Cargo packages/targets, semantic modules, imports, traits and precision-safe local calls; Cargo-aware codegen/build/test | ✅ Core; ✅ Extensive validation | `[rust]`; `pkg extract`, `sdlc feature --language rust`; [Core sign-off](https://github.com/synaptixs/spine/blob/main/docs/evals/rust-core-signoff.md) and [Extensive validation](https://github.com/synaptixs/spine/blob/main/docs/evals/rust-extensive-validation.md). Async, macro-boundary, feature-gated and `no_std` source patterns are covered within the documented limits. |
| PHP namespaces/traits/calls, Laravel/Slim/Symfony routes, Eloquent/Doctrine entities; Composer/PHAR PHPUnit | ✅ | [PHP workflow](https://github.com/synaptixs/spine/blob/main/USER_GUIDE.md#php-code-generation) |
| Perl packages/inheritance/fields/calls, routes and data layer; syntax checks and `prove` | ✅ | [Perl workflow](https://github.com/synaptixs/spine/blob/main/USER_GUIDE.md#perl-code-generation) |
| Plain-Ruby codegen: RSpec or Minitest as the repo uses, placement by Zeitwerk path or classic `require`, `ruby -wc` and configured RuboCop, gems installed into the worktree; Rails applications and engines refused | ✅ | `sdlc feature --language ruby`; [Ruby workflow](https://github.com/synaptixs/spine/blob/main/USER_GUIDE.md#ruby-code-generation) |
| Ruby classes/modules (a reopened class is one type), methods, attributes, mixins and `require`s; Rails-aware constant resolution and migration skipping; call graph through Ruby's own lookup order, with untraced calls listed; Rails routes as endpoints (incl. `draw` files); ActiveRecord models and `db/schema.rb` as a reconciled data layer | 🟡 comprehension + calls + routes + data layer | `[ruby]`; `pkg extract` |
| Kotlin classes/objects/companions/extensions and typed-receiver calls; Room entities and DAO reads/writes; Retrofit calls as cross-repo consumers; Compose navigation routes; Hilt/Dagger wiring via `PROVIDES`; Gradle `.kts` module graph; **Ktor and Spring MVC server routes**; **Multiplatform source sets and `expect`/`actual`** | 🟡 comprehension only, no codegen | `[kotlin]`; [Kotlin roadmap](https://github.com/synaptixs/spine/blob/main/docs/specs/kotlin-support-roadmap.md) |
| Multi-repo graph across HTTP calls, shared tables and library imports; evidence-derived joins | ✅ | `.spine/repos.yaml`; `pkg joins --propose` / `--check`, `investigate --repos` |
| Hybrid search for where a change lands: symbol names, source text, meaning (a local, pinned model) and a graph walk, fused, each hit saying what found it — top-10 234 of 250 unseen SWE-bench issues against 170 | ✅ on by default | `investigate`, `rca`, `design`, `search_graph`; `[semantic]` for the meaning leg; `SPINE_HYBRID_SEARCH=0` to turn off; [measurement](https://github.com/synaptixs/spine/blob/main/BENCHMARK.md#hybrid-search-one-sealed-read-of-250-unseen-issues-sspn-366) |
| Markdown, reST, text and HTML docs bound to code; PDF and Word/Excel with extras | ✅ | `understand`, `state`, `pkg docs`; `[docs]`, `[office]` |
| OCR diagrams and transcribe audio/video into reviewed `.spine-media/` artifacts | ✅ opt-in | `media extract`; `[media]` + Tesseract, `[asr]` for local Whisper |
| Document-grounded codegen and committed `episteme/` with a currency check | ✅ | `sdlc feature`, `understand --check` |
| State report: infrastructure, structure, architecture, coverage and doc drift | ✅ | `state --lens developer` / `stakeholder` |
| Graph extraction/export, repo profile and model-assisted audit | ✅ | `pkg extract`, `pkg export`, `profile`, `audit` |
| Measured graph accuracy, regression gate and language-specific caveats in build plans | ✅ | `pkg accuracy`, `pkg accuracy --check`, `sdlc plan` |
| Per-file route/table parity and invented-call detection | 🟡 oracle-dependent | `pkg accuracy --oracle parity` / `invention`; see CLI limits |
| Runtime call recall by executing the repository's tests | 🟡 Python only | `pkg accuracy --oracle runtime` (explicit test execution) |
| Ticket provenance from blame: `Intent` nodes and `SERVES` edges | ✅ opt-in | `understand --intents`, `state --intents`, `investigate --intents`, `pkg export --intents` |
| Human gates, policy, spend budgets, append-only audit, run export/replay | ✅ | [Operations](https://github.com/synaptixs/spine/blob/main/OPERATIONS.md); registry trace/export |
| RBAC and multi-tenancy | 🟡 partial | `ORCHESTRATOR_PRINCIPALS`, `ORCHESTRATOR_TENANT_ID` |
| Profile-based capability catalog, convention learning and clarifying questions | ✅ | `catalog plan` |
| Agentic tool-use codegen with approved external tools | 🔬 | `SDLC_AGENTIC_CODEGEN=1` |
| Local/offline or mixed-provider models, selected per stage | ✅ | `models`; [configuration](https://github.com/synaptixs/spine/blob/main/SETUP.md#local-and-mixed-model-configuration) |
| PR reviewer/auditor personas, eval harness and cross-run semantic memory | ✅ | Persona registry, `evals`; `ORCHESTRATOR_SEMANTIC_MEMORY=1` |
| Live OpenTelemetry tracing joined to the audit log | ✅ opt-in | `OTEL_EXPORTER_OTLP_ENDPOINT`; [Setup](https://github.com/synaptixs/spine/blob/main/SETUP.md#6-live-tracing-optional) |
| Consume external MCP tools, database schema and Confluence/Jira docs | ✅ | `mcp list`, `mcp call`, `mcp contracts`, `mcp ingest-db`, `mcp ingest-docs` |
| Expose Spine tools, prompts and resources to Claude Code, Codex or other MCP hosts | ✅ | [Agent guide](https://github.com/synaptixs/spine/blob/main/AGENT_GUIDE.md); stdio or authenticated HTTP |
| Domain-grounded build through ontomesh (semantic-spine seam 1) | ✅ opt-in | `SPINE_ONTOMESH_URL`, `SPINE_ONTOMESH_FLAVOR` |
| Drift remediation and shipped-unit registration (seams 3 and 2) | 🟡 operator-gated | `sdlc remediate`; [deployment sequence and gaps](https://github.com/synaptixs/spine/blob/main/OPERATIONS.md#the-semantic-spine) |

## Documentation

| Question | Guide |
|---|---|
| What does a real run look like? | [Worked example](https://github.com/synaptixs/spine/blob/main/EXAMPLE.md) |
| How do I install, configure or troubleshoot? | [Setup](https://github.com/synaptixs/spine/blob/main/SETUP.md) |
| How do I build and deliver a feature? | [User Guide](https://github.com/synaptixs/spine/blob/main/USER_GUIDE.md) |
| How do I use Spine from an assistant? | [Agent Guide](https://github.com/synaptixs/spine/blob/main/AGENT_GUIDE.md) |
| How do I run the pipeline and connect tools? | [Operations](https://github.com/synaptixs/spine/blob/main/OPERATIONS.md) |
| What does each command and flag do? | [CLI Reference](https://github.com/synaptixs/spine/blob/main/CLI_REFERENCE.md) |
| How is the graph built and persisted? | [Knowledge Graph](https://github.com/synaptixs/spine/blob/main/KNOWLEDGE_GRAPH.md) |
| How do the platform layers fit together? | [Architecture](https://github.com/synaptixs/spine/blob/main/ARCHITECTURE.md) |
| What is measured, and what are the limits? | [Benchmark](https://github.com/synaptixs/spine/blob/main/BENCHMARK.md) |
| What can I share with others? | [Community one-pager](https://github.com/synaptixs/spine/blob/main/COMMUNITY.md) |

## FAQ

**Does it merge code on its own?**
No. It opens a PR; a human reviews and merges. There are two approval gates — before
building and before merging — and safe mode makes no external writes at all.

**Where does my code/data go?**
To whichever LLM provider you configure — or nowhere external, if you run a local
model (Ollama). Generated code stays in a local branch until you choose `--live`.

**Do I need Docker or a database?**
Not for the everyday path (`sdlc feature --safe` builds one requirement locally).
The autonomous multi-feature pipeline + web dashboard needs Temporal + Postgres —
see the [Setup guide](https://github.com/synaptixs/spine/blob/main/SETUP.md).

**Which languages and models?**
Comprehension and codegen cover **Python, Java, TypeScript, C#, C, C++, Go, Rust, PHP, Perl,
Kotlin and Ruby** (Ruby codegen is plain Ruby; a Rails application or engine is refused), and
comprehension alone covers **JavaScript** — each
front-end going beyond structure into what that stack actually does (Java and C# REST
endpoints, EF Core entities, C's `#include` graph, C++ templates and namespaces, Go
interface satisfaction by method-set matching). Rust comprehension and Cargo-aware codegen
are signed off for supported hosts; async, macro-boundary, feature-gated and `no_std` source
validation is recorded in the [Extensive Rust evidence](https://github.com/synaptixs/spine/blob/main/docs/evals/rust-extensive-validation.md).
**PHP** adds a call graph too (namespaces,
classes, interfaces, traits, `CALLS`), plus Composer/PHAR PHPUnit codegen with changed-file lint.
**Perl** adds a call graph too (packages, inheritance across its five spellings,
`$self`/`SUPER::`/qualified/bare `CALLS`) — codegen uses `perl -c` then `prove`,
with optional `cpanm` for dependencies. **Ruby** codegen follows the repository's RSpec or
Minitest and its loading style (Zeitwerk path, or a `require` from the entry file), checks
changed files with `ruby -wc`, and installs missing gems into the run's worktree. **Kotlin** covers comprehension and the data layer
(classes and objects in every flavour, companions folded onto their class,
extension and top-level functions, constructor properties, a `CALLS` graph built
on Kotlin's declared types — `dao.getTopics()` resolves exactly, with no
inference — plus **Room** entities, DAO reads/writes parsed from the SQL, and
**Retrofit** calls that make an Android app a *consumer* in the multi-repo join).
A Kotlin **service** is read the other way round: **Ktor** and **Spring MVC** routes
become `Endpoint`s, so a Kotlin backend is a *provider* the same join can pair against.
Spring is read by a module the **Java** front-end shares, which is how Java gained
Spring endpoints at the same time — it had only ever read JAX-RS. `sdlc feature --language kotlin`
generates and tests code in Kotlin/JVM **and Android** projects, picking the Gradle module from
the target package and running that module's own unit tests — never an emulator. **SQL** adds data-layer comprehension plus
greenfield migration codegen validated against an ephemeral database. **Docs** fold in
automatically; **media** (diagrams, screenshots, recorded reviews) via the opt-in
`media extract`. Any LiteLLM provider — Anthropic, OpenAI, Bedrock — or a local Ollama
model, and you can set a different model per stage. Extras and details:
[SETUP.md](https://github.com/synaptixs/spine/blob/main/SETUP.md#optional-extras).

**How is it safe to run on real repos?**
Write guards on generated files, allow-listed + write-gated external tools, a per-run
spend budget, an append-only audit trail, and human approval before any push or merge.

**CLI or web UI?**
Either — they drive the same engine and the same API. Use the CLI for scripting/CI,
the web UI for watching runs and approving gates by hand — or ask your assistant, which
has the same operator tools over MCP.

**Can other tools call it?**
Yes. It speaks MCP both ways: it can use external MCP servers, and it can run *as* an
MCP server so Claude Code / Codex / your IDE can call the pipeline (with the same gates).

## Security and contributing

Spine clones repositories and executes generated code. CI runs code and dependency
security checks; report vulnerabilities through
[SECURITY.md](https://github.com/synaptixs/spine/blob/main/SECURITY.md).

Work from `develop`, add a failing fixture for changed behavior, and run the gate
in [CONTRIBUTING.md](https://github.com/synaptixs/spine/blob/main/CONTRIBUTING.md).
Useful starting points are language front-ends (`pkg/*_extractor.py`), accuracy
fixtures (`corpus/`), and the tracked gaps in
[STATE-OF-SPINE](https://github.com/synaptixs/spine/blob/main/docs/specs/STATE-OF-SPINE.md).
Measure what changed and state what was not checked.

- [Report a bug](https://github.com/synaptixs/spine/issues/new?template=bug_report.md)
- [Request a feature](https://github.com/synaptixs/spine/issues/new?template=feature_request.md)
- [Ask a question](https://github.com/synaptixs/spine/discussions)
- [Code of Conduct](https://github.com/synaptixs/spine/blob/main/CODE_OF_CONDUCT.md)

## License

MIT License. See [LICENSE](https://github.com/synaptixs/spine/blob/main/LICENSE).
