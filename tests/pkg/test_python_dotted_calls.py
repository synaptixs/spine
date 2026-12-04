"""A call through a dotted module path lands on the function it names (B223, SSPN-477).

``import app.stock`` binds the name ``app``, so ``app.stock.reserve()`` is a call whose receiver,
``app.stock``, is itself an attribute. The Python front-end bound an attribute call only when its
receiver was a bare name, and dropped this one as an "ambiguous chain": no CALLS edge in any
package, and the site surfaced only as an untraced hint (B62). The alias form,
``import app.stock as m; m.reserve()``, always worked, and emits the very id this one now does.

The rule is exact and refuse-only. The receiver must be, word for word, a module the file brought
in with ``import a.b`` (or a parent package of one, which that import also sets), and the root name
must still mean the package. A deeper chain, a root rebound by another import or by the
function itself, and ``a.b.f()`` after only ``import a`` stay unbound.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from orchestrator.pkg import EdgeKind, RepoCodeExtractor

PKG = {"app/__init__.py": "", "app/stock.py": "def reserve():\n    return 1\n"}


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def _calls_from(tmp_path: Path, files: dict[str, str], caller: str) -> dict[str, bool]:
    """``{target: grounded}`` for every CALLS edge out of ``caller``."""
    _write(tmp_path, files)
    batch = RepoCodeExtractor().extract(tmp_path)
    grounded = {n.id: not n.external for n in batch.nodes}
    return {
        e.dst: grounded.get(e.dst, False) for e in batch.edges if e.kind is EdgeKind.CALLS and e.src == caller
    }


def _caller(imp: str, body: str) -> str:
    return f"{imp}\ndef checkout():\n    return {body}\n"


# ---- the shapes that had no edge -------------------------------------------------------------

BOUND = {
    "a submodule of a package": (
        {**PKG, "app/orders.py": _caller("import app.stock", "app.stock.reserve()")},
        "py:app.orders.checkout",
        "py:app.stock.reserve",
    ),
    "three levels deep": (
        {
            "a/__init__.py": "",
            "a/b/__init__.py": "",
            "a/b/c.py": "def f():\n    return 1\n",
            "main.py": _caller("import a.b.c", "a.b.c.f()"),
        },
        "py:main.checkout",
        "py:a.b.c.f",
    ),
    "a parent package the import also binds": (
        {
            "a/__init__.py": "",
            "a/b/__init__.py": "def g():\n    return 1\n",
            "a/b/c.py": "",
            "main.py": _caller("import a.b.c", "a.b.g()"),
        },
        "py:main.checkout",
        "py:a.b.g",
    ),
    "the import inside the function": (
        {**PKG, "app/orders.py": "def checkout():\n    import app.stock\n    return app.stock.reserve()\n"},
        "py:app.orders.checkout",
        "py:app.stock.reserve",
    ),
    # `as m` changes the name bound, not what is imported: `app.stock` is set on the package all
    # the same, and `import app` binds `app` to it (B223 D7).
    "an aliased import beside the package import": (
        {**PKG, "app/orders.py": _caller("import app\nimport app.stock as m", "app.stock.reserve()")},
        "py:app.orders.checkout",
        "py:app.stock.reserve",
    ),
    "a class constructed through the path": (
        {
            "app/__init__.py": "",
            "app/stock.py": "class Store:\n    pass\n",
            "app/orders.py": _caller("import app.stock", "app.stock.Store()"),
        },
        "py:app.orders.checkout",
        "py:app.stock.Store",
    ),
    "a re-export in the module the path names": (
        {
            **PKG,
            "app/api.py": "from .stock import reserve\n",
            "app/orders.py": _caller("import app.api", "app.api.reserve()"),
        },
        "py:app.orders.checkout",
        "py:app.stock.reserve",
    ),
    "a namespace src/ (B210's retry grounds it)": (
        {
            "src/stock.py": "def reserve():\n    return 1\n",
            "src/orders.py": _caller("import src.stock", "src.stock.reserve()"),
        },
        "py:orders.checkout",
        "py:stock.reserve",
    ),
    "a namespace src/, one package down": (
        {
            "src/app/__init__.py": "",
            "src/app/stock.py": "def reserve():\n    return 1\n",
            "src/orders.py": _caller("import src.app.stock", "src.app.stock.reserve()"),
        },
        "py:orders.checkout",
        "py:app.stock.reserve",
    ),
    "a package src/": (
        {
            "src/__init__.py": "",
            "src/stock.py": "def reserve():\n    return 1\n",
            "src/orders.py": _caller("import src.stock", "src.stock.reserve()"),
        },
        "py:src.orders.checkout",
        "py:src.stock.reserve",
    ),
}


@pytest.mark.parametrize("files, caller, target", BOUND.values(), ids=BOUND.keys())
def test_a_call_through_an_imported_module_path_lands_on_the_symbol(
    tmp_path: Path, files: dict[str, str], caller: str, target: str
) -> None:
    calls = _calls_from(tmp_path, files, caller)
    assert calls.get(target) is True, calls  # an edge, to the grounded symbol


def test_a_bound_call_is_no_longer_reported_as_untraced(tmp_path: Path) -> None:
    # B62's side list names calls the graph could not bind. Once the edge exists, listing the same
    # site there too would show one call as a caller and as an untraced hint at once.
    _write(tmp_path, {**PKG, "app/orders.py": _caller("import app.stock", "app.stock.reserve()")})
    extractor = RepoCodeExtractor()
    batch = extractor.extract(tmp_path)
    assert ("py:app.orders.checkout", "py:app.stock.reserve") in {
        (e.src, e.dst) for e in batch.edges if e.kind is EdgeKind.CALLS
    }
    assert [c for c in extractor.unbound_member_calls if c.member == "reserve"] == []


def test_an_external_module_path_gets_the_same_edge_its_alias_would(tmp_path: Path) -> None:
    # Parity with `import os; os.getcwd()`, which already emits an external `py:os.getcwd`.
    calls = _calls_from(
        tmp_path,
        {**PKG, "app/orders.py": _caller("import os.path", "os.path.join('a')")},
        "py:app.orders.checkout",
    )
    assert calls == {"py:os.path.join": False}


# ---- what must stay unbound --------------------------------------------------------------------

UNBOUND = {
    # `import app` alone does not make `app.stock` an attribute: only an import of it does,
    # somewhere a single file cannot see.
    "only the package imported": {**PKG, "app/orders.py": _caller("import app", "app.stock.reserve()")},
    # `m` is bound, `app` is not: this line is a NameError at run time. The module set has
    # `app.stock`, so the root guard alone refuses it.
    "only an alias imported": {
        **PKG,
        "app/orders.py": _caller("import app.stock as m", "app.stock.reserve()"),
    },
    # The receiver is `app.stock.Store`, not a module: the alias form refuses `m.Store.create()` too.
    "a deeper chain": {
        "app/__init__.py": "",
        "app/stock.py": "class Store:\n    @classmethod\n    def create(cls):\n        return cls()\n",
        "app/orders.py": _caller("import app.stock", "app.stock.Store.create()"),
    },
    # The parameter is the function's own `app`, whatever the module imported.
    "a root the function binds as a parameter": {
        **PKG,
        "app/orders.py": "import app.stock\ndef checkout(app):\n    return app.stock.reserve()\n",
    },
    "a root the function assigns": {
        **PKG,
        "app/orders.py": (
            "import app.stock\ndef checkout():\n    app = object()\n    return app.stock.reserve()\n"
        ),
    },
    # The later import rebinds `app` to another object, so `app.stock` is that object's attribute.
    "a root rebound by a later import": {
        **PKG,
        "lib.py": "app = None\n",
        "app/orders.py": (
            "import app.stock\nfrom lib import app\ndef checkout():\n    return app.stock.reserve()\n"
        ),
    },
}


@pytest.mark.parametrize("files", UNBOUND.values(), ids=UNBOUND.keys())
def test_a_path_that_is_not_an_imported_module_stays_unbound(tmp_path: Path, files: dict[str, str]) -> None:
    calls = _calls_from(tmp_path, files, "py:app.orders.checkout")
    assert not {t for t in calls if t.startswith("py:app.stock.")}, calls


def test_the_package_call_after_a_submodule_import_is_unchanged(tmp_path: Path) -> None:
    # `import app.stock; app.run()` is the package's own `run` (test_python_reexport holds the
    # re-export side). The dotted rule must not reach a one-segment receiver.
    calls = _calls_from(
        tmp_path,
        {
            "app/__init__.py": "def run():\n    return 0\n",
            "app/stock.py": "def run():\n    return 1\n",
            "client.py": _caller("import app.stock", "app.run()"),
        },
        "py:client.checkout",
    )
    assert calls == {"py:app.run": True}
