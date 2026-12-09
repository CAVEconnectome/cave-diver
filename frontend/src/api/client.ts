// Tiny fetch wrapper:
//   - Sends `credentials: "include"` so the middle-auth cookie rides along.
//     The cookie is set by middle-auth-client during the initial SPA-shell
//     load (see backend `_register_spa` in `api/__init__.py`); the SPA
//     itself never handles the token directly.
//   - Sends `X-Requested-With: XMLHttpRequest` so middle-auth-client
//     classifies every call as programmatic. It treats a request as
//     programmatic only if it carries `Authorization`, `X-Requested-With`,
//     or `Origin` — and browsers omit `Origin` on a same-origin GET. Without
//     the header an expired cookie on a GET gets a 302 to the login page
//     (which either fails CORS or returns HTML that blows up `resp.json()`),
//     while POSTs got a clean 401. The header makes both return 401 JSON.
//   - Throws an ApiCallError so TanStack Query surfaces a useful message.
//   - Publishes coarse connection events (auth lost, upstream unreachable,
//     recovered) on a module-level bus so a single banner can react without
//     every call site threading error state around. See `subscribeApiEvents`.

import type { ApiError } from "./types";

/** Header the backend stamps on *every* response, success or failure. */
const REQUEST_ID_HEADER = "X-Request-Id";

/**
 * The correlation id for one request, so a user-reported failure can be
 * grepped straight out of the backend logs.
 *
 * The body is preferred over the header: an error body's
 * `details.request_id` is minted by the same handler that wrote the log
 * line, whereas the header can in principle be rewritten by a proxy on
 * the way back. The header is the fallback for failures with no JSON body
 * at all (a 502 from the ingress, an HTML error page), which is exactly
 * the case where an id is most useful.
 */
function readRequestId(body: ApiError | null, resp: Response): string | undefined {
  const fromBody = body?.details?.request_id;
  if (typeof fromBody === "string" && fromBody !== "") return fromBody;
  const fromHeader = resp.headers?.get(REQUEST_ID_HEADER);
  return fromHeader ? fromHeader : undefined;
}

export class ApiCallError extends Error {
  status: number;
  body: ApiError | null;
  /** See `readRequestId`. Undefined when neither body nor header carried
   *  one — error surfaces must treat it as optional. */
  requestId: string | undefined;
  constructor(status: number, body: ApiError | null, requestId?: string) {
    super(body?.message ?? `HTTP ${status}`);
    this.status = status;
    this.body = body;
    this.requestId = requestId;
  }
}

// ---- connection event bus --------------------------------------------------

/**
 * Coarse connection-health events, consumed by the two global banners
 * (`SessionExpiredBanner`, `UpstreamUnavailableBanner`).
 *
 *   auth     — a 401 (session expired) or 403 (no access to this dataset).
 *              Terminal: only a reload / re-auth clears it.
 *   upstream — the backend answered 503 `upstream_unavailable`; a
 *              dependency (CAVE or the GCS cache) is down, not the app.
 *   ok       — a request succeeded *after* an `upstream` event, so the
 *              dependency is back and the banner should hide. Emitted only
 *              while an upstream banner could be showing, so the success
 *              path costs one boolean check.
 */
export type ApiEvent =
  | {
      kind: "auth";
      status: number;
      message: string | null;
      requestId?: string;
      /** Set on a 403 `missing_tos`: the auth server's accept form for
       *  the terms of service standing between the user and the dataset. */
      tosUrl?: string;
    }
  | { kind: "upstream"; service: string; message: string | null; requestId?: string }
  | { kind: "ok" };

type ApiEventListener = (event: ApiEvent) => void;

const listeners = new Set<ApiEventListener>();

/**
 * Subscribe to connection events. Returns an unsubscribe function, so a
 * React effect can `return subscribeApiEvents(fn)` directly.
 */
export function subscribeApiEvents(listener: ApiEventListener): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/** Dedupe window: a burst of parallel queries all failing the same way
 *  (the common case — the workspace fires several requests at once) should
 *  raise one banner, not one per request. */
const DEDUPE_MS = 3000;
const lastFired = new Map<string, number>();

/** True while an `upstream` event is outstanding. Gates the success-path
 *  notification so the happy path stays allocation-free. */
let upstreamOutstanding = false;

export function notifyApiEvent(event: ApiEvent): void {
  const key =
    event.kind === "auth"
      ? `auth:${event.status}:${event.tosUrl ? "tos" : ""}`
      : event.kind === "upstream"
        ? `upstream:${event.service}`
        : "ok";
  const now = Date.now();
  const prev = lastFired.get(key);
  if (prev !== undefined && now - prev < DEDUPE_MS) return;
  lastFired.set(key, now);

  if (event.kind === "upstream") {
    upstreamOutstanding = true;
  } else if (event.kind === "ok") {
    upstreamOutstanding = false;
    // A recovery clears the upstream dedupe stamps so a relapse raises the
    // banner again immediately rather than waiting out the window.
    for (const k of [...lastFired.keys()]) {
      if (k.startsWith("upstream:")) lastFired.delete(k);
    }
  }

  for (const listener of listeners) {
    try {
      listener(event);
    } catch {
      // A broken subscriber must not break the fetch that notified it.
    }
  }
}

/** Test seam — drops subscribers and dedupe state. */
export function resetApiEvents(): void {
  listeners.clear();
  lastFired.clear();
  upstreamOutstanding = false;
}

interface RequestOptions {
  method?: "GET" | "POST";
  body?: unknown;
  query?: Record<string, string | number | undefined | null>;
  signal?: AbortSignal;
}

export async function apiFetch<T>(path: string, opts: RequestOptions = {}): Promise<T> {
  const headers: Record<string, string> = {
    // Marks the call programmatic for middle-auth-client — see the header
    // note at the top of this file.
    "X-Requested-With": "XMLHttpRequest",
  };
  // The app is served under a path prefix (BASE_URL, e.g. "/cave-diver/").
  // Call sites pass root-relative paths like "/api/v1/..."; prepend the
  // prefix here so the prefix lives in exactly one place. BASE_URL always
  // ends in "/", so strip it before joining to avoid a double slash.
  let url = import.meta.env.BASE_URL.replace(/\/$/, "") + path;
  if (opts.query) {
    const search = new URLSearchParams();
    for (const [k, v] of Object.entries(opts.query)) {
      if (v !== undefined && v !== null && v !== "") search.set(k, String(v));
    }
    const qs = search.toString();
    if (qs) url += `?${qs}`;
  }
  if (opts.body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  const resp = await fetch(url, {
    method: opts.method ?? "GET",
    headers,
    credentials: "include",
    body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
    signal: opts.signal,
  });
  if (!resp.ok) {
    let body: ApiError | null = null;
    try {
      body = await resp.json();
    } catch {
      // ignore
    }
    const requestId = readRequestId(body, resp);
    if (resp.status === 401 || resp.status === 403) {
      const tosUrl =
        body?.code === "missing_tos" && typeof body.details?.tos_form_url === "string"
          ? body.details.tos_form_url
          : undefined;
      notifyApiEvent({
        kind: "auth",
        status: resp.status,
        message: body?.message ?? null,
        requestId,
        tosUrl,
      });
    } else if (body?.code === "upstream_unavailable") {
      const service =
        typeof body.details?.service === "string" ? body.details.service : "cave";
      notifyApiEvent({
        kind: "upstream",
        service,
        message: body.message ?? null,
        requestId,
      });
    }
    throw new ApiCallError(resp.status, body, requestId);
  }
  if (upstreamOutstanding) notifyApiEvent({ kind: "ok" });
  return resp.json() as Promise<T>;
}
