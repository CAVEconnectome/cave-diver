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
 *
 * Mounted once, in `App`. There is deliberately no retry and no automatic
 * reload — an auto-reload on 401 races the login redirect into a loop.
 */
export function SessionExpiredBanner() {
  const [status, setStatus] = useState<number | null>(null);

  useEffect(
    () =>
      subscribeApiEvents((event) => {
        if (event.kind === "auth") setStatus(event.status);
      }),
    [],
  );

  if (status === null) return null;

  const forbidden = status === 403;
  return (
    <div className="global-banner auth" role="alert">
      <span className="global-banner-text">
        {forbidden
          ? "You don't have access to this dataset."
          : "Your session has expired. Sign in again."}
      </span>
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
