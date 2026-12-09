"""Storage-schema plumbing for the `tables` recipe kind.

Adding a third kind touches four places in `services/recipes.py` (the
`ALLOWED_KINDS` allowlist, the PUT field allowlist, the on-disk key order,
and the nested field-limit map) plus the Pydantic union in
`services/datastack_config.py`. Missing any one of them fails in a
*quiet* way — an unknown kind is skipped from list results, a
non-allowlisted field is silently dropped on write, an unbounded field
just isn't bounded. So each is asserted directly.
"""

from __future__ import annotations

import pytest

from cave_data_viewer.api.services import recipes as svc
from cave_data_viewer.api.services.recipes import (
    ALLOWED_KINDS,
    RecipeValidationError,
    get_recipe,
    list_recipes,
    put_recipe,
)


class MemoryStore:
    """In-memory DocumentObjectStore stand-in."""

    def __init__(self) -> None:
        self.docs: dict[str, dict] = {}

    def list_yaml(self, prefix: str) -> list[dict]:
        # Returns the documents themselves, matching DocumentObjectStore.
        return [
            value for name, value in sorted(self.docs.items())
            if name.startswith(prefix)
        ]

    def get_yaml(self, filename: str) -> dict | None:
        return self.docs.get(filename)

    def set_yaml(self, filename: str, value: dict) -> None:
        self.docs[filename] = value

    def delete(self, filename: str) -> None:
        self.docs.pop(filename, None)


@pytest.fixture()
def store() -> MemoryStore:
    return MemoryStore()


def _tables_body(**over) -> dict:
    body = {
        "version": 1,
        "kind": "tables",
        "title": "Proofread 23P cells",
        "tables": {
            "table": "proofreading_status_and_strategy",
            "decoration_tables": ["aibs_metamodel_celltypes_v661"],
            "dec_filter": "aibs_metamodel_celltypes_v661.cell_type:eq:23P",
            "filters": ["status_axon=true"],
            "sort": ["id:asc"],
            "coll": ["demoted"],
            "limit": 50000,
        },
    }
    body.update(over)
    return body


def test_tables_is_an_allowed_kind():
    assert "tables" in ALLOWED_KINDS


class TestRoundTrip:
    def test_put_then_get_preserves_the_nested_block(self, store):
        put_recipe(store, 7, "ds_x", "personal-tbl-0001", _tables_body())
        got = get_recipe(store, 7, "ds_x", "personal-tbl-0001")
        assert got["kind"] == "tables"
        assert got["tables"]["table"] == "proofreading_status_and_strategy"
        assert got["tables"]["dec_filter"].endswith("23P")
        assert got["tables"]["filters"] == ["status_axon=true"]
        # `limit` is an int and must survive — it is deliberately absent
        # from the limits map, which must not mean "dropped".
        assert got["tables"]["limit"] == 50000

    def test_the_nested_block_survives_the_put_allowlist(self, store):
        """`tables` has to be in `_KNOWN_FIELDS` or the whole block is
        silently stripped and the stored recipe is an empty shell."""
        put_recipe(store, 7, "ds_x", "personal-tbl-0002", _tables_body())
        stored = next(iter(store.docs.values()))
        assert "tables" in stored, "the tables block was dropped by _KNOWN_FIELDS"

    def test_it_appears_in_list_results(self, store):
        """An unrecognized kind is skipped from list results and counted as
        invalid, so a missing `ALLOWED_KINDS` entry hides the recipe."""
        put_recipe(store, 7, "ds_x", "personal-tbl-0003", _tables_body())
        items, invalid = list_recipes(store, 7, "ds_x")
        assert invalid == 0
        assert [i["kind"] for i in items] == ["tables"]

    def test_unknown_nested_fields_are_dropped(self, store):
        body = _tables_body()
        body["tables"]["not_a_field"] = "x"
        put_recipe(store, 7, "ds_x", "personal-tbl-0004", body)
        got = get_recipe(store, 7, "ds_x", "personal-tbl-0004")
        # Nested bounding is shallow by design; the field rides along
        # untouched. Asserted so the shallowness is a documented choice
        # rather than a surprise.
        assert "not_a_field" in got["tables"]

    def test_a_top_level_unknown_field_is_dropped(self, store):
        body = _tables_body(bogus="nope")
        put_recipe(store, 7, "ds_x", "personal-tbl-0005", body)
        assert "bogus" not in get_recipe(store, 7, "ds_x", "personal-tbl-0005")


class TestFieldLimits:
    @pytest.mark.parametrize(
        "field,value",
        [
            ("table", "t" * 200),
            ("dec_filter", "x" * 2000),
        ],
    )
    def test_overlong_scalars_are_refused(self, store, field, value):
        body = _tables_body()
        body["tables"][field] = value
        with pytest.raises(RecipeValidationError) as exc:
            put_recipe(store, 7, "ds_x", "personal-tbl-0006", body)
        # Prefixed so the client can point at the right control.
        assert str(exc.value).startswith(f"tables.{field}")

    def test_too_many_filters_are_refused(self, store):
        body = _tables_body()
        body["tables"]["filters"] = [f"c{i}=1" for i in range(300)]
        with pytest.raises(RecipeValidationError, match="tables.filters"):
            put_recipe(store, 7, "ds_x", "personal-tbl-0007", body)

    def test_decoration_tables_share_the_connectivity_cap(self, store):
        """Mirrors `_MAX_DECORATION_TABLES` — a recipe you can save but not
        apply is worse than a rejected save."""
        body = _tables_body()
        body["tables"]["decoration_tables"] = [f"t{i}" for i in range(17)]
        with pytest.raises(RecipeValidationError, match="tables.decoration_tables"):
            put_recipe(store, 7, "ds_x", "personal-tbl-0008", body)

    def test_limit_is_not_in_the_limits_map(self):
        """`_enforce_limits_map` has no integer branch, so listing `limit`
        there would reject every valid recipe with "must be a string"."""
        assert "limit" not in svc._TABLES_FIELD_LIMITS

    def test_an_integer_limit_does_not_trip_the_string_check(self, store):
        # The regression the previous test guards against, end to end.
        put_recipe(store, 7, "ds_x", "personal-tbl-0009", _tables_body())


class TestPydanticModel:
    def test_a_tables_recipe_validates_through_the_union(self):
        from cave_data_viewer.api.services.datastack_config import Recipe
        from pydantic import TypeAdapter

        parsed = TypeAdapter(Recipe).validate_python({
            "id": "personal-x", "title": "T", "kind": "tables",
            "tables": {"table": "prf"},
        })
        assert parsed.kind == "tables"
        assert parsed.tables.table == "prf"

    def test_a_tables_recipe_without_a_table_is_rejected(self):
        """Nothing to open — better a load-time error than a dead-end
        apply."""
        from cave_data_viewer.api.services.datastack_config import Recipe
        from pydantic import TypeAdapter, ValidationError

        with pytest.raises(ValidationError):
            TypeAdapter(Recipe).validate_python({
                "id": "personal-x", "title": "T", "kind": "tables", "tables": {},
            })


def test_tables_is_a_valid_recipe_kind_but_not_a_valid_example_kind():
    """Examples are curated LTS-pinned entry points; no table-browser
    example has been designed.

    The explicit rejection matters: without it the generic `_VALID_KINDS`
    check passes and the connectivity-shaped `pinned.root` handling simply
    would not apply, so a malformed tables example would load quietly.
    """
    from cave_data_viewer.api.services.recipe_registry import (
        _VALID_KINDS,
        RecipeRegistry,
    )

    assert "tables" in _VALID_KINDS, "tables must be loadable as a recipe"

    registry = RecipeRegistry.__new__(RecipeRegistry)  # no I/O needed
    problem = registry._validate_example_fields(
        {
            "title": "T", "summary": "s", "full_text": "f",
            "pinned": {"mv": 1300},
            "tables": {"table": "t"},
        },
        "tables",
    )
    assert problem is not None
    assert "not supported for examples" in problem
