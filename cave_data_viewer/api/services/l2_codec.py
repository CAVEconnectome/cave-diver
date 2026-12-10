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
import pyarrow.compute as pc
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


class DecorationTableCodec:
    """``table`` kind: a :class:`~.columnar_lookup.DecorationTable`
    (``{root_id: [record, ...]}``).

    Written LONG — one row per source record, root id repeated — because
    the snapshot deliberately keeps every row CAVE returned for a root.
    Collapsing to one row per root here would re-introduce exactly the
    silent data loss the list shape exists to prevent.

    **On-disk layout is unchanged** from when the cached value was a dict
    of record lists (``_CACHE_VERSIONS["table"] == "v3"``): rows grouped
    by root in first-appearance order, columns in first-seen order, types
    inferred from the same boxed Python values, null meaning "absent",
    ``cdv_json_columns`` for anything Arrow cannot type. The encoder gets
    there from the columns directly — no per-row dicts — and the decoder
    builds the columnar object straight from the Arrow columns. Equal
    values encode to identical bytes either way (a test holds that), so
    entries written before and after this change are interchangeable and
    no version bump is needed.

    A plain ``dict`` is still accepted for encoding (fixture synthesis,
    tests); it takes the old records path and produces the same bytes.
    """

    extension = ".parquet"
    content_type = PARQUET_CONTENT_TYPE

    def encode(self, value: Any, fetched_at: float) -> bytes:
        from .columnar_lookup import DecorationTable

        if isinstance(value, DecorationTable):
            table = _decoration_table_to_arrow(value)
        elif isinstance(value, dict):
            table = multi_records_to_table(value)
        else:
            raise CodecError(
                f"expected a DecorationTable, got {type(value).__name__}"
            )
        return _table_to_bytes(table, fetched_at=fetched_at)

    def decode(self, data: bytes) -> tuple[Any, float]:
        table = _bytes_to_table(data)
        return _decoration_table_from_arrow(table), _fetched_at_from(table)


class SomaLookupCodec:
    """``num_soma`` kind: a :class:`~.columnar_lookup.SomaLookup`.

    Wide, one row per root: ``root_id``, ``num_soma``, then ``cell_id``
    (string) and ``pt_position`` (list<double>) where any root has them,
    null meaning "absent". This is byte-for-byte the layout the old
    records encoder wrote for the dict-of-records value
    (``_CACHE_VERSIONS["num_soma"] == "v2"``), so no version bump: the
    encoder builds the same Arrow arrays from the columns, and the decoder
    reads them straight back into arrays.
    """

    extension = ".parquet"
    content_type = PARQUET_CONTENT_TYPE

    def encode(self, value: Any, fetched_at: float) -> bytes:
        from .columnar_lookup import SomaLookup

        if isinstance(value, SomaLookup):
            table = _soma_to_arrow(value)
        elif isinstance(value, dict):
            table = records_to_table(value)
        else:
            raise CodecError(f"expected a SomaLookup, got {type(value).__name__}")
        return _table_to_bytes(table, fetched_at=fetched_at)

    def decode(self, data: bytes) -> tuple[Any, float]:
        table = _bytes_to_table(data)
        return _soma_from_arrow(table), _fetched_at_from(table)


# ---------------------------------------------------------------------------
# Columnar lookups <-> Arrow
# ---------------------------------------------------------------------------


def _json_columns_of(table: pa.Table) -> set[str]:
    meta = table.schema.metadata or {}
    return set(json.loads((meta.get(_JSON_COLUMNS_KEY) or b"[]").decode()))


def _decoration_table_to_arrow(value) -> pa.Table:
    """Same table `multi_records_to_table` builds for the equivalent dict.

    Per column, the array is inferred from the same list of boxed Python
    values the records held (`None` where absent), so Arrow picks the
    same type; a column holding an explicit `None` or a mix Arrow cannot
    type falls back to JSON, as before.
    """
    keys, columns = value.grouped_columns()
    arrays: list[pa.Array] = [pa.array(keys, type=pa.int64())]
    names: list[str] = ["root_id"]
    json_columns: list[str] = []
    for name, values, present in columns:
        if name == "root_id":
            raise CodecError(f"record column {name!r} collides with the key column")
        raw = [v if p else None for v, p in zip(values, present)]
        array: pa.Array | None = None
        if not any(p and v is None for v, p in zip(values, present)):
            try:
                array = pa.array(raw)
            except (
                pa.ArrowInvalid,
                pa.ArrowTypeError,
                pa.ArrowNotImplementedError,
            ):
                array = None
        if array is None:
            array = pa.array(
                [
                    json.dumps(v, default=_json_default) if p else None
                    for v, p in zip(values, present)
                ],
                type=pa.string(),
            )
            json_columns.append(name)
        arrays.append(array)
        names.append(name)
    table = pa.Table.from_arrays(arrays, names=names)
    return table.replace_schema_metadata(
        {_JSON_COLUMNS_KEY: json.dumps(json_columns).encode("utf-8")}
    )


def _arrow_column(name: str, chunked: pa.ChunkedArray, *, is_json: bool):
    """One Arrow column -> a `Column` whose boxed values equal what
    ``to_pylist`` gives (which is what the old records decoder kept)."""
    from .columnar_lookup import Column

    arr = chunked.combine_chunks()
    present = arr.is_valid().to_numpy(zero_copy_only=False)
    typ = arr.type
    if is_json:
        values = [None if v is None else json.loads(v) for v in arr.to_pylist()]
        return Column.objects(name, values, present)
    if pa.types.is_string(typ) or pa.types.is_large_string(typ):
        encoded = pc.dictionary_encode(arr)
        codes = pc.fill_null(encoded.indices, -1).to_numpy(zero_copy_only=False)
        categories = np.asarray(encoded.dictionary.to_pylist(), dtype=object)
        if len(categories) == 0:
            categories = np.asarray([""], dtype=object)
        return Column.categorical(name, codes, categories, present)
    if pa.types.is_integer(typ):
        data = pc.fill_null(arr, 0).to_numpy(zero_copy_only=False)
        return Column.numeric(name, data, present)
    if typ in (pa.float32(), pa.float64()):
        data = pc.fill_null(arr, 0.0).to_numpy(zero_copy_only=False)
        return Column.numeric(name, data, present)
    if pa.types.is_boolean(typ):
        data = pc.fill_null(arr, False).to_numpy(zero_copy_only=False)
        return Column.numeric(name, data, present)
    return Column.objects(name, arr.to_pylist(), present)


def _decoration_table_from_arrow(table: pa.Table):
    from .columnar_lookup import DecorationTable

    if "root_id" not in table.column_names:
        raise CodecError("records payload is missing the 'root_id' column")
    key_col = table.column("root_id")
    if key_col.null_count:
        raise CodecError("records payload has a null root_id")
    keys = key_col.to_numpy().astype(np.int64, copy=False)
    json_columns = _json_columns_of(table)
    columns = [
        _arrow_column(name, table.column(name), is_json=name in json_columns)
        for name in table.column_names
        if name != "root_id"
    ]
    return DecorationTable.from_columns(keys, columns)


_SOMA_COLUMNS = ("root_id", "num_soma", "cell_id", "pt_position")


def _soma_to_arrow(value) -> pa.Table:
    """Same table `records_to_table` builds for the equivalent dict."""
    a = value.arrays()
    arrays: list[pa.Array] = [pa.array(a["root_id"], type=pa.int64())]
    names: list[str] = ["root_id"]
    if len(a["root_id"]):
        arrays.append(pa.array(a["num_soma"].astype(np.int64), type=pa.int64()))
        names.append("num_soma")
    has_cell = a["has_cell"]
    if has_cell.any():
        ids = pa.array(a["cell_id"], type=pa.int64(), mask=~has_cell)
        arrays.append(pc.cast(ids, pa.string()))
        names.append("cell_id")
    has_pos = a["has_pos"]
    if has_pos.any():
        lengths = np.where(has_pos, 3, 0).astype(np.int32)
        offsets = np.concatenate([[0], np.cumsum(lengths)]).astype(np.int32)
        flat = a["pos"][has_pos].reshape(-1)
        arrays.append(
            pa.ListArray.from_arrays(
                pa.array(offsets, type=pa.int32()),
                pa.array(flat, type=pa.float64()),
                mask=pa.array(~has_pos),
            )
        )
        names.append("pt_position")
    table = pa.Table.from_arrays(arrays, names=names)
    return table.replace_schema_metadata(
        {_JSON_COLUMNS_KEY: json.dumps([]).encode("utf-8")}
    )


def _soma_from_arrow(table: pa.Table):
    from .columnar_lookup import SomaLookup

    names = table.column_names
    unexpected = [c for c in names if c not in _SOMA_COLUMNS]
    if unexpected or "root_id" not in names or _json_columns_of(table):
        raise CodecError(
            f"num_soma payload has an unexpected layout: columns {names}"
        )
    n = table.num_rows
    if table.column("root_id").null_count:
        raise CodecError("num_soma payload has a null root_id")
    roots = table.column("root_id").to_numpy().astype(np.int64, copy=False)
    if n == 0:
        return SomaLookup.empty()
    if "num_soma" not in names or table.column("num_soma").null_count:
        raise CodecError("num_soma payload is missing num_soma values")
    counts = table.column("num_soma").to_numpy().astype(np.int64, copy=False)

    cell_ids = np.zeros(n, dtype=np.int64)
    has_cell = np.zeros(n, dtype=bool)
    if "cell_id" in names:
        col = table.column("cell_id").combine_chunks()
        has_cell = col.is_valid().to_numpy(zero_copy_only=False)
        try:
            as_int = pc.cast(col, pa.int64())
        except (pa.ArrowInvalid, pa.ArrowNotImplementedError) as exc:
            raise CodecError(f"num_soma cell_id is not an integer string: {exc}") from exc
        cell_ids = pc.fill_null(as_int, 0).to_numpy(zero_copy_only=False)

    pos = np.zeros((n, 3), dtype=np.float64)
    has_pos = np.zeros(n, dtype=bool)
    if "pt_position" in names:
        col = table.column("pt_position").combine_chunks()
        if not pa.types.is_list(col.type) and not pa.types.is_large_list(col.type):
            raise CodecError(f"num_soma pt_position has type {col.type}")
        has_pos = col.is_valid().to_numpy(zero_copy_only=False)
        lengths = pc.fill_null(pc.list_value_length(col), 0).to_numpy(
            zero_copy_only=False
        )
        if (lengths[has_pos] != 3).any():
            raise CodecError("num_soma pt_position entries must have 3 values")
        flat = pc.list_flatten(col)
        if flat.null_count:
            raise CodecError("num_soma pt_position has a null coordinate")
        pos[has_pos] = (
            flat.to_numpy(zero_copy_only=False).astype(np.float64).reshape(-1, 3)
        )

    if len(roots) > 1:
        order = np.argsort(roots, kind="stable")
        roots, counts = roots[order], counts[order]
        cell_ids, has_cell = cell_ids[order], has_cell[order]
        pos, has_pos = pos[order], has_pos[order]
        if (np.diff(roots) == 0).any():
            raise CodecError("num_soma payload repeats a root_id")
    return SomaLookup(roots, counts, cell_ids, has_cell, pos, has_pos)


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
    """`services.cell_id.CellUniverse` — three columnar int-keyed maps
    (:class:`~.columnar_lookup.IntKeyLookup`).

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

    **On-disk layout is unchanged** from when the maps were dicts
    (``_CACHE_VERSIONS["cell_id_universe"] == "v2"``): rows in the map's
    iteration order (first appearance), null where a value is ``None``.
    The encoder writes the arrays directly and the decoder reads them
    straight back into arrays; equal universes encode to identical bytes
    either way (``tests/test_cell_universe.py`` holds that), so no bump.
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
        cell_to_root = _int_lookup_table(value.cell_to_root, "cell_id", "root_id")
        root_to_cell = _int_lookup_table(value.root_to_cell, "root_id", "cell_id")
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
            cell_to_root=_table_to_int_lookup(
                _bytes_to_table(members["cell_to_root.parquet"]),
                "cell_id",
                "root_id",
            ),
            root_to_cell=_table_to_int_lookup(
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


def _int_lookup_table(lookup, key: str, val: str) -> pa.Table:
    """An int->int :class:`IntKeyLookup` as ``(key, val)`` columns in
    iteration order, ``val`` null where the map holds ``None``."""
    keys, values, present = lookup.ordered_arrays()
    return pa.Table.from_arrays(
        [
            pa.array(keys, type=pa.int64()),
            pa.array(values.astype(np.int64, copy=False), mask=~present,
                     type=pa.int64()),
        ],
        names=[key, val],
    )


def _non_null(column: pa.ChunkedArray, fill) -> tuple[np.ndarray, np.ndarray]:
    """``(values with nulls filled, present mask)`` for an Arrow column."""
    present = column.is_valid().to_numpy(zero_copy_only=False)
    values = pc.fill_null(column, fill).to_numpy()
    return values, np.asarray(present, dtype=bool)


def _table_to_int_lookup(table: pa.Table, key: str, val: str):
    from .columnar_lookup import IntKeyLookup

    if key not in table.column_names or val not in table.column_names:
        raise CodecError(f"int-map payload is missing {key!r}/{val!r} columns")
    if table.column(key).null_count:
        raise CodecError(f"int-map payload has a null {key!r}")
    keys = table.column(key).to_numpy().astype(np.int64, copy=False)
    values, present = _non_null(table.column(val), 0)
    return IntKeyLookup.from_rows(keys, values.astype(np.int64, copy=False), present)


def _positions_table(lookup) -> pa.Table:
    """``cell_to_pos`` as ``cell_id, has_pos, pos_x, pos_y, pos_z`` in
    iteration order; coordinates null where there is no position."""
    keys, values, present = lookup.ordered_arrays()
    if values.ndim != 2:  # an all-None map built from a plain dict
        values = np.zeros((len(keys), 3), dtype=np.float64)
    absent = ~present
    return pa.Table.from_arrays(
        [
            pa.array(keys, type=pa.int64()),
            pa.array(present, type=pa.bool_()),
            pa.array(values[:, 0], mask=absent, type=pa.float64()),
            pa.array(values[:, 1], mask=absent, type=pa.float64()),
            pa.array(values[:, 2], mask=absent, type=pa.float64()),
        ],
        names=["cell_id", "has_pos", "pos_x", "pos_y", "pos_z"],
    )


def _table_to_positions(table: pa.Table):
    from .columnar_lookup import IntKeyLookup

    required = ("cell_id", "has_pos", "pos_x", "pos_y", "pos_z")
    missing = [c for c in required if c not in table.column_names]
    if missing:
        raise CodecError(f"positions payload is missing columns: {missing}")
    keys = table.column("cell_id").to_numpy().astype(np.int64, copy=False)
    has_pos, _ = _non_null(table.column("has_pos"), False)
    coords = np.column_stack(
        [_non_null(table.column(c), 0.0)[0] for c in ("pos_x", "pos_y", "pos_z")]
    ).astype(np.float64, copy=False) if len(keys) else np.zeros((0, 3))
    return IntKeyLookup.from_rows(keys, coords, has_pos.astype(bool))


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
    "num_soma": SomaLookupCodec(),
    "table": DecorationTableCodec(),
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
