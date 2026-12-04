"""Code → grounded facts. PKG Layer 1, the *grounded extractor*.

``RepoCodeExtractor`` walks a repository and dispatches each file to a
``LanguageExtractor`` chosen by suffix. The extractors map a language's syntax
tree onto the universal ``facts`` vocabulary — so adding a language is a new
front-end against an unchanged core, never a reshape of the knowledge graph.

``PythonExtractor`` (the only front-end in v0) uses the stdlib ``ast`` and emits:
``Module``/``Type``/``Function`` nodes; ``IMPORTS`` (module→imported symbol),
``CONTAINS`` (module→type, type→method), and best-effort ``CALLS`` edges. Call
resolution is precision-first: it resolves bare-name calls to imports or
module-level defs and ``self.method`` calls to sibling methods, and *skips*
ambiguous attribute chains rather than emit noise.
"""

from __future__ import annotations

import ast
import warnings
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import NamedTuple, Protocol

from orchestrator.language_spec import LANGUAGES, extra_by_suffix
from orchestrator.pkg.facts import Edge, EdgeKind, FactBatch, Node, NodeKind, Provenance
from orchestrator.pkg.module_files import module_member_files
from orchestrator.pkg.python_cli import CliState
from orchestrator.pkg.python_cli import emit as emit_cli
from orchestrator.pkg.python_cli import scan_module as scan_cli
from orchestrator.pkg.python_client import ClientState, PendingCall
from orchestrator.pkg.python_client import emit as emit_calls
from orchestrator.pkg.python_client import scan_module as scan_calls
from orchestrator.pkg.python_orm import OrmState
from orchestrator.pkg.python_orm import emit as emit_orm
from orchestrator.pkg.python_orm import scan_module as scan_orm
from orchestrator.pkg.python_receivers import ReceiverScan, _function_meanings, resolve_receivers
from orchestrator.pkg.python_reexport import (
    ModuleExports,
    collect_exports,
    reexport_resolver,
    resolve_reexports,
)
from orchestrator.pkg.python_routes import RouteState, scan_module
from orchestrator.pkg.python_routes import emit as emit_routes
from orchestrator.pkg.test_rule import is_test_path
from orchestrator.pkg.ts_reexport import ReexportTable
from orchestrator.pkg.unbound import UnboundCall, sort_key
from orchestrator.pkg.walk_rules import (  # noqa: F401  (re-exported: every walker imports these from here)
    DEFAULT_IGNORE_DIRS,
    PKG_IGNORE_DIRS,
    IgnoredPaths,
    WalkHealth,
    git_ignore_rule,
    git_ignored,
    is_dotnet_output_dir,
    is_nested_repo,
    symlink_admitted,
    walk_repo,
)

_PY_BUILTINS = frozenset(
    [
        "print",
        "len",
        "sum",
        "range",
        "list",
        "dict",
        "set",
        "tuple",
        "str",
        "int",
        "float",
        "bool",
        "enumerate",
        "zip",
        "map",
        "filter",
        "open",
        "isinstance",
        "issubclass",
        "getattr",
        "setattr",
        "hasattr",
        "delattr",
        "super",
        "min",
        "max",
        "sorted",
        "reversed",
        "any",
        "all",
        "repr",
        "type",
        "vars",
        "id",
        "abs",
        "round",
        "next",
        "iter",
        "format",
        "bytes",
        "frozenset",
        "property",
        "staticmethod",
        "classmethod",
        "callable",
        "hash",
        "ord",
        "chr",
    ]
)


class LanguageExtractor(Protocol):
    """A per-language front-end mapping source → universal facts."""

    language: str
    suffixes: tuple[str, ...]

    def module_name(self, path: Path, root: Path) -> str:
        """The language's notion of this file's module/namespace name.

        Default is the repo-relative POSIX path; Python collapses it to a
        dotted qualname. Each front-end owns this so the dispatcher stays
        language-agnostic (no Python-specific path logic in the core).
        """
        ...

    def extract(self, *, path: Path, module: str, rel: str) -> FactBatch: ...


def repo_relative(path: Path, root: Path) -> Path:
    """``path`` relative to ``root`` **as walked** — a symlink keeps its own name.

    Resolving first is right only when the two were spelled differently (one relative, one
    absolute); as the default it followed every symlink, so a file linked from an ignored
    directory took its target's module id and the real file's nodes were dropped as
    duplicates (D5 of the build-loop track). Resolve only when the plain form fails.
    """
    try:
        return path.relative_to(root)
    except ValueError:
        return path.resolve().relative_to(root.resolve())


def module_qualname(path: Path, root: Path) -> str:
    """Dotted module path relative to ``root`` (``src/`` stripped, ``__init__`` collapsed).

    ``src/`` is stripped only when it is a src-layout *root* — a directory on ``sys.path``,
    imported as ``shop.cart``. A ``src/`` holding an ``__init__.py`` is a *package*, imported
    as ``src.shop.cart``; stripping it there named every module differently from its imports,
    so none of them joined (a field report on 3.42.0: 33 of 34 modules imported by nothing,
    and ``src/__init__.py`` itself became ``py:<root>``).

    A ``src/`` without ``__init__.py`` can *also* be imported from its parent, as the PEP 420
    namespace package ``src.shop.cart``. The id stays ``shop.cart``; an import spelled
    ``src.shop.cart`` is joined to it later, once every module is known, by the guarded
    ``src.`` retry in ``python_reexport`` (B210).
    """
    parts = list(repo_relative(path, root).parts)
    if parts and parts[0] == "src" and not (root / "src" / "__init__.py").is_file():
        parts = parts[1:]
    if not parts:
        return ""
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    elif parts[-1].endswith(".py"):
        parts[-1] = parts[-1][:-3]
    return ".".join(parts)


def rel_module_name(path: Path, root: Path) -> str:
    """Repo-relative POSIX path — the language-agnostic default module name."""
    return repo_relative(path, root).as_posix()


class PythonExtractor:
    """Python front-end (stdlib ``ast``)."""

    language: str = "python"
    suffixes: tuple[str, ...] = (".py",)

    # Per-file context set by ``extract`` (the extractor handles one file at a time).
    _module: str = ""
    _is_pkg: bool = False
    #: Every dotted module an ``import a.b`` in this file brings in, parents included (B223).
    _dotted_modules: frozenset[str] = frozenset()

    def __init__(self) -> None:
        # Routes span files — ``@router.get("")`` here, ``include_router(prefix=…)`` there —
        # so they accumulate across the walk and are emitted in ``finalize``.
        self._routes = RouteState()
        self._cli = CliState()
        # Foreign keys name classes that usually live in another module, so entities are
        # collected across the walk and emitted in ``finalize`` too.
        self._orm = OrmState()
        # HTTP calls join to endpoints that may not exist until every file is walked, so
        # they wait for ``finalize`` as well — and are emitted *after* routes.
        self._calls = ClientState()
        # What each module binds at module level, so a call made through a re-export can be
        # landed on the defining symbol once every module is known (`python_reexport`).
        self._exports: dict[str, ModuleExports] = {}
        # Calls through a typed variable wait for every class to be known (B35): whether a written
        # type is a class declared here, and which ancestor declares the member.
        self._receivers = ReceiverScan()
        #: What the last :meth:`finalize` saw each module bind — kept past the clear below, because
        #: a cross-repository join needs the *provider's* tables long after its files were read
        #: (N18). A side-channel, never facts.
        self.reexport_tables: dict[str, ModuleExports] = {}

    def module_name(self, path: Path, root: Path) -> str:
        return module_qualname(path, root)

    def extract(self, *, path: Path, module: str, rel: str) -> FactBatch:
        # `ast.parse` compiles, and compiling emits `SyntaxWarning` for things like an invalid
        # escape sequence in the *target's* source. Spine is reading that code, not running it,
        # and the author of the repository being extracted is not the person at this terminal —
        # so the warning is noise they cannot act on. Extracting the five pinned benchmark
        # repositories printed ~60 lines of it before any result, which is what a reader
        # following BENCHMARK.md would have seen and reasonably read as "something is broken".
        #
        # Scoped to this one call, and to `SyntaxWarning` only: a genuine `SyntaxError` still
        # raises and still reaches the caller, which is what marks a file unparseable.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=rel)
        batch = FactBatch()
        module_id = f"py:{module}" if module else "py:<root>"
        batch.add_node(Node(module_id, NodeKind.MODULE, module or rel, "python", Provenance(rel, 1)))

        # A package's ``__init__`` is its own package for relative-import
        # resolution; an ordinary module resolves against its parent package.
        self._module = module
        self._is_pkg = rel.endswith("__init__.py")
        imports = self._collect_imports(tree)
        self._dotted_modules = _dotted_imports(tree)
        self._exports[module_id] = collect_exports(tree, self._import_base)
        module_names = self._collect_defs(tree.body, module_id)
        self._emit_body(tree.body, module_id, module_id, imports, module_names, {}, rel, batch)
        scan_module(tree, module_id=module_id, rel=rel, imports=imports, state=self._routes)
        scan_cli(tree, module_id=module_id, rel=rel, imports=imports, state=self._cli)
        scan_orm(tree, module_id=module_id, rel=rel, state=self._orm)
        scan_calls(tree, module_id=module_id, rel=rel, state=self._calls)
        self._receivers.scan(tree, module_id=module_id, rel=rel, import_base=self._import_base, source=source)
        return batch

    def finalize(self, batch: FactBatch) -> FactBatch:
        """Whole-repo pass: emit routes now that every mount prefix is known.

        Nothing in Python calls an HTTP handler, so without this a route handler has no
        inbound edge at all and ``impact_of`` reports a public endpoint as safe to change.
        Routes, entities and client calls are added to ``batch`` in place; re-export resolution
        runs last and returns a *new* batch (it replaces edges), which the caller honours. State
        is cleared so a second walk on the same instance starts empty.
        """
        emit_routes(self._routes, batch)
        self._routes.clear()
        # Commands are endpoints too (B130): `CLI <path>` + EXPOSES, and the test that runs one
        # through `CliRunner().invoke` → CONSUMES. Before the re-export pass, like every edge here.
        emit_cli(self._cli, batch)
        self._cli.clear()
        emit_orm(self._orm, batch)
        self._orm.clear()
        # After routes, never before: a call is joined to an endpoint that exists, so the
        # endpoints have to be in the batch already or every call would be dropped.
        emit_calls(self._calls, batch)
        self._calls.clear()
        # After routes/ORM/HTTP, so an edge any pass above added is repointed too.
        batch = resolve_reexports(batch, self._exports)
        # Last: a written type is resolved through the same re-exports a call target is (B35).
        batch = resolve_receivers(batch, self._receivers, reexport_resolver(batch, self._exports))
        self.reexport_tables = dict(self._exports)
        self._exports.clear()
        return batch

    @property
    def unresolved_calls(self) -> list[PendingCall]:
        """Calls this repo makes to endpoints it does not serve. Side-channel, not facts."""
        return self._calls.unmatched

    @property
    def unbound_member_calls(self) -> list[UnboundCall]:
        """Attribute calls the receiver pass refused to bind whose name this repository declares,
        and that have no edge (B62). Side-channel, not facts: see :mod:`orchestrator.pkg.unbound`."""
        return self._receivers.unbound

    # ---- pass 1: names available for call resolution --------------------

    def _import_base(self, stmt: ast.ImportFrom) -> str:
        """The absolute dotted base a ``from … import`` resolves against.

        ``stmt.level`` (the leading dots) is resolved against this module's own
        qualname — local knowledge, so ``from .types import X`` in
        ``click.core`` yields ``click.types`` and can never collide with the
        stdlib ``types``. An import that climbs past the scanned tree keeps its
        dots (``..x``) so it stays visibly relative and never joins.
        """
        if not stmt.level:
            return stmt.module or ""
        parts = self._module.split(".") if self._module else []
        if not self._is_pkg and parts:
            parts = parts[:-1]
        climb = stmt.level - 1
        if climb > len(parts):
            return "." * stmt.level + (stmt.module or "")
        if climb:
            parts = parts[:-climb]
        if stmt.module:
            parts = [*parts, *stmt.module.split(".")]
        return ".".join(parts)

    def _collect_imports(self, tree: ast.Module) -> dict[str, str]:
        binds: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    # `import a.b` binds `a` — the package — not `a.b`: `a.run()` is `a`'s `run`.
                    # `import a.b as c` binds `c` to `a.b`.
                    top = a.name.split(".")[0]
                    binds[a.asname or top] = f"py:{a.name if a.asname else top}"
            elif isinstance(node, ast.ImportFrom):
                base = self._import_base(node)
                for a in node.names:
                    target = f"{base}.{a.name}" if base else a.name
                    binds[a.asname or a.name] = f"py:{target}"
        return binds

    def _collect_defs(self, body: list[ast.stmt], parent_id: str) -> dict[str, str]:
        names: dict[str, str] = {}
        for stmt in body:
            if isinstance(stmt, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
                names[stmt.name] = f"{parent_id}.{stmt.name}"
        return names

    # ---- pass 2: emit nodes + edges -------------------------------------

    def _emit_body(
        self,
        body: list[ast.stmt],
        parent_id: str,
        module_id: str,
        imports: dict[str, str],
        names: dict[str, str],
        class_methods: dict[str, str],
        rel: str,
        batch: FactBatch,
        shadowed: frozenset[str] = frozenset(),
    ) -> None:
        for stmt in body:
            self._emit_stmt(
                stmt, parent_id, module_id, None, imports, names, class_methods, rel, batch, shadowed
            )

    def _emit_stmt(
        self,
        stmt: ast.stmt,
        parent_id: str,
        module_id: str,
        current_func: str | None,
        imports: dict[str, str],
        names: dict[str, str],
        class_methods: dict[str, str],
        rel: str,
        batch: FactBatch,
        shadowed: frozenset[str] = frozenset(),
    ) -> None:
        """``shadowed`` is every name an enclosing function binds for itself (B54): inside it that
        name is the function's own, whatever the module-level import or ``def`` of it means."""
        prov = Provenance(rel, getattr(stmt, "lineno", 1))

        if isinstance(stmt, ast.Import | ast.ImportFrom):
            self._emit_import(stmt, module_id, rel, batch)

        elif isinstance(stmt, ast.ClassDef):
            type_id = f"{parent_id}.{stmt.name}"
            span = Provenance(rel, stmt.lineno, getattr(stmt, "end_lineno", None))
            batch.add_node(Node(type_id, NodeKind.TYPE, stmt.name, "python", span))
            batch.add_edge(Edge(parent_id, type_id, EdgeKind.CONTAINS, prov))
            methods = self._collect_defs(stmt.body, type_id)
            self._emit_fields(stmt, type_id, methods, imports, names, rel, batch)
            self._emit_bases(stmt, type_id, imports, names, rel, batch)
            self._emit_body(stmt.body, type_id, module_id, imports, names, methods, rel, batch, shadowed)

        elif isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
            func_id = f"{parent_id}.{stmt.name}"
            span = Provenance(rel, stmt.lineno, getattr(stmt, "end_lineno", None))
            batch.add_node(Node(func_id, NodeKind.FUNCTION, stmt.name, "python", span))
            batch.add_edge(Edge(parent_id, func_id, EdgeKind.CONTAINS, prov))
            inside = shadowed | self._own_bindings(stmt, imports)
            for inner in stmt.body:
                self._emit_stmt(
                    inner, func_id, module_id, func_id, imports, names, class_methods, rel, batch, inside
                )

        elif isinstance(
            stmt, ast.If | ast.For | ast.AsyncFor | ast.While | ast.With | ast.AsyncWith | ast.Try
        ):
            # Compound: recurse into sub-bodies; scan the header expressions for calls.
            self._scan_calls(
                stmt, current_func, imports, names, class_methods, rel, batch, shadowed, headers_only=True
            )
            for inner in self._sub_bodies(stmt):
                self._emit_stmt(
                    inner,
                    parent_id,
                    module_id,
                    current_func,
                    imports,
                    names,
                    class_methods,
                    rel,
                    batch,
                    shadowed,
                )

        elif current_func is not None:
            # Simple statement inside a function: attribute its calls to that function.
            self._scan_calls(
                stmt, current_func, imports, names, class_methods, rel, batch, shadowed, headers_only=False
            )

    def _emit_import(
        self, stmt: ast.Import | ast.ImportFrom, module_id: str, rel: str, batch: FactBatch
    ) -> None:
        prov = Provenance(rel, stmt.lineno)
        if isinstance(stmt, ast.Import):
            targets = [(a.name, f"py:{a.name}") for a in stmt.names]
        else:
            base = self._import_base(stmt)
            names = [f"{base}.{a.name}" if base else a.name for a in stmt.names]
            targets = [(n, f"py:{n}") for n in names]
        for name, tid in targets:
            batch.add_node(Node(tid, NodeKind.MODULE, name, "python", external=True))
            batch.add_edge(Edge(module_id, tid, EdgeKind.IMPORTS, prov))

    def _emit_fields(
        self,
        cls: ast.ClassDef,
        type_id: str,
        methods: dict[str, str],
        imports: dict[str, str],
        names: dict[str, str],
        rel: str,
        batch: FactBatch,
    ) -> None:
        """Emit a FIELD node per data attribute of the class (CONTAINS-linked).

        Two sources, precision-first: class-body annotated/simple assignments
        (dataclass fields, Pydantic models, class constants, enum members), and
        ``self.<attr> = ...`` assignments anywhere in the class's methods
        (instance attributes set in __init__ etc.). A name that is also a
        method is skipped — methods win, and a field/method id clash would
        otherwise merge in the graph.
        """
        seen: set[str] = set()

        def emit(name: str, lineno: int) -> None:
            if not name or name in seen or name in methods:
                return
            seen.add(name)
            field_id = f"{type_id}.{name}"
            batch.add_node(Node(field_id, NodeKind.FIELD, name, "python", Provenance(rel, lineno)))
            batch.add_edge(Edge(type_id, field_id, EdgeKind.CONTAINS, Provenance(rel, lineno)))

        # 1. Class-body assignments (direct children only — nested scopes aren't fields).
        for node in cls.body:
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                emit(node.target.id, node.lineno)
            elif isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        emit(tgt.id, node.lineno)

        # 2. ``self.<attr> = ...`` in the class's OWN methods. Walk each method
        # but don't descend into nested ClassDefs — their self-attrs belong to
        # the inner class, not this one.
        for node in self._iter_self_assign_nodes(cls.body):
            target_list: list[ast.expr] = (
                [node.target] if isinstance(node, ast.AnnAssign) else list(node.targets)
            )
            for tgt in target_list:
                if (
                    isinstance(tgt, ast.Attribute)
                    and isinstance(tgt.value, ast.Name)
                    and tgt.value.id == "self"
                ):
                    emit(tgt.attr, getattr(node, "lineno", cls.lineno))

    def _iter_self_assign_nodes(self, body: list[ast.stmt]) -> Iterator[ast.Assign | ast.AnnAssign]:
        """Yield Assign/AnnAssign in this class's methods, not nested classes.

        Manual recursion that prunes at ``ClassDef`` boundaries — a nested
        class's ``self`` is a different instance, so its assignments are not
        this class's fields.
        """
        for stmt in body:
            if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
                yield from self._walk_no_classes(stmt.body)

    def _walk_no_classes(self, body: list[ast.stmt]) -> Iterator[ast.Assign | ast.AnnAssign]:
        for stmt in body:
            if isinstance(stmt, ast.ClassDef):
                continue  # prune: don't enter a nested class
            if isinstance(stmt, ast.Assign | ast.AnnAssign):
                yield stmt
            yield from self._walk_no_classes(self._sub_bodies(stmt))

    def _emit_bases(
        self,
        cls: ast.ClassDef,
        type_id: str,
        imports: dict[str, str],
        names: dict[str, str],
        rel: str,
        batch: FactBatch,
    ) -> None:
        """Emit an IMPLEMENTS edge to each base class.

        Resolution is precision-first, on the same terms as call resolution: a
        bare-name base resolves to an import or a module-level def, and an
        attribute-chain base (``pkg.Base``, ``typing.Generic[...]``) is skipped
        rather than guessed at.

        A bare name that resolves to neither still gets an edge to an
        ``external`` node — exactly what ``_resolve_call`` does for an unresolved
        bare call. Dropping it instead made a class extending a *builtin*
        invisible: ``class Abort(RuntimeError)`` and even
        ``class ClickException(Exception)`` had no base at all in the graph, so
        "what does this extend?" came back empty for the root of a hierarchy, and
        anything walking the hierarchy under-counted it.
        """
        prov = Provenance(rel, cls.lineno)
        for base in cls.bases:
            if not isinstance(base, ast.Name):
                continue  # e.g. typing.Generic[...] / pkg.Base — skip, don't guess
            target = imports.get(base.id) or names.get(base.id)
            if target is None:
                # Unresolved bare name: a builtin, or a base defined out of scope.
                target = f"py:{base.id}"
                batch.add_node(Node(target, NodeKind.TYPE, base.id, "python", external=True))
            batch.add_edge(Edge(type_id, target, EdgeKind.IMPLEMENTS, prov))

    def _sub_bodies(self, stmt: ast.stmt) -> list[ast.stmt]:
        out: list[ast.stmt] = []
        for attr in ("body", "orelse", "finalbody"):
            out.extend(getattr(stmt, attr, []) or [])
        for handler in getattr(stmt, "handlers", []) or []:
            out.extend(handler.body)
        return out

    def _scan_calls(
        self,
        node: ast.AST,
        current_func: str | None,
        imports: dict[str, str],
        names: dict[str, str],
        class_methods: dict[str, str],
        rel: str,
        batch: FactBatch,
        shadowed: frozenset[str],
        *,
        headers_only: bool,
    ) -> None:
        if current_func is None:
            return
        # For compound statements, scan only the header expressions (test/iter/items),
        # not the nested bodies (those recurse separately).
        roots: list[ast.AST] = [e for e in self._header_exprs(node)] if headers_only else [node]
        for root in roots:
            for child in ast.walk(root):
                if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                    continue
                if isinstance(child, ast.Call):
                    target = self._resolve_call(child.func, imports, names, class_methods, shadowed)
                    if target is not None:
                        prov = Provenance(rel, getattr(child, "lineno", 1))
                        batch.add_node(
                            Node(
                                target,
                                NodeKind.FUNCTION,
                                target.rsplit(".", 1)[-1],
                                "python",
                                external=target not in names.values()
                                and target not in class_methods.values(),
                            )
                        )
                        batch.add_edge(Edge(current_func, target, EdgeKind.CALLS, prov))

    def _own_bindings(
        self, func: ast.FunctionDef | ast.AsyncFunctionDef, imports: dict[str, str]
    ) -> frozenset[str]:
        """The names ``func`` binds for itself — parameters, assignments, loop and ``with`` targets,
        nested ``def``/``class``, imports — except an import of the very target the file-level
        ``imports`` already holds for that name, which still means the same thing there (B54).
        Refuse-only: a comprehension or lambda variable counts as the function's, so a call by that
        name elsewhere in the function is dropped rather than guessed at."""
        return frozenset(
            name
            for name, meaning in _function_meanings(func, self._import_base).items()
            if meaning is None or imports.get(name) != meaning
        )

    def _header_exprs(self, stmt: ast.AST) -> list[ast.expr]:
        out: list[ast.expr] = []
        for attr in ("test", "iter"):
            value = getattr(stmt, attr, None)
            if isinstance(value, ast.expr):
                out.append(value)
        for item in getattr(stmt, "items", []) or []:
            if isinstance(item.context_expr, ast.expr):
                out.append(item.context_expr)
        return out

    def _resolve_call(
        self,
        func: ast.expr,
        imports: dict[str, str],
        names: dict[str, str],
        class_methods: dict[str, str],
        shadowed: frozenset[str] = frozenset(),
    ) -> str | None:
        if isinstance(func, ast.Name):
            if func.id in _PY_BUILTINS or func.id in shadowed:
                return None
            if func.id in imports:
                return imports[func.id]
            if func.id in names:
                return names[func.id]
            return None
        if isinstance(func, ast.Attribute):
            value = func.value
            if isinstance(value, ast.Name):
                if value.id == "self" and func.attr in class_methods:
                    return class_methods[func.attr]
                if value.id in imports and value.id not in shadowed:
                    return f"{imports[value.id]}.{func.attr}"
            # `import app.stock; app.stock.reserve()` (B223): the receiver is word for word a module
            # this file imported, and its root still means the package. Anything longer
            # (`app.stock.Store.create()`) stays refused, exactly as `m.Store.create()` does after
            # `import app.stock as m`.
            dotted = _dotted_name(value)
            if dotted is not None and dotted in self._dotted_modules:
                root = dotted.partition(".")[0]
                if root not in shadowed and imports.get(root) == f"py:{root}":
                    return f"py:{dotted}.{func.attr}"
        return None  # ambiguous attribute chain — skip rather than guess


def _dotted_imports(tree: ast.Module) -> frozenset[str]:
    """The dotted modules an ``import a.b.c`` sets as attributes under ``a``: ``a.b`` and ``a.b.c``.

    Python imports every parent of a submodule and sets each as an attribute of the one above it,
    so after ``import a.b.c`` both ``a.b.g()`` and ``a.b.c.f()`` name a module for certain. That
    holds with ``as m`` too, which changes only the name bound; whether ``a`` itself is bound, and
    to the package, is :meth:`PythonExtractor._resolve_call`'s check, not this one. ``import a``
    contributes nothing: whether ``a.b`` is set then depends on imports elsewhere."""
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                out.update(".".join(parts[:i]) for i in range(2, len(parts) + 1))
    return frozenset(out)


def _dotted_name(node: ast.expr) -> str | None:
    """``a.b.c`` for an attribute chain over a bare name, else None (a call, a subscript…)."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


def default_extractors(*, sql_dialect: str | None = None) -> list[LanguageExtractor]:
    """The language front-ends used when none are passed explicitly — one per row of
    :data:`~orchestrator.language_spec.LANGUAGES`, in its order.

    Always Python (stdlib ``ast``). Every other front-end is added **only when its grammar is
    importable** — its extra is installed — and its module is imported only after that
    ``find_spec`` probe, so the base install stays stdlib-only. This is what makes
    ``understand`` / grounding / ``pkg extract`` multi-language without forcing the parser
    dependency on everyone. ``sql_dialect`` pins the SQL front-end to a dialect (``None`` =
    auto-detect per file).

    Each class is loaded by name from its registry row, so Spine's own graph does not see this
    function create the front-ends: ``blast_radius`` on, say, ``PerlExtractor`` lists its tests
    but not this caller. Accepted for P0 of the Ruby track (SSPN-450) to keep registration to
    one row; ``tests/pkg/test_language_spec.py`` holds every row to a class that exists.
    """
    import importlib
    import importlib.util

    has_tree_sitter = importlib.util.find_spec("tree_sitter") is not None
    extractors: list[LanguageExtractor] = []
    for spec in LANGUAGES:
        if spec.grammar is not None:
            if spec.tree_sitter and not has_tree_sitter:
                continue
            if importlib.util.find_spec(spec.grammar) is None:
                continue
        module = importlib.import_module(f"orchestrator.pkg.{spec.module.removesuffix('.py')}")
        cls = getattr(module, spec.cls)
        extractors.append(cls(dialect=sql_dialect) if spec.language == "sql" else cls())
    return extractors


#: Which install extra reads each suffix that needs one (B107). A file whose suffix is here but which no
#: registered front-end claims is counted in ``WalkHealth.missing_grammars`` under that extra, so an
#: install without ``[typescript]`` says "2 TypeScript files unread" instead of mapping to nothing.
#: Derived from :data:`~orchestrator.language_spec.LANGUAGES`, whose rows a test holds equal to
#: every front-end's own ``suffixes``.
FRONT_END_EXTRA_BY_SUFFIX: dict[str, str] = extra_by_suffix()


class ExportMap(NamedTuple):
    """What one CommonJS module exports, as far as its own source says (see
    ``js_extractor._export_surface``, whose three tiers these are).

    - ``readable``: ``names`` is exact.
    - ``names-known``: ``names`` is every name the file *may* export — written under a branch, by
      a merge, in a frozen literal, or by more than one `module.exports`. A name it lists with no
      known node (a getter, a computed value) is resolved by name; one it does not list is not
      exported.
    - ``opaque``: some reference to the exports object was not a recognised form, or the value
      hides its names. ``names`` holds only what the file visibly writes; any other name resolves
      by name — except ``dead`` names, written only onto an object the file has certainly stopped
      exporting.
    """

    #: The module's file — a file reaches its own members, exported or not.
    file: str
    #: ``{exported name: the node it is, or None for a value that is not a declaration}``.
    names: dict[str, str | None]
    tier: str
    #: What `require` returns itself, when that is a declared class or function
    #: (`module.exports = Base`). A default is not a member: `{ Base }` of it is `undefined`.
    default: str | None = None
    #: Names written only through `exports` after `module.exports` was replaced without it.
    dead: frozenset[str] = frozenset()


@dataclass
class ExtractionRun:
    """What front-ends sharing one module namespace tell each other during one :meth:`extract`.

    TypeScript and JavaScript mint ids in one namespace (``ts:``), so a `.ts` file calls into a
    CommonJS module whose exports only the JavaScript front-end can read. Each front-end used to
    keep that knowledge to itself: TypeScript checked its deferred calls into `{ Handler: Impl }`
    against a `Handler` that does not exist and dropped them, and whether JavaScript could repair
    the ones that survived depended on which language's file the walk reached first.

    Built fresh by every :meth:`RepoCodeExtractor.extract` and handed to a front-end with a
    ``bind_run`` method before it reads its first file — duck-typed, as ``finalize`` is. A front-end drops its
    reference when it finalizes, so nothing outlives the run.
    """

    #: ``module id -> (file, {exported name: the node it is, or None})`` for every module whose
    #: exports a front-end read in full — filled during the walk, read by every ``finalize``.
    exports: dict[str, ExportMap] = field(default_factory=dict)
    #: ``(file, target)`` pairs a *whole-module* binding produced: after
    #: `const B = require('./base')`, the parent resolves `extends B` to `ts:base.B` by the local
    #: name, and only the file knows that `B` is the module itself — its default, whatever the
    #: class is called. A destructured `{ Base }` resolves to the same kind of id and is a member.
    whole: set[tuple[str, str]] = field(default_factory=set)
    #: Front-ends of this namespace bound to the run and not yet finalized. The last to finalize
    #: applies what must see every other one's edges first — whichever order they run in.
    sharers: int = 0
    #: Edges already routed through ``exports``. Routing is not idempotent — `ts:m.Impl.run`,
    #: routed again, looks for an export called `Impl` — so an edge is routed exactly once,
    #: whichever finalizer runs first.
    routed: set[tuple[str, str, EdgeKind]] = field(default_factory=set)
    #: What each module re-exports (`export { ok } from './result'`, `module.exports =
    #: require('./lib/x')`), filled by the TS/JS walk and read by every finalizer, so a call
    #: named through a barrel lands on the declaration (B121, `pkg/ts_reexport.py`).
    reexports: ReexportTable = field(default_factory=ReexportTable)


class RepoCodeExtractor:
    """Walk a repository → one merged ``FactBatch`` of grounded facts."""

    def __init__(
        self,
        extractors: list[LanguageExtractor] | None = None,
        *,
        ignore_dirs: frozenset[str] = PKG_IGNORE_DIRS,
        sql_dialect: str | None = None,
    ) -> None:
        self._by_suffix: dict[str, LanguageExtractor] = {}
        chosen = extractors if extractors is not None else default_extractors(sql_dialect=sql_dialect)
        for ex in chosen:
            for suffix in ex.suffixes:
                self._by_suffix[suffix] = ex
        self._ignore_dirs = ignore_dirs
        from orchestrator.pkg.clang_link import ClangReport

        self.clang_report = ClangReport()
        self.skipped: list[str] = []
        #: Notable ignored directory names met by the last walk, with how many (``build`` 2, ``bin`` 1).
        #: A side-channel for ``pkg extract``, never facts: an omission is only honest if it is visible.
        self.ignored_dirs_seen: dict[str, int] = {}
        #: Entries the last walk skipped because git ignores them and does not track them (B119),
        #: keyed by top-level directory: a pruned directory or a skipped file counts one. The same
        #: side-channel as ``ignored_dirs_seen``, never facts.
        self.gitignored_skipped: dict[str, int] = {}
        #: Why the last walk could not ask git what it ignores, when it was inside a checkout and
        #: should have (git missing or refusing the repository). ``None`` when git answered, or when
        #: the rule is off by design (outside git, an ignored root).
        self.gitignored_off: str | None = None
        #: Files a front-end skipped *by name* in the last walk, by rule label — Ruby's migrations
        #: (`{"db/migrate": 635}`, ruby-rails-support-roadmap D12). Read from each front-end that ran
        #: (duck-typed `skipped_by_rule`); the same side-channel as `ignored_dirs_seen`, never facts.
        self.skipped_by_rule: dict[str, int] = {}
        #: What the last walk skipped or could not read (D9; B107, B108). The three side-channels above
        #: are views of it, kept for their existing readers.
        self.walk_health: WalkHealth = WalkHealth()
        #: HTTP calls that matched no endpoint in this repository — the cross-repo join
        #: candidates. A side-channel, never facts: see `python_client.emit`.
        self.unresolved_calls: list[PendingCall] = []
        #: Attribute calls a front-end refused to bind (Python only so far): what the graph could
        #: not trace. The latest :meth:`extract` only — replaced, not extended, so it cannot
        #: carry one repository's records into the next. A side-channel, never facts.
        self.unbound_member_calls: list[UnboundCall] = []
        #: Each Python module's re-export table from the latest :meth:`extract` (N18): the cross-repo
        #: package join follows a consumer's import through the *provider's* re-exports with it.
        #: Replaced on every run, like the list above. A side-channel, never facts.
        self.python_exports: dict[str, ModuleExports] = {}
        #: How many times :meth:`extract` has run on this object. A loader that reads a commit-keyed
        #: cache uses it to tell "the extractor just ran, so its side-channels are this run's" from
        #: "the facts came from the cache and the side-channels are empty" — which looks identical
        #: to "nothing was found" unless something says otherwise.
        self.extractions = 0

    def reset_unresolved(self) -> None:
        """Drop every collected join candidate, **including the front-ends' own**.

        ``self.unresolved_calls`` is a *copy*: :meth:`extract` extends it from each front-end
        that ran. The originals live on the front-ends, which are built once in ``__init__``
        and reused for the life of this object, and ``ClientState.clear()`` preserves
        ``unmatched`` on purpose — it is the run's output, not scratch state.

        So clearing only this list leaves the previous repository's calls sitting on the
        front-end, ready to be extended back in on the next :meth:`extract`. Reusing one
        extractor across repositories then attributes web's calls to billing, which is a
        `CONSUMES` edge from a node id that does not exist in the graph.
        """
        self.unresolved_calls.clear()
        self.unbound_member_calls.clear()
        self.python_exports = {}
        for front_end in dict.fromkeys(self._by_suffix.values()):
            state = getattr(front_end, "unresolved_calls", None)
            if state is not None:
                state.clear()

    def extract(self, root: Path | str) -> FactBatch:
        self.extractions += 1
        root_path = Path(root)
        from orchestrator.pkg.clang_link import ClangReport, PendingMemberCall, link_clang

        self.clang_report = ClangReport()
        self.ignored_dirs_seen = {}
        self.gitignored_skipped = {}
        self.gitignored_off = None
        self.skipped_by_rule = {}
        self.walk_health = WalkHealth()
        for front_end in dict.fromkeys(self._by_suffix.values()):
            state = getattr(front_end, "unresolved_member_calls", None)
            if state is not None:
                state.clear()
        batch = FactBatch()
        run = ExtractionRun()
        registered = list(dict.fromkeys(self._by_suffix.values()))
        used: list[LanguageExtractor] = []
        paths = list(self._iter_files(root_path))
        missing: dict[str, int] = {}
        for path in paths:
            extra = FRONT_END_EXTRA_BY_SUFFIX.get(path.suffix)
            if extra is not None and path.suffix not in self._by_suffix:
                missing[extra] = missing.get(extra, 0) + 1
        self.walk_health.missing_grammars = missing
        for front_end in registered:
            prepare = getattr(front_end, "prepare", None)
            if callable(prepare):
                prepare(root_path, paths)
        cpp = self._by_suffix.get(".cpp")
        cpp_headers: frozenset[str] = frozenset()
        if cpp is not None:
            from orchestrator.pkg.c_extractor import cpp_header_paths

            cpp_headers = cpp_header_paths(root_path, paths)
        for path in paths:
            # The path as walked, never `resolve()`d: a symlinked file keeps its own name. CocoaPods
            # links `Pods/Headers/Public/*` into `node_modules/react-native/…`, and resolving the
            # link relabelled the header as `node_modules/…` — an ignored directory back in the graph
            # under another name (CB-686). `_iter_files` already refuses a link whose target leaves
            # the root or lands in an ignored directory.
            rel = path.relative_to(root_path).as_posix()
            extractor = cpp if rel in cpp_headers else self._by_suffix.get(path.suffix)
            if extractor is None:
                continue
            if extractor not in used:
                used.append(extractor)
                # Bound on first use, so a front-end with no file here never holds the run.
                bind = getattr(extractor, "bind_run", None)
                if callable(bind):
                    bind(run)
            try:
                module = extractor.module_name(path, root_path)
                batch.merge(extractor.extract(path=path, module=module, rel=rel))
            except (SyntaxError, UnicodeDecodeError, ValueError):
                self.skipped.append(rel)
            except OSError:
                # A file the process cannot read (B153): it used to abort the whole graph. Skipped,
                # named in the walk health, and the walk is partial, so it is never cached (D14).
                self.walk_health.note_unreadable_file(rel)
        # Optional whole-repo pass: an extractor with a ``finalize`` method resolves
        # cross-file edges that a per-file pass can't (e.g. Go's IMPLEMENTS by method-set
        # matching, which spans every file in a package). Duck-typed so no front-end is
        # obliged to implement it.
        # The return value is honoured, not discarded. Go's `finalize` mutates in place and
        # returns the same batch, so it worked either way — but a pass that needs to *replace*
        # an edge (C# repointing a mis-qualified base type) has to build a new batch, and
        # ignoring the result silently dropped that work.
        # In registration order, never walk order: which language's file sorts first is not a
        # reason for one finalizer to see the other's edges, and the graph must not depend on it.
        for extractor in registered:
            if extractor not in used:
                continue
            finalize = getattr(extractor, "finalize", None)
            if callable(finalize):
                batch = finalize(batch) or batch
        # Whole-repo import join: repoint IMPORTS edges at the first-party modules
        # they denote. Lives here (not in a front-end) because it needs the full
        # module index, and here (not at call sites) so every consumer of the
        # graph — understand, state, grounding, export — gets resolved imports.
        from orchestrator.pkg.import_link import link_imports

        for extractor in used:
            state = getattr(extractor, "unresolved_calls", None)
            if state:
                self.unresolved_calls.extend(state)
            for rule, count in getattr(extractor, "skipped_by_rule", {}).items():
                self.skipped_by_rule[rule] = self.skipped_by_rule.get(rule, 0) + count

        # Only the extractors that ran this time: a front-end keeps its last result, and one that
        # saw no files now must not hand back a previous repository's.
        self.unbound_member_calls = sorted(
            {c for extractor in used for c in getattr(extractor, "unbound_member_calls", ())}, key=sort_key
        )

        self.python_exports = {}
        for extractor in used:
            self.python_exports.update(getattr(extractor, "reexport_tables", {}))

        pending: list[PendingMemberCall] = []
        for extractor in used:
            pending.extend(getattr(extractor, "unresolved_member_calls", ()))
        batch = link_clang(
            batch,
            root_path,
            pending=pending,
            report=self.clang_report,
            admitted_files={path.relative_to(root_path).as_posix() for path in paths},
        )
        batch = link_imports(batch, root_path)
        # Last, so every node the passes above added or replaced gets the fact too (D7).
        marked = {node_id for extractor in used for node_id in getattr(extractor, "test_ids", ())}
        batch = mark_tests(batch, marked)
        batch.walk_health = self.walk_health
        return batch

    def _iter_files(self, root: Path) -> Iterator[Path]:
        """Walk the repo in a **sorted**, platform-independent order.

        ``os.walk`` yields entries in filesystem order, which differs between
        filesystems — APFS and ext4 hand back the same directory differently. That
        made extraction order machine-dependent, and order leaks into the output:
        ``Counter.most_common()`` breaks ties by *insertion* order, so equally-weighted
        coupling edges, layers, and external dependencies could rank differently on a
        developer's laptop than in CI. Same commit, same facts, different pages —
        exactly what invariant #2 forbids, and what ``understand --check`` caught.

        ``doc_source`` has always sorted its walk for this reason; this is the same
        discipline for code.

        The walk also stops at any nested git checkout (:func:`is_nested_repo`): a submodule
        is another repository, not a subdirectory of this one, and skips what git ignores and
        does not track (:func:`git_ignored`): build output is not source, whatever it is named.
        """
        health = self.walk_health
        for dirpath, _dirnames, filenames in walk_repo(
            root, ignore_dirs=self._ignore_dirs, health=health, strict_root=True
        ):
            for name in filenames:
                yield dirpath / name
        self.gitignored_off = health.gitignore_off
        self.ignored_dirs_seen = health.ignored_dirs_seen
        self.gitignored_skipped = health.gitignored_skipped

    def _symlink_admitted(self, path: Path, root_real: Path, ignored: IgnoredPaths | None = None) -> bool:
        """See :func:`symlink_admitted`, with this extractor's ignore set."""
        return symlink_admitted(path, root_real, self._ignore_dirs, ignored)


def mark_tests(batch: FactBatch, marked: Collection[str] = ()) -> FactBatch:
    """Set ``Node.test`` on every code node: the one path rule, OR'd with a front-end's marks (D7, D16).

    ``marked`` holds the ids a front-end saw marked as tests *inside* a file (Rust's ``#[test]``
    and everything under a ``#[cfg(test)] mod``), which no path rule can see. An ``external``
    node is a placeholder for something outside the tree, so it is never test code, even when
    the import that made it sits in a test file. Order and edges are kept as they were, so a
    graph with no test code comes back equal to the one that went in.

    A ``Module`` is test code only when **every** file it spans is: its own, and every file one of
    its ``CONTAINS`` edges is declared in (:func:`~orchestrator.pkg.module_files.module_member_files`).
    Go, the JVM languages and C# give a whole package or namespace one Module, whose provenance is
    whichever member file came first, so reading that one file made ``store/cache_test.go`` turn
    the product package ``go:store`` into test code and drop it from the knowledge base (B143). A
    Module whose files are all one file — Python's, C's — reads the same as before. A doubtful
    Module reads as product, as the rule's own docstring asks.
    """
    member_files = module_member_files(batch.nodes, batch.edges)
    verdicts: dict[str, bool] = {}

    def path_says_test(node: Node) -> bool:
        if node.provenance is None:
            return False
        files = {node.provenance.file}
        if node.kind is NodeKind.MODULE:
            files |= member_files.get(node.id, set())
        for file in files:
            if file not in verdicts:
                verdicts[file] = is_test_path(file)
        return all(verdicts[f] for f in files)

    out = FactBatch()
    for node in batch.nodes:
        test = not node.external and (node.test or node.id in marked or path_says_test(node))
        out.add_node(node if node.test == test else replace(node, test=test))
    for edge in batch.edges:
        out.add_edge(edge)
    out.walk_health = batch.walk_health
    return out


__all__ = [
    "DEFAULT_IGNORE_DIRS",
    "PKG_IGNORE_DIRS",
    "git_ignore_rule",
    "git_ignored",
    "is_dotnet_output_dir",
    "is_nested_repo",
    "mark_tests",
    "symlink_admitted",
    "LanguageExtractor",
    "PythonExtractor",
    "RepoCodeExtractor",
    "module_qualname",
    "rel_module_name",
]
