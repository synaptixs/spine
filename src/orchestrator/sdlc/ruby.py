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

import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator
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
_RSPEC_SUMMARY = re.compile(r"\b(\d+) examples?, \d+ failures?(?:, (\d+) pending)?")
_MINITEST_SUMMARY = re.compile(
    r"\b(\d+) (?:runs|tests), \d+ assertions(?:, \d+ failures, \d+ errors, (\d+) skips)?"
)
_TEST_UNIT = re.compile(r"Test::Unit::TestCase|\brequire\s*\(?\s*[\"']test/unit[\"']")
_VENDOR_EXCLUDE = "/vendor/bundle/"
_LOCK_EXCLUDE = "/Gemfile.lock"
_RUN_EXCLUDES = "spine-exclude"  # in a run worktree's own git directory (B220)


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


#: Why a Rails application or engine is refused (D2, B218). One sentence for every place that
#: refuses it: layout resolution, which must refuse before it detects or scaffolds anything
#: (B213), the per-repository check, and the runner.
RAILS_REFUSAL = (
    "Ruby codegen supports plain Ruby only: this is a Rails application or engine, and its test "
    "suite boots Rails, which needs a database Spine does not provision. Rails support "
    "is planned separately; generate into a plain Ruby library or gem instead."
)

#: Where a Rails application declares itself: the app's own root, or an engine's dummy app, which
#: the engine's suite boots (B218). A gem that only defines an engine or a Railtie for its Rails
#: users, and tests without Rails, has no dummy app and stays plain Ruby.
_RAILS_APPLICATIONS = (
    "config/application.rb",
    "test/dummy/config/application.rb",
    "spec/dummy/config/application.rb",
)

#: B222: engines keep their app under other names too (``test/rails_app``, two dummies for two
#: Rails versions), and some never check it in -- Combustion builds one from ``spec/internal``,
#: and a generated ``spec/dummy`` is gitignored. So the suite also counts as Rails when a
#: directory directly under ``test/`` or ``spec/`` holds an app declaring ``Rails::Application``,
#: or a top-level ``*helper.rb`` there boots one. What does **not** count, alone: a Railtie or an
#: engine class in ``lib/``, a ``rails`` dependency, an inline ``Rails::Application`` in a support
#: file (no database, so not what D2 refuses), a Rails tree deeper down (``spec/fixtures/…``, data),
#: a Rakefile task. Not caught: a boot only in a support file with the app deeper or generated, a
#: path built at run time, and a path held anywhere but a plain local or constant assigned a
#: literal (``@env =``, ``env ||=``, ``File.expand_path(env, ...)``). Refused although nothing boots:
#: a boot line after code on the same line as a comment, inside ``=begin``/``=end``, a heredoc or
#: a string, and a gem's own ``<dir>/config/environment`` file required by a helper. These two
#: scans read only files inside the checkout (the fixed paths above predate them), and a
#: directory nothing here can read is no signal.
_COMMENT_LINE = re.compile(r"^[ \t]*#.*$", re.MULTILINE)
#: A string literal naming a nested app's ``<dir>/config/environment[.rb]``. ``<dir>`` must be a
#: name, not ``.``/``..``: ``../config/environment`` is the repository's own (a Sinatra app's, say),
#: and a Rails app at the root is already found by its ``config/application.rb``.
_NESTED_ENVIRONMENT = r"""["'][^"'\n]*?(?!\.\.?/)[\w.-]+/config/environment(?:\.rb)?["']"""
_LOADS = r"\b(?:require|require_relative|load)\b"
_BOOTS_NESTED_APP = re.compile(_LOADS + r"[^\n;]*?" + _NESTED_ENVIRONMENT)
_ASSIGNS_NESTED_APP = re.compile(r"\b([A-Za-z_]\w*)\s*=\s*" + _NESTED_ENVIRONMENT)
_COMBUSTION = re.compile(r"\bCombustion\.initialize!")


def _inside(root: Path, path: Path) -> bool:
    return path.resolve().is_relative_to(root.resolve())


def _readable_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:  # a directory on the way that cannot be read: no evidence of anything
        return False


def _declares_rails_application(application: Path) -> bool:
    try:
        return application.is_file() and "Rails::Application" in application.read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        return False


def _boots_rails(helper: Path) -> bool:
    """A suite helper that boots a nested Rails app or Combustion's (B222); comment lines are ignored."""
    code = _COMMENT_LINE.sub("", helper.read_text(encoding="utf-8", errors="replace"))
    if _COMBUSTION.search(code) or _BOOTS_NESTED_APP.search(code):
        return True
    return any(
        re.search(_LOADS + rf"[ \t(]*{re.escape(assigned[1])}\b", code)
        for assigned in _ASSIGNS_NESTED_APP.finditer(code)
    )


def _suite_rails_signals(root: Path) -> bool:
    """B222: an app one level under ``test/``/``spec/``, or a top-level helper there booting one."""
    for suite in (tests_dir("minitest"), tests_dir("rspec")):  # test/, spec/: D3's two suites
        base = root / suite
        try:
            entries = sorted(base.iterdir()) if base.is_dir() else []
        except OSError:  # unreadable: no evidence either way, so the answer before B222 stands
            continue
        for entry in entries:
            signals: Callable[[Path], bool]
            try:
                if entry.is_dir():
                    candidate, signals = entry / "config/application.rb", _declares_rails_application
                elif entry.name.endswith("helper.rb"):
                    candidate, signals = entry, _boots_rails
                else:
                    continue
                if candidate.is_file() and _inside(root, candidate) and signals(candidate):
                    return True
            except OSError:
                continue
    return False


def is_rails_app(root: Path) -> bool:
    """A Rails application or engine -- refused (D2): its suite boots Rails and needs a database."""
    if any(_declares_rails_application(root / rel) for rel in _RAILS_APPLICATIONS):
        return True
    if _readable_file(root / "spec/rails_helper.rb") and _readable_file(root / "config/environment.rb"):
        return True
    return _suite_rails_signals(root)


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
    """How many examples actually ran, by the last summary line; 0 for "No examples found".

    Skipped (Minitest) and pending (RSpec) examples are subtracted (B215): both exit 0, so a
    suite of nothing but ``skip`` or ``xit`` would otherwise count as a green that ran nothing.
    """
    if framework == "rspec" and "No examples found" in output:
        return 0
    pattern = _RSPEC_SUMMARY if framework == "rspec" else _MINITEST_SUMMARY
    counts = pattern.findall(output)
    if not counts:
        return None
    total, skipped = counts[-1]
    return int(total) - int(skipped or 0)


def test_unit_files(files: list[Path]) -> list[Path]:
    """The test files written for test-unit, which Ruby codegen does not run (Minitest, RSpec)."""
    return [f for f in files if _TEST_UNIT.search(f.read_text(encoding="utf-8", errors="replace"))]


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


def _git_dir(root: Path, flag: str) -> Path | None:
    rc, out = _git_out(root, "rev-parse", flag)
    if rc or not out.strip():
        return None
    path = Path(out.strip())
    return (path if path.is_absolute() else root / path).resolve()


def _info_exclude(root: Path) -> Path | None:
    """git's ``info/exclude`` for ``root`` -- in a linked worktree, the one every worktree of
    that repository shares (git keeps ``info/`` in the common directory)."""
    rc, out = _git_out(root, "rev-parse", "--git-path", "info/exclude")
    if rc:
        return None
    exclude = Path(out.strip())
    return exclude if exclude.is_absolute() else root / exclude


def _global_excludes(root: Path) -> bytes:
    """The rules of the excludes file git reads for ``root`` apart from this run's own, as bytes.

    Asked scope by scope, in git's order of precedence, never the worktree's: once the run's own
    file is configured there, the effective value would name the run's file itself.
    """
    for scope in ("--local", "--global", "--system"):
        rc, out = _git_out(root, "config", scope, "--includes", "--path", "--get", "core.excludesFile")
        if rc == 0 and out.strip():
            configured = Path(out.strip())
            source = configured if configured.is_absolute() else root / configured
            break
    else:  # git's own default when none is configured
        source = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "git" / "ignore"
    return source.read_bytes() if source.is_file() else b""


def _run_excludes(root: Path, *, create: bool) -> Path | None:
    """The excludes file that only this run's checkout reads (B220).

    A run works in a linked worktree of a Spine-owned base clone, and git keeps ``info/exclude``
    in the base's common directory: a line written there outlives the run and applies to every
    later run on that base. So a linked worktree gets its own file inside its own git directory,
    named by a per-worktree ``core.excludesFile`` (``extensions.worktreeConfig``, git 2.20+), and
    it goes away with the worktree. That setting *replaces* the global excludes file, so the
    global rules are copied in first. A checkout that is not a linked worktree has an
    ``info/exclude`` of its own, and its config is never touched. ``None`` when ``create`` is
    false and this worktree has no file yet. Without per-worktree config (older git) it falls
    back to the shared ``info/exclude``, as before.
    """
    git_dir, common = _git_dir(root, "--absolute-git-dir"), _git_dir(root, "--git-common-dir")
    if git_dir is None or common is None:
        return None
    if git_dir == common:
        return _info_exclude(root)
    own = git_dir / _RUN_EXCLUDES
    rc, current = _git_out(root, "config", "--get", "core.excludesFile")
    if rc == 0 and current.strip() == str(own) and own.is_file():
        return own
    if not create:
        return None
    own.write_bytes(_global_excludes(root))
    rc, enabled = _git_out(root, "config", "--bool", "--get", "extensions.worktreeConfig")
    if (rc or enabled.strip() != "true") and _set_config(root, "extensions.worktreeConfig", "true"):
        own.unlink(missing_ok=True)  # never the shared file: a line there outlives the run
        return None
    rc = _set_config(root, "--worktree", "core.excludesFile", str(own))
    if rc:
        own.unlink(missing_ok=True)
        # 129 is git's "unknown option": no `config --worktree` before git 2.20, so the shared
        # file, as before. Any other failure keeps the lock visible rather than poison the base.
        return _info_exclude(root) if rc == 129 else None
    return own


def _set_config(root: Path, *args: str) -> int:
    """``git config <args>``, retried while another run holds the config lock (exit 255).

    Concurrent runs on one base share its ``.git/config``; git refuses a second writer outright
    (``could not lock config file``) rather than wait.
    """
    rc = 0
    for wait in (0.05, 0.1, 0.2, 0.4, 0.8):
        rc, _ = _git_out(root, "config", *args)
        if rc != 255:
            return rc
        time.sleep(wait)
    return rc


def _excluded(exclude: Path, pattern: str) -> bool:
    return exclude.is_file() and pattern in _exclude_text(exclude).splitlines()


def _exclude_text(exclude: Path) -> str:
    # surrogateescape: a byte that is not UTF-8 is carried through unchanged, never raised on
    return exclude.read_text(encoding="utf-8", errors="surrogateescape")


def _add_exclude(exclude: Path, pattern: str) -> bool:
    """Add ``pattern`` to the excludes file ``exclude``; ``True`` when it was not there yet.

    An excludes file is never part of a diff; a ``.gitignore`` edit would be.
    """
    if _excluded(exclude, pattern):
        return False
    existing = _exclude_text(exclude) if exclude.is_file() else ""
    exclude.parent.mkdir(parents=True, exist_ok=True)
    sep = "" if not existing or existing.endswith("\n") else "\n"
    exclude.write_text(existing + sep + pattern + "\n", encoding="utf-8", errors="surrogateescape")
    return True


def exclude_vendor_bundle(root: Path) -> None:
    """Keep the worktree's bundle out of ``git add -A`` without touching a tracked file.

    Written to the shared ``info/exclude`` on purpose: every Ruby run wants it, so a line that
    outlives the run can never hide anything a later run should commit.
    """
    exclude = _info_exclude(root)
    if exclude is not None:
        _add_exclude(exclude, _VENDOR_EXCLUDE)


def exclude_untracked_lockfile(root: Path) -> bool:
    """Keep a ``Gemfile.lock`` the repository does not track out of ``git add -A`` (B217).

    ``ensure`` resolves a lock when there is none (``bundle lock --local``, or ``bundle install``),
    and the runs after it need that lock. A repository that tracks its ``Gemfile`` but neither
    tracks nor ignores ``Gemfile.lock`` chose not to ship one -- the ``bundle gem`` template's
    ``.gitignore`` does not list it -- so the lock must not reach the PR. ``True`` when this run's
    lock *is* kept out, however often it is asked (git 2.20 or later). Greenfield is untouched:
    its scaffolded ``Gemfile`` is not committed before ``ensure``, so it is not tracked, and its
    offline lock ships with the change. A tracked lock is :func:`restore_lockfile`'s case. The exclusion lives
    in this run's own excludes file (:func:`_run_excludes`), so it never reaches another run on
    the same base (B220).
    """
    if not _tracked(root, "Gemfile") or _tracked(root, "Gemfile.lock"):
        return False
    if _git_out(root, "check-ignore", "-q", "--", "Gemfile.lock")[0] == 0:
        # ignored already: by this run's own line, or by the repository's rules
        existing = _run_excludes(root, create=False)
        return existing is not None and _excluded(existing, _LOCK_EXCLUDE)
    exclude = _run_excludes(root, create=True)
    if exclude is None:
        return False
    _add_exclude(exclude, _LOCK_EXCLUDE)
    # git's own answer, not the write's: a ``core.excludesFile`` given on the command line
    # (``GIT_CONFIG_COUNT``) outranks the worktree's, and then the run's file is never read
    return _git_out(root, "check-ignore", "-q", "--", "Gemfile.lock")[0] == 0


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


# ---- a gem's explicit file list (B209) ------------------------------------------------------------
#
# A gem that names its files -- Hoe's ``Manifest.txt``, or a gemspec ``files = [ "..." ]`` -- ships
# only what is listed. A new ``lib/`` file that is not listed is missing from the built gem, and
# the classic-loading ``require`` added to the entry file (D8) then breaks ``require "<gem>"``
# for every user: the checkout's tests pass, the released gem does not load. Spine adds the new
# files itself, deterministically, the way it restores a churned lockfile.
#
# **Add-only, never a rebuild.** The proof stage stashes the production change and re-runs the
# tests; a list recomputed then would drop the stashed file, and the commit after the pop would
# ship without it. So a sync only ever adds the change's new files to what the list already holds.

_FILES_ARRAY = re.compile(r"(\.files\s*=\s*\[)(?P<inner>[^\]]*)(\])")
_LIST_ITEM = re.compile(r"""\s*(?P<q>["'])(?P<path>[^"'\\]+)(?P=q)(?P<freeze>\.freeze)?\s*""")
# ``files = %w[...]`` (any of Ruby's four bracket pairs): a literal list Spine does not rewrite.
_WORDS_ARRAY = re.compile(r"\.files\s*=\s*%[wW](?:\[([^\]]*)\]|\(([^)]*)\)|\{([^}]*)\}|<([^>]*)>)")
# A file list computed at build time: a new committed file is already in it.
_COMPUTED = re.compile(r"\b(?:Dir|FileList)\b|\bglob\b|ls-files")


def _read(path: Path) -> str:
    """The file's text with its line endings as they are: B216, a CRLF list stays CRLF."""
    return path.read_bytes().decode("utf-8")


def _write(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8"))


def _newline(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _added_files(root: Path) -> list[str]:
    """Files this change adds: untracked and not ignored, or staged as new against ``HEAD``."""
    found: set[str] = set()
    for args in (
        ("ls-files", "-z", "--others", "--exclude-standard"),
        ("diff", "-z", "--name-only", "--diff-filter=A", "HEAD"),
    ):
        rc, out = _git_out(root, *args)
        if not rc:
            found.update(name for name in out.split("\0") if name)
    return sorted(name for name in found if (root / name).is_file() and not (root / name).is_symlink())


def _shipped(entries: list[str], added: list[str]) -> list[str]:
    """The added files a list would carry: those under a top-level directory it already names."""
    dirs = {entry.split("/", 1)[0] for entry in entries if "/" in entry}
    return [name for name in added if "/" in name and name.split("/", 1)[0] in dirs]


def _merged(entries: list[str], new: list[str]) -> list[str]:
    fresh = [name for name in new if name not in entries]
    return sorted([*entries, *fresh]) if entries == sorted(entries) else [*entries, *fresh]


def _tracked(root: Path, rel: str) -> bool:
    return _git_out(root, "ls-files", "--error-unmatch", "--", rel)[0] == 0


def _editable(root: Path, path: Path) -> bool:
    return path.is_file() and not path.is_symlink() and _tracked(root, path.name)


def _committed_manifest(root: Path) -> set[str]:
    rc, out = _git_out(root, "show", "HEAD:Manifest.txt")
    return set(out.splitlines()) if not rc else set()


def _committed_gemspec(root: Path, spec: Path) -> set[str]:
    rc, out = _git_out(root, "show", f"HEAD:{spec.name}")
    match = _FILES_ARRAY.search(out) if not rc else None
    return {m.group("path") for m in _LIST_ITEM.finditer(match.group("inner"))} if match else set()


class _Literal:
    """The one ``files = [ ... ]`` of plain strings Spine edits, and how to write it back."""

    def __init__(
        self, text: str, array: re.Match[str], items: list[re.Match[str]], pieces: list[str]
    ) -> None:
        self.text, self.array, self.items, self.pieces = text, array, items, pieces
        self.paths = [m.group("path") for m in items]

    @classmethod
    def parse(cls, text: str) -> _Literal | None:
        """``None`` unless the gemspec has exactly one literal list, of plain strings only."""
        arrays = list(_FILES_ARRAY.finditer(text))
        if len(arrays) != 1 or _WORDS_ARRAY.search(text):
            return None
        inner = arrays[0].group("inner").rstrip()
        pieces = (inner[:-1] if inner.endswith(",") else inner).split(",")
        found = [_LIST_ITEM.fullmatch(piece) for piece in pieces]
        items = [m for m in found if m is not None]
        return cls(text, arrays[0], items, pieces) if items and len(items) == len(found) else None

    def with_paths(self, names: list[str]) -> str:
        """The gemspec with this list holding ``names``, in the first entry's quote and ``.freeze``
        style and the list's own separators -- so the line endings are the file's own (B216)."""
        inner = self.array.group("inner")
        raw = inner.rstrip()
        pieces, first = self.pieces, self.items[0]
        quote, freeze = first.group("q"), first.group("freeze") or ""
        lead = pieces[0][: len(pieces[0]) - len(pieces[0].lstrip())]
        sep = "," + pieces[1][: len(pieces[1]) - len(pieces[1].lstrip())] if len(pieces) > 1 else ", "
        if "\n" in inner and len(pieces) == 1:
            sep = "," + lead
        tail = ("," if raw.endswith(",") else "") + inner[len(raw) :]
        body = lead + sep.join(f"{quote}{name}{quote}{freeze}" for name in names) + tail
        return self.text[: self.array.start("inner")] + body + self.text[self.array.end("inner") :]


def _sync_manifest(root: Path, added: list[str]) -> str | None:
    path = root / "Manifest.txt"
    if not _editable(root, path):
        return None
    text = _read(path)
    entries = [line for line in text.splitlines() if line.strip()]
    merged = _merged(entries, _shipped(entries, added))
    if merged != entries:
        newline = _newline(text)
        _write(path, newline.join(merged) + newline)
    base = _committed_manifest(root)
    listed = [name for name in merged if name not in base]
    return f"Manifest.txt: added {', '.join(listed)}" if listed else None


def _sync_gemspec(root: Path, spec: Path, added: list[str]) -> str | None:
    if not _editable(root, spec):
        return None
    text = _read(spec)
    literal = _Literal.parse(text)
    if literal is not None:
        merged = _merged(literal.paths, _shipped(literal.paths, added))
        if merged != literal.paths:
            _write(spec, literal.with_paths(merged))
        base = _committed_gemspec(root, spec)
        listed = [name for name in merged if name not in base]
        return f"{spec.name} files: added {', '.join(listed)}" if listed else None
    # A list Spine will not rewrite (B214): a splat or call in it, `%w[...]`, or more than one --
    # which of two ships is a runtime question. Name what it would need. A word list beside a
    # glob is the measured documents-plus-`Dir[...]` shape, and the glob carries the new files.
    arrays = list(_FILES_ARRAY.finditer(text))
    words = [
        word for m in _WORDS_ARRAY.finditer(text) for body in m.groups() if body for word in body.split()
    ]
    if not arrays and (not words or _COMPUTED.search(text)):
        return None
    paths = [m.group("path") for array in arrays for m in _LIST_ITEM.finditer(array.group("inner"))] + words
    missing = [name for name in _shipped(paths, added) if name not in paths]
    if not missing:
        return None
    return f"{spec.name} files: Spine cannot edit this list -- add {', '.join(missing)} by hand"


def sync_file_lists(root: Path) -> list[str]:
    """Add this change's new files to the gem's explicit file lists; one note per list touched.

    ``Manifest.txt`` (tracked) and a gemspec's one ``files = [ ... ]`` of plain strings get each
    new file under a top-level directory they already name, in sorted position when the list is
    sorted, in the list's own quoting, ``.freeze`` style and line endings. Globs and
    ``git ls-files`` already see a committed file and are left alone; any other literal list
    (``%w[...]``, a splat, two of them) is named, not rewritten. The notes describe the list
    against ``HEAD``, so a repeated sync repeats them.
    """
    added = _added_files(root)
    if not added:
        return []
    notes = [_sync_manifest(root, added)]
    spec = gemspec(root)
    if spec is not None:
        notes.append(_sync_gemspec(root, spec, added))
    return [note for note in notes if note]


def forget_files(root: Path, files: list[str]) -> list[str]:
    """Take withdrawn files back out of the lists a sync put them in (B211); one note per list.

    The add-only sync cannot do this itself: the proof stage's stash makes a new file vanish
    for a moment too, and a sync that pruned absent files would drop it from the commit. The
    coverage stage's withdrawal is the one place a new file leaves for good, so it says which
    (``Toolchain.forget_files``). Only an entry ``HEAD``'s list lacked, whose file is gone, is
    removed -- a withdrawn edit to a file the gem already shipped leaves its entry alone.
    """
    gone = [name for name in files if not (root / name).exists()]
    if not gone:
        return []
    notes: list[str] = []
    manifest = root / "Manifest.txt"
    if _editable(root, manifest):
        text = _read(manifest)
        entries = [line for line in text.splitlines() if line.strip()]
        base = _committed_manifest(root)
        drop = [entry for entry in entries if entry in gone and entry not in base]
        if drop:
            newline = _newline(text)
            _write(manifest, newline.join(e for e in entries if e not in drop) + newline)
            notes.append(f"Manifest.txt: removed {', '.join(drop)}")
    spec = gemspec(root)
    literal = _Literal.parse(_read(spec)) if spec is not None and _editable(root, spec) else None
    if spec is not None and literal is not None:
        base = _committed_gemspec(root, spec)
        drop = [name for name in literal.paths if name in gone and name not in base]
        if drop:
            _write(spec, literal.with_paths([name for name in literal.paths if name not in drop]))
            notes.append(f"{spec.name} files: removed {', '.join(drop)}")
    return notes


#: A locked ``rubocop`` spec: four spaces under ``specs:``. Six spaces is another gem's dependency
#: line, and ``rubocop-ast (`` is a different gem.
_LOCKED_RUBOCOP = re.compile(r"^ {4}rubocop \(", re.M)
#: An uncommented ``gem "rubocop"`` (or a ``rubocop-*`` plugin, which depends on it) in a Gemfile.
_GEMFILE_RUBOCOP = re.compile(r"""^[ \t]*gem[ \t(]+["']rubocop(?:-[\w-]+)?["']""", re.M)
_GEMFILE_GEMSPEC = re.compile(r"^[ \t]*gemspec\b", re.M)
#: A gemspec dependency on ``rubocop`` (or a plugin), runtime or development.
_GEMSPEC_RUBOCOP = re.compile(
    r"""^[ \t]*[^#\n]*\.add_(?:development_|runtime_)?dependency[ \t(]+["']rubocop(?:-[\w-]+)?["']""", re.M
)


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def rubocop_configured(root: Path) -> bool:
    """RuboCop runs only where the repository chose it (D7): a ``.rubocop.yml`` **and** the gem.

    "The gem" means RuboCop in the bundle, read from the bundle, not from any text that names it
    (B219): a commented-out ``gem "rubocop"``, or a gemspec that excludes ``.rubocop.yml`` from
    its files, used to count, and ``bundle exec rubocop`` then failed every run's preflight.
    ``bundle exec`` needs a ``Gemfile``; once Bundler has written ``Gemfile.lock`` (``ensure``
    always has, by preflight) the lock is the answer. Before that, the declarations.
    """
    gemfile = root / "Gemfile"
    if not (root / ".rubocop.yml").is_file() or not gemfile.is_file():
        return False
    lock = root / "Gemfile.lock"
    if lock.is_file():
        return bool(_LOCKED_RUBOCOP.search(_text(lock)))
    declared = _text(gemfile)
    if _GEMFILE_RUBOCOP.search(declared):
        return True
    spec = gemspec(root)
    return bool(
        _GEMFILE_GEMSPEC.search(declared) and spec is not None and _GEMSPEC_RUBOCOP.search(_text(spec))
    )


__all__ = [
    "MIN_VERSION",
    "RAILS_REFUSAL",
    "bundle_argv",
    "changed_ruby_files",
    "constant_name",
    "declared_constants",
    "entry_file",
    "exclude_untracked_lockfile",
    "exclude_vendor_bundle",
    "forget_files",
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
    "sync_file_lists",
    "test_files",
    "test_framework",
    "test_unit_files",
    "tests_dir",
    "top_constant",
    "version_error",
]
