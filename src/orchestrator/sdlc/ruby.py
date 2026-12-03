"""Ruby project discovery, test targeting and bundle hygiene for codegen, without running build files.

Plain Ruby only (ruby-codegen D2): a Rails application's suite needs a database Spine never
provisions, so :func:`is_rails_app` is the refusal the environment and the runner share.

Three facts decide everything here, and each is read from the repository, never assumed:

* **the test framework** (D3) -- ``.rspec`` or a ``spec/*_spec.rb`` means RSpec, anything else
  Minitest, which ships with Ruby and so is the greenfield default;
* **the loading style** (D8) -- a gem whose *entry file* builds a ``Zeitwerk::Loader`` finds a
  constant by its path, so new code needs no ``require``; a classic gem needs one in that entry
  file. The entry file decides, not a mention anywhere in ``lib/``;
* **where the bundle lives** (D6) -- gems a ``Gemfile`` needs and the machine lacks are installed
  into ``<worktree>/vendor/bundle`` through ``BUNDLE_PATH`` in the child's environment (never a
  ``.bundle/config``), excluded from the diff through git's own ``info/exclude``, and a tracked
  ``Gemfile.lock`` that ``bundle`` rewrote is put back unless the change edits the ``Gemfile``.
  Every later ``bundle`` call finds the bundle by that directory existing, so an independent
  re-run in a fresh checkout behaves the same.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

from orchestrator.pkg.test_rule import is_test_path
from orchestrator.pkg.walk_rules import in_skipped_dir, walk_repo
from orchestrator.sdlc.process import ExecCapture, exec_capture

#: The oldest Ruby codegen accepts (D4): 3.0 is end-of-life, and the macOS system Ruby (2.6)
#: is the case this exists for -- refused by name rather than failing unexplained.
MIN_VERSION = (3, 1)

#: Ruby's own output and dependency trees, pruned on top of the graph's walk (which already
#: skips ``vendor/``): ``tmp/``, ``coverage/`` and ``pkg/`` (``rake build``) hold no source.
_PRUNED = frozenset({"vendor", "tmp", "coverage", "pkg", "log", "node_modules"})

_CONSTANT = re.compile(r"[A-Z]\w*(?:::[A-Z]\w*)*")
_DECLARATION = re.compile(r"^(?P<indent>[ \t]*)(?:module|class)\s+(?P<name>[A-Z]\w*(?:::[A-Z]\w*)*)", re.M)
_RSPEC_SUMMARY = re.compile(r"\b(\d+) examples?, \d+ failures?")
_MINITEST_SUMMARY = re.compile(r"\b(\d+) (?:runs|tests), \d+ assertions")
_VENDOR_EXCLUDE = "/vendor/bundle/"


def ruby_files(root: Path, suffixes: tuple[str, ...] = (".rb",)) -> Iterator[Path]:
    """The project's Ruby files, walked the way the graph walks, never through a link."""
    if root.is_symlink() or not root.is_dir():
        return
    for here, dirs, files in walk_repo(root):
        dirs[:] = sorted(d for d in dirs if d not in _PRUNED)
        for name in sorted(files):
            file = here / name
            if file.suffix in suffixes and not file.is_symlink():
                yield file


# ---- the interpreter (D4) -------------------------------------------------------------------------


def ruby_version(executable: str = "ruby") -> tuple[int, ...] | None:
    """The PATH Ruby's version, or ``None`` when there is no Ruby to ask."""
    found = shutil.which(executable)
    if found is None:
        return None
    try:
        done = subprocess.run(
            [found, "-e", "print RUBY_VERSION"], capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.fullmatch(r"(\d+)\.(\d+)(?:\.(\d+))?", done.stdout.strip())
    return tuple(int(part) for part in match.groups() if part is not None) if match else None


def version_error(executable: str = "ruby") -> str | None:
    """Why the PATH Ruby cannot run codegen, or ``None`` when it can."""
    floor = ".".join(map(str, MIN_VERSION))
    version = ruby_version(executable)
    if version is None:
        return f"Ruby codegen needs `ruby` >= {floor} on PATH (install it, then retry)."
    if version[:2] < MIN_VERSION:
        found = ".".join(map(str, version))
        return (
            f"Ruby codegen needs `ruby` >= {floor}; the `ruby` on PATH is {found}. Put a newer Ruby "
            "first on PATH (Homebrew, rbenv, asdf or mise all do this), then retry."
        )
    return None


# ---- names (D8) -----------------------------------------------------------------------------------


def constant_name(value: str) -> str:
    """``value`` when it is a Ruby constant path (``Admin::OrderRefund``), else ``ValueError``."""
    if not _CONSTANT.fullmatch(value):
        raise ValueError(f"Invalid Ruby constant name: {value!r}; use a name such as Shop::Cart")
    return value


def _underscore(segment: str) -> str:
    # Rails's `underscore` for the default inflector: `HTMLParser` → `html_parser`,
    # `OrderRefund` → `order_refund`, `Html5Parser` → `html5_parser`.
    segment = re.sub(r"([A-Z\d]+)([A-Z][a-z])", r"\1_\2", segment)
    segment = re.sub(r"([a-z\d])([A-Z])", r"\1_\2", segment)
    return segment.lower()


def module_path(constant: str) -> str:
    """The ``lib/``-relative path, without ``.rb``, that Zeitwerk expects ``constant`` in.

    The inverse of :func:`orchestrator.pkg.ruby_extractor.zeitwerk_constant` for every constant
    that camelizes back to itself (a test round-trips them); an acronym constant such as
    ``HTML::Parser`` maps to ``html/parser``, which is also where a classic gem keeps it.
    """
    return "/".join(_underscore(part) for part in constant.split("::"))


# ---- project facts --------------------------------------------------------------------------------


def gemspec(root: Path) -> Path | None:
    specs = sorted(p for p in root.glob("*.gemspec") if p.is_file() and not p.is_symlink())
    return specs[0] if specs else None


def entry_file(root: Path) -> Path | None:
    """The file ``require "<gem>"`` loads: ``lib/<gem name with - as />.rb``, then ``_``.

    Without a gemspec, the one ``.rb`` file at the top of ``lib/``, following a chain of single
    directories (``lib/acme/widgets.rb`` beside ``lib/acme/widgets/``).
    """
    lib = root / "lib"
    spec = gemspec(root)
    if spec is not None:
        name = spec.stem
        for rel in (name.replace("-", "/"), name.replace("-", "_"), name):
            candidate = lib / f"{rel}.rb"
            if candidate.is_file() and not candidate.is_symlink():
                return candidate
    here = lib
    while here.is_dir() and not here.is_symlink():
        # Down a single-directory chain (`lib/acme/` holding only `widgets.rb` + `widgets/`) to
        # the one file a `require` would name; two candidates at a level is no answer at all.
        files = sorted(p for p in here.glob("*.rb") if p.is_file() and not p.is_symlink())
        if len(files) == 1:
            return files[0]
        dirs = sorted(p for p in here.iterdir() if p.is_dir() and not p.is_symlink())
        if files or len(dirs) != 1:
            return None
        here = dirs[0]
    return None


def declared_constants(text: str) -> list[str]:
    """Every ``module``/``class`` a file declares, fully nested by indentation, in order."""
    stack: list[tuple[int, str]] = []
    found: list[str] = []
    for match in _DECLARATION.finditer(text):
        indent = len(match.group("indent").expandtabs(2))
        while stack and stack[-1][0] >= indent:
            stack.pop()
        name = "::".join([*(n for _, n in stack), match.group("name")])
        stack.append((indent, name))
        found.append(name)
    return found


def top_constant(root: Path) -> str | None:
    """The constant the entry file defines -- read from its declarations, not camelized.

    The declaration whose path matches the entry file's path wins (``HTML::Parser`` in
    ``lib/html/parser.rb``), so an acronym survives; otherwise the deepest of the first chain.
    """
    entry = entry_file(root)
    if entry is None:
        return None
    declared = declared_constants(entry.read_text(encoding="utf-8", errors="replace"))
    rel = entry.relative_to(root / "lib").with_suffix("").as_posix().lower()
    for name in declared:
        if module_path(name).replace("_", "") == rel.replace("_", "").replace("-", ""):
            return name
    chain = [n for n in declared if n.startswith(declared[0])] if declared else []
    return max(chain, key=lambda n: n.count("::")) if chain else None


def test_framework(root: Path) -> str:
    """``rspec`` or ``minitest`` (D3): brownfield follows the repository, greenfield is Minitest."""
    if (root / ".rspec").is_file():
        return "rspec"
    spec = root / "spec"
    if spec.is_dir() and next((f for f in ruby_files(spec) if f.name.endswith("_spec.rb")), None):
        return "rspec"
    return "minitest"


def loading_style(root: Path) -> str:
    """``zeitwerk`` when the entry file builds a Zeitwerk loader, else ``classic`` (D8)."""
    entry = entry_file(root)
    if entry is not None and "Zeitwerk::Loader" in entry.read_text(encoding="utf-8", errors="replace"):
        return "zeitwerk"
    return "classic"


def is_rails_app(root: Path) -> bool:
    """A Rails application -- refused (D2): its suite loads ``rails_helper`` and needs a database."""
    application = root / "config/application.rb"
    if application.is_file() and "Rails::Application" in application.read_text(
        encoding="utf-8", errors="replace"
    ):
        return True
    return (root / "spec/rails_helper.rb").is_file() and (root / "config/environment.rb").is_file()


def is_project(root: Path) -> bool:
    return (root / "Gemfile").is_file() or gemspec(root) is not None or (root / "lib").is_dir()


# ---- tests ----------------------------------------------------------------------------------------


def tests_dir(framework: str) -> str:
    return "spec" if framework == "rspec" else "test"


def test_files(root: Path, framework: str) -> list[Path]:
    """Every test file of the suite: ``*_spec.rb`` under ``spec/``; Minitest's names under ``test/``."""
    base = root / tests_dir(framework)
    if framework == "rspec":
        return [f for f in ruby_files(base) if f.name.endswith("_spec.rb")]
    return [
        f
        for f in ruby_files(base)
        if f.name != "test_helper.rb" and (f.name.startswith("test_") or f.name.endswith("_test.rb"))
    ]


def owning_tests(file: Path, root: Path, framework: str) -> list[Path]:
    """The tests that own ``file``: itself when it is one, else the first convention that exists.

    Three conventions, measured on real gems: the mirrored path (``lib/a/b.rb`` →
    ``spec/a/b_spec.rb``), a mirrored *directory* of tests (``spec/a/b/``), and the flattened
    name Minitest gems use (``lib/a/b.rb`` → ``test/test_a_b.rb``). None found → ``[]``, and the
    whole suite still runs.
    """
    rel = file.relative_to(root).as_posix()
    if is_test_path(rel):
        return [file]
    lib = root / "lib"
    if not file.is_relative_to(lib):
        return []
    inner = file.relative_to(lib).with_suffix("")
    base = root / tests_dir(framework)
    flat = "_".join(inner.parts)
    if framework == "rspec":
        names = [
            inner.parent / f"{inner.name}_spec.rb",
            Path(f"{inner.name}_spec.rb"),
            Path(f"{flat}_spec.rb"),
        ]
    else:
        names = [
            inner.parent / f"{inner.name}_test.rb",
            inner.parent / f"test_{inner.name}.rb",
            Path(f"test_{flat}.rb"),
            Path(f"{flat}_test.rb"),
            Path(f"test_{inner.name}.rb"),
            Path(f"{inner.name}_test.rb"),
        ]
    for name in names:
        candidate = base / name
        if candidate.is_file() and not candidate.is_symlink():
            return [candidate]
    directory = base / inner
    if directory.is_dir() and not directory.is_symlink():
        suite = test_files(root, framework)
        return [test for test in suite if test.is_relative_to(directory)]
    return []


def summary_count(output: str, framework: str) -> int | None:
    """How many examples/runs the last summary line reports; 0 for RSpec's "No examples found"."""
    if framework == "rspec" and "No examples found" in output:
        return 0
    pattern = _RSPEC_SUMMARY if framework == "rspec" else _MINITEST_SUMMARY
    counts = pattern.findall(output)
    return int(counts[-1]) if counts else None


async def changed_ruby_files(root: Path, *, capture: ExecCapture | None = None) -> list[Path]:
    """This change's ``.rb`` files, by git status, pruned the way :func:`ruby_files` prunes."""
    run_capture = capture or exec_capture
    rc, output = await run_capture(
        ("git", "status", "--porcelain=v1", "-z", "--untracked-files=all"), cwd=str(root), timeout=60
    )
    if rc:
        if (root / ".git").exists():
            raise RuntimeError(f"Cannot identify changed Ruby files: {output.strip()}")
        return list(ruby_files(root))
    records = iter(output.split("\0"))
    changed: set[Path] = set()
    for record in records:
        if not record:
            continue
        status, name = record[:2], record[3:]
        if "R" in status or "C" in status:
            next(records, None)
        file = root / name
        if file.suffix != ".rb" or not file.is_file() or file.is_symlink():
            continue
        if not file.resolve().is_relative_to(root.resolve()):
            raise ValueError(f"Ruby file escapes the repository: {name!r}")
        if in_skipped_dir(root, name) or not _PRUNED.isdisjoint(PurePosixPath(name).parts[:-1]):
            continue
        changed.add(file)
    return sorted(changed)


# ---- the bundle (D6, D7) --------------------------------------------------------------------------


def vendored_bundle(root: Path) -> Path:
    return root / "vendor" / "bundle"


def bundle_argv(root: Path, *argv: str) -> tuple[str, ...]:
    """``argv``, pointed at the worktree's own bundle when one was installed there.

    Through ``env`` rather than a ``.bundle/config``: the setting lives only in the child's
    environment, so nothing is written into the repository the PR is cut from.
    """
    bundle = vendored_bundle(root)
    if bundle.is_dir() and not bundle.is_symlink():
        return ("env", f"BUNDLE_PATH={bundle}", *argv)
    return tuple(argv)


def _git_out(root: Path, *args: str) -> tuple[int, str]:
    done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False)
    return done.returncode, done.stdout


def exclude_vendor_bundle(root: Path) -> None:
    """Keep the worktree's bundle out of ``git add -A`` without touching a tracked file.

    git's ``info/exclude`` is never part of a diff; a ``.gitignore`` edit would be.
    """
    rc, out = _git_out(root, "rev-parse", "--git-path", "info/exclude")
    if rc:
        return
    exclude = Path(out.strip())
    exclude = exclude if exclude.is_absolute() else root / exclude
    existing = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
    if _VENDOR_EXCLUDE in existing.splitlines():
        return
    exclude.parent.mkdir(parents=True, exist_ok=True)
    sep = "" if not existing or existing.endswith("\n") else "\n"
    exclude.write_text(existing + sep + _VENDOR_EXCLUDE + "\n", encoding="utf-8")


def restore_lockfile(root: Path) -> bool:
    """Put back a tracked ``Gemfile.lock`` that ``bundle`` rewrote; ``True`` when it did.

    Left alone when the change edits the ``Gemfile`` (a new gem needs its lock entry), when the
    lock is untracked (most gems ignore theirs), or when nothing changed it.
    """
    if _git_out(root, "ls-files", "--error-unmatch", "Gemfile.lock")[0]:
        return False
    if _git_out(root, "diff", "--quiet", "HEAD", "--", "Gemfile")[0]:
        return False
    if not _git_out(root, "diff", "--quiet", "HEAD", "--", "Gemfile.lock")[0]:
        return False
    return _git_out(root, "checkout", "HEAD", "--", "Gemfile.lock")[0] == 0


def rubocop_configured(root: Path) -> bool:
    """RuboCop runs only where the repository chose it (D7): a ``.rubocop.yml`` **and** the gem."""
    if not (root / ".rubocop.yml").is_file():
        return False
    for name in ("Gemfile", "Gemfile.lock", *(p.name for p in root.glob("Gemfile.*"))):
        path = root / name
        if path.is_file() and re.search(r"\brubocop\b", path.read_text(encoding="utf-8", errors="replace")):
            return True
    spec = gemspec(root)
    return spec is not None and "rubocop" in spec.read_text(encoding="utf-8", errors="replace")


__all__ = [
    "MIN_VERSION",
    "bundle_argv",
    "changed_ruby_files",
    "constant_name",
    "declared_constants",
    "entry_file",
    "exclude_vendor_bundle",
    "gemspec",
    "is_project",
    "is_rails_app",
    "loading_style",
    "module_path",
    "owning_tests",
    "restore_lockfile",
    "rubocop_configured",
    "ruby_files",
    "ruby_version",
    "summary_count",
    "test_files",
    "test_framework",
    "tests_dir",
    "top_constant",
    "version_error",
]
