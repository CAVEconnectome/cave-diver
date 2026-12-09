/**
 * Two-stage cap policy for opening a set of segments in Neuroglancer.
 *
 * Shared by the Feature Explorer's "Open visible / Open selected" pills and
 * the table browser's `all` / `filtered` / `selected` action buttons. Both
 * ship a root-id set to `POST /links/segments`, and both can produce sets
 * far larger than a viewer can render: a filtered cell-type table is
 * routinely thousands of segments, and the table browser's slice can reach
 * 50k rows.
 *
 * The policy: load up to `NGL_LOADED_CAP` ids into the segmentation layer's
 * state, of which only `NGL_VISIBLE_CAP` render on arrival. The remainder
 * are present-but-hidden and toggleable inside Neuroglancer without
 * re-fetching, so one click still hands the user the whole set.
 *
 * This lives in one module on purpose. The caps are a *disclosure* as much
 * as a performance knob — `capForNgl` reports whether it truncated, and the
 * caller is expected to say so in the button label or tooltip. Two copies of
 * the policy in two views is how those disclosures drift apart.
 */
import { randomSubsample } from "../hooks/useNglLink";

/** Cells rendered on arrival. The rest load into the segmentation layer's
 *  state — toggleable inside NG without re-fetching — but the viewer
 *  doesn't try to build geometry for thousands of cells up front. */
export const NGL_VISIBLE_CAP = 20;

/** Total ids loaded into the NG state. Matches the backend's
 *  `_SEGMENTS_LINK_MAX_IDS`; anything past this is uniformly subsampled
 *  before the request leaves the SPA, so the caller never eats a 422
 *  `too_many_segments`. */
export const NGL_LOADED_CAP = 10000;

export interface NglScope {
  /** Ids to load into the NG state. */
  loaded: string[];
  /** Subset to render on arrival, or `undefined` when everything loaded
   *  should render (i.e. the loaded set fits under the visible cap). The
   *  request body omits the field in that case, which the backend reads as
   *  "render everything." */
  visible?: string[];
  /** True when `loaded` is smaller than the input — the link does NOT
   *  represent the full set and the UI must disclose it. */
  truncated: boolean;
  /** Size of the input set, before either cap. */
  total: number;
}

/**
 * Apply the two-stage cap to a root-id set.
 *
 * Pure apart from `randomSubsample`'s use of `Math.random`, which only
 * matters once a cap is exceeded.
 */
export function capForNgl(rootIds: string[]): NglScope {
  const total = rootIds.length;
  const loaded = randomSubsample(rootIds, NGL_LOADED_CAP);
  const visible =
    loaded.length > NGL_VISIBLE_CAP
      ? randomSubsample(loaded, NGL_VISIBLE_CAP)
      : undefined;
  return { loaded, visible, truncated: loaded.length < total, total };
}

/**
 * Human-readable disclosure for a capped scope, or `null` when nothing was
 * capped and the plain count tells the whole story.
 *
 * Kept next to the policy so the wording can't drift from the numbers.
 */
export function nglScopeTooltip(scope: NglScope): string | null {
  const parts: string[] = [];
  if (scope.truncated) {
    parts.push(
      `Only ${scope.loaded.length.toLocaleString()} of ` +
        `${scope.total.toLocaleString()} segments fit in one Neuroglancer ` +
        `link; the set was uniformly subsampled.`,
    );
  }
  if (scope.visible) {
    parts.push(
      `${scope.visible.length} render on arrival; the remaining ` +
        `${(scope.loaded.length - scope.visible.length).toLocaleString()} ` +
        `load hidden and can be toggled on inside Neuroglancer.`,
    );
  }
  return parts.length > 0 ? parts.join(" ") : null;
}
