"""A model writes the design from what research found — behind ``SDLC_MODEL_DESIGN``, off by default
(SSPN-442).

**What it does.** The rules design (`design._fallback_design`) is built first, always: the files the
ticket names, else the modules it names, else where research lands. Then the configured coding model is
shown the ticket, research's landing sites (hybrid search when it is on), the RCA, a shortlist of files
and their code, and writes the design: the root cause, the smallest change, what must keep working, the
files. Search finds *where*; the model decides *what*. The rules design stays the floor:

* the model may add a file that exists; it drops a rules-listed file only with a stated reason (MD1), and
  the rules' list and every change to it go into the design's Risks;
* ``files_origin`` keeps the rules' value, so the edit scope (`scope.EditScope.from_design`) is the merged
  file list with the rules' confidence: a stated file the model drops leaves the scope, a file it adds
  joins it;
* any failure — no model configured, a provider error, a timeout, an unparseable or empty reply — returns
  the rules design unchanged, with the reason recorded.

**Why it is off by default.** The prompt below is the one measured in SSPN-442's stage 1 (50 SWE-bench
Verified issues, Spine 3.73.0, claude-opus-5): 33 resolved against 30 for hybrid search alone and 28 for
lexical, 6 wins and 3 losses against hybrid (net +3, sign-test p = 0.25). The pre-registered rule reads
that as promising, not proven, so the default moves only if the pre-registered both-arms test on fresh
issues passes. A model-written design without research or code was measured in 3.20.0 and declined
(`docs/specs/design-promotion-ab-results.md`); this is the evidence-conditioned variant that record names
as the reason to reopen.

**The prompt is fixed.** ``SYSTEM``, ``INSTRUCTIONS`` and ``build_prompt``'s layout are what stage 1
measured; changing a character makes a later measurement one of a different prompt. Conventions from a
knowledge base are appended only when a bank is present, so autorun (which passes none) sends the
measured prompt byte for byte.

**Where it runs.** Autorun's design stage when the switch is on (its call goes through the run's
budgeted, recorded client, so it counts toward the cap), and ``design --llm`` / MCP
``design_change(use_llm=True)`` on request. ``sdlc plan`` keeps the rules design in either state: its
approval gate re-derives the plan and compares digests, which a fresh model reply would never match
(SSPN-443 is the cached alternative)."""

from __future__ import annotations

import ast
import hashlib
import os
from pathlib import Path, PurePosixPath
from typing import Any

ENV = "SDLC_MODEL_DESIGN"
#: The design call's client timeout. A timeout is not retried (`litellm_client`), so this is the worst
#: case before the fallback. 300 s, the client default, timed out once in stage 1 on a 123,000-character
#: prompt.
DESIGN_TIMEOUT_SECONDS = 600

MAX_FILES = 8
MAX_SITES = 10
MAX_SNIPPET_LINES = 150
MAX_CODE_CHARS = 60_000
MAX_FULL_CHARS = 120_000  # rules-listed files go in whole while their total stays under this

SYSTEM = (
    "You are a senior engineer writing the design for a bug fix in an existing codebase. "
    "Another engineer will implement exactly what you write, so be concrete and ground every claim "
    "in the code shown."
)

INSTRUCTIONS = """Write the design for fixing this ticket.

1. Root cause: say where in the code shown the reported behaviour comes from, naming the function and line, and why.
2. Approach: describe the smallest change that fixes the reported behaviour - which function changes, what the new logic is,
   and why it fixes the case in the ticket. Prefer changing existing logic over adding new machinery.
3. Name the existing behaviour the change must keep working (other options, edge cases, callers).
4. files_to_touch: only the files you would edit. You may add a file that is not in the shortlist. To leave out a file the
   shortlist lists, put it in files_dropped with a one-line reason.

Respond with one JSON object with keys: root_cause (string), approach (string), files_to_touch (list of paths),
files_dropped (list of {"file": path, "reason": string}), interfaces (list), data_changes (list), risks (list),
test_strategy (string)."""  # noqa: E501 — the prompt's own line lengths; reflowing them changes the prompt


def enabled() -> bool:
    """Whether autorun's design stage asks a model. Off unless ``SDLC_MODEL_DESIGN`` is 1/true/yes."""
    return (os.getenv(ENV) or "").strip().lower() in ("1", "true", "yes")


def _fence(label: str, text: str) -> str:
    from orchestrator.core.prompt_safety import fence_untrusted

    return fence_untrusted(label, text)


def _is_file(root: Path | None, path: str) -> bool:
    """A repository file: relative, inside the root, and present. The model's file list is untrusted (the
    ticket it read may be hostile), so an absolute path or one that leaves the root is refused, as codegen's
    own resolver (`source_paths.resolve`) refuses it. Without a root the remaining check cannot be made, and a
    relative path is taken as written, as `produce_design` takes a stated path when it is given no root."""
    parts = PurePosixPath(path.replace("\\", "/")).parts
    if not path or path.startswith(("/", "\\")) or ".." in parts or (parts and parts[0].endswith(":")):
        return False
    if root is None:
        return True
    candidate = root / path
    try:
        candidate.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return candidate.is_file()


def _as_list(value: Any) -> list[str]:
    """A model's list field as a list of strings: a lone string is one item, never one item per character."""
    if isinstance(value, list):
        return [str(x) for x in value]
    return [str(value)] if isinstance(value, str) and value.strip() else []


def shortlist(rules: dict[str, Any], ev: dict[str, Any], root: Path | None) -> list[tuple[str, str]]:
    """Rules' files first (backed by the ticket or the design's own search), then research's files and the
    RCA's fault module; existing files only, each once, at most ``MAX_FILES``, with where each came from."""
    out: list[tuple[str, str]] = []
    origin = rules.get("files_origin") or "rules"
    for f in rules.get("files_to_touch") or []:
        out.append((str(f), f"rules ({origin})"))
    for f in list(ev.get("files") or [])[:5]:
        out.append((str(f), "research"))
    fm = (ev.get("rca") or {}).get("fault_module")
    if fm:
        out.append((str(fm), "rca fault module"))
    seen: dict[str, str] = {}
    for f, why in out:
        if f in seen:
            seen[f] += f", {why}"
        elif _is_file(root, f):
            seen[f] = why
    return list(seen.items())[:MAX_FILES]


def _block(src: str, line: int) -> tuple[int, int]:
    """The innermost def/class holding ``line`` (1-based, inclusive), capped; a window when none or too
    large."""
    lo, hi = max(1, line - 15), line + 60
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return lo, hi
    best: tuple[int, int] | None = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            a, b = node.lineno, getattr(node, "end_lineno", node.lineno) or node.lineno
            if a <= line <= b and (best is None or b - a < best[1] - best[0]):
                best = (a, b)
    if best and best[1] - best[0] + 1 <= MAX_SNIPPET_LINES:
        return best
    return lo, hi


def full_files(files: list[str], root: Path | None) -> tuple[str, list[str]]:
    """The files the rules list (the ones codegen is told to edit), whole and numbered, while their total
    stays under ``MAX_FULL_CHARS``."""
    if root is None:
        return "", []
    parts: list[str] = []
    shown: list[str] = []
    total = 0
    for path in files:
        lines = (root / path).read_text(errors="replace").splitlines()
        chunk = (
            f"--- {path} (whole file, {len(lines)} lines)\n"
            + "\n".join(f"{i:>5}  {t}" for i, t in enumerate(lines, 1))
            + "\n"
        )
        if total + len(chunk) > MAX_FULL_CHARS:
            continue
        parts.append(chunk)
        shown.append(path)
        total += len(chunk)
    return "".join(parts), shown


def code_snippets(ev: dict[str, Any], files: list[str], root: Path | None) -> tuple[str, list[str]]:
    """The code around research's landing sites in ``files``: each site's enclosing def/class, merged and
    capped."""
    if root is None:
        return "", []
    wanted = set(files)
    ranges: dict[str, list[tuple[int, int]]] = {}
    used: list[str] = []
    for fact in ev.get("landing") or []:
        where = str(fact.get("where") or "")
        path, _, ln = where.rpartition(":")
        if path not in wanted or not ln.isdigit():
            continue
        src = (root / path).read_text(errors="replace")
        ranges.setdefault(path, []).append(_block(src, int(ln)))
        used.append(f"{fact.get('name')} ({where})")
        if len(used) >= MAX_SITES:
            break
    parts: list[str] = []
    total = 0
    for path, rs in ranges.items():
        lines = (root / path).read_text(errors="replace").splitlines()
        merged: list[list[int]] = []
        for a, b in sorted(rs):
            if merged and a <= merged[-1][1] + 1:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        for a, b in merged:
            body = "\n".join(f"{i:>5}  {lines[i - 1]}" for i in range(a, min(b, len(lines)) + 1))
            chunk = f"--- {path} lines {a}-{min(b, len(lines))}\n{body}\n"
            if total + len(chunk) > MAX_CODE_CHARS:
                parts.append(f"--- (further code omitted: the {MAX_CODE_CHARS}-character cap was reached)\n")
                return "".join(parts), used
            parts.append(chunk)
            total += len(chunk)
    return "".join(parts), used


def build_prompt(
    spec: dict[str, Any],
    ev: dict[str, Any],
    rules: dict[str, Any],
    root: Path | None,
    *,
    conventions: str = "",
) -> tuple[str, dict[str, Any]]:
    """The user prompt and what went into it (shortlist, whole files, sites, size, sha256)."""
    sl = shortlist(rules, ev, root)
    files = [f for f, _ in sl]
    rules_files = [f for f, why in sl if why.startswith("rules")]
    whole, shown = full_files(rules_files, root)
    code, sites = code_snippets(ev, [f for f in files if f not in shown], root)
    code = whole + code
    ac = "\n".join(f"- {a}" for a in (spec.get("acceptance_criteria") or []))
    ticket = (
        f"{spec.get('title', '')}\n\n{spec.get('summary', '')}\n\nAcceptance criteria:\n{ac}\n\n"
        f"Original text:\n{ev.get('problem', '')}"
    )
    landing = "\n".join(
        f"- {f.get('kind')} {f.get('name')} at {f.get('where')} "
        f"(found by {f.get('found_by')}; {f.get('callers')} callers)"
        for f in (ev.get("landing") or [])[:12]
    )
    rca = ev.get("rca") or {}
    hyps = "\n".join(f"- [{h.get('confidence')}] {h.get('claim')}" for h in rca.get("hypotheses") or [])
    rca_txt = (
        f"fault module: {rca.get('fault_module') or '-'}; fault site: {rca.get('fault_site') or '-'}; "
        f"exception: {rca.get('exception') or '-'}\nhypotheses:\n{hyps or '- none'}"
    )
    sl_txt = "\n".join(f"- {f}  (from: {why})" for f, why in sl) or "- (empty)"
    prompt = (
        f"{INSTRUCTIONS}\n\nTICKET:\n{_fence('ticket', ticket)}\n\n"
        "RESEARCH - where the ticket lands, ranked by the knowledge graph's search:\n"
        f"{landing or '- none'}\n\n"
        f"ROOT-CAUSE ANALYSIS:\n{rca_txt}\n\nSHORTLIST of files:\n{sl_txt}\n\n"
        "CODE: the rules-listed files whole, then the code around the research sites in the other "
        f"shortlisted files (line numbers on the left):\n{_fence('repository code', code or '(none)')}"
    )
    if conventions:
        # Appended, never interleaved: without a bank the prompt is the measured one, byte for byte. The
        # bank is free text from the target repository, so it is fenced like the code.
        prompt += f"\n\nCONVENTIONS / DOMAIN (memory bank):\n{_fence('repo conventions', conventions[:4000])}"
    meta = {
        "shortlist": sl,
        "whole_files": shown,
        "sites": sites,
        "prompt_chars": len(prompt),
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
    }
    return prompt, meta


def merge(
    rules: dict[str, Any], model: dict[str, Any], root: Path | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """MD1: the model's files first (existing paths only); rules files stay unless dropped with a reason.

    Raises ``ValueError`` for a reply that names no cause, no approach and no file: calling that the model's
    design would label the rules design model-written. The caller falls back.
    """
    root_cause = str(model.get("root_cause") or "").strip()
    approach = str(model.get("approach") or "").strip()
    named = _as_list(model.get("files_to_touch"))
    if not (root_cause or approach or named):
        raise ValueError("the design model's reply is empty: no root cause, approach or file")
    rules_files = [str(f) for f in (rules.get("files_to_touch") or [])]
    dropped = {
        str(d.get("file")): str(d.get("reason") or "").strip()
        for d in (model.get("files_dropped") or [])
        if isinstance(d, dict) and str(d.get("reason") or "").strip()
    }
    proposed = [f for f in named if _is_file(root, f)]
    rejected = [f for f in named if not _is_file(root, f)]
    final: list[str] = []
    for f in proposed + [f for f in rules_files if f not in dropped]:
        if f not in final:
            final.append(f)
    if not final:
        final = rules_files
    out = dict(rules)
    out["approach"] = (f"Root cause: {root_cause}\n\n" if root_cause else "") + approach or rules.get(
        "approach", ""
    )
    out["files_to_touch"] = final
    out["interfaces"] = _as_list(model.get("interfaces"))
    out["data_changes"] = _as_list(model.get("data_changes"))
    note = f"Rules listed: {', '.join(rules_files) or '(none)'}."
    if dropped:
        note += " Dropped by the model: " + "; ".join(f"{f} ({r})" for f, r in dropped.items()) + "."
    added = [f for f in proposed if f not in rules_files]
    if added:
        note += f" Added by the model: {', '.join(added)}."
    out["risks"] = _as_list(model.get("risks")) + list(rules.get("risks") or []) + [note]
    out["test_strategy"] = str(model.get("test_strategy") or rules.get("test_strategy") or "")
    out["llm"] = True
    change = {
        "rules_files": rules_files,
        "final_files": final,
        "dropped": dropped,
        "added": added,
        "rejected_nonexistent": rejected,
    }
    return out, change


__all__ = [
    "DESIGN_TIMEOUT_SECONDS",
    "ENV",
    "INSTRUCTIONS",
    "SYSTEM",
    "build_prompt",
    "enabled",
    "merge",
    "shortlist",
]
