# Orchestrator (Spine) — CLI Reference

> **Spine** is the product; the command is **`orchestrator`** (package `synaptixs-spine`).
> Maintained by hand against the CLI — run `orchestrator <command> --help` for the
> authoritative version. If the two disagree, `--help` is right and this file is a bug.

**55 commands** across 7 areas. Every command supports `--help`; repo-analysis commands accept a local path or a git URL.

## Command map

**Getting started & operations** — Set up your environment and run the platform.  
`setup` · `init` · `doctor` · `models` · `up`

**Hidden — maintainer & platform plumbing** — Registered and documented, but off `--help`: the platform substrate that predates the comprehension and SDLC surfaces (driven by the integration tests, not by users), and the G6 gold-set tooling.  
`task submit` · `template register|list|show|publish|deprecate` · `contract register|list|show|publish|deprecate` · `pkg labels` · `pkg fix-sites`

**Understand a codebase — the Knowledge Graph** — Extract and read the Product Knowledge Graph (PKG). Deterministic, no LLM. All accept a local path OR a git URL.  
`understand` · `state` · `profile` · `catalog list` · `catalog plan` · `pkg extract` · `pkg export` · `pkg docs` · `pkg capabilities` · `pkg verify` · `pkg accuracy` · `pkg joins` · `media extract`

**Grounded design, debugging & RCA** — The KG-grounded engineering commands: design a change, research a ticket, and trace/analyze bugs — all anchored to real code.  
`design` · `investigate` · `localize` · `rca` · `regression` · `audit`

**Requirements intake — source to backlog** — Turn a requirements source (Confluence, Jira, Notion, files, OpenSpec, MCP) into intents/specs and (optionally) tracker issues.  
`ingest` · `backlog` · `openspec draft` · `openspec frame` · `openspec check` · `openspec options` · `openspec answer`

**The SDLC pipeline — build features** — The autonomous build path: requirements → code → tests → reviewed PR, with human gates.  
`sdlc plan` · `sdlc approve` · `sdlc autorun` · `sdlc feature` · `sdlc run` · `sdlc runs` · `sdlc baseline` · `sdlc workflow` · `sdlc workflows` · `sdlc explain` · `sdlc complete` · `sdlc address-review` · `sdlc remediate`

**MCP — external tools** — Consume onboarded Model Context Protocol servers (governed, audited).  
`mcp list` · `mcp contracts` · `mcp call` · `mcp ingest-db` · `mcp ingest-docs`

**Registry — templates & contracts** — Manage reusable capability templates and API contracts in the registry service.  
`template register` · `template list` · `template show` · `template publish` · `template deprecate` · `contract register` · `contract list` · `contract show` · `contract publish` · `contract deprecate`


---

## Getting started & operations

Set up your environment and run the platform.

### `orchestrator --version`

Prints the installed version **and the path it is running from**:

```
Spine 3.75.0  (synaptixs-spine)
  running from /path/to/site-packages/orchestrator
```

The second line is the point. `orchestrator` resolves to whichever install is first on your
`PATH`, so a checkout and a `pip install` can disagree about what "the current version" means —
and a bug report that names a version without a path is not reproducible.

### `orchestrator setup`

Register Spine in every installed AI client, in one command. This release covers
**Claude Code and Codex**; VS Code, Cursor and Gemini CLI follow.

Setup finds each client and shows what it would change. It writes only what you agree to:

- **An entry that already matches is left alone**, byte for byte.
- **An entry that differs is backed up first**, beside its file as
  `<file>.bak-spine-<UTC time>`, and then replaced.
- **Every write is recorded** in `~/.config/spine/setup-record.json`, so a later `--undo`
  can remove exactly what setup added.

Every client gets the same entry: `uvx --python '>=3.12' --from 'synaptixs-spine[…]@latest' orchestrator-mcp`.
Its env holds the level (`ORCHESTRATOR_MCP_LEVEL`, `plan` unless `--level` says otherwise)
and the user-level keys file (`ORCHESTRATOR_DOTENV=~/.config/spine/.env`). It never points
at one repository's `.env`.

- **Claude Code** is written through `claude mcp add -s user`. Setup never runs
  `claude mcp list`, because it starts every server.
- **Codex** gets the `[mcp_servers.spine]` tables in `~/.codex/config.toml`, with
  `tool_timeout_sec = 600` for builds. The rest of that file is kept exactly as it was.

**Without a terminal** (CI, a script, an agent), setup only previews unless you pass `--yes`.
Nothing it prints contains a value from a client's configuration; env vars are shown by name.

Without installing anything first:

```bash
uvx --python '>=3.12' synaptixs-spine@latest setup
```

```
orchestrator setup [OPTIONS]
```

| Option | Description |
|---|---|
| `--yes`, `-y` | Apply every change without asking. |
| `--dry-run` | Show what would change, write nothing. |
| `--client` | Only this client (repeatable): `claude`, `codex`. |
| `--level` | Tools the clients see: `pkg`, `plan` (default) or `build`. |
| `--pin` | Hold every client on this release, e.g. `3.69.0` (default: `@latest`). |

### `orchestrator init`

Scaffold a new project: create a .env from the template, then guide setup.

Creates a commented .env skeleton (from the same env groups `doctor`
checks), then reports readiness. While required variables are still unset it
exits non-zero with a call to fill them in and re-run — so `init` is the
one-command setup loop: run it, fill the blanks, run it again until green.

Inside a git work tree that does not already ignore it, `init` also adds the `.env`
path to the top-level `.gitignore` and says so, so a `git add -A` cannot commit the
keys; a `.env` git already tracks gets a warning with the command to untrack it.

Safe to re-run: an existing .env is never overwritten (only missing keys are
appended) unless --force, and the `.gitignore` entry is added once.

```
orchestrator init [OPTIONS]
```

| Option | Description |
|---|---|
| `--path` | Directory to scaffold the .env into. (default: `.`) |
| `--force` | Overwrite an existing .env with a fresh template. |

### `orchestrator models`

What you can point the pipeline at, and what each stage is using now.

Read from the installed LiteLLM's own catalog rather than a list maintained in this
repo, so it reflects the client actually making the calls — upgrading `litellm`
brings new models with no change here. Prices are the ones that `litellm` release
ships, not a live fetch, so a build document's cost table is the same for the same
commit online or off; set `LITELLM_LOCAL_MODEL_COST_MAP=False` to price against
today's upstream map instead.

```
orchestrator models [OPTIONS]
```

| Option | Description |
|---|---|
| `--provider` | Filter to one vendor: `anthropic`, `openai`, `gemini`, … |
| `--tools-only` / `--all` | Only models that support tool calling. (default: `--tools-only`) |

**Tool calling is a requirement, not a preference.** Codegen forces a `submit_files`
call (on a model that reports native structured output it sends the same schema as
the response format instead; `ORCHESTRATOR_NATIVE_STRUCTURED_OUTPUT=0` restores the
forced call) and the acceptance judge forces `submit_verdict`. On a model without function
calling both fall back to parsing prose out of a text reply — the failure the forced
tool call was added to remove. `--all` lists the rest, marked **NO** in the Tools
column.

**Choosing a model per stage.** Each stage resolves independently: an explicit
`--model` flag, then its own environment variable, then the global one, then the
built-in default. `orchestrator models` prints every stage's current model and its chain.

| Stage | Variable | Used for |
|---|---|---|
| codegen | `SDLC_CODEGEN_MODEL` → `ORCHESTRATOR_INTAKE_MODEL` | implement / refine / revise / author_tests |
| judge | `SDLC_JUDGE_MODEL` | the acceptance verdict |
| intake | `ORCHESTRATOR_INTAKE_MODEL` | intent extraction, spec writing |
| ideation | `ORCHESTRATOR_IDEATION_MODEL` → `ORCHESTRATOR_INTAKE_MODEL` | `openspec options --generate` and `openspec frame --generate`: one capped call that proposes solution options, or a framing's capabilities |
| *(all)* | `ORCHESTRATOR_MODEL` | one knob for everything |

Pointing a stage at another vendor needs that vendor's key in the environment
(`OPENAI_API_KEY` for `gpt-*`, `ANTHROPIC_API_KEY` for `claude-*`).

Codegen asks each model for at most 32,000 output tokens, or the model's own limit when it allows
fewer (`gpt-4o`: 16,384). `SDLC_CODEGEN_MAX_TOKENS` overrides it, for a model the installed catalog
does not know; `orchestrator doctor` shows the cap in use and where it came from.

**Reasoning models need their level named.** `ORCHESTRATOR_REASONING_EFFORT` (default `high`)
sets the reasoning level sent whenever a tool call is in play. (Codegen's default path on an
Anthropic reasoning model sends no tool call but the native structured-output request, with
thinking switched off explicitly, so no level; `ORCHESTRATOR_NATIVE_STRUCTURED_OUTPUT=0` brings the
tool call and this level back.) It is not a tuning knob you can
ignore: OpenAI **rejects function tools alongside a reasoning model's implicit default**, so
without an explicit level every codegen call fails on models like `gpt-5.6-sol`. `low`,
`medium` and `high` all work and all keep the reasoning. The provider's own error suggests
`none` — that disables the reasoning these models are chosen for, and is the wrong fix. Lower
it to trade quality for latency and cost, never to clear an error.

### `orchestrator doctor`

Check environment readiness and print a diagnostic report.

Bridges `.env` into the process environment first (same as `ingest` /
`sdlc`), so the report reflects exactly what the pipeline will see — a
real exported variable still wins over the file.

```
orchestrator doctor
```

### `orchestrator up`

Bring up the whole local stack in one command, then open the inbox.

Starts Docker infra (Postgres + Temporal), applies migrations, and launches
the web/API server **and** the Temporal worker with sensible defaults — so a
non-technical user reaches the delegation inbox at `/app` without wiring up
three terminals. Streams logs until Ctrl-C, then stops the app processes
(infra containers are left running for fast restarts).

```
orchestrator up [OPTIONS]
```

| Option | Description |
|---|---|
| `--port` | Port for the web UI + API. (default: `8000`) |
| `--host` | Bind address for the API. (default: `127.0.0.1`) |
| `--no-docker` | Don't manage Docker; assume Postgres + Temporal are already up. |
| `--no-worker` | Skip the Temporal worker (browse-only; can't delegate runs). |
| `--compose-file` | Override the docker compose file to use. |

### `orchestrator task submit`

> Hidden from `--help` — the platform substrate's generic task API, kept for the integration
> tests that drive it. Still invocable.

Submit a task to the orchestrator and print the final state.

```
orchestrator task submit [OBJECTIVE] [OPTIONS]
```

**Arguments**

- `OBJECTIVE` —

| Option | Description |
|---|---|
| `--template` | Pin a specific template id; planner chooses otherwise. |
| `--version` | Pin a specific template version. |

---

## Understand a codebase — the Knowledge Graph

Extract and read the Product Knowledge Graph (PKG). Deterministic, no LLM. All accept a local path OR a git URL.

### `orchestrator understand`

Build a committed `episteme/` — a code-true project knowledge base.

Phase 0: extracts the Product Knowledge Graph + project profile and renders
architecture / domain-model / tech-context / conventions / glossary as
markdown in the target repo. Deterministic (no LLM); re-run to refresh.
`path` may be a local path or a git URL cloned on demand — for a URL the
clone is transient, so the knowledge base defaults to `./episteme`.

A doc-ingestion post-pass also folds the repo's docs into the graph as `Doc` nodes +
`MENTIONS` edges: Markdown, reST, plain text and **HTML** need nothing; **PDF** needs the
`[docs]` extra and **Word/Excel** the `[office]` extra. **Media** (images, audio, video) also
ingest — but only from a committed transcript artifact you produce first with `media extract`
(below); with no artifact, media files are skipped and the build is unchanged. No-op on a repo
with no docs.

```
orchestrator understand [PATH] [OPTIONS]
```

**Arguments**

- `PATH` — Repo path or git URL to comprehend. _(default: `.`)_

| Option | Description |
|---|---|
| `--out` | Knowledge-base dir (default: <repo>/episteme; ./episteme for a URL). |
| `--refresh` | Re-extract the PKG instead of using the commit cache. |
| `--check` | Verify the committed episteme still matches the code; write nothing, exit non-zero if not. |
| `--dialect` | SQL dialect (postgres\|mysql\|tsql\|oracle\|…); default: auto-detect. |
| `--intents` | Also record which ticket each symbol was last changed for (`Intent`/`SERVES`). Opt-in — see the caveat below. |
| `--json` | Emit the result — including every file written — as JSON. Without it the command prints what the bank says and names the three files to read first. |

`--check` writes nothing: it re-renders and diffs against the committed bank, exiting non-zero
when they disagree. That makes `episteme/` *provably* current in CI rather than hopefully
current. Note it reads docs **from disk**, not from git's index: a gitignored file is skipped
(since B119), but an *untracked* Markdown file that git does not ignore still becomes a `Doc`
node, and `--check` will report the bank stale for a diff CI cannot reproduce.

> **`--intents` is opt-in because it costs a `git blame` pass**, roughly **3× CPU** (one blame
> per file, 8 workers) — not because nothing reads it. Two consumers shipped in 3.27.0:
> `orchestrator investigate --intents` reports which ticket each landing symbol was last
> changed for, and `pkg export --intents` writes the `Intent` nodes and `SERVES` edges out.
> `pkg extract` still has no `--intents` flag. `--intents` does not apply with `--repos`:
> blame is per repository.

### `orchestrator state`

Current State — a team-facing snapshot of what a repo is today and how healthy it looks.

Synthesized from the Product Knowledge Graph + project profile (deterministic, no LLM),
layered on top of `understand`. `--lens developer` gives the technical view;
`--lens stakeholder` gives plain language. Includes a **Documentation** section — how much
of the code the ingested docs describe (symbol coverage %) plus top **doc drift**. A report
is a *view* of the code — re-run to refresh; nothing is written unless `--out` is given.
When the walk behind it was partial or thin, the report closes with **What the graph could not
read**: the folders it could not list, the files whose language extra is not installed, and why
git could not filter build output. The counts above it leave that code out; a clean walk adds
no section.

```
orchestrator state [PATH] [OPTIONS]
```

**Arguments**

- `PATH` — Repo path or git URL to summarize. _(default: `.`)_

| Option | Description |
|---|---|
| `--lens` | Audience: developer \| stakeholder. (default: `developer`) |
| `--out` | Write the report to this file (default: print to stdout). |
| `--refresh` | Re-extract the PKG instead of using the commit cache. |
| `--dialect` | SQL dialect (postgres\|mysql\|tsql\|oracle\|…); default: auto-detect. |
| `--no-timestamp` | Omit the generated-at time (byte-stable HTML for CI diffs). |
| `--intents` | Also record which ticket each symbol was last changed for (`Intent`/`SERVES`). Opt-in — same caveat as `understand` above; adds one count to the size line and nothing else. |

Output format follows `--out`'s extension: `--out report.html` emits a single self-contained,
shareable HTML report; any other extension (or stdout) emits markdown.

Output is byte-stable: pair `--no-timestamp` with any extension and two runs of the same
commit produce identical bytes, so a report can be diffed or checked into CI.

### `orchestrator profile`

Profile a project (languages, framework, DB, tests, task type) — read-only.

`path` is a local path or a git URL (github/bitbucket/gitlab/enterprise),
cloned on demand.

```
orchestrator profile [PATH] [OPTIONS]
```

**Arguments**

- `PATH` — Repo path or git URL to profile. _(default: `.`)_

| Option | Description |
|---|---|
| `--intent` | Intent title, to classify the task type. |
| `--json` | Emit the profile as JSON. |

### `orchestrator catalog list`

List the capabilities the orchestrator can assemble (read-only).

```
orchestrator catalog list [OPTIONS]
```

| Option | Description |
|---|---|
| `--json` | Emit the catalog as JSON. |

### `orchestrator catalog plan`

Show the capability plan the orchestrator would assemble for a project.

```
orchestrator catalog plan [PATH] [OPTIONS]
```

**Arguments**

- `PATH` — Repo path or git URL to plan for. _(default: `.`)_

| Option | Description |
|---|---|
| `--intent` | Intent title, to classify the task type. |
| `--json` | Emit the plan as JSON. |

### `orchestrator pkg extract`

For single-repository C/C++ extraction, text output includes `clang: resolved N of M unresolved call
sites in K of T TUs`, with diagnostic and failure counts. The optional `clang` extra
adds only grounded CALLS edges; unavailable headers and unsupported symbols remain
unresolved. `pkg verify` prints the same bounded extraction summary. Counts refer
to distinct call sites (including nested calls), not unique graph edges. No new
command flag is needed; install the language parsers plus `[clang]`. See the
[measured coverage limits](docs/evals/clang-semantic-validation.md).

Extract grounded code facts from a repo and print a summary (read-only).

In a git checkout, files git ignores and does not track (a compiled `out/`) are not walked, and
the text output says so: `(gitignored, not walked: out (1), …)`, keyed by top-level folder, with
the number of entries skipped under it (a skipped folder counts once, however many files it holds). Inside a checkout where `git` is missing, times out or
refuses the repository, the walk falls back to the name rules and says why:
`(git could not list what it ignores, so it was walked: <git's first line>)`. That graph is not
cached. With `--json` or `--repos`, neither line is printed.

With `--json`, every node carries `test` (test code by the one rule in `pkg/test_rule.py`, or a
Rust `#[test]` / `#[cfg(test)]` marker), and the output carries `walk_health`: `{}` for a clean
walk, else the `unreadable` folders (with `partial: true`), the `unreadable_files` (with
`unreadable_files_count`, also `partial: true`), `missing_grammars` by extra, and
`gitignore_off`; with `--repos`, one entry per repository that was not clean. A walk that could not
list a folder or read a file is never cached, so the next run walks again.

SQL extraction handles UTF-16 scripts and SQL Server `GO` batch separators, including
scripted database projects. No flag is needed for the encoding or batch separators.

```
orchestrator pkg extract [PATH] [OPTIONS]
```

**Arguments**

- `PATH` — Repo path or git URL to scan. _(default: `.`)_

| Option | Description |
|---|---|
| `--query`, `-q` | Show callers + blast radius of a symbol name. |
| `--json` | Dump all facts as JSON. |
| `--dialect` | SQL dialect (postgres\|mysql\|tsql\|oracle\|…); default: auto-detect. |
| `--repos` | A `.spine/repos.yaml` — extract every declared repo into **one** graph. |

With `--repos`, each repository is extracted and cached **separately** and merged on read, so
changing one of four re-extracts one and reuses three. The summary then lists every repo with
its commit and whether it came from cache — and says loudly when the merged graph is **not
reproducible**, because one repository with uncommitted work makes the whole thing
unreproducible and a merged graph looks identical either way.

### `orchestrator pkg joins`

Propose or check cross-repository joins (read-only; writes no config).

```
orchestrator pkg joins --propose | --check [OPTIONS]
```

| Option | Description |
|---|---|
| `--config` | The `.spine/repos.yaml` declaring the repos. _(default: `.spine/repos.yaml`)_ |
| `--propose` | Suggest a `joins:` block from the evidence. |
| `--check` | List the calls no declared join could place. |
| `--json` | Emit as JSON. |

**`--propose`** derives the topology from facts rather than asking you to draw it: HTTP calls a
repo makes to paths it does not serve, matched against its neighbours' endpoints; table names
two repos share; imports one repo makes that another actually defines. **Every candidate carries
the number of edges it would create**, because a join producing zero is noise. It prints a block
for you to paste — it never writes one.

**`--check`** exists because a forgotten join is *quiet*. A repository nobody listed is loud —
no nodes, a visibly narrower graph. A missing `joins:` entry looks exactly like two services
that are not coupled, which reads as health. So the unplaced calls are reported by reason **and
per declared join**, and a stale join shows `** placed nothing **` rather than disappearing into
a healthy-looking total.

Precision is ~1.00 by construction — nothing can join to a repository nobody declared — so the
number this prints is **recall**, and it is the one worth watching.

### `orchestrator pkg export`

Export the whole graph in a format another tool can read — so you can explore it in software
that already does layout, filtering and search rather than waiting for us to build a canvas.

```
orchestrator pkg export [PATH] [OPTIONS]
```

**Arguments**

- `PATH` — Repo path or git URL to scan. _(default: `.`)_

| Option | Description |
|---|---|
| `--format` | `sqlite` \| `graphml` \| `dot` \| `json` \| `cypher` \| `obsidian`. _(default: `sqlite`)_ |
| `--out`, `-o` | Output file (or directory, for `obsidian`). _(default: `pkg-facts.<ext>`)_ |
| `--db` | **Deprecated** alias for `--out`, `sqlite` only. Use `--out`. |

| Format | What it's for |
|---|---|
| `sqlite` | The ontomesh-ready kind-per-table projection. |
| `graphml` | **Gephi, yEd, Cytoscape.** The one to reach for to explore a graph visually. |
| `dot` | Graphviz. |
| `json` | Scripts and custom tooling. Carries nodes **and edges** — unlike `pkg extract --json`, which is nodes plus a summary. |
| `cypher` | **Neo4j, Memgraph, Apache AGE.** A script of batched `UNWIND`/`MERGE` statements — for traversal questions the flat projections cannot answer: transitive closure, cycles, shortest path. Load with `cypher-shell --file`. Relationships carry `file`/`line` in their MERGE key **on purpose**: one `CALLS` fact is one *call site*, and a graph database identifies a relationship by `(start, type, end)` alone, so the idiomatic form would silently collapse ~9% of this repo's edges. Expect parallel relationships between the same pair, and expect `MATCH ()-[r]->() RETURN count(r)` to equal the edge count `--format json` reports. |
| `obsidian` | An Obsidian vault: a copy of this repo's `episteme/` with `[[wikilink]]` syntax. Run `understand` first; it reads the knowledge base and never edits it in place. |

```bash
orchestrator pkg export . --format graphml --out spine.graphml
```

**Exports are complete, never truncated.** The bounded "top N of M" behaviour of the *visual*
surfaces is deliberately absent here — the point of handing the graph to Gephi is that Gephi
filters, and a silently truncated file would let you draw conclusions from a subset without
knowing it was one. Output is byte-identical for an identical commit, so a committed export
diffs cleanly.

The graph formats include `Doc` nodes and `MENTIONS` edges (documentation, and the media
transcripts that reuse them). `sqlite` does not — its kind-per-table schema has no doc table.

#### Two things to know before you load an export

**1. `IMPORTS` targets the imported *symbol*, not always the module.** `from app.core import
slugify` produces `py:web.views → py:app.core.slugify`, not `py:web.views → py:app.core` — 2,746 of
5,895 import edges on this repo. Keep only the edges whose endpoints are already modules and you
get 3,033 dependencies; resolve properly and you get **4,287**. The naive read silently loses
**1,254 real dependencies, 29% of the graph**, and it fails in the direction that looks plausible:
a sparser, tidier architecture than the one you have. Resolve both endpoints upward through
`CONTAINS` first:

```python
import json
d = json.load(open("spine.json"))
kind  = {n["id"]: n.get("kind") for n in d["nodes"]}
owner = {e["dst"]: e["src"] for e in d["edges"] if e["kind"] == "CONTAINS"}

def to_module(i):
    seen = set()
    while kind.get(i) != "Module" and i in owner and i not in seen:
        seen.add(i); i = owner[i]
    return i if kind.get(i) == "Module" else None

deps = {(to_module(e["src"]), to_module(e["dst"]))
        for e in d["edges"] if e["kind"] == "IMPORTS"}
deps = {(s, t) for s, t in deps if s and t and s != t}
```

This is the same `CONTAINS` walk the `episteme` renderers do, and it is why their module maps look
denser than a naive read of the raw edges.

**2. Scope before you lay out.** These exports are complete, and complete is large: ~10k nodes and
~29k edges for this repo. Graphviz took **3m44s** simply to *parse and canonicalize* that DOT file,
before attempting any layout — and the result would be unreadable anyway. Gephi handles a graph
this size because you filter inside it. If you are rendering a picture, slice first (one area, one
module and its neighbours) and lay out the slice.

### `orchestrator pkg capabilities`

Which node/edge kinds each language front-end can emit. Read off the front-ends' own source,
so it cannot drift from them — this is what generates the capability matrix in
[KNOWLEDGE_GRAPH.md](KNOWLEDGE_GRAPH.md). Needs no repo and touches nothing.

```
orchestrator pkg capabilities [OPTIONS]
```

| Option | Description |
|---|---|
| `--format` | markdown (the KNOWLEDGE_GRAPH.md matrix) \| json. (default: `markdown`) |

It reports **capability, not coverage**: a front-end that can emit `Endpoint` still emits none
for a repo with no routes. For that question run `pkg verify` and read the `source-parity`
check.

### `orchestrator pkg docs`

Reconcile the **named** documentation file(s) against the code's fact graph (read-only) and
print a binding/drift summary — the targeted counterpart to the automatic whole-repo doc
ingestion that `understand`/`state` perform (which folds *all* docs into the graph as `Doc`
nodes + `MENTIONS` edges).

```
orchestrator pkg docs [REPO] [OPTIONS]
```

**Arguments**

- `REPO` — Repo path or git URL to extract facts from. _(default: `.`)_

| Option | Description |
|---|---|
| `--doc`, `-d` | Markdown/text doc(s) to reconcile. (default: `[]`) |

### `orchestrator pkg verify`

Tier-1 graph invariants — self-consistency checks that need no ground truth, so they run on
any repo. Exits non-zero on any **error**, so it can stand guard in CI.

```
orchestrator pkg verify [PATH] [OPTIONS]
```

| Check | Severity | Asks |
|---|---|---|
| `dangling-edge` | error | does every edge endpoint exist as a node? |
| `stale-provenance` | error | does every `file:line` resolve to a real line? |
| `orphan-rate` | error | are first-party modules implausibly unimported? (Ruby files also count as reached by a constant reference — a superclass, mixin or call — since Rails autoloads by name) |
| `external-ratio` | error | are `IMPORTS` implausibly all-external? |
| `phantom-module` | warning | does an `external` module shadow a first-party one? |
| `phantom-symbol` | warning | does an `external` node carry calls while a first-party symbol of the same name lives under the same path (an unresolved re-export)? |
| `source-parity` | warning | does a file declare more routes/tables than the graph holds? |
| `invented-call` | warning | does a `CALLS` edge target a name bound in the caller's own scope? |

Consistency is not accuracy: a graph can be perfectly self-consistent and still wrong. For
that, see `pkg accuracy`.

### `orchestrator pkg accuracy`

**How right is the graph?** `pkg verify` asks whether the graph contradicts itself, which needs
no oracle. This asks whether it is *correct*, which does — so it carries four, each answering a
different question at a different cost.

```
orchestrator pkg accuracy [PATH] [OPTIONS]
```

| Option | Description |
|---|---|
| *(none)* | Score the hand-labelled corpus: precision **and** recall per node/edge kind, per language. |
| `--oracle runtime` | **Executes the repo's test suite** under a call tracer and reports `CALLS` recall from real execution. Needs no labelling; works on any repo with tests. |
| `--oracle parity` | Per-file declared-vs-emitted counts for routes and tables. Reads only source — no corpus, no test run. |
| `--oracle invention` | `CALLS` edges targeting a name bound in the caller's own scope. Exactly detected, not sampled. |
| `--sample N --kind K` | With `--oracle invention`: also list N edges of kind K for human review, for the joins no detector reaches (`CONSUMES`, `EXPOSES`, `REFERENCES`). Deterministic, so two reviewers see the same facts. |
| `--scoreboard` | Write the committed baseline to `src/orchestrator/pkg/scoreboard.json`. |
| `--check` | Compare against that baseline and **exit non-zero on a gated regression**. This is the accuracy gate in the quality gate. |
| `--language` | Score only one language. |
| `--json` | Emit the report as structured data. |
| `--tests` | Test target(s) for `--oracle runtime`; defaults to the repo's own. |
| `--dialect` | SQL dialect (postgres\|mysql\|tsql\|oracle\|…); default: auto-detect. |

**Current corpus results** (147 fixture cases — 140 single-language, 7 multi-repo — across
every front-end, including sixteen Rust cases and ten Ruby cases). Precision is
**1.00 on every node kind and every edge kind in every language**; recall is 1.00 on every
kind except `CALLS`, JavaScript `IMPORTS` (189 of 190: an immediately-called `require`),
multi-repo `CONSUMES` (5 of 6) and Ruby's labelled metaprogramming and Rails gaps — a concern's
route and two lambda-constrained routes (`Endpoint` 26 of 29, `EXPOSES` 22 of 25), `through:` and a
concern's association (`REFERENCES` 16 of 18), a `create_view` (`Entity` 17 of 18), and
`define_method`/`Class.new` (`Function` 81 of 83, `Type` 60 of 61, `CONTAINS` 159 of 163) — each true
fact the reader counts rather than reads:

| language | `CALLS` recall |
|---|---|
| `c` `cpp` (with `clang`) `sql` | 1.00 |
| `javascript` | 0.95 |
| `java` | 0.92 |
| `csharp` `perl` | 0.89 |
| `python` | 0.87 (81 of 93) |
| `kotlin` | 0.87 |
| `ruby` | 0.93 (43 of 46; three declared gaps: `send`, a module's `super`, a module's bare call) |
| `typescript` | 0.81 |
| `rust` | 0.57 (4 of 7; three declared cross-module/workspace `CALLS` gaps) |
| `cpp` `go` `php` | 0.75 |

C# and Java carry typed-receiver cases (B21) that label every true call in their source,
constructor-call cases (B22) now that `new Foo()` is a `CALLS` edge to `Foo`, and lookup-scope
cases (B30): C# 34 of 38, Java 36 of 39. Each remaining miss is a type the source does not write at the site — a receiver's (a
return value, a lambda parameter, an extension method) or a `return new()`'s — a labelled
known gap.

Perl's 0.89 is 8 of 9 labelled `CALLS` edges in its own corpus — the one miss is a
permanent, documented one (`instance_calls`, an untyped parameter with no declared type to
resolve a method call through); the other predicted P2/P3-boundary miss was resolved in P3
(a literal same-sub constructor now resolves), and `super_calls` (P5) added 3 more, all
resolved.

Every remaining loss is a declared known gap — nearly all a call whose receiver's type is not
written down. Invention stands at **0 invented targets across 15,212 call
edges**; parity shortfall is **0**.

**What is gated, and what is only recorded.** Not everything can be gated on equality, and the
distinction is what each number is measured *against*:

| metric | gate | why |
|---|---|---|
| corpus precision & recall | **strict** — any drop fails | measured against committed fixtures; repo churn cannot move it |
| parity shortfall | **ratchet** — must not increase | rises only when the graph falls behind the source |
| invention count | **recorded, never gated** | measured against the repo, so it moves whenever anyone writes ordinary code |
| runtime recall | **recorded, never gated** | non-deterministic — it moves when the test suite grows |

**`--oracle runtime` runs the repository's code.** No other command here does. It is never
implied, always echoes the command first, and runs in a subprocess.

**It measures recall only.** A call the tests never made is *untested*, not *wrong*; precision
is not computable from a trace, and the report says so on every run.

**Two coverage limits worth knowing before you quote a number:**

- **`--oracle runtime` is Python-only.** It uses `sys.monitoring` (PEP 669), which has no
  equivalent in the other thirteen front-ends. "Runtime-verified" means "runtime-verified for
  Python".
- **`--oracle invention` only examines Python.** It resolves caller-scope bindings with
  Python's `ast`, so calls in other languages are counted as *unexaminable* rather than
  scored. On a C repository it reports `0 (0.00% of all calls)` with every candidate
  unexaminable — that is "not measured", not "clean". The corpus catches invention in the
  other front-ends; this repo-scale oracle does not.

### `orchestrator pkg labels` · `orchestrator pkg fix-sites`

**The G6 gold set — maintainer tooling, hidden from `--help`.** `pkg accuracy`'s localization oracle scores
`investigate` against tickets whose fixing commit is known. These two commands are how that
gold set is built and kept honest; a user of Spine never needs them.

```
orchestrator pkg labels [--check] [--paths]
orchestrator pkg fix-sites <repo> <commit>
```

| Command | What it does |
|---|---|
| `pkg labels` | The gold set as it stands: what is labelled, what was excluded and why. `--check` validates it and exits non-zero on a problem; `--paths` also verifies every labelled path exists in the pinned tree. |
| `pkg fix-sites` | What a fixing commit changed — paths and change counts straight from git — the raw material for one label. **It does not choose for you**: deciding which of a commit's changes *is* the fix is the judgement the hand-labelled set exists to capture, and a candidate picked the way `investigate` reads a ticket would not be independent of the thing being scored. |

---

### `orchestrator media extract`

OCR images and transcribe audio/video into reviewable transcript artifacts under `.spine-media/`,
so diagrams and recorded design reviews become graph content.

This is the **explicit, opt-in** producer half of media ingestion — it MAY run a model and be slow.
It writes a content-addressed JSON artifact (`.spine-media/<sha256>.json`) that you review and
commit; from then on the deterministic graph build (`understand`/`state`) reads that artifact like
any other doc and **never runs a model itself**. A media file with no artifact is simply skipped, so
this changes nothing until you run it.

- **Images** (`.png`/`.jpg`/`.jpeg`/`.webp`) use local OCR (Tesseract) — needs the `[media]` extra
  and a system `tesseract` binary. Diagram-oriented: it keeps box/edge labels, not prose.
- **Audio/video** (`.mp3`/`.wav`/`.mp4`/`.mov`) use a pluggable ASR backend. `--asr local` runs
  Whisper on your machine (the `[asr]` extra); `--asr api` **uploads the media to a remote service**
  and therefore requires `--allow-remote`. Segment timestamps are preserved in the artifact.

Everything runs on your machine unless you choose `--asr api`. Long media is capped and truncated
(recorded in the artifact); oversized files are skipped. Review and commit `.spine-media/` to ingest.

```
orchestrator media extract PATHS... [OPTIONS]
```

**Arguments**

- `PATHS` — Media file(s)/director(ies): images (OCR) + audio/video (ASR). _(required)_

| Option | Description |
|---|---|
| `--repo-root` | Root whose `.spine-media/` receives the artifacts. (default: `.`) |
| `--force` | Re-extract even if an up-to-date artifact exists. |
| `--asr` | Audio/video backend: `local` (Whisper) or `api` (remote). (default: `local`) |
| `--whisper-model` | Local Whisper model size (tiny/base/small/…). (default: `base`) |
| `--api-endpoint` | OpenAI-compatible transcription URL (with `--asr api`). |
| `--allow-remote` | Consent to uploading audio/video **off-machine** (required for `--asr api`). |

**Examples**

```bash
orchestrator media extract docs/architecture/            # OCR every diagram in a folder
orchestrator media extract review.mp4 --whisper-model small   # local transcription
orchestrator media extract talk.mp3 --asr api \
  --api-endpoint https://api.openai.com/v1/audio/transcriptions --allow-remote
```

> Requires the [SETUP extras](SETUP.md#optional-extras) `[media]` (image OCR) and/or `[asr]` (local audio/video).
> The remote API backend reads its key from `$OPENAI_API_KEY` — never a flag.

---

## Grounded design, debugging & RCA

The KG-grounded engineering commands: design a change, research a ticket, and trace/analyze bugs — all anchored to real code.

### `orchestrator design`

Grounded feature design: spec × knowledge graph → a design with blast radius.

> One rung of a ladder: `sdlc plan` produces the same design as one of its twelve sections,
> alongside the investigation, blast radius, files and cost. Run this alone for the design
> without writing anything under `.spine/`.

Produces the M2 design for one feature anchored to the repo's real structure,
and annotates it with its **blast radius** (which modules it touches, who
depends on them, the call hotspots) and any **unverified references** (named
paths absent from the graph). Deterministic by default; with `--llm` research runs
first and a model writes the design from its landing sites and the code, with the
rules design as the floor. `path` may be a local path or a git URL cloned on demand.

```
orchestrator design [PATH] [OPTIONS]
```

**Arguments**

- `PATH` — Repo path or git URL to design against. _(default: `.`)_

| Option | Description |
|---|---|
| `--title`, `-t` | Feature title (the thing to build). |
| `--summary`, `-s` | One-line feature summary. |
| `--criterion`, `-c` | Acceptance criterion (repeatable). |
| `--spec` | Read the spec from JSON ({title,summary,acceptance_criteria}) or a .md file. |
| `--out` | Write design.md here (default: print to stdout). |
| `--llm` | Let a model write the design from what research found and the code (needs a provider; else heuristic). What it spent is printed on stderr. |
| `--refresh` | Re-extract the PKG instead of using the commit cache. |
| `--dialect` | SQL dialect; default: auto-detect. |

### `orchestrator investigate`

Investigation brief: a ticket × the codebase, before you design.

> The read-only rung: `sdlc plan` carries this brief as its first sections and writes the
> build document. Run this alone when nothing should be written yet.

Researches where a ticket lands in the code (knowledge-graph retrieval, with
`file:line` + caller counts), the relevant committed `episteme/` knowledge,
and — when a registry DB is configured — prior-run notes. Deterministic, no
LLM. Pass the ticket via `--source` (e.g. `jira://PROJ-123`) or inline with
`--title`/`--text`. Feed the result into `orchestrator design`.

With `--repos` the brief is built from the merged multi-repo graph, so each landing site names
the repository it is in and **how many dependents it has elsewhere**. That second number is the
point: an HTTP handler has no inbound `CALLS` — nothing in the source calls one — so a caller
count of `0` reads as "nothing depends on this" while another service depends on it entirely.

```
orchestrator investigate [PATH] [OPTIONS]
```

**Arguments**

- `PATH` — Repo path or git URL to research against. _(default: `.`)_

| Option | Description |
|---|---|
| `--source` | Fetch the ticket from a source, e.g. jira://PROJ-123, confluence://<id>, file://./bug.md. |
| `--follow-links` | With `--source`: also read the **Confluence pages the ticket links to** — remote links first, then page URLs in the description and comments (page-id and `edit-v2` URLs and `/x/` tiny links; a `/display/…` title URL, a draft link and a page on another Confluence site are named, not read). Direct links only, at most 5, the rest named with why; the brief says what was read (`**Linked pages:**`, under the problem). Needs Confluence access (an MCP server exposing `confluence_get_page`, or `CONFLUENCE_*` credentials) — without it the command **refuses** (exit 2) rather than quietly reading less. Off by default: whatever is read becomes text a plan is checked against. |
| `--title`, `-t` | Inline ticket title (instead of --source). |
| `--repos` | A `.spine/repos.yaml` — research across **every declared repo**. |
| `--text` | Inline ticket body (with --title). |
| `--out` | Write the brief here (default: print to stdout). |
| `--refresh` | Re-extract the PKG instead of using the commit cache. |
| `--dialect` | SQL dialect; default: auto-detect. |

### `orchestrator localize`

Fault localization: a stack trace → the repo symbols it names.

> `rca` runs this same localization and adds ranked hypotheses, a regression surface and a fix
> approach. Run this alone when the fault site is all you need, in a second.

Parses a Python traceback / pytest failure, resolves each frame to a
knowledge-graph symbol (`file:line`), and points at the likely fault site
plus who calls it. Reads the trace from `--trace <file>`, `--text`, or stdin.
Deterministic, no LLM — the first step of a root-cause investigation.

```
orchestrator localize [PATH] [OPTIONS]
```

**Arguments**

- `PATH` — Repo path or git URL to resolve the trace against. _(default: `.`)_

| Option | Description |
|---|---|
| `--trace` | File with the stack trace / failing-test output. |
| `--text` | Inline trace text (instead of --trace). |
| `--out` | Write the report here (default: print to stdout). |
| `--refresh` | Re-extract the PKG instead of using the commit cache. |
| `--dialect` | SQL dialect; default: auto-detect. |

### `orchestrator rca`

Root-cause analysis: a bug → grounded RCA + fix approach (no code changed).

Localizes the bug (a stack trace, a `jira://` Bug, or inline text) against
the knowledge graph, then reports the fault site, ranked root-cause
*hypotheses* with evidence (callers, recent churn, the exception), the
regression surface a fix must cover, and a scoped fix approach. Deterministic
by default; `--llm` enriches the hypotheses. It stops at the report — a human
decides whether to build the fix.

Since 3.20.0 this also runs **inside** `sdlc autorun`, on every ticket: the `n_rca` node is part
of the research pass and its output lands in `evidence.md`. Before that it was reachable only
from this command and the MCP plugin, so an autonomous bug run did no root-cause work at all.

```
orchestrator rca [PATH] [OPTIONS]
```

**Arguments**

- `PATH` — Repo path or git URL to analyze against. _(default: `.`)_

| Option | Description |
|---|---|
| `--source` | Fetch the bug from a source, e.g. jira://PROJ-42 (a Bug ticket). |
| `--trace` | File with a stack trace / failing-test output. |
| `--text` | Inline bug text / trace (instead of --trace/--source). |
| `--out` | Write rca.md here (default: print to stdout). |
| `--llm` | Let an LLM enrich the hypotheses (needs a provider; else deterministic). What it spent is printed on stderr. |
| `--refresh` | Re-extract the PKG instead of using the commit cache. |
| `--dialect` | SQL dialect; default: auto-detect. |

### `orchestrator regression`

Regression coverage: what a change should re-test, from the call graph.

For a symbol you're about to change (`--symbol`) or a fault site (`--trace`),
computes the blast radius and splits it into tests that already exercise it
and production code in the radius with no covering test — the regression
gaps. Deterministic, no LLM. Needs a call graph (Python/C/C++/C#/Java/TS/JS/Go/PHP/Perl/Kotlin/Ruby).

```
orchestrator regression [PATH] [OPTIONS]
```

**Arguments**

- `PATH` — Repo path or git URL to analyze. _(default: `.`)_

| Option | Description |
|---|---|
| `--symbol`, `-s` | The symbol you're about to change: a name, `Class.name` or a node id. A name several symbols share exits 2 and lists them. |
| `--trace` | A stack trace instead — the fault site becomes the target. |
| `--out` | Write the plan here (default: print to stdout). |
| `--refresh` | Re-extract the PKG instead of using the commit cache. |
| `--dialect` | SQL dialect; default: auto-detect. |

### `orchestrator audit`

Codebase-auditor persona: a read-only agentic audit → findings report.

The auditor navigates the repo via the PKG + file reads (no writes) and
reports findings anchored to real file:line. Needs an LLM provider (same
creds the pipeline uses); the model follows `resolve_codegen_model`.

```
orchestrator audit [PATH] [OPTIONS]
```

**Arguments**

- `PATH` — Repo or directory to audit. _(default: `.`)_

| Option | Description |
|---|---|
| `--focus` | What to look for. (default: `general code quality, correctness risks, and security`) |
| `--out` | Write the findings report to this file. |
| `--bundle` | Write the full run bundle (trace + policy blocks) as JSON. |

---

## Requirements intake — source to backlog

Turn a requirements source (Confluence, Jira, Notion, files, OpenSpec, MCP) into intents/specs and (optionally) tracker issues.

### `orchestrator ingest`

Source (Confluence / Notion / local files) → intents → gaps → specs → Jira backlog.

Dry-run by default: fetches the source tree, derives intents, flags
gaps, drafts specs, and prints the would-be Jira issues without writing
anything. Pass --create to write to Jira (refused when gaps gate
approval unless --force).

The lowest-friction source is local files — no SaaS account needed:

    orchestrator ingest --source file://./examples/intake/sample-spec.md

(An LLM key is still required for the intent/spec stages.)

```
orchestrator ingest [OPTIONS]
```

| Option | Description |
|---|---|
| `--source` | Source root, e.g. confluence://<page_id>, jira://<issue-or-project> (read), notion://<page_id>, openspec://<change-id> (spec-driven), or file://./spec.md. |
| `--create` | Create issues for real (default: dry-run preview). |
| `--rules` | Path to a gap-rules YAML (defaults to built-ins). |
| `--force` | Create even when gaps gate the intent-approval bookend. |
| `--refresh` | Re-extract from the source (default: reuse the cached backlog). |

### `orchestrator backlog`

Render the cached backlog + completion progress as markdown (read-only).

Reads the persisted backlog (from a prior ingest / sdlc feature run) and
prints a checkbox ledger: [ ] todo, [~] in progress, [x] done. Pass --out to
write a BACKLOG.md.

```
orchestrator backlog [OPTIONS]
```

| Option | Description |
|---|---|
| `--source` | Source URI whose cached backlog to render, e.g. confluence://<id>. |
| `--out` | Write the markdown here (default: print to stdout). |

### `orchestrator openspec draft`

Bootstrap OpenSpec change proposals FROM an unstructured source (the write-back) — or, with
`--idea`, a skeleton from one sentence.

Runs the LLM intake once (source → intents → specs), then renders each as a
structured `openspec/changes/<id>/` proposal (proposal.md + specs delta + tasks).
A human polishes the draft, then implements deterministically:

    orchestrator openspec draft --source confluence://<id> --out ./openspec
    # …review/edit openspec/changes/<id>/…
    orchestrator sdlc feature --source openspec://<id> --safe

Pass a repository to **ground** the draft against the code. The proposal then carries a
`## Grounding` section — where the change lands, with `file:line`, and each stated criterion
bound against the graph — and `tasks.md` becomes one checkbox per criterion instead of two
fixed lines:

    orchestrator openspec draft ./my-service --source jira://PROJ-123
    orchestrator openspec draft --repos .spine/repos.yaml --source jira://PROJ-123

**What grounding does and does not change.** The requirements and scenarios are still the
model's prose, written from the source document alone — this does not make them better. What
it adds is the code's facts *beside* them, fenced off and cited, so a reader can tell which
half is which. A line with no `file:line` has not been checked by anything.

**Four states, and the page always says which.** Grounded; **grounded but the graph was
empty** (a language Spine has no front-end for yields zero nodes and looks exactly like a
repository with nothing to find); **grounded against an uncommitted tree**, whose citations
cannot be re-derived at a commit; and **ungrounded**, which is what you get with no
repository. No task ever cites a file — an instruction is derived, and a citation on one
would lend it authority it has not earned.

**What changes even without a repository.** The requirements and scenarios are untouched, and
`specs/<cap>/spec.md` — the contract codegen hits — is byte-for-byte what it always was. Two
things do change in every mode: `proposal.md` gains the banner line and a `## Grounding`
section naming which mode produced it, and `tasks.md` is now one checkbox per criterion
rather than the two fixed lines it emitted for every change ever drafted. A repository adds
the facts; it is not what turns the task list on.

**`--idea "<one sentence>"` starts from nothing, with no model call.** It writes a skeleton
change whose open questions *are* the why-fields — *What problem does this solve?*, *Who has
this problem?*, *How will we know it worked?*, *What is explicitly out of scope?* — in fixed
wording, so the same sentence always asks the same questions. Answer them with
`openspec answer`, then `openspec check`. Give exactly one of `--source` or `--idea`.

```
orchestrator openspec draft [OPTIONS] [PATH]
```

| Argument | Description |
|---|---|
| `PATH` | Repo path to ground the draft against (default: ungrounded). |

| Option | Description |
|---|---|
| `--source` | Unstructured source to bootstrap FROM, e.g. confluence://<id>. One of `--source` / `--idea`. |
| `--idea` | One sentence to start from instead of a source: a skeleton change, **no model call**. |
| `--out` | OpenSpec root to write into (changes/<id>/ is created under it). (default: `openspec`) |
| `--refresh` | Re-extract from the source (default: reuse the cached backlog). **Not the PKG** — that cache is commit-keyed and invalidates itself. |
| `--overwrite` | Overwrite existing change files (default: never clobber). |
| `--repos` | A `.spine/repos.yaml` — ground against every declared repo. Landing sites are then grouped by repository key. |
| `--dialect` | SQL dialect; default: auto-detect. |

### `orchestrator openspec frame`

Frame a greenfield idea once, then draft one change per capability from it. No model call.

`frame "<idea>"` writes the **framing change**, `<idea>-framing`, which asks the four why-questions;
answer them with `openspec answer`. Once it passes `openspec check`, `frame --from <framing>
--capability "…" …` drafts one change per capability, `<idea>-<capability>`. Each carries the
framing's problem, users and non-goal — recorded as *inherited* from it (`stated · inherited · from
<framing>`), copied once and not kept in step; a question the framing deferred stays deferred, to
the same owner — and asks only its own outcome. At most **8** capabilities per framing, counting
those already drafted from it, refused with the count rather than cut; all or nothing: if any of
them already exists, none is written unless `--overwrite`, and an id that is a symlink, or the
framing's own, is refused either way.

With no `--capability`, `frame --from` drafts the framing's own list: `## Capabilities` in its
`design.md`, one `- capability` bullet each (a nested `- Source:` line says who proposed it; any
other line in the section is reported, never dropped). Capabilities in the list already drafted
from the framing are left as they are and reported, so the list can grow and be drafted again
without touching the answers those changes have since been given (to re-draft one, name it with
`--capability … --overwrite`). Write it yourself, or let
`frame --from <framing> --generate` propose 3–6 — no more than the framing has room for under 8,
listed or drafted, and refused before the call when that is under 3 — with **one** capped model call on the `ideation`
stage — the same machinery, cap and ledger as `openspec options --generate`: refused (exit **3**,
nothing called) when its estimate is over **$0.10** or would take the framing past **$0.59** of
ideation; approve with `--approve-usd <the estimate shown>`, that number exactly, or park it. The
proposal is only appended to the list, never drafted — edit it, then run `frame --from` again. A
reply that cannot be written (more than the room asked for, a repeat, or text that will not
encode) writes nothing and is kept in
the framing's `.ideation-ledger.jsonl`.

```
orchestrator openspec frame "A small web app where a household shares a chore rota"
orchestrator openspec answer a-small-web-app-where-a-household-shares-framing --answers why.yaml
orchestrator openspec frame --from a-small-web-app-where-a-household-shares-framing \
    --capability "Assign chores in turn" --capability "Send a reminder on the day"
```

Exit **0** written · **1** the framing does not pass `check` yet · **2** an input it refuses (the
input is checked first), or a generation that wrote nothing · **3** a generation refused before the call.

```
orchestrator openspec frame [OPTIONS] [IDEA]
```

| Argument | Description |
|---|---|
| `IDEA` | The product idea, in a sentence: drafts its framing change. One of `IDEA` / `--from`. |

| Option | Description |
|---|---|
| `--from` | A framing change that passes `check`: draft one change per `--capability` from it. |
| `--capability` | One capability (repeat; at most 8 per framing, counting those already drafted from it). Needs `--from`; without it, the framing's `## Capabilities` is drafted. |
| `--generate` | With `--from`: propose 3–6 capabilities (no more than the room left under 8) into `## Capabilities` with **one** capped model call ($0.10 cap). Drafts no change. |
| `--approve-usd` | Approve a refused generation: the estimate it showed, in dollars. |
| `--model` | Model for `--generate` (default: the ideation stage's). |
| `--root` | OpenSpec root holding `changes/<id>/`. (default: `openspec`) |
| `--overwrite` | Replace changes that already exist (default: write none). |

### `orchestrator openspec check`

Check a requirements change: the strict clarity gate, and what the code already says.

Works on **any** OpenSpec change, however it was drafted — by `openspec draft`, by a person, by
Claude in a chat. **Deterministic: no model is called**, so the same change answers the same
way twice. Exit **0** when the gate passes, **1** when it does not: a blocker (no problem
stated), or a need for input (no users, no outcome, or an open question with neither an answer
nor an owner it is deferred to). Warnings — a vague outcome, a criterion with no testable
verb, no stated non-goal — are listed and never fail it. A regex can nudge; it cannot judge.

The code half names the criteria that **already reference code that exists** — confirm before
building them; it is evidence, not a verdict — and those naming code the graph **cannot find**.
It has the same four states as a draft: with no repository it says `ungrounded`, never "nothing
found". A deferral with an owner satisfies the question gate; it does not supply a missing
problem. An answer recorded under a question that was later reworded is listed as **orphaned**,
never silently dropped.

Each failing why-rule — `problem_stated`, `users_named`, `outcome_stated`, `non_goal_named` —
carries a `fix` in its open item: the question that supplies it, the `openspec answer` line that
records it (with your `--root`; put your answer in place of `<your answer>`, which is refused as an
answer), and the MCP tool call. A why that arrived
over MCP counts, and `notes` says which ones came by relay.

**A change with options needs a choice.** When the change's `design.md` has a `## Options` section,
the gate also needs *Which option do we take?* answered with one of them (`option_chosen`, a need
for input). A deferral does not count, nor does a choice of an option since removed; problems the
reader found in `## Options` are listed in `notes`. A change without `## Options` checks exactly as
before, unless its `design.md` cannot be read at all, which is an error (exit 2). See `openspec options` for comparing them.

```
orchestrator openspec check [OPTIONS] CHANGE [PATH]
```

| Argument | Description |
|---|---|
| `CHANGE` | A change id under `--root`, or the path of a change directory. |
| `PATH` | Repo path to check the change against (default: ungrounded — and says so). |

| Option | Description |
|---|---|
| `--root` | OpenSpec root holding `changes/<id>/`. (default: `openspec`) |
| `--repos` | A `.spine/repos.yaml` — check against every declared repo. |
| `--rules` | A gap-rules YAML to use instead of the strict set ([`examples/gap_rules/requirements_gaps.yaml`](examples/gap_rules/requirements_gaps.yaml)). |
| `--dialect` | SQL dialect; default: auto-detect. |

### `orchestrator openspec options`

Compare a change's candidate solutions against the code, and recommend one by a printed rule.

Reads `## Options` in the change's `design.md` — options a person wrote, Claude wrote, or
`--generate` proposed — one `### Option <n> — <title>` each, with `- **Approach:**`, `- **Anchors:**`
(the existing symbols or paths it changes or reuses), `- **Creates:**`, `- **Risks:**` and
`- **Source:**` (`user`, `relayed`, or `generated · <model> · $<cost>`). Each option is measured
against the graph with **no model**:

| Column | What it is |
|---|---|
| Anchors resolved | anchors the graph has, of those named; an unresolved one is listed under the table |
| Callers ≥ | distinct code calling an anchor, as `blast_radius` counts it — a floor |
| Untraced calls | same-name calls the graph could not type, beside the floor and never in it; `n/a` when the language is not tracked or the list did not load |
| Untested reached | production code a change to an anchor reaches that no test reaches (`regression_gaps`) |
| Docs | doc sections that describe an anchor |
| Areas | owning modules touched |
| Reuse | resolved anchors against everything the option touches |

An option with no anchors, or none the code holds, or a change measured with no repository, is
**ungrounded**: a row of
dashes, never ranked, never read as the low-risk one. The **recommendation** is a fixed rule,
printed beside it: fewest unresolved anchors, then fewest untested symbols reached, then fewest
callers, then most reuse — it favours the safest, smallest change, not the best product. The
choice is yours: the last line is the `openspec answer` command that records it. The table is
recomputed every time and never stored; text from `design.md` is made inert in it.

**`--generate`** first makes **one** model call (the `ideation` stage — see `orchestrator models`)
that proposes 2–4 options from the change's why-fields, the code it lands in, the doc sections bound
to that code and a bounded overview, each part in its own share of the prompt with its cuts stated.
They are appended to `## Options` with their model and cost, never over options already there.
Before the call it estimates the cost — deliberately high: the prompt at two characters a token plus
the tool's framing, and the full output cap, set from a measured call; an estimate, not a guarantee. It is
**refused** — exit **3**, nothing called — when that is over **$0.10**, or would take this
change's ideation spend past **$0.59**. The refusal names the estimate and the limit: approve it
with `--approve-usd <the estimate shown>` — that number, to the four places shown; a larger one is
not an approval — or park it. A call whose estimate rounds to $0.0000 (a local model priced at 0,
say) needs no approval. Each call is recorded in
`<change>/.ideation-ledger.jsonl`, which the $0.59 limit sums; a reply that does not parse writes
nothing (exit **2**), and is kept in that call's ledger row, so what was paid for can be copied in by
hand. Each anchor or create is one bare id or path — the model is told so, since a note with a comma,
semicolon or backtick could not be written. **Set `ORCHESTRATOR_IDEATION_MODEL` to a cheap or local model:** with
nothing set it falls back to the intake model, then to the built-in default, Opus 5 — whose
estimate for a full prompt is about $0.12, over the $0.10 cap, so a large change asks for approval
(about $0.07 on Sonnet 4.6).

    orchestrator openspec options export-invoices .
    orchestrator openspec options export-invoices . --generate
    orchestrator openspec options export-invoices . --generate --approve-usd 0.1210
    orchestrator openspec answer export-invoices --question "Which option do we take?" --answer 2

```
orchestrator openspec options [OPTIONS] CHANGE [PATH]
```

| Argument | Description |
|---|---|
| `CHANGE` | A change id under `--root`, or the path of a change directory. |
| `PATH` | Repo path or git URL to measure the options against (default: ungrounded — and says so). |

| Option | Description |
|---|---|
| `--root` | OpenSpec root holding `changes/<id>/`. (default: `openspec`) |
| `--generate` | First propose 2–4 options with one capped model call. |
| `--approve-usd` | Approve a refused generation: the estimate it showed, in dollars. |
| `--model` | Model for `--generate` (default: the `ideation` stage's). |
| `--json` | Print the report as JSON (the same as the MCP `requirements_options` answer). |
| `--repos` | Not offered yet — options are measured in one repository (exit 2). |

### `orchestrator openspec answer`

Record an answer — or a deferral to a named owner — under an open question, or under one of the
four why-questions.

Written into the change's `proposal.md` as a nested bullet under the question, with who gave it
**as Spine observed it**: `cli` and an `--answers` file are both recorded as `user`; over MCP it
is `relayed`, because Spine cannot see who typed an answer that arrives through a tool. The edit
is **surgical** — a change a person wrote keeps its prose, Impact and Grounding byte for byte;
only the bullet, and the why-field one of the skeleton's four fixed questions maps to, change.
**All-or-nothing**: if any question in a batch matches neither an open question nor a why-question,
nothing is written and the error lists what is open. An answer that starts a line with `#` or a
code fence, or that is a bare `<placeholder>`, is refused.

**The four why-questions are always accepted**, open or not: *What problem does this solve?*,
*Who has this problem?*, *How will we know it worked? Describe an outcome someone can observe.*
and *What is explicitly out of scope?*. A change `openspec draft --source` wrote, or one a person
wrote, asks none of them; answering one adds it to the change's questions — the section the
reader reads, or a new `## Open Questions` before `## Grounding` — and fills its why-field. An
existing `## Why` paragraph is left as it is, never promoted to the problem.

    orchestrator openspec answer slow-export --question "What problem does this solve?" --answer "Finance cannot close on time."

    orchestrator openspec answer export-invoices --question "Which currencies?" --answer "EUR and USD"
    orchestrator openspec answer export-invoices --question "Who owns the format?" --defer-to @finance-lead
    orchestrator openspec answer export-invoices --answers answers.yaml

**The choice between options** is answered the same way: `--question "Which option do we take?"`
with the option's number (`2`, `Option 2`) or its title. It is recorded as `Option <n> — <title>`
with its provenance, and `design.md` gets a `## Decision` section saying which was chosen. A name
that matches no option is refused. A build from the change (`sdlc plan --source openspec://<id>`)
then reads the chosen option's approach, anchors and creates as part of its scope.

The answers file is `answers:` as a list of `{question, answer}` or `{question, defer_to}`.

```
orchestrator openspec answer [OPTIONS] CHANGE
```

| Option | Description |
|---|---|
| `--root` | OpenSpec root holding `changes/<id>/`. (default: `openspec`) |
| `--question` | The open question, as `openspec check` lists it, or one of the four why-questions (case and spacing are forgiven). |
| `--answer` | Your answer. |
| `--defer-to` | Name who will answer it instead (an owner, e.g. `@finance-lead`). Exactly one of `--answer` / `--defer-to`. |
| `--answers` | A YAML file of answers; replaces the three options above. |

---

## The SDLC pipeline — build features

The autonomous build path: requirements → code → tests → reviewed PR, with human gates.

### `orchestrator sdlc plan`

The build document for one ticket, and then it stops. Runs intake → investigate →
validity → design, renders the twelve sections of
[`docs/specs/build-document.md`](docs/specs/build-document.md), and writes it to
`.spine/plans/<INTENT>-build.md`. No worktree, no codegen, and the tracker is not
touched — the ticket moves when work begins, not when someone thinks about it. With
`--spec` there is no model call; with `--source` the intake model derives the spec unless
it is cached, and the header says what that spent (or that the cached spec was reused).

The document is the same one the editor's `sdlc_plan` renders, so it names no flag. The
terminal is told on stderr instead, in `[plan]` lines: `--issue-type` for an untyped
ticket, `--follow-links` for a Jira ticket whose links were not followed, and
`--refresh --follow-links` when pages were linked since the cached spec was extracted.

This is the gate *before* code exists; `--review` on `autorun` still gates the diff
after. Every section carries where it came from — quoted, computed, inferred or human —
and a section it cannot establish says so instead of vanishing.

What each section is made of:

| # | Section | From |
|---|---|---|
| 1–2 | Requirement, Intent | the ticket, quoted; the spec writer |
| 3 | Root cause | `sdlc/rca.py` — the exception, the fault site and where it came from (traced, the ticket, the intake spec, or search), ranked hypotheses. **Omitted** when nothing localizes; **not run** for a Story, Task or other feature type, and the section says so |
| 4 | PKG | `FactStore`, ending with a verdict on whether the investigation brief is trustworthy for this ticket |
| 5 | Blast radius | `sdlc/impact.py` — a diagram, then *Reading it* / *Containment* / *Caveat* / *Evidence* (coverage today, endpoints crossed, regression surface, recent history, docs affected) |
| 6–7 | Design, Files | `sdlc/design.py` and the paths the spec states |
| 8 | Acceptance criteria | the spec, in four states — see below |
| 9 | Facts the generator needs | not established; no phase owns it yet |
| 10 | Codegen prompt | the system prompt, the payload manifest, and the context budget in bytes and percent |
| 11 | Token usage & cost | measured from this ticket's own runs where there are any, estimated from the installed catalog where there are not |
| 12 | Confidence | two bands with their basis — *is the analysis right* (five checks) and *will a run complete* (the base rate from the journey) |
| — | Journey | appended by each run, below the twelve. See `sdlc autorun` |

With `--spec` there is no LLM anywhere in this path: the same commit and the same
spec produce a byte-identical document, which is what makes the kept history
meaningful. Re-running overwrites in place; a document it replaces is snapshotted
under `history/`, keyed by the commit it was derived at.

```
orchestrator sdlc plan --spec ./SSPN-49.json --path .
```

| Option | Description |
|---|---|
| `--spec` | A hand-written spec (JSON). Skips intake entirely, and makes the run LLM-free. |
| `--source` | Derive the spec from a ticket, e.g. `jira://<issue-key>`. Given **with** `--spec`, the spec stays the requirements and the ticket is only read — no model call — for §8 to check the hand-written criteria against; a spec file and a ticket key that differ are warned about. Either way the ticket text §8 checks against is **read fresh** at every plan — every attachment uncut (20 files, then more while the extractor's bounded read still has room for one — which, when that read ends a few dozen characters short of its budget, is every readable attachment on the ticket), even when the spec comes from the intake cache — and a source that cannot be read is an error (exit 2), one that returns nothing a warning. When the spec was extracted and the extractor's 60,000-char budget cut the ticket's own text, the header gains an `**Extraction:**` line and a `WARNING:` is printed — with or without `--follow-links`; a structured source (`openspec://`) is parsed, not extracted, so it never is. One of `--spec`/`--source` is required. |
| `--intent` | Intent id to plan (default: the first). |
| `--path` | Repo to reason about — the graph the plan is grounded in. (default: `.`) |
| `--language` | Target language named in the codegen-prompt section — it also selects the layout and test environment, so it is not cosmetic. `auto` detects it from `--path`. An unsupported value is refused, never silently treated as Python. (default: `auto`) |
| `--issue-type` | Override the ticket's issue type (`Bug`, `Story`, …) — it decides whether the validity section requires the ticket to localize. Default: read it from the ticket; with `--spec` — even beside `--source` — it is only this flag, because `autorun --spec` and the plan gate read no ticket for a type either. The document's header says `untyped` when none is given. |
| `--quiet` | Write the document without printing it. |
| `--follow-links` | Also read the **Confluence pages the ticket links to** — remote links first, then page URLs in the description and comments (page-id and `edit-v2` URLs and `/x/` tiny links; a `/display/…` title URL, a draft link and a page on another Confluence site are named, not read). Direct links only, at most 5, the rest named with why. The linked text reaches both §8's criteria check and the spec derived from the ticket, whose intake-cache entry is kept apart from the flag-off one; the header says what was read **and what of it the spec was derived from** (`**Linked pages:**` — e.g. `followed — 5 read; 1 cut (…), 4 did not fit the 60,000-char budget (…)`, since the extractor's input is capped and linked pages come last; also any page linked since the cached spec was extracted, in it but no longer linked, or in it but unreadable now), and a `WARNING:` says when anything did not fit. §8 still checks the criteria against every word, in `source.txt`. Needs Confluence access (an MCP server exposing `confluence_get_page`, or `CONFLUENCE_*` credentials) — without it the command **refuses** (exit 2) rather than quietly reading less. Off by default: whatever is read becomes text a plan is checked against. The spec comes from the cache; `--refresh --follow-links` re-extracts it. |
| `--refresh` | Re-extract the spec from the source instead of reusing the cached one — the intake spec, **not the PKG**. Only the entry the flags select: with `--follow-links` the spec derived with linked pages, without it the ticket-only one; the other is left as it was. This is the only command that re-extracts a `--follow-links` spec (`ingest`/`openspec draft`/`sdlc feature --refresh` re-extract the ticket-only entry; `sdlc autorun` has no `--refresh`). A re-extraction that changes an approved spec prints a `WARNING:` naming who approved it, before anything else can exit. For the intent rendered it then says whether the approval still holds — by the gate's own comparison of the re-rendered plan with the approved one: if they differ, `sdlc autorun` parks (exit 6) until `sdlc approve` again; a change only in fields the plan does not render (`nfrs`, `estimate`, …) leaves the approval holding. Another approved intent whose spec changed is named with `sdlc plan --source … --intent <id>` to re-plan it first, then `sdlc approve <id>` if it reads as stale. It also says the intake cache is shared by every checkout of the ticket, and that an approval made from the plan with the other flag is not moved. An approved intent the re-extraction renamed or dropped is named (with the progress and PR a flag-off refresh drops with it); a pinned `--intent` it renamed or dropped is exit 3, saying so. Refused with `--spec` (exit 2). |

**Section 8 takes one extra spec field.** `met_criteria` maps a stated criterion's exact
text to the evidence that it is *already* satisfied
(`"src/orchestrator/cli.py:134 — _check() already handles this"`). Those criteria stay on
the page, marked, rather than being quietly dropped — a run that reports them met having
changed nothing is the failure the document exists to catch. A key matching no criterion
is reported as a mismatch, not silently ignored.

**Nothing here is a model call** when `--spec` is used. That is what makes the digest in
`sdlc approve` meaningful, and it is why section 12 is a band with its basis rather than a
score: a model-written number would move on every render and stale every approval.

### `orchestrator sdlc approve`

Record that a human read the build document and decided. Writes
`.spine/plans/<INTENT>-approval.json` beside the plan.

```
orchestrator sdlc approve SSPN-49 --note "criteria reconciliation checked"
```

| Option | Description |
|---|---|
| `INTENT` | Intent id whose plan you are deciding, e.g. `SSPN-49`. **Required.** |
| `--path` | Repo the plan was written for. (default: `.`) |
| `--by` | Who is deciding. (default: `git config user.name`) |
| `--note` | Why — recorded with the decision. |
| `--reject` | Record a rejection instead of an approval. |

The decision is bound to a **digest of the document body**, so a plan that changes
afterwards reads as *stale* rather than silently still approved. `sdlc autorun`
re-derives the plan and refuses when the digest no longer matches — an approval that
survives the code moving underneath it approves a document nobody has read.

### `orchestrator sdlc autorun`

One ticket, all the way through: research → design → validity gate → code → tests
→ review → PR. The stages are the commands below, called in order with the same
spec, and each result recorded.

Default `--safe` makes no external write anywhere in the chain: a local branch and
commit, dry-run tracker, no push. `--live` creates or adopts the issue, pushes the
branch, and opens a PR.

**It refuses to start without an approved build document** for the ticket (`sdlc plan`,
then `sdlc approve`). The plan is re-derived and re-digested, so an approval whose document
no longer matches the code refuses too. `--no-plan-gate` skips the check and says so.

**Each stage appends to the ticket's journey** — `.spine/plans/<INTENT>-journey.jsonl`,
rendered beneath the twelve sections the next time `sdlc plan` runs. Append-only: no stage
rewrites an earlier one, and when implement touches files the design did not name, that
disagreement is recorded rather than smoothed over. The run outcome carries the tokens and
the actual spend, which is what section 11's estimate is eventually judged against.

`--source` is required even when `--spec` supplies the spec; with `--spec` it is only the
URI the run is filed against, and intake never reads it.

```
orchestrator sdlc autorun --source jira://PROJ-14 --issue PROJ-14 --path . --safe --max-cost 10
```

| Option | Description |
|---|---|
| `--source` | Source root, e.g. `jira://<issue-key>`, `confluence://<page_id>`, `file://./spec.md`. **Required.** |
| `--issue` | Adopt an existing tracker issue instead of creating one. |
| `--intent` | Intent id to implement (default: the first). |
| `--repo` | Git URL to branch from (default `$SDLC_REPO_URL`). |
| `--path` | Repo to reason about — the graph the run is grounded in. (default: `.`) |
| `--live` / `--safe` | Write for real, or make no external write. (default: `--safe`) |
| `--max-refine` | Correction attempts allowed **per check** — a red suite, a type error and a coverage gap each get their own allowance, so one cannot starve another. A run also stops early when two edits in a row leave the failing tests unchanged (`SDLC_REFINE_PROGRESS=0` disables that). (default: `5`) |
| `--review` / `--no-review` | Show the diff and ask before committing or pushing anything — and ask again about any fixes the review loop writes afterwards. (default: `--no-review`) |
| `--gate` | How `--review` asks. `terminal` (the default) shows the diff and asks here, and refuses with no terminal. `park` raises a `review` approval bound to a digest of the diff, saves the diff beside the run's artifacts, and waits — keeping the run's heartbeat — until someone decides it with `sdlc runs approve` or an editor (`sdlc_build_decide`); a yes to a diff that changed while it waited is asked about again. Naming a gate turns `--review` on; anything else is refused (exit 2). |
| `--base` | Branch to build on **and** open the PR into (default `$SDLC_PR_BASE`, else the remote's default branch). The run's worktree is cut from this, so on a repo that merges to `develop`, leaving it unset builds the change on `main`. |
| `--language` | Target language (auto detects). (default: `auto`) |
| `--issue-type` | Override the ticket's issue type (`Bug`, `Story`, …), which selects the workflow profile and decides whether the ticket must localize. Default: read it from the ticket. With `--spec` there is no ticket to read, so this is the only way to type that run. |
| `--out` | Where run artifacts go (default: a run dir under the temp dir). |
| `--resume` | Continue a run by id — adopts the issue it already created. |
| `--max-cost` | Cap LLM spend (USD) for this run; exhausting it parks the run. Default: `SDLC_RUN_BUDGET_USD` (from the environment or `.env`), else $25; `0` disables. Covers intake, the build and the review; a resumed run continues from what it already spent. |
| `--spec` | Implement a hand-written spec (JSON) instead of deriving one from the source. Intake is skipped entirely and recorded as `skipped`. |
| `--plan-gate` / `--no-plan-gate` | Refuse to build unless a human approved this ticket's build document (see `sdlc approve`). The plan is re-derived and re-digested, so an approval that no longer matches the code refuses too. (default: `--plan-gate`) |
| `--follow-links` | With `--source` and no `--spec`: derive the spec from the ticket **and** the Confluence pages it links to — the same reading as `sdlc plan --follow-links`, from its own intake-cache entry, and prints `[intake] linked pages: …` — which linked pages the cached spec was extracted from, whole, cut or left out by the budget (`sdlc plan --follow-links` also names the pages it could not read). Refuses (exit 2) without Confluence access. Has no effect with `--spec`: plan with it instead. The spec is the cached one; re-extract it with `sdlc plan --refresh --follow-links` (then approve again). |

**Implementing a spec you wrote (`--spec`).** Normally intake derives the spec from
the source document. Pass `--spec path.json` to supply it directly — the pipeline
builds exactly what the file says, and the `[intake]` line reports `skipped` rather
than implying a document was read.

Use it when the spec is already settled (a remediation, something agreed in review),
or when intake itself is what the ticket is about — letting a defective stage write
the specification for its own repair is circular.

```json
{
  "title": "Keep invented criteria separable",
  "intent_id": "SSPN-31",
  "summary": "Intake appends inferred criteria to the stated ones, losing provenance.",
  "acceptance_criteria": [
    "A criterion the source did not state is emitted as proposed, not as fact."
  ],
  "technical_notes": "FeatureSpec gains a proposed_criteria field."
}
```

Only `title` and `acceptance_criteria` are required; `intent_id` defaults to the
filename stem. The file is JSON rather than markdown on purpose — it is validated
strictly, so a misspelled `acceptance-criteria` is an error naming the valid fields
instead of a run that proceeds with no criteria and passes by default. An empty
criteria list is refused for the same reason.

The `--source` argument is still required and still what the run is filed against.

**Reading the output.** Each stage prints a bracketed line. The ones that decide
whether a change ships:

| Line | What it means |
|---|---|
| `[validity]` | The gate's verdict. Only `PROCEED` continues; `DUPLICATE`, `CRITERIA_WRONG`, `UNLOCALIZED` and `TOO_BIG` park the run with evidence. |
| `[run_tests #N]` | A pytest run. `refine` follows a red one. |
| `[refine] stopping — the last 3 test runs failed identically …` | Two edits in a row left the failing tests exactly as they were, so the run stops the way an exhausted allowance does instead of spending the rest of it. The lines under it name the failing test and, if this run wrote it, the ticket's stated and proposed criteria. |
| `[typecheck]` | The repo's own type checker, over the lines this change touched. Errors go back to `refine` exactly like a test failure. |
| `[proof]` | The generated tests are re-run with the change reverted. They must fail — tests that pass without the change do not exercise it. |
| `[coverage]` | Each changed file is reverted on its own. Anything that leaves the suite green is a file no test reaches, and goes back to `author_tests`. |
| `[judge]` | Does the change satisfy the ticket's acceptance criteria? `REQUEST_CHANGES` sends the blockers back through `revise`; a verdict that cannot be read blocks the run rather than passing it. |
| `[gate]` | `--review` only: waiting for you. Nothing has been committed yet. |

**`--review` is the last gate before the first write.** It prints the full diff,
asks, and defaults to no. If the review loop then fixes anything, it asks again about
those fixes before they are committed; declining discards them and opens the PR as a
draft. Every other check above is a model or a heuristic; this one is you. It **fails closed** when there is no terminal to ask on, so an
unattended run (cron, a background shell, the MCP server) stops rather than
assuming yes — pass `--review` only from an interactive session.

**Review, then publish.** The build commits locally; the review loop runs on that branch and
its fixes are committed as `<KEY>: review fixes`; only then does a `--live` run push and open
the PR (the `publish` stage — `skipped` under `--safe`). A review that does not finish clean —
findings left unresolved, a fix that broke the tests (its edits are discarded), a crash —
opens a **draft** PR that says why, leaves the ticket In Progress, and the run **exits 1**.
Exit codes: 1 failed (including an unclean review), 2 configuration (a malformed
`SDLC_RUN_BUDGET_USD` too; a C# run `BLOCKED` before any change because the repository's build is
red or the machine cannot build it), 3 no spec or intent, 4 parked on the budget, 5 parked on a
validity or design verdict, 6 an approval pending or refused.

**Resuming.** A parked or failed run continues with `--resume <run-id>`, keeping
its id and adopting the issue it already created. A run parked on an approval
resumes only after the approval is decided (`orchestrator sdlc runs approve`).
A **yes** to a validity or design park makes the resumed run build past that refusal, and only
that one: the approval is bound to a digest of the exact refusal it answered (verdict, findings
and their evidence), so a refusal that has since changed parks again with a note saying the
earlier yes was for another, a further refusal behind it needs its own yes, and a `DUPLICATE`
is never overridden. The override — refusal, who, when, digest — is written to `validity.md` /
`design-references.md`, the run record and the PR description. Approvals saved before this
behaviour carry no digest and never count; such a run parks once more. A rejection ends the run:
when its process is gone (a budget or verdict park exits once it has asked), `sdlc runs approve --reject`
marks it `abandoned`, with who rejected it, so its plan can be built again.
Note that a resumed run re-runs its stages and builds a **fresh worktree** — it
does not continue editing the previous one.

### `orchestrator sdlc feature`

Linear pipeline for ONE intent, end to end.

source → intent → spec → Jira issue → worktree branch → code generation
→ test + refine → commit → (push + PR) → Jira update → ready for deployment.

Default --safe makes no external write: it creates a local branch, commits
the generated + tested code, and prints the diff. Pass --live to create the
Jira issue, push the branch, open a real PR, and comment the PR link back on
the issue.

Pass --issue <KEY> when the work is already tracked: the run adopts that
issue instead of creating a second one for the same story.

Spend is capped by `SDLC_RUN_BUDGET_USD` (from the environment or `.env`; $25 by default,
`0` disables). A run that exhausts it stops with **exit 4** and hands the ticket back; a
malformed value refuses the run with exit 2.

A call on a model whose price Spine does not know (one the pinned price table does not list: every
GPT-6 model, the Claude 5.5 family) records $0, and is **counted against the cap as an estimate** at
`SDLC_UNPRICED_USD_PER_MTOK` (`input,output` dollars per million tokens; default `5,25`, Claude Opus 5's
price) so the cap still trips; when the provider also reports no token counts, tokens are estimated from
characters. The ledger still says "not priced", and the exhausted-budget message says how much of the
spend was estimated and for which models. Give the exact price with `SDLC_MODEL_PRICES` — a JSON
object, or the path of a JSON file: `{"gpt-6-astra": {"input_per_mtok": 10, "output_per_mtok": 40,
"provider": "openai"}}` (`provider` is needed for a name litellm cannot route) — and nothing is estimated.
A local model the price table does not list (for example `ollama/qwen3:30b`) is estimated too: give it
`{"input_per_mtok": 0, "output_per_mtok": 0}` to keep it free. A malformed value of either variable refuses the
run at startup with exit 2, naming it.

```
orchestrator sdlc feature [OPTIONS]
```

| Option | Description |
|---|---|
| `--source` | Source root, e.g. confluence://<page_id>, jira://<issue-or-project> (read), notion://<page_id>, openspec://<change-id> (spec-driven), or file://./spec.md. |
| `--intent` | Intent id to implement (default: first derived intent). |
| `--repo` | Git URL to branch from (default $SDLC_REPO_URL; scratch if unset). |
| `--model` | Codegen model (default: $SDLC_CODEGEN_MODEL or the adapter default). |
| `--max-refine` | Correction attempts allowed **per check** — a red suite, a type error and a coverage gap each get their own allowance, so one cannot starve another. A run also stops early when two edits in a row leave the failing tests unchanged (`SDLC_REFINE_PROGRESS=0` disables that). (default: `5`) |
| `--live` | Write for real: create the Jira issue, push the branch + open a PR, comment on Jira. Default --safe stays local (branch + commit + diff, dry-run Jira, no push). |
| `--issue` | Adopt an existing tracker issue (e.g. SSPN-9) instead of creating one — the branch, PR, comment and transition all land on it. |
| `--base` | Branch to build on **and** open the PR into (default `$SDLC_PR_BASE`, else the repo's default branch). The worktree is cut from this — see `sdlc autorun` above. |
| `--layout` | Target structure: auto (follow the repo's layout, scaffolding only an empty repository; it stops rather than scaffold beside code it cannot place, in every language but SQL), new (always scaffold a fresh skeleton), or existing (follow the repo's layout). (default: `auto`) |
| `--package-name` | Target project/package — naming a .NET project selects it; otherwise overrides the scaffold package name (default: derived from repo). In a multi-module Gradle/Android repo this also selects the module the change belongs to. |
| `--spec` | Implement a hand-written spec (JSON) instead of deriving one from the source — see `sdlc autorun` above for the format. |
| `--refresh` | Re-extract intents from the source (default: reuse the cached, deterministic backlog). |
| `--language` | Target language: auto (detect), python, java, kotlin, typescript, csharp, c, cpp, go, rust, php, perl, ruby, or sql. (default: `auto`) |

Perl requires `perl` and `prove`; `cpanm` is optional. Greenfield uses `lib/`, `t/`
and `cpanfile`; existing distributions keep their package layout and packaging files.
Changed sources pass `perl -c`; `.perlcriticrc` opts into required `perlcritic` checks.
Then owning tests and the whole suite run with `prove`.
See [Perl code generation](USER_GUIDE.md#perl-code-generation).

Ruby requires `ruby` 3.1 or later on PATH, and `bundle` with a `Gemfile`; plain Ruby only, a
Rails application or engine is refused. Greenfield is a Minitest project with no gemspec; existing
projects keep RSpec or Minitest and place code the way they load it (Zeitwerk path, or a
`require` from the entry file). Changed sources pass `ruby -wc` and, when configured, RuboCop;
then the owning tests and the whole suite run.
See [Ruby code generation](USER_GUIDE.md#ruby-code-generation).

PHP uses Composer when a root `composer.json` exists, otherwise a checksum-pinned
PHPUnit PHAR outside the checkout. `phpunit.xml[.dist]` supplies the test directory,
suffix and bootstrap. Changed PHP files are linted before their tests run. See
[PHP code generation](USER_GUIDE.md#php-code-generation) for toolchain requirements.

### `orchestrator sdlc run`

Start the Block-C SDLC workflow on the sdlc-tasks queue.

Generates a fresh sdlc_id and starts `SDLCWorkflow` with workflow id
`task-{sdlc_id}` — the id convention the REST `/v1/approvals/*` API
relies on to route gate decisions back to the workflow. The two human
gates persist real, decidable ApprovalRequest rows
(`sdlc-{sdlc_id}-0` for intents, `sdlc-{sdlc_id}-1` for merge).

A worker must be running on the sdlc-tasks queue
(`python -m orchestrator.sdlc.worker`).

```
orchestrator sdlc run [OPTIONS]
```

| Option | Description |
|---|---|
| `--source` | Source root, e.g. confluence://<page_id>, jira://<issue-or-project> (read), notion://<page_id>, openspec://<change-id> (spec-driven), or file://./spec.md. |
| `--actor` | Who is launching the run (recorded in audit rows). (default: `cli`) |
| `--create-jira` | Write Jira issues for real (default: dry-run synthetic keys). |
| `--wait` | Block until the workflow finishes and print its result (default: return after start). |
| `--max-features` | Cap features per run (0 = unlimited). |
| `--max-parallel` | Feature children per batch (1 = sequential). (default: `2`) |

### `orchestrator sdlc complete`

Close the Jira issue for a merged PR (the merge → Done bookend).

The linear `sdlc feature` path stops at an open PR for a human to review
and merge; this reconciles Jira afterwards. Verifies the PR is merged (via
`gh`), derives the issue key from the PR's head branch
(`feat/<sdlc_id>/<KEY>`) unless `--issue` is given, then transitions the
issue and comments the merge. Needs an authenticated `gh`.

```
orchestrator sdlc complete [OPTIONS]
```

| Option | Description |
|---|---|
| `--pr` | The merged PR URL whose linked issue to close. |
| `--issue` | Issue key (default: derived from the PR branch feat/<id>/<KEY>). |
| `--status` | Target Jira status to move the issue to. (default: `Done`) |
| `--allow-unmerged` | Transition even if the PR is not merged yet. |

### `orchestrator sdlc runs`

Inspect what `sdlc autorun` has running, parked or abandoned.

`reap` reports what a dead run left behind — worktree, branch, issue — and changes nothing: a
worktree may hold the only copy of someone's work, and a ticket's status is an outward-facing
write. Cleaning up stays a human's call.

```
orchestrator sdlc runs [ACTION] [RUN_ID] [OPTIONS]
```

**Arguments**

- `ACTION` — `list` | `show <run-id>` | `reap` | `approvals` | `approve <approval-id>` — inspect and decide autorun's durable state. _(default: `list`)_
- `RUN_ID` — Run id, or approval id for `approve`.

| Option | Description |
|---|---|
| `--reject` | Reject rather than approve. |
| `--note` | Why — recorded on the decision. |
| `--by` | Who is deciding (default: git config user.name). Recorded on the approval. |

### `orchestrator sdlc baseline`

Score the run agent against a corpus of tickets whose right answer is known.

Deterministic and free: the validity gate reads each ticket and a real graph, and every case
has an argued expected verdict. Run metrics come from the durable run records — observations
of what actually ran, not a simulation.

False refusals and missed refusals are counted separately. A single accuracy number would let
one hide behind the other, and they cost very different things.

```
orchestrator sdlc baseline [OPTIONS]
```

| Option | Description |
|---|---|
| `--path` | Repo whose graph the gate reads. (default: `.`) |
| `--json` | Emit the numbers as JSON. |

### `orchestrator sdlc explain`

Show the graph a run actually executed — node by node, with what each one produced.

Reads the run's `case.json`. **Every node appears, including the ones that were skipped and
why:** a summary listing only the nodes that ran cannot be told apart from one where the rest
were never reached. Digests cover content and never timing — two identical runs must agree, and
no two runs take the same time.

```
orchestrator sdlc explain RUN_ID [OPTIONS]
```

| Option | Description |
|---|---|
| `RUN_ID` | Run id, as printed by `sdlc autorun`. |
| `--json` | Emit the Case as JSON. |

A run from before 3.20.0 has no Case; the command says so and exits 2 rather than printing an
empty table.

### `orchestrator sdlc workflows`

List the workflow profiles available, and which issue types choose them.

Shipped profiles live in the package; a repo may carry its own in `.spine/workflows/`, where a
profile of the **same name wins**. Both are listed with their source, because *"why did this run
use that graph?"* should be answerable without reading two directories.

```
orchestrator sdlc workflows [OPTIONS]
```

| Option | Description |
|---|---|
| `--path` | Repo whose `.spine/workflows/` to include. (default: `.`) |

```
profile          source     chosen for
---------------- ---------- ----------------------------------------
bug              shipped    bug, defect, incident
default          shipped    any unmapped issue type
enhancement      shipped    enhancement, feature, improvement, new feature, story, task
```

**Selection is a lookup, never a judgement.** `sdlc autorun` maps the ticket's issue type onto a
profile deterministically — a model choosing would make the Evidence unreproducible at a commit,
which is the guarantee everything downstream rests on. An unmapped type falls back to `default`
and the run says so rather than skipping research silently.

**The enhancement profile has no `n_rca`.** Root-cause analysis localizes a *symptom*, and a
feature request has none — it would resolve nothing and print "not localized", an empty section
that reads as a finding. An enhancement run records RCA as *not run for this issue type*, which
is a different statement, and its evidence says so in those words.

**It has `n_churn` instead.** `build_rca` also carries a `git log` recency pass, and dropping the
whole node dropped that with it for half of all tickets — "is this area moving?" does not depend
on a symptom. The enhancement's churn is crossed with its **landing sites** rather than a fault
site, which makes it the weaker of the two readings: where a ticket's vocabulary already lives is
what it will attach to, not what it will touch. It is worded accordingly and never says
"regression". One implementation (`sdlc/churn.py`) serves both profiles.

### `orchestrator sdlc workflow`

Show a workflow profile — the SDLC pipeline as a validated graph.

Prints what each node is and, for deterministic nodes, which tool it names. Validation runs
every time: a profile that cannot be validated is a packaging bug, and printing it as if it were
fine is how a broken graph reaches a run. Exit code is non-zero when the profile is invalid.

A **tool** node is deterministic — no model call, no network, no clock, no RNG — and its output
is digested, so the property is checkable rather than asserted. An **agent** node reaches a
model. `n_design` is declared an agent node because that is the target state; it runs with
`llm=None` today.

**`sdlc autorun` executes this graph.** Its deterministic research nodes — `n_investigate`,
`n_rca` (or `n_churn`), `n_blast_radius` — run through the tool registry and compose one `Evidence` artifact
that `validity`, `design` and the acceptance criteria are all judged against. Set
`SPINE_SDLC_IMPERATIVE=1` to fall back to the pre-graph path, which stays available for one
release.

```
orchestrator sdlc workflow [NAME] [OPTIONS]
```

| Option | Description |
|---|---|
| `NAME` | Profile name. (default: `default`) |
| `--json` | Emit the validated IR as JSON. |

Every run writes its research beside the design and review artifacts, and **writes them even
when it parks** — a parked run's evidence is the thing a human is being asked to judge:

| Artifact | What it holds |
|---|---|
| `evidence.md` / `evidence.json` | landing symbols with `file:line`, kind, callers and module; the RCA; a blast radius keyed off **the landing sites**, not a design's proposal |
| `criteria.md` | every acceptance criterion, bound to a symbol or reported as unbound |
| `design-references.md` | whether every file, module and symbol the design names resolves |
| `case.json` | the graph as it executed — a row per node with the digest of what it produced. Read it with `sdlc explain` |

### `orchestrator sdlc address-review`

Read a PR's human review comments, revise the change, and push the fix.

Checks out the PR branch into a throwaway clone, feeds the reviewers'
comments to codegen, re-drives to green (tests + preflight), and pushes a
follow-up commit to the PR branch. Out-of-band and human-triggered — the
autonomous run's merge gate stays the bookend. Needs SDLC_CODEGEN=llm and
an authenticated `gh`.

```
orchestrator sdlc address-review [OPTIONS]
```

| Option | Description |
|---|---|
| `--pr` | The PR URL to address review comments on. |
| `--repo` | Repo clone URL (defaults to SDLC_REPO_URL). |
| `--bot-login` | Skip this author's own comments (the agent's account). |
| `--max-refines` | Refine cycles to reach green. (default: `3`) |

### `orchestrator sdlc remediate`

Spine Seam 3: a drift report → governed remediation runs (one per affected entity).

Plans scoped, guardrailed remediation tasks from the infodrift report (Phase 2) and
runs each through the codegen pipeline with the task as the spec (intake skipped),
grounded by ontomesh (Seam 1) when configured. Default --safe is human-gated: it
leaves a branch + diff to review; --live opens PRs. Each task is its own run under
SDLC_RUN_BUDGET_USD ($25 by default, 0 disables), so a batch of N tasks can spend up to
N times it.

```
orchestrator sdlc remediate [OPTIONS]
```

| Option | Description |
|---|---|
| `--report` | Path to an infodrift full_report JSON. |
| `--mappings` | Path to the confirmed code↔ontology MappingStore JSON. (default: `spine-mappings.json`) |
| `--repo` | Git URL to branch from (default $SDLC_REPO_URL). |
| `--min-severity` | Only remediate findings at/above: warning \| critical. (default: `warning`) |
| `--live` | --safe (default) leaves a reviewable branch+diff per entity (human-gated); --live opens PRs. |

---

## MCP — external tools

Consume onboarded Model Context Protocol servers (governed, audited).

### `orchestrator mcp list`

Discover the allow-listed tools across all configured MCP servers.

```
orchestrator mcp list [OPTIONS]
```

| Option | Description |
|---|---|
| `--config` | Path to an mcpServers JSON file (default: $ORCHESTRATOR_MCP_CONFIG or ./mcp.json). |

### `orchestrator mcp contracts`

Show the ToolContract derived for each onboarded MCP tool (governance view).

Each input is rendered `name (type)`, with the type read from the server's own
JSON Schema at display time — `string|null` for a union, and `any` when the
schema declares no top-level type (an `anyOf`, a `$ref`, or a tool with no
schema). A parallel `input_types` map carries the same labels keyed by argument
name. Display-only: nothing is stored, and `mcp call` serialisation is unchanged.

```
orchestrator mcp contracts [OPTIONS]
```

| Option | Description |
|---|---|
| `--config` | mcpServers JSON file path. |

### `orchestrator mcp call`

Invoke one onboarded MCP tool (server:tool) with JSON arguments.

```
orchestrator mcp call [TOOL] [OPTIONS]
```

**Arguments**

- `TOOL` — Qualified tool name: server:tool.

| Option | Description |
|---|---|
| `--args` | JSON object of tool arguments. (default: `{}`) |
| `--config` | mcpServers JSON file path. |

### `orchestrator mcp ingest-db`

Introspect a DB MCP server's schema into PKG data-layer facts (Entity/Field).

```
orchestrator mcp ingest-db [OPTIONS]
```

| Option | Description |
|---|---|
| `--server` | Name of an onboarded DB MCP server. |
| `--query-tool` | The server's SQL query tool name. (default: `query`) |
| `--sql-arg` | The query tool's SQL argument name. (default: `sql`) |
| `--schema` | DB schema to introspect. (default: `public`) |
| `--config` | mcpServers JSON file path. |

### `orchestrator mcp ingest-docs`

Pull a repo's Confluence/Jira/RAG docs (repos.yaml docs:) over MCP into the docs cache.

The pulled pages are bound to code at read time by `blast_radius`, `explain_symbol` and
`docs_for` — never by `understand`/`state`. Only allow-listed tools that declare themselves
read-only (or, for a `rag` source, that its `trust_read_only` names) are called; anything else is
refused by name. Each source is replaced whole (atomic), and a failed pull keeps the last good one.

```
orchestrator mcp ingest-docs [OPTIONS]
```

| Option | Description |
|---|---|
| `--repo` | The repository whose docs: sources to pull. (default: `.`) |
| `--repos` | The repos.yaml declaring docs: (default <repo>/.spine/repos.yaml). |
| `--source` | Pull only this source name (repeatable). |
| `--config` | mcpServers JSON file path. |
| `--dry-run` | Resolve config and the tool guard; call no tools. |

Sources come from the `docs:` block of `.spine/repos.yaml` (see [USER_GUIDE.md](USER_GUIDE.md)).
Prints one JSON row per source: `status` (`ok` · `failed` · `refused` · `planned`), `pulled`,
`bound` (`N of M`, or `N of at least M (cap reached)`), the `cache` folder, the tools called, and
`collapse` — how many pulled sections are identical to one of the repository's own doc sections.
Exit `2` when the tool guard refuses a source or the config is wrong, `1` when a source failed.

A `rag` source (any RAG system's MCP server — Chroma, Qdrant, Bedrock Knowledge Bases, Ragie, a
`search`/`fetch` pair) has its tools discovered from their input schemas; the row adds `strategy`:
`enumerate` when the server offers a list tool (the corpus is walked, at most `max_chunks`; `bound`
is `N of M`), else `query` — one query per module and class, most-called first, at most
`max_queries` (`bound` reads `queried N of M symbols (cap reached) → K chunk(s)`). `--dry-run`
prints the discovered tool and argument spelling. Two tools that fit one role, a required argument
the pull cannot supply, or an unannotated tool not named in `trust_read_only` are refused by name
(exit `2`) before any call; the code graph is only extracted when a query pull actually runs.

---

## Registry — templates & contracts

> Hidden from `--help` — agent templates and tool contracts are the platform substrate that
> predates the comprehension and SDLC surfaces. Registered, documented, still invocable.

Manage reusable capability templates and API contracts in the registry service.

### `orchestrator template register`

Register a new agent template from a JSON or YAML file.

```
orchestrator template register [FILE]
```

**Arguments**

- `FILE` —

### `orchestrator template list`

List agent templates.

```
orchestrator template list [OPTIONS]
```

| Option | Description |
|---|---|
| `--tag` | Filter by tag. |
| `--status` | Filter by lifecycle state. |

### `orchestrator template show`

Show the latest published version (or a specific version).

```
orchestrator template show [ID] [VERSION]
```

**Arguments**

- `ID` —
- `VERSION` —

### `orchestrator template publish`

Promote a draft to published.

```
orchestrator template publish [ID] [VERSION]
```

**Arguments**

- `ID` —
- `VERSION` —

### `orchestrator template deprecate`

Mark a published version as deprecated.

```
orchestrator template deprecate [ID] [VERSION]
```

**Arguments**

- `ID` —
- `VERSION` —

### `orchestrator contract register`

Register a new tool contract from a JSON or YAML file.

```
orchestrator contract register [FILE]
```

**Arguments**

- `FILE` —

### `orchestrator contract list`

List tool contracts.

```
orchestrator contract list [OPTIONS]
```

| Option | Description |
|---|---|
| `--tag` | Filter by tag. |
| `--status` | Filter by lifecycle state. |

### `orchestrator contract show`

Show the latest published version (or a specific version).

```
orchestrator contract show [ID] [VERSION]
```

**Arguments**

- `ID` —
- `VERSION` —

### `orchestrator contract publish`

Promote a draft to published.

```
orchestrator contract publish [ID] [VERSION]
```

**Arguments**

- `ID` —
- `VERSION` —

### `orchestrator contract deprecate`

Mark a published version as deprecated.

```
orchestrator contract deprecate [ID] [VERSION]
```

**Arguments**

- `ID` —
- `VERSION` —

---
