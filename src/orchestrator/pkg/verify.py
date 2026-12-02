"""Tier-1 graph invariants — self-consistency checks that need no oracle.

The dangling-import bug (relative imports never joined) survived 204 tests
because every existing assertion checked *soundness* — what we assert is true —
and none checked *completeness* — what's true, we assert. These invariants are
the standing completeness detector: they run on any repo, need no ground
truth, and fail loudly when a front-end stops resolving what it should.

Checks, cheapest first:

- **dangling-edge** (error) — every edge endpoint exists as a node.
- **stale-provenance** (error) — every grounded node's ``file:line`` resolves
  to a real file and a line inside it.
- **orphan-rate** (error) — the share of first-party modules no other
  first-party module imports. Rust semantic child modules are reachable through
  ``CONTAINS`` and do not need an import. Ruby files are also reached by
  *constant reference* (a superclass, an ``include``, a call into the class): a Rails
  app autoloads by constant name and a gem often loads through its own loader, so
  ``require`` alone names almost none of them. 91% of a Python package being "never
  imported" is how the original bug looked from the outside.
- **external-ratio** (error) — the share of ``IMPORTS`` edges still pointing
  at ``external`` targets. Near-100% on a multi-module repo means resolution
  is broken, not that the repo only uses third-party code.
- **phantom-module** (warning) — an ``external`` module whose basename
  collides with a first-party module's basename (``py:types`` next to
  ``py:click.types``). After the import join this is usually stdlib shadowing
  — worth a human's glance, not a CI failure; the rate checks above are the
  tripwires when it's systematic.
- **phantom-symbol** (warning) — an ``external`` node that carries a call (or any
  non-import edge) while a *grounded* symbol with the same name lives under the same
  path: ``py:app.Store`` beside a real ``py:app.store.Store``. That is an unresolved
  re-export or alias, and every edge on it is missing from the real symbol's callers —
  1,271 ``CALLS`` on this repository before Python re-exports were resolved (B20), with
  this check reporting OK. It is written against no language, but it can only fire where
  ids nest a symbol under its module path (Python, the JVM languages, PHP, C++); TS/JS,
  Go, C and C# ids do not nest that way. The twin must be *module-level* and the edge
  must not be ``CONTAINS`` — that keeps a same-named method, and a deliberately
  external call (a Kotlin extension colliding with an unrelated first-party function),
  out of it. What remains is a binding a front-end could not decide: Python's
  ``try``/``except ImportError`` pair, a PEP 562 ``__getattr__``.
- **source-parity** (warning) — the source plainly declares something the graph
  holds no node of. Every other check asks whether the graph is self-consistent;
  this is the only one that asks whether it is *complete with respect to the
  source*, and it is the only class of check that can catch a front-end falling
  behind the vocabulary. A graph missing an entire node kind is perfectly
  self-consistent — which is how this repo shipped 77 route decorators and zero
  ``Endpoint`` nodes while ``pkg verify`` reported OK.

The rate checks only apply to languages with enough modules and import edges
to make a percentage meaningful; tiny fixtures and single-file scripts are
exempt by construction.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

from orchestrator.pkg.facts import EdgeKind, FactBatch, Node, NodeKind
from orchestrator.pkg.store import FactStore

# Rate checks need a population: fewer modules/edges than this and a percentage
# is noise, so the check is skipped rather than guessed at.
MIN_MODULES = 8
MIN_IMPORT_EDGES = 20
ORPHAN_RATE_LIMIT = 0.8
EXTERNAL_RATIO_LIMIT = 0.95
_MAX_EXAMPLES = 5

# Synthetic locators (live-DB schema nodes) aren't files; skip them in the
# provenance check.
_SYNTHETIC_PREFIXES = ("db://",)


@dataclass(frozen=True)
class VerifyIssue:
    """One failed invariant, aggregated per check (examples capped, count honest)."""

    check: str
    severity: str  # "error" | "warning"
    message: str


@dataclass(frozen=True)
class VerifyReport:
    issues: tuple[VerifyIssue, ...]

    @property
    def errors(self) -> tuple[VerifyIssue, ...]:
        return tuple(i for i in self.issues if i.severity == "error")

    @property
    def warnings(self) -> tuple[VerifyIssue, ...]:
        return tuple(i for i in self.issues if i.severity == "warning")

    @property
    def ok(self) -> bool:
        return not self.errors


def _examples(items: list[str]) -> str:
    shown = ", ".join(items[:_MAX_EXAMPLES])
    rest = len(items) - _MAX_EXAMPLES
    return shown + (f", +{rest} more" if rest > 0 else "")


def _check_dangling_edges(batch: FactBatch, ids: set[str]) -> list[VerifyIssue]:
    dangling = [
        f"{e.src} -{e.kind.value}-> {e.dst}" for e in batch.edges if e.src not in ids or e.dst not in ids
    ]
    if not dangling:
        return []
    return [
        VerifyIssue(
            "dangling-edge",
            "error",
            f"{len(dangling)} edge(s) reference a node that doesn't exist: {_examples(dangling)}",
        )
    ]


def _check_provenance(batch: FactBatch, root: Path) -> list[VerifyIssue]:
    line_counts: dict[str, int | None] = {}

    def lines_in(rel: str) -> int | None:
        if rel not in line_counts:
            target = root / rel
            try:
                line_counts[rel] = len(target.read_text(encoding="utf-8", errors="replace").splitlines())
            except OSError:
                line_counts[rel] = None
        return line_counts[rel]

    stale: list[str] = []
    for node in batch.nodes:
        prov = node.provenance
        if prov is None or not node.grounded or prov.file.startswith(_SYNTHETIC_PREFIXES):
            continue
        count = lines_in(prov.file)
        if count is None:
            stale.append(f"{node.id} @ {prov.file}:{prov.line} (missing file)")
        elif prov.line < 1 or prov.line > max(count, 1):
            # max(count, 1): an empty file's module node legitimately sits at line 1
            stale.append(f"{node.id} @ {prov.file}:{prov.line} ({count} lines)")
    if not stale:
        return []
    return [
        VerifyIssue(
            "stale-provenance",
            "error",
            f"{len(stale)} grounded node(s) whose provenance doesn't resolve: {_examples(stale)}",
        )
    ]


def _basename(node: Node) -> str:
    """The last path/dot segment of a module id's body — the collision key."""
    body = node.id.partition(":")[2]
    return body.rsplit(".", 1)[-1].rsplit("/", 1)[-1]


def _check_phantoms(batch: FactBatch) -> list[VerifyIssue]:
    first_party: dict[tuple[str, str], list[str]] = {}
    for node in batch.nodes:
        if node.kind is NodeKind.MODULE and node.grounded:
            first_party.setdefault((node.language, _basename(node)), []).append(node.id)
    phantoms: list[str] = []
    for node in batch.nodes:
        if node.kind is not NodeKind.MODULE or not node.external:
            continue
        collision = first_party.get((node.language, _basename(node)))
        if collision:
            phantoms.append(f"{node.id} (vs {collision[0]})")
    if not phantoms:
        return []
    return [
        VerifyIssue(
            "phantom-module",
            "warning",
            f"{len(phantoms)} external module(s) share a first-party module's basename "
            f"(stdlib shadowing, or an unjoined import): {_examples(phantoms)}",
        )
    ]


_LEAF = re.compile(r"(::|\.)([^.:/]+)$")


def _check_phantom_symbols(batch: FactBatch) -> list[VerifyIssue]:
    nodes = {n.id: n for n in batch.nodes}
    # A re-export can only bind what a module binds, so a twin must be module-level: a method
    # or nested member of the same name (`py:app.worker.Worker.run` beside `py:app.run`) is not
    # what the external node was meant to be.
    module_level = {
        e.dst
        for e in batch.edges
        if e.kind is EdgeKind.CONTAINS
        and nodes.get(e.src) is not None
        and nodes[e.src].kind is NodeKind.MODULE
    }
    by_leaf: dict[str, list[str]] = {}
    for node in batch.nodes:
        if node.grounded and node.kind in (NodeKind.TYPE, NodeKind.FUNCTION) and node.id in module_level:
            match = _LEAF.search(node.id)
            if match:
                by_leaf.setdefault(match.group(2), []).append(node.id)
    carried: dict[str, int] = {}
    for edge in batch.edges:
        if edge.kind not in (EdgeKind.IMPORTS, EdgeKind.CONTAINS):
            carried[edge.dst] = carried.get(edge.dst, 0) + 1
    phantoms: list[tuple[int, str, str]] = []
    for node in batch.nodes:
        if not node.external or node.id not in carried:
            continue
        match = _LEAF.search(node.id)
        if match is None:
            continue  # a bare symbol (`c:helper`) has no path to share
        parent = node.id[: match.start()]
        twins = sorted(
            real for real in by_leaf.get(match.group(2), ()) if real.startswith((f"{parent}.", f"{parent}::"))
        )
        if twins:
            phantoms.append((-carried[node.id], node.id, twins[0]))
    if not phantoms:
        return []
    phantoms.sort()
    return [
        VerifyIssue(
            "phantom-symbol",
            "warning",
            f"{len(phantoms)} external node(s) carry edges while a first-party symbol of the same "
            f"name lives under the same path (an unresolved re-export or alias — those callers are "
            f"missing from the real symbol): "
            + _examples([f"{pid} (vs {real}, {-count} edge(s))" for count, pid, real in phantoms]),
        )
    ]


# Languages whose code is loaded by naming a constant, not by importing a file. For them a
# reference to a class reaches the file that declares it. Ruby only: a Rails app autoloads
# through Zeitwerk and a gem often through its own loader, so `require` names few files.
# Python, Java and the rest load by import, and counting an inherited class there would let a
# broken import resolver hide behind inheritance that resolved anyway.
_REACHED_BY_CONSTANT = frozenset({"ruby"})
#: A route reaches its controller the same way (ruby-rails-support P3): Rails dispatches to it by name.
_CONSTANT_REFERENCE_EDGES = (EdgeKind.IMPLEMENTS, EdgeKind.CALLS, EdgeKind.EXPOSES)


def _check_rates(batch: FactBatch, nodes: dict[str, Node]) -> list[VerifyIssue]:
    # Which module an import's end belongs to is the store's one answer (KG track P5). This used
    # its own walk, taking a child's *first* CONTAINS parent where every other surface takes the
    # last; for a node under two modules (a C function declared in a header and defined in a
    # source file) the two could disagree.
    store = FactStore(batch)
    contained_modules: set[str] = set()
    # symbol id -> every module that directly CONTAINS it. A reopened Ruby class is one Type
    # under each file that opens it, and a reference to it reaches all of them.
    declaring_modules: dict[str, set[str]] = {}
    for edge in batch.edges:
        if (
            edge.kind is EdgeKind.CONTAINS
            and nodes.get(edge.src) is not None
            and nodes[edge.src].kind is NodeKind.MODULE
            and nodes.get(edge.dst) is not None
        ):
            if nodes[edge.dst].kind is NodeKind.MODULE:
                contained_modules.add(edge.dst)
            else:
                declaring_modules.setdefault(edge.dst, set()).add(edge.src)

    modules_by_lang: dict[str, list[Node]] = {}
    for node in batch.nodes:
        if node.kind is NodeKind.MODULE and node.grounded:
            modules_by_lang.setdefault(node.language, []).append(node)

    edges_by_lang: dict[str, int] = {}
    external_by_lang: dict[str, int] = {}
    imported: dict[str, set[str]] = {}  # module id -> importing module ids
    for edge in batch.edges:
        if edge.kind is not EdgeKind.IMPORTS:
            continue
        src_mod = store.owning_module(edge.src)
        if src_mod is None:
            continue
        lang = src_mod.language
        edges_by_lang[lang] = edges_by_lang.get(lang, 0) + 1
        dst = nodes.get(edge.dst)
        if dst is None or dst.external:
            external_by_lang[lang] = external_by_lang.get(lang, 0) + 1
            continue
        dst_mod = store.owning_module(edge.dst)
        if dst_mod is not None and dst_mod.grounded and dst_mod.id != src_mod.id:
            imported.setdefault(dst_mod.id, set()).add(src_mod.id)

    for edge in batch.edges:
        if edge.kind not in _CONSTANT_REFERENCE_EDGES:
            continue
        target = nodes.get(edge.dst)
        if target is None or target.external or target.language not in _REACHED_BY_CONSTANT:
            continue
        src_mod = store.owning_module(edge.src)
        if src_mod is None:
            continue
        reached = declaring_modules.get(edge.dst)
        if reached is None:
            owner = store.owning_module(edge.dst)
            reached = {owner.id} if owner is not None and owner.grounded else set()
        for mod_id in reached:
            if mod_id != src_mod.id:
                imported.setdefault(mod_id, set()).add(src_mod.id)

    issues: list[VerifyIssue] = []
    for lang, modules in sorted(modules_by_lang.items()):
        total_edges = edges_by_lang.get(lang, 0)
        if len(modules) < MIN_MODULES or total_edges < MIN_IMPORT_EDGES:
            continue
        orphans = [
            m for m in modules if not imported.get(m.id) and (lang != "rust" or m.id not in contained_modules)
        ]
        orphan_rate = len(orphans) / len(modules)
        if orphan_rate >= ORPHAN_RATE_LIMIT:
            reach = (
                " or module containment"
                if lang == "rust"
                else " or constant references"
                if lang in _REACHED_BY_CONSTANT
                else ""
            )
            issues.append(
                VerifyIssue(
                    "orphan-rate",
                    "error",
                    f"{lang}: {len(orphans)} of {len(modules)} first-party modules "
                    f"({orphan_rate:.0%}) are unreachable through imports"
                    f"{reach} — resolution is "
                    f"likely broken. E.g. {_examples([m.id for m in orphans])}",
                )
            )
        external_ratio = external_by_lang.get(lang, 0) / total_edges
        if external_ratio >= EXTERNAL_RATIO_LIMIT:
            issues.append(
                VerifyIssue(
                    "external-ratio",
                    "error",
                    f"{lang}: {external_ratio:.0%} of {total_edges} import edges still point "
                    f"at external targets — in-repo imports aren't joining.",
                )
            )
    return issues


# Source syntax that *must* produce a node kind, per language. Each pattern requires a
# literal argument / value, the same precision rule the extractors hold to: `@cache.get(key)`
# is not a route, and a computed `__tablename__` is not a table.
#
# Python and TypeScript are covered because they are the two front-ends that emit **no**
# `Endpoint` node at all, so they are where a web service goes silently unrepresented.
# Java and C# already emit endpoints; Go, C and C++ have no route idiom common enough to
# match without guessing. Adding a language here is a new entry, nothing else.
_ROUTE_SYNTAX = {
    "python": re.compile(r"@\w[\w.]*\.(?:route|get|post|put|patch|delete|head|options)\s*\(\s*[\"']"),
    # NestJS method decorators, plus Express/Fastify router calls whose path is a literal
    # starting with "/". That leading slash is what separates `app.get("/users", h)` from
    # the far more common `cache.get(key)` — without it this would fire on every Map.
    "typescript": re.compile(
        r"@(?:Get|Post|Put|Patch|Delete|Head|Options|All)\s*\("
        r"|\.\s*(?:get|post|put|patch|delete|all|head|options)\s*\(\s*[\"'`]/"
    ),
    # Express router calls, keyed separately because the JavaScript front-end tags its modules
    # `javascript` (javascript-support-roadmap D4) — without a key, parity skipped every `.js`
    # file and reported "0 declared, 0 in graph" on a repository full of routes.
    #
    # Narrower than the TypeScript pattern on purpose: only a registration whose handler is a
    # *name* — `app.get('/', site.index)`, `app.post('/x', auth, save)` — can produce the EXPOSES
    # edge parity counts as present, so only those are counted as declared. The broad pattern
    # counted every inline `function (req, res) {…}` too, and raised 107 warnings on express, 81
    # of them in its tests, none of them a route the graph had missed. `all` is left out because
    # the route reader deliberately emits no endpoint for it.
    "javascript": re.compile(
        # `app.get('/x', [middleware, …] handler[,])` — middleware may be names or calls
        # (`limit()`), a trailing comma is legal, and the arguments may span lines.
        r"\.\s*(?:get|post|put|patch|delete|head|options)\s*\(\s*[\"'`]/[^\"'`]*[\"'`]"
        r"(?:\s*,\s*[A-Za-z_$][\w$.]*(?:\([^()]*\))?)*"
        r"\s*,\s*[A-Za-z_$][\w$.]*\s*,?\s*\)"
        # `app.route('/x').get(h)` — counted so that parity reports it: the route reader does not
        # read this chain, and an uncounted gap is the silence this check exists to break.
        r"|\.\s*route\s*\(\s*[\"'`]/[^\"'`]*[\"'`]\s*\)\s*\.\s*(?:get|post|put|patch|delete|head|options)"
        r"\s*\(\s*[A-Za-z_$]"
    ),
}


class _ModelInits:
    """Sequelize's `sequelize.define('user', …)`, and a model class's `User.init({ … }, …)`.

    A regex-shaped object — `finditer`, `search`, `findall` — because the parity check treats
    every language's entity syntax alike. `init` counts only with a Sequelize type somewhere in
    its attribute object, because `Sentry.init({ dsn })` has the same shape otherwise; dropping
    `init` altogether (pass 3) made a missed class-style model silent, which this check exists
    to prevent. The v5 idiom `static init(s) { return super.init({ … }) }` counts too, so the
    model the reader does not follow into a `super` call is at least counted, not silent.

    **Linear, not a regex.** The pattern it replaces searched forward from every `X.init({` for a
    type before the next `}`: on `"A.init({ "` repeated to 400 KB that took 68 s, in a check
    `pkg verify` runs on every file. Here each brace is matched once with a stack, each type
    token is found once, and an `init` asks with a bisect whether its object holds one — so an
    object nested before the type (`{ meta: {…}, name: DataTypes.STRING }`) counts as well.
    It reads text, not code: a brace or a `DataTypes.` inside a string still counts, and
    `Chart.init({ type: Sequelize.x })` is a false positive — approximate, and labelled so.
    """

    _DEFINE = re.compile(r"\b(?:sequelize|db)\s*\.\s*define\s*\(\s*[\"']")
    #: The lookbehind anchors an identifier at its start. `\b` also matches after a `$` — not a
    #: word character — so on `A$A$A$…` every `A` began a new attempt that scanned the rest of the
    #: identifier: 122 s at 200 KB, with no `init` anywhere.
    _INIT = re.compile(r"(?:(?<![\w$])[A-Z][\w$]*|(?<![\w$])super)\s*\.\s*init\s*\(\s*\{")
    _TYPE = re.compile(r"\b(?:DataTypes|Sequelize)\s*\.")

    def _starts(self, source: str) -> list[int]:
        import bisect

        inits = list(self._INIT.finditer(source))
        found = [m.start() for m in self._DEFINE.finditer(source)]
        if inits:
            closes: dict[int, int] = {}
            stack: list[int] = []
            for i, ch in enumerate(source):
                if ch == "{":
                    stack.append(i)
                elif ch == "}" and stack:
                    closes[stack.pop()] = i
            types = [m.start() for m in self._TYPE.finditer(source)]
            for m in inits:
                opened = m.end() - 1
                close = closes.get(opened, len(source))
                at = bisect.bisect_left(types, opened)
                if at < len(types) and types[at] < close:
                    found.append(m.start())
        return sorted(found)

    def finditer(self, source: str) -> list[_Hit]:
        return [_Hit(i) for i in self._starts(source)]

    def findall(self, source: str) -> list[int]:
        return self._starts(source)

    def search(self, source: str) -> _Hit | None:
        starts = self._starts(source)
        return _Hit(starts[0]) if starts else None


@dataclass(frozen=True)
class _Hit:
    """The one part of a regex match the parity check reads."""

    at: int

    def start(self) -> int:
        return self.at


_ENTITY_SYNTAX: dict[str, re.Pattern[str] | _ModelInits] = {
    "python": re.compile(r"^\s*__tablename__\s*=\s*[\"']", re.MULTILINE),
    # TypeORM's @Entity / Sequelize's @Table — the class-level marker, not a column.
    "typescript": re.compile(r"@(?:Entity|Table)\s*\("),
    "javascript": _ModelInits(),
}


_ROUTE_ATTRS = frozenset(
    {"get", "post", "put", "patch", "delete", "head", "options", "trace", "route", "add_url_rule"}
)


@dataclass(frozen=True)
class ParityCount:
    """How many of a construct one file declares, against how many the graph holds.

    ``approximate`` marks a count derived by regex rather than by parsing — true for every
    language with no AST front-end here. An approximate count is a different kind of claim and
    is labelled rather than mixed in with the parsed ones.
    """

    file: str
    language: str
    kind: NodeKind
    declared: int
    in_graph: int
    approximate: bool
    first_line: int | None = None

    @property
    def shortfall(self) -> int:
        return max(0, self.declared - self.in_graph)


def _path_shaped(node: ast.expr | None) -> bool:
    """Is this argument a URL path — literal or interpolated?

    Deliberately **wider than the extractor's** ``_literal_path``, and that difference is the
    entire measurement. ``python_routes`` skips a computed path (``f"/v1/{entity}"``) on
    purpose, emitting silence rather than a guessed route; counting it here is what turns that
    documented silence into a number.

    Still narrow enough to exclude ``@cache.get(key)`` — an ordinary decorator whose argument
    is a name, not a path. Counting that would recreate the false-signal class this whole
    phase exists to remove.
    """
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) and node.value.startswith("/")
    if isinstance(node, ast.JoinedStr):  # an f-string
        head = node.values[0] if node.values else None
        return isinstance(head, ast.Constant) and isinstance(head.value, str) and head.value.startswith("/")
    return False


def _count_python_constructs(source: str) -> tuple[list[int], list[int]]:
    """``(route decorator lines, __tablename__ lines)`` for one Python file, via the AST.

    The regex this replaces was right for the question it was asked — *does this file declare
    any?* — where a false positive costs nothing, because one real node anywhere in the
    language silences the check. Counting changes the question, and a decorator quoted inside
    a docstring or a test fixture becomes a phantom missing route. Measured on this repo, the
    regex found 96 "routes" against 71 real ones, and 19 of the 25 apparent misses were
    strings. To an AST, a decorator inside a string is a string.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return [], []

    routes: list[int] = []
    tables: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for dec in node.decorator_list:
                if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
                    continue
                if dec.func.attr in _ROUTE_ATTRS and dec.args and _path_shaped(dec.args[0]):
                    routes.append(dec.lineno)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                # A computed name (`__tablename__ = derive()`) is not a declaration — the
                # same precision rule the ORM front-end holds to.
                if (
                    isinstance(target, ast.Name)
                    and target.id == "__tablename__"
                    and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)
                ):
                    tables.append(node.lineno)
    return routes, tables


def source_parity_counts(batch: FactBatch, root: Path) -> list[ParityCount]:
    """Per-file declared-vs-emitted counts for routes and tables.

    Reads only files the graph already knows about — the grounded ``Module`` nodes' own
    provenance — so it never walks the tree a second time.
    """
    # An Endpoint is attributed to every file whose handler it EXPOSES, not to its own
    # provenance — because the id is keyed on verb+path (`py:endpoint:GET /healthz`), so three
    # services each serving /healthz collapse into ONE node, provenanced to whichever file was
    # walked first. Counting by node provenance credited that file and reported every other
    # declaring file as short. On this repository that artifact was the ENTIRE shortfall: 5
    # "missing" routes, all of them extracted, none of them missing. The EXPOSES edge already
    # carries the handler's file, so the right attribution needed no new fact — only the
    # question asked correctly.
    per_file: dict[tuple[str, NodeKind], int] = {}
    for edge in batch.edges:
        if edge.kind is EdgeKind.EXPOSES and edge.provenance:
            key = (edge.provenance.file, NodeKind.ENDPOINT)
            per_file[key] = per_file.get(key, 0) + 1
    # Entities have no equivalent join, and no observed collision: a table is declared once.
    for node in batch.nodes:
        if node.kind is NodeKind.ENTITY and node.provenance and not node.external:
            key = (node.provenance.file, node.kind)
            per_file[key] = per_file.get(key, 0) + 1

    seen: set[str] = set()
    counts: list[ParityCount] = []
    for node in batch.nodes:
        if node.kind is not NodeKind.MODULE or not node.grounded or node.provenance is None:
            continue
        lang = node.language
        route_re, entity_re = _ROUTE_SYNTAX.get(lang), _ENTITY_SYNTAX.get(lang)
        if lang != "python" and route_re is None and entity_re is None:
            continue
        rel = node.provenance.file
        if rel in seen or rel.startswith(_SYNTHETIC_PREFIXES):
            continue
        seen.add(rel)
        try:
            source = (root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        if lang == "python":
            route_lines, table_lines = _count_python_constructs(source)
            found: list[tuple[NodeKind, list[int]]] = [
                (NodeKind.ENDPOINT, route_lines),
                (NodeKind.ENTITY, table_lines),
            ]
            approximate = False
        else:
            found = [
                (NodeKind.ENDPOINT, [m.start() for m in route_re.finditer(source)] if route_re else []),
                (NodeKind.ENTITY, [m.start() for m in entity_re.finditer(source)] if entity_re else []),
            ]
            approximate = True

        for kind, hits in found:
            if not hits:
                continue
            counts.append(
                ParityCount(
                    file=rel,
                    language=lang,
                    kind=kind,
                    declared=len(hits),
                    in_graph=per_file.get((rel, kind), 0),
                    approximate=approximate,
                    first_line=hits[0] if not approximate else None,
                )
            )
    return sorted(counts, key=lambda c: (c.file, c.kind.value))


def _source_signals(batch: FactBatch, root: Path) -> dict[str, tuple[int, int]]:
    """language → (files declaring routes, files declaring tables).

    Only files the graph *already* knows about are read — the grounded ``Module``
    nodes' own provenance — so this never walks the tree a second time, and it
    regex-scans rather than re-parsing: the question is "does this source declare
    any?", not "which ones", so an AST pass would buy precision the check has no
    use for at several times the cost.
    """
    seen: set[str] = set()
    signals: dict[str, list[int]] = {}
    for node in batch.nodes:
        if node.kind is not NodeKind.MODULE or not node.grounded or node.provenance is None:
            continue
        route_re, entity_re = _ROUTE_SYNTAX.get(node.language), _ENTITY_SYNTAX.get(node.language)
        if route_re is None and entity_re is None:
            continue
        rel = node.provenance.file
        if rel in seen or rel.startswith(_SYNTHETIC_PREFIXES):
            continue
        seen.add(rel)
        try:
            source = (root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        counts = signals.setdefault(node.language, [0, 0])
        if route_re is not None and route_re.search(source):
            counts[0] += 1
        if entity_re is not None and entity_re.search(source):
            counts[1] += 1
    return {lang: (c[0], c[1]) for lang, c in signals.items()}


def _check_source_parity(batch: FactBatch, root: Path) -> list[VerifyIssue]:
    """Warn when the source declares a construct the graph holds no node of.

    Warning, never error: a repo may legitimately use a framework a front-end has
    not learned yet, and failing a build for that turns the check into something
    people switch off. Silence is the failure mode this exists to prevent, not noise.
    """
    # "table", not `__tablename__`: the entity patterns are per language, and the message named
    # Python's construct for a JavaScript or TypeScript file.
    what = {NodeKind.ENDPOINT: "route declaration", NodeKind.ENTITY: "table declaration"}
    issues: list[VerifyIssue] = []
    for count in source_parity_counts(batch, root):
        # Only under-extraction warns. `in_graph > declared` is legitimate and common: a
        # router mounted twice yields two Endpoints from one decorator (python_routes.emit),
        # so warning on it would cry wolf on correct output. The surplus is still reported by
        # `pkg accuracy --oracle parity`, where it is a number rather than an alarm.
        if count.shortfall == 0:
            continue
        where = f"{count.file}:{count.first_line}" if count.first_line else count.file
        hedge = " (approximate — counted by pattern, not parsed)" if count.approximate else ""
        issues.append(
            VerifyIssue(
                "source-parity",
                "warning",
                f"{where} declares {count.declared} {what[count.kind]}(s) but the graph holds "
                f"{count.in_graph} {count.kind.value} node(s){hedge} — "
                f"'what breaks if I change this?' under-reports by {count.shortfall}.",
            )
        )
    return issues


def _check_invention(batch: FactBatch, root: Path) -> list[VerifyIssue]:
    """Warn when the graph calls a name that is bound in the caller's own scope.

    The only check here that hunts for *invention* rather than absence. A warning rather than
    an error for the same reason as ``source-parity``: this is a front-end limitation with a
    known size, and failing a build for it turns the check into something people switch off.
    """
    from orchestrator.pkg.invention import find_invented_calls

    report = find_invented_calls(batch, root)
    if not report.invented:
        return []
    rate = f"{report.rate:.1%}" if report.rate is not None else "?"
    return [
        VerifyIssue(
            "invented-call",
            "warning",
            f"{len(report.invented)} CALLS edge(s) ({rate} of all calls) target a name bound in "
            f"the caller's own scope — a parameter or local, not a module outside the tree: "
            f"{_examples(list(report.examples))}",
        )
    ]


def verify_batch(batch: FactBatch, root: Path | str) -> VerifyReport:
    """Run every Tier-1 invariant; ``report.ok`` is False on any error."""
    nodes = {n.id: n for n in batch.nodes}
    issues = [
        *_check_dangling_edges(batch, set(nodes)),
        *_check_provenance(batch, Path(root)),
        *_check_rates(batch, nodes),
        *_check_phantoms(batch),
        *_check_phantom_symbols(batch),
        *_check_source_parity(batch, Path(root)),
        *_check_invention(batch, Path(root)),
    ]
    return VerifyReport(tuple(issues))


__all__ = [
    "EXTERNAL_RATIO_LIMIT",
    "MIN_IMPORT_EDGES",
    "MIN_MODULES",
    "ORPHAN_RATE_LIMIT",
    "ParityCount",
    "VerifyIssue",
    "VerifyReport",
    "source_parity_counts",
    "verify_batch",
]
