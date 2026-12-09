"""Per-kind serialization codecs for the GCS L2 cache.

The L2 bucket is shared infrastructure: every pod reads objects that any
other pod (or any prior deploy) wrote. Pickle is the wrong wire format
for that boundary twice over — unpickling is arbitrary code execution
against bytes we do not fully control, and the pandas pickle payload
drifts across library versions, so a routine dependency bump silently
turns a warm bucket into a cold one.

So each cache kind gets an explicit, boring, self-describing format:

===================  ====================  ==========================
kind                 format                notes
===================  ====================  ==========================
``synapse``          parquet               ``pa.Table.from_pandas``
``num_soma``         parquet (records)     wide ``root_id`` + columns
``table``            parquet (records)     long ``root_id`` + columns
``spatial_features`` zip of parquet+json   dataclass, three members
``cell_id_universe`` zip of parquet+json   dataclass, three dicts
``unique_values``    json                  ``{column: [values]}``
``column_histograms``json                  small response-shaped dict
===================  ====================  ==========================

Every codec carries ``(value, fetched_at)`` — the L2 entry's timestamp
is load-bearing (``SwrCache.set_with_timestamp`` promotes an L2 hit to
L1 under the *original* CAVE query time, so freshness reflects the CAVE
query and not the GCS read). Parquet payloads stash it in the file's
schema metadata; zip and json payloads carry it in their JSON header.

Codecs raise :class:`CodecError` (or any exception) on malformed input;
``CacheObjectStore`` turns that into a logged cache miss, never a request
failure. In particular, feeding a legacy pickle object to any codec here
fails cleanly — that is the point.
"""

from __future__ import annotations

import io
import json
import zipfile
from typing import Any, Protocol

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

PARQUET_CONTENT_TYPE = "application/vnd.apache.parquet"
JSON_CONTENT_TYPE = "application/json"
ZIP_CONTENT_TYPE = "application/zip"

# zstd ships in every pyarrow wheel we support and beats snappy by ~2x on
# the int64-heavy synapse frames, which are the only payloads large enough
# for compression choice to matter.
_COMPRESSION = "zstd"

# Parquet schema-metadata keys. Bytes, because Arrow metadata is
# `dict[bytes, bytes]`.
_FETCHED_AT_KEY = b"cdv_fetched_at"
_JSON_COLUMNS_KEY = b"cdv_json_columns"

# Sentinel distinguishing "this record has no such key" from "this record
# has the key, and its value is None". Only the latter survives a
# round-trip as an explicit ``None``.
_MISSING = object()


class CodecError(ValueError):
    """A cache payload could not be encoded or decoded."""


class Codec(Protocol):
    """Bidirectional bytes<->value translation for one cache kind.

    ``extension`` is appended to the object name so a human (or a
    ``gsutil cat``) can tell what a cache object holds without guessing,
    and ``content_type`` is sent to GCS for the same reason.
    """

    extension: str
    content_type: str

    def encode(self, value: Any, fetched_at: float) -> bytes: ...

    def decode(self, data: bytes) -> tuple[Any, float]: ...


# ---------------------------------------------------------------------------
# JSON helpers
# ---------------------------------------------------------------------------


def _json_default(obj: Any) -> Any:
    """Coerce the non-JSON scalars that leak out of numpy/pandas.

    Histogram payloads come off `np.histogram` and can carry numpy
    scalars or arrays even though the surrounding dict is plain Python.
    """
    if isinstance(obj, np.generic):
        return obj.item()
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    if isinstance(obj, (set, frozenset, tuple)):
        return list(obj)
    if obj is pd.NA or (isinstance(obj, float) and obj != obj):
        return None
    raise TypeError(f"not JSON-serializable: {type(obj).__name__}")


def _dumps(value: Any) -> bytes:
    return json.dumps(value, default=_json_default, allow_nan=False).encode("utf-8")


def _loads(data: bytes) -> Any:
    return json.loads(data.decode("utf-8"))


# ---------------------------------------------------------------------------
# Parquet helpers
# ---------------------------------------------------------------------------


def _table_to_bytes(table: pa.Table, *, fetched_at: float | None) -> bytes:
    """Serialize an Arrow table, optionally stamping `fetched_at` into the
    file's schema metadata.

    `repr(float)` round-trips exactly (`float(repr(x)) == x`), so the
    promoted L1 entry carries the identical timestamp the writer had.
    """
    if fetched_at is not None:
        meta = dict(table.schema.metadata or {})
        meta[_FETCHED_AT_KEY] = repr(float(fetched_at)).encode("ascii")
        table = table.replace_schema_metadata(meta)
    sink = io.BytesIO()
    pq.write_table(table, sink, compression=_COMPRESSION)
    return sink.getvalue()


def _bytes_to_table(data: bytes) -> pa.Table:
    return pq.read_table(pa.BufferReader(data))


def _fetched_at_from(table: pa.Table) -> float:
    meta = table.schema.metadata or {}
    raw = meta.get(_FETCHED_AT_KEY)
    if raw is None:
        raise CodecError("parquet payload is missing cdv_fetched_at metadata")
    try:
        return float(raw.decode("ascii"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise CodecError(f"unreadable cdv_fetched_at metadata: {raw!r}") from exc


# ---------------------------------------------------------------------------
# Records <-> Arrow table
#
# The `{key_int: {column: value}}` shape shows up three times (num_soma,
# table decorations, and the spatial dataclass's inner dicts), so the
# conversion lives here once.
# ---------------------------------------------------------------------------


def records_to_table(
    mapping: dict[int, dict[str, Any]], *, key_name: str = "root_id"
) -> pa.Table:
    """Convert `{int: {column: value}}` to a wide table.

    Records are ragged — a column absent from a record becomes a null in
    that row, and `table_to_records` drops nulls back out, so absence
    round-trips exactly. A record that carries an *explicit* ``None`` is
    the one case where null is ambiguous, so any column holding an
    explicit ``None`` is JSON-encoded instead (absent stays null, ``None``
    becomes the four bytes ``null``). Mixed-type columns that Arrow can't
    infer take the same JSON fallback. Both are recorded in
    ``cdv_json_columns`` so the reader knows which columns to decode.
    """
    return _pairs_to_table(mapping.items(), key_name=key_name)


def multi_records_to_table(
    mapping: dict[int, list[dict[str, Any]]], *, key_name: str = "root_id"
) -> pa.Table:
    """Convert `{int: [record, ...]}` to a LONG table — one row per record,
    with the key repeated.

    Decoration snapshots keep every row CAVE returned for a root, so a
    table that is not m:1 onto cells can be detected rather than silently
    collapsed. That shape cannot use the wide encoding: it is keyed by
    root, and a repeated key would overwrite on decode.
    """
    pairs: list[tuple[Any, dict[str, Any]]] = []
    for key, records in mapping.items():
        if not isinstance(records, list):
            raise CodecError(
                f"records for key {key!r} must be a list, got "
                f"{type(records).__name__}"
            )
        for record in records:
            pairs.append((key, record))
    return _pairs_to_table(pairs, key_name=key_name)


def table_to_multi_records(
    table: pa.Table, *, key_name: str = "root_id"
) -> dict[int, list[dict[str, Any]]]:
    """Inverse of :func:`multi_records_to_table`.

    Row order within a key is preserved, which matters only for
    reproducibility — no consumer treats the first row as privileged.
    """
    if key_name not in table.column_names:
        raise CodecError(f"records payload is missing the {key_name!r} column")
    meta = table.schema.metadata or {}
    json_columns = set(json.loads((meta.get(_JSON_COLUMNS_KEY) or b"[]").decode()))
    out: dict[int, list[dict[str, Any]]] = {}
    for row in table.to_pylist():
        key = row.get(key_name)
        record: dict[str, Any] = {}
        for column, value in row.items():
            if column == key_name or value is None:
                continue
            record[column] = json.loads(value) if column in json_columns else value
        out.setdefault(int(key), []).append(record)
    return out


def _pairs_to_table(
    pairs, *, key_name: str = "root_id"
) -> pa.Table:
    """Shared encoder for `(key, record)` pairs. Keys may repeat."""
    keys: list[int] = []
    records: list[dict[str, Any]] = []
    for key, record in pairs:
        if not isinstance(record, dict):
            raise CodecError(
                f"record for key {key!r} must be a dict, got "
                f"{type(record).__name__}"
            )
        keys.append(int(key))
        records.append(record)

    columns: list[str] = []
    seen: set[str] = set()
    for record in records:
        for column in record:
            if not isinstance(column, str):
                raise CodecError(
                    f"record column name must be str, got {type(column).__name__}"
                )
            if column == key_name:
                raise CodecError(
                    f"record column {column!r} collides with the key column"
                )
            if column not in seen:
                seen.add(column)
                columns.append(column)

    arrays: list[pa.Array] = [pa.array(keys, type=pa.int64())]
    names: list[str] = [key_name]
    json_columns: list[str] = []
    for column in columns:
        raw = [record.get(column, _MISSING) for record in records]
        array: pa.Array | None = None
        if not any(v is None for v in raw):
            try:
                array = pa.array([None if v is _MISSING else v for v in raw])
            except (
                pa.ArrowInvalid,
                pa.ArrowTypeError,
                pa.ArrowNotImplementedError,
            ):
                array = None
        if array is None:
            array = pa.array(
                [
                    None if v is _MISSING else json.dumps(v, default=_json_default)
                    for v in raw
                ],
                type=pa.string(),
            )
            json_columns.append(column)
        arrays.append(array)
        names.append(column)

    table = pa.Table.from_arrays(arrays, names=names)
    return table.replace_schema_metadata(
        {_JSON_COLUMNS_KEY: json.dumps(json_columns).encode("utf-8")}
    )


def table_to_records(
    table: pa.Table, *, key_name: str = "root_id"
) -> dict[int, dict[str, Any]]:
    """Inverse of :func:`records_to_table`."""
    if key_name not in table.column_names:
        raise CodecError(f"records payload is missing the {key_name!r} column")
    meta = table.schema.metadata or {}
    json_columns = set(json.loads((meta.get(_JSON_COLUMNS_KEY) or b"[]").decode()))
    out: dict[int, dict[str, Any]] = {}
    for row in table.to_pylist():
        key = row.get(key_name)
        record: dict[str, Any] = {}
        for column, value in row.items():
            if column == key_name or value is None:
                continue
            record[column] = json.loads(value) if column in json_columns else value
        out[int(key)] = record
    return out


# ---------------------------------------------------------------------------
# Zip container helpers
# ---------------------------------------------------------------------------


# Fixed member mtime so a zip payload is a pure function of its contents.
# `zipfile` otherwise stamps wall-clock time into every member header,
# which would make two encodes of the same value differ byte for byte —
# annoying for committed fixtures and for `gsutil` diffing a bucket.
_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)


def _zip_bytes(members: dict[str, bytes]) -> bytes:
    """Pack named members into an uncompressed zip.

    ZIP_STORED because every member is already parquet (compressed) or a
    handful of bytes of JSON — a second compression pass buys nothing.
    """
    sink = io.BytesIO()
    with zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, payload in members.items():
            zf.writestr(zipfile.ZipInfo(name, date_time=_ZIP_EPOCH), payload)
    return sink.getvalue()


def _unzip(data: bytes, expected: tuple[str, ...]) -> dict[str, bytes]:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            present = set(zf.namelist())
            missing = [name for name in expected if name not in present]
            if missing:
                raise CodecError(f"zip payload is missing members: {missing}")
            return {name: zf.read(name) for name in expected}
    except zipfile.BadZipFile as exc:
        raise CodecError("payload is not a zip container") from exc


# ---------------------------------------------------------------------------
# Codecs
# ---------------------------------------------------------------------------


class ParquetFrameCodec:
    """A bare `pandas.DataFrame` (the per-direction synapse frame).

    `preserve_index=False` — the producer's index is a filtered
    ``RangeIndex`` left over from row masking and nothing downstream
    reads it (the aggregations group on columns and the spatial provider
    calls `to_numpy`). The decoded frame gets a fresh ``RangeIndex``.

    `df.attrs` is likewise not preserved. `_synapse_df` reads
    ``attrs["timestamp"]`` on the *fetch* path only, before the value
    reaches any cache, so no cache hit — L1 or L2 — has ever depended
    on it.

    Column dtypes survive: `from_pandas` writes the pandas schema into
    the parquet metadata and `to_pandas` restores it, so int64 root-id
    columns come back int64 rather than being widened to float.
    """

    extension = ".parquet"
    content_type = PARQUET_CONTENT_TYPE

    def encode(self, value: Any, fetched_at: float) -> bytes:
        if not isinstance(value, pd.DataFrame):
            raise CodecError(
                f"expected a pandas DataFrame, got {type(value).__name__}"
            )
        table = pa.Table.from_pandas(value, preserve_index=False)
        return _table_to_bytes(table, fetched_at=fetched_at)

    def decode(self, data: bytes) -> tuple[pd.DataFrame, float]:
        table = _bytes_to_table(data)
        return table.to_pandas(), _fetched_at_from(table)


class ParquetRecordsCodec:
    """`{root_id: {column: value}}` decoration snapshots.

    Written wide — one row per root_id, one column per annotation field —
    so the object is directly inspectable with any parquet reader and the
    int64 root ids never round-trip through a float.
    """

    extension = ".parquet"
    content_type = PARQUET_CONTENT_TYPE

    def encode(self, value: Any, fetched_at: float) -> bytes:
        if not isinstance(value, dict):
            raise CodecError(f"expected a dict, got {type(value).__name__}")
        return _table_to_bytes(records_to_table(value), fetched_at=fetched_at)

    def decode(self, data: bytes) -> tuple[dict[int, dict[str, Any]], float]:
        table = _bytes_to_table(data)
        return table_to_records(table), _fetched_at_from(table)


class ParquetMultiRecordsCodec:
    """`{root_id: [record, ...]}` decoration snapshots.

    Written LONG — one row per source record, root id repeated — because
    the snapshot deliberately keeps every row CAVE returned for a root.
    Collapsing to one row per root here would re-introduce exactly the
    silent data loss the list shape exists to prevent.
    """

    extension = ".parquet"
    content_type = PARQUET_CONTENT_TYPE

    def encode(self, value: Any, fetched_at: float) -> bytes:
        if not isinstance(value, dict):
            raise CodecError(f"expected a dict, got {type(value).__name__}")
        return _table_to_bytes(multi_records_to_table(value), fetched_at=fetched_at)

    def decode(self, data: bytes) -> tuple[dict[int, list[dict[str, Any]]], float]:
        table = _bytes_to_table(data)
        return table_to_multi_records(table), _fetched_at_from(table)


class JsonCodec:
    """Small, already-JSON-shaped dicts (`unique_values`,
    `column_histograms`).

    Both payloads are string-keyed by construction — `unique_values` is
    keyed by column name and `column_histograms` is the response-shaped
    dict `histogram_to_json` builds. Nothing here is keyed by int, so
    JSON's string-key coercion never bites; the envelope is checked on
    decode so a future int-keyed payload fails loudly rather than
    silently stringifying.
    """

    extension = ".json"
    content_type = JSON_CONTENT_TYPE

    def encode(self, value: Any, fetched_at: float) -> bytes:
        if isinstance(value, dict):
            bad = [k for k in value if not isinstance(k, str)]
            if bad:
                raise CodecError(
                    f"JsonCodec requires string keys; got {bad[:3]!r}. Use a "
                    "parquet codec for int-keyed payloads."
                )
        return _dumps({"fetched_at": float(fetched_at), "value": value})

    def decode(self, data: bytes) -> tuple[Any, float]:
        envelope = _loads(data)
        if not isinstance(envelope, dict) or "value" not in envelope:
            raise CodecError("json payload is not a {fetched_at, value} envelope")
        return envelope["value"], float(envelope["fetched_at"])


class CellUniverseCodec:
    """`services.cell_id.CellUniverse` — three int-keyed dicts.

    Stored as a zip of three parquet members rather than one joined
    table: ``root_to_cell`` is *not* the inverse of ``cell_to_root``
    (ambiguous roots map to ``None`` and duplicates are collapsed) and
    ``cell_to_pos`` may be empty or cover a different key set, so a
    single wide table could not represent all three losslessly.

    ``None`` values are meaningful in every member — "we know this cell,
    its root rolled over to 0" is different from "we don't know this
    cell" — so each parquet uses a nullable value column, and
    ``cell_to_pos`` carries an explicit ``has_pos`` flag so a ``None``
    position never gets confused with a NaN coordinate.
    """

    extension = ".zip"
    content_type = ZIP_CONTENT_TYPE
    _FORMAT = "cell_universe/1"
    _MEMBERS = ("meta.json", "cell_to_root.parquet", "root_to_cell.parquet",
                "cell_to_pos.parquet")

    def encode(self, value: Any, fetched_at: float) -> bytes:
        from .cell_id import CellUniverse

        if not isinstance(value, CellUniverse):
            raise CodecError(
                f"expected a CellUniverse, got {type(value).__name__}"
            )
        cell_to_root = _int_map_table(value.cell_to_root, "cell_id", "root_id")
        root_to_cell = _int_map_table(value.root_to_cell, "root_id", "cell_id")
        pos = _positions_table(value.cell_to_pos)
        return _zip_bytes({
            "meta.json": _dumps(
                {"format": self._FORMAT, "fetched_at": float(fetched_at)}
            ),
            "cell_to_root.parquet": _table_to_bytes(cell_to_root, fetched_at=None),
            "root_to_cell.parquet": _table_to_bytes(root_to_cell, fetched_at=None),
            "cell_to_pos.parquet": _table_to_bytes(pos, fetched_at=None),
        })

    def decode(self, data: bytes) -> tuple[Any, float]:
        from .cell_id import CellUniverse

        members = _unzip(data, self._MEMBERS)
        meta = _loads(members["meta.json"])
        if meta.get("format") != self._FORMAT:
            raise CodecError(
                f"unexpected cell_id_universe format {meta.get('format')!r}"
            )
        universe = CellUniverse(
            cell_to_root=_table_to_int_map(
                _bytes_to_table(members["cell_to_root.parquet"]),
                "cell_id",
                "root_id",
            ),
            root_to_cell=_table_to_int_map(
                _bytes_to_table(members["root_to_cell.parquet"]),
                "root_id",
                "cell_id",
            ),
            cell_to_pos=_table_to_positions(
                _bytes_to_table(members["cell_to_pos.parquet"])
            ),
        )
        return universe, float(meta["fetched_at"])


class SpatialFeaturesCodec:
    """`services.spatial.cache.CachedSpatialFeatures`.

    ``intrinsic`` is already records-shaped. The two ``per_direction``
    dicts are keyed feature-first (`{feature: {root_id: value}}`), so
    they are transposed into records form for storage and transposed
    back on read; the feature *names* ride in ``meta.json`` so a feature
    whose inner dict is empty (a real case — a direction with no
    synapses) survives the transpose instead of vanishing.

    ``summary_panels`` is a tuple of `SummaryPanel(kind, data)` whose
    ``data`` is already the JSON the SPA receives (the cortex provider
    calls `.tolist()` on every numpy array before building it), so it
    stores as plain JSON.
    """

    extension = ".zip"
    content_type = ZIP_CONTENT_TYPE
    _FORMAT = "spatial_features/1"
    _MEMBERS = ("meta.json", "intrinsic.parquet", "per_direction_in.parquet",
                "per_direction_out.parquet", "summary_panels.json")

    def encode(self, value: Any, fetched_at: float) -> bytes:
        from .spatial.cache import CachedSpatialFeatures

        if not isinstance(value, CachedSpatialFeatures):
            raise CodecError(
                f"expected a CachedSpatialFeatures, got {type(value).__name__}"
            )
        meta = {
            "format": self._FORMAT,
            "fetched_at": float(fetched_at),
            "features_in": list(value.per_direction_in),
            "features_out": list(value.per_direction_out),
        }
        panels = [
            {"kind": panel.kind, "data": panel.data}
            for panel in value.summary_panels
        ]
        return _zip_bytes({
            "meta.json": _dumps(meta),
            "intrinsic.parquet": _table_to_bytes(
                records_to_table(value.intrinsic), fetched_at=None
            ),
            "per_direction_in.parquet": _table_to_bytes(
                records_to_table(_transpose(value.per_direction_in)), fetched_at=None
            ),
            "per_direction_out.parquet": _table_to_bytes(
                records_to_table(_transpose(value.per_direction_out)), fetched_at=None
            ),
            "summary_panels.json": _dumps(panels),
        })

    def decode(self, data: bytes) -> tuple[Any, float]:
        from .spatial.cache import CachedSpatialFeatures
        from .spatial.protocol import SummaryPanel

        members = _unzip(data, self._MEMBERS)
        meta = _loads(members["meta.json"])
        if meta.get("format") != self._FORMAT:
            raise CodecError(
                f"unexpected spatial_features format {meta.get('format')!r}"
            )
        value = CachedSpatialFeatures(
            intrinsic=table_to_records(
                _bytes_to_table(members["intrinsic.parquet"])
            ),
            per_direction_in=_untranspose(
                table_to_records(_bytes_to_table(members["per_direction_in.parquet"])),
                meta.get("features_in") or [],
            ),
            per_direction_out=_untranspose(
                table_to_records(_bytes_to_table(members["per_direction_out.parquet"])),
                meta.get("features_out") or [],
            ),
            summary_panels=tuple(
                SummaryPanel(kind=p["kind"], data=p["data"])
                for p in _loads(members["summary_panels.json"])
            ),
        )
        return value, float(meta["fetched_at"])


# ---------------------------------------------------------------------------
# Small shape converters used by the dataclass codecs
# ---------------------------------------------------------------------------


def _int_map_table(mapping: dict[int, int | None], key: str, val: str) -> pa.Table:
    keys = [int(k) for k in mapping]
    values = [None if v is None else int(v) for v in mapping.values()]
    return pa.Table.from_arrays(
        [pa.array(keys, type=pa.int64()), pa.array(values, type=pa.int64())],
        names=[key, val],
    )


def _table_to_int_map(table: pa.Table, key: str, val: str) -> dict[int, int | None]:
    if key not in table.column_names or val not in table.column_names:
        raise CodecError(f"int-map payload is missing {key!r}/{val!r} columns")
    keys = table.column(key).to_pylist()
    values = table.column(val).to_pylist()
    return {int(k): (None if v is None else int(v)) for k, v in zip(keys, values)}


def _positions_table(
    mapping: dict[int, tuple[float, float, float] | None],
) -> pa.Table:
    keys: list[int] = []
    has_pos: list[bool] = []
    xs: list[float | None] = []
    ys: list[float | None] = []
    zs: list[float | None] = []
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


def _table_to_positions(
    table: pa.Table,
) -> dict[int, tuple[float, float, float] | None]:
    required = ("cell_id", "has_pos", "pos_x", "pos_y", "pos_z")
    missing = [c for c in required if c not in table.column_names]
    if missing:
        raise CodecError(f"positions payload is missing columns: {missing}")
    cols = {c: table.column(c).to_pylist() for c in required}
    out: dict[int, tuple[float, float, float] | None] = {}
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


def _transpose(
    by_feature: dict[str, dict[int, float]],
) -> dict[int, dict[str, float]]:
    """`{feature: {root_id: value}}` -> `{root_id: {feature: value}}`."""
    out: dict[int, dict[str, float]] = {}
    for feature, per_root in by_feature.items():
        for root_id, value in per_root.items():
            out.setdefault(int(root_id), {})[feature] = value
    return out


def _untranspose(
    by_root: dict[int, dict[str, float]], features: list[str]
) -> dict[str, dict[int, float]]:
    """Inverse of :func:`_transpose`, seeded with the full feature list so
    features with no values come back as empty dicts rather than absent."""
    out: dict[str, dict[int, float]] = {feature: {} for feature in features}
    for root_id, record in by_root.items():
        for feature, value in record.items():
            out.setdefault(feature, {})[int(root_id)] = value
    return out


# ---------------------------------------------------------------------------
# Registry. Keys must match `object_store._KINDS` — enforced in
# `object_store.build_l2_stores`.
# ---------------------------------------------------------------------------

CODECS: dict[str, Codec] = {
    "num_soma": ParquetRecordsCodec(),
    "table": ParquetMultiRecordsCodec(),
    "synapse": ParquetFrameCodec(),
    "spatial_features": SpatialFeaturesCodec(),
    "unique_values": JsonCodec(),
    "cell_id_universe": CellUniverseCodec(),
    "column_histograms": JsonCodec(),
}


def get_codec(kind: str) -> Codec:
    """Return the codec for `kind`, or raise with the list of valid kinds."""
    try:
        return CODECS[kind]
    except KeyError:
        raise CodecError(
            f"no L2 codec registered for cache kind {kind!r}; known kinds: "
            f"{sorted(CODECS)}"
        ) from None
