/**
 * `apiFetch` contract tests.
 *
 * Two things here are load-bearing for a deployed session and invisible
 * locally (dev runs with `CDV_DEV_AUTH_BYPASS=1`):
 *
 *   1. `X-Requested-With`. middle-auth-client classifies a request as
 *      programmatic only if it carries `Authorization`, `X-Requested-With`,
 *      or `Origin`. Browsers omit `Origin` on same-origin GETs, so without
 *      this header an expired cookie turned a GET into a 302 to the login
 *      page — the SPA then either hit a CORS failure or tried to
 *      `resp.json()` an HTML page. Losing this header regresses silently.
 *   2. The connection-event bus. The two global banners are the only
 *      surface for "session gone" / "upstream down"; if `apiFetch` stops
 *      notifying, they simply never appear.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  ApiCallError,
  apiFetch,
  notifyApiEvent,
  resetApiEvents,
  subscribeApiEvents,
  type ApiEvent,
} from "./client";

function jsonResponse(status: number, body: unknown): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  } as Response;
}

let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  resetApiEvents();
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
  resetApiEvents();
});

describe("apiFetch request shape", () => {
  it("sends X-Requested-With on every request", async () => {
    fetchMock.mockResolvedValue(jsonResponse(200, { ok: true }));
    await apiFetch("/api/v1/healthz");
    const [, init] = fetchMock.mock.calls[0];
    expect(init.headers["X-Requested-With"]).toBe("XMLHttpRequest");
    // The cookie still has to ride along — the header replaces neither
    // credentials nor the cookie-based auth model.
    expect(init.credentials).toBe("include");
  });

  it("keeps the header on POSTs alongside Content-Type", async () => {
    fetchMock.mockResolvedValue(jsonResponse(200, {}));
    await apiFetch("/api/v1/thing", { method: "POST", body: { a: 1 } });
    const [, init] = fetchMock.mock.calls[0];
    expect(init.headers["X-Requested-With"]).toBe("XMLHttpRequest");
    expect(init.headers["Content-Type"]).toBe("application/json");
  });
});

describe("connection events", () => {
  it("fires an auth event on 401 and still throws", async () => {
    const seen: ApiEvent[] = [];
    subscribeApiEvents((e) => seen.push(e));
    fetchMock.mockResolvedValue(
      jsonResponse(401, { code: "unauthorized", message: "token expired" }),
    );

    await expect(apiFetch("/api/v1/thing")).rejects.toBeInstanceOf(ApiCallError);
    expect(seen).toEqual([
      { kind: "auth", status: 401, message: "token expired" },
    ]);
  });

  it("distinguishes 403 from 401", async () => {
    const seen: ApiEvent[] = [];
    subscribeApiEvents((e) => seen.push(e));
    fetchMock.mockResolvedValue(jsonResponse(403, { code: "forbidden", message: "no" }));

    await expect(apiFetch("/api/v1/thing")).rejects.toThrow();
    expect(seen[0]).toMatchObject({ kind: "auth", status: 403 });
  });

  it("fires an upstream event for code upstream_unavailable", async () => {
    const seen: ApiEvent[] = [];
    subscribeApiEvents((e) => seen.push(e));
    fetchMock.mockResolvedValue(
      jsonResponse(503, {
        code: "upstream_unavailable",
        message: "CAVE timed out",
        details: { service: "cave", reason: "timeout" },
      }),
    );

    await expect(apiFetch("/api/v1/thing")).rejects.toThrow();
    expect(seen).toEqual([
      { kind: "upstream", service: "cave", message: "CAVE timed out" },
    ]);
  });

  it("carries the gcs service through", async () => {
    const seen: ApiEvent[] = [];
    subscribeApiEvents((e) => seen.push(e));
    fetchMock.mockResolvedValue(
      jsonResponse(503, {
        code: "upstream_unavailable",
        message: "bucket unreachable",
        details: { service: "gcs" },
      }),
    );
    await expect(apiFetch("/x")).rejects.toThrow();
    expect(seen[0]).toMatchObject({ kind: "upstream", service: "gcs" });
  });

  it("dedupes a burst of identical failures into one event", async () => {
    const seen: ApiEvent[] = [];
    subscribeApiEvents((e) => seen.push(e));
    fetchMock.mockResolvedValue(
      jsonResponse(503, {
        code: "upstream_unavailable",
        message: "down",
        details: { service: "cave" },
      }),
    );

    // The workspace fires several queries at once; all fail the same way.
    await Promise.all(
      [1, 2, 3, 4].map((i) => apiFetch(`/api/v1/thing/${i}`).catch(() => null)),
    );
    expect(seen.filter((e) => e.kind === "upstream")).toHaveLength(1);
  });

  it("emits ok on the first success after an upstream failure, then stops", async () => {
    const seen: ApiEvent[] = [];
    subscribeApiEvents((e) => seen.push(e));
    fetchMock.mockResolvedValue(
      jsonResponse(503, {
        code: "upstream_unavailable",
        message: "down",
        details: { service: "cave" },
      }),
    );
    await apiFetch("/x").catch(() => null);

    fetchMock.mockResolvedValue(jsonResponse(200, {}));
    await apiFetch("/y");
    await apiFetch("/z");

    // Exactly one recovery event — the second success is on the cheap path
    // (the outstanding flag is already cleared) and notifies nothing.
    expect(seen.filter((e) => e.kind === "ok")).toHaveLength(1);
  });

  it("does not notify on a plain success", async () => {
    const seen: ApiEvent[] = [];
    subscribeApiEvents((e) => seen.push(e));
    fetchMock.mockResolvedValue(jsonResponse(200, {}));
    await apiFetch("/x");
    expect(seen).toEqual([]);
  });

  it("does not notify for an unrelated error status", async () => {
    const seen: ApiEvent[] = [];
    subscribeApiEvents((e) => seen.push(e));
    fetchMock.mockResolvedValue(jsonResponse(422, { code: "bad_request", message: "no" }));
    await expect(apiFetch("/x")).rejects.toThrow();
    expect(seen).toEqual([]);
  });

  it("unsubscribes cleanly", () => {
    const seen: ApiEvent[] = [];
    const off = subscribeApiEvents((e) => seen.push(e));
    off();
    notifyApiEvent({ kind: "auth", status: 401, message: null });
    expect(seen).toEqual([]);
  });

  it("survives a throwing subscriber", () => {
    const seen: ApiEvent[] = [];
    subscribeApiEvents(() => {
      throw new Error("bad listener");
    });
    subscribeApiEvents((e) => seen.push(e));
    expect(() =>
      notifyApiEvent({ kind: "auth", status: 401, message: null }),
    ).not.toThrow();
    expect(seen).toHaveLength(1);
  });
});
