"""`pkg verify` — the Tier-1 invariants catch completeness failures, not just soundness ones."""

from __future__ import annotations

from pathlib import Path

import pytest

from orchestrator.pkg import EdgeKind, FactBatch, NodeKind, RepoCodeExtractor
from orchestrator.pkg.facts import Edge, Node, Provenance
from orchestrator.pkg.verify import MIN_MODULES, verify_batch


def _module(i: int, *, external: bool = False) -> Node:
    mid = f"py:pkg.m{i}"
    prov = None if external else Provenance(f"pkg/m{i}.py", 1)
    return Node(mid, NodeKind.MODULE, f"pkg.m{i}", "python", prov, external=external)


def _write_module_files(root: Path, count: int) -> None:
    (root / "pkg").mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (root / "pkg" / f"m{i}.py").write_text("x = 1\n", encoding="utf-8")


def test_healthy_extracted_repo_passes(tmp_path: Path) -> None:
    pkg = tmp_path / "app"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("from . import core\n", encoding="utf-8")
    (pkg / "core.py").write_text("from .util import helper\n", encoding="utf-8")
    (pkg / "util.py").write_text("def helper():\n    return 1\n", encoding="utf-8")

    report = verify_batch(RepoCodeExtractor().extract(tmp_path), tmp_path)
    assert report.ok, [i.message for i in report.issues]


def test_dangling_edge_is_an_error(tmp_path: Path) -> None:
    batch = FactBatch()
    _write_module_files(tmp_path, 1)
    batch.add_node(_module(0))
    batch.add_edge(Edge("py:pkg.m0", "py:ghost", EdgeKind.IMPORTS))

    report = verify_batch(batch, tmp_path)
    assert [i.check for i in report.errors] == ["dangling-edge"]


def test_stale_provenance_is_an_error(tmp_path: Path) -> None:
    batch = FactBatch()
    batch.add_node(Node("py:gone", NodeKind.MODULE, "gone", "python", Provenance("gone.py", 1)))
    report = verify_batch(batch, tmp_path)
    assert [i.check for i in report.errors] == ["stale-provenance"]

    (tmp_path / "short.py").write_text("x = 1\n", encoding="utf-8")
    batch2 = FactBatch()
    batch2.add_node(Node("py:short", NodeKind.MODULE, "short", "python", Provenance("short.py", 99)))
    report2 = verify_batch(batch2, tmp_path)
    assert [i.check for i in report2.errors] == ["stale-provenance"]


def test_unjoined_import_graph_fails_on_orphan_rate_and_external_ratio(tmp_path: Path) -> None:
    """The click-shaped failure: every module dangles → verify must fail."""
    count = max(MIN_MODULES, 10)
    _write_module_files(tmp_path, count)
    batch = FactBatch()
    for i in range(count):
        batch.add_node(_module(i))
    # every import points at an unjoined phantom (the pre-fix world)
    for i in range(count):
        for j in range(3):
            phantom = f"py:m{(i + j + 1) % count}"
            batch.add_node(Node(phantom, NodeKind.MODULE, f"m{j}", "python", external=True))
            batch.add_edge(Edge(f"py:pkg.m{i}", phantom, EdgeKind.IMPORTS, Provenance(f"pkg/m{i}.py", 1)))

    report = verify_batch(batch, tmp_path)
    checks = {i.check for i in report.errors}
    assert "orphan-rate" in checks
    assert "external-ratio" in checks
    assert not report.ok
    # and the phantoms are named for what they are
    assert any(i.check == "phantom-module" for i in report.warnings)


def test_joined_import_graph_passes_the_rates(tmp_path: Path) -> None:
    count = max(MIN_MODULES, 10)
    _write_module_files(tmp_path, count)
    batch = FactBatch()
    for i in range(count):
        batch.add_node(_module(i))
    # a ring of real module→module imports (plus a few stdlib externals)
    batch.add_node(Node("py:os", NodeKind.MODULE, "os", "python", external=True))
    for i in range(count):
        batch.add_edge(
            Edge(
                f"py:pkg.m{i}", f"py:pkg.m{(i + 1) % count}", EdgeKind.IMPORTS, Provenance(f"pkg/m{i}.py", 1)
            )
        )
        batch.add_edge(Edge(f"py:pkg.m{i}", "py:os", EdgeKind.IMPORTS, Provenance(f"pkg/m{i}.py", 2)))

    report = verify_batch(batch, tmp_path)
    assert report.ok, [i.message for i in report.issues]


def test_rust_semantic_child_modules_are_reachable_without_imports(tmp_path: Path) -> None:
    """Rust `mod child;` is a relationship, even with no `use` statement."""
    (tmp_path / "lib.rs").write_text("mod child;\n", encoding="utf-8")
    batch = FactBatch()
    root = "rust:package@lib/package"
    batch.add_node(Node(root, NodeKind.MODULE, "package", "rust", Provenance("lib.rs", 1)))
    for i in range(9):
        child = f"{root}::m{i}"
        batch.add_node(Node(child, NodeKind.MODULE, f"m{i}", "rust", Provenance("lib.rs", 1)))
        batch.add_edge(Edge(root, child, EdgeKind.CONTAINS))
    for i in range(20):
        external = f"rust:external::dependency{i}"
        batch.add_node(Node(external, NodeKind.MODULE, f"dependency{i}", "rust", external=True))
        batch.add_edge(Edge(f"{root}::m{i % 9}", external, EdgeKind.IMPORTS))
    for i in range(2):
        batch.add_edge(Edge(root, f"{root}::m{i}", EdgeKind.IMPORTS))
    report = verify_batch(batch, tmp_path)
    assert report.ok, [i.message for i in report.issues]


def _ruby_chain(root: Path, count: int) -> None:
    """``count`` files, none required by another; each class inherits the previous file's."""
    (root / "lib").mkdir(parents=True, exist_ok=True)
    for i in range(count):
        parent = f" < Shop::C{i - 1}" if i else ""
        (root / "lib" / f"c{i}.rb").write_text(
            'require "json"\nrequire "set"\nrequire "csv"\n\n'
            f"module Shop\n  class C{i}{parent}\n  end\nend\n",
            encoding="utf-8",
        )


def test_ruby_constant_references_reach_a_file_no_require_names(tmp_path: Path) -> None:
    """Autoloaded Ruby is reached by constant, not `require`: a superclass reaches its file."""
    pytest.importorskip("tree_sitter_ruby")
    _ruby_chain(tmp_path, 10)
    report = verify_batch(RepoCodeExtractor().extract(tmp_path), tmp_path)
    assert "orphan-rate" not in {i.check for i in report.errors}, [i.message for i in report.issues]


def test_ruby_orphan_rate_still_fires_when_nothing_references_the_files(tmp_path: Path) -> None:
    """Counting constant references must not switch the check off: unreferenced files stay orphans."""
    pytest.importorskip("tree_sitter_ruby")
    (tmp_path / "lib").mkdir()
    for i in range(10):
        (tmp_path / "lib" / f"c{i}.rb").write_text(
            # a file referencing only its own class does not reach itself
            f'require "json"\nrequire "set"\nrequire "csv"\n\nclass C{i}\nend\n\nclass D{i} < C{i}\nend\n',
            encoding="utf-8",
        )
    report = verify_batch(RepoCodeExtractor().extract(tmp_path), tmp_path)
    orphan = [i.message for i in report.errors if i.check == "orphan-rate"]
    assert orphan and "constant references" in orphan[0]


def test_a_reference_to_a_reopened_class_reaches_every_file_that_opens_it(tmp_path: Path) -> None:
    """A Ruby class reopened in two files is one Type under both; a reference reaches both files."""
    _write_ruby_files(tmp_path, 10)
    batch = FactBatch()
    for i in range(10):
        batch.add_node(
            Node(f"rb:lib/r{i}.rb", NodeKind.MODULE, f"lib/r{i}.rb", "ruby", Provenance(f"lib/r{i}.rb", 1))
        )
        for j in range(3):
            ext = f"rb:gem{j}"
            batch.add_node(Node(ext, NodeKind.MODULE, ext, "ruby", external=True))
            batch.add_edge(Edge(f"rb:lib/r{i}.rb", ext, EdgeKind.IMPORTS, Provenance(f"lib/r{i}.rb", 1)))
    # rb:Money is opened by r0 and r1; r2..r9 each declare a subclass of it
    batch.add_node(Node("rb:Money", NodeKind.TYPE, "Money", "ruby", Provenance("lib/r0.rb", 1)))
    batch.add_edge(Edge("rb:lib/r0.rb", "rb:Money", EdgeKind.CONTAINS))
    batch.add_edge(Edge("rb:lib/r1.rb", "rb:Money", EdgeKind.CONTAINS))
    for i in range(2, 10):
        sub = f"rb:Sub{i}"
        batch.add_node(Node(sub, NodeKind.TYPE, f"Sub{i}", "ruby", Provenance(f"lib/r{i}.rb", 1)))
        batch.add_edge(Edge(f"rb:lib/r{i}.rb", sub, EdgeKind.CONTAINS))
        batch.add_edge(Edge(sub, "rb:Money", EdgeKind.IMPLEMENTS, Provenance(f"lib/r{i}.rb", 1)))
    # r0 and r1 are reached; r2..r9 are not: 8 of 10 = 80%, at the limit
    report = verify_batch(batch, tmp_path)
    [issue] = [i for i in report.errors if i.check == "orphan-rate"]
    assert "8 of 10" in issue.message
    assert "rb:lib/r0.rb" not in issue.message and "rb:lib/r1.rb" not in issue.message


def test_constant_references_count_only_for_ruby(tmp_path: Path) -> None:
    """Python loads by import, so an IMPLEMENTS edge across modules is not reach."""
    count = max(MIN_MODULES, 10)
    _write_module_files(tmp_path, count)
    batch = FactBatch()
    for i in range(count):
        batch.add_node(_module(i))
        cls = f"py:pkg.m{i}.C"
        batch.add_node(Node(cls, NodeKind.TYPE, "C", "python", Provenance(f"pkg/m{i}.py", 1)))
        batch.add_edge(Edge(f"py:pkg.m{i}", cls, EdgeKind.CONTAINS))
        if i:
            batch.add_edge(
                Edge(cls, f"py:pkg.m{i - 1}.C", EdgeKind.IMPLEMENTS, Provenance(f"pkg/m{i}.py", 1))
            )
        for j in range(3):
            batch.add_node(Node(f"py:ext{j}", NodeKind.MODULE, f"ext{j}", "python", external=True))
            batch.add_edge(
                Edge(f"py:pkg.m{i}", f"py:ext{j}", EdgeKind.IMPORTS, Provenance(f"pkg/m{i}.py", 1))
            )
    report = verify_batch(batch, tmp_path)
    assert "orphan-rate" in {i.check for i in report.errors}


def _write_ruby_files(root: Path, count: int) -> None:
    (root / "lib").mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (root / "lib" / f"r{i}.rb").write_text("x = 1\n", encoding="utf-8")


def test_small_fixtures_are_exempt_from_rates(tmp_path: Path) -> None:
    _write_module_files(tmp_path, 2)
    batch = FactBatch()
    for i in range(2):
        batch.add_node(_module(i))
    batch.add_node(Node("py:os", NodeKind.MODULE, "os", "python", external=True))
    batch.add_edge(Edge("py:pkg.m0", "py:os", EdgeKind.IMPORTS, Provenance("pkg/m0.py", 1)))

    report = verify_batch(batch, tmp_path)
    assert report.ok  # 100% external, but far below the population minimums


# ---- source-parity: is the graph complete with respect to the source? ------


def _app(root: Path, body: str, *, name: str = "api.py") -> FactBatch:
    """A one-module repo whose source says ``body``, extracted normally."""
    pkg = root / "app"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / name).write_text(body, encoding="utf-8")
    return RepoCodeExtractor().extract(root)


def _parity(report: object) -> list[str]:
    return [i.message for i in report.issues if i.check == "source-parity"]  # type: ignore[attr-defined]


def _lang_repo(root: Path, lang: str, name: str, body: str) -> FactBatch:
    """A one-module batch for ``lang`` whose source file says ``body``.

    Built by hand rather than extracted so the non-Python cases don't depend on an
    optional tree-sitter extra being installed.
    """
    (root / name).write_text(body, encoding="utf-8")
    batch = FactBatch()
    batch.add_node(Node(f"{lang}:m", NodeKind.MODULE, "m", lang, Provenance(name, 1)))
    return batch


def test_python_route_decorators_no_longer_trip_the_check(tmp_path: Path) -> None:
    """The gap this check was written to expose — 77 routes in source, zero Endpoint nodes —
    is closed for Python: the front-end now emits them, so the warning must fall silent.

    The warning path is still exercised, on TypeScript, which has the identical gap:
    ``test_typescript_nest_decorators_warn`` / ``test_typescript_express_routes_warn``.
    """
    report = verify_batch(_app(tmp_path, '@router.get("/items")\ndef items():\n    return []\n'), tmp_path)
    assert _parity(report) == []


def test_python_tablenames_no_longer_trip_the_check(tmp_path: Path) -> None:
    """SSPN-3 closed the other half of the gap: a declared table now yields an ``Entity``,
    so the warning must fall silent for Python too.

    The Entity warning path stays covered on TypeScript, which still has the gap —
    see ``test_typeorm_entity_decorator_warns``.
    """
    body = 'class Row(Base):\n    __tablename__ = "rows"\n'
    assert _parity(verify_batch(_app(tmp_path, body), tmp_path)) == []


def test_parity_is_a_warning_never_an_error(tmp_path: Path) -> None:
    """A front-end that hasn't learned a framework must not fail someone's build —
    a check people switch off catches nothing.

    On TypeScript now that Python emits endpoints; the severity rule is what's under test,
    not which language happens to be behind.
    """
    batch = _lang_repo(tmp_path, "typescript", "server.ts", 'router.get("/users", handler)\n')
    report = verify_batch(batch, tmp_path)
    assert report.ok
    assert [i.severity for i in report.issues if i.check == "source-parity"] == ["warning"]


def test_silent_when_the_graph_already_has_the_kind(tmp_path: Path) -> None:
    """Once the front-end extracts endpoints, the check must go quiet."""
    batch = _app(tmp_path, '@router.get("/items")\ndef items():\n    return []\n')
    batch.add_node(
        Node("py:endpoint:GET /items", NodeKind.ENDPOINT, "GET /items", "python", Provenance("app/api.py", 1))
    )
    assert _parity(verify_batch(batch, tmp_path)) == []


def test_no_false_positive_on_a_plain_library(tmp_path: Path) -> None:
    report = verify_batch(_app(tmp_path, "def add(a, b):\n    return a + b\n"), tmp_path)
    assert _parity(report) == []


def test_non_route_attribute_calls_are_not_routes(tmp_path: Path) -> None:
    """``@cache.get(key)`` takes a name, not a path literal — the same precision rule
    the extractors hold to, so the check can't cry wolf on ordinary decorators."""
    body = "@cache.get(key)\ndef fetch():\n    return 1\n"
    assert _parity(verify_batch(_app(tmp_path, body), tmp_path)) == []


def test_computed_tablename_is_not_a_declaration(tmp_path: Path) -> None:
    body = "class Row(Base):\n    __tablename__ = derive_name()\n"
    assert _parity(verify_batch(_app(tmp_path, body), tmp_path)) == []


def test_a_language_with_no_patterns_is_never_flagged(tmp_path: Path) -> None:
    """Only languages with declared syntax participate; the rest are silent, not guessed at."""
    batch = FactBatch()
    batch.add_node(Node("go:m", NodeKind.MODULE, "m", "go", Provenance("m.go", 1)))
    (tmp_path / "m.go").write_text("package m\n", encoding="utf-8")
    assert _parity(verify_batch(batch, tmp_path)) == []


def test_typescript_nest_decorators_warn(tmp_path: Path) -> None:
    """TypeScript emits no Endpoint node either, so a Nest service is just as
    invisible as a FastAPI one — the check has to watch both front-ends, not one."""
    batch = _lang_repo(tmp_path, "typescript", "app.ts", "@Get('/items')\nfindAll() {}\n")
    assert len(_parity(verify_batch(batch, tmp_path))) == 1


def test_typescript_express_routes_warn(tmp_path: Path) -> None:
    batch = _lang_repo(tmp_path, "typescript", "server.ts", 'router.get("/users", handler)\n')
    assert len(_parity(verify_batch(batch, tmp_path))) == 1


def test_typescript_map_get_is_not_a_route(tmp_path: Path) -> None:
    """The leading slash is the whole precision rule: without it every `Map.get`
    in a TypeScript codebase would look like an HTTP route."""
    body = 'const v = cache.get(key);\nconst w = headers.get("content-type");\n'
    assert _parity(verify_batch(_lang_repo(tmp_path, "typescript", "u.ts", body), tmp_path)) == []


def test_typeorm_entity_decorator_warns(tmp_path: Path) -> None:
    batch = _lang_repo(tmp_path, "typescript", "user.entity.ts", "@Entity()\nclass User {}\n")
    messages = _parity(verify_batch(batch, tmp_path))
    assert len(messages) == 1
    assert "Entity" in messages[0]


# ---- per-construct parity (phase 3) --------------------------------------


def test_a_route_decorator_inside_a_string_is_not_counted(tmp_path: Path) -> None:
    """The false-signal class that made counting necessary in the first place.

    Existence-checking tolerated these — one real node anywhere in the language silenced the
    warning. Counting turns each one into a phantom missing route: measured on this repo, the
    regex found 96 "routes" against 71 real ones, and 19 of the 25 apparent misses were
    decorators quoted in test fixtures and docstrings. To an AST, a decorator in a string is
    a string.
    """
    body = 'FIXTURE = """\n@router.get("/items")\ndef items():\n    return []\n"""\n'
    assert _parity(verify_batch(_app(tmp_path, body), tmp_path)) == []


def test_a_computed_path_is_counted_as_declared(tmp_path: Path) -> None:
    """The counter is deliberately WIDER than the extractor, and that gap is the measurement.

    `python_routes` skips an f-string path on purpose — silence rather than a guessed route.
    Counting it here is what turns that documented silence into a number.
    """
    body = 'import x\n\n\n@router.get(f"/items/{x}")\ndef items():\n    return []\n'
    messages = _parity(verify_batch(_app(tmp_path, body), tmp_path))
    assert len(messages) == 1
    assert "declares 1 route declaration(s)" in messages[0]
    assert "under-reports by 1" in messages[0]


def test_the_warning_names_the_file_and_line(tmp_path: Path) -> None:
    body = 'import x\n\n\n@router.get(f"/a/{x}")\ndef a():\n    return []\n'
    (message,) = _parity(verify_batch(_app(tmp_path, body), tmp_path))
    assert "app/api.py:4" in message


def test_more_nodes_than_declarations_never_warns(tmp_path: Path) -> None:
    """A router mounted twice yields two Endpoints from one decorator — correct, not a defect.

    Warning on it would cry wolf on right answers, which is how a check gets switched off.
    """
    batch = _app(tmp_path, '@router.get("/items")\ndef items():\n    return []\n')
    batch.add_node(
        Node(
            "py:endpoint:GET /v2/items",
            NodeKind.ENDPOINT,
            "GET /v2/items",
            "python",
            Provenance("app/api.py", 1),
        )
    )
    assert _parity(verify_batch(batch, tmp_path)) == []


def test_regex_counted_languages_are_labelled_approximate(tmp_path: Path) -> None:
    """A pattern-derived count is a weaker claim than a parsed one and says so."""
    batch = _lang_repo(tmp_path, "typescript", "app.ts", "@Get('/items')\nfindAll() {}\n")
    (message,) = _parity(verify_batch(batch, tmp_path))
    assert "approximate" in message


def test_counts_are_per_file_not_per_language(tmp_path: Path) -> None:
    """The whole point of the phase: two files, only the deficient one is named."""
    pkg = tmp_path / "app"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "good.py").write_text('@router.get("/ok")\ndef ok():\n    return []\n', encoding="utf-8")
    (pkg / "bad.py").write_text(
        'import x\n\n\n@router.get(f"/no/{x}")\ndef no():\n    return []\n', encoding="utf-8"
    )

    messages = _parity(verify_batch(RepoCodeExtractor().extract(tmp_path), tmp_path))
    assert len(messages) == 1
    assert "app/bad.py" in messages[0]


def test_an_endpoint_declared_in_two_files_is_credited_to_both(tmp_path: Path) -> None:
    """The artifact that made this repo report 5 missing routes that were never missing.

    `Endpoint` ids are keyed on verb+path, so two services each serving `/healthz` collapse
    into ONE node, provenanced to whichever file was walked first. Counting endpoints by node
    provenance credited that file and reported the other as short. Attribution follows the
    EXPOSES edge instead, which carries each handler's own file.
    """
    pkg = tmp_path / "app"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    for name in ("one.py", "two.py"):
        (pkg / name).write_text(
            "from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n"
            '@router.get("/healthz")\ndef healthz() -> dict:\n    return {}\n',
            encoding="utf-8",
        )

    batch = RepoCodeExtractor().extract(tmp_path)
    endpoints = [n for n in batch.nodes if n.kind is NodeKind.ENDPOINT]
    assert len(endpoints) == 1, "verb+path keying collapses them — that is the premise"

    assert _parity(verify_batch(batch, tmp_path)) == [], (
        "both files declare the route and both expose a handler; neither is short"
    )


@pytest.mark.parametrize(
    ("source", "counted"),
    [
        pytest.param("app.get('/a', site.index);", 1, id="named"),
        pytest.param("app.get('/b', auth, site.index,);", 1, id="trailing-comma"),
        pytest.param("app.get('/c', limit(), site.index);", 1, id="middleware-call"),
        pytest.param("app.get(\n  '/m',\n  auth,\n  site.index\n);", 1, id="multi-line"),
        pytest.param("app.route('/d').get(h);", 1, id="route-chain"),
        pytest.param("app.get('/i', function (req, res) {});", 0, id="inline-function"),
        pytest.param("app.get('/k', (req, res) => res.send(1));", 0, id="inline-arrow"),
        pytest.param("cache.get(key);", 0, id="not-a-route"),
    ],
)
def test_javascript_route_parity_counts_what_the_graph_can_hold(source: str, counted: int) -> None:
    """Only a named handler can produce the EXPOSES parity checks; an inline one never can, so
    counting it raised 107 warnings on express and none was a real miss."""
    from orchestrator.pkg.verify import _ROUTE_SYNTAX

    assert len(_ROUTE_SYNTAX["javascript"].findall(source)) == counted


def test_javascript_entity_parity_ignores_other_init_calls() -> None:
    from orchestrator.pkg.verify import _ENTITY_SYNTAX

    assert not _ENTITY_SYNTAX["javascript"].findall("Sentry.init({ dsn: 1 });")
    assert _ENTITY_SYNTAX["javascript"].findall("sequelize.define('user', {")


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("User.init({ name: DataTypes.STRING }, { sequelize });", id="plain"),
        pytest.param(
            "User.init({\n  id: { type: DataTypes.INTEGER.UNSIGNED },\n}, { sequelize });", id="options"
        ),
        pytest.param("Post.init({ body: Sequelize.TEXT }, { sequelize });", id="sequelize-namespace"),
    ],
)
def test_javascript_entity_parity_counts_a_class_style_model(source: str) -> None:
    """Pass 3 stopped counting `Model.init` to avoid `Sentry.init`, and a missed class-style model
    went silent. A Sequelize type in the attribute map tells the two apart."""
    from orchestrator.pkg.verify import _ENTITY_SYNTAX

    assert len(_ENTITY_SYNTAX["javascript"].findall(source)) == 1


@pytest.mark.parametrize(
    "source",
    [
        "Sentry.init({ dsn: 1 });",
        "Chart.init({ el: '#c' });",
        "app.init({ DataTypes: 1 });",
        "Sentry.init({ dsn: 1 });\nconst column = DataTypes.STRING;",
    ],
)
def test_javascript_entity_parity_ignores_an_init_without_a_type(source: str) -> None:
    from orchestrator.pkg.verify import _ENTITY_SYNTAX

    assert not _ENTITY_SYNTAX["javascript"].findall(source)


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            "User.init({ meta: { a: 1 }, name: DataTypes.STRING }, { sequelize });", id="nested-object-first"
        ),
        pytest.param(
            "User.init({ id: { validate: { min: 1 }, type: DataTypes.INTEGER } });", id="validate-before-type"
        ),
        pytest.param(
            "class User extends Model {\n  static init(s) {\n"
            "    return super.init({ name: DataTypes.STRING }, { sequelize: s });\n  }\n}",
            id="v5-super-init",
        ),
    ],
)
def test_javascript_entity_parity_reads_the_whole_attribute_object(source: str) -> None:
    """ORM N3: the type may follow a nested object; a v5 model calls `super.init`."""
    from orchestrator.pkg.verify import _ENTITY_SYNTAX

    assert len(_ENTITY_SYNTAX["javascript"].findall(source)) == 1


def test_javascript_entity_parity_is_linear_on_adversarial_input() -> None:
    """ORM N3: the regex it replaced took 68 s on the first 400 KB input (5 s at 100 KB); an
    identifier prefix that restarted after every `$` took 122 s on the second at 200 KB."""
    import time

    from orchestrator.pkg.verify import _ENTITY_SYNTAX

    for source in (("A.init({ " * 45_000)[:400_000], "A$" * 100_000):
        started = time.perf_counter()
        assert not _ENTITY_SYNTAX["javascript"].findall(source)
        assert time.perf_counter() - started < 2.0


# ---- phantom-symbol ------------------------------------------------------------------------


def _phantom_batch(external_id: str, real_id: str, kind: EdgeKind = EdgeKind.CALLS) -> FactBatch:
    batch = FactBatch()
    batch.add_node(Node("py:client", NodeKind.MODULE, "client", "python", Provenance("client.py", 1)))
    batch.add_node(Node("py:client.go", NodeKind.FUNCTION, "go", "python", Provenance("client.py", 2)))
    batch.add_node(Node(real_id, NodeKind.TYPE, real_id.rsplit(".", 1)[-1], "python", Provenance("x.py", 1)))
    owner = real_id.rsplit(".", 1)[0]  # the real symbol is module-level: its module contains it
    batch.add_node(Node(owner, NodeKind.MODULE, owner, "python", Provenance("x.py", 1)))
    batch.add_edge(Edge(owner, real_id, EdgeKind.CONTAINS))
    batch.add_node(
        Node(external_id, NodeKind.FUNCTION, external_id.rsplit(".", 1)[-1], "python", external=True)
    )
    batch.add_edge(Edge("py:client.go", external_id, kind))
    return batch


def _phantom_symbol(batch: FactBatch, root: Path) -> list[str]:
    return [i.message for i in verify_batch(batch, root).issues if i.check == "phantom-symbol"]


def test_a_call_stranded_on_a_reexport_placeholder_warns(tmp_path: Path) -> None:
    (tmp_path / "client.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    (tmp_path / "x.py").write_text("x = 1\n", encoding="utf-8")
    report = verify_batch(_phantom_batch("py:app.Store", "py:app.store.Store"), tmp_path)
    (issue,) = [i for i in report.issues if i.check == "phantom-symbol"]
    assert issue.severity == "warning" and report.ok
    assert "py:app.Store (vs py:app.store.Store, 1 edge(s))" in issue.message


def test_an_external_twin_under_another_path_is_not_a_phantom(tmp_path: Path) -> None:
    # The Kotlin shape: a deliberately external extension call that merely shares a name
    # with an unrelated first-party function elsewhere.
    batch = _phantom_batch("java:app.data.Topic.render", "java:app.util.render")
    assert _phantom_symbol(batch, tmp_path) == []


def test_an_import_alone_is_not_a_phantom(tmp_path: Path) -> None:
    batch = _phantom_batch("py:app.Store", "py:app.store.Store", kind=EdgeKind.IMPORTS)
    assert _phantom_symbol(batch, tmp_path) == []


def test_an_undecidable_reexport_is_counted_end_to_end(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "__init__.py").write_text(
        "try:\n    from .fast import compute\nexcept ImportError:\n    from .slow import compute\n",
        encoding="utf-8",
    )
    (lib / "fast.py").write_text("def compute():\n    return 1\n", encoding="utf-8")
    (lib / "slow.py").write_text("def compute():\n    return 1\n", encoding="utf-8")
    (tmp_path / "main.py").write_text(
        "from lib import compute\ndef go():\n    return compute()\n", encoding="utf-8"
    )
    (message,) = _phantom_symbol(RepoCodeExtractor().extract(tmp_path), tmp_path)
    assert message.startswith("1 external node(s)") and "py:lib.compute (vs py:lib.fast.compute" in message


def test_a_same_named_method_is_not_a_twin(tmp_path: Path) -> None:
    # `py:app.run` (an assigned name the resolver refused) beside a method `Worker.run`: a
    # re-export binds a module-level name, so a member is never the symbol it was meant to be.
    batch = FactBatch()
    batch.add_node(Node("py:client.go", NodeKind.FUNCTION, "go", "python", Provenance("client.py", 1)))
    batch.add_node(Node("py:app.worker", NodeKind.MODULE, "app.worker", "python", Provenance("w.py", 1)))
    batch.add_node(Node("py:app.worker.Worker", NodeKind.TYPE, "Worker", "python", Provenance("w.py", 1)))
    batch.add_node(
        Node("py:app.worker.Worker.run", NodeKind.FUNCTION, "run", "python", Provenance("w.py", 2))
    )
    batch.add_edge(Edge("py:app.worker", "py:app.worker.Worker", EdgeKind.CONTAINS))
    batch.add_edge(Edge("py:app.worker.Worker", "py:app.worker.Worker.run", EdgeKind.CONTAINS))
    batch.add_node(Node("py:app.run", NodeKind.FUNCTION, "run", "python", external=True))
    batch.add_edge(Edge("py:client.go", "py:app.run", EdgeKind.CALLS))
    assert _phantom_symbol(batch, tmp_path) == []


def test_a_rails_route_reaches_its_controller(tmp_path: Path) -> None:
    """Rails dispatches to a controller by name: the route's EXPOSES reaches the controller's file."""
    pytest.importorskip("tree_sitter_ruby")
    names = [f"c{i}" for i in range(10)]
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "routes.rb").write_text(
        "Rails.application.routes.draw do\n"
        + "".join(f"  resources :{n}, only: [:index]\n" for n in names)
        + "end\n",
        encoding="utf-8",
    )
    ctl = tmp_path / "app" / "controllers"
    ctl.mkdir(parents=True)
    for n in names:
        (ctl / f"{n}_controller.rb").write_text(
            'require "json"\nrequire "set"\nrequire "csv"\n\n'
            f"class {n.capitalize()}Controller\n  def index\n  end\nend\n",
            encoding="utf-8",
        )
    report = verify_batch(RepoCodeExtractor().extract(tmp_path), tmp_path)
    assert "orphan-rate" not in {i.check for i in report.errors}, [i.message for i in report.issues]
