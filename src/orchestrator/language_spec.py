"""One row per language front-end — the single place a front-end is registered.

Five lists used to spell out parts of the same row: ``default_extractors()`` (which grammar gates
which class), ``capabilities.FRONT_ENDS`` (module + class, for the capability matrix),
``persistence._GRAMMAR_MODULES`` (the grammars in the cache key), ``doctor.EXTRA_PROBES`` (extra →
probe module) and ``extractor.FRONT_END_EXTRA_BY_SUFFIX`` (which extra a suffix needs). A language
added to four of them shipped anyway: ``tree_sitter_php`` missing from the cache key meant a graph
cached before the extra was installed — with no PHP facts — kept being served after it (#334).
Each of those lists is now derived from :data:`LANGUAGES`, so a new language is one row here.

**Order is behaviour.** Rows are in registration order: ``default_extractors()`` builds front-ends
in it, the capability matrix lists them in it, and the cache key joins the available grammars in
it (``persistence.extractor_fingerprint``) — reordering rows would invalidate every warm cache.
Python is first because it is the only front-end that is always on (stdlib ``ast``, no extra).

**Why it lives here and not in ``pkg/``.** ``doctor`` derives its extra probes from it at import
time, and importing anything under ``orchestrator.pkg`` runs that package's ``__init__`` — the
whole extractor stack, ~0.28 s against ~0.03 s for ``doctor`` itself (``python -X importtime``,
2026-12-01). Because it is outside ``pkg/``, ``persistence.extractor_fingerprint`` hashes this
file's source explicitly, so editing a row still invalidates every cached graph.

**This module stays a table of strings.** It imports no grammar and nothing from ``orchestrator``,
and ``scripts/docs_audit.py`` reads it as *text* (stdlib regex, any git ref, no extras installed).
Keep each row one ``LanguageSpec("<language>", ...)`` call with the language as its first
argument and keyword ``extra=`` / ``grammar=`` string literals — that is the shape the audit parses.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class LanguageSpec:
    """A language front-end: where it lives, what gates it, and which files it reads.

    ``extra`` is the install extra that brings its grammar (``None`` only for Python, which is
    always on). ``grammar`` is the importable module probed with ``find_spec`` before the
    front-end's module is imported — so the base install never imports a grammar it lacks.
    ``tree_sitter`` says the grammar also needs the ``tree_sitter`` core (SQL's ``sqlglot`` does
    not). ``suffixes`` are exactly the front-end class's own ``suffixes`` (a test holds them
    equal); a row with an extra contributes them to ``FRONT_END_EXTRA_BY_SUFFIX``.
    """

    language: str
    module: str
    cls: str
    extra: str | None
    grammar: str | None
    suffixes: tuple[str, ...]
    tree_sitter: bool = True


LANGUAGES: tuple[LanguageSpec, ...] = (
    LanguageSpec("python", "extractor.py", "PythonExtractor", extra=None, grammar=None, suffixes=(".py",)),
    LanguageSpec(
        "java",
        "java_extractor.py",
        "JavaExtractor",
        extra="java",
        grammar="tree_sitter_java",
        suffixes=(".java",),
    ),
    LanguageSpec(
        "typescript",
        "typescript_extractor.py",
        "TypeScriptExtractor",
        extra="typescript",
        grammar="tree_sitter_typescript",
        suffixes=(".ts", ".tsx"),
    ),
    # JavaScript rides TypeScript's grammar and extra, read with CommonJS on top
    # (javascript-support-roadmap D5).
    LanguageSpec(
        "javascript",
        "js_extractor.py",
        "JavaScriptExtractor",
        extra="typescript",
        grammar="tree_sitter_typescript",
        suffixes=(".js", ".jsx", ".mjs", ".cjs"),
    ),
    LanguageSpec(
        "csharp",
        "csharp_extractor.py",
        "CSharpExtractor",
        extra="csharp",
        grammar="tree_sitter_c_sharp",
        suffixes=(".cs", ".razor"),
    ),
    LanguageSpec(
        "c", "c_extractor.py", "CExtractor", extra="c", grammar="tree_sitter_c", suffixes=(".c", ".h")
    ),
    LanguageSpec(
        "cpp",
        "cpp_extractor.py",
        "CppExtractor",
        extra="cpp",
        grammar="tree_sitter_cpp",
        suffixes=(".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx"),
    ),
    LanguageSpec(
        "go", "go_extractor.py", "GoExtractor", extra="go", grammar="tree_sitter_go", suffixes=(".go",)
    ),
    LanguageSpec(
        "rust",
        "rust_extractor.py",
        "RustExtractor",
        extra="rust",
        grammar="tree_sitter_rust_orchard",
        suffixes=(".rs",),
    ),
    LanguageSpec(
        "php", "php_extractor.py", "PhpExtractor", extra="php", grammar="tree_sitter_php", suffixes=(".php",)
    ),
    LanguageSpec(
        "perl",
        "perl_extractor.py",
        "PerlExtractor",
        extra="perl",
        grammar="tree_sitter_perl",
        suffixes=(".pl", ".pm", ".t"),
    ),
    LanguageSpec(
        "kotlin",
        "kotlin_extractor.py",
        "KotlinExtractor",
        extra="kotlin",
        grammar="tree_sitter_kotlin",
        suffixes=(".kt",),
    ),
    # `.kts` build scripts ride Kotlin's grammar but are a different reading: Gradle configuration,
    # not Kotlin source (kotlin-support-roadmap.md D11).
    LanguageSpec(
        "gradle",
        "gradle_extractor.py",
        "GradleExtractor",
        extra="kotlin",
        grammar="tree_sitter_kotlin",
        suffixes=(".kts",),
    ),
    # Ruby (ruby-rails-support-roadmap P1): `.rake`, `.gemspec` and `.ru` are Ruby source too;
    # migrations are skipped by name inside the front-end (D12), not here.
    LanguageSpec(
        "ruby",
        "ruby_extractor.py",
        "RubyExtractor",
        extra="ruby",
        grammar="tree_sitter_ruby",
        suffixes=(".rb", ".rake", ".gemspec", ".ru"),
    ),
    # SQL uses sqlglot (pure Python, no tree-sitter) behind the `sql` extra.
    LanguageSpec(
        "sql",
        "sql_extractor.py",
        "SqlExtractor",
        extra="sql",
        grammar="sqlglot",
        suffixes=(".sql",),
        tree_sitter=False,
    ),
)


def grammar_modules() -> tuple[str, ...]:
    """Every row's grammar, first occurrence wins, in registration order."""
    return tuple(dict.fromkeys(s.grammar for s in LANGUAGES if s.grammar is not None))


def extra_probes() -> dict[str, str]:
    """Each language extra → the module that proves it is installed, in registration order."""
    return {s.extra: s.grammar for s in LANGUAGES if s.extra is not None and s.grammar is not None}


def extra_by_suffix() -> dict[str, str]:
    """Each suffix that needs an extra → that extra (Python's ``.py`` needs none)."""
    return {suffix: s.extra for s in LANGUAGES if s.extra is not None for suffix in s.suffixes}


__all__ = ["LANGUAGES", "LanguageSpec", "extra_by_suffix", "extra_probes", "grammar_modules"]
