/**
 * Hook that returns the set of recipe kinds applicable to the current
 * route. Drives Sidebar's per-route filtering and LandingPage's
 * (which shows everything but tags each card with its kind chip).
 *
 * Centralizing the policy here keeps each view unaware of recipe
 * kinds — the view declares its route, the hook decides what kinds
 * apply. Adding a new view + kind = update this map; consumers
 * don't change.
 */
import { useLocation } from "react-router-dom";

import type { RecipeKind } from "../api/types";
import { type ViewFamily, pathFamily } from "../hooks/useViewSnapshot";
import { ALL_KINDS } from "./adapters/registry";

/** Keyed by view *family*, not by exact pathname.
 *
 *  `/tables/:name` is a dynamic route, so an exact-pathname map never
 *  matched it — `/tables/syn_v1` is not `"/tables"`. `pathFamily` already
 *  collapses `/tables` and `/tables/*` to one family for the view-snapshot
 *  layer, so reusing it keeps one definition of "which view am I in". */
const FAMILY_TO_KINDS: Record<ViewFamily, RecipeKind[]> = {
  neuron: ["connectivity"],
  explore: ["explorer"],
  tables: ["tables"],
};

export function useApplicableRecipeKinds(): Set<RecipeKind> {
  const { pathname } = useLocation();
  // Landing shows everything — the page renders a kind chip per card so the
  // user can tell which view a recipe opens in.
  if (pathname === "/") return new Set(ALL_KINDS);
  const family = pathFamily(pathname);
  return new Set(family ? FAMILY_TO_KINDS[family] : []);
}
