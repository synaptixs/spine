"""ActiveRecord models and ``db/schema.rb`` → ``Entity``, ``Field`` and ``REFERENCES`` (P4 of the
Ruby-on-Rails track, §3.4, D10 and D29–D32).

**A model is Rails's own rule (D31).** A class whose in-repo superclass chain reaches
``ActiveRecord::Base`` — directly, or through ``ApplicationRecord`` — and that is not marked abstract
(``self.abstract_class = true``, ``primary_abstract_class``). An STI subclass is a model and shares its
base class's table. Each model is an ``Entity`` ``rb:entity:A::B``, parallel to its ``Type`` (the
C#/PHP/Perl convention), *named by its table* — a literal ``self.table_name =``, else Rails's default,
the pluralized, underscored, demodulized base-class name (the JavaScript ``model_name`` precedent). The
name is what :func:`~orchestrator.pkg.data_layer_link.link_data_layer` matches a schema table by, so
reconciliation never rests on its one-``s`` singularizer.

**Associations.** ``belongs_to``/``has_many``/``has_one``/``has_and_belongs_to_many`` directly in a
model's body are ``REFERENCES`` from the declaring entity to the target, in both directions the source
writes them (the PHP ``eloquent`` and Perl ``dbic`` precedent). The target is ``class_name:`` or the
association name camelized (singularized for the plural macros), resolved through the model's own
nesting the way Rails's ``compute_type`` does (``Report`` inside ``Admin::ActionLog`` tries
``Admin::ActionLog::Report``, ``Admin::Report``, ``Report``). ``has_many … as:`` names its target and is
read (D32). A target the repository does not declare is an external ``Entity`` only when a literal
``class_name:`` names it, and it is named by its class (``::Vendor::Client``), never a guessed table, so
``link_data_layer`` cannot merge it onto an in-repo table of that name (D35); an *inferred* undeclared
target is a guess and is counted, not emitted (D29).

**The schema (D30).** ``db/schema.rb``'s ``create_table`` columns (``t.timestamps`` is two,
``t.references`` its ``_id`` column) and ``add_foreign_key`` become a
:class:`~orchestrator.pkg.schema.DBSchema`, projected by the same ``sql_source_to_facts`` every SQL
repository uses: ``sql:<table>`` entities grounded at their ``schema.rb`` line, which
``link_data_layer`` reconciles the models onto.

**Counted, never emitted (D10):** ``through:``, ``polymorphic: true``, a computed ``class_name:`` or name,
an inferred undeclared target, a ``belongs_to`` in a class that is not a model, associations in a module
(a concern's ``included do`` block is never even read), a ``create_view``. :data:`GAPS` names them.
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from orchestrator.pkg.facts import Edge, EdgeKind, FactBatch, Node, NodeKind, Provenance
from orchestrator.pkg.rails_inflect import camelize, pluralize, singularize, underscore
from orchestrator.pkg.ruby_calls import CONSTANT_PATH
from orchestrator.pkg.schema import DBColumn, DBSchema, DBTable, ForeignKey

if TYPE_CHECKING:
    from tree_sitter import Node as TSNode

ASSOCIATIONS = frozenset({"belongs_to", "has_many", "has_one", "has_and_belongs_to_many"})
_PLURAL_MACROS = frozenset({"has_many", "has_and_belongs_to_many"})
_NOT_COLUMNS = frozenset({"index", "check_constraint", "exclusion_constraint", "unique_constraint"})
ACTIVE_RECORD = "rb:ActiveRecord::Base"

#: Counted, never emitted.
GAPS = (
    "through",
    "polymorphic",
    "computed",
    "inferred_undeclared",
    "not_a_model",
    "in_module",
    "abstract_owner",
    "view",
    "in_block",
    "table_name_unknown",
)


@dataclass(frozen=True)
class Association:
    """One association call in a class body, read during the walk and resolved in ``finalize``."""

    owner: str
    macro: str
    name: str
    class_name: str | None
    rel: str
    line: int


def _text(node: TSNode | None, source: bytes) -> str:
    return "" if node is None else source[node.start_byte : node.end_byte].decode("utf-8", "replace")


def _literal(node: TSNode | None, source: bytes) -> str | None:
    if node is None:
        return None
    if node.type == "simple_symbol":
        return _text(node, source)[1:]
    if node.type == "string" and all(c.type == "string_content" for c in node.named_children):
        return "".join(_text(c, source) for c in node.named_children)
    return None


def _split(node: TSNode, source: bytes) -> tuple[list[TSNode], dict[str, TSNode]]:
    positional: list[TSNode] = []
    opts: dict[str, TSNode] = {}
    args = node.child_by_field_name("arguments")
    for arg in args.named_children if args is not None else []:
        if arg.type == "pair":
            key, value = arg.child_by_field_name("key"), arg.child_by_field_name("value")
            if key is not None and value is not None:
                opts[_text(key, source).strip(":").strip("\"'")] = value
        else:
            positional.append(arg)
    return positional, opts


def read_association(
    node: TSNode, source: bytes, *, owner: str, macro: str, rel: str, gaps: dict[str, int]
) -> Association | None:
    """The association a class-body call declares, or ``None`` (counted) when it is not read."""
    positional, opts = _split(node, source)
    name = _literal(positional[0], source) if positional else None
    if name is None:
        gaps["computed"] += 1
        return None
    if "through" in opts:
        gaps["through"] += 1
        return None
    if "polymorphic" in opts and opts["polymorphic"].type == "true":
        gaps["polymorphic"] += 1
        return None
    class_name: str | None = None
    if "class_name" in opts:
        value = opts["class_name"]
        class_name = _literal(value, source)
        if class_name is None and value.type in ("constant", "scope_resolution"):
            written = _text(value, source)
            class_name = written if CONSTANT_PATH.fullmatch(written) and not written.isupper() else None
        if class_name is None or not CONSTANT_PATH.fullmatch(class_name):
            gaps["computed"] += 1
            return None
    return Association(owner, macro, name, class_name, rel, node.start_point[0] + 1)


def default_table(const: str) -> str:
    """Rails's default table for a class: ``Admin::ActionLog`` → ``action_logs``."""
    return pluralize(underscore(const.rsplit("::", 1)[-1]))


def models(
    declared: set[str],
    module_types: set[str],
    superclasses: dict[str, set[str]],
    abstract: set[str],
    table_names: dict[str, str],
    prefixes: dict[str, str] | None = None,
    *,
    unknown: AbstractSet[str] = frozenset(),
    gaps: dict[str, int] | None = None,
) -> dict[str, str]:
    """Every model's type id → its entity name: its table (D31), or ``::Const`` when unknown.

    A literal ``self.table_name =`` wins. Otherwise Rails's ``compute_table_name`` for the base class:
    the ``table_name_prefix`` of the innermost enclosing module that defines one (``module Billing; def
    self.table_name_prefix; "billing_"; end`` makes ``Billing::Invoice``'s table ``billing_invoices``) —
    an enclosing ActiveRecord class answers that question itself, so the search stops there — then,
    for a model nested in a non-abstract model, the parent's singular table (``Post::Comment`` →
    ``post_comments``, D36), then the pluralized, underscored, demodulized name.

    A computed or unsupported naming setting (``self.table_name = X``, ``pluralize_table_names``, a
    model's own ``table_name_prefix``) leaves the table unknown: the entity is named ``::Const`` — a
    name no schema table folds to, so ``link_data_layer`` never guesses — and counted
    (``table_name_unknown``).
    """
    prefixes = prefixes or {}
    chains: dict[str, list[str]] = {}
    for type_id in sorted(declared - module_types):
        chain = [type_id]
        while True:
            supers = superclasses.get(chain[-1], set())
            if len(supers) != 1:
                break
            parent = next(iter(supers))
            if parent == ACTIVE_RECORD:
                chains[type_id] = chain
                break
            if parent not in declared or parent in chain:
                break
            chain.append(parent)
    record = set(chains)  # every ActiveRecord class, abstract ones included
    tables: dict[str, str | None] = {}

    def table_of(type_id: str, seen: tuple[str, ...] = ()) -> str | None:
        if type_id in tables:
            return tables[type_id]
        chain = chains[type_id]
        base = next(t for t in reversed(chain) if t not in abstract)
        table: str | None
        explicit = table_names.get(type_id) or table_names.get(base)
        parent = base.rsplit("::", 1)[0] if "::" in base else ""
        # P4R-2 (B4): any ancestor's naming setting — a `table_name_prefix` on `ApplicationRecord`, a
        # `table_name` on an abstract base — or a parent class whose superclass leaves the repository
        # may change the table; the source alone does not settle it.
        inherited = any(t in unknown or (t in abstract and t in table_names) for t in chain if t != base)
        foreign_parent = (
            parent in declared
            and parent not in module_types
            and parent not in record
            and any(s not in declared for s in superclasses.get(parent, set()))
        )
        if explicit:
            table = explicit
        elif (
            type_id in unknown
            or base in unknown
            or base in prefixes
            or base in seen
            or inherited
            or foreign_parent
        ):
            table = None
        else:
            contained: str | None = ""
            if parent in record and parent not in abstract:
                parent_table = table_of(parent, (*seen, base))
                contained = None if parent_table is None else singularize(parent_table) + "_"
            prefix = _prefix(base, prefixes, record, unknown)
            table = (
                None if contained is None or prefix is None else prefix + contained + default_table(base[3:])
            )
        tables[type_id] = table
        return table

    out: dict[str, str] = {}
    for type_id in chains:
        if type_id in abstract:
            continue
        table = table_of(type_id)
        if table is None and gaps is not None:
            gaps["table_name_unknown"] += 1
        out[type_id] = table if table is not None else _unmatchable(type_id)
    return out


def _prefix(
    type_id: str, prefixes: dict[str, str], record: set[str], unknown: AbstractSet[str] = frozenset()
) -> str | None:
    """The innermost enclosing ``table_name_prefix``. An enclosing ActiveRecord class answers with its own
    (Rails's default, ``""``); one that defines it, or a module whose prefix is computed, makes the name
    unknown (``None``)."""
    segments = type_id[len("rb:") :].split("::")[:-1]
    for i in range(len(segments), 0, -1):
        scope = "rb:" + "::".join(segments[:i])
        if scope in unknown:
            return None
        if scope in record:
            return None if scope in prefixes else ""
        prefix = prefixes.get(scope)
        if prefix is not None:
            return prefix
    return ""


def _unmatchable(type_id: str) -> str:
    """``::Const``: Ruby's absolute spelling, and no table name folds to it in ``link_data_layer``."""
    return f"::{type_id[len('rb:') :]}"


def emit_models(
    out: FactBatch,
    model_tables: dict[str, str],
    associations: list[Association],
    *,
    declared: set[str],
    abstract: set[str],
    provenance: Callable[[str], Provenance | None],
    gaps: dict[str, int],
) -> None:
    for type_id, table in model_tables.items():
        out.add_node(Node(_entity(type_id), NodeKind.ENTITY, table, "ruby", provenance(type_id)))
    for assoc in associations:
        if assoc.owner not in model_tables:
            gaps["abstract_owner" if assoc.owner in abstract else "not_a_model"] += 1
            continue
        target = _target(assoc, declared)
        if target is None:
            gaps["inferred_undeclared"] += 1
            continue
        if target in declared and target not in model_tables:
            gaps["not_a_model"] += 1
            continue
        if target not in declared:
            # Named by its class (D35): its table is the gem's to decide, and a guessed one would merge
            # onto an in-repo table of that name.
            out.add_node(Node(_entity(target), NodeKind.ENTITY, _unmatchable(target), "ruby", external=True))
        out.add_edge(
            Edge(
                _entity(assoc.owner), _entity(target), EdgeKind.REFERENCES, Provenance(assoc.rel, assoc.line)
            )
        )


def _entity(type_id: str) -> str:
    return f"rb:entity:{type_id[len('rb:') :]}"


def _target(assoc: Association, declared: set[str]) -> str | None:
    """Rails's ``compute_type``: the owner's nesting innermost first, then the top level."""
    if assoc.class_name is not None:
        written = assoc.class_name
    elif assoc.macro in _PLURAL_MACROS:
        written = camelize(singularize(assoc.name))
    else:
        written = camelize(assoc.name)
    if written.startswith("::"):
        candidates = [written[2:]]
    else:
        segments = assoc.owner[len("rb:") :].split("::")
        candidates = ["::".join([*segments[:i], written]) for i in range(len(segments), 0, -1)] + [written]
    for candidate in candidates:
        if f"rb:{candidate}" in declared:
            return f"rb:{candidate}"
    return f"rb:{written.lstrip(':')}" if assoc.class_name is not None else None


# ---- db/schema.rb --------------------------------------------------------------------------------


def read_schema(source: bytes, rel: str, parse: Callable[[bytes], Any], gaps: dict[str, int]) -> DBSchema:
    """``create_table`` columns and ``add_foreign_key`` from a Rails ``schema.rb`` (D30)."""
    tables: dict[str, tuple[list[DBColumn], list[ForeignKey], Provenance]] = {}
    pending: list[tuple[str, ForeignKey]] = []
    for top in parse(source).root_node.named_children:
        block = top.child_by_field_name("block") if top.type == "call" else None
        if _text(top.child_by_field_name("method"), source) != "define" or block is None:
            continue
        body = block.child_by_field_name("body")
        for stmt in body.named_children if body is not None else []:
            if stmt.type != "call" or stmt.child_by_field_name("receiver") is not None:
                continue
            method = _text(stmt.child_by_field_name("method"), source)
            positional, opts = _split(stmt, source)
            line = stmt.start_point[0] + 1
            if method == "create_table":
                name = _literal(positional[0], source) if positional else None
                inner = stmt.child_by_field_name("block")
                if name is None or inner is None:
                    gaps["computed"] += 1
                    continue
                columns, fks = _columns(inner, source, rel)
                tables[name] = (columns, fks, Provenance(rel, line, stmt.end_point[0] + 1))
            elif method == "add_foreign_key" and len(positional) >= 2:
                src_table, ref_table = _literal(positional[0], source), _literal(positional[1], source)
                column = _literal(opts.get("column"), source) if "column" in opts else None
                if src_table is None or ref_table is None:
                    gaps["computed"] += 1
                    continue
                column = column or f"{singularize(ref_table)}_id"
                pending.append((src_table, ForeignKey(column, ref_table, "", Provenance(rel, line))))
            elif method == "create_view":
                gaps["view"] += 1
    for src_table, fk in pending:
        if src_table in tables:
            tables[src_table][1].append(fk)
    return DBSchema(
        database=rel,
        tables=tuple(
            DBTable(name, tuple(cols), tuple(fks), provenance=prov)
            for name, (cols, fks, prov) in tables.items()
        ),
    )


def _columns(block: TSNode, source: bytes, rel: str) -> tuple[list[DBColumn], list[ForeignKey]]:
    params = block.child_by_field_name("parameters")
    var = _text(params.named_children[0], source) if params is not None and params.named_children else ""
    columns: list[DBColumn] = []
    fks: list[ForeignKey] = []
    body = block.child_by_field_name("body")
    for stmt in body.named_children if body is not None else []:
        receiver = stmt.child_by_field_name("receiver") if stmt.type == "call" else None
        if receiver is None or _text(receiver, source) != var:
            continue
        kind = _text(stmt.child_by_field_name("method"), source)
        prov = Provenance(rel, stmt.start_point[0] + 1)
        positional, opts = _split(stmt, source)
        nullable = not ("null" in opts and opts["null"].type == "false")
        if kind in _NOT_COLUMNS:
            continue
        if kind == "timestamps":
            columns += [
                DBColumn("created_at", "datetime", nullable, prov),
                DBColumn("updated_at", "datetime", nullable, prov),
            ]
            continue
        name = _literal(positional[0], source) if positional else None
        if name is None:
            continue
        if kind in ("references", "belongs_to"):
            columns.append(DBColumn(f"{name}_id", "bigint", nullable, prov))
            if "polymorphic" in opts and opts["polymorphic"].type == "true":
                columns.append(DBColumn(f"{name}_type", "string", nullable, prov))
            if "foreign_key" in opts and opts["foreign_key"].type == "true":
                fks.append(ForeignKey(f"{name}_id", pluralize(name), "", prov))
            continue
        columns.append(DBColumn(name, kind, nullable, prov))
    return columns, fks


__all__ = [
    "ASSOCIATIONS",
    "GAPS",
    "Association",
    "default_table",
    "emit_models",
    "models",
    "read_association",
    "read_schema",
]
