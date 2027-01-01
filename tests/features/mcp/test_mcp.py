"""MCP protocol and tools testing."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import pytest
from fastapi.testclient import TestClient

import i3x_server.api.mcp.resources as mcp_resources
from i3x_server.mcp import get_api_prefix, load_overrides
from i3x_server.schemas.state import OpcUaGraphEdge
from tests.conftest import _client_with_env, fastapi_app


def _resolve_openapi_schema(schema: Any, components: Mapping[str, Any]) -> Any:
    if not isinstance(schema, Mapping):
        return schema

    if "$ref" in schema:
        ref = schema["$ref"]
        if not isinstance(ref, str):
            return dict(schema)
        prefix = "#/components/schemas/"
        if not ref.startswith(prefix):
            return {"$ref": ref}
        schema_name = ref.removeprefix(prefix)
        schemas = components.get("schemas", {})
        if isinstance(schemas, Mapping) and schema_name in schemas:
            return _resolve_openapi_schema(schemas[schema_name], components)
        return {"$ref": ref}

    resolved: dict[str, Any] = dict(schema)
    for key in ("allOf", "anyOf", "oneOf"):
        value = resolved.get(key)
        if isinstance(value, list):
            resolved[key] = [_resolve_openapi_schema(item, components) for item in value]

    properties = resolved.get("properties")
    if isinstance(properties, Mapping):
        resolved["properties"] = {
            str(name): _resolve_openapi_schema(value, components) for name, value in properties.items()
        }

    items = resolved.get("items")
    if items is not None:
        resolved["items"] = _resolve_openapi_schema(items, components)

    return resolved


def _pick_concrete_schema(schema: Any) -> Any:
    if not isinstance(schema, Mapping):
        return schema

    for key in ("anyOf", "oneOf"):
        variants = schema.get(key)
        if isinstance(variants, list) and variants:
            for variant in variants:
                if isinstance(variant, Mapping) and variant.get("type") == "null":
                    continue
                return _pick_concrete_schema(variant)
            return _pick_concrete_schema(variants[0])

    return schema


def _sample_from_schema(schema: Any, *, property_name: str = "") -> Any:
    concrete = _pick_concrete_schema(schema)
    if not isinstance(concrete, Mapping):
        return "sample"

    enum_values = concrete.get("enum")
    if isinstance(enum_values, list) and enum_values:
        return enum_values[0]

    schema_type = concrete.get("type")
    if isinstance(schema_type, list):
        non_null_types = [item for item in schema_type if item != "null"]
        schema_type = non_null_types[0] if non_null_types else schema_type[0]

    if schema_type == "string":
        lowered = property_name.lower()
        if "time" in lowered:
            return "2026-01-01T00:00:00Z"
        if lowered.endswith("id") or lowered.endswith("ids"):
            return "property-abc"
        return "sample"

    if schema_type == "integer":
        minimum = concrete.get("minimum")
        if isinstance(minimum, int):
            return minimum
        return 1

    if schema_type == "number":
        minimum = concrete.get("minimum")
        if isinstance(minimum, (int, float)):
            return float(minimum)
        return 1.0

    if schema_type == "boolean":
        return False

    if schema_type == "array":
        item_schema = concrete.get("items", {"type": "string"})
        return [_sample_from_schema(item_schema, property_name=property_name.removesuffix("s"))]

    properties = concrete.get("properties")
    if schema_type == "object" or isinstance(properties, Mapping):
        if not isinstance(properties, Mapping):
            return {}
        required = concrete.get("required", [])
        if not isinstance(required, list):
            required = []
        result: dict[str, Any] = {}
        for key in required:
            if not isinstance(key, str):
                continue
            result[key] = _sample_from_schema(properties.get(key, {}), property_name=key)
        return result

    return {}


def _build_required_mcp_arguments(input_schema: Mapping[str, Any]) -> dict[str, Any]:
    properties = input_schema.get("properties", {})
    required = input_schema.get("required", [])
    if not isinstance(properties, Mapping) or not isinstance(required, list):
        return {}

    args: dict[str, Any] = {}
    for name in required:
        if not isinstance(name, str):
            continue
        args[name] = _sample_from_schema(properties.get(name, {}), property_name=name)
    return args


def _with_runtime_argument_overrides(
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    subscription_id: str | None = None,
) -> dict[str, Any]:
    result = dict(arguments)

    if tool_name == "readContainerValues":
        result["containerId"] = "asset-root"
    if tool_name == "resolveBrowsePath":
        result["path"] = "Machine"
    if tool_name == "getCompositionProperties":
        result["elementIds"] = ["asset-root"]
    if "elementId" in result:
        result["elementId"] = "property-abc"
    if "element_id" in result:
        result["element_id"] = "property-abc"

    body = result.get("body")
    if isinstance(body, Mapping):
        body_dict = dict(body)
        if "elementIds" in body_dict:
            body_dict["elementIds"] = ["property-abc"]
        if "startTime" in body_dict:
            body_dict.setdefault("startTime", "2026-01-01T00:00:00Z")
        if "endTime" in body_dict:
            body_dict.setdefault("endTime", "2026-01-02T00:00:00Z")
        if "maxDepth" in body_dict:
            body_dict.setdefault("maxDepth", 1)
        if tool_name == "createSubscription":
            body_dict.setdefault("clientId", "mcp-runtime-smoke")
            body_dict.setdefault("displayName", "MCP Runtime Smoke")
        if subscription_id is not None:
            if "subscriptionId" in body_dict:
                body_dict["subscriptionId"] = subscription_id
            if "subscriptionIds" in body_dict:
                body_dict["subscriptionIds"] = [subscription_id]
        result["body"] = body_dict

    return result


def _operation_id_for(client: TestClient, method: str, path: str) -> str:
    openapi = client.get("/openapi.json").json()
    paths = openapi.get("paths", {})
    assert isinstance(paths, Mapping)
    methods = paths.get(path, {})
    assert isinstance(methods, Mapping), f"Path not found in OpenAPI: {path}"
    details = methods.get(method.lower(), {})
    assert isinstance(details, Mapping), f"Method not found in OpenAPI: {method} {path}"
    operation_id = details.get("operationId")
    assert isinstance(operation_id, str) and operation_id
    return operation_id


def _configured_excluded_tools() -> set[str]:
    excluded = load_overrides().get("excluded_tools", [])
    return {name for name in excluded if isinstance(name, str)} if isinstance(excluded, list) else set()


def test_openapi_json_is_source_of_truth(client: TestClient) -> None:
    response = client.get("/openapi.json")
    assert response.status_code == 200

    generated = response.json()
    assert isinstance(generated, dict)
    assert isinstance(generated.get("paths"), dict)


def test_mcp_tool_input_schemas_match_openapi_contract(client: TestClient) -> None:
    openapi = client.get("/openapi.json").json()
    tools_payload = client.get("/mcp/tools").json()
    tools = tools_payload["tools"]
    excluded_tools = load_overrides().get("excluded_tools", [])
    excluded_tools = (
        {name for name in excluded_tools if isinstance(name, str)} if isinstance(excluded_tools, list) else set()
    )

    components = openapi.get("components", {})
    assert isinstance(components, Mapping)

    paths = openapi.get("paths", {})
    assert isinstance(paths, Mapping)

    for path, methods in paths.items():
        if not isinstance(path, str) or not isinstance(methods, Mapping):
            continue
        if path.startswith("/mcp"):
            continue

        for method, details in methods.items():
            if not isinstance(method, str) or not isinstance(details, Mapping):
                continue
            operation_id = details.get("operationId")
            if not isinstance(operation_id, str) or path.endswith("/subscriptions/stream"):
                continue
            if method.upper() == "PUT":
                continue
            if operation_id in excluded_tools:
                assert operation_id not in tools
                continue

            assert operation_id in tools, f"Missing MCP tool for operationId={operation_id}"
            tool = tools[operation_id]

            assert tool["method"] == method.upper()
            assert tool["path"] == path

            input_schema = tool.get("inputSchema", {})
            assert input_schema.get("type") == "object"
            assert input_schema.get("additionalProperties") is False

            properties = input_schema.get("properties", {})
            required = set(input_schema.get("required", []))
            assert isinstance(properties, Mapping)

            expected_required: set[str] = set()
            expected_property_names: set[str] = set()
            paginated_list_tools = {"getObjectsV1", "getObjectTypesV1", "getRelationshipTypesV1"}
            paginated_body_tools = {"queryRelatedObjectsV1", "queryHistoricalValuesV1"}

            for parameter in details.get("parameters", []):
                if not isinstance(parameter, Mapping):
                    continue
                if parameter.get("in") not in {"path", "query"}:
                    continue
                parameter_name = parameter.get("name")
                if not isinstance(parameter_name, str):
                    continue
                expected_property_names.add(parameter_name)
                expected_schema = _resolve_openapi_schema(parameter.get("schema", {"type": "string"}), components)
                assert properties.get(parameter_name) == expected_schema
                if parameter.get("required"):
                    expected_required.add(parameter_name)

            request_body = details.get("requestBody")
            if isinstance(request_body, Mapping):
                content = request_body.get("content", {})
                if isinstance(content, Mapping):
                    app_json = content.get("application/json")
                    if isinstance(app_json, Mapping) and "schema" in app_json:
                        expected_property_names.add("body")
                        expected_body_schema = _resolve_openapi_schema(app_json["schema"], components)
                        if operation_id in paginated_body_tools:
                            assert isinstance(expected_body_schema, dict)
                            expected_body_schema["properties"]["limit"] = {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 500,
                            }
                            expected_body_schema["properties"]["offset"] = {
                                "type": "integer",
                                "minimum": 0,
                            }
                        assert properties.get("body") == expected_body_schema
                        if request_body.get("required"):
                            expected_required.add("body")

            if operation_id in paginated_list_tools:
                expected_property_names.update({"limit", "offset"})
                assert properties["limit"] == {"type": "integer", "minimum": 1, "maximum": 500}
                assert properties["offset"] == {"type": "integer", "minimum": 0}

            assert set(properties.keys()) == expected_property_names
            assert required == expected_required


def test_mcp_non_subscription_tools_runtime_smoke(client: TestClient) -> None:
    tools_response = client.get("/mcp/tools")
    assert tools_response.status_code == 200
    tools = tools_response.json()["tools"]

    skipped_tools = {
        _operation_id_for(client, "POST", "/v1/subscriptions"),
        _operation_id_for(client, "POST", "/v1/subscriptions/register"),
        _operation_id_for(client, "POST", "/v1/subscriptions/unregister"),
        _operation_id_for(client, "POST", "/v1/subscriptions/sync"),
        _operation_id_for(client, "POST", "/v1/subscriptions/delete"),
        _operation_id_for(client, "POST", "/v1/subscriptions/list"),
    }

    # The fixture model has a matching node for every tool, so a runtime call must succeed.
    # Tools that legitimately cannot succeed against a server lacking the capability (501
    # unsupported, 404 unknown elementId) must be listed here explicitly instead of letting a
    # broad status range hide a broken dispatch (L12).
    KNOWN_UNSUPPORTED_TOOLS: dict[str, set[int]] = {}

    allowed_by_tool = {name: {200, 206} | statuses for name, statuses in KNOWN_UNSUPPORTED_TOOLS.items()}
    for tool_name, tool in tools.items():
        if tool_name in skipped_tools:
            continue

        input_schema = tool.get("inputSchema", {})
        assert isinstance(input_schema, Mapping)
        arguments = _build_required_mcp_arguments(input_schema)
        arguments = _with_runtime_argument_overrides(tool_name, arguments, subscription_id=None)

        response = client.post("/mcp/call", json={"tool": tool_name, "arguments": arguments})
        assert response.status_code in allowed_by_tool.get(tool_name, {200, 206}), (
            f"Unexpected status for {tool_name} with args {arguments}: {response.status_code} {response.text}"
        )


def test_mcp_subscription_tools_runtime_lifecycle(client: TestClient) -> None:
    create_subscription_tool = _operation_id_for(client, "POST", "/v1/subscriptions")
    register_tool = _operation_id_for(client, "POST", "/v1/subscriptions/register")
    list_tool = _operation_id_for(client, "POST", "/v1/subscriptions/list")
    sync_tool = _operation_id_for(client, "POST", "/v1/subscriptions/sync")
    unregister_tool = _operation_id_for(client, "POST", "/v1/subscriptions/unregister")
    delete_tool = _operation_id_for(client, "POST", "/v1/subscriptions/delete")
    subscription_tools = {
        create_subscription_tool,
        register_tool,
        list_tool,
        sync_tool,
        unregister_tool,
        delete_tool,
    }
    excluded_subscription_tools = subscription_tools & _configured_excluded_tools()
    if excluded_subscription_tools:
        live_tools = client.get("/mcp/tools").json()["tools"]
        assert all(tool_name not in live_tools for tool_name in excluded_subscription_tools)
        blocked_response = client.post(
            "/mcp/call",
            json={"tool": sorted(excluded_subscription_tools)[0], "arguments": {}},
        )
        assert blocked_response.status_code == 400
        assert "Unknown tool" in blocked_response.text
        return

    create_response = client.post(
        "/mcp/call",
        json={
            "tool": create_subscription_tool,
            "arguments": {"body": {"clientId": "mcp-runtime-smoke", "displayName": "MCP Runtime Smoke"}},
        },
    )
    assert create_response.status_code == 200
    create_payload = create_response.json()
    subscription_id = create_payload["result"]["subscriptionId"]

    register_response = client.post(
        "/mcp/call",
        json={
            "tool": register_tool,
            "arguments": {
                "body": {
                    "clientId": "mcp-runtime-smoke",
                    "subscriptionId": subscription_id,
                    "elementIds": ["property-abc"],
                    "maxDepth": 1,
                }
            },
        },
    )
    assert register_response.status_code == 200

    list_response = client.post(
        "/mcp/call",
        json={
            "tool": list_tool,
            "arguments": {"body": {"clientId": "mcp-runtime-smoke", "subscriptionIds": [subscription_id]}},
        },
    )
    assert list_response.status_code == 200
    list_payload = list_response.json()
    assert list_payload["results"][0]["result"]["subscriptionId"] == subscription_id

    sync_response = client.post(
        "/mcp/call",
        json={
            "tool": sync_tool,
            "arguments": {
                "body": {
                    "clientId": "mcp-runtime-smoke",
                    "subscriptionId": subscription_id,
                    "lastSequenceNumber": 0,
                }
            },
        },
    )
    assert sync_response.status_code == 200

    remove_response = client.post(
        "/mcp/call",
        json={
            "tool": unregister_tool,
            "arguments": {
                "body": {
                    "clientId": "mcp-runtime-smoke",
                    "subscriptionId": subscription_id,
                    "elementIds": ["property-abc"],
                    "maxDepth": 1,
                }
            },
        },
    )
    assert remove_response.status_code == 200

    delete_response = client.post(
        "/mcp/call",
        json={
            "tool": delete_tool,
            "arguments": {"body": {"clientId": "mcp-runtime-smoke", "subscriptionIds": [subscription_id]}},
        },
    )
    assert delete_response.status_code == 200
    delete_payload = delete_response.json()
    assert delete_payload["results"][0]["success"] is True


def test_mcp_tools_are_generated_from_openapi(client_without_tool_overrides: TestClient) -> None:
    response = client_without_tool_overrides.get("/mcp/tools")
    assert response.status_code == 200

    payload = response.json()
    tools = payload["tools"]
    namespaces_id = _operation_id_for(client_without_tool_overrides, "GET", "/v1/namespaces")
    query_values_id = _operation_id_for(client_without_tool_overrides, "POST", "/v1/objects/value")
    stream_id = _operation_id_for(client_without_tool_overrides, "POST", "/v1/subscriptions/stream")
    assert namespaces_id in tools
    assert query_values_id in tools
    assert stream_id not in tools

    namespaces_tool = tools[namespaces_id]
    assert isinstance(namespaces_tool.get("description"), str)
    assert namespaces_tool["description"]
    assert namespaces_tool.get("priority") == "normal"
    assert namespaces_tool.get("keywords") == []

    value_tool = tools[query_values_id]
    assert value_tool["method"] == "POST"
    assert value_tool["path"] == "/v1/objects/value"
    assert value_tool["input_schema"]["properties"]["body"]["properties"]["elementIds"]["type"] == "array"
    assert value_tool["inputSchema"]["properties"]["body"]["properties"]["elementIds"]["type"] == "array"


def test_mcp_support_is_disabled_by_default(client_without_mcp: TestClient) -> None:
    response = client_without_mcp.get("/mcp")
    assert response.status_code == 404

    response = client_without_mcp.get("/mcp/tools")
    assert response.status_code == 404

    openapi = client_without_mcp.get("/openapi.json").json()
    assert not any(path.startswith("/mcp") for path in openapi["paths"])


def test_mcp_get_requires_sse_accept_and_session(client: TestClient) -> None:
    assert client.get("/mcp").status_code == 406
    assert client.get("/mcp", headers={"Accept": "text/event-stream"}).status_code == 400


def test_mcp_initialize_request(client: TestClient) -> None:
    response = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["jsonrpc"] == "2.0"
    assert payload["id"] == 1
    assert payload["result"]["protocolVersion"] == "2025-06-18"
    assert payload["result"]["capabilities"]["tools"]["listChanged"] is False
    assert payload["result"]["capabilities"]["prompts"]["listChanged"] is False
    assert payload["result"]["capabilities"]["resources"]["listChanged"] is False
    assert "roots" not in payload["result"]["capabilities"]


def test_mcp_tools_list_request(client: TestClient) -> None:
    namespaces_id = _operation_id_for(client, "GET", "/v1/namespaces")
    response = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    )
    assert response.status_code == 200
    payload = response.json()
    tools = payload["result"]["tools"]
    assert any(tool["name"] == namespaces_id for tool in tools)


def test_mcp_prompts_list_rest(client: TestClient) -> None:
    response = client.get("/mcp/prompts")
    assert response.status_code == 200
    payload = response.json()
    prompts = payload["prompts"]
    assert any(item["name"] == "machine_health_snapshot" for item in prompts)
    assert any(item["name"] == "alarm_triage" for item in prompts)


def test_mcp_prompts_get_rest(client: TestClient) -> None:
    response = client.get("/mcp/prompts/machine_health_snapshot")
    assert response.status_code == 200
    payload = response.json()
    assert payload["name"] == "machine_health_snapshot"
    assert payload["inputs"] == ["asset_id", "lookback_minutes"]
    assert "{{asset_id}}" in payload["template"]


def test_mcp_prompts_execute_rest(client: TestClient) -> None:
    response = client.post(
        "/mcp/prompts/execute",
        json={
            "name": "machine_health_snapshot",
            "parameters": {"asset_id": "Press-01", "lookback_minutes": "60"},
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["name"] == "machine_health_snapshot"
    assert "Press-01" in payload["rendered"]


def test_mcp_prompts_list_request(client: TestClient) -> None:
    response = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 21, "method": "prompts/list"},
    )
    assert response.status_code == 200
    payload = response.json()
    prompts = payload["result"]["prompts"]
    assert any(prompt["name"] == "machine_health_snapshot" for prompt in prompts)


def test_mcp_resources_list_rest(client: TestClient) -> None:
    response = client.get("/mcp/resources")
    assert response.status_code == 200
    payload = response.json()
    resources = payload["resources"]
    assert any(item["uri"] == "i3x://openapi" for item in resources)
    assert any(item["uri"] == "i3x://mcp-overrides" for item in resources)
    assert any(item["uri"] == "i3x://model/overview" for item in resources)
    assert any(item["uri"] == "i3x://roots/asset-root" for item in resources)


def test_mcp_resource_read_rest(client: TestClient) -> None:
    response = client.post("/mcp/resources/read", json={"uri": "i3x://openapi"})
    assert response.status_code == 200
    payload = response.json()
    contents = payload["contents"]
    assert len(contents) == 1
    assert contents[0]["uri"] == "i3x://openapi"
    assert contents[0]["mimeType"] == "application/json"


def test_mcp_root_resource_exposes_unresolved_opcua_graph_endpoints(client: TestClient) -> None:
    model = fastapi_app(client).state.model_cache
    source_expanded_id = "nsu=urn:plant;s=Root"
    target_expanded_id = "nsu=urn:external;s=NotDiscovered"
    relationship_id = "nsu=urn:references;i=5001"
    model.nodes_by_id["asset-root"].metadata["expandedNodeId"] = source_expanded_id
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
    model.graph_relationship_inverse_by_id[relationship_id] = relationship_id

    response = client.post("/mcp/resources/read", json={"uri": "i3x://roots/asset-root"})

    assert response.status_code == 200
    root = json.loads(response.json()["contents"][0]["text"])
    edge = next(item for item in root["opcuaGraphEdges"] if item["sourceRelationship"] == relationship_id)
    assert edge["targetNodeId"] == "ns=3;s=NotDiscovered"
    assert edge["targetElementId"] is None
    assert edge["isUnresolved"] is True


def test_mcp_resource_read_rest_unknown_uri(client: TestClient) -> None:
    response = client.post("/mcp/resources/read", json={"uri": "i3x://unknown"})
    assert response.status_code == 404
    payload = response.json()
    assert payload["success"] is False
    assert payload["error"]["message"] == "Unknown resource i3x://unknown"
    assert payload["responseDetail"]["status"] == 404


def test_mcp_resource_read_rest_hides_internal_failure(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Failure text must never reach the client (CodeQL py/stack-trace-exposure)."""

    def _boom(request: Any, uri: str) -> dict[str, Any]:
        raise RuntimeError("secret internal detail at i3x_server/model/builder.py")

    monkeypatch.setattr(mcp_resources, "_read_resource_content", _boom)
    response = client.post("/mcp/resources/read", json={"uri": "i3x://openapi"})
    assert response.status_code == 500
    payload = response.json()
    assert payload["success"] is False
    assert payload["error"]["message"] == "Internal server error"
    assert "secret" not in response.text


def test_mcp_roots_list_rest(client: TestClient) -> None:
    response = client.get("/mcp/roots")
    assert response.status_code == 200
    payload = response.json()
    roots = payload["roots"]
    assert any(item["uri"] == "i3x://roots/asset-root" for item in roots)


def test_mcp_resources_list_request(client: TestClient) -> None:
    response = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 24, "method": "resources/list"},
    )
    assert response.status_code == 200
    payload = response.json()
    resources = payload["result"]["resources"]
    assert any(item["uri"] == "i3x://mcp-overrides" for item in resources)


def test_mcp_resources_read_request(client: TestClient) -> None:
    response = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 25,
            "method": "resources/read",
            "params": {"uri": "i3x://mcp-overrides"},
        },
    )
    assert response.status_code == 200
    payload = response.json()
    contents = payload["result"]["contents"]
    assert len(contents) == 1
    assert contents[0]["uri"] == "i3x://mcp-overrides"


def test_mcp_roots_list_request(client: TestClient) -> None:
    response = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 26, "method": "roots/list"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["error"]["code"] == -32601


def test_mcp_batch_request_is_rejected(client: TestClient) -> None:
    response = client.post(
        "/mcp",
        json=[
            {"jsonrpc": "2.0", "id": 27, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 28, "method": "prompts/list"},
        ],
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["error"]["code"] == -32600


def test_mcp_empty_batch_returns_invalid_request(client: TestClient) -> None:
    response = client.post("/mcp", json=[])
    assert response.status_code == 200
    payload = response.json()
    assert payload["error"]["code"] == -32600


def test_mcp_invalid_jsonrpc_version_returns_invalid_request(client: TestClient) -> None:
    response = client.post(
        "/mcp",
        json={"jsonrpc": "1.0", "id": 29, "method": "tools/list"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["id"] == 29
    assert payload["error"]["code"] == -32600


def test_mcp_prompts_get_request(client: TestClient) -> None:
    response = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 22,
            "method": "prompts/get",
            "params": {
                "name": "machine_health_snapshot",
                "arguments": {"asset_id": "Press-01", "lookback_minutes": "60"},
            },
        },
    )
    assert response.status_code == 200
    payload = response.json()
    prompt = payload["result"]
    assert prompt["messages"][0]["role"] == "user"
    assert "Press-01" in prompt["messages"][0]["content"]["text"]


def test_mcp_prompts_execute_request(client: TestClient) -> None:
    response = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 23,
            "method": "prompts/execute",
            "params": {
                "name": "machine_health_snapshot",
                "parameters": {"asset_id": "Press-01", "lookback_minutes": "60"},
            },
        },
    )
    assert response.status_code == 200
    payload = response.json()
    result = payload["result"]
    assert result["name"] == "machine_health_snapshot"
    assert "Press-01" in result["rendered"]


def test_mcp_tools_call_request(client: TestClient) -> None:
    namespaces_id = _operation_id_for(client, "GET", "/v1/namespaces")
    response = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": namespaces_id, "arguments": {}},
        },
    )
    assert response.status_code == 200
    payload = response.json()
    content = payload["result"]["content"]
    assert content[0]["type"] == "text"
    assert "success" in content[0]["text"]


def test_mcp_initialize_notification_returns_no_response(client: TestClient) -> None:
    response = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        },
    )

    assert response.status_code == 202
    assert response.content == b""


def test_mcp_tools_list_notification_returns_no_response(client: TestClient) -> None:
    response = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "method": "tools/list",
        },
    )

    assert response.status_code == 202
    assert response.content == b""


def test_mcp_tools_call_notification_returns_no_response(client: TestClient) -> None:
    namespaces_id = _operation_id_for(client, "GET", "/v1/namespaces")
    response = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": namespaces_id, "arguments": {}},
        },
    )

    assert response.status_code == 202
    assert response.content == b""


def test_mcp_call_allows_omitting_optional_query_parameters(client: TestClient) -> None:
    tools_response = client.get("/mcp/tools")
    assert tools_response.status_code == 200
    tools = tools_response.json()["tools"]

    candidate_name: str | None = None
    for name, tool in tools.items():
        query_parameters = set(tool.get("query_parameters", []))
        required_fields = set(tool.get("input_schema", {}).get("required", []))
        required_query_parameters = query_parameters & required_fields
        if (
            query_parameters
            and not required_query_parameters
            and not tool.get("path_parameters")
            and not tool.get("body_required", False)
            and tool.get("method") == "GET"
        ):
            candidate_name = name
            break

    # The catalog must keep at least one GET tool whose query parameters are all optional
    # (`getObjectsV1`); a silent skip would turn this guard into a no-op (L12).
    assert candidate_name is not None, "No MCP tool with fully optional query parameters is available"

    response = client.post("/mcp/call", json={"tool": candidate_name, "arguments": {}})
    assert response.status_code == 200


def test_mcp_jsonrpc_tools_call_returns_jsonrpc_error_for_http_exception(client: TestClient) -> None:
    list_by_id = _operation_id_for(client, "POST", "/v1/objects/list")
    response = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 301,
            "method": "tools/call",
            "params": {"name": list_by_id, "arguments": {}},
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["jsonrpc"] == "2.0"
    assert payload["id"] == 301
    assert payload["error"]["code"] == -32602
    assert "required" in payload["error"]["message"]


def test_mcp_call_dispatches_to_existing_api(client: TestClient) -> None:
    namespaces_id = _operation_id_for(client, "GET", "/v1/namespaces")
    response = client.post("/mcp/call", json={"tool": namespaces_id, "arguments": {}})
    assert response.status_code == 200

    expected = client.get("/v1/namespaces")
    assert response.json() == expected.json()


def test_mcp_call_supports_body_arguments(client: TestClient) -> None:
    query_values_id = _operation_id_for(client, "POST", "/v1/objects/value")
    response = client.post(
        "/mcp/call",
        json={
            "tool": query_values_id,
            "arguments": {
                "body": {
                    "elementIds": ["property-abc"],
                    "maxDepth": 1,
                },
            },
        },
    )
    assert response.status_code == 200

    payload = response.json()
    assert payload["success"] is True
    assert payload["results"][0]["success"] is True
    assert payload["results"][0]["result"]["isComposition"] is False


def test_mcp_call_rejects_unknown_tool(client: TestClient) -> None:
    response = client.post("/mcp/call", json={"tool": "unknownTool", "arguments": {}})
    assert response.status_code == 400


def test_mcp_get_api_prefix_strips_host_parts() -> None:
    openapi_spec = {"servers": [{"url": "https://example.test/v1"}]}
    assert get_api_prefix(openapi_spec) == "/v1"


def test_mcp_call_strips_host_from_runtime_api_prefix(client: TestClient) -> None:
    app = fastapi_app(client)
    app.state.mcp_api_prefix = "https://evil.example"

    namespaces_id = _operation_id_for(client, "GET", "/v1/namespaces")
    response = client.post("/mcp/call", json={"tool": namespaces_id, "arguments": {}})
    assert response.status_code == 200


_MCP_HELPER_ROUTES: list[tuple[str, str, dict[str, Any] | None]] = [
    ("GET", "/mcp/tools", None),
    ("POST", "/mcp/call", {"tool": "getServerInfoV1", "arguments": {}}),
    ("GET", "/mcp/prompts", None),
    ("GET", "/mcp/prompts/machine_health_snapshot", None),
    ("POST", "/mcp/prompts/execute", {"name": "machine_health_snapshot", "parameters": {}}),
    ("GET", "/mcp/resources", None),
    ("POST", "/mcp/resources/read", {"uri": "i3x://roots/asset-root"}),
    ("GET", "/mcp/roots", None),
]


@pytest.mark.parametrize(("method", "path", "body"), _MCP_HELPER_ROUTES)
def test_mcp_helper_routes_reject_unlisted_origin(
    client: TestClient, method: str, path: str, body: dict[str, Any] | None
) -> None:
    """The origin gate covers helper routes too: they reach the same semantics as the transport."""
    response = client.request(method, path, json=body, headers={"Origin": "https://evil.example"})

    assert response.status_code == 403
    payload = response.json()
    assert payload["success"] is False
    assert payload["error"]["code"] == 403
    assert "Origin not allowed" in payload["responseDetail"]["detail"]


def _valid_helper_requests(client: TestClient) -> list[tuple[str, str, dict[str, Any] | None]]:
    """Helper-route requests that answer 200 when the origin gate lets them through."""
    namespaces_id = _operation_id_for(client, "GET", "/v1/namespaces")
    return [
        ("GET", "/mcp/tools", None),
        ("POST", "/mcp/call", {"tool": namespaces_id, "arguments": {}}),
        ("GET", "/mcp/prompts", None),
        ("GET", "/mcp/prompts/machine_health_snapshot", None),
        (
            "POST",
            "/mcp/prompts/execute",
            {"name": "machine_health_snapshot", "parameters": {"asset_id": "Press-01", "lookback_minutes": "60"}},
        ),
        ("GET", "/mcp/resources", None),
        ("POST", "/mcp/resources/read", {"uri": "i3x://roots/asset-root"}),
        ("GET", "/mcp/roots", None),
    ]


def test_mcp_helper_routes_allow_configured_origin(client: TestClient) -> None:
    app = fastapi_app(client)
    app.state.mcp_allowed_origins = ["https://trusted.example"]

    for method, path, body in _valid_helper_requests(client):
        response = client.request(method, path, json=body, headers={"Origin": "https://trusted.example"})
        assert response.status_code == 200, f"{method} {path} blocked for a configured origin"


def test_mcp_helper_routes_allow_absent_origin(client: TestClient) -> None:
    """Non-browser MCP clients send no Origin header and must keep working."""
    for method, path, body in _valid_helper_requests(client):
        response = client.request(method, path, json=body)
        assert response.status_code == 200, f"{method} {path} blocked without an Origin header"


def test_mcp_helper_origin_is_not_authorized_by_the_servers_own_host(client: TestClient) -> None:
    """Matching ``base_url`` used to authorize any origin that mirrored the ``Host`` header."""
    response = client.get("/mcp/tools", headers={"Host": "evil.example", "Origin": "http://evil.example"})
    assert response.status_code == 403

    # The client's own base_url (``http://testserver``) is not a configured origin either.
    assert client.get("/mcp/tools", headers={"Origin": "http://testserver"}).status_code == 403
    assert client.get("/mcp/tools", headers={"Origin": "*"}).status_code == 403


def test_mcp_origin_allowlist_comes_from_dedicated_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    """``I3X_MCP_ALLOWED_ORIGINS`` wins over CORS, and the wildcard is never an allowlist entry."""
    with _client_with_env(
        monkeypatch,
        {"I3X_CORS_ALLOWED_ORIGINS": '["*"]', "I3X_MCP_ALLOWED_ORIGINS": '["https://trusted.example"]'},
    ) as env_client:
        assert fastapi_app(env_client).state.mcp_allowed_origins == ["https://trusted.example"]
        assert env_client.get("/mcp/tools", headers={"Origin": "https://evil.example"}).status_code == 403
        assert env_client.get("/mcp/tools", headers={"Origin": "https://trusted.example"}).status_code == 200


def test_mcp_origin_allowlist_falls_back_to_cors_origins(monkeypatch: pytest.MonkeyPatch) -> None:
    with _client_with_env(monkeypatch, {"I3X_CORS_ALLOWED_ORIGINS": '["https://cors.example", "*"]'}) as env_client:
        assert fastapi_app(env_client).state.mcp_allowed_origins == ["https://cors.example"]
        assert env_client.get("/mcp/roots", headers={"Origin": "https://cors.example"}).status_code == 200
        assert env_client.get("/mcp/roots", headers={"Origin": "https://other.example"}).status_code == 403
