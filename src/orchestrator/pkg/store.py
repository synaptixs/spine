"""In-memory query layer over a ``FactBatch`` — the grounded-retrieval surface.

This is the minimum an agent needs to ask the two questions that justify the
PKG: *"what calls X?"* and *"what does changing X touch?"* — and get answers
that point back to ``file:line``. v0 is in-memory; the same query shape later
backs a Postgres/graph store without changing callers.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from orchestrator.pkg.facts import Edge, EdgeKind, FactBatch, Node, NodeKind
from orchestrator.pkg.module_files import module_member_files


@dataclass(frozen=True)
class CallSite:
    """A caller and the line where the call happens."""

    caller: Node
    at: str  # "file:line"


@dataclass(frozen=True)
class InterfaceCallSite:
    """A caller reached through an interface: it calls ``via`` — the member this one
    implements or overrides — and so *may* reach this implementation. Never certain: another
    implementation could be the one behind the interface at run time."""

    caller: Node
    at: str  # "file:line"
    via: str  # the supertype member the call lands on


class FactStore:
    """Indexed, read-only view over extracted facts."""

    def __init__(self, batch: FactBatch) -> None:
        self._nodes: dict[str, Node] = {n.id: n for n in batch.nodes}
        self._edges: list[Edge] = batch.edges
        self._parent_index: dict[str, str] | None = None
        self._modules_at: dict[tuple[str, str], list[Node]] | None = None
        self._members_at: dict[tuple[str, str], list[Node]] | None = None
        self._super_index: dict[str, set[str]] | None = None
        # Built on first use: `impact_of` asks `callers_of` once per node it reaches, and each
        # used to rescan every edge.
        self._calls_to: dict[str, list[Edge]] | None = None
        self._children: dict[str, list[str]] | None = None
        # (kind, inbound) -> node id -> the other end of each such edge, in edge order. Built on first use
        # for the three lookups `impact_of` makes about every node it reaches (B102).
        self._edge_ends: dict[tuple[EdgeKind, bool], dict[str, list[str]]] = {}
        # kinds -> node id -> the sources of its inbound edges of those kinds, for `impact_across`, which
        # a file's lenses ask hundreds of times per call (B110); and `summary`, computed once.
        self._predecessors: dict[frozenset[EdgeKind], dict[str, list[str]]] = {}
        self._summary: dict[str, int] | None = None

    @property
    def nodes(self) -> list[Node]:
        return list(self._nodes.values())

    def node(self, node_id: str) -> Node | None:
        return self._nodes.get(node_id)

    def find(self, name: str) -> list[Node]:
        """Nodes whose short name matches (case-insensitive), grounded first."""
        hits = [n for n in self._nodes.values() if n.name.lower() == name.lower()]
        return sorted(hits, key=lambda n: (not n.grounded, n.id))

    def resolve(self, query: str) -> list[Node]:
        """Nodes a caller's name or qualified name picks out — `find`, plus a way to ask for one.

        `find` matches the short name only, so a name shared by many symbols can't be narrowed.
        This accepts, in order: an exact node id (just that node); a qualified name such as
        `Store.summary` or `Point.x`, matching ids that end `.<query>` or `:<query>` (case-
        insensitive, like `find`; the boundary keeps `Store.summary` off `MyStore.summary`) — a
        Ruby `User#save` qualifies the same way (`#` marks an instance method, D16 of the Ruby
        track), and a query with no `.`, `:` or `#` takes exactly the path it always took;
        else `find(query)`, unchanged. Sorted grounded-first then by id, so the result is a
        function of the graph and not of insertion order. `find` is left alone: it has other
        callers whose behaviour must not shift."""
        exact = self._nodes.get(query)
        if exact is not None:
            return [exact]
        if "." in query or ":" in query or "#" in query:
            lowered = query.lower()
            hits = [n for n in self._nodes.values() if n.id.lower().endswith((f".{lowered}", f":{lowered}"))]
            if hits:
                return sorted(hits, key=lambda n: (not n.grounded, n.id))
        return self.find(query)

    def callers_of(self, node_id: str) -> list[CallSite]:
        """Who calls this node — with the call-site line."""
        if self._calls_to is None:
            index: dict[str, list[Edge]] = {}
            for e in self._edges:
                if e.kind is EdgeKind.CALLS:
                    index.setdefault(e.dst, []).append(e)
            self._calls_to = index
        out: list[CallSite] = []
        for e in self._calls_to.get(node_id, ()):
            caller = self._nodes.get(e.src)
            if caller is not None:
                out.append(CallSite(caller, str(e.provenance)))
        return out

    def interface_callers_of(self, node_id: str) -> list[InterfaceCallSite]:
        """Callers of the members this method implements or overrides (B21, D9/D15).

        A call through an interface lands on the interface's member — ``_service.DoThing()``
        on ``IService.DoThing`` — so nothing calls ``Service.DoThing`` by name and
        ``callers_of`` on it is empty: in a DI-heavy .NET service, the blast radius of almost
        every implementation. This walks up from the method's own type through ``IMPLEMENTS``
        and ``PROVIDES``, every in-repo level, cycle-safe, and returns the callers of each
        same-named member found there, each tagged with the member it went through.

        In the *impact* direction this is safe to over-report: any caller holding an
        ``IService`` may reach ``Service``. It is never folded into ``callers_of`` — a caller
        that *might* break must not read as one that *will*.
        """
        node = self._nodes.get(node_id)
        if node is None or node.kind is not NodeKind.FUNCTION:
            return []
        owner = self._parents().get(node_id)
        owner_node = self._nodes.get(owner) if owner is not None else None
        if owner is None or owner_node is None or owner_node.kind is not NodeKind.TYPE:
            return []
        out: list[InterfaceCallSite] = []
        seen, frontier = {owner}, [owner]
        while frontier:
            nxt: list[str] = []
            for type_id in frontier:
                for s in sorted(self._supertypes().get(type_id, ())):
                    if s in seen or s not in self._nodes or not self._nodes[s].grounded:
                        continue
                    seen.add(s)
                    nxt.append(s)
                    # Overloads share one id, so one member can be CONTAINS-linked once per
                    # overload; each is visited once, or its callers would be counted per overload.
                    members = {
                        m.id
                        for m in self.children_of(s)
                        if m.kind is NodeKind.FUNCTION and m.name == node.name
                    }
                    for member_id in sorted(members):
                        out.extend(
                            InterfaceCallSite(cs.caller, cs.at, member_id)
                            for cs in self.callers_of(member_id)
                            if cs.caller.id
                            != node_id  # an override calling `Base::save()` is not its own caller
                        )
            frontier = nxt
        return sorted(set(out), key=lambda c: (c.via, c.caller.id, c.at))

    def _parents(self) -> dict[str, str]:
        if self._parent_index is None:
            self._parent_index = self.parents_index()
        return self._parent_index

    def _supertypes(self) -> dict[str, set[str]]:
        if self._super_index is None:
            index: dict[str, set[str]] = {}
            for e in self._edges:
                if e.kind in (EdgeKind.IMPLEMENTS, EdgeKind.PROVIDES):
                    index.setdefault(e.src, set()).add(e.dst)
            self._super_index = index
        return self._super_index

    def callees_of(self, node_id: str) -> list[Node]:
        """What this node calls."""
        ids = [e.dst for e in self._edges if e.kind is EdgeKind.CALLS and e.src == node_id]
        return [self._nodes[i] for i in ids if i in self._nodes]

    def children_of(self, node_id: str) -> list[Node]:
        """Direct CONTAINS children (module→types/functions, type→methods)."""
        if self._children is None:
            index: dict[str, list[str]] = {}
            for e in self._edges:
                if e.kind is EdgeKind.CONTAINS:
                    index.setdefault(e.src, []).append(e.dst)
            self._children = index
        return [self._nodes[i] for i in self._children.get(node_id, ()) if i in self._nodes]

    def edges_of_kind(self, kind: EdgeKind) -> list[Edge]:
        """Every edge of one kind, for callers that aggregate the whole graph.

        The per-node queries above answer "what touches X"; this answers "what does the
        graph look like", without each caller rescanning every edge per node.
        """
        return [e for e in self._edges if e.kind is kind]

    def parents_index(self) -> dict[str, str]:
        """child id → parent id, from every CONTAINS edge, in one pass.

        ``children_of`` only walks *down*. Resolving what a symbol belongs to means
        walking *up*, and doing that per-node would rescan every edge each time — so
        callers that need the upward direction build this index once.
        """
        return {e.dst: e.src for e in self._edges if e.kind is EdgeKind.CONTAINS}

    def owning_module(self, node_id: str) -> Node | None:
        """The Module ``node_id`` belongs to: the one answer every surface uses (KG track P5).

        In order: the node itself when it is a Module; else the nearest ``CONTAINS`` ancestor
        that is one; else the Module declared at the node's file, looked up in the node's own
        repository; else the package Module that file is a member of; else ``None``.

        The file step is for the nodes the walk cannot climb from. Every ``Endpoint`` a route
        front-end emits has no parent, and some C++ functions have none. Eight copies of this
        walk used to fall back to the node's *file path* instead, and in a dotted language that
        path is another vocabulary from the module's name (``src/app/web.py`` beside
        ``app.web``), so one file landed in two areas. The step reads a fact (a Module's
        provenance), never a name. A package Module (one per Go directory, JVM package, C#
        namespace) is declared at its first member file only, so the last step finds it from
        any other file it ``CONTAINS`` a node in (B143, review finding 9).

        Where two Modules share a file (fmt's ``format.h`` is both ``cpp:`` and ``c:``), the
        one in the node's own language wins, then the lower id, so the answer is the same on
        every run. :meth:`parents_index` keeps one parent per child, so a C function declared
        in a header and defined in a source file belongs to one of them;
        :meth:`all_parents_index` is for callers that need every owner. A symbol id shared by
        several files (B142) is ambiguous in the graph itself, and no key can fix that.
        """
        node = self._nodes.get(node_id)
        if node is not None and node.kind is NodeKind.MODULE:
            return node
        parents = self._parents()
        cur, seen = node_id, {node_id}
        while (parent_id := parents.get(cur)) is not None and parent_id not in seen:
            parent = self._nodes.get(parent_id)
            if parent is None:
                break
            if parent.kind is NodeKind.MODULE:
                return parent
            seen.add(parent_id)
            cur = parent_id
        if node is None or node.provenance is None or not node.provenance.file:
            return None
        key = (node.provenance.repo, node.provenance.file)
        here = self._modules_by_file().get(key) or self._modules_by_member_file().get(key, [])
        return next((m for m in here if m.language == node.language), here[0] if here else None)

    def _modules_by_file(self) -> dict[tuple[str, str], list[Node]]:
        """(repo, file) → the Modules declared there, lowest id first. Built on first use."""
        if self._modules_at is None:
            index: dict[tuple[str, str], list[Node]] = {}
            for n in self._nodes.values():
                if n.kind is NodeKind.MODULE and n.provenance is not None and n.provenance.file:
                    index.setdefault((n.provenance.repo, n.provenance.file), []).append(n)
            self._modules_at = {key: sorted(mods, key=lambda m: m.id) for key, mods in index.items()}
        return self._modules_at

    def _modules_by_member_file(self) -> dict[tuple[str, str], list[Node]]:
        """(repo, file) → the Modules with a ``CONTAINS`` edge declared in that file, lowest id first."""
        if self._members_at is None:
            members: dict[tuple[str, str], set[str]] = {}
            for module_id, files in module_member_files(self._nodes.values(), self._edges).items():
                module = self._nodes[module_id]
                if module.kind is not NodeKind.MODULE:
                    continue
                repo = module.provenance.repo if module.provenance is not None else ""
                for file in files:
                    members.setdefault((repo, file), set()).add(module_id)
            self._members_at = {key: [self._nodes[i] for i in sorted(ids)] for key, ids in members.items()}
        return self._members_at

    def all_parents_index(self) -> dict[str, list[str]]:
        """child id → **every** CONTAINS parent, sorted, in one pass.

        :meth:`parents_index` keeps one parent per child — the last edge wins — which is right for
        callers that want a single owner (an area, a file) and wrong for a symbol with several: a C
        function declared in ``cart.h`` and defined in ``cart.c`` sits under both modules. The doc
        radius must walk them all, or a doc naming the file that lost is silently missed (B41).
        """
        parents: dict[str, set[str]] = {}
        for e in self._edges:
            if e.kind is EdgeKind.CONTAINS:
                parents.setdefault(e.dst, set()).add(e.src)
        return {child: sorted(owners) for child, owners in parents.items()}

    def imports_of(self, node_id: str) -> list[Node]:
        """What this module imports (IMPORTS out-edges) — the module-level ``callees_of``."""
        ids = [e.dst for e in self._edges if e.kind is EdgeKind.IMPORTS and e.src == node_id]
        return [self._nodes[i] for i in ids if i in self._nodes]

    def contained_in(self, node_id: str) -> set[str]:
        """``node_id`` and every id it CONTAINS, transitively — what is inside it, not outside.

        The one boundary :meth:`importers_of` and the blast radius's product-caller count share:
        a function calling its neighbour in the same module is not product code depending on the
        module from outside it (B160 review).
        """
        owned = {node_id}
        frontier = [node_id]
        while frontier:
            for child in self.children_of(frontier.pop()):
                if child.id not in owned:
                    owned.add(child.id)
                    frontier.append(child.id)
        return owned

    def importers_of(self, node_id: str) -> list[Node]:
        """What imports this module (IMPORTS in-edges) — the module-level ``callers_of``.

        The other half of ``imports_of``: every dependency edge has to be answerable
        from both ends, or a reader can walk down the graph but never back up.

        An import of anything the module contains is an import of the module. Python records
        ``from m import f`` as an edge to ``m.f``, not to ``m``, so counting edges into ``m``
        alone found two importers of ``pkg/doc_source.py`` — both tests — where seven product
        modules import its functions, and the build document said nothing in the product
        depended on it (B160). Each importer is listed once, in edge order; the module and
        what it contains are never their own importers.
        """
        owned = self.contained_in(node_id)
        seen: set[str] = set()
        out: list[Node] = []
        for e in self._edges:
            if e.kind is not EdgeKind.IMPORTS or e.dst not in owned or e.src in owned or e.src in seen:
                continue
            seen.add(e.src)
            node = self._nodes.get(e.src)
            if node is not None:
                out.append(node)
        return out

    def touches(self, node_id: str) -> list[Node]:
        """Blast radius: every node directly connected to this one, either direction."""
        related: set[str] = set()
        for e in self._edges:
            if e.src == node_id:
                related.add(e.dst)
            elif e.dst == node_id:
                related.add(e.src)
        return [self._nodes[i] for i in sorted(related) if i in self._nodes]

    def _ends(self, kind: EdgeKind, *, inbound: bool) -> dict[str, list[str]]:
        """node id -> the other end of every ``kind`` edge into it (``inbound``) or out of it, in edge order.

        One pass over the edges per (kind, direction), then a dict lookup. `impact_of` asks
        `exposers_of`, `consumers_of` and `injection_reach_of` about every node it reaches, and each used to
        walk the whole edge list: on a 44,000-node, 350,000-edge graph the blast radius of a heavily called
        symbol never finished, which is how two sympy runs sat silent until the wall clock killed them (B102).
        """
        index = self._edge_ends.get((kind, inbound))
        if index is None:
            index = {}
            for e in self._edges:
                if e.kind is kind:
                    index.setdefault(e.dst if inbound else e.src, []).append(e.src if inbound else e.dst)
            self._edge_ends[(kind, inbound)] = index
        return index

    def exposers_of(self, node_id: str) -> list[Node]:
        """Endpoints that route to this node — the callers that aren't in the language.

        Nothing in the source *calls* an HTTP handler; the framework does, at runtime,
        through a decorator or an attribute. So a handler's inbound ``CALLS`` set is
        genuinely empty, and reading that as "nothing depends on this" is the most
        dangerous answer the graph can give: the dependents of ``GET /v1/runs`` are its
        clients, outside the repo entirely.
        """
        ids = self._ends(EdgeKind.EXPOSES, inbound=True).get(node_id, ())
        return [self._nodes[i] for i in ids if i in self._nodes]

    def injection_reach_of(self, node_id: str) -> list[Node]:
        """Where a DI-bound implementation's dependents actually live (D15).

        ``PROVIDES`` is the one edge here that has to be followed **outbound**, and
        the reason is the direction dependency injection runs in. Asking "what
        breaks if I change ``OfflineFirstTopicsRepository``" finds nothing inbound:
        nothing calls the implementation, because every call site was handed the
        *interface*. The dependents are one hop the other way — the implementation
        provides ``TopicsRepository``, and it is that interface's methods that the
        screens and use-cases call.

        So this returns the provided type **and its members**, which is what lets the
        ordinary inbound ``CALLS`` walk continue from there and reach the real
        dependents. Measured on the validation app: without it, the blast radius of
        a repository implementation is empty; with it, it reaches the use-case, the
        view model and the sync worker that use it.

        Two providers for one type both appear — Dagger qualifiers are recorded but
        never resolved, so the honest answer is both rather than a guess.
        """
        provided = self._ends(EdgeKind.PROVIDES, inbound=False).get(node_id, ())
        reached: list[Node] = []
        for target in provided:
            if target in self._nodes:
                reached.append(self._nodes[target])
            reached.extend(self.children_of(target))
        return reached

    def consumers_of(self, node_id: str) -> list[Node]:
        """What calls this endpoint — the other half of :meth:`exposers_of`.

        ``exposers_of`` said the dependents of ``GET /v1/runs`` were "its clients, outside
        the repo entirely". For a repo that ships both halves — a CLI and the service it
        talks to — they are not outside it, and the graph now knows: the client function
        holding a literal path is joined to the endpoint it calls.
        """
        ids = self._ends(EdgeKind.CONSUMES, inbound=True).get(node_id, ())
        return [self._nodes[i] for i in ids if i in self._nodes]

    def endpoints_called_by(self, node_id: str) -> list[Node]:
        """The endpoints this symbol calls — the forward direction of ``CONSUMES``."""
        ids = [e.dst for e in self._edges if e.kind is EdgeKind.CONSUMES and e.src == node_id]
        return [self._nodes[i] for i in ids if i in self._nodes]

    def impact_of(self, node_id: str, *, max_depth: int = 4) -> list[tuple[Node, int]]:
        """Transitive blast radius — every symbol that (transitively) calls this
        one, in BFS order with its hop distance. The "what breaks if I change X?"
        question the agent asks before touching a symbol.

        ``EXPOSES`` counts as an inbound edge here, so a route handler reports the
        endpoints it serves rather than nothing at all. It is followed in the same walk
        as ``CALLS``, which keeps the transitive property honest: an endpoint shows up
        in the blast radius of everything its handler calls, at the right hop distance,
        not only when you ask about the handler itself.

        ``CONSUMES`` continues that walk one hop further, to the client. Changing a
        handler reaches the endpoint it serves and then the code that calls it — which is
        the whole point of the join, and useless if only the first hop is followed.

        ``PROVIDES`` is followed **outbound**, via :meth:`injection_reach_of`, because
        dependency injection inverts the direction: nothing calls an implementation, so
        its dependents are only reachable through the interface it is bound to. See that
        method for why the walk expands to the interface's members rather than stopping
        at the interface itself.
        """
        from collections import deque

        seen = {node_id}
        out: list[tuple[Node, int]] = []
        queue: deque[tuple[str, int]] = deque([(node_id, 0)])
        while queue:
            nid, depth = queue.popleft()
            if depth >= max_depth:
                continue
            inbound = (
                [site.caller for site in self.callers_of(nid)]
                + [site.caller for site in self.interface_callers_of(nid)]
                + self.exposers_of(nid)
                + self.consumers_of(nid)
                + self.injection_reach_of(nid)
            )
            for node in inbound:
                if node.id not in seen:
                    seen.add(node.id)
                    out.append((node, depth + 1))
                    queue.append((node.id, depth + 1))
        return out

    def impact_across(
        self,
        node_id: str,
        *,
        kinds: tuple[EdgeKind, ...] = (
            EdgeKind.CALLS,
            EdgeKind.IMPORTS,
            EdgeKind.REFERENCES,
            EdgeKind.EXPOSES,
            EdgeKind.CONSUMES,
        ),
        max_depth: int = 4,
    ) -> list[tuple[Node, int]]:
        """Cross-layer transitive blast radius — every node that (transitively)
        depends on ``node_id`` via any of ``kinds``, in BFS order with hop
        distance.

        Where ``impact_of`` follows CALLS and EXPOSES (the code layer plus its HTTP
        surface), this unions the *reverse* direction of several edge kinds — CALLS
        (callers), IMPORTS (importers), REFERENCES (data-layer dependents), EXPOSES
        (the endpoint that routes to a handler) — so a change traces across layers:
        change an entity → who references it → who imports that module → … A single
        reverse index over the requested kinds backs the walk (the per-node accessors
        would rescan every edge each hop).

        ``EXPOSES`` is in the default set because leaving it out is what let a public
        API change score as zero-impact. ``CONSUMES`` is there for the same reason one
        hop later: with EXPOSES alone the walk stops at the endpoint, and the client that
        would actually break is still missing. A caller that wants the old, code-only
        reading passes ``kinds`` explicitly — ``sdlc/coverage.py`` already does.
        """
        from collections import deque

        kindset = frozenset(kinds)
        predecessors = self._predecessors.get(kindset)
        if predecessors is None:
            predecessors = {}
            for e in self._edges:
                if e.kind in kindset:
                    predecessors.setdefault(e.dst, []).append(e.src)
            self._predecessors[kindset] = predecessors

        seen = {node_id}
        out: list[tuple[Node, int]] = []
        queue: deque[tuple[str, int]] = deque([(node_id, 0)])
        while queue:
            nid, depth = queue.popleft()
            if depth >= max_depth:
                continue
            for src in predecessors.get(nid, ()):
                if src not in seen:
                    seen.add(src)
                    node = self._nodes.get(src)
                    if node is not None:
                        out.append((node, depth + 1))
                        queue.append((src, depth + 1))
        return out

    def references_of(self, entity_id: str) -> list[Node]:
        """Entities this one points at via a foreign key (REFERENCES out-edges)."""
        ids = [e.dst for e in self._edges if e.kind is EdgeKind.REFERENCES and e.src == entity_id]
        return [self._nodes[i] for i in ids if i in self._nodes]

    def dependents_of(self, entity_id: str) -> list[Node]:
        """Entities that point at this one via a foreign key (REFERENCES in-edges) —
        the data-layer analogue of ``callers_of``: who depends on this table.
        """
        ids = [e.src for e in self._edges if e.kind is EdgeKind.REFERENCES and e.dst == entity_id]
        return [self._nodes[i] for i in ids if i in self._nodes]

    def implementors_of(self, type_id: str) -> list[Node]:
        """Types that extend or implement this one (incoming ``IMPLEMENTS`` edges).

        "What implements this interface?" is a core comprehension question, and the
        answer is a lookup the graph has always been able to serve — 42 edges sit in
        click's graph alone. The counterpart to :meth:`implements_of`; render both and
        a reader can walk a hierarchy in either direction.
        """
        ids = [e.src for e in self._edges if e.kind is EdgeKind.IMPLEMENTS and e.dst == type_id]
        return [self._nodes[i] for i in ids if i in self._nodes]

    def implements_of(self, type_id: str) -> list[Node]:
        """Base types this one extends or implements (outgoing ``IMPLEMENTS`` edges)."""
        ids = [e.dst for e in self._edges if e.kind is EdgeKind.IMPLEMENTS and e.src == type_id]
        return [self._nodes[i] for i in ids if i in self._nodes]

    def docs_for(self, symbol_id: str) -> list[Node]:
        """The ``Doc`` pages that describe a symbol (incoming ``MENTIONS`` edges) — "which docs
        talk about this?" (empty until docs are ingested; see ``pkg.doc_link``)."""
        ids = [e.src for e in self._edges if e.kind is EdgeKind.MENTIONS and e.dst == symbol_id]
        return [self._nodes[i] for i in ids if i in self._nodes]

    def mentions_of(self, doc_id: str) -> list[Node]:
        """The code symbols a ``Doc`` page names (outgoing ``MENTIONS`` edges)."""
        ids = [e.dst for e in self._edges if e.kind is EdgeKind.MENTIONS and e.src == doc_id]
        return [self._nodes[i] for i in ids if i in self._nodes]

    def intents_for(self, symbol_id: str) -> list[Node]:
        """The tickets a symbol was last changed for (outgoing ``SERVES`` edges).

        Empty unless ``pkg.intent_link`` has run — it is opt-in, because it costs a `git blame`
        pass and buys nothing on a repository whose commits carry no issue keys. Empty is
        therefore *"not scanned or not attributed"*, never *"no prior work"*, and a caller that
        renders it must not let a blank read as the second.
        """
        ids = [e.dst for e in self._edges if e.kind is EdgeKind.SERVES and e.src == symbol_id]
        return [self._nodes[i] for i in ids if i in self._nodes]

    def symbols_serving(self, intent_id: str) -> list[Node]:
        """The symbols last changed for a ticket (incoming ``SERVES`` edges).

        The reverse of :meth:`intents_for`: "what did SSPN-49 touch?" — the blast radius of a
        past ticket, read off history rather than guessed.
        """
        ids = [e.src for e in self._edges if e.kind is EdgeKind.SERVES and e.dst == intent_id]
        return [self._nodes[i] for i in ids if i in self._nodes]

    def summary(self) -> dict[str, int]:
        """Counts of what was extracted, including edges **per kind**.

        One total is not enough to notice a front-end that stopped emitting something.
        ``edges: 31073`` reads identically whether the call graph resolved or collapsed to
        zero while imports doubled — and a kind that silently goes missing is exactly the
        completeness failure ``pkg verify`` exists for, arriving from the other direction:
        the edge is not dangling, it was simply never emitted. A per-kind line makes
        ``REFERENCES: 0`` on a repo with entities something you can see.

        Kinds with no edges are included rather than omitted. "Zero" is the answer worth
        reading; a missing key looks like a field that was never asked about.
        """
        if self._summary is not None:
            return dict(self._summary)
        grounded = sum(1 for n in self._nodes.values() if n.grounded)
        out = {
            "nodes": len(self._nodes),
            "grounded_nodes": grounded,
            "external_nodes": len(self._nodes) - grounded,
            "edges": len(self._edges),
        }
        counts = Counter(e.kind.value for e in self._edges)
        out.update({f"edges_{kind.value.lower()}": counts.get(kind.value, 0) for kind in EdgeKind})
        self._summary = out
        return dict(out)


__all__ = ["CallSite", "FactStore"]
