from __future__ import annotations

from types import SimpleNamespace

import pytest

from i3x_server.application.errors import ApplicationServiceError
from i3x_server.application.services.model_query import (
    ModelQueryService,
    Namespace,
    ServerCapabilities,
    ServerInfo,
    _build_server_info,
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
    ]
    assert [item.model_dump() for item in second] == [item.model_dump() for item in first]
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
    assert "inverseOf_ConnectedTo" in element_ids
    graph_items = [item for item in items if item["elementId"] in {"ConnectedTo", "inverseOf_ConnectedTo"}]
    assert len(graph_items) == 2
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
async def test_get_relationship_types_uses_modelled_inverse_names() -> None:
    """Natural inverses from the address space replace the invented `inverseOf_<name>` names."""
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
async def test_get_relationship_types_emits_each_reverse_record_once() -> None:
    """Two forwards sharing a reverse id must not duplicate the record or dangle the chain."""
    model = _model()
    model.graph_relationship_names = {"Alpha", "Beta"}
    model.graph_relationship_namespace_by_id = {
        "Alpha": "http://example.com/custom",
        "Beta": "http://example.com/custom",
    }
    model.graph_relationship_inverse_by_id = {"Alpha": "Shared", "Beta": "Shared"}
    service = ModelQueryService(FakeOpcUaClient(namespace_infos=[]), model)

    items = await service.get_relationship_types(namespace_uri="http://example.com/custom")
    assert len(items) == len(set(item["elementId"] for item in items))
    by_id = {item["elementId"]: item for item in items}
    assert by_id["Alpha"]["reverseOf"] == "Shared"
    assert by_id["Beta"]["reverseOf"] == "Shared"
    assert by_id["Shared"]["reverseOf"] == "Alpha"
