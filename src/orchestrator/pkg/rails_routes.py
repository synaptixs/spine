"""Rails routes → ``Endpoint`` nodes + ``EXPOSES`` edges (P3 of the Ruby-on-Rails track, §3.3, D10/D11,
D24–D28).

Nothing in a Rails app calls a controller action — the router does, at runtime — so without this every
action has zero callers and ``blast_radius`` calls a public endpoint safe to change. The same gap
``php_routes.py``, ``perl_routes.py`` and the other route readers close for their languages.

**Where routes come from (D28).** A ``config/routes.rb`` whose top-level block is literally
``Rails.application.routes.draw``, plus every file a literal ``draw :name`` reaches
(``config/routes/name.rb``), read *under the enclosing scope* — a drawn file on its own has no prefix,
so it is never read alone. An engine's ``routes.draw`` is skipped and counted: it is mounted at a
prefix its own source does not fix.

**What is read.** ``resources``/``resource`` expand to Rails's standard actions (``update`` is both
``PATCH`` and ``PUT``), honouring literal ``only:``/``except:``/``param:``/``path:``/``controller:``/
``module:`` and ``shallow: true``; a nested resource puts its parent's singular parameter in the path
(``/posts/{post_id}/comments``, the inflector in :mod:`orchestrator.pkg.rails_inflect`). ``member``,
``collection``, ``on:``, a bare verb inside a resource (nested under ``{post_id}``), ``namespace``,
``scope``, ``controller``, ``root``, every verb form (``to: "c#a"``, ``"path" => "c#a"``, ``get :x``,
``controller:``/``action:``), ``match … via: [...]``, a literal-hash ``with_options``, and literal
``constraints``/``defaults`` blocks. Path parameters are written ``{id}`` (D24), the template
``join_link`` matches; an optional ``(…)`` group such as ``(.:format)`` is dropped.

**What is emitted.** ``rb:endpoint:{VERB} {path}``, provenance at the route's own line in its own file.
``EXPOSES`` only to a method already in the graph, found through Ruby's lookup order on the controller
(D25, :class:`~orchestrator.pkg.ruby_calls.CallResolver`) — so an action inherited from
``ApplicationController`` is found, and nothing is invented. A route whose handler is not a Ruby method
(``redirect``, a Rack app or proc, a template-only action) is an ``Endpoint`` with no ``EXPOSES`` (D27).
The same verb and path defined twice: the first definition wins, as in Rails's router.

**What is not, and is counted (D10):** ``mount``; the routes a ``concern`` adds; anything inside a
lambda or object constraint; a computed path, ``only:`` or ``draw`` name; ``via: :all`` (no ``ANY``
endpoint, ever); gem macros and any other DSL call (``devise_for``, ``use_doorkeeper``,
``authenticate … do``); an option the reader does not compute (``path_names:``, ``shallow_path:``,
``format: true``, …, see ``_ALLOWED_OPTIONS``) and ``root`` inside a resource, either of which may move the
path Rails registers (``path_unknown``). :attr:`RoutesReader.gaps` holds the counts — a side-channel,
never facts.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from orchestrator.pkg.facts import Edge, EdgeKind, FactBatch, Node, NodeKind, Provenance
from orchestrator.pkg.rails_inflect import camelize, pluralize, singularize

if TYPE_CHECKING:
    from tree_sitter import Node as TSNode

_VERBS = {"get": "GET", "post": "POST", "put": "PUT", "patch": "PATCH", "delete": "DELETE"}
_VIA = {"get": "GET", "post": "POST", "put": "PUT", "patch": "PATCH", "delete": "DELETE", "head": "HEAD"}
_ANY = frozenset({"all", "any"})
#: Rails's `resources` actions in definition order: (action, verb, member?, suffix).
_PLURAL_ACTIONS = (
    ("index", "GET", False, ""),
    ("create", "POST", False, ""),
    ("new", "GET", False, "/new"),
    ("edit", "GET", True, "/edit"),
    ("show", "GET", True, ""),
    ("update", "PATCH", True, ""),
    ("update", "PUT", True, ""),
    ("destroy", "DELETE", True, ""),
)
_SINGULAR_ACTIONS = (
    ("create", "POST", ""),
    ("new", "GET", "/new"),
    ("edit", "GET", "/edit"),
    ("show", "GET", ""),
    ("update", "PATCH", ""),
    ("update", "PUT", ""),
    ("destroy", "DELETE", ""),
)
#: Options that leave a scope's path alone (``constraints`` here is a hash: a lambda never gets this far).
_MODULE_ONLY = frozenset({"module", "defaults", "constraints", "as", "format"})
_OPTIONAL_GROUP = re.compile(r"\([^()]*\)")
_PARAM = re.compile(r":([a-zA-Z_]\w*)")
_GLOB = re.compile(r"\*([a-zA-Z_]\w*)")

#: Counted, never emitted (D10, D28).
GAPS = (
    "mount",
    "concern",
    "lambda_constraint",
    "computed",
    "any_verb",
    "unknown_dsl",
    "draw_missing",
    "engine",
    "duplicate",
    "no_handler",
    "path_unknown",
)

#: Options known to leave a route's path and target as this reader computes them, per call family
#: (§4.5). Anything else — ``path_names:``, ``shallow_path:``, ``format: true``, ``anchor:``, … — may
#: change the path Rails registers, so the route is refused and counted (``path_unknown``).
_ALLOWED_OPTIONS: dict[str, frozenset[str]] = {
    "resources": frozenset(
        {
            "path",
            "module",
            "controller",
            "param",
            "only",
            "except",
            "shallow",
            "concerns",
            "as",
            "constraints",
            "defaults",
            "format",
        }
    ),
    "verb": frozenset({"to", "controller", "action", "as", "on", "via", "constraints", "defaults", "format"}),
    "root": frozenset({"to", "controller", "action", "as", "constraints", "defaults", "format"}),
    "namespace": frozenset({"path", "module", "as", "constraints", "defaults", "format"}),
    "scope": frozenset({"path", "module", "controller", "as", "constraints", "defaults", "format"}),
    "controller": frozenset({"as", "constraints", "defaults", "format"}),
    "member": frozenset(),
    "collection": frozenset(),
    "shallow": frozenset(),
}
_ALLOWED_OPTIONS["resource"] = _ALLOWED_OPTIONS["resources"]
_ON = frozenset({"member", "collection", "new"})
_LITERAL_SHAPES = frozenset(
    {"simple_symbol", "string", "array", "symbol_array", "string_array", "pair", "hash"}
)


@dataclass(frozen=True)
class Route:
    """One route Rails would register: verb, ``{param}`` path, and ``controller#action`` if known."""

    verb: str
    path: str
    controller: str | None
    action: str | None
    rel: str
    line: int


@dataclass(frozen=True)
class _Res:
    controller: str
    collection: str
    member: str
    nested: str
    shallow_base: str


@dataclass(frozen=True)
class _Scope:
    path: str = ""
    module: str = ""
    controller: str | None = None
    resource: _Res | None = None
    on: str | None = None
    shallow: bool = False
    options: tuple[tuple[str, Any], ...] = ()


@dataclass(frozen=True)
class _File:
    rel: str
    source: bytes
    config_dir: str


class RoutesReader:
    """Walks the routes DSL of a repository's ``config/routes.rb`` files into :class:`Route` records."""

    def __init__(self, sources: dict[str, bytes], parse: Callable[[bytes], Any]) -> None:
        self.sources = sources
        self.parse = parse
        self.routes: list[Route] = []
        self.gaps: dict[str, int] = dict.fromkeys(GAPS, 0)
        self._drawing: set[str] = set()

    # ---- entry points ----------------------------------------------------------------------------

    def read(self) -> list[Route]:
        for rel in sorted(self.sources):
            path = PurePosixPath(rel)
            if path.name != "routes.rb" or path.parent.name != "config":
                continue
            f = _File(rel, self.sources[rel], str(path.parent))
            for top in self.parse(f.source).root_node.named_children:
                if top.type != "call" or self._text(top.child_by_field_name("method"), f) != "draw":
                    continue
                receiver = " ".join(self._text(top.child_by_field_name("receiver"), f).split())
                block = top.child_by_field_name("block")
                if receiver == "Rails.application.routes" and block is not None:
                    self._block(block, _Scope(), f)
                elif receiver.endswith(".routes"):
                    self.gaps["engine"] += 1
        return self.routes

    # ---- statements ------------------------------------------------------------------------------

    def _block(self, block: TSNode, scope: _Scope, f: _File) -> None:
        body = block.child_by_field_name("body")
        if body is not None:
            self._statements(body.named_children, scope, f)

    def _statements(self, nodes: list[TSNode], scope: _Scope, f: _File) -> None:
        for node in nodes:
            if node.type == "call":
                self._call(node, scope, f)
            elif node.type in ("body_statement", "block_body", "begin"):
                self._statements(node.named_children, scope, f)
            elif node.type != "comment":
                self.gaps["unknown_dsl"] += 1

    def _call(self, node: TSNode, scope: _Scope, f: _File) -> None:
        if node.child_by_field_name("receiver") is not None:
            self.gaps["unknown_dsl"] += 1
            return
        method = self._text(node.child_by_field_name("method"), f)
        positional, rockets, opts = self._args(node, f)
        merged = dict(scope.options)
        merged.update(opts)
        block = node.child_by_field_name("block")
        line = node.start_point[0] + 1

        if method in ("mount", "concern", "concerns"):
            self.gaps["mount" if method == "mount" else "concern"] += 1
            return
        if method == "draw":
            self._draw(positional, scope, f)
            return
        if method in ("constraints", "defaults"):
            if method == "constraints" and (positional or not opts):
                self.gaps["lambda_constraint"] += 1  # a lambda or an object: the routes are conditional
                return
            if block is not None:
                self._block(block, scope, f)
            return
        if not self._unconditional(merged, f):
            self.gaps["lambda_constraint"] += 1
            return
        family = "verb" if method in _VERBS or method == "match" else method
        if family in _ALLOWED_OPTIONS and (
            not self._options_known(
                family, merged if family in ("resources", "resource", "verb", "root") else opts, f
            )
            or not self._arguments_placeable(family, positional, opts, merged, block, f)
        ):
            self.gaps["path_unknown"] += 1
            return
        if method in ("resources", "resource"):
            if "concerns" in opts:
                self.gaps["concern"] += 1
            for name_node in positional:
                name = self._literal(name_node, f)
                if name is None:
                    self.gaps["computed"] += 1
                    continue
                self._resources(method == "resources", name, merged, block, scope, f, line)
        elif method in _VERBS or method == "match":
            self._verb(method, positional, rockets, merged, scope, f, line)
        elif method == "root":
            self._root(positional, merged, scope, f, line)
        elif method in (
            "namespace",
            "scope",
            "controller",
            "member",
            "collection",
            "shallow",
            "with_options",
        ):
            self._scope_call(method, positional, opts, block, scope, f)
        else:
            self.gaps["unknown_dsl"] += 1

    def _scope_call(
        self,
        method: str,
        positional: list[TSNode],
        opts: dict[str, TSNode],
        block: TSNode | None,
        scope: _Scope,
        f: _File,
    ) -> None:
        if block is None:
            self.gaps["unknown_dsl"] += 1
            return
        name = self._literal(positional[0], f) if positional else None
        if positional and name is None:
            self.gaps["computed"] += 1
            return
        if method == "scope" and scope.resource is not None and not positional and set(opts) <= _MODULE_ONLY:
            # `resources :statuses do scope module: :statuses do … end end` — Rails keeps the nesting and
            # changes only the controllers' module. A verb in it with no `to:` gets no handler: which
            # controller Rails defaults it to there is not something the source settles.
            mod = self._opt_literal(opts, "module", f, default="")
            if mod is None:
                self.gaps["computed"] += 1
                return
            self._block(block, replace(scope, module=_mod(scope.module, mod), controller=None), f)
            return
        if method in ("namespace", "scope") and (scope.resource is not None or scope.controller is not None):
            # Any other scope inside a resource or a `controller` block nests a path in ways the source
            # alone does not pin down; precision first, so it is counted rather than guessed.
            self.gaps["unknown_dsl"] += 1
            return
        if method == "namespace":
            if name is None:
                self.gaps["unknown_dsl"] += 1
                return
            seg = self._opt_literal(opts, "path", f, default=name)
            mod = self._opt_literal(opts, "module", f, default=name)
            if seg is None or mod is None:
                self.gaps["computed"] += 1
                return
            inner = replace(scope, path=_join(scope.path, seg), module=_mod(scope.module, mod))
        elif method == "scope":
            seg = self._opt_literal(opts, "path", f, default=name or "")
            mod = self._opt_literal(opts, "module", f, default="")
            ctl = self._opt_literal(opts, "controller", f, default="")
            if seg is None or mod is None or ctl is None:
                self.gaps["computed"] += 1
                return
            module = _mod(scope.module, mod)
            inner = replace(
                scope,
                path=_join(scope.path, seg),
                module=module,
                controller=_mod(module, ctl) if ctl else None,
            )
        elif method == "controller":
            if name is None:
                self.gaps["unknown_dsl"] += 1
                return
            inner = replace(scope, controller=_mod(scope.module, name))
        elif method in ("member", "collection"):
            if scope.resource is None:
                self.gaps["unknown_dsl"] += 1
                return
            inner = replace(scope, on=method)
        elif method == "shallow":
            inner = replace(scope, shallow=True)
        else:  # with_options
            if block.child_by_field_name("parameters") is not None:
                self.gaps["unknown_dsl"] += 1  # `with_options … do |r| r.get …` — a receiver form
                return
            merged = dict(scope.options)
            merged.update(opts)
            inner = replace(scope, options=tuple(merged.items()))
        self._block(block, inner, f)

    def _draw(self, positional: list[TSNode], scope: _Scope, f: _File) -> None:
        name = self._literal(positional[0], f) if positional else None
        rel = f"{f.config_dir}/routes/{name}.rb" if name else None
        if rel is None or rel not in self.sources or rel in self._drawing:
            self.gaps["draw_missing"] += 1
            return
        self._drawing.add(rel)
        drawn = _File(rel, self.sources[rel], f.config_dir)
        self._statements(self.parse(drawn.source).root_node.named_children, scope, drawn)
        self._drawing.discard(rel)

    # ---- resources -------------------------------------------------------------------------------

    def _resources(
        self,
        plural: bool,
        name: str,
        opts: dict[str, TSNode],
        block: TSNode | None,
        scope: _Scope,
        f: _File,
        line: int,
    ) -> None:
        seg = self._opt_literal(opts, "path", f, default=name)
        mod = self._opt_literal(opts, "module", f, default="")
        ctl = self._opt_literal(opts, "controller", f, default=name if plural else pluralize(name))
        param = self._opt_literal(opts, "param", f, default="id")
        if seg is None or mod is None or ctl is None or param is None:
            self.gaps["computed"] += 1
            return
        module = _mod(scope.module, mod)
        controller = _controller(module, ctl)
        shallow = opts["shallow"].type == "true" if "shallow" in opts else scope.shallow
        outer = scope.resource.nested if scope.resource is not None else scope.path
        shallow_base = scope.resource.shallow_base if scope.resource is not None else scope.path
        collection = _join(outer, seg)
        if plural:
            member_base = _join(shallow_base, seg) if shallow and scope.resource is not None else collection
            member = f"{member_base}/{{{param}}}"
            nested = f"{member_base}/{{{singularize(name)}_{param}}}"
        else:
            member = nested = collection
        res = _Res(controller, collection, member, nested, shallow_base)
        if block is not None:
            self._block(
                block,
                replace(scope, module=module, controller=controller, resource=res, on=None, shallow=shallow),
                f,
            )
        allowed = self._allowed(opts, f)
        if allowed is None:
            self.gaps["computed"] += 1
            return
        if plural:
            for action, verb, on_member, suffix in _PLURAL_ACTIONS:
                if action in allowed:
                    self._emit(
                        verb, (member if on_member else collection) + suffix, controller, action, f, line
                    )
        else:
            for action, verb, suffix in _SINGULAR_ACTIONS:
                if action in allowed:
                    self._emit(verb, collection + suffix, controller, action, f, line)

    def _allowed(self, opts: dict[str, TSNode], f: _File) -> set[str] | None:
        every = {a for a, *_ in _PLURAL_ACTIONS}
        if "only" in opts:
            names = self._symbols(opts["only"], f)
            return None if names is None else names & every
        if "except" in opts:
            names = self._symbols(opts["except"], f)
            return None if names is None else every - names
        return every

    # ---- verbs -----------------------------------------------------------------------------------

    def _verb(
        self,
        method: str,
        positional: list[TSNode],
        rockets: list[tuple[TSNode, TSNode]],
        opts: dict[str, TSNode],
        scope: _Scope,
        f: _File,
        line: int,
    ) -> None:
        verbs = self._via(opts, f) if method == "match" else [_VERBS[method]]
        if verbs is None:
            self.gaps["any_verb"] += 1
            return
        to_node: TSNode | None
        if rockets:
            path_node, to_node = rockets[0]
        elif positional:
            path_node, to_node = positional[0], opts.get("to")
        else:
            self.gaps["unknown_dsl"] += 1
            return
        raw = self._literal(path_node, f)
        if raw is None:
            self.gaps["computed"] += 1
            return
        on = self._opt_literal(opts, "on", f, default=scope.on or "")
        res = scope.resource
        if res is None:
            base = scope.path
        elif on == "member":
            base = res.member
        elif on == "collection":
            base = res.collection
        elif on == "new":
            base = f"{res.collection}/new"  # `get :preview, on: :new` → /posts/new/preview
        else:
            base = res.nested
        path = _join(base, raw)
        controller, action = self._target(to_node, opts, scope, f, raw)
        for verb in verbs:
            self._emit(verb, path, controller, action, f, line)

    def _root(
        self, positional: list[TSNode], opts: dict[str, TSNode], scope: _Scope, f: _File, line: int
    ) -> None:
        if scope.resource is not None:
            self.gaps["path_unknown"] += 1  # `root` inside a resource: not the application's root
            return
        to_node = positional[0] if positional else opts.get("to")
        controller, action = self._target(to_node, opts, scope, f, "")
        self._emit("GET", scope.path or "/", controller, action, f, line)

    def _target(
        self, to_node: TSNode | None, opts: dict[str, TSNode], scope: _Scope, f: _File, raw: str
    ) -> tuple[str | None, str | None]:
        """``controller#action`` for a verb route, or ``(None, None)`` when it is not a Ruby method."""
        if to_node is not None:
            if to_node.type == "simple_symbol":
                return scope.controller, self._text(to_node, f)[1:]
            text = self._literal(to_node, f)
            if text is None:
                return None, None  # redirect(...), a Rack app, a proc, a computed string (D27)
            if "#" in text:
                named, _, verb_action = text.partition("#")
                return _controller(scope.module, named), verb_action or None
            return (scope.controller, text) if scope.controller else (None, None)
        ctl = self._opt_literal(opts, "controller", f, default="")
        action = self._opt_literal(opts, "action", f, default="")
        if ctl is None or action is None:
            return None, None  # a computed controller or action
        controller = _controller(scope.module, ctl) if ctl else scope.controller
        if not action and controller and "/" not in raw.strip("/") and ":" not in raw:
            action = raw.strip("/")
        if controller is None and not ctl:
            parts = [p for p in raw.strip("/").split("/") if p]
            if len(parts) == 2 and all(re.fullmatch(r"[a-z_]\w*", p) for p in parts):
                return _mod(scope.module, parts[0]), parts[1]
        return (controller, action or None) if controller else (None, None)

    def _via(self, opts: dict[str, TSNode], f: _File) -> list[str] | None:
        via = opts.get("via")
        names = self._symbols(via, f) if via is not None else None
        if not names or names & _ANY or not names <= set(_VIA):
            return None
        return [_VIA[n] for n in sorted(names, key=list(_VIA).index)]

    # ---- emission --------------------------------------------------------------------------------

    def _emit(
        self, verb: str, path: str, controller: str | None, action: str | None, f: _File, line: int
    ) -> None:
        self.routes.append(Route(verb, _normalise(path), controller, action, f.rel, line))

    # ---- literals --------------------------------------------------------------------------------

    def _args(
        self, node: TSNode, f: _File
    ) -> tuple[list[TSNode], list[tuple[TSNode, TSNode]], dict[str, TSNode]]:
        positional: list[TSNode] = []
        rockets: list[tuple[TSNode, TSNode]] = []
        opts: dict[str, TSNode] = {}
        args = node.child_by_field_name("arguments")
        for arg in args.named_children if args is not None else []:
            pairs = [arg] if arg.type == "pair" else [c for c in arg.named_children if c.type == "pair"]
            if arg.type in ("pair", "hash"):
                for pair in pairs:
                    key, value = pair.child_by_field_name("key"), pair.child_by_field_name("value")
                    if key is None or value is None:
                        continue
                    if key.type in ("string", "array"):
                        rockets.append((key, value))
                    else:
                        opts[self._text(key, f).strip(":").strip("\"'")] = value
            else:
                positional.append(arg)
        return positional, rockets, opts

    def _arguments_placeable(
        self,
        family: str,
        positional: list[TSNode],
        opts: dict[str, TSNode],
        merged: dict[str, TSNode],
        block: TSNode | None,
        f: _File,
    ) -> bool:
        """The call's arguments are all ones this reader places (P4R-2, B3): no splat or options hash in a
        variable, which could hold any option; one path for a verb or a scope, never a second one or a
        positional path beside ``path:``; no leading-``/`` controller on a scope (``controller "/posts"``);
        no ``as:`` on a plural resource with nested routes, since it renames the nested parameter."""
        # A variable, a call or a splat among the positionals (`_args` puts every argument that is not a
        # pair there) may be an options hash; an interpolated string is a computed path, which the
        # families count as `computed` themselves.
        if any(p.type not in _LITERAL_SHAPES for p in positional):
            return False
        if family in ("verb", "scope", "namespace", "controller") and len(positional) > 1:
            return False
        if family == "scope" and positional and "path" in opts:
            return False
        if family in ("scope", "controller"):
            ctl = opts.get("controller") if family == "scope" else (positional[0] if positional else None)
            if ctl is not None and (self._literal(ctl, f) or "").startswith("/"):
                return False
        return not (family == "resources" and "as" in merged and block is not None)

    def _options_known(self, family: str, opts: dict[str, TSNode], f: _File) -> bool:
        """Every option is one this reader computes, with a value it reads (``format: false``, a literal
        ``shallow:``, ``on: :member|:collection|:new``)."""
        if not set(opts) <= _ALLOWED_OPTIONS[family]:
            return False
        # `format: true` makes the extension mandatory — another path; `format: "html"` only constrains it.
        if "format" in opts and opts["format"].type != "false" and self._literal(opts["format"], f) is None:
            return False
        if "shallow" in opts and opts["shallow"].type not in ("true", "false"):
            return False
        return "on" not in opts or self._literal(opts["on"], f) in _ON

    def _unconditional(self, opts: dict[str, TSNode], f: _File) -> bool:
        constraint = opts.get("constraints")
        return constraint is None or constraint.type == "hash"

    def _literal(self, node: TSNode | None, f: _File) -> str | None:
        if node is None:
            return None
        if node.type == "simple_symbol":
            return self._text(node, f)[1:]
        if node.type == "string" and all(c.type == "string_content" for c in node.named_children):
            return "".join(self._text(c, f) for c in node.named_children)
        if node.type in ("bare_symbol", "bare_string") and all(
            c.type == "string_content" for c in node.named_children
        ):
            return self._text(node, f)  # one word of `%i[index show]` / `%w[index show]`, never `%I[a#{x}]`
        return None

    def _opt_literal(self, opts: dict[str, TSNode], key: str, f: _File, *, default: str) -> str | None:
        return default if key not in opts else self._literal(opts[key], f)

    def _symbols(self, node: TSNode, f: _File) -> set[str] | None:
        if node.type in ("array", "symbol_array", "string_array"):
            names = [self._literal(c, f) for c in node.named_children]
            return None if any(n is None for n in names) else {n for n in names if n is not None}
        single = self._literal(node, f)
        return None if single is None else {single}

    def _text(self, node: TSNode | None, f: _File) -> str:
        return "" if node is None else f.source[node.start_byte : node.end_byte].decode("utf-8", "replace")


def emit_routes(
    routes: list[Route],
    batch: FactBatch,
    handler: Callable[[str, str], str | None],
    gaps: dict[str, int],
) -> None:
    """``Endpoint`` per route (the first definition of a verb and path wins) and ``EXPOSES`` where
    ``handler(controller, action)`` finds a method in the graph."""
    seen: set[str] = set()
    for route in routes:
        name = f"{route.verb} {route.path}"
        eid = f"rb:endpoint:{name}"
        if eid in seen:
            gaps["duplicate"] += 1
            continue
        seen.add(eid)
        prov = Provenance(route.rel, route.line)
        batch.add_node(Node(eid, NodeKind.ENDPOINT, name, "ruby", prov))
        target = handler(route.controller, route.action) if route.controller and route.action else None
        if target is None:
            gaps["no_handler"] += 1
            continue
        batch.add_edge(Edge(eid, target, EdgeKind.EXPOSES, prov))


def controller_type(controller: str) -> str:
    """``admin/posts`` → ``rb:Admin::PostsController``."""
    return f"rb:{camelize(controller)}Controller"


def _join(base: str, seg: str) -> str:
    seg = seg.strip("/")
    if not seg:
        return base
    return f"{base.rstrip('/')}/{seg}"


def _controller(module: str, named: str) -> str:
    """A controller named in a route: a leading ``/`` makes it absolute (Rails ignores the namespace)."""
    return named.strip("/") if named.startswith("/") else _mod(module, named)


def _mod(base: str, more: str) -> str:
    more = more.strip("/")
    if not more:
        return base
    return f"{base}/{more}" if base else more


def _normalise(path: str) -> str:
    while _OPTIONAL_GROUP.search(path):
        path = _OPTIONAL_GROUP.sub("", path)
    path = _GLOB.sub(r"{*\1}", _PARAM.sub(r"{\1}", path))
    path = "/" + "/".join(p for p in path.split("/") if p)
    return path


__all__ = ["GAPS", "Route", "RoutesReader", "controller_type", "emit_routes"]
