# Cache format-compatibility fixtures

This directory holds committed L2 cache objects, one per L2-backed
cache kind, per active `_CACHE_VERSIONS` value. The fixtures are
consumed by `tests/test_l2_codec.py` to catch the class of bug where a
structural change to a cached value (a dataclass field rename, a dtype
shift, a fetcher output-shape change, a codec layout change) silently
breaks pods that try to read entries written by other pods or by prior
deploys.

Each fixture is the exact byte string `CacheObjectStore.set` writes to
GCS for that kind — produced by the kind's codec in
`cave_data_viewer/api/services/l2_codec.py`, at a pinned `fetched_at`
so a no-op regeneration produces a clean diff.

## Formats

| kind | codec | fixture |
| --- | --- | --- |
| `synapse` | `ParquetFrameCodec` | `sample.parquet` |
| `num_soma` | `ParquetRecordsCodec` | `sample.parquet` |
| `table` | `ParquetRecordsCodec` | `sample.parquet` |
| `spatial_features` | `SpatialFeaturesCodec` | `sample.zip` |
| `cell_id_universe` | `CellUniverseCodec` | `sample.zip` |
| `unique_values` | `JsonCodec` | `sample.json` |
| `column_histograms` | `JsonCodec` | `sample.json` |

They are ordinary files in ordinary formats, so you can inspect one
without the app:

```bash
python -c "import pandas; print(pandas.read_parquet('tests/fixtures/cache/v2/table/sample.parquet'))"
jq . tests/fixtures/cache/v2/unique_values/sample.json
unzip -l tests/fixtures/cache/v2/cell_id_universe/sample.zip
```

**There are no pickle fixtures, and there never will be again.** `v1`
was the pickle era; the codecs reject pickle bytes outright (a test
asserts it per kind), so `v1` objects in a production bucket are
unreadable by design and age out under the bucket lifecycle rule. The
`v1/` fixture directory was deleted with the cutover rather than kept,
because keeping it would only assert that today's reader still can't
read it.

## Layout

```
tests/fixtures/cache/
├── README.md           ← this file
├── v2/
│   ├── num_soma/sample.parquet
│   ├── table/sample.parquet
│   ├── synapse/sample.parquet
│   ├── spatial_features/sample.zip
│   ├── unique_values/sample.json
│   ├── cell_id_universe/sample.zip
│   └── column_histograms/sample.json
└── v3/                 ← created when a kind bumps to v3; v2 stays
```

**Version directories are not deleted when a kind moves on.** They stay
committed so the canary test continues to assert that today's reader can
still decode yesterday's fixture for every still-supported version.
Deleting `v2/` after bumping a kind to `v3/` defeats the entire purpose
— the canary degrades to "test the current version against itself,"
which the round-trip layer already does.

The one exception is a format cutover like v1→v2, where the old bytes
are *intentionally* unreadable. Then the old directory goes, in the same
commit as the bump.

## What to do when the canary test fails

`tests/test_l2_codec.py::test_cross_version_canary` failed. Here's the
exact remediation:

### Step 1. Read the failure message

The test names the **kind** that failed (e.g. `spatial_features`) and
the **version** whose fixture stopped decoding (e.g. `v2`). The message
also prints the exception raised during decoding — that usually tells
you *what* changed (a missing dataclass field, a renamed parquet
column, a dtype incompatibility).

### Step 2. Decide whether to bump the version

If the structural change is intentional — i.e., you renamed a field,
removed a column, reshaped a codec's on-disk layout, or did anything
that would make a production pod fail to read an entry written by an
older pod — **bump the version**:

1. Open `cave_data_viewer/api/services/object_store.py`.
2. Find `_CACHE_VERSIONS[<kind>]` and bump it (e.g. `"v2"` → `"v3"`).
3. Run the regen script for that kind:
   ```bash
   uv run python scripts/regen_cache_fixtures.py --kind <kind>
   ```
   This writes `tests/fixtures/cache/v3/<kind>/sample.<ext>`.
4. **Do not delete** `tests/fixtures/cache/v2/<kind>/`. It stays so the
   canary continues to assert today's reader can still handle it (or,
   after a future bump, that v2 is genuinely retired — at which point
   you'd remove v2 from `_CACHE_VERSIONS` *and* from this directory, in
   the same commit).
5. Commit the version bump and the new fixture together.

### Step 3. If the failure is NOT intentional

The change that triggered the failure is a regression — pods deployed
with this commit would fail to read production L2 entries, and that's
the bug. Revert the change, restore backward compatibility, and the
canary will pass.

Note that a pandas or pyarrow upgrade is *not* on its own a reason to
bump. Parquet and JSON are self-describing and version-stable across
library versions, which is the whole reason they replaced pickle. If a
library bump does break a fixture, that's a real incompatibility worth
investigating, not a routine re-baseline.

## Regenerating fixtures

```bash
# Regenerate everything (synthesized values only; no CAVE round-trip).
uv run python scripts/regen_cache_fixtures.py

# Regenerate one kind.
uv run python scripts/regen_cache_fixtures.py --kind spatial_features

# Replace the synapse fixture with a value captured from a real CAVE
# query against minnie65_public. Requires CAVE auth.
uv run python scripts/regen_cache_fixtures.py --real-cave --kind synapse
```

The script uses **root_id 864691135885917808** (minnie65_public) by
default — a moderately-connected cell that exercises real pandas dtypes
without bloating the fixture. Override with `--root-id` if you need a
different cell. The choice should not change much over time; pinning the
default keeps regeneration boring.

## Why this exists

Without committed fixtures, a refactor that renamed a
`CachedSpatialFeatures` field would silently land — every test would
still pass against freshly-encoded objects — and the first sign of
trouble would be cold pods 5xx-ing in production when they try to read
the prior version's L2 entries.

See `cave_data_viewer/api/services/object_store.py` (the
`_CACHE_VERSIONS` block) for the policy on when to bump each kind's
version, and `cave_data_viewer/api/services/l2_codec.py` for the
per-kind wire formats.
