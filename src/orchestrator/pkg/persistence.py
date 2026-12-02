"""Persist extracted PKG facts — the graph becomes a cacheable artifact.

``save_facts``/``load_facts`` round-trip a ``FactBatch`` through JSON.
``load_or_extract`` is the consumer-facing entry: it keys the cache on the
repo's **HEAD commit SHA** and only trusts it for a *clean* tree — a dirty
worktree or a non-git directory always re-extracts, because cached facts
could silently disagree with the source (the one sin the PKG must never
commit). This is the groundwork for Track 1.4's merge-hook freshness: the
graph is a build artifact keyed to a commit, never a one-time crawl.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import re
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

    from orchestrator.pkg.join_link import JoinReport
    from orchestrator.pkg.repos import RepoSet

from orchestrator.language_spec import grammar_modules
from orchestrator.pkg.extractor import RepoCodeExtractor
from orchestrator.pkg.facts import Edge, EdgeKind, FactBatch, Node, NodeKind, Provenance
from orchestrator.pkg.python_reexport import ModuleExports, exports_from_dict, exports_to_dict
from orchestrator.pkg.unbound import UnboundIndex
from orchestrator.pkg.walk_rules import WalkHealth, run_git

# v2: batches carry post-``link_imports`` resolved IMPORTS edges — v1 caches
# predate the join and would silently reintroduce the dangling-import bug.
# v3: Java endpoints are import-resolved — v2 caches predate the check and would
# silently keep the Retrofit-as-JAX-RS endpoints it removes. The cache is keyed on
# the analyzed repo's HEAD, not ours, so an unchanged repo never re-extracts on
# upgrade; a false endpoint looks exactly like a real one, so bump on any change
# that makes previously-emitted facts wrong.
# v4: the cache key carries an *extractor fingerprint* (below), so this constant is
# no longer the only thing standing between an upgrade and a stale graph. Bumping
# it by hand stays correct but is now a belt to the fingerprint's braces.
# v5: every node carries ``test`` (``Node.test``, the one test rule as a fact). A v4 file has no
# such key, and reading its absence as ``False`` would call every test in it product code, so it
# is refused and rebuilt instead.
_FORMAT_VERSION = 5


class FactCacheError(RuntimeError):
    """A cache file exists but cannot be understood."""


# ---- JSON round-trip --------------------------------------------------------


def _prov_to_dict(prov: Provenance | None) -> dict[str, Any] | None:
    if prov is None:
        return None
    return {"file": prov.file, "line": prov.line, "end_line": prov.end_line}


def _prov_from_dict(raw: dict[str, Any] | None) -> Provenance | None:
    if raw is None:
        return None
    return Provenance(file=str(raw["file"]), line=int(raw["line"]), end_line=raw.get("end_line"))


def facts_to_dict(batch: FactBatch) -> dict[str, Any]:
    return {
        "version": _FORMAT_VERSION,
        "nodes": [
            {
                "id": n.id,
                "kind": n.kind.value,
                "name": n.name,
                "language": n.language,
                "provenance": _prov_to_dict(n.provenance),
                "external": n.external,
                "test": n.test,
                # Written only when set: absent reads as False, which is "no fact" (D6) — the safe
                # direction, so a cache written before the field needs no version bump.
                **({"ui": True} if n.ui else {}),
            }
            for n in batch.nodes
        ],
        "edges": [
            {
                "src": e.src,
                "dst": e.dst,
                "kind": e.kind.value,
                "provenance": _prov_to_dict(e.provenance),
            }
            for e in batch.edges
        ],
        **({"walk_health": batch.walk_health.to_payload()} if batch.walk_health is not None else {}),
    }


def facts_from_dict(payload: dict[str, Any]) -> FactBatch:
    if payload.get("version") != _FORMAT_VERSION:
        raise FactCacheError(f"unsupported fact-cache version: {payload.get('version')!r}")
    batch = FactBatch()
    for raw in payload.get("nodes") or []:
        batch.add_node(
            Node(
                id=str(raw["id"]),
                kind=NodeKind(raw["kind"]),
                name=str(raw["name"]),
                language=str(raw.get("language") or ""),
                provenance=_prov_from_dict(raw.get("provenance")),
                external=bool(raw.get("external", False)),
                test=bool(raw.get("test", False)),
                ui=bool(raw.get("ui", False)),
            )
        )
    for raw in payload.get("edges") or []:
        batch.add_edge(
            Edge(
                src=str(raw["src"]),
                dst=str(raw["dst"]),
                kind=EdgeKind(raw["kind"]),
                provenance=_prov_from_dict(raw.get("provenance")),
            )
        )
    health = payload.get("walk_health")
    if isinstance(health, dict):
        batch.walk_health = WalkHealth.from_payload(health)
    return batch


def save_facts(batch: FactBatch, path: Path | str) -> None:
    """Write the batch as JSON (parents created)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(facts_to_dict(batch)), encoding="utf-8")


def load_facts(path: Path | str) -> FactBatch:
    """Load a batch saved by ``save_facts``."""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FactCacheError(f"unreadable fact cache {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise FactCacheError(f"fact cache {path} is not a JSON object")
    return facts_from_dict(payload)


# ---- commit-keyed cache -----------------------------------------------------


def _git(root: Path, *args: str) -> str | None:
    # A git hook exports GIT_DIR / GIT_INDEX_FILE, and git obeys them over `-C`: run from a hook in
    # another repository, the cache was keyed on *that* repository's HEAD (B125). `run_git` drops the
    # same variables the walk drops and keeps GIT_CONFIG*, so both see one configuration (B151).
    proc = run_git(root, *args)
    return proc.stdout.decode("utf-8", "surrogateescape").strip() if proc.returncode == 0 else None


# Spine's own output inside a repository it plans against: `sdlc plan` writes build documents to
# `<root>/.spine/plans/`. Counting them as dirt made planning invalidate the approval it was about
# to receive — the gate re-derived a `<sha>-dirty` body — and made every later command distrust
# the PKG cache (ledger B16). Excluding them cannot make a cached graph wrong: both walkers skip
# dot-directories, so a plan never becomes a fact. `plans/` only — `.spine/repos.yaml` decides
# which repositories the merged graph holds, so an uncommitted edit to it must stay dirty.
# `top` anchors the glob at the repository root, so a plan anywhere in a monorepo is excluded
# whichever subdirectory Spine was pointed at.
_SPINE_GENERATED = ":(top,exclude,glob)**/.spine/plans/**"


def worktree_dirty(root: Path | str) -> bool:
    """Whether the checkout holding ``root`` has changes that could make a derived fact stale.

    The one definition of "dirty" for trusting a commit — the fact cache (:func:`repo_state`) and
    the build document's commit stamp (`sdlc.builddoc.derived_at`) both ask here, because two
    copies of the rule is how they came to disagree about Spine's own files.
    """
    status = _git(Path(root), "status", "--porcelain", "--", _SPINE_GENERATED)
    # A status git could not produce is not a clean tree: fail closed. It used to read as clean
    # (`bool(None)`), and the exclude pathspec is one more way for an old git to refuse the call.
    return status is None or bool(status)


def repo_state(root: Path | str) -> tuple[str | None, bool]:
    """``(head_sha, dirty)`` for the repo at ``root``; ``(None, True)`` outside git."""
    root_path = Path(root)
    sha = _git(root_path, "rev-parse", "HEAD")
    if sha is None:
        return None, True
    return sha, worktree_dirty(root_path)


def default_cache_dir() -> Path:
    """``$ORCHESTRATOR_PKG_CACHE_DIR``, else ``~/.cache/orchestrator/pkg`` — a container puts
    it on a volume, beside the intake, docs and workspace caches' own settings."""
    override = os.getenv("ORCHESTRATOR_PKG_CACHE_DIR")
    return Path(override).expanduser() if override else Path.home() / ".cache" / "orchestrator" / "pkg"


# Grammar packages whose presence changes what the extractor set can emit. A repo
# scanned with ``tree_sitter_java`` installed yields Java facts; the same repo at the
# same commit without it yields none — so the *available* front-ends are part of the
# cache key, not just the code. Probed with ``find_spec`` (no import), because this
# runs on the cache-*hit* path where loading a grammar would be pure cost.
#
# The tree-sitter core, then every front-end's grammar from ``language_spec.LANGUAGES`` in its
# order (a grammar missing here was the PHP omission, #334 — now impossible by construction), then
# ``clang``, which is not a front-end but changes the graph (the C/C++ semantic pass). The order is
# hashed, so it must not move.
_GRAMMAR_MODULES = ("tree_sitter", *grammar_modules(), "clang")

#: The registry's source file, hashed into the fingerprint (see ``extractor_fingerprint``).
_REGISTRY_SOURCE = Path(__file__).resolve().parent.parent / "language_spec.py"

_FINGERPRINT: str | None = None


def extractor_fingerprint(*, package_dir: Path | None = None) -> str:
    """A stable digest of *what would be extracted*, not of the repo being scanned.

    The cache is keyed on the analyzed repo's HEAD, which says nothing about the
    extractor — so upgrading Spine over a repo that hasn't moved served the old graph
    forever, silently. The endpoint work is the case that made this load-bearing: it
    added 71 ``Endpoint`` nodes to this repo, and every warm cache kept answering
    "no endpoints" while ``pkg verify`` called the cached graph healthy.

    Three things go into it:

    - the **source** of every module in ``pkg/`` (sorted, name + bytes), so any change
      to a front-end, the vocabulary, or a post-pass invalidates by construction, with
      nobody remembering to bump a constant;
    - the **language registry**'s source (``orchestrator/language_spec.py``), which says
      which front-end each grammar loads and in what order — it lives outside ``pkg/`` only
      to keep ``doctor`` light, and a row edited there must invalidate exactly as if it
      were inside;
    - the **available grammars**, because the same code with a different set of
      installed extras extracts a different graph.

    Stable across processes and machines: it hashes file contents in sorted order and
    depends on no dict/set iteration order, no path, and no timestamp. Computed once
    per process — the source cannot change under a running interpreter.
    """
    global _FINGERPRINT
    if package_dir is None and _FINGERPRINT is not None:
        return _FINGERPRINT

    root = package_dir or Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for path in sorted(root.glob("*.py"), key=lambda p: p.name):
        digest.update(path.name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    digest.update(b"language_spec.py\0")
    digest.update(_REGISTRY_SOURCE.read_bytes())
    digest.update(b"\0")
    available = [name for name in _GRAMMAR_MODULES if importlib.util.find_spec(name) is not None]
    digest.update(",".join(available).encode("utf-8"))
    if "clang" in available:
        # The wheel version changes semantic resolution even at the same repo commit.
        try:
            version = importlib.metadata.version("libclang")
        except importlib.metadata.PackageNotFoundError:
            version = "unavailable"
        digest.update(f"libclang={version}".encode())

    fingerprint = digest.hexdigest()[:16]
    if package_dir is None:
        _FINGERPRINT = fingerprint
    return fingerprint


# ---- eviction (B157) ----------------------------------------------------------------------------

#: The default cap: about 19 graphs the size of this repository's (~105 MB), twice the vector cache's.
DEFAULT_CACHE_MAX_MB = 2048

#: A graph file or one of its sidecars, by the names :func:`_cache_path` and the ``_*_sidecar``
#: functions write -- the only files eviction may delete. Group 1 is the entry's stem.
_ENTRY = re.compile(r"^([0-9a-f]{16}-[0-9a-f]{40,64}-[0-9a-f]{16})(?:\.(?:calls|exports|unbound))?\.json$")

#: An entry touched this recently is never evicted: another process may be writing its sidecars.
_MIN_AGE_S = 60.0


#: Values already warned about, so a long-lived server says it once.
_WARNED_CAP: set[str] = set()


def cache_max_bytes() -> int:
    """``$ORCHESTRATOR_PKG_CACHE_MAX_MB`` in bytes (default :data:`DEFAULT_CACHE_MAX_MB`); ``0`` (or
    less) turns eviction off.

    Anything that is not a finite number -- ``off``, ``none``, ``inf``, ``nan``, ``1e400`` -- also turns
    it off, with one line on stderr (G6 D5b): someone who writes ``off`` to keep their cache must not
    have it cut to the default, and ``inf`` used to raise ``OverflowError`` after every cold save.
    """
    raw = os.getenv("ORCHESTRATOR_PKG_CACHE_MAX_MB", "").strip()
    if not raw:
        return DEFAULT_CACHE_MAX_MB * 1024 * 1024
    try:
        mb = float(raw)
        size: int | None = int(mb * 1024 * 1024)  # inf / nan raise here
    except (ValueError, OverflowError):
        size = None
    if size is None:
        if raw not in _WARNED_CAP:
            _WARNED_CAP.add(raw)
            print(
                f"spine: ORCHESTRATOR_PKG_CACHE_MAX_MB={raw!r} is not a number of megabytes; "
                "the graph cache is not evicted",
                file=sys.stderr,
            )
        return 0
    return max(0, size)


def evict_cache(cache_dir: Path, *, max_bytes: int | None = None, protect: Path | None = None) -> list[str]:
    """Delete the least recently used entries until ``cache_dir`` holds at most ``max_bytes``; return
    the stems deleted, oldest first (B157).

    The cache was never evicted: 46 GB in 90,053 files on one machine (G6 P0). An *entry* is a graph
    file and its ``.calls``, ``.exports`` and ``.unbound`` sidecars, deleted together; its recency is
    the newest modification time among them, and :func:`load_or_extract` touches the graph file on a
    hit. Only names matching :data:`_ENTRY` are counted or deleted, never a sub-directory, never an
    entry touched in the last :data:`_MIN_AGE_S` seconds, never ``protect``'s entry (the one just
    saved). Correctness does not depend on it: an evicted entry is a miss, and the commit key and the
    clean-tree rule (invariant 8) are untouched. Every filesystem error is swallowed: a sweep must
    never fail the extraction it follows.
    """
    cap = cache_max_bytes() if max_bytes is None else max_bytes
    if cap <= 0:
        return []
    groups: dict[str, list[tuple[Path, int, float]]] = {}
    try:
        names = list(os.scandir(cache_dir))
    except OSError:
        return []
    for entry in names:
        match = _ENTRY.match(entry.name)
        if match is None:
            continue
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        groups.setdefault(match.group(1), []).append((Path(entry.path), st.st_size, st.st_mtime))
    total = sum(size for files in groups.values() for _, size, _ in files)
    if total <= cap:
        return []
    kept = _ENTRY.match(protect.name) if protect is not None else None
    keep_stem = kept.group(1) if kept is not None else None
    cutoff = time.time() - _MIN_AGE_S
    removed: list[str] = []
    for stem, files in sorted(groups.items(), key=lambda kv: (max(m for _, _, m in kv[1]), kv[0])):
        if total <= cap:
            break
        if stem == keep_stem or max(m for _, _, m in files) > cutoff:
            continue
        for path, size, _ in files:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue
            total -= size
        removed.append(stem)
    return removed


def _touch(path: Path) -> None:
    """Mark a cache entry as just used, for :func:`evict_cache`'s recency. Best effort."""
    with contextlib.suppress(OSError):
        os.utime(path)


def _cache_path(cache_dir: Path, root: Path, sha: str) -> Path:
    repo_key = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:16]
    # The fingerprint sits in the *filename*, so a stale entry is never read and never
    # needs parsing to be rejected — a mismatch is simply a different file.
    return cache_dir / f"{repo_key}-{sha}-{extractor_fingerprint()}.json"


def load_or_extract(
    root: Path | str,
    *,
    cache_dir: Path | None = None,
    extractor: RepoCodeExtractor | None = None,
) -> FactBatch:
    """Extract ``root``'s facts, reusing a commit-keyed cache when safe.

    Cache hit requires: a git repo, a *clean* tree, and a cache file for the
    exact HEAD SHA. Anything else (dirty tree, non-git dir, stale/corrupt
    cache) falls back to a fresh extraction; clean trees re-populate the cache.
    """
    root_path = Path(root)
    cache = cache_dir or default_cache_dir()
    sha, dirty = repo_state(root_path)

    cache_file = _cache_path(cache, root_path, sha) if sha and not dirty else None
    if cache_file is not None and cache_file.exists():
        try:
            batch = load_facts(cache_file)
        except FactCacheError:
            cache_file.unlink(missing_ok=True)  # corrupt — rebuild below
        else:
            _touch(cache_file)  # recency for eviction (B157)
            return batch

    ran = extractor or RepoCodeExtractor()
    batch = ran.extract(root_path)
    # A walk git could not filter holds the gitignored build tree, which a clean tree does not show:
    # cached, it would be this commit's graph after git recovers (B119). A walk that could not read
    # part of the tree is the same case the other way round (D14, B108): cached, the partial graph
    # would outlive the permission problem.
    if cache_file is not None and not ran.gitignored_off and not ran.walk_health.partial:
        save_facts(batch, cache_file)
        # Brought back under the cap after each save (B157); sidecars written after this and entries
        # under a minute old count from the next save.
        evict_cache(cache, protect=cache_file)
    return batch


# ---- multi-repo -------------------------------------------------------------


@dataclass(frozen=True)
class RepoState:
    """What was loaded for one repository, and whether it can be trusted."""

    key: str
    root: Path
    sha: str | None
    dirty: bool
    cached: bool  # served from the commit-keyed cache rather than re-extracted

    @property
    def trusted(self) -> bool:
        """A clean tree at a known commit. Anything else describes uncommitted or unknown work."""
        return self.sha is not None and not self.dirty


@dataclass(frozen=True)
class MergedFacts:
    """A merged multi-repo graph, with the standing of every input attached.

    The standing is not decoration. A merged graph assembled from four repositories where one
    has a dirty tree describes work that is not committed anywhere, so it cannot back a currency
    gate, cannot be reproduced at a commit, and must not be quoted as a measurement. Carrying
    ``repos`` is what lets a caller tell that from a clean one — the alternative is a graph that
    looks identical either way, which is how "0 findings" comes to mean "nothing ran".
    """

    batch: FactBatch
    repos: tuple[RepoState, ...]
    #: What the declared joins placed, and what they could not. ``None`` when no joins are
    #: declared — which is not the same as "nothing to join", and the CLI says so.
    joins: JoinReport | None = None
    #: Each repository's own, unscoped batch, as extracted for this merge — so a caller that needs
    #: one repository on its own (its docs bind only to its own symbols) reuses it rather than
    #: extracting that repository a second time, which on a dirty tree is a full re-parse.
    repo_batches: Mapping[str, FactBatch] = field(default_factory=dict)

    @property
    def trusted(self) -> bool:
        """**Any** dirty or non-git repository makes the whole merged graph untrusted.

        Not a per-repo verdict, because the graph is one artifact: a cache that is right about
        three of four inputs is not a cache, and a join that crosses into the dirty one is
        wrong wherever it lands.
        """
        return all(r.trusted for r in self.repos)

    @property
    def untrusted_keys(self) -> tuple[str, ...]:
        return tuple(r.key for r in self.repos if not r.trusted)

    def cache_key(self) -> tuple[tuple[str, str], ...]:
        """``((repo, sha), …)`` in key order — the multi-repo analogue of one HEAD SHA.

        Empty when any repo is untrusted, so it cannot accidentally name a graph that includes
        uncommitted work. Identity for a merged graph, not a filename: there is no merged cache
        entry, by design (see :func:`load_or_extract_repos`).
        """
        if not self.trusted:
            return ()
        return tuple((r.key, r.sha or "") for r in self.repos)


def _calls_sidecar(cache_file: Path) -> Path:
    """Where a repo's unresolved calls live, beside its cached facts.

    **A sidecar, not a key in the fact cache.** The facts file is the graph; these are not facts
    and must not travel inside it — the whole reason `python_client.emit` keeps them out of the
    batch. A separate file also means an absent or unreadable sidecar degrades to "extract
    again", never to a corrupt graph.
    """
    return cache_file.with_suffix(".calls.json")


def _save_calls(calls: Sequence[Any], path: Path) -> None:
    payload = [
        {
            "verb": c.verb,
            "path": c.path,
            "caller_id": c.caller_id,
            "file": c.provenance.file,
            "line": c.provenance.line,
        }
        for c in calls
    ]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    except OSError:
        pass  # a cache that cannot be written is a slow path, never a failure


def _load_calls(path: Path) -> list[Any] | None:
    from orchestrator.pkg.python_client import PendingCall

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    try:
        return [
            PendingCall(
                verb=str(e["verb"]),
                path=str(e["path"]),
                caller_id=str(e["caller_id"]),
                provenance=Provenance(str(e["file"]), int(e["line"])),
            )
            for e in raw
        ]
    except (KeyError, TypeError, ValueError):
        return None


def _exports_sidecar(cache_file: Path) -> Path:
    """Where a repo's Python re-export tables (N18) live, beside its cached facts — a sidecar for
    the same reason as :func:`_calls_sidecar`: they are not facts, and an absent or unreadable one
    must degrade to "extract again", never to a join that quietly lands on the package. The name
    inherits the cache file's, so it inherits the extractor fingerprint and the commit."""
    return cache_file.with_suffix(".exports.json")


def _save_exports(exports: Mapping[str, ModuleExports], path: Path) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(exports_to_dict(dict(exports)), sort_keys=True), encoding="utf-8")
    except OSError:
        pass  # a cache that cannot be written is a slow path, never a failure


def _load_exports(path: Path) -> dict[str, ModuleExports] | None:
    try:
        return exports_from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):  # unreadable, not UTF-8 (UnicodeDecodeError) or not JSON
        return None


def _unbound_sidecar(cache_file: Path) -> Path:
    """Where a repo's unbound calls (B62) live, beside its cached facts — a sidecar for the same
    reason as :func:`_calls_sidecar`: they are not facts, and an absent or unreadable one must degrade
    to "extract again", never to an empty list that reads as "none found". The name inherits the
    cache file's, so it inherits the extractor fingerprint and the commit."""
    return cache_file.with_suffix(".unbound.json")


def _save_unbound(index: UnboundIndex, path: Path) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(index.to_dict(), sort_keys=True), encoding="utf-8")
    except OSError:
        pass  # a cache that cannot be written is a slow path, never a failure


def _load_unbound(path: Path) -> UnboundIndex | None:
    try:
        return UnboundIndex.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):  # unreadable, not UTF-8 (UnicodeDecodeError) or not JSON: rebuild it
        return None


def load_with_unbound(
    root: Path | str,
    *,
    cache_dir: Path | None = None,
    extractor: RepoCodeExtractor | None = None,
) -> tuple[FactBatch, UnboundIndex]:
    """The graph (as :func:`load_or_extract`) and the calls it could not bind (B62), together.

    **Why a pair, and why not inside** ``load_or_extract``: that function has dozens of callers and
    returns a batch; the list is not facts and does not belong in it. But on a warm hit the
    extractor never runs, so its list is empty — and an empty list is exactly what "nothing was
    refused" looks like. So the answer is never read off the extractor unless the extractor ran
    (``extractor.extractions`` moved); otherwise it comes from the sidecar, and a missing or
    unreadable sidecar means extracting again, once, and writing it back.

    Load this *before* any separate :func:`load_or_extract` of the same repo: a cold call here
    populates the graph cache too, so the second load is warm instead of extracting twice.
    """
    root_path = Path(root)
    cache = cache_dir or default_cache_dir()
    sha, dirty = repo_state(root_path)
    cache_file = _cache_path(cache, root_path, sha) if sha and not dirty else None
    sidecar = _unbound_sidecar(cache_file) if cache_file is not None else None

    ran = extractor or RepoCodeExtractor()
    before = ran.extractions

    def keep(index: UnboundIndex) -> None:
        """File ``index`` under the commit — but only if the tree is still the one the key names.
        The key was decided before the extraction; ``load_or_extract`` re-reads the repository
        state, so an edit in between would extract the edited tree, and its list must not be
        filed under the clean commit (the next clean load would serve a warm graph with it). Nor may
        a walk git could not filter, which read the build tree (B119, as in ``load_or_extract``)."""
        if (
            sidecar is not None
            and not ran.gitignored_off
            and not ran.walk_health.partial
            and repo_state(root_path) == (sha, dirty)
        ):
            _save_unbound(index, sidecar)

    batch = load_or_extract(root_path, cache_dir=cache, extractor=ran)
    if ran.extractions > before:  # the extractor ran just now: its list is this run's
        index = UnboundIndex.from_calls(ran.unbound_member_calls)
        keep(index)
        return batch, index

    cached = _load_unbound(sidecar) if sidecar is not None else None
    if cached is not None:
        return batch, cached
    # Facts from the cache, list not: extract again for it, and keep it so this happens once.
    ran.extract(root_path)
    index = UnboundIndex.from_calls(ran.unbound_member_calls)
    keep(index)
    return batch, index


def load_unbound(
    root: Path | str,
    *,
    cache_dir: Path | None = None,
    extractor: RepoCodeExtractor | None = None,
) -> UnboundIndex:
    """Just the calls the graph could not bind in ``root`` — see :func:`load_with_unbound`."""
    return load_with_unbound(root, cache_dir=cache_dir, extractor=extractor)[1]


def load_unbound_repos(repo_set: RepoSet, *, cache_dir: Path | None = None) -> dict[str, UnboundIndex]:
    """The unbound calls of each declared repository, keyed by repository, with caller ids *scoped*
    (``py:billing@app.use.f``) because that is how the merged graph names its nodes — an unscoped id
    would match nothing there.

    **One index per repository, not one merged index.** A call is a hint only against a function its
    own repository declares: across repositories the graph models calls only through declared joins,
    so offering web's ``get`` calls under billing's ``get`` would be a claim nothing supports. Each
    repository gets its own extractor — a reused one would hand the previous repository's list to
    the next. Call before :func:`load_or_extract_repos` so the graph caches it fills are warm when
    that runs (on a dirty tree each repository is still extracted twice)."""
    return {key: load_unbound(root, cache_dir=cache_dir).scoped(key) for key, root in repo_set}


def load_or_extract_repos(
    repo_set: RepoSet,
    *,
    cache_dir: Path | None = None,
    extractor: RepoCodeExtractor | None = None,
) -> MergedFacts:
    """Extract every declared repository and merge into one scoped graph.

    **Per-repo caches, merged on read — there is no merged cache entry.** Change one of four
    repositories and one re-extracts while three are served from cache; a single entry keyed on
    the whole tuple would invalidate everything on any change. Merging is cheap and extraction
    is not, so the composition is done every time and the expensive half is what gets reused.

    Repos are processed in key order, and :func:`~orchestrator.pkg.scoping.merge_repos` sorts
    again, so the same declarations always produce the same graph regardless of how the YAML was
    written.
    """
    from orchestrator.pkg.join_link import link_joins
    from orchestrator.pkg.scoping import merge_repos

    batches: dict[str, FactBatch] = {}
    unresolved: dict[str, list[Any]] = {}
    exports: dict[str, Mapping[str, ModuleExports]] = {}
    states: list[RepoState] = []
    for key, root in repo_set:
        sha, dirty = repo_state(root)
        cache_file = _cache_path(cache_dir or default_cache_dir(), root, sha) if sha and not dirty else None
        was_cached = cache_file is not None and cache_file.exists()
        # `unresolved_calls` accumulates on the extractor **and on its front-ends**, so a
        # caller-supplied instance carries the previous repo's calls into this one — which
        # would attribute web's calls to billing and place a `CONSUMES` edge from a node id
        # that does not exist. Callers do supply one (`pkg extract --repos`,
        # `investigate --repos`), so reset before the run rather than trusting a fresh object.
        per_repo = extractor or RepoCodeExtractor()
        per_repo.reset_unresolved()
        batches[key] = load_or_extract(root, cache_dir=cache_dir, extractor=per_repo)

        # The side-channels have to survive the cache. On a warm hit `load_or_extract` never runs
        # the extractor, so `unresolved_calls` is empty — and the joiner would silently see no
        # candidates and place nothing, which looks exactly like two uncoupled services. The same
        # holds for the Python re-export tables (N18): without them a package join lands on the
        # provider's module instead of the symbol its package re-exports.
        sidecar = _calls_sidecar(cache_file) if cache_file is not None else None
        exports_file = _exports_sidecar(cache_file) if cache_file is not None else None
        cached_calls = _load_calls(sidecar) if sidecar is not None and was_cached else None
        tables = _load_exports(exports_file) if exports_file is not None and was_cached else None
        if cached_calls is None or tables is None:
            if was_cached:
                # Facts cached, a side-channel missing: re-extract for them only, and write both
                # so this happens once rather than every load.
                per_repo.reset_unresolved()
                per_repo.extract(root)
            cached_calls = list(per_repo.unresolved_calls)
            tables = dict(per_repo.python_exports)
            if sidecar is not None:
                _save_calls(cached_calls, sidecar)
            if exports_file is not None:
                _save_exports(tables, exports_file)
        exports[key] = tables
        unresolved[key] = cached_calls
        per_repo.reset_unresolved()
        states.append(RepoState(key, root, sha, dirty, cached=was_cached))

    merged = merge_repos(batches)
    # The joiner runs here and **only** here — never from `RepoCodeExtractor.extract` and never
    # beside `import_link`, which run on every extraction. A single-repo user declared no
    # topology, and must not inherit edges from a matcher that assumes one.
    report = None
    if repo_set.joins:
        merged, report = link_joins(merged, repo_set.joins, unresolved, exports)
    return MergedFacts(merged, tuple(states), report, batches)


__all__ = [
    "MergedFacts",
    "RepoState",
    "load_or_extract_repos",
    "DEFAULT_CACHE_MAX_MB",
    "FactCacheError",
    "cache_max_bytes",
    "evict_cache",
    "default_cache_dir",
    "extractor_fingerprint",
    "facts_from_dict",
    "facts_to_dict",
    "load_facts",
    "load_or_extract",
    "load_unbound",
    "load_unbound_repos",
    "load_with_unbound",
    "repo_state",
    "save_facts",
]
