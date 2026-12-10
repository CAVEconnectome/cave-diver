# Recipe catalog layers

Recipes are always scoped to one datastack. The effective catalog shown to a
user is assembled from three layers:

1. **Deployment recipes** under `/app/config/recipes/<datastack>/`. These are
   mounted from the environment repository and provide a durable baseline.
2. **Dataset recipes** under
   `<CDV_CONTENT_BASE_URI>/recipes/<datastack>/`. These are operator-managed
   content that can change without an application or Helm deployment.
3. **Personal recipes** under the authenticated user's prefix in the userdata bucket (`CDV_GCS_USERDATA_BUCKET`, separate from the cache bucket).
   The existing browser-local/write-through flow owns this layer.

The backend merges layers 1 and 2 behind `GET
/api/v1/datastacks/<datastack>/tours`; the SPA then displays the personal layer
alongside that shared catalog.

## Dataset overlay semantics

- Each object is one recipe YAML named `<recipe-id>.yaml` or
  `<recipe-id>.yml`; its top-level `id` must match the filename.
- A dataset recipe with an existing deployment id replaces that deployment
  recipe in-place.
- A new dataset id appends to the shared catalog in filename order.
- Removing a dataset object reveals the deployment recipe again when one has
  the same id. There are no tombstones in the initial implementation.
- Invalid YAML is logged and skipped. A transport/listing failure does not
  replace a cached last-known-good dataset catalog.

`CDV_CONTENT_BASE_URI` accepts `file://` and `gs://` using the same shared URI
loader as feature-table content. When it is unset, recipe behavior is exactly
the deployment-only behavior.

## Refresh behavior

Dataset catalogs use the application's `SwrCache` and deduplicating
`RevalidationExecutor`:

- first read: fetch synchronously;
- fresh hit: return from memory;
- stale hit: serve immediately and refresh in the background;
- hard-expired fetch failure: fall back to deployment recipes.

The default soft TTL is five minutes and the hard TTL is 24 hours. The SPA
refetches the shared catalog every five minutes while it is open.

## Deployment contract

The Helm chart only needs to provide the base URI:

```yaml
caveDiver:
  contentBaseUri: gs://example-cave-diver-content/
```

which maps to:

```text
CDV_CONTENT_BASE_URI=gs://example-cave-diver-content/
```

The pod identity needs object-list and object-read permission on that bucket.
No CAVE service credential is involved. Deployment recipes remain suitable for
`readFile`-backed ConfigMap projection from the environment repository.
