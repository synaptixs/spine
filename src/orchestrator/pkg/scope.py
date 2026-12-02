"""What a call site's enclosing scopes bind — per language, over the same parser.

The invention oracle asks one question of a ``CALLS`` edge: *was the name at the call
site bound by the calling function itself?* If it was, the call goes through a parameter,
a local, or a nested closure, and any edge to a file-level definition of that name is
fiction. :mod:`orchestrator.pkg.invention` answers that question for Python with the
stdlib ``ast``. This module answers it for the tree-sitter front-ends.

**This is a second implementation on purpose, and that is the whole point of an oracle.**
``c_extractor._bound_names`` already computes bindings, and reusing it here would build a
detector that agrees with the extractor by construction — including where the extractor is
wrong. The measurement is only worth taking if it can disagree. What is deliberately *not*
duplicated is the parser: each language is parsed with the same factory the front-end used,
because a second grammar would be a second opinion about the syntax, and then a disagreement
would not tell us which side was wrong.

**Only bindings inside a function count.** A file-level ``function send() {}`` binds ``send``
too, but that is the target the extractor resolved to, and calling it is correct. Invention is
*shadowing* — a binding strictly inside the calling function, which the front-ends' name→id
tables (file-level callables, sibling methods) cannot see. So :class:`Scope` carries ``local``,
and the file scope is excluded from the test.

Every walked language is in :data:`WALKERS`; the excluded ones are in :data:`NOT_APPLICABLE`, with
reasons rather than silence — two of them:

- **Java** — the JLS gives variables and methods separate namespaces (§6.5.7), so ``int send``
  does not shadow ``send()``. A shadowing test would report false positives, not findings.
- **SQL** — the ``CALL``/``PERFORM`` fallback matches two keywords and a parenthesis; there is
  no lexical scope for a name to be bound in.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from tree_sitter import Node as TSNode


@dataclass(frozen=True)
class Binding:
    """A name, and the first line at which it is in scope.

    The line matters, and getting it wrong invents findings. Go's spec starts a short
    variable declaration's scope *after* the statement, so ``cmd := cmd(binaryPath, …)``
    calls the package-level ``cmd`` — legitimately — while binding a local of the same name
    for everything below it. Treating the binding as covering its own declaration reported
    that as fiction; it is idiomatic Go, and C and C++ read the same way.

    Parameters are in scope from the head of the function; declarations from the line after
    they end. TypeScript and C# are held to the same rule even though both forbid
    use-before-declaration outright — where the language makes the earlier call impossible,
    the conservative reading costs nothing, and this oracle is precision-first for the same
    reason the graph is.
    """

    name: str
    line: int


@dataclass(frozen=True)
class Scope:
    """A line range and the names bound directly in it.

    ``local`` is False only for the file scope. A name bound there is a declaration the
    front-end can resolve, not a shadow of one.
    """

    start: int
    end: int
    bindings: tuple[Binding, ...]
    local: bool

    @property
    def names(self) -> frozenset[str]:
        return frozenset(b.name for b in self.bindings)


@dataclass(frozen=True)
class BareCall:
    """A call site whose callee is a plain identifier — the only shape that can be shadowed.

    ``obj.method()`` is excluded: the name that could be shadowed there is ``obj``, and
    resolving it is a different question (the front-ends already refuse it without a type).
    """

    line: int
    name: str


@dataclass(frozen=True)
class FileScopes:
    """Every scope in one file, and every bare-identifier call site."""

    scopes: tuple[Scope, ...]
    calls: tuple[BareCall, ...]

    def shadowed(self, line: int) -> frozenset[str]:
        """Names bound by some function enclosing ``line``, and in scope *at* it.

        The file scope is excluded: a name bound there is the declaration the front-end
        resolved to, and calling it is correct.
        """
        return frozenset(
            b.name
            for s in self.scopes
            if s.local and s.start <= line <= s.end
            for b in s.bindings
            if line >= b.line
        )

    def bare_call_names(self, line: int) -> frozenset[str]:
        return frozenset(c.name for c in self.calls if c.line == line)


# ---- the per-language contract ---------------------------------------------


class _Lang(Protocol):
    """One language's answer to: what opens a scope, what binds a name, what is a call."""

    scope_nodes: frozenset[str]
    call_nodes: frozenset[str]

    def params(self, node: TSNode, src: bytes) -> Iterable[str]:
        """Names a scope node binds in *its own* body — parameters, captures."""

    def declares(self, node: TSNode, src: bytes) -> Iterable[str]:
        """Names this node binds in the *enclosing* scope — locals, loop vars, catch targets."""

    # Optional. Every grammar here but Kotlin's puts the callee in a ``function``
    # field, so ``collect`` reads that by default; a walker whose grammar spells it
    # differently overrides this instead of forcing a field name the parser lacks.
    # Returning "" means "not a bare call", which is what a qualified callee is.


def _text(node: TSNode | None, src: bytes) -> str:
    return "" if node is None else src[node.start_byte : node.end_byte].decode("utf-8", "replace")


@dataclass
class _Open:
    start: int
    end: int
    local: bool
    bindings: list[Binding] = field(default_factory=list)


def collect(root: TSNode, src: bytes, lang: _Lang) -> FileScopes:
    """Walk once: attribute every binding to its innermost scope, record every bare call.

    Scopes are recorded as line ranges and tested by containment afterwards rather than
    resolved during the walk, so declaration order inside a scope does not change what a
    later line sees — only :class:`Binding`'s own line does.
    """
    opened: list[_Open] = [_Open(1, 1 << 30, local=False)]

    def visit(node: TSNode, current: _Open) -> None:
        scope = current
        if node.type in lang.scope_nodes:
            start = node.start_point[0] + 1
            scope = _Open(
                start,
                node.end_point[0] + 1,
                local=True,
                bindings=[Binding(n, start) for n in lang.params(node, src)],
            )
            opened.append(scope)
        else:
            # A declaration binds from the line after it ends — see `Binding`.
            from_line = node.end_point[0] + 2
            current.bindings.extend(Binding(n, from_line) for n in lang.declares(node, src))
            if node.type in lang.call_nodes:
                bare = getattr(lang, "callee", None)
                if bare is not None:
                    name = bare(node, src)
                    if name:
                        calls.append(BareCall(node.start_point[0] + 1, name))
                else:
                    fn = node.child_by_field_name("function")
                    if fn is not None and fn.type == "identifier":
                        calls.append(BareCall(node.start_point[0] + 1, _text(fn, src)))
        for child in node.named_children:
            visit(child, scope)

    calls: list[BareCall] = []
    visit(root, opened[0])
    return FileScopes(
        scopes=tuple(Scope(o.start, o.end, tuple(o.bindings), o.local) for o in opened),
        calls=tuple(calls),
    )


# ---- helpers shared by more than one walker --------------------------------


def _idents(node: TSNode | None, src: bytes, kinds: frozenset[str]) -> Iterator[str]:
    """Every identifier of ``kinds`` in a subtree — for destructuring patterns and name lists.

    Safe only on subtrees that hold no type annotation: a pattern's type is a *sibling* field
    in every grammar walked here, never a child, so descending cannot pick up a type's own
    parameter names.
    """
    if node is None:
        return
    if node.type in kinds:
        yield _text(node, src)
        return
    for child in node.named_children:
        yield from _idents(child, src, kinds)


def _named_fields(node: TSNode, src: bytes, fname: str) -> Iterator[str]:
    """Every child of ``node`` under field ``fname`` — Go's ``a, b int`` repeats ``name``."""
    for i, child in enumerate(node.children):
        if child.is_named and node.field_name_for_child(i) == fname:
            yield _text(child, src)


# ---- TypeScript -------------------------------------------------------------

_TS_PATTERN_IDS = frozenset({"identifier", "shorthand_property_identifier_pattern"})

# Field to follow instead of every named child, for the pattern nodes that carry an
# expression alongside the name. `const { arg: slotName = createSimpleExpression(…) } = x`
# binds `slotName`; a blind identifier sweep also binds `createSimpleExpression`, and then
# every legitimate call to that import reads as a shadowed call. Measured on vue/core:
# 3 of 4 findings were this, and all three were fiction.
_TS_PATTERN_FIELD = {"pair_pattern": "value", "assignment_pattern": "left"}


def _ts_pattern_names(node: TSNode | None, src: bytes) -> Iterator[str]:
    """Names a TypeScript binding pattern binds — never a default value's contents."""
    if node is None:
        return
    if node.type in _TS_PATTERN_IDS:
        yield _text(node, src)
        return
    field_name = _TS_PATTERN_FIELD.get(node.type)
    if field_name is not None:
        yield from _ts_pattern_names(node.child_by_field_name(field_name), src)
        return
    if node.type in ("object_pattern", "array_pattern", "rest_pattern", "object_assignment_pattern"):
        for child in node.named_children:
            yield from _ts_pattern_names(child, src)


class _TypeScript:
    scope_nodes = frozenset(
        {
            "function_declaration",
            "generator_function_declaration",
            "function_expression",
            "generator_function",
            "function",
            "arrow_function",
            "method_definition",
        }
    )
    call_nodes = frozenset({"call_expression"})

    def params(self, node: TSNode, src: bytes) -> Iterable[str]:
        # `x => x()` binds through the `parameter` field; everything else through
        # `parameters`. Only the DIRECT children of `formal_parameters` are read: a
        # parameter typed `(v: string) => void` carries its own `formal_parameters`
        # under the `type` field, and `v` is bound nowhere.
        single = node.child_by_field_name("parameter")
        if single is not None:
            return list(_ts_pattern_names(single, src))
        params = node.child_by_field_name("parameters")
        if params is None:
            return []
        out: list[str] = []
        for child in params.named_children:
            pattern = child.child_by_field_name("pattern") or (
                child if child.type in _TS_PATTERN_IDS else None
            )
            out.extend(_ts_pattern_names(pattern, src))
        return out

    def declares(self, node: TSNode, src: bytes) -> Iterable[str]:
        if node.type == "variable_declarator":  # let / const / var
            return _ts_pattern_names(node.child_by_field_name("name"), src)
        if node.type in ("for_in_statement", "for_statement"):
            return _ts_pattern_names(node.child_by_field_name("left"), src)
        if node.type == "catch_clause":
            return _ts_pattern_names(node.child_by_field_name("parameter"), src)
        if node.type in ("function_declaration", "generator_function_declaration"):
            return [_text(node.child_by_field_name("name"), src)]
        return []


# ---- Go ---------------------------------------------------------------------


class _Go:
    scope_nodes = frozenset({"function_declaration", "method_declaration", "func_literal"})
    call_nodes = frozenset({"call_expression"})

    def params(self, node: TSNode, src: bytes) -> Iterable[str]:
        out: list[str] = []
        for fname in ("receiver", "parameters", "type_parameters", "result"):
            plist = node.child_by_field_name(fname)
            if plist is None:
                continue
            # Direct children only: `Send func(string)` nests a `parameter_list` under its
            # `type`, and those inner names are bound nowhere.
            for decl in plist.named_children:
                out.extend(_named_fields(decl, src, "name"))
        return out

    def declares(self, node: TSNode, src: bytes) -> Iterable[str]:
        if node.type == "short_var_declaration":  # `x := ...`
            return _idents(node.child_by_field_name("left"), src, frozenset({"identifier"}))
        if node.type in ("var_spec", "const_spec"):
            return _named_fields(node, src, "name")
        if node.type == "range_clause":
            return _idents(node.child_by_field_name("left"), src, frozenset({"identifier"}))
        if node.type == "type_switch_statement":
            return _idents(node.child_by_field_name("alias"), src, frozenset({"identifier"}))
        return []


# ---- Kotlin -----------------------------------------------------------------


def _own_name(node: TSNode, src: bytes) -> list[str]:
    """The declared name of a Kotlin binding — its first *direct* identifier child.

    ``_idents`` cannot be used here: it descends a whole subtree, and its safety
    note ("a pattern's type is a sibling field, never a child") does not hold for
    this grammar — ``parameter`` puts ``topic: Topic`` in one node, so a subtree
    walk would bind the *type name* ``Topic`` as if it were a variable.
    """
    for child in node.named_children:
        if child.type == "identifier":
            return [_text(child, src)]
    return []


class _Kotlin:
    """Kotlin *can* shadow a call, which is why it is walked rather than excused.

    Java is in ``NOT_APPLICABLE`` because the JLS gives variables and methods
    separate namespaces — ``helper`` the field and ``helper()`` the method cannot
    collide. Kotlin has one namespace and an ``invoke`` convention, so::

        val helper = ::other      // a function reference in a local
        helper()                  // calls `other`, NOT the member `helper()`

    is a genuine ambiguity at the call site, and a front-end that resolved the
    bare call to the member would fabricate an edge. The extractor skips it; this
    walker is the independent oracle that says whether it really did.

    ``lambda_literal`` and ``anonymous_function`` open scopes because a lambda
    parameter — including the implicit ``it`` — binds inside the lambda only.
    """

    # `for_statement` and `catch_block` are **scopes**, not declarations: their name binds
    # inside their own span, where a `val` binds only from the line after it ends. Both
    # were missing entirely, and that mattered more than a missing binding usually does —
    # this walker is the *oracle* for D9, so a name it fails to bind is a name it cannot
    # report the extractor for fabricating, and the extractor had the identical gap. So
    # `for (helper in fns) { helper() }` produced an invented edge that the invention check
    # then certified as clean. This module's own docstring forbids exactly that ("a
    # detector that agrees with the extractor by construction"), and `_CFamily` has always
    # walked `for_range_loop` for the same reason.
    scope_nodes = frozenset(
        {"function_declaration", "lambda_literal", "anonymous_function", "for_statement", "catch_block"}
    )
    call_nodes = frozenset({"call_expression"})

    def params(self, node: TSNode, src: bytes) -> Iterable[str]:
        if node.type == "for_statement":
            names: list[str] = []
            for c in node.named_children:
                if c.type == "variable_declaration":
                    names.extend(_own_name(c, src))
                elif c.type == "multi_variable_declaration":  # `for ((key, value) in m)`
                    for inner in c.named_children:
                        if inner.type == "variable_declaration":
                            names.extend(_own_name(inner, src))
            return names
        if node.type == "catch_block":
            name = next((c for c in node.named_children if c.type == "identifier"), None)
            return [_text(name, src)] if name is not None else []
        out: list[str] = []
        for holder in node.named_children:
            if holder.type not in ("function_value_parameters", "lambda_parameters"):
                continue
            for decl in holder.named_children:
                if decl.type in ("parameter", "variable_declaration"):
                    out.extend(_own_name(decl, src))
                elif decl.type == "multi_variable_declaration":
                    # A destructured lambda parameter, `{ (key, value) -> … }`. The oracle
                    # has to see every name the extractor sees or it certifies the
                    # extractor's own blind spot as clean — which is exactly what happened
                    # for the `for` form (#392) and, until this line, for the lambda form
                    # too: `score_invention` reported `invented: []` over a fabricated edge.
                    for inner in decl.named_children:
                        if inner.type == "variable_declaration":
                            out.extend(_own_name(inner, src))
        if node.type == "lambda_literal":
            # The implicit receiver of a lambda with no declared parameters. It is
            # bound even though nothing writes it down, so a call to `it()` is not
            # a bare call to anything this file declares.
            out.append("it")
        return out

    def declares(self, node: TSNode, src: bytes) -> Iterable[str]:
        if node.type != "property_declaration":
            return []
        out: list[str] = []
        for child in node.named_children:
            if child.type == "variable_declaration":
                out.extend(_own_name(child, src))
            elif child.type == "multi_variable_declaration":  # `val (a, b) = pair`
                for inner in child.named_children:
                    if inner.type == "variable_declaration":
                        out.extend(_own_name(inner, src))
        return out

    def callee(self, node: TSNode, src: bytes) -> str:
        """Kotlin's ``call_expression`` has no ``function`` field — the callee is first.

        Only an unqualified ``identifier`` is a bare call. A ``navigation_expression``
        callee (``dao.load()``) is qualified and cannot be shadowed by a local.
        """
        first = next(iter(node.named_children), None)
        return _text(first, src) if first is not None and first.type == "identifier" else ""


# ---- C# ---------------------------------------------------------------------


class _CSharp:
    scope_nodes = frozenset(
        {
            "method_declaration",
            "constructor_declaration",
            "destructor_declaration",
            "operator_declaration",
            "local_function_statement",
            "lambda_expression",
            "anonymous_method_expression",
            "accessor_declaration",
        }
    )
    call_nodes = frozenset({"invocation_expression"})

    def params(self, node: TSNode, src: bytes) -> Iterable[str]:
        out: list[str] = []
        for fname in ("parameters", "parameter_list"):
            plist = node.child_by_field_name(fname)
            if plist is None:
                continue
            for p in plist.named_children:
                name = p.child_by_field_name("name")
                out.append(_text(name, src) if name is not None else _text(p, src))
        return [n for n in out if n]

    def declares(self, node: TSNode, src: bytes) -> Iterable[str]:
        if node.type == "variable_declarator":
            name = node.child_by_field_name("name")
            return [_text(name if name is not None else node, src)]
        if node.type in ("foreach_statement", "catch_declaration"):
            target = node.child_by_field_name("left") or node.child_by_field_name("name")
            return [_text(target, src)] if target is not None else []
        if node.type == "local_function_statement":
            return [_text(node.child_by_field_name("name"), src)]
        return []


# ---- C and C++ --------------------------------------------------------------

# Declarator wrappers, in the order the grammar nests them: `void (*send)(char *)` is
# function_declarator → parenthesized_declarator → pointer_declarator → identifier. Each is
# followed through its `declarator` field only — descending into `parameters` would bind the
# parameter names of a function *pointer*, which are bound nowhere.
_DECL_WRAPPERS = frozenset(
    {
        "init_declarator",
        "pointer_declarator",
        "reference_declarator",
        "array_declarator",
        "function_declarator",
        "parenthesized_declarator",
        "attributed_declarator",
        "abstract_function_declarator",
    }
)
_DECL_NAMES = frozenset({"identifier", "field_identifier", "qualified_identifier"})
_UNFIELDED_WRAPPERS = frozenset({"parenthesized_declarator", "reference_declarator", "pointer_declarator"})


def _declarator_name(node: TSNode | None, src: bytes) -> str | None:
    """The innermost declared name of a C/C++ declarator, or None for an abstract one."""
    cur = node
    seen = 0
    while cur is not None and seen < 32:  # a declarator cannot nest meaningfully deeper
        if cur.type in _DECL_NAMES:
            return _text(cur, src)
        if cur.type not in _DECL_WRAPPERS:
            return None
        nxt = cur.child_by_field_name("declarator")
        if nxt is None and cur.type in _UNFIELDED_WRAPPERS:
            # `for (auto &item : xs)` nests the identifier under `reference_declarator`
            # with no field name at all; parentheses do the same.
            nxt = cur.named_children[0] if cur.named_children else None
        cur = nxt
        seen += 1
    return None


def _c_parameters(node: TSNode) -> TSNode | None:
    """The ``parameter_list`` of a definition, through any declarator wrappers around it."""
    cur = node.child_by_field_name("declarator")
    seen = 0
    while cur is not None and seen < 32:
        plist = cur.child_by_field_name("parameters")
        if plist is not None:
            return plist
        cur = cur.child_by_field_name("declarator")
        seen += 1
    return None


class _CFamily:
    call_nodes = frozenset({"call_expression"})

    def __init__(self, *, scope_nodes: frozenset[str]) -> None:
        self.scope_nodes = scope_nodes

    def params(self, node: TSNode, src: bytes) -> Iterable[str]:
        plist = _c_parameters(node)
        if plist is None:
            return []
        out: list[str] = []
        for p in plist.named_children:
            name = _declarator_name(p.child_by_field_name("declarator"), src)
            if name:
                out.append(name)
        return out

    def declares(self, node: TSNode, src: bytes) -> Iterable[str]:
        if node.type == "declaration":
            out: list[str] = []
            for i, child in enumerate(node.children):
                if child.is_named and node.field_name_for_child(i) == "declarator":
                    name = _declarator_name(child, src)
                    if name:
                        out.append(name)
            return out
        if node.type in ("for_range_loop", "init_declarator"):
            name = _declarator_name(node.child_by_field_name("declarator"), src)
            return [name] if name else []
        return []


_C = _CFamily(scope_nodes=frozenset({"function_definition"}))
_CPP = _CFamily(scope_nodes=frozenset({"function_definition", "lambda_expression"}))


class _Rust:
    scope_nodes = frozenset({"function_item", "block", "closure_expression", "for_expression", "match_arm"})
    call_nodes = frozenset({"call_expression"})

    def params(self, node: TSNode, src: bytes) -> Iterable[str]:
        if node.type == "function_item":
            params = next((c for c in node.named_children if c.type == "parameters"), None)
            if params is None:
                return []
            return [
                _text(c, src)
                for p in params.named_children
                if p.type == "parameter"
                for c in p.named_children
                if c.type == "identifier"
            ]
        if node.type in {"closure_expression", "for_expression", "match_arm"}:
            pattern = node.child_by_field_name("pattern")
            if pattern is None:
                pattern = next(
                    (
                        c
                        for c in node.named_children
                        if c.type
                        in {
                            "closure_parameters",
                            "identifier",
                            "tuple_pattern",
                            "tuple_struct_pattern",
                            "struct_pattern",
                        }
                    ),
                    None,
                )
            return [_text(c, src) for c in _rust_pattern_names(pattern)]
        return []

    def declares(self, node: TSNode, src: bytes) -> Iterable[str]:
        if node.type != "let_declaration":
            return []
        pattern = node.child_by_field_name("pattern")
        if pattern is None:
            pattern = next(
                (
                    c
                    for c in node.named_children
                    if c.type in {"identifier", "tuple_pattern", "tuple_struct_pattern", "struct_pattern"}
                ),
                None,
            )
        return [_text(c, src) for c in _rust_pattern_names(pattern)]


def _rust_pattern_names(node: TSNode | None) -> list[TSNode]:
    if node is None:
        return []
    if node.type == "identifier":
        return [node]
    if node.type in {"type_identifier", "scoped_identifier", "scoped_type_identifier"}:
        return []
    out: list[TSNode] = []
    for child in node.named_children:
        out.extend(_rust_pattern_names(child))
    return out


# ---- Ruby -------------------------------------------------------------------

#: Parameter node types whose declared name sits in a ``name`` field.
_RUBY_NAMED_PARAMS = frozenset(
    {"optional_parameter", "keyword_parameter", "splat_parameter", "hash_splat_parameter", "block_parameter"}
)
#: Parents under which an ``identifier`` is a declaration or a label, never a reference.
_RUBY_NOT_A_REFERENCE = frozenset(
    {
        "method_parameters",
        "block_parameters",
        "lambda_parameters",
        "destructured_parameter",
        "left_assignment_list",
        "destructured_left_assignment",
        "rest_assignment",
        "exception_variable",
        "alias",
        "undef",
        *_RUBY_NAMED_PARAMS,
    }
)


def _ruby_param_names(holder: TSNode | None, src: bytes) -> list[str]:
    if holder is None:
        return []
    out: list[str] = []
    for p in holder.named_children:
        if p.type == "identifier":
            out.append(_text(p, src))
        elif p.type in _RUBY_NAMED_PARAMS:
            name = p.child_by_field_name("name")
            if name is not None:
                out.append(_text(name, src))
        elif p.type == "destructured_parameter":  # `|item, (x, y)|`
            out.extend(_ruby_param_names(p, src))
    return out


def _ruby_targets(node: TSNode | None, src: bytes) -> list[str]:
    """The local names an assignment's left side binds: `x`, `a, b`, `a, *rest`, `(a, b), c`."""
    if node is None:
        return []
    if node.type == "identifier":
        return [_text(node, src)]
    if node.type in ("left_assignment_list", "destructured_left_assignment", "rest_assignment"):
        return [n for c in node.named_children for n in _ruby_targets(c, src)]
    return []  # `@ivar`, `CONST`, `obj.attr`, `h[k]` — not locals


def _same(a: TSNode | None, b: TSNode) -> bool:
    return a is not None and (a.start_byte, a.end_byte, a.type) == (b.start_byte, b.end_byte, b.type)


class _Ruby:
    """Ruby decides local-or-call *at parse time*: a bare ``foo`` is a local if an assignment to
    ``foo`` appeared earlier in the scope, and a method call otherwise — even when that assignment
    never ran. So a local can shadow a call, and Ruby is walked rather than excused.

    Only the bare form is ambiguous. ``foo(1)``, ``foo 1``, ``foo do … end`` and ``self.foo`` are
    always calls, so the only call shape recorded is an ``identifier`` in a reference position.

    ``def`` is a scope *gate*: a method sees none of its class body's or file's locals. Class and
    module bodies are therefore not scopes here — their locals land on the file scope, which
    :meth:`FileScopes.shadowed` excludes, so they never shadow a call inside a method. Blocks and
    lambdas are scopes: their parameters, and locals first assigned inside them, stay inside.
    A ``def`` nested in a block that has its own locals is not modelled (the front-end emits no
    node for a ``def`` inside a block, so no edge can be checked there). ``for`` binds its variable
    for the loop's own span.
    """

    scope_nodes = frozenset({"method", "singleton_method", "block", "do_block", "lambda", "for"})
    call_nodes = frozenset({"identifier"})

    def params(self, node: TSNode, src: bytes) -> Iterable[str]:
        if node.type == "for":
            return _ruby_targets(node.child_by_field_name("pattern"), src)
        return _ruby_param_names(node.child_by_field_name("parameters"), src)

    def declares(self, node: TSNode, src: bytes) -> Iterable[str]:
        if node.type in ("assignment", "operator_assignment"):
            return _ruby_targets(node.child_by_field_name("left"), src)
        if node.type == "exception_variable":  # `rescue => err`
            return [_text(c, src) for c in node.named_children if c.type == "identifier"]
        return []

    def callee(self, node: TSNode, src: bytes) -> str:
        parent = node.parent
        if parent is None or parent.type in _RUBY_NOT_A_REFERENCE:
            return ""
        if parent.type == "call" and _same(parent.child_by_field_name("method"), node):
            return ""  # `foo(1)` / `x.foo` — always a call, never shadowable
        if parent.type in ("method", "singleton_method") and _same(parent.child_by_field_name("name"), node):
            return ""
        if parent.type in ("assignment", "operator_assignment") and _same(
            parent.child_by_field_name("left"), node
        ):
            return ""
        if parent.type == "for" and _same(parent.child_by_field_name("pattern"), node):
            return ""
        return _text(node, src)


# ---- dispatch ---------------------------------------------------------------

#: Languages this module can walk. A language absent here is *not measured*, and the oracle
#: must say so rather than report zero — see `invention.LanguageInvention.status`.
WALKERS: dict[str, _Lang] = {
    "typescript": _TypeScript(),
    # The same walker, not a second one: TypeScript's scoping *is* JavaScript's, and the
    # JavaScript front-end parses with the same grammar (javascript-support-roadmap D1).
    "javascript": _TypeScript(),
    "go": _Go(),
    "rust": _Rust(),
    "csharp": _CSharp(),
    "c": _C,
    "cpp": _CPP,
    "kotlin": _Kotlin(),
    "ruby": _Ruby(),
}

#: Languages excluded on purpose, with the reason, so "no finding" is legible.
NOT_APPLICABLE: dict[str, str] = {
    "java": "variables and methods occupy separate namespaces (JLS 6.5.7) — a local cannot shadow a method",
    "sql": "the CALL/PERFORM fallback matches two keywords; there is no lexical scope to shadow",
    "python": "measured by the stdlib-ast detector in `invention`, not by a tree-sitter walk",
    "php": "variables carry a `$` sigil — `f()` and `$f()` are distinct CST node shapes, so a "
    "local cannot shadow a bare call (D8, php-support-roadmap.md)",
    "perl": "variables carry a sigil — `my $f` and a bare call `f()` are distinct CST node "
    "shapes, and `&$code`/`$self->$m()` are excluded as invention rather than measured "
    "shadowing (D8, perl-support-roadmap.md)",
}


def _parser_for(language: str, suffix: str) -> Any:
    """The front-end's own parser factory — never a second grammar (see the module docstring)."""
    if language in ("typescript", "javascript"):
        from orchestrator.pkg.typescript_extractor import _ts_parser

        return _ts_parser(suffix)
    if language == "go":
        from orchestrator.pkg.go_extractor import _go_parser

        return _go_parser()
    if language == "rust":
        from orchestrator.pkg.rust_extractor import _parser

        return _parser()
    if language == "csharp":
        from orchestrator.pkg.csharp_extractor import _csharp_parser

        return _csharp_parser()
    if language == "cpp":
        from orchestrator.pkg.cpp_extractor import _cpp_parser

        return _cpp_parser()
    if language == "c":
        from orchestrator.pkg.c_extractor import _c_parser

        return _c_parser()
    if language == "kotlin":
        from orchestrator.pkg.kotlin_extractor import _kotlin_parser

        return _kotlin_parser()
    if language == "ruby":
        from orchestrator.pkg.ruby_extractor import _ruby_parser

        return _ruby_parser()
    raise KeyError(language)


def scopes_for_source(source: bytes, language: str, suffix: str) -> FileScopes:
    """Parse ``source`` and collect its scopes and bare calls. Raises ``KeyError`` if unwalked."""
    walker = WALKERS[language]
    tree = _parser_for(language, suffix).parse(source)
    return collect(tree.root_node, source, walker)


__all__ = [
    "NOT_APPLICABLE",
    "WALKERS",
    "BareCall",
    "Binding",
    "FileScopes",
    "Scope",
    "collect",
    "scopes_for_source",
]
