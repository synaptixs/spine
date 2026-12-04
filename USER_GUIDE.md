# User Guide — Spine

> **Spine** is the product; it's distributed as the **`synaptixs-spine`** package
> and its command is **`orchestrator`**. Install lines and commands below use those
> names verbatim.

Point it at a **code repo** and a **requirements source** (a Confluence page, a
Notion page, or a Markdown file). It turns requirements into working, tested code
and opens a **reviewed pull request** — pausing for **your approval** at two
points: before it starts building, and before anything merges.

You stay in control the whole way. Nothing is pushed, merged, or written to your
tracker unless you say so.

This guide is a straight line. Do **Step 0 → Step 4** and you'll have your first
change in hand. Everything after that is optional, in roughly the order you'll
want it.

| Steps | You get |
|---|---|
| **0–4** | Installed, configured, and your first feature built locally — then a real PR. |
| **5–6** | Preview before you run; run fully offline on a local model. |

---

## Step 0 — What you'll need

The essentials (Steps 1–4):

- **Python 3.12+** and **[uv](https://docs.astral.sh/uv/)**
  — `curl -LsSf https://astral.sh/uv/install.sh | sh`
- **An LLM** — either an API key (`OPENAI_API_KEY` or `ANTHROPIC_API_KEY`)
  **or** [Ollama](#step-6--run-fully-offline-on-a-local-model-no-api-key) for a
  local model with no key (Step 6).

Add these when you want real source/PR work (Step 4 onward):

- **Confluence / Jira** credentials — to read requirements and (optionally) file issues.
- A **GitHub repo** — the repo it builds *into* — plus a token or GitHub App for private repos.

You do **not** need Docker, a database, or any servers for Steps 1–6.

---

## Step 1 — Install

```bash
uv tool install --python '>=3.12' 'synaptixs-spine[sdlc]'
```

See [SETUP.md](SETUP.md#install-the-published-tool) for all extras, upgrades,
uninstalling, and [source checkouts](SETUP.md#2-install-from-source). The rest of
this guide writes `orchestrator …`; on a checkout use `uv run --frozen orchestrator …`.

---

## Step 1.5 — See what it knows about your repo (no configuration yet)

Before any of the setup below, Spine can already read your code. `state` needs **no API key and
no `.env`**, and **writes nothing** — it prints what it found:

```bash
orchestrator state /path/to/your/repo
```

On a clean machine that is 25 seconds to install and under a second to answer. Everything in
this step is deterministic: no model runs, so the same commit always produces the same report.
`orchestrator profile` and `orchestrator pkg extract --json` are the same — read-only, keyless.

Configure when you want Spine to *write* code, which is Step 2 onward.

> **`understand` is the one read command that does write.** It builds the committed knowledge
> base — `episteme/` inside the repo — because that artifact is meant to be reviewed and
> committed. Use `state` while you are evaluating; use `understand` once you have decided the
> bank belongs in your repository.

---

## Step 2 — Configure

Run `orchestrator init` to scaffold `.env`, then `orchestrator doctor` from that
directory to check readiness. [Credentials and model selection](SETUP.md#credentials-and-model-selection)
lists the settings for a first build, real sources, and live PRs. Read-only
comprehension needs no model key.

---

## Step 2.5 — Understand the project (optional, recommended)

Build a committed, code-true knowledge base before generating anything:

```bash
orchestrator understand .        # writes ./episteme/*.md
```

The deterministic graph renders architecture, domain, conventions and glossary pages
under `episteme/`. Brownfield repos get a map; a greenfield stub grows as code lands.
Use `--refresh` to re-extract and `--check` to verify a committed bank without writing.
[KNOWLEDGE_GRAPH.md](KNOWLEDGE_GRAPH.md) explains persistence and CI use. Keep
untracked design notes outside the repo: the graph reads Markdown from disk, including
untracked files, which can make a local bank differ from CI.

Your repo's **documentation** is folded in at the same time: Markdown, reST, and plain-text
docs and **HTML** (plus **PDF** with `[docs]`, and **Word/Excel** with `[office]`) become
`Doc` nodes linked to the code they
describe. Nothing to turn on — a repo with no docs just skips it. This powers the
**Documentation** section in `state` (below) and the `docs_for` `/spine` tool.

### Bringing diagrams & recordings into the graph

Architecture diagrams and recorded design reviews hold a lot of the *why* that never makes it
into code. Spine can fold them in too — as the same `Doc` nodes + `MENTIONS` — but through one
deliberate extra step, because OCR and speech-to-text are model inference and must stay out of
the deterministic build.

Run the opt-in producer once:

```bash
orchestrator media extract docs/architecture/     # OCR diagrams (needs [media] + tesseract)
orchestrator media extract review.mp4             # transcribe locally (needs [asr])
```

It writes a reviewable transcript artifact under `.spine-media/`; **review and commit it**. From
then on `understand`/`state` read that plain-JSON artifact like any other doc and never run a
model — same commit in, same graph out. A media file with no artifact is simply skipped, so this
changes nothing until you choose to run it. Transcription stays on your machine unless you pass
`--asr api --allow-remote`, which uploads the media to a remote service. See the
[CLI reference](CLI_REFERENCE.md) for all options.

**Check what binds before relying on the graph.** The precision-first binder recognizes
`snake_case`, dotted paths and multi-word `CamelCase` as code identifiers; a single
capitalized word such as `Invoice` is treated as prose and will not link. Diagrams
with service/class identifiers bind better than recordings that use only prose names.
Run one real sample, review and commit its artifact, then inspect the Documentation
section in `state` or ask `docs_for` which symbols it bound. Transcripts remain
searchable as `Doc` text even when few symbols link.

For a **team-facing snapshot of what the repo is today and how healthy it looks**, use
the Current State report (also no LLM — synthesized from the same graph):

```bash
orchestrator state .                       # developer view, to stdout
orchestrator state . --lens stakeholder    # plain-language view
orchestrator state . --out STATE.md        # write it to a file
orchestrator state . --out report.html     # single self-contained HTML report you can email
orchestrator state . --no-timestamp        # omit generated-at, for byte-stable CI diffs
```

`--out report.html` emits a **self-contained** page — CSS and diagrams inlined, nothing fetched
— so a saved or emailed copy still renders. Any other extension emits markdown.

With `--no-timestamp`, `state` is byte-stable: two runs of the same commit produce identical
files, so you can diff a report or check it into CI. `understand` has the same guarantee.

The report covers infrastructure, architecture, dependencies, call hotspots, test and
doc coverage, and recommendations. See [the command reference](CLI_REFERENCE.md)
for every section and flag. Re-run to refresh; it writes only with `--out`.

To turn one feature idea into a **grounded design before writing code**, use `design`:

```bash
orchestrator design . --title "Add CSV export" -c "downloads a .csv"   # heuristic, to stdout
orchestrator design . --title "Add CSV export" --llm --out DESIGN.md   # a model writes it from research + code
```

It anchors the design to the repo's real modules and adds a **Blast radius** section from the
knowledge graph — for each module the design touches, who imports it and which of its symbols
have the most callers (the risky-to-change hotspots) — plus a **Unverified references** flag
for any named path that doesn't exist in the graph (a hallucinated file, or a genuinely new
one to confirm). Deterministic by default. With `--llm` (needs a provider) research runs first
and a model writes the design from its landing sites and the code: the root cause, the smallest
change, what must keep working, the files. The rules design is the floor: the model may add a
file, drops one only with a reason it states in the design's Risks, and any failure gives the
rules design. Symbol-level hotspots need a call graph, so on languages without one the report
says so and gives module-level impact only.

**In `sdlc autorun`, the same model-written design is opt-in:** set `SDLC_MODEL_DESIGN=1`. The
design call then counts toward the run's budget (a cap it would cross parks the run in
`design`), the run writes `model-design.json` beside `design.md`, and the log says whether the
model's design or the fallback was used. It is off by default because its measured effect is
promising but not proven: on 50 benchmark issues, 33 resolved against 30 without it, which is
not yet a measured gain. `sdlc plan` keeps the rules design either way, so the approved plan
shows the rules design while a run with the switch on builds from the model's.

To **research a ticket against the codebase before designing**, use `investigate` — it takes a
ticket (from a source or inline) and produces a brief: where it lands in the code (real
symbols with `file:line` + caller counts), the relevant committed `episteme/` knowledge, and,
when the pipeline's registry DB is configured, prior-run notes. Deterministic, no LLM.

```bash
orchestrator investigate . --source jira://PROJ-123     # research a real ticket
orchestrator investigate . --title "Login 500s on empty token"   # or an inline problem
```

When you have a **stack trace or a failing test**, `localize` resolves each frame to the repo
symbol it names (`file:line`), points at the likely fault site, and lists who calls it — the
first step of a root-cause investigation. Deterministic, no LLM. Feed it a trace via `--trace`,
`--text`, or stdin:

```bash
pytest 2>&1 | orchestrator localize .            # pipe a failing run straight in
orchestrator localize . --trace crash.log        # or from a saved traceback
```

For the **full root-cause analysis**, `rca` goes a step further: it localizes the bug, then
reports the fault site, ranked root-cause **hypotheses** with evidence (callers, recent git
churn, the exception), the **regression surface** a fix must cover, and a scoped fix approach.
It **stops at the report — no code is changed** (a human decides). Deterministic by default;
`--llm` enriches the hypotheses. The bug can be a trace, a `jira://` Bug, or inline text:

```bash
pytest 2>&1 | orchestrator rca .                 # a failing test → grounded RCA
orchestrator rca . --source jira://PROJ-42        # a Jira Bug → grounded RCA
orchestrator rca . --trace crash.log --llm --out rca.md
```

Before you change a symbol, `regression` tells you **what to re-test**: it walks the call
graph to find everything that depends on the target, then splits the blast radius into tests
that already exercise it and production code with **no covering test** — the regression gaps.
Deterministic, no LLM. Give it a symbol or a fault site:

```bash
orchestrator regression . --symbol validate_token   # what breaks if I change this?
orchestrator regression . --trace crash.log          # or use the fault site from a trace
```

> **Call graphs.** `localize`, `rca`, and `regression` (and the design **Blast radius**) trace
> caller/callee edges — now extracted for **Python, C, C++, C#, Java, TypeScript, JavaScript, Go, PHP, Perl, Kotlin, and Ruby** (Java/TS
> call graphs were added alongside these commands). On a language without one, the reports say
> so and fall back to module-level impact rather than implying zero.

> **Local path _or_ git URL.** `understand`, `state`, `profile`, `catalog plan`, and
> `pkg extract`/`export`/`docs` accept either — `orchestrator state https://github.com/org/repo`
> shallow-clones it to a temp dir, analyses it, and cleans up (for `understand` on a URL the
> episteme lands in `./episteme`, since the clone is transient). Public providers
> (github.com / bitbucket.org / gitlab.com) work out of the box; add an enterprise host with
> `ORCHESTRATOR_REPO_ALLOWED_HOSTS=git.acme.com`. `file://`, plaintext `http://`, and
> private/loopback hosts are always refused (SSRF guard). The web UI exposes the same on every
> Understand page — a **Browse…** button to pick a local folder, or paste a URL.

**Where it's stored.** `episteme/` is the one artifact you **commit** — the durable,
versioned, code-true doc your team and any AI tool reads. The graph it renders from is a
regenerable cache at `~/.cache/orchestrator/pkg/` (rebuilt from code on every commit, so it
can't go stale); the Current State report is a *view* you regenerate on demand. So the habit
is: `orchestrator understand .` → commit `episteme/`, then re-run whenever the code moves.

> **Deep dive:** see **[KNOWLEDGE_GRAPH.md](KNOWLEDGE_GRAPH.md)** for the full PKG
> guide — the data model, the CLI (`pkg extract` / `export` / `docs`), **where each
> artifact is persisted**, how grounding uses it, and how it works for brownfield and
> greenfield projects.

> **Multi-language.** Comprehension covers Python, Java, TypeScript, JavaScript, C#, C, C++,
> Go, Rust, PHP, Perl, Kotlin, Ruby and SQL. Install the matching [SETUP extras](SETUP.md#optional-extras).
> Ruby reads `.rb`/`.rake`/`.gemspec`/`.ru` (structure, mixins, `require`s and calls; an untyped
> receiver such as `order.lines` is listed as untraced, never guessed) and skips `db/migrate` and
> `db/post_migrate` by name — `pkg extract` prints how many. A Rails app's `config/routes.rb` (and every
> file its `draw` calls reach) becomes `Endpoint` nodes linked to their controller actions, and its ActiveRecord
> models and `db/schema.rb` become `Entity` nodes with their associations and columns.
> Rust comprehension reads Cargo target and semantic module identities without running Cargo;
> Rust code generation and build/test execution are a later phase.
> Kotlin reads `.kt` only — a `.kts` Gradle script is a build DSL, not source, so it gets a
> separate reader that turns `include(":core:data")` and `project(":core:model")` into a
> module dependency graph instead of parsing it as code. It also reads the Android data
> layer: Room entities and DAO reads/writes, and Retrofit calls, which make a mobile app
> a **consumer** in the multi-repo join rather than a provider. A Kotlin *service* is a
> **provider**: Ktor `routing { get("/topics") { … } }` and Spring MVC controllers both become
> `Endpoint`s, so `pkg joins` can pair an app's Retrofit call with the service answering it.
> The Spring reader is shared with the **Java** front-end, which until then read JAX-RS only.
> **Multiplatform** repositories render per source set: `expect`/`actual` declarations get
> distinct ids instead of colliding on one, linked contract-to-implementation by `IMPLEMENTS`,
> and `state` treats `commonMain`/`androidMain`/`iosMain` as the components they are.
> Kotlin **codegen** runs on Gradle: `sdlc feature --language kotlin` scaffolds a
> `kotlin("jvm")` project or writes into an existing one, then runs `./gradlew test` on the
> modules the change touched. A repo with neither a `./gradlew` nor `gradle` on PATH stops
> with that message rather than reporting a suite that never compiled. **Android** repos work
> the same way with two differences: the Gradle module is picked from the target package,
> because a large app keeps no sources at its root, and the tests run as that module's own
> JVM unit-test task. That task is usually `testDebugUnitTest`, but product flavours rename
> it — Spine asks Gradle and uses the name it reports. Set `ANDROID_HOME`; instrumented
> tests and emulators are out of scope, so a generated screen gets a JVM-testable slice and
> an explicit `TODO: UI test` rather than a silent gap.
> Language-specific extraction (including SQL migration folding, C/C++ include graphs,
> Go interface satisfaction, routes and data layers) is described in
> [KNOWLEDGE_GRAPH.md](KNOWLEDGE_GRAPH.md). Build tools and test runners are in the
> [agent guide's toolchain table](AGENT_GUIDE.md#10-language-support--toolchains);
> the [CLI reference](CLI_REFERENCE.md) covers language, dialect and layout flags.
> For C/C++, the optional `[clang]` extra adds member-call edges between grounded
> symbols; included `.h` files use C++ routing when reached from a C++ source file.
> Check the reported recovered-site and parsed-TU counts: missing headers can
> leave most calls unresolved. Repository include roots are inferred conservatively;
> benefit and runtime vary by codebase. Installing `[clang]` or `[all]` enables
> the pass automatically. OpenCV measured 300.296 s with clang versus 29.501 s
> without; use it for batch work when the extra relationships justify that cost.
> For extraction without clang, follow the fresh-environment `[c,cpp]` or
> `[languages]` path in [SETUP](SETUP.md#optional-extras). See the
> [support contract](docs/evals/clang-semantic-release-readiness.md#support-contract)
> and [five-repository evaluation](docs/evals/clang-semantic-step3b.md).
> Python needs no parser extra. SQL uses SQLite by default; `[sql-postgres]` adds
> Docker-backed Postgres validation. See the dedicated [PHP](#php-code-generation),
> [Perl](#perl-code-generation) and [Ruby](#ruby-code-generation) sections below for brownfield behavior.

### Working with existing repos (brownfield) — and how knowledge grows

Spine understands a repo from its **own code**: it builds a Product Knowledge Graph
(PKG) and a committed `episteme/`, then grounds every action in that. ontomesh
(domain ontology) is an *optional* add-on — not the thing that reads your code.

**Brownfield — comprehend, then deliver:**

1. **Comprehend** the existing codebase (deterministic, no LLM):
   ```bash
   orchestrator understand .       # PKG → episteme/*.md
   orchestrator profile .          # quick architecture profile
   orchestrator audit .            # surface findings / issues
   ```
2. **Deliver** new intents or bug fixes, grounded in the repo's real layout and
   conventions — `--layout auto` follows the existing structure and never scaffolds:
   ```bash
   orchestrator sdlc feature --source file://./spec.md --safe
   ```
   The `[grounding] target-KG context: N chars` line is it reusing what's already there.
   When the repo declares the oldest Python it supports (`requires-python`, `python_requires`, or its
   `Programming Language :: Python :: X.Y` classifiers), codegen is told not to use syntax newer than that.
3. **Findings** come from the same PKG: blast-radius scoping, the reviewer pass, `audit`.

**Greenfield — knowledge grows as you build.** The first `understand` writes a stub and
the first `feature` run scaffolds `src/<package>/` + `tests/`. From there the PKG and
`episteme/` fill in with every feature that lands — re-run
`orchestrator understand . --refresh` so the committed knowledge keeps pace. The repo
accumulates its own code-true memory as it grows.

> **Optional domain layer.** For domain-heavy systems (fraud, telecom, healthcare) you
> can compose *business-domain* knowledge on top of the code-true grounding (Spine
> Seam 1, `SPINE_ONTOMESH_URL`) — see [OPERATIONS.md](OPERATIONS.md#the-semantic-spine).
> It augments comprehension; it never replaces the PKG.

### Is the graph actually right?

Grounding is only worth as much as the graph under it, so the accuracy is a number you can
check rather than an adjective in a README.

```bash
orchestrator pkg verify .        # does the graph contradict itself? (dangling edges, provenance)
orchestrator pkg accuracy        # precision & recall per kind, per language, vs a labelled corpus
```

[BENCHMARK.md](BENCHMARK.md) carries the measured precision/recall and limits,
with a command to reproduce each claim. Fixture precision does not establish that
every edge in an arbitrary repository is correct; missing calls and ambiguous
receivers remain grounding limits.

Three further oracles measure a real repository rather than fixtures:

```bash
orchestrator pkg accuracy . --oracle parity      # declared routes/tables vs what the graph holds
orchestrator pkg accuracy . --oracle invention   # calls to names that don't exist
orchestrator pkg accuracy . --oracle runtime     # CALLS recall from actually running your tests
```

`--oracle runtime` **executes your test suite** — it is never implied, always echoes the command
first, and measures recall only. Both `runtime` and `invention` are **Python-only**: on other
languages `invention` reports every candidate as *unexaminable*, which prints as `0` and means
"not measured", not "clean". `pkg verify` is the complement — it catches self-contradiction, but
it cannot catch a fabricated edge whose target node was fabricated alongside it.

### Docs that live outside the repo — Confluence and Jira

`blast_radius`, `explain_symbol` and `docs_for` list the doc sections that describe a symbol.
The repository's own docs are always there; pages that live in Confluence, or the Jira issues
that specified the code, join them once you declare them in `.spine/repos.yaml` and pull them
through an onboarded MCP server (see [OPERATIONS.md](OPERATIONS.md) §9):

```yaml
repos:
  app: ..                       # this checkout (paths are relative to .spine/)
docs:
  app:                          # a key declared under repos:
    - name: handbook            # unique per repo; also the cache folder name
      server: atlassian         # an onboarded server in mcp.json
      confluence: {roots: ["123456"], max_depth: 3, max_docs: 100}
    - name: tickets
      server: atlassian
      jira: {jql: "project = APP AND labels = api", max_issues: 100}
```

```bash
orchestrator mcp ingest-docs --dry-run     # which tools would be called, nothing is
orchestrator mcp ingest-docs               # pull every declared source into the docs cache
```

Each source declares exactly one of `confluence` (page-id `roots`, walked to `max_depth`, at most
`max_docs` pages — defaults 3 and 100) or `jira` (`jql`, at most `max_issues` — default 100). A
mistake names the entry: `docs[app][1]: declare exactly one of 'confluence', 'jira' or 'rag'`
(`rag` — a RAG system's MCP server — is described below). A file without a `docs:` block is as
valid as before.

What you then see:

- **In `blast_radius` / `explain_symbol`**, external sections sit in `docs` beside the repo's,
  with `origin: "mcp:<server>"`, the `source`, the page `title` and `url`. A section identical to
  one of the repo's own (a Confluence mirror of `docs/`) is listed once, under the repo doc, with
  `also_in`.
- **In `docs_for`**, a symbol lookup keeps `docs` (the repo's) and adds `external`; the summary adds
  `external_doc_count`, `external_documented_symbols` and `external_drift` — counted apart, never
  mixed into the repository's numbers.
- **Every answer that read them carries `external_docs`**: per source, `status` (`ok`, `failed`,
  `never_pulled`), `pulled_at`, `age_days` and `stale` (older than 7 days). A failed pull keeps
  showing the last good data and says from when.

Pages are bound to code **when a tool reads them**, not when they are pulled — rename a class and
the page that named it stops listing it (and shows up as external drift) without a re-pull.
`understand` and `state` never read pulled docs: CI cannot pull them, and `episteme/` must be
reproducible there.

#### A RAG system's MCP server — the `rag:` kind

Any retrieval system that publishes an MCP server (Chroma, Qdrant, Bedrock Knowledge Bases, Ragie,
or a `search`/`fetch` pair) can be a third kind of source — no code, just the entry:

```yaml
docs:
  app:
    - name: kb
      server: chroma                  # onboarded in mcp.json, its tools on the allow list
      rag:
        collection: app-docs          # where the server takes one (collection_name, knowledge_base_id)
        top_k: 10                     # chunks per query (default 10)
        max_queries: 300              # query path: at most this many modules/classes asked (default)
        max_chunks: 2000              # enumerate path: at most this many chunks walked (default)
        trust_read_only: [chroma_get_documents, chroma_query_documents]
```

Every key is optional. The pull reads each allowed tool's input schema to find its role: a
**list** tool (`get_documents`, `list_documents`, `scroll`) means the whole corpus is walked; a
**retrieve** tool (a required `query`/`q`/`question`/`search_query`/`query_text`/`text`, or an
array `query_texts`) means one query per module and class of your code, the most-called first,
each asking for the symbol's short name. `tool:` and `query_arg:` pin the tool and its query
parameter when detection can't — if two tools fit, the pull refuses and names both rather than
guess.

**`trust_read_only`** is how you vouch for tools the server does not mark read-only. The pull
calls only allow-listed tools that declare `readOnlyHint: true` — and neither chroma-mcp nor
mcp-server-qdrant declares it on any tool — so name the ones you have checked here, in the
committed file, where review sees it. A tool not on the server's `allow` list stays refused
whatever this says.

What a chunk adds to the read tools: it is **listed** in `docs` (with `origin: "mcp:<server>"`)
only where the binder finds exactly one symbol it names — retrieval is not a mention. For a
symbol a query pull asked about, the match also carries `external_retrieved_count` and
`external_unverified_count`, and the markdown says `10 retrieved, 2 name the symbol`: the other
eight came back for the query but name nothing the binder can tie to it, so they are counted, not
listed. A chunk whose source metadata is one of your repo's own doc files (same repo-relative
path) is that file, indexed — it collapses into the file's sections as `also_in`. Only a walked
corpus reports external drift; a query only ever retrieves text about names that exist.

### Which ticket was this code written for? (opt-in)

`understand` and `state` both accept `--intents`, which records the ticket each symbol was last
changed for as `Intent` nodes and `SERVES` edges, read from `git blame` plus commit messages.

```bash
orchestrator understand . --intents
```

> **It is opt-in because it costs roughly 3× the CPU** of a plain run — one `git blame` per
> file. Two surfaces read it, both since 3.27.0: `orchestrator investigate --intents` names the
> ticket each landing symbol was last changed for, and `pkg export --intents` writes the facts
> back out. `pkg extract` still has no `--intents` flag, and `--intents` does not apply with
> `--repos`, because blame is per repository.

---

## Step 3 — Your first build (local and safe)

This is the core loop, with zero infrastructure. It reads one requirement, writes
code grounded in the target repo's own structure, generates tests, and leaves you
a **local branch + diff** to inspect. No pushes, no PRs, nothing external.

The full pipeline, and where **you** stay in control — nothing crosses a gate without you:

```mermaid
flowchart LR
    src["Requirements source<br/>(Confluence · Jira<br/>OpenSpec · file)"]
    intent["Intents + specs"]
    gate1["HUMAN GATE<br/>approve intents"]
    code["Grounded codegen<br/>+ tests (refine loop)"]
    review["Review + verify"]
    gate2["HUMAN GATE<br/>approve merge"]
    pr["PR opened / merged"]
    src --> intent
    intent --> gate1
    gate1 --> code
    code --> review
    review --> gate2
    gate2 --> pr
```

> `sdlc feature --safe` (this step) runs the middle of that flow locally and stops at a
> branch + diff. The two gates are enforced by the autonomous `sdlc run` (Operations Step 7).

```bash
orchestrator sdlc feature --source confluence://<page_id> --safe
```

- `--source` also accepts `notion://<page_id>`, `file://./spec.md`,
  **`jira://<root>`** (read existing tickets — `jira://PROJ-123` walks an issue and its
  subtasks/epic children, `jira://PROJ` a whole project, `jira://jql/<query>` a saved
  search; uses the same `JIRA_*` creds as issue creation), or
  **`openspec://<change-id>`** (spec-driven: reads an [OpenSpec](https://openspec.dev)
  change under `openspec/changes/` and maps its `### Requirement:`/`#### Scenario:`
  blocks straight to acceptance criteria — **deterministic, no LLM extraction**, so
  intents are exactly what the spec states; `openspec://` alone runs every change).
  To go the other way — **bootstrap** an OpenSpec change *from* a wiki page for a human
  to polish — run `orchestrator openspec draft --source confluence://<id> --out ./openspec`,
  edit the generated `openspec/changes/<id>/`, then `sdlc feature --source openspec://<id>`.
  Add a repo path (`openspec draft ./my-service --source …`, or `--repos` for several) and
  the draft is **grounded**: the `## Grounding` section gains the landing sites with
  `file:line` and each criterion bound against the graph. The prose is unchanged — grounding
  adds the code's facts beside it, labelled, so you can tell a checked line from a written
  one. Without a repo you still get that section, saying the draft is ungrounded and that
  nothing checked it. `tasks.md` is one checkbox per criterion in **either** mode.
  **Check a requirement before you build it.** Spine does not write requirements — a person,
  Claude in a chat or a wiki page does — but it can say whether they are clear and what the code
  already holds: `orchestrator openspec check <change> ./my-service` runs a deterministic gate
  (a problem, named users, an observable outcome, every open question answered or handed to a
  named owner) and lists the criteria that already name code that exists. No model is called.
  Start from one sentence with `openspec draft --idea "…"`, answer what it asks with
  `openspec answer <change> --question … --answer …` (or `--answers file.yaml`), and check again.
  A change drafted from a ticket, or written by hand, gets its problem, users and outcome the
  same way (and its non-goals): `check` prints the `openspec answer` line for each one missing, and the four
  why-questions are accepted whether or not the change asks them.
  Each answer is recorded in `proposal.md` with who gave it as Spine saw it; the spec writer then
  treats it as a fact, and lists any question still open as an *unanswered assumption* instead of
  guessing. From an assistant, the same two steps are the `requirements_check` and
  `requirements_answer` tools.
  **Compare ways to build it.** Write candidate solutions under `## Options` in the change's
  `design.md` (or let Claude write them), then `orchestrator openspec options <change> ./my-service`
  measures each against the graph with no model — the code it names that exists and the code it
  invents, its callers, the untested code it reaches, the docs that describe it — and recommends
  one by a printed rule that favours the smallest, safest change. You choose:
  `openspec answer <change> --question "Which option do we take?" --answer 2`; a change with
  options does not pass `check` until you have. `--generate` asks a model for 2–4 options first —
  one call, refused before it is made when its estimate is over $0.10 (set
  `ORCHESTRATOR_IDEATION_MODEL` to a cheaper or local model). Over MCP the comparison is
  `requirements_options`; generating is `requirements_generate_options`, a plan-level tool.
  **Start from a product idea.** `orchestrator openspec frame "<idea>"` writes a *framing change*
  that asks the four why-questions once; answer them, and `openspec frame --from <framing>
  --capability "…"` drafts one change per capability (at most 8 per framing, counting any it
  already drafted). Each carries the framing's
  problem, users and non-goal, marked as inherited from it, and asks only its own outcome.
  `frame --from <framing> --generate` proposes the capabilities first — one capped call into the
  framing's `## Capabilities`, which you edit before drafting. Over MCP: `requirements_frame` and
  `requirements_generate_capabilities`, both plan-level.
- `--safe` is the safe default: dry-run tracker, local commit, **no push**.
- Pin one requirement with `--intent <intent-id>` if a page has several.

> **Stable, tracked backlog.** The extracted intents are cached deterministically
> (first run extracts; later runs reuse — no re-fetch, no LLM — until `--refresh`, or until a
> `file://` source's content changes, which re-extracts and says so; a spec planned with
> `--follow-links` is re-extracted only by `sdlc plan --refresh --follow-links`),
> so a pinned `--intent` is stable. Each run also writes a **`BACKLOG.md`** ledger:
> `[ ]` todo, `[~]` in progress (a `--live` PR is open), `[x]` done (PR merged, via
> `sdlc complete`). View/regenerate it anytime with
> `orchestrator backlog --source confluence://<page_id>`.

> **Isolated test env.** The pipeline runs the generated tests in a **per-project
> venv** it creates in the worktree, installing pytest + the project's deps (and any
> missing import) automatically — so you don't pre-install test deps. Optional knobs:
> `SDLC_TEST_ISOLATION=local` uses the orchestrator's own interpreter instead;
> `ORCHESTRATOR_LLM_TIMEOUT_SECONDS` (default 120) widens the LLM timeout for large pages.

> **Tests that cannot run under Spine's interpreter.** For a project that needs its own
> interpreter or runner (an old Django, a suite driven by a script, anything in a container), set
> `SDLC_TEST_COMMAND` to a JSON array — an argv, run **without a shell**:
> `SDLC_TEST_COMMAND='["docker","exec","-w","/testbed","my-container","./run-tests.sh","{files}"]'`.
> `{files}` must be a whole element; it expands in place to the Python test files this run added
> or modified since it began (a name starting with `-` is passed as `./-name`). If there are none the
> run fails with exit code 5 — it never runs the whole suite. While it is set Spine builds no host
> venv, skips its in-loop `mypy` pass, takes no whole-suite baseline and does not auto-install a
> missing module into the host. Your script maps files to the project's own test labels. If the
> project is installed in that environment, put the worktree first on `PYTHONPATH` there, or the
> installed copy shadows the code Spine edited. A timeout stops the command Spine started — for
> `docker exec` that is the client, not the process inside the container — so have your script
> enforce its own limit there. The command is run as you and is read from the environment or
> `.env` like the other `SDLC_` settings; treat that file as code you trust. It applies to
> `sdlc feature`, `sdlc autorun` and the MCP tools that call the feature runner, for Python
> projects; not to the Temporal worker or the experimental agentic tools.

**Code structure (`--layout`).** The runner places generated code by target:
- **Greenfield repo** → it **scaffolds** a `src/<package>/` skeleton (package name
  derived from the repo, e.g. `Example-Service.` → `example_service`),
  with `tests/` and a pytest-ready `pyproject`, then generates into it. The first
  `--live` run lands this structure on the remote as part of the PR; later runs detect
  it and extend it.
- **Existing codebase** → it **follows the repo's layout**, never scaffolding. For Python
  that means a package (`src/<pkg>/` or `<pkg>/`), an **AWS SAM** repository (the Lambda
  function directory `template.yaml` names as `CodeUri` — the one holding a file the design
  names, else the one with the most Python — with each function's `requirements.txt` and
  `boto3` installed for its tests), or a repository of top-level modules. For C#, generated code
  declares the project's own namespace (its `<RootNamespace>`, or what its files already declare).
- **A project below the root** is followed too: with no root build file, TypeScript, Go, C and
  C++ look for one further down (`frontend/package.json`, `svc/go.mod`,
  `native/CMakeLists.txt`) and take the project holding the files the design names — else the
  one with the most source. Dependencies install and tests run in that directory.
- If `--layout auto` finds source it cannot place, it **stops** and says so rather than
  scaffolding a new project beside it (exit 2). This holds in every language but SQL, whose
  scaffold is only a `migrations/` README; the message names the build file it looked for (no
  `.csproj`, no `go.mod`, …). One file is enough to stop it; a sample under `docs/`, `doc/`,
  `examples/` or `samples/` is not. `sdlc plan` warns about this before the Build (a
  `layout_would_stop` Validity finding).
- Default is `--layout auto` (the above). Force it with `--layout new|existing`, and
  override the name with `--package-name <name>`.

**Tests that were already failing** don't count against a run. Before generating code the
runner runs the suite once and records what fails (`[baseline] …`); afterwards only new
failures are sent to refine, and it is told which failures are not its to fix. A test file
that cannot even be imported no longer stops the rest of the suite. `SDLC_TEST_BASELINE=0`
skips the extra run; then a failure made only of old test files missing a dependency stops the
run with that diagnosis instead of asking the model to edit code.

**C# (.NET) runs get the same baseline.** `dotnet test` runs once before anything is generated;
tests that already fail are left out of what refine reads (their failure blocks, messages and stack
traces), so it is not invited to edit their files. A test is identified by the name `dotnet test`
prints for it — checked on xunit; NUnit and MSTest may print the method name alone. A run whose test
host crashed, or whose summary disagrees with the failures named, names none: it cannot say what
failed, so it is never judged "only the old failures" — and neither is any run whose output holds
error-like text (`error CS…:`, `error :`) anywhere, because telling a build error from a test's
message is not something to bet a green verdict on (a repository whose old tests print such text
is judged as it was before the baseline). Two things end a C# run before it spends
anything, with `VERDICT: BLOCKED` and exit code 2, and hand the ticket back: the repository does not
compile before any change (no test can run, so there is nothing to judge a change against), or the
machine cannot build it at all (an unreachable or unauthorised NuGet feed, no matching .NET SDK,
nothing to build in the directory). Fix the base branch or the environment, or set
`SDLC_TEST_BASELINE=0` to skip the check. A baseline that times out or cannot be read stops nothing.
Once a run is under way, an unreachable feed, a missing SDK or the time limit end it instead of
being sent to refine; a package the change itself added that does not resolve, or a project file
asking for an SDK the machine lacks, still goes to refine, since editing the project file fixes it.
`SDLC_TEST_BASELINE=0` switches all of this off.

**Refine fixes the code, not the tests.** The one exception is a ruff or mypy finding in a
Python test the run itself created: refine may fix that finding in that file. A failing test run
never unlocks it, and neither does a test that was there before the run. A refine edit to such a
test that removes or changes an existing `assert`, or removes a test, is refused and reported in
the change summary. Other ways of weakening a test (a skip marker, a changed expected value) are not caught
yet. A module docstring written after `from __future__` (ruff E402) is moved to the top before
refine is needed at all.

**Refine stops when it is not getting anywhere.** If two edits in a row leave the failing test run
exactly as it was (the same output, ignoring the runner's timing line, object addresses and the
unique part of temporary paths), the run stops instead of spending the rest of its attempts: another
edit is not going to change it. A model-written test that asks for something the ticket never stated
is the usual cause. It stops the way an exhausted allowance does: `VERDICT: FAILED`, with the work
left in the run's worktree, unless the failing test is one the coverage stage wrote and withdrawing it
makes the suite pass. The message names the failing test; when the run wrote that test it says so and
lists the ticket's stated and proposed criteria, so you can see whether anything asked for it. It does
not decide that for you. A timed-out run, and one whose output hit the runner's 4,000-character limit,
are never counted as a repeat. Only the failing-tests allowance is watched, not type errors or required
behaviour, and only the CLI, MCP and autorun path (the Temporal workflow is unchanged).
`SDLC_REFINE_PROGRESS=0` turns the check off.

When the loop would stop (a stall, an exhausted allowance, a refine that edits nothing) and **every** failing test is one the run
wrote itself, it first gives the model **one repair turn** limited to the test files this session created (a test that existed
before is never offered). If the suite is then green the change goes on, but a test that was rewritten to pass proves less than one
that passed untouched: the proof bundle, the journey (`own tests repaired (not proof)`) and the PR body say so, and a live PR opens
as a draft. `SDLC_OWN_TEST_REPAIR=0` skips this turn. A test the run wrote that imports a library the environment lacks (say `import pytest` under Django's unittest runner) is withdrawn on
the first red run, without spending a refine on it, and released with the same unproven label. With `sdlc autorun --ask-minutes N` a person is then asked, once: the
approval names the tests, the diagnosed cause and the command, and is answered with `sdlc runs approve <id> --choice
suggest|delete|explain|release|stop` (`explain` needs `--note`). No answer within N minutes falls to the rescue below. Every answer is kept; `sdlc runs interventions` shows,
per diagnosed cause, what people chose and how those runs ended, and lists repeated unanimous answers as candidate rules to review. Where the repair does not make the suite green the rescue below applies as before.

When the loop would stop (a stall, an exhausted allowance, a refine that edits nothing) and **every** failing test
is one the run itself wrote, the run withdraws its own test files once and re-runs the suite. If that is green the
change goes on, but it is **unproven by its own tests**: the coverage gate is waived and named, the proof bundle, the
journey and the PR body say so, and a live PR opens as a draft. If the suite is still red the files are restored exactly
and the run fails as before. A runner whose output names no failing test, a failure in any test the run did not write, or
output that does not show a test ran is never rescued. When no test written before the run executed alongside (a test
command that runs only the files the run wrote), a re-run that has nothing left to run is not counted as red, and the
label says that **no test supports the change at all**. `SDLC_OWN_TEST_RESCUE=strict` also requires that a test the run
did not write ran (and so refuses that case); `SDLC_OWN_TEST_RESCUE=0` turns the rescue off.

After the tests pass, the run reverts each changed production file on its own and re-runs the suite; a file whose
revert leaves it green is one no test exercises, and the run asks for a test that does. A file whose change is
only comments or docstrings (Python only) is not probed: a comment cannot change a result. When two attempts at a
test have not closed the gap, the run withdraws the files still untested, re-runs the suite and the type check,
and keeps the rest if both pass and at least one tested production file remains; it prints
`[coverage] withdrawn: <files>`, names them on the `implement` line of the journey and in the PR body, and
reports them in `FeatureRunResult.coverage_withdrawn_production`. The change is then smaller than the model wrote,
and what the withdrawn files would have done is not proven. It tries once, never with more than four testable
production files, and if the suite or type check fails without them the files come back and the run fails as
before. `SDLC_COVERAGE_WITHDRAW=0` turns the withdrawal off.

The acceptance judge reads the ticket's summary and problem alongside the criteria, so a criterion copied from the issue that
describes the bug ("returns A instead of B") is read as a defect to correct, not as the behaviour to keep. If a criterion is
a copied REPL or shell session or traceback and the judge can only say it is *uncertain* (a remote URL, a service the sandbox
cannot reach), that is reported on the `[judge]` line as "not blocking" instead of ending the run; an *unmet* transcript, and
an uncertain criterion that is not a transcript, still block. `SDLC_JUDGE_TRANSCRIPT_SOFT=0` restores the old blocking.

As it runs it prints each stage, including `[layout] mode=… package=…` and
`[grounding] target-KG context: N chars` — that's it reading the existing codebase so
the new code reuses what's already there. When it finishes, check out the branch it
made and read the diff.

---

## Step 3.4 — Read the plan before anything is built

A run's first output used to be a pull request or a traceback, and both arrive after the
money is spent. `sdlc plan` puts a **build document** in front of you first — assembled
from the ticket, the graph, git and your repo's own tests, and costing nothing.

```bash
orchestrator sdlc plan --spec ./SSPN-49.json --path .
```

With `--spec` there is **no model call anywhere** in this path, so the same commit and the
same spec produce the same document every time. It lands at
`.spine/plans/<INTENT>-build.md`; re-running overwrites it and keeps what it replaced under
`history/`, keyed by the commit it was derived at.

**What the criteria are checked against.** Give it the ticket too (`--source jira://…`) and §8
checks each criterion against the ticket's own words — read fresh at every plan, with **every
attachment read in full**: 20 files, then more while the AI's bounded read still has room for
one — which, when that read ends a few dozen characters short of its budget, is every readable
attachment on the ticket. The AI that derives a spec still reads the bounded
summary it always has, so nothing already approved moves. Add `--follow-links` to read the
**Confluence pages the ticket links to** as well (at most 5, direct links only); it needs
Confluence access, and refuses without it rather than planning from less than you asked for.
The AI's bounded read fills with the ticket first, so long pages may not all reach it: the
document's `**Linked pages:**` line says how many did — whole, cut, or not at all — and a
warning says so when any did not fit. §8 still checks against every word.

The spec itself comes from the intake cache, so a page linked after it was extracted is named
in that line but is not in it. `sdlc plan --refresh --follow-links` re-extracts it (`--refresh`
alone re-extracts the plan without linked pages; neither touches the other). Re-extraction is an
AI call and can change the spec: if it does and the plan was approved, a warning says so and
whether the approval still holds. When the re-rendered plan differs from the one approved, it
reads as stale and `sdlc autorun` refuses to build until you read it and approve it again; a change
only in what the plan does not show (such as estimates) leaves the approval standing. Other
approved intents of the ticket whose spec changed are named with the `sdlc plan` command that
re-renders them — re-plan before approving. The cache is shared, so every checkout of the ticket
plans from the new spec.

**What the plan will not let pass quietly.** When `sdlc plan` extracts a spec it tells the AI
what the repository is written in and which of its symbols the ticket's words match, and asks
it to flag an ambiguous term rather than guess one. The validity line then reports — without
refusing — a file the spec names that is not in the repository and is in another language
(`oil_status.js` in a C# run), and a ticket whose criteria were all proposed by the AI; §7 lists
every file the spec names that is absent. §12 caps its band: **medium** at most when the files
came from the plan's own keyword match, **low** when it proposes no files.

Committing `.spine/plans/` is up to you — Spine never counts an uncommitted plan as a change,
so writing one leaves the tree clean and the knowledge-graph cache warm. **Don't commit between
`sdlc approve` and `sdlc autorun`, though:** an approval is bound to the commit the plan was
derived at, so *any* new commit — even one that only adds the plan — makes it stale, and the
build is refused until you re-plan and re-approve. Commit plans after the build, or before you
plan. The rest of `.spine/` (`repos.yaml`, `workflows/`) is configuration: commit it, because an
uncommitted edit there *does* change what Spine derives.

Twelve sections, always the same, in the same order. What they are for:

| | |
|---|---|
| **1–2** | the requirement as filed, and what should happen instead — with the ticket's unanswered open questions, and any non-goal the ticket never stated listed as dropped rather than passed to codegen |
| **3** | root cause — the exception, the fault site, ranked hypotheses. Omitted entirely when there is nothing to localize, rather than padded |
| **4** | what the graph knows, ending with a verdict on whether the investigation brief can be trusted for *this* ticket |
| **5** | blast radius — a diagram, then what imports it, what it is contained by, what the counts do not know, and the evidence: coverage today, endpoints crossed, the tests to run, recent history, docs affected |
| **6–7** | the design, and the files it names with their sizes |
| **8** | acceptance criteria in **four states**: stated (matching a whole line or sentence of the ticket's text; "from the ticket's prose" when the ticket has no criteria section), *stated but already met by code that exists*, derived (filed by the spec writer but matching no line or sentence of the ticket's text), and proposed |
| **9–10** | what the generator needs, and exactly what the codegen prompt will carry — in bytes and percent of the window |
| **11–12** | what it costs, and two confidence numbers that are never conflated |

**Every section says where it came from** — quoted from the ticket, computed from the
graph, inferred by a model, or decided by a person. A document that mixes a quoted
requirement with an inference and does not say which is which lends the authority of the
first to the second.

**Section 8 is the one that pays for itself.** On the ticket this was built for, one of six
criteria described behaviour the code already had. A run would have reported it met having
changed nothing. To mark one, add `met_criteria` to your spec JSON — the criterion's exact
text mapped to the evidence:

```json
"met_criteria": {
  "Any other non-success HTTP status surfaces the status code…":
    "src/orchestrator/cli.py:134 — _check() already does this"
}
```

It stays on the page, marked, rather than quietly disappearing from the list.

### Approve it, and only then build

```bash
orchestrator sdlc approve SSPN-49 --note "checked the criteria reconciliation"
```

The decision records who, when, why, and a **digest of what you read**. `sdlc autorun`
re-derives the plan and compares: same tree, same digest, and your approval stands. Change
the code underneath it and the run refuses, because an approval that survives the code
moving approves a document nobody has read.

The gate is on by default. `--no-plan-gate` skips it, and says out loud that it did.

---

## Step 3.5 — What stops a bad change from shipping

A model writes the code **and** the tests that judge it, so "the tests pass" only
means its tests agree with its code. Between a green suite and a commit sit several
checks that don't take the model's word for it. You'll see each as a bracketed line.

```bash
orchestrator sdlc autorun --source jira://PROJ-14 --issue PROJ-14 --path . --safe --max-cost 10
```

**Before the run starts at all — `[plan]`.** Unless you passed `--no-plan-gate`, the run
refuses without an approved build document for this ticket (Step 3.4). It parks rather
than fails: the ticket is fine, the review has not happened.

**Before anything is judged — `[research]`.** Three deterministic passes run first and
compose one **Evidence** artifact: where the ticket lands (symbol, `file:line`, kind, caller
count, owning module), a root-cause analysis, and a blast radius computed from **those landing
sites**. No language model is called, so it costs nothing; where the landing sites are ranked
with hybrid search, its meaning leg runs a pinned local embedding model, and `evidence.md` names
the legs and the model. It is written even if the run parks — a parked run's evidence is what
you are being asked to judge. It lands as `evidence.md` / `evidence.json` beside the other
artifacts.

**Before any code is written — `[validity]`.** The ticket is checked against the
graph. A criterion asserting *"11 Entity nodes on this repo"* when the source has 7
is a false premise, and building to it produces code that passes its own tests and
is still wrong. Verdicts other than `PROCEED` park the run with evidence rather than
guessing.

**An unanswered open question does not park, but it is never silent.** Each question the ticket asked
and nobody answered is listed in the plan's §2, counted as a penalty in §12, and reported by validity
as an `open_question_unanswered` warning beside its verdict: the plan builds on a guess until it is
answered.

**Two of those verdicts are new, and both can park a ticket that used to build:**

- **An acceptance criterion that names code the graph does not hold — on a bug.** *"`OrderTotals`
  is recalculated on save"* against a repo with no such symbol is the same false premise as a
  wrong count: a bug describes code that already runs, so a criterion nobody can locate is a test
  nobody can write. Every criterion is bound to a symbol and a `file:line`, or reported, in
  `criteria.md`. **Prose never parks a run:** CamelCase words, `ALL_CAPS` env vars, tool names
  and plain English are not claims about your code and are marked "not a code claim".

  **Nor does a name your code holds that the graph has no node for.** The graph holds modules,
  types and functions, not a function's parameters or a name passed as a string. Before a bug parks,
  each name is looked up in the code itself (each symbol's signature and first 20 body lines, with
  comments and docstrings left out). When every name of the criterion is found there, the run goes
  on with a `criterion-in-source-text` warning naming the `file:line` that holds it. A name that
  appears only in a comment, a docstring or a `TODO`, or as one part of a longer dotted name, still
  parks.

  **Nor does the reporter's own example.** A bug report that pastes its reproduction — a code line
  (`def helper(x):`), an assignment (`result = make()`), an error line (`AttributeError: 'my_obj'
  object has no attribute 'prop'`), a URL, a SQL schema — is not a claim about your code, and the names it
  defines, quotes or takes from a URL are marked "from the reporter's example" in `criteria.md` instead
  of parking the run. So are the names the ticket's example *code* uses, anywhere in the ticket: a
  keyword argument (`filter(product_id="")`), an attribute (`self.random_attr`), a table in an
  upper-case SQL statement, a traceback frame's file and function. A name quoted after "e.g.",
  "for example" or "such as" in a criterion (`e.g. “my_table”`) is a placeholder. A used name
  covers only itself: a ticket calling `OrderTotals()` does not excuse a criterion about
  `OrderTotals.ghost_recompute`. Prose, headings, bullet lists, links, labels such as
  `Component: X` and program output (a session's output, an error line, a log) never count, and a
  symbol your repository does hold still binds. One case no longer parks: if the example calls a
  function your repository does not have, a criterion claiming that same function is taken as the
  reporter's.

  **On an enhancement it is reported, not refused.** A feature's criterion names what the run is
  about to build, so refusing it would mean the better-written criterion is the one that parks
  your ticket — *"the compiler returns ≥ 70 rules"* is prose and proceeds, while
  *"`rule_compiler` returns ≥ 70 rules"* names its subject, is more testable, and would have
  stopped the run. The finding still appears in the assessment, and the design stage lists the
  same absent name under unverified references. Which way it goes depends on the ticket's
  **issue type** — see below.
- **A design that names a place your repository does not have.** A new file in an existing
  directory is fine — that is a file being created. A file in a directory that exists nowhere,
  or a symbol in a module that does not exist, is not. See `design-references.md`.

Both refuse rather than guess, and both park with the evidence on disk. If a park is wrong,
say so: `sdlc runs approve <approval-id> --note "why"` (it records your `git config user.name`,
or pass `--by`), then `sdlc autorun --resume <run-id>`. The run builds past **that** refusal. Your
yes is tied to the exact refusal you were shown, so if the ticket or the code has changed since,
Spine parks again and says your earlier yes was for a different refusal; and if the gate has a
second refusal behind the first, that one asks you separately. A `DUPLICATE` (another run already
opened a PR for this ticket) is never overridden. The pull request it opens says the gate was
overridden, by whom and on which refusal, so a reviewer does not have to ask.

**The ticket's issue type decides which research it gets, and how strictly it is judged.** It is
read from the tracker — a Jira `Bug`, `Story`, `New Feature` — and falls back to the ticket's
labels when the type is one Spine does not map. A `Bug` runs root-cause analysis and must
localize: if nothing in the graph matches its words there is no fault site to work from, and the
run parks as `UNLOCALIZED` rather than guessing one. An enhancement skips RCA, which it has no
symptom to use, and gets a churn reading over its landing sites instead — *is the area I am
building into moving?* Override it with `--issue-type Bug` when the tracker is wrong, or when
you are running from a `--spec` file and there is no ticket to ask.

**`[record]`** names the directory where the run keeps what each code-writing model call
returned and what became of it: `attempts/<stage>-<n>.json` for every call of `implement`,
`author_tests`, `refine` and `revise` (the raw reply, what the model said beside it and why it stopped,
what the stage was asked to act on, the outcome, each file written or dropped and why, and each file's
hash before and after) and `run-tests-<n>.txt` for every test run of the build loop, numbered as
`[run_tests #n]` (not kept: the re-runs inside the review-fix loops, and the single pre-change baseline run
that is taken before the loop starts). It is where to look when a run ends at *"no file changes — not fixable by editing
code"* and you want to know what the model actually sent. On by default; `SDLC_ATTEMPT_RECORD=0` (or
`false`, `off`, `no`) turns it off. It is the same directory as the run's other artifacts. **The reusable CI
workflow does not upload these files** (`attempts/` and `run-tests-*` are left out of the `spine-run`
artifact, because that job holds `ANTHROPIC_API_KEY` and `GITHUB_TOKEN`): to read them from a CI run, run
the same command locally, or change the upload paths in your copy of the workflow knowing that.

**`[proof-bundle]`** names the file where the run kept the evidence it put on the PR: `proof-bundle.json` in the run's artifacts
directory (the same one as `[record]`), written when the PR opens. Only a run that keeps artifacts (`sdlc autorun`) writes the file;
a plain `sdlc feature` run puts the same section on the PR and writes no file. The PR gets a "Spine proof bundle" section after the ticket text:
six checks — the acceptance judge (its verdict and each criterion's status), the tests (failures that predate the change are named;
**pass/fail counts are not recorded**), the project's required-behaviour manifest, work the run withdrew, risk, and the automated review
(clean, with any advisory nits it left; or not clean with the blockers and warnings it left, up to 20 in the file and 10 on the PR; a supervised run that opened a PR
with no review says so, and a plain `sdlc feature` run has no review loop) — each marked
*checked*, *not checked* or *not applicable*, then the files changed, the cost (an API list-price estimate, not an invoice), a
**Not recorded** list and three short hashes. Read it as a list of what was done, not as approval: it never says "verified", and a line
under **Not recorded** is a thing nobody checked (a pre-change baseline that was not taken, a blast radius for a change with no Python
file, whether review-loop fixes followed the judge). A change that only deletes Python files has no blast radius measured (a deleted file's dependents are not counted), and the row says so rather than reporting 0. The Risk row gives the blast radius — cross-file callers of the changed symbols, the
worst one named — and the policy's reasons, with no verdict: the default threshold (10 callers) is exceeded by most changes to a large
repository, so it is not yet a signal. The measurement runs in a child process and is killed after 120 s
(`SDLC_PROOF_BUNDLE_RISK_TIMEOUT`), recorded as *not computed*. The hashes (requirement, final diff, the record itself) let a reader
confirm the file is the one the PR describes; they catch an accidental edit and are not a signature. Text the run copied into it is passed through the same redaction as the attempt record, so a credential-named environment value
never reaches the PR or the file. On the PR, that text is also shown as plain characters: HTML, Markdown, `@mentions`, `#N` references and bare links from the run are neutralised so they neither render, link nor notify anyone (the file keeps the text as recorded). The ticket's own summary and criteria keep their Markdown (code spans, lists, links), but a bare `@name`, raw HTML, an image or an `org/repo#N` in them is broken the same way, and the draft note's review and override text is shown as typed. A bundle that cannot be built is
one line on the PR and the PR still opens; `SDLC_PROOF_BUNDLE=0` turns the section and the file off. **The reusable CI workflow uploads
`proof-bundle.json` with the rest of the run's artifacts** (it holds the same facts as the PR section: the judge's short per-criterion evidence, never a raw model reply).

**`[typecheck]`** runs your repo's own type checker over the lines the change
touched, and any error goes back to the refine loop like a test failure. This is not
redundant with the tests: generated tests routinely exercise a new helper directly
and never import the module the ticket was about, so they sail past a missing import
or an attribute that doesn't exist on the line that matters. Scoped to changed
lines, so pre-existing errors elsewhere in your repo don't block the run.

**`[proof]`** reverts the change and re-runs the generated tests. They must fail. A
suite that passes *without* the change is not testing it.

**`[coverage]`** reverts each changed file **on its own**. Anything that leaves the
suite green is a file no test reaches — the classic shape being a correct, fully
tested helper wired into a command by a line nothing ever calls. Gaps go back to the
test author, naming the files.

**`[judge]`** asks the one question the others can't: does this change satisfy the
ticket's acceptance criteria? It reads the spec and the code, never the codegen
conversation, so it can't rationalise the generator's choices. `REQUEST_CHANGES`
sends the specific blockers back for revision; a reply that can't be read stops the
run rather than passing it.

### And then you

```bash
orchestrator sdlc autorun --source jira://PROJ-14 --issue PROJ-14 --safe --review
```

`--review` prints the full diff and asks after every check above and before the first
write — and again about any fixes the review loop writes afterwards, before they are
committed. Declining the first commits and pushes nothing; declining the second discards
the fixes and opens the PR as a draft.

Everything between `[validity]` and `[judge]` is a model or a heuristic. **Two gates are
a person, and they catch different failures.** The plan gate (Step 3.4) asks whether the
work is the right work, before a line is written or a cent is spent. `--review` asks
whether the diff is the right diff, after everything above has run. Neither replaces the
other, and both are worth using the first few times you point Spine at a repo you care
about — and on your first `--live` run.

It **fails closed**: with no terminal to ask on, it declines rather than assuming
yes. Pass it from an interactive shell, not from cron or a background job.

---

### Perl code generation

Use `orchestrator sdlc feature --source file://./requirements.md --language perl --safe`.
Install `perl` and `prove` on PATH, plus the `[perl]` extra for grounding. `cpanm` is optional:
when a `cpanfile` exists, Spine runs `cpanm --installdeps . --notest`; missing or failed
installation is a logged warning and the runner checks whether installed dependencies suffice.

Greenfield scaffolds `lib/<Package/Path>.pm`, `t/00-load.t`, and `cpanfile`. Use
`--package-name Shop::Cart` to select a package. Existing distributions keep `Makefile.PL`,
`Build.PL`, `dist.ini`, and their package clauses. In a monorepo, select an existing package
to identify its owning distribution. Conventions follow nearby Moo/Moose or classic `bless`
code and Test::More or Test2::V0 tests.

The runner compiles changed `.pm`/`.pl` files with `perl -c`, tests their owning `t/` paths,
then runs every distribution suite with `prove -l`; nested suites add `-r`. Empty suites fail.
When `.perlcriticrc` exists in the owning distribution (or repository root), preflight also
runs `perlcritic` over changed Perl files before tests. Install `Perl::Critic` for such
repositories; missing or failing configured critic blocks the run. Without that file,
critic is never required. Temporal activities retain the worker's injected preflight and test runners.
`.proverc` include paths and `dist.ini` PERL5LIB settings inform syntax checks. XS builds stop
with an unsupported-build message. Real model validation is tracked separately in the
[Perl codegen roadmap](docs/specs/perl-codegen-roadmap.md).

### Ruby code generation

Use `orchestrator sdlc feature --source file://./requirements.md --language ruby --safe`.
Put a `ruby` of version 3.1 or later first on PATH, plus `bundle` when the repository has a
`Gemfile`; the `[ruby]` extra adds grounding. An older `ruby` — the macOS system Ruby is 2.6 —
stops the run with the version it found and a PATH hint. Version managers (rbenv, asdf, mise)
are your shell's job: Spine runs whichever `ruby` PATH names.

**Plain Ruby only.** A Rails application or engine (`config/application.rb` declaring
`Rails::Application`, a `spec/rails_helper.rb` suite, or an engine: an app declaring one in
any directory directly under `test/` or `spec/`, such as `test/dummy` or `test/rails_app`, or
a top-level `test/*helper.rb` or `spec/*helper.rb` that boots a nested app's
`config/environment` or calls `Combustion.initialize!`, even when that app is generated and not
checked in) is refused before anything is detected, scaffolded or run: its tests boot Rails and
need a database Spine does not provision. A gem that only defines an engine or a Railtie for its
Rails users, or depends on `rails`, and tests without booting such an app, is plain Ruby. Native
extensions are not supported, and neither are test-unit suites (Minitest and RSpec only).

Greenfield scaffolds `lib/<name>.rb`, `test/test_helper.rb` and a first test, a `Rakefile`, a
`Gemfile` (minitest, rake) and a README — no gemspec, and no `.ruby-version` (which Ruby runs is
PATH's business). Use `--package-name OrderTotals` to name the top-level constant; a namespaced
name such as `Shop::Cart` gets one `module` per segment. Minitest and rake ship with Ruby,
so a greenfield run installs nothing and needs no network: its `Gemfile.lock` is resolved from
the gems already installed (`bundle lock --local`) and committed with the change. Run
`bundle lock --update` afterwards if you want the newest versions instead.

Existing projects keep their test framework — a `.rspec` file or `*_spec.rb` files under
`spec/` mean RSpec (`bundle exec rspec`), otherwise `test/` is Minitest — and their loading style decides placement:

- **Zeitwerk** (`Zeitwerk::Loader.for_gem`): a new constant goes at the path Zeitwerk expects
  (`Shop::OrderRefund` in `lib/shop/order_refund.rb`) and no `require` is added anywhere.
- **Classic `require`**: a new file goes under `lib/<gem>/`, nested in the gem's top module,
  and is required from the entry file beside its existing requires.

Tests mirror the source path, or follow the repository's own naming (`test_<name>.rb`).
When the gem lists its files explicitly — a tracked Hoe `Manifest.txt`, or a gemspec
`files = [ "..." ]` of plain strings — Spine adds each new file to the list, sorted and in the
list's own style and line endings, so the built gem ships it. Globs and `git ls-files` need
nothing; a literal list Spine will not rewrite — `%w[...]`, one with a splat or a call, or more
than one — is named in the test output for you to update. A new file the coverage stage later
withdraws is taken back out of the list.

Gems come from the machine when `bundle check` is satisfied; otherwise `bundle install` runs
into the run's own worktree (`vendor/bundle`, set through the environment — no `.bundle/config`
is written, and the bundle is kept out of the diff). A failed install stops the run with
Bundler's output. A tracked `Gemfile.lock` that Bundler rewrote is restored unless the change
edits the `Gemfile`; one the repository neither tracks nor ignores is kept out of that run's
diff through an excludes file of the run's own worktree, so no later run on the same
repository inherits it (git 2.20 or later; older git falls back to the base clone's shared
`info/exclude`). (A greenfield run's lock is still committed.)

Before testing, every changed `.rb` file passes `ruby -wc`; RuboCop runs on the changed files
only when the repository has a `.rubocop.yml` **and** RuboCop in its bundle — read from
`Gemfile.lock`, so a commented-out `gem "rubocop"` or a gemspec that merely names
`.rubocop.yml` does not count. The runner then
runs the tests that own the change and the whole suite — `bundle exec rspec`, or Minitest per
file with `ruby -Ilib -Itest` and the whole suite through `rake test` when the `Rakefile`
defines it. A run that reports no examples that ran fails: skipped and pending ones do not
count.

Write acceptance criteria as statements about the code — "`parse(x)` returns `y`", "the class
lives in `lib/shop/refund.rb`" — not "the suite is green". The review step judges the change's
code against the criteria and never sees the test run, so it cannot confirm a criterion about
tests (B208, [SSPN-471](https://fibonacci-solutions.atlassian.net/browse/SSPN-471)); Spine's
own test stage already refuses a red suite.

### PHP code generation

Use `orchestrator sdlc feature --source file://./requirements.md --language php --safe`.
Install PHP on PATH with `dom`, `mbstring`, `xml` and `xmlwriter`; a Composer repository
also needs the `composer` command. The environment reports the actual PHP version.
Select it before running Spine, using your version manager or CI's PHP setup step.
A numeric `.php-version` is checked against the selected major/minor; Composer enforces
its `require.php` constraint during dependency installation. The default CI validation
uses PHP 8.3.

An empty repository receives a PSR-4 Composer package (`src/`, `tests/`, PHPUnit `^11`,
PHP `>=8.2`). Existing projects keep their layout: the first directory in the first
`phpunit.xml` suite (or `phpunit.xml.dist`) supplies the test directory and suffix;
its bootstrap remains active. Composer's PSR-4 mapping supplies the source directory.
Loose PHP files select an existing layout and are never replaced with a scaffold.

Without a root `composer.json`, Spine downloads a checksum-pinned PHPUnit PHAR beside
the worktree: PHPUnit 11 on PHP 8.2+, PHPUnit 9 on PHP 7.3–8.1. Composer projects use
`composer install --no-interaction --prefer-dist` and `vendor/bin/phpunit` instead.
PHPUnit is supported; a separate Pest runner and framework-specific scaffolds are deferred.

Before testing, `php -l` checks every changed PHP file. The runner then executes only
the generated or touched test files, individually, and fails when no tests execute.
This lets a legacy repository gain modern tests without loading its unrelated historical
suite. Passing this check means the change's tests pass, not that the repository's entire
suite is compatible. Brownfield code keeps its namespaces, imports and style;
`declare(strict_types=1)` is introduced only for greenfield code.

## Step 4 — Go live: a real issue + pull request

When the local result looks right, let it do the real thing — file a Jira issue,
push a branch, and open a PR:

```bash
orchestrator sdlc feature --source confluence://<page_id> --live
```

**If the work is already ticketed, say so** — otherwise the run files a *second*
issue for the same story, and a run that fails partway leaves that issue behind
describing work that never happened:

```bash
orchestrator sdlc feature --source confluence://<page_id> --issue ENG-42 --live
```

The branch, the PR title, the PR-link comment and the To Do → In Progress move all
land on `ENG-42`, and nothing is created. A key that doesn't resolve stops the run
before the worktree, so a typo costs you nothing.

**Every live run logs what it spent.** When it finishes — pass or fail — it posts a Jira
worklog on the issue: the run's wall-clock as time spent, and a table of tokens per
pipeline stage with the models used and the cost, taken from the provider's own usage
figures rather than an estimate. A failed run logs one too; that is where the spend most
needs explaining. `--safe` posts nothing, and a tracker that rejects the worklog leaves a
line in the log without changing the run's verdict.

**The ticket's status follows the work.** A live run moves it to *In Progress* when it
starts — not when it finishes, so a run that dies halfway still shows that something picked
the ticket up — and to *In Review* when the PR opens. **Done is never set by the agent**: it
means a human looked at the change. A board whose workflow uses different status names logs
a line and carries on rather than failing the run.

A human reviews and merges the PR (it never merges on its own). After the merge,
close the loop so the tracker issue moves to Done:

```bash
orchestrator sdlc complete --pr https://github.com/<owner>/<repo>/pull/<n>
```

That's the whole everyday workflow: **`feature --safe` → look → `feature --live`
→ merge → `complete`.**

---

## Step 5 — Preview before you run (read-only)

Want to see what it *would* do without spending an LLM call or touching anything?

```bash
orchestrator ingest --source confluence://<page_id>     # the backlog it reads (dry-run)
orchestrator ingest --source confluence://<page_id> --create   # actually file the issues

orchestrator profile .                                   # languages, framework, DB, tests, task type
orchestrator catalog plan . --intent "Add CSV export"    # the capabilities it would assemble (Operations Step 8)
```

All read-only except `ingest --create`. (The same backlog preview is also a
point-and-click page in the web UI — **Backlog**, `/app/backlog` — see Operations Step 7.)

---

## Step 6 — Run fully offline on a local model (no API key)

No key, fully private: point it at [Ollama](https://ollama.com) (local or a
hosted endpoint). `doctor` accepts Ollama as a valid provider.

Choose a local coder model that supports tool calling, start its endpoint, and use
[SETUP → Local and mixed model configuration](SETUP.md#local-and-mixed-model-configuration).
That reference also shows mixing local intake/review with cloud codegen when desired.

---

For the full pipeline, dashboard, agentic loop and MCP connections, continue in
[OPERATIONS.md](OPERATIONS.md#step-7--the-full-pipeline--web-dashboard).
For failures, see [SETUP → Troubleshooting](SETUP.md#10-troubleshooting).
