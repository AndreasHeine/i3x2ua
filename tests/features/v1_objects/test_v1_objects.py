"""Objects endpoints tests."""

from __future__ import annotations

from fastapi.testclient import TestClient

from i3x_server.schemas.i3x import ModelNode
from i3x_server.schemas.state import OpcUaGraphEdge
from tests.conftest import fastapi_app


def test_v1_objects_list(client: TestClient) -> None:
    object_types = client.get("/v1/objecttypes").json()["result"]
    expected_type_element_id = object_types[0]["elementId"]

    response = client.post("/v1/objects/list", json={"elementIds": ["asset-root", "missing"]})
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is False
    assert payload["results"][0]["success"] is True
    assert payload["results"][1]["success"] is False
    first = payload["results"][0]["result"]
    assert first["typeElementId"] == expected_type_element_id


def test_v1_objects_root_uses_hierarchy_only(client: TestClient) -> None:
    response = client.get("/v1/objects", params={"root": "true"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True

    element_ids = {item["elementId"] for item in payload["result"]}
    assert element_ids == {"asset-root", "sensor-root"}


def test_v1_objects_root_excludes_composition_only_children(client: TestClient) -> None:
    app = fastapi_app(client)
    app.state.model_cache.hierarchy_parent_by_id = {}
    app.state.model_cache.composition_parent_by_id = {
        "sensor-root": "asset-root",
    }

    response = client.get("/v1/objects", params={"root": "true"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True

    element_ids = {item["elementId"] for item in payload["result"]}
    assert element_ids == {"asset-root"}


def test_v1_objects_related_uses_separate_hierarchy_composition_and_graph_projections(client: TestClient) -> None:
    app = fastapi_app(client)
    graph_id = "nsu=urn:references;i=5001"
    app.state.model_cache.i3x_hierarchy_relationships = {
        "HasChildren": {"asset-root": ["action-def"]},
        "HasParent": {"action-def": ["asset-root"]},
    }
    app.state.model_cache.i3x_composition_relationships = {
        "HasComponent": {"asset-root": ["property-abc"]},
        "ComponentOf": {"property-abc": ["asset-root"]},
    }
    app.state.model_cache.graph_related_by_id = {"asset-root": [(graph_id, "sensor-root")]}
    app.state.model_cache.graph_relationship_names = {graph_id}
    app.state.model_cache.graph_relationship_namespace_by_id = {graph_id: "urn:references"}
    app.state.model_cache.graph_relationship_display_name_by_id = {graph_id: "Monitor relation"}
    app.state.model_cache.graph_relationship_browse_name_by_id = {graph_id: "Monitors"}
    app.state.model_cache.graph_relationship_inverse_by_id = {graph_id: graph_id}
    app.state.model_cache.graph_relationship_inverse_name_by_id = {graph_id: "MonitoredBy"}

    response = client.post(
        "/v1/objects/related",
        json={"elementIds": ["asset-root"], "includeMetadata": False},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True

    related = payload["results"][0]["result"]
    by_relationship = {item["sourceRelationship"]: item for item in related}
    assert by_relationship["HasChildren"]["object"]["elementId"] == "action-def"
    assert by_relationship["HasChildren"]["relationshipPlane"] == "hierarchy"
    assert by_relationship["HasComponent"]["object"]["elementId"] == "property-abc"
    assert by_relationship["HasComponent"]["relationshipPlane"] == "composition"
    assert by_relationship[graph_id]["object"]["elementId"] == "sensor-root"
    assert by_relationship[graph_id]["relationshipPlane"] == "opcuaGraph"


def test_v1_objects_related_missing_element_item_includes_response_detail(client: TestClient) -> None:
    response = client.post(
        "/v1/objects/related",
        json={"elementIds": ["asset-root", "does-not-exist"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is False
    failing = next(item for item in payload["results"] if not item["success"])
    assert failing["elementId"] == "does-not-exist"
    assert failing["error"]["code"] == 404
    assert failing["responseDetail"]["status"] == 404
    assert failing["responseDetail"]["title"] == "Not Found"
    assert isinstance(failing["responseDetail"]["detail"], str)


def test_v1_objects_list_missing_element_item_includes_response_detail(client: TestClient) -> None:
    response = client.post(
        "/v1/objects/list",
        json={"elementIds": ["asset-root", "does-not-exist"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is False
    failing = next(item for item in payload["results"] if not item["success"])
    assert failing["elementId"] == "does-not-exist"
    assert failing["error"]["code"] == 404
    assert failing["responseDetail"]["status"] == 404
    assert failing["responseDetail"]["title"] == "Not Found"


def test_v1_objects_related_graph_relationships_appear_in_result(client: TestClient) -> None:
    app = fastapi_app(client)
    graph_ids = {"nsu=urn:references;i=5001": "Monitors", "nsu=urn:references;i=5002": "ConnectedTo"}
    app.state.model_cache.graph_related_by_id = {"asset-root": [(graph_id, "sensor-root") for graph_id in graph_ids]}
    app.state.model_cache.graph_relationship_names = set(graph_ids)
    app.state.model_cache.graph_relationship_namespace_by_id = {graph_id: "urn:references" for graph_id in graph_ids}
    app.state.model_cache.graph_relationship_display_name_by_id = graph_ids
    app.state.model_cache.graph_relationship_inverse_by_id = {graph_id: graph_id for graph_id in graph_ids}

    response = client.post(
        "/v1/objects/related",
        json={"elementIds": ["asset-root"]},
    )
    assert response.status_code == 200
    payload = response.json()
    related = payload["results"][0]["result"]
    relationship_types = {item["sourceRelationship"] for item in related}
    assert set(graph_ids).issubset(relationship_types)


def test_v1_objects_related_source_relationship_uses_element_id(
    client: TestClient,
) -> None:
    app = fastapi_app(client)
    relationship_id = "nsu=urn:references;i=5001"
    app.state.model_cache.graph_related_by_id = {"asset-root": [(relationship_id, "sensor-root")]}
    app.state.model_cache.graph_relationship_names = {relationship_id}
    app.state.model_cache.graph_relationship_namespace_by_id = {relationship_id: "urn:references"}
    app.state.model_cache.graph_relationship_display_name_by_id = {relationship_id: "Connected To"}
    app.state.model_cache.graph_relationship_browse_name_by_id = {relationship_id: "ConnectedTo"}
    app.state.model_cache.graph_relationship_inverse_by_id = {relationship_id: relationship_id}
    app.state.model_cache.graph_relationship_inverse_name_by_id = {relationship_id: "ConnectedFrom"}

    response = client.post(
        "/v1/objects/related",
        json={"elementIds": ["asset-root"], "relationshipPlane": "opcuaGraph"},
    )

    assert response.status_code == 200
    graph_edge = next(
        item for item in response.json()["results"][0]["result"] if item["relationshipPlane"] == "opcuaGraph"
    )
    assert graph_edge["sourceRelationship"] == relationship_id
    registered = {item["elementId"] for item in client.get("/v1/relationshiptypes").json()["result"]}
    assert graph_edge["sourceRelationship"] in registered


def test_v1_objects_related_omits_unresolved_graph_endpoint_by_default(client: TestClient) -> None:
    app = fastapi_app(client)
    model = app.state.model_cache
    source_expanded_id = "nsu=urn:plant;s=Root"
    target_expanded_id = "nsu=urn:external;s=NotDiscovered"
    relationship_id = "nsu=urn:references;i=5001"
    model.element_id_by_expanded_node_id[source_expanded_id] = "asset-root"
    model.opcua_graph_edges = (
        OpcUaGraphEdge(
            edge_id=f"{source_expanded_id}|{relationship_id}|{target_expanded_id}",
            source_node_id="ns=2;s=Root",
            target_node_id="ns=3;s=NotDiscovered",
            reference_type_id="ns=4;i=5001",
            reference_browse_name="ConnectedTo",
            reference_type_namespace_uri="urn:references",
            expanded_source_node_id=source_expanded_id,
            expanded_target_node_id=target_expanded_id,
            expanded_reference_type_id=relationship_id,
        ),
    )
    model.graph_relationship_names = {relationship_id}
    model.graph_relationship_namespace_by_id = {relationship_id: "urn:references"}
    model.graph_relationship_display_name_by_id = {relationship_id: "Connected To"}
    model.graph_relationship_browse_name_by_id = {relationship_id: "ConnectedTo"}
    model.graph_relationship_inverse_by_id = {relationship_id: relationship_id}
    model.graph_relationship_inverse_name_by_id = {relationship_id: "ConnectedFrom"}

    response = client.post(
        "/v1/objects/related",
        json={"elementIds": ["asset-root"], "relationshipPlane": "opcuaGraph"},
    )

    assert response.status_code == 200
    edges = response.json()["results"][0]["result"]
    assert all(edge["sourceRelationship"] != relationship_id for edge in edges)

    response = client.post(
        "/v1/objects/related",
        json={
            "elementIds": ["asset-root"],
            "relationshipPlane": "opcuaGraph",
            "includeUnresolved": True,
        },
    )
    assert response.status_code == 200
    edges = response.json()["results"][0]["result"]
    unresolved = next(edge for edge in edges if edge["sourceRelationship"] == relationship_id)
    assert unresolved["object"] is None
    assert unresolved["targetNodeId"] == "ns=3;s=NotDiscovered"
    assert unresolved["relationshipPlane"] == "opcuaGraph"


def test_v1_objects_related_keeps_property_hierarchy_parent_in_hierarchy_plane(client: TestClient) -> None:
    app = fastapi_app(client)
    model = app.state.model_cache
    model.i3x_hierarchy_relationships = {"HasParent": {"property-abc": ["asset-root"]}}
    model.i3x_composition_relationships = {}

    response = client.post(
        "/v1/objects/related",
        json={"elementIds": ["property-abc"], "relationshipPlane": "hierarchy"},
    )

    assert response.status_code == 200
    edge = response.json()["results"][0]["result"][0]
    assert edge["sourceRelationship"] == "HasParent"
    assert edge["relationshipPlane"] == "hierarchy"
    assert edge["object"]["elementId"] == "asset-root"


def test_v1_objects_related_hides_namespace_unknown_graph_types_unless_requested(client: TestClient) -> None:
    app = fastapi_app(client)
    model = app.state.model_cache
    relationship_id = "ns=9;i=5001"
    model.graph_related_by_id = {"asset-root": [(relationship_id, "sensor-root")]}
    model.graph_relationship_names = {relationship_id}
    model.graph_relationship_namespace_by_id = {relationship_id: ""}
    model.graph_relationship_display_name_by_id = {relationship_id: "Connected To"}
    model.graph_relationship_browse_name_by_id = {relationship_id: "ConnectedTo"}
    model.graph_relationship_inverse_by_id = {relationship_id: relationship_id}
    model.graph_relationship_inverse_name_by_id = {relationship_id: "ConnectedFrom"}

    response = client.post("/v1/objects/related", json={"elementIds": ["asset-root"]})
    assert response.status_code == 200
    assert all(edge["sourceRelationship"] != relationship_id for edge in response.json()["results"][0]["result"])

    response = client.post(
        "/v1/objects/related",
        json={"elementIds": ["asset-root"], "includeUnresolved": True},
    )
    assert response.status_code == 200
    edge = next(
        item for item in response.json()["results"][0]["result"] if item["sourceRelationship"] == relationship_id
    )
    assert edge["object"]["elementId"] == "sensor-root"

    registered_ids = {item["elementId"] for item in client.get("/v1/relationshiptypes").json()["result"]}
    assert relationship_id not in registered_ids


def test_v1_objects_list_include_metadata_uses_expanded_source_type_id(client: TestClient) -> None:
    response = client.post(
        "/v1/objects/list",
        json={"elementIds": ["property-abc"], "includeMetadata": True},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    result = payload["results"][0]["result"]
    assert result["typeElementId"].startswith("urn:") and ":objecttype:" in result["typeElementId"]
    metadata = payload["results"][0]["result"]["metadata"]
    assert metadata["typeNamespaceUri"] == "http://example.com/runtime"
    assert metadata["sourceTypeId"] == "nsu=http://example.com/runtime;s=Temperature"


def test_v1_objects_list_include_metadata_exposes_composition_parent_id(client: TestClient) -> None:
    app = fastapi_app(client)
    app.state.model_cache.composition_parent_by_id = {
        "sensor-root": "asset-root",
        "property-abc": "asset-root",
    }

    response = client.post(
        "/v1/objects/list",
        json={"elementIds": ["sensor-root"], "includeMetadata": True},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True

    metadata = payload["results"][0]["result"]["metadata"]
    assert metadata["compositionParentId"] == "asset-root"


def test_v1_objects_list_property_null_type_resolves_to_unknown_type(client: TestClient) -> None:
    app = fastapi_app(client)
    app.state.model_cache.nodes_by_id["property-null-type"] = ModelNode(
        id="property-null-type",
        name="UnknownProperty",
        kind="property",
        type="ns=0;i=0",
        children=[],
        source_node_id="ns=2;s=UnknownProperty",
    )
    app.state.model_cache.children_by_id.setdefault("asset-root", []).append("property-null-type")
    app.state.model_cache.children_by_id["property-null-type"] = []
    app.state.model_cache.property_to_node["property-null-type"] = "ns=2;s=UnknownProperty"

    response = client.post(
        "/v1/objects/list",
        json={"elementIds": ["property-null-type"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True

    result = payload["results"][0]["result"]
    assert result["typeElementId"].startswith("urn:") and ":objecttype:" in result["typeElementId"]
    assert result["typeElementId"] != "nsu=http://opcfoundation.org/UA/;i=0"

    object_types = client.get("/v1/objecttypes").json()["result"]
    known_type_ids = {item["elementId"] for item in object_types}
    assert result["typeElementId"] in known_type_ids
