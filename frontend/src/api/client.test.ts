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

/** `headers` mirrors the real `Response.headers` closely enough for the
 *  request-id lookup: case-insensitive `get`, `null` when absent. */
function jsonResponse(
  status: number,
  body: unknown,
  headers: Record<string, string> = {},
): Response {
  const lower = new Map(
    Object.entries(headers).map(([k, v]) => [k.toLowerCase(), v]),
  );
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
    headers: { get: (name: string) => lower.get(name.toLowerCase()) ?? null },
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

describe("ApiCallError.requestId", () => {
  // The whole point of the id is that a user can read it off the screen
  // and an operator can grep it. If `apiFetch` stops attaching it, every
  // error surface silently loses its only handle on the failing request.
  async function failWith(
    status: number,
    body: unknown,
    headers?: Record<string, string>,
  ): Promise<ApiCallError> {
    fetchMock.mockResolvedValue(jsonResponse(status, body, headers));
    try {
      await apiFetch("/api/v1/thing");
    } catch (e) {
      return e as ApiCallError;
    }
    throw new Error("expected apiFetch to reject");
  }

  it("reads the id from the error body's details", async () => {
    const err = await failWith(500, {
      code: "internal",
      message: "boom",
      details: { request_id: "req-body-1" },
    });
    expect(err.requestId).toBe("req-body-1");
  });

  it("falls back to the X-Request-Id header when the body has none", async () => {
    const err = await failWith(
      503,
      { code: "upstream_unavailable", message: "down", details: { service: "cave" } },
      { "X-Request-Id": "req-header-1" },
    );
    expect(err.requestId).toBe("req-header-1");
  });

  it("uses the header when there is no JSON body at all", async () => {
    // The ingress-returns-HTML case: `resp.json()` throws, so the header is
    // the only id available — and the case where an id helps most.
    fetchMock.mockResolvedValue({
      ok: false,
      status: 502,
      json: async () => {
        throw new SyntaxError("Unexpected token <");
      },
      headers: { get: () => "req-header-2" },
    } as unknown as Response);

    await expect(apiFetch("/x")).rejects.toMatchObject({ requestId: "req-header-2" });
  });

  it("prefers the body id over the header", async () => {
    // The body id is minted by the handler that wrote the log line; a
    // proxy can rewrite the header on the way back.
    const err = await failWith(
      500,
      { code: "internal", message: "boom", details: { request_id: "req-body-2" } },
      { "X-Request-Id": "req-header-3" },
    );
    expect(err.requestId).toBe("req-body-2");
  });

  it("is undefined when neither body nor header carries one", async () => {
    const err = await failWith(422, { code: "bad_request", message: "no" });
    expect(err.requestId).toBeUndefined();
  });

  it("ignores a non-string or empty request_id in the body", async () => {
    expect(
      (await failWith(500, { code: "internal", message: "b", details: { request_id: 7 } }))
        .requestId,
    ).toBeUndefined();
    expect(
      (await failWith(500, {
        code: "internal",
        message: "b",
        details: { request_id: "" },
      })).requestId,
    ).toBeUndefined();
  });

  it("carries the id onto the auth and upstream connection events", async () => {
    // The global banners render the id, and they only ever see the event —
    // never the ApiCallError.
    const seen: ApiEvent[] = [];
    subscribeApiEvents((e) => seen.push(e));

    await failWith(
      401,
      { code: "unauthorized", message: "expired" },
      { "X-Request-Id": "req-auth" },
    );
    await failWith(503, {
      code: "upstream_unavailable",
      message: "down",
      details: { service: "cave", request_id: "req-upstream" },
    });

    expect(seen[0]).toMatchObject({ kind: "auth", requestId: "req-auth" });
    expect(seen[1]).toMatchObject({ kind: "upstream", requestId: "req-upstream" });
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

  it("carries the accept-form url on a 403 missing_tos", async () => {
    const seen: ApiEvent[] = [];
    subscribeApiEvents((e) => seen.push(e));
    fetchMock.mockResolvedValue(
      jsonResponse(403, {
        code: "missing_tos",
        message: "Need to accept Terms of Service to access resource.",
        details: { tos_form_url: "https://auth.example/api/v1/tos/3/accept" },
      }),
    );

    await expect(apiFetch("/api/v1/thing")).rejects.toThrow();
    expect(seen[0]).toMatchObject({
      kind: "auth",
      status: 403,
      tosUrl: "https://auth.example/api/v1/tos/3/accept",
    });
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
