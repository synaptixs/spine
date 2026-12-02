"""Ruby ``CALLS`` (P2 of the Ruby-on-Rails track, ``ruby-rails-support-roadmap.md`` §3.2, D8, D19–D23).

Two halves, the Perl front-end's shape. :func:`scan_method` and :func:`scan_top_level` run per file,
while :class:`~orchestrator.pkg.ruby_extractor.RubyExtractor` walks it, and turn every call into a
:class:`CallSite` — a symbolic record that needs no tree to outlive its file. :class:`CallResolver`
runs in ``finalize``, once the whole repository's classes, methods and mixins are known.

**Which identifiers are calls (Ruby's parser rule).** A bare ``foo`` is a local variable only after an
assignment to it earlier in the scope; otherwise it is a call on ``self``. A block opens a scope that
sees the enclosing locals, and what it binds stays inside it; ``def`` is a gate; ``for`` binds in the
enclosing scope. Parameters, ``rescue => e``, multiple assignment, pattern-matching captures and
``/(?<name>…)/ =~`` named captures all bind. Inside a block, ``it`` and ``_1``…``_9`` are the implicit
parameters. This module keeps its own copy of the rule, on purpose: ``pkg/scope.py`` is the
independent oracle that ``pkg verify`` checks the emitted edges against (``invented-call``), and an
oracle sharing the extractor's code could not catch the extractor's mistakes.

**Who calls (D21).** Inside a ``def`` with a node, the method. Top-level code — including every block
an RSpec file is made of — is the file's ``Module``, the B120 rule, so ``regression_gaps`` sees what a
spec exercises. A class or module body is not a caller in P2: its calls are ``has_many``/``validates``
DSL, which P3 and P4 read. A ``def`` with no node (one inside a block) has no caller, so its body is
not read at all.

**What resolves (D8a, D19, D20, D23).** A call on ``self`` resolves through Ruby's lookup order over
the repository's own declarations: prepended modules (last first), the class, included modules (last
first), then the superclass — ``extend``ed modules on the singleton side. It stops, unresolved, at the
first ancestor declared outside the repository (a gem may define the method), and where a class
reopened in two files includes two modules that both define the name (load order decides, and the
source does not say it). A constant receiver resolves through ``Module.nesting``; a method the repository
does not declare on it is ``CALLS`` to the receiver's ``Type`` (D20), in-repo or external. ``new`` is
always ``CALLS`` to the ``Type`` (D19, corpus/README's instantiation rule). ``super`` takes the next
definition after its own class in the same order; inside a module it depends on the includer, so it
stays unresolved.

**What is refused (D8, D22).** An untyped receiver (``order.lines``, ``Foo.new.bar``), ``send`` /
``public_send`` / ``__send__`` / ``method(:m)`` however literal the symbol, a value constant
(``MAX_ITEMS.times``, and ``ENV``/``ARGV``/``STDOUT``), a call on ``self`` that the lookup cannot place, a
bare call inside a block evaluated against another ``self`` (``instance_eval``, ``class_eval``,
``Class.new do``), and a constant an ancestor of the scope may shadow (D33). None becomes an edge; each is
an :class:`~orchestrator.pkg.unbound.UnboundCall` on the side list, so ``blast_radius`` can say "and
some calls named ``lines`` were not traced". ``require``/``require_relative`` are left off it: they are
already ``IMPORTS``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from orchestrator.pkg.unbound import MAX_RECEIVER_CHARS, UnboundCall

if TYPE_CHECKING:
    from tree_sitter import Node as TSNode

#: A constant path as written — the same rule P1 uses for superclasses and mixins.
CONSTANT_PATH = re.compile(r"(?:::)?[A-Z]\w*(?:::[A-Z]\w*)*")

#: An all-caps constant with an underscore (``MAX_ITEMS``) names a value, not a class. ``JSON``,
#: ``URI`` and ``CSV`` have no underscore and stay classes.
_VALUE_CONSTANT = re.compile(r"[A-Z][A-Z0-9]*_[A-Z0-9_]*")
#: Ruby's process-level value constants: objects, never classes, whatever their spelling.
_GLOBAL_VALUES = frozenset({"ENV", "ARGV", "ARGF", "STDIN", "STDOUT", "STDERR", "DATA"})
#: Calls whose block runs with another ``self`` (D8): a bare call inside one has no known receiver.
_OTHER_SELF_BLOCKS = frozenset(
    {"instance_eval", "instance_exec", "class_eval", "class_exec", "module_eval", "module_exec"}
)
#: ``Class.new do … end`` and its kin: the block is the body of an anonymous class.
_ANONYMOUS_BODIES = frozenset({("Class", "new"), ("Module", "new"), ("Struct", "new"), ("Data", "define")})

_DYNAMIC_SENDS = frozenset({"send", "public_send", "__send__"})
_NOT_RECORDED = frozenset({"require", "require_relative"})
_IMPLICIT_BLOCK_PARAMS = frozenset({"it", *(f"_{i}" for i in range(1, 10))})
_SCOPES = frozenset({"block", "do_block", "lambda"})
#: Nodes whose bodies are another method's, or a class body's — never this caller's.
_GATES = frozenset({"method", "singleton_method", "class", "module", "singleton_class"})
_SKIP = frozenset({"alias", "undef", "string_content"})
_NAMED_CAPTURE = re.compile(r"\(\?<([a-z_]\w*)>")

#: Shapes counted in :attr:`CallResolver.shapes` — a measurement side-channel, never facts.
SHAPES = (
    "self_resolved",
    "constant_resolved",
    "constructor",
    "type_fallback",
    "super_resolved",
    "attr",
    "refused_self",
    "refused_receiver",
    "refused_dynamic",
    "refused_super",
    "refused_value_constant",
    "refused_block_self",
    "refused_depth",
    "refused_shadowed",
)


@dataclass(frozen=True)
class CallSite:
    """One call, recorded while its file is parsed and resolved in ``finalize``.

    ``shape`` is ``self`` (implicit or explicit ``self`` receiver), ``const`` (a constant receiver,
    ``written`` as in the source), ``super``, or ``refused`` (never an edge; ``receiver`` is the
    evidence for the side list, ``refusal`` the shape counted).
    """

    caller: str
    shape: str
    name: str
    rel: str
    line: int
    module_id: str
    owner: str | None = None
    singleton: bool = False
    written: str = ""
    nesting: tuple[str, ...] = ()
    receiver: str = ""
    refusal: str = ""


@dataclass
class _Scan:
    caller: str
    rel: str
    source: bytes
    module_id: str
    owner: str | None
    singleton: bool
    nesting: tuple[str, ...]
    sites: list[CallSite] = field(default_factory=list)
    scopes: list[set[str]] = field(default_factory=list)
    blocks: int = 0
    #: Depth of blocks evaluated against another ``self`` (``instance_eval``, ``Class.new do``).
    other_self: int = 0

    # ---- scope -----------------------------------------------------------------------------------

    def local(self, name: str) -> bool:
        if self.blocks and name in _IMPLICIT_BLOCK_PARAMS:
            return True
        return any(name in s for s in self.scopes)

    def bind(self, name: str) -> None:
        if name:
            self.scopes[-1].add(name)

    # ---- sites -----------------------------------------------------------------------------------

    def site(
        self, node: TSNode, shape: str, name: str, *, written: str = "", receiver: str = "", refusal: str = ""
    ) -> None:
        self.sites.append(
            CallSite(
                caller=self.caller,
                shape=shape,
                name=name,
                rel=self.rel,
                line=node.start_point[0] + 1,
                module_id=self.module_id,
                owner=self.owner,
                singleton=self.singleton,
                written=written,
                nesting=self.nesting,
                receiver=receiver,
                refusal=refusal,
            )
        )

    def refuse(self, node: TSNode, name: str, receiver: str, refusal: str) -> None:
        self.site(node, "refused", name, receiver=_short(receiver), refusal=refusal)

    def call_on_self(self, node: TSNode, name: str) -> None:
        """A call on ``self`` — refused inside a block whose ``self`` is not this method's."""
        if self.other_self:
            self.refuse(node, name, "self", "refused_block_self")
        else:
            self.site(node, "self", name)

    # ---- the walk --------------------------------------------------------------------------------

    def visit_all(self, nodes: Iterable[TSNode]) -> None:
        for node in nodes:
            self.visit(node)

    def visit(self, node: TSNode) -> None:
        kind = node.type
        if kind in _GATES or kind in _SKIP:
            return
        if kind == "identifier":
            name = self.text(node)
            if not self.local(name):
                self.call_on_self(node, name)
        elif kind == "call":
            self.visit_call(node)
        elif kind == "super":
            self.site(node, "super", "")
        elif kind == "assignment":
            self.visit_assignment(node)
        elif kind == "operator_assignment":
            left = node.child_by_field_name("left")
            if left is not None and left.type == "identifier":
                self.bind(self.text(left))
            elif left is not None:
                self.visit_target(left)
            self.visit_field(node, "right")
        elif kind in _SCOPES:
            self.visit_scope(node)
        elif kind == "for":
            self.bind_names(node.child_by_field_name("pattern"))
            self.visit_field(node, "value")
            self.visit_field(node, "body")
        elif kind == "rescue":
            for child in node.named_children:
                if child.type == "exception_variable":
                    self.bind_names(child)
                elif child.type != "exceptions":
                    self.visit(child)
        elif kind in ("in_clause", "match_pattern", "test_pattern"):
            self.visit_field(node, "value")
            self.bind_pattern(node.child_by_field_name("pattern"))
            self.visit_field(node, "guard")
            self.visit_field(node, "body")
        elif kind == "binary" and self.named_captures(node):
            self.visit_field(node, "right")
        elif kind == "unary" and self.text(node.child_by_field_name("operator")) == "defined?":
            return  # `defined?(foo)` asks whether `foo` exists; it does not call it
        else:
            self.visit_all(node.named_children)

    def visit_field(self, node: TSNode, name: str) -> None:
        child = node.child_by_field_name(name)
        if child is not None:
            self.visit(child)

    def visit_call(self, node: TSNode) -> None:
        receiver = node.child_by_field_name("receiver")
        method = node.child_by_field_name("method")
        args = node.child_by_field_name("arguments")
        name = self.text(method)
        if method is not None and method.type == "super":
            self.site(node, "super", "")
        elif receiver is None or receiver.type == "self":
            if name in _DYNAMIC_SENDS or name == "method":
                literal = _first_symbol(args, self.source)
                self.refuse(node, literal or name, name, "refused_dynamic")
            elif name not in _NOT_RECORDED or receiver is not None:
                self.call_on_self(node, name)
        elif receiver.type in ("constant", "scope_resolution") and CONSTANT_PATH.fullmatch(
            self.text(receiver)
        ):
            self.site(node, "const", name, written=self.text(receiver))
        else:
            self.refuse(node, name, self.text(receiver), "refused_receiver")
            self.visit(receiver)
        if args is not None:
            self.visit_all(args.named_children)
        block = node.child_by_field_name("block")
        if block is None:
            return
        other = name in _OTHER_SELF_BLOCKS or (
            receiver is not None and (self.text(receiver), name) in _ANONYMOUS_BODIES
        )
        self.other_self += other
        self.visit(block)
        self.other_self -= other

    def visit_assignment(self, node: TSNode) -> None:
        left = node.child_by_field_name("left")
        if left is not None:
            # Declared before the right-hand side is read: in `x = x` the second `x` is the local.
            if left.type in ("identifier", "left_assignment_list", "destructured_left_assignment"):
                self.bind_names(left)
            else:
                self.visit_target(left)
        self.visit_field(node, "right")

    def visit_target(self, left: TSNode) -> None:
        """``self.name = v``, ``obj.x = v``, ``h[k] = v``: the setter is not a call P2 resolves, but
        its receiver and index are read."""
        if left.type == "call":
            receiver = left.child_by_field_name("receiver")
            if receiver is not None and receiver.type != "self":
                self.visit(receiver)
        elif left.type == "element_reference":
            self.visit_all(left.named_children)

    def visit_scope(self, node: TSNode) -> None:
        self.scopes.append(set())
        self.blocks += 1
        params = node.child_by_field_name("parameters")
        if params is not None:
            self.bind_params(params)
        body = node.child_by_field_name("body")
        if body is not None:
            self.visit(body)
        self.blocks -= 1
        self.scopes.pop()

    # ---- binding ---------------------------------------------------------------------------------

    def bind_params(self, params: TSNode) -> None:
        for child in params.named_children:
            if child.type == "identifier":
                self.bind(self.text(child))
            elif child.type == "destructured_parameter":
                self.bind_params(child)
            else:
                name = child.child_by_field_name("name")
                if name is not None:
                    self.bind(self.text(name))
                value = child.child_by_field_name("value")
                if value is not None:
                    self.visit(value)
        for local in params.children_by_field_name("locals"):
            self.bind(self.text(local))

    def bind_names(self, node: TSNode | None) -> None:
        if node is None:
            return
        if node.type == "identifier":
            self.bind(self.text(node))
            return
        if node.type in ("call", "element_reference"):
            self.visit_target(node)
            return
        for child in node.named_children:
            self.bind_names(child)

    def bind_pattern(self, node: TSNode | None) -> None:
        if node is None:
            return
        if node.type == "variable_reference_pattern":
            return  # `^pin` reads a local; it binds nothing
        if node.type == "identifier":
            self.bind(self.text(node))
            return
        if node.type == "keyword_pattern" and node.child_by_field_name("value") is None:
            self.bind(self.text(node.child_by_field_name("key")).rstrip(":"))
            return
        for child in node.named_children:
            self.bind_pattern(child)

    def named_captures(self, node: TSNode) -> bool:
        """``/(?<year>\\d+)/ =~ s`` binds ``year`` — only with a literal regex on the left."""
        operator = node.child_by_field_name("operator")
        left = node.child_by_field_name("left")
        if operator is None or self.text(operator) != "=~" or left is None or left.type != "regex":
            return False
        if any(c.type == "interpolation" for c in left.named_children):
            return False
        for name in _NAMED_CAPTURE.findall(self.text(left)):
            self.bind(name)
        return True

    def text(self, node: TSNode | None) -> str:
        return "" if node is None else self.source[node.start_byte : node.end_byte].decode("utf-8", "replace")


def scan_method(
    node: TSNode,
    *,
    caller: str,
    rel: str,
    source: bytes,
    module_id: str,
    owner: str | None,
    singleton: bool,
    nesting: tuple[str, ...],
) -> list[CallSite]:
    """Every call in one ``def``'s body, with its parameters bound first."""
    scan = _Scan(caller, rel, source, module_id, owner, singleton, nesting, scopes=[set()])
    params = node.child_by_field_name("parameters")
    if params is not None:
        scan.bind_params(params)
    body = node.child_by_field_name("body")
    return _run(scan, [body] if body is not None else [])


def scan_top_level(root: TSNode, *, rel: str, source: bytes, module_id: str) -> list[CallSite]:
    """Every call in a file's top-level code, the file's ``Module`` its caller (D21).

    A class or module body is skipped, but a top-level class's superclass expression is read: it is
    evaluated at load time, in the top-level scope (``class Widget < Struct.new(:name)``).
    """
    scan = _Scan(module_id, rel, source, module_id, None, False, (), scopes=[set()])
    nodes: list[TSNode] = []
    for child in root.named_children:
        if child.type == "class":
            superclass = child.child_by_field_name("superclass")
            if superclass is not None:
                nodes.extend(superclass.named_children)
        else:
            nodes.append(child)
    return _run(scan, nodes)


def _run(scan: _Scan, nodes: list[TSNode]) -> list[CallSite]:
    # A pathological expression (a several-thousand-link call chain) — fewer edges, never a crashed
    # extraction. What was recorded before the limit stands, and the cut is counted (``refused_depth``).
    try:
        scan.visit_all(nodes)
    except RecursionError:
        scan.sites.append(
            CallSite(scan.caller, "refused", "", scan.rel, 0, scan.module_id, refusal="refused_depth")
        )
    return scan.sites


# ---- resolution -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Mixin:
    """``include``/``extend``/``prepend`` of a resolved target, in source order."""

    kind: str
    target: str
    rel: str
    order: tuple[str, int, int]


@dataclass(frozen=True)
class _Level:
    """One entry of a lookup order: whose methods, which side, and the include that brought it."""

    owner: str
    singleton: bool
    via: tuple[str, str] | None = None  # (type that included it, file of the include)
    external: bool = False


_EXTERNAL = "external"
_AMBIGUOUS = "ambiguous"
_MISSING = "missing"
_ATTR = "attr"


class CallResolver:
    """Resolves :class:`CallSite` records against the whole repository's declarations."""

    def __init__(
        self,
        *,
        declared: set[str],
        modules: set[str],
        methods: dict[tuple[str, bool], dict[str, str]],
        attrs: dict[tuple[str, bool], set[str]],
        superclasses: dict[str, set[str]],
        mixins: dict[str, list[Mixin]],
        values: set[str],
        namespaces: AbstractSet[str] = frozenset(),
    ) -> None:
        self.declared = declared
        self.modules = modules
        self.methods = methods
        self.attrs = attrs
        self.superclasses = superclasses
        self.mixins = {t: sorted(ms, key=lambda m: m.order) for t, ms in mixins.items()}
        self.values = values
        self.namespaces = namespaces
        self.shapes: dict[str, int] = dict.fromkeys(SHAPES, 0)
        self.unbound: list[UnboundCall] = []
        self._orders: dict[tuple[str, bool], list[_Level]] = {}

    # ---- lookup orders ---------------------------------------------------------------------------

    def _mixed(self, type_id: str, kind: str) -> list[Mixin]:
        return [m for m in self.mixins.get(type_id, []) if m.kind == kind]

    def _module_order(
        self, mod: str, via: tuple[str, str] | None, seen: set[str], inherited: frozenset[str] = frozenset()
    ) -> list[_Level]:
        """``mod`` with its prepends before it and its includes after it. A module in ``inherited`` —
        already among the superclass's ancestors — is skipped by ``include``, as Ruby skips it."""
        if mod not in self.declared:
            return [_Level(mod, False, via, external=True)]
        if mod in seen:
            return []
        seen.add(mod)
        out: list[_Level] = []
        for m in reversed(self._mixed(mod, "prepend")):
            out += self._module_order(m.target, (mod, m.rel), seen, inherited)
        out.append(_Level(mod, False, via))
        for m in reversed(self._mixed(mod, "include")):
            if m.target not in inherited:
                out += self._module_order(m.target, (mod, m.rel), seen, inherited)
        return out

    def order(self, type_id: str, singleton: bool) -> list[_Level]:
        """Ruby's lookup order for ``type_id`` (instance side, or the singleton side)."""
        key = (type_id, singleton)
        if key not in self._orders:
            self._orders[key] = self._order(type_id, singleton, set())
        return self._orders[key]

    def _order(self, type_id: str, singleton: bool, seen: set[str]) -> list[_Level]:
        if type_id not in self.declared:
            return [_Level(type_id, singleton, external=True)]
        if type_id in seen:
            return []  # an inheritance cycle: the source is wrong, the walk still ends
        seen.add(type_id)
        supers = self.superclasses.get(type_id, set())
        # Two superclasses (a class reopened with a different one) follow neither: which one Ruby
        # keeps depends on load order, so the walk ends there and the call stays unresolved.
        rest = self._order(next(iter(supers)), singleton, seen) if len(supers) == 1 else []
        inherited = frozenset(lv.owner for lv in rest if not lv.singleton and not lv.external)
        out: list[_Level] = []
        if singleton:
            out.append(_Level(type_id, True))
            for m in reversed(self._mixed(type_id, "extend")):
                if m.target not in inherited:
                    out += self._module_order(m.target, (type_id, m.rel), set(), inherited)
        else:
            out += self._module_order(type_id, None, set(), inherited)
        return out + rest

    def lookup(self, levels: list[_Level], name: str) -> tuple[str, str | None]:
        for level in levels:
            if level.external:
                return _EXTERNAL, None
            fid = self.methods.get((level.owner, level.singleton), {}).get(name)
            attr = name in self.attrs.get((level.owner, level.singleton), set())
            if fid is not None:
                # A `def` and an `attr_reader` of one name: whichever Ruby loads last wins, and across
                # reopenings the source does not say which that is — no edge.
                if attr or (level.via is not None and self._conflict(level.owner, level.via, name)):
                    return _AMBIGUOUS, None
                return "found", fid
            if attr:
                return _ATTR, None
        return _MISSING, None

    def _conflict(self, owner: str, via: tuple[str, str], name: str) -> bool:
        """Another include into the same class, from a different file, may also define ``name``: it
        declares it, or reaches a module declared outside the repository, which may. Which include
        Ruby loads last is load order, and the source does not say it."""
        includer, rel = via
        for m in self.mixins.get(includer, []):
            if m.rel == rel or m.target == owner:
                continue
            for level in self._module_order(m.target, None, set()):
                if level.external or name in self.methods.get((level.owner, False), {}):
                    return True
        return False

    # ---- sites -----------------------------------------------------------------------------------

    def resolve(self, site: CallSite) -> tuple[str, bool] | None:
        """The ``CALLS`` target for one site and whether it is external, or ``None`` when refused."""
        if site.shape == "refused":
            return self._refuse(site, site.name, site.receiver, site.refusal)
        if site.shape == "self":
            return self._resolve_self(site)
        if site.shape == "const":
            return self._resolve_const(site)
        return self._resolve_super(site)

    def _resolve_self(self, site: CallSite) -> tuple[str, bool] | None:
        if site.owner is None:
            fid = self.methods.get((site.module_id, False), {}).get(site.name)
            if fid is not None:
                return self._hit("self_resolved", fid)
            return self._refuse(site, site.name, "self", "refused_self")
        if site.singleton and site.name == "new":
            return self._hit("constructor", site.owner)
        status, fid = self.lookup(self.order(site.owner, site.singleton), site.name)
        if fid is not None:
            return self._hit("self_resolved", fid)
        if status == _ATTR:
            self.shapes["attr"] += 1
            return None
        return self._refuse(site, site.name, "self", "refused_self")

    def _resolve_const(self, site: CallSite) -> tuple[str, bool] | None:
        target, refusal = self._constant(site)
        if target is None:
            return self._refuse(site, site.name, site.written, refusal)
        if site.name == "new":
            return self._hit("constructor", target, external=target not in self.declared)
        if target not in self.declared:
            return self._hit("type_fallback", target, external=True)
        status, fid = self.lookup(self.order(target, True), site.name)
        if fid is not None:
            return self._hit("constant_resolved", fid)
        if status == _ATTR:
            self.shapes["attr"] += 1
            return None
        return self._hit("type_fallback", target)

    def _resolve_super(self, site: CallSite) -> tuple[str, bool] | None:
        method = site.caller.rsplit("." if site.singleton else "#", 1)[-1]
        if site.owner is None or site.owner in self.modules:
            return self._refuse(site, method, "super", "refused_super")
        levels = self.order(site.owner, site.singleton)
        own = next(
            (i for i, lv in enumerate(levels) if lv.owner == site.owner and lv.singleton == site.singleton),
            None,
        )
        if own is not None:
            status, fid = self.lookup(levels[own + 1 :], method)
            if fid is not None and fid != site.caller:  # a malformed cycle can list the class again
                return self._hit("super_resolved", fid)
        return self._refuse(site, method, "super", "refused_super")

    def ancestor_declares(self, owner: str | None, head: str) -> bool:
        """Some in-repo ancestor of ``owner`` (its superclasses and mixins) declares ``Ancestor::head``.

        Ruby looks a constant up lexically, then through the innermost scope's ancestors, then at the
        top level. P2 does not walk the ancestors (D33), so when one of them declares the name the
        top-level candidate may be the wrong constant: the caller refuses.
        """
        if owner is None or owner not in self.declared:
            return False
        return any(
            not lv.external and lv.owner != owner and f"{lv.owner}::{head}" in self.declared
            for lv in self.order(owner, False)
        )

    def _constant(self, site: CallSite) -> tuple[str | None, str]:
        """The Type a constant receiver names, or ``None`` and the refusal shape: a value constant
        (``refused_value_constant``), or a name a scope or an ancestor may bind otherwise
        (``refused_shadowed``: a head bound by a namespace, D33)."""
        value = "refused_value_constant"
        target = lexical_constant(site.written, site.nesting, self.declared, self.values, self.namespaces)
        if target is None:
            head = site.written.split("::", 1)[0]
            bound_to_value = any(
                f"rb:{scope}::{site.written}" in self.values or f"rb:{scope}::{head}" in self.values
                for scope in site.nesting
            )
            return None, value if bound_to_value else "refused_shadowed"
        if target != TOP_LEVEL:
            return target, ""
        bare = site.written.lstrip(":")
        head = bare.split("::", 1)[0]
        if f"rb:{bare}" in self.values or bare in _GLOBAL_VALUES:
            return None, value
        if (
            not site.written.startswith("::")
            and site.nesting
            and self.ancestor_declares(f"rb:{site.nesting[-1]}", head)
        ):
            return None, "refused_shadowed"
        if f"rb:{bare}" not in self.declared and _VALUE_CONSTANT.fullmatch(bare.rsplit("::", 1)[-1]):
            return None, value
        return f"rb:{bare}", ""

    def _hit(self, shape: str, target: str, *, external: bool = False) -> tuple[str, bool]:
        self.shapes[shape] += 1
        return target, external

    def _refuse(self, site: CallSite, member: str, receiver: str, shape: str) -> tuple[str, bool] | None:
        self.shapes[shape] += 1
        if member:
            self.unbound.append(UnboundCall(site.caller, member, site.rel, site.line, _short(receiver)))
        return None


TOP_LEVEL = "<top-level>"


def lexical_constant(
    written: str,
    nesting: tuple[str, ...],
    declared: AbstractSet[str],
    values: AbstractSet[str] = frozenset(),
    namespaces: AbstractSet[str] = frozenset(),
) -> str | None:
    """Ruby's lexical step for a constant path: through ``Module.nesting``, innermost first.

    Returns the declared type the path names in a lexical scope; :data:`TOP_LEVEL` when no
    enclosing scope has it (the caller decides about ancestors and the top level); ``None`` when a
    scope binds the path's *head* but not the rest (``Bar::Baz`` where only ``A::Bar`` exists — Ruby
    stops at ``A::Bar``, so the top-level ``Bar::Baz`` is never the answer), or binds it to a value.
    ``namespaces`` are modules Zeitwerk defines from a directory (``app/models/admin/`` → ``Admin``)
    that no file declares: they bind a head too, though they are not types.
    """
    if written.startswith("::"):
        return TOP_LEVEL
    head = written.split("::", 1)[0]
    for scope in reversed(nesting):
        full = f"rb:{scope}::{written}"
        if full in declared:
            return full
        if full in values:
            return None
        bound = f"rb:{scope}::{head}"
        if bound in declared or bound in values or bound in namespaces:
            return None
    return TOP_LEVEL


def _first_symbol(args: TSNode | None, source: bytes) -> str:
    if args is None or not args.named_children:
        return ""
    first = args.named_children[0]
    if first.type != "simple_symbol":
        return ""
    return source[first.start_byte : first.end_byte].decode("utf-8", "replace")[1:]


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= MAX_RECEIVER_CHARS else text[: MAX_RECEIVER_CHARS - 1] + "…"


__all__ = [
    "SHAPES",
    "CallResolver",
    "CallSite",
    "Mixin",
    "TOP_LEVEL",
    "lexical_constant",
    "scan_method",
    "scan_top_level",
]
