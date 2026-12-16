from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from i3x_server.application.errors import ApplicationServiceError
from i3x_server.application.services.model_query import (
    ModelQueryService,
    Namespace,
    ServerCapabilities,
    ServerInfo,
    _build_server_info,
    _relationship_type_items,
    _to_namespace,
)
from i3x_server.domain.ports.opcua import OpcUaNamespaceInfo
from i3x_server.schemas.i3x import ModelNode
from i3x_server.schemas.state import BuildResult
from tests.opcua_fake import FakeOpcUaClient


def _model() -> BuildResult:
    node = ModelNode(
        id="asset-root",
        name="Root",
        kind="asset",
        type=None,
        children=[],
        source_node_id="ns=2;s=Root",
    )
    return BuildResult(
        nodes_by_id={node.id: node},
        root_ids=[node.id],
        children_by_id={node.id: []},
        instances_by_type_id={},
        property_to_node={},
        action_to_method={},
    )


def test_namespace_model_dump() -> None:
    ns = Namespace(uri="http://example.com", displayName="Example")
    assert ns.model_dump() == {"uri": "http://example.com", "displayName": "Example"}


def test_server_capabilities_model_dump() -> None:
    caps = ServerCapabilities(query={"history": True}, update={"current": False}, subscribe={"stream": True})
    assert caps.model_dump() == {
        "query": {"history": True},
        "update": {"current": False},
        "subscribe": {"stream": True},
    }


def test_server_info_model_dump() -> None:
    info = ServerInfo(
        specVersion="1.0",
        serverVersion="2.0.0",
        serverName="Gateway",
        capabilities=ServerCapabilities(query={}, update={}, subscribe={}),
    )
    assert info.model_dump() == {
        "specVersion": "1.0",
        "serverVersion": "2.0.0",
        "serverName": "Gateway",
        "capabilities": {"query": {}, "update": {}, "subscribe": {}},
    }


def test_to_namespace_prefers_display_name_or_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    with_display = OpcUaNamespaceInfo(uri="http://example.com/with", display_name="With")
    assert _to_namespace(with_display).model_dump() == {"uri": "http://example.com/with", "displayName": "With"}

    monkeypatch.setattr("i3x_server.domain.utils.display_name_for_uri", lambda uri: f"Name:{uri}")
    without_display = OpcUaNamespaceInfo(uri="http://example.com/without", display_name="")
    assert _to_namespace(without_display).model_dump() == {
        "uri": "http://example.com/without",
        "displayName": "Name:http://example.com/without",
    }


def test_relationship_type_items_without_model_returns_i3x_defaults() -> None:
    items = _relationship_type_items()

    assert [item["elementId"] for item in items] == ["HasParent", "HasChildren", "HasComponent", "ComponentOf"]


def test_build_server_info_allows_explicit_values() -> None:
    info = _build_server_info(server_version="9.9.9", server_name="Custom")
    dumped = info.model_dump()
    assert dumped["specVersion"] == "1.0"
    assert dumped["serverVersion"] == "9.9.9"
    assert dumped["serverName"] == "Custom"
    assert dumped["capabilities"]["query"]["history"] is True


@pytest.mark.asyncio
async def test_get_server_info_returns_server_info() -> None:
    service = ModelQueryService(SimpleNamespace(), _model())
    info = await service.get_server_info()
    assert isinstance(info, ServerInfo)
    assert info.specVersion == "1.0"


@pytest.mark.asyncio
async def test_get_namespaces_uses_cache() -> None:
    infos = [
        OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
        OpcUaNamespaceInfo(uri="http://example.com/custom", display_name="Custom"),
    ]
    client = FakeOpcUaClient(namespace_infos=infos)
    service = ModelQueryService(client, _model())

    first = await service.get_namespaces()
    second = await service.get_namespaces()

    assert [item.model_dump() for item in first] == [
        {"uri": "http://opcfoundation.org/UA/", "displayName": "UA"},
        {"uri": "http://example.com/custom", "displayName": "Custom"},
        {"uri": "https://cesmii.org/i3x", "displayName": "i3X"},
    ]
    assert [item.model_dump() for item in second] == [item.model_dump() for item in first]
    assert client.snapshot_runtime_metrics().namespace_reads == 1


@pytest.mark.asyncio
async def test_get_namespaces_includes_model_relationship_namespaces_without_duplicates() -> None:
    model = _model()
    model.graph_relationship_names = {"ConnectedTo", "AlreadyDeclared"}
    model.graph_relationship_namespace_by_id = {
        "ConnectedTo": "http://example.com/graph",
        "AlreadyDeclared": "http://example.com/custom",
    }
    client = FakeOpcUaClient(
        namespace_infos=[
            OpcUaNamespaceInfo(uri="http://example.com/custom", display_name="Custom"),
        ]
    )
    service = ModelQueryService(client, model)

    namespaces = await service.get_namespaces()

    assert [item.model_dump() for item in namespaces] == [
        {"uri": "http://example.com/custom", "displayName": "Custom"},
        {"uri": "http://example.com/graph", "displayName": "Graph"},
        {"uri": "https://cesmii.org/i3x", "displayName": "i3X"},
    ]


@pytest.mark.asyncio
async def test_get_namespaces_reflects_model_namespace_changes_without_refetching_upstream() -> None:
    model = _model()
    model.graph_relationship_names = {"ConnectedTo"}
    model.graph_relationship_namespace_by_id = {"ConnectedTo": "http://example.com/first"}
    client = FakeOpcUaClient(namespace_infos=[])
    service = ModelQueryService(client, model)

    first = await service.get_namespaces()
    model.graph_relationship_namespace_by_id = {"ConnectedTo": "http://example.com/second"}
    second = await service.get_namespaces()

    assert {item.uri for item in first} == {"https://cesmii.org/i3x", "http://example.com/first"}
    assert {item.uri for item in second} == {"https://cesmii.org/i3x", "http://example.com/second"}
    assert client.snapshot_runtime_metrics().namespace_reads == 1


@pytest.mark.asyncio
async def test_get_namespaces_wraps_client_errors() -> None:
    client = FakeOpcUaClient(namespace_infos=[], error=RuntimeError("namespace read failed"))
    service = ModelQueryService(client, _model())
    with pytest.raises(ApplicationServiceError) as exc_info:
        await service.get_namespaces()
    assert exc_info.value.status_code == 502
    assert exc_info.value.error_code == "OpcUaNamespaceError"


@pytest.mark.asyncio
async def test_get_relationship_types_contains_defaults_and_model_graph_items() -> None:
    model = _model()
    model.graph_relationship_names = {"ConnectedTo"}
    model.graph_relationship_namespace_by_id = {"ConnectedTo": "http://example.com/custom"}
    service = ModelQueryService(FakeOpcUaClient(namespace_infos=[]), model)

    items = await service.get_relationship_types()
    element_ids = {item["elementId"] for item in items}
    assert "HasParent" in element_ids
    assert "ConnectedTo" in element_ids
    assert "inverseOf_ConnectedTo" not in element_ids
    graph_items = [item for item in items if item["elementId"] == "ConnectedTo"]
    assert len(graph_items) == 1
    assert graph_items[0]["reverseOf"] == "ConnectedTo"
    assert all(item["namespaceUri"] == "http://example.com/custom" for item in graph_items)

    filtered = await service.get_relationship_types(namespace_uri="https://cesmii.org/i3x")
    assert all(item["namespaceUri"] == "https://cesmii.org/i3x" for item in filtered)
    assert len(filtered) == 4
    assert await service.get_relationship_types("http://example.com/custom") == graph_items
    assert await service.get_relationship_types("https://example.com/custom") == []

    # Canonical namespace comparison (mapping profile rule 6): trailing slash and case ignored.
    assert await service.get_relationship_types(namespace_uri="https://cesmii.org/i3x/") == filtered
    assert await service.get_relationship_types(namespace_uri="HTTPS://CESMII.ORG/I3X") == filtered
    assert await service.get_relationship_types(namespace_uri="http://EXAMPLE.com/custom/") == graph_items
    assert await service.get_relationship_types(namespace_uri="https://example.com/custom/") == []


@pytest.mark.asyncio
async def test_get_relationship_types_includes_unused_safe_reference_type_declarations() -> None:
    class ReferenceTypeClient(FakeOpcUaClient):
        async def get_reference_types(self) -> list[Any]:
            return [
                SimpleNamespace(
                    node_id="ns=2;i=100",
                    browse_name="Controls",
                    display_name="Controls",
                    namespace_uri="urn:refs",
                    inverse_name="ControlledBy",
                    is_abstract=False,
                    supertype_browse_names=("NonHierarchicalReferences", "References"),
                ),
                SimpleNamespace(
                    node_id="ns=2;i=101",
                    browse_name="ControlledBy",
                    display_name="Controlled By",
                    namespace_uri="urn:refs",
                    inverse_name="Controls",
                    is_abstract=False,
                    supertype_browse_names=("NonHierarchicalReferences", "References"),
                ),
                SimpleNamespace(
                    node_id="ns=2;i=102",
                    browse_name="Signals",
                    display_name="Signals",
                    namespace_uri="urn:refs",
                    inverse_name="SignalOf",
                    is_abstract=False,
                    supertype_browse_names=("NonHierarchicalReferences", "References"),
                ),
                SimpleNamespace(
                    node_id="ns=2;i=103",
                    browse_name="OpaqueLink",
                    display_name="Opaque Link",
                    namespace_uri="urn:refs",
                    inverse_name=None,
                    is_abstract=False,
                    supertype_browse_names=("NonHierarchicalReferences", "References"),
                ),
                SimpleNamespace(
                    node_id="i=35",
                    browse_name="Organizes",
                    display_name="Organizes",
                    namespace_uri="http://opcfoundation.org/UA/",
                    inverse_name="OrganizedBy",
                    is_abstract=False,
                    supertype_browse_names=("HierarchicalReferences", "References"),
                ),
                SimpleNamespace(
                    node_id="i=40",
                    browse_name="HasTypeDefinition",
                    display_name="HasTypeDefinition",
                    namespace_uri="http://opcfoundation.org/UA/",
                    inverse_name="TypeDefinitionOf",
                    is_abstract=False,
                    supertype_browse_names=("References",),
                ),
                SimpleNamespace(
                    node_id="i=32",
                    browse_name="NonHierarchicalReferences",
                    display_name="NonHierarchicalReferences",
                    namespace_uri="http://opcfoundation.org/UA/",
                    inverse_name="",
                    is_abstract=True,
                    supertype_browse_names=("References",),
                ),
            ]

    service = ModelQueryService(ReferenceTypeClient(namespace_infos=[]), _model())

    items = await service.get_relationship_types(namespace_uri="urn:refs")
    by_id = {item["elementId"]: item for item in items}
    signals_inverse_id = "opcua_inverse:nsu=urn:refs;i=102"
    opaque_inverse_id = "opcua_inverse:nsu=urn:refs;i=103"

    assert set(by_id) == {
        "nsu=urn:refs;i=100",
        "nsu=urn:refs;i=101",
        "nsu=urn:refs;i=102",
        "nsu=urn:refs;i=103",
        signals_inverse_id,
        opaque_inverse_id,
    }
    assert by_id["nsu=urn:refs;i=100"]["reverseOf"] == "nsu=urn:refs;i=101"
    assert by_id["nsu=urn:refs;i=101"]["reverseOf"] == "nsu=urn:refs;i=100"
    assert by_id["nsu=urn:refs;i=101"]["displayName"] == "Controlled By"
    assert by_id["nsu=urn:refs;i=102"]["reverseOf"] == signals_inverse_id
    assert by_id[signals_inverse_id]["relationshipId"] == "SignalOf"
    assert by_id[signals_inverse_id]["reverseOf"] == "nsu=urn:refs;i=102"
    assert by_id["nsu=urn:refs;i=103"]["reverseOf"] == opaque_inverse_id
    assert by_id[opaque_inverse_id]["relationshipId"] == "inverseOf_OpaqueLink"
    assert by_id[opaque_inverse_id]["reverseOf"] == "nsu=urn:refs;i=103"
    assert all("inverseName" not in item for item in items)


@pytest.mark.asyncio
async def test_unpaired_reference_type_gets_a_registered_inverse_without_nonstandard_fields() -> None:
    class ReferenceTypeClient(FakeOpcUaClient):
        async def get_reference_types(self) -> list[Any]:
            return [
                SimpleNamespace(
                    node_id="i=35",
                    expanded_node_id="nsu=http://opcfoundation.org/UA/;i=35",
                    browse_name="Organizes",
                    display_name="Organizes",
                    namespace_uri="http://opcfoundation.org/UA/",
                    inverse_name="OrganizedBy",
                    is_abstract=False,
                    supertype_browse_names=("HierarchicalReferences", "References"),
                )
            ]

    forward_id = "nsu=http://opcfoundation.org/UA/;i=35"
    inverse_id = f"opcua_inverse:{forward_id}"
    service = ModelQueryService(ReferenceTypeClient(namespace_infos=[]), _model())

    items = await service.get_relationship_types(namespace_uri="http://opcfoundation.org/UA/")
    by_id = {item["elementId"]: item for item in items}

    assert set(by_id) == {forward_id, inverse_id}
    assert by_id[forward_id] == {
        "elementId": forward_id,
        "displayName": "Organizes",
        "namespaceUri": "http://opcfoundation.org/UA/",
        "relationshipId": "Organizes",
        "reverseOf": inverse_id,
    }
    assert by_id[inverse_id] == {
        "elementId": inverse_id,
        "displayName": "OrganizedBy",
        "namespaceUri": "http://opcfoundation.org/UA/",
        "relationshipId": "OrganizedBy",
        "reverseOf": forward_id,
    }


@pytest.mark.asyncio
async def test_reference_type_catalog_failure_falls_back_to_mapped_relationship_types() -> None:
    class FailedReferenceTypeClient(FakeOpcUaClient):
        async def get_reference_types(self) -> list[Any]:
            raise RuntimeError("reference type browse failed")

    model = _model()
    model.graph_relationship_names = {"ConnectedTo"}
    model.graph_relationship_namespace_by_id = {"ConnectedTo": "urn:used"}
    service = ModelQueryService(FailedReferenceTypeClient(namespace_infos=[]), model)

    items = await service.get_relationship_types()

    assert {item["elementId"] for item in items} == {
        "HasParent",
        "HasChildren",
        "HasComponent",
        "ComponentOf",
        "ConnectedTo",
    }


@pytest.mark.asyncio
async def test_reference_type_catalog_skips_invalid_ids_and_non_list_results(caplog: pytest.LogCaptureFixture) -> None:
    class InvalidReferenceTypeClient(FakeOpcUaClient):
        async def get_reference_types(self) -> list[Any]:
            return [
                SimpleNamespace(
                    node_id="not-a-node-id",
                    browse_name="Invalid",
                    display_name="Invalid",
                    namespace_uri="urn:invalid",
                    inverse_name=None,
                    is_abstract=False,
                )
            ]

    service = ModelQueryService(InvalidReferenceTypeClient(namespace_infos=[]), _model())
    caplog.set_level("WARNING")
    assert {item["elementId"] for item in await service.get_relationship_types()} == {
        "HasParent",
        "HasChildren",
        "HasComponent",
        "ComponentOf",
    }
    assert "Skipping OPC UA ReferenceType without canonical NodeId" in caplog.text

    class NonListReferenceTypeClient(FakeOpcUaClient):
        async def get_reference_types(self) -> Any:
            return (SimpleNamespace(browse_name="Ignored"),)

    non_list_service = ModelQueryService(NonListReferenceTypeClient(namespace_infos=[]), _model())
    assert {item["elementId"] for item in await non_list_service.get_relationship_types()} == {
        "HasParent",
        "HasChildren",
        "HasComponent",
        "ComponentOf",
    }


@pytest.mark.asyncio
async def test_nonreciprocal_declaration_pair_uses_synthetic_inverses() -> None:
    class ReferenceTypeClient(FakeOpcUaClient):
        async def get_reference_types(self) -> list[Any]:
            return [
                SimpleNamespace(
                    node_id="ns=2;i=100",
                    browse_name="Forward",
                    display_name="Forward",
                    namespace_uri="urn:references",
                    inverse_name="Reverse",
                    is_abstract=False,
                ),
                SimpleNamespace(
                    node_id="ns=2;i=101",
                    browse_name="Reverse",
                    display_name="Reverse",
                    namespace_uri="urn:references",
                    inverse_name="Forward",
                    is_abstract=False,
                ),
                SimpleNamespace(
                    node_id="ns=2;i=102",
                    browse_name="Forward",
                    display_name="Other Forward",
                    namespace_uri="urn:references",
                    inverse_name="Reverse",
                    is_abstract=False,
                ),
            ]

    service = ModelQueryService(ReferenceTypeClient(namespace_infos=[]), _model())
    by_id = {item["elementId"]: item for item in await service.get_relationship_types(namespace_uri="urn:references")}
    forward_id = "nsu=urn:references;i=100"
    reverse_id = "nsu=urn:references;i=101"
    synthetic_inverse_id = f"opcua_inverse:{forward_id}"

    assert by_id[forward_id]["reverseOf"] == synthetic_inverse_id
    assert by_id[synthetic_inverse_id]["reverseOf"] == forward_id
    assert by_id[reverse_id]["reverseOf"] == f"opcua_inverse:{reverse_id}"


@pytest.mark.asyncio
async def test_reference_type_catalog_keeps_node_identity_when_member_names_collide() -> None:
    class ReferenceTypeClient(FakeOpcUaClient):
        async def get_reference_types(self) -> list[Any]:
            return [
                SimpleNamespace(
                    node_id="ns=2;i=100",
                    browse_name="Controls",
                    display_name="Controls",
                    namespace_uri="urn:references",
                    inverse_name="ControlledBy",
                    is_abstract=False,
                    supertype_browse_names=("NonHierarchicalReferences", "References"),
                ),
                SimpleNamespace(
                    node_id="ns=2;i=101",
                    browse_name="ControlledBy",
                    display_name="Controlled By",
                    namespace_uri="urn:references",
                    inverse_name="Controls",
                    is_abstract=False,
                    supertype_browse_names=("NonHierarchicalReferences", "References"),
                ),
            ]

    model = _model()
    model.graph_relationship_names = {"Controls"}
    model.graph_relationship_namespace_by_id = {"Controls": "urn:used"}
    model.graph_relationship_inverse_by_id = {"Controls": "Controls"}
    service = ModelQueryService(ReferenceTypeClient(namespace_infos=[]), model)

    items = await service.get_relationship_types(namespace_uri="urn:references")
    by_id = {item["elementId"]: item for item in items}

    assert set(by_id) == {"nsu=urn:references;i=100", "nsu=urn:references;i=101"}
    assert by_id["nsu=urn:references;i=100"]["reverseOf"] == "nsu=urn:references;i=101"
    assert by_id["nsu=urn:references;i=101"]["reverseOf"] == "nsu=urn:references;i=100"


@pytest.mark.asyncio
async def test_reference_type_id_uses_expanded_node_id_as_canonical_identity() -> None:
    class ReferenceTypeClient(FakeOpcUaClient):
        async def get_reference_types(self) -> list[Any]:
            return [
                SimpleNamespace(
                    node_id="ns=2;i=100",
                    expanded_node_id="nsu=urn:references;i=100",
                    browse_name="NewType",
                    display_name="New Type",
                    namespace_uri="urn:references",
                    inverse_name=None,
                    is_abstract=False,
                    supertype_browse_names=("NonHierarchicalReferences", "References"),
                ),
            ]

    model = _model()
    model.graph_relationship_names = {"urn:references:NewType"}
    model.graph_relationship_namespace_by_id = {"urn:references:NewType": "urn:existing"}
    model.graph_relationship_display_name_by_id = {"urn:references:NewType": "NewType"}
    service = ModelQueryService(ReferenceTypeClient(namespace_infos=[]), model)

    items = await service.get_relationship_types(namespace_uri="urn:references")
    catalog_item = next(item for item in items if item["displayName"] == "New Type")
    inverse_id = "opcua_inverse:nsu=urn:references;i=100"

    assert catalog_item["elementId"] == "nsu=urn:references;i=100"
    assert catalog_item["relationshipId"] == "NewType"
    assert catalog_item["reverseOf"] == inverse_id
    inverse_item = next(item for item in items if item["elementId"] == inverse_id)
    assert inverse_item["relationshipId"] == "inverseOf_NewType"
    assert inverse_item["reverseOf"] == catalog_item["elementId"]


@pytest.mark.asyncio
async def test_namespaces_includes_unused_reference_type_namespaces() -> None:
    class ReferenceTypeClient(FakeOpcUaClient):
        async def get_reference_types(self) -> list[Any]:
            return [
                SimpleNamespace(
                    node_id="ns=3;i=100",
                    browse_name="Signals",
                    display_name="Signals",
                    namespace_uri="urn:unused:reference-types",
                    inverse_name="SignalOf",
                    is_abstract=False,
                    supertype_browse_names=("NonHierarchicalReferences", "References"),
                ),
            ]

    service = ModelQueryService(ReferenceTypeClient(namespace_infos=[]), _model())

    namespaces = await service.get_namespaces()

    assert {item.uri for item in namespaces} == {
        "https://cesmii.org/i3x",
        "urn:unused:reference-types",
    }


@pytest.mark.asyncio
async def test_relationship_id_stays_the_namespace_member_when_element_id_is_qualified() -> None:
    model = _model()
    relationship_id = "nsu=urn:references;i=100"
    inverse_id = f"opcua_inverse:{relationship_id}"
    model.graph_relationship_names = {relationship_id, inverse_id}
    model.graph_relationship_namespace_by_id = {relationship_id: "urn:references", inverse_id: "urn:references"}
    model.graph_relationship_display_name_by_id = {relationship_id: "ConnectedTo", inverse_id: "ConnectedFrom"}
    model.graph_relationship_browse_name_by_id = {relationship_id: "ConnectedTo", inverse_id: "ConnectedFrom"}
    model.graph_relationship_inverse_by_id = {relationship_id: inverse_id, inverse_id: relationship_id}
    service = ModelQueryService(FakeOpcUaClient(namespace_infos=[]), model)

    items = await service.get_relationship_types(namespace_uri="urn:references")
    by_id = {item["elementId"]: item for item in items}

    assert by_id[relationship_id]["relationshipId"] == "ConnectedTo"
    assert by_id[relationship_id]["reverseOf"] == inverse_id
    assert by_id[inverse_id]["relationshipId"] == "ConnectedFrom"
    assert by_id[inverse_id]["reverseOf"] == relationship_id
    assert all("inverseName" not in item for item in items)


@pytest.mark.asyncio
async def test_reference_type_display_name_enriches_an_observed_graph_relationship() -> None:
    class ReferenceTypeClient(FakeOpcUaClient):
        async def get_reference_types(self) -> list[Any]:
            return [
                SimpleNamespace(
                    node_id="ns=2;i=100",
                    browse_name="ConnectedTo",
                    display_name="Connected To",
                    namespace_uri="urn:references",
                    inverse_name="ConnectedFrom",
                    is_abstract=False,
                    supertype_browse_names=("NonHierarchicalReferences", "References"),
                ),
            ]

    model = _model()
    relationship_id = "nsu=urn:references;i=100"
    model.graph_relationship_names = {relationship_id}
    model.graph_relationship_namespace_by_id = {relationship_id: "urn:references"}
    model.graph_relationship_display_name_by_id = {relationship_id: "ConnectedTo"}
    model.graph_relationship_inverse_by_id = {relationship_id: relationship_id}
    model.graph_relationship_inverse_name_by_id = {relationship_id: "ConnectedFrom"}
    service = ModelQueryService(ReferenceTypeClient(namespace_infos=[]), model)

    items = await service.get_relationship_types(namespace_uri="urn:references")
    by_id = {item["elementId"]: item for item in items}

    assert by_id[relationship_id]["displayName"] == "Connected To"
    assert by_id[relationship_id]["relationshipId"] == "ConnectedTo"
    inverse_id = f"opcua_inverse:{relationship_id}"
    assert by_id[relationship_id]["reverseOf"] == inverse_id
    assert by_id[inverse_id]["relationshipId"] == "ConnectedFrom"
    assert all("inverseName" not in item for item in items)


@pytest.mark.asyncio
async def test_inverse_name_is_used_for_synthetic_inverse_browse_name_not_identity() -> None:
    class ReferenceTypeClient(FakeOpcUaClient):
        async def get_reference_types(self) -> list[Any]:
            return [
                SimpleNamespace(
                    node_id="ns=2;i=100",
                    browse_name="inverseOf_Forward",
                    display_name="Inverse Of Forward Type",
                    namespace_uri="urn:references",
                    inverse_name="ForwardedBy",
                    is_abstract=False,
                    supertype_browse_names=("NonHierarchicalReferences", "References"),
                ),
            ]

    model = _model()
    model.graph_relationship_names = {"Forward"}
    model.graph_relationship_namespace_by_id = {"Forward": "urn:references"}
    model.graph_relationship_display_name_by_id = {"Forward": "Forward"}
    model.graph_relationship_inverse_by_id = {"Forward": "Forward"}
    model.graph_relationship_inverse_name_by_id = {"Forward": "ForwardedBy"}
    service = ModelQueryService(ReferenceTypeClient(namespace_infos=[]), model)

    items = await service.get_relationship_types(namespace_uri="urn:references")
    by_id = {item["elementId"]: item for item in items}

    forward_id = "nsu=urn:references;i=100"
    synthetic_inverse_id = f"opcua_inverse:{forward_id}"
    assert synthetic_inverse_id in by_id
    declaration_id = "nsu=urn:references;i=100"
    assert declaration_id in by_id
    assert by_id[declaration_id]["relationshipId"] == "inverseOf_Forward"
    assert by_id[declaration_id]["displayName"] == "Inverse Of Forward Type"
    assert by_id[declaration_id]["reverseOf"] == synthetic_inverse_id
    assert by_id[synthetic_inverse_id]["relationshipId"] == "ForwardedBy"
    assert by_id[synthetic_inverse_id]["reverseOf"] == forward_id
    assert all("inverseName" not in item for item in items)


@pytest.mark.asyncio
async def test_get_relationship_types_uses_modelled_inverse_names() -> None:
    """Reciprocal declared ReferenceTypes use their own identities for reverseOf."""
    model = _model()
    model.graph_relationship_names = {"Monitors", "MonitoredBy"}
    model.graph_relationship_namespace_by_id = {
        "Monitors": "http://example.com/custom",
        "MonitoredBy": "http://example.com/custom",
    }
    model.graph_relationship_inverse_by_id = {"Monitors": "MonitoredBy", "MonitoredBy": "Monitors"}
    service = ModelQueryService(FakeOpcUaClient(namespace_infos=[]), model)

    items = await service.get_relationship_types(namespace_uri="http://example.com/custom")
    assert {item["elementId"] for item in items} == {"Monitors", "MonitoredBy"}
    assert {item["reverseOf"] for item in items} == {"Monitors", "MonitoredBy"}


@pytest.mark.asyncio
async def test_get_relationship_types_keeps_synthetic_inverse_ids_unique_for_shared_names() -> None:
    """Unpaired ReferenceTypes with a shared InverseName get distinct stable inverse IDs."""
    model = _model()
    first_id = "nsu=urn:custom;i=1"
    second_id = "nsu=urn:custom;i=2"
    first_inverse_id = f"opcua_inverse:{first_id}"
    second_inverse_id = f"opcua_inverse:{second_id}"
    model.graph_relationship_names = {first_id, second_id, first_inverse_id, second_inverse_id}
    model.graph_relationship_namespace_by_id = {
        first_id: "http://example.com/custom",
        second_id: "http://example.com/custom",
        first_inverse_id: "http://example.com/custom",
        second_inverse_id: "http://example.com/custom",
    }
    model.graph_relationship_display_name_by_id = {
        first_id: "Alpha",
        second_id: "Beta",
        first_inverse_id: "Shared",
        second_inverse_id: "Shared",
    }
    model.graph_relationship_browse_name_by_id = {
        first_id: "Alpha",
        second_id: "Beta",
        first_inverse_id: "Shared",
        second_inverse_id: "Shared",
    }
    model.graph_relationship_inverse_by_id = {
        first_id: first_inverse_id,
        first_inverse_id: first_id,
        second_id: second_inverse_id,
        second_inverse_id: second_id,
    }
    service = ModelQueryService(FakeOpcUaClient(namespace_infos=[]), model)

    items = await service.get_relationship_types(namespace_uri="http://example.com/custom")
    assert len(items) == len(set(item["elementId"] for item in items))
    by_id = {item["elementId"]: item for item in items}
    assert set(by_id) == {first_id, second_id, first_inverse_id, second_inverse_id}
    assert by_id[first_id]["reverseOf"] == first_inverse_id
    assert by_id[first_inverse_id]["reverseOf"] == first_id
    assert by_id[second_id]["reverseOf"] == second_inverse_id
    assert by_id[second_inverse_id]["reverseOf"] == second_id
    assert all("inverseName" not in item for item in by_id.values())
