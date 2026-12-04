"""Target-layout resolution for SDLC codegen.

The codegen adapter writes files into a worktree. Without a declared layout it
invents paths in greenfield repos (e.g. leaking ``src/orchestrator/pkg/...`` into
an unrelated project) and drifts run-to-run. ``TargetLayout`` is a small,
deterministic contract — package name + source/tests dirs — computed once per run
and threaded into the codegen prompts so placement is project-appropriate.

Modes (``--layout``):
- ``auto``     — existing recognizable package → ``existing``; else → ``new``.
- ``new``      — scaffold a fresh ``src/<package>/`` structure, then generate into it.
- ``existing`` — never scaffold; follow the repo's current package layout.

Deterministic and read-only (filesystem reads + string munging, no LLM).
"""

from __future__ import annotations

import json
import keyword
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from orchestrator.pkg.extractor import DEFAULT_IGNORE_DIRS
from orchestrator.pkg.test_rule import is_test_path
from orchestrator.pkg.walk_rules import SharedIgnoreRule, repo_files, walk_repo
from orchestrator.sdlc.csharp_names import is_namespace, project_namespace

# Top-level dirs that are never a project's source package.
_NON_PACKAGE_DIRS = {"tests", "test", "docs", "doc", "examples", "scripts", "build", "dist"}

_FALLBACK_PACKAGE = "app"
_JAVA_GROUP = "org.example"  # default reverse-DNS group for greenfield Java

# Go package names can't be a reserved keyword (or `init`); guard the derived slug.
_GO_KEYWORDS = frozenset(
    {
        "break",
        "case",
        "chan",
        "const",
        "continue",
        "default",
        "defer",
        "else",
        "fallthrough",
        "for",
        "func",
        "go",
        "goto",
        "if",
        "import",
        "interface",
        "map",
        "package",
        "range",
        "return",
        "select",
        "struct",
        "switch",
        "type",
        "var",
        "init",
    }
)


@dataclass(frozen=True)
class TargetLayout:
    """Where generated code goes, and how it's imported.

    ``mode`` is ``"new"`` (scaffold a structure) or ``"existing"`` (follow the
    repo). ``scaffolded`` is set by the runner once the skeleton is actually
    written (so an idempotent no-op scaffold still reads ``False``).
    """

    package_name: str
    source_dir: str
    tests_dir: str
    src_layout: bool
    mode: str
    scaffolded: bool = False
    language: str = "python"
    build_tool: str = ""  # "maven"|"gradle" (Java) | "npm"|"yarn"|"pnpm" (TypeScript) | ""
    # Greenfield C# target-framework moniker (e.g. "net8.0"/"net10.0"). Empty → the
    # scaffold's default; the runner sets it from the installed SDK so the generated
    # project both builds AND runs (a TFM with no matching runtime fails at test host).
    target_framework: str = ""
    # Why this project was chosen, when the repository held more than one of the same
    # language — carried on the result rather than through an out-parameter, so the reason
    # travels with the decision and no resolver needs a second keyword it does not use.
    chosen_reason: str = ""
    test_suffix: str = "Test.php"
    test_bootstrap: str = ""
    # Which assertion library the repo's tests already use ("kotlin.test", "junit5", …).
    # Brownfield JVM codegen needs this: a generated `import kotlin.test.Test` does not
    # compile in a project that depends on JUnit and nothing else, and the failure is a
    # compile error the refine loop then has to spend a pass undoing. Empty → the
    # language's greenfield default.
    test_library: str = ""
    # The Gradle module the generated files belong to, repo-relative and `/`-separated
    # ("core/data"), or "" for a single-module build. P9, D13: an Android repo has no sources
    # at its root at all — the validation app is 27 modules — so "which module" is a separate
    # question from "which package", and the runner needs the answer to name a task
    # (`:core:data:testDemoDebugUnitTest`) that exists.
    module: str = ""
    # True when that module is built by the Android Gradle Plugin. It changes what a generated
    # *test* may contain, not just where it goes: an instrumented test needs a device and Spine
    # never runs one, so the guidance has to rule them out rather than let the model reach for
    # Espresso and produce a suite that cannot run.
    android: bool = False
    # C# only. The namespace generated code declares, read from the project (see
    # `csharp_names`) — distinct from `package_name`, which for an existing repository is the
    # `.csproj` stem that *selects* the project. NSS-1243: the stem `acme-order-portal`
    # was handed to the model as the namespace, and three runs of three wrote code that could
    # not parse. Empty → `package_name` (every other language, and greenfield C#).
    namespace: str = ""
    # The namespace the test project's own files declare (C#), for the tests' `namespace` line.
    test_namespace: str = ""
    # How `namespace` was established, plus one real file showing the folder convention —
    # printed on the `[layout]` line and carried into the guidance.
    namespace_note: str = ""
    # True / False when the project's files mostly use file-scoped / block namespaces; None
    # when nothing was read.
    file_scoped_namespace: bool | None = None
    # Python only. "aws-sam" when the source is a Lambda function directory named by
    # `template.yaml` (CB-764) — its modules import each other flat and it has no package — else
    # "". A layout with an empty `package_name` and no framework is a repo of top-level modules.
    # Ruby: the loading style, "zeitwerk" or "classic" (ruby-codegen D8), which decides whether
    # new code needs a `require` -- and `test_library` carries "rspec" or "minitest" (D3).
    framework: str = ""
    # TypeScript, Go, C and C++: the directory holding the project's build file when it is not
    # the repository root (`frontend`, `svc`, `native`), repo-relative and `/`-separated; "" at
    # the root. The test environment and runner work from here — `npm test` at a root with no
    # `package.json` runs nothing. `source_dir` and `tests_dir` already include it.
    project_dir: str = ""
    # Cargo target identity and repository toolchain constraints (Rust only).
    workspace_root: str = ""
    package_root: str = ""
    target_kind: str = ""
    target_name: str = ""
    target_source: str = ""
    edition: str = ""
    rust_version: str = ""
    cargo_lock: bool = False
    toolchain_file: str = ""
    # Brownfield TypeScript only (B177): where the repository's own tests live, read from the
    # files themselves — "__tests__" (a `__tests__/` folder beside the code), "colocated"
    # (`<name>.test.ts` next to it) or "directory" (a top-level `test_dir`, repo-relative) — with
    # one real test file as the example to copy. "" → the greenfield default. A field run told a
    # Jest repository that keeps its tests in `__tests__/` to put Vitest files beside the source.
    test_placement: str = ""
    test_dir: str = ""
    test_example: str = ""
    # `scripts.test` verbatim when `test_library` is "other" — the runner Spine has no guidance
    # for, which the model is told to use as it is rather than adding a framework.
    test_command: str = ""
    # tsconfig's effective `moduleResolution`, lower-cased ("nodenext", "bundler", …); "" when
    # there is no tsconfig or it does not say. Decides whether relative imports carry `.js`.
    module_resolution: str = ""

    def module_rel_path(self, module: str) -> str:
        """Worktree-relative path for a new source module/class (no leading dir)."""
        from orchestrator.sdlc.toolchains import get_toolchain

        toolchain = get_toolchain(self.language)
        return f"{self.source_dir}/{toolchain.module_name(module)}.{toolchain.source_ext}"


def derive_package_name(name: str) -> str:
    """Sanitize a repo URL / directory name into a valid Python package name.

    ``Example-Service.`` → ``example_service``. Lowercase,
    drop a trailing ``.git``, map every run of non-alphanumerics to ``_``, strip
    leading/trailing ``_``, and guard against empty / digit-leading / keyword
    results.
    """
    base = name.rstrip("/").rsplit("/", 1)[-1]
    if base.endswith(".git"):
        base = base[: -len(".git")]
    slug = re.sub(r"[^0-9a-zA-Z]+", "_", base.lower()).strip("_")
    if not slug:
        return _FALLBACK_PACKAGE
    if slug[0].isdigit():
        slug = f"pkg_{slug}"
    if keyword.iskeyword(slug):
        slug = f"{slug}_pkg"
    return slug


def detect_existing_package(root: Path) -> tuple[str, str] | None:
    """Find the repo's source package, if it has a recognizable one.

    Returns ``(package_name, source_dir)`` or ``None``. Prefers a ``src/<pkg>/``
    layout, then a top-level ``<pkg>/__init__.py`` (excluding tests/docs/etc.).
    """
    src = root / "src"
    if src.is_dir():
        for child in sorted(src.iterdir()):
            if child.is_dir() and (child / "__init__.py").is_file():
                return child.name, f"src/{child.name}"
    for child in sorted(root.iterdir()):
        if (
            child.is_dir()
            and child.name not in _NON_PACKAGE_DIRS
            and not child.name.startswith(".")
            and child.name not in DEFAULT_IGNORE_DIRS
            and (child / "__init__.py").is_file()
        ):
            return child.name, child.name
    return None


def derive_java_package(name: str) -> str:
    """Repo name → reverse-DNS Java package (``org.example.<slug>``)."""
    base = name.rstrip("/").rsplit("/", 1)[-1]
    if base.endswith(".git"):
        base = base[: -len(".git")]
    slug = re.sub(r"[^0-9a-zA-Z]+", "", base.lower())
    if not slug:
        slug = _FALLBACK_PACKAGE
    if slug[0].isdigit():
        slug = f"p{slug}"
    return f"{_JAVA_GROUP}.{slug}"


def _java_dirs(package: str) -> tuple[str, str]:
    path = package.replace(".", "/")
    return f"src/main/java/{path}", f"src/test/java/{path}"


def _detect_build_tool(root: Path) -> str:
    if (root / "pom.xml").is_file():
        return "maven"
    if (root / "build.gradle").is_file() or (root / "build.gradle.kts").is_file():
        return "gradle"
    return ""


#: Directories whose contents are somebody else's code, by convention. `DEFAULT_IGNORE_DIRS`
#: covers build output and `vendor`; these are the source-shaped ones a placement must never
#: choose. Measured: a 50-file `third_party/guavaish/src/main/java` beat the repository's own
#: one-file `services/api` on "most source", so a ticket naming no path would have opened a
#: PR editing vendored Guava.
_NOT_OURS = frozenset(
    {
        "third_party",
        "third-party",
        "thirdparty",
        "external",
        "externals",
        "samples",
        "sample",
        "examples",
        "example",
        "benchmarks",
        "fixtures",
        "testdata",
    }
)


def _claimed(path: Path, root: Path, prefer_paths: Sequence[str]) -> bool:
    """Whether ``path`` is on the way to a file the ticket names.

    The vendored-directory prune must never outrank the ticket: an SDK repository's own
    `examples/demo` module is first-party to the person who filed the ticket about it, and
    pruning it sent the run into a module nobody named while the `[layout]` line claimed there
    had been only one candidate.
    """
    for rel in prefer_paths:
        target = root / rel
        if target == path or path in target.parents:
            return True
    return False


def _module_roots(root: Path, source_root: str, prefer_paths: Sequence[str] = ()) -> list[Path]:
    """Directories holding a ``src/main/<source_root>`` tree — the repository's modules.

    A single-module repo answers ``[root]``. A Gradle or Maven multi-module one answers a module
    per subproject, which is what `root/src/main/java` alone could never see: on such a repo the
    old lookup found no source tree at all and fell through to a derived layout, naming a package
    that does not exist.
    """
    found: list[Path] = []
    for here, dirnames, _files in walk_repo(root):
        dirnames[:] = [
            d for d in dirnames if d.lower() not in _NOT_OURS or _claimed(here / d, root, prefer_paths)
        ]
        if (here / "src" / "main" / source_root).is_dir():
            found.append(here)
            # A module's own `src/` never holds a nested module; stop descending it.
            dirnames[:] = [d for d in dirnames if d != "src"]
    return found


def _package_in(main: Path, root: Path, prefer_paths: Sequence[str], suffix: str) -> tuple[str, str] | None:
    """``(dotted package, path under ``main``)`` for the package the work is in.

    The package holding the files the design names, else the first that directly holds source —
    the long-standing behaviour, which is correct whenever a module has one package and arbitrary
    when it has several.
    """
    wanted = {(root / rel).resolve() for rel in prefer_paths}
    fallback: Path | None = None
    # Sorted (`walk_repo` sorts): `os.walk` order is arbitrary, and a fallback must not be. A
    # package directory the graph does not walk (`build`, gitignored output) is not offered either.
    for here, _dirs, files in walk_repo(main):
        if not any(f.endswith(suffix) for f in files):
            continue
        # Only stat when there is something to match: this walk used to resolve every file in
        # the module even for an empty preference, where the old code returned at the first
        # directory that held source.
        if wanted and any((here / f).resolve() in wanted for f in files):
            rel = here.relative_to(main)
            return str(rel).replace(os.sep, "."), rel.as_posix()
        if fallback is None:
            fallback = here
    if fallback is None:
        return None
    rel = fallback.relative_to(main)
    return str(rel).replace(os.sep, "."), rel.as_posix()


def detect_java_layout(
    root: Path, *, prefer_paths: Sequence[str] = (), reason: list[str] | None = None
) -> tuple[str, str, str] | None:
    """If a Java source tree holds a package, return ``(package, source_dir, tests_dir)``.

    Multi-module aware. ``root/src/main/java`` alone is the single-module shape; a Gradle or
    Maven monorepo keeps each module's tree at ``<module>/src/main/java``, where the old lookup
    saw nothing and the layout fell through to a derived package name. The module is
    :func:`choose_project`'s answer over the modules found, and within it the package is the one
    holding the files ``prefer_paths`` names — else, as before, the first that holds source.
    """
    modules = _module_roots(root, "java", prefer_paths)
    why: list[str] = []
    module = choose_project(modules, prefer_paths=prefer_paths, root=root, why=why, language="java")
    if module is None:
        return None
    main = module / "src" / "main" / "java"
    found = _package_in(main, root, prefer_paths, ".java")
    if found is None:
        return None
    package, rel = found
    prefix = "" if module == root else f"{module.relative_to(root).as_posix()}/"
    if reason is not None and why:
        reason.append(why[0])
    return package, f"{prefix}src/main/java/{rel}", f"{prefix}src/test/java/{rel}"


def _resolve_java_layout(
    root: Path, *, mode: str, package_name: str | None, repo: str | None, prefer_paths: Sequence[str] = ()
) -> TargetLayout:
    reason: list[str] = []
    existing = detect_java_layout(root, prefer_paths=prefer_paths, reason=reason)
    derived = package_name or derive_java_package(repo or str(root))
    build_tool = _detect_build_tool(root) or "maven"
    if mode == "existing" or (mode == "auto" and existing is not None):
        if existing is not None:
            pkg, source_dir, tests_dir = existing
            return TargetLayout(
                package_name=package_name or pkg,
                source_dir=source_dir,
                tests_dir=tests_dir,
                src_layout=True,
                mode="existing",
                language="java",
                build_tool=build_tool,
                chosen_reason=reason[0] if reason else "",
            )
        src, tst = _java_dirs(derived)
        return TargetLayout(derived, src, tst, True, "existing", language="java", build_tool=build_tool)
    src, tst = _java_dirs(derived)
    return TargetLayout(derived, src, tst, True, "new", language="java", build_tool=build_tool)


def detect_kotlin_layout(root: Path) -> tuple[str, str, str] | None:
    """If a Kotlin source tree holds a package, return ``(package, source_dir, tests_dir)``.

    Both Gradle spellings are searched, in the order a Kotlin project actually uses them:
    ``src/main/kotlin`` for a Kotlin/JVM project, and ``src/main/java`` because Android and
    every JVM project converted from Java keeps Kotlin files in the Java source root — the
    validation app has 263 ``.kt`` files and not one of them is under ``src/main/kotlin``.
    Looking only in the obvious place would find nothing in the common case.

    The tests directory mirrors whichever root matched, so a ``src/main/kotlin`` project
    gets ``src/test/kotlin`` and an Android-shaped one gets ``src/test/java``.
    """
    for source_root in ("kotlin", "java"):
        main = root / "src" / "main" / source_root
        if not main.is_dir():
            continue
        for here, _dirs, files in walk_repo(main):
            if any(f.endswith(".kt") for f in files):
                rel = here.relative_to(main)
                package = str(rel).replace(os.sep, ".")
                return (
                    package,
                    f"src/main/{source_root}/{rel.as_posix()}",
                    f"src/test/{source_root}/{rel.as_posix()}",
                )
    return None


def _kotlin_dirs(package: str) -> tuple[str, str]:
    """Greenfield dirs. A new project gets ``src/main/kotlin`` — the Kotlin/JVM default —
    even though a brownfield one is more often under ``src/main/java``."""
    path = package.replace(".", "/")
    return f"src/main/kotlin/{path}", f"src/test/kotlin/{path}"


def detect_jvm_test_library(root: Path) -> str:
    """Which assertion library this project's tests already use.

    ``kotlin("test")`` in any build script means ``kotlin.test`` is on the test classpath;
    a ``junit-jupiter`` dependency without it means JUnit 5 and *not* ``kotlin.test``.
    The distinction is load-bearing for brownfield codegen: the Spring validation repo
    declares ``junit-jupiter-api`` and no ``kotlin("test")``, so a generated
    ``import kotlin.test.Test`` fails to compile there.
    """
    texts: list[str] = []
    # Walked the way the graph walks: a `node_modules/**/build.gradle` (React Native) is a
    # dependency's build script, not this project's.
    scripts = list(repo_files(root, "build.gradle.kts", "build.gradle"))
    # Android's dominant idiom hides the test dependency from every build script that uses it:
    # the validation app declares `kotlin("test")` once, inside a convention plugin in
    # `build-logic/`, and each module then applies `id("<product>.android.library")`.
    # Reading only `build.gradle*` sees no test library anywhere in a repo that has one.
    for conventions in (root / "build-logic", root / "buildSrc"):
        if conventions.is_dir():
            scripts.extend(repo_files(conventions, "*.kt"))
    for script in scripts:
        try:
            texts.append(script.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
    joined = "\n".join(texts)
    if 'kotlin("test")' in joined or "kotlin-test" in joined:
        return "kotlin.test"
    if "junit-jupiter" in joined or "junit.jupiter" in joined:
        return "junit5"
    return ""


def _module_layout(
    root: Path,
    *,
    package_name: str | None,
    derived: str,
    build_tool: str,
    test_library: str,
    prefer_paths: Sequence[str] = (),
) -> TargetLayout | None:
    """Placement inside a multi-module Gradle build (P9, D13), or ``None`` if not one.

    Returns a layout whose ``module`` is ``""`` when the build *is* multi-module but no module
    claims the package. That is not the same as "not applicable": it is an unresolved placement,
    and ``kotlin_project_error`` turns it into an actionable message naming the candidates.
    Guessing instead would write a repository into a module nobody would look in, where it
    compiles and its test passes.
    """
    from orchestrator.sdlc import android

    modules = [m for m in android.gradle_modules(root) if m != root]
    if not modules:
        return None
    target = package_name or derived
    chose = ""
    module = android.module_for_package(root, target)
    if module is not None:
        chose = "module already holds this package"
    if module is None and package_name is None:
        # The ticket's own files, but only when nobody asked for a package: a build with
        # several Kotlin modules otherwise stops at "name a module", which is honest and
        # unnecessary when the design already named files inside one of them. Never over an
        # explicit `--package-name` — a flag is an instruction, this is an inference — and
        # never without taking the package from the module itself, because keeping the
        # repo-derived name is how a package nobody declared gets written into a brownfield
        # module (the failure the block below records).
        held = project_holding(modules, prefer_paths=prefer_paths, root=root)
        if held is not None and android.base_package(held[0]):
            module = held[0]
            target = android.base_package(module)
            chose = f"holds {held[1]} of {len(prefer_paths)} file(s) the design names"
    if module is None and package_name is None:
        # No package was asked for and the repo-derived one matches nothing. A build with a
        # single Kotlin module still has exactly one honest answer; more than one does not.
        with_kotlin = [m for m in modules if android.base_package(m)]
        module = with_kotlin[0] if len(with_kotlin) == 1 else None
        if module is not None:
            chose = "only Kotlin module in the build"
        if module is not None:
            # …and the package is that module's, not the repo-derived one. Found in
            # review: falling back to the single Kotlin module while keeping the
            # derived name wrote `app/src/main/java/org/example/myrepo` into a module
            # rooted at `com.acme.app` — a package invented for a brownfield repo,
            # which is exactly what D13/P9 says the placement must never do. Every
            # placement test passed `--package-name` explicitly, so nothing covered
            # the default path this fallback exists to serve.
            target = android.base_package(module)
    if module is None:
        return TargetLayout(
            package_name=target,
            source_dir="",
            tests_dir="",
            src_layout=True,
            mode="existing",
            language="kotlin",
            build_tool=build_tool,
            test_library=test_library,
        )
    rel = module.relative_to(root).as_posix()
    placed = android.package_dir(module, target)
    if placed is None:
        # The module was matched on a package prefix, so the exact package is new. Spell the new
        # directories inside the source root the module already uses rather than the Kotlin/JVM
        # default: an Android module keeps Kotlin under `src/main/java`, and a second root would
        # compile only if the build script also declared it.
        base = android.base_package(module)
        existing_dirs = android.package_dir(module, base) if base else None
        source_root = "java"
        if existing_dirs is not None:
            source_root = existing_dirs[0].split("/")[2]
        path = target.replace(".", "/")
        placed = (f"src/main/{source_root}/{path}", f"src/test/{source_root}/{path}")
    source_dir, tests_dir = placed
    # Per module, not per repository. In the validation app `core/data` gets `kotlin("test")`
    # from a convention plugin while `core/model`, a plain `id("kotlin")` library in the same
    # build, declares no test dependency at all — so one repo-wide answer compiles in the first
    # and fails with `Unresolved reference: test` in the second.
    return TargetLayout(
        package_name=target,
        source_dir=f"{rel}/{source_dir}",
        tests_dir=f"{rel}/{tests_dir}",
        src_layout=True,
        mode="existing",
        language="kotlin",
        build_tool=build_tool,
        test_library=android.module_test_library(root, module),
        module=rel,
        android=android.is_android_module(module),
        chosen_reason=chose,
    )


def _resolve_kotlin_layout(
    root: Path, *, mode: str, package_name: str | None, repo: str | None, prefer_paths: Sequence[str] = ()
) -> TargetLayout:
    """Where Kotlin code goes (P8, D13; multi-module placement P9). Gradle always — Kotlin has
    no Maven era."""
    existing = detect_kotlin_layout(root)
    test_library = detect_jvm_test_library(root)
    derived = package_name or derive_java_package(repo or str(root))
    # Kotlin projects are Gradle projects. `_detect_build_tool` can still say "maven" for a
    # polyglot repo with a pom.xml, and that is worth keeping rather than overriding: the runner
    # needs to know, and a Kotlin module inside a Maven build is a real if rare shape.
    build_tool = _detect_build_tool(root) or "gradle"
    if mode != "new":
        if existing is not None:
            pkg, source_dir, tests_dir = existing
            return TargetLayout(
                package_name=package_name or pkg,
                source_dir=source_dir,
                tests_dir=tests_dir,
                src_layout=True,
                mode="existing",
                language="kotlin",
                build_tool=build_tool,
                test_library=test_library,
            )
        # No sources at the root. Either this is a multi-module build — the Android shape, where
        # every source file lives in a submodule — or an empty repo to scaffold into.
        placed = _module_layout(
            root,
            package_name=package_name,
            derived=derived,
            build_tool=build_tool,
            test_library=test_library,
            prefer_paths=prefer_paths,
        )
        if placed is not None:
            return placed
        if mode == "existing":
            src, tst = _kotlin_dirs(derived)
            return TargetLayout(
                derived,
                src,
                tst,
                True,
                "existing",
                language="kotlin",
                build_tool=build_tool,
                test_library=test_library,
            )
    src, tst = _kotlin_dirs(derived)
    return TargetLayout(
        derived,
        src,
        tst,
        True,
        "new",
        language="kotlin",
        build_tool=build_tool,
        test_library=test_library,
    )


def derive_npm_package(name: str) -> str:
    """Repo name → a valid npm package name (lowercase, hyphen-separated).

    ``Example-Service.`` → ``example-service``. npm names
    are url-safe lowercase and may contain hyphens (unlike Python's underscores)."""
    base = name.rstrip("/").rsplit("/", 1)[-1]
    if base.endswith(".git"):
        base = base[: -len(".git")]
    slug = re.sub(r"[^0-9a-z]+", "-", base.lower()).strip("-")
    return slug or _FALLBACK_PACKAGE


def _has_node_lockfile(root: Path) -> bool:
    return any((root / f).is_file() for f in ("pnpm-lock.yaml", "yarn.lock", "package-lock.json"))


def _detect_node_pm(root: Path) -> str:
    """Package manager from the lockfile (pnpm > yarn > npm); default ``npm``."""
    if (root / "pnpm-lock.yaml").is_file():
        return "pnpm"
    if (root / "yarn.lock").is_file():
        return "yarn"
    return "npm"


def _read_package_json_name(root: Path) -> str | None:
    pkg = root / "package.json"
    if not pkg.is_file():
        return None
    try:
        name = json.loads(pkg.read_text(encoding="utf-8")).get("name")
    except (OSError, ValueError):
        return None
    return name if isinstance(name, str) and name else None


def detect_typescript_layout(root: Path) -> tuple[str, str, str] | None:
    """If the repo is a recognizable Node/TS project (has ``package.json``), return
    ``(package_name, source_dir, tests_dir)``. Tests are co-located with source
    (``*.test.ts`` beside the code), so ``tests_dir == source_dir``."""
    if not (root / "package.json").is_file():
        return None
    name = _read_package_json_name(root) or derive_npm_package(str(root))
    source_dir = "src" if (root / "src").is_dir() else "."
    return name, source_dir, source_dir


@dataclass(frozen=True)
class TsTestFacts:
    """What a Node/TypeScript project's own files say about its tests (B177).

    ``runner`` is ``"jest"``, ``"vitest"``, ``"other"`` (a ``scripts.test`` naming neither, kept
    in ``test_command``) or ``""`` (nothing to go on). ``placement`` is ``"__tests__"``,
    ``"colocated"``, ``"directory"`` (a top-level ``test_dir``) or ``""`` when the project has no
    JS/TS test files. Paths are relative to the project directory.
    """

    runner: str = ""
    test_command: str = ""
    placement: str = ""
    test_dir: str = ""
    test_suffix: str = ""
    example: str = ""
    module_resolution: str = ""


#: `npm init`'s placeholder: a `test` script that runs nothing names no runner.
_NPM_PLACEHOLDER_TEST = re.compile(r"no test specified")
_JEST_SCRIPT = re.compile(r"\bjest\b|\b(?:react-scripts|craco|react-app-rewired)\s+test\b")
_VITEST_SCRIPT = re.compile(r"\bvitest\b")
_JEST_CONFIGS = tuple(f"jest.config.{e}" for e in ("js", "ts", "mjs", "cjs", "json"))
_VITEST_CONFIGS = tuple(
    f"vitest.{kind}.{e}" for kind in ("config", "workspace") for e in ("ts", "js", "mts", "mjs", "cts", "cjs")
)
_JEST_PACKAGES = frozenset({"jest", "ts-jest", "babel-jest", "jest-expo", "react-scripts"})
#: A `scripts.test` that runs one of these is that runner, whatever Jest config or dependency is
#: left over in the repository. A wrapper (`npm run test:unit`, `turbo test`) names none, so it
#: still falls through to the config files.
_OTHER_RUNNER_SCRIPT = re.compile(
    r"\b(?:mocha|ava|tap|tape|jasmine|karma|uvu|playwright|cypress)\b|\bnode\s+(?:--\S+\s+)*--test\b|\bng\s+test\b"
)
#: The `moduleResolution` values TypeScript accepts. Anything else is repository text that would be
#: quoted into the layout block, so it is dropped rather than passed on.
_MODULE_RESOLUTIONS = frozenset({"classic", "node", "node10", "node16", "nodenext", "bundler"})
#: `module` values that imply Node16-style resolution (relative imports need `.js`) when no
#: `moduleResolution` is set.
_NODE_ESM_MODULES = {"nodenext": "nodenext", "node16": "node16", "node18": "node16", "node20": "node16"}
#: Source suffixes a JS/TS test file can carry; a Java or Swift test under `android/`/`ios/` in a
#: React Native repository is not one.
_JS_TEST_EXTS = frozenset({".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"})
#: Tie order for the placement vote: today's default first, so a tie changes nothing.
_PLACEMENT_ORDER = ("colocated", "__tests__", "directory")


def _js_runner(pkg: dict[str, object], root: Path) -> tuple[str, str]:
    """``(runner, test_command)``: ``scripts.test``, then config files, then dependencies (D1)."""
    scripts = pkg.get("scripts")
    script = scripts.get("test", "") if isinstance(scripts, dict) else ""
    script = script.strip() if isinstance(script, str) else ""
    if _NPM_PLACEHOLDER_TEST.search(script):
        script = ""
    if _VITEST_SCRIPT.search(script):
        return "vitest", ""
    if _JEST_SCRIPT.search(script):
        return "jest", ""
    if _OTHER_RUNNER_SCRIPT.search(script):
        return "other", script
    jest_config = "jest" in pkg or any((root / name).is_file() for name in _JEST_CONFIGS)
    vitest_config = any((root / name).is_file() for name in _VITEST_CONFIGS)
    if jest_config != vitest_config:
        return ("jest" if jest_config else "vitest"), ""
    deps: set[str] = set()
    for section in ("devDependencies", "dependencies"):
        names = pkg.get(section)
        if isinstance(names, dict):
            deps.update(str(n) for n in names)
    has_jest, has_vitest = bool(deps & _JEST_PACKAGES), "vitest" in deps
    if has_jest != has_vitest:
        return ("jest" if has_jest else "vitest"), ""
    return ("other", script) if script else ("", "")


def _test_suffix(name: str) -> str:
    """`a.test.ts` → `.test.ts`; `a.spec.tsx` → `.spec.tsx`; a plain `App.ts` → `.ts`."""
    stem, _, ext = name.rpartition(".")
    marker = stem.rpartition(".")[2]
    return f".{marker}.{ext}" if marker in ("test", "spec") and "." in stem else f".{ext}"


def _js_test_placement(root: Path) -> tuple[str, str, str, str]:
    """``(placement, test_dir, suffix, example)`` by majority over the project's own test files (D2).

    Walked the way the graph walks (``repo_files``): `node_modules`, dot-directories and what git
    ignores are not this project's tests. Sorted, so the example is the same on every run.
    """
    groups: dict[str, list[str]] = {}
    for file in repo_files(root):
        rel = file.relative_to(root).as_posix()
        if file.suffix not in _JS_TEST_EXTS or not is_test_path(rel):
            continue
        dirs = rel.split("/")[:-1]
        if "__tests__" in dirs:
            key = "__tests__"
        elif dirs and is_test_path(f"{dirs[0]}/_"):
            # A top-level folder the one rule calls a test folder (`test/`, `tests/`). Asked of
            # `is_test_path`, not a list kept here: the rule lives in `pkg/test_rule.py` alone.
            key = f"directory:{dirs[0]}"
        elif file.name.rpartition(".")[0].endswith((".test", ".spec")):
            key = "colocated"
        else:
            continue  # a helper under some other test-named folder says nothing about placement
        groups.setdefault(key, []).append(rel)
    if not groups:
        return "", "", "", ""

    def rank(key: str) -> tuple[int, int, str]:
        kind = key.partition(":")[0]
        return (-len(groups[key]), _PLACEMENT_ORDER.index(kind), key)

    winner = min(groups, key=rank)
    files = sorted(groups[winner])
    suffixes: dict[str, int] = {}
    for rel in files:
        suffix = _test_suffix(rel.rsplit("/", 1)[-1])
        suffixes[suffix] = suffixes.get(suffix, 0) + 1
    suffix = min(suffixes, key=lambda s: (-suffixes[s], s != ".test.ts", s))
    example = next(rel for rel in files if rel.endswith(suffix))
    kind, _, test_dir = winner.partition(":")
    return kind, test_dir, suffix, example


def _strip_jsonc(text: str) -> str:
    """tsconfig is JSONC: drop `//` and `/* */` comments outside strings, and trailing commas."""
    out: list[str] = []
    i, n, in_string = 0, len(text), False
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 1
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
            out.append(ch)
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        else:
            out.append(ch)
        i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def _module_resolution(root: Path) -> str:
    """tsconfig's effective `moduleResolution`, lower-cased, or "" (D4).

    `module: NodeNext`/`Node16` implies the resolution of the same name when none is set. An
    `extends` chain is not followed: a value only the base config holds reads as "" and the
    guidance then makes no `.js` claim either way.
    """
    try:
        config = json.loads(_strip_jsonc((root / "tsconfig.json").read_text(encoding="utf-8-sig")))
    except (OSError, ValueError):
        return ""
    options = config.get("compilerOptions") if isinstance(config, dict) else None
    if not isinstance(options, dict):
        return ""
    resolution = options.get("moduleResolution")
    if isinstance(resolution, str) and resolution:
        return resolution.lower() if resolution.lower() in _MODULE_RESOLUTIONS else ""
    module = options.get("module")
    return _NODE_ESM_MODULES.get(module.lower(), "") if isinstance(module, str) else ""


def detect_typescript_test_facts(root: Path) -> TsTestFacts:
    """Runner, test placement and import style of the Node/TS project at ``root`` (B177).

    Read from the project's own files and nothing else: the brownfield prompts switch on these,
    so a repository that runs Jest from `__tests__/` is not told to write co-located Vitest.
    """
    try:
        pkg = json.loads((root / "package.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        pkg = {}
    runner, command = _js_runner(pkg if isinstance(pkg, dict) else {}, root)
    placement, test_dir, suffix, example = _js_test_placement(root)
    return TsTestFacts(
        runner=runner,
        test_command=command,
        placement=placement,
        test_dir=test_dir,
        test_suffix=suffix,
        example=example,
        module_resolution=_module_resolution(root),
    )


def _resolve_typescript_layout(
    root: Path, *, mode: str, package_name: str | None, repo: str | None, prefer_paths: Sequence[str] = ()
) -> TargetLayout:
    project, why = "", ""
    existing = detect_typescript_layout(root)
    if existing is None and mode != "new":
        nested = _nested_project(
            root, frozenset({"package.json"}), prefer_paths=prefer_paths, language="typescript"
        )
        if nested is not None:
            project, why = nested
            existing = detect_typescript_layout(root / project)
    # A workspace keeps its lockfile at the top; a standalone package beside others keeps its own.
    pm = (
        _detect_node_pm(root / project)
        if project and _has_node_lockfile(root / project)
        else _detect_node_pm(root)
    )
    derived = package_name or derive_npm_package(repo or str(root))
    if mode == "existing" or (mode == "auto" and existing is not None):
        if existing is not None:
            pkg, source_dir, tests_dir = existing
            facts = detect_typescript_test_facts(root / project if project else root)
            return TargetLayout(
                package_name=package_name or pkg,
                source_dir=_under(project, source_dir),
                tests_dir=_under(project, tests_dir),
                src_layout=source_dir.startswith("src"),
                mode="existing",
                language="typescript",
                build_tool=pm,
                chosen_reason=why,
                project_dir=project,
                test_library=facts.runner,
                test_command=facts.test_command,
                test_suffix=facts.test_suffix or ".test.ts",
                test_placement=facts.placement,
                test_dir=_under(project, facts.test_dir) if facts.test_dir else "",
                test_example=_under(project, facts.example) if facts.example else "",
                module_resolution=facts.module_resolution,
            )
        return TargetLayout(derived, "src", "src", True, "existing", language="typescript", build_tool=pm)
    return TargetLayout(derived, "src", "src", True, "new", language="typescript", build_tool=pm)


def derive_csharp_namespace(name: str) -> str:
    """Repo name → a PascalCase .NET root namespace / project name.

    ``example-service.`` → ``ExampleService``. .NET names are PascalCase
    identifiers; map every run of non-alphanumerics to a word boundary, capitalize
    each word, and guard against empty / digit-leading results."""
    base = name.rstrip("/").rsplit("/", 1)[-1]
    if base.endswith(".git"):
        base = base[: -len(".git")]
    words = [w for w in re.split(r"[^0-9a-zA-Z]+", base) if w]
    slug = "".join(w[:1].upper() + w[1:] for w in words)
    if not slug:
        return "App"
    if slug[0].isdigit():
        slug = f"App{slug}"
    return slug


def _csharp_dirs(project: str) -> tuple[str, str]:
    """Source + test dirs for a greenfield C# project (src + xUnit test project)."""
    return f"src/{project}", f"tests/{project}.Tests"


def choose_project(
    candidates: Sequence[Path],
    *,
    prefer_paths: Sequence[str] = (),
    root: Path | None = None,
    why: list[str] | None = None,
    language: str = "",
) -> Path | None:
    """Which of several same-language projects the work belongs to.

    A repository with more than one project used to resolve to whichever sorted first. On
    a pilot's `acme-order-portal` that is `ApiClient`, so NSS-1239 scaffolded into the API
    client while its own plan named five files under `WebApp/` — codegen could not resolve
    `Product`, spent every refine on `using` directives, and ended FAILED after six test runs.
    The design already knew where the work was; nothing passed it on.

    Three rules, in order, so the answer is derived from the ticket when the ticket says and
    measured when it does not:

    1. **The project holding the files the design names.** Each path is attributed to the
       *deepest* project directory that contains it — nested projects are the normal .NET shape,
       and the deepest one is what actually compiles the file — and the project holding the most
       of them wins.
    2. **The project with the most source files**, counted the way the extractor walks, so a
       vendored or generated tree cannot vote.
    3. **The name**, which only ever breaks a tie the first two could not — never the reason on
       its own, which is what the old behaviour amounted to.

    Returns ``None`` for no candidates. Deterministic: same tree and same paths in, same project
    out.
    """

    def note(reason: str) -> None:
        if why is not None:
            why.append(reason)

    if not candidates:
        return None
    ordered = sorted(candidates)
    if len(ordered) == 1:
        note("only candidate")
        return ordered[0]

    held = project_holding(ordered, prefer_paths=prefer_paths, root=root)
    if held is not None:
        winner, n = held
        note(f"holds {n} of {len(prefer_paths)} file(s) the design names")
        return winner

    suffixes = SOURCE_SUFFIXES_BY_LANGUAGE.get(language, frozenset())
    # One git listing for every candidate, not one per walk (B150: 120 git calls on 40 projects).
    # Without a root there is no base to list from, and each walk asks git itself, as before.
    dirs = {cand: _project_dir(cand) for cand in ordered}
    shared = SharedIgnoreRule(root) if root is not None else None
    counts = {cand: _source_file_count(dirs[cand], suffixes, shared=shared) for cand in ordered}
    if any(counts.values()):
        winner = min(ordered, key=lambda c: (-counts[c], c.as_posix()))
        note(f"most source ({counts[winner]} file(s)) — the design named none of these projects")
        return winner
    note("first by name — nothing else to go on")
    return ordered[0]


def project_holding(
    candidates: Sequence[Path], *, prefer_paths: Sequence[str], root: Path | None = None
) -> tuple[Path, int] | None:
    """The candidate holding the most of ``prefer_paths``, and how many — or ``None``.

    Separate from :func:`choose_project` because one caller wants *only* this rule: a Gradle
    build with several Kotlin modules and no package to go on stops today with an actionable
    "name a module" error, and replacing that with a most-source guess would trade an honest
    refusal for a plausible wrong answer. Knowing which module holds the ticket's files is the
    one thing that legitimately settles it.
    """
    ordered = sorted(candidates)
    holding: dict[Path, int] = {}
    for rel in prefer_paths:
        target = (root / rel) if root is not None else Path(rel)
        owner: Path | None = None
        for cand in ordered:
            base = _project_dir(cand)
            try:
                target.relative_to(base)
            except ValueError:
                continue
            # Deepest wins: `WebApp/Tests/` owns its own files, not `WebApp/`.
            if owner is None or len(base.parts) > len(_project_dir(owner).parts):
                owner = cand
        if owner is not None:
            holding[owner] = holding.get(owner, 0) + 1
    if not holding:
        return None
    winner = min(ordered, key=lambda c: (-holding.get(c, 0), c.as_posix()))
    return winner, holding[winner]


def _project_dir(candidate: Path) -> Path:
    """A project file's directory, or the directory itself when the candidate *is* one.

    Asked of the filesystem, not of the name: a Java or Gradle module is a *directory*, and
    `acme.worker/` has a suffix by `Path`'s reckoning — so a name-based test handed back the
    repository root and let that module claim every file in the repo.
    """
    return candidate.parent if candidate.is_file() else candidate


def _source_file_count(
    directory: Path,
    suffixes: frozenset[str] = frozenset(),
    *,
    skip: frozenset[str] = frozenset(),
    shared: SharedIgnoreRule | None = None,
) -> int:
    """Source files under ``directory``, skipping what the extractor skips.

    Counted rather than guessed, and with the same ignore rules, so a generated `obj/` tree or a
    vendored dependency cannot outvote the project a human would name. ``skip`` names further
    directories (lower-case) to leave out. ``shared`` is a loop's one git listing
    (:class:`SharedIgnoreRule`); without it the walk asks git itself.
    """
    total = 0
    walk = walk_repo(directory) if shared is None else walk_repo(directory, ignored=shared.for_dir(directory))
    for _here, dirnames, filenames in walk:
        dirnames[:] = [d for d in dirnames if d.lower() not in _NOT_OURS and d.lower() not in skip]
        total += sum(1 for f in filenames if Path(f).suffix.lower() in (suffixes or _SOURCE_SUFFIXES))
    return total


#: What counts as source when weighing one project against another, **per language**. Counting
#: the union was wrong in the direction that matters: an ASP.NET app's `wwwroot/lib/` holds
#: vendored jQuery and Bootstrap, so a ten-file web project with 1,200 vendored `.js` beat an
#: eighty-file API client on "most source". A project is weighed by the language being resolved.
#: The same table decides what `--layout auto` counts as existing code before it will scaffold,
#: so a family is the whole of what a project in that language compiles — C#'s `.razor` pages as
#: well as its `.cs` — and nothing it merely runs: a Kotlin `build.gradle.kts` is a build script,
#: and a TypeScript repository's `.js` is as likely tooling config as source.
SOURCE_SUFFIXES_BY_LANGUAGE: dict[str, frozenset[str]] = {
    "python": frozenset({".py"}),
    "csharp": frozenset({".cs", ".razor", ".cshtml"}),
    "java": frozenset({".java"}),
    "kotlin": frozenset({".kt"}),
    "typescript": frozenset({".ts", ".tsx"}),
    "go": frozenset({".go"}),
    "rust": frozenset({".rs"}),
    "c": frozenset({".c", ".h"}),
    "cpp": frozenset({".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx"}),
    "perl": frozenset({".pl", ".pm"}),
    "php": frozenset({".php"}),
    "ruby": frozenset({".rb"}),
}
#: The fallback when no language is named — only a direct `choose_project` call reaches it.
_SOURCE_SUFFIXES = frozenset(
    {".cs", ".razor", ".cshtml", ".java", ".kt", ".kts", ".ts", ".tsx", ".js", ".jsx", ".py", ".go"}
)


def _csproj_candidates(root: Path, prefer_paths: Sequence[str] = ()) -> list[Path]:
    """Every `.csproj` that could be this repository's own, in sorted order.

    `rglob` alone offered a vendored `third_party/Vendor.Lib` with 99 files against the
    repository's own five, and "most source" duly chose it — a run that would have opened a
    PR editing somebody else's .NET code. A project the ticket names is kept whatever
    directory it sits in.
    """
    return _build_file_candidates(root, lambda f: f.endswith(".csproj"), prefer_paths)


def _build_file_candidates(
    root: Path,
    is_build_file: Callable[[str], bool],
    prefer_paths: Sequence[str] = (),
    *,
    outermost: bool = False,
) -> list[Path]:
    """Every build file under ``root`` that could be this repository's own, in sorted order.

    Walked by the extractor's rules — ignored and vendored directories, and a nested checkout,
    are somebody else's — except that a directory the ticket names is kept wherever it sits.
    ``outermost`` stops below the first build file on each path: a `CMakeLists.txt` under
    `native/src/` is an `add_subdirectory` of `native/`, and `native/` is the project to build.
    """
    found: list[Path] = []
    for here, dirnames, filenames in walk_repo(root):
        dirnames[:] = [
            d for d in dirnames if d.lower() not in _NOT_OURS or _claimed(here / d, root, prefer_paths)
        ]
        hits = [here / f for f in filenames if is_build_file(f)]
        found.extend(hits)
        if outermost and hits:
            dirnames[:] = []
    return sorted(found)


def _nested_project(
    root: Path, build_files: frozenset[str], *, prefer_paths: Sequence[str], language: str
) -> tuple[str, str] | None:
    """``(project dir, why)`` for the project below ``root`` the work belongs to, or ``None``.

    Only asked when ``root`` itself holds none of ``build_files``. A monorepo keeps its web app
    in `frontend/package.json` and its service in `svc/go.mod`; looking only at the root saw no
    project at all, answered "new", and scaffolded a second one beside them. The directory is
    :func:`choose_project`'s answer, so a design naming `frontend/src/cart.ts` picks `frontend/`.
    ``project dir`` is repo-relative and `/`-separated.
    """
    if any((root / name).is_file() for name in build_files):
        return None
    candidates = [
        found
        for found in _build_file_candidates(root, lambda f: f in build_files, prefer_paths, outermost=True)
        if found.parent != root
    ]
    # One vote per directory: `native/` holding both a `CMakeLists.txt` and a `Makefile` is one
    # project, not two that could tie.
    by_dir = sorted({found.parent for found in candidates})
    why: list[str] = []
    chosen = choose_project(by_dir, prefer_paths=prefer_paths, root=root, why=why, language=language)
    if chosen is None:
        return None
    return chosen.relative_to(root).as_posix(), why[0] if why else ""


def _under(project: str, rel: str) -> str:
    """``rel`` (relative to a nested ``project``) as a repo-relative path."""
    if not project:
        return rel
    return project if rel in ("", ".") else f"{project}/{rel}"


def detect_csharp_layout(
    root: Path,
    *,
    prefer_paths: Sequence[str] = (),
    why: list[str] | None = None,
    project: str = "",
) -> tuple[str, str, str] | None:
    """If the repo is a recognizable .NET project, return ``(project, source_dir,
    tests_dir)``. ``source_dir`` is the chosen project's directory. Tests go to a
    sibling ``<Project>.Tests`` project when one exists, else a derived one.

    Which project, when there are several, is :func:`choose_project`'s answer — the one holding
    the files ``prefer_paths`` names, else the one with the most source. It used to be whichever
    sorted first, which is how NSS-1239 built into `ApiClient` against a plan naming only
    `WebApp/` files.
    """
    csprojs = _csproj_candidates(root, prefer_paths)
    if not csprojs:
        return None
    # An explicit project name settles it outright. Until this existed there was no lever at
    # all: `--package-name` renamed the layout without retargeting it, so an operator who knew
    # the inference was wrong had no way to say so.
    if project:
        named = next((p for p in csprojs if p.stem.lower() == project.lower()), None)
        if named is not None:
            if why is not None:
                why.append("named explicitly")
            return _csharp_from(named, csprojs, root)
    production = [p for p in csprojs if not p.stem.lower().endswith(("test", "tests"))]
    src_proj = (
        choose_project(
            production or csprojs[:1], prefer_paths=prefer_paths, root=root, why=why, language="csharp"
        )
        or csprojs[0]
    )
    return _csharp_from(src_proj, csprojs, root)


def _csharp_from(src_proj: Path, csprojs: Sequence[Path], root: Path) -> tuple[str, str, str]:
    """``(project, source_dir, tests_dir)`` once the source project is settled.

    The test project has to belong to *this* source project. Taking the first `*Tests.csproj`
    in the repository was harmless while both followed the same inference, and became a real
    mismatch once a project could be named explicitly: retargeting the source silently kept
    another project's suite, and the codegen prompt then told the model to write tests into it.
    """
    project = src_proj.stem
    source_dir = src_proj.parent.relative_to(root).as_posix()
    tests = [p for p in csprojs if p.stem.lower().endswith(("test", "tests"))]
    production = {p.stem.lower() for p in csprojs if p not in tests}
    # `<Project>.Tests` is this project's suite. Otherwise a suite named after *another*
    # project belongs to that one — `WebApp.Tests` is not `ApiClient`'s — and what remains is
    # the repository's own single suite, which is how a solution with one `UnitTests` project
    # is meant to work. Anything more ambiguous derives a name rather than borrowing a suite.
    unclaimed = [
        p
        for p in tests
        if not any(p.stem.lower().startswith(other) for other in production if other != project.lower())
    ]
    test_proj = next(
        (p for p in tests if p.stem.lower().startswith(project.lower())),
        unclaimed[0] if len(unclaimed) == 1 else None,
    )
    tests_dir = (
        test_proj.parent.relative_to(root).as_posix() if test_proj is not None else _csharp_dirs(project)[1]
    )
    return project, source_dir, tests_dir


def _resolve_csharp_layout(
    root: Path, *, mode: str, package_name: str | None, repo: str | None, prefer_paths: Sequence[str] = ()
) -> TargetLayout:
    why: list[str] = []
    existing = detect_csharp_layout(root, prefer_paths=prefer_paths, why=why, project=package_name or "")
    derived = package_name or derive_csharp_namespace(repo or str(root))
    # The name may be an operator's `--package-name` with a `-` in it; the namespace may not.
    derived_ns = derived if is_namespace(derived) else derive_csharp_namespace(derived)
    if mode == "existing" or (mode == "auto" and existing is not None):
        if existing is not None:
            pkg, source_dir, tests_dir = existing
            namespace, test_namespace, note, file_scoped = _csharp_namespaces(
                root, pkg, source_dir, tests_dir, override=package_name or ""
            )
            return TargetLayout(
                package_name=package_name or pkg,
                source_dir=source_dir,
                tests_dir=tests_dir,
                src_layout=source_dir.startswith("src"),
                mode="existing",
                language="csharp",
                build_tool="dotnet",
                chosen_reason=why[0] if why else "",
                namespace=namespace,
                test_namespace=test_namespace,
                namespace_note=note,
                file_scoped_namespace=file_scoped,
            )
        src, tst = _csharp_dirs(derived)
        return TargetLayout(
            derived,
            src,
            tst,
            True,
            "existing",
            language="csharp",
            build_tool="dotnet",
            namespace=derived_ns,
            test_namespace=f"{derived_ns}.Tests",
        )
    src, tst = _csharp_dirs(derived)
    return TargetLayout(
        derived,
        src,
        tst,
        True,
        "new",
        language="csharp",
        build_tool="dotnet",
        namespace=derived_ns,
        test_namespace=f"{derived_ns}.Tests",
    )


def _csharp_namespaces(
    root: Path, project: str, source_dir: str, tests_dir: str, *, override: str = ""
) -> tuple[str, str, str, bool | None]:
    """``(namespace, test_namespace, note, file_scoped)`` for an existing .NET project.

    Read from the project, never from its file name (see ``csharp_names``). An operator's
    ``--package-name`` that is a legal namespace and does not name a project is taken as the
    namespace, which is what the flag meant before it could retarget the project.
    """
    source = project_namespace(root / source_dir / f"{project}.csproj", root)
    namespace, note = source.root, f"from {source.source}"
    if override and override.lower() != project.lower() and is_namespace(override):
        namespace, note = override, "from --package-name"
    if source.example:
        note += f"; {source.example}"
    test_projects = sorted((root / tests_dir).glob("*.csproj")) if tests_dir else []
    test_namespace = (
        project_namespace(test_projects[0], root).root if len(test_projects) == 1 else f"{namespace}.Tests"
    )
    return namespace, test_namespace, note, source.file_scoped


_NATIVE_BUILD_FILES = frozenset({"CMakeLists.txt", "meson.build", "Makefile", "makefile"})


def _detect_c_build_tool(root: Path) -> str:
    if (root / "CMakeLists.txt").is_file():
        return "cmake"
    if (root / "meson.build").is_file():
        return "meson"
    if (root / "Makefile").is_file() or (root / "makefile").is_file():
        return "make"
    return ""


# Source globs that mark a directory as a native (C / C++) source dir.
_C_SRC_GLOBS = ("*.c",)
_CPP_SRC_GLOBS = ("*.cpp", "*.cc", "*.cxx")


def _detect_native_layout(root: Path, src_globs: tuple[str, ...]) -> tuple[str, str, str] | None:
    """Shared C/C++ layout detection: a recognizable CMake/Meson/Make project →
    ``(package, source_dir, tests_dir)``. ``source_dir`` is ``src`` when it holds
    matching source files, else the repo root."""
    if _detect_c_build_tool(root) == "":
        return None
    package = _read_cmake_project_name(root) or derive_package_name(str(root))
    src = root / "src"
    source_dir = "src" if src.is_dir() and any(src.glob(g) for g in src_globs) else "."
    tests_dir = "tests" if (root / "tests").is_dir() else source_dir
    return package, source_dir, tests_dir


def detect_c_layout(root: Path) -> tuple[str, str, str] | None:
    """``(package, source_dir, tests_dir)`` for a recognizable C (CMake/Meson/Make) repo."""
    return _detect_native_layout(root, _C_SRC_GLOBS)


def detect_cpp_layout(root: Path) -> tuple[str, str, str] | None:
    """``(package, source_dir, tests_dir)`` for a recognizable C++ (CMake/Meson) repo."""
    return _detect_native_layout(root, _CPP_SRC_GLOBS)


def _read_cmake_project_name(root: Path) -> str | None:
    cmake = root / "CMakeLists.txt"
    if not cmake.is_file():
        return None
    m = re.search(r"project\s*\(\s*([A-Za-z_][\w-]*)", cmake.read_text(encoding="utf-8", errors="replace"))
    return m.group(1) if m else None


def _resolve_native_layout(
    root: Path,
    *,
    mode: str,
    package_name: str | None,
    repo: str | None,
    language: str,
    detect: Callable[[Path], tuple[str, str, str] | None],
    prefer_paths: Sequence[str] = (),
) -> TargetLayout:
    project, why = "", ""
    existing = detect(root)
    if existing is None and mode != "new":
        nested = _nested_project(root, _NATIVE_BUILD_FILES, prefer_paths=prefer_paths, language=language)
        if nested is not None:
            project, why = nested
            existing = detect(root / project)
    derived = package_name or derive_package_name(repo or str(root))
    build_tool = _detect_c_build_tool(root / project) or "cmake"
    if mode == "existing" or (mode == "auto" and existing is not None):
        if existing is not None:
            pkg, source_dir, tests_dir = existing
            return TargetLayout(
                package_name=package_name or pkg,
                source_dir=_under(project, source_dir),
                tests_dir=_under(project, tests_dir),
                src_layout=source_dir.startswith("src"),
                mode="existing",
                language=language,
                build_tool=build_tool,
                chosen_reason=why,
                project_dir=project,
            )
        return TargetLayout(
            derived, "src", "tests", True, "existing", language=language, build_tool=build_tool
        )
    return TargetLayout(derived, "src", "tests", True, "new", language=language, build_tool="cmake")


def _resolve_c_layout(
    root: Path, *, mode: str, package_name: str | None, repo: str | None, prefer_paths: Sequence[str] = ()
) -> TargetLayout:
    return _resolve_native_layout(
        root,
        mode=mode,
        package_name=package_name,
        repo=repo,
        language="c",
        detect=detect_c_layout,
        prefer_paths=prefer_paths,
    )


def detect_sql_layout(root: Path) -> bool:
    """True if the repo already has a migrations directory holding ``.sql`` files."""
    for name in ("migrations", "migration", "db/migrate", "db/migrations"):
        d = root / name
        if d.is_dir() and any(d.glob("*.sql")):
            return True
    return False


def _resolve_sql_layout(
    root: Path, *, mode: str, package_name: str | None, repo: str | None, prefer_paths: Sequence[str] = ()
) -> TargetLayout:
    """SQL greenfield/brownfield layout: ordered DDL under ``migrations/``.

    There is no source/test split — generated migrations *are* the artifact, and
    "tests" run by applying them to an ephemeral database. ``build_tool`` carries
    the SQL **dialect** (default ``postgres``), which threads into the SQL test
    environment/runner (transpiled to SQLite on apply)."""
    derived = package_name or derive_package_name(repo or str(root))
    dialect = "postgres"
    existing = detect_sql_layout(root)
    mode_out = "existing" if (mode == "existing" or (mode == "auto" and existing)) else "new"
    return TargetLayout(
        package_name=derived,
        source_dir="migrations",
        tests_dir="migrations",
        src_layout=True,
        mode=mode_out,
        language="sql",
        build_tool=dialect,
    )


def _resolve_cpp_layout(
    root: Path, *, mode: str, package_name: str | None, repo: str | None, prefer_paths: Sequence[str] = ()
) -> TargetLayout:
    return _resolve_native_layout(
        root,
        mode=mode,
        package_name=package_name,
        repo=repo,
        language="cpp",
        detect=detect_cpp_layout,
        prefer_paths=prefer_paths,
    )


def derive_go_module(name: str) -> str:
    """Repo name → a valid Go module path that is also a valid package identifier.

    ``Example-Service.`` → ``exampleservice``. A single lowercase word doubles as the
    greenfield ``go.mod`` module path and the ``package`` clause; guarded against empty,
    digit-leading, and reserved-keyword results."""
    base = name.rstrip("/").rsplit("/", 1)[-1]
    if base.endswith(".git"):
        base = base[: -len(".git")]
    slug = re.sub(r"[^0-9a-z]+", "", base.lower())
    if not slug:
        slug = _FALLBACK_PACKAGE
    if slug[0].isdigit():
        slug = f"pkg{slug}"
    if slug in _GO_KEYWORDS:
        slug = f"{slug}pkg"
    return slug


def _read_go_module(root: Path) -> str | None:
    """The module path from ``go.mod``'s ``module`` directive, if present."""
    gomod = root / "go.mod"
    if not gomod.is_file():
        return None
    m = re.search(r"^\s*module\s+(\S+)", gomod.read_text(encoding="utf-8", errors="replace"), re.M)
    return m.group(1) if m else None


# Path segments whose packages are never a good brownfield placement target (example /
# demo apps, fixtures). ``main`` packages are filtered separately (by package clause).
_GO_SKIP_DIR_SEGMENTS = frozenset({"demo", "example", "examples", "testdata", "vendor"})


def _go_package_of_dir(d: Path) -> str:
    """The ``package`` clause of a directory's first non-test ``.go`` file (``""`` if none)."""
    for f in sorted(d.glob("*.go")):
        if f.name.endswith("_test.go"):
            continue
        m = re.search(r"^\s*package\s+(\w+)", f.read_text(encoding="utf-8", errors="replace"), re.M)
        if m:
            return m.group(1)
    return ""


def _nearest_go_module_dir(start: Path, root: Path) -> Path | None:
    """The nearest ancestor of ``start`` (inclusive, within ``root``) holding a ``go.mod``."""
    d = start
    while True:
        if (d / "go.mod").is_file():
            return d
        if d == root:
            return None
        d = d.parent
        if d != root and root not in d.parents:
            return None


def _pick_go_source_dir(root: Path) -> tuple[str, str] | None:
    """Pick a brownfield placement: ``(source_dir, package_clause)`` for a **library**
    package (not ``package main``), preferring one in the repo-**root** module so the
    generated code lands where ``go build``/``go test`` on that module actually reaches it
    (a ``main`` / ``demo`` / nested-module dir is what produced 4.4's false green). Skips
    demo/example/testdata trees. Deterministic: root-module first, then shallowest, then path."""
    root_mod = root if (root / "go.mod").is_file() else None
    best_key: tuple[int, int, str] | None = None
    best: tuple[str, str] | None = None
    for here, _dirnames, files in walk_repo(root):
        rel = here.relative_to(root)
        if any(seg in _GO_SKIP_DIR_SEGMENTS for seg in rel.parts):
            continue
        if not any(f.endswith(".go") and not f.endswith("_test.go") for f in files):
            continue
        pkg = _go_package_of_dir(here)
        if not pkg or pkg == "main":
            continue
        in_root = _nearest_go_module_dir(here, root) == root_mod
        key = (0 if in_root else 1, len(rel.parts), rel.as_posix())
        if best_key is None or key < best_key:
            best_key = key
            best = (rel.as_posix() if rel.parts else ".", pkg)
    return best


def detect_go_layout(root: Path) -> tuple[str, str, str] | None:
    """``(package_clause, source_dir, tests_dir)`` for a recognizable Go module (has
    ``go.mod``). ``package_clause`` is the **existing** ``package`` name of the chosen
    placement dir (so brownfield codegen matches it, not the module's last path element —
    the 4.4 package-conflict bug). Go tests are co-located, so ``tests_dir == source_dir``."""
    if not (root / "go.mod").is_file():
        return None
    picked = _pick_go_source_dir(root)
    if picked is not None:
        source_dir, pkg = picked
        return pkg, source_dir, source_dir
    # go.mod but only main packages / no lib package: default to the module root.
    root_pkg = (
        _go_package_of_dir(root) or (_read_go_module(root) or derive_go_module(str(root))).rsplit("/", 1)[-1]
    )
    return root_pkg, ".", "."


def _resolve_go_layout(
    root: Path, *, mode: str, package_name: str | None, repo: str | None, prefer_paths: Sequence[str] = ()
) -> TargetLayout:
    """Go layout. Greenfield = a single package at the module root (``go.mod`` + `.go`
    files beside it), the simplest module ``go build ./...`` / ``go test ./...`` accept.
    Brownfield = a library package in the root module, using that dir's existing ``package``
    clause. Co-located tests → ``tests_dir == source_dir``. ``build_tool`` is ``go``.
    With no root ``go.mod``, the module below it the design points at (:func:`_nested_project`)."""
    project, why = "", ""
    existing = detect_go_layout(root)
    if existing is None and mode != "new":
        nested = _nested_project(root, frozenset({"go.mod"}), prefer_paths=prefer_paths, language="go")
        if nested is not None:
            project, why = nested
            existing = detect_go_layout(root / project)
    derived = package_name or derive_go_module(repo or str(root))
    if mode == "existing" or (mode == "auto" and existing is not None):
        if existing is not None:
            pkg_clause, source_dir, tests_dir = existing
            return TargetLayout(
                package_name=package_name or pkg_clause,
                source_dir=_under(project, source_dir),
                tests_dir=_under(project, tests_dir),
                src_layout=False,
                mode="existing",
                language="go",
                build_tool="go",
                chosen_reason=why,
                project_dir=project,
            )
        return TargetLayout(derived, ".", ".", False, "existing", language="go", build_tool="go")
    return TargetLayout(derived, ".", ".", False, "new", language="go", build_tool="go")


def _resolve_rust_layout(
    root: Path,
    *,
    mode: str,
    package_name: str | None,
    repo: str | None,
    prefer_paths: Sequence[str] = (),
) -> TargetLayout:
    from orchestrator.sdlc.rust_codegen import resolve_rust_layout

    return resolve_rust_layout(
        root, mode=mode, package_name=package_name, repo=repo, prefer_paths=prefer_paths
    )


def detect_php_layout(root: Path) -> tuple[str, str, str] | None:
    """Composer, PHPUnit config, or loose PHP source marks an existing project."""
    from orchestrator.sdlc.php import php_files, read_composer, read_phpunit_config, safe_relative

    manifest = read_composer(root)
    config = read_phpunit_config(root)
    if manifest is None and config.path is None and next(php_files(root), None) is None:
        return None
    package, source = "", "."
    if manifest is not None:
        autoload = manifest.get("autoload", {})
        psr4 = autoload.get("psr-4", {}) if isinstance(autoload, dict) else {}
        if isinstance(psr4, dict) and psr4:
            namespace, directory = next(iter(psr4.items()))
            if isinstance(directory, list):
                directory = directory[0] if directory else "."
            if isinstance(directory, str):
                source = safe_relative(root, directory)
                package = namespace.rstrip("\\")
    return package, source, config.tests_dir


def _resolve_php_layout(
    root: Path, *, mode: str, package_name: str | None, repo: str | None, prefer_paths: Sequence[str] = ()
) -> TargetLayout:
    from orchestrator.sdlc.php import read_phpunit_config

    existing = detect_php_layout(root)
    if mode == "existing" or (mode == "auto" and existing is not None):
        package, source, tests = existing or ("", ".", "tests")
        config = read_phpunit_config(root)
        return TargetLayout(
            package_name=package_name or package,
            source_dir=source,
            tests_dir=tests,
            src_layout=source.startswith("src"),
            mode="existing",
            language="php",
            build_tool="composer" if (root / "composer.json").is_file() else "phar",
            test_suffix=config.suffix,
            test_bootstrap=config.bootstrap,
        )
    return TargetLayout(
        package_name or "App",
        "src",
        "tests",
        True,
        "new",
        language="php",
        build_tool="composer",
        test_bootstrap="vendor/autoload.php",
    )


#: Where a lone file is documentation, not a project: a snippet under `docs/` or a sample under
#: `examples/` must not stop `--layout auto` from scaffolding into an otherwise empty repository.
#: `_NOT_OURS` already leaves `examples/` and `samples/` out of every count; these are added for
#: this count only. Test directories still count — tests are code a new scaffold would orphan.
SAMPLE_DIRS = frozenset({"docs", "doc", "examples", "samples"})

#: What `--layout auto` looked for and did not find, per language, for the message that refuses
#: to scaffold beside existing code. Every language it applies to is here; SQL is not, because
#: its scaffold writes only `migrations/README.md` and a `.gitignore` — nothing a repository
#: could be built by instead of its own files.
LOOKED_FOR: dict[str, str] = {
    "python": "no Python package or module layout it recognises",
    "csharp": "no `.csproj`",
    "java": "no `src/main/java` source tree (the Maven/Gradle layout)",
    "kotlin": "no `src/main/kotlin` source tree (the Gradle layout)",
    "typescript": "no `package.json`",
    "go": "no `go.mod`",
    "rust": "no `Cargo.toml`",
    "c": "no `CMakeLists.txt`, `meson.build` or `Makefile`",
    "cpp": "no `CMakeLists.txt`, `meson.build` or `Makefile`",
    # Loose Perl and PHP source already resolves `existing`, so these two are reached only if a
    # resolver stops recognising it — and then they stop too, rather than scaffold beside it.
    "perl": "no Perl distribution it recognises",
    "php": "no PHP project it recognises",
    "ruby": "no Ruby project (a `Gemfile`, a `*.gemspec` or a `lib/` tree)",
}


def existing_source_count(root: Path, language: str) -> int:
    """How many of ``language``'s source files the repository already holds.

    The whole suffix family (:data:`SOURCE_SUFFIXES_BY_LANGUAGE`), by the extractor's rules,
    leaving out :data:`SAMPLE_DIRS`. Zero for a language with no family.
    """
    suffixes = SOURCE_SUFFIXES_BY_LANGUAGE.get(language)
    if not suffixes:
        return 0
    return _source_file_count(root, suffixes, skip=SAMPLE_DIRS)


def auto_layout_refusal(language: str, count: int, source_dir: str) -> str:
    """Why `--layout auto` will not scaffold here, and the two ways on — one wording for the
    Build that stops and the plan that warns it will."""
    kinds = " ".join(sorted(SOURCE_SUFFIXES_BY_LANGUAGE.get(language, ())))
    return (
        f"--layout auto found {LOOKED_FOR.get(language, 'no project')} for {language} in this "
        f"repository, which already holds {count} source file(s) ({kinds}) — it will not scaffold "
        f"a new '{source_dir}/' beside them. Point the run at the existing code with --layout "
        "existing (and --package-name for the package), or pass --layout new to scaffold anyway."
    )


def is_effectively_empty(root: Path) -> bool:
    """True when the worktree holds no source the model could extend (a fresh
    clone of an empty repo is just ``.git`` + maybe a README/LICENSE). Used to
    warn when ``new`` scaffolds into a repo that already has loose files."""
    for child in root.iterdir():
        if child.name.startswith(".") or child.name in DEFAULT_IGNORE_DIRS:
            continue
        if child.is_file() and child.suffix.lower() in {".md", ".rst", ".txt"}:
            continue  # README / LICENSE / docs text don't count as source
        return False
    return True


def resolve_layout(
    root: Path | str,
    *,
    mode: str = "auto",
    package_name: str | None = None,
    repo: str | None = None,
    src_layout: bool = True,
    language: str = "python",
    prefer_paths: Sequence[str] = (),
) -> TargetLayout:
    """Resolve the target layout for a worktree.

    ``mode`` ∈ {``auto``, ``new``, ``existing``}. ``language`` ∈ {``python``,
    ``java``, ``typescript``, ``csharp``} selects the layout convention (Python
    ``src/<pkg>``; Java ``src/main/java/<pkg path>`` + Maven/Gradle; TypeScript
    ``src/`` with co-located ``*.test.ts`` + npm/yarn/pnpm; C# ``src/<Project>`` +
    ``tests/<Project>.Tests`` xUnit project, built with ``dotnet``).
    ``package_name`` overrides the
    derived name; ``repo`` (clone URL) seeds derivation. ``prefer_paths`` are the files the
    ticket's design names, repo-relative: where a repository holds several projects of the same
    language, the one containing them is the target (see :func:`choose_project`). Deterministic; the caller
    scaffolds when ``mode == "new"``.
    """
    from orchestrator.sdlc.toolchains import get_toolchain

    return cast(
        TargetLayout,
        get_toolchain(language).layout(
            Path(root),
            mode=mode,
            package_name=package_name,
            repo=repo,
            src_layout=src_layout,
            # Every resolver accepts this; three use it. `Toolchain.layout` is
            # `Callable[..., TargetLayout]`, so a resolver that did not accept it would raise
            # TypeError at run time and no type checker would have said so — which is why §6.1
            # of the track plan lists all eleven.
            prefer_paths=prefer_paths,
        ),
    )


def _resolve_python_layout(
    root_path: Path,
    *,
    mode: str,
    package_name: str | None,
    repo: str | None,
    src_layout: bool = True,
    prefer_paths: Sequence[str] = (),
) -> TargetLayout:
    derived = package_name or derive_package_name(repo or str(root_path))
    # A SAM repository is recognised before a package: its functions rarely are packages, and
    # when one is, which function the ticket is about is the question — not which sorts first.
    if mode != "new" and not package_name:
        sam = _sam_layout(root_path, prefer_paths)
        if sam is not None:
            return sam
    existing = detect_existing_package(root_path)
    # A repository of top-level modules (`app.py`, `utils.py`, no package) is followed, not
    # given a new `src/<pkg>/` beside it.
    if mode == "auto" and existing is None and not package_name and _top_level_modules(root_path):
        return TargetLayout(
            "", ".", "tests", False, "existing", chosen_reason="top-level modules, no package"
        )

    if mode == "existing" or (mode == "auto" and existing is not None):
        if existing is not None:
            pkg, source_dir = existing
            return TargetLayout(
                package_name=package_name or pkg,
                source_dir=source_dir,
                tests_dir="tests",
                src_layout=source_dir.startswith("src/"),
                mode="existing",
            )
        # mode=existing but nothing recognizable: best-effort defaults, no scaffold.
        source_dir = f"src/{derived}" if src_layout else derived
        return TargetLayout(derived, source_dir, "tests", src_layout, "existing")

    # mode == "new", or auto with no existing package → scaffold a fresh structure.
    source_dir = f"src/{derived}" if src_layout else derived
    return TargetLayout(derived, source_dir, "tests", src_layout, "new")


#: Python files at a repository's root that are tooling, not the code a ticket changes.
_ROOT_TOOLING = frozenset({"setup.py", "conftest.py", "noxfile.py", "tasks.py", "manage.py", "fabfile.py"})


def _top_level_modules(root: Path) -> list[str]:
    """``.py`` files at the root that are the project's own modules (sorted)."""
    return sorted(
        p.name for p in root.glob("*.py") if p.name not in _ROOT_TOOLING and not p.name.startswith("test_")
    )


def _sam_layout(root: Path, prefer_paths: Sequence[str]) -> TargetLayout | None:
    """The Lambda function a ticket belongs in, for an AWS SAM repository (see ``sdlc/sam``).

    The function holding a file the design names, else the one with the most Python — never
    whichever sorts first.
    """
    from orchestrator.sdlc.sam import function_dirs

    dirs = function_dirs(root)
    if not dirs:
        return None
    named = [d for d in dirs if any(p == d or p.startswith(f"{d}/") for p in prefer_paths)]
    if named:
        chosen, why = named[0], "holds a file the design names"
    else:
        shared = SharedIgnoreRule(root)  # one git listing for every function (B150)
        counts = {
            d: sum(1 for _ in repo_files(root / d, "*.py", ignored=shared.for_dir(root / d))) for d in dirs
        }
        chosen = sorted(dirs, key=lambda d: (-counts[d], d))[0]
        why = f"most Python ({counts[chosen]} file(s))"
    base = chosen.removeprefix("src/")
    dotted = base.replace("/", ".")
    package = dotted if all(seg.isidentifier() for seg in dotted.split(".")) else ""
    tests = "tests" if (root / "tests").is_dir() or not (root / "test").is_dir() else "test"
    return TargetLayout(
        package,
        chosen,
        tests,
        chosen.startswith("src/"),
        "existing",
        chosen_reason=f"AWS SAM function {chosen}/ — {why}; {len(dirs)} in template",
        framework="aws-sam",
    )


__all__ = [
    "LOOKED_FOR",
    "SAMPLE_DIRS",
    "SOURCE_SUFFIXES_BY_LANGUAGE",
    "TargetLayout",
    "auto_layout_refusal",
    "derive_csharp_namespace",
    "derive_go_module",
    "derive_java_package",
    "derive_npm_package",
    "derive_package_name",
    "detect_c_layout",
    "detect_cpp_layout",
    "detect_csharp_layout",
    "detect_existing_package",
    "detect_go_layout",
    "detect_php_layout",
    "detect_ruby_layout",
    "detect_java_layout",
    "detect_typescript_layout",
    "existing_source_count",
    "is_effectively_empty",
    "resolve_layout",
]


def detect_perl_layout(root: Path, package_name: str | None = None) -> tuple[str, str, str] | None:
    from orchestrator.sdlc.perl import distributions, package_in, perl_files

    candidates = distributions(root)
    if any((dist / "lib").is_symlink() for dist in candidates):
        raise ValueError("Perl lib/ roots must not be symlinks; select a distribution with a real lib/ tree.")
    matches = [
        (dist, file, package_in(file)) for dist in candidates for file in perl_files(dist / "lib", (".pm",))
    ]
    if package_name:
        selected = [
            m for m in matches if m[2] == package_name or (m[2] or "").startswith(package_name + "::")
        ]
        if selected:
            matches = selected
            candidates = sorted({m[0] for m in selected})
    if len(candidates) > 1:
        raise ValueError("Several Perl distributions found; select the existing package with --package-name.")
    if not candidates:
        return None
    dist = candidates[0]
    named = [(file, name) for owner, file, name in matches if owner == dist and name]
    name = str(min(named, key=lambda item: (len(item[0].parts), str(item[0])))[1]) if named else "App"
    return name, (dist / "lib").relative_to(root).as_posix(), (dist / "t").relative_to(root).as_posix()


def _resolve_perl_layout(
    root: Path, *, mode: str, package_name: str | None, repo: str | None, prefer_paths: Sequence[str] = ()
) -> TargetLayout:
    from orchestrator.sdlc.perl import package_name as validate_name

    if package_name:
        validate_name(package_name)
    existing = detect_perl_layout(root, package_name) if mode != "new" else None
    if mode == "existing" and existing is None:
        raise ValueError(
            "No Perl distribution found: expected lib/ or a cpanfile/Makefile.PL/Build.PL/dist.ini marker."
        )
    if existing is not None:
        name, source, tests = existing
        return TargetLayout(package_name or name, source, tests, False, "existing", language="perl")
    derived = "::".join(
        part.capitalize() for part in derive_package_name(repo or str(root)).split("_") if part
    )
    return TargetLayout(validate_name(package_name or derived), "lib", "t", False, "new", language="perl")


def detect_ruby_layout(root: Path, package_name: str | None = None) -> TargetLayout | None:
    """An existing Ruby project at ``root`` (D8): its entry constant, framework and loading style.

    A Rails application never reaches this: :func:`_resolve_ruby_layout` refuses it first, with
    the reason (D2, B213), in every mode.
    """
    from orchestrator.sdlc import ruby

    if not ruby.is_project(root):
        return None
    if (root / "lib").is_symlink():
        raise ValueError("Ruby lib/ must not be a symlink; select a project with a real lib/ tree.")
    framework = ruby.test_framework(root)
    name = package_name or ruby.top_constant(root) or ""
    if not name:
        names = [
            declared
            for file in ruby.ruby_files(root / "lib")
            for declared in ruby.declared_constants(file.read_text(encoding="utf-8", errors="replace"))[:1]
        ]
        name = min(names, key=lambda n: (n.count("::"), n)) if names else ""
    if not name:
        return None
    return TargetLayout(
        ruby.constant_name(name),
        "lib",
        ruby.tests_dir(framework),
        False,
        "existing",
        language="ruby",
        test_library=framework,
        framework=ruby.loading_style(root),
    )


def _resolve_ruby_layout(
    root: Path, *, mode: str, package_name: str | None, repo: str | None, prefer_paths: Sequence[str] = ()
) -> TargetLayout:
    from orchestrator.sdlc.ruby import RAILS_REFUSAL, constant_name, is_rails_app

    # B213: before anything is detected or scaffolded. Detection would otherwise report a typical
    # app (no lib/<name>.rb) as "no Ruby project found", or `new`/`auto` would write a skeleton
    # into it and only then reach the per-repository refusal.
    if is_rails_app(root):
        raise ValueError(RAILS_REFUSAL)
    if package_name:
        constant_name(package_name)
    existing = detect_ruby_layout(root, package_name) if mode != "new" else None
    if mode == "existing" and existing is None:
        raise ValueError(
            "No Ruby project found: expected a Gemfile, a *.gemspec or a lib/ tree declaring a module."
        )
    if existing is not None:
        return existing
    derived = "".join(part.capitalize() for part in derive_package_name(repo or str(root)).split("_") if part)
    return TargetLayout(
        constant_name(package_name or derived),
        "lib",
        "test",
        False,
        "new",
        language="ruby",
        test_library="minitest",
        framework="classic",
    )
