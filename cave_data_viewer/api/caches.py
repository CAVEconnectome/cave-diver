"""Cache-key digest helpers.

Runtime caches are app-owned objects under ``app.extensions``. Keeping this
module free of cache instances prevents entries and initialization-time config
from leaking between multiple Flask apps in the same process.
"""

from __future__ import annotations

import json
from typing import Any


def config_digest(config_bundle: dict) -> str:
    """Stable BLAKE2b-8 digest of a config bundle.

    Used as a cache-key segment so every knob that shapes the cached
    payload (synapse aggregation rules, position prefix, desired
    resolution, …) participates in the key. Identical bundles produce
    identical digests; one extra field flips the key.

    Bundle values must be JSON-serializable primitives (handled via
    ``default=str`` for the few cases — like ``Path`` — that aren't).
    """
    from hashlib import blake2b

    blob = json.dumps(
        config_bundle, sort_keys=True, default=str, separators=(",", ":")
    ).encode()
    return blake2b(blob, digest_size=8).hexdigest()


def cache_key_with_config(*positional: Any, config_bundle: dict) -> tuple:
    """Build a tuple cache key that includes a stable hash of the response-
    shaping config bundle.

    Thin wrapper over :func:`config_digest` for callers that want the
    key tuple constructed in one call. Reach for ``config_digest``
    directly when the surrounding key is built by an accessor's key
    builder.
    """
    return (*positional, config_digest(config_bundle))
