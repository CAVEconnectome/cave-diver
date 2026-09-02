/**
 * Deployment-format YAML serialization for connectivity recipes.
 *
 * RecipeRegistry consumes one versioned recipe at the document root, so the
 * downloaded file can be placed directly at
 * `config/recipes/<datastack>/<id>.yaml`. Explorer export uses the same
 * js-yaml serializer in its adapter; keeping both on the shared library avoids
 * format drift between the two recipe kinds.
 */
import { dump as yamlDump, JSON_SCHEMA } from "js-yaml";

import type { ConnectivityRecipe } from "../api/types";

export function recipeToYaml(recipe: ConnectivityRecipe): string {
  return yamlDump(
    {
      version: 1,
      kind: recipe.kind,
      id: recipe.id,
      title: recipe.title,
      description: recipe.description || undefined,
      decoration_tables: nonEmpty(recipe.decoration_tables),
      plots: nonEmpty(recipe.plots),
      cells: recipe.cells || undefined,
      hide: nonEmpty(recipe.hide),
      show: nonEmpty(recipe.show),
      coll: nonEmpty(recipe.coll),
    },
    { schema: JSON_SCHEMA, sortKeys: false, lineWidth: 120 },
  );
}

function nonEmpty<T>(items: T[] | undefined): T[] | undefined {
  return items && items.length > 0 ? items : undefined;
}
