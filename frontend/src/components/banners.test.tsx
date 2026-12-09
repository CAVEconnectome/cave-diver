// @vitest-environment jsdom
/**
 * The two global banners plus the error boundary — the SPA's only
 * user-visible handling for "session gone", "upstream down", and "a panel
 * threw during render". Each was previously a blank page or a silent
 * failure, so these tests are the regression floor.
 *
 * `@vitest-environment jsdom` is set per-file rather than globally: the
 * rest of the suite is pure logic and runs faster in the default node
 * environment.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { act } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { notifyApiEvent, resetApiEvents } from "../api/client";
import { ErrorBoundary } from "./ErrorBoundary";
import { SessionExpiredBanner } from "./SessionExpiredBanner";
import { UpstreamUnavailableBanner } from "./UpstreamUnavailableBanner";

// React 18 gates `act()` on this flag. There is no global vitest setup
// file in this project (tests are otherwise environment-free), so set it
// here rather than adding config the rest of the suite doesn't need.
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

beforeEach(() => {
  resetApiEvents();
});

afterEach(() => {
  cleanup();
  resetApiEvents();
  vi.restoreAllMocks();
});

function withQueryClient(node: React.ReactNode, client = new QueryClient()) {
  return <QueryClientProvider client={client}>{node}</QueryClientProvider>;
}

describe("SessionExpiredBanner", () => {
  it("renders nothing until an auth event arrives", () => {
    render(<SessionExpiredBanner />);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows the expiry message and a sign-in button on 401", () => {
    render(<SessionExpiredBanner />);
    act(() => notifyApiEvent({ kind: "auth", status: 401, message: null }));

    expect(screen.getByRole("alert").textContent).toContain(
      "Your session has expired. Sign in again.",
    );
    expect(screen.getByTitle("Reload to sign in again")).toBeTruthy();
  });

  it("shows the access message and NO reload button on 403", () => {
    // A reload can't fix a permissions problem; offering one invites a
    // pointless loop.
    render(<SessionExpiredBanner />);
    act(() => notifyApiEvent({ kind: "auth", status: 403, message: null }));

    expect(screen.getByRole("alert").textContent).toContain(
      "You don't have access to this dataset.",
    );
    expect(screen.queryByTitle("Reload to sign in again")).toBeNull();
  });

  it("does not react to upstream events", () => {
    render(<SessionExpiredBanner />);
    act(() => notifyApiEvent({ kind: "upstream", service: "cave", message: null }));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows the backend request id when the event carries one", () => {
    // The id is the only handle a user has on the failing request when
    // they report the problem; if it stops rendering nobody notices until
    // an operator can't find the log line.
    render(<SessionExpiredBanner />);
    act(() =>
      notifyApiEvent({ kind: "auth", status: 401, message: null, requestId: "req-abc123" }),
    );
    expect(screen.getByRole("alert").textContent).toContain("Error id: req-abc123");
  });

  it("omits the id line when the event has none", () => {
    render(<SessionExpiredBanner />);
    act(() => notifyApiEvent({ kind: "auth", status: 401, message: null }));
    expect(screen.getByRole("alert").textContent).not.toContain("Error id");
  });
});

describe("UpstreamUnavailableBanner", () => {
  it("names CAVE for service=cave", () => {
    render(withQueryClient(<UpstreamUnavailableBanner />));
    act(() => notifyApiEvent({ kind: "upstream", service: "cave", message: null }));
    expect(screen.getByRole("alert").textContent).toContain(
      "CAVE is currently unreachable. Try again shortly.",
    );
  });

  it("names the cache for service=gcs", () => {
    render(withQueryClient(<UpstreamUnavailableBanner />));
    act(() => notifyApiEvent({ kind: "upstream", service: "gcs", message: null }));
    expect(screen.getByRole("alert").textContent).toContain(
      "The cache service is currently unreachable.",
    );
  });

  it("shows the backend request id when the event carries one", () => {
    render(withQueryClient(<UpstreamUnavailableBanner />));
    act(() =>
      notifyApiEvent({
        kind: "upstream",
        service: "cave",
        message: null,
        requestId: "req-xyz789",
      }),
    );
    expect(screen.getByRole("alert").textContent).toContain("Error id: req-xyz789");
  });

  it("auto-hides on a subsequent ok event", () => {
    render(withQueryClient(<UpstreamUnavailableBanner />));
    act(() => notifyApiEvent({ kind: "upstream", service: "cave", message: null }));
    expect(screen.queryByRole("alert")).not.toBeNull();

    act(() => notifyApiEvent({ kind: "ok" }));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("Retry invalidates once on the app's QueryClient and hides the banner", () => {
    const client = new QueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries").mockReturnValue(
      Promise.resolve(),
    );
    render(withQueryClient(<UpstreamUnavailableBanner />, client));
    act(() => notifyApiEvent({ kind: "upstream", service: "cave", message: null }));

    fireEvent.click(screen.getByText("Retry"));
    expect(invalidate).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("ErrorBoundary", () => {
  function Boom(): React.ReactElement {
    throw new Error("kaboom");
  }

  it("renders its fallback instead of propagating a render throw", () => {
    // React logs the caught error; silence it so the suite output stays
    // readable, and assert we logged it ourselves.
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
    render(
      <ErrorBoundary label="plot">
        <Boom />
      </ErrorBoundary>,
    );

    expect(screen.getByRole("alert").textContent).toContain(
      "Something went wrong in this plot.",
    );
    expect(screen.getByText("kaboom")).toBeTruthy();
    expect(consoleError).toHaveBeenCalled();
  });

  it("renders children normally when nothing throws", () => {
    render(
      <ErrorBoundary>
        <p>fine</p>
      </ErrorBoundary>,
    );
    expect(screen.getByText("fine")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("Reload panel clears the boundary state and re-renders the child", () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    let shouldThrow = true;
    function Flaky() {
      if (shouldThrow) throw new Error("transient");
      return <p>recovered</p>;
    }

    render(
      <ErrorBoundary>
        <Flaky />
      </ErrorBoundary>,
    );
    expect(screen.getByRole("alert")).toBeTruthy();

    shouldThrow = false;
    fireEvent.click(screen.getByText("Reload panel"));
    expect(screen.getByText("recovered")).toBeTruthy();
  });
});
