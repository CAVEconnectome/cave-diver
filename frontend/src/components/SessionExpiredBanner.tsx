import { useEffect, useState } from "react";
import { subscribeApiEvents } from "../api/client";

/**
 * Global banner for lost authorization.
 *
 * Two distinct cases, deliberately worded apart because the recovery
 * differs:
 *
 *   401 — the middle-auth cookie expired. Reloading hits the auth-gated
 *         `index.html`, which triggers the middle-auth login redirect and
 *         drops the user back here afterwards. So we offer a reload button.
 *   403 — authenticated, but not permitted on this dataset. A reload
 *         changes nothing, so there is no button: the user has to pick a
 *         different datastack or get access granted.
 *   403 `missing_tos` — permitted once the dataset's terms of service are
 *         accepted. The backend supplies the auth server's accept form;
 *         we link to it with a redirect back to the current view.
 *
 * Mounted once, in `App`. There is deliberately no retry and no automatic
 * reload — an auto-reload on 401 races the login redirect into a loop.
 */
export function SessionExpiredBanner() {
  const [status, setStatus] = useState<number | null>(null);
  // The backend's correlation id for the failing request, when it sent
  // one. Shown so a user reporting "it says my session expired" can quote
  // an id that finds the exact log line.
  const [requestId, setRequestId] = useState<string | undefined>(undefined);
  const [tosUrl, setTosUrl] = useState<string | undefined>(undefined);

  useEffect(
    () =>
      subscribeApiEvents((event) => {
        if (event.kind === "auth") {
          setStatus(event.status);
          setRequestId(event.requestId);
          // A pending terms-of-service is the more actionable message: a
          // plain 403 arriving alongside it must not hide the accept link.
          setTosUrl((prev) => event.tosUrl ?? (event.status === 403 ? prev : undefined));
        }
      }),
    [],
  );

  if (status === null) return null;

  const forbidden = status === 403;
  return (
    <div className="global-banner auth" role="alert">
      <span className="global-banner-text">
        {tosUrl
          ? "This dataset requires accepting its terms of service."
          : forbidden
            ? "You don't have access to this dataset."
            : "Your session has expired. Sign in again."}
      </span>
      {requestId && <span className="global-banner-request-id">Error id: {requestId}</span>}
      {tosUrl && (
        <a
          className="global-banner-action"
          href={`${tosUrl}?redirect=${encodeURIComponent(window.location.href)}`}
        >
          Review terms
        </a>
      )}
      {!forbidden && (
        <button
          type="button"
          className="global-banner-action"
          onClick={() => window.location.reload()}
          title="Reload to sign in again"
        >
          Sign in
        </button>
      )}
      <button
        type="button"
        className="global-banner-dismiss"
        onClick={() => setStatus(null)}
        aria-label="Dismiss"
        title="Dismiss"
      >
        ✕
      </button>
    </div>
  );
}
