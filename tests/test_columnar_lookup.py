"""The columnar decoration caches must be indistinguishable from the dicts
they replaced.

Whole CAVE tables used to be cached as one Python dict per row (~430
bytes a row). They are now immutable columnar objects
(`services/columnar_lookup.py`) that implement `Mapping` with the old
semantics. Every reader — the served-record merge, the poll digests, the
table browser, the explorer join, the L2 codec — depended on the exact
records the old code built, including value *types* (they go through
JSON and through `_row_digest`'s `repr`).

So the core tests here are oracles: the old dict-building code is kept,
verbatim, in this file, and the new objects are compared against it by
`repr` — which, unlike `==`, distinguishes `1` / `1.0` / `True`, key
order, and iteration order, and treats `NaT` as equal to itself.

Pure unit tests: no CAVE, no network, no GCS.
"""

from __future__ import annotations

import gc
import time
import tracemalloc
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pytest

from cave_data_viewer.api.services import l2_codec
from cave_data_viewer.api.services.columnar_lookup import (
    DecorationTable,
    OverlayLookup,
    SomaLookup,
    UnambiguousView,
    lookup_columns,
    lookup_contains,
    lookup_records,
    lookup_values,
    soma_cell_ids,
)
from cave_data_viewer.api.services.decoration import (
    _build_snapshot,
    _decoration_df_to_lookup,
    _soma_df_to_lookup,
    ambiguous_roots,
    unambiguous_rows,
)
from cave_data_viewer.api.services.swr import estimate_nbytes

FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "cache"


# ---------------------------------------------------------------------------
# The OLD code, verbatim (modulo names). Do not "fix" these: they are the
# specification the new objects are held to.
# ---------------------------------------------------------------------------


def old_decoration_df_to_lookup(df) -> dict[int, list[dict]]:
    if df.empty:
        return {}
    root_col = (
        "pt_root_id"
        if "pt_root_id" in df.columns
        else next((c for c in df.columns if c.endswith("_root_id")), None)
    )
    if root_col is None:
        return {}
    skip_exact = {
        root_col,
        "id",
        "created",
        "valid",
        "id_ref",
        "created_ref",
        "valid_ref",
        "target_id",
        "deleted",
    }
    skip_suffixes = (
        "_position_x",
        "_position_y",
        "_position_z",
        "_supervoxel_id",
        "_root_id",
    )
    keep_cols = [
        c
        for c in df.columns
        if c not in skip_exact and not any(c.endswith(s) for s in skip_suffixes)
    ]
    valid_root = df[root_col].notna() & (df[root_col] != 0)
    df = df[valid_root]
    if df.empty:
        return {}
    roots = df[root_col].tolist()
    records = df[keep_cols].to_dict(orient="records")
    out: dict[int, list[dict]] = {}
    NA = pd.NA
    for rid, rec in zip(roots, records):
        cleaned: dict = {}
        for k, v in rec.items():
            if v is None or v is NA:
                continue
            if isinstance(v, float) and v != v:
                continue
            cleaned[k] = v
        if cleaned:
            out.setdefault(int(rid), []).append(cleaned)
    return out


def old_unambiguous_rows(snapshot):
    return {rid: rows[0] for rid, rows in snapshot.items() if len(rows) == 1}


def old_ambiguous_roots(snapshot):
    return sorted(rid for rid, rows in snapshot.items() if len(rows) > 1)


def old_snapshot_columns(rows) -> tuple[str, ...]:
    seen: dict[str, None] = {}
    for record in rows.values():
        for key in record:
            if key != "pt_position":
                seen.setdefault(key, None)
    return tuple(seen)


def old_soma_df_to_lookup(df, soma_root_id_column: str) -> dict[int, dict]:
    if df.empty:
        return {}
    df = df[df[soma_root_id_column] != 0]
    if df.empty:
        return {}
    counts = df.groupby(soma_root_id_column).size()
    out: dict[int, dict] = {
        int(rid): {"num_soma": int(count)} for rid, count in counts.items()
    }
    is_unique = ~df.duplicated(subset=soma_root_id_column, keep=False)
    singles = df[is_unique]
    if singles.empty:
        return out
    pos_cols = ["pt_position_x", "pt_position_y", "pt_position_z"]
    has_pos = all(c in singles.columns for c in pos_cols)
    select_cols = [soma_root_id_column, "id"] + (pos_cols if has_pos else [])
    records = singles[select_cols].to_dict(orient="records")
    NA = pd.NA
    for rec in records:
        rid = int(rec[soma_root_id_column])
        out[rid]["cell_id"] = str(int(rec["id"]))
        if has_pos:
            xs = (rec["pt_position_x"], rec["pt_position_y"], rec["pt_position_z"])
            ok = True
            for v in xs:
                if v is None or v is NA or (isinstance(v, float) and v != v):
                    ok = False
                    break
            if ok:
                out[rid]["pt_position"] = [float(xs[0]), float(xs[1]), float(xs[2])]
    return out


def old_table_to_multi_records(table: pa.Table, key_name="root_id"):
    import json

    meta = table.schema.metadata or {}
    json_columns = set(json.loads((meta.get(b"cdv_json_columns") or b"[]").decode()))
    out: dict[int, list[dict]] = {}
    for row in table.to_pylist():
        key = row.get(key_name)
        record: dict = {}
        for column, value in row.items():
            if column == key_name or value is None:
                continue
            record[column] = json.loads(value) if column in json_columns else value
        out.setdefault(int(key), []).append(record)
    return out


def old_table_to_records(table: pa.Table, key_name="root_id"):
    import json

    meta = table.schema.metadata or {}
    json_columns = set(json.loads((meta.get(b"cdv_json_columns") or b"[]").decode()))
    out: dict[int, dict] = {}
    for row in table.to_pylist():
        key = row.get(key_name)
        record: dict = {}
        for column, value in row.items():
            if column == key_name or value is None:
                continue
            record[column] = json.loads(value) if column in json_columns else value
        out[int(key)] = record
    return out


def same(new, old) -> None:
    """Equal including types, key order and iteration order."""
    assert repr(dict(new.items())) == repr(old)
    assert list(new) == list(old)
    assert len(new) == len(old)


# ---------------------------------------------------------------------------
# Frames
# ---------------------------------------------------------------------------

R = 864691135000000000  # realistic root ids, past 2**53


def _ts(s):
    return pd.Timestamp(s)


DECORATION_FRAMES = {
    "duplicated_roots": pd.DataFrame(
        {
            "id": [1, 2, 3, 4, 5],
            "pt_root_id": [R + 2, R + 1, R + 2, R + 3, R + 2],
            "cell_type": ["a", "b", "c", "d", "e"],
            "pt_position_x": [1, 2, 3, 4, 5],
            "pt_supervoxel_id": [9, 9, 9, 9, 9],
        }
    ),
    "zero_and_na_roots": pd.DataFrame(
        {
            "pt_root_id": pd.array([R + 1, 0, None, R + 2, 0], dtype="Int64"),
            "status": ["ok", "zero", "na", "ok2", "zero2"],
        }
    ),
    "float_roots_with_nan": pd.DataFrame(
        {
            "pt_root_id": [1.0e15, np.nan, 2.0e15, 0.0],
            "v": [1, 2, 3, 4],
        }
    ),
    "missing_cells": pd.DataFrame(
        {
            "pt_root_id": [R + 1, R + 2, R + 3, R + 4, R + 5],
            "s": ["x", None, np.nan, pd.NA, "y"],
            "f": [1.5, np.nan, 2.0, np.nan, np.nan],
            "o": [None, None, None, None, None],
        }
    ),
    "nullable_dtypes": pd.DataFrame(
        {
            "pt_root_id": [R + 1, R + 2, R + 3, R + 4],
            "i": pd.array([1, None, 3, None], dtype="Int64"),
            "f32": pd.array([0.1, None, 2.5, None], dtype="Float32"),
            "b": pd.array([True, None, False, None], dtype="boolean"),
            "s": pd.array(["p", None, "q", None], dtype="string"),
            "u8": np.array([1, 2, 3, 4], dtype="uint8"),
            "plain_bool": [True, False, True, False],
            "plain_f32": np.array([0.1, np.nan, 3.0, 4.0], dtype="float32"),
        }
    ),
    "object_columns": pd.DataFrame(
        {
            "pt_root_id": [R + 1, R + 2, R + 3, R + 4, R + 5],
            "mixed": ["a", 1, 2.5, True, None],
            "lists": pd.Series([[1, 2], None, [3], (4, 5), {"k": 1}], dtype=object),
            "np_scalars": pd.Series(
                [
                    np.int64(3),
                    np.float32(np.nan),
                    np.float64(2.5),
                    np.bool_(True),
                    None,
                ],
                dtype=object,
            ),
            "str_with_nat": pd.Series(["a", pd.NaT, "b", None, "c"], dtype=object),
            "strs": pd.Series(["s1", "s2", "s1", None, "s3"], dtype=object),
        }
    ),
    "datetime_columns": pd.DataFrame(
        {
            "pt_root_id": [R + 1, R + 2, R + 3],
            "created": [_ts("2020-01-01")] * 3,  # skipped by name
            "checked_at": [_ts("2021-02-03 04:05:06"), pd.NaT, _ts("2022-01-01")],
            "tz": pd.to_datetime(["2021-01-01", None, "2021-01-03"]).tz_localize("UTC"),
            "dt": pd.to_timedelta([1, None, 3], unit="s"),
        }
    ),
    "datetimes_without_nat": pd.DataFrame(
        {
            "pt_root_id": [R + 1, R + 2, R + 1],
            "checked_at": [
                _ts("2021-02-03 04:05:06"),
                _ts("2022-01-01"),
                _ts("2023-01-01"),
            ],
            "tz": pd.to_datetime(
                ["2021-01-01", "2021-01-02", "2021-01-03"]
            ).tz_localize("UTC"),
        }
    ),
    "view_like": pd.DataFrame(
        {
            "id": [1, 2, 3],
            "post_pt_root_id": [R + 7, R + 8, R + 7],
            "pre_pt_root_id": [R + 1, R + 1, R + 1],
            "cell_type_ref": ["x", "y", "z"],
            "id_ref": [10, 11, 12],
            "target_id": [5, 6, 7],
            "valid_ref": [True, True, True],
            "deleted": [None, None, None],
        }
    ),
    "all_rows_empty": pd.DataFrame({"pt_root_id": [R + 1, R + 2], "s": [None, np.nan]}),
    "only_skipped_columns": pd.DataFrame(
        {"pt_root_id": [R + 1], "id": [5], "valid": [True]}
    ),
    "empty": pd.DataFrame({"pt_root_id": pd.Series([], dtype="int64"), "s": []}),
    "no_root_column": pd.DataFrame({"id": [1, 2], "cell_type": ["a", "b"]}),
    "ragged_first_seen": pd.DataFrame(
        {
            "pt_root_id": [R + 5, R + 1, R + 3, R + 1],
            "a": [None, 1.0, 2.0, 3.0],
            "b": ["x", "y", None, "z"],
            "c": [None, None, True, None],
        }
    ),
}


@pytest.mark.parametrize("name", sorted(DECORATION_FRAMES))
def test_decoration_table_matches_the_old_dicts(name):
    df = DECORATION_FRAMES[name]
    old = old_decoration_df_to_lookup(df.copy())
    new = _decoration_df_to_lookup(df.copy())
    assert isinstance(new, DecorationTable)
    same(new, old)
    if not any(
        pd.isna(v) is True for recs in old.values() for r in recs for v in r.values()
    ):
        assert new == old  # Mapping equality, where NaT does not interfere
    for rid in list(old)[:5]:
        assert repr(new[rid]) == repr(old[rid])
        assert repr(new.get(rid)) == repr(old.get(rid))
        assert rid in new
    assert new.get(12345) is None and 12345 not in new
    assert repr(
        new.records_for(list(old) + [12345, list(old)[0] if old else 1])
    ) == repr({k: old[k] for k in old})
    assert ambiguous_roots(new) == old_ambiguous_roots(old)


@pytest.mark.parametrize("name", sorted(DECORATION_FRAMES))
def test_unambiguous_view_matches_the_old_projection(name):
    df = DECORATION_FRAMES[name]
    old = old_unambiguous_rows(old_decoration_df_to_lookup(df.copy()))
    view = unambiguous_rows(_decoration_df_to_lookup(df.copy()))
    assert isinstance(view, UnambiguousView)
    same(view, old)
    assert lookup_columns(view) == old_snapshot_columns(old)
    wanted = list(old) + [42]
    assert repr(lookup_records(view, wanted)) == repr(old)
    for column in set(lookup_columns(view)) | {"not_a_column"}:
        roots = [None, 42, *old]
        expected = [
            None if r is None else (old.get(r) or {}).get(column) for r in roots
        ]
        assert repr(lookup_values(view, roots, column)) == repr(expected)


def test_view_columns_excluding_matches_a_dict_walk():
    df = DECORATION_FRAMES["ragged_first_seen"]
    old = old_unambiguous_rows(old_decoration_df_to_lookup(df))
    view = unambiguous_rows(_decoration_df_to_lookup(df))
    for drop in ([], [R + 3], [R + 5], [R + 3, R + 5]):
        rest = {k: v for k, v in old.items() if k not in drop}
        assert view.columns_excluding(drop) == old_snapshot_columns(rest)


def test_projections_still_accept_plain_dicts():
    snap = {5: [{"s": "a"}, {"s": "b"}], 10: [{"s": "a"}], 20: [{}, {}]}
    assert unambiguous_rows(snap) == {10: {"s": "a"}}
    assert ambiguous_roots(snap) == [5, 20]
    assert lookup_records({1: {"a": 1}}, [1, 2]) == {1: {"a": 1}}
    assert lookup_values({1: {"a": 1}}, [1, None, 2], "a") == [1, None, None]
    assert lookup_columns({1: {"a": 1}, 2: {"b": 2, "a": 3}}) == ("a", "b")
    assert lookup_contains({1: {}}, [1, 2]) == {1: True, 2: False}


def test_build_snapshot_is_the_same_for_a_table_and_its_dict():
    df = DECORATION_FRAMES["duplicated_roots"]
    new = _build_snapshot(
        "t", _decoration_df_to_lookup(df), status="fresh", fetched_at=1.0
    )
    old_raw = old_decoration_df_to_lookup(df)
    old = _build_snapshot("t", old_raw, status="fresh", fetched_at=1.0)
    assert repr(dict(new.rows.items())) == repr(old.rows)
    assert new.columns == old.columns
    assert new.ambiguous == old.ambiguous == frozenset({R + 2})


def test_mapping_keys_behave_like_int_dict_keys():
    table = _decoration_df_to_lookup(
        pd.DataFrame({"pt_root_id": [5, 6, 6], "v": ["a", "b", "c"]})
    )
    view = table.unambiguous()
    for m, d in (
        (
            table,
            old_decoration_df_to_lookup(
                pd.DataFrame({"pt_root_id": [5, 6, 6], "v": ["a", "b", "c"]})
            ),
        ),
        (view, {5: {"v": "a"}}),
    ):
        for key in (5, np.int64(5), 5.0, "5", None, 5.5, 2**70, -1):
            assert (key in m) == (key in d), key
            assert repr(m.get(key)) == repr(d.get(key)), key


def test_ambiguity_counts_rows_after_empty_records_are_dropped():
    """A root whose second row has no surviving value is NOT ambiguous —
    the old code never added the empty record."""
    df = pd.DataFrame({"pt_root_id": [7, 7], "v": ["kept", None]})
    table = _decoration_df_to_lookup(df)
    assert ambiguous_roots(table) == []
    assert dict(unambiguous_rows(table).items()) == {7: {"v": "kept"}}


# ---------------------------------------------------------------------------
# Overlay (live delta)
# ---------------------------------------------------------------------------


def test_overlay_is_dict_update_without_the_copy():
    df = pd.DataFrame(
        {
            "pt_root_id": [1, 2, 3, 3],
            "a": ["x", "y", "z", "w"],
            "only_on_2": [None, "q", None, None],
        }
    )
    base_view = unambiguous_rows(_decoration_df_to_lookup(df))
    base_old = old_unambiguous_rows(old_decoration_df_to_lookup(df))
    fresh = {2: {"a": "fresh"}, 9: {"b": "new"}}
    overlay = OverlayLookup(base_view, fresh)
    merged = dict(base_old)
    merged.update(fresh)
    same(overlay, merged)
    assert repr(lookup_records(overlay, [1, 2, 3, 9, 10])) == repr(
        {k: merged[k] for k in (1, 2, 9)}
    )
    # `only_on_2` was carried only by the overwritten root.
    assert set(lookup_columns(overlay)) == {k for rec in merged.values() for k in rec}


def test_apply_live_delta_overlays_instead_of_copying(monkeypatch):
    from cave_data_viewer.api.services import decoration as dec

    monkeypatch.setattr(dec, "_new_roots_since", lambda *a, **k: {2})
    base = _soma_df_to_lookup(
        pd.DataFrame({"pt_root_id": [1, 2, 2], "id": [10, 20, 21]}), "pt_root_id"
    )
    seen: list = []

    def fetcher(root_ids, *, timestamp, stages):
        seen.append(root_ids)
        return {2: {"num_soma": 1, "cell_id": "99"}, 5: {"num_soma": 1}}

    out = dec._apply_live_delta(
        snapshot=base,
        snapshot_time=time.time(),
        partner_ids=[1, 2, 5],
        target_time=None,
        client=None,
        fetcher=fetcher,
        request_stages=None,
    )
    assert seen == [[2, 5]]  # recently edited + absent from the snapshot
    assert isinstance(out, OverlayLookup)
    expected = dict(base.items())
    expected.update(fetcher([], timestamp=None, stages=None))
    same(out, expected)


# ---------------------------------------------------------------------------
# Soma
# ---------------------------------------------------------------------------


SOMA_FRAMES = {
    "single_multi_missing_position": pd.DataFrame(
        {
            "id": [100, 101, 102, 103, 104],
            "pt_root_id": [R + 5, R + 5, R + 7, R + 9, R + 1],
            "pt_position_x": [1.0, 2.0, 3.5, np.nan, 7.0],
            "pt_position_y": [1.0, 2.0, 4.0, 4.0, 8.0],
            "pt_position_z": [1.0, 2.0, 5.0, 4.0, 9.0],
        }
    ),
    "int_positions_and_zero_roots": pd.DataFrame(
        {
            "id": [1, 2, 3],
            "pt_root_id": [0, R + 3, R + 4],
            "pt_position_x": [1, 2, 3],
            "pt_position_y": [4, 5, 6],
            "pt_position_z": [7, 8, 9],
        }
    ),
    "nullable_positions": pd.DataFrame(
        {
            "id": pd.array([1, 2, 3], dtype="Int64"),
            "pt_root_id": [R + 1, R + 2, R + 3],
            "pt_position_x": pd.array([1, None, 3], dtype="Int64"),
            "pt_position_y": pd.array([1.5, 2.5, 3.5], dtype="Float32"),
            "pt_position_z": [1.0, 2.0, 3.0],
        }
    ),
    "no_position_columns": pd.DataFrame(
        {"id": [1, 2, 3], "pt_root_id": [R + 1, R + 1, R + 2]}
    ),
    "custom_root_column": pd.DataFrame(
        {"id": [1, 2], "post_pt_root_id": [R + 2, R + 1]}
    ),
    "all_multi": pd.DataFrame({"id": [1, 2], "pt_root_id": [R + 1, R + 1]}),
    "empty": pd.DataFrame({"id": [], "pt_root_id": []}),
    "all_zero": pd.DataFrame({"id": [1], "pt_root_id": [0]}),
}


def _soma_col(name):
    return "post_pt_root_id" if name == "custom_root_column" else "pt_root_id"


@pytest.mark.parametrize("name", sorted(SOMA_FRAMES))
def test_soma_lookup_matches_the_old_dicts(name):
    df = SOMA_FRAMES[name]
    old = old_soma_df_to_lookup(df.copy(), _soma_col(name))
    new = _soma_df_to_lookup(df.copy(), _soma_col(name))
    assert isinstance(new, SomaLookup)
    same(new, old)
    assert new == old
    assert repr(lookup_records(new, [*old, 3])) == repr(old)
    for rid in old:
        assert repr(new.get(rid)) == repr(old[rid])
    # The root -> cell_id pairs the old bulk copy into `_root_to_cell` wrote.
    expected_pairs = {
        rid: int(rec["cell_id"]) if "cell_id" in rec else None
        for rid, rec in old.items()
    }
    assert soma_cell_ids(new, [*old, 3]) == expected_pairs
    assert soma_cell_ids(old, [*old, 3]) == expected_pairs


def test_soma_drops_a_missing_root_where_the_old_code_crashed():
    df = pd.DataFrame({"id": [1, 2], "pt_root_id": [np.nan, 5.0]})
    with pytest.raises(ValueError):
        old_soma_df_to_lookup(df, "pt_root_id")
    assert dict(_soma_df_to_lookup(df, "pt_root_id").items()) == {
        5: {"num_soma": 1, "cell_id": "2"}
    }


# ---------------------------------------------------------------------------
# L2 codec: byte-compatible with the old records layout
# ---------------------------------------------------------------------------


def _bytes(table: pa.Table) -> bytes:
    return l2_codec._table_to_bytes(table, fetched_at=7.0)


@pytest.mark.parametrize("name", sorted(DECORATION_FRAMES))
def test_table_codec_writes_the_old_bytes_and_reads_them_back(name):
    df = DECORATION_FRAMES[name]
    new = _decoration_df_to_lookup(df.copy())
    old = old_decoration_df_to_lookup(df.copy())
    codec = l2_codec.get_codec("table")
    try:
        expected = _bytes(l2_codec.multi_records_to_table(old))
    except Exception as exc:
        # `NaT` survives into records (the old missing-rule never caught
        # it) and neither Arrow nor JSON can encode it. The old encoder
        # failed here too — a fail-open L2 write — and so must the new.
        with pytest.raises(type(exc)):
            codec.encode(new, 7.0)
        return
    data = codec.encode(new, 7.0)
    # Byte-identical to what the dict-of-records encoder wrote: entries
    # from before and after the change are interchangeable (no version bump).
    assert data == expected
    decoded, fetched_at = codec.decode(data)
    assert fetched_at == 7.0
    assert isinstance(decoded, DecorationTable)
    # Decoded values equal what the OLD decoder produced from the same bytes.
    same(decoded, old_table_to_multi_records(l2_codec._bytes_to_table(data)))
    assert codec.encode(decoded, 7.0) == data


@pytest.mark.parametrize("name", sorted(SOMA_FRAMES))
def test_num_soma_codec_writes_the_old_bytes_and_reads_them_back(name):
    df = SOMA_FRAMES[name]
    new = _soma_df_to_lookup(df.copy(), _soma_col(name))
    old = old_soma_df_to_lookup(df.copy(), _soma_col(name))
    codec = l2_codec.get_codec("num_soma")
    data = codec.encode(new, 7.0)
    assert data == _bytes(l2_codec.records_to_table(old))
    decoded, _ = codec.decode(data)
    assert isinstance(decoded, SomaLookup)
    same(decoded, old_table_to_records(l2_codec._bytes_to_table(data)))
    assert decoded == old


@pytest.mark.parametrize(
    "path",
    sorted(FIXTURE_ROOT.glob("v*/table/sample.parquet"))
    + sorted(FIXTURE_ROOT.glob("v*/num_soma/sample.parquet")),
    ids=lambda p: f"{p.parent.parent.name}/{p.parent.name}",
)
def test_committed_fixtures_decode_exactly_as_the_old_decoder_did(path):
    data = path.read_bytes()
    table = l2_codec._bytes_to_table(data)
    kind = path.parent.name
    decoded, _ = l2_codec.get_codec(kind).decode(data)
    old = (
        old_table_to_multi_records(table)
        if kind == "table"
        else old_table_to_records(table)
    )
    assert repr(dict(decoded.items())) == repr(old)


def test_table_codec_json_fallback_round_trips():
    df = pd.DataFrame(
        {"pt_root_id": [1, 2, 3], "x": pd.Series(["text", 7, [1, 2]], dtype=object)}
    )
    new = _decoration_df_to_lookup(df)
    codec = l2_codec.get_codec("table")
    data = codec.encode(new, 1.0)
    table = l2_codec._bytes_to_table(data)
    assert table.schema.metadata[b"cdv_json_columns"] == b'["x"]'
    decoded, _ = codec.decode(data)
    same(decoded, old_decoration_df_to_lookup(df))


def test_codecs_reject_other_values():
    with pytest.raises(l2_codec.CodecError):
        l2_codec.get_codec("table").encode(["nope"], 1.0)
    with pytest.raises(l2_codec.CodecError):
        l2_codec.get_codec("num_soma").encode(["nope"], 1.0)
    # A decoration-shaped payload is not a soma payload.
    data = l2_codec.get_codec("table").encode({1: [{"cell_type": "a"}]}, 1.0)
    with pytest.raises(l2_codec.CodecError):
        l2_codec.get_codec("num_soma").decode(data)


# ---------------------------------------------------------------------------
# Memory: the budget must see the real size, and the size must be small.
# ---------------------------------------------------------------------------


def _synthetic_decoration_frame(n: int) -> pd.DataFrame:
    rng = np.random.default_rng(0)
    roots = R + rng.integers(0, int(n * 0.9), size=n)
    return pd.DataFrame(
        {
            "id": np.arange(n),
            "pt_root_id": roots,
            "cell_type": rng.choice(
                ["L2/3-IT", "L4-IT", "L5-ET", "Sst", "Pvalb", "Vip"], size=n
            ).astype(object),
            "classification_system": np.full(n, "aibs_coarse", dtype=object),
            "score": rng.random(n),
            "pt_position_x": rng.random(n),
            "pt_supervoxel_id": rng.integers(0, 2**60, size=n),
        }
    )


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
    stats = after.compare_to(before, "filename")
    return obj, sum(s.size_diff for s in stats)


@pytest.mark.parametrize("kind", ["table", "soma"])
def test_memory_estimate_tracks_the_real_retained_size(kind):
    df = _synthetic_decoration_frame(50_000)
    if kind == "table":
        obj, retained = _retained(lambda: DecorationTable.from_frame(df))
    else:
        obj, retained = _retained(lambda: SomaLookup.from_frame(df, "pt_root_id"))
    est = estimate_nbytes(obj)
    assert est >= 0.75 * retained, (est, retained)
    assert est <= 2.0 * retained + 64_000, (est, retained)


def test_columnar_table_is_far_smaller_than_the_dicts():
    df = _synthetic_decoration_frame(50_000)
    old = old_decoration_df_to_lookup(df)
    new = DecorationTable.from_frame(df)
    assert estimate_nbytes(new) * 5 < estimate_nbytes(old)
    # Per row: a few bytes of codes and flags plus the float, not ~400.
    assert estimate_nbytes(new) / len(df) < 40
