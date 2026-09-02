"""Mark a materialization version as long-lived in the GCS cache bucket.

Writes/updates the marker file at
``gs://<bucket>/<prefix>info/<datastack>-longlived-versions.json``. The
running service polls that file with TTL caching and routes L2
reads/writes for a marked version to the ``cache/longlived/`` partition,
which the bucket lifecycle rules leave alone instead of sweeping after a
couple of days.

Run this once per public release, before announcing the version.

The cache itself is filled by ordinary user traffic — the first request
for a given ``(datastack, mat_version, table)`` pays the CAVE round-trip
and every pod afterwards reads it out of L2. There is no pre-warming
pass and the service holds no CAVE credential of its own: every CAVE
query is made with the requesting user's token.

Required env:
  CDV_GCS_CACHE_BUCKET, CDV_GCS_CACHE_PREFIX, CDV_GCS_CACHE_PROJECT,
  plus ADC for GCS access. No CAVE credential is needed.

Example:
  uv run cdv-warm-cache \\
      --datastack minnie65_public \\
      --mat-version 1764 \\
      --expires 2028-01-15
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import sys
from typing import Any


logger = logging.getLogger("cdv.warm_cache")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--datastack", required=True, help="Datastack name, e.g. minnie65_public."
    )
    parser.add_argument(
        "--mat-version",
        required=True,
        type=int,
        help="Materialization version to mark long-lived.",
    )
    parser.add_argument(
        "--expires",
        default=None,
        help="Informational expiration date (YYYY-MM-DD) recorded in the marker file.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = _parse_args(argv)

    # Local imports — these pull transitive deps that aren't needed for
    # `--help`.
    from cave_data_viewer.api.services.cache_lifecycle import cache_datastack

    app = _build_marker_app()
    with app.app_context():
        # Log the cache-namespace alias resolution prominently — operators
        # who set up `cache_alias` need to see what's actually being
        # written, not what they typed at the CLI.
        cache_ds = cache_datastack(args.datastack)
        if cache_ds != args.datastack:
            print(
                f"[note] {args.datastack} is aliased to {cache_ds}; "
                "the marker file will land under that namespace.",
                file=sys.stderr,
            )
        _update_marker_file(app, args, cache_ds)
    return 0


def _build_marker_app():
    """The smallest app that can resolve config + a datastack alias.

    Deliberately not `create_app()`: marking is a single JSON
    read-modify-write against GCS, and standing up blueprints, cache
    layers and background executors for it would also stand up the
    machinery this tool exists to stay out of. Config resolution and the
    per-app datastack-config cache are the only pieces `cache_datastack`
    and `build_info_store` actually touch.
    """
    from flask import Flask

    from cave_data_viewer.api.config import configure_app
    from cave_data_viewer.api.services.swr import ImmutableCache

    app = Flask("cdv-mark-longlived")
    configure_app(app)
    app.extensions["dcv_datastack_config_cache"] = ImmutableCache(maxsize=8)
    app.extensions["dcv_aligned_volume_config_cache"] = ImmutableCache(maxsize=8)
    return app


# --- Marker-file management ---------------------------------------------------


def _update_marker_file(app, args: argparse.Namespace, cache_ds: str) -> None:
    """Idempotent merge: read existing marker (if any), upsert the
    target version (preserving other entries), write back. The file
    lives at `cache/info/<cache_ds>-longlived-versions.json` so the
    bucket-side lifecycle rules don't sweep it (they scope to
    `cache/default/` and `cache/longlived/`)."""
    from cave_data_viewer.api.services.object_store import build_info_store

    info_store = build_info_store(app)
    if info_store is None:
        print(
            "ERROR: GCS_CACHE_BUCKET unset — can't write marker file.", file=sys.stderr
        )
        sys.exit(5)

    filename = f"{cache_ds}-longlived-versions.json"
    existing = info_store.get_json(filename)
    if not isinstance(existing, dict):
        existing = {"datastack": cache_ds, "longlived_versions": []}
    versions = [
        v
        for v in existing.get("longlived_versions", [])
        if isinstance(v, dict) and v.get("version") != args.mat_version
    ]
    new_entry: dict[str, Any] = {
        "version": args.mat_version,
        "marked_at": dt.datetime.now(dt.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z"),
    }
    if args.expires:
        new_entry["expires_at"] = args.expires
    versions.append(new_entry)
    versions.sort(key=lambda v: v.get("version", 0))
    existing["datastack"] = cache_ds
    existing["longlived_versions"] = versions
    info_store.set_json(filename, existing)
    print(
        f"[mark] datastack={cache_ds} version={args.mat_version}"
        + (f" expires_at={args.expires}" if args.expires else "")
    )


if __name__ == "__main__":
    raise SystemExit(main())
