"""Storage-policy behavior at the personal-recipe HTTP boundary."""

from __future__ import annotations

from flask import Flask
import pytest

from cave_data_viewer.api.endpoints import recipes as recipes_endpoint
from cave_data_viewer.api.errors import ApiError
from cave_data_viewer.api.services.blob_store import BlobStoreError


class FailingDocumentStore:
    def __init__(self, *, fail_on: str) -> None:
        self.fail_on = fail_on

    def list_yaml(self, prefix: str) -> list[dict]:
        if self.fail_on == "list":
            raise BlobStoreError("GCS unavailable")
        return []

    def set_yaml(self, filename: str, value: dict) -> None:
        if self.fail_on == "set":
            raise BlobStoreError("GCS unavailable")

    def delete(self, filename: str) -> None:
        if self.fail_on == "delete":
            raise BlobStoreError("GCS unavailable")


@pytest.fixture()
def endpoint_context(monkeypatch):
    app = Flask(__name__)
    monkeypatch.setattr(recipes_endpoint, "_check_datastack", lambda ds: None)
    monkeypatch.setattr(recipes_endpoint, "_resolve_user", lambda: 123)
    return app


def _assert_storage_unavailable(exc: ApiError) -> None:
    assert exc.status == 503
    assert exc.code == "recipe_storage_unavailable"


def test_list_storage_failure_is_not_presented_as_empty(endpoint_context, monkeypatch):
    monkeypatch.setattr(
        recipes_endpoint,
        "_resolve_store",
        lambda: FailingDocumentStore(fail_on="list"),
    )
    with endpoint_context.test_request_context("/me/recipes/ds"):
        with pytest.raises(ApiError) as caught:
            recipes_endpoint.list_for_ds("ds")
    _assert_storage_unavailable(caught.value)


def test_put_storage_failure_returns_service_unavailable(endpoint_context, monkeypatch):
    monkeypatch.setattr(
        recipes_endpoint,
        "_resolve_store",
        lambda: FailingDocumentStore(fail_on="set"),
    )
    body = b"kind: connectivity\ntitle: Test\n"
    with endpoint_context.test_request_context(
        "/me/recipes/ds/personal-test",
        method="PUT",
        data=body,
        content_type="application/yaml",
    ):
        with pytest.raises(ApiError) as caught:
            recipes_endpoint.put("ds", "personal-test")
    _assert_storage_unavailable(caught.value)


def test_delete_storage_failure_returns_service_unavailable(
    endpoint_context, monkeypatch
):
    monkeypatch.setattr(
        recipes_endpoint,
        "_resolve_store",
        lambda: FailingDocumentStore(fail_on="delete"),
    )
    with endpoint_context.test_request_context(
        "/me/recipes/ds/personal-test", method="DELETE"
    ):
        with pytest.raises(ApiError) as caught:
            recipes_endpoint.delete("ds", "personal-test")
    _assert_storage_unavailable(caught.value)
