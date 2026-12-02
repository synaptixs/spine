"""PKG: ActiveRecord models and ``db/schema.rb`` (P4 of the Ruby-on-Rails track, SSPN-454 —
``ruby-rails-support-roadmap.md`` §3.4, D10 and D29–D32).

The corpus (``corpus/ruby/rails_models*``) pins models, associations and the schema. These tests pin
reconciliation through ``link_data_layer``, the counted gaps, table naming and the shapes the corpus does
not carry. Every fixture is hand-written (D15).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from orchestrator.pkg.data_layer_link import link_data_layer
from orchestrator.pkg.extractor import RepoCodeExtractor
from orchestrator.pkg.facts import EdgeKind, FactBatch, NodeKind
from orchestrator.pkg.rails_inflect import underscore

pytest.importorskip("tree_sitter_ruby", reason="install the 'ruby' extra")

from orchestrator.pkg.rails_orm import default_table  # noqa: E402
from orchestrator.pkg.ruby_extractor import RubyExtractor  # noqa: E402


@pytest.mark.parametrize(
    ("word", "snake"),
    [("MediaAttachment", "media_attachment"), ("OAuthToken", "o_auth_token"), ("HTMLParser", "html_parser")],
)
def test_underscore_follows_rails(word: str, snake: str) -> None:
    assert underscore(word) == snake


def test_default_table_is_demodulized_underscored_and_pluralized() -> None:
    assert default_table("Admin::ActionLog") == "action_logs"
    assert default_table("Address") == "addresses"
    assert default_table("Person") == "people"


def _run(tmp_path: Path, files: dict[str, str]) -> tuple[FactBatch, RubyExtractor]:
    for rel, text in files.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    ruby = RubyExtractor()
    return RepoCodeExtractor(extractors=[ruby]).extract(tmp_path), ruby


_BASE = {
    "app/models/application_record.rb": "class ApplicationRecord < ActiveRecord::Base\n"
    "  primary_abstract_class\nend\n"
}


def test_models_reconcile_onto_schema_tables_by_their_rails_table_name(tmp_path: Path) -> None:
    """`Address` ↔ `addresses` misses data_layer_link's one-`s` singularizer;
    the table name meets it."""
    batch, _ = _run(
        tmp_path,
        {
            **_BASE,
            "app/models/address.rb": "class Address < ApplicationRecord\n  belongs_to :account\nend\n",
            "app/models/account.rb": "class Account < ApplicationRecord\n  has_many :addresses\nend\n",
            "db/schema.rb": (
                "ActiveRecord::Schema[8.1].define(version: 1) do\n"
                '  create_table "addresses" do |t|\n    t.bigint "account_id"\n  end\n'
                '  create_table "accounts" do |t|\n    t.string "username"\n  end\n'
                '  add_foreign_key "addresses", "accounts"\n'
                "end\n"
            ),
        },
    )
    linked = link_data_layer(batch)
    entities = {n.id for n in linked.nodes if n.kind is NodeKind.ENTITY}
    assert "rb:entity:Address" not in entities and "rb:entity:Account" not in entities
    refs = {(e.src, e.dst) for e in linked.edges if e.kind is EdgeKind.REFERENCES}
    assert ("sql:addresses", "sql:accounts") in refs
    assert ("sql:accounts", "sql:addresses") in refs  # the has_many, repointed


def test_a_schema_foreign_key_wins_over_the_inferred_association(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            **_BASE,
            "app/models/address.rb": "class Address < ApplicationRecord\n  belongs_to :account\nend\n",
            "app/models/account.rb": "class Account < ApplicationRecord\nend\n",
            "db/schema.rb": (
                "ActiveRecord::Schema[8.1].define(version: 1) do\n"
                '  create_table "addresses" do |t|\n    t.bigint "account_id"\n  end\n'
                '  create_table "accounts" do |t|\n  end\n'
                '  add_foreign_key "addresses", "accounts"\n'
                "end\n"
            ),
        },
    )
    [edge] = [e for e in link_data_layer(batch).edges if e.kind is EdgeKind.REFERENCES]
    assert edge.provenance is not None and edge.provenance.file == "db/schema.rb"


def test_gaps_are_counted_by_kind(tmp_path: Path) -> None:
    _, ruby = _run(
        tmp_path,
        {
            **_BASE,
            "app/models/post.rb": (
                "class Post < ApplicationRecord\n"
                "  has_many :tags, through: :taggings\n"
                "  belongs_to :author, polymorphic: true\n"
                "  belongs_to :category\n"
                "  belongs_to :owner, class_name: klass\n"
                "  belongs_to name\n"
                "end\n"
            ),
            "app/models/concerns/x.rb": "module X\n  has_many :things\nend\n",
            "lib/plain.rb": "class Plain\n  belongs_to :post\nend\n",
            "db/schema.rb": (
                'ActiveRecord::Schema.define do\n  create_view "v", sql_definition: "SELECT 1"\nend\n'
            ),
        },
    )
    gaps = ruby.orm_gaps
    assert (gaps["through"], gaps["polymorphic"], gaps["inferred_undeclared"]) == (1, 1, 1)
    assert gaps["computed"] == 2
    assert gaps["in_module"] == 1
    assert gaps["not_a_model"] == 1
    assert gaps["view"] == 1


def test_a_second_run_does_not_carry_models_or_gaps(tmp_path: Path) -> None:
    ruby = RubyExtractor()
    one = tmp_path / "one"
    (one / "app/models").mkdir(parents=True)
    (one / "app/models/a.rb").write_text("class A < ActiveRecord::Base\n  has_many :bs, through: :cs\nend\n")
    RepoCodeExtractor(extractors=[ruby]).extract(one)
    assert ruby.orm_gaps["through"] == 1

    two = tmp_path / "two"
    two.mkdir()
    (two / "x.rb").write_text("class X\nend\n")
    batch = RepoCodeExtractor(extractors=[ruby]).extract(two)
    assert not [n for n in batch.nodes if n.kind is NodeKind.ENTITY]
    assert ruby.orm_gaps.get("through", 0) == 0


def test_an_absolute_class_name_and_a_reopened_model(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            **_BASE,
            "app/models/admin/note.rb": (
                "module Admin\n"
                '  class Note < ApplicationRecord\n    belongs_to :user, class_name: "::User"\n  end\nend\n'
            ),
            "app/models/admin/user.rb": "module Admin\n  class User < ApplicationRecord\n  end\nend\n",
            "app/models/user.rb": "class User < ApplicationRecord\nend\n",
            "app/models/user_ext.rb": 'class User\n  has_many :notes, class_name: "Admin::Note"\nend\n',
        },
    )
    refs = {(e.src, e.dst) for e in batch.edges if e.kind is EdgeKind.REFERENCES}
    assert refs == {("rb:entity:Admin::Note", "rb:entity:User"), ("rb:entity:User", "rb:entity:Admin::Note")}


def test_entities_are_named_by_their_rails_table(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            **_BASE,
            "app/models/user.rb": 'class User < ApplicationRecord\n  self.table_name = "people"\nend\n',
            "app/models/admin_user.rb": "class AdminUser < User\nend\n",
            "app/models/account.rb": "class Account < ApplicationRecord\nend\n",
            "app/models/bot_account.rb": "class BotAccount < Account\nend\n",
            "app/models/admin/action_log.rb": "module Admin\n"
            "  class ActionLog < ApplicationRecord\n  end\nend\n",
        },
    )
    names = {n.id: n.name for n in batch.nodes if n.kind is NodeKind.ENTITY}
    assert names == {
        "rb:entity:User": "people",
        "rb:entity:AdminUser": "people",  # STI: the base class's explicit table
        "rb:entity:Account": "accounts",
        "rb:entity:BotAccount": "accounts",  # STI: the base class's default table
        "rb:entity:Admin::ActionLog": "action_logs",
    }


def test_a_target_that_is_a_plain_class_is_not_a_reference(tmp_path: Path) -> None:
    batch, ruby = _run(
        tmp_path,
        {
            **_BASE,
            "app/models/post.rb": (
                "class Post < ApplicationRecord\n"
                '  belongs_to :helper\n  belongs_to :thing, class_name: "::Helper"\nend\n'
            ),
            "app/lib/helper.rb": "class Helper\nend\n",
        },
    )
    assert not [e for e in batch.edges if e.kind is EdgeKind.REFERENCES]
    assert ruby.orm_gaps["not_a_model"] == 2


def test_schema_constraints_are_not_columns_and_a_foreign_key_needs_its_table(tmp_path: Path) -> None:
    from orchestrator.pkg.rails_orm import read_schema
    from orchestrator.pkg.ruby_extractor import _ruby_parser

    source = (
        b"ActiveRecord::Schema.define do\n"
        b'  create_table "orders" do |t|\n'
        b'    t.decimal "price"\n'
        b'    t.check_constraint "price > 0", name: "positive"\n'
        b'    t.references "customer", foreign_key: true\n'
        b"  end\n"
        b'  add_foreign_key "orders", "accounts"\n'
        b'  add_foreign_key "ghosts", "accounts"\n'
        b"end\n"
    )
    gaps: dict[str, int] = {}
    [orders] = read_schema(source, "db/schema.rb", _ruby_parser().parse, gaps).tables
    assert [c.name for c in orders.columns] == ["price", "customer_id"]
    assert [(fk.column, fk.ref_table) for fk in orders.foreign_keys] == [
        ("customer_id", "customers"),
        ("account_id", "accounts"),
    ]


def test_a_module_table_name_prefix_prefixes_its_models_default_table(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            **_BASE,
            "app/models/billing.rb": 'module Billing\n  def self.table_name_prefix\n    "billing_"\n'
            "  end\nend\n",
            "app/models/billing/provider.rb": "class Billing::Provider < ApplicationRecord\nend\n",
            "app/models/billing/named.rb": (
                'class Billing::Named < ApplicationRecord\n  self.table_name = "named"\nend\n'
            ),
        },
    )
    names = {n.id: n.name for n in batch.nodes if n.kind is NodeKind.ENTITY}
    assert names == {"rb:entity:Billing::Provider": "billing_providers", "rb:entity:Billing::Named": "named"}
