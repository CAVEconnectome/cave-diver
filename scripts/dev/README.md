# `scripts/dev/` — local-only helpers

Nothing in this directory runs in production, and nothing here is a
source of truth for a deployment. (`scripts/dev/` is listed in
`.gitignore`, so these files live on your machine, not in the repo.)

## `lifecycle.example.json`

A GCS bucket lifecycle configuration for a **local** cache bucket, as
consumed by:

```bash
gcloud storage buckets update gs://<your-dev-bucket> \
    --lifecycle-file=scripts/dev/lifecycle.example.json
```

It is an example, not a deployable artefact. Two things to know:

1. **Production lifecycle rules live in the Helm chart**, not here.
   Editing this file changes nothing about any deployed environment.
2. **The prefixes must match `CDV_GCS_CACHE_PREFIX`.** The example
   matches `cache/default/` and `cache/longlived/` because `cache/` is
   the default prefix. A deployment that sets
   `CDV_GCS_CACHE_PREFIX=cdv-prod/cache/` needs rules matching
   `cdv-prod/cache/default/` and `cdv-prod/cache/longlived/` — rules that
   don't match the live prefix silently expire nothing, and the bucket
   grows without bound.

The two retention classes are `default/` (short — the example uses 2
days) and `longlived/` (long — 730 days, for mat versions an operator has
marked long-lived with `cdv-warm-cache`). See
[`docs/cache-lifecycle.md`](../../docs/cache-lifecycle.md) for how the
classes are chosen at write time.

## `setup_local_cache_bucket.sh`

Bootstraps a personal-scope dev cache bucket (creation, lifecycle rules,
IAM). Referenced from `docs/cache-lifecycle.md`.

## `run-docker.sh`, `extract-cave-data-viewer.sh`

Personal wrappers — typically carrying a full local env (tokens, bucket
names), which is why this directory is git-ignored.
