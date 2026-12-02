"""The language registry (`orchestrator/language_spec.py`) is the one place a front-end is registered.

Before it, five lists each spelt out part of the same row — `default_extractors()`, `FRONT_ENDS`,
`persistence._GRAMMAR_MODULES`, `doctor.EXTRA_PROBES`, `FRONT_END_EXTRA_BY_SUFFIX` — and a
language added to four of them shipped a cache that never noticed it (the PHP omission, #334).

The parity tests pin every derived list to the literal it replaced, copied from `develop` at
`64ded0ed`, so the refactor is provably behaviour-preserving: the same front-ends in the same
order, the same cache-key grammars in the same order (the fingerprint hashes that order), the
same extra probes in the same order (doctor reports them in it).

Ruby (SSPN-451) is the first language added *through* the table: its row is appended to each
literal, after Gradle and before SQL, and nothing before it moves.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from orchestrator.doctor import EXTRA_PROBES
from orchestrator.language_spec import LANGUAGES
from orchestrator.pkg.capabilities import FRONT_ENDS
from orchestrator.pkg.extractor import FRONT_END_EXTRA_BY_SUFFIX, default_extractors
from orchestrator.pkg.persistence import _GRAMMAR_MODULES

_PKG = Path(__file__).resolve().parents[2] / "src" / "orchestrator" / "pkg"

# --- the literals the five lists held on develop 64ded0ed --------------------------------------

_FRONT_ENDS_BEFORE = [
    ("python", "extractor.py", "PythonExtractor"),
    ("java", "java_extractor.py", "JavaExtractor"),
    ("typescript", "typescript_extractor.py", "TypeScriptExtractor"),
    ("javascript", "js_extractor.py", "JavaScriptExtractor"),
    ("csharp", "csharp_extractor.py", "CSharpExtractor"),
    ("c", "c_extractor.py", "CExtractor"),
    ("cpp", "cpp_extractor.py", "CppExtractor"),
    ("go", "go_extractor.py", "GoExtractor"),
    ("rust", "rust_extractor.py", "RustExtractor"),
    ("php", "php_extractor.py", "PhpExtractor"),
    ("perl", "perl_extractor.py", "PerlExtractor"),
    ("kotlin", "kotlin_extractor.py", "KotlinExtractor"),
    ("gradle", "gradle_extractor.py", "GradleExtractor"),
    ("ruby", "ruby_extractor.py", "RubyExtractor"),
    ("sql", "sql_extractor.py", "SqlExtractor"),
]

_GRAMMAR_MODULES_BEFORE = (
    "tree_sitter",
    "tree_sitter_java",
    "tree_sitter_typescript",
    "tree_sitter_c_sharp",
    "tree_sitter_c",
    "tree_sitter_cpp",
    "tree_sitter_go",
    "tree_sitter_rust_orchard",
    "tree_sitter_php",
    "tree_sitter_perl",
    "tree_sitter_kotlin",
    "tree_sitter_ruby",
    "sqlglot",
    "clang",
)

_EXTRA_PROBES_BEFORE = [
    ("mcp", "mcp"),
    ("java", "tree_sitter_java"),
    ("typescript", "tree_sitter_typescript"),
    ("csharp", "tree_sitter_c_sharp"),
    ("c", "tree_sitter_c"),
    ("cpp", "tree_sitter_cpp"),
    ("clang", "clang"),
    ("go", "tree_sitter_go"),
    ("rust", "tree_sitter_rust_orchard"),
    ("php", "tree_sitter_php"),
    ("perl", "tree_sitter_perl"),
    ("kotlin", "tree_sitter_kotlin"),
    ("ruby", "tree_sitter_ruby"),
    ("sql", "sqlglot"),
    ("docs", "pypdf"),
    ("office", "docx"),
    ("sdlc", "pytest"),
    ("security", "semgrep"),
    ("otel", "opentelemetry.sdk"),
]

_SUFFIX_EXTRA_BEFORE = {
    ".java": "java",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "typescript",
    ".jsx": "typescript",
    ".mjs": "typescript",
    ".cjs": "typescript",
    ".cs": "csharp",
    ".razor": "csharp",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hh": "cpp",
    ".hpp": "cpp",
    ".hxx": "cpp",
    ".go": "go",
    ".rs": "rust",
    ".php": "php",
    ".pl": "perl",
    ".pm": "perl",
    ".t": "perl",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".rb": "ruby",
    ".rake": "ruby",
    ".gemspec": "ruby",
    ".ru": "ruby",
    ".sql": "sql",
}


# --- parity: every derived list equals what it replaced ----------------------------------------


def test_front_ends_are_unchanged_in_content_and_order() -> None:
    assert [(fe.language, fe.module, fe.cls) for fe in FRONT_ENDS] == _FRONT_ENDS_BEFORE


def test_the_cache_key_grammars_are_unchanged_in_content_and_order() -> None:
    # Order is part of the fingerprint (`",".join(available)`): reordering would invalidate
    # every warm cache for no reason.
    assert _GRAMMAR_MODULES == _GRAMMAR_MODULES_BEFORE


def test_the_extra_probes_are_unchanged_in_content_and_order() -> None:
    assert list(EXTRA_PROBES.items()) == _EXTRA_PROBES_BEFORE


def test_the_suffix_to_extra_map_is_unchanged() -> None:
    # Looked up with `.get` only, so content is the contract; the C++ row now lists its
    # suffixes in the extractor's own order.
    assert FRONT_END_EXTRA_BY_SUFFIX == _SUFFIX_EXTRA_BEFORE


def test_default_extractors_build_the_same_front_ends_in_the_same_order() -> None:
    built = [type(e).__name__ for e in default_extractors()]
    if any(importlib.util.find_spec(m) is None for m in _GRAMMAR_MODULES_BEFORE[:-1]):
        pytest.skip("needs every language extra (CI syncs them all)")
    assert built == [cls for _, _, cls in _FRONT_ENDS_BEFORE]


# --- the table itself ---------------------------------------------------------------------------


def test_each_row_names_a_module_that_defines_its_class() -> None:
    for spec in LANGUAGES:
        source = (_PKG / spec.module).read_text(encoding="utf-8")
        assert f"class {spec.cls}" in source, (spec.language, spec.module, spec.cls)


def test_each_row_lists_exactly_the_suffixes_its_front_end_claims() -> None:
    built = {e.language: tuple(e.suffixes) for e in default_extractors()}
    for spec in LANGUAGES:
        if spec.language in built:
            assert spec.suffixes == built[spec.language], spec.language


def test_no_suffix_is_registered_twice() -> None:
    seen: dict[str, str] = {}
    for spec in LANGUAGES:
        for suffix in spec.suffixes:
            assert suffix not in seen, f"{suffix}: {seen.get(suffix)} and {spec.language}"
            seen[suffix] = spec.language


def test_only_python_is_always_on() -> None:
    # The base install stays stdlib-only: every other front-end is behind an extra and a
    # grammar probe, and `default_extractors()` must not import that grammar unprobed.
    always_on = [s.language for s in LANGUAGES if s.extra is None]
    assert always_on == ["python"]
    assert all(s.grammar for s in LANGUAGES if s.extra is not None)


def test_the_registry_imports_no_grammar() -> None:
    # `docs_audit.py` reads this file as text, and `doctor` imports it at module load — where
    # pulling in `orchestrator.pkg` (~0.28 s) would cost ten times doctor's own import. It must
    # stay a table of strings.
    source = (_PKG.parent / "language_spec.py").read_text(encoding="utf-8")
    assert "import tree_sitter" not in source
    assert "from orchestrator" not in source
