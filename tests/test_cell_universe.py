"""The cell-id universe as columnar `IntKeyLookup` maps.

`CellUniverse` used to be three Python dicts built row by row from the
lookup view (and bulk-copied into the per-root reverse cache). It is now
three sorted-int64-key maps. The oracle tests below keep a VERBATIM copy
of the old dict-building loop and of the old L2 encoder/decoder, and
assert the new code gives identical answers — values, Python types,
iteration order, ambiguity handling and failure modes — for every public
lookup function, plus byte-identical L2 payloads.
"""

from __future__ import annotations

import gc
import io
import math
import tracemalloc
import zipfile
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from cave_data_viewer.api.services import cell_id as cell_id_mod
from cave_data_viewer.api.services.cell_id import (
    CellUniverse,
    cell_ids_to_positions,
    cell_ids_to_root_ids,
    root_ids_to_cell_ids,
)
from cave_data_viewer.api.services.columnar_lookup import IntKeyLookup, RowIndex
from cave_data_viewer.api.services.datastack_config import DatastackConfig
from cave_data_viewer.api.services.l2_codec import get_codec
from cave_data_viewer.api.services.swr import estimate_nbytes, memory_budget

FIXTURE = Path(__file__).parent / "fixtures" / "cache" / "v2" / "cell_id_universe"


# ---------------------------------------------------------------------------
# Oracle: the OLD `_fetch_universe` body, verbatim (minus the CAVE query and
# the bulk copy into `_root_to_cell`).
# ---------------------------------------------------------------------------


def old_build_universe(df: pd.DataFrame, cell_id_column: str):
    cell_to_root: dict[int, int | None] = {}
    root_counts: dict[int, int] = {}
    if not df.empty:
        for cid, rid in zip(
            df[cell_id_column].astype("int64"), df["pt_root_id"].astype("int64")
        ):
            cid_i = int(cid)
            rid_i = int(rid)
            cell_to_root[cid_i] = rid_i if rid_i != 0 else None
            if rid_i != 0:
                root_counts[rid_i] = root_counts.get(rid_i, 0) + 1

    root_to_cell: dict[int, int | None] = {}
    if not df.empty:
        for cid, rid in zip(
            df[cell_id_column].astype("int64"), df["pt_root_id"].astype("int64")
        ):
            rid_i = int(rid)
            if rid_i == 0:
                continue
            if root_counts[rid_i] == 1:
                root_to_cell[rid_i] = int(cid)
            else:
                root_to_cell[rid_i] = None

    cell_to_pos: dict[int, tuple[float, float, float] | None] = {}
    if not df.empty and "pt_position" in df.columns:
        for cid, pos in zip(df[cell_id_column].astype("int64"), df["pt_position"]):
            cid_i = int(cid)
            if pos is None or not hasattr(pos, "__len__") or len(pos) < 3:
                cell_to_pos[cid_i] = None
                continue
            try:
                cell_to_pos[cid_i] = (float(pos[0]), float(pos[1]), float(pos[2]))
            except (TypeError, ValueError):
                cell_to_pos[cid_i] = None
    return cell_to_root, root_to_cell, cell_to_pos


# ---------------------------------------------------------------------------
# Oracle: the OLD dict-based L2 shape converters, verbatim.
# ---------------------------------------------------------------------------


def old_int_map_table(mapping, key, val):
    keys = [int(k) for k in mapping]
    values = [None if v is None else int(v) for v in mapping.values()]
    return pa.Table.from_arrays(
        [pa.array(keys, type=pa.int64()), pa.array(values, type=pa.int64())],
        names=[key, val],
    )


def old_table_to_int_map(table, key, val):
    keys = table.column(key).to_pylist()
    values = table.column(val).to_pylist()
    return {int(k): (None if v is None else int(v)) for k, v in zip(keys, values)}


def old_positions_table(mapping):
    keys, has_pos, xs, ys, zs = [], [], [], [], []
    for cell_id, pos in mapping.items():
        keys.append(int(cell_id))
        if pos is None:
            has_pos.append(False)
            xs.append(None)
            ys.append(None)
            zs.append(None)
            continue
        has_pos.append(True)
        xs.append(float(pos[0]))
        ys.append(float(pos[1]))
        zs.append(float(pos[2]))
    return pa.Table.from_arrays(
        [
            pa.array(keys, type=pa.int64()),
            pa.array(has_pos, type=pa.bool_()),
            pa.array(xs, type=pa.float64()),
            pa.array(ys, type=pa.float64()),
            pa.array(zs, type=pa.float64()),
        ],
        names=["cell_id", "has_pos", "pos_x", "pos_y", "pos_z"],
    )


def old_table_to_positions(table):
    cols = {
        c: table.column(c).to_pylist()
        for c in ("cell_id", "has_pos", "pos_x", "pos_y", "pos_z")
    }
    out = {}
    for i, cell_id in enumerate(cols["cell_id"]):
        if not cols["has_pos"][i]:
            out[int(cell_id)] = None
            continue
        out[int(cell_id)] = (
            float(cols["pos_x"][i]),
            float(cols["pos_y"][i]),
            float(cols["pos_z"][i]),
        )
    return out


def old_encode(c2r, r2c, c2p, fetched_at: float) -> bytes:
    """The old `CellUniverseCodec.encode`, inlined over the codec's own
    (unchanged) parquet / zip helpers."""
    from cave_data_viewer.api.services import l2_codec as lc

    return lc._zip_bytes(
        {
            "meta.json": lc._dumps(
                {"format": "cell_universe/1", "fetched_at": float(fetched_at)}
            ),
            "cell_to_root.parquet": lc._table_to_bytes(
                old_int_map_table(c2r, "cell_id", "root_id"), fetched_at=None
            ),
            "root_to_cell.parquet": lc._table_to_bytes(
                old_int_map_table(r2c, "root_id", "cell_id"), fetched_at=None
            ),
            "cell_to_pos.parquet": lc._table_to_bytes(
                old_positions_table(c2p), fetched_at=None
            ),
        }
    )


def old_decode(data: bytes):
    with zipfile.ZipFile(io.BytesIO(data)) as zf:

        def table(name):
            return pq.read_table(pa.BufferReader(zf.read(name)))

        return (
            old_table_to_int_map(table("cell_to_root.parquet"), "cell_id", "root_id"),
            old_table_to_int_map(table("root_to_cell.parquet"), "root_id", "cell_id"),
            old_table_to_positions(table("cell_to_pos.parquet")),
        )


# ---------------------------------------------------------------------------
# Frames
# ---------------------------------------------------------------------------


def _pos(*xyz):
    return np.asarray(xyz, dtype=np.float64)


FRAMES: dict[str, tuple[pd.DataFrame, str]] = {
    "basic": (
        pd.DataFrame(
            {
                "id": [10, 20, 30],
                "pt_root_id": [100, 200, 300],
                "pt_position": [_pos(1, 2, 3), _pos(4, 5, 6), _pos(7, 8, 9)],
            }
        ),
        "id",
    ),
    "duplicates_both_directions": (
        pd.DataFrame(
            {
                # 20 appears twice (different roots); 40 twice (same root);
                # root 500 on two cells; root 0 on two cells; cell 60's later
                # row rolls its root to 0 (last write wins -> None).
                "id": [20, 10, 20, 40, 40, 50, 51, 70, 71, 60, 60],
                "pt_root_id": [201, 100, 202, 400, 400, 500, 500, 0, 0, 600, 0],
                "pt_position": [
                    _pos(1, 1, 1),
                    [2, 2, 2],
                    (3.5, 3.5, 3.5),
                    None,
                    _pos(4, 4, 4),
                    [1.0, 2.0],  # too short
                    "abc",  # has __len__, float() fails
                    float("nan"),  # no __len__
                    [1, 2, 3, 4],  # longer: first three kept
                    _pos(np.nan, 1, 2),
                    ["7", "8", "9"],  # float("7") works
                ],
            }
        ),
        "id",
    ),
    "no_position_column": (
        pd.DataFrame({"id": [3, 1, 2, 1], "pt_root_id": [30, 10, 20, 11]}),
        "id",
    ),
    "custom_column_big_roots": (
        pd.DataFrame(
            {
                "nucleus_id": np.array([5, 7, 9], dtype=np.int64),
                "id": [-1, -1, -1],
                "pt_root_id": np.array(
                    [864691135885917808, 864691136000000001, 864691135885917808],
                    dtype=np.uint64,
                ),
                "pt_position": [_pos(1, 2, 3)] * 3,
            }
        ),
        "nucleus_id",
    ),
    "nullable_dtypes_no_na": (
        pd.DataFrame(
            {
                "id": pd.array([1, 2, 3], dtype="Int64"),
                "pt_root_id": pd.array([0, 864691135885917808, 7], dtype="Int64"),
                "pt_position": [[1, 2, 3], None, [4, 5, 6]],
            }
        ),
        "id",
    ),
    "object_dtype_ids": (
        pd.DataFrame(
            {
                "id": pd.Series([1, 2, 2], dtype=object),
                "pt_root_id": pd.Series([9, 9, 8], dtype=object),
                "pt_position": [[1, 2, 3], [4, 5, 6], [7, 8, 9]],
            }
        ),
        "id",
    ),
    "float_columns_no_nan": (
        pd.DataFrame({"id": [1.0, 2.0], "pt_root_id": [10.0, 0.0]}),
        "id",
    ),
    "negative_ids": (
        pd.DataFrame({"id": [-5, 5], "pt_root_id": [-7, 7]}),
        "id",
    ),
    "all_positions_list": (
        pd.DataFrame(
            {
                "id": [1, 2],
                "pt_root_id": [10, 20],
                "pt_position": [[1, 2, 3], [4, 5, 6]],
            }
        ),
        "id",
    ),
    "empty_with_columns": (
        pd.DataFrame({"id": [], "pt_root_id": [], "pt_position": []}),
        "id",
    ),
    "empty_without_columns": (pd.DataFrame(), "id"),
}

RAISING_FRAMES: dict[str, pd.DataFrame] = {
    "nullable_id_with_na": pd.DataFrame(
        {"id": pd.array([1, None], dtype="Int64"), "pt_root_id": [10, 20]}
    ),
    "nullable_root_with_na": pd.DataFrame(
        {"id": [1, 2], "pt_root_id": pd.array([10, None], dtype="Int64")}
    ),
    "float_root_nan": pd.DataFrame({"id": [1, 2], "pt_root_id": [10.0, np.nan]}),
    "missing_root_column": pd.DataFrame({"id": [1, 2]}),
}


def _same(a: Any, b: Any) -> bool:
    """Equality with NaN == NaN and exact Python types."""
    if type(a) is not type(b):
        return False
    if isinstance(a, tuple):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    if isinstance(a, float) and math.isnan(a):
        return math.isnan(b)
    return a == b


def _assert_map_equal(new: IntKeyLookup, old: dict) -> None:
    assert len(new) == len(old)
    assert list(new) == list(old)  # iteration order
    new_items = list(new.items())
    assert [k for k, _ in new_items] == list(old)
    for (k, v), (ok, ov) in zip(new_items, old.items()):
        assert type(k) is int and k == ok
        assert _same(v, ov), (k, v, ov)
    for k, ov in old.items():
        assert k in new
        assert _same(new[k], ov)
        assert _same(new.get(k), ov)
    probes = list(old) + [123456789, -1, 0, 2**63 - 1]
    expected = [old.get(k, "MISSING") for k in probes]
    got = new.get_many(probes, default="MISSING")
    assert all(_same(g, e) for g, e in zip(got, expected)), (got, expected)


# ---------------------------------------------------------------------------
# Construction oracle
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(FRAMES))
def test_universe_matches_old_dicts(name):
    df, col = FRAMES[name]
    old_c2r, old_r2c, old_c2p = old_build_universe(df, col)
    new = CellUniverse.from_frame(df, col)
    _assert_map_equal(new.cell_to_root, old_c2r)
    _assert_map_equal(new.root_to_cell, old_r2c)
    _assert_map_equal(new.cell_to_pos, old_c2p)


@pytest.mark.parametrize("name", sorted(RAISING_FRAMES))
def test_universe_fails_exactly_as_before(name):
    df = RAISING_FRAMES[name]
    with pytest.raises(Exception) as old_exc:
        old_build_universe(df, "id")
    with pytest.raises(type(old_exc.value)):
        CellUniverse.from_frame(df, "id")


def test_positions_fast_path_and_row_rule_agree():
    """The vectorized position parse is only a shortcut for the per-row
    rule: on frames where it applies, results equal the slow path."""
    df = pd.DataFrame(
        {
            "id": range(4),
            "pt_root_id": range(1, 5),
            "pt_position": [[1, 2, 3], _pos(4, 5, 6), (7, 8, 9), ["1", "2", "3"]],
        }
    )
    _assert_map_equal(
        CellUniverse.from_frame(df, "id").cell_to_pos, old_build_universe(df, "id")[2]
    )


def test_dict_constructed_universe_equals_frame_built_one():
    df, col = FRAMES["duplicates_both_directions"]
    old = old_build_universe(df, col)
    from_dicts = CellUniverse(
        cell_to_root=old[0], root_to_cell=old[1], cell_to_pos=old[2]
    )
    for attr, ref in zip(("cell_to_root", "root_to_cell", "cell_to_pos"), old):
        _assert_map_equal(getattr(from_dicts, attr), ref)


def test_row_index_is_dict_assignment():
    keys = np.array([5, 3, 5, 1, 3, 5], dtype=np.int64)
    idx = RowIndex(keys)
    assert idx.uniq.tolist() == [1, 3, 5]
    assert idx.last.tolist() == [3, 4, 5]
    assert idx.counts.tolist() == [1, 2, 3]
    assert idx.uniq[idx.order].tolist() == list(dict.fromkeys(keys.tolist()))


def test_get_many_handles_odd_keys_like_a_dict():
    lookup = IntKeyLookup.from_mapping({1: 10, 2: None, 2**62: 7})
    keys = [1, 2, 3, True, 2.0, 2.5, "1", 2**80, -(2**80), np.int64(1), 2**62]
    ref = {1: 10, 2: None, 2**62: 7}
    assert lookup.get_many(keys, default="X") == [ref.get(k, "X") for k in keys]
    assert lookup.get_many([]) == []
    assert lookup.get_many(np.array([2**62], dtype=np.uint64)) == [7]


# ---------------------------------------------------------------------------
# Public lookup functions, end to end through a fake CAVE client
# ---------------------------------------------------------------------------


class _Factory:
    def __init__(self, df):
        self._df = df

    def query(self, **_kw):
        return self._df

    def live_query(self, _ts, **_kw):
        return self._df


class _Resource:
    def __init__(self, build):
        self._build = build

    def __getitem__(self, name):
        return lambda **filters: _Factory(self._build(name, filters))


class _Client:
    def __init__(self, view_df, calls):
        def views(name, filters):
            calls.append(("view", filters))
            return view_df

        def tables(name, filters):
            calls.append(("table", filters))
            return pd.DataFrame({"pt_root_id": [], "id": []})

        self.materialize = type(
            "M", (), {"views": _Resource(views), "tables": _Resource(tables)}
        )()


@pytest.fixture(autouse=True)
def _clean():
    cell_id_mod.clear_caches()
    yield
    cell_id_mod.clear_caches()


def _cfg(col):
    return DatastackConfig.model_validate(
        {
            "cell_id_lookup": {"kind": "view", "name": "nuc", "cell_id_column": col},
            "root_id_lookup_main_table": "nucleus_main",
        }
    )


@pytest.mark.parametrize("name", sorted(FRAMES))
def test_public_functions_match_old_dicts(name):
    df, col = FRAMES[name]
    old_c2r, old_r2c, old_c2p = old_build_universe(df, col)
    calls: list = []
    client = _Client(df, calls)
    kw = {"client": client, "cfg": _cfg(col), "mat_version": 7, "datastack": "ds"}

    cells = list(old_c2r) + [987654321]
    fwd = cell_ids_to_root_ids(cell_ids=cells, **kw)
    assert list(fwd) == list(dict.fromkeys(cells))
    for cid in cells:
        assert _same(fwd[cid], old_c2r.get(cid))

    pos = cell_ids_to_positions(cell_ids=cells, **kw)
    for cid in cells:
        assert _same(pos[cid], old_c2p.get(cid))

    # Reverse: roots in the universe are answered from it (no CAVE call);
    # the old code answered them from the bulk-copied per-root cache.
    roots = [r for r in old_r2c if r != 0]
    calls.clear()
    if roots:
        rev = root_ids_to_cell_ids(root_ids=roots, **kw)
        assert calls == []
        assert rev == {r: old_r2c[r] for r in roots}
    # A root outside the universe still goes to the main table -> None.
    rev = root_ids_to_cell_ids(root_ids=[13579], **kw)
    assert rev == {13579: None}
    assert calls == [("table", {"pt_root_id": [13579]})]


def test_universe_load_does_not_bulk_copy_into_root_to_cell():
    df, col = FRAMES["duplicates_both_directions"]
    client = _Client(df, [])
    kw = {"client": client, "cfg": _cfg(col), "mat_version": 7, "datastack": "ds"}
    cell_ids_to_root_ids(cell_ids=[10], **kw)
    assert len(cell_id_mod._root_to_cell) == 0
    # A reverse hit promotes only the roots asked about.
    assert root_ids_to_cell_ids(root_ids=[100, 500], **kw) == {100: 10, 500: None}
    assert set(cell_id_mod._root_to_cell) == {("ds", 100), ("ds", 500)}


def test_universe_wins_over_soma_table_for_reverse(monkeypatch):
    """Precedence: per-root cache, then the universe, then a cached soma
    table — the order the bulk copy used to give a freshly fetched
    universe."""
    df = pd.DataFrame({"id": [1], "pt_root_id": [100]})
    soma = {100: None, 200: 2}
    monkeypatch.setattr(
        cell_id_mod,
        "_soma_root_to_cell",
        lambda ds, roots: {r: soma[r] for r in roots if r in soma},
    )
    kw = {
        "client": _Client(df, []),
        "cfg": _cfg("id"),
        "mat_version": 7,
        "datastack": "ds",
    }
    cell_ids_to_root_ids(cell_ids=[1], **kw)
    assert root_ids_to_cell_ids(root_ids=[100, 200], **kw) == {100: 1, 200: 2}


# ---------------------------------------------------------------------------
# Memory
# ---------------------------------------------------------------------------


def synthetic_universe_frame(n: int, seed: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    cids = rng.permutation(np.arange(1, n + 1, dtype=np.int64) * 7)
    roots = 864691135000000000 + rng.integers(0, 10 * n, n)
    roots[rng.random(n) < 0.02] = 0  # rolled-over roots
    dup = rng.random(n) < 0.01  # ~1% roots shared by two cells
    roots[dup] = np.roll(roots, 1)[dup]
    pos = rng.random((n, 3)) * 1000
    return pd.DataFrame({"id": cids, "pt_root_id": roots, "pt_position": list(pos)})


def _retained(build):
    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.take_snapshot()
        obj = build()
        gc.collect()
        after = tracemalloc.take_snapshot()
    finally:
        tracemalloc.stop()
    return obj, sum(s.size_diff for s in after.compare_to(before, "filename"))


def test_memory_estimate_tracks_the_real_retained_size():
    df = synthetic_universe_frame(50_000)
    obj, retained = _retained(lambda: CellUniverse.from_frame(df, "id"))
    est = estimate_nbytes(obj)
    assert obj.nbytes <= est <= obj.nbytes + 1024  # + the object header
    assert est >= 0.75 * retained, (est, retained)
    assert est <= 2.0 * retained + 64_000, (est, retained)


def test_columnar_universe_is_far_smaller_than_the_dicts():
    df = synthetic_universe_frame(50_000)
    _old, old_bytes = _retained(lambda: old_build_universe(df, "id"))
    _new, new_bytes = _retained(lambda: CellUniverse.from_frame(df, "id"))
    assert new_bytes * 5 < old_bytes, (new_bytes, old_bytes)


def test_module_fallback_universe_cache_is_inside_the_memory_budget():
    df = synthetic_universe_frame(5_000)
    assert cell_id_mod._universe_mat in set(memory_budget._snapshot())
    kw = {
        "client": _Client(df, []),
        "cfg": _cfg("id"),
        "mat_version": 7,
        "datastack": "ds",
    }
    cell_ids_to_root_ids(cell_ids=[7], **kw)
    universe = next(iter(cell_id_mod._universe_mat._cache.values()))[0]
    assert cell_id_mod._universe_mat.stats()["bytes"] == estimate_nbytes(universe)


# ---------------------------------------------------------------------------
# L2 codec
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(FRAMES))
def test_codec_bytes_identical_to_the_old_dict_encoder(name):
    df, col = FRAMES[name]
    old = old_build_universe(df, col)
    new = CellUniverse.from_frame(df, col)
    codec = get_codec("cell_id_universe")
    data = codec.encode(new, 12.5)
    assert data == old_encode(*old, 12.5)
    # And it round-trips: decode, re-encode, same bytes; same answers.
    decoded, ts = codec.decode(data)
    assert ts == 12.5
    assert codec.encode(decoded, 12.5) == data
    for attr, ref in zip(("cell_to_root", "root_to_cell", "cell_to_pos"), old):
        _assert_map_equal(getattr(decoded, attr), ref)


def test_codec_large_universe_bytes_identical():
    df = synthetic_universe_frame(20_000)
    old = old_build_universe(df, "id")
    new = CellUniverse.from_frame(df, "id")
    assert get_codec("cell_id_universe").encode(new, 1.0) == old_encode(*old, 1.0)


def test_committed_v2_fixture_decodes_to_what_the_old_decoder_read():
    data = (FIXTURE / "sample.zip").read_bytes()
    decoded, _ts = get_codec("cell_id_universe").decode(data)
    for attr, ref in zip(
        ("cell_to_root", "root_to_cell", "cell_to_pos"), old_decode(data)
    ):
        _assert_map_equal(getattr(decoded, attr), ref)
    # Re-encoding what was read reproduces the committed bytes.
    assert get_codec("cell_id_universe").encode(decoded, _ts) == data
