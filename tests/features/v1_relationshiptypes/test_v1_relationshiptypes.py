"""RelationshipTypes endpoints tests."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from i3x_server.domain.ports.opcua import OpcUaReferenceTypeInfo
from tests.conftest import fastapi_app


def test_v1_relationshiptypes(client: TestClient) -> None:
    response = client.get("/v1/relationshiptypes")
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert len(payload["result"]) >= 4
    ids = {item["elementId"] for item in payload["result"]}
    assert "HasComponent" in ids
    assert "HasParent" in ids


def test_v1_relationshiptypes_query(client: TestClient) -> None:
    response = client.post(
        "/v1/relationshiptypes/query",
        json={"elementIds": ["HasComponent", "missing-relationship"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is False
    assert payload["results"][0]["success"] is True
    assert payload["results"][0]["result"]["relationshipId"] == "HasComponent"
    assert payload["results"][1]["success"] is False
    assert payload["results"][1]["error"]["code"] == 404


@pytest.mark.parametrize("namespace_uri", ["http://opcfoundation.org/UA/", "urn:example:custom"])
@pytest.mark.parametrize("qualified", [False, True])
def test_relationship_namespace_filter_and_id_query(client: TestClient, namespace_uri: str, qualified: bool) -> None:
    relationship_id = f"nsu={namespace_uri};i={501 if qualified else 500}"
    inverse_id = f"opcua_inverse:{relationship_id}"
    model = fastapi_app(client).state.model_cache
    model.graph_relationship_names = {relationship_id, inverse_id}
    model.graph_relationship_namespace_by_id = {relationship_id: namespace_uri, inverse_id: namespace_uri}
    model.graph_relationship_display_name_by_id = {relationship_id: "ConnectedTo", inverse_id: "ConnectedFrom"}
    model.graph_relationship_browse_name_by_id = {relationship_id: "ConnectedTo", inverse_id: "ConnectedFrom"}
    model.graph_relationship_inverse_by_id = {relationship_id: inverse_id, inverse_id: relationship_id}
    model.graph_relationship_inverse_name_by_id = {relationship_id: "ConnectedFrom"}
    model.graph_related_by_id = {
        "asset-root": [(relationship_id, "sensor-root")],
        "sensor-root": [(inverse_id, "asset-root")],
    }
    model.revision = ""

    response = client.get("/v1/relationshiptypes", params={"namespaceUri": namespace_uri})
    assert response.status_code == 200
    items = response.json()["result"]
    assert {item["elementId"] for item in items} == {relationship_id, inverse_id}
    assert all(item["namespaceUri"] == namespace_uri for item in items)
    assert {item["displayName"] for item in items} == {"ConnectedTo", "ConnectedFrom"}
    expected_fields = {"elementId", "displayName", "namespaceUri", "relationshipId", "reverseOf"}
    assert all(set(item) == expected_fields for item in items)
    query = client.post("/v1/relationshiptypes/query", json={"elementIds": [relationship_id]})
    assert query.status_code == 200
    assert query.json()["success"] is True
    queried_by_id = {item["result"]["elementId"]: item["result"] for item in query.json()["results"]}
    assert queried_by_id == {relationship_id: next(item for item in items if item["elementId"] == relationship_id)}
    for source_id, target_id, edge in [
        ("asset-root", "sensor-root", relationship_id),
        ("sensor-root", "asset-root", inverse_id),
    ]:
        related = client.post("/v1/objects/related", json={"elementIds": [source_id], "relationshipType": edge})
        assert related.status_code == 200
        assert related.json()["success"] is True
        relations = related.json()["results"][0]["result"]
        assert len(relations) == 1
        assert relations[0]["sourceRelationship"] == edge
        assert relations[0]["object"]["elementId"] == target_id
    assert (
        client.get("/v1/relationshiptypes", params={"namespaceUri": "https://opcfoundation.org/UA/"}).json()["result"]
        == []
    )


def test_relationshiptypes_include_unused_safe_reference_type_declarations(client: TestClient) -> None:
    app = fastapi_app(client)
    app.state.opcua_client.reference_types = [
        OpcUaReferenceTypeInfo(
            node_id="ns=2;i=501",
            expanded_node_id="nsu=urn:routes;i=501",
            browse_name="RoutesTo",
            display_name="Routes To",
            namespace_uri="urn:routes",
            inverse_name="RoutedFrom",
            is_abstract=False,
            supertype_browse_names=("NonHierarchicalReferences", "References"),
        ),
        OpcUaReferenceTypeInfo(
            node_id="ns=2;i=502",
            expanded_node_id="nsu=urn:routes;i=502",
            browse_name="RoutedFrom",
            display_name="Routed From",
            namespace_uri="urn:routes",
            inverse_name="RoutesTo",
            is_abstract=False,
            supertype_browse_names=("NonHierarchicalReferences", "References"),
        ),
    ]

    relationship_response = client.get("/v1/relationshiptypes", params={"namespaceUri": "urn:routes"})
    namespace_response = client.get("/v1/namespaces")

    assert relationship_response.status_code == namespace_response.status_code == 200
    relationships = {item["elementId"]: item for item in relationship_response.json()["result"]}
    assert set(relationships) == {"nsu=urn:routes;i=501", "nsu=urn:routes;i=502"}
    assert relationships["nsu=urn:routes;i=501"]["relationshipId"] == "RoutesTo"
    assert relationships["nsu=urn:routes;i=501"]["reverseOf"] == "nsu=urn:routes;i=502"
    assert relationships["nsu=urn:routes;i=502"]["relationshipId"] == "RoutedFrom"
    assert relationships["nsu=urn:routes;i=502"]["reverseOf"] == "nsu=urn:routes;i=501"
    assert relationships["nsu=urn:routes;i=501"]["displayName"] == "Routes To"
    assert "urn:routes" in {item["uri"] for item in namespace_response.json()["result"]}


def test_relationship_namespace_change_invalidates_etag(client: TestClient) -> None:
    model = fastapi_app(client).state.model_cache
    model.graph_relationship_names = {"ConnectedTo"}
    model.graph_relationship_namespace_by_id = {"ConnectedTo": "urn:example:first"}
    model.revision = ""
    first = client.get("/v1/relationshiptypes", params={"namespaceUri": "urn:example:first"})
    assert len(first.json()["result"]) == 1

    model.graph_relationship_namespace_by_id = {"ConnectedTo": "urn:example:second"}
    model.revision = ""
    second = client.get(
        "/v1/relationshiptypes",
        params={"namespaceUri": "urn:example:first"},
        headers={"If-None-Match": first.headers["etag"]},
    )
    assert second.status_code == 200
    assert second.json()["result"] == []
    assert second.headers["etag"] != first.headers["etag"]
