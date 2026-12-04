"""The four real-tool proofs for Ruby codegen, for both frameworks (language-frontend checklist).

Real green, deliberately red, an actionable missing-toolchain error, and an idempotent scaffold
-- each through the real ``ruby``/``bundle``, each green run re-run from a clean clone.

Opt-in with ``SPINE_RUBY_INTEGRATION=1``, and skipped without a PATH Ruby >= 3.1 (the macOS
system Ruby is 2.6). The opt-in is what keeps them out of the main CI job: GitHub's Ubuntu image
ships a Ruby of its own, so a PATH probe alone would run them there unplanned, on whatever Ruby
that image carries. The dedicated ``ruby-codegen`` CI job sets the variable on a pinned Ruby.
The RSpec proofs install RSpec into the worktree's ``vendor/bundle`` -- the D6 path -- which
needs the network, so they also need ``SPINE_RUBY_NETWORK=1``; CI does not set it.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

from orchestrator.sdlc import ruby
from orchestrator.sdlc.layout import resolve_layout
from orchestrator.sdlc.preflight import RubyPreflightRunner
from orchestrator.sdlc.scaffold import scaffold
from orchestrator.sdlc.testenv import RubyToolEnvironment, ruby_project_error
from orchestrator.sdlc.testrunner import RubyTestRunner

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("SPINE_RUBY_INTEGRATION") != "1",
        reason="real-Ruby proofs; set SPINE_RUBY_INTEGRATION=1",
    ),
    pytest.mark.skipif(ruby.version_error() is not None, reason="no ruby >= 3.1 on PATH"),
]
_NETWORK = os.environ.get("SPINE_RUBY_NETWORK") == "1"


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.invalid", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout


def _commit(repo: Path) -> None:
    if not (repo / ".git").exists():
        _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "fixture")


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


async def test_minitest_greenfield_green_red_and_idempotent(tmp_path: Path) -> None:
    repo = tmp_path / "app"
    repo.mkdir()
    layout = resolve_layout(repo, mode="new", language="ruby", package_name="OrderBook")
    assert scaffold(repo, layout)
    _commit(repo)

    # Minitest and rake ship with Ruby: `bundle check` is satisfied, nothing installed, no network.
    environment = RubyToolEnvironment()
    await environment.ensure(repo)
    assert "installed gems" in environment.describe()

    # Proof 1 -- real green, on a changed source and its owning test.
    _write(
        repo,
        {
            "lib/order_book.rb": (
                "# frozen_string_literal: true\n\nmodule OrderBook\n  def self.total(prices)\n"
                "    prices.sum\n  end\nend\n"
            ),
            "test/order_book_test.rb": (
                '# frozen_string_literal: true\n\nrequire_relative "test_helper"\n\n'
                "class OrderBookTest < Minitest::Test\n  def test_total\n"
                "    assert_equal 6, OrderBook.total([1, 2, 3])\n  end\nend\n"
            ),
        },
    )
    green = await RubyTestRunner().run(path=str(repo))
    assert green.passed, green.output
    assert "Syntax OK" in green.output and "1 runs, 1 assertions, 0 failures" in green.output
    _commit(repo)
    clean = tmp_path / "clean"
    subprocess.run(["git", "clone", "-q", str(repo), str(clean)], check=True)
    rerun = subprocess.run(
        ["ruby", "-Ilib", "-Itest", "test/order_book_test.rb"], cwd=clean, capture_output=True, text=True
    )
    assert rerun.returncode == 0 and "0 failures" in rerun.stdout, rerun.stdout + rerun.stderr

    # Proof 4 -- the scaffold is idempotent, and the project is still green after it.
    assert scaffold(repo, layout) == []
    assert (await RubyTestRunner().run(path=str(repo))).passed

    # Proof 2 -- deliberately red: a real failing assertion, then a real syntax error.
    _write(
        repo,
        {
            "test/red_test.rb": (
                'require_relative "test_helper"\n\nclass RedTest < Minitest::Test\n'
                "  def test_red\n    assert_equal 1, 2\n  end\nend\n"
            )
        },
    )
    red = await RubyTestRunner().run(path=str(repo))
    assert not red.passed and red.returncode != 0 and "Expected: 1" in red.output, red.output
    (repo / "test/red_test.rb").unlink()
    (repo / "lib/order_book.rb").write_text("module OrderBook\n  def self.total(prices)\n")
    syntax = await RubyPreflightRunner().run(path=str(repo))
    assert not syntax.passed and "syntax" in syntax.output.lower(), syntax.output
    assert not (await RubyTestRunner().run(path=str(repo))).passed


async def test_missing_and_old_ruby_are_actionable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Proof 3 -- with no Ruby, then the macOS system Ruby's version, on PATH."""
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    assert "needs `ruby` >= 3.1 on PATH" in (ruby_project_error(tmp_path, None) or "")
    with pytest.raises(RuntimeError, match=r"needs `ruby` >= 3\.1"):
        await RubyToolEnvironment().ensure(tmp_path)

    old = tmp_path / "old"
    old.mkdir()
    fake = old / "ruby"
    fake.write_text("#!/bin/sh\nprintf 2.6.10\n")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{old}{os.pathsep}/bin{os.pathsep}/usr/bin")
    message = ruby_project_error(tmp_path, None) or ""
    assert "the `ruby` on PATH is 2.6.10" in message and "first on PATH" in message


_RSPEC_GEM = {
    "Gemfile": 'source "https://rubygems.org"\n\ngem "rspec", "~> 3.13"\n',
    ".rspec": "--require spec_helper\n",
    ".gitignore": "/Gemfile.lock\n",
    "lib/acme/widgets.rb": 'module Acme\n  module Widgets\n  end\nend\n\nrequire "acme/widgets/gear"\n',
    "lib/acme/widgets/gear.rb": "module Acme\n  module Widgets\n    class Gear\n    end\n  end\nend\n",
    "spec/spec_helper.rb": '$LOAD_PATH.unshift File.expand_path("../lib", __dir__)\nrequire "acme/widgets"\n',
    "spec/acme/widgets/gear_spec.rb": (
        "RSpec.describe Acme::Widgets::Gear do\n  it 'exists' do\n"
        "    expect(described_class).to be_a(Class)\n  end\nend\n"
    ),
}


@pytest.mark.skipif(not _NETWORK, reason="installs RSpec into vendor/bundle; set SPINE_RUBY_NETWORK=1")
async def test_rspec_brownfield_green_red_and_a_clean_diff(tmp_path: Path) -> None:
    repo = tmp_path / "gem"
    _write(repo, _RSPEC_GEM)
    _commit(repo)
    layout = resolve_layout(repo, mode="existing", language="ruby")
    assert (layout.package_name, layout.test_library, layout.tests_dir) == ("Acme::Widgets", "rspec", "spec")

    # D6: RSpec is not on the machine, so it is installed into the worktree's own bundle.
    environment = RubyToolEnvironment()
    await environment.ensure(repo)
    assert "vendor/bundle" in environment.describe()
    assert (repo / "vendor/bundle").is_dir() and not (repo / ".bundle/config").exists()
    assert "vendor" not in _git(repo, "status", "--porcelain")  # excluded through info/exclude

    # Proof 1 -- real green: the owning spec, then the suite.
    _write(
        repo,
        {
            "lib/acme/widgets/gear.rb": (
                "module Acme\n  module Widgets\n    class Gear\n      def teeth\n        12\n"
                "      end\n    end\n  end\nend\n"
            ),
            "spec/acme/widgets/gear_spec.rb": (
                "RSpec.describe Acme::Widgets::Gear do\n  it 'has twelve teeth' do\n"
                "    expect(described_class.new.teeth).to eq(12)\n  end\nend\n"
            ),
        },
    )
    green = await RubyTestRunner().run(path=str(repo))
    assert green.passed, green.output
    assert green.output.count("1 example, 0 failures") == 2  # owning spec, then the whole suite
    changed = sorted(line[3:] for line in _git(repo, "status", "--porcelain").splitlines())
    assert changed == ["lib/acme/widgets/gear.rb", "spec/acme/widgets/gear_spec.rb"]  # the feature only

    # Independent re-run from a clean clone, which installs its own bundle.
    _commit(repo)
    clean = tmp_path / "clean"
    subprocess.run(["git", "clone", "-q", str(repo), str(clean)], check=True)
    await RubyToolEnvironment().ensure(clean)
    assert (await RubyTestRunner().run(path=str(clean))).passed

    # Proof 2 -- deliberately red.
    _write(
        repo,
        {
            "spec/acme/widgets/red_spec.rb": (
                "RSpec.describe 'red' do\n  it('fails') { expect(1).to eq(2) }\nend\n"
            )
        },
    )
    red = await RubyTestRunner().run(path=str(repo))
    assert not red.passed and red.returncode != 0 and "1 failure" in red.output, red.output


async def test_minitest_runs_a_suite_whose_helper_leaves_autorun_to_the_rakefile(tmp_path: Path) -> None:
    """Measured on a real gem: its helper never requires ``minitest/autorun`` -- its Rakefile's
    ``Minitest::TestTask`` does. The runner must still run the file, not refuse it as empty."""
    repo = tmp_path / "gem"
    _write(
        repo,
        {
            "lib/parcel.rb": "module Parcel\n  def self.weight\n    3\n  end\nend\n",
            "test/helper.rb": 'require "minitest"\nrequire "parcel"\n',
            "test/test_parcel.rb": (
                'require "helper"\n\nclass TestParcel < Minitest::Test\n'
                "  def test_weight\n    assert_equal 3, Parcel.weight\n  end\nend\n"
            ),
        },
    )
    _commit(repo)
    (repo / "lib/parcel.rb").write_text("module Parcel\n  def self.weight\n    3\n  end\nend\n# changed\n")
    result = await RubyTestRunner().run(path=str(repo))
    assert result.passed, result.output
    assert result.output.count("1 runs, 1 assertions, 0 failures") == 2  # owning test, then the suite


def _require_built_gem(repo: Path, home: Path) -> subprocess.CompletedProcess[str]:
    """``gem build`` the checkout, install it into an empty ``GEM_HOME``, ``require`` it there."""
    home.mkdir()
    built = subprocess.run(
        ["gem", "build", "parcel.gemspec", "-o", str(home / "parcel.gem")],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert built.returncode == 0, built.stdout + built.stderr
    env = {**os.environ, "GEM_HOME": str(home / "gems"), "GEM_PATH": str(home / "gems")}
    subprocess.run(
        ["gem", "install", "--local", "--no-document", str(home / "parcel.gem")],
        env=env,
        check=True,
        capture_output=True,
    )
    return subprocess.run(
        ["ruby", "-e", 'require "parcel"; puts Parcel::Box'],
        env=env,
        cwd=home,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_a_gem_with_a_literal_file_list_still_loads_once_built(tmp_path: Path, newline: str) -> None:
    """B209, end to end: the built gem -- not the checkout -- is what users ``require``. And B216:
    a CRLF gemspec keeps CRLF on every line, and still builds."""
    repo = tmp_path / "gem"
    spec = (
        'Gem::Specification.new do |s|\n  s.name = "parcel"\n  s.version = "0.1.0"\n'
        '  s.summary = "parcel"\n  s.authors = ["T"]\n  s.license = "MIT"\n'
        '  s.files = ["lib/parcel.rb".freeze, "lib/parcel/label.rb".freeze]\nend\n'
    )
    repo.mkdir()
    (repo / "parcel.gemspec").write_bytes(spec.replace("\n", newline).encode())
    _write(
        repo,
        {
            "lib/parcel.rb": 'module Parcel\nend\n\nrequire "parcel/label"\n',
            "lib/parcel/label.rb": "module Parcel\n  class Label\n  end\nend\n",
        },
    )
    _commit(repo)
    # The change a classic-loading run makes (D8): a new file, required from the entry file.
    _write(repo, {"lib/parcel/box.rb": "module Parcel\n  class Box\n  end\nend\n"})
    entry = repo / "lib/parcel.rb"
    entry.write_text(entry.read_text() + 'require "parcel/box"\n')

    before = _require_built_gem(repo, tmp_path / "before")
    assert before.returncode != 0 and "cannot load such file -- parcel/box" in before.stderr

    assert ruby.sync_file_lists(repo) == ["parcel.gemspec files: added lib/parcel/box.rb"]
    after = _require_built_gem(repo, tmp_path / "after")
    assert after.returncode == 0 and after.stdout.strip() == "Parcel::Box", after.stderr
    written = (repo / "parcel.gemspec").read_bytes()
    assert written.count(b"\n") == written.count(newline.encode())  # no line changed its ending


async def test_a_namespaced_greenfield_package_loads_and_is_green(tmp_path: Path) -> None:
    """B212, through the real ``ruby``: the scaffold's own test loads ``Shop::Cart``."""
    repo = tmp_path / "app"
    repo.mkdir()
    layout = resolve_layout(repo, mode="new", language="ruby", package_name="Shop::Cart")
    assert scaffold(repo, layout)
    _commit(repo)
    green = await RubyTestRunner().run(path=str(repo))
    assert green.passed and "1 runs, 1 assertions, 0 failures" in green.output, green.output


async def test_minitest_brownfield_keeps_an_untracked_lockfile_out_of_the_diff(tmp_path: Path) -> None:
    """B217 with real Bundler: a gem that tracks its Gemfile but neither tracks nor ignores its
    lock (the `bundle gem` template's `.gitignore` does not list it). `ensure` resolves the lock
    offline -- minitest and rake ship with Ruby -- and `git add -A` must not pick it up."""
    repo = tmp_path / "gem"
    _write(
        repo,
        {
            "Gemfile": 'source "https://rubygems.org"\n\ngem "minitest"\ngem "rake"\n',
            ".gitignore": "/.bundle/\n/pkg/\n/tmp/\n",
            "lib/tally.rb": "# frozen_string_literal: true\n\nmodule Tally\nend\n",
            "test/tally_test.rb": (
                '# frozen_string_literal: true\n\nrequire "minitest/autorun"\nrequire "tally"\n\n'
                "class TallyTest < Minitest::Test\n  def test_loads\n    assert Tally\n  end\nend\n"
            ),
        },
    )
    _commit(repo)
    await RubyToolEnvironment().ensure(repo)
    assert (repo / "Gemfile.lock").is_file()  # resolved, and used by the runs that follow
    assert _git(repo, "add", "-A", "--dry-run").strip() == ""
