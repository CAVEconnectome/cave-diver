"""Compact, immutable columnar stores for whole-table decoration caches.

The decoration caches hold *entire* CAVE tables per pod — a soma/nucleus
table and every annotation table a user has attached. They used to be
nested Python dicts, one dict per row, which costs ~430 bytes a row: a
200k-row soma table was ~65 MB, and building it peaked at twice that. The
same data as columns is a few MB.

So each cached table is now one immutable object holding numpy columns
(strings as categorical codes), and records are built only for the roots
a request actually touches. The classes implement
:class:`collections.abc.Mapping` with exactly the semantics the old dicts
had — ``get``, ``in``, ``len``, iteration, ``items()``, equality — so
readers that treat them as dicts keep working, and every record they hand
out is equal to (and the same Python types as) what the old code built:

- :class:`DecorationTable` — ``{root_id: [record, ...]}``, every row a
  table carries for a root, in source order.
- :class:`UnambiguousView` — the m:1 projection ``{root_id: record}`` for
  roots with exactly one row. A cheap view over the table, not a copy.
- :class:`SomaLookup` — ``{root_id: {num_soma, cell_id?, pt_position?}}``.
- :class:`OverlayLookup` — a small set of fresh records over a cached
  base (the live-mode delta fill-in), without copying the base.
- :class:`IntKeyLookup` — a generic ``{int: scalar | row | None}`` map
  (the cell-id universe's three directions are three of these).

Every whole-table cache follows this pattern: integer keys, sorted int64
key array + ``np.searchsorted``, immutable, ``nbytes`` set so the memory
budget sizes it, and an L2 codec that reads and writes the columns
directly.

Hot paths use the vectorized helpers (:func:`lookup_records`,
:func:`lookup_values`, :func:`lookup_columns`, :func:`lookup_contains`),
which also accept plain dicts so tests and small ad-hoc lookups keep
working.

**Value fidelity.** Records must stay equal to the old
``df.to_dict(orient="records")`` output, including types — they go
through JSON and through ``decoration._row_digest``'s ``repr``. The values
are therefore boxed the way ``DataFrame.to_dict`` boxes them (Series
iteration, then pandas' ``maybe_box_native`` for object / extension
columns), and a cell counts as missing by exactly the old rule: ``None``,
``pd.NA`` or a float NaN *after* boxing. Note what that rule does not
cover: ``NaT`` is kept, as it always was.
"""

from __future__ import annotations

import sys
from collections.abc import ItemsView, Iterable, Iterator, Mapping, ValuesView
from typing import Any

import numpy as np
import pandas as pd
from pandas.api.types import infer_dtype

# Private, but it *is* the boxing `DataFrame.to_dict` applies — reusing it
# is what keeps the records equal to the old dict-of-records output rather
# than merely similar. Pinned by the oracle tests in
# `tests/test_columnar_lookup.py`.
from pandas.core.dtypes.cast import maybe_box_native
from pandas.core.dtypes.dtypes import BaseMaskedDtype

_NA = pd.NA

# Columns a decoration snapshot never keeps — system, positional and
# reference bookkeeping. Kept here (not in decoration.py) because the
# keep-rule is part of what a DecorationTable *is*.
_SKIP_EXACT = frozenset(
    {
        "id",
        "created",
        "valid",
        "id_ref",
        "created_ref",
        "valid_ref",
        "target_id",
        "deleted",
    }
)
_SKIP_SUFFIXES = (
    "_position_x",
    "_position_y",
    "_position_z",
    "_supervoxel_id",
    "_root_id",
)


def _is_missing(boxed: Any) -> bool:
    """The old per-cell rule, applied to an already-boxed value."""
    return (
        boxed is None or boxed is _NA or (isinstance(boxed, float) and boxed != boxed)
    )


def _as_root(key: Any) -> int | None:
    """Normalize a lookup key the way a dict keyed by ``int`` would match
    it: ints, numpy ints and bools match by value, an integral float
    matches its int (``5.0 in {5: ...}`` is true), anything else matches
    nothing."""
    if isinstance(key, (int, np.integer)):
        return int(key)
    if isinstance(key, (float, np.floating)) and float(key).is_integer():
        return int(key)
    return None


def _roots_array(roots: Iterable[Any]) -> tuple[list[int], np.ndarray]:
    """``(python_ints, int64_array)`` for the usable keys in ``roots``.

    Keys outside int64 cannot be in any table and are dropped here rather
    than overflowing the array conversion.
    """
    keys: list[int] = []
    for r in roots:
        k = _as_root(r)
        if k is not None and -(2**63) <= k < 2**63:
            keys.append(k)
    return keys, np.asarray(keys, dtype=np.int64)


def _search(sorted_keys: np.ndarray, wanted: np.ndarray) -> np.ndarray:
    """Index of each ``wanted`` key in ``sorted_keys``, or -1 if absent."""
    if len(sorted_keys) == 0 or len(wanted) == 0:
        return np.full(len(wanted), -1, dtype=np.intp)
    idx = np.searchsorted(sorted_keys, wanted)
    clipped = np.minimum(idx, len(sorted_keys) - 1)
    return np.where(sorted_keys[clipped] == wanted, clipped, -1)


def _smallest_int(n: int):
    for dtype in (np.int8, np.int16, np.int32):
        if n < np.iinfo(dtype).max:
            return dtype
    return np.int64


def _object_nbytes(values: Iterable[Any]) -> int:
    seen: set[int] = set()
    total = 0
    for v in values:
        if id(v) not in seen:
            seen.add(id(v))
            total += sys.getsizeof(v)
    return total


# ---------------------------------------------------------------------------
# Column
# ---------------------------------------------------------------------------


class Column:
    """One row-aligned column plus its "present" mask.

    ``kind`` picks the storage and the boxing:

    - ``num`` — a numpy int / uint / float / bool array. ``tolist()`` gives
      exactly the Python scalars Series iteration (and so ``to_dict``)
      gives.
    - ``cat`` — ``codes`` into ``categories`` (an object array of the
      original ``str`` objects). Strings are where the old dicts spent
      most of their memory.
    - ``obj`` — anything else (datetimes, lists, mixed objects). Kept as a
      pandas Series in its original dtype and boxed on access exactly as
      ``to_dict`` would; rare in practice.

    ``present[i]`` is False where the old code would have omitted the key.
    """

    __slots__ = ("name", "kind", "data", "categories", "present")

    def __init__(self, name, kind, data, present, categories=None):
        self.name = name
        self.kind = kind
        self.data = data
        self.present = present
        self.categories = categories

    # -- constructors ------------------------------------------------------

    @classmethod
    def numeric(cls, name: str, data: np.ndarray, present: np.ndarray) -> Column:
        return cls(name, "num", data, np.asarray(present, dtype=bool))

    @classmethod
    def categorical(
        cls, name: str, codes: np.ndarray, categories: np.ndarray, present: np.ndarray
    ) -> Column:
        codes = np.asarray(codes)
        codes = codes.astype(_smallest_int(len(categories)), copy=False)
        return cls(name, "cat", codes, np.asarray(present, dtype=bool), categories)

    @classmethod
    def objects(cls, name: str, values: Any, present: np.ndarray) -> Column:
        series = (
            values if isinstance(values, pd.Series) else pd.Series(values, dtype=object)
        )
        return cls(
            name, "obj", series.reset_index(drop=True), np.asarray(present, dtype=bool)
        )

    @classmethod
    def from_series(cls, name: str, s: pd.Series) -> Column:
        """Build from a CAVE frame column, preserving ``to_dict`` values."""
        s = s.reset_index(drop=True)
        n = len(s)
        dtype = s.dtype
        if isinstance(dtype, np.dtype) and dtype.kind in "iub":
            return cls.numeric(name, s.to_numpy(), np.ones(n, dtype=bool))
        if isinstance(dtype, np.dtype) and dtype.kind == "f":
            data = s.to_numpy()
            return cls.numeric(name, data, ~np.isnan(data))
        if isinstance(dtype, BaseMaskedDtype):
            np_dtype = dtype.numpy_dtype
            fill = (
                np.nan
                if np_dtype.kind == "f"
                else (False if np_dtype.kind == "b" else 0)
            )
            data = s.to_numpy(dtype=np_dtype, na_value=fill)
            present = ~s.isna().to_numpy(dtype=bool)
            if np_dtype.kind == "f":
                # A masked float can hold a NaN its mask does not flag;
                # boxed, that is a float NaN, which the old rule drops.
                present &= ~np.isnan(data)
            return cls.numeric(name, data, present)
        if dtype == object or isinstance(dtype, pd.StringDtype):
            # No `na_value`: it would rewrite every isna-flagged value
            # (NaT included) to None before the exact re-check below.
            arr = s.to_numpy(dtype=object)
            candidates = pd.isna(arr)
            present = ~candidates
            if candidates.any():
                # `isna` flags a superset of what the old rule drops (it
                # also flags NaT and Decimal NaN); re-check only those.
                for i in np.flatnonzero(candidates):
                    if not _is_missing(maybe_box_native(arr[i])):
                        present[i] = True
            if (present & candidates).any():
                return cls.objects(name, s, present)
            kept = arr[present]
            if len(kept) and infer_dtype(kept, skipna=False) == "string":
                codes_kept, uniques = pd.factorize(kept)
                codes = np.full(n, -1, dtype=np.int64)
                codes[present] = codes_kept
                cats = np.asarray(uniques, dtype=object)
                return cls.categorical(name, codes, cats, present)
            return cls.objects(name, s, present)
        # Anything else: box every value once to get the exact mask.
        present = np.fromiter(
            (not _is_missing(maybe_box_native(v)) for v in s), dtype=bool, count=n
        )
        return cls.objects(name, s, present)

    # -- access ------------------------------------------------------------

    def take(self, rows: np.ndarray) -> Column:
        """A new column with ``rows`` (positions) selected, in that order."""
        rows = np.asarray(rows, dtype=np.intp)
        if self.kind == "obj":
            data = self.data.take(rows).reset_index(drop=True)
        else:
            data = self.data[rows]
        return Column(self.name, self.kind, data, self.present[rows], self.categories)

    def values(self, rows: np.ndarray) -> list:
        """Boxed values at ``rows`` (ignoring ``present``)."""
        if self.kind == "num":
            return self.data[rows].tolist()
        if self.kind == "cat":
            return self.categories[self.data[rows]].tolist()
        return [maybe_box_native(v) for v in self.data.take(rows)]

    @property
    def nbytes(self) -> int:
        total = self.present.nbytes
        if self.kind == "obj":
            total += int(self.data.memory_usage(deep=True, index=False))
        else:
            total += self.data.nbytes
        if self.categories is not None:
            total += self.categories.nbytes + _object_nbytes(self.categories)
        return total


def _records(columns: tuple[Column, ...], rows: np.ndarray) -> list[dict]:
    """One record per row in ``rows``, keys in column order, missing
    cells omitted — the old cleaned-record shape."""
    rows = np.asarray(rows, dtype=np.intp)
    if len(rows) == 0:
        return []
    parts = [(c.name, c.values(rows), c.present[rows].tolist()) for c in columns]
    out: list[dict] = []
    for j in range(len(rows)):
        rec: dict = {}
        for name, vals, pres in parts:
            if pres[j]:
                rec[name] = vals[j]
        out.append(rec)
    return out


# ---------------------------------------------------------------------------
# Fast items()/values() views. The Mapping mixins would go key by key, each
# a binary search plus a one-row column take; these build every record in
# one vectorized pass. Only whole-table consumers (equality, dict(), tests)
# use them.
# ---------------------------------------------------------------------------


class _FastItems(ItemsView):
    def __iter__(self):
        yield from self._mapping._iter_items()


class _FastValues(ValuesView):
    def __iter__(self):
        for _key, value in self._mapping._iter_items():
            yield value


class _LookupBase(Mapping):
    """Shared plumbing. Subclasses provide ``_index_of_many``, ``_record``,
    ``_ordered_keys`` and ``_iter_items``."""

    def _index_of(self, key: Any) -> int:
        root = _as_root(key)
        if root is None or not (-(2**63) <= root < 2**63):
            return -1
        return int(self._index_of_many(np.asarray([root], dtype=np.int64))[0])

    def __contains__(self, key: object) -> bool:
        return self._index_of(key) >= 0

    def __getitem__(self, key: Any):
        i = self._index_of(key)
        if i < 0:
            raise KeyError(key)
        return self._record(i)

    def get(self, key: Any, default: Any = None):
        i = self._index_of(key)
        return default if i < 0 else self._record(i)

    def __iter__(self) -> Iterator[int]:
        return iter(self._ordered_keys().tolist())

    def items(self):
        return _FastItems(self)

    def values(self):
        return _FastValues(self)

    def contains_many(self, roots: Iterable[Any]) -> dict[int, bool]:
        keys, arr = _roots_array(roots)
        found = self._index_of_many(arr) >= 0
        return dict(zip(keys, found.tolist()))

    def __repr__(self) -> str:
        return f"<{type(self).__name__}: {len(self)} roots>"


# ---------------------------------------------------------------------------
# Decoration tables
# ---------------------------------------------------------------------------


def _decoration_root_column(columns) -> str | None:
    if "pt_root_id" in columns:
        return "pt_root_id"
    return next((c for c in columns if c.endswith("_root_id")), None)


def _to_int64(s: pd.Series) -> np.ndarray:
    """``int(value)`` for every element, vectorized where the dtype allows.

    ``astype(int64)`` truncates a float toward zero exactly as ``int()``
    does, so float root columns (CAVE returns them when a join had nulls)
    land on the same, already-precision-damaged ids as before.
    """
    dtype = s.dtype
    if isinstance(dtype, np.dtype) and dtype.kind in "iuf":
        return s.to_numpy().astype(np.int64)
    if isinstance(dtype, BaseMaskedDtype):
        return s.to_numpy(dtype=np.int64)
    return np.fromiter((int(v) for v in s), dtype=np.int64, count=len(s))


class DecorationTable(_LookupBase):
    """``{root_id: [record, ...]}`` for one decoration table, columnar.

    Rows are stored sorted by root (stable, so a root's rows keep their
    source order); ``_starts`` delimits each root's rows. Iteration
    follows first appearance in the source, as the old dict did, so
    first-seen column order is unchanged too.

    Immutable once built — caches hand the same instance to every reader
    on every thread.
    """

    def __init__(
        self,
        uniq: np.ndarray,
        starts: np.ndarray,
        order: np.ndarray,
        columns: tuple[Column, ...],
    ) -> None:
        self._uniq = uniq
        self._starts = starts
        self._order = order  # unique-root indices in iteration order
        self._columns = columns
        counts = np.diff(starts)
        self._single = counts == 1
        self._n_single = int(self._single.sum())
        self._unambiguous_columns = self._first_seen_columns(self._single)
        self.nbytes = int(
            uniq.nbytes
            + starts.nbytes
            + order.nbytes
            + self._single.nbytes
            + sum(c.nbytes for c in columns)
            + 512
        )

    # -- construction ------------------------------------------------------

    @classmethod
    def empty(cls) -> DecorationTable:
        return cls(
            np.empty(0, dtype=np.int64),
            np.zeros(1, dtype=np.int64),
            np.empty(0, dtype=np.int64),
            (),
        )

    @classmethod
    def from_frame(cls, df: pd.DataFrame) -> DecorationTable:
        """Same rows, columns and values as the old
        ``_decoration_df_to_lookup``: system / positional / reference
        columns skipped, rows with a missing or ``0`` root dropped, rows
        with no surviving value dropped, every remaining row kept."""
        if df.empty:
            return cls.empty()
        root_col = _decoration_root_column(df.columns)
        if root_col is None:
            return cls.empty()
        skip = _SKIP_EXACT | {root_col}
        keep_cols = [
            c
            for c in df.columns
            if c not in skip and not any(c.endswith(s) for s in _SKIP_SUFFIXES)
        ]
        root = df[root_col]
        valid = np.asarray((root.notna() & (root != 0)).fillna(False), dtype=bool)
        positions = np.flatnonzero(valid)
        if len(positions) == 0 or not keep_cols:
            return cls.empty()
        roots = _to_int64(root.iloc[positions])
        columns = [Column.from_series(c, df[c].iloc[positions]) for c in keep_cols]
        return cls.from_columns(roots, columns, drop_empty_rows=True)

    @classmethod
    def from_columns(
        cls,
        roots: np.ndarray,
        columns: list[Column],
        *,
        drop_empty_rows: bool = False,
    ) -> DecorationTable:
        """Build from row-aligned ``roots`` + ``columns`` in source order.

        ``drop_empty_rows`` reproduces the old ``if cleaned:`` — a row
        with no present value contributed nothing, not even its root.
        The L2 decoder passes False: it rebuilds exactly what was written.
        """
        roots = np.asarray(roots, dtype=np.int64)
        if drop_empty_rows and len(roots):
            nonempty = np.zeros(len(roots), dtype=bool)
            for c in columns:
                nonempty |= c.present
            if not nonempty.all():
                keep = np.flatnonzero(nonempty)
                roots = roots[keep]
                columns = [c.take(keep) for c in columns]
        # A column no row carries is in no record.
        columns = [c for c in columns if c.present.any()]
        if len(roots) == 0:
            return cls.empty()
        perm = np.argsort(roots, kind="stable")
        sorted_roots = roots[perm]
        uniq, first = np.unique(sorted_roots, return_index=True)
        starts = np.append(first, len(sorted_roots)).astype(np.int64)
        # Source position of each root's first row; iteration follows it.
        order = np.argsort(perm[first], kind="stable").astype(np.int64)
        columns = tuple(c.take(perm) for c in columns)
        return cls(uniq, starts, order, columns)

    # -- Mapping ------------------------------------------------------------

    def __len__(self) -> int:
        return len(self._uniq)

    def _index_of_many(self, arr: np.ndarray) -> np.ndarray:
        return _search(self._uniq, arr)

    def _ordered_keys(self) -> np.ndarray:
        return self._uniq[self._order]

    def _record(self, i: int) -> list[dict]:
        return _records(self._columns, np.arange(self._starts[i], self._starts[i + 1]))

    def _grouped_rows(self, uidx: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Row positions for the roots ``uidx`` (in that order), plus the
        owning position in ``uidx`` for each row."""
        starts = self._starts[uidx]
        counts = self._starts[uidx + 1] - starts
        owner = np.repeat(np.arange(len(uidx)), counts)
        offsets = np.cumsum(counts) - counts
        rows = np.repeat(starts - offsets, counts) + np.arange(int(counts.sum()))
        return rows, owner

    def _iter_items(self):
        rows, owner = self._grouped_rows(self._order)
        records = _records(self._columns, rows)
        keys = self._uniq[self._order].tolist()
        out: dict[int, list[dict]] = {}
        for o, rec in zip(owner.tolist(), records):
            out.setdefault(keys[o], []).append(rec)
        return iter(out.items())

    # -- vectorized ----------------------------------------------------------

    def records_for(self, roots: Iterable[Any]) -> dict[int, list[dict]]:
        # Deduplicated first: a repeated root would otherwise collect its
        # rows twice.
        keys, arr = _roots_array(dict.fromkeys(roots))
        idx = self._index_of_many(arr)
        hit = idx >= 0
        uidx = idx[hit]
        hit_keys = [k for k, h in zip(keys, hit.tolist()) if h]
        rows, owner = self._grouped_rows(uidx)
        out: dict[int, list[dict]] = {}
        for o, rec in zip(owner.tolist(), _records(self._columns, rows)):
            out.setdefault(hit_keys[o], []).append(rec)
        return out

    def ambiguous_roots(self) -> list[int]:
        """Roots with more than one row, sorted."""
        return self._uniq[~self._single].tolist()

    def unambiguous(self) -> UnambiguousView:
        return UnambiguousView(self)

    def _first_seen_columns(
        self, root_mask: np.ndarray, exclude: np.ndarray | None = None
    ) -> tuple[str, ...]:
        """Union of record keys over the single-row roots in ``root_mask``,
        in first-seen iteration order (ties broken by column order, as
        keys within one record are)."""
        mask = root_mask if exclude is None else (root_mask & ~exclude)
        if not mask.any() or not self._columns:
            return ()
        rank = np.empty(len(self._uniq), dtype=np.int64)
        rank[self._order] = np.arange(len(self._order))
        uidx = np.flatnonzero(mask)
        rows = self._starts[uidx]  # single-row roots: their one row
        found: list[tuple[int, int, str]] = []
        for ci, c in enumerate(self._columns):
            p = c.present[rows]
            if p.any():
                found.append((int(rank[uidx[p]].min()), ci, c.name))
        found.sort()
        return tuple(name for _r, _ci, name in found)

    def grouped_columns(self) -> tuple[np.ndarray, list[tuple[str, list, list[bool]]]]:
        """For the L2 encoder: root keys row by row in iteration order
        (a root's rows together), and each column's boxed values and
        present flags in that row order — columns in first-seen order."""
        rows, owner = self._grouped_rows(self._order)
        keys = self._uniq[self._order][owner]
        found: list[tuple[int, int, Column]] = []
        for ci, c in enumerate(self._columns):
            p = c.present[rows]
            if p.any():
                found.append((int(np.argmax(p)), ci, c))
        found.sort(key=lambda t: (t[0], t[1]))
        cols = [
            (c.name, c.values(rows), c.present[rows].tolist()) for _f, _ci, c in found
        ]
        return keys, cols


class UnambiguousView(_LookupBase):
    """The m:1 view of a :class:`DecorationTable`: ``{root_id: record}``
    for roots with exactly one row. Shares the table's arrays."""

    def __init__(self, table: DecorationTable) -> None:
        self._t = table

    def __len__(self) -> int:
        return self._t._n_single

    def _index_of_many(self, arr: np.ndarray) -> np.ndarray:
        idx = self._t._index_of_many(arr)
        ok = idx >= 0
        ok[ok] = self._t._single[idx[ok]]
        return np.where(ok, idx, -1)

    def _ordered_keys(self) -> np.ndarray:
        order = self._t._order
        return self._t._uniq[order[self._t._single[order]]]

    def _record(self, i: int) -> dict:
        return _records(self._t._columns, np.asarray([self._t._starts[i]]))[0]

    def _iter_items(self):
        order = self._t._order
        uidx = order[self._t._single[order]]
        records = _records(self._t._columns, self._t._starts[uidx])
        return iter(zip(self._t._uniq[uidx].tolist(), records))

    @property
    def columns(self) -> tuple[str, ...]:
        """Keys any record in this view carries, first-seen order."""
        return self._t._unambiguous_columns

    def columns_excluding(self, roots: Iterable[Any]) -> tuple[str, ...]:
        """:attr:`columns`, ignoring the records of ``roots``."""
        _keys, arr = _roots_array(roots)
        idx = self._t._index_of_many(arr)
        exclude = np.zeros(len(self._t._uniq), dtype=bool)
        exclude[idx[idx >= 0]] = True
        return self._t._first_seen_columns(self._t._single, exclude)

    def records_for(self, roots: Iterable[Any]) -> dict[int, dict]:
        keys, arr = _roots_array(roots)
        idx = self._index_of_many(arr)
        hit = idx >= 0
        records = _records(self._t._columns, self._t._starts[idx[hit]])
        return dict(zip([k for k, h in zip(keys, hit.tolist()) if h], records))

    def values_for(self, roots: list[Any], column: str) -> list[Any]:
        """``[record.get(column) or None per root]`` — ``None`` for a
        ``None`` root, an absent root, or a missing value."""
        col = next((c for c in self._t._columns if c.name == column), None)
        out: list[Any] = [None] * len(roots)
        if col is None:
            return out
        positions = [i for i, r in enumerate(roots) if r is not None]
        _keys, arr = _roots_array(roots[i] for i in positions)
        if len(arr) != len(positions):  # unusable keys: fall back per key
            return [
                None if r is None else (self.get(r) or {}).get(column) for r in roots
            ]
        idx = self._index_of_many(arr)
        hit = idx >= 0
        rows = self._t._starts[idx[hit]]
        vals = col.values(rows)
        pres = col.present[rows].tolist()
        hit_pos = [p for p, h in zip(positions, hit.tolist()) if h]
        for p, v, ok in zip(hit_pos, vals, pres):
            if ok:
                out[p] = v
        return out


# ---------------------------------------------------------------------------
# Soma table
# ---------------------------------------------------------------------------


class SomaLookup(_LookupBase):
    """``{root_id: {"num_soma", "cell_id"?, "pt_position"?}}``, columnar.

    ``cell_id`` / ``pt_position`` exist only for roots with exactly one
    soma row (and, for the position, all three coordinates present).
    Iterates in ascending root order, as the old groupby-built dict did.
    """

    def __init__(
        self,
        uniq: np.ndarray,
        counts: np.ndarray,
        cell_ids: np.ndarray,
        has_cell: np.ndarray,
        pos: np.ndarray,
        has_pos: np.ndarray,
    ) -> None:
        self._uniq = uniq
        self._counts = counts
        self._cell = cell_ids
        self._has_cell = has_cell
        self._pos = pos
        self._has_pos = has_pos
        self.nbytes = int(
            uniq.nbytes
            + counts.nbytes
            + cell_ids.nbytes
            + has_cell.nbytes
            + pos.nbytes
            + has_pos.nbytes
            + 256
        )

    @classmethod
    def empty(cls) -> SomaLookup:
        return cls(
            np.empty(0, dtype=np.int64),
            np.empty(0, dtype=np.int64),
            np.empty(0, dtype=np.int64),
            np.empty(0, dtype=bool),
            np.empty((0, 3), dtype=np.float64),
            np.empty(0, dtype=bool),
        )

    @classmethod
    def from_frame(cls, df: pd.DataFrame, root_col: str) -> SomaLookup:
        """Same records as the old ``_soma_df_to_lookup``.

        One deliberate difference: a missing (NA/NaN) root is dropped
        here. The old code either dropped it (groupby) or crashed on it
        (a lone NaN root reached ``int()``), depending on the dtype.
        """
        if df.empty:
            return cls.empty()
        root = df[root_col]
        valid = np.asarray((root.notna() & (root != 0)).fillna(False), dtype=bool)
        positions = np.flatnonzero(valid)
        if len(positions) == 0:
            return cls.empty()
        roots = _to_int64(root.iloc[positions])
        perm = np.argsort(roots, kind="stable")
        uniq, first, counts = np.unique(
            roots[perm], return_index=True, return_counts=True
        )
        single = counts == 1
        u = len(uniq)
        # Source rows of the single-soma roots.
        single_rows = positions[perm[first[single]]]

        cell_ids = np.zeros(u, dtype=np.int64)
        has_cell = np.zeros(u, dtype=bool)
        if "id" in df.columns and len(single_rows):
            ids = Column.from_series("id", df["id"].iloc[single_rows])
            present = ids.present
            vals = ids.values(np.flatnonzero(present))
            target = np.flatnonzero(single)[present]
            cell_ids[target] = [int(v) for v in vals]
            has_cell[target] = True

        pos = np.zeros((u, 3), dtype=np.float64)
        has_pos = np.zeros(u, dtype=bool)
        pos_cols = ["pt_position_x", "pt_position_y", "pt_position_z"]
        if all(c in df.columns for c in pos_cols) and len(single_rows):
            axes = [Column.from_series(c, df[c].iloc[single_rows]) for c in pos_cols]
            ok = axes[0].present & axes[1].present & axes[2].present
            rows = np.flatnonzero(ok)
            target = np.flatnonzero(single)[ok]
            for k, axis in enumerate(axes):
                pos[target, k] = [float(v) for v in axis.values(rows)]
            has_pos[target] = True
        return cls(uniq, counts.astype(np.int64), cell_ids, has_cell, pos, has_pos)

    def __len__(self) -> int:
        return len(self._uniq)

    def _index_of_many(self, arr: np.ndarray) -> np.ndarray:
        return _search(self._uniq, arr)

    def _ordered_keys(self) -> np.ndarray:
        return self._uniq

    def _build(self, uidx: np.ndarray) -> list[dict]:
        counts = self._counts[uidx].tolist()
        has_cell = self._has_cell[uidx].tolist()
        cells = self._cell[uidx].tolist()
        has_pos = self._has_pos[uidx].tolist()
        pos = self._pos[uidx].tolist()
        out: list[dict] = []
        for j in range(len(counts)):
            rec: dict[str, Any] = {"num_soma": counts[j]}
            if has_cell[j]:
                rec["cell_id"] = str(cells[j])
            if has_pos[j]:
                rec["pt_position"] = pos[j]
            out.append(rec)
        return out

    def _record(self, i: int) -> dict:
        return self._build(np.asarray([i]))[0]

    def _iter_items(self):
        return iter(zip(self._uniq.tolist(), self._build(np.arange(len(self._uniq)))))

    def records_for(self, roots: Iterable[Any]) -> dict[int, dict]:
        keys, arr = _roots_array(roots)
        idx = self._index_of_many(arr)
        hit = idx >= 0
        records = self._build(idx[hit])
        return dict(zip([k for k, h in zip(keys, hit.tolist()) if h], records))

    def cell_ids_for(self, roots: Iterable[Any]) -> dict[int, int | None]:
        """``{root: cell_id}`` for roots in the table; ``None`` where the
        root is ambiguous (several soma rows). Roots not in the table are
        absent from the result."""
        keys, arr = _roots_array(roots)
        idx = self._index_of_many(arr)
        out: dict[int, int | None] = {}
        for k, i in zip(keys, idx.tolist()):
            if i >= 0:
                out[k] = int(self._cell[i]) if self._has_cell[i] else None
        return out

    def arrays(self) -> dict[str, np.ndarray]:
        """The raw columns, for the L2 encoder."""
        return {
            "root_id": self._uniq,
            "num_soma": self._counts,
            "cell_id": self._cell,
            "has_cell": self._has_cell,
            "pos": self._pos,
            "has_pos": self._has_pos,
        }


# ---------------------------------------------------------------------------
# Overlay (live-mode delta fill-in)
# ---------------------------------------------------------------------------


class OverlayLookup(_LookupBase):
    """``dict(base) | fresh`` without copying ``base``.

    The live-mode delta path used to shallow-copy the whole cached
    snapshot per request to overlay a handful of freshly fetched roots.
    ``fresh`` wins for every key it carries; iteration is base order,
    then fresh-only keys — the order the old ``merged.update(fresh)``
    produced.
    """

    def __init__(self, base: Mapping, fresh: Mapping) -> None:
        self.base = base
        self.fresh = fresh

    def __contains__(self, key: object) -> bool:
        return key in self.fresh or key in self.base

    def __getitem__(self, key: Any):
        if key in self.fresh:
            return self.fresh[key]
        return self.base[key]

    def get(self, key: Any, default: Any = None):
        if key in self.fresh:
            return self.fresh[key]
        return self.base.get(key, default)

    def __len__(self) -> int:
        extra = lookup_contains(self.base, list(self.fresh))
        return len(self.base) + sum(1 for k in self.fresh if not extra.get(k, False))

    def __iter__(self) -> Iterator:
        yield from self.base
        in_base = lookup_contains(self.base, list(self.fresh))
        for k in self.fresh:
            if not in_base.get(k, False):
                yield k

    def items(self):
        return ItemsView(self)

    def values(self):
        return ValuesView(self)

    def records_for(self, roots: Iterable[Any]) -> dict:
        roots = list(roots)
        out = lookup_records(self.base, roots)
        out.update(lookup_records(self.fresh, roots))
        return out


# ---------------------------------------------------------------------------
# Generic int-keyed map
# ---------------------------------------------------------------------------


class RowIndex:
    """How assigning row-aligned ``keys`` into a ``dict`` would index them.

    - ``uniq`` — the distinct keys, sorted (the search array).
    - ``last`` — per key, the source row of its *last* occurrence: dict
      assignment means the last write wins.
    - ``order`` — key indices in first-appearance order: dict iteration
      order, which is where a re-assigned key stays.
    - ``counts`` — how many rows carried each key.

    Computed once and shared when several maps are built over the same
    keys (their ``uniq`` / ``order`` arrays are then the same objects).
    """

    __slots__ = ("uniq", "last", "order", "counts")

    def __init__(self, keys: np.ndarray) -> None:
        keys = np.asarray(keys, dtype=np.int64)
        perm = np.argsort(keys, kind="stable")
        uniq, first, counts = np.unique(
            keys[perm], return_index=True, return_counts=True
        )
        self.uniq = uniq
        self.counts = counts
        # Stable sort: within a key, the last sorted row is the last source row.
        self.last = perm[first + counts - 1]
        self.order = np.argsort(perm[first], kind="stable").astype(
            _smallest_int(len(uniq)), copy=False
        )


class IntKeyLookup(_LookupBase):
    """``{int: value | None}`` over sorted int64 keys, columnar.

    The whole-table int→int (or int→fixed-width vector) map: a dict of a
    few hundred thousand Python ints costs ~100 bytes an entry, these
    arrays ~20. Same read semantics as the dict it replaces:

    - ``values`` is 1-D (one scalar per key) or 2-D (a fixed-width row per
      key). A scalar is returned as the Python scalar ``tolist`` gives, a
      row as a ``tuple`` of them.
    - ``present[i]`` False means the key is *known* but maps to ``None``
      — distinct from an absent key, as in the dict.
    - Iteration follows ``order`` (first appearance in the source rows),
      as dict insertion order did.

    Immutable once built; caches share one instance across threads.
    """

    def __init__(
        self,
        keys: np.ndarray,
        order: np.ndarray,
        values: np.ndarray,
        present: np.ndarray,
    ) -> None:
        self._keys = keys
        self._order = order
        self._values = values
        self._present = present
        self.nbytes = int(sum(a.nbytes for a in self.arrays_owned()) + 256)

    # -- construction ------------------------------------------------------

    @classmethod
    def empty(cls, width: int | None = None) -> IntKeyLookup:
        shape = (0,) if width is None else (0, width)
        return cls(
            np.empty(0, dtype=np.int64),
            np.empty(0, dtype=np.int8),
            np.empty(shape, dtype=np.int64 if width is None else np.float64),
            np.empty(0, dtype=bool),
        )

    @classmethod
    def from_rows(
        cls,
        keys: np.ndarray,
        values: np.ndarray,
        present: np.ndarray | None = None,
        *,
        index: RowIndex | None = None,
    ) -> IntKeyLookup:
        """``d = {}; for k, v in rows: d[k] = v if present else None``.

        ``keys`` / ``values`` / ``present`` are row-aligned. Pass a shared
        ``index`` to build several maps over the same key column.
        """
        values = np.asarray(values)
        if len(values) == 0:
            return cls.empty(None if values.ndim == 1 else values.shape[1])
        if index is None:
            index = RowIndex(keys)
        if present is None:
            present = np.ones(len(values), dtype=bool)
        present = np.asarray(present, dtype=bool)
        return cls(index.uniq, index.order, values[index.last], present[index.last])

    @classmethod
    def from_mapping(cls, mapping: Mapping) -> IntKeyLookup:
        """From a plain ``{int: value | None}`` (fixtures, tests). Values
        that are sequences become fixed-width float rows; scalars an int64
        column."""
        if isinstance(mapping, IntKeyLookup):
            return mapping
        if not mapping:
            return cls.empty()
        keys = np.fromiter((int(k) for k in mapping), dtype=np.int64)
        vals = list(mapping.values())
        present = np.fromiter((v is not None for v in vals), dtype=bool)
        sample = next((v for v in vals if v is not None), None)
        if isinstance(sample, (tuple, list, np.ndarray)):
            width = len(sample)
            data = np.zeros((len(vals), width), dtype=np.float64)
            for i, v in enumerate(vals):
                if v is not None:
                    data[i] = [float(x) for x in v]
        else:
            data = np.asarray([0 if v is None else int(v) for v in vals], np.int64)
        return cls.from_rows(keys, data, present)

    # -- Mapping ------------------------------------------------------------

    def __len__(self) -> int:
        return len(self._keys)

    def _index_of_many(self, arr: np.ndarray) -> np.ndarray:
        return _search(self._keys, arr)

    def _ordered_keys(self) -> np.ndarray:
        return self._keys[self._order]

    def _box(self, idx: np.ndarray) -> list:
        vals = self._values[idx].tolist()
        pres = self._present[idx].tolist()
        if self._values.ndim == 2:
            return [tuple(v) if p else None for v, p in zip(vals, pres)]
        return [v if p else None for v, p in zip(vals, pres)]

    def _record(self, i: int):
        return self._box(np.asarray([i]))[0]

    def _iter_items(self):
        return iter(zip(self._ordered_keys().tolist(), self._box(self._order)))

    def __repr__(self) -> str:
        return f"<IntKeyLookup: {len(self)} keys>"

    # -- vectorized ----------------------------------------------------------

    def get_many(self, keys: Iterable[Any], default: Any = None) -> list:
        """``[self.get(k, default) for k in keys]``, one binary search."""
        keys = list(keys)
        arr = np.asarray(keys) if keys else np.empty(0, dtype=np.int64)
        if arr.dtype.kind == "i" or (
            arr.dtype.kind == "u" and (len(arr) == 0 or arr.max() < 2**63)
        ):
            usable = np.ones(len(keys), dtype=bool)
            arr = arr.astype(np.int64, copy=False)
        else:  # mixed / bool / float / out-of-range keys: normalize one by one
            norm = [_as_root(k) for k in keys]
            usable = np.fromiter(
                (k is not None and -(2**63) <= k < 2**63 for k in norm),
                dtype=bool,
                count=len(norm),
            )
            arr = np.asarray(
                [k for k, ok in zip(norm, usable.tolist()) if ok], dtype=np.int64
            )
        idx = np.full(len(keys), -1, dtype=np.intp)
        idx[usable] = self._index_of_many(arr)
        hit = idx >= 0
        out: list = [default] * len(keys)
        for pos, value in zip(np.flatnonzero(hit).tolist(), self._box(idx[hit])):
            out[pos] = value
        return out

    # -- encoder / sizing -----------------------------------------------------

    @property
    def width(self) -> int | None:
        """``None`` for scalar values, else the row width."""
        return None if self._values.ndim == 1 else self._values.shape[1]

    def ordered_arrays(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """``(keys, values, present)`` in iteration order, for the L2
        encoder. ``values`` is undefined where ``present`` is False."""
        o = self._order
        return self._keys[o], self._values[o], self._present[o]

    def arrays_owned(self) -> tuple[np.ndarray, ...]:
        """The backing arrays — some may be shared with sibling maps built
        from one :class:`RowIndex`; owners of several maps dedupe by id."""
        return (self._keys, self._order, self._values, self._present)


# ---------------------------------------------------------------------------
# Helpers that accept either a columnar lookup or a plain dict
# ---------------------------------------------------------------------------


def lookup_records(lookup: Mapping | None, roots: Iterable[Any]) -> dict:
    """``{root: lookup[root]}`` for the roots ``lookup`` carries."""
    if not lookup:
        return {}
    fn = getattr(lookup, "records_for", None)
    if fn is not None:
        return fn(roots)
    out = {}
    for r in roots:
        rec = lookup.get(r)
        if rec is not None:
            out[r] = rec
    return out


def lookup_contains(lookup: Mapping | None, roots: Iterable[Any]) -> dict:
    """``{root: root in lookup}``, vectorized for columnar lookups."""
    roots = list(roots)
    if not lookup:
        return {r: False for r in roots}
    fn = getattr(lookup, "contains_many", None)
    if fn is not None and isinstance(
        lookup, (DecorationTable, UnambiguousView, SomaLookup)
    ):
        found = fn(roots)
        return {r: found.get(_as_root(r), False) for r in roots}
    return {r: r in lookup for r in roots}


def lookup_values(lookup: Mapping | None, roots: list[Any], column: str) -> list[Any]:
    """``record.get(column)`` per root, positionally; ``None`` for a
    ``None`` root, a root the lookup lacks, or a missing value."""
    if not lookup:
        return [None] * len(roots)
    fn = getattr(lookup, "values_for", None)
    if fn is not None:
        return fn(roots, column)
    out: list[Any] = []
    for r in roots:
        rec = None if r is None else lookup.get(r)
        out.append(None if rec is None else rec.get(column))
    return out


def lookup_columns(lookup: Mapping | None) -> tuple[str, ...]:
    """Union of record keys across ``lookup``, in first-seen order.

    Vectorized for an :class:`UnambiguousView` (precomputed) and for an
    :class:`OverlayLookup` over one (a base column only the overlaid
    roots carried is correctly dropped). Walks the records otherwise.
    """
    if not lookup:
        return ()
    if isinstance(lookup, UnambiguousView):
        return lookup.columns
    if isinstance(lookup, OverlayLookup) and isinstance(lookup.base, UnambiguousView):
        seen = dict.fromkeys(lookup.base.columns_excluding(list(lookup.fresh)))
        for rec in lookup.fresh.values():
            for k in rec:
                seen.setdefault(k, None)
        return tuple(seen)
    seen: dict[str, None] = {}
    for rec in lookup.values():
        for k in rec:
            seen.setdefault(k, None)
    return tuple(seen)


def soma_cell_ids(
    lookup: Mapping | None, roots: Iterable[Any]
) -> dict[int, int | None]:
    """The soma table's root -> cell_id answer for ``roots`` it carries:
    the cell id for a single-soma root, ``None`` for an ambiguous one."""
    if not lookup:
        return {}
    fn = getattr(lookup, "cell_ids_for", None)
    if fn is not None:
        return fn(roots)
    out: dict[int, int | None] = {}
    for r in roots:
        rec = lookup.get(r)
        if rec is not None:
            out[int(r)] = int(rec["cell_id"]) if "cell_id" in rec else None
    return out
