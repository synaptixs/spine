"""B204 (SSPN-446): a name from the reporter's example code is not a claim about the repository.

B94 let the whole ticket speak for a name only when the ticket *defines* it. Real reports show their
example by *using* names: a keyword argument (`filter(product_id="")`), an attribute their own class
reads (`self.random_attr`), a table in the SQL they quote, a frame in their traceback. Those runs
parked as false premises although every name came from the reporter's example. The ticket and
criterion strings below are the real stored ones from those runs.

What must not change matters as much, and is most of this file: the new rule reads only example
*material* (code lines, a fence, SQL, error lines, traceback frames), never prose, a markdown
heading, a bullet list or a link (D7, D11). A criterion that claims a symbol the example does not
show still parks, and so does one naming a symbol shown only in prose. The rule is asked of
unresolved names only, so the set of parks can only shrink.
"""

from __future__ import annotations

import pytest

from orchestrator.pkg import FactStore
from orchestrator.pkg import criteria_binding as cb
from orchestrator.pkg.criteria_binding import CriterionBinding, bind_criteria
from orchestrator.pkg.facts import FactBatch, Node, NodeKind, Provenance

# ---- the real tickets and criteria ------------------------------------------------------------

DJANGO_13964_TICKET = (
    "Given a model with a foreign key relation to another model that has a non-auto CharField "
    "as its primary key:\n"
    "class Product(models.Model):\n"
    "\tsku = models.CharField(primary_key=True, max_length=50)\n"
    "class Order(models.Model):\n"
    "\tproduct = models.ForeignKey(Product, on_delete=models.CASCADE)\n"
    "If the relation is initialized on the parent with an empty instance that does not yet "
    "specify its primary key, "
    'and the primary key is subsequently defined, the parent does not "see" the primary key\'s change:\n'
    "with transaction.atomic():\n"
    "\torder = Order()\n"
    "\torder.product = Product()\n"
    '\torder.product.sku = "foo"\n'
    "\torder.product.save()\n"
    "\torder.save()\n"
    '\tassert Order.objects.filter(product_id="").exists() # Succeeds, but shouldn\'t\n'
    "\tassert Order.objects.filter(product=order.product).exists() # Fails\n"
)
DJANGO_13964 = "Instead of product_id being populated with product.sku, it is set to emptystring."

DJANGO_11299 = (
    "Django is incorrectly including the fully qualified field name(e.g. “my_table”.”my_field”) "
    "in part of the check constraint."
)

ASTROPY_14096_TICKET = (
    "I'm trying to subclass `SkyCoord`, and add some custom properties.\n\n"
    "```python\n"
    "import astropy.coordinates as coord\n\n\n"
    "class custom_coord(coord.SkyCoord):\n"
    "    @property\n"
    "    def prop(self):\n"
    "        return self.random_attr\n\n\n"
    "c = custom_coord('00h42m30s', '+41d12m00s', frame='icrs')\n"
    "c.prop\n"
    "```\n"
)
ASTROPY_14096 = (
    "the error message is misleading because it says `prop` doesn't exist, "
    "where it should say `random_attr` doesn't exist."
)

DJANGO_11087_TICKET = (
    "Run the daily cycle_data Django management command against the dev instance's DB:\n"
    "Traceback (most recent call last):\n"
    ' File "/app/treeherder/model/management/commands/cycle_data.py", line 62, in handle \n'
    "\toptions['sleep_time']) \n"
    ' File "/app/treeherder/model/models.py", line 461, in cycle_data \n'
    "\tself.filter(guid__in=jobs_chunk).delete() \n"
    "SELECT text_log_error.id, text_log_error.step_id, text_log_error.line, text_log_error.line_number "
    "FROM text_log_error WHERE text_log_error.step_id IN (544935727); args=(544935727,)\n"
)
DJANGO_11087_A = (
    "the UnicodeDecodeError is occurring for a field (text_log_error.line) that is not actually needed for "
    "the .delete() (it's not a primary key etc), so Django shouldn't be fetching that field regardless when "
    "making the text_log_error SELECT query"
)
DJANGO_11087_B = "That the cycle_data management command succeeds, like it did under Python 2."

# Names listed in prose: the reporter's own demo project, but shown only as a bullet list, never in
# example code. Prose never counts (D7), so this keeps parking (D12).
SPHINX_9461_TICKET = (
    "```bash\n"
    "git clone https://github.com/randolf-scholz/sphinx_demo\n"
    "cd sphinx_demo/docs\n"
    "make html\n"
    "```\n\n"
    "The following methods were erroneously not documented:\n\n"
    "- `MetaClass.metaclass_class_property`\n"
    "- `BaseClass.baseclass_class_property`\n"
)
SPHINX_9461 = (
    "The following methods were erroneously not documented:\n\n"
    "- `MetaClass.metaclass_class_property`\n"
    "- `BaseClass.baseclass_class_property`"
)


# The criterion copies the program's console output from the ticket's fence. Output is the program
# talking, not the reporter's example, so it is not read (D13) and this keeps parking.
SPHINX_9711_TICKET = (
    'results in a failure due to a "not new enough" version:\n'
    "```\n"
    "Running Sphinx v4.1.2\n"
    "loading translations [en]... done\n"
    "making output directory... done\n\n"
    "Sphinx version error:\n"
    "This project needs the extension sphinx_gallery.gen_gallery at least in version 0.6.0 and therefore "
    "cannot be built with the loaded version (0.10.0).\n"
    "```\n"
)
SPHINX_9711 = (
    "This project needs the extension sphinx_gallery.gen_gallery at least in version 0.6.0 and therefore "
    "cannot be built with the loaded version (0.10.0)."
)


# Ticket text that is not example material: each names `GhostTotals`, and none may make it the
# reporter's. The review of #726 found the second half of this list.
NOT_MATERIAL = [
    pytest.param("The GhostTotals class was removed last year, which broke the report.", id="prose"),
    pytest.param("# GhostTotals\n\nThe report is broken.", id="markdown-heading"),
    pytest.param("The class affected is:\nGhostTotals\nand it fails.", id="lone-name-line"),
    pytest.param("- `GhostTotals.recompute`\n- `GhostTotals.render`", id="bullet-list"),
    pytest.param("- GhostTotals.recompute\n- GhostTotals.render", id="bullet-list-unquoted"),
    pytest.param("See https://docs.example.test/api/GhostTotals.html for the API.", id="url"),
    pytest.param(
        "```\nWARNING: autodoc: failed to import GhostTotals from report\n```", id="fenced-log-output"
    ),
    pytest.param("Select the GhostTotals report from the menu, then save.", id="sql-word-in-prose"),
    pytest.param("SELECT id FROM orders;\nThe GhostTotals table is wrong.", id="prose-after-sql"),
    pytest.param(
        "SELECT id FROM orders WHERE id IN (1, 2, 3\n\nThe GhostTotals table is wrong.", id="unbalanced-sql"
    ),
    pytest.param("UPDATE: GhostTotals was removed upstream, see the release notes.", id="update-edit-note"),
    pytest.param("ValueError: GhostTotals failed to load", id="unquoted-name-in-error-line"),
    pytest.param("ValueError: cannot load 'GhostTotals'", id="quoted-name-in-error-line"),
    pytest.param(">>> report.run()\nOut[2]: GhostTotals(total=3)", id="session-output"),
    pytest.param(">>> report.run()\nGhostTotals(total=3)", id="session-output-unprefixed"),
    pytest.param("... and then GhostTotals breaks the report.", id="ellipsis-prose"),
    pytest.param("Component: GhostTotals", id="label-line"),
    pytest.param("Note: GhostTotals is broken", id="label-sentence"),
    pytest.param("AssertionError: total = GhostTotals.compute()", id="error-line-shaped-like-code"),
]


def _store() -> FactStore:
    batch = FactBatch()
    for nid, kind, name, file, line in (
        ("py:report", NodeKind.MODULE, "report.py", "report.py", 1),
        ("py:report.compute_totals", NodeKind.FUNCTION, "compute_totals", "report.py", 10),
        ("py:report.OrderTotals", NodeKind.TYPE, "OrderTotals", "report.py", 30),
    ):
        batch.add_node(
            Node(id=nid, kind=kind, name=name, language="python", provenance=Provenance(file, line))
        )
    return FactStore(batch)


def _row(text: str, ticket: str = "") -> CriterionBinding:
    return bind_criteria({"acceptance_criteria": [text]}, store=_store(), ticket_text=ticket).rows[0]


def _example_names(text: str) -> frozenset[str]:
    from orchestrator.pkg.repro_material import reporter_example_names

    return reporter_example_names(text)


def _quoted_examples(text: str) -> frozenset[str]:
    from orchestrator.pkg.repro_material import example_quoted_names

    return example_quoted_names(text)


# ---- the false parks, at the binder: each criterion now binds as no-claim ----------------------


@pytest.mark.parametrize(
    ("text", "ticket"),
    [
        pytest.param(DJANGO_13964, DJANGO_13964_TICKET, id="django-13964-keyword-argument"),
        pytest.param(DJANGO_11299, "", id="django-11299-quoted-after-eg"),
        pytest.param(ASTROPY_14096, ASTROPY_14096_TICKET, id="astropy-14096-attribute-in-fence"),
        pytest.param(DJANGO_11087_A, DJANGO_11087_TICKET, id="django-11087-sql"),
        pytest.param(DJANGO_11087_B, DJANGO_11087_TICKET, id="django-11087-traceback-frame"),
    ],
)
def test_a_name_from_the_reporters_example_no_longer_parks(text: str, ticket: str) -> None:
    if ticket:  # the ticket's example is what shows it: the criterion alone still parks
        assert _row(text).status == "unbound"
    row = _row(text, ticket)
    assert row.status == "no-claim", row
    assert "reporter" in row.reason


# ---- what the example material holds -----------------------------------------------------------


@pytest.mark.parametrize(
    ("ticket", "expected"),
    [
        (DJANGO_13964_TICKET, {"product_id", "Order", "Product", "sku", "atomic"}),
        (ASTROPY_14096_TICKET, {"random_attr", "custom_coord", "prop", "coord"}),
        (
            DJANGO_11087_TICKET,
            {"text_log_error", "step_id", "line_number", "cycle_data", "handle", "jobs_chunk", "models"},
        ),
    ],
)
def test_the_example_material_holds_the_names_it_uses(ticket: str, expected: set[str]) -> None:
    assert expected <= _example_names(ticket)


def test_code_after_a_session_and_a_blank_line_is_read_again() -> None:
    """A session's output ends at a blank line: the example code after it is the reporter's again."""
    names = _example_names(">>> report.run()\n3\n\nwidget = make_widget(size=2)")
    assert {"make_widget", "size"} <= names


def test_a_traceback_frame_gives_its_file_stem_and_function_only() -> None:
    """Not the directories: a frame in `django/db/models/query.py` must not make `django` the reporter's."""
    names = _example_names(' File "/x/site-packages/django/db/models/query.py", line 619, in delete')
    assert {"query", "delete"} <= names
    assert not {"django", "db", "site", "packages"} & names


@pytest.mark.parametrize("ticket", NOT_MATERIAL)
def test_prose_headings_lists_and_links_are_not_example_material(ticket: str) -> None:
    assert "GhostTotals" not in _example_names(ticket)


# ---- the quoted name after "e.g." ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("criterion", "expected"),
    [
        (DJANGO_11299, {"my_table", "my_field"}),
        ("the column is dropped (for example 'legacy_col')", {"legacy_col"}),
        ("names such as “tmp_name” are rejected", {"tmp_name"}),
        ("the alias, eg ‘short_alias’, is lost", {"short_alias"}),
    ],
)
def test_a_quoted_name_after_an_example_marker_is_illustrative(criterion: str, expected: set[str]) -> None:
    assert expected <= _quoted_examples(criterion)


@pytest.mark.parametrize(
    "criterion",
    [
        pytest.param("the total is wrong, like “ghost_total”", id="like-is-not-a-marker"),
        pytest.param("“ghost_total” is wrong (e.g. on save)", id="quote-before-the-marker"),
        pytest.param(
            "names are lost (e.g. on save); the “ghost_total” column too", id="quote-after-the-clause"
        ),
        pytest.param(
            "names are lost, e.g. on save, and “ghost_total” is never called", id="comma-ends-the-clause"
        ),
        pytest.param("For example, `ghost_total` must run on save", id="backtick-is-a-claim"),
        pytest.param("names such as `ghost_total` are rejected", id="backtick-without-a-comma"),
        pytest.param("no such assertion covers “ghost_total”", id="such-as-needs-a-word-boundary"),
    ],
)
def test_only_a_quote_after_the_marker_is_illustrative(criterion: str) -> None:
    assert "ghost_total" not in _quoted_examples(criterion)


# ---- false premises still park ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("criterion", "ticket"),
    [
        pytest.param(
            "`OrderTotals.ghost_recompute` is called on save", "x = OrderTotals()", id="member-of-used-class"
        ),
        pytest.param(
            "`django.db.models.query.ghost_delete` skips the collector",
            ' File "/x/site-packages/django/db/models/query.py", line 619, in delete',
            id="member-of-a-frame-path",
        ),
        pytest.param(
            "`report.ghost_helper` is called", "print(report.compute_totals(o))", id="member-of-used-module"
        ),
        pytest.param(
            "`models.ghost_field` is dropped", "from django.db import models", id="member-of-imported-name"
        ),
    ],
)
def test_a_name_the_example_uses_covers_only_itself(criterion: str, ticket: str) -> None:
    """A used name is matched exactly; B94's first-segment rule is for names the ticket *defines*."""
    row = _row(criterion, ticket)
    assert row.status == "unbound", row


def test_a_backticked_claim_after_an_example_marker_still_parks() -> None:
    row = _row("For example, `GhostTotals.recompute` must run on save")
    assert row.status == "unbound"


def test_a_claim_the_example_does_not_show_still_parks() -> None:
    """The example calls `ghost_helper`; the criterion claims `GhostTotals`, which nothing shows."""
    row = _row("`GhostTotals` is recalculated on save", "result = ghost_helper(x=1)\nprint(result)")
    assert row.status == "unbound" and row.claims == ("GhostTotals",)


@pytest.mark.parametrize("ticket", NOT_MATERIAL)
def test_a_claim_named_only_outside_example_material_still_parks(ticket: str) -> None:
    row = _row("`GhostTotals` returns the wrong sum", ticket)
    assert row.status == "unbound" and row.claims == ("GhostTotals",)


def test_a_bullet_list_of_names_still_parks() -> None:
    """D12: names the reporter lists in prose, though from their own demo, are not example code."""
    row = _row(SPHINX_9461, SPHINX_9461_TICKET)
    assert row.status == "unbound"


def test_console_output_copied_from_a_fence_still_parks() -> None:
    """D13: a fence's console output is the program talking; only its code is the reporter's example."""
    row = _row(SPHINX_9711, SPHINX_9711_TICKET)
    assert row.status == "unbound"


def test_code_inside_a_fence_is_still_read() -> None:
    assert {"custom_coord", "random_attr"} <= _example_names(ASTROPY_14096_TICKET)


def test_a_claim_beside_an_illustrative_quote_still_parks() -> None:
    row = _row("`GhostTotals` drops the qualifier (e.g. “my_table”)")
    assert row.status == "unbound" and row.claims == ("GhostTotals",)


def test_a_repository_symbol_in_the_example_still_binds() -> None:
    row = _row("compute_totals returns the wrong total", "total = compute_totals(order, rounding=True)")
    assert row.status == "bound"


# ---- the rule only ever removes parks -------------------------------------------------------------


def test_the_example_rule_can_only_remove_parks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Old behaviour is both new readers answering nothing. Against that, every criterion bound before
    is bound now with the same anchors, and no criterion is unbound now that was not unbound before."""
    cases = [
        (DJANGO_13964, DJANGO_13964_TICKET),
        (DJANGO_11299, ""),
        (ASTROPY_14096, ASTROPY_14096_TICKET),
        (DJANGO_11087_A, DJANGO_11087_TICKET),
        (DJANGO_11087_B, DJANGO_11087_TICKET),
        (SPHINX_9461, SPHINX_9461_TICKET),
        (SPHINX_9711, SPHINX_9711_TICKET),
        ("`GhostTotals` is recalculated on save", "result = ghost_helper(x=1)"),
        ("compute_totals returns the wrong total", "total = compute_totals(order, rounding=True)"),
        ("`OrderTotals` is recalculated on save", "x = OrderTotals()"),
        ("the report should be readable", DJANGO_13964_TICKET),
    ]

    def bind_all() -> list[CriterionBinding]:
        return [_row(text, ticket) for text, ticket in cases]

    new = bind_all()
    with monkeypatch.context() as old_rule:
        old_rule.setattr(cb, "reporter_example_names", lambda text: frozenset())
        old_rule.setattr(cb, "example_quoted_names", lambda text: frozenset())
        old = bind_all()
    for before, after in zip(old, new, strict=True):
        if before.status == "bound":
            assert after == before
        if after.status == "unbound":
            assert before.status == "unbound"
    assert any(b.status == "unbound" and a.status != "unbound" for b, a in zip(old, new, strict=True)), (
        "the rule changed nothing"
    )
