"""Serialization contract for L2-backed cache values.

The GCS bucket is shared across pods and deploys, so its wire format is
a compatibility surface: whatever one pod writes, every other pod (and
every later deploy) has to read. These tests hold that surface in four
layers, each catching a distinct class of regression:

1. **Round-trip** — encode a freshly-synthesized value of each kind,
   decode it, assert structural equality. Catches codec bugs that
   survive a single-process hop only by accident.

2. **Edge cases** — int64 preservation, ``None`` vs absent, NaN, empty
   frames and empty dicts. These are where a "close enough" codec
   quietly corrupts data: a root id widened to float is still a number,
   and a ``None`` turned into the string ``"None"`` is still a string.

3. **Schema-shape on the committed fixture** — decode the committed
   current-version fixture and assert the recovered object has the
   expected attributes / columns / dtypes.

4. **Cross-version canary** — for every active version directory under
   `tests/fixtures/cache/v<N>/`, decode every kind's fixture and run
   the schema-shape assertions. Catches the production-blocker case
   where a refactor lands and pods can no longer read entries written
   by other pods or by prior deploys.

Plus one standing guarantee that has nothing to do with schemas: the
reader **refuses pickle bytes**. Pickle was the pre-v2 format, and
unpickling bytes from a shared bucket is arbitrary code execution. Every
codec must reject them as a clean decode failure.

When the canary fails, the test message names the failing kind +
version and prints the remediation steps verbatim. See
`tests/fixtures/cache/README.md` for the full workflow.
"""

from __future__ import annotations

import json
import pickle
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from cave_data_viewer.api.services.l2_codec import (
    CODECS,
    CodecError,
    JsonCodec,
    ParquetFrameCodec,
    ParquetRecordsCodec,
    get_codec,
)
from cave_data_viewer.api.services.object_store import _CACHE_VERSIONS, _KINDS

FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "cache"


def _fixture_path(version: str, kind: str) -> Path:
    return FIXTURE_ROOT / version / kind / f"sample{get_codec(kind).extension}"


# ---------------------------------------------------------------------------
# Schema-shape assertions — one per kind. Each takes an already-decoded
# value and asserts the structural invariants that the production code
# depends on. If a refactor breaks one of these, the test message names
# the failed assertion clearly.
# ---------------------------------------------------------------------------


def _check_num_soma_shape(value: Any) -> None:
    """`_fetch_num_soma_table` returns a `SomaLookup` — a read-only
    `Mapping[int, dict]`. The inner dict always has `num_soma`;
    `cell_id` and `pt_position` are optional (only on single-nucleus
    roots)."""
    from cave_data_viewer.api.services.columnar_lookup import SomaLookup

    assert isinstance(value, SomaLookup), (
        f"num_soma fixture must decode to a SomaLookup, got {type(value).__name__}"
    )
    assert isinstance(value, Mapping)
    for rid, rec in value.items():
        assert isinstance(rid, int), f"num_soma key must be int (got {type(rid).__name__} {rid!r})"
        assert isinstance(rec, dict), f"num_soma value must be dict (got {type(rec).__name__})"
        assert "num_soma" in rec, f"num_soma record missing 'num_soma' field: {rec!r}"
        assert isinstance(rec["num_soma"], int), (
            f"num_soma['num_soma'] must be int (got {type(rec['num_soma']).__name__})"
        )
        pos = rec.get("pt_position")
        if pos is not None:
            assert isinstance(pos, list) and len(pos) == 3, (
                f"num_soma['pt_position'] must be a 3-list (got {pos!r})"
            )


def _check_table_shape(value: Any) -> None:
    """`_fetch_decoration_table` returns a `DecorationTable` — a read-only
    `Mapping[int, list[dict[str, Any]]]` —
    EVERY row the table carries for a root, not just the m:1 survivors, so
    a table that is not m:1 onto cells can be disclosed instead of
    collapsing silently to blanks.

    Records are ragged: a column absent from a record must stay absent,
    not reappear as a null. And a root may legitimately carry more than
    one record — a wide, root-keyed encoding would drop all but one, which
    is why this kind uses the long layout."""
    from cave_data_viewer.api.services.columnar_lookup import DecorationTable

    assert isinstance(value, DecorationTable), (
        f"table fixture must decode to a DecorationTable, got {type(value).__name__}"
    )
    for rid, records in value.items():
        assert isinstance(rid, int), f"table key must be int (got {type(rid).__name__})"
        assert isinstance(records, list), (
            f"table value must be a list of records (got {type(records).__name__}); "
            "the snapshot preserves every row for a root"
        )
        assert records, f"table root {rid} decoded to an empty record list"
        for rec in records:
            assert isinstance(rec, dict), (
                f"table record must be dict (got {type(rec).__name__})"
            )
            for col_name, col_value in rec.items():
                assert isinstance(col_name, str), (
                    f"table inner key must be str column name "
                    f"(got {type(col_name).__name__})"
                )
                assert col_value is not None, (
                    f"table record {rid} column {col_name!r} decoded as None; the "
                    "producer scrubs nulls, so a null here means the codec "
                    "invented one"
                )


def _check_synapse_shape(value: Any) -> None:
    """`_synapse_df` returns a pandas DataFrame with int64 root id /
    synapse id columns and float64 split-position columns. A codec that
    widens ids to float, or a fetcher that starts using a different
    dtype, fails here."""
    assert isinstance(value, pd.DataFrame), (
        f"synapse fixture must be pd.DataFrame, got {type(value).__name__}"
    )
    required_cols = {"id", "pre_pt_root_id", "post_pt_root_id"}
    missing = required_cols - set(value.columns)
    assert not missing, f"synapse df missing required columns: {missing}"
    for col in ("id", "pre_pt_root_id", "post_pt_root_id"):
        dtype = value[col].dtype
        assert "int" in str(dtype), (
            f"synapse df column {col!r} must be int dtype (got {dtype})"
        )


def _check_spatial_features_shape(value: Any) -> None:
    """`CachedSpatialFeatures` dataclass — attribute renames break this."""
    from cave_data_viewer.api.services.spatial.cache import CachedSpatialFeatures
    assert isinstance(value, CachedSpatialFeatures), (
        f"spatial_features fixture must be CachedSpatialFeatures, got {type(value).__name__}"
    )
    # Each documented attribute must exist; missing one means the
    # dataclass was refactored in a way that breaks decoding for
    # prior-version entries.
    for attr in ("intrinsic", "per_direction_in", "per_direction_out", "summary_panels"):
        assert hasattr(value, attr), (
            f"CachedSpatialFeatures lost attribute {attr!r} — old fixtures will "
            "fail to decode on the new shape"
        )
    assert isinstance(value.summary_panels, tuple), (
        "CachedSpatialFeatures.summary_panels must decode back to a tuple "
        f"(got {type(value.summary_panels).__name__})"
    )
    for rid, rec in value.intrinsic.items():
        assert isinstance(rid, int), (
            f"intrinsic key must be int root_id (got {type(rid).__name__})"
        )
        assert isinstance(rec, dict), "intrinsic value must be a feature dict"


def _check_unique_values_shape(value: Any) -> None:
    """Distinct-value universe: `dict[str, list[str]]`."""
    assert isinstance(value, dict), f"unique_values fixture must be dict, got {type(value).__name__}"
    for col, vals in value.items():
        assert isinstance(col, str), f"unique_values key must be str (got {type(col).__name__})"
        assert isinstance(vals, list), f"unique_values value must be list (got {type(vals).__name__})"
        for v in vals:
            assert isinstance(v, str), (
                f"unique_values inner value must be str (got {type(v).__name__})"
            )


def _check_cell_id_universe_shape(value: Any) -> None:
    """`CellUniverse` dataclass — three int-keyed `IntKeyLookup` maps,
    all able to hold explicit `None` values."""
    from cave_data_viewer.api.services.cell_id import CellUniverse
    from cave_data_viewer.api.services.columnar_lookup import IntKeyLookup
    assert isinstance(value, CellUniverse), (
        f"cell_id_universe fixture must be CellUniverse, got {type(value).__name__}"
    )
    for attr in ("cell_to_root", "root_to_cell", "cell_to_pos"):
        assert hasattr(value, attr), (
            f"CellUniverse lost attribute {attr!r} — old fixtures will fail "
            "to decode on the new shape"
        )
        sub = getattr(value, attr)
        assert isinstance(sub, IntKeyLookup), (
            f"CellUniverse.{attr} must be IntKeyLookup (got {type(sub).__name__})"
        )
        for k in sub:
            assert isinstance(k, int), (
                f"CellUniverse.{attr} key must be int (got {type(k).__name__})"
            )
    for cid, pos in value.cell_to_pos.items():
        if pos is not None:
            assert isinstance(pos, tuple) and len(pos) == 3, (
                f"cell_to_pos[{cid}] must decode back to a 3-tuple (got {pos!r})"
            )


def _check_column_histograms_shape(value: Any) -> None:
    """`histogram_to_json` output: numeric or categorical histogram dict."""
    assert isinstance(value, dict), (
        f"column_histograms fixture must be dict, got {type(value).__name__}"
    )
    assert "kind" in value, "column_histograms fixture missing 'kind'"
    if value["kind"] == "numeric":
        for k in ("bin_min", "bin_max", "bin_edges", "bin_counts", "binning"):
            assert k in value, f"numeric histogram missing {k!r}"
    elif value["kind"] == "categorical":
        for k in ("value_counts",):
            assert k in value, f"categorical histogram missing {k!r}"
    else:
        pytest.fail(f"unknown histogram kind {value['kind']!r}")


SCHEMA_CHECKERS = {
    "num_soma": _check_num_soma_shape,
    "table": _check_table_shape,
    "synapse": _check_synapse_shape,
    "spatial_features": _check_spatial_features_shape,
    "unique_values": _check_unique_values_shape,
    "cell_id_universe": _check_cell_id_universe_shape,
    "column_histograms": _check_column_histograms_shape,
}


# ---------------------------------------------------------------------------
# Layer 0: parity — every kind in _KINDS must have a codec, a schema
# checker, and a fixture committed under the current version directory.
# ---------------------------------------------------------------------------


def test_every_kind_has_a_codec():
    missing = set(_KINDS) - set(CODECS.keys())
    assert not missing, (
        f"No L2 codec registered for cache kinds: {sorted(missing)}. "
        "Add an entry to CODECS in "
        "cave_data_viewer/api/services/l2_codec.py."
    )


def test_every_kind_has_a_schema_checker():
    missing = set(_KINDS) - set(SCHEMA_CHECKERS.keys())
    assert not missing, (
        f"Schema-shape checker missing for cache kinds: {sorted(missing)}. "
        "Add an entry to SCHEMA_CHECKERS in tests/test_l2_codec.py."
    )


def test_every_kind_has_a_current_version_fixture():
    """The current `_CACHE_VERSIONS[kind]` value must have a committed
    fixture. Otherwise the cross-version canary degrades to "test the
    current version against itself," which the round-trip layer already
    does — defeats the canary's purpose."""
    missing: list[str] = []
    for kind in _KINDS:
        path = _fixture_path(_CACHE_VERSIONS[kind], kind)
        if not path.is_file():
            missing.append(str(path.relative_to(FIXTURE_ROOT)))
    assert not missing, (
        "Missing current-version cache fixtures:\n  "
        + "\n  ".join(missing)
        + "\n\nRegenerate with:\n  uv run python scripts/regen_cache_fixtures.py"
    )


def test_codec_extensions_are_recognizable_formats():
    """The object extension is what makes an L2 object inspectable
    without the app — `gsutil cat | parquet-tools`, `jq`, `unzip`. A
    codec that forgot to declare one would write extensionless blobs."""
    allowed = {".parquet", ".json", ".zip"}
    for kind in _KINDS:
        codec = get_codec(kind)
        assert codec.extension in allowed, (
            f"codec for {kind!r} declares extension {codec.extension!r}; "
            f"expected one of {sorted(allowed)}"
        )
        assert codec.content_type, f"codec for {kind!r} declares no content_type"


# ---------------------------------------------------------------------------
# Layer 1: round-trip — synthesize a fresh value, encode, decode,
# assert equality and schema.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", sorted(_KINDS))
def test_round_trip_per_kind(kind: str):
    """Build a synthetic value via the regen script's synthesizer, run it
    through the kind's codec (the same wire format `CacheObjectStore`
    uses), assert schema and — for everything but the DataFrame kind —
    exact equality."""
    from scripts.regen_cache_fixtures import SYNTHESIZERS

    value = SYNTHESIZERS[kind]()
    codec = get_codec(kind)
    recovered, recovered_ts = codec.decode(codec.encode(value, 12345.0))
    assert recovered_ts == 12345.0
    SCHEMA_CHECKERS[kind](recovered)
    if isinstance(value, pd.DataFrame):
        pd.testing.assert_frame_equal(recovered, value)
    else:
        assert recovered == value


@pytest.mark.parametrize("kind", sorted(_KINDS))
def test_encode_is_deterministic(kind: str):
    """Two encodes of the same value produce the same bytes. Keeps
    committed fixtures diff-free across a no-op regen, and means an L2
    rewrite of unchanged data doesn't churn the bucket's object
    generations."""
    from scripts.regen_cache_fixtures import SYNTHESIZERS

    codec = get_codec(kind)
    value = SYNTHESIZERS[kind]()
    assert codec.encode(value, 99.0) == codec.encode(value, 99.0)


# ---------------------------------------------------------------------------
# Layer 2: edge cases — the places a "close enough" codec corrupts data.
# ---------------------------------------------------------------------------


def test_frame_codec_preserves_int64_root_ids_exactly():
    """Root ids exceed 2^53. A codec that round-trips them through
    float64 would return a *different, plausible-looking* id — the worst
    possible failure mode, since nothing downstream would notice."""
    codec = ParquetFrameCodec()
    ids = [864691135885917808, 864691136000000001, 864691137999999999]
    df = pd.DataFrame({"pre_pt_root_id": pd.array(ids, dtype="int64")})
    recovered, _ = codec.decode(codec.encode(df, 1.0))
    assert recovered["pre_pt_root_id"].dtype == np.dtype("int64")
    assert recovered["pre_pt_root_id"].tolist() == ids


def test_frame_codec_preserves_mixed_dtypes_and_nulls():
    codec = ParquetFrameCodec()
    df = pd.DataFrame({
        "i": pd.array([1, 2], dtype="int64"),
        "f": np.array([1.5, np.nan], dtype="float64"),
        "s": np.array(["a", None], dtype="object"),
        "b": np.array([True, False], dtype="bool"),
        "nullable_i": pd.array([1, None], dtype="Int64"),
    })
    recovered, _ = codec.decode(codec.encode(df, 1.0))
    pd.testing.assert_frame_equal(recovered, df)
    assert recovered["s"].tolist() == ["a", None]
    assert np.isnan(recovered["f"].iloc[1])


def test_frame_codec_drops_the_producers_filtered_index():
    """`_synapse_df` masks rows and keeps the gapped RangeIndex; nothing
    downstream reads it, so the codec resets it rather than paying to
    store it. Locked in so a future reader that *does* rely on the index
    fails here instead of in production."""
    codec = ParquetFrameCodec()
    df = pd.DataFrame({"a": [1, 2, 3, 4]})
    filtered = df[df["a"] % 2 == 0].copy()
    assert filtered.index.tolist() == [1, 3]
    recovered, _ = codec.decode(codec.encode(filtered, 1.0))
    assert recovered.index.tolist() == [0, 1]
    assert recovered["a"].tolist() == [2, 4]


def test_frame_codec_handles_empty_frames():
    codec = ParquetFrameCodec()
    # Empty with no columns at all.
    recovered, ts = codec.decode(codec.encode(pd.DataFrame(), 5.0))
    assert recovered.empty and ts == 5.0
    # Empty but with a typed schema — dtypes must survive.
    typed = pd.DataFrame({"id": pd.array([], dtype="int64"), "s": pd.array([], dtype="object")})
    recovered, _ = codec.decode(codec.encode(typed, 1.0))
    assert list(recovered.columns) == ["id", "s"]
    assert recovered["id"].dtype == np.dtype("int64")


def test_frame_codec_rejects_non_frames():
    with pytest.raises(CodecError):
        ParquetFrameCodec().encode({"not": "a frame"}, 1.0)


def test_records_codec_distinguishes_absent_from_explicit_none():
    """The decoration producers scrub nulls, so a null in the parquet
    means "this record has no such column". A record that *does* carry
    an explicit `None` takes the JSON-column path so the distinction
    survives — otherwise `"cell_id" in rec` would start lying."""
    codec = ParquetRecordsCodec()
    value = {
        1: {"cell_type": "L4", "note": None},
        2: {"cell_type": "Vip"},          # `note` absent, not None
        3: {"note": "hello"},             # `cell_type` absent
    }
    recovered, _ = codec.decode(codec.encode(value, 1.0))
    assert recovered == value
    assert "note" not in recovered[2]
    assert recovered[1]["note"] is None
    assert recovered[1]["note"] != "None"  # not stringified


def test_records_codec_keeps_an_all_none_column():
    codec = ParquetRecordsCodec()
    value = {1: {"c": None}, 2: {"c": None}}
    recovered, _ = codec.decode(codec.encode(value, 1.0))
    assert recovered == value


def test_records_codec_preserves_int64_keys_and_value_types():
    codec = ParquetRecordsCodec()
    value = {
        864691135885917808: {
            "num_soma": 1,
            "cell_id": "100001",
            "pt_position": [1.5, 2.5, 3.5],
            "confidence": 0.75,
            "verified": True,
        },
    }
    recovered, _ = codec.decode(codec.encode(value, 1.0))
    assert recovered == value
    rec = recovered[864691135885917808]
    assert isinstance(list(recovered)[0], int)
    assert isinstance(rec["num_soma"], int)
    assert isinstance(rec["cell_id"], str)
    assert isinstance(rec["pt_position"], list)
    assert isinstance(rec["verified"], bool)


def test_records_codec_handles_mixed_type_columns():
    """A column that Arrow can't infer a single type for falls back to
    per-value JSON rather than failing the whole write."""
    codec = ParquetRecordsCodec()
    value = {1: {"x": "text"}, 2: {"x": 7}, 3: {"x": [1, 2]}}
    recovered, _ = codec.decode(codec.encode(value, 1.0))
    assert recovered == value


def test_records_codec_handles_empty_mapping():
    codec = ParquetRecordsCodec()
    recovered, ts = codec.decode(codec.encode({}, 8.0))
    assert recovered == {}
    assert ts == 8.0


def test_records_codec_rejects_a_column_named_like_the_key():
    """A record column literally called `root_id` would collide with the
    key column. Producers strip `*_root_id` columns so it can't happen
    today; fail loudly rather than silently overwriting the key."""
    with pytest.raises(CodecError, match="collides"):
        ParquetRecordsCodec().encode({1: {"root_id": 5}}, 1.0)


def test_json_codec_round_trips_numpy_scalars():
    codec = JsonCodec()
    value = {
        "kind": "numeric",
        "bin_min": np.float64(0.0),
        "bin_counts": np.array([1, 2, 3]),
        "log_fallback": False,
        "n_null": np.int64(3),
    }
    recovered, ts = codec.decode(codec.encode(value, 4.5))
    assert ts == 4.5
    assert recovered == {
        "kind": "numeric",
        "bin_min": 0.0,
        "bin_counts": [1, 2, 3],
        "log_fallback": False,
        "n_null": 3,
    }


def test_json_codec_rejects_int_keys():
    """JSON silently stringifies int keys. Any int-keyed payload belongs
    on a parquet codec, so refuse it here instead of returning a dict
    whose keys changed type."""
    with pytest.raises(CodecError, match="string keys"):
        JsonCodec().encode({1: "a"}, 1.0)


def test_json_codec_handles_empty_dict():
    codec = JsonCodec()
    assert codec.decode(codec.encode({}, 2.0)) == ({}, 2.0)


def test_cell_universe_codec_round_trips_nones_and_empty_dicts():
    from cave_data_viewer.api.services.cell_id import CellUniverse

    codec = get_codec("cell_id_universe")
    value = CellUniverse(
        cell_to_root={1: 864691135885917808, 2: None},
        root_to_cell={864691135885917808: 1, 864691136000000001: None},
        cell_to_pos={1: (1.0, 2.0, 3.0), 2: None},
    )
    recovered, ts = codec.decode(codec.encode(value, 6.0))
    assert recovered == value
    assert ts == 6.0
    assert recovered.cell_to_pos[2] is None
    assert isinstance(recovered.cell_to_pos[1], tuple)
    empty = CellUniverse(cell_to_root={}, root_to_cell={}, cell_to_pos={})
    assert codec.decode(codec.encode(empty, 1.0))[0] == empty


def test_spatial_features_codec_keeps_features_with_no_values():
    """`per_direction_out={"median_syn_depth": {}}` is a real shape — a
    cell with no outgoing synapses. The feature name must survive even
    though it has no rows to store."""
    from cave_data_viewer.api.services.spatial.cache import CachedSpatialFeatures
    from cave_data_viewer.api.services.spatial.protocol import SummaryPanel

    codec = get_codec("spatial_features")
    value = CachedSpatialFeatures(
        intrinsic={864691135885917808: {"soma_depth": 350.0}},
        per_direction_in={"median_syn_depth": {864691135885917808: 340.0}},
        per_direction_out={"median_syn_depth": {}},
        summary_panels=(
            SummaryPanel(kind="synapse_depth_profile",
                         data={"bin_edges": [0.0, 1.0], "counts_in": [3],
                               "depth_range": None}),
        ),
    )
    recovered, _ = codec.decode(codec.encode(value, 1.0))
    assert recovered == value
    assert recovered.per_direction_out == {"median_syn_depth": {}}
    empty = CachedSpatialFeatures.empty()
    assert codec.decode(codec.encode(empty, 1.0))[0] == empty


# ---------------------------------------------------------------------------
# The standing guarantee: no codec here will ever execute pickle bytes.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", sorted(_KINDS))
def test_codec_refuses_pickle_bytes(kind: str):
    """v1 objects were pickles, and the bucket is shared. Decoding one
    must be a clean failure, never a successful load."""
    blob = pickle.dumps(({"anything": 1}, 12345.0), protocol=5)
    with pytest.raises(Exception):  # noqa: B017 - any failure is acceptable
        get_codec(kind).decode(blob)


def test_l2_codec_module_does_not_import_pickle():
    """A grep-style guard. Pickle creeping back into the L2 path would
    reopen the code-execution boundary this module exists to close."""
    from cave_data_viewer.api.services import l2_codec, object_store

    for module in (l2_codec, object_store):
        source = Path(module.__file__).read_text()
        assert "import pickle" not in source, (
            f"{Path(module.__file__).name} imports pickle; the L2 wire "
            "format must stay pickle-free"
        )


@pytest.mark.parametrize("kind", sorted(_KINDS))
def test_store_treats_pickle_bytes_as_a_miss(kind, caplog):
    """End to end through `CacheObjectStore`: a legacy pickle object in
    the bucket becomes a logged miss, not a 500."""
    import logging
    from unittest.mock import MagicMock

    from cave_data_viewer.api.services.blob_store import GcsBlobStore
    from cave_data_viewer.api.services.object_store import CacheObjectStore

    mock_client = MagicMock()
    mock_blob = MagicMock()
    mock_client.bucket.return_value.blob.return_value = mock_blob
    mock_blob.download_as_bytes.return_value = pickle.dumps(({"a": 1}, 1.0), protocol=5)
    store = CacheObjectStore(
        "b", prefix="cache/", kind=kind,
        blobs=GcsBlobStore("b", "cache/", client=mock_client),
    )
    with caplog.at_level(logging.WARNING, logger="cdv.cache.gcs"):
        assert store.get("k") is None
    assert any("gcs_get_decode_failed" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# Layer 3: schema-shape on the committed current-version fixture.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", sorted(_KINDS))
def test_committed_current_version_fixture_matches_schema(kind: str):
    path = _fixture_path(_CACHE_VERSIONS[kind], kind)
    if not path.is_file():
        pytest.fail(
            f"Fixture {path.relative_to(FIXTURE_ROOT.parent.parent)} is missing.\n"
            f"Regenerate with: uv run python scripts/regen_cache_fixtures.py --kind {kind}"
        )
    value, _fetched_at = get_codec(kind).decode(path.read_bytes())
    SCHEMA_CHECKERS[kind](value)


@pytest.mark.parametrize("kind", sorted(_KINDS))
def test_committed_fixture_decodes_to_the_synthesized_value(kind: str):
    """The committed bytes must decode to what today's synthesizer
    produces. Drift means someone changed a synthesizer without
    regenerating, and the canary would then be guarding stale bytes.

    Compared as *values*, not bytes: parquet stamps the writer's version
    into every file, so byte equality would turn a routine pyarrow bump
    into a red suite — precisely the version coupling this format change
    was meant to remove.
    """
    from scripts.regen_cache_fixtures import FIXTURE_FETCHED_AT, SYNTHESIZERS

    path = _fixture_path(_CACHE_VERSIONS[kind], kind)
    value, fetched_at = get_codec(kind).decode(path.read_bytes())
    assert fetched_at == FIXTURE_FETCHED_AT
    expected = SYNTHESIZERS[kind]()
    if isinstance(expected, pd.DataFrame):
        pd.testing.assert_frame_equal(value, expected)
    else:
        assert value == expected, (
            f"Committed fixture for {kind!r} is stale. Regenerate with:\n"
            f"  uv run python scripts/regen_cache_fixtures.py --kind {kind}"
        )


# ---------------------------------------------------------------------------
# Layer 4: cross-version canary. Walk every committed version directory
# and assert every kind's fixture decodes + passes schema checks under
# TODAY'S reader. When this fails, the test message tells the developer
# exactly what to do — see tests/fixtures/cache/README.md.
# ---------------------------------------------------------------------------


def _enumerate_committed_fixtures() -> list[tuple[str, str, Path]]:
    """Yield `(version, kind, path)` for every `<version>/<kind>/sample.*`
    found under FIXTURE_ROOT. Skips the README and any unexpected files."""
    out: list[tuple[str, str, Path]] = []
    if not FIXTURE_ROOT.is_dir():
        return out
    for version_dir in sorted(FIXTURE_ROOT.iterdir()):
        if not version_dir.is_dir() or not version_dir.name.startswith("v"):
            continue
        for kind_dir in sorted(version_dir.iterdir()):
            if not kind_dir.is_dir():
                continue
            for sample in sorted(kind_dir.glob("sample.*")):
                out.append((version_dir.name, kind_dir.name, sample))
    return out


CANARY_REMEDIATION = """\
============================================================================
L2 CACHE FORMAT CANARY FAILURE
============================================================================
The committed fixture at
    tests/fixtures/cache/{version}/{kind}/
either failed to decode or no longer matches the schema-shape contract
under today's code. This means a pod deployed with this commit would
also fail to read production L2 entries written under version {version!r}
of cache kind {kind!r}.

What to do:

  1. Read the underlying error above — it usually names the missing
     attribute, the dtype that changed, or the dataclass that lost a
     field.

  2. If the structural change is INTENTIONAL (you renamed a field,
     removed a column, reshaped a codec's on-disk layout), bump the
     version:

       a. Open cave_data_viewer/api/services/object_store.py.
       b. Find `_CACHE_VERSIONS[{kind!r}]` and bump it from "{version}"
          to the next version (e.g. "v3", "v4", ...).
       c. Regenerate the fixture for the new version:
            uv run python scripts/regen_cache_fixtures.py --kind {kind}
       d. DO NOT delete tests/fixtures/cache/{version}/{kind}/. It stays
          committed so this canary continues to assert today's code can
          still handle that prior version (or, when {version!r} is
          retired, you'll remove it from _CACHE_VERSIONS AND from this
          directory in the same commit).
       e. Commit the version bump and the new fixture together.

  3. If the structural change is NOT intentional, revert it — that
     change is a regression that would break production rollout.

See tests/fixtures/cache/README.md for the full workflow.
============================================================================
"""


@pytest.mark.parametrize(
    "version,kind,path",
    _enumerate_committed_fixtures(),
    ids=lambda v: v if isinstance(v, str) else str(v),
)
def test_cross_version_canary(version: str, kind: str, path: Path):
    """For every committed fixture under `tests/fixtures/cache/v<N>/<kind>/`,
    assert today's code can still decode it AND it still satisfies the
    schema-shape contract. Failure here is the bite the canary is for —
    the failure message tells the developer exactly what to do.

    The test parametrizes over the filesystem at collection time, so
    adding a new version directory automatically picks it up.
    """
    if kind not in SCHEMA_CHECKERS:
        pytest.skip(
            f"No schema checker for kind {kind!r} (fixture under "
            f"{version}/{kind}/ has no matching SCHEMA_CHECKERS entry). "
            "Add one or remove the orphan fixture."
        )
    try:
        value, _fetched_at = get_codec(kind).decode(path.read_bytes())
    except Exception as exc:
        pytest.fail(
            f"Fixture decode failed: {type(exc).__name__}: {exc}\n\n"
            + CANARY_REMEDIATION.format(version=version, kind=kind)
        )
    try:
        SCHEMA_CHECKERS[kind](value)
    except Exception as exc:
        pytest.fail(
            f"Schema check failed: {type(exc).__name__}: {exc}\n\n"
            + CANARY_REMEDIATION.format(version=version, kind=kind)
        )


def test_committed_fixtures_are_the_declared_formats():
    """Each fixture's magic bytes must match what its codec claims to
    write — a parquet fixture that is secretly JSON would pass the
    decode canary only by accident."""
    magic = {".parquet": b"PAR1", ".zip": b"PK\x03\x04"}
    for version, kind, path in _enumerate_committed_fixtures():
        if kind not in CODECS:
            continue
        extension = get_codec(kind).extension
        assert path.suffix == extension, (
            f"{version}/{kind}/{path.name} does not carry the codec's "
            f"declared extension {extension!r}"
        )
        head = path.read_bytes()[:4]
        if extension in magic:
            assert head == magic[extension], (
                f"{version}/{kind}/{path.name} is not a valid {extension} file"
            )
        else:
            json.loads(path.read_text())
