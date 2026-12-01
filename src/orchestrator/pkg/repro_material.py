"""Reproduction material copied into a criterion: whose names are they?

**The defect this closes (B93, SSPN-199).** Intake copies lines of an issue into the stated
acceptance criteria. A bug report has no criteria section, so what gets copied can be the
reporter's *reproduction*: a code line (`def itrs_to_observed_mat(observed_frame):`), an
assignment (`first_filter = {...}`), an error line (`AttributeError: 'custom_coord' object has
no attribute 'prop'`), a SQL schema, a URL. The names in it — `custom_coord`, `first_filter`,
`other_id` — are the reporter's own example, not claims about the repository, yet the binder
treated each as a claim the graph could not hold and, on a bug ticket, the gate parked the run
as `CRITERIA_WRONG`: about 15% of the instances run so far, and the first two of P6.

**Why this is narrow.** The gate is right that a criterion naming code that does not exist is a
false premise ("`OrderTotals` is recalculated" against a repo with no `OrderTotals`). So nothing
here guesses from a criterion's *shape*. A name is the reporter's only when the criterion text
itself shows it: it is **defined** there (an assignment target, a `def`/`class` name or its
parameters), **quoted in an error line** (`'custom_coord' object ...`), part of a **URL**, or
inside a **SQL statement**. A name the criterion merely *uses* (`ghost_helper` in
`result = ghost_helper(x)`) stays a claim, and ownership only ever removes an *unresolved* name:
a repository symbol quoted in an error line still binds.

**One definition.** `is_transcript` is the test the acceptance judge uses (B92, SSPN-197): an
`uncertain` verdict on a copied REPL session, shell session, traceback or error line is not a
blocker. It lives here, below `sdlc/` in the import order, so the gate and the judge cannot
disagree about what reproduction material is.

**A criterion that is only code or output (B94, SSPN-202).** P6 parked 17 of 100 issues on a criterion
naming a symbol the graph does not hold; in six the "criterion" was a line of the reporter's code, an
interpreter session or a traceback. Intake is told to copy stated criteria VERBATIM, a bug report states
none, and the model copies what looks like a requirement. A line of code is an example, never a
requirement, so `is_reproduction` says when a whole criterion is nothing but code, output or comments.
It is deliberately conservative: *every* non-blank line must be code-like, so a sentence beside a code
line keeps the criterion a requirement, and a prose claim in it still parks name by name.

**A name that is not the repository's (SSPN-218).** IR17 found four more parks whose "claim" was `None`,
`os.getcwd`, `types.JSONObject` or `build/gettext/x.pot`. An *unresolved* name that is a Python builtin,
has a standard-library root, or is a path to a file that is not source or documentation cannot be code
this repository holds, so it cannot be a false premise about it; :func:`classify_name` says so. A name
that looks like repository code (`ghost_helper`, `django/db/nope.py`) stays a claim. Only an unresolved
name is ever asked: a repository symbol named `format` still binds. The scorer and the gate share this
one definition.

**A name the ticket's example uses (B204, SSPN-446).** Across the whole ticket, B94 counted only what
the ticket *defines*. Real reports show their example by *using* names: a keyword argument
(`filter(product_id="")`), an attribute their own class reads (`self.random_attr`), a table in the SQL
they quote, a frame in their traceback. :func:`reporter_example_names` reads those from example
*code* only: a line that parses as a statement (in a fence or not), the code after a prompt, an
upper-case SQL statement, a traceback frame's file stem and function. Never prose, a markdown heading,
a label (`Component: GhostTotals`), a bullet list, a name alone on its line, or a link, which is where a
false premise is stated; nor program output (a session's output, an error line, a fence's log), where
the program, not the reporter, is talking. The binder matches these names *exactly*: a used
`OrderTotals` does not cover a claim about `OrderTotals.ghost_recompute`. In a criterion,
:func:`example_quoted_names` reads a name in quote marks (not backticks, which is how a criterion
writes a claim) in the clause after "e.g.", "for example" or "such as". The cost, stated here so it
stays visible: an example that calls a repository function that does not exist, with a criterion
that claims exactly that name, no longer parks. The binder alone uses these; the intake
scorer keeps :func:`reporter_defined_names`, so its past scores stay comparable, and may adopt this
later.

Pure functions, no I/O: same text in, same answer out.
"""

from __future__ import annotations

import ast
import builtins
import re
import sys
from collections.abc import Iterable
from typing import Literal

__all__ = [
    "Origin",
    "classify_name",
    "example_quoted_names",
    "is_reproduction",
    "is_transcript",
    "partition_reproduction",
    "reporter_defined_names",
    "reporter_example_names",
    "reporter_owned_names",
]

Origin = Literal["builtin", "stdlib", "reporter", "path", "unclassified"]

_BUILTINS = frozenset(dir(builtins)) | {"None", "True", "False"}
# A path ending in one of these is code or documentation: if the repository does not hold it, that is
# a false premise, not a build output. Anything else (`.pot`, `.html`, `.json`, `.log`) is data.
_SOURCE_SUFFIXES = frozenset(
    {".py", ".pyi", ".pyx", ".js", ".jsx", ".mjs", ".ts", ".tsx", ".java", ".kt", ".cs", ".c", ".h", ".cc"}
    | {".cpp", ".hpp", ".go", ".rs", ".rb", ".php", ".swift", ".scala", ".md", ".rst", ".txt"}
)

_IDENT = r"[A-Za-z_][A-Za-z0-9_]*"
_IDENT_RE = re.compile(_IDENT)

# A line that opens with a prompt or a header (`>>> `, `In [2]:`, `Out[2]:`, a shell `$ `, a
# traceback), or is itself an error line — `ValueError: ...`, `django.core.exceptions.FieldError: ...`
# — the tail of a traceback. Mid-line text such as "uses the >>> operator" is prose, so the marker
# must open the line, and "raises ValueError when ..." is a requirement, not an error line.
_ERROR_LINE = rf"(?:{_IDENT}\.)*[A-Z][A-Za-z0-9]*(?:Error|Exception|Warning):\s"
_TRANSCRIPT_LINE = re.compile(
    rf"^[ \t]*(?:>>>|In \[\d+\]:|Out\[\d+\]:|\$ |Traceback \(most recent call last\)|{_ERROR_LINE})",
    re.MULTILINE,
)

# An assignment may sit behind an interpreter prompt (`>>> coeff, bad_poly = f()`).
_PROMPT_PREFIX = r"(?:(?:>>>|\.\.\.|In \[\d+\]:)[ \t]*)?"
_ASSIGN = re.compile(
    rf"^[ \t]*{_PROMPT_PREFIX}({_IDENT}(?:[ \t]*,[ \t]*{_IDENT})*)[ \t]*(?::[^=\n]+)?=(?!=)", re.MULTILINE
)
_DEF = re.compile(rf"\b(?:def|class)[ \t]+({_IDENT})[ \t]*(?:\(([^)\n]*)\))?")
_ERROR_LINE_RE = re.compile(rf"^[ \t]*{_ERROR_LINE}.*$", re.MULTILINE)
_QUOTED = re.compile(r"""['"`]([^'"`\n]+)['"`]""")
_URL = re.compile(r"""https?://[^\s`'"<>)\]]+""")
_SQL = re.compile(r"^[ \t]*(?:CREATE|ALTER|INSERT|DROP|UPDATE|DELETE|SELECT)\b", re.IGNORECASE | re.MULTILINE)


def is_transcript(criterion: str) -> bool:
    """Is this stated criterion a copied REPL session, shell session, traceback or error line?"""
    return bool(_TRANSCRIPT_LINE.search(criterion))


def reporter_defined_names(text: str) -> frozenset[str]:
    """Names ``text`` *defines*: assignment targets, `def`/`class` names and their parameters.

    The narrow half of :func:`reporter_owned_names`, for text that is not one criterion. Run over a
    whole ticket, quotes in error lines and URLs would also mark a standard-library name that the
    ticket merely links to (`.../constants.html#None`) as the reporter's, so only a definition counts
    there (B94). What the ticket's example code *uses* is :func:`reporter_example_names` (B204),
    which the binder matches exactly rather than by first segment.
    """
    defined: set[str] = set()
    for match in _ASSIGN.finditer(text):
        defined.update(_IDENT_RE.findall(match.group(1)))
    for match in _DEF.finditer(text):
        defined.add(match.group(1))
        for parameter in (match.group(2) or "").split(","):
            first = _IDENT_RE.search(parameter)
            if first:
                defined.add(first.group(0))
    return frozenset(defined)


def reporter_owned_names(text: str) -> frozenset[str]:
    """Names the criterion's own text shows to belong to the reporter's example.

    Defined in it (an assignment target, a `def`/`class` name and its parameters), quoted in one
    of its error lines, part of a URL it contains, or inside a SQL statement it contains. A name
    that is only used is not here.
    """
    owned: set[str] = set(reporter_defined_names(text))
    for line in _ERROR_LINE_RE.finditer(text):
        for quoted in _QUOTED.findall(line.group(0)):
            owned.update(_IDENT_RE.findall(quoted))
    for url in _URL.findall(text):
        owned.add(url)
        owned.update(_IDENT_RE.findall(url))
    sql = _SQL.search(text)
    if sql:
        owned.update(_IDENT_RE.findall(text[sql.start() :]))
    return frozenset(owned)


_FENCE = re.compile(r"^[ \t]*```")
_PROMPT = re.compile(r"^[ \t]*(?:>>>|\.\.\.|In \[\d+\]:|Out\[\d+\]:|\$ )")
# pytest's own failure output: `E   BytesWarning: ...` and `>   statement`.
_PYTEST_OUTPUT = re.compile(r"^(?:E|>)[ \t]{2,}\S")
# Node types that make a parsed line *code* rather than a terse sentence such as `result is correct`.
_CODE_NODES = (
    ast.Call,
    ast.Assign,
    ast.AugAssign,
    ast.AnnAssign,
    ast.Subscript,
    ast.Attribute,
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.Import,
    ast.ImportFrom,
    ast.If,
    ast.For,
    ast.While,
    ast.With,
    ast.Try,
    ast.Return,
    ast.Dict,
    ast.List,
    ast.Set,
    ast.Tuple,
    ast.Lambda,
    ast.Delete,
)


def _parses_as_code(source: str) -> bool:
    """Does ``source`` parse as Python *and* contain more than a bare name, constant or comparison?"""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return False
    body = tree.body
    if len(body) == 1 and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Attribute):
        # A lone dotted name (`os.getcwd`) is a mention of something, not a statement.
        return not all(isinstance(n, ast.Attribute | ast.Name | ast.Load) for n in ast.walk(body[0].value))
    return any(isinstance(node, _CODE_NODES) for node in ast.walk(tree))


def _is_statement(stripped: str) -> bool:
    """Does one stripped line parse as a statement, a block header (`with x():`) included?"""
    if _parses_as_code(stripped):
        return True
    if stripped.endswith(":") or re.search(r":[ \t]*#", stripped):
        # `if value in allowed: # note` — a block header with its comment; a dummy body makes it parse.
        header = re.sub(r"[ \t]*#.*$", "", stripped).rstrip()
        if header.endswith(":") and _parses_as_code(header + "\n pass"):
            return True
    return False


def _is_code_line(line: str, *, session: bool) -> bool:
    stripped = line.strip()
    if not stripped:
        return True
    if stripped.startswith("#") or _FENCE.match(line) or _PROMPT.match(line) or _PYTEST_OUTPUT.match(line):
        return True
    if _TRANSCRIPT_LINE.match(line):
        return True
    if _is_statement(stripped):
        return True
    # Inside a session or a fence the lines between prompts are output: values, reprs, words.
    # Three plain words in a row is a sentence, not output: `which should be` ends the session.
    words = [w for w in stripped.split() if re.fullmatch(r"[A-Za-z]+[,.]?", w)]
    return session and len(words) <= 2


def is_reproduction(criterion: str) -> bool:
    """Is this stated criterion *only* code, interpreter output or comments copied from the report?

    Every non-blank line must be code-like, so one sentence of prose makes it a requirement.
    """
    text = criterion.strip()
    if not text:
        return False
    if _parses_as_code(text):
        return True
    lines = text.splitlines()
    session = any(_PROMPT.match(line) or _FENCE.match(line) for line in lines)
    inside = False
    saw_code = False
    for line in lines:
        if _FENCE.match(line):
            inside = not inside
            saw_code = True
            continue
        if inside:
            saw_code = saw_code or bool(line.strip())
            continue
        if not _is_code_line(line, session=session):
            return False
        saw_code = saw_code or bool(line.strip())
    return saw_code


def partition_reproduction(criteria: Iterable[str]) -> tuple[list[str], list[str]]:
    """Split stated criteria into ``(requirements, reproduction)``, keeping each list's order.

    A criterion goes to the reproduction side only when :func:`is_reproduction` says every line of
    it is code, output or a comment. Pure: the same list in, the same split out.
    """
    requirements: list[str] = []
    reproduction: list[str] = []
    for item in criteria:
        (reproduction if is_reproduction(item) else requirements).append(item)
    return requirements, reproduction


# A traceback frame: `File "/app/x/cycle_data.py", line 62, in handle`.
_FRAME = re.compile(r'^[ \t]*File "([^"\n]+)", line \d+(?:, in ([A-Za-z_<>][A-Za-z0-9_<>]*))?')
_ERROR_LINE_START = re.compile(rf"^[ \t]*{_ERROR_LINE}")
_EXAMPLE_MARKER = re.compile(r"(?<![A-Za-z])(?:e\.g\.?|eg\b\.?|for example\b|such as\b)", re.IGNORECASE)
# The clause a marker governs ends at a closing bracket, a comma, a semicolon, a line end or a full stop.
_CLAUSE_END = re.compile(r"[)\],;\n]|\.(?:\s|$)")
# Quote marks, not the backtick: a criterion writes its *claims* in backticks (`GhostTotals.recompute`).
_ANY_QUOTE = "'\"\u2018\u2019\u201c\u201d"
# A markdown bullet: `- GhostTotals.recompute` parses as a unary minus, but it is a list item.
_BULLET = re.compile(r"^[-*+][ \t]")
_QUOTED_NAME = re.compile(rf"[{_ANY_QUOTE}]({_IDENT}(?:\.{_IDENT})*)[{_ANY_QUOTE}]")


def _sql_statement(lines: list[str], start: int) -> tuple[str, int]:
    """The statement opening at ``lines[start]``: through the line its brackets balance on, and never past
    a blank line or a fence, so a truncated `IN (1, 2, 3` does not take the rest of the ticket with it."""
    depth, end = 0, start
    for index in range(start, len(lines)):
        if index > start and (not lines[index].strip() or _FENCE.match(lines[index])):
            break
        end = index
        depth += lines[index].count("(") - lines[index].count(")")
        if depth <= 0:
            break
    return "\n".join(lines[start : end + 1]), end


def _example_statement(stripped: str) -> bool:
    """A statement of example code, not a label (`Component: GhostTotals`) or a bullet that happens to parse.

    `Name: anything` with no value parses as a bare annotation; in a ticket it is a label or a sentence
    (`Note: GhostTotals is broken`), so it is refused here and only here (``is_reproduction`` keeps its rule).
    """
    if _BULLET.match(stripped):
        return False
    try:
        body = ast.parse(stripped).body
    except (SyntaxError, ValueError):
        body = []
    if len(body) == 1 and isinstance(body[0], ast.AnnAssign) and body[0].value is None:
        return False
    return _is_statement(stripped)


def _frame_names(path: str, function: str | None) -> set[str]:
    """A traceback frame's file stem and function (`cycle_data`, `handle`); not its directories, which
    name packages (`django`, `db`) that a criterion's real claims hang off."""
    stem = re.split(r"[\\/]", path)[-1].rsplit(".", 1)[0]
    return {name for name in (stem, function) if name and _IDENT_RE.fullmatch(name)}


def reporter_example_names(text: str) -> frozenset[str]:
    """Names the ticket's example *code* uses: the reporter's, though nothing defines them (B204).

    Read from: a line that parses as a statement, in a fence or not (:func:`_parses_as_code` refuses a
    bare name, constant or comparison, so `GhostTotals is broken` is prose; a label such as
    `Component: GhostTotals` and a bullet are refused too); the code after a prompt (`>>>`, `In [n]:`,
    `$ `, and `...` inside a session); an upper-case SQL statement, not past a blank line; and a
    traceback frame's file stem and function. Not read: prose, a markdown heading, a bullet list, a link,
    where a false premise is stated; nor program output (D13, D14): a session's output, an error line, a
    fence's log, which can name the repository's own symbols (`failed to import GhostTotals`).

    The binder matches these names exactly. B94's first-segment rule (`custom_coord.prop`) is for names
    the ticket *defines*; a used name such as `OrderTotals` must not cover `OrderTotals.ghost_recompute`.
    """
    names: set[str] = set()
    lines = text.splitlines()
    skip_to = -1
    session = False  # the lines after a prompt are its output, up to a blank line or a fence
    for i, line in enumerate(lines):
        if i <= skip_to:
            continue
        stripped = line.strip()
        if not stripped or _FENCE.match(line):
            session = False
            continue
        frame = _FRAME.match(line)
        if frame:
            names.update(_frame_names(frame.group(1), frame.group(2)))
            continue
        prompt = _PROMPT.match(line)
        if prompt:
            continuation = stripped.startswith("...")
            if not stripped.startswith("Out[") and (session or not continuation):
                names.update(_IDENT_RE.findall(line[prompt.end() :]))
            session = session or not continuation
            continue
        if session or _ERROR_LINE_START.match(line):
            continue  # program output, not the reporter's code (D14)
        sql = _SQL.match(line)
        if sql and sql.group(0).strip().isupper() and not line[sql.end() :].lstrip().startswith(":"):
            statement, skip_to = _sql_statement(lines, i)
            names.update(_IDENT_RE.findall(statement))
            continue
        if _example_statement(stripped):
            names.update(_IDENT_RE.findall(stripped))
    return frozenset(names)


def example_quoted_names(criterion: str) -> frozenset[str]:
    """Names quoted, in any quote mark, in the clause after "e.g.", "for example" or "such as" (B204).

    `the fully qualified field name (e.g. “my_table”.”my_field”)` illustrates a shape; the names in it
    are placeholders, not claims. A quote before the marker, or after "like", is not read.
    """
    names: set[str] = set()
    for marker in _EXAMPLE_MARKER.finditer(criterion):
        rest = criterion[marker.end() :]
        end = _CLAUSE_END.search(rest)
        for quoted in _QUOTED_NAME.findall(rest[: end.start()] if end else rest):
            names.add(quoted)
            names.update(_IDENT_RE.findall(quoted))
    return frozenset(names)


def _is_data_path(name: str) -> bool:
    """A path to a file whose suffix is neither source nor documentation (`build/gettext/x.pot`)."""
    if "/" not in name:
        return False
    last = name.split("::", 1)[0].rsplit("/", 1)[-1]
    suffix = "." + last.rsplit(".", 1)[-1].lower() if "." in last else ""
    return bool(suffix) and suffix not in _SOURCE_SUFFIXES


def classify_name(name: str, reporter_defined: frozenset[str] = frozenset()) -> Origin:
    """Where an unresolved name comes from. ``unclassified`` is the one that can still park a run."""
    root = name.split(".")[0]
    if name in _BUILTINS or root in _BUILTINS:
        return "builtin"
    if _is_data_path(name):
        return "path"
    if "/" not in name and root in sys.stdlib_module_names:
        return "stdlib"
    if name in reporter_defined or root in reporter_defined:
        return "reporter"
    return "unclassified"
