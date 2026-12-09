"""`services/cell_filters.py` must stay importable on its own.

The module was split out of `services/plots.py` so the table-rows path
could reuse the `<table>.<col>:<op>:<val>` grammar without inheriting
plots' module-top `plotly.graph_objects` and `services.neuron` imports.
That decoupling is only real if nothing creeps back in, and a normal
`from ...services.cell_filters import ...` can't detect a regression:
importing anything under `cave_data_viewer.api` executes
`api/__init__.py`, which wires the whole app and pulls plotly in anyway.

So these tests check the module's *own* import edges — by AST, and by
loading the file outside its package.
"""

from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path

import pandas as pd

_MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / "cave_data_viewer"
    / "api"
    / "services"
    / "cell_filters.py"
)

# stdlib + the two third-party libs the grammar genuinely needs.
_ALLOWED_ROOTS = {"typing", "pandas", "pydantic", "logging", "re", "__future__"}


def _import_roots() -> set[str]:
    tree = ast.parse(_MODULE_PATH.read_text())
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative -> an intra-package edge
                roots.add("." * node.level + (node.module or ""))
            elif node.module:
                roots.add(node.module.split(".")[0])
    return roots


def test_no_intra_package_imports():
    """No relative imports: the module must not depend on its siblings.

    A relative import here would reintroduce the coupling the split
    removed — `services/plots.py` reaches `plotly` and `services/neuron`,
    and the table-rows path must reach neither.
    """
    relative = {r for r in _import_roots() if r.startswith(".")}
    assert relative == set(), (
        f"cell_filters.py grew intra-package imports {sorted(relative)}. "
        "Keep it standalone, or move the dependent logic to its caller."
    )


def test_import_roots_stay_minimal():
    unexpected = _import_roots() - _ALLOWED_ROOTS
    assert unexpected == set(), (
        f"cell_filters.py grew unexpected imports {sorted(unexpected)}. "
        f"Allowed: {sorted(_ALLOWED_ROOTS)}."
    )


def test_loads_and_runs_outside_its_package():
    """Exec the file with no `cave_data_viewer` package context at all."""
    saved = {m: sys.modules[m] for m in list(sys.modules) if m.startswith("cave_data_viewer")}
    for name in saved:
        del sys.modules[name]
    try:
        spec = importlib.util.spec_from_file_location("_standalone_cell_filters", _MODULE_PATH)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)

        # Compare before/after rather than testing absolute absence: by the
        # time the full suite reaches this test, plotly is already resident
        # from the plots tests. What matters is that *this exec* pulls in
        # nothing new.
        before = set(sys.modules)
        spec.loader.exec_module(module)  # must not raise
        newly_loaded = set(sys.modules) - before

        assert not any(m.startswith("cave_data_viewer") for m in newly_loaded), (
            f"exec pulled in app modules: "
            f"{sorted(m for m in newly_loaded if m.startswith('cave_data_viewer'))}"
        )
        assert not any(m.split(".")[0] == "plotly" for m in newly_loaded), (
            f"exec pulled in plotly: "
            f"{sorted(m for m in newly_loaded if m.split('.')[0] == 'plotly')}"
        )

        # And it actually works in that bare state. `nonnull` is the op the
        # SQL-side grammar can't express, which is why this module exists.
        frame = pd.DataFrame({"tbl.status": ["clean", None, "extended"]})
        filters = module.parse_cell_filters("tbl.status:nonnull")
        assert len(module.apply_cell_filters(frame, filters)) == 2
    finally:
        sys.modules.update(saved)
