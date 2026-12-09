"""Server-side post-merge filtering on the table browser, and the honest
completeness accounting that has to accompany it.

The shape of the problem: base-table filters are pushed to CAVE **with a
LIMIT**, so a predicate on a *merged* column runs against an
already-truncated slice. That makes `row_count` a fundamentally weaker
claim than it is for a base filter, and the response fields have to say so.
`test_capped_scan_stays_partial_even_when_few_rows_match` is the one to read
first — a regression there paints a green "complete" pill over a truncated
scan, which is the exact scientific dishonesty CLAUDE.md calls the pill
"load-bearing" to prevent.
"""

from __future__ import annotations

import pandas as pd
import pytest

from cave_data_viewer.api.services.decoration import TableSnapshot

ROWS_URL = "/cave-diver/api/v1/datastacks/minnie/tables/base_t/rows"


def _frame(n: int) -> pd.DataFrame:
    """`n` base rows with joinable root_ids 1..n."""
    return pd.DataFrame({"id": list(range(1, n + 1)),
                         "pt_root_id": list(range(1, n + 1))})


def _snapshot(rows, *, table="prf", status="fresh"):
    cols: dict[str, None] = {}
    for rec in rows.values():
        for k in rec:
            cols.setdefault(k, None)
    return TableSnapshot(
        table=table, rows=rows, columns=tuple(cols),
        status=status, fetched_at=1.0,
    )


@pytest.fixture()
def wire(monkeypatch):
    """Patch the endpoint's CAVE-facing seams; return a configurator."""
    from cave_data_viewer.api.endpoints import table_rows as ep

    state: dict = {"frame": _frame(3), "snapshots": {}}

    class FakeTableQuery:
        def __init__(self, *a, **k):
            self.is_view = False
            state["limit_seen"] = None

        def rows(self, **kwargs):
            state["limit_seen"] = kwargs.get("limit")
            frame = state["frame"]
            limit = kwargs.get("limit") or len(frame)
            return frame.iloc[: limit].copy()

    monkeypatch.setattr(ep, "TableQuery", FakeTableQuery)
    monkeypatch.setattr(ep, "request_client_or_401", lambda *a, **k: object())
    monkeypatch.setattr(
        ep, "make_request_client_factory", lambda *a, **k: (lambda: object()),
    )
    monkeypatch.setattr(
        ep, "validate_decoration_tables", lambda ds, mv, raw: list(raw or []),
    )
    monkeypatch.setattr(ep, "check_live_allowed", lambda ds, mv: None)
    monkeypatch.setattr(ep, "cached_datastack_info", lambda ds, c: {})
    monkeypatch.setattr(
        ep, "snapshot_decorations",
        lambda **kw: {k: v for k, v in state["snapshots"].items() if k in kw["tables"]},
    )
    return state


class TestCompletenessAccounting:
    def test_capped_scan_stays_partial_even_when_few_rows_match(self, wire, client):
        """THE load-bearing case.

        The scan hits the cap; the merged predicate then keeps only one row.
        `limit_hit` must derive from `scanned_count` (the pre-filter slice),
        not `row_count`. Computing it from `row_count` yields `1 >= 2 ==
        False`, i.e. a green "complete (filtered)" pill over what is really
        "1 match among the first 2 rows of an unknown larger table."
        """
        wire["frame"] = _frame(10)
        wire["snapshots"] = {"prf": _snapshot({1: {"status": "clean"}})}

        body = client.get(
            f"{ROWS_URL}?mat_version=1300&limit=2&dec=prf"
            "&dec_filter=prf.status:eq:clean"
        ).get_json()

        assert body["scanned_count"] == 2      # the cap bit
        assert body["row_count"] == 1          # what survived the predicate
        assert body["limit_hit"] is True       # ...therefore still partial
        assert body["post_merge_filtered"] is True
        assert len(body["rows"]) == body["row_count"]

    def test_uncapped_scan_is_complete_after_filtering(self, wire, client):
        wire["frame"] = _frame(3)
        wire["snapshots"] = {"prf": _snapshot({1: {"status": "clean"}})}

        body = client.get(
            f"{ROWS_URL}?mat_version=1300&limit=100&dec=prf"
            "&dec_filter=prf.status:eq:clean"
        ).get_json()

        assert body["scanned_count"] == 3
        assert body["row_count"] == 1
        assert body["limit_hit"] is False
        assert body["post_merge_filtered"] is True

    def test_post_merge_filtered_is_false_without_a_predicate(self, wire, client):
        wire["snapshots"] = {"prf": _snapshot({1: {"status": "clean"}})}
        body = client.get(f"{ROWS_URL}?mat_version=1300&dec=prf").get_json()
        assert body["post_merge_filtered"] is False
        assert body["row_count"] == body["scanned_count"]

    def test_limit_hit_is_unchanged_for_plain_requests(self, wire, client):
        """No `dec` at all: `limit_hit` must mean exactly what it always did,
        so existing callers see no behavior change."""
        wire["frame"] = _frame(10)
        body = client.get(f"{ROWS_URL}?mat_version=1300&limit=4").get_json()
        assert body["scanned_count"] == 4
        assert body["row_count"] == 4
        assert body["limit_hit"] is True

    def test_row_limit_is_clamped_and_echoed_when_attaching(self, wire, client):
        """200k rows widened by merged columns is a several-hundred-MB body.
        Clamped, not rejected — and echoed so the truncation is disclosed."""
        wire["snapshots"] = {"prf": _snapshot({1: {"status": "clean"}})}
        body = client.get(
            f"{ROWS_URL}?mat_version=1300&limit=200000&dec=prf"
        ).get_json()
        assert body["limit"] == 50_000
        assert wire["limit_seen"] == 50_000

    def test_row_limit_is_not_clamped_without_dec(self, wire, client):
        body = client.get(f"{ROWS_URL}?mat_version=1300&limit=200000").get_json()
        assert body["limit"] == 200_000


class TestFilterSemantics:
    def test_nonnull_selects_rows_with_any_record(self, wire, client):
        """The op the `f_` (SQL-side) grammar cannot express, and the most
        likely first query: "cells with any proofreading record"."""
        wire["frame"] = _frame(3)
        wire["snapshots"] = {"prf": _snapshot({1: {"status": "clean"}, 3: {"status": "x"}})}
        body = client.get(
            f"{ROWS_URL}?mat_version=1300&dec=prf&dec_filter=prf.status:nonnull"
        ).get_json()
        assert body["row_count"] == 2

    def test_null_is_the_exact_complement(self, wire, client):
        wire["frame"] = _frame(3)
        wire["snapshots"] = {"prf": _snapshot({1: {"status": "clean"}})}
        nonnull = client.get(
            f"{ROWS_URL}?mat_version=1300&dec=prf&dec_filter=prf.status:nonnull"
        ).get_json()["row_count"]
        null = client.get(
            f"{ROWS_URL}?mat_version=1300&dec=prf&dec_filter=prf.status:null"
        ).get_json()["row_count"]
        assert nonnull + null == 3

    def test_in_op_splits_on_pipe(self, wire, client):
        wire["frame"] = _frame(3)
        wire["snapshots"] = {"prf": _snapshot(
            {1: {"t": "a"}, 2: {"t": "b"}, 3: {"t": "c"}},
        )}
        body = client.get(
            f"{ROWS_URL}?mat_version=1300&dec=prf&dec_filter=prf.t:in:a|c"
        ).get_json()
        assert body["row_count"] == 2

    def test_a_disabled_clause_parses_but_does_not_filter(self, wire, client):
        """The SPA's "off" toggle. It must still parse — a typo in a disabled
        predicate should surface when it's toggled on, not silently pass."""
        wire["frame"] = _frame(3)
        wire["snapshots"] = {"prf": _snapshot({1: {"status": "clean"}})}
        body = client.get(
            f"{ROWS_URL}?mat_version=1300&dec=prf&dec_filter=~prf.status:eq:clean"
        ).get_json()
        assert body["row_count"] == 3
        assert body["decorations"]["filters"] == []

    def test_applied_predicates_are_echoed(self, wire, client):
        wire["snapshots"] = {"prf": _snapshot({1: {"status": "clean"}})}
        body = client.get(
            f"{ROWS_URL}?mat_version=1300&dec=prf&dec_filter=prf.status:eq:clean"
        ).get_json()
        assert body["decorations"]["filters"] == [
            {"table": "prf", "column": "status", "op": "eq", "value": "clean"},
        ]


class TestUnavailableTables:
    def test_filtering_an_unavailable_table_is_refused(self, wire, client):
        """A filter on a table that failed to load would return "no proofread
        cells exist" — wrong, not partial. No pill can rescue a confidently
        empty result, so this is the one place a degraded decoration must be
        an error."""
        wire["snapshots"] = {"prf": _snapshot({}, status="unavailable")}
        resp = client.get(
            f"{ROWS_URL}?mat_version=1300&dec=prf&dec_filter=prf.status:eq:clean"
        )
        assert resp.status_code == 503
        body = resp.get_json()
        assert body["code"] == "decoration_unavailable"
        assert body["details"]["tables"] == ["prf"]

    def test_an_unavailable_table_nobody_filters_on_is_still_served(self, wire, client):
        """Display-only degradation: the columns are omitted (not blank, which
        would be indistinguishable from real absent data) and the rollup says
        `degraded` so the SPA can disclose it."""
        wire["snapshots"] = {"prf": _snapshot({}, status="unavailable")}
        body = client.get(f"{ROWS_URL}?mat_version=1300&dec=prf").get_json()
        assert body["decorations"]["status"] == "degraded"
        assert body["decorations"]["tables"][0]["status"] == "unavailable"
        assert not any(c.startswith("prf.") for c in body["columns"])
        assert body["row_count"] == 3

    def test_stale_snapshots_are_served_and_flagged(self, wire, client):
        wire["snapshots"] = {"prf": _snapshot({1: {"status": "clean"}}, status="stale")}
        body = client.get(f"{ROWS_URL}?mat_version=1300&dec=prf").get_json()
        assert body["decorations"]["status"] == "stale"


class TestRefusals:
    @pytest.mark.parametrize(
        "query,code",
        [
            ("dec=prf&dec_filter=other.col:eq:1", "dec_filter_unknown_table"),
            ("dec=prf&dec_filter=seed.is_partner:eq:1", "invalid_dec_filter"),
            ("dec=prf&dec_filter=garbage", "invalid_dec_filter"),
            ("dec=prf&dec_filter=prf.nope:eq:1", "dec_filter_unknown_column"),
            (
                "dec=prf&dec_filter=prf.status:eq:clean&offset=5",
                "unsupported_offset_with_dec_filter",
            ),
            ("dec=prf&dec_join_column=id", "invalid_join_column"),
            ("dec=prf&dec_join_column=zz_root_id", "unknown_join_column"),
        ],
    )
    def test_refusal_codes(self, wire, client, query, code):
        wire["snapshots"] = {"prf": _snapshot({1: {"status": "clean"}})}
        resp = client.get(f"{ROWS_URL}?mat_version=1300&{query}")
        assert resp.status_code == 422, resp.get_json()
        assert resp.get_json()["code"] == code

    def test_too_many_dec_filters(self, wire, client):
        wire["snapshots"] = {"prf": _snapshot({1: {"status": "clean"}})}
        clauses = ",".join(f"prf.status:eq:v{i}" for i in range(17))
        resp = client.get(f"{ROWS_URL}?mat_version=1300&dec=prf&dec_filter={clauses}")
        assert resp.status_code == 422
        assert resp.get_json()["code"] == "too_many_dec_filters"

    def test_offset_is_fine_without_a_merged_filter(self, wire, client):
        """Only the *combination* is unsound — plain offset paging still works."""
        wire["snapshots"] = {"prf": _snapshot({1: {"status": "clean"}})}
        resp = client.get(f"{ROWS_URL}?mat_version=1300&dec=prf&offset=1")
        assert resp.status_code == 200

    def test_ambiguous_join_column_lists_the_candidates(self, wire, client):
        """A synapse table has both `pre_` and `post_`; guessing would label
        merged values as belonging to the wrong side of the synapse."""
        wire["frame"] = pd.DataFrame({
            "id": [1], "pre_pt_root_id": [1], "post_pt_root_id": [2],
        })
        wire["snapshots"] = {"prf": _snapshot({1: {"status": "clean"}})}
        resp = client.get(f"{ROWS_URL}?mat_version=1300&dec=prf")
        assert resp.status_code == 422
        body = resp.get_json()
        assert body["code"] == "ambiguous_join_column"
        assert set(body["details"]["candidates"]) == {"pre_pt_root_id", "post_pt_root_id"}

    def test_explicit_join_column_resolves_the_ambiguity(self, wire, client):
        wire["frame"] = pd.DataFrame({
            "id": [1], "pre_pt_root_id": [1], "post_pt_root_id": [2],
        })
        wire["snapshots"] = {"prf": _snapshot({1: {"status": "clean"}})}
        body = client.get(
            f"{ROWS_URL}?mat_version=1300&dec=prf&dec_join_column=pre_pt_root_id"
        ).get_json()
        assert body["decorations"]["join_column"] == "pre_pt_root_id"
        assert body["rows"][0]["prf.status"] == "clean"

    def test_no_root_id_column_at_all(self, wire, client):
        wire["frame"] = pd.DataFrame({"id": [1], "volume": [2.0]})
        wire["snapshots"] = {"prf": _snapshot({1: {"status": "clean"}})}
        resp = client.get(f"{ROWS_URL}?mat_version=1300&dec=prf")
        assert resp.status_code == 422
        assert resp.get_json()["code"] == "no_join_column"


def test_many_base_rows_sharing_one_root_all_match(wire, client):
    """A synapse-shaped base table: the predicate must keep every row whose
    root matches, not just the first."""
    wire["frame"] = pd.DataFrame({"id": [1, 2, 3], "pt_root_id": [7, 7, 8]})
    wire["snapshots"] = {"prf": _snapshot({7: {"status": "clean"}})}
    body = client.get(
        f"{ROWS_URL}?mat_version=1300&dec=prf&dec_filter=prf.status:eq:clean"
    ).get_json()
    assert body["row_count"] == 2
    assert [r["id"] for r in body["rows"]] == ["1", "2"]


# --- SWR ticket minting -----------------------------------------------------

class TestTicketMinting:
    """When `/rows` may hand the SPA a revalidation ticket.

    The interesting condition is `not dec_filters`, and it is about
    *correctness*, not payload size. Under post-merge filtering the response
    IS the filtered row set, so a delta can flip a filtered column such that
    a served row no longer satisfies the predicate — and it can never
    surface a row that now matches, because that row was never sent. A
    client-side merge cannot reconcile either case, so the honest answer is
    "refetch", reported as `decoration_status: "stale"`.
    """

    def test_a_stale_snapshot_mints_a_ticket(self, wire, client):
        wire["snapshots"] = {"prf": _snapshot({1: {"s": "v"}}, status="stale")}
        body = client.get(f"{ROWS_URL}?mat_version=1300&dec=prf").get_json()
        rev = body["decoration_revalidation"]
        assert rev is not None
        assert rev["poll_url"].startswith("/api/v1/decorations/poll?ticket=")
        # Root ids are strings on the wire (int64 > JS Number precision).
        assert rev["pending_root_ids"] == ["1", "2", "3"]

    def test_no_ticket_when_a_merged_filter_is_active(self, wire, client):
        wire["snapshots"] = {"prf": _snapshot({1: {"s": "v"}}, status="stale")}
        body = client.get(
            f"{ROWS_URL}?mat_version=1300&dec=prf&dec_filter=prf.s:eq:v"
        ).get_json()
        assert body["decoration_revalidation"] is None
        # ...and the staleness is disclosed instead of silently dropped.
        assert body["decoration_status"] == "stale"

    def test_no_ticket_when_nothing_is_stale(self, wire, client):
        wire["snapshots"] = {"prf": _snapshot({1: {"s": "v"}}, status="fresh")}
        body = client.get(f"{ROWS_URL}?mat_version=1300&dec=prf").get_json()
        assert body["decoration_revalidation"] is None
        assert body["decoration_status"] == "fresh"

    def test_no_ticket_for_a_root_set_over_the_cap(self, wire, client):
        """`mint_ticket` stores one digest per root and the response echoes
        every pending id, so a very wide slice forgoes the ticket rather
        than bloating both."""
        from cave_data_viewer.api.endpoints import table_rows as ep

        n = ep._TICKET_MAX_ROOT_IDS + 1
        wire["frame"] = _frame(n)
        wire["snapshots"] = {"prf": _snapshot({1: {"s": "v"}}, status="stale")}
        body = client.get(
            f"{ROWS_URL}?mat_version=1300&dec=prf&limit={n}"
        ).get_json()
        assert body["scanned_count"] == n
        assert body["decoration_revalidation"] is None
        assert body["decoration_status"] == "stale"

    def test_a_degraded_table_does_not_mint(self, wire, client):
        """Nothing to poll for: the snapshot never loaded, so no background
        refresh was queued against a served `fetched_at`."""
        wire["snapshots"] = {"prf": _snapshot({}, status="unavailable")}
        body = client.get(f"{ROWS_URL}?mat_version=1300&dec=prf").get_json()
        assert body["decoration_revalidation"] is None
        assert body["decoration_status"] == "stale"

    def test_plain_requests_carry_no_revalidation_field(self, wire, client):
        """No `dec` at all — there is nothing to revalidate, so the field is
        absent rather than null."""
        body = client.get(f"{ROWS_URL}?mat_version=1300").get_json()
        assert "decoration_revalidation" not in body
        assert "decorations" not in body
