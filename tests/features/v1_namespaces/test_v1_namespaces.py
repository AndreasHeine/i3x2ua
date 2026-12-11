"""Namespaces endpoint tests."""

from __future__ import annotations

from fastapi.testclient import TestClient


def test_v1_namespaces(client: TestClient) -> None:
    response = client.get("/v1/namespaces")
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert len(payload["result"]) == 4
    assert {item["uri"] for item in payload["result"]} >= {"https://cesmii.org/i3x"}


def test_v1_namespaces_declares_every_relationship_type_namespace(client: TestClient) -> None:
    namespaces_response = client.get("/v1/namespaces")
    relationship_types_response = client.get("/v1/relationshiptypes")
    assert namespaces_response.status_code == relationship_types_response.status_code == 200

    namespace_uris = {item["uri"] for item in namespaces_response.json()["result"]}
    relationship_namespace_uris = {item["namespaceUri"] for item in relationship_types_response.json()["result"]}

    assert relationship_namespace_uris <= namespace_uris
