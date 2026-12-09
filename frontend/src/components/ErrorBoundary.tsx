import { Component, type ErrorInfo, type ReactNode } from "react";

interface Props {
  children: ReactNode;
  /** Short noun for the failing surface, e.g. "plot" or "scatter".
   *  Only affects the fallback copy. */
  label?: string;
  /** Optional custom fallback. Receives a reset callback so a bespoke
   *  fallback can still offer "try again". */
  fallback?: (reset: () => void) => ReactNode;
}

interface State {
  error: Error | null;
}

/**
 * Render-time error containment.
 *
 * Without a boundary anywhere in the tree, a single throw inside a plot
 * or the deck.gl scatter unmounts the whole SPA and leaves a blank page —
 * the user loses their URL-encoded view state along with it. Boundaries
 * are mounted at two altitudes:
 *
 *   page level  — around `<Routes>` in `App`, so a broken route still
 *                 leaves the browser chrome and the URL intact.
 *   panel level — around the plot rail / dynamic plot panels / the
 *                 universe scatter, the surfaces that render third-party
 *                 canvases (plotly, deck.gl) over user-shaped data and
 *                 are therefore the realistic throw sites.
 *
 * "Reload panel" clears the boundary state and re-renders the children;
 * that is enough when the throw came from a transient prop (a column
 * whose data arrived half-loaded). "Reload page" is the escape hatch when
 * it doesn't.
 */
export class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    // Keep the stack in the console — there is no error-reporting sink
    // in this deployment, and a swallowed stack makes these unfixable.
    console.error("Render error caught by ErrorBoundary:", error, info.componentStack);
  }

  reset = () => {
    this.setState({ error: null });
  };

  render() {
    if (this.state.error === null) return this.props.children;
    if (this.props.fallback) return this.props.fallback(this.reset);
    const what = this.props.label ? `this ${this.props.label}` : "this panel";
    return (
      <div className="error-boundary" role="alert">
        <p className="error-boundary-message">Something went wrong in {what}.</p>
        <p className="error-boundary-detail">{this.state.error.message}</p>
        <div className="error-boundary-actions">
          <button type="button" onClick={this.reset}>
            Reload panel
          </button>
          <button
            type="button"
            className="error-boundary-link"
            onClick={() => window.location.reload()}
          >
            Reload page
          </button>
        </div>
      </div>
    );
  }
}
