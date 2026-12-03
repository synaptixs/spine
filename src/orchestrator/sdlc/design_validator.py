"""The validator that guards the design seam — the clause that makes promoting it legal.

Every model output in this pipeline has a deterministic check downstream: intake's spec is
judged by `assess()`, implement's code by tests plus preflight plus the fit check, review's
fixes by re-running the tests. `design` had none, and was safe only because it called no
model. With a model writing the design (`_llm_design`, wired behind ``SDLC_MODEL_DESIGN`` by
SSPN-442), model-written text flows into codegen as `ctx.plan`, and without this check a
hallucinated path or invented symbol would ride into the change.

So the determinism boundary's promotion rule requires **a validator on the output edge** before
a node may become a model node. This is that validator.

## What it can enforce, and what it must not

`impact.unverified_references` already computes *"design-named paths absent from the graph"* and
**reports** them. Making that enforcing as-is would break every legitimate change: a design that
creates `src/orchestrator/sdlc/new_thing.py` names a path the graph has never heard of, and it
is right to.

The design dict cannot say which references it *adds* and which it *modifies* — `interfaces` is
documented as "signatures/types to **add or change**" — so any rule of the form "everything named
must already exist" produces a false refusal on every create.

**The rule that survives that:** you can build a new house on a real street; you cannot build one
on a street that does not exist.

| Named | Verdict |
|---|---|
| `report.py` — a file the graph holds | fine |
| `sdlc/new_thing.py` — new file, **existing** directory | fine, it is being created |
| `made_up_pkg/thing.py` — parent directory exists nowhere | **fabrication** |
| `orchestrator.sdlc.design.NewHelper` — new symbol in a **real** module | fine |
| `orchestrator.invented.Thing` — module prefix resolves to nothing | **fabrication** |

Only the fabrications refuse. Everything else stays reported, exactly as today.

**Greenfield is suppressed**, on the same grounds `unverified_references` suppresses it: when the
graph holds no grounded nodes, everything is legitimately absent and flagging it all would be
noise rather than signal.

Deterministic — the graph and the filesystem answer, no model. It runs on every design, model-written
or not: it costs nothing and guards the seam permanently.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from orchestrator.core.digest import digest_of
from orchestrator.pkg import FactStore
from orchestrator.pkg.facts import NodeKind
from orchestrator.pkg.walk_rules import walk_repo

__all__ = ["DesignFinding", "DesignValidation", "reference_digest", "validate_design"]

# Fields a design may name code in. `approach` and `test_strategy` are prose and are not mined:
# a sentence mentioning a module is not a claim to touch it, and treating it as one would refuse
# designs for describing the repository correctly.
_REFERENCE_FIELDS = ("files_to_touch", "files_to_read", "interfaces", "data_changes")


@dataclass(frozen=True)
class DesignFinding:
    """One reference the design invented."""

    field: str  # which design field named it
    named: str  # the reference as the design wrote it
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {"field": self.field, "named": self.named, "detail": self.detail}


@dataclass(frozen=True)
class DesignValidation:
    """The verdict on one design."""

    findings: tuple[DesignFinding, ...] = ()
    grounded: bool = True
    reported: tuple[str, ...] = ()  # absent-but-legal references, carried for the reader

    @property
    def ok(self) -> bool:
        """A design with no fabricated references. An ungrounded repo always passes."""
        return not self.findings

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "grounded": self.grounded,
            "findings": [f.to_dict() for f in self.findings],
            "reported": list(self.reported),
        }

    def render(self) -> str:
        if not self.grounded:
            return (
                "_Design references unchecked: the graph holds no grounded nodes, so every "
                "reference is legitimately absent._"
            )
        if self.ok:
            reported = f" {len(self.reported)} reference(s) are new, which is legal." if self.reported else ""
            return f"_Every reference the design names resolves, or is new in a real place.{reported}_"
        lines = ["**The design names code that does not exist:**", ""]
        lines += [f"- `{f.named}` ({f.field}) — {f.detail}" for f in self.findings]
        return "\n".join(lines)


def reference_digest(validation: DesignValidation) -> str:
    """A digest of the invented references exactly as they were reported (B12).

    What a human's "build anyway" to the design gate is bound to: the field, the reference as the
    design wrote it, and what was wrong with it, in a fixed order. A design that now names
    something else, or the same name for a different reason, is a different refusal and an
    earlier yes does not apply to it.
    """
    rows = sorted(
        (f.to_dict() for f in validation.findings), key=lambda r: (r["field"], r["named"], r["detail"])
    )
    return digest_of({"kind": "design", "findings": rows})


def _known_dirs(store: FactStore, root: Path | None) -> set[str]:
    """Directories the repository actually has, from the graph and from disk.

    Both, because the graph only knows directories that contain extracted source: a design
    placing a file in `docs/` or `scripts/` is naming a real place the graph cannot see. The disk
    half is walked the way the graph walks (``walk_repo``). It used to test the *absolute* path
    for a dot-directory, so a checkout under ``.claude/worktrees/`` knew no directory at all
    (B141).
    """
    dirs: set[str] = {""}
    for node in store.nodes:
        if node.provenance is None:
            continue
        parts = PurePosixPath(node.provenance.file.replace("\\", "/")).parts
        for i in range(1, len(parts)):
            dirs.add("/".join(parts[:i]))
    if root is not None:
        with_root = Path(root)
        for here, dirnames, _files in walk_repo(with_root):
            dirs.update((here / d).relative_to(with_root).as_posix() for d in dirnames)
    return dirs


def _module_names(store: FactStore) -> set[str]:
    return {n.name.lower() for n in store.nodes if n.kind is NodeKind.MODULE}


# A reference must be a *token*, not a sentence, before it is judged. Models write prose into
# these list fields — "No schema changes: nothing added to src/orchestrator/registry/db/models.py,
# no migrations" is a real `data_changes` entry — and a sentence containing a path is a statement
# about the repository, not a claim to touch something. Judging it refused three legitimate
# entries on the first real design this validator ever saw, which would have failed every ticket
# in the model arm and read as "the model writes terrible designs".
_MAX_REFERENCE_CHARS = 200


def _is_token(ref: str) -> bool:
    """One reference, not a sentence about several."""
    return bool(ref) and len(ref) <= _MAX_REFERENCE_CHARS and not ref.strip().rstrip(",.").count(" ")


def _looks_like_path(ref: str) -> bool:
    return "/" in ref or ref.endswith(
        (".py", ".ts", ".tsx", ".java", ".cs", ".razor", ".go", ".php", ".rb", ".sql", ".c", ".h")
    )


def _check_path(ref: str, *, dirs: set[str]) -> str:
    """ "" when the path is fine; otherwise why it is a fabrication."""
    parent = PurePosixPath(ref.replace("\\", "/")).parent.as_posix()
    parent = "" if parent == "." else parent
    if parent in dirs:
        return ""
    return f"no directory `{parent}` exists in this repository, so the file cannot be created there"


def _check_symbol(ref: str, *, store: FactStore, modules: set[str]) -> str:
    """ "" when the symbol is fine; otherwise why its address is invented.

    Only dotted references are judged. A bare name (`OrderTotals`, `def render(x: int)`) says
    nothing about *where* it lives, so it is a new symbol somewhere and not checkable here.
    """
    text = ref.strip().strip("`")
    if "." not in text or " " in text or "(" in text:
        return ""
    prefix = text.rsplit(".", 1)[0].lower()
    if prefix in modules or store.find(text.rsplit(".", 1)[-1]):
        return ""
    if any(m.endswith(prefix) or prefix.endswith(m) for m in modules):
        return ""
    return f"no module `{prefix}` exists in this repository, so the symbol has no address"


def validate_design(
    design: dict[str, Any],
    *,
    store: FactStore,
    root: Path | str | None = None,
) -> DesignValidation:
    """Judge a design's references against the graph and the filesystem. Deterministic."""
    grounded = store.summary().get("grounded_nodes", 0) > 0
    if not grounded:
        return DesignValidation(grounded=False)

    dirs = _known_dirs(store, Path(root) if root else None)
    modules = _module_names(store)
    known_files = {n.provenance.file for n in store.nodes if n.provenance is not None}

    findings: list[DesignFinding] = []
    reported: list[str] = []
    for field in _REFERENCE_FIELDS:
        for raw in design.get(field) or []:
            ref = str(raw).strip()
            if not _is_token(ref):
                # Prose. Mining it would judge a design for describing the repository, which is
                # the same reason `approach` and `test_strategy` are not mined at all.
                continue
            if _looks_like_path(ref):
                if ref in known_files or (root is not None and (Path(root) / ref).exists()):
                    continue
                problem = _check_path(ref, dirs=dirs)
            else:
                problem = _check_symbol(ref, store=store, modules=modules)
                if not problem and "." in ref:
                    continue
            if problem:
                findings.append(DesignFinding(field=field, named=ref, detail=problem))
            else:
                reported.append(ref)
    # Sorted: findings are compared between runs and rendered into artifacts, and dict/set
    # iteration upstream would otherwise order them by hash.
    return DesignValidation(
        findings=tuple(sorted(findings, key=lambda f: (f.field, f.named))),
        grounded=True,
        reported=tuple(sorted(set(reported))),
    )
