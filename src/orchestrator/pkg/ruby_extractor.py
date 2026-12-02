"""Ruby front-end for the PKG extractor (15th front-end; P1 comprehension and P2 calls, Ruby-on-Rails track).

Maps Ruby source onto the universal ``facts`` vocabulary. Parsing is via tree-sitter-ruby, an
OPTIONAL dependency: install the ``ruby`` extra (``uv pip install 'synaptixs-spine[ruby]'``). The
import is lazy, so the base install stays stdlib-only and importing this module never fails.

**What it reads (§3.1 of the track's plan).** A file is a ``Module`` keyed on its repo-relative path
(``rb:app/models/user.rb``). ``class``/``module`` is a ``Type`` whose id is the constant its lexical
nesting composes, with Ruby's own ``::`` (``rb:Admin::User``). ``def m`` is ``rb:Admin::User#m`` and
``def self.m`` (or a ``def`` inside ``class << self``) is ``rb:Admin::User.m`` — ``#`` for instance
methods and ``.`` for singleton ones, the way Ruby's own documentation writes them, so ``#`` is also a
qualifier boundary in ``FactStore.resolve``. A top-level ``def`` belongs to its file
(``rb:lib/x.rb#helper``), never to ``Object``. ``attr_reader``/``attr_writer``/``attr_accessor`` with
literal names are ``Field`` nodes. A literal superclass and ``include``/``extend``/``prepend`` of a
constant are ``IMPLEMENTS``; a literal ``require``/``require_relative`` is ``IMPORTS``.

**A reopened class is one node.** ``class String`` in five files is one ``Type`` with a ``CONTAINS``
edge from each file's ``Module`` — a monkeypatch is exactly what a blast radius should show (the C#
partial-class precedent). Every class/module declaration hangs off its file's ``Module`` directly,
nested ones included, so a namespace wrapper reopened in a hundred files is never the only way back to
a file.

**Constants are resolved the way Ruby resolves them, or not at all.** A constant reference
(``< BaseController``, ``include Searchable``) is looked up through ``Module.nesting`` — innermost
first, then the top level — against the classes the whole repository declares, which is why the
``IMPLEMENTS`` edges are emitted in :meth:`RubyExtractor.finalize` rather than per file. The compact
form ``class Admin::UsersController`` does *not* put ``Admin`` in the nesting (Ruby's rule, and the
classic trap), so its ``BaseController`` is the top-level one. A constant nothing declares becomes an
external ``Type`` named as written. A path's head is looked up first: ``Bar::Baz`` where only ``A::Bar``
exists is refused, never the top-level ``Bar::Baz``. A constant an ancestor of the scope declares as its
own (``Base::Helper`` beside ``::Helper``) is refused (D33): Ruby searches the ancestors before the top
level, and this front-end does not walk them. ``class B::C`` inside ``module A`` takes whichever ``B``
exists — declared in a file, or a namespace Zeitwerk makes from a conforming directory — and is refused
when neither does (D34); see :meth:`RubyExtractor._settle_compact_names`.

**Names the source does not give are refused and counted** in :attr:`RubyExtractor.refused_declarations`:
the unresolvable compact name above, a class inside ``class << self``, a ``prepend``/``extend`` on the
singleton class, and every file whose parse root is an error.

**Zeitwerk (D9) never renames anything.** In a Rails app the autoloader maps
``app/models/admin/user.rb`` to ``Admin::User``. The path-derived constant is used only where it
agrees with a declared class: that file becomes the class's provenance (the place a reader goes for a
class reopened in several files), and :attr:`RubyExtractor.name_source` records ``"zeitwerk"``. Where
the path and the source disagree the declared name stands, recorded as ``"declared"`` — recall lost
on a non-conforming repository, never a wrong name.

**What it refuses (the precision rule).** Nothing is emitted for metaprogramming — ``define_method``,
``method_missing``, ``class_eval``, ``Struct.new``/``Class.new`` — nor for a ``def`` inside a block
(``included do``, ``Class.new do``, an RSpec ``describe``): the block may be evaluated against any
receiver, so the method's owner is not in the source. A computed superclass or mixin, ``extend self``,
an interpolated or computed ``require``, and a ``def obj.m`` on anything but ``self`` or the enclosing
class emit nothing either. Heredocs are strings: Ruby source inside one never becomes a fact.

**Files (D12).** ``.rb .rake .gemspec .ru``. Migrations under ``db/migrate`` and ``db/post_migrate``
are history, not structure (``db/schema.rb`` carries the schema), so they are skipped by name and
counted in :attr:`RubyExtractor.skipped_by_rule`, which ``pkg extract`` prints. A suffix-less
``Gemfile``/``Rakefile`` is not walked: the dispatcher is suffix-only.

**CALLS (P2, D8 and D19–D23).** Each ``def`` body and each file's top-level code is scanned while the
file is parsed (:mod:`orchestrator.pkg.ruby_calls`); the calls are resolved in :meth:`finalize`, once
every class, method and mixin in the repository is known. What resolves becomes a ``CALLS`` edge; what
does not goes on :attr:`RubyExtractor.unbound_member_calls`, the side list, never the graph. The rules
are in that module's docstring.

**Routes (P3, D24–D28).** ``config/routes.rb`` and the files its ``draw`` calls reach are kept while
the repository is walked and read in :meth:`finalize` (:mod:`orchestrator.pkg.rails_routes`): an
``Endpoint`` per route, ``EXPOSES`` to the controller action found through the same lookup order calls
use. What it does not read is counted in :attr:`RubyExtractor.route_gaps`.

**Data layer (P4, D29–D32).** ActiveRecord models become ``Entity`` nodes with ``REFERENCES`` for their
associations, and ``db/schema.rb`` becomes ``sql:<table>`` entities (:mod:`orchestrator.pkg.rails_orm`),
which ``link_data_layer`` reconciles. What is not read is counted in :attr:`RubyExtractor.orm_gaps`.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from orchestrator.pkg import rails_orm
from orchestrator.pkg.extractor import rel_module_name
from orchestrator.pkg.facts import Edge, EdgeKind, FactBatch, Node, NodeKind, Provenance
from orchestrator.pkg.rails_routes import RoutesReader, controller_type, emit_routes
from orchestrator.pkg.ruby_calls import (
    CONSTANT_PATH,
    TOP_LEVEL,
    CallResolver,
    CallSite,
    Mixin,
    lexical_constant,
    scan_method,
    scan_top_level,
)
from orchestrator.pkg.schema import sql_source_to_facts
from orchestrator.pkg.unbound import UnboundCall, sort_key

if TYPE_CHECKING:
    from tree_sitter import Node as TSNode

#: A constant path as written (``Foo``, ``Foo::Bar``, ``::Foo``) is ``ruby_calls.CONSTANT_PATH``. Anything
#: else — ``Struct.new(...)``, ``Migration[7.1]``, ``self``, a method call — is computed, and emits nothing.
_CONSTANT_PATH = CONSTANT_PATH

#: Declarations refused because the source does not give their name (P4R, §4.5) — counted, never facts.
REFUSED_DECLARATIONS = (
    "compact_unresolved",
    "class_in_singleton",
    "parse_error_file",
    "singleton_mixin",
    "constant_refused",
    "def_on_other_constant",
)
#: Stands for an ancestor refused by D33 or a head-bound path: it stops a method lookup the way a gem's
#: module does, so the lookup never falls through it to a wrong method (P4R-2, B2). Never a node.
_OPAQUE = "rb:?refused"
#: Class-level settings that change a model's table in a way P4 does not compute (§4.5 S2).
_TABLE_SETTINGS = frozenset({"table_name", "table_name_prefix", "table_name_suffix", "pluralize_table_names"})

#: Directory pairs whose files are skipped by name (D12), keyed by the label ``pkg extract`` prints.
_SKIPPED_DIRS: dict[tuple[str, str], str] = {
    ("db", "migrate"): "db/migrate",
    ("db", "post_migrate"): "db/post_migrate",
}

_MIXINS = frozenset({"include", "extend", "prepend"})
_ATTRS = frozenset({"attr_reader", "attr_writer", "attr_accessor"})
_REQUIRES = frozenset({"require", "require_relative"})

#: Containers that do not change what ``def`` defines on: a conditional or ``begin`` definition is
#: still a definition on the enclosing class. A *block* is not among them, on purpose.
_TRANSPARENT = frozenset(
    {
        "if",
        "unless",
        "elsif",
        "else",
        "then",
        "begin",
        "body_statement",
        "parenthesized_statements",
        "if_modifier",
        "unless_modifier",
        "case",
        "when",
        "rescue",
        "ensure",
    }
)

#: Ruby source suffixes this front-end reads (D12). Also the shape a path-keyed module id ends in.
RUBY_SUFFIXES: tuple[str, ...] = (".rb", ".rake", ".gemspec", ".ru")


@dataclass(frozen=True)
class _ConstRef:
    """A constant reference awaiting the whole repository's declarations (see ``finalize``)."""

    src: str
    written: str
    nesting: tuple[str, ...]
    provenance: Provenance
    #: ``superclass``, ``include``, ``extend`` or ``prepend`` — the lookup order needs to know (D23).
    kind: str = "superclass"
    #: (file, line, position in the file): source order, for "the last include wins".
    order: tuple[str, int, int] = ("", 0, 0)


@dataclass
class _Ctx:
    """Where a statement sits: the file, the constant nesting, and what ``def`` defines on."""

    module_id: str
    rel: str
    source: bytes
    batch: FactBatch
    nesting: tuple[str, ...] = ()
    definee: str | None = None
    singleton: bool = False


class RubyExtractor:
    """Ruby front-end (tree-sitter). Install the ``ruby`` extra to use it."""

    language: str = "ruby"
    suffixes: tuple[str, ...] = RUBY_SUFFIXES

    def __init__(self) -> None:
        self._pending: list[_ConstRef] = []
        #: Every file declaring each Type, for Zeitwerk's provenance choice in ``finalize``.
        self._declared_in: dict[str, list[Provenance]] = {}
        #: Files skipped by name (D12), by rule label — a side-channel, never facts.
        self.skipped_by_rule: dict[str, int] = {}
        #: Each Type's name source after the last ``finalize``: ``"zeitwerk"`` where the autoload
        #: path agrees with the declaration, else ``"declared"`` (D9). A side-channel, never facts.
        self.name_source: dict[str, str] = {}
        self._reset_calls()
        #: Calls refused after the last ``finalize`` (D22) — the B62 side list, never facts.
        self.unbound_member_calls: list[UnboundCall] = []
        #: How many calls took each shape in the last ``finalize`` — a measurement, never facts.
        self.call_shapes: dict[str, int] = {}
        #: Route DSL the last ``finalize`` did not read, by kind (D10) — a side-channel, never facts.
        self.route_gaps: dict[str, int] = {}
        #: Associations and schema statements the last ``finalize`` did not read (D10) — never facts.
        self.orm_gaps: dict[str, int] = {}
        #: Declarations the last run refused because the source does not give their name (§4.5).
        self.refused_declarations: dict[str, int] = dict.fromkeys(REFUSED_DECLARATIONS, 0)

    def _reset_calls(self) -> None:
        self._sites: list[CallSite] = []
        #: (owner, singleton side) -> method name -> Function id; owner is a Type or, for a top-level
        #: ``def``, the file's Module.
        self._methods: dict[tuple[str, bool], dict[str, str]] = {}
        #: Readable ``attr_reader``/``attr_accessor`` names, same keys: a call to one is no edge.
        self._attrs: dict[tuple[str, bool], set[str]] = {}
        #: Types declared with ``module`` (no superclass, and ``super`` inside one is the includer's).
        self._module_types: set[str] = set()
        #: Value constants (``MAX = 10``) by full name: a call on one is never a call on a class.
        self._values: set[str] = set()
        #: Values assigned inside `class << self`: refused on, never a scope's compact head (P4R-4).
        self._singleton_values: set[str] = set()
        self._seq = 0
        #: ``config/routes.rb`` and ``config/routes/*.rb`` sources, read in ``finalize`` (D28).
        self._route_sources: dict[str, bytes] = {}
        #: P4 state: association calls in class bodies, literal ``self.table_name``, abstract classes, and
        #: every ``db/schema.rb`` source.
        self._associations: list[rails_orm.Association] = []
        self._table_names: dict[str, str] = {}
        #: Modules with a literal ``def self.table_name_prefix; "x_"; end`` — Rails prefixes the default
        #: table of every model nested in one.
        self._table_prefixes: dict[str, str] = {}
        self._abstract: set[str] = set()
        #: Models whose table a computed or unsupported setting changes (§4.5 S2).
        self._table_unknown: set[str] = set()
        self._schemas: dict[str, bytes] = {}
        self._orm_gaps: dict[str, int] = dict.fromkeys(rails_orm.GAPS, 0)
        #: ``class B::C`` inside a namespace: (provisional name, written name, enclosing nesting). Ruby
        #: resolves ``B`` against the whole repository, so the name is settled in ``finalize`` (D34).
        self._compacts: list[tuple[str, str, tuple[str, ...]]] = []
        #: Every method's node, so a ``def`` wins over an ``attr_*`` Field of the same id (§4.5 S4).
        self._method_nodes: dict[str, Node] = {}
        #: Modules Zeitwerk defines from a directory (``app/controllers/admin/users/`` → ``Admin::Users``),
        #: declared in no file; set in ``finalize`` (see :func:`_zeitwerk_namespaces`).
        self._namespaces: set[str] = set()
        #: The subset under ``app/<dir>/``: the only namespaces that may *name* a class.
        self._app_namespaces: set[str] = set()

    def prepare(self, root: Path, paths: list[Path]) -> None:
        """Start a run clean: nothing from a previous repository may leak into this one."""
        self._pending = []
        self._declared_in = {}
        self.skipped_by_rule = {}
        self.name_source = {}
        self._reset_calls()
        self.unbound_member_calls = []
        self.call_shapes = {}
        self.route_gaps = {}
        self.orm_gaps = {}
        self.refused_declarations = dict.fromkeys(REFUSED_DECLARATIONS, 0)

    def module_name(self, path: Path, root: Path) -> str:
        return rel_module_name(path, root)

    def extract(self, *, path: Path, module: str, rel: str) -> FactBatch:
        batch = FactBatch()
        rule = _skip_rule(rel)
        if rule is not None:
            self.skipped_by_rule[rule] = self.skipped_by_rule.get(rule, 0) + 1
            return batch
        source = path.read_bytes()
        tree = _ruby_parser().parse(source)
        module_id = f"rb:{module or rel}"
        batch.add_node(Node(module_id, NodeKind.MODULE, module or rel, "ruby", Provenance(rel, 1)))
        if tree.root_node.type == "ERROR":
            # Nothing parsed into a program: every `class` may be lost, and the `def`s inside it would
            # read as top-level functions of the file. The file stands; nothing in it is a fact.
            self.refused_declarations["parse_error_file"] += 1
            return batch
        ctx = _Ctx(module_id=module_id, rel=rel, source=source, batch=batch)
        self._walk(tree.root_node.named_children, ctx)
        _emit_requires(tree.root_node, ctx)
        self._sites += scan_top_level(tree.root_node, rel=rel, source=source, module_id=module_id)
        parts = PurePosixPath(rel).parts
        if parts[-2:] == ("config", "routes.rb") or parts[-3:-1] == ("config", "routes"):
            self._route_sources[rel] = source
        if parts[-2:] == ("db", "schema.rb"):
            self._schemas[rel] = source
        return batch

    # ---- whole-repository pass -----------------------------------------------------------------

    def finalize(self, batch: FactBatch) -> FactBatch:
        """Resolve constant references against every declared class, then apply Zeitwerk (D9).

        Ruby looks a constant up through ``Module.nesting`` (innermost first), then the top level.
        A candidate is taken only if some file in the repository declares it; a class is never its
        own superclass (``module Api; class Base < Base`` names the outer ``Base`` — the inner one
        does not exist yet when the superclass is evaluated). Nothing declared: an external
        ``Type`` named as written.
        """
        if (
            not self._pending
            and not self._declared_in
            and not self._sites
            and not self._route_sources
            and not self._schemas
            and not self._associations
        ):
            return batch
        self._namespaces, self._app_namespaces = _zeitwerk_namespaces(self._declared_in)
        batch = self._settle_compact_names(batch)
        declared = _declared_types(batch)
        homes: dict[str, Provenance] = {}
        self.name_source = {}
        for type_id, decls in sorted(self._declared_in.items()):
            constant = type_id[len("rb:") :]
            home = next(
                (p for p in sorted(decls, key=_prov_key) if zeitwerk_constant(p.file) == constant), None
            )
            if home is not None:
                homes[type_id] = home
            self.name_source[type_id] = "zeitwerk" if home is not None else "declared"

        out = FactBatch()
        for node in batch.nodes:
            if node.kind is NodeKind.FIELD and node.id in self._method_nodes:
                node = self._method_nodes[node.id]  # `attr_reader :x` and `def x`: the def is the node
            home = homes.get(node.id)
            out.add_node(node if home is None or node.provenance == home else replace(node, provenance=home))
        for edge in batch.edges:
            out.add_edge(edge)
        # D33: a reference whose top-level candidate an ancestor's own constant may shadow is refused.
        # The ancestors come from a first, unchecked resolution of the same references.
        rough = self._resolver(declared, self._link(declared, None))
        linked = self._link(declared, rough.ancestor_declares)
        for ref, target in linked:
            if target.startswith(_OPAQUE):
                self.refused_declarations["constant_refused"] += 1
                continue
            if target not in declared:
                _add_external_type(out, target)
            out.add_edge(Edge(ref.src, target, EdgeKind.IMPLEMENTS, ref.provenance))
        resolver = self._resolver(declared, linked)
        self._emit_calls(out, resolver)
        self._emit_routes(out, declared, resolver)
        self._emit_data_layer(out, declared, resolver.superclasses)
        out.walk_health = batch.walk_health
        self._pending = []
        self._declared_in = {}
        self._reset_calls()
        return out

    def _link(
        self, declared: set[str], ancestor_declares: Callable[[str | None, str], bool] | None
    ) -> list[tuple[_ConstRef, str]]:
        out: list[tuple[_ConstRef, str]] = []
        for ref in self._pending:
            target = _resolve_constant(ref, declared, ancestor_declares, self._namespaces)
            if target == _REFUSED:
                # Not an edge, but not nothing either: an opaque ancestor in the lookup order.
                out.append((ref, f"{_OPAQUE}:{ref.written}"))
            elif target is not None:
                out.append((ref, target))
        return out

    def _resolver(self, declared: set[str], linked: list[tuple[_ConstRef, str]]) -> CallResolver:
        superclasses: dict[str, set[str]] = {}
        mixins: dict[str, list[Mixin]] = {}
        for ref, target in linked:
            if ref.kind == "superclass":
                superclasses.setdefault(ref.src, set()).add(target)
            else:
                mixins.setdefault(ref.src, []).append(Mixin(ref.kind, target, ref.provenance.file, ref.order))
        return CallResolver(
            declared=declared,
            modules=self._module_types,
            methods=self._methods,
            attrs=self._attrs,
            superclasses=superclasses,
            mixins=mixins,
            values=self._values,
            namespaces=self._namespaces,
        )

    def _settle_compact_names(self, batch: FactBatch) -> FactBatch:
        """Give each ``class B::C`` inside a namespace the name Ruby gives it (D34).

        ``B`` is looked up lexically (``A::B`` inside ``module A``), then — unless an ancestor of the
        enclosing scope declares its own ``B`` (D33) — at the top level. The walk named the class
        ``A::B::C`` provisionally; where Ruby's answer differs, every fact and every pending record
        under that name is renamed, and where no ``B`` is declared at all the class, its methods and
        everything nested in it are refused and counted.
        """
        if not self._compacts:
            return batch
        rough: CallResolver | None = None
        renames: list[tuple[str, str | None]] = []
        for provisional, written, nesting in sorted(self._compacts, key=lambda c: (c[0].count("::"), c)):
            name = _renamed(renames, provisional)
            scopes = [_renamed(renames, n) for n in nesting]
            if name is None or any(n is None for n in scopes):
                continue  # inside a class already refused
            outer = tuple(n for n in scopes if n is not None)
            declared = _declared_types(batch, renames)
            head, _, rest = written.partition("::")
            # A Zeitwerk namespace is a lexical candidate too: `Admin::Users` exists because the
            # directory does, though no file declares it.
            hit: str | None = TOP_LEVEL
            for scope in reversed(outer):
                candidate = f"rb:{scope}::{head}"
                # A declared module, a Zeitwerk namespace, or a value (`Point = Struct.new`, whose
                # class Ruby names `Geo::Point`) — any of them binds the head here.
                if candidate in declared or candidate in self._app_namespaces or self._scope_value(candidate):
                    hit = candidate
                    break
                if candidate in self._namespaces:
                    hit = None  # a `lib/` namespace may bind the head, or not: refused
                    break
            if hit == TOP_LEVEL:
                if rough is None:  # the walk's own names: the pending references still carry them
                    provisional_types = _declared_types(batch)
                    rough = self._resolver(provisional_types, self._link(provisional_types, None))
                hit = None if rough.ancestor_declares(f"rb:{nesting[-1]}", head) else f"rb:{head}"
                if hit is not None and not (
                    hit in declared or hit in self._app_namespaces or self._scope_value(hit)
                ):
                    hit = None
            new = None if hit is None else f"{hit[len('rb:') :]}::{rest}"
            if new is None:
                self.refused_declarations["compact_unresolved"] += 1
            if new != name:
                renames.append((name, new))
        if not renames:
            return batch
        return self._apply_renames(batch, renames)

    def _scope_value(self, name: str) -> bool:
        return name in self._values and name not in self._singleton_values

    def _apply_renames(self, batch: FactBatch, renames: list[tuple[str, str | None]]) -> FactBatch:
        def rid(value: str) -> str | None:
            return _renamed_id(renames, value)

        def rnest(nesting: tuple[str, ...]) -> tuple[str, ...] | None:
            names = [_renamed(renames, n) for n in nesting]
            return None if any(n is None for n in names) else tuple(n for n in names if n is not None)

        out = FactBatch()
        for node in batch.nodes:
            new_id = rid(node.id)
            if new_id is not None:
                out.add_node(node if new_id == node.id else replace(node, id=new_id))
        for edge in batch.edges:
            src, dst = rid(edge.src), rid(edge.dst)
            if src is not None and dst is not None:
                out.add_edge(edge if (src, dst) == (edge.src, edge.dst) else replace(edge, src=src, dst=dst))
        out.walk_health = batch.walk_health

        declared_in: dict[str, list[Provenance]] = {}
        for type_id, provs in self._declared_in.items():
            new_id = rid(type_id)
            if new_id is not None:
                declared_in.setdefault(new_id, []).extend(provs)
        self._declared_in = declared_in
        self._module_types = {t for t in map(rid, self._module_types) if t is not None}
        self._values = {v for v in map(rid, self._values) if v is not None}
        self._singleton_values = {v for v in map(rid, self._singleton_values) if v is not None}
        self._abstract = {t for t in map(rid, self._abstract) if t is not None}
        self._table_unknown = {t for t in map(rid, self._table_unknown) if t is not None}
        methods: dict[tuple[str, bool], dict[str, str]] = {}
        for (owner, side), names in self._methods.items():
            new_owner = rid(owner)
            if new_owner is not None:
                bucket = methods.setdefault((new_owner, side), {})
                for name, fid in names.items():
                    new_fid = rid(fid)
                    if new_fid is not None:
                        bucket.setdefault(name, new_fid)
        self._methods = methods
        attrs: dict[tuple[str, bool], set[str]] = {}
        for (owner, side), fields in self._attrs.items():
            new_owner = rid(owner)
            if new_owner is not None:
                attrs.setdefault((new_owner, side), set()).update(fields)
        self._attrs = attrs
        self._method_nodes = {
            new_fid: replace(node, id=new_fid)
            for fid, node in self._method_nodes.items()
            if (new_fid := rid(fid)) is not None
        }
        for table in (self._table_names, self._table_prefixes):
            moved = {rid(k): v for k, v in table.items()}
            table.clear()
            table.update({k: v for k, v in moved.items() if k is not None})
        sites: list[CallSite] = []
        for site in self._sites:
            caller, nesting = rid(site.caller), rnest(site.nesting)
            site_owner = rid(site.owner) if site.owner is not None else None
            if caller is None or nesting is None or (site.owner is not None and site_owner is None):
                continue
            sites.append(replace(site, caller=caller, owner=site_owner, nesting=nesting))
        self._sites = sites
        pending: list[_ConstRef] = []
        for ref in self._pending:
            src, nesting = rid(ref.src), rnest(ref.nesting)
            if src is not None and nesting is not None:
                pending.append(replace(ref, src=src, nesting=nesting))
        self._pending = pending
        associations = []
        for assoc in self._associations:
            assoc_owner = rid(assoc.owner)
            if assoc_owner is not None:
                associations.append(replace(assoc, owner=assoc_owner))
        self._associations = associations
        return out

    def _emit_calls(self, out: FactBatch, resolver: CallResolver) -> None:
        for site in self._sites:
            hit = resolver.resolve(site)
            if hit is None:
                continue
            target, external = hit
            if external:
                _add_external_type(out, target)
            out.add_edge(Edge(site.caller, target, EdgeKind.CALLS, Provenance(site.rel, site.line)))
        self.unbound_member_calls = sorted(set(resolver.unbound), key=sort_key)
        self.call_shapes = resolver.shapes

    def _emit_routes(self, out: FactBatch, declared: set[str], resolver: CallResolver) -> None:
        reader = RoutesReader(self._route_sources, _ruby_parser().parse)
        reader.read()

        def handler(controller: str, action: str) -> str | None:
            type_id = controller_type(controller)
            if type_id not in declared:
                return None
            return resolver.lookup(resolver.order(type_id, False), action)[1]

        emit_routes(reader.routes, out, handler, reader.gaps)
        self.route_gaps = reader.gaps

    def _emit_data_layer(self, out: FactBatch, declared: set[str], superclasses: dict[str, set[str]]) -> None:
        gaps = self._orm_gaps
        model_tables = rails_orm.models(
            declared,
            self._module_types,
            superclasses,
            self._abstract,
            self._table_names,
            self._table_prefixes,
            unknown=self._table_unknown,
            gaps=gaps,
        )
        nodes = {n.id: n for n in out.nodes}
        rails_orm.emit_models(
            out,
            model_tables,
            self._associations,
            declared=declared,
            abstract=self._abstract,
            provenance=lambda type_id: nodes[type_id].provenance if type_id in nodes else None,
            gaps=gaps,
        )
        parse = _ruby_parser().parse
        for rel, source in sorted(self._schemas.items()):
            facts = sql_source_to_facts(
                rails_orm.read_schema(source, rel, parse, gaps), module_id=f"rb:{rel}"
            )
            for node in facts.nodes:
                out.add_node(node)
            for edge in facts.edges:
                out.add_edge(edge)
        self.orm_gaps = gaps

    # ---- declarations ---------------------------------------------------------------------------

    def _walk(self, nodes: list[TSNode], ctx: _Ctx) -> None:
        for node in nodes:
            kind = node.type
            if kind in ("class", "module") and ctx.singleton:
                # `class << self; class Inner` defines `#<Class:Outer>::Inner`, a constant no source
                # name reaches: refused and counted, never a made-up `Outer::Inner`.
                self.refused_declarations["class_in_singleton"] += 1
            elif kind in ("class", "module"):
                self._emit_type(node, ctx)
            elif kind == "singleton_class":
                value = node.child_by_field_name("value")
                body = node.child_by_field_name("body")
                if (
                    value is not None
                    and value.type == "self"
                    and ctx.definee is not None
                    and body is not None
                ):
                    self._walk(body.named_children, replace(ctx, singleton=True))
            elif kind == "method":
                self._emit_method(node, ctx, singleton=ctx.singleton)
            elif kind == "singleton_method":
                obj = node.child_by_field_name("object")
                if _names_self(obj, ctx):
                    self._emit_method(node, ctx, singleton=True)
                elif obj is not None and obj.type == "constant" and ctx.definee is not None:
                    self.refused_declarations["def_on_other_constant"] += 1
            elif kind == "call":
                self._visit_call(node, ctx)
            elif kind == "identifier" and ctx.definee is not None and not ctx.singleton:
                # A bare `primary_abstract_class` parses as an identifier, not a call.
                if _text(node, ctx.source) == "primary_abstract_class":
                    self._abstract.add(ctx.definee)
            elif kind in ("assignment", "operator_assignment"):
                left = node.child_by_field_name("left")
                if left is not None and left.type == "constant":
                    name = _text(left, ctx.source)
                    const_id = f"rb:{ctx.nesting[-1]}::{name}" if ctx.nesting else f"rb:{name}"
                    # Still a value to refuse a call on (P4R-4), but inside `class << self` it is the
                    # singleton class's constant, so it never names a compact class in the scope.
                    self._values.add(const_id)
                    if ctx.singleton:
                        self._singleton_values.add(const_id)
                elif (
                    kind == "assignment"
                    and left is not None
                    and left.type == "call"
                    and ctx.definee is not None
                ):
                    self._class_setting(left, node.child_by_field_name("right"), ctx)
            elif kind in _TRANSPARENT:
                self._walk(node.named_children, ctx)

    def _emit_type(self, node: TSNode, ctx: _Ctx) -> None:
        name_node = node.child_by_field_name("name")
        written = _text(name_node, ctx.source)
        if name_node is None or not _CONSTANT_PATH.fullmatch(written):
            return  # `class self::Foo`, `class foo.bar::Baz` — computed, so the body has no owner either
        if written.startswith("::"):
            full = written[2:]
        elif ctx.nesting:
            full = f"{ctx.nesting[-1]}::{written}"
        else:
            full = written
        type_id = f"rb:{full}"
        if "::" in written and not written.startswith("::") and ctx.nesting:
            self._compacts.append((full, written, ctx.nesting))
        line = node.start_point[0] + 1
        prov = Provenance(ctx.rel, line, node.end_point[0] + 1)
        ctx.batch.add_node(Node(type_id, NodeKind.TYPE, full.rsplit("::", 1)[-1], "ruby", prov))
        ctx.batch.add_edge(Edge(ctx.module_id, type_id, EdgeKind.CONTAINS, Provenance(ctx.rel, line)))
        self._declared_in.setdefault(type_id, []).append(prov)
        if node.type == "module":
            self._module_types.add(type_id)

        if node.type == "class":
            superclass = node.child_by_field_name("superclass")
            target = (
                superclass.named_children[0] if superclass is not None and superclass.named_children else None
            )
            # The superclass is evaluated in the *enclosing* scope, before the class body opens.
            self._ref(type_id, target, ctx.nesting, line, ctx, kind="superclass")

        body = node.child_by_field_name("body")
        if body is not None:
            self._walk(
                body.named_children,
                replace(ctx, nesting=(*ctx.nesting, full), definee=type_id, singleton=False),
            )

    def _emit_method(self, node: TSNode, ctx: _Ctx, *, singleton: bool) -> None:
        name = _text(node.child_by_field_name("name"), ctx.source)
        if not name:
            return
        if ctx.definee is None:
            if singleton:
                return  # `def self.x` at the top level defines on `main` — no class owns it
            owner, fid = ctx.module_id, f"{ctx.module_id}#{name}"
        else:
            owner, fid = ctx.definee, f"{ctx.definee}{'.' if singleton else '#'}{name}"
        line = node.start_point[0] + 1
        method_node = Node(
            fid, NodeKind.FUNCTION, name, "ruby", Provenance(ctx.rel, line, node.end_point[0] + 1)
        )
        ctx.batch.add_node(method_node)
        self._method_nodes.setdefault(fid, method_node)
        ctx.batch.add_edge(Edge(owner, fid, EdgeKind.CONTAINS, Provenance(ctx.rel, line)))
        side = singleton and ctx.definee is not None
        self._methods.setdefault((owner, side), {}).setdefault(name, fid)
        if side and ctx.definee is not None and name in _TABLE_SETTINGS - {"table_name_prefix"}:
            self._table_unknown.add(ctx.definee)  # `def self.table_name` computes it
        if side and name == "table_name_prefix" and ctx.definee is not None:
            body = node.child_by_field_name("body")
            statements = body.named_children if body is not None else []
            prefix = _literal_name(statements[0], ctx.source) if len(statements) == 1 else ""
            if prefix:
                self._table_prefixes[ctx.definee] = prefix
            else:
                self._table_unknown.add(ctx.definee)  # a computed prefix: the models in it are unknown
        self._sites += scan_method(
            node,
            caller=fid,
            rel=ctx.rel,
            source=ctx.source,
            module_id=ctx.module_id,
            owner=ctx.definee,
            singleton=side,
            nesting=ctx.nesting,
        )

    def _class_setting(self, left: TSNode, right: TSNode | None, ctx: _Ctx) -> None:
        """``self.table_name = "people"`` and ``self.abstract_class = true`` in a class body (D31)."""
        receiver = left.child_by_field_name("receiver")
        setting = _text(left.child_by_field_name("method"), ctx.source)
        if ctx.definee is None or receiver is None or receiver.type != "self" or right is None:
            return
        table = _literal_name(right, ctx.source) if setting == "table_name" else ""
        if table and self._table_names.get(ctx.definee, table) != table:
            # Two literal names (or a reopened class naming it again): load order decides.
            self._table_names.pop(ctx.definee)
            self._table_unknown.add(ctx.definee)
        elif table and ctx.definee not in self._table_unknown:
            self._table_names[ctx.definee] = table
        elif setting in _TABLE_SETTINGS:
            self._table_unknown.add(ctx.definee)  # computed, or a naming rule P4 does not apply
            self._table_names.pop(ctx.definee, None)  # a literal before it no longer settles the name
        elif setting == "abstract_class" and right.type == "true":
            self._abstract.add(ctx.definee)

    def _visit_call(self, node: TSNode, ctx: _Ctx) -> None:
        method = _text(node.child_by_field_name("method"), ctx.source)
        receiver = node.child_by_field_name("receiver")
        args = node.child_by_field_name("arguments")
        line = node.start_point[0] + 1
        if receiver is None and ctx.definee is not None and not ctx.singleton:
            if method == "primary_abstract_class":
                self._abstract.add(ctx.definee)
            elif method in rails_orm.ASSOCIATIONS and args is not None:
                if ctx.definee in self._module_types:
                    self._orm_gaps["in_module"] += 1
                else:
                    assoc = rails_orm.read_association(
                        node, ctx.source, owner=ctx.definee, macro=method, rel=ctx.rel, gaps=self._orm_gaps
                    )
                    if assoc is not None:
                        self._associations.append(assoc)
        if ctx.definee is not None and method not in rails_orm.ASSOCIATIONS:
            block = node.child_by_field_name("block")
            if block is not None:
                # `included do has_many …`, `with_options … do has_many …`: not read (D10), counted.
                self._orm_gaps["in_block"] += _associations_in(block, ctx.source)
        if receiver is None and ctx.definee is not None and args is not None:
            if method in _MIXINS:
                kind = method
                if ctx.singleton:
                    if method != "include":
                        # `prepend`/`extend` on the singleton class: a lookup P2 does not model.
                        self.refused_declarations["singleton_mixin"] += 1
                        return
                    kind = "extend"  # including into the singleton class is what `extend` does
                # `include MA, MB` includes MB first, then MA, so MA is searched first: Ruby's
                # `append_features` runs over the arguments in reverse.
                for arg in reversed(args.named_children):
                    self._ref(ctx.definee, arg, ctx.nesting, line, ctx, kind=kind)
                return
            if method in _ATTRS:
                sep = "." if ctx.singleton else "#"
                for arg in args.named_children:
                    field = _literal_name(arg, ctx.source)
                    if field:
                        if method != "attr_writer":
                            self._attrs.setdefault((ctx.definee, ctx.singleton), set()).add(field)
                        fid = f"{ctx.definee}{sep}{field}"
                        ctx.batch.add_node(
                            Node(fid, NodeKind.FIELD, field, "ruby", Provenance(ctx.rel, line))
                        )
                        ctx.batch.add_edge(
                            Edge(ctx.definee, fid, EdgeKind.CONTAINS, Provenance(ctx.rel, line))
                        )
                return
        # `private def x`, `memoize def y`: a `def` passed as an argument still defines on the
        # enclosing class. Only the arguments — never the call's block.
        if args is not None:
            self._walk([a for a in args.named_children if a.type in ("method", "singleton_method")], ctx)

    def _ref(
        self, src: str, target: TSNode | None, nesting: tuple[str, ...], line: int, ctx: _Ctx, *, kind: str
    ) -> None:
        written = _text(target, ctx.source)
        if target is None or not _CONSTANT_PATH.fullmatch(written):
            return  # `Struct.new(...)`, `self`, `Module.new` — computed, never guessed
        self._seq += 1
        self._pending.append(
            _ConstRef(src, written, nesting, Provenance(ctx.rel, line), kind, (ctx.rel, line, self._seq))
        )


# --- constants and Zeitwerk ---------------------------------------------------------------------


def _resolve_constant(
    ref: _ConstRef,
    declared: set[str],
    ancestor_declares: Callable[[str | None, str], bool] | None = None,
    namespaces: AbstractSet[str] = frozenset(),
) -> str | None:
    """``Module.nesting`` innermost first, then the top level; the first declared candidate wins.

    A scope that declares the path's head but not the rest ends the search (``Bar::Baz`` with only
    ``A::Bar`` declared is not the top-level ``Bar::Baz``). Before the top level, D33: when an
    ancestor of the innermost scope declares its own constant of that name, nothing. ``None`` also for
    a reference to the class itself with no other candidate (never a self-loop).
    """
    hit = lexical_constant(ref.written, ref.nesting, declared - {ref.src}, namespaces=namespaces)
    if hit is None:
        return _REFUSED  # a scope binds the head, not the rest
    if hit != TOP_LEVEL:
        return hit
    bare = ref.written.lstrip(":")
    if (
        ancestor_declares is not None
        and not ref.written.startswith("::")
        and ref.nesting
        and ancestor_declares(f"rb:{ref.nesting[-1]}", bare.split("::", 1)[0])
    ):
        return _REFUSED
    fallback = f"rb:{bare}"
    return None if fallback == ref.src else fallback


def _zeitwerk_namespaces(declared_in: dict[str, list[Provenance]]) -> tuple[set[str], set[str]]:
    """The modules Zeitwerk may define for the directories of files that conform to it: every such
    namespace, and the ones under ``app/<dir>/``.

    Zeitwerk makes ``Admin::Users`` from ``app/controllers/admin/users/`` with no file declaring it,
    so ``module Admin; class Users::RolesController`` is ``Admin::Users::RolesController``. Only a file
    whose path and declared class agree (D9) is evidence. Under ``app/<dir>/``, which Rails always
    autoloads, the namespace exists. Under ``lib/`` it exists only when the app says so (``autoload_lib``),
    which the source tree alone does not show: such a namespace may bind a constant's head — enough to
    refuse a reference that would otherwise fall to the top level — but never names a class (P4R-3).
    """
    every: set[str] = set()
    app: set[str] = set()
    for type_id, provs in declared_in.items():
        constant = type_id[len("rb:") :]
        conforming = [p for p in provs if zeitwerk_constant(p.file) == constant]
        if conforming:
            parts = constant.split("::")
            names = {"rb:" + "::".join(parts[:i]) for i in range(1, len(parts))}
            every |= names
            if any(_under_app(p.file) for p in conforming):
                app |= names
    return every, app


#: What :func:`_resolve_constant` returns for a reference Ruby may bind to a constant this front-end does
#: not see (D33, a head-bound path): refused, and an opaque level in the lookup order.
_REFUSED = "<refused>"


def _under_app(rel: str) -> bool:
    parts = PurePosixPath(rel).parts
    roots = [p for p in parts[:-1] if p in ("app", "lib")]
    return bool(roots) and roots[0] == "app"


def _declared_types(batch: FactBatch, renames: list[tuple[str, str | None]] | None = None) -> set[str]:
    out: set[str] = set()
    for n in batch.nodes:
        if n.kind is NodeKind.TYPE and n.grounded and n.language == "ruby":
            new_id = _renamed_id(renames, n.id) if renames else n.id
            if new_id is not None:
                out.add(new_id)
    return out


def _renamed(renames: list[tuple[str, str | None]], name: str) -> str | None:
    """``name`` after each ``(old, new)`` rename in order; ``None`` once it falls under a refused one.
    ``A::B::C`` renames ``A::B::C``, ``A::B::C::D``, ``A::B::C#m`` and ``A::B::C.m`` — not ``A::B::CD``."""
    current: str | None = name
    for old, new in renames:
        if current is None:
            return None
        if current == old or (current.startswith(old) and current[len(old)] in ":#."):
            current = None if new is None else new + current[len(old) :]
    return current


def _renamed_id(renames: list[tuple[str, str | None]] | None, node_id: str) -> str | None:
    if not renames or not node_id.startswith("rb:"):
        return node_id
    name = _renamed(renames, node_id[len("rb:") :])
    return None if name is None else f"rb:{name}"


def _associations_in(block: TSNode, source: bytes) -> int:
    count = 0
    stack = list(block.named_children)
    while stack:
        node = stack.pop()
        if node.type in ("class", "module", "method", "singleton_method"):
            continue
        if (
            node.type == "call"
            and _text(node.child_by_field_name("method"), source) in rails_orm.ASSOCIATIONS
        ):
            count += 1
        stack.extend(node.named_children)
    return count


def _add_external_type(batch: FactBatch, target: str) -> None:
    name = target[len("rb:") :].rsplit("::", 1)[-1]
    batch.add_node(Node(target, NodeKind.TYPE, name, "ruby", external=True))


def zeitwerk_constant(rel: str) -> str | None:
    """The constant Zeitwerk would expect a file to define, or ``None`` outside an autoload root.

    Autoload roots: every directory directly under ``app/`` (``app/models``, ``app/controllers``,
    …), each ``concerns`` directory beneath one, and ``lib/`` — at the repository root or inside an
    engine/component directory, never under ``spec/``, ``test/`` or ``vendor/``. Each path segment
    camelizes (``cart_item`` → ``CartItem``) with Rails's default inflector; a custom acronym
    (``API``) simply fails to agree, which costs a provenance choice and nothing else.
    """
    parts = PurePosixPath(rel).parts
    if not parts or not parts[-1].endswith(".rb"):
        return None
    rest: tuple[str, ...] | None = None
    for i, part in enumerate(parts[:-1]):
        if part in ("spec", "test", "vendor"):
            return None
        if part == "app" and i + 2 < len(parts):
            rest = parts[i + 2 :]
            if len(rest) > 1 and rest[0] == "concerns":
                rest = rest[1:]
            break
        if part == "lib":
            rest = parts[i + 1 :]
            break
    if not rest:
        return None
    segments = [*rest[:-1], rest[-1][: -len(".rb")]]
    if not all(re.fullmatch(r"[a-z_][a-z0-9_]*", s) for s in segments):
        return None
    return "::".join("".join(w[:1].upper() + w[1:] for w in s.split("_") if w) for s in segments)


# --- require / require_relative -----------------------------------------------------------------


def _emit_requires(root: TSNode, ctx: _Ctx) -> None:
    """``IMPORTS`` for a literal ``require``/``require_relative`` anywhere in the file.

    ``require_relative "../lib/money"`` names a file relative to this one: its id is that file's own
    path-keyed id, so an in-repo target joins by plain de-duplication. ``require "shop/cart"`` names a
    *feature* found on ``$LOAD_PATH``; its id is the feature (``rb:shop/cart``), and the import join
    maps it to ``lib/shop/cart.rb`` when one exists. An interpolated, computed, ``./``-relative or
    absolute argument emits nothing.
    """
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "call" and node.child_by_field_name("receiver") is None:
            method = _text(node.child_by_field_name("method"), ctx.source)
            if method in _REQUIRES:
                literal = _single_string_arg(node, ctx.source)
                target = _require_target(method, literal, ctx.rel) if literal else None
                if target is not None:
                    line = node.start_point[0] + 1
                    tid = f"rb:{target}"
                    ctx.batch.add_node(Node(tid, NodeKind.MODULE, target, "ruby", external=True))
                    ctx.batch.add_edge(Edge(ctx.module_id, tid, EdgeKind.IMPORTS, Provenance(ctx.rel, line)))
                continue
        stack.extend(node.named_children)


def _require_target(method: str, literal: str, rel: str) -> str | None:
    literal = literal.strip()
    if not literal or literal.startswith("/"):
        return None
    if method == "require":
        if literal.startswith("."):
            return None  # relative to the process's cwd, not to this file
        return literal[: -len(".rb")] if literal.endswith(".rb") else literal
    parts: list[str] = []
    for part in (PurePosixPath(rel).parent / literal).parts:
        if part == "..":
            if not parts:
                return None  # escapes the repository
            parts.pop()
        elif part not in (".", ""):
            parts.append(part)
    if not parts:
        return None
    path = "/".join(parts)
    return path if path.endswith(RUBY_SUFFIXES) else f"{path}.rb"


def _single_string_arg(call: TSNode, source: bytes) -> str | None:
    args = call.child_by_field_name("arguments")
    if args is None or len(args.named_children) != 1:
        return None
    arg = args.named_children[0]
    if arg.type != "string" or any(c.type != "string_content" for c in arg.named_children):
        return None
    return "".join(_text(c, source) for c in arg.named_children)


# --- helpers ------------------------------------------------------------------------------------


def _skip_rule(rel: str) -> str | None:
    parts = PurePosixPath(rel).parts[:-1]
    for pair in zip(parts, parts[1:], strict=False):
        label = _SKIPPED_DIRS.get(pair)
        if label is not None:
            return label
    return None


def _names_self(obj: TSNode | None, ctx: _Ctx) -> bool:
    """``def self.m``, or ``def Klass.m`` naming the enclosing class — anything else has no owner here."""
    if obj is None or ctx.definee is None:
        return False
    if obj.type == "self":
        return True
    written = _text(obj, ctx.source)
    if obj.type != "constant" or not ctx.nesting:
        return False
    # Ruby looks `User` up through `Module.nesting`: inside `class Admin::User` that reaches
    # `Admin::User::User` and then `::User`, never `Admin::User` itself.
    candidates = [f"{scope}::{written}" for scope in reversed(ctx.nesting)] + [written]
    return ctx.nesting[-1] in candidates


def _literal_name(arg: TSNode, source: bytes) -> str:
    """``:name`` or ``"name"`` — a splat, a constant or an interpolated string is not a literal."""
    if arg.type == "simple_symbol":
        return _text(arg, source)[1:]
    if (
        arg.type == "string"
        and arg.named_children
        and all(c.type == "string_content" for c in arg.named_children)
    ):
        return "".join(_text(c, source) for c in arg.named_children)
    return ""


def _prov_key(p: Provenance) -> tuple[str, int]:
    return (p.file, p.line)


def _text(node: TSNode | None, source: bytes) -> str:
    return "" if node is None else source[node.start_byte : node.end_byte].decode("utf-8", "replace")


def _ruby_parser() -> Any:
    try:
        import tree_sitter_ruby
        from tree_sitter import Language, Parser
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise RuntimeError(
            "Ruby extraction needs tree-sitter; install the extra: "
            "uv pip install 'tree-sitter>=0.21' 'tree-sitter-ruby==0.23.1'"
        ) from exc
    language = Language(tree_sitter_ruby.language())
    try:
        return Parser(language)
    except TypeError:  # older tree-sitter API
        parser = Parser()
        parser.language = language
        return parser


__all__ = ["RUBY_SUFFIXES", "RubyExtractor", "zeitwerk_constant"]
