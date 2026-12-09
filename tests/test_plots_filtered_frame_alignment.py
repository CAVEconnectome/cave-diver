"""Post-filter column attachment must key on the *filtered* frame.

`_build_plot_frame` hoists `root_ids_int` once, before cell filters run, so
that ~30 downstream column expressions don't each re-cast `df["root_id"]`.
The filter then rebinds `df` to a shorter frame. If the hoisted cast isn't
re-derived at that point, every later attachment carries one entry per
*unfiltered* row: `_attach_lookup_columns` assigns a plain list, so pandas
rejects it with "Length of values (N) does not match length of index (M)"
and the request 422s. That was a 100% failure rate for any plot with a cell
filter applied — the two tests here pin both halves of the contract.
"""

from __future__ import annotations

import pandas as pd
import pytest

from cave_data_viewer.api.services.cell_filters import (
    CellFilter,
    apply_cell_filters,
)
from cave_data_viewer.api.services.plots import _attach_lookup_columns


def _frame(n: int) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "root_id": [1000 + i for i in range(n)],
            "tbl.cell_type": ["L5IT" if i % 4 == 0 else "PV" for i in range(n)],
        }
    )


def test_attach_after_filter_uses_keys_from_the_filtered_frame():
    """The bug, reproduced at the seam: keys derived pre-filter, attached post."""
    df = _frame(40)
    stale_keys = df["root_id"].astype("int64")  # hoisted BEFORE filtering

    filtered = apply_cell_filters(
        df, [CellFilter(table="tbl", column="cell_type", op="eq", value="L5IT")]
    )
    assert len(filtered) == 10
    assert len(stale_keys) == 40

    lookup = {1000 + i: {"depth": float(i)} for i in range(40)}

    # Stale keys -> one value per unfiltered row -> pandas length mismatch.
    with pytest.raises(ValueError, match="Length of values"):
        _attach_lookup_columns(filtered, stale_keys, lookup, keep={"depth"})

    # Re-derived keys -> aligns, and carries the right values through.
    fresh_keys = filtered["root_id"].astype("int64")
    _attach_lookup_columns(filtered, fresh_keys, lookup, keep={"depth"})
    assert filtered["depth"].tolist() == [float(i) for i in range(0, 40, 4)]


def test_filter_result_accepts_new_columns_without_chained_assignment():
    """The filtered frame is a copy, so attaching columns writes through."""
    df = _frame(20)
    filtered = apply_cell_filters(
        df, [CellFilter(table="tbl", column="cell_type", op="eq", value="L5IT")]
    )
    assert filtered._is_copy is None

    filtered["extra"] = 1
    assert "extra" in filtered.columns
    assert "extra" not in df.columns  # caller's frame untouched


# --- Structural guard on the production call site -------------------------
#
# The two tests above pin the *mechanism* at the seam; neither would fail if
# `resolve_plot` stopped re-deriving its keys, because they build the stale
# series by hand. This guard reads the real source, in the same spirit as
# `test_revalidation_closure_binding.py`: the hoist is a deliberate
# optimization (one int64 cast instead of ~30), so the re-derive after the
# filter is the invariant that makes the hoist safe, and it must not be
# dropped by a future refactor.

_FILTER_CALL = "apply_cell_filters"
_KEYS = "root_ids_int"


def _resolve_plot_source() -> list[str]:
    import inspect

    from cave_data_viewer.api.services import plots

    return inspect.getsource(plots.resolve_plot).splitlines()


def test_keys_are_rederived_between_the_filter_and_its_first_use():
    lines = _resolve_plot_source()

    filtered_at = [i for i, ln in enumerate(lines) if f"= {_FILTER_CALL}(" in ln]
    assert len(filtered_at) == 1, (
        f"expected exactly one `df = {_FILTER_CALL}(...)` in resolve_plot; "
        f"found {len(filtered_at)}. If the filter moved, move this guard too."
    )
    filter_line = filtered_at[0]

    rederived = [
        i
        for i, ln in enumerate(lines)
        if i > filter_line and ln.strip().startswith(f"{_KEYS} =")
    ]
    assert rederived, (
        f"`{_KEYS}` is hoisted from the pre-filter frame but never re-derived "
        f"after `{_FILTER_CALL}` rebinds `df` to a shorter frame. Every "
        f"attachment below keys on it, and `_attach_lookup_columns` assigns "
        f"one list entry per key — so a stale cast makes pandas reject the "
        f"assignment and every filtered plot request 422s."
    )

    first_use = [
        i
        for i, ln in enumerate(lines)
        if i > filter_line
        and _KEYS in ln
        # Comments explaining the invariant mention the name too; only real
        # code counts as a use.
        and not ln.strip().startswith("#")
        and not ln.strip().startswith(f"{_KEYS} =")
    ]
    assert first_use, f"no post-filter use of `{_KEYS}` found — guard is stale."
    assert rederived[0] < first_use[0], (
        f"`{_KEYS}` is re-derived at offset {rederived[0]} but first used at "
        f"{first_use[0]}; the re-derive must precede every post-filter use."
    )
