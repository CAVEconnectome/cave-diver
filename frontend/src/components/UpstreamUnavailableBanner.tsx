import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { subscribeApiEvents } from "../api/client";

/**
 * Global banner for "the app is fine, a dependency isn't".
 *
 * Raised by a backend 503 carrying `code: "upstream_unavailable"`; the
 * `details.service` field says which dependency (`cave` — the annotation
 * / materialization service, or `gcs` — the L2 cache). Distinguishing the
 * two matters: a CAVE outage means no data at all, a GCS outage only means
 * slower cold reads, so the wording sets different expectations.
 *
 * Hides itself as soon as any API call succeeds (`client.ts` emits an `ok`
 * event only while an upstream failure is outstanding), so the common
 * "CAVE hiccuped for a few seconds" case clears without user action. The
 * Retry button just re-runs the failed queries once — no polling loop.
 *
 * Mounted once, in `App`, inside the QueryClientProvider so it can reuse
 * the app's single QueryClient.
 */
export function UpstreamUnavailableBanner() {
  const queryClient = useQueryClient();
  const [service, setService] = useState<string | null>(null);
  // Correlation id of the 503, when the backend sent one — quoting it in a
  // bug report pins down which upstream call failed.
  const [requestId, setRequestId] = useState<string | undefined>(undefined);

  useEffect(
    () =>
      subscribeApiEvents((event) => {
        if (event.kind === "upstream") {
          setService(event.service);
          setRequestId(event.requestId);
        } else if (event.kind === "ok") {
          setService(null);
          setRequestId(undefined);
        }
      }),
    [],
  );

  if (service === null) return null;

  return (
    <div className="global-banner upstream" role="alert">
      <span className="global-banner-text">
        {service === "gcs"
          ? "The cache service is currently unreachable."
          : "CAVE is currently unreachable. Try again shortly."}
      </span>
      {requestId && <span className="global-banner-request-id">Error id: {requestId}</span>}
      <button
        type="button"
        className="global-banner-action"
        onClick={() => {
          // One invalidation, not a retry loop — if it fails again the
          // 503 handler re-raises the banner.
          setService(null);
          queryClient.invalidateQueries();
        }}
        title="Re-run the failed requests once"
      >
        Retry
      </button>
      <button
        type="button"
        className="global-banner-dismiss"
        onClick={() => setService(null)}
        aria-label="Dismiss"
        title="Dismiss"
      >
        ✕
      </button>
    </div>
  );
}
