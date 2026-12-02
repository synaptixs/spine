"""PKG: the G14 review fixes on the Ruby front-end, calls, routes and models (P4R of the Ruby-on-Rails
track, SSPN-457 — ``ruby-rails-support-roadmap.md`` §4.5, D33–D36).

Each test pins one shape the maintainer review found stating a wrong fact, beside a positive control
showing the right fact still comes out — an absence-only test passes just as well when nothing is
emitted at all. Every fixture is hand-written (D15).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from orchestrator.pkg.data_layer_link import link_data_layer
from orchestrator.pkg.extractor import RepoCodeExtractor
from orchestrator.pkg.facts import EdgeKind, FactBatch, NodeKind

pytest.importorskip("tree_sitter_ruby", reason="install the 'ruby' extra")

from orchestrator.pkg.ruby_extractor import RubyExtractor  # noqa: E402


def _run(tmp_path: Path, files: dict[str, str]) -> tuple[FactBatch, RubyExtractor]:
    for rel, text in files.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    ruby = RubyExtractor()
    return RepoCodeExtractor(extractors=[ruby]).extract(tmp_path), ruby


def _edges(batch: FactBatch, kind: EdgeKind) -> set[tuple[str, str]]:
    return {(e.src, e.dst) for e in batch.edges if e.kind is kind}


def _ids(batch: FactBatch, kind: NodeKind) -> set[str]:
    return {n.id for n in batch.nodes if n.kind is kind}


# ---- #1 / D34: a compact class name inside a namespace ------------------------------------------


def test_a_compact_name_resolves_its_head_at_the_top_level_when_the_namespace_lacks_it(
    tmp_path: Path,
) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "lib/b.rb": "class B\nend\n",
            "lib/a.rb": "module A\n  class B::C\n    def go; end\n  end\nend\n",
        },
    )
    types = _ids(batch, NodeKind.TYPE)
    assert "rb:B::C" in types
    assert "rb:B::C#go" in _ids(batch, NodeKind.FUNCTION)
    assert "rb:A::B::C" not in types


def test_a_compact_name_takes_the_namespace_head_when_the_namespace_declares_it(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "lib/b.rb": "class B\nend\n",
            "lib/a/b.rb": "module A\n  class B\n  end\nend\n",
            "lib/a.rb": "module A\n  class B::C\n    def go; end\n  end\nend\n",
        },
    )
    assert "rb:A::B::C#go" in _ids(batch, NodeKind.FUNCTION)
    assert "rb:B::C" not in _ids(batch, NodeKind.TYPE)


def test_a_compact_name_whose_head_nothing_declares_is_refused_and_counted(tmp_path: Path) -> None:
    batch, ruby = _run(
        tmp_path,
        {"lib/a.rb": "module A\n  class B::C\n    def go; end\n  end\n  class D\n  end\nend\n"},
    )
    types = _ids(batch, NodeKind.TYPE)
    assert "rb:A::D" in types  # positive control: the rest of the file stands
    assert not {t for t in types if t.endswith("::C")}
    assert not {f for f in _ids(batch, NodeKind.FUNCTION) if f.endswith("#go")}
    assert ruby.refused_declarations["compact_unresolved"] == 1


def test_a_compact_name_whose_head_an_ancestor_declares_is_refused(tmp_path: Path) -> None:
    """D33 for the compact form: inside `class Foo < Base`, `Helper` may be `Base::Helper`."""
    batch, ruby = _run(
        tmp_path,
        {
            "lib/helper.rb": "class Helper\nend\n",
            "lib/base.rb": "class Base\n  class Helper\n  end\nend\n",
            "lib/foo.rb": "class Foo < Base\n  class Helper::X\n  end\nend\n",
            "lib/plain.rb": "class Plain\n  class Helper::Y\n  end\nend\n",
        },
    )
    types = _ids(batch, NodeKind.TYPE)
    assert "rb:Helper::Y" in types  # positive control: no ancestor, so `::Helper`
    assert not {t for t in types if t.endswith("Helper::X")}
    assert ruby.refused_declarations["compact_unresolved"] == 1


def test_a_rename_never_touches_a_name_that_only_shares_its_prefix(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "lib/b.rb": "class B\nend\n",
            "lib/a.rb": "module A\n  class B::C\n  end\nend\n",
            "lib/cd.rb": "class A::B::CD\n  def x; end\nend\n",
        },
    )
    assert "rb:B::C" in _ids(batch, NodeKind.TYPE)
    assert "rb:A::B::CD#x" in _ids(batch, NodeKind.FUNCTION)
    assert "rb:B::CD" not in _ids(batch, NodeKind.TYPE)


def test_a_zeitwerk_directory_is_a_namespace_for_a_compact_name(tmp_path: Path) -> None:
    """`app/controllers/admin/users/` makes Zeitwerk define `Admin::Users`, declared in no file."""
    batch, ruby = _run(
        tmp_path,
        {
            "app/controllers/admin/users/roles_controller.rb": (
                "module Admin\n  class Users::RolesController < ApplicationController\n    def show; end\n"
                "  end\nend\n"
            ),
        },
    )
    assert "rb:Admin::Users::RolesController#show" in _ids(batch, NodeKind.FUNCTION)
    assert ruby.refused_declarations["compact_unresolved"] == 0


def test_a_zeitwerk_namespace_stops_a_path_from_falling_through(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "app/models/users/thing.rb": "module Users\n  class Thing\n  end\nend\n",
            "app/models/admin/users/role.rb": "class Admin::Users::Role\nend\n",
            "lib/users/finder.rb": "module Users\n  class Finder\n    def self.run; end\n  end\nend\n",
            "app/services/admin/sync.rb": (
                "module Admin\n  class Sync\n    def go\n      Users::Finder.run\n    end\n  end\nend\n"
            ),
        },
    )
    assert not {c for c in _edges(batch, EdgeKind.CALLS) if c[0] == "rb:Admin::Sync#go"}


# ---- #2: multi-argument mixins ----------------------------------------------------------------------


def test_include_with_several_modules_searches_the_first_one_first(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "lib/k.rb": (
                "module MA\n  def x; end\nend\n"
                "module MB\n  def x; end\nend\n"
                "class K\n  include MA, MB\n  def go\n    x\n  end\nend\n"
            )
        },
    )
    calls = _edges(batch, EdgeKind.CALLS)
    assert ("rb:K#go", "rb:MA#x") in calls
    assert ("rb:K#go", "rb:MB#x") not in calls


def test_prepend_with_several_modules_searches_the_first_one_first(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "lib/k.rb": (
                "module PA\n  def x; end\nend\n"
                "module PB\n  def x; end\nend\n"
                "class K\n  prepend PA, PB\n  def x; end\n  def go\n    x\n  end\nend\n"
            )
        },
    )
    assert ("rb:K#go", "rb:PA#x") in _edges(batch, EdgeKind.CALLS)


# ---- #3: include inside `class << self` -------------------------------------------------------------


def test_include_in_the_singleton_class_extends_and_never_reaches_instances(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "lib/a.rb": (
                "module M\n  def helper; end\nend\n"
                "class A\n  class << self\n    include M\n  end\n"
                "  def go\n    helper\n  end\n"
                "  def self.run\n    helper\n  end\nend\n"
            )
        },
    )
    calls = _edges(batch, EdgeKind.CALLS)
    assert ("rb:A.run", "rb:M#helper") in calls  # positive control: the singleton side sees it
    assert ("rb:A#go", "rb:M#helper") not in calls


# ---- #4: a module the superclass already includes ---------------------------------------------------


def test_including_a_module_the_superclass_already_includes_does_not_move_it(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "lib/c.rb": (
                "module M\n  def x; end\nend\n"
                "class P0\n  include M\n  def x; end\nend\n"
                "class C0 < P0\n  include M\n  def go\n    x\n  end\nend\n"
            )
        },
    )
    calls = _edges(batch, EdgeKind.CALLS)
    assert ("rb:C0#go", "rb:P0#x") in calls
    assert ("rb:C0#go", "rb:M#x") not in calls


# ---- #5: blocks evaluated against another self ------------------------------------------------------


@pytest.mark.parametrize(
    "block",
    [
        "b.instance_eval { name }",
        "b.instance_exec(1) { |_| name }",
        "Klass.class_eval do\n      name\n    end",
        "Class.new do\n      name\n    end",
        "Struct.new(:a) do\n      name\n    end",
    ],
)
def test_a_bare_call_in_a_block_with_another_self_is_refused(tmp_path: Path, block: str) -> None:
    batch, ruby = _run(
        tmp_path,
        {
            "lib/r.rb": (
                "class Report\n  def name; end\n"
                f"  def build(b)\n    {block}\n    items.each {{ name }}\n  end\nend\n"
            )
        },
    )
    lines = {
        e.provenance.line
        for e in batch.edges
        if e.kind is EdgeKind.CALLS and e.provenance is not None and e.dst == "rb:Report#name"
    }
    # Positive control: the ordinary block's `name`, on the line after the other-self block, resolves.
    assert lines == {4 + block.count("\n") + 1}
    assert ruby.call_shapes["refused_block_self"] >= 1


# ---- #6: a file whose parse root is an error --------------------------------------------------------


def test_a_file_whose_parse_root_is_an_error_yields_no_structure(tmp_path: Path) -> None:
    broken = (
        "module Admin\n  class User\n    def ok; end\n    def broken(\n      x = [1, 2\n    end\n"
        "    def after; end\n  end\n  class Inner < Base\n    def i; end\n  end\nend\n"
    )
    batch, ruby = _run(tmp_path, {"lib/admin.rb": broken, "lib/fine.rb": "class Fine\n  def ok; end\nend\n"})
    functions = _ids(batch, NodeKind.FUNCTION)
    assert "rb:Fine#ok" in functions  # positive control
    assert not {f for f in functions if f.startswith("rb:lib/admin.rb#")}
    assert ruby.refused_declarations["parse_error_file"] == 1


# ---- #7: names the source does not give -------------------------------------------------------------


def test_a_class_inside_class_self_gets_no_made_up_name(tmp_path: Path) -> None:
    batch, ruby = _run(
        tmp_path,
        {
            "lib/o.rb": "class Outer\n  class << self\n    class Inner\n    end\n  end\n  class Real\n"
            "  end\nend\n"
        },
    )
    types = _ids(batch, NodeKind.TYPE)
    assert "rb:Outer::Real" in types
    assert "rb:Outer::Inner" not in types
    assert ruby.refused_declarations["class_in_singleton"] == 1


def test_def_on_a_constant_attaches_only_when_the_constant_names_the_enclosing_class(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "lib/u.rb": "class User\nend\n",
            "lib/admin.rb": "module Admin; end\nclass Admin::User\n  def User.make; end\nend\n",
            "lib/staff.rb": "module Staff\n  class User\n    def User.make; end\n  end\nend\n",
        },
    )
    functions = _ids(batch, NodeKind.FUNCTION)
    assert "rb:Staff::User.make" in functions
    assert "rb:Admin::User.make" not in functions


def test_a_path_whose_head_the_namespace_declares_never_falls_through_to_the_top_level(
    tmp_path: Path,
) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "lib/bar.rb": "class Bar\n  class Baz\n    def self.run; end\n  end\nend\n",
            "lib/a.rb": (
                "module A\n  class Bar\n  end\n"
                "  class X < Bar::Baz\n    def go\n      Bar::Baz.run\n    end\n  end\nend\n"
            ),
            "lib/b.rb": "module B\n  class Y < Bar::Baz\n    def go\n      Bar::Baz.run\n    end\n"
            "  end\nend\n",
        },
    )
    implements = _edges(batch, EdgeKind.IMPLEMENTS)
    calls = _edges(batch, EdgeKind.CALLS)
    assert ("rb:B::Y", "rb:Bar::Baz") in implements  # positive control: no `B::Bar`, so `::Bar`
    assert ("rb:B::Y#go", "rb:Bar::Baz.run") in calls
    assert ("rb:A::X", "rb:Bar::Baz") not in implements
    assert not {c for c in calls if c[0] == "rb:A::X#go" and c[1].startswith("rb:Bar::Baz")}


# ---- #8: the two-file ambiguity rule with an external module ----------------------------------------


@pytest.mark.parametrize(("local_file", "gem_file"), [("a.rb", "b.rb"), ("b.rb", "a.rb")])
def test_a_reopened_class_with_an_external_include_in_another_file_is_ambiguous(
    tmp_path: Path, local_file: str, gem_file: str
) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "lib/local.rb": "module Local\n  def rank; end\nend\n",
            f"lib/r/{local_file}": "class R\n  include Local\n  def go\n    rank\n  end\nend\n",
            f"lib/r/{gem_file}": "class R\n  include SomeGem::Ranking\nend\n",
        },
    )
    assert ("rb:R#go", "rb:Local#rank") not in _edges(batch, EdgeKind.CALLS)


def test_the_last_include_in_one_file_still_wins_over_an_external_one(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "lib/local.rb": "module Local\n  def rank; end\nend\n",
            "lib/r.rb": "class R\n  include SomeGem::Ranking\n  include Local\n  def go\n    rank\n"
            "  end\nend\n",
        },
    )
    assert ("rb:R#go", "rb:Local#rank") in _edges(batch, EdgeKind.CALLS)


# ---- S1 / D33: constant lookup through ancestors ----------------------------------------------------


def test_a_constant_an_ancestor_declares_is_refused_not_bound_to_the_top_level(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "lib/helper.rb": "class Helper\n  def self.run; end\nend\n",
            "lib/base.rb": "class Base\n  class Helper\n    def self.run; end\n  end\nend\n",
            "lib/foo.rb": (
                "class Foo < Base\n  class Bar < Helper\n  end\n  def go\n    Helper.run\n  end\nend\n"
            ),
            "lib/plain.rb": "class Plain\n  class Bar < Helper\n  end\n  def go\n    Helper.run\n  end\n"
            "end\n",
        },
    )
    calls = _edges(batch, EdgeKind.CALLS)
    implements = _edges(batch, EdgeKind.IMPLEMENTS)
    assert ("rb:Plain#go", "rb:Helper.run") in calls  # positive control
    assert ("rb:Plain::Bar", "rb:Helper") in implements
    assert not {c for c in calls if c[0] == "rb:Foo#go" and "Helper" in c[1]}
    assert not {i for i in implements if i[0] == "rb:Foo::Bar"}


# ---- S4: an attribute and a method of one name ------------------------------------------------------


def test_a_def_and_an_attr_reader_of_one_name_keep_the_function_and_bind_no_call(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "lib/t.rb": (
                "class T\n  attr_reader :name\n  def name; end\n  def label; end\n"
                "  def go\n    name\n    label\n  end\nend\n"
            )
        },
    )
    kinds = {n.id: n.kind for n in batch.nodes}
    calls = _edges(batch, EdgeKind.CALLS)
    assert kinds["rb:T#name"] is NodeKind.FUNCTION
    assert ("rb:T#go", "rb:T#label") in calls  # positive control
    assert ("rb:T#go", "rb:T#name") not in calls


# ---- S5: process globals and `||=` constants are values ---------------------------------------------


def test_process_globals_and_or_assigned_constants_are_values_not_types(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "lib/cli.rb": (
                "class Cli\n  LIMIT ||= 5\n"
                '  def go\n    ENV.fetch("X")\n    ARGV.first\n    STDOUT.puts\n    LIMIT.times\n'
                '    JSON.parse("{}")\n  end\nend\n'
            )
        },
    )
    calls = _edges(batch, EdgeKind.CALLS)
    assert ("rb:Cli#go", "rb:JSON") in calls  # positive control: a real class constant
    assert not {c for c in calls if c[1] in ("rb:ENV", "rb:ARGV", "rb:STDOUT", "rb:LIMIT", "rb:Cli::LIMIT")}


# ---- N: the depth limit is counted ------------------------------------------------------------------


def test_a_call_chain_past_the_depth_limit_is_counted(tmp_path: Path) -> None:
    chain = "a" + ".b" * 4000
    _, ruby = _run(tmp_path, {"lib/deep.rb": f"class Deep\n  def go\n    {chain}\n  end\nend\n"})
    assert ruby.call_shapes["refused_depth"] == 1


# ---- #9–11: route options -----------------------------------------------------------------------------


_POSTS = "class PostsController < ApplicationController\n  def preview; end\n  def index; end\nend\n"


def _routes(
    tmp_path: Path, routes: str, extra: dict[str, str] | None = None
) -> tuple[FactBatch, RubyExtractor]:
    return _run(
        tmp_path,
        {
            "config/routes.rb": f"Rails.application.routes.draw do\n{routes}end\n",
            "app/controllers/posts_controller.rb": _POSTS,
            **(extra or {}),
        },
    )


def _endpoints(batch: FactBatch) -> set[str]:
    return {n.name for n in batch.nodes if n.kind is NodeKind.ENDPOINT}


def test_on_new_routes_under_the_new_path(tmp_path: Path) -> None:
    batch, _ = _routes(tmp_path, "  resources :posts, only: [] do\n    get :preview, on: :new\n  end\n")
    assert _endpoints(batch) == {"GET /posts/new/preview"}
    assert ("rb:endpoint:GET /posts/new/preview", "rb:PostsController#preview") in _edges(
        batch, EdgeKind.EXPOSES
    )


def test_a_leading_slash_controller_ignores_the_namespace(tmp_path: Path) -> None:
    batch, _ = _routes(
        tmp_path,
        '  namespace :admin do\n    get "x", to: "/posts#preview"\n    get "y", to: "posts#preview"\n  end\n',
        {
            "app/controllers/admin/posts_controller.rb": (
                "module Admin\n  class PostsController < ApplicationController\n    def preview; end\n"
                "  end\nend\n"
            )
        },
    )
    exposes = _edges(batch, EdgeKind.EXPOSES)
    assert ("rb:endpoint:GET /admin/x", "rb:PostsController#preview") in exposes
    assert ("rb:endpoint:GET /admin/y", "rb:Admin::PostsController#preview") in exposes  # control


@pytest.mark.parametrize(
    "route",
    [
        '  resources :photos, path_names: { new: "make" }\n',
        '  resources :posts, only: [] do\n    root to: "posts#index"\n  end\n',
        "  namespace :admin, shallow: true do\n    resources :posts\n  end\n",
        '  scope shallow_path: "s" do\n    resources :posts\n  end\n',
        "  resources :posts, format: true\n",
        '  get "z", to: "posts#index", anchor: false\n',
        "  resources :posts, only: [] do\n    get :preview, on: :bogus\n  end\n",
        "  resources :posts, shallow: SHALLOW\n",
    ],
)
def test_a_route_option_that_may_change_the_path_is_refused_and_counted(tmp_path: Path, route: str) -> None:
    batch, ruby = _routes(tmp_path, route + '  get "ok", to: "posts#index"\n')
    assert _endpoints(batch) == {"GET /ok"}  # positive control: the plain route beside it stands
    assert ruby.route_gaps["path_unknown"] == 1


def test_path_neutral_options_are_still_read(tmp_path: Path) -> None:
    batch, ruby = _routes(
        tmp_path,
        '  resources :posts, only: :index, as: "articles", format: false, defaults: { format: "json" }\n'
        "  resources :tags, only: :index, format: 'html'\n",
    )
    assert _endpoints(batch) == {"GET /posts", "GET /tags"}
    assert ruby.route_gaps["path_unknown"] == 0


def test_shallow_false_turns_shallow_off_for_one_resource(tmp_path: Path) -> None:
    batch, _ = _routes(
        tmp_path,
        "  shallow do\n    resources :posts, only: [] do\n"
        "      resources :comments, only: :show, shallow: false\n    end\n  end\n",
    )
    assert _endpoints(batch) == {"GET /posts/{post_id}/comments/{id}"}


def test_percent_literal_arrays_are_literals(tmp_path: Path) -> None:
    batch, _ = _routes(
        tmp_path, "  resources :posts, only: %i[index show]\n  resources :tags, except: %w[destroy]\n"
    )
    endpoints = _endpoints(batch)
    assert {"GET /posts", "GET /posts/{id}"} <= endpoints
    assert "POST /posts" not in endpoints
    assert "DELETE /tags/{id}" not in endpoints
    assert "POST /tags" in endpoints


def test_resources_expands_to_rails_eight_default_routes(tmp_path: Path) -> None:
    batch, _ = _routes(tmp_path, "  resources :posts\n")
    assert _endpoints(batch) == {
        "GET /posts",
        "POST /posts",
        "GET /posts/new",
        "GET /posts/{id}/edit",
        "GET /posts/{id}",
        "PATCH /posts/{id}",
        "PUT /posts/{id}",
        "DELETE /posts/{id}",
    }


def test_the_controller_and_action_option_form_names_the_handler(tmp_path: Path) -> None:
    batch, _ = _routes(tmp_path, '  get "p", controller: "posts", action: "preview"\n')
    assert ("rb:endpoint:GET /p", "rb:PostsController#preview") in _edges(batch, EdgeKind.EXPOSES)


# ---- #12 / D35, #13 / D36, S2, S3: models -------------------------------------------------------------


_AR = {
    "app/models/application_record.rb": "class ApplicationRecord < ActiveRecord::Base\n"
    "  primary_abstract_class\nend\n"
}


def _entities(batch: FactBatch) -> dict[str, str]:
    return {n.id: n.name for n in batch.nodes if n.kind is NodeKind.ENTITY}


def test_an_external_entity_is_named_by_its_class_and_never_merges_onto_a_table(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            **_AR,
            "app/models/application.rb": "class Application < ApplicationRecord\nend\n",
            "app/models/token.rb": (
                "class Token < ApplicationRecord\n"
                '  belongs_to :oauth_app, class_name: "Vendor::Application"\n'
                "  belongs_to :application\nend\n"
            ),
            "db/schema.rb": (
                "ActiveRecord::Schema[8.1].define(version: 1) do\n"
                '  create_table "applications" do |t|\n    t.string "name"\n  end\n'
                '  create_table "tokens" do |t|\n    t.bigint "application_id"\n  end\n'
                "end\n"
            ),
        },
    )
    assert _entities(batch)["rb:entity:Vendor::Application"] == "::Vendor::Application"
    linked = link_data_layer(batch)
    refs = _edges(linked, EdgeKind.REFERENCES)
    assert ("sql:tokens", "sql:applications") in refs  # positive control: the in-repo `Application`
    assert ("sql:tokens", "rb:entity:Vendor::Application") in refs
    assert {n.id for n in linked.nodes if n.id == "rb:entity:Vendor::Application"}


def test_a_model_nested_in_a_model_takes_its_parents_singular_table_as_prefix(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            **_AR,
            "app/models/post.rb": (
                "class Post < ApplicationRecord\n  class Comment < ApplicationRecord\n  end\nend\n"
            ),
            "app/models/shelf.rb": "class Shelf\n  class Book < ApplicationRecord\n  end\nend\n",
            "app/models/admin.rb": (
                'module Admin\n  def self.table_name_prefix\n    "admin_"\n  end\n'
                "  class Post < ApplicationRecord\n    class Comment < ApplicationRecord\n    end\n"
                "  end\nend\n"
            ),
        },
    )
    names = _entities(batch)
    assert names["rb:entity:Post::Comment"] == "post_comments"
    assert names["rb:entity:Shelf::Book"] == "books"  # a plain-class parent adds nothing
    assert names["rb:entity:Admin::Post"] == "admin_posts"
    assert names["rb:entity:Admin::Post::Comment"] == "admin_post_comments"


@pytest.mark.parametrize(
    "body",
    [
        "  self.table_name = TABLE\n",
        '  def self.table_name_prefix\n    "x_"\n  end\n',
        "  self.pluralize_table_names = false\n",
        '  self.table_name_prefix = "x_"\n',
        '  self.table_name_suffix = "_x"\n',
    ],
)
def test_a_table_name_the_source_does_not_fix_is_counted_and_left_unmatchable(
    tmp_path: Path, body: str
) -> None:
    batch, ruby = _run(
        tmp_path,
        {
            **_AR,
            "app/models/foo.rb": f"class Foo < ApplicationRecord\n{body}end\n",
            "app/models/bar.rb": 'class Bar < ApplicationRecord\n  self.table_name = "legacy_bars"\nend\n',
        },
    )
    names = _entities(batch)
    assert names["rb:entity:Bar"] == "legacy_bars"  # positive control: a literal name is read
    assert names["rb:entity:Foo"] == "::Foo"
    assert ruby.orm_gaps["table_name_unknown"] == 1


def test_associations_inside_a_block_are_counted(tmp_path: Path) -> None:
    _, ruby = _run(
        tmp_path,
        {
            **_AR,
            "app/models/concerns/taggable.rb": (
                "module Taggable\n  extend ActiveSupport::Concern\n  included do\n    has_many :taggings\n"
                "    belongs_to :owner\n  end\nend\n"
            ),
            "app/models/post.rb": (
                "class Post < ApplicationRecord\n  with_options dependent: :destroy do\n"
                "    has_many :comments\n  end\n  has_many :likes\nend\n"
            ),
        },
    )
    assert ruby.orm_gaps["in_block"] == 3
