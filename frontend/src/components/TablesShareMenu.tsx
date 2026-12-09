/**
 * Share / Save affordance for `/tables/:name`. Mirrors ShareMenu
 * (connectivity) and ExplorerShareMenu (explorer): Copy query link, Copy
 * recipe link, Save as my recipe, plus the YAML download/upload row.
 *
 * The three share menus are deliberately NOT generalized into one
 * component. Each differs in what it captures (the explorer's Selection
 * bag; this one's table name), its strip list, its "has content" rule and
 * its route gate — five kind-specific props, which is more coupling than
 * the ~60 shared lines are worth.
 *
 * Mounted in the global Sidebar for layout parity, which is why the table
 * name comes from `tableNameFromPath` rather than `useParams`: this
 * component renders outside the `/tables/:name` route.
 */
import { useState } from "react";
import { useLocation, useSearchParams } from "react-router-dom";

import { tableNameFromPath } from "../hooks/useViewSnapshot";
import { tablesAdapter } from "../tours/adapters/tablesAdapter";
import { newPersonalId, save as savePersonal } from "../tours/personalRecipes";
import {
  buildQueryLink,
  buildRecipeLink,
  TABLES_RECIPE_STRIP_KEYS,
  TABLES_RECIPE_STRIP_PREFIXES,
} from "../tours/shareLinks";
import { useApplicableRecipeKinds } from "../tours/useApplicableRecipeKinds";
import { YamlActionsRow } from "./YamlActionsRow";

interface Props {
  ds: string;
}

export function TablesShareMenu({ ds }: Props) {
  const [searchParams] = useSearchParams();
  const { pathname } = useLocation();
  const [showSaveForm, setShowSaveForm] = useState(false);
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [copied, setCopied] = useState<"query" | "recipe" | null>(null);
  const [savedFlash, setSavedFlash] = useState(false);
  const applicableKinds = useApplicableRecipeKinds();
  const table = tableNameFromPath(pathname);

  // Table-browser only, and only on a *specific* table: `/tables` (the
  // catalog) has no view state to save.
  if (!applicableKinds.has("tables") || applicableKinds.size !== 1 || !table) {
    return null;
  }

  const meta = { id: "tmp", title: "tmp", extras: { table } };
  const hasContent = tablesAdapter.urlHasContent(searchParams, meta);

  const buildRecipe = (recipeTitle: string) =>
    tablesAdapter.parseFromUrl(searchParams, {
      id: newPersonalId(),
      title: recipeTitle,
      description: description.trim() || undefined,
      extras: { table },
    });

  const onCopy = async (kind: "query" | "recipe") => {
    const link =
      kind === "query"
        ? buildQueryLink()
        : buildRecipeLink(
            searchParams,
            TABLES_RECIPE_STRIP_KEYS,
            TABLES_RECIPE_STRIP_PREFIXES,
          );
    try {
      await navigator.clipboard.writeText(link);
    } catch {
      window.prompt("Copy link:", link);
      return;
    }
    setCopied(kind);
    window.setTimeout(() => setCopied((c) => (c === kind ? null : c)), 1500);
  };

  const onSave = (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = title.trim();
    if (!trimmed) return;
    savePersonal(ds, buildRecipe(trimmed));
    setTitle("");
    setDescription("");
    setShowSaveForm(false);
    setSavedFlash(true);
    window.setTimeout(() => setSavedFlash(false), 1500);
  };

  const onDownload = () => {
    if (!hasContent) return;
    const recipe = buildRecipe(title.trim() || `Table view: ${table}`);
    const yaml = tablesAdapter.toYaml(recipe);
    const blob = new Blob([yaml], { type: "application/x-yaml;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    // RecipeRegistry requires the filename stem to equal the recipe id.
    a.download = `${recipe.id}.yaml`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  };

  return (
    <details className="sidebar-share tables-share" open>
      <summary>Share / Save</summary>
      <div className="sidebar-share-actions">
        <button
          type="button"
          onClick={() => onCopy("query")}
          title={`Copy a URL that reproduces this view of ${table}`}
        >
          {copied === "query" ? "Copied!" : "Copy query link"}
        </button>
        <button
          type="button"
          onClick={() => onCopy("recipe")}
          title={`Copy a URL that applies this view of ${table} as a recipe`}
        >
          {copied === "recipe" ? "Copied!" : "Copy recipe link"}
        </button>
        <button
          type="button"
          onClick={() => setShowSaveForm((s) => !s)}
          disabled={!hasContent}
          className={savedFlash ? "is-saved-flash" : undefined}
          title={
            hasContent
              ? `Save this view of ${table}`
              : "Attach a table, filter, or sort before saving"
          }
        >
          {savedFlash ? "Saved!" : showSaveForm ? "Cancel" : "Save as my recipe"}
        </button>
        {showSaveForm && (
          <form className="sidebar-share-form" onSubmit={onSave}>
            <label>
              Title
              <input
                type="text"
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                placeholder={`My ${table} view`}
                autoFocus
                required
              />
            </label>
            <label>
              Description (optional)
              <textarea
                value={description}
                onChange={(e) => setDescription(e.target.value)}
                rows={2}
                placeholder="What this view is good for"
              />
            </label>
            <button
              type="submit"
              disabled={!title.trim()}
              title="Save this table view to your personal recipes for this datastack"
            >
              Save
            </button>
          </form>
        )}
        <YamlActionsRow
          ds={ds}
          onDownload={onDownload}
          downloadDisabled={!hasContent}
          downloadTitle={
            hasContent
              ? `Download this view of ${table} as YAML`
              : "Configure the view before downloading"
          }
          onUploaded={() => {
            setSavedFlash(true);
            window.setTimeout(() => setSavedFlash(false), 1500);
          }}
        />
      </div>
    </details>
  );
}
