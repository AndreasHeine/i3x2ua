from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from starlette.requests import Request

from i3x_server.application.state import GatewayState, install_gateway_state
from i3x_server.mcp import (
    McpToolDefinition,
    _InternalASGIResponse,
    _invoke_container_values,
    _invoke_internal_asgi,
    _paginate_mcp_history,
    _paginate_mcp_related,
    _payload_to_response,
    _resolve_override_path,
    _resolve_request_body_schema,
    _resolve_schema,
    _safe_api_prefix,
    _safe_path_parameter_value,
    _safe_request_path,
    _trace_log_fields,
    build_mcp_tools,
    get_api_prefix,
    invoke_mcp_tool,
    load_overrides,
    load_prompt_overrides,
    load_tool_overrides,
)
from i3x_server.mcp.invocation import _query_string
from i3x_server.mcp.model_tools import MCP_MODEL_TOOL_SCHEMAS
from i3x_server.schemas.i3x import ModelNode
from i3x_server.schemas.state import BuildResult


def _request() -> Request:
    app = FastAPI()
    install_gateway_state(app, GatewayState())
    return Request({"type": "http", "app": app, "headers": []})


def _configured_excluded_tools() -> set[str]:
    excluded = load_overrides().get("excluded_tools", [])
    return {name for name in excluded if isinstance(name, str)} if isinstance(excluded, list) else set()


def test_safe_prefix_and_path_helpers() -> None:
    assert _safe_api_prefix("/api/v1") == "/api/v1"
    assert _safe_api_prefix("http://localhost:8000/api") == "/api"
    assert _safe_api_prefix("/") == ""

    assert _safe_api_prefix(" //evil") == ""

    assert _safe_request_path("/api", "/v1/objects") == "/api/v1/objects"
    with pytest.raises(HTTPException):
        _safe_request_path("/api", "v1/objects")
    with pytest.raises(HTTPException):
        _safe_request_path("/api", "/v1/objects?x=1")

    assert _safe_path_parameter_value("id", "abc") == "abc"
    with pytest.raises(HTTPException):
        _safe_path_parameter_value("id", "../bad")


def test_resolve_schema_and_request_body_schema() -> None:
    components = {
        "schemas": {
            "Item": {"type": "object", "properties": {"id": {"type": "string"}}},
            "Bag": {"type": "array", "items": {"$ref": "#/components/schemas/Item"}},
        }
    }
    resolved_item = _resolve_schema({"$ref": "#/components/schemas/Item"}, components)
    assert resolved_item["properties"]["id"]["type"] == "string"

    resolved_bag = _resolve_schema({"$ref": "#/components/schemas/Bag"}, components)
    assert resolved_bag["items"]["properties"]["id"]["type"] == "string"

    schema = _resolve_request_body_schema(
        {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Item"}}}},
        components,
    )
    assert isinstance(schema, dict)
    assert schema["properties"]["id"]["type"] == "string"

    assert _resolve_request_body_schema({}, components) is None


def test_resolve_schema_terminates_on_recursive_and_cyclic_refs() -> None:
    """`$ref` chains must terminate; sibling references stay fully expanded."""
    components = {
        "schemas": {
            "Self": {"type": "object", "properties": {"child": {"$ref": "#/components/schemas/Self"}}},
            "Left": {"type": "object", "properties": {"right": {"$ref": "#/components/schemas/Right"}}},
            "Right": {"type": "object", "properties": {"left": {"$ref": "#/components/schemas/Left"}}},
            "Direct": {"$ref": "#/components/schemas/Direct"},
            "Leaf": {"type": "string"},
        }
    }

    self_schema = _resolve_schema({"$ref": "#/components/schemas/Self"}, components)
    assert self_schema["type"] == "object"
    assert self_schema["properties"]["child"] == {"$ref": "#/components/schemas/Self"}

    cycle = _resolve_schema({"$ref": "#/components/schemas/Left"}, components)
    assert cycle["properties"]["right"]["properties"]["left"] == {"$ref": "#/components/schemas/Left"}

    assert _resolve_schema({"$ref": "#/components/schemas/Direct"}, components) == {
        "$ref": "#/components/schemas/Direct"
    }

    # Two siblings pointing at the same schema each receive a fully expanded copy.
    bag = _resolve_schema(
        {
            "type": "object",
            "properties": {"a": {"$ref": "#/components/schemas/Leaf"}, "b": {"$ref": "#/components/schemas/Leaf"}},
        },
        components,
    )
    assert bag["properties"]["a"] == {"type": "string"}
    assert bag["properties"]["b"] == {"type": "string"}

    # A recursive contract model must not raise RecursionError while tools are built.
    tools = build_mcp_tools(
        {
            "components": components,
            "paths": {
                "/v1/objects/value": {
                    "post": {
                        "operationId": "queryLastKnownValuesV1",
                        "requestBody": {
                            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Self"}}},
                        },
                    }
                }
            },
        },
        overrides={},
    )
    input_schema = tools["queryLastKnownValuesV1"].input_schema
    assert input_schema["properties"]["body"]["properties"]["child"] == {"$ref": "#/components/schemas/Self"}


def test_resolve_schema_cuts_absurd_nesting_without_cyclic_output() -> None:
    """A hand-augmented structure that nests forever is truncated, not expanded to infinity."""
    node: dict[str, Any] = {"type": "object", "description": "nested"}
    node["properties"] = {"child": node}

    resolved = _resolve_schema(node, {})
    assert resolved["type"] == "object"
    assert isinstance(json.dumps(resolved), str)


def test_build_mcp_tools_and_api_prefix_from_openapi() -> None:
    openapi = {
        "servers": [{"url": "/api"}],
        "components": {"schemas": {"Payload": {"type": "object", "properties": {"x": {"type": "integer"}}}}},
        "paths": {
            "/v1/objects/{id}": {
                "get": {
                    "operationId": "getObject",
                    "summary": "Get object",
                    "parameters": [
                        {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}},
                        {"name": "expand", "in": "query", "required": False, "schema": {"type": "boolean"}},
                    ],
                }
            },
            "/v1/update": {
                "post": {
                    "operationId": "updateObject",
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Payload"}}},
                    },
                }
            },
            "/v1/objects": {
                "get": {
                    "operationId": "getObjectsV1",
                    "parameters": [
                        {"name": "root", "in": "query", "schema": {"type": "boolean"}},
                    ],
                }
            },
            "/v1/objects/related": {
                "post": {
                    "operationId": "queryRelatedObjectsV1",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"elementIds": {"type": "array"}},
                                }
                            }
                        },
                    },
                }
            },
            "/mcp/tools": {"get": {"operationId": "internalMcp"}},
        },
    }
    tools = build_mcp_tools(openapi)
    expected_tools = {
        "getObject",
        "updateObject",
        "getObjectsV1",
        "queryRelatedObjectsV1",
        "readContainerValues",
    }
    expected_tools.update(MCP_MODEL_TOOL_SCHEMAS)
    assert set(tools) == expected_tools - _configured_excluded_tools()
    for name in ("findElementsByName", "findElementsByNamespace", "findElementsByRole"):
        if name not in tools:
            continue
        description = tools[name].description.lower()
        assert "not for model discovery or inventory" in description
        assert "do not page through broad results" in description
    if "searchModelElements" in tools:
        search_description = tools["searchModelElements"].description.lower()
        assert "not for model discovery or inventory" in search_description
        assert "filtered miss does not" in search_description
    if "getObject" in tools:
        assert tools["getObject"].path_parameters == ("id",)
    if "updateObject" in tools:
        assert tools["updateObject"].body_required is True
    if "getObjectsV1" in tools:
        assert tools["getObjectsV1"].input_schema["properties"]["limit"] == {
            "type": "integer",
            "minimum": 1,
            "maximum": 500,
        }
    if "queryRelatedObjectsV1" in tools:
        assert tools["queryRelatedObjectsV1"].input_schema["properties"]["body"]["properties"]["limit"] == {
            "type": "integer",
            "minimum": 1,
            "maximum": 500,
        }
    if "readContainerValues" in tools:
        assert tools["readContainerValues"].input_schema["required"] == ["containerId"]
        assert tools["readContainerValues"].input_schema["properties"]["limit"]["maximum"] == 50
        assert tools["readContainerValues"].annotations["readOnlyHint"] is True
        assert tools["readContainerValues"].annotations["destructiveHint"] is False
    assert all(
        tools[name].annotations["readOnlyHint"]
        for name in (
            "searchModelElements",
            "getElementContext",
            "summarizeSubtree",
            "traceRelationshipPath",
            "resolveElementIdsToNodeIds",
            "resolveNodeIdsToElementIds",
        )
        if name in tools
    )
    assert get_api_prefix(openapi) == "/api"


def test_build_mcp_tools_excludes_configured_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "i3x_server.mcp.tool_definitions.load_overrides",
        lambda: {
            "tools": {},
            "prompts": {},
            "excluded_tools": ["readContainerValues", "searchModelElements", "getObject"],
        },
    )
    openapi = {
        "paths": {
            "/v1/object": {
                "get": {
                    "operationId": "getObject",
                    "summary": "Get object",
                }
            }
        }
    }

    tools = build_mcp_tools(openapi)

    assert "readContainerValues" not in tools
    assert "searchModelElements" not in tools
    assert "getObject" not in tools
    assert "getBrowsePath" in tools


def test_build_mcp_tools_applies_overrides_to_cached_model_tools() -> None:
    tools = build_mcp_tools(
        {"paths": {}},
        overrides={
            "searchModelElements": {
                "description": "Find a specific element for this deployment.",
                "priority": "low",
                "keywords": ["deployment lookup"],
            }
        },
    )

    assert tools["searchModelElements"].description == "Find a specific element for this deployment."
    assert tools["searchModelElements"].priority == "low"
    assert tools["searchModelElements"].keywords == ("deployment lookup",)
    assert tools["getBrowsePath"].description.startswith("Get an element's canonical")
    assert tools["getBrowsePath"].priority == "high"
    assert tools["getBrowsePath"].keywords == ()


@pytest.mark.asyncio
async def test_cached_model_mcp_tools_search_context_subtree_and_path() -> None:
    root = ModelNode(
        id="asset-root",
        name="Plant",
        kind="asset",
        source_node_id="ns=2;s=Plant",
        children=["asset-machine"],
        semantic_role="group",
        metadata={
            "uaNodeId": "ns=2;i=1001",
            "expandedNodeId": "nsu=urn:plant;i=1001",
            "namespaceUri": "urn:plant",
        },
    )
    machine = ModelNode(
        id="asset-machine",
        name="Mixer",
        kind="asset",
        source_node_id="ns=2;s=Mixer",
        parent_id="asset-root",
        children=["property-temperature"],
        semantic_role="component",
        metadata={
            "uaNodeId": "ns=2;s=Mixer",
            "expandedNodeId": "nsu=urn:plant;s=Mixer",
            "namespaceUri": "urn:plant",
            "appliedProfileIds": ["machinery"],
        },
    )
    temperature = ModelNode(
        id="property-temperature",
        name="Temperature",
        kind="property",
        type="Float",
        source_node_id="ns=2;s=Temperature",
        parent_id="asset-machine",
        semantic_role="datapoint",
        mapping_confidence="high",
        metadata={
            "uaNodeId": "ns=2;s=Temperature",
            "expandedNodeId": "nsu=urn:plant;s=Temperature",
            "namespaceUri": "urn:plant",
            "description": "Mixer temperature",
            "accessLevel": 3,
            "userAccessLevel": 2,
            "writable": True,
        },
    )
    model = BuildResult(
        nodes_by_id={node.id: node for node in (root, machine, temperature)},
        root_ids=["asset-root"],
        children_by_id={
            "asset-root": ["asset-machine"],
            "asset-machine": ["property-temperature"],
            "property-temperature": [],
        },
        instances_by_type_id={},
        property_to_node={"property-temperature": temperature.source_node_id},
        action_to_method={},
        hierarchy_children_by_id={"asset-root": ["asset-machine"]},
        composition_children_by_id={"asset-machine": ["property-temperature"]},
        hierarchy_parent_by_id={"asset-machine": "asset-root"},
        composition_parent_by_id={"property-temperature": "asset-machine"},
        i3x_hierarchy_relationships={
            "HasChildren": {"asset-root": ["asset-machine"]},
            "HasParent": {"asset-machine": ["asset-root"]},
        },
        i3x_composition_relationships={
            "HasComponent": {"asset-machine": ["property-temperature"]},
            "ComponentOf": {"property-temperature": ["asset-machine"]},
        },
        graph_related_by_id={
            "asset-machine": [("FlowsTo", "asset-root")],
            "asset-root": [("FlowsTo", "asset-machine")],
        },
        graph_relationship_names={"FlowsTo"},
        graph_relationship_namespace_by_id={"FlowsTo": "urn:plant"},
        graph_relationship_display_name_by_id={"FlowsTo": "FlowsTo"},
        graph_relationship_browse_name_by_id={"FlowsTo": "FlowsTo"},
        graph_relationship_inverse_by_id={"FlowsTo": "FlowsTo"},
        graph_relationship_inverse_name_by_id={"FlowsTo": "FlowsFrom"},
        semantic_role_by_id={
            "asset-root": "group",
            "asset-machine": "component",
            "property-temperature": "datapoint",
        },
        mapping_confidence_by_id={"property-temperature": "high"},
        applied_profile_ids_by_id={"asset-machine": ["machinery"]},
        namespace_uri_by_id={
            "asset-root": "urn:plant",
            "asset-machine": "urn:plant",
            "property-temperature": "urn:plant",
        },
        element_id_by_node_id={
            "ns=2;s=Temperature": "property-temperature",
            "ns=2;s=Mixer": "asset-machine",
            "ns=2;i=1001": "asset-root",
        },
        element_id_by_expanded_node_id={
            "nsu=urn:plant;s=Temperature": "property-temperature",
            "nsu=urn:plant;s=Mixer": "asset-machine",
            "nsu=urn:plant;i=1001": "asset-root",
        },
        namespace_uri_by_index={2: "urn:plant"},
    )
    request = _request()
    request.app.state.model_cache = model
    identity_request = _request()
    identity_request.app.state.model_cache = model

    async def forbid_model_build(_: Request) -> BuildResult:
        pytest.fail("Cached-model tools must not request or build a model")

    request.app.state.mcp_model_provider = AsyncMock(side_effect=forbid_model_build)
    identity_request.app.state.mcp_model_provider = AsyncMock(side_effect=forbid_model_build)
    tools = build_mcp_tools({"paths": {}}, overrides={})

    resolved_elements = await invoke_mcp_tool(
        identity_request,
        tools["resolveElementIdsToNodeIds"],
        {"elementIds": ["asset-machine", "missing", "property-temperature"]},
    )
    assert resolved_elements["body"]["success"] is False
    assert resolved_elements["body"]["items"] == [
        {
            "success": True,
            "elementId": "asset-machine",
            "nodeId": "ns=2;s=Mixer",
            "expandedNodeId": "nsu=urn:plant;s=Mixer",
            "name": "Mixer",
            "kind": "asset",
        },
        {
            "success": False,
            "elementId": "missing",
            "error": {"code": 404, "message": "ElementId not found"},
        },
        {
            "success": True,
            "elementId": "property-temperature",
            "nodeId": "ns=2;s=Temperature",
            "expandedNodeId": "nsu=urn:plant;s=Temperature",
            "name": "Temperature",
            "kind": "property",
        },
    ]

    resolved_node_ids = await invoke_mcp_tool(
        identity_request,
        tools["resolveNodeIdsToElementIds"],
        {
            "nodeIds": [
                "ns=2;s=Mixer",
                "ns=02;s=Mixer",
                "nsu=urn:plant;s=Mixer",
                "ns=2;i=01001",
                "nsu=urn:plant;i=1001",
                "ns=2;s=not-found",
                "not-a-node-id",
            ]
        },
    )
    assert resolved_node_ids["body"]["success"] is False
    assert [item.get("elementId") for item in resolved_node_ids["body"]["items"]] == [
        "asset-machine",
        "asset-machine",
        "asset-machine",
        "asset-root",
        "asset-root",
        None,
        None,
    ]
    assert resolved_node_ids["body"]["items"][5]["error"]["code"] == 404
    assert resolved_node_ids["body"]["items"][6]["error"]["code"] == 400

    missing_cache_request = _request()
    with pytest.raises(HTTPException) as unavailable:
        await invoke_mcp_tool(
            missing_cache_request,
            tools["resolveNodeIdsToElementIds"],
            {"nodeIds": ["ns=2;s=Mixer"]},
        )
    assert unavailable.value.status_code == 503

    # A cache miss must answer 503 for every cached-model tool instead of starting discovery.
    for tool_name, arguments in (
        ("searchModelElements", {"text": "temperature"}),
        ("getElementContext", {"elementId": "asset-machine"}),
        ("summarizeSubtree", {"rootElementId": "asset-root"}),
        ("traceRelationshipPath", {"sourceElementId": "asset-root", "targetElementId": "asset-machine"}),
    ):
        with pytest.raises(HTTPException) as unavailable:
            await invoke_mcp_tool(missing_cache_request, tools[tool_name], arguments)
        assert unavailable.value.status_code == 503

    search = await invoke_mcp_tool(
        request,
        tools["searchModelElements"],
        {"text": "temperature", "kind": "property"},
    )
    assert search["status_code"] == 200
    assert search["body"]["total"] == 1
    assert search["body"]["items"][0]["elementId"] == "property-temperature"
    assert search["body"]["items"][0]["mappingConfidence"] == "high"
    assert search["body"]["items"][0]["writable"] is True

    for arguments in ({}, {"text": ""}, {"text": "  ", "kind": "asset"}):
        with pytest.raises(HTTPException) as exc:
            await invoke_mcp_tool(request, tools["searchModelElements"], arguments)
        assert exc.value.status_code == 400

    context = await invoke_mcp_tool(
        request,
        tools["getElementContext"],
        {"elementId": "asset-machine"},
    )
    assert context["body"]["ancestors"][0]["node"]["elementId"] == "asset-root"
    assert context["body"]["parents"][0]["plane"] == "hierarchy"
    assert context["body"]["children"]["composition"]["items"][0]["elementId"] == "property-temperature"
    assert any(item["relationshipType"] == "FlowsTo" for item in context["body"]["relationships"]["items"])
    temperature_context = await invoke_mcp_tool(
        request,
        tools["getElementContext"],
        {"elementId": "property-temperature"},
    )
    assert temperature_context["body"]["element"]["writable"] is True
    assert temperature_context["body"]["source"]["extendedAttributes"]["userAccessLevel"] == 2

    subtree = await invoke_mcp_tool(
        request,
        tools["summarizeSubtree"],
        {"rootElementId": "asset-root", "maxNodes": 2},
    )
    assert subtree["body"]["totalNodes"] == 2
    assert subtree["body"]["truncated"] is True
    assert subtree["body"]["tree"]["children"][0]["node"]["elementId"] == "asset-machine"

    path = await invoke_mcp_tool(
        request,
        tools["traceRelationshipPath"],
        {"sourceElementId": "asset-root", "targetElementId": "property-temperature"},
    )
    assert path["body"]["found"] is True
    assert path["body"]["pathLength"] == 2
    assert [step["relationship"]["plane"] for step in path["body"]["path"] if "relationship" in step] == [
        "hierarchy",
        "composition",
    ]

    request.app.state.mcp_model_provider.assert_not_awaited()
    identity_request.app.state.mcp_model_provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_container_values_reads_only_descendant_properties_in_bounded_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = SimpleNamespace(id="memory", name="Memory", kind="asset")
    nodes = {"memory": container}
    children = [f"property-{index}" for index in range(11)]
    for index, element_id in enumerate(children):
        nodes[element_id] = SimpleNamespace(id=element_id, name=f"Tag_{index}", kind="property")
    nodes["group"] = SimpleNamespace(id="group", name="Group", kind="asset")
    nodes["action"] = SimpleNamespace(id="action", name="Reset", kind="action")
    nodes["event"] = SimpleNamespace(id="event", name="Alarm", kind="eventSource")
    children.extend(["group", "action", "event"])
    nodes["group"].children = ["property-nested"]
    nodes["property-nested"] = SimpleNamespace(id="property-nested", name="Nested", kind="property")
    model = SimpleNamespace(
        nodes_by_id=nodes,
        children_by_id={"memory": children, "group": ["property-nested"]},
    )
    request = _request()
    request.app.state.mcp_api_prefix = "/api"

    async def fake_get_model(_: Request) -> Any:
        return model

    request.app.state.mcp_model_provider = fake_get_model
    batches: list[list[str]] = []

    async def fake_internal_asgi(**kwargs: Any) -> _InternalASGIResponse:
        element_ids = kwargs["request_body"]["elementIds"]
        batches.append(element_ids)
        body = {
            "results": [
                {
                    "success": True,
                    "elementId": element_id,
                    "result": {
                        "isComposition": False,
                        "value": element_id,
                        "quality": "Good",
                        "timestamp": "2026-01-01T00:00:00Z",
                    },
                }
                for element_id in element_ids
            ]
        }
        return _InternalASGIResponse(200, {"content-type": "application/json"}, json.dumps(body).encode())

    monkeypatch.setattr("i3x_server.mcp.invocation._invoke_internal_asgi", fake_internal_asgi)
    response = await _invoke_container_values(request, container_id="memory", limit=50, offset=0)
    body = json.loads(response.body)

    assert response.status_code == 200
    assert body["total"] == 12
    assert body["returned"] == 12
    assert body["success"] is True
    assert [len(batch) for batch in batches] == [10, 2]
    assert all("memory" not in batch for batch in batches)
    assert body["items"][0]["name"] == "Tag_0"
    assert body["items"][0]["value"] == {
        "value": "property-0",
        "quality": "Good",
        "timestamp": "2026-01-01T00:00:00Z",
    }
    assert body["items"][-1]["name"] == "Nested"


def test_mcp_pagination_helpers_preserve_total_and_next_offset() -> None:
    related = {
        "success": True,
        "results": [
            {
                "success": True,
                "elementId": "asset-1",
                "result": [{"id": "one"}, {"id": "two"}, {"id": "three"}],
            }
        ],
    }
    paged_related = _paginate_mcp_related(related, limit=1, offset=1)
    assert paged_related["results"][0]["result"] == [{"id": "two"}]
    assert paged_related["results"][0]["pagination"] == {
        "total": 3,
        "returned": 1,
        "offset": 1,
        "nextOffset": 2,
    }

    history = {
        "success": True,
        "results": [
            {
                "success": True,
                "elementId": "signal-1",
                "result": {"values": [{"value": 1}, {"value": 2}, {"value": 3}]},
            }
        ],
    }
    paged_history = _paginate_mcp_history(history, limit=1, offset=2)
    assert paged_history["results"][0]["result"]["values"] == [{"value": 3}]
    assert paged_history["results"][0]["result"]["pagination"] == {
        "total": 3,
        "returned": 1,
        "offset": 2,
    }


def test_load_overrides_variants(tmp_path: Path) -> None:
    schema_path = tmp_path / "mcp_overrides.schema.json"
    schema_path.write_text(
        json.dumps(
            {
                "type": "object",
                "properties": {
                    "tools": {"type": "object"},
                    "prompts": {"type": "object"},
                },
                "additionalProperties": True,
            }
        ),
        encoding="utf-8",
    )
    overrides_path = tmp_path / "mcp_overrides.json"
    overrides_path.write_text(
        json.dumps(
            {
                "tools": {"toolA": {"description": "A"}},
                "prompts": {"promptA": {"description": "P", "inputs": ["x"], "template": "{{x}}"}},
            }
        ),
        encoding="utf-8",
    )

    loaded = load_overrides(overrides_path, schema_path)
    assert "tools" in loaded
    assert load_tool_overrides(overrides_path, schema_path) == {"toolA": {"description": "A"}}
    assert "promptA" in load_prompt_overrides(overrides_path, schema_path)

    missing = tmp_path / "missing.json"
    assert load_overrides(missing, schema_path) == {}

    invalid = tmp_path / "invalid.json"
    invalid.write_text("[1,2,3]", encoding="utf-8")
    assert load_overrides(invalid, schema_path) == {}

    malformed = tmp_path / "malformed.json"
    malformed.write_text("{", encoding="utf-8")
    assert load_overrides(malformed, schema_path) == {}


def test_resolve_override_path_absolute_and_relative(tmp_path: Path) -> None:
    absolute = tmp_path / "overrides.json"
    assert _resolve_override_path(absolute) == absolute
    resolved = _resolve_override_path("overrides/mcp_overrides.json")
    assert resolved.name == "mcp_overrides.json"


@pytest.mark.asyncio
async def test_invoke_mcp_tool_validation_errors() -> None:
    request = _request()
    tool = McpToolDefinition(
        name="getObject",
        description="Get object",
        method="GET",
        path="/v1/objects/{id}",
        input_schema={
            "type": "object",
            "properties": {"id": {"type": "string"}, "body": {"type": "object"}},
            "required": ["id"],
        },
        path_parameters=("id",),
        query_parameters=(),
        body_required=False,
    )

    with pytest.raises(HTTPException) as unexpected:
        await invoke_mcp_tool(request, tool, {"id": "a", "extra": 1})
    assert unexpected.value.status_code == 400

    with pytest.raises(HTTPException) as missing_required:
        await invoke_mcp_tool(request, tool, {})
    assert missing_required.value.status_code == 400

    body_tool = McpToolDefinition(
        name="postObject",
        description="Post object",
        method="POST",
        path="/v1/update",
        input_schema={"type": "object", "properties": {"body": {"type": "object"}}, "required": ["body"]},
        path_parameters=(),
        query_parameters=(),
        body_required=True,
    )
    with pytest.raises(HTTPException) as missing_body:
        await invoke_mcp_tool(request, body_tool, {})
    assert missing_body.value.status_code == 400


@pytest.mark.asyncio
async def test_get_objects_defaults_to_root_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    request = _request()
    captured: dict[str, object] = {}

    async def fake_invoke_internal_asgi(**kwargs: object) -> _InternalASGIResponse:
        captured.update(kwargs)
        return _InternalASGIResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            body=(
                b'{"success":true,"result":['
                b'{"elementId":"asset-1","displayName":"PLC_1"},'
                b'{"elementId":"asset-2","displayName":"PLC_2"},'
                b'{"elementId":"asset-3","displayName":"PLC_3"}]}'
            ),
        )

    monkeypatch.setattr("i3x_server.mcp.invocation._invoke_internal_asgi", fake_invoke_internal_asgi)
    tool = McpToolDefinition(
        name="getObjectsV1",
        description="Discover objects",
        method="GET",
        path="/v1/objects",
        input_schema={
            "type": "object",
            "properties": {
                "root": {"type": "boolean"},
                "limit": {"type": "integer"},
                "offset": {"type": "integer"},
            },
        },
        path_parameters=(),
        query_parameters=("root",),
        body_required=False,
    )

    result = await invoke_mcp_tool(request, tool, {})
    assert captured["query_params"] == {"root": True}
    assert result["body"]["pagination"] == {"total": 3, "returned": 3, "offset": 0}

    result = await invoke_mcp_tool(request, tool, {"root": False, "limit": 1, "offset": 1})
    assert captured["query_params"] == {"root": False}
    assert result["body"]["result"] == [{"elementId": "asset-2", "displayName": "PLC_2"}]
    assert result["body"]["pagination"] == {"total": 3, "returned": 1, "offset": 1, "nextOffset": 2}


@pytest.mark.asyncio
async def test_related_pagination_is_mcp_only(monkeypatch: pytest.MonkeyPatch) -> None:
    request = _request()
    captured: dict[str, object] = {}
    response_body = {
        "success": True,
        "results": [
            {
                "success": True,
                "elementId": "asset-1",
                "result": [
                    {"sourceRelationship": "HasComponent", "object": {"elementId": "one"}},
                    {"sourceRelationship": "HasComponent", "object": {"elementId": "two"}},
                ],
            }
        ],
    }

    async def fake_invoke_internal_asgi(**kwargs: object) -> _InternalASGIResponse:
        captured.update(kwargs)
        return _InternalASGIResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            body=json.dumps(response_body).encode(),
        )

    monkeypatch.setattr("i3x_server.mcp.invocation._invoke_internal_asgi", fake_invoke_internal_asgi)
    tool = McpToolDefinition(
        name="queryRelatedObjectsV1",
        description="Navigate related objects",
        method="POST",
        path="/v1/objects/related",
        input_schema={"type": "object", "properties": {"body": {"type": "object"}}},
        path_parameters=(),
        query_parameters=(),
        body_required=True,
    )

    result = await invoke_mcp_tool(
        request,
        tool,
        {"body": {"elementIds": ["asset-1"], "limit": 1, "offset": 1}},
    )
    assert captured["request_body"] == {"elementIds": ["asset-1"]}
    assert result["body"]["results"][0]["result"] == [
        {"sourceRelationship": "HasComponent", "object": {"elementId": "two"}}
    ]
    assert result["body"]["results"][0]["pagination"] == {
        "total": 2,
        "returned": 1,
        "offset": 1,
    }


def test_payload_to_response_variants() -> None:
    json_response = _payload_to_response({"status_code": 200, "body": {"ok": True}})
    assert json_response.status_code == 200

    text_response = _payload_to_response(
        {
            "status_code": 202,
            "body": {"text": "accepted", "content_type": "text/plain"},
        }
    )
    assert text_response.status_code == 202

    passthrough = _payload_to_response({"hello": "world"})
    assert passthrough.status_code == 200


def test_trace_log_fields_from_header_and_default() -> None:
    request_with_trace = _request()
    request_with_trace.scope["headers"] = [(b"traceparent", b"00-0123456789abcdef0123456789abcdef-0123456789abcdef-01")]
    assert _trace_log_fields(request_with_trace) == ("0123456789abcdef0123456789abcdef", "0123456789abcdef")

    request_without_trace = _request()
    request_without_trace.scope["headers"] = []
    assert _trace_log_fields(request_without_trace) == ("-", "-")


@pytest.mark.asyncio
async def test_invoke_internal_asgi_and_call_path_helpers() -> None:
    app = FastAPI()

    @app.get("/ok")
    async def ok() -> dict[str, bool]:
        return {"ok": True}

    response = await _invoke_internal_asgi(app=app, method="GET", path="/ok", query_params={}, request_body=None)
    assert response.status_code == 200
    assert response.headers.get("content-type", "").startswith("application/json")

    post_app = FastAPI()

    @post_app.post("/echo")
    async def echo(payload: dict[str, object]) -> dict[str, object]:
        return payload

    echoed = await _invoke_internal_asgi(
        app=post_app,
        method="POST",
        path="/echo",
        query_params={},
        request_body={"x": 1},
    )
    assert echoed.status_code == 200
    assert json.loads(echoed.body.decode("utf-8")) == {"x": 1}


def test_internal_asgi_query_string_encoding_is_byte_identical() -> None:
    """The stdlib encoder must emit exactly the bytes ``httpx.QueryParams`` produced."""
    assert _query_string({}) == b""
    assert _query_string({"plain": "abc"}) == b"plain=abc"
    # Spaces as ``+`` (not ``%20``), sequences repeat their key, booleans render lowercase, and
    # non-ASCII values are percent-encoded as UTF-8 so the result stays ASCII.
    assert _query_string({"q": "pH Wert/ä", "flag": True, "tags": ["a b", "c&d"], "pct": "100%", "empty": ""}) == (
        b"q=pH+Wert%2F%C3%A4&flag=true&tags=a+b&tags=c%26d&pct=100%25&empty="
    )
    assert _query_string({"flag": False, "nested": [True, 2, "x y"]}) == b"flag=false&nested=true&nested=2&nested=x+y"


@pytest.mark.asyncio
async def test_internal_asgi_decodes_unicode_query_params_at_the_route() -> None:
    """Encoded MCP arguments arrive at the route decoded, including multi-value keys."""
    app = FastAPI()

    @app.get("/echo")
    async def echo(request: Request) -> dict[str, Any]:
        return {
            "q": request.query_params.get("q"),
            "flag": request.query_params.get("flag"),
            "tags": request.query_params.getlist("tags"),
        }

    response = await _invoke_internal_asgi(
        app=app,
        method="GET",
        path="/echo",
        query_params={"q": "pH Wert/ä", "flag": True, "tags": ["a b", "c&d"]},
        request_body=None,
    )

    assert response.status_code == 200
    assert json.loads(response.body.decode("utf-8")) == {"q": "pH Wert/ä", "flag": "true", "tags": ["a b", "c&d"]}
