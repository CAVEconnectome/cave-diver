import math

import numpy as np
import pandas as pd
from flask.json.provider import DefaultJSONProvider

# Scalars that can never contain a non-finite float and never need
# rewriting. Checked first in `_sanitize` so the common case (ids,
# labels, booleans, nulls) costs one isinstance call.
_ATOMIC = (str, bool, int, type(None))


def _sanitize(o):
    """Return `o` with every non-finite float replaced by None.

    Containers are rebuilt only when something inside them actually
    changed — a response with no NaN pays one traversal and zero
    allocations. Returns the original object identity when clean, so
    callers can cheaply test `result is o`.

    Why this exists: `DataFrame.to_dict(orient="records")` boxes numpy
    floats into native Python floats, so `JSONProvider.default` (which
    only fires for types the encoder cannot handle) never sees them and
    Flask emits a bare `NaN` literal — valid Python `json`, rejected by
    `JSON.parse` in the browser.
    """
    # Order matters: `bool` is a subclass of `int`, and both are in
    # _ATOMIC, so this single check short-circuits the hot path.
    if isinstance(o, _ATOMIC):
        return o
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if isinstance(o, np.floating):
        value = float(o)
        return value if math.isfinite(value) else None
    if isinstance(o, dict):
        changed = False
        out = {}
        for k, v in o.items():
            sv = _sanitize(v)
            if sv is not v:
                changed = True
            out[k] = sv
        return out if changed else o
    if isinstance(o, (list, tuple)):
        changed = False
        out = []
        for v in o:
            sv = _sanitize(v)
            if sv is not v:
                changed = True
            out.append(sv)
        if not changed:
            return o
        return tuple(out) if isinstance(o, tuple) else out
    if isinstance(o, np.ndarray):
        # Rebuild through the list path so nested non-finite floats are
        # caught; `default` would otherwise hand the raw tolist() output
        # straight to the encoder.
        return _sanitize(o.tolist())
    return o


class NumpyJSONProvider(DefaultJSONProvider):
    def default(self, o):
        # `pd.NA` is the singleton missing-value for pandas nullable dtypes
        # (Int64, string, boolean…). Distinct from np.nan, distinct from None,
        # and not handled by JSON's default encoder. Coerce to null.
        if o is pd.NA:
            return None
        if isinstance(o, np.integer):
            return int(o)
        if isinstance(o, np.floating):
            value = float(o)
            return value if math.isfinite(value) else None
        if isinstance(o, np.bool_):
            return bool(o)
        if isinstance(o, np.ndarray):
            return o.tolist()
        if hasattr(o, "isoformat"):
            return o.isoformat()
        return super().default(o)

    def dumps(self, obj, **kwargs):
        # `allow_nan=False` makes any future leak fail loudly (ValueError)
        # in tests rather than silently shipping a bare `NaN` token that
        # `JSON.parse` rejects. The sanitising pass above is what keeps
        # legitimate missing values (NaN/inf from pandas) rendering as
        # `null` instead of tripping that guard.
        kwargs.setdefault("allow_nan", False)
        return super().dumps(_sanitize(obj), **kwargs)
