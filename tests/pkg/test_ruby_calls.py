"""PKG: Ruby ``CALLS`` (P2 of the Ruby-on-Rails track, SSPN-452 — ``ruby-rails-support-roadmap.md``
§3.2, D8 and D19–D23).

The corpus (``corpus/ruby/*``) pins the resolvable shapes and the refusals. These tests pin what a
corpus case cannot express: the side list of refused calls (D22), the ambiguity rule for a class
reopened with conflicting mixins (D23), state across runs, and the local-variable shapes rare enough
to keep out of the corpus. Every fixture is hand-written (D15).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from orchestrator.pkg.extractor import RepoCodeExtractor
from orchestrator.pkg.facts import EdgeKind, FactBatch
from orchestrator.pkg.unbound import TRACKED_LANGUAGES

pytest.importorskip("tree_sitter_ruby", reason="install the 'ruby' extra")

from orchestrator.pkg.ruby_extractor import RubyExtractor  # noqa: E402


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def _run(tmp_path: Path, files: dict[str, str]) -> tuple[FactBatch, RepoCodeExtractor]:
    _write(tmp_path, files)
    extractor = RepoCodeExtractor()
    return extractor.extract(tmp_path), extractor


def _calls(batch: FactBatch) -> set[tuple[str, str]]:
    return {(e.src, e.dst) for e in batch.edges if e.kind is EdgeKind.CALLS}


# ---- D22: the side list ----------------------------------------------------------------------


def test_ruby_is_a_tracked_language_for_untraced_calls() -> None:
    assert "ruby" in TRACKED_LANGUAGES


def test_refused_calls_land_on_the_side_list_and_never_become_edges(tmp_path: Path) -> None:
    batch, extractor = _run(
        tmp_path,
        {
            "lib/cart.rb": (
                "class Cart\n"
                "  def total(order)\n"
                "    order.lines\n"  # untyped receiver
                "    send(:recount)\n"  # dynamic send, literal symbol
                "    send(name)\n"  # dynamic send, computed
                "    helper_from_a_gem\n"  # implicit self, nowhere in the chain
                "  end\n"
                "\n"
                "  def recount; end\n"
                "end\n"
            ),
        },
    )
    assert _calls(batch) == set()
    got = {(c.caller, c.member, c.receiver, c.line) for c in extractor.unbound_member_calls}
    assert ("rb:Cart#total", "lines", "order", 3) in got
    assert ("rb:Cart#total", "recount", "send", 4) in got
    assert ("rb:Cart#total", "send", "send", 5) in got
    assert ("rb:Cart#total", "helper_from_a_gem", "self", 6) in got
    assert all(c.rel == "lib/cart.rb" for c in extractor.unbound_member_calls)


def test_require_is_not_a_refused_call(tmp_path: Path) -> None:
    """`require` is already an IMPORTS edge; listing it again would only be noise."""
    _, extractor = _run(tmp_path, {"lib/a.rb": 'require "json"\nrequire_relative "b"\n', "lib/b.rb": ""})
    assert [c.member for c in extractor.unbound_member_calls] == []


def test_a_second_run_does_not_carry_the_first_runs_calls(tmp_path: Path) -> None:
    ruby = RubyExtractor()
    first = tmp_path / "one"
    _write(first, {"a.rb": "class A\n  def go(x)\n    x.run\n  end\nend\n"})
    RepoCodeExtractor(extractors=[ruby]).extract(first)
    assert ruby.unbound_member_calls

    second = tmp_path / "two"
    _write(second, {"b.rb": "class B\nend\n"})
    batch = RepoCodeExtractor(extractors=[ruby]).extract(second)
    assert ruby.unbound_member_calls == []
    assert _calls(batch) == set()


# ---- D23: lookup order and its ambiguity rule --------------------------------------------------


def test_the_last_include_in_one_file_wins(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "lib/mods.rb": "module First\n  def go; end\nend\n\nmodule Second\n  def go; end\nend\n",
            "lib/job.rb": "class Job\n  include First\n  include Second\n\n  def run\n    go\n  end\nend\n",
        },
    )
    assert ("rb:Job#run", "rb:Second#go") in _calls(batch)
    assert ("rb:Job#run", "rb:First#go") not in _calls(batch)


def test_includes_from_two_files_that_both_define_the_name_are_ambiguous(tmp_path: Path) -> None:
    """A reopened class's include order is load order, which the source does not fix."""
    batch, extractor = _run(
        tmp_path,
        {
            "lib/mods.rb": "module First\n  def go; end\nend\n\nmodule Second\n  def go; end\nend\n",
            "lib/job.rb": "class Job\n  include First\n\n  def run\n    go\n  end\nend\n",
            "lib/job_ext.rb": "class Job\n  include Second\nend\n",
        },
    )
    assert not {dst for src, dst in _calls(batch) if src == "rb:Job#run"}
    assert ("rb:Job#run", "go") in {(c.caller, c.member) for c in extractor.unbound_member_calls}


def test_an_inheritance_cycle_terminates(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "lib/a.rb": "class A < B\n  def go\n    missing\n  end\nend\n",
            "lib/b.rb": "class B < A\nend\n",
        },
    )
    assert _calls(batch) == set()


def test_super_without_a_superclass_and_super_in_a_singleton_method(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "lib/base.rb": "class Base\n  def self.build; end\n\n  def go\n    super\n  end\nend\n",
            "lib/kid.rb": "class Kid < Base\n  def self.build\n    super\n  end\nend\n",
        },
    )
    assert _calls(batch) == {("rb:Kid.build", "rb:Base.build")}


# ---- what is not a caller --------------------------------------------------------------------


def test_class_body_calls_are_not_recorded(tmp_path: Path) -> None:
    """Class-body DSL (`has_many`, `validates`, `scope`) is routes and associations — P3/P4 (D21)."""
    batch, extractor = _run(
        tmp_path,
        {
            "app/models/post.rb": (
                "class Post\n"
                "  has_many :comments\n"
                "  validates :title, presence: true\n"
                "  scope :recent, -> { Clock.now }\n"
                "  DEFAULTS = Config.load\n"
                "end\n"
            ),
            "lib/clock.rb": "class Clock\n  def self.now; end\nend\n",
        },
    )
    assert _calls(batch) == set()
    assert extractor.unbound_member_calls == []


def test_a_call_in_a_block_inside_a_def_is_the_defs_and_a_nested_defs_is_not(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "lib/runner.rb": (
                "class Runner\n"
                "  def go\n"
                "    [1].each { |i| step }\n"
                "    def inner\n"
                "      halt\n"
                "    end\n"
                "  end\n"
                "\n"
                "  def step; end\n"
                "  def halt; end\n"
                "end\n"
            ),
        },
    )
    assert _calls(batch) == {("rb:Runner#go", "rb:Runner#step")}


def test_an_attribute_reader_called_bare_is_no_edge_and_no_refusal(tmp_path: Path) -> None:
    batch, extractor = _run(
        tmp_path,
        {"lib/user.rb": "class User\n  attr_reader :name\n\n  def label\n    name\n  end\nend\n"},
    )
    assert _calls(batch) == set()
    assert extractor.unbound_member_calls == []


# ---- locals the corpus does not carry ----------------------------------------------------------


def test_pattern_matching_and_named_captures_bind_locals(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "lib/m.rb": (
                "class M\n"
                "  def go(h, s)\n"
                "    case h\n"
                "    in {kind:, size: Integer => width}\n"
                "      kind\n"
                "      width\n"
                "    end\n"
                "    /(?<year>\\d+)/ =~ s\n"
                "    year\n"
                "  end\n"
                "\n"
                "  def kind; end\n"
                "  def width; end\n"
                "  def year; end\n"
                "end\n"
            ),
        },
    )
    assert _calls(batch) == set()


def test_numbered_block_parameters_are_locals(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {"lib/m.rb": "class M\n  def go\n    [1].map { _1 }\n  end\n\n  def _1; end\nend\n"},
    )
    assert _calls(batch) == set()


# ---- constants that are not classes ------------------------------------------------------------


def test_an_undeclared_screaming_constant_is_a_value_not_a_type(tmp_path: Path) -> None:
    """`MAX_ITEMS.times` names a value; `JSON.parse` names a class (D20). A constant with an underscore
    in all caps is read as a value, so it never becomes an external Type."""
    batch, extractor = _run(
        tmp_path,
        {"lib/m.rb": 'class M\n  def go\n    MAX_ITEMS.times { }\n    JSON.parse("{}")\n  end\nend\n'},
    )
    assert _calls(batch) == {("rb:M#go", "rb:JSON")}
    assert ("rb:M#go", "times", "MAX_ITEMS") in {
        (c.caller, c.member, c.receiver) for c in extractor.unbound_member_calls
    }


def test_call_shapes_are_counted_for_measurement(tmp_path: Path) -> None:
    ruby = RubyExtractor()
    _write(
        tmp_path,
        {
            "lib/m.rb": (
                "class M\n"
                "  def go(x)\n"
                "    run\n"
                "    M.build\n"
                "    M.new\n"
                "    x.y\n"
                "  end\n"
                "\n"
                "  def run; end\n"
                "  def self.build; end\n"
                "end\n"
            ),
        },
    )
    RepoCodeExtractor(extractors=[ruby]).extract(tmp_path)
    shapes = ruby.call_shapes
    assert shapes["self_resolved"] == 1
    assert shapes["constant_resolved"] == 1
    assert shapes["constructor"] == 1
    assert shapes["refused_receiver"] == 1


def test_an_external_module_earlier_in_the_order_stops_the_lookup(tmp_path: Path) -> None:
    """`include Comparable` after `include Sorting` puts the gem module first: it may define `rank`."""
    batch, _ = _run(
        tmp_path,
        {
            "lib/sorting.rb": "module Sorting\n  def rank; end\nend\n",
            "lib/card.rb": (
                "class Card\n  include Sorting\n  include Comparable\n\n  def go\n    rank\n  end\nend\n"
            ),
        },
    )
    assert _calls(batch) == set()


def test_a_declared_value_constant_is_not_a_class(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {"lib/m.rb": "class M\n  LIMIT = 5\n\n  def go\n    LIMIT.times { }\n  end\nend\n"},
    )
    assert _calls(batch) == set()


def test_defined_does_not_call_its_operand(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {"lib/m.rb": "class M\n  def go\n    defined?(helper)\n  end\n\n  def helper; end\nend\n"},
    )
    assert _calls(batch) == set()


def test_a_class_reopened_with_two_superclasses_is_ambiguous_past_itself(tmp_path: Path) -> None:
    batch, _ = _run(
        tmp_path,
        {
            "lib/parents.rb": "class Left\n  def go; end\nend\n\nclass Right\n  def go; end\nend\n",
            "lib/kid.rb": "class Kid < Left\n  def run\n    go\n  end\nend\n",
            "lib/kid_ext.rb": "class Kid < Right\nend\n",
        },
    )
    assert _calls(batch) == set()


def test_super_never_resolves_to_its_own_method(tmp_path: Path) -> None:
    """Malformed, but in a repository: A's superclass includes A, so A appears again after itself."""
    batch, _ = _run(
        tmp_path,
        {
            "lib/a.rb": "class A < B\n  def go\n    super\n  end\nend\n",
            "lib/b.rb": "class B\n  include A\nend\n",
        },
    )
    assert ("rb:A#go", "rb:A#go") not in _calls(batch)


def test_super_inside_a_module_stays_unresolved_even_with_an_included_candidate(tmp_path: Path) -> None:
    """A module's `super` depends on the class it is mixed into (D23)."""
    batch, _ = _run(
        tmp_path,
        {
            "lib/mods.rb": (
                "module Inner\n  def go; end\nend\n\n"
                "module Outer\n  include Inner\n\n  def go\n    super\n  end\nend\n"
            ),
        },
    )
    assert _calls(batch) == set()
