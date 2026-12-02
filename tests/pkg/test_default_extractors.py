"""The default extractor set is multi-language (Python always; Java/TS when available)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from orchestrator.pkg.extractor import RepoCodeExtractor, default_extractors
from orchestrator.pkg.facts import NodeKind


def test_default_always_includes_python() -> None:
    langs = {e.language for e in default_extractors()}
    assert "python" in langs


def test_default_includes_java_when_available() -> None:
    have_java = importlib.util.find_spec("tree_sitter_java") is not None
    langs = {e.language for e in default_extractors()}
    assert ("java" in langs) == have_java


def test_default_includes_typescript_when_available() -> None:
    have_ts = importlib.util.find_spec("tree_sitter_typescript") is not None
    langs = {e.language for e in default_extractors()}
    assert ("typescript" in langs) == have_ts


def test_default_includes_javascript_when_typescript_is_available() -> None:
    """JavaScript rides the TypeScript grammar, so it registers with it (javascript D5)."""
    have_ts = importlib.util.find_spec("tree_sitter_typescript") is not None
    langs = {e.language for e in default_extractors()}
    assert ("javascript" in langs) == have_ts


def test_typescript_and_javascript_split_the_suffixes_between_them() -> None:
    pytest.importorskip("tree_sitter_typescript", reason="install the 'typescript' extra")
    by_language = {e.language: e.suffixes for e in default_extractors()}
    assert by_language["typescript"] == (".ts", ".tsx")
    assert by_language["javascript"] == (".js", ".jsx", ".mjs", ".cjs")


def test_no_suffix_is_claimed_by_two_front_ends() -> None:
    """The walker keeps one front-end per suffix and the last registered wins, silently."""
    claimed = [s for e in default_extractors() for s in e.suffixes]
    assert len(claimed) == len(set(claimed)), sorted(s for s in set(claimed) if claimed.count(s) > 1)


def test_default_includes_csharp_when_available() -> None:
    have_csharp = importlib.util.find_spec("tree_sitter_c_sharp") is not None
    langs = {e.language for e in default_extractors()}
    assert ("csharp" in langs) == have_csharp


def test_default_includes_c_when_available() -> None:
    have_c = importlib.util.find_spec("tree_sitter_c") is not None
    langs = {e.language for e in default_extractors()}
    assert ("c" in langs) == have_c


def test_default_includes_cpp_when_available() -> None:
    have_cpp = importlib.util.find_spec("tree_sitter_cpp") is not None
    langs = {e.language for e in default_extractors()}
    assert ("cpp" in langs) == have_cpp


def test_default_includes_go_when_available() -> None:
    have_go = importlib.util.find_spec("tree_sitter_go") is not None
    langs = {e.language for e in default_extractors()}
    assert ("go" in langs) == have_go


def test_default_includes_rust_when_available() -> None:
    have_rust = importlib.util.find_spec("tree_sitter_rust_orchard") is not None
    langs = {e.language for e in default_extractors()}
    assert ("rust" in langs) == have_rust


def test_repo_extractor_default_handles_rust(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_rust_orchard", reason="install the 'rust' extra")
    (tmp_path / "Cargo.toml").write_text('[package]\nname="demo"\nversion="0.1.0"\n')
    src = tmp_path / "src"
    src.mkdir()
    (src / "lib.rs").write_text("pub struct Widget;\nimpl Widget { pub fn score() -> u8 { 1 } }\n")
    batch = RepoCodeExtractor().extract(tmp_path)
    assert "rust:demo@lib/demo::Widget::score" in {n.id for n in batch.nodes}


def test_default_includes_php_when_available() -> None:
    have_php = importlib.util.find_spec("tree_sitter_php") is not None
    langs = {e.language for e in default_extractors()}
    assert ("php" in langs) == have_php


def test_default_includes_perl_when_available() -> None:
    have_perl = importlib.util.find_spec("tree_sitter_perl") is not None
    langs = {e.language for e in default_extractors()}
    assert ("perl" in langs) == have_perl


def test_default_includes_kotlin_when_available() -> None:
    have_kotlin = importlib.util.find_spec("tree_sitter_kotlin") is not None
    langs = {e.language for e in default_extractors()}
    assert ("kotlin" in langs) == have_kotlin


def test_default_includes_ruby_when_available() -> None:
    have_ruby = importlib.util.find_spec("tree_sitter_ruby") is not None
    langs = {e.language for e in default_extractors()}
    assert ("ruby" in langs) == have_ruby


def test_default_includes_gradle_when_kotlin_is_available() -> None:
    """The Gradle reader rides the Kotlin grammar, so it registers with it (D11)."""
    have_kotlin = importlib.util.find_spec("tree_sitter_kotlin") is not None
    langs = {e.language for e in default_extractors()}
    assert ("gradle" in langs) == have_kotlin


def test_kotlin_and_gradle_split_the_suffixes_between_them(tmp_path: Path) -> None:
    """`.kt` is source and `.kts` is build configuration — different readings."""
    pytest.importorskip("tree_sitter_kotlin", reason="install the 'kotlin' extra")
    by_language = {e.language: e.suffixes for e in default_extractors()}
    assert by_language["kotlin"] == (".kt",)
    assert by_language["gradle"] == (".kts",)


def test_repo_extractor_default_handles_go(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_go", reason="install the 'go' extra")
    pkg = tmp_path / "trace"
    pkg.mkdir(parents=True)
    (pkg / "span.go").write_text(
        "package trace\n\ntype Span struct { name string }\nfunc (s *Span) Name() string { return s.name }\n"
    )
    # Default RepoCodeExtractor (no explicit extractors) must now pick up .go.
    batch = RepoCodeExtractor().extract(tmp_path)
    types = {n.name for n in batch.nodes if n.kind is NodeKind.TYPE and n.language == "go"}
    funcs = {n.name for n in batch.nodes if n.kind is NodeKind.FUNCTION and n.language == "go"}
    assert "Span" in types and "Name" in funcs


def test_repo_extractor_default_handles_java(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_java", reason="install the 'java' extra")
    src = tmp_path / "src" / "main" / "java" / "com" / "demo"
    src.mkdir(parents=True)
    (src / "Widget.java").write_text(
        "package com.demo;\n\npublic class Widget {\n    public int score() { return 1; }\n}\n"
    )
    # Default RepoCodeExtractor (no explicit extractors) must now pick up .java.
    batch = RepoCodeExtractor().extract(tmp_path)
    types = {n.name for n in batch.nodes if n.kind is NodeKind.TYPE and n.language == "java"}
    assert "Widget" in types


def test_repo_extractor_default_handles_typescript(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_typescript", reason="install the 'typescript' extra")
    src = tmp_path / "src"
    src.mkdir(parents=True)
    (src / "widget.ts").write_text("export class Widget {\n  score(): number { return 1; }\n}\n")
    # Default RepoCodeExtractor (no explicit extractors) must now pick up .ts.
    batch = RepoCodeExtractor().extract(tmp_path)
    types = {n.name for n in batch.nodes if n.kind is NodeKind.TYPE and n.language == "typescript"}
    assert "Widget" in types


def test_repo_extractor_default_handles_csharp(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_c_sharp", reason="install the 'csharp' extra")
    src = tmp_path / "src"
    src.mkdir(parents=True)
    (src / "Widget.cs").write_text(
        "namespace Demo;\n\npublic class Widget {\n    public int Score() { return 1; }\n}\n"
    )
    # Default RepoCodeExtractor (no explicit extractors) must now pick up .cs.
    batch = RepoCodeExtractor().extract(tmp_path)
    types = {n.name for n in batch.nodes if n.kind is NodeKind.TYPE and n.language == "csharp"}
    assert "Widget" in types


def test_repo_extractor_default_handles_c(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_c", reason="install the 'c' extra")
    (tmp_path / "widget.c").write_text(
        "struct Widget { int id; };\nint widget_score(struct Widget *w) { return w->id; }\n"
    )
    # Default RepoCodeExtractor (no explicit extractors) must now pick up .c.
    batch = RepoCodeExtractor().extract(tmp_path)
    types = {n.name for n in batch.nodes if n.kind is NodeKind.TYPE and n.language == "c"}
    funcs = {n.name for n in batch.nodes if n.kind is NodeKind.FUNCTION and n.language == "c"}
    assert "Widget" in types and "widget_score" in funcs


def test_repo_extractor_default_handles_cpp(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_cpp", reason="install the 'cpp' extra")
    (tmp_path / "widget.cpp").write_text(
        "namespace app {\nclass Widget {\npublic:\n  int score() const;\n};\n}\n"
        "int app::Widget::score() const { return 1; }\n"
    )
    batch = RepoCodeExtractor().extract(tmp_path)
    types = {n.name for n in batch.nodes if n.kind is NodeKind.TYPE and n.language == "cpp"}
    assert "Widget" in types


def test_repo_extractor_default_handles_php(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_php", reason="install the 'php' extra")
    (tmp_path / "Widget.php").write_text(
        "<?php\nnamespace Demo;\n\nclass Widget {\n    public function score(): int { return 1; }\n}\n"
    )
    # Default RepoCodeExtractor (no explicit extractors) must now pick up .php.
    batch = RepoCodeExtractor().extract(tmp_path)
    types = {n.name for n in batch.nodes if n.kind is NodeKind.TYPE and n.language == "php"}
    assert "Widget" in types


def test_repo_extractor_default_handles_perl(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_perl", reason="install the 'perl' extra")
    (tmp_path / "Widget.pm").write_text(
        "package Demo::Widget;\n\nsub score {\n    return 1;\n}\n", encoding="utf-8"
    )
    # Default RepoCodeExtractor (no explicit extractors) must now pick up .pm.
    batch = RepoCodeExtractor().extract(tmp_path)
    types = {n.name for n in batch.nodes if n.kind is NodeKind.TYPE and n.language == "perl"}
    assert "Demo::Widget" in types


def test_repo_extractor_default_handles_ruby(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_ruby", reason="install the 'ruby' extra")
    (tmp_path / "widget.rb").write_text("module Demo\n  class Widget\n    def score; 1; end\n  end\nend\n")
    # Default RepoCodeExtractor (no explicit extractors) must now pick up .rb.
    batch = RepoCodeExtractor().extract(tmp_path)
    types = {n.id for n in batch.nodes if n.kind is NodeKind.TYPE and n.language == "ruby"}
    assert "rb:Demo::Widget" in types


def test_repo_extractor_default_handles_kotlin(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_kotlin", reason="install the 'kotlin' extra")
    src = tmp_path / "src" / "main" / "java" / "com" / "demo"
    src.mkdir(parents=True)
    (src / "Widget.kt").write_text(
        "package com.demo\n\nclass Widget(val id: String) {\n    fun score(): Int = 1\n}\n",
        encoding="utf-8",
    )
    # Default RepoCodeExtractor (no explicit extractors) must now pick up .kt.
    batch = RepoCodeExtractor().extract(tmp_path)
    types = {n.name for n in batch.nodes if n.kind is NodeKind.TYPE and n.language == "kotlin"}
    assert "Widget" in types
