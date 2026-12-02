"""GroundingVerifier v0: SHACL conformance + stale-fact detection."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from orchestrator.pkg import (
    Edge,
    EdgeKind,
    FactBatch,
    GroundingVerifier,
    Node,
    NodeKind,
    Provenance,
    RepoCodeExtractor,
    facts_to_graph,
)

NS = "https://ontology.example.com/enterprise/"

# A shape over the round-trip vocabulary: every Function must carry a name.
SHAPES = """\
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix : <https://ontology.example.com/enterprise/> .
@prefix shapes: <https://ontology.example.com/shapes/enterprise/> .

shapes:FunctionShape a sh:NodeShape ;
  sh:targetClass :Function ;
  sh:property [
    sh:path :hasName ;
    sh:minCount 1 ;
    sh:message "Function must have a name." ;
  ] .
"""


def _batch() -> FactBatch:
    b = FactBatch()
    b.add_node(Node("py:m", NodeKind.MODULE, "m", "python", Provenance("m.py", 1)))
    b.add_node(Node("py:m.f", NodeKind.FUNCTION, "f", "python", Provenance("m.py", 1, 2)))
    b.add_edge(Edge("py:m", "py:m.f", EdgeKind.CONTAINS, Provenance("m.py", 1)))
    return b


# ---- RDF materialisation ----------------------------------------------------


def test_facts_to_graph_emits_individuals_and_edges() -> None:
    g = facts_to_graph(_batch())
    turtle = g.serialize(format="turtle")
    assert "a :Function" in turtle and "a :Module" in turtle
    assert ':hasName "f"' in turtle
    assert ":contains" in turtle
    assert ':hasFile "m.py"' in turtle


# ---- SHACL ------------------------------------------------------------------


def test_shacl_conforming_batch_yields_no_findings(tmp_path: Path) -> None:
    shapes = tmp_path / "shapes.ttl"
    shapes.write_text(SHAPES, encoding="utf-8")
    verifier = GroundingVerifier(_batch(), shapes_path=shapes)
    assert verifier.shacl_findings() == []


def test_shacl_violation_maps_to_provenance(tmp_path: Path) -> None:
    shapes = tmp_path / "shapes.ttl"
    # Stricter shape the batch can't satisfy: Functions must carry an endLine.
    shapes.write_text(
        SHAPES.replace(":hasName ;", ":endLine ;").replace("must have a name", "must have an endLine"),
        encoding="utf-8",
    )
    batch = FactBatch()
    batch.add_node(Node("py:m.g", NodeKind.FUNCTION, "g", "python", Provenance("m.py", 7)))  # no end_line
    verifier = GroundingVerifier(batch, shapes_path=shapes)

    (finding,) = verifier.shacl_findings()
    assert finding.rule == "shacl_violation"
    assert "endLine" in finding.message
    assert (finding.file, finding.line, finding.symbol_id) == ("m.py", 7, "py:m.g")


def test_no_shapes_path_means_no_shacl_findings() -> None:
    assert GroundingVerifier(_batch()).shacl_findings() == []


# ---- staleness --------------------------------------------------------------


def _extracted_repo(tmp_path: Path) -> tuple[Path, FactBatch]:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "m.py").write_text("def f():\n    return 1\n\n\ndef g():\n    return 2\n", encoding="utf-8")
    return repo, RepoCodeExtractor().extract(repo)


def test_fresh_source_has_no_stale_findings(tmp_path: Path) -> None:
    repo, batch = _extracted_repo(tmp_path)
    assert GroundingVerifier(batch).stale_findings(repo) == []


def test_removed_symbol_is_flagged_stale(tmp_path: Path) -> None:
    repo, batch = _extracted_repo(tmp_path)
    (repo / "m.py").write_text("def f():\n    return 1\n", encoding="utf-8")  # g() deleted

    findings = GroundingVerifier(batch).stale_findings(repo, ["m.py"])
    assert [f.symbol_id for f in findings] == ["py:m.g"]
    assert findings[0].rule == "stale_fact" and "no longer defines" in findings[0].message


def test_deleted_file_makes_all_its_facts_stale(tmp_path: Path) -> None:
    repo, batch = _extracted_repo(tmp_path)
    (repo / "m.py").unlink()
    stale = {f.symbol_id for f in GroundingVerifier(batch).stale_findings(repo)}
    assert {"py:m", "py:m.f", "py:m.g"} <= stale


# ---- freshness is per-language, not per-Python (WI-2 phase 1) ----------------
#
# `stale_findings` re-extracted every changed file with `PythonExtractor`, so a Go or
# TypeScript file parsed as Python, raised, and every fact in it was reported stale — on
# the PR-review path, whose only targets are other people's repositories. Nothing here
# caught it: `src/` is Python-only and both walkers skip `corpus/`'s dot-prefixed fixture
# roots, so the non-Python path had no test at all. These are that test.
#
# Each asserts **zero** findings on a file nobody touched, and asserts the file has
# recorded facts first — without that guard `stale_findings` skips it as unknown and the
# test passes having checked nothing, which is the failure mode it exists to catch.

_SOURCES: dict[str, tuple[str, str, str]] = {
    # suffix: (grammar module to skip on, filename, source)
    ".go": ("tree_sitter_go", "main.go", 'package main\n\nfunc Greet() string {\n\treturn "hi"\n}\n'),
    ".rs": ("tree_sitter_rust_orchard", "lib.rs", 'pub fn greet() -> &\'static str { "hi" }\n'),
    ".ts": (
        "tree_sitter_typescript",
        "app.ts",
        "export function greet(name: string): string {\n  return `hi ${name}`;\n}\n",
    ),
    ".kt": (
        "tree_sitter_kotlin",
        "App.kt",
        'package app\n\nclass App {\n    fun greet(): String = "hi"\n}\n',
    ),
    ".java": (
        "tree_sitter_java",
        "App.java",
        'package app;\n\npublic class App {\n  public String greet() { return "hi"; }\n}\n',
    ),
    ".cs": (
        "tree_sitter_c_sharp",
        "App.cs",
        'namespace App;\n\npublic class Greeter {\n  public string Greet() => "hi";\n}\n',
    ),
    ".c": ("tree_sitter_c", "main.c", 'const char *greet(void) {\n  return "hi";\n}\n'),
    ".cpp": (
        "tree_sitter_cpp",
        "main.cpp",
        '#include <string>\n\nstd::string greet() {\n  return "hi";\n}\n',
    ),
    ".sql": ("sqlglot", "schema.sql", "CREATE TABLE users (id INT PRIMARY KEY, email TEXT);\n"),
    ".php": (
        "tree_sitter_php",
        "App.php",
        "<?php\nnamespace App;\n\nclass Greeter {\n    public function greet(): string { return 'hi'; }\n}\n",
    ),
    ".pm": (
        "tree_sitter_perl",
        "App.pm",
        "package App::Greeter;\n\nsub greet {\n    return 'hi';\n}\n",
    ),
    ".rb": (
        "tree_sitter_ruby",
        "greeter.rb",
        "module App\n  class Greeter\n    def greet\n      'hi'\n    end\n  end\nend\n",
    ),
}


@pytest.mark.parametrize("suffix", sorted(_SOURCES))
def test_an_unmodified_file_is_never_stale_in_any_language(suffix: str, tmp_path: Path) -> None:
    """The bug, per front-end: Python read 0 while Go read 3 and TypeScript 2."""
    grammar, name, source = _SOURCES[suffix]
    pytest.importorskip(grammar, reason=f"install the extra providing {grammar}")

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / name).write_text(source, encoding="utf-8")
    batch = RepoCodeExtractor().extract(repo)

    # Guard first: no facts means the assertion below proves nothing.
    assert [n for n in batch.nodes if n.provenance and n.provenance.file == name], (
        f"{name} produced no grounded facts — the freshness assertion would be vacuous"
    )

    verifier = GroundingVerifier(batch)
    assert verifier.stale_findings(repo, [name]) == []
    assert verifier.skipped_freshness == []  # a front-end exists; nothing to skip


def test_go_package_spans_files_and_still_reads_fresh(tmp_path: Path) -> None:
    """Go is the one front-end whose module is the directory, not the file.

    Re-extracting one file of a package is therefore the case most likely to diverge from
    the whole-repo pass — if per-file ids differ from repo-pass ids anywhere, here first.
    """
    pytest.importorskip("tree_sitter_go", reason="install the 'go' extra")
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "a.go").write_text(
        'package pkg\n\nfunc A() string {\n\treturn "a"\n}\n', encoding="utf-8"
    )
    (repo / "pkg" / "b.go").write_text(
        'package pkg\n\nfunc B() string {\n\treturn "b"\n}\n', encoding="utf-8"
    )

    verifier = GroundingVerifier(RepoCodeExtractor().extract(repo))
    assert verifier.stale_findings(repo, ["pkg/a.go", "pkg/b.go"]) == []


def test_a_language_with_no_front_end_is_skipped_not_judged(tmp_path: Path) -> None:
    """Silence over fiction — and on a base install this is *every* non-Python file."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "lib.ex").write_text('defmodule Lib do\n  def greet, do: "hi"\nend\n', encoding="utf-8")
    # Elixir has no front-end (Ruby was the example until it got one), so nothing extracts it:
    # assert the recorded fact by hand, which is also what a graph carried over from a build that
    # *did* know the file looks like.
    batch = FactBatch()
    batch.add_node(Node("ex:Lib.greet", NodeKind.FUNCTION, "greet", "code", Provenance("lib.ex", 1)))

    verifier = GroundingVerifier(batch)
    assert verifier.stale_findings(repo, ["lib.ex"]) == []
    assert verifier.skipped_freshness == ["lib.ex"]


def test_a_file_its_own_front_end_cannot_parse_is_still_stale(tmp_path: Path) -> None:
    """Unchanged behaviour, asserted so the WI-2 fix cannot quietly relax it.

    A broken file is genuinely unverifiable, and the aggressive answer is the safe one —
    unlike the no-front-end case above, where nothing is wrong with the file at all.
    """
    repo, batch = _extracted_repo(tmp_path)
    (repo / "m.py").write_text("def f(:\n", encoding="utf-8")  # syntax error

    stale = {f.symbol_id for f in GroundingVerifier(batch).stale_findings(repo, ["m.py"])}
    assert {"py:m", "py:m.f", "py:m.g"} <= stale


# ---- documentation drift (phase 3) ------------------------------------------


def test_doc_findings_flag_stale_symbol_claims(tmp_path: Path) -> None:
    repo, batch = _extracted_repo(tmp_path)
    (repo / "README.md").write_text(
        "`f` is the entry point; the old `deleted_helper` is gone. See `docs/x.md`.\n",
        encoding="utf-8",
    )
    findings = GroundingVerifier(batch).doc_findings(repo)
    mentions = {m.group(1) for f in findings if (m := re.search(r"references `([^`]+)`", f.message))}
    assert "deleted_helper" in mentions  # doc claims a symbol the graph lacks
    assert "f" not in mentions  # a real symbol doesn't drift
    assert "docs/x.md" not in mentions  # a path is filtered by symbolish_drift
    assert all(f.rule == "doc_drift" and f.file == "README.md" for f in findings)


def test_doc_findings_empty_without_docs(tmp_path: Path) -> None:
    repo, batch = _extracted_repo(tmp_path)
    assert GroundingVerifier(batch).doc_findings(repo) == []


def test_extracting_a_file_with_a_bad_escape_prints_nothing(tmp_path: Path, capsys: object) -> None:
    """Spine reads the target's code; it does not run it, and it is not their linter.

    `ast.parse` compiles, and compiling emits `SyntaxWarning` for an invalid escape sequence in
    the source being read. Extracting the five pinned benchmark repositories printed ~60 lines of
    it before any result — which is what a reader following BENCHMARK.md would have seen, and
    would reasonably have read as "something is broken".
    """
    import warnings as _warnings

    repo = tmp_path / "repo"
    repo.mkdir()
    # A regex-ish string with a bare backslash: valid Python, warns on compile.
    (repo / "m.py").write_text('PATTERN = "\\d+"\n\n\ndef f():\n    return PATTERN\n', encoding="utf-8")

    with _warnings.catch_warnings(record=True) as caught:
        _warnings.simplefilter("always")
        batch = RepoCodeExtractor().extract(repo)

    assert [w for w in caught if issubclass(w.category, SyntaxWarning)] == []
    assert any(n.name == "f" for n in batch.nodes), "and it still extracted the file"


# ---- facts that only exist after `finalize` (N19, SSPN-75) -------------------
#
# A route's node is created by the front-end's `finalize`, and its id can depend on a file the
# freshness walk never reads (a blueprint's prefix is set where the blueprint is registered).
# `stale_findings` re-extracts files one at a time and never finalizes, so every route in a
# touched file was reported "no longer defined" — a WARNING on every PR review touching a route
# file, about source that had not changed.

_FLASK_APP = (
    "from flask import Flask\n"
    "app = Flask(__name__)\n\n"
    '@app.route("/health")\n'
    "def health():\n"
    '    return "ok"\n'
)
_FASTAPI_APP = 'from fastapi import FastAPI\nf = FastAPI()\n\n@f.get("/ping")\ndef ping():\n    return {}\n'
_BLUEPRINT = (
    "from flask import Blueprint\n"
    'bp = Blueprint("items", __name__, url_prefix="/api")\n\n'
    '@bp.route("/items")\n'
    "def items():\n"
    "    return []\n"
)
_BLUEPRINT_APP = (
    "from flask import Flask\nfrom api import bp\n\n"
    "app = Flask(__name__)\n"
    'app.register_blueprint(bp, url_prefix="/v2")\n'
)
_ORM = (
    "from sqlalchemy import Column, Integer, String\n"
    "from sqlalchemy.orm import declarative_base\n\n"
    "Base = declarative_base()\n\n\n"
    "class User(Base):\n"
    '    __tablename__ = "users"\n'
    "    id = Column(Integer, primary_key=True)\n"
    "    email = Column(String)\n"
)


def _repo_of(tmp_path: Path, files: dict[str, str]) -> tuple[Path, FactBatch]:
    repo = tmp_path / "repo"
    repo.mkdir()
    for name, text in files.items():
        (repo / name).write_text(text, encoding="utf-8")
    return repo, RepoCodeExtractor().extract(repo)


@pytest.mark.parametrize(
    ("files", "route"),
    [
        ({"app.py": _FLASK_APP}, "py:endpoint:GET /health"),
        ({"fast.py": _FASTAPI_APP}, "py:endpoint:GET /ping"),
    ],
)
def test_an_unchanged_route_file_is_not_called_stale(
    tmp_path: Path, files: dict[str, str], route: str
) -> None:
    repo, batch = _repo_of(tmp_path, files)
    assert route in {n.id for n in batch.nodes}, "guard: the extractor must have produced the route"

    verifier = GroundingVerifier(batch)
    assert verifier.stale_findings(repo, sorted(files)) == []


def test_a_route_whose_prefix_comes_from_another_file_is_not_called_stale(tmp_path: Path) -> None:
    """`GET /v2/api/items` exists only because app.py registers the blueprint under /v2."""
    repo, batch = _repo_of(tmp_path, {"api.py": _BLUEPRINT, "app.py": _BLUEPRINT_APP})
    assert "py:endpoint:GET /v2/api/items" in {n.id for n in batch.nodes}, "guard"

    assert GroundingVerifier(batch).stale_findings(repo, ["api.py"]) == []


def test_an_unchanged_orm_model_is_not_called_stale(tmp_path: Path) -> None:
    repo, batch = _repo_of(tmp_path, {"models.py": _ORM})
    assert any(n.id == "py:entity:users" for n in batch.nodes), "guard"

    assert GroundingVerifier(batch).stale_findings(repo, ["models.py"]) == []


def test_what_it_cannot_re_derive_is_reported_as_not_judged(tmp_path: Path) -> None:
    """Silence is not a clean bill: the unchecked facts stay recoverable, as `skipped_freshness` does."""
    repo, batch = _repo_of(tmp_path, {"app.py": _FLASK_APP})
    verifier = GroundingVerifier(batch)

    verifier.stale_findings(repo, ["app.py"])

    assert verifier.unjudged_freshness == ["py:endpoint:GET /health"]


def test_an_ordinary_symbol_removed_beside_a_route_is_still_stale(tmp_path: Path) -> None:
    repo, batch = _repo_of(tmp_path, {"app.py": _FLASK_APP + "\n\ndef helper():\n    return 1\n"})
    (repo / "app.py").write_text(_FLASK_APP, encoding="utf-8")  # helper() deleted

    findings = GroundingVerifier(batch).stale_findings(repo, ["app.py"])

    assert [f.symbol_id for f in findings] == ["py:app.helper"]


def test_a_deleted_file_still_makes_its_routes_stale(tmp_path: Path) -> None:
    """No source to re-derive from is not the same as not being able to re-derive: the file is gone."""
    repo, batch = _repo_of(tmp_path, {"app.py": _FLASK_APP})
    (repo / "app.py").unlink()

    stale = {f.symbol_id for f in GroundingVerifier(batch).stale_findings(repo)}

    assert "py:endpoint:GET /health" in stale


def test_stale_findings_is_repeatable_on_one_verifier(tmp_path: Path) -> None:
    repo, batch = _repo_of(tmp_path, {"app.py": _FLASK_APP, "models.py": _ORM})
    verifier = GroundingVerifier(batch)

    first = verifier.stale_findings(repo, ["app.py", "models.py"])
    second = verifier.stale_findings(repo, ["app.py", "models.py"])

    assert first == second == []
