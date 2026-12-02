"""PKG: the Ruby front-end maps Ruby source onto the universal facts (15th front-end; P1
comprehension of the Ruby-on-Rails track, SSPN-451 — ``ruby-rails-support-roadmap.md`` §3.1).

Every fixture here is hand-written (D15). tree-sitter-ruby is an optional extra, so the module
skips cleanly when it is absent.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from orchestrator.pkg.extractor import RepoCodeExtractor
from orchestrator.pkg.facts import Edge, EdgeKind, FactBatch, Node, NodeKind

pytest.importorskip("tree_sitter_ruby", reason="install the 'ruby' extra")

from orchestrator.pkg.ruby_extractor import RubyExtractor, zeitwerk_constant  # noqa: E402

USER_RB = """\
require "json"
require_relative "../../../lib/money"

module Admin
  class User < ApplicationRecord
    include Searchable
    extend Forwardable
    prepend Auditing
    attr_reader :name, :email
    attr_accessor "nickname"
    attr_writer(*FIELDS)

    def self.find(id, opts = {})
      super
    end

    class << self
      def build; end
    end

    def save
      x = 1
      x
    end

    def admin?; true; end
    def name=(value); end

    private def secret; end

    if ENV["DEBUG"]
      def debug_dump; end
    end

    define_method(:dynamic) { 1 }
    included do
      def from_a_block; end
    end
  end
end
"""


def _write(root: Path, rel: str, text: str) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def _repo(tmp_path: Path, files: dict[str, str]) -> FactBatch:
    for rel, text in files.items():
        _write(tmp_path, rel, text)
    return RepoCodeExtractor().extract(tmp_path)


def _ids(batch: FactBatch, kind: NodeKind) -> set[str]:
    return {n.id for n in batch.nodes if n.kind is kind and n.language == "ruby" and n.grounded}


def _edges(batch: FactBatch, kind: EdgeKind) -> set[tuple[str, str]]:
    return {(e.src, e.dst) for e in batch.edges if e.kind is kind}


# ---- §3.1: modules, types, methods, fields --------------------------------------------------


def test_a_file_is_a_module_keyed_on_its_repo_relative_path(tmp_path: Path) -> None:
    batch = _repo(tmp_path, {"app/models/admin/user.rb": USER_RB})
    assert "rb:app/models/admin/user.rb" in _ids(batch, NodeKind.MODULE)


def test_lexical_nesting_composes_the_constant_with_double_colons(tmp_path: Path) -> None:
    batch = _repo(tmp_path, {"app/models/admin/user.rb": USER_RB})
    assert {"rb:Admin", "rb:Admin::User"} <= _ids(batch, NodeKind.TYPE)
    contains = _edges(batch, EdgeKind.CONTAINS)
    # Every class/module declaration hangs off its file's Module (§3.1), so a namespace wrapper
    # reopened in a hundred files never becomes the only way back to a file.
    assert ("rb:app/models/admin/user.rb", "rb:Admin") in contains
    assert ("rb:app/models/admin/user.rb", "rb:Admin::User") in contains


def test_instance_and_singleton_methods_take_hash_and_dot_ids(tmp_path: Path) -> None:
    """D16: `rb:A::B#save` for an instance method, `rb:A::B.find` for a singleton one."""
    batch = _repo(tmp_path, {"app/models/admin/user.rb": USER_RB})
    funcs = _ids(batch, NodeKind.FUNCTION)
    assert {
        "rb:Admin::User.find",
        "rb:Admin::User.build",  # `class << self`
        "rb:Admin::User#save",
        "rb:Admin::User#admin?",
        "rb:Admin::User#name=",
        "rb:Admin::User#secret",  # `private def` still defines the method
        "rb:Admin::User#debug_dump",  # a conditional definition is still a definition
    } <= funcs
    assert ("rb:Admin::User", "rb:Admin::User#save") in _edges(batch, EdgeKind.CONTAINS)
    assert ("rb:Admin::User", "rb:Admin::User.find") in _edges(batch, EdgeKind.CONTAINS)


def test_metaprogrammed_and_block_scoped_definitions_emit_nothing(tmp_path: Path) -> None:
    """`define_method`, and a `def` inside a block (`included do`, `Class.new do`) — the block may
    be evaluated on any receiver, so the method's owner is not in the source."""
    batch = _repo(tmp_path, {"app/models/admin/user.rb": USER_RB})
    names = {n.name for n in batch.nodes if n.language == "ruby"}
    assert "dynamic" not in names
    assert "from_a_block" not in names


def test_literal_attr_macros_become_fields_and_a_splat_does_not(tmp_path: Path) -> None:
    batch = _repo(tmp_path, {"app/models/admin/user.rb": USER_RB})
    fields = _ids(batch, NodeKind.FIELD)
    assert {"rb:Admin::User#name", "rb:Admin::User#email", "rb:Admin::User#nickname"} <= fields
    assert not any("FIELDS" in f for f in fields)


def test_a_top_level_def_belongs_to_the_file_never_to_object(tmp_path: Path) -> None:
    batch = _repo(tmp_path, {"lib/tasks/helpers.rake": "def helper_task; end\n"})
    assert "rb:lib/tasks/helpers.rake#helper_task" in _ids(batch, NodeKind.FUNCTION)
    assert ("rb:lib/tasks/helpers.rake", "rb:lib/tasks/helpers.rake#helper_task") in _edges(
        batch, EdgeKind.CONTAINS
    )
    assert not any(n.id.startswith("rb:Object") for n in batch.nodes)


def test_compact_and_absolute_class_names(tmp_path: Path) -> None:
    src = "module Outer\n  class Admin::Thing; end\n  class ::Top; end\nend\nclass Api::V1::Base; end\n"
    batch = _repo(tmp_path, {"lib/shapes.rb": src})
    types = _ids(batch, NodeKind.TYPE)
    assert {"rb:Outer", "rb:Top", "rb:Api::V1::Base"} <= types
    assert "rb:Outer::Top" not in types
    # `Admin` is declared nowhere, so Ruby's `Admin` inside `Outer` is unknowable: refused (D34),
    # never the provisional `Outer::Admin::Thing` nor a guessed `Admin::Thing`.
    assert not {t for t in types if t.endswith("Admin::Thing")}


# ---- D17: a reopened class is one Type ------------------------------------------------------


def test_a_class_reopened_in_two_files_is_one_type_contained_by_both(tmp_path: Path) -> None:
    batch = _repo(
        tmp_path,
        {
            "lib/core_ext/string.rb": "class String\n  def shout; upcase; end\nend\n",
            "lib/more/string.rb": "class String\n  def whisper; downcase; end\nend\n",
        },
    )
    types = [n for n in batch.nodes if n.id == "rb:String"]
    assert len(types) == 1
    contains = _edges(batch, EdgeKind.CONTAINS)
    assert ("rb:lib/core_ext/string.rb", "rb:String") in contains
    assert ("rb:lib/more/string.rb", "rb:String") in contains
    assert {"rb:String#shout", "rb:String#whisper"} <= _ids(batch, NodeKind.FUNCTION)


# ---- IMPLEMENTS: superclass, include, extend, prepend ---------------------------------------


def test_superclass_and_mixins_are_implements_edges(tmp_path: Path) -> None:
    batch = _repo(tmp_path, {"app/models/admin/user.rb": USER_RB})
    impl = _edges(batch, EdgeKind.IMPLEMENTS)
    for target in ("rb:ApplicationRecord", "rb:Searchable", "rb:Forwardable", "rb:Auditing"):
        assert ("rb:Admin::User", target) in impl


def test_a_constant_resolves_through_the_lexical_nesting_first(tmp_path: Path) -> None:
    """Ruby looks a constant up in `Module.nesting` before the top level: inside `module Admin`,
    `BaseController` is `Admin::BaseController` when one is declared anywhere in the repo."""
    batch = _repo(
        tmp_path,
        {
            "app/controllers/admin/base_controller.rb": "module Admin\n  class BaseController; end\nend\n",
            "app/controllers/admin/users_controller.rb": (
                "module Admin\n  class UsersController < BaseController; end\nend\n"
            ),
            "app/controllers/base_controller.rb": "class BaseController; end\n",
        },
    )
    impl = _edges(batch, EdgeKind.IMPLEMENTS)
    assert ("rb:Admin::UsersController", "rb:Admin::BaseController") in impl
    assert ("rb:Admin::UsersController", "rb:BaseController") not in impl


def test_a_compact_declaration_does_not_put_its_prefix_in_the_nesting(tmp_path: Path) -> None:
    """`class Admin::UsersController < BaseController` — `Module.nesting` is only
    `[Admin::UsersController]`, so `BaseController` is the top-level one, not `Admin::`'s."""
    batch = _repo(
        tmp_path,
        {
            "app/controllers/admin/base_controller.rb": "module Admin\n  class BaseController; end\nend\n",
            "app/controllers/admin/users_controller.rb": (
                "class Admin::UsersController < BaseController; end\n"
            ),
            "app/controllers/base_controller.rb": "class BaseController; end\n",
        },
    )
    impl = _edges(batch, EdgeKind.IMPLEMENTS)
    assert ("rb:Admin::UsersController", "rb:BaseController") in impl
    assert ("rb:Admin::UsersController", "rb:Admin::BaseController") not in impl


def test_an_unknown_constant_becomes_an_external_type_as_written(tmp_path: Path) -> None:
    batch = _repo(tmp_path, {"app/models/post.rb": "class Post < ActiveRecord::Base; end\n"})
    assert ("rb:Post", "rb:ActiveRecord::Base") in _edges(batch, EdgeKind.IMPLEMENTS)
    ext = next(n for n in batch.nodes if n.id == "rb:ActiveRecord::Base")
    assert ext.external and ext.kind is NodeKind.TYPE


def test_computed_superclasses_and_non_constant_mixins_emit_nothing(tmp_path: Path) -> None:
    src = (
        "class Point < Struct.new(:x, :y); end\n"
        "class Shape < Class.new(Base); end\n"
        "module Util\n  extend self\n  include Module.new\nend\n"
    )
    batch = _repo(tmp_path, {"lib/point.rb": src})
    assert {"rb:Point", "rb:Shape", "rb:Util"} <= _ids(batch, NodeKind.TYPE)
    impl = {(s, d) for s, d in _edges(batch, EdgeKind.IMPLEMENTS) if s.startswith("rb:")}
    assert impl == set()
    assert not any(n.id in ("rb:self", "rb:Module") for n in batch.nodes)
    # `Struct.new(...)` in the header runs at load time: a call from the file (P2, D19/D21), never a
    # superclass edge.
    assert {(e.src, e.kind) for e in batch.edges if e.dst == "rb:Struct"} == {
        ("rb:lib/point.rb", EdgeKind.CALLS)
    }


# ---- require / require_relative --------------------------------------------------------------


def test_require_relative_joins_the_file_it_names(tmp_path: Path) -> None:
    batch = _repo(
        tmp_path,
        {"app/models/admin/user.rb": USER_RB, "lib/money.rb": "class Money; end\n"},
    )
    imports = _edges(batch, EdgeKind.IMPORTS)
    assert ("rb:app/models/admin/user.rb", "rb:lib/money.rb") in imports
    money = next(n for n in batch.nodes if n.id == "rb:lib/money.rb")
    assert money.grounded


def test_require_of_a_feature_joins_lib_and_otherwise_stays_external(tmp_path: Path) -> None:
    batch = _repo(
        tmp_path,
        {
            "lib/shop/cart.rb": "module Shop\n  class Cart; end\nend\n",
            "bin/run.rb": 'require "shop/cart"\nrequire "json"\n',
        },
    )
    imports = _edges(batch, EdgeKind.IMPORTS)
    assert ("rb:bin/run.rb", "rb:lib/shop/cart.rb") in imports
    assert ("rb:bin/run.rb", "rb:json") in imports
    assert next(n for n in batch.nodes if n.id == "rb:json").external


def test_a_require_feature_is_never_matched_by_basename_alone(tmp_path: Path) -> None:
    """`require "json"` must not land on an in-repo `app/serializers/json.rb`: Ruby finds a
    feature on `$LOAD_PATH` (`lib/`), never by searching the tree for a file of that name."""
    batch = _repo(
        tmp_path,
        {"app/serializers/json.rb": "class Json; end\n", "bin/run.rb": 'require "json"\n'},
    )
    assert ("rb:bin/run.rb", "rb:json") in _edges(batch, EdgeKind.IMPORTS)
    assert ("rb:bin/run.rb", "rb:app/serializers/json.rb") not in _edges(batch, EdgeKind.IMPORTS)


def test_a_spec_finds_its_helper_on_the_rspec_load_path(tmp_path: Path) -> None:
    """RSpec puts `spec/` on `$LOAD_PATH`: `require "rails_helper"` in a spec is `spec/rails_helper.rb`.
    From outside `spec/` the same feature is not on the path, so it stays external."""
    batch = _repo(
        tmp_path,
        {
            "spec/rails_helper.rb": "RSpec.configure { |c| c }\n",
            "spec/models/user_spec.rb": 'require "rails_helper"\n',
            "test/test_helper.rb": "def helper; end\n",
            "test/models/user_test.rb": 'require "test_helper"\n',
            "lib/tasks/run.rb": 'require "rails_helper"\n',
        },
    )
    imports = _edges(batch, EdgeKind.IMPORTS)
    assert ("rb:spec/models/user_spec.rb", "rb:spec/rails_helper.rb") in imports
    assert ("rb:test/models/user_test.rb", "rb:test/test_helper.rb") in imports
    assert ("rb:lib/tasks/run.rb", "rb:rails_helper") in imports


def test_a_computed_require_emits_nothing(tmp_path: Path) -> None:
    src = 'require "plugins/#{name}"\nrequire File.expand_path("x", __dir__)\nrequire path\n'
    batch = _repo(tmp_path, {"bin/run.rb": src})
    assert {(s, d) for s, d in _edges(batch, EdgeKind.IMPORTS) if s == "rb:bin/run.rb"} == set()


# ---- D12: file selection --------------------------------------------------------------------


def test_every_ruby_suffix_is_read(tmp_path: Path) -> None:
    batch = _repo(
        tmp_path,
        {
            "lib/tasks/db.rake": "def seed_all; end\n",
            "shop.gemspec": "def spec_version; end\n",
            "config.ru": "def rack_app; end\n",
            "app.rb": "def main; end\n",
        },
    )
    assert {
        "rb:lib/tasks/db.rake",
        "rb:shop.gemspec",
        "rb:config.ru",
        "rb:app.rb",
    } <= _ids(batch, NodeKind.MODULE)


def test_migrations_are_skipped_by_name_and_counted(tmp_path: Path) -> None:
    for rel in (
        "db/migrate/20240101_create_users.rb",
        "db/migrate/20240102_add_email.rb",
        "db/post_migrate/20240103_backfill.rb",
        "engines/billing/db/migrate/20240104_create_invoices.rb",
    ):
        _write(tmp_path, rel, "class CreateThing < ActiveRecord::Migration[7.1]\n  def change; end\nend\n")
    _write(tmp_path, "db/schema.rb", "ActiveRecord::Schema.define(version: 1) do\nend\n")
    _write(tmp_path, "app/models/migrate.rb", "class Migrate; end\n")  # a name, not the directory
    extractor = RepoCodeExtractor()
    batch = extractor.extract(tmp_path)
    modules = _ids(batch, NodeKind.MODULE)
    assert not any("/migrate/" in m or "post_migrate" in m for m in modules)
    assert {"rb:db/schema.rb", "rb:app/models/migrate.rb"} <= modules
    assert extractor.skipped_by_rule == {"db/migrate": 3, "db/post_migrate": 1}


def test_a_second_run_does_not_carry_the_first_run_s_skip_count(tmp_path: Path) -> None:
    _write(tmp_path, "db/migrate/1_a.rb", "class A; end\n")
    extractor = RepoCodeExtractor()
    extractor.extract(tmp_path)
    extractor.extract(tmp_path)
    assert extractor.skipped_by_rule == {"db/migrate": 1}


def test_pkg_extract_prints_the_migrations_it_skipped(tmp_path: Path) -> None:
    from orchestrator.cli import app

    _write(tmp_path, "db/migrate/1_a.rb", "class A; end\n")
    _write(tmp_path, "app/models/user.rb", "class User; end\n")
    result = CliRunner().invoke(app, ["pkg", "extract", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "skipped by name: db/migrate (1)" in result.output


def test_heredoc_ruby_is_text_not_declarations(tmp_path: Path) -> None:
    src = "class Gen\n  TEMPLATE = <<~RUBY\n    class Fake\n      def invented; end\n    end\n  RUBY\nend\n"
    batch = _repo(tmp_path, {"lib/gen.rb": src})
    assert "rb:Gen" in _ids(batch, NodeKind.TYPE)
    assert not any("Fake" in n.id or "invented" in n.id for n in batch.nodes)


# ---- D9: Zeitwerk ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rel", "expected"),
    [
        ("app/models/user.rb", "User"),
        ("app/models/admin/user.rb", "Admin::User"),
        ("app/controllers/api/v1/statuses_controller.rb", "Api::V1::StatusesController"),
        ("app/models/concerns/searchable.rb", "Searchable"),
        ("app/controllers/concerns/admin/auth.rb", "Admin::Auth"),
        ("lib/shop/cart_item.rb", "Shop::CartItem"),
        ("config/routes.rb", None),
        ("spec/models/user_spec.rb", None),
        ("lib/tasks/db.rake", None),
    ],
)
def test_zeitwerk_constant_follows_the_autoload_convention(rel: str, expected: str | None) -> None:
    assert zeitwerk_constant(rel) == expected


def test_zeitwerk_never_renames_a_class_whose_file_disagrees(tmp_path: Path) -> None:
    """D9: the path says `Widget`, the source says `Gadget` — the declared name wins, always."""
    extractor = RepoCodeExtractor()
    _write(tmp_path, "app/models/widget.rb", "class Gadget; end\n")
    batch = extractor.extract(tmp_path)
    assert "rb:Gadget" in _ids(batch, NodeKind.TYPE)
    assert "rb:Widget" not in {n.id for n in batch.nodes}
    ruby = next(e for e in extractor._by_suffix.values() if isinstance(e, RubyExtractor))
    assert ruby.name_source["rb:Gadget"] == "declared"


def test_a_reopened_class_points_at_its_autoload_home(tmp_path: Path) -> None:
    """D9 + D17: `User` reopened in `app/extensions/` (sorts first) and declared in
    `app/models/user.rb` — the Type's provenance is the file Zeitwerk would load it from."""
    extractor = RepoCodeExtractor()
    _write(tmp_path, "app/extensions/aaa_user_patch.rb", "class User\n  def patched; end\nend\n")
    _write(tmp_path, "app/models/user.rb", "class User\n  def save; end\nend\n")
    batch = extractor.extract(tmp_path)
    user = next(n for n in batch.nodes if n.id == "rb:User")
    assert user.provenance is not None and user.provenance.file == "app/models/user.rb"
    ruby = next(e for e in extractor._by_suffix.values() if isinstance(e, RubyExtractor))
    assert ruby.name_source["rb:User"] == "zeitwerk"


# ---- per-file determinism and isolation -----------------------------------------------------


def test_extraction_is_deterministic(tmp_path: Path) -> None:
    for rel, text in {"app/models/admin/user.rb": USER_RB, "lib/money.rb": "class Money; end\n"}.items():
        _write(tmp_path, rel, text)
    first = RepoCodeExtractor().extract(tmp_path)
    second = RepoCodeExtractor().extract(tmp_path)

    def key(b: FactBatch) -> tuple[list[str], list[tuple[str, str, str, str]]]:
        return sorted(n.id for n in b.nodes), sorted(e.key() for e in b.edges)

    assert key(first) == key(second)


def test_finalize_on_a_batch_without_pending_references_is_a_no_op() -> None:
    batch = FactBatch()
    batch.add_node(Node("py:m", NodeKind.MODULE, "m", "python"))
    batch.add_edge(Edge("py:m", "py:m", EdgeKind.IMPORTS))
    out = RubyExtractor().finalize(batch)
    assert {n.id for n in out.nodes} == {"py:m"}
