"""Ruby codegen machinery without a real Ruby: registration, layout, scaffold, detection, refusals.

The real-tool proofs (green, red, missing toolchain, idempotent scaffold) are in
``test_ruby_integration.py``; everything here runs on any machine.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from orchestrator.sdlc import ruby
from orchestrator.sdlc.layout import resolve_layout
from orchestrator.sdlc.process import exec_capture
from orchestrator.sdlc.scaffold import scaffold
from orchestrator.sdlc.toolchains import TOOLCHAINS, get_toolchain


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=T", "-c", "user.email=t@example.invalid", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout


def _commit_all(root: Path) -> None:
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "fixture")


_ZEITWERK_GEM = {
    "acme-widgets.gemspec": "Gem::Specification.new { |s| s.name = 'acme-widgets' }\n",
    "Gemfile": "source 'https://rubygems.org'\ngemspec\ngem 'rspec'\n",
    ".rspec": "--require spec_helper\n",
    "lib/acme/widgets.rb": (
        "# frozen_string_literal: true\n\nrequire 'zeitwerk'\n\nmodule Acme\n  module Widgets\n"
        "    loader = Zeitwerk::Loader.new\n    loader.push_dir(File.join(__dir__, '..'))\n"
        "    loader.setup\n  end\nend\n"
    ),
    "lib/acme/widgets/gear.rb": (
        "# frozen_string_literal: true\n\n"
        "module Acme\n  module Widgets\n    class Gear\n    end\n  end\nend\n"
    ),
    "spec/spec_helper.rb": "require 'acme/widgets'\n",
    "spec/acme/widgets/gear_spec.rb": (
        "RSpec.describe Acme::Widgets::Gear do\n  it { expect(1).to eq 1 }\nend\n"
    ),
}

_CLASSIC_GEM = {
    "parcel-labels.gemspec": "Gem::Specification.new { |s| s.name = 'parcel-labels' }\n",
    "Gemfile": "source 'https://rubygems.org'\ngemspec\n",
    "Rakefile": "require 'rake/testtask'\nRake::TestTask.new(:test) { |t| t.libs << 'test' }\n",
    "lib/parcel/labels.rb": "module PARCEL\n  class Labels\n  end\nend\n\nrequire 'parcel/labels/printer'\n",
    "lib/parcel/labels/printer.rb": "module PARCEL\n  class Labels\n    class Printer\n    end\n  end\nend\n",
    "test/minitest_helper.rb": "require 'minitest/autorun'\nrequire 'parcel/labels'\n",
    "test/test_printer.rb": (
        "require 'minitest_helper'\nclass TestPrinter < Minitest::Test\n  def test_x; assert true; end\nend\n"
    ),
}


# ---- registration (D16) ---------------------------------------------------------------------------


def test_ruby_is_a_registered_codegen_language() -> None:
    from orchestrator.sdlc.feature_runner import SUPPORTED_LANGUAGES

    assert "ruby" in TOOLCHAINS and "ruby" in SUPPORTED_LANGUAGES
    toolchain = get_toolchain("ruby")
    assert toolchain.source_ext == "rb"
    assert toolchain.auto_priority == 8  # D14: after Perl's 7
    assert toolchain.module_name("Admin::OrderRefund") == "admin/order_refund"


@pytest.mark.parametrize("constant", ["Cart", "Admin::OrderRefund", "Acme::Widgets::GearBox", "Html5Parser"])
def test_constant_to_path_inverts_zeitwerk(constant: str) -> None:
    """D8: the new constant → path mapping agrees with the extractor's path → constant."""
    from orchestrator.pkg.ruby_extractor import zeitwerk_constant

    assert zeitwerk_constant(f"lib/{ruby.module_path(constant)}.rb") == constant


@pytest.mark.parametrize("bad", ["cart", "Admin::", "Foo Bar", "../Evil", "Admin::order"])
def test_constant_names_are_validated(bad: str) -> None:
    with pytest.raises(ValueError, match="Ruby constant"):
        ruby.constant_name(bad)


# ---- detection (D3, D8) ---------------------------------------------------------------------------


def test_framework_follows_the_repository(tmp_path: Path) -> None:
    assert ruby.test_framework(tmp_path) == "minitest"  # greenfield default (D3)
    _write(tmp_path, {"test/test_a.rb": ""})
    assert ruby.test_framework(tmp_path) == "minitest"
    (tmp_path / ".rspec").write_text("--require spec_helper\n")
    assert ruby.test_framework(tmp_path) == "rspec"
    other = tmp_path / "other"
    _write(other, {"spec/a_spec.rb": ""})
    assert ruby.test_framework(other) == "rspec"


@pytest.mark.parametrize(
    ("entry", "style"),
    [
        ("loader = Zeitwerk::Loader.for_gem\nloader.setup\nmodule Acme; end\n", "zeitwerk"),
        ("module Acme\n  loader = Zeitwerk::Loader.new\nend\n", "zeitwerk"),
        ("require 'acme/part'\nmodule Acme; end\n", "classic"),
    ],
)
def test_loading_style_reads_the_entry_file(tmp_path: Path, entry: str, style: str) -> None:
    _write(tmp_path, {"acme.gemspec": "", "lib/acme.rb": entry})
    assert ruby.loading_style(tmp_path) == style


def test_a_zeitwerk_mention_outside_the_entry_file_does_not_count(tmp_path: Path) -> None:
    """The entry file decides (§12): a comment in a deep file is not the gem's loader."""
    _write(
        tmp_path,
        {
            "acme.gemspec": "",
            "lib/acme.rb": "module Acme; end\n",
            "lib/acme/x.rb": "# Zeitwerk::Loader.new\n",
        },
    )
    assert ruby.loading_style(tmp_path) == "classic"


def test_entry_file_and_top_constant(tmp_path: Path) -> None:
    _write(tmp_path, _CLASSIC_GEM)
    assert ruby.entry_file(tmp_path) == tmp_path / "lib/parcel/labels.rb"
    # Read from the declarations, not camelized from the path: `PARCEL`, not `Parcel`.
    assert ruby.top_constant(tmp_path) == "PARCEL::Labels"


def test_entry_file_without_a_gemspec_follows_a_single_directory_chain(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "lib/acme/widgets.rb": "module Acme\n  module Widgets\n  end\nend\n",
            "lib/acme/widgets/gear.rb": "",
        },
    )
    assert ruby.entry_file(tmp_path) == tmp_path / "lib/acme/widgets.rb"
    assert ruby.top_constant(tmp_path) == "Acme::Widgets"
    _write(tmp_path, {"lib/acme/other.rb": ""})
    assert ruby.entry_file(tmp_path) is None  # two candidates: no answer, not a guess


def test_rails_application_is_recognised(tmp_path: Path) -> None:
    assert not ruby.is_rails_app(tmp_path)
    _write(
        tmp_path,
        {"config/application.rb": "module Shop\n  class Application < Rails::Application\n  end\nend\n"},
    )
    assert ruby.is_rails_app(tmp_path)


# ---- layout (D8, D9) ------------------------------------------------------------------------------


def test_greenfield_layout(tmp_path: Path) -> None:
    layout = resolve_layout(tmp_path, mode="auto", language="ruby", repo="https://x/order-service.git")
    assert (layout.package_name, layout.source_dir, layout.tests_dir, layout.mode) == (
        "OrderService",
        "lib",
        "test",
        "new",
    )
    assert layout.test_library == "minitest" and layout.framework == "classic"
    assert layout.module_rel_path("OrderService::Refund") == "lib/order_service/refund.rb"


def test_brownfield_zeitwerk_rspec_gem(tmp_path: Path) -> None:
    _write(tmp_path, _ZEITWERK_GEM)
    layout = resolve_layout(tmp_path, mode="auto", language="ruby")
    assert (layout.package_name, layout.source_dir, layout.tests_dir, layout.mode) == (
        "Acme::Widgets",
        "lib",
        "spec",
        "existing",
    )
    assert layout.test_library == "rspec" and layout.framework == "zeitwerk"


def test_brownfield_classic_minitest_gem(tmp_path: Path) -> None:
    _write(tmp_path, _CLASSIC_GEM)
    layout = resolve_layout(tmp_path, mode="existing", language="ruby")
    assert (layout.package_name, layout.tests_dir, layout.test_library, layout.framework) == (
        "PARCEL::Labels",
        "test",
        "minitest",
        "classic",
    )


def test_existing_mode_without_a_ruby_project_refuses(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="No Ruby project found"):
        resolve_layout(tmp_path, mode="existing", language="ruby")


_TYPICAL_RAILS_APP = {
    "Gemfile": "gem 'rails'\n",
    "config/application.rb": "module Shop\n  class Application < Rails::Application\n  end\nend\n",
    "config/environment.rb": "require_relative 'application'\n",
    "app/models/order.rb": "class Order < ApplicationRecord\nend\n",
    "lib/tasks/.keep": "",
}


@pytest.mark.parametrize("mode", ["existing", "auto", "new"])
def test_a_rails_app_is_refused_as_rails_in_every_layout_mode(tmp_path: Path, mode: str) -> None:
    """B213: the reason, before anything is detected or scaffolded -- never "no Ruby project
    found", and never a skeleton written into the app first."""
    _write(tmp_path, _TYPICAL_RAILS_APP)
    with pytest.raises(ValueError, match="this is a Rails application"):
        resolve_layout(tmp_path, mode=mode, language="ruby", package_name="Shop")


def _engine(suite: str) -> dict[str, str]:
    """A Rails engine: plain gem layout at the root, its Rails application under the suite."""
    return {
        "Gemfile": 'source "https://rubygems.org"\ngemspec\n',
        "blog.gemspec": 'Gem::Specification.new { |s| s.name = "blog"; s.add_dependency "rails" }\n',
        "lib/blog.rb": 'require "blog/engine"\nmodule Blog\nend\n',
        "lib/blog/engine.rb": "module Blog\n  class Engine < ::Rails::Engine\n  end\nend\n",
        f"{suite}/dummy/config/application.rb": (
            'require_relative "boot"\nrequire "rails/all"\n\nmodule Dummy\n'
            "  class Application < Rails::Application\n  end\nend\n"
        ),
    }


@pytest.mark.parametrize("suite", ["test", "spec"])
@pytest.mark.parametrize("mode", ["existing", "auto"])
def test_a_rails_engine_is_refused_as_rails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suite: str, mode: str
) -> None:
    """B218: an engine's suite boots its dummy Rails app, so it is a Rails suite (D2)."""
    from orchestrator.sdlc.testenv import ruby_project_error

    _write(tmp_path, _engine(suite))
    assert ruby.is_rails_app(tmp_path)
    with pytest.raises(ValueError, match="Rails application or engine"):
        resolve_layout(tmp_path, mode=mode, language="ruby")
    monkeypatch.setattr(ruby, "ruby_version", lambda executable="ruby": (3, 3, 0))
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    assert ruby_project_error(tmp_path, None) == ruby.RAILS_REFUSAL


def test_an_optional_engine_without_a_dummy_app_stays_plain_ruby(tmp_path: Path) -> None:
    """B218's edge: a gem that defines an engine (or a Railtie) for Rails users but tests
    without Rails is plain Ruby, and so is a dummy directory that declares no application."""
    files = _engine("test")
    files.pop("test/dummy/config/application.rb")
    files["lib/blog/engine.rb"] = (
        "module Blog\n  class Engine < ::Rails::Engine; end if defined?(Rails)\nend\n"
    )
    _write(tmp_path, files)
    assert not ruby.is_rails_app(tmp_path)
    _write(tmp_path, {"test/dummy/config/application.rb": "# placeholder\n"})
    assert not ruby.is_rails_app(tmp_path)


# ---- B222: an engine's Rails app wherever its suite keeps or boots it -----------------------------

_APP = "module {}\n  class Application < Rails::Application\n  end\nend\n"

#: Engines whose Rails app is not ``test/dummy`` or ``spec/dummy`` -- each passed every refusal
#: before B222. The gem itself (``Gemfile``, gemspec, ``lib/``) is ``_engine`` minus its dummy app.
_ENGINE_LAYOUTS = {
    "test_rails_app": {
        "test/rails_app/config/application.rb": _APP.format("RailsApp"),
        "test/test_helper.rb": (
            'require File.expand_path("rails_app/config/environment", __dir__)\nrequire "rails/test_help"\n'
        ),
    },
    "combustion_internal_app": {  # no config/application.rb anywhere: the helper is the only signal
        "spec/internal/config/routes.rb": "Rails.application.routes.draw do\nend\n",
        "spec/spec_helper.rb": (
            'require "bundler"\nBundler.require :default, :development\n\n'
            "Combustion.initialize! :active_record\n"
        ),
    },
    "generated_dummy_absent": {  # gitignored and generated at test time, so not in the checkout
        "spec/rails_helper.rb": (
            'ENV["RAILS_ENV"] ||= "test"\nrequire File.expand_path("../dummy/config/environment", __FILE__)\n'
        ),
    },
    "two_dummy_apps": {  # caught by the depth-1 apps: a boot from a support file is no signal
        "spec/dummy_rails7/config/application.rb": _APP.format("Dummy7"),
        "spec/dummy_rails8/config/application.rb": _APP.format("Dummy8"),
        "spec/support/boot.rb": (
            'require File.expand_path("../dummy_rails#{Rails::VERSION::MAJOR}/config/environment", __dir__)\n'
        ),
    },
    "boot_path_in_a_variable": {
        "spec/spec_helper.rb": (
            'dummy_env = "#{__dir__}/dummy/config/environment.rb"\n'
            'system "bin/rake dummy_app" unless File.exist?(dummy_env)\nrequire dummy_env\n'
        ),
    },
    "boot_in_another_helper": {
        "test/minitest_helper.rb": 'require_relative "rails_app/config/environment"\n'
    },
    "boot_by_load": {
        "spec/spec_helper.rb": 'load File.expand_path("dummy/config/environment.rb", __dir__)\n'
    },
    "variable_required_in_parentheses": {
        "spec/spec_helper.rb": 'env = "#{__dir__}/dummy/config/environment"\nrequire(env)\n',
    },
}


def _engine_gem() -> dict[str, str]:
    files = _engine("test")
    files.pop("test/dummy/config/application.rb")
    return files


@pytest.mark.parametrize("layout", sorted(_ENGINE_LAYOUTS))
def test_an_engine_app_outside_the_dummy_paths_is_refused_as_rails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str
) -> None:
    """B222: an engine's suite boots a Rails app wherever it keeps it -- a depth-1 app under the
    suite, or one a top-level helper boots (even when it is generated and absent) -- so it is a
    Rails suite (D2), refused before detection, by the per-repository check and in every mode."""
    from orchestrator.sdlc.testenv import ruby_project_error

    _write(tmp_path, {**_engine_gem(), **_ENGINE_LAYOUTS[layout]})
    assert ruby.is_rails_app(tmp_path)
    for mode in ("existing", "auto"):
        with pytest.raises(ValueError, match="Rails application or engine"):
            resolve_layout(tmp_path, mode=mode, language="ruby")
    monkeypatch.setattr(ruby, "ruby_version", lambda executable="ruby": (3, 3, 0))
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    assert ruby_project_error(tmp_path, None) == ruby.RAILS_REFUSAL


async def test_runner_refuses_an_engine_whose_dummy_app_is_generated(tmp_path: Path) -> None:
    from orchestrator.sdlc.testrunner import RubyTestRunner

    _write(tmp_path, {**_engine_gem(), **_ENGINE_LAYOUTS["generated_dummy_absent"]})
    result = await RubyTestRunner().run(path=str(tmp_path))
    assert (result.passed, result.returncode, result.output) == (False, 2, ruby.RAILS_REFUSAL)


_PLAIN_GEM = {
    "Gemfile": 'source "https://rubygems.org"\ngemspec\n',
    "tidy.gemspec": 'Gem::Specification.new { |s| s.name = "tidy"; s.add_development_dependency "rails" }\n',
    "lib/tidy.rb": 'module Tidy\nend\nrequire "tidy/railtie" if defined?(Rails::Railtie)\n',
    "lib/tidy/railtie.rb": "module Tidy\n  class Railtie < ::Rails::Railtie; end\nend\n",
    "spec/tidy_spec.rb": 'require "spec_helper"\n',
    "spec/spec_helper.rb": 'require "tidy"\n',
}

#: Plain gems that mention Rails without a Rails suite (B222 D3, D4): each must stay plain Ruby.
_NOT_RAILS = {
    "optional_railtie": {},
    "railtie_tested_by_an_inline_app": {
        "spec/spec_helper.rb": 'require "rails"\nrequire "tidy"\nrequire_relative "support/mini_app"\n',
        "spec/support/mini_app.rb": "class MiniApp < Rails::Application\nend\nMiniApp.initialize!\n",
    },
    "rails_app_as_fixture_data": {"spec/fixtures/rails_app/config/application.rb": _APP.format("Sample")},
    "depth_one_tree_declaring_nothing": {"spec/sample/config/application.rb": "# placeholder\n"},
    "own_config_environment": {  # a Sinatra-style app booting its own ../config/environment
        "config/environment.rb": 'require "bundler/setup"\n',
        "spec/spec_helper.rb": 'require_relative "../config/environment"\n',
    },
    "commented_out_boot": {
        "spec/spec_helper.rb": (
            '# require File.expand_path("dummy/config/environment", __dir__)\n  # Combustion.initialize!\n'
            'require "tidy"\n'
        ),
    },
    "a_longer_name_is_required": {  # `env` holds the path; `env_helper`, another name, is required
        "spec/spec_helper.rb": 'env = "fixtures/app/config/environment"\nrequire env_helper\n',
    },
    "environment_path_never_required": {
        "spec/spec_helper.rb": (
            'require "tidy"; SAMPLE = File.expand_path("fixtures/rails_app/config/environment.rb", __dir__)\n'
            'APP_ENV = "fixtures/app/config/environment"\nputs APP_ENV\n'
        ),
    },
}


@pytest.mark.parametrize("case", sorted(_NOT_RAILS))
def test_a_gem_that_only_mentions_rails_stays_plain_ruby(tmp_path: Path, case: str) -> None:
    _write(tmp_path, {**_PLAIN_GEM, **_NOT_RAILS[case]})
    assert not ruby.is_rails_app(tmp_path)


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs a POSIX user who obeys mode 000")
@pytest.mark.parametrize("locked", ["spec/tmp", "spec"])
def test_an_unreadable_directory_under_the_suite_is_no_signal(tmp_path: Path, locked: str) -> None:
    """B222 review: a directory the scan cannot read is no evidence either way -- the answer stays
    what it was before the scan existed (plain Ruby), never a ``PermissionError``."""
    _write(tmp_path, {**_PLAIN_GEM, "spec/tmp/config/application.rb": "# left by a container\n"})
    (tmp_path / locked).chmod(0)
    try:
        assert not ruby.is_rails_app(tmp_path)
    finally:
        (tmp_path / locked).chmod(0o755)


@pytest.mark.parametrize("link", ["suite_dir", "app_dir", "helper"])
def test_rails_detection_never_reads_through_a_symlink_out_of_the_checkout(tmp_path: Path, link: str) -> None:
    """B222 D6: the new scans read only inside the checkout."""
    outside, root = tmp_path / "outside", tmp_path / "gem"
    _write(outside, {"rails_app/config/application.rb": _APP.format("RailsApp")})
    _write(outside, {"helper.rb": 'require_relative "rails_app/config/environment"\n'})
    _write(root, _PLAIN_GEM)
    if link == "suite_dir":
        (root / "test").symlink_to(outside, target_is_directory=True)
    elif link == "app_dir":
        (root / "spec/rails_app").symlink_to(outside / "rails_app", target_is_directory=True)
    else:
        (root / "spec/spec_helper.rb").unlink()
        (root / "spec/spec_helper.rb").symlink_to(outside / "helper.rb")
    assert not ruby.is_rails_app(root)


def test_auto_layout_refuses_to_scaffold_beside_loose_ruby() -> None:
    from orchestrator.sdlc.layout import LOOKED_FOR, SOURCE_SUFFIXES_BY_LANGUAGE

    assert SOURCE_SUFFIXES_BY_LANGUAGE["ruby"] == frozenset({".rb"})
    assert "Gemfile" in LOOKED_FOR["ruby"]


# ---- guidance, conventions, prompts ---------------------------------------------------------------


def test_guidance_names_placement_per_loading_style(tmp_path: Path) -> None:
    from orchestrator.sdlc.language_guidance import ruby_guidance

    _write(tmp_path, _ZEITWERK_GEM)
    zeitwerk = ruby_guidance(resolve_layout(tmp_path, mode="existing", language="ruby"))
    assert "Zeitwerk" in zeitwerk and "no `require`" in zeitwerk and "RSpec" in zeitwerk
    classic_root = tmp_path / "classic"
    _write(classic_root, _CLASSIC_GEM)
    classic = ruby_guidance(resolve_layout(classic_root, mode="existing", language="ruby"))
    assert "require" in classic and "Minitest" in classic and "PARCEL::Labels" in classic
    # B209: Spine keeps a gem's file list; the model is told not to, and not to require back.
    for text in (zeitwerk, classic):
        assert "Manifest.txt" in text and "preserve the gemspec," not in text
    assert "must not `require` the entry file" in classic


def test_implement_prompt_leaves_file_lists_to_spine() -> None:
    from orchestrator.sdlc.codegen import _IMPLEMENT_SYSTEM_RUBY

    assert "Manifest.txt" in _IMPLEMENT_SYSTEM_RUBY and "preserve the gemspec," not in _IMPLEMENT_SYSTEM_RUBY
    assert "must not require the entry file" in _IMPLEMENT_SYSTEM_RUBY


def test_conventions_observe_the_repository(tmp_path: Path) -> None:
    _write(tmp_path, _ZEITWERK_GEM)
    block = get_toolchain("ruby").conventions(
        tmp_path, resolve_layout(tmp_path, mode="existing", language="ruby")
    )
    assert block.startswith("RUBY CONVENTIONS:")
    assert "frozen_string_literal: true" in block and "RSpec" in block
    assert "lib/acme/widgets/gear.rb" in block  # a bounded, fenced example


def test_prompts_exist_for_every_phase() -> None:
    prompts = get_toolchain("ruby").prompts
    for phase in ("implement", "tests", "refine"):
        assert "Ruby" in prompts.text(phase)


def test_ruby_conventions_skill_is_selectable() -> None:
    from orchestrator.catalog.catalog import CapabilityCatalog
    from orchestrator.catalog.skills import NATIVE_SKILLS

    capability = CapabilityCatalog.from_sources().get("ruby-conventions")
    assert capability is not None and "ruby" in (capability.selector.languages or frozenset())
    assert any(skill.id == "ruby-conventions" and skill.guidance.strip() for skill in NATIVE_SKILLS)


# ---- scaffold (D9) --------------------------------------------------------------------------------


def test_scaffold_writes_d9s_set_and_is_idempotent(tmp_path: Path) -> None:
    layout = resolve_layout(tmp_path, mode="new", language="ruby", package_name="OrderService")
    created = scaffold(tmp_path, layout)
    assert {
        "lib/order_service.rb",
        "test/test_helper.rb",
        "test/order_service_test.rb",
        "Rakefile",
        "Gemfile",
        "README.md",
        ".gitignore",
    } <= set(created)
    assert not any(name.endswith(".gemspec") for name in created)
    assert "module OrderService" in (tmp_path / "lib/order_service.rb").read_text()
    assert "/vendor/bundle/" in (tmp_path / ".gitignore").read_text()
    assert scaffold(tmp_path, layout) == []


def test_a_namespaced_package_scaffolds_one_module_per_segment(tmp_path: Path) -> None:
    """B212: `module Shop::Cart` raises NameError when `Shop` is not yet defined."""
    layout = resolve_layout(tmp_path, mode="new", language="ruby", package_name="Shop::Cart")
    scaffold(tmp_path, layout)
    assert (tmp_path / "lib/shop/cart.rb").read_text() == (
        "# frozen_string_literal: true\n\nmodule Shop\n  module Cart\n  end\nend\n"
    )
    assert "assert_kind_of Module, Shop::Cart" in (tmp_path / "test/cart_test.rb").read_text()


# ---- toolchain refusals (D2, D4) ------------------------------------------------------------------


def test_version_floor_refuses_with_the_version_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ruby, "ruby_version", lambda executable="ruby": (2, 6, 10))
    message = ruby.version_error()
    assert message is not None and "2.6.10" in message and "3.1" in message and "PATH" in message
    monkeypatch.setattr(ruby, "ruby_version", lambda executable="ruby": None)
    assert "needs `ruby`" in (ruby.version_error() or "")
    monkeypatch.setattr(ruby, "ruby_version", lambda executable="ruby": (3, 1, 0))
    assert ruby.version_error() is None


def test_project_error_refuses_a_rails_application(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from orchestrator.sdlc.testenv import ruby_project_error

    monkeypatch.setattr(ruby, "ruby_version", lambda executable="ruby": (3, 3, 0))
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    _write(tmp_path, {"config/application.rb": "class App < Rails::Application\nend\n", "Gemfile": ""})
    message = ruby_project_error(tmp_path, None)  # layout resolution refuses it first now (B213)
    assert message is not None and "Rails" in message and "database" in message


def test_project_error_needs_bundler_only_with_a_gemfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from orchestrator.sdlc.testenv import ruby_project_error

    monkeypatch.setattr(ruby, "ruby_version", lambda executable="ruby": (3, 3, 0))
    monkeypatch.setattr("shutil.which", lambda name: None if name == "bundle" else f"/usr/bin/{name}")
    layout = resolve_layout(tmp_path, mode="new", language="ruby", package_name="App")
    assert ruby_project_error(tmp_path, layout) is None
    (tmp_path / "Gemfile").write_text("source 'https://rubygems.org'\n")
    assert "bundle" in (ruby_project_error(tmp_path, layout) or "")


# ---- the diff stays the feature (D6) --------------------------------------------------------------


def test_tracked_lockfile_churn_is_restored(tmp_path: Path) -> None:
    _write(tmp_path, {"Gemfile": "gem 'rake'\n", "Gemfile.lock": "GEM\n  specs:\n"})
    _commit_all(tmp_path)
    (tmp_path / "Gemfile.lock").write_text("GEM\n  specs:\nPLATFORMS\n  arm64-darwin\n")
    assert ruby.restore_lockfile(tmp_path) is True
    assert (tmp_path / "Gemfile.lock").read_text() == "GEM\n  specs:\n"


def test_lockfile_kept_when_the_feature_adds_a_gem(tmp_path: Path) -> None:
    _write(tmp_path, {"Gemfile": "gem 'rake'\n", "Gemfile.lock": "GEM\n"})
    _commit_all(tmp_path)
    (tmp_path / "Gemfile").write_text("gem 'rake'\ngem 'money'\n")
    (tmp_path / "Gemfile.lock").write_text("GEM\n  money\n")
    assert ruby.restore_lockfile(tmp_path) is False
    assert "money" in (tmp_path / "Gemfile.lock").read_text()


def test_untracked_lockfile_is_left_alone(tmp_path: Path) -> None:
    _write(tmp_path, {"Gemfile": "gem 'rake'\n", ".gitignore": "/Gemfile.lock\n"})
    _commit_all(tmp_path)
    (tmp_path / "Gemfile.lock").write_text("GEM\n")
    assert ruby.restore_lockfile(tmp_path) is False
    assert (tmp_path / "Gemfile.lock").exists()


def test_vendored_gems_are_excluded_from_the_diff(tmp_path: Path) -> None:
    _write(tmp_path, {"Gemfile": "", "lib/a.rb": ""})
    _commit_all(tmp_path)
    _write(tmp_path, {"vendor/bundle/ruby/4.0.0/gems/x/lib/x.rb": ""})
    assert "vendor/" in _git(tmp_path, "status", "--porcelain")
    ruby.exclude_vendor_bundle(tmp_path)
    ruby.exclude_vendor_bundle(tmp_path)  # idempotent
    assert "vendor/" not in _git(tmp_path, "status", "--porcelain")
    exclude = Path(_git(tmp_path, "rev-parse", "--git-path", "info/exclude").strip())
    exclude = exclude if exclude.is_absolute() else tmp_path / exclude
    assert exclude.read_text().count("/vendor/bundle/") == 1
    assert ".gitignore" not in _git(tmp_path, "status", "--porcelain")


# ---- a gem's explicit file list carries the new files (B209) --------------------------------------

_HOE_GEM = {
    "Manifest.txt": "Manifest.txt\nREADME.md\nlib/parcel.rb\nlib/parcel/label.rb\ntest/test_parcel.rb\n",
    "README.md": "",
    "lib/parcel.rb": 'module Parcel\nend\n\nrequire "parcel/label"\n',
    "lib/parcel/label.rb": "module Parcel\n  class Label\n  end\nend\n",
    "test/test_parcel.rb": "",
}


def _add_feature(root: Path) -> None:
    _write(
        root,
        {
            "lib/parcel/box.rb": "module Parcel\n  class Box\n  end\nend\n",
            "test/test_parcel_box.rb": "",
            "notes/scratch.md": "",  # a directory the list never names: not shipped
        },
    )


def test_manifest_gets_each_new_file_in_sorted_order(tmp_path: Path) -> None:
    _write(tmp_path, _HOE_GEM)
    _commit_all(tmp_path)
    _add_feature(tmp_path)
    notes = ruby.sync_file_lists(tmp_path)
    assert (tmp_path / "Manifest.txt").read_text() == (
        "Manifest.txt\nREADME.md\nlib/parcel.rb\nlib/parcel/box.rb\nlib/parcel/label.rb\n"
        "test/test_parcel.rb\ntest/test_parcel_box.rb\n"
    )
    assert notes == ["Manifest.txt: added lib/parcel/box.rb, test/test_parcel_box.rb"]


def test_manifest_sync_is_idempotent_and_survives_the_proof_stash(tmp_path: Path) -> None:
    """The proof stage stashes the production change and re-runs the tests: the list must keep
    the stashed file, or the commit after the pop ships a gem without it."""
    _write(tmp_path, _HOE_GEM)
    _commit_all(tmp_path)
    _add_feature(tmp_path)
    ruby.sync_file_lists(tmp_path)
    once = (tmp_path / "Manifest.txt").read_text()
    ruby.sync_file_lists(tmp_path)
    assert (tmp_path / "Manifest.txt").read_text() == once
    _git(tmp_path, "stash", "push", "--include-untracked", "--quiet", "--", "lib/parcel/box.rb")
    ruby.sync_file_lists(tmp_path)
    _git(tmp_path, "stash", "pop", "--quiet")
    assert (tmp_path / "Manifest.txt").read_text() == once


def test_an_untracked_manifest_is_left_alone(tmp_path: Path) -> None:
    gem = dict(_HOE_GEM, **{".gitignore": "/Manifest.txt\n"})
    _write(tmp_path, gem)
    _commit_all(tmp_path)
    _add_feature(tmp_path)
    assert ruby.sync_file_lists(tmp_path) == []
    assert "box" not in (tmp_path / "Manifest.txt").read_text()


def test_a_hand_kept_multiline_files_array_gets_the_new_files(tmp_path: Path) -> None:
    spec = (
        'Gem::Specification.new do |s|\n  s.name = "parcel"\n  s.files = [\n    "README.md",\n'
        '    "lib/parcel.rb",\n    "lib/parcel/label.rb",\n  ]\nend\n'
    )
    _write(tmp_path, {k: v for k, v in _HOE_GEM.items() if k != "Manifest.txt"} | {"parcel.gemspec": spec})
    _commit_all(tmp_path)
    _add_feature(tmp_path)
    notes = ruby.sync_file_lists(tmp_path)
    assert (tmp_path / "parcel.gemspec").read_text() == spec.replace(
        '    "lib/parcel.rb",\n', '    "lib/parcel.rb",\n    "lib/parcel/box.rb",\n'
    )  # test/ is not in this list, so the test file is not added to it
    assert notes == ["parcel.gemspec files: added lib/parcel/box.rb"]


def test_a_generated_one_line_files_array_keeps_its_style(tmp_path: Path) -> None:
    spec = (
        "Gem::Specification.new do |s|\n"
        '  s.files = ["Manifest.txt".freeze, "lib/parcel.rb".freeze, "lib/parcel/label.rb".freeze, '
        '"test/test_parcel.rb".freeze]\nend\n'
    )
    _write(tmp_path, _HOE_GEM | {"parcel.gemspec": spec})
    _commit_all(tmp_path)
    _add_feature(tmp_path)
    ruby.sync_file_lists(tmp_path)
    assert (tmp_path / "parcel.gemspec").read_text() == spec.replace(
        '"lib/parcel.rb".freeze, ', '"lib/parcel.rb".freeze, "lib/parcel/box.rb".freeze, '
    ).replace(
        '"test/test_parcel.rb".freeze]', '"test/test_parcel.rb".freeze, "test/test_parcel_box.rb".freeze]'
    )
    assert ruby.sync_file_lists(tmp_path) == [
        "Manifest.txt: added lib/parcel/box.rb, test/test_parcel_box.rb",
        "parcel.gemspec files: added lib/parcel/box.rb, test/test_parcel_box.rb",
    ]


def test_a_globbing_gemspec_is_untouched(tmp_path: Path) -> None:
    spec = 'Gem::Specification.new do |s|\n  s.files = Dir["lib/**/*.rb", "README.md"]\nend\n'
    _write(tmp_path, {k: v for k, v in _HOE_GEM.items() if k != "Manifest.txt"} | {"parcel.gemspec": spec})
    _commit_all(tmp_path)
    _add_feature(tmp_path)
    assert ruby.sync_file_lists(tmp_path) == []
    assert (tmp_path / "parcel.gemspec").read_text() == spec


def test_a_files_array_spine_cannot_edit_is_named_not_rewritten(tmp_path: Path) -> None:
    spec = 'Gem::Specification.new do |s|\n  s.files = ["README.md", "lib/parcel.rb", *extra]\nend\n'
    _write(tmp_path, {k: v for k, v in _HOE_GEM.items() if k != "Manifest.txt"} | {"parcel.gemspec": spec})
    _commit_all(tmp_path)
    _add_feature(tmp_path)
    notes = ruby.sync_file_lists(tmp_path)
    assert (tmp_path / "parcel.gemspec").read_text() == spec
    assert len(notes) == 1 and "add lib/parcel/box.rb by hand" in notes[0]


def test_a_word_array_that_lists_lib_is_named_not_rewritten(tmp_path: Path) -> None:
    """B214: `%w[...]` is a literal list too; a new lib/ file is missing from it, and saying so is
    the difference between a warning and a gem that does not load."""
    spec = "Gem::Specification.new do |s|\n  s.files = %w[README.md lib/parcel.rb lib/parcel/label.rb]\nend\n"
    _write(tmp_path, {k: v for k, v in _HOE_GEM.items() if k != "Manifest.txt"} | {"parcel.gemspec": spec})
    _commit_all(tmp_path)
    _add_feature(tmp_path)
    notes = ruby.sync_file_lists(tmp_path)
    assert (tmp_path / "parcel.gemspec").read_text() == spec
    assert notes == ["parcel.gemspec files: Spine cannot edit this list -- add lib/parcel/box.rb by hand"]


def test_a_docs_only_word_array_stays_quiet(tmp_path: Path) -> None:
    """B214's own condition: a `%w[...]` naming only top-level documents never ships a lib/ file,
    so it is not flagged."""
    spec = "Gem::Specification.new do |s|\n  s.files = %w[README.md LICENSE]\nend\n"
    _write(tmp_path, {k: v for k, v in _HOE_GEM.items() if k != "Manifest.txt"} | {"parcel.gemspec": spec})
    _commit_all(tmp_path)
    _add_feature(tmp_path)
    assert ruby.sync_file_lists(tmp_path) == []
    assert (tmp_path / "parcel.gemspec").read_text() == spec


def test_a_word_array_beside_a_glob_stays_quiet(tmp_path: Path) -> None:
    """A measured gem shape, `%w[...]` plus a glob: the glob carries the new lib/ file, so
    "add it by hand" would be wrong advice -- even when the word list names a lib/ file too."""
    spec = (
        "Gem::Specification.new do |s|\n"
        '  s.files = %w[README.md lib/parcel.rb] + Dir["lib/parcel/**/*.rb"]\nend\n'
    )
    _write(tmp_path, {k: v for k, v in _HOE_GEM.items() if k != "Manifest.txt"} | {"parcel.gemspec": spec})
    _commit_all(tmp_path)
    _add_feature(tmp_path)
    assert ruby.sync_file_lists(tmp_path) == []
    assert (tmp_path / "parcel.gemspec").read_text() == spec


@pytest.mark.parametrize(
    "other",
    ['s.files = ["lib/parcel.rb", "README.md"]', "s.files = %w[lib/parcel.rb README.md]"],
    ids=["two-literal-lists", "a-literal-and-a-word-list"],
)
def test_two_files_lists_are_named_not_guessed(tmp_path: Path, other: str) -> None:
    """B214: with two `files =` lists Spine cannot tell which one ships; it says what to add."""
    spec = (
        "Gem::Specification.new do |s|\n"
        '  if ENV["X"]\n    s.files = ["lib/parcel.rb"]\n'
        f"  else\n    {other}\n"
        "  end\nend\n"
    )
    _write(tmp_path, {k: v for k, v in _HOE_GEM.items() if k != "Manifest.txt"} | {"parcel.gemspec": spec})
    _commit_all(tmp_path)
    _add_feature(tmp_path)
    notes = ruby.sync_file_lists(tmp_path)
    assert (tmp_path / "parcel.gemspec").read_text() == spec
    assert notes == ["parcel.gemspec files: Spine cannot edit this list -- add lib/parcel/box.rb by hand"]


def test_crlf_lists_keep_their_line_endings(tmp_path: Path) -> None:
    """B216: a one-entry change must not rewrite every line of a CRLF file."""
    manifest = _HOE_GEM["Manifest.txt"].replace("\n", "\r\n")
    spec = (
        'Gem::Specification.new do |s|\r\n  s.files = [\r\n    "Manifest.txt",\r\n    "lib/parcel.rb",\r\n'
        '    "lib/parcel/label.rb",\r\n  ]\r\nend\r\n'
    )
    _write_bytes(tmp_path, _HOE_GEM | {"Manifest.txt": manifest, "parcel.gemspec": spec})
    _commit_all(tmp_path)
    _add_feature(tmp_path)
    ruby.sync_file_lists(tmp_path)
    assert (tmp_path / "Manifest.txt").read_bytes() == (
        b"Manifest.txt\r\nREADME.md\r\nlib/parcel.rb\r\nlib/parcel/box.rb\r\nlib/parcel/label.rb\r\n"
        b"test/test_parcel.rb\r\ntest/test_parcel_box.rb\r\n"
    )
    assert (tmp_path / "parcel.gemspec").read_bytes() == spec.replace(
        '    "lib/parcel.rb",\r\n', '    "lib/parcel.rb",\r\n    "lib/parcel/box.rb",\r\n'
    ).encode()


def _write_bytes(root: Path, files: dict[str, str]) -> None:
    """Like `_write`, but with no newline translation: the bytes on disk are the string's."""
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())


def test_forget_files_takes_back_only_what_this_change_added(tmp_path: Path) -> None:
    """B211: a withdrawn new file leaves both lists; a file HEAD's list already held stays."""
    spec = (
        "Gem::Specification.new do |s|\n"
        '  s.files = ["Manifest.txt".freeze, "lib/parcel.rb".freeze, "lib/parcel/label.rb".freeze, '
        '"lib/parcel/old.rb".freeze]\nend\n'
    )
    stale = _HOE_GEM["Manifest.txt"] + "lib/parcel/old.rb\n"  # HEAD lists a file it lacks
    _write(tmp_path, _HOE_GEM | {"parcel.gemspec": spec, "Manifest.txt": stale})
    _commit_all(tmp_path)
    _add_feature(tmp_path)
    ruby.sync_file_lists(tmp_path)
    (tmp_path / "lib/parcel/box.rb").unlink()  # what the withdrawal's stash drop leaves
    assert ruby.forget_files(tmp_path, ["test/test_parcel_box.rb"]) == []  # still there: kept
    notes = ruby.forget_files(tmp_path, ["lib/parcel/box.rb", "lib/parcel/label.rb", "lib/parcel/old.rb"])
    assert (tmp_path / "Manifest.txt").read_text() == (
        _HOE_GEM["Manifest.txt"] + "lib/parcel/old.rb\ntest/test_parcel_box.rb\n"
    )  # label.rb and old.rb were in HEAD's list: not Spine's to remove; the test file stays
    assert (tmp_path / "parcel.gemspec").read_text() == spec
    assert notes == [
        "Manifest.txt: removed lib/parcel/box.rb",
        "parcel.gemspec files: removed lib/parcel/box.rb",
    ]
    assert ruby.forget_files(tmp_path, ["lib/parcel/box.rb"]) == []  # idempotent


async def test_a_withdrawn_file_leaves_the_gem_file_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B211 end to end: the coverage stage's withdrawal, with the Ruby hook the pipeline passes."""
    from types import SimpleNamespace

    from orchestrator.sdlc import feature_runner as fr

    _write(tmp_path, _HOE_GEM)
    _commit_all(tmp_path)
    _write(
        tmp_path,
        {
            "lib/parcel/box.rb": "module Parcel\n  class Box\n  end\nend\n",
            "lib/parcel/crate.rb": "module Parcel\n  class Crate\n  end\nend\n",
            "test/test_parcel_box.rb": "# box\n",
        },
    )

    class _SyncingRunner:  # what RubyTestRunner does first, every pass
        async def run(self, *, path: str) -> SimpleNamespace:
            ruby.sync_file_lists(Path(path))
            return SimpleNamespace(passed=True, returncode=0, output="")

    async def _no_type_errors(*_a: object, **_k: object) -> str:
        return ""

    monkeypatch.setattr(fr, "_typecheck_the_change", _no_type_errors)
    runner = _SyncingRunner()
    await runner.run(path=str(tmp_path))  # the earlier passes listed both new files
    log: list[str] = []
    changed = ["lib/parcel/box.rb", "lib/parcel/crate.rb", "test/test_parcel_box.rb"]
    gone = await fr._withdraw_untested_production(
        tmp_path, changed, ["lib/parcel/crate.rb"], runner, None, log.append,
        forget=get_toolchain("ruby").forget_files,
    )  # fmt: skip
    assert gone == ["lib/parcel/crate.rb"] and not (tmp_path / "lib/parcel/crate.rb").exists()
    manifest = (tmp_path / "Manifest.txt").read_text()
    assert "lib/parcel/crate.rb" not in manifest and "lib/parcel/box.rb" in manifest
    assert "[coverage] Manifest.txt: removed lib/parcel/crate.rb" in log


async def test_runner_syncs_the_file_list_before_it_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from orchestrator.sdlc.testrunner import RubyTestRunner

    _write(tmp_path, _HOE_GEM)
    _commit_all(tmp_path)
    _add_feature(tmp_path)
    monkeypatch.setattr(
        "orchestrator.sdlc.testrunner._exec_capture",
        _scripted({"-wc": (0, "Syntax OK\n"), "-e": (0, "2 runs, 2 assertions, 0 failures\n")}, []),
    )
    result = await RubyTestRunner().run(path=str(tmp_path))
    assert "lib/parcel/box.rb" in (tmp_path / "Manifest.txt").read_text()
    assert "# Manifest.txt: added lib/parcel/box.rb" in result.output


async def test_changed_files_skip_vendored_gems(tmp_path: Path) -> None:
    _write(tmp_path, {"lib/a.rb": "", "Gemfile": ""})
    _commit_all(tmp_path)
    _write(
        tmp_path, {"lib/a.rb": "# changed\n", "lib/b.rb": "", "vendor/bundle/x/y.rb": "", "README.md": "x"}
    )
    changed = await ruby.changed_ruby_files(tmp_path)
    assert [p.relative_to(tmp_path).as_posix() for p in changed] == ["lib/a.rb", "lib/b.rb"]


def test_bundle_argv_points_at_the_vendored_bundle_only_when_it_exists(tmp_path: Path) -> None:
    assert ruby.bundle_argv(tmp_path, "bundle", "exec", "rspec") == ("bundle", "exec", "rspec")
    (tmp_path / "vendor/bundle").mkdir(parents=True)
    argv = ruby.bundle_argv(tmp_path, "bundle", "exec", "rspec")
    assert argv[0] == "env" and argv[1] == f"BUNDLE_PATH={tmp_path / 'vendor/bundle'}"
    assert argv[2:] == ("bundle", "exec", "rspec")


# ---- test targeting -------------------------------------------------------------------------------


def test_owning_tests_mirror_the_source_path(tmp_path: Path) -> None:
    _write(tmp_path, _ZEITWERK_GEM)
    gear = tmp_path / "lib/acme/widgets/gear.rb"
    spec = tmp_path / "spec/acme/widgets/gear_spec.rb"
    assert ruby.owning_tests(gear, tmp_path, "rspec") == [spec]
    assert ruby.owning_tests(spec, tmp_path, "rspec") == [spec]  # a changed test owns itself
    assert ruby.owning_tests(tmp_path / "lib/acme/widgets/none.rb", tmp_path, "rspec") == []
    classic = tmp_path / "c"
    _write(classic, _CLASSIC_GEM)
    printer = classic / "lib/parcel/labels/printer.rb"
    assert ruby.owning_tests(printer, classic, "minitest") == [classic / "test/test_printer.rb"]


def test_owning_tests_follow_a_test_directory_and_flattened_names(tmp_path: Path) -> None:
    """Two conventions measured on real gems: a directory of specs, and Minitest's flat names."""
    _write(
        tmp_path,
        {
            "lib/acme/gear.rb": "",
            "spec/acme/gear/teeth_spec.rb": "",
            "spec/acme/gear/size_spec.rb": "",
            "spec/acme/gear/helpers.rb": "",
        },
    )
    owners = ruby.owning_tests(tmp_path / "lib/acme/gear.rb", tmp_path, "rspec")
    assert [p.name for p in owners] == ["size_spec.rb", "teeth_spec.rb"]
    flat = tmp_path / "flat"
    _write(flat, {"lib/parcel/label.rb": "", "test/test_parcel_label.rb": "", "test/test_parcel.rb": ""})
    assert ruby.owning_tests(flat / "lib/parcel/label.rb", flat, "minitest") == [
        flat / "test/test_parcel_label.rb"
    ]


async def test_an_existing_bundle_is_excluded_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A bundle an earlier run left is still kept out of this run's diff."""
    from orchestrator.sdlc.testenv import RubyToolEnvironment

    _write(tmp_path, {"Gemfile": "", "Gemfile.lock": "", "lib/a.rb": ""})
    _commit_all(tmp_path)
    _write(tmp_path, {"vendor/bundle/ruby/4.0.0/x.rb": ""})
    monkeypatch.setattr(ruby, "ruby_version", lambda executable="ruby": (3, 3, 0))
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")

    async def satisfied(argv: tuple[str, ...], *, cwd: str, timeout: float) -> tuple[int, str]:
        return 0, "The Gemfile's dependencies are satisfied"

    monkeypatch.setattr("orchestrator.sdlc.testrunner._exec_capture", satisfied)
    environment = RubyToolEnvironment()
    await environment.ensure(tmp_path)
    assert "vendor/bundle" in environment.describe()
    assert "vendor/" not in _git(tmp_path, "status", "--porcelain")


def _addable(root: Path) -> list[str]:
    """What `git add -A` -- the commit paths' staging -- would put in the commit."""
    return [line.split("'")[1] for line in _git(root, "add", "-A", "--dry-run").splitlines()]


def _excludes(root: Path) -> str:
    exclude = Path(_git(root, "rev-parse", "--git-path", "info/exclude").strip())
    exclude = exclude if exclude.is_absolute() else root / exclude
    return exclude.read_text() if exclude.is_file() else ""


def test_an_untracked_lockfile_stays_out_of_a_brownfield_diff(tmp_path: Path) -> None:
    """B217: a repository that tracks its Gemfile but not its lock chose not to ship one."""
    _write(tmp_path, {"Gemfile": 'gem "minitest"\n', ".gitignore": "/pkg/\n", "lib/a.rb": ""})
    _commit_all(tmp_path)
    assert ruby.exclude_untracked_lockfile(tmp_path)
    _write(tmp_path, {"Gemfile.lock": "GEM\n  specs:\n"})
    assert "Gemfile.lock" not in _addable(tmp_path)
    assert ruby.exclude_untracked_lockfile(tmp_path)  # B220: a repeat call still says it is excluded
    assert _excludes(tmp_path).splitlines().count("/Gemfile.lock") == 1
    assert ".gitignore" not in _git(tmp_path, "status", "--porcelain")


def test_a_greenfield_lockfile_is_still_committed(tmp_path: Path) -> None:
    """B217's edge: the scaffold is not committed before `ensure`, so its Gemfile is untracked
    and the lock it resolves offline ships with the change (USER_GUIDE)."""
    _write(tmp_path, {"README.md": ""})
    _commit_all(tmp_path)
    _write(tmp_path, {"Gemfile": 'gem "minitest"\n', "Gemfile.lock": "GEM\n"})
    assert not ruby.exclude_untracked_lockfile(tmp_path)
    assert "Gemfile.lock" in _addable(tmp_path)


@pytest.mark.parametrize(
    "files",
    [
        {"Gemfile": "", "Gemfile.lock": "GEM\n"},  # tracked: `restore_lockfile`'s case, not this one
        {"Gemfile": "", ".gitignore": "/Gemfile.lock\n"},  # the repository ignores it already
    ],
)
def test_a_tracked_or_ignored_lockfile_writes_no_exclude(tmp_path: Path, files: dict[str, str]) -> None:
    _write(tmp_path, files)
    _commit_all(tmp_path)
    assert not ruby.exclude_untracked_lockfile(tmp_path)
    assert "/Gemfile.lock" not in _excludes(tmp_path)


async def test_ensure_keeps_the_lock_it_resolves_out_of_the_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B217 through `ensure`: `bundle lock --local` writes the lock; nothing stages it."""
    from orchestrator.sdlc.testenv import RubyToolEnvironment

    _write(tmp_path, {"Gemfile": 'gem "minitest"\n', "lib/a.rb": ""})
    _commit_all(tmp_path)
    monkeypatch.setattr(ruby, "ruby_version", lambda executable="ruby": (3, 3, 0))
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")

    async def bundler(argv: tuple[str, ...], *, cwd: str, timeout: float) -> tuple[int, str]:
        if "lock" in argv:
            (tmp_path / "Gemfile.lock").write_text("GEM\n  specs:\n    minitest (5.25.1)\n")
        return 0, "The Gemfile's dependencies are satisfied"

    monkeypatch.setattr("orchestrator.sdlc.testrunner._exec_capture", bundler)
    environment = RubyToolEnvironment()
    await environment.ensure(tmp_path)
    assert (tmp_path / "Gemfile.lock").is_file()
    assert "Gemfile.lock" not in _addable(tmp_path)
    assert "untracked Gemfile.lock" in environment.describe()


def _base(root: Path) -> Path:
    """A Spine-style base clone: ``main`` has no Gemfile, branch ``gem`` tracks one (B220)."""
    base = root / "base"
    _write(base, {"README.md": ""})
    _git(base, "init", "-q", "-b", "main")  # named: stock git on Linux still starts on `master`
    _commit_all(base)
    _git(base, "switch", "-qc", "gem")
    _write(base, {"Gemfile": 'gem "minitest"\n', "lib/a.rb": ""})
    _git(base, "add", "-A")
    _git(base, "commit", "-qm", "gem")
    _git(base, "switch", "-q", "-")
    return base


def _run(base: Path, name: str, ref: str, parent: Path | None = None) -> Path:
    """A run's worktree: a linked worktree of the base, as ``WorkspaceManager.create`` makes."""
    path = (parent or base.parent) / name
    _git(base, "worktree", "add", "-q", "-b", name, str(path), ref)
    return path


def test_a_lock_exclusion_stays_in_its_own_run_worktree(tmp_path: Path) -> None:
    """B220: run worktrees share the base's ``info/exclude``; a brownfield run's exclusion
    must not drop a later greenfield run's lock (USER_GUIDE: it is committed)."""
    base = _base(tmp_path)
    brownfield = _run(base, "run1", "gem")
    assert ruby.exclude_untracked_lockfile(brownfield)
    _write(brownfield, {"Gemfile.lock": "GEM\n"})
    assert "Gemfile.lock" not in _addable(brownfield)
    greenfield = _run(base, "run2", "main")
    _write(greenfield, {"Gemfile": 'gem "minitest"\n', "Gemfile.lock": "GEM\n"})
    assert not ruby.exclude_untracked_lockfile(greenfield)
    assert "Gemfile.lock" in _addable(greenfield)
    assert "/Gemfile.lock" not in _excludes(base)  # the shared file is untouched


def test_every_brownfield_run_on_a_base_reports_its_own_exclusion(tmp_path: Path) -> None:
    """B220 (a): the second run on a base used to get ``False`` from Spine's own leftover line."""
    base = _base(tmp_path)
    for name in ("run1", "run2"):
        worktree = _run(base, name, "gem")
        assert ruby.exclude_untracked_lockfile(worktree)
        assert ruby.exclude_untracked_lockfile(worktree)  # and again within the run
        _write(worktree, {"Gemfile.lock": "GEM\n"})
        assert "Gemfile.lock" not in _addable(worktree)


@pytest.mark.parametrize("where", ["global", "relative", "include", "local", "system", "XDG_CONFIG_HOME"])
def test_a_run_worktree_keeps_the_users_global_ignores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """B220/D2: a worktree's own ``core.excludesFile`` replaces the one git would read otherwise,
    so that file's rules are carried over -- wherever it is configured, byte for byte."""
    runs = tmp_path / "runs"  # deeper than the base, so "relative to which?" has one answer
    home = runs / "home"
    home.mkdir(parents=True)
    rules = home / "ignore"
    rules.write_bytes(b"*.swp\n# caf\xe9")  # no final newline, a Latin-1 byte
    configs = {name: home / name for name in ("global", "system", "included")}
    for config in configs.values():
        config.write_text("")
    setting = f"[core]\n\texcludesFile = {rules}\n"
    if where in ("global", "system"):
        configs[where].write_text(setting)
    elif where == "relative":  # git reads a relative one from the worktree's top, not the base's
        configs["global"].write_text("[core]\n\texcludesFile = ../home/ignore\n")
    elif where == "include":
        configs["included"].write_text(setting)
        configs["global"].write_text(f"[include]\n\tpath = {configs['included']}\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(configs["global"]))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(configs["system"]))
    if where == "XDG_CONFIG_HOME":
        (tmp_path / "xdg" / "git").mkdir(parents=True)
        rules.rename(tmp_path / "xdg" / "git" / "ignore")
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "nowhere"))
    base = _base(tmp_path)
    if where == "local":  # the base clone's own config
        _git(base, "config", "core.excludesFile", str(rules))
    worktree = _run(base, "run1", "gem", runs)
    _write(worktree, {"notes.swp": ""})
    assert "notes.swp" not in _addable(worktree)
    assert ruby.exclude_untracked_lockfile(worktree)
    _write(worktree, {"Gemfile.lock": "GEM\n"})
    assert _addable(worktree) == []
    # a run's file that went missing is made again, global rules first -- never just the lock line
    (Path(_git(worktree, "rev-parse", "--absolute-git-dir").strip()) / "spine-exclude").unlink()
    assert ruby.exclude_untracked_lockfile(worktree)
    assert _addable(worktree) == []


def test_the_excludes_file_of_the_highest_scope_is_the_one_carried_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B220/D2: git reads one ``core.excludesFile`` -- the base clone's own beats the global one."""
    (tmp_path / "local-ignore").write_text("*.swp\n")
    (tmp_path / "global-ignore").write_text("*.tmp\n")
    (tmp_path / "gitconfig").write_text(f"[core]\n\texcludesFile = {tmp_path / 'global-ignore'}\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    base = _base(tmp_path)
    _git(base, "config", "core.excludesFile", str(tmp_path / "local-ignore"))
    worktree = _run(base, "run1", "gem")
    _write(worktree, {"notes.swp": "", "stray.tmp": ""})
    assert _addable(worktree) == ["stray.tmp"]  # git's own answer before the change ...
    assert ruby.exclude_untracked_lockfile(worktree)
    _write(worktree, {"Gemfile.lock": "GEM\n"})
    assert _addable(worktree) == ["stray.tmp"]  # ... and after it


def _config_lock_held(monkeypatch: pytest.MonkeyPatch, times: int, key: str = "") -> None:
    """Another run holds the base's config lock for the first ``times`` writes (git exits 255)
    -- of every key, or of ``key`` alone."""
    real, held = ruby._git_out, [times]

    def contended(root: Path, *args: str) -> tuple[int, str]:
        writes = args[:1] == ("config",) and "--get" not in args and (not key or key in args)
        if writes and held[0] > 0:
            held[0] -= 1
            return 255, ""
        return real(root, *args)

    monkeypatch.setattr(ruby, "_git_out", contended)
    monkeypatch.setattr("time.sleep", lambda seconds: None)


def test_a_config_lock_held_by_a_concurrent_run_is_waited_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B220 review B2: two runs reaching ``ensure`` together collide on the base's config lock;
    the loser used to fall back to the shared file and poison the base for every later run."""
    base = _base(tmp_path)
    worktree = _run(base, "run1", "gem")
    _config_lock_held(monkeypatch, 2)
    assert ruby.exclude_untracked_lockfile(worktree)
    _write(worktree, {"Gemfile.lock": "GEM\n"})
    assert "Gemfile.lock" not in _addable(worktree)
    assert "/Gemfile.lock" not in _excludes(base)


@pytest.mark.parametrize("key", ["extensions.worktreeConfig", "core.excludesFile"])
def test_a_config_lock_never_released_leaves_the_base_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    """B220 review B2: when the lock never frees, the lock stays visible -- reviewable in the
    diff -- rather than written where every later run on the base inherits it."""
    base = _base(tmp_path)
    worktree = _run(base, "run1", "gem")
    _config_lock_held(monkeypatch, 99, key)
    assert not ruby.exclude_untracked_lockfile(worktree)
    _write(worktree, {"Gemfile.lock": "GEM\n"})
    assert "Gemfile.lock" in _addable(worktree)
    assert "/Gemfile.lock" not in _excludes(base)
    git_dir = Path(_git(worktree, "rev-parse", "--absolute-git-dir").strip())
    assert not (git_dir / "spine-exclude").exists()


def test_a_base_with_per_worktree_config_on_is_not_written_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B220 review B2: the base's shared config is written once, by the first run; later runs
    read it, so they cannot collide on it."""
    base = _base(tmp_path)
    assert ruby.exclude_untracked_lockfile(_run(base, "run1", "gem"))
    _config_lock_held(monkeypatch, 99, "extensions.worktreeConfig")
    second = _run(base, "run2", "gem")
    assert ruby.exclude_untracked_lockfile(second)
    _write(second, {"Gemfile.lock": "GEM\n"})
    assert "Gemfile.lock" not in _addable(second)


def test_a_command_line_excludes_file_is_reported_not_assumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B220 review S2: a ``core.excludesFile`` on git's command line outranks the worktree's, so
    the run's file is never read; the result says what git says, not what was written."""
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.excludesFile")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(tmp_path / "elsewhere"))
    worktree = _run(_base(tmp_path), "run1", "gem")
    assert not ruby.exclude_untracked_lockfile(worktree)
    _write(worktree, {"Gemfile.lock": "GEM\n"})
    assert "Gemfile.lock" in _addable(worktree)


def test_a_plain_checkout_uses_its_own_info_exclude_and_keeps_its_config(tmp_path: Path) -> None:
    """B220/D4: only a linked worktree gets a per-worktree file; a plain clone's
    ``info/exclude`` is its own, and its config is never changed."""
    _write(tmp_path, {"Gemfile": 'gem "minitest"\n'})
    _commit_all(tmp_path)
    config = (tmp_path / ".git" / "config").read_text()
    assert ruby.exclude_untracked_lockfile(tmp_path)
    assert "/Gemfile.lock" in _excludes(tmp_path).splitlines()
    assert (tmp_path / ".git" / "config").read_text() == config


def test_without_per_worktree_config_the_exclusion_falls_back_to_the_shared_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B220: git older than 2.20 has no ``config --worktree``; the lock is still kept out,
    through the shared file, as before, and no half-made per-worktree file is left."""
    base = _base(tmp_path)
    worktree = _run(base, "run1", "gem")
    real = ruby._git_out

    def no_worktree_config(root: Path, *args: str) -> tuple[int, str]:
        return (129, "") if args[:2] == ("config", "--worktree") else real(root, *args)

    monkeypatch.setattr(ruby, "_git_out", no_worktree_config)
    assert ruby.exclude_untracked_lockfile(worktree)
    _write(worktree, {"Gemfile.lock": "GEM\n"})
    assert "Gemfile.lock" not in _addable(worktree)
    assert "/Gemfile.lock" in _excludes(base).splitlines()
    git_dir = Path(_git(worktree, "rev-parse", "--absolute-git-dir").strip())
    assert sorted(p.name for p in git_dir.iterdir() if "exclude" in p.name) == []


def test_a_non_utf8_exclude_file_is_kept_byte_for_byte(tmp_path: Path) -> None:
    """B220 (N4): a byte that is not UTF-8 in ``info/exclude`` raised from ``ensure``."""
    _write(tmp_path, {"Gemfile": ""})
    _commit_all(tmp_path)
    exclude = tmp_path / ".git" / "info" / "exclude"
    exclude.parent.mkdir(exist_ok=True)
    exclude.write_bytes(b"# caf\xe9\n")
    ruby.exclude_vendor_bundle(tmp_path)
    assert exclude.read_bytes() == b"# caf\xe9\n/vendor/bundle/\n"


async def test_ensure_in_a_run_worktree_reports_the_exclusion_every_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B220 through ``ensure``: a second ``ensure`` in the run still says the lock is kept out."""
    from orchestrator.sdlc.testenv import RubyToolEnvironment

    worktree = _run(_base(tmp_path), "run1", "gem")
    monkeypatch.setattr(ruby, "ruby_version", lambda executable="ruby": (3, 3, 0))
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")

    async def bundler(argv: tuple[str, ...], *, cwd: str, timeout: float) -> tuple[int, str]:
        if "lock" in argv:
            (worktree / "Gemfile.lock").write_text("GEM\n  specs:\n    minitest (5.25.1)\n")
        return 0, "The Gemfile's dependencies are satisfied"

    monkeypatch.setattr("orchestrator.sdlc.testrunner._exec_capture", bundler)
    for _ in range(2):
        environment = RubyToolEnvironment()
        await environment.ensure(worktree)
        assert "untracked Gemfile.lock" in environment.describe()
    assert "Gemfile.lock" not in _addable(worktree)


def test_test_files_per_framework(tmp_path: Path) -> None:
    _write(tmp_path, _CLASSIC_GEM)
    assert [p.name for p in ruby.test_files(tmp_path, "minitest")] == ["test_printer.rb"]
    _write(tmp_path, {"spec/x_spec.rb": "", "spec/spec_helper.rb": ""})
    assert [p.name for p in ruby.test_files(tmp_path, "rspec")] == ["x_spec.rb"]


@pytest.mark.parametrize(
    ("output", "framework", "count"),
    [
        ("395 examples, 0 failures\n", "rspec", 395),
        ("1 example, 1 failure\n", "rspec", 1),
        ("0 examples, 0 failures\n", "rspec", 0),
        ("No examples found.\n", "rspec", 0),
        ("164 runs, 323 assertions, 0 failures, 0 errors, 0 skips\n", "minitest", 164),
        ("12 tests, 30 assertions, 0 failures, 0 errors, 0 skips\n", "minitest", 12),  # minitest-reporters
        ("0 runs, 0 assertions, 0 failures, 0 errors, 0 skips\n", "minitest", 0),
        # B215: a skipped or pending example did not run, so it does not count
        ("3 examples, 0 failures, 3 pending\n", "rspec", 0),
        ("3 examples, 0 failures, 1 pending\n", "rspec", 2),
        ("2 runs, 0 assertions, 0 failures, 0 errors, 2 skips\n", "minitest", 0),
        ("5 runs, 9 assertions, 0 failures, 0 errors, 1 skips\n", "minitest", 4),
        ("Syntax OK\n", "minitest", None),
    ],
)
def test_summary_counts(output: str, framework: str, count: int | None) -> None:
    assert ruby.summary_count(output, framework) == count


def test_rubocop_runs_only_where_the_repository_chose_it(tmp_path: Path) -> None:
    """D7: `.rubocop.yml` **and** RuboCop in the bundle."""
    assert not ruby.rubocop_configured(tmp_path)
    (tmp_path / ".rubocop.yml").write_text("AllCops: {}\n")
    assert not ruby.rubocop_configured(tmp_path)
    (tmp_path / "Gemfile").write_text("gem 'rubocop', require: false\n")
    assert ruby.rubocop_configured(tmp_path)


def test_rubocop_in_the_bundle_without_a_config_does_not_run(tmp_path: Path) -> None:
    """D7's other half: the gem alone is not the repository choosing RuboCop."""
    _write(tmp_path, {"Gemfile": 'gem "rubocop"\n', "Gemfile.lock": "GEM\n  specs:\n    rubocop (1.69.0)\n"})
    assert not ruby.rubocop_configured(tmp_path)
    (tmp_path / ".rubocop.yml").write_text("AllCops: {}\n")
    assert ruby.rubocop_configured(tmp_path)


_LOCK = "GEM\n  remote: https://rubygems.org/\n  specs:\n{specs}\nPLATFORMS\n  ruby\n\nDEPENDENCIES\n{deps}\n"


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        # B219: text that merely mentions RuboCop is not RuboCop in the bundle.
        (
            {"Gemfile": 'source "https://rubygems.org"\ngem "minitest"\n# gem "rubocop", require: false\n'},
            False,
        ),
        (
            {
                "Gemfile": 'source "https://rubygems.org"\ngemspec\n',
                "b.gemspec": (
                    'Gem::Specification.new do |s|\n  s.name = "b"\n'
                    '  s.files = Dir["lib/**/*.rb"] - [".rubocop.yml"]\n'
                    '  s.add_development_dependency "minitest"\nend\n'
                ),
            },
            False,
        ),
        # `bundle exec` needs a Gemfile: a gemspec dependency alone cannot run it.
        ({"b.gemspec": 'Gem::Specification.new { |s| s.add_development_dependency "rubocop" }\n'}, False),
        (
            {
                "Gemfile": 'source "https://rubygems.org"\ngemspec\n',
                "b.gemspec": (
                    'Gem::Specification.new do |s|\n  s.add_development_dependency("rubocop", "~> 1")\nend\n'
                ),
            },
            True,
        ),
        ({"Gemfile": 'source "https://rubygems.org"\n  gem "rubocop-rspec"\n'}, True),
        # The gemspec counts only through the Gemfile's `gemspec` line, and never as a comment.
        (
            {
                "Gemfile": 'source "https://rubygems.org"\ngem "minitest"\n',
                "b.gemspec": 'Gem::Specification.new { |s| s.add_development_dependency "rubocop" }\n',
            },
            False,
        ),
        (
            {
                "Gemfile": 'source "https://rubygems.org"\ngemspec\n',
                "b.gemspec": 'Gem::Specification.new do |s|\n  # s.add_dependency "rubocop"\nend\n',
            },
            False,
        ),
        # Once Bundler has locked, the lock decides -- it is Bundler's own answer.
        (
            {
                "Gemfile": 'gem "rubocop"\n',
                "Gemfile.lock": _LOCK.format(specs="    minitest (5.25.1)", deps="  minitest"),
            },
            False,
        ),
        (
            {
                "Gemfile": 'gem "standard"\n',
                "Gemfile.lock": _LOCK.format(
                    specs=(
                        "    rubocop (1.69.0)\n      rubocop-ast (>= 1.36)\n    rubocop-ast (1.37.0)\n"
                        "    standard (1.43.0)\n      rubocop (~> 1.69)"
                    ),
                    deps="  standard",
                ),
            },
            True,
        ),
        (
            {
                "Gemfile": 'gem "x"\n',
                "Gemfile.lock": _LOCK.format(
                    specs="    rubocop-ast (1.37.0)\n    x (1.0)\n      rubocop-ast", deps="  x"
                ),
            },
            False,
        ),
    ],
)
def test_rubocop_in_the_bundle_reads_the_bundle_not_the_prose(
    tmp_path: Path, files: dict[str, str], expected: bool
) -> None:
    """B219: a comment, a `.rubocop.yml` file-list exclusion or a `rubocop-ast` spec is not RuboCop."""
    (tmp_path / ".rubocop.yml").write_text("AllCops: {}\n")
    _write(tmp_path, files)
    assert ruby.rubocop_configured(tmp_path) is expected


# ---- runner refusals, with a scripted capture ------------------------------------------------------


def _scripted(replies: dict[str, tuple[int, str]], seen: list[tuple[str, ...]]):  # type: ignore[no-untyped-def]
    async def capture(argv: tuple[str, ...], *, cwd: str, timeout: float) -> tuple[int, str]:
        if argv[0] == "git":  # the change set is real; only the Ruby tools are scripted
            return await exec_capture(argv, cwd=cwd, timeout=timeout)
        seen.append(argv)
        for needle, reply in replies.items():
            if needle in " ".join(argv):
                return reply
        return 0, ""

    return capture


async def test_runner_refuses_zero_examples(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from orchestrator.sdlc.testrunner import RubyTestRunner

    _write(tmp_path, _ZEITWERK_GEM)
    _commit_all(tmp_path)
    seen: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        "orchestrator.sdlc.testrunner._exec_capture",
        _scripted({"rspec": (0, "0 examples, 0 failures\n"), "-wc": (0, "Syntax OK\n")}, seen),
    )
    result = await RubyTestRunner().run(path=str(tmp_path))
    assert not result.passed and result.returncode == 5 and "empty" in result.output


async def test_runner_refuses_a_run_where_every_example_is_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B215: `xit` everywhere exits 0; nothing ran, so it is not a green."""
    from orchestrator.sdlc.testrunner import RubyTestRunner

    _write(tmp_path, _ZEITWERK_GEM)
    _commit_all(tmp_path)
    monkeypatch.setattr(
        "orchestrator.sdlc.testrunner._exec_capture",
        _scripted({"rspec": (0, "3 examples, 0 failures, 3 pending\n"), "-wc": (0, "Syntax OK\n")}, []),
    )
    result = await RubyTestRunner().run(path=str(tmp_path))
    assert not result.passed and result.returncode == 5 and "skipped or pending" in result.output


async def test_runner_names_a_test_unit_suite_instead_of_running_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D2: test-unit is not supported; the refusal says so rather than "no examples"."""
    from orchestrator.sdlc.testrunner import RubyTestRunner

    _write(
        tmp_path,
        {
            "lib/parcel.rb": "module Parcel\nend\n",
            "test/test_parcel.rb": 'require "test/unit"\n\nclass TestParcel < Test::Unit::TestCase\nend\n',
        },
    )
    _commit_all(tmp_path)
    seen: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        "orchestrator.sdlc.testrunner._exec_capture", _scripted({"-wc": (0, "Syntax OK\n")}, seen)
    )
    result = await RubyTestRunner().run(path=str(tmp_path))
    assert not result.passed and result.returncode == 5
    assert "test-unit" in result.output and "test/test_parcel.rb" in result.output
    assert not [argv for argv in seen if "-e" in argv]  # the suite never ran


async def test_runner_runs_owning_specs_then_the_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from orchestrator.sdlc.testrunner import RubyTestRunner

    _write(tmp_path, _ZEITWERK_GEM)
    _commit_all(tmp_path)
    (tmp_path / "lib/acme/widgets/gear.rb").write_text(
        "module Acme\n  module Widgets\n    class Gear; end\n  end\nend\n"
    )
    seen: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        "orchestrator.sdlc.testrunner._exec_capture",
        _scripted({"rspec": (0, "3 examples, 0 failures\n"), "-wc": (0, "Syntax OK\n")}, seen),
    )
    result = await RubyTestRunner().run(path=str(tmp_path))
    assert result.passed, result.output
    rspec_calls = [argv for argv in seen if "rspec" in argv]
    assert rspec_calls[0][-1].endswith("spec/acme/widgets/gear_spec.rb")
    assert rspec_calls[-1][-1] == "rspec"  # then the whole suite


async def test_runner_refuses_a_rails_application(tmp_path: Path) -> None:
    from orchestrator.sdlc.testrunner import RubyTestRunner

    _write(tmp_path, {"config/application.rb": "class App < Rails::Application\nend\n"})
    result = await RubyTestRunner().run(path=str(tmp_path))
    assert not result.passed and result.returncode == 2 and "Rails" in result.output


async def test_runner_refuses_a_rails_engine(tmp_path: Path) -> None:
    """B218: the runner is the last of the three refusals, and says the same sentence."""
    from orchestrator.sdlc.testrunner import RubyTestRunner

    _write(tmp_path, _engine("spec"))
    result = await RubyTestRunner().run(path=str(tmp_path))
    assert not result.passed and result.returncode == 2 and result.output == ruby.RAILS_REFUSAL


async def test_preflight_stops_on_a_syntax_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from orchestrator.sdlc.preflight import make_preflight_runner

    _write(tmp_path, _CLASSIC_GEM)
    _commit_all(tmp_path)
    (tmp_path / "lib/parcel/labels.rb").write_text("module PARCEL\n")
    seen: list[tuple[str, ...]] = []
    capture = _scripted({"-wc": (1, "labels.rb:2: syntax error, unexpected end-of-input\n")}, seen)
    result = await make_preflight_runner("ruby", capture=capture).run(path=str(tmp_path))
    assert not result.passed and "syntax error" in result.output
    assert any(argv[1:3] == ("-wc", str(tmp_path / "lib/parcel/labels.rb")) for argv in seen)


# ---- language resolution (§1: `auto` picked python on a Ruby repository) --------------------------


def test_auto_resolves_a_ruby_gem_to_ruby(tmp_path: Path) -> None:
    from orchestrator.sdlc.feature_runner import _resolve_language

    _write(tmp_path, _ZEITWERK_GEM | {"scripts/release.py": "print(1)\n"})
    assert _resolve_language(tmp_path, "auto") == "ruby"


def test_auto_prefers_ruby_by_file_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from orchestrator.sdlc.feature_runner import _resolve_language

    monkeypatch.setattr(
        "orchestrator.catalog.profile.language_file_counts", lambda root: {"ruby": 900, "python": 2}
    )
    assert _resolve_language(tmp_path, "auto") == "ruby"


def test_auto_resolves_a_rails_application_to_ruby_and_then_refuses_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ticket's own condition: `auto` names Ruby on a Rails app too -- the refusal (D2) comes
    from `project_error` with its reason, never from resolving to another language."""
    from orchestrator.sdlc.feature_runner import _resolve_language
    from orchestrator.sdlc.testenv import ruby_project_error

    _write(
        tmp_path,
        {
            "Gemfile": "gem 'rails'\n",
            "config/application.rb": "module Shop\n  class Application < Rails::Application\n  end\nend\n",
            "app/models/order.rb": "class Order < ApplicationRecord\nend\n",
            "app/controllers/orders_controller.rb": "class OrdersController < ApplicationController\nend\n",
            "app/javascript/application.js": "import '@hotwired/turbo-rails'\n",
            "spec/rails_helper.rb": "require 'spec_helper'\n",
        },
    )
    assert _resolve_language(tmp_path, "auto") == "ruby"
    monkeypatch.setattr(ruby, "ruby_version", lambda executable="ruby": (3, 3, 0))
    assert "Rails application" in (ruby_project_error(tmp_path, None) or "")
