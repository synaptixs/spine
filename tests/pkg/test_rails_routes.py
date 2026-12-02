"""PKG: Rails routes → ``Endpoint`` + ``EXPOSES`` (P3 of the Ruby-on-Rails track, SSPN-453 —
``ruby-rails-support-roadmap.md`` §3.3, D10/D11 and D24–D28).

The corpus (``corpus/ruby/rails_routes*``) pins the expansion and the refusals. These tests pin the
inflector, the counted gaps, and the route shapes the corpus does not carry. Every fixture is
hand-written (D15).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from orchestrator.pkg.extractor import RepoCodeExtractor
from orchestrator.pkg.facts import EdgeKind, FactBatch, NodeKind
from orchestrator.pkg.rails_inflect import camelize, pluralize, singularize

pytest.importorskip("tree_sitter_ruby", reason="install the 'ruby' extra")

from orchestrator.pkg.ruby_extractor import RubyExtractor  # noqa: E402


@pytest.mark.parametrize(
    ("singular", "plural"),
    [
        ("post", "posts"),
        ("status", "statuses"),
        ("address", "addresses"),
        ("category", "categories"),
        ("day", "days"),
        ("box", "boxes"),
        ("match", "matches"),
        ("person", "people"),
        ("child", "children"),
        ("equipment", "equipment"),
        ("datum", "data"),
        ("wolf", "wolves"),
        ("analysis", "analyses"),
        ("user_profile", "user_profiles"),
        ("quiz", "quizzes"),
    ],
)
def test_the_inflector_follows_rails_defaults(singular: str, plural: str) -> None:
    assert pluralize(singular) == plural
    assert singularize(plural) == singular


def test_camelize_turns_a_route_path_into_a_constant() -> None:
    assert camelize("admin/user_profiles") == "Admin::UserProfiles"
    assert camelize("api/v1/statuses") == "Api::V1::Statuses"


def _run(tmp_path: Path, files: dict[str, str]) -> tuple[FactBatch, RubyExtractor]:
    for rel, text in files.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    ruby = RubyExtractor()
    return RepoCodeExtractor(extractors=[ruby]).extract(tmp_path), ruby


def _endpoints(batch: FactBatch) -> set[str]:
    return {n.name for n in batch.nodes if n.kind is NodeKind.ENDPOINT}


def _exposes(batch: FactBatch) -> set[tuple[str, str]]:
    return {(e.src.removeprefix("rb:endpoint:"), e.dst) for e in batch.edges if e.kind is EdgeKind.EXPOSES}


def _routes(body: str) -> str:
    return "Rails.application.routes.draw do\n" + body + "end\n"


def test_the_on_option_and_a_bare_verb_inside_resources(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "config/routes.rb": _routes(
                "  resources :photos, only: [] do\n"
                "    get :preview, on: :member\n"
                "    get :search, on: :collection\n"
                "    get :tags\n"
                "  end\n"
            ),
            "app/controllers/photos_controller.rb": (
                "class PhotosController\n  def preview; end\n  def search; end\n  def tags; end\nend\n"
            ),
        },
    )
    assert _exposes(batch) == {
        ("GET /photos/{id}/preview", "rb:PhotosController#preview"),
        ("GET /photos/search", "rb:PhotosController#search"),
        ("GET /photos/{photo_id}/tags", "rb:PhotosController#tags"),
    }


def test_scope_paths_controller_blocks_and_transparent_blocks(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "config/routes.rb": _routes(
                '  scope "/v1" do\n'
                "    controller :sessions do\n"
                '      get "login" => :new\n'
                "    end\n"
                "    defaults format: :json do\n"
                "      constraints(id: /\\d+/) do\n"
                '        get "items/:id", to: "items#show"\n'
                "      end\n"
                "    end\n"
                "  end\n"
                "  namespace :api do\n    namespace :v2 do\n"
                '      resources :items, only: [:index], controller: "stock"\n    end\n  end\n'
            ),
            "app/controllers/sessions_controller.rb": "class SessionsController\n  def new; end\nend\n",
            "app/controllers/items_controller.rb": "class ItemsController\n  def show; end\nend\n",
            "app/controllers/api/v2/stock_controller.rb": (
                "module Api\n  module V2\n    class StockController\n"
                "      def index; end\n    end\n  end\nend\n"
            ),
        },
    )
    assert _exposes(batch) == {
        ("GET /v1/login", "rb:SessionsController#new"),
        ("GET /v1/items/{id}", "rb:ItemsController#show"),
        ("GET /api/v2/items", "rb:Api::V2::StockController#index"),
    }


def test_an_endpoint_lives_where_it_is_declared_even_in_a_drawn_file(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "config/routes.rb": _routes("  draw :admin\n"),
            "config/routes/admin.rb": '\n\nget "/health", to: "health#show"\n',
            "app/controllers/health_controller.rb": "class HealthController\n  def show; end\nend\n",
        },
    )
    [endpoint] = [n for n in batch.nodes if n.kind is NodeKind.ENDPOINT]
    assert endpoint.provenance is not None
    assert (endpoint.provenance.file, endpoint.provenance.line) == ("config/routes/admin.rb", 3)
    [edge] = [e for e in batch.edges if e.kind is EdgeKind.EXPOSES]
    assert edge.provenance is not None and edge.provenance.file == "config/routes/admin.rb"


def test_a_drawn_file_is_never_read_on_its_own(tmp_path: Path) -> None:
    """Without the `draw` that reaches it, its enclosing prefix is unknown (D28)."""
    batch, _ = _run(tmp_path, {"config/routes/orphan.rb": 'get "/x", to: "x#y"\n'})
    assert _endpoints(batch) == set()


def test_gaps_are_counted_by_kind(tmp_path: Path) -> None:
    _, ruby = _run(
        tmp_path,
        {
            "config/routes.rb": _routes(
                '  mount Web, at: "/web"\n'
                "  concern :c do\n    resources :notes\n  end\n"
                '  constraints(->(r) { true }) do\n    get "/b", to: "b#c"\n  end\n'
                '  get "/#{X}", to: "a#b"\n'
                '  match "/m", to: "a#b", via: :all\n'
                "  devise_for :users\n"
                "  draw :missing\n"
                "  draw name\n"
            ),
            "engines/e/config/routes.rb": "E::Engine.routes.draw do\n  resources :xs\nend\n",
        },
    )
    gaps = ruby.route_gaps
    assert gaps["mount"] == 1
    assert gaps["concern"] == 1
    assert gaps["lambda_constraint"] == 1
    assert gaps["computed"] == 1
    assert gaps["any_verb"] == 1
    assert gaps["unknown_dsl"] >= 1  # devise_for
    assert gaps["draw_missing"] == 2  # a literal name with no file, and a computed name
    assert gaps["engine"] == 1


def test_a_second_run_does_not_carry_routes_or_gaps(tmp_path: Path) -> None:
    ruby = RubyExtractor()
    one = tmp_path / "one"
    (one / "config").mkdir(parents=True)
    (one / "config/routes.rb").write_text(_routes('  get "/a", to: "a#b"\n  mount W, at: "/w"\n'))
    RepoCodeExtractor(extractors=[ruby]).extract(one)
    assert ruby.route_gaps["mount"] == 1

    two = tmp_path / "two"
    two.mkdir()
    (two / "x.rb").write_text("class X\nend\n")
    batch = RepoCodeExtractor(extractors=[ruby]).extract(two)
    assert _endpoints(batch) == set()
    assert ruby.route_gaps.get("mount", 0) == 0


def test_no_any_verb_endpoint_is_ever_emitted(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "config/routes.rb": _routes(
                '  match "/a", to: "a#b", via: [:get, :all]\n  match "/c", to: "a#b"\n'
            )
        },
    )
    assert _endpoints(batch) == set()


def test_verb_routes_take_their_target_from_scope_options_and_the_path(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "config/routes.rb": _routes(
                '  get "photos/search"\n'
                '  get "photos(/:page)", to: "photos#index"\n'
                '  scope controller: :pages do\n    get "help"\n  end\n'
                '  with_options to: "feeds#show" do\n    get "/rss"\n    get "/atom"\n  end\n'
            ),
            "app/controllers/photos_controller.rb": (
                "class PhotosController\n  def search; end\n  def index; end\nend\n"
            ),
            "app/controllers/pages_controller.rb": "class PagesController\n  def help; end\nend\n",
            "app/controllers/feeds_controller.rb": "class FeedsController\n  def show; end\nend\n",
        },
    )
    assert _exposes(batch) == {
        ("GET /photos/search", "rb:PhotosController#search"),
        ("GET /photos", "rb:PhotosController#index"),
        ("GET /help", "rb:PagesController#help"),
        ("GET /rss", "rb:FeedsController#show"),
        ("GET /atom", "rb:FeedsController#show"),
    }


def test_a_scope_inside_a_resource_or_controller_block_is_counted_not_guessed(tmp_path: Path) -> None:
    batch, ruby = _run(
        tmp_path,
        {
            "config/routes.rb": _routes(
                "  resources :posts, only: [] do\n    namespace :admin do\n      get :audit\n    end\n  end\n"
                '  controller :sessions do\n    scope "v1" do\n      get "login"\n    end\n  end\n'
                "  resources :tags, only: [] do\n"
                '    scope path: "x" do\n      get :y, to: "a#b"\n    end\n  end\n'
            ),
        },
    )
    assert _endpoints(batch) == set()
    assert ruby.route_gaps["unknown_dsl"] == 3


def test_a_draw_cycle_terminates_and_is_counted(tmp_path: Path) -> None:
    batch, ruby = _run(
        tmp_path,
        {
            "config/routes.rb": _routes("  draw :loop\n"),
            "config/routes/loop.rb": 'get "/x", to: "x#y"\ndraw :loop\n',
        },
    )
    assert _endpoints(batch) == {"GET /x"}
    assert ruby.route_gaps["draw_missing"] == 1


def test_only_a_config_routes_file_is_an_entry_point(tmp_path: Path) -> None:
    """Not `lib/legacy/routes.rb`, and not a drawn file that happens to be called `routes.rb`."""
    batch, _ = _run(
        tmp_path,
        {
            "lib/legacy/routes.rb": _routes('  get "/x", to: "x#y"\n'),
            "config/routes/routes.rb": _routes('  get "/y", to: "x#y"\n'),
        },
    )
    assert _endpoints(batch) == set()


def test_a_resource_block_is_defined_before_its_default_actions(tmp_path: Path) -> None:
    """Rails evaluates the block first, so its route wins a collision with a default action."""
    batch, ruby = _run(
        tmp_path,
        {
            "config/routes.rb": _routes(
                "  resources :photos, only: [:show] do\n"
                '    get ":id", to: "photos#preview", on: :collection\n  end\n'
            ),
            "app/controllers/photos_controller.rb": (
                "class PhotosController\n  def show; end\n  def preview; end\nend\n"
            ),
        },
    )
    assert _exposes(batch) == {("GET /photos/{id}", "rb:PhotosController#preview")}
    assert ruby.route_gaps["duplicate"] == 1


def test_a_module_only_scope_inside_a_resource_keeps_the_nesting(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "config/routes.rb": _routes(
                "  resources :statuses, only: [] do\n"
                "    scope module: :statuses do\n"
                "      resources :favourites, only: [:create]\n"
                "      post :pin\n"
                "    end\n"
                "  end\n"
            ),
            "app/controllers/statuses/favourites_controller.rb": (
                "module Statuses\n  class FavouritesController\n    def create; end\n  end\nend\n"
            ),
            "app/controllers/statuses_controller.rb": "class StatusesController\n  def pin; end\nend\n",
        },
    )
    assert _exposes(batch) == {
        ("POST /statuses/{status_id}/favourites", "rb:Statuses::FavouritesController#create")
    }
    assert "POST /statuses/{status_id}/pin" in _endpoints(batch)  # the endpoint, with no guessed handler
