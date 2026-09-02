import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter, Route, Routes } from "react-router-dom";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { SessionExpiredBanner } from "./components/SessionExpiredBanner";
import { UpstreamUnavailableBanner } from "./components/UpstreamUnavailableBanner";
import { ExamplesPage } from "./components/ExamplesPage";
import { LandingPage } from "./components/LandingPage";
import { NeuronView } from "./components/NeuronView";
import { NotFound } from "./components/NotFound";
import { TableRowsView } from "./components/TableRowsView";
import { TableView } from "./components/TableView";
import { Workspace } from "./components/Workspace";
import { FeatureExplorer } from "./components/explore/FeatureExplorer";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: 0,
      refetchOnWindowFocus: false,
    },
  },
});

export function App() {
  return (
    <QueryClientProvider client={queryClient}>
      {/* Global connection banners. Mounted outside the router so they
          survive navigation, and inside the QueryClientProvider so the
          upstream banner's Retry reuses the app's single QueryClient
          rather than constructing a second one. */}
      <SessionExpiredBanner />
      <UpstreamUnavailableBanner />
      <BrowserRouter
        // App is served under a path prefix (BASE_URL, e.g. "/cave-diver/").
        // react-router wants a basename without a trailing slash.
        basename={import.meta.env.BASE_URL.replace(/\/$/, "") || "/"}
        future={{
          v7_startTransition: true,
          v7_relativeSplatPath: true,
        }}
      >
        {/* Page-level containment: a render throw anywhere in a route
            subtree used to blank the whole site. Inside the router so the
            fallback's "Reload page" keeps the current URL. */}
        <ErrorBoundary label="page">
          <Routes>
            <Route path="/" element={<Workspace />}>
              <Route index element={<LandingPage />} />
              <Route path="neuron" element={<NeuronView />} />
              <Route path="tables" element={<TableView />} />
              <Route path="tables/:name" element={<TableRowsView />} />
              <Route path="examples" element={<ExamplesPage />} />
              <Route path="explore" element={<FeatureExplorer />} />
              {/* Catch-all inside the Workspace shell so the sidebar +
                  breadcrumb stay rendered around the 404 message —
                  makes recovery (typing a new id, going to tables) feel
                  continuous rather than dropping the user onto a bare
                  error page. */}
              <Route path="*" element={<NotFound />} />
            </Route>
          </Routes>
        </ErrorBoundary>
      </BrowserRouter>
    </QueryClientProvider>
  );
}
