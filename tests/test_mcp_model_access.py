from __future__ import annotations

from typing import Any, NoReturn, cast
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from starlette.requests import Request

from i3x_server.api.mcp.router import router
from i3x_server.api.v1.contracts import ObjectTypeResponse
from i3x_server.api.v1.objecttype_helpers import _object_type_context_revision, _ObjectTypeContext
from i3x_server.application.ports.opcua import OpcUaNamespaceInfo, OpcUaObjectTypeInfo
from i3x_server.application.state import (
    GatewayState,
    ObjectTypeContextCache,
    ObjectTypeContextSlot,
    install_gateway_state,
)
from i3x_server.mcp import build_mcp_tools, invoke_mcp_tool, load_overrides
from i3x_server.mcp.model_access import MCP_MODEL_ACCESS_SCHEMAS, invoke_model_access_tool
from i3x_server.mcp.model_tools import (
    _mcp_tool_index,
    _search_model_elements,
    _trace_relationship_path,
    _validate_model_tool_arguments,
)
from i3x_server.model.builder import ModelBuilder
from i3x_server.model.revision import model_revision
from i3x_server.schemas.i3x import ModelNode
from i3x_server.schemas.state import BuildResult, OpcUaGraphEdge

_ACCESS_ARGUMENTS: dict[str, dict[str, Any]] = {
    "resolveBrowsePath": {
        "qualifiedSegments": [
            {"namespaceUri": "urn:browse", "name": "Machines"},
            {"namespaceUri": "urn:browse", "name": "Station"},
            {"namespaceUri": "urn:browse", "name": "Temperature"},
        ]
    },
    "getBrowsePath": {"elementId": "temp"},
    "getInstancesOfType": {"typeElementId": "type-base"},
    "getChildren": {"elementId": "root"},
    "getCompositionProperties": {"elementIds": ["station-a"]},
    "findElementsByName": {"text": "Temperature"},
    "findElementsByNamespace": {"namespaceUri": "urn:machines"},
    "findElementsByRole": {"semanticRole": "datapoint"},
}


def _configured_access_tool_names() -> set[str]:
    excluded = load_overrides().get("excluded_tools", [])
    excluded_names = {name for name in excluded if isinstance(name, str)} if isinstance(excluded, list) else set()
    return set(MCP_MODEL_ACCESS_SCHEMAS) - excluded_names


def _context_cache(model_token: str, context: _ObjectTypeContext | None) -> ObjectTypeContextCache:
    """A one-slot context cache whose most-recently-used slot carries ``model_token``."""
    return ObjectTypeContextCache(
        max_entries=1,
        entries=[
            ObjectTypeContextSlot(
                model_token=model_token,
                namespace_token=(),
                object_types_token="",
                context=context,
            )
        ],
    )


class _ForbiddenLiveAccess:
    def __getattr__(self, name: str) -> NoReturn:
        raise AssertionError(f"Cached model tools must not access live dependency: {name}")


def _forbidden_builder() -> ModelBuilder:
    """The builder as a forbidden live dependency.

    ``model_builder`` is declared as the concrete class rather than a port, so the guard has to
    be handed over as one; every attribute it exposes raises before a cached-model tool could
    reach the live server.
    """
    return cast(ModelBuilder, _ForbiddenLiveAccess())


@pytest.fixture
def model() -> BuildResult:
    nodes = [
        ModelNode(id="root", name="Machines", kind="asset", source_node_id="root"),
        ModelNode(id="station-b", name="Station", kind="asset", source_node_id="b", source_type_id="ns=2;i=2"),
        ModelNode(id="station-a", name="Station", kind="asset", source_node_id="a", source_type_id="ns=2;i=1"),
        ModelNode(id="component", name="Motor", kind="asset", source_node_id="c", type="type-grandchild"),
        ModelNode(id="temp", name="Temperature", kind="property", source_node_id="t", source_type_id="ns=2;i=1"),
        ModelNode(id="temp2", name="TemperatureSetpoint", kind="property", source_node_id="t2"),
        ModelNode(id="slash", name="Pressure/Flow", kind="property", source_node_id="s"),
        ModelNode(id="action", name="Start", kind="action", source_node_id="m", source_type_id="ns=2;i=1"),
        ModelNode(id="other", name="Other", kind="asset", source_node_id="o"),
    ]
    browse_name_by_id = {node.id: node.name for node in nodes}
    browse_name_namespace_uri_by_id: dict[str, str | None] = {node.id: "urn:browse" for node in nodes}
    return BuildResult(
        nodes_by_id={node.id: node for node in nodes},
        root_ids=["root", "other"],
        children_by_id={},
        instances_by_type_id={"ns=2;i=1": ["station-a", "station-a", "temp", "missing"]},
        property_to_node={},
        action_to_method={},
        hierarchy_parent_by_id={"station-a": "root", "station-b": "root"},
        parent_id_by_id={"component": "station-a", "temp": "station-a"},
        composition_parent_by_id={"slash": "station-a", "temp2": "component"},
        hierarchy_children_by_id={"root": ["station-b", "station-a", "station-a", "missing"]},
        composition_children_by_id={
            "station-a": ["temp", "component", "slash", "action"],
            "component": ["temp2", "station-a"],
        },
        i3x_hierarchy_relationships={
            "HasChildren": {"root": ["station-b", "station-a"]},
            "HasParent": {"station-a": ["root"], "station-b": ["root"]},
        },
        i3x_composition_relationships={
            "HasComponent": {
                "station-a": ["temp", "component", "slash", "action"],
                "component": ["temp2", "station-a"],
            },
            "ComponentOf": {"slash": ["station-a"], "temp2": ["component"]},
        },
        graph_related_by_id={
            "station-a": [
                ("nsu=urn:test;i=100", "station-b"),
                ("nsu=urn:test;i=101", "station-b"),
                ("nsu=urn:test;i=100", "missing"),
            ]
        },
        opcua_graph_edges=(
            OpcUaGraphEdge(
                edge_id="nsu=urn:test;i=1|nsu=urn:test;i=100|nsu=urn:test;i=2",
                source_node_id="ns=2;i=1",
                target_node_id="ns=2;i=2",
                reference_type_id="ns=2;i=100",
                reference_browse_name="Links",
                reference_type_namespace_uri="urn:test",
                expanded_source_node_id="nsu=urn:test;i=1",
                expanded_target_node_id="nsu=urn:test;i=2",
                expanded_reference_type_id="nsu=urn:test;i=100",
            ),
        ),
        element_id_by_expanded_node_id={"nsu=urn:test;i=1": "station-a", "nsu=urn:test;i=2": "station-b"},
        namespace_uri_by_id={"station-a": "urn:machines", "temp": "urn:machines"},
        browse_name_by_id=browse_name_by_id,
        browse_name_namespace_uri_by_id=browse_name_namespace_uri_by_id,
        semantic_role_by_id={"station-a": "asset", "station-b": "asset", "temp": "datapoint"},
    )


@pytest.fixture
def context() -> _ObjectTypeContext:
    infos = [
        OpcUaObjectTypeInfo("ns=2;i=1", None, "Base", "Base", {}),
        OpcUaObjectTypeInfo("ns=2;i=2", "ns=2;i=1", "Child", "Child", {}),
        OpcUaObjectTypeInfo("ns=2;i=3", "ns=2;i=2", "Grandchild", "Grandchild", {}),
        OpcUaObjectTypeInfo("ns=2;i=4", None, "Empty", "Empty", {}),
    ]
    ids = ["type-base", "type-child", "type-grandchild", "type-empty"]
    return _ObjectTypeContext(
        namespace_infos=[],
        object_types=infos,
        element_ids_by_node_id={info.node_id: element_id for info, element_id in zip(infos, ids, strict=True)},
        items=[
            ObjectTypeResponse(
                elementId=element_id,
                displayName=info.display_name,
                namespaceUri="urn:types",
                sourceTypeId=f"nsu=urn:types;i={index}",
                schema={},
            )
            for index, (info, element_id) in enumerate(zip(infos, ids, strict=True), 1)
        ],
        source_type_to_element_id={},
    )


def test_path_resolution_and_canonical_paths(model: BuildResult) -> None:
    result = invoke_model_access_tool(model, "resolveBrowsePath", {"path": "Machines/Station/Temperature"})
    assert result == {
        "modelRevision": model_revision(model),
        "total": 1,
        "returned": 1,
        "offset": 0,
        "matches": [
            {
                "elementId": "temp",
                "nodeId": None,
                "displayName": "Temperature",
                "browseName": {"namespaceUri": "urn:browse", "name": "Temperature"},
                "typeDefinitionId": None,
                "kind": "property",
            }
        ],
    }
    slash_result = invoke_model_access_tool(
        model, "resolveBrowsePath", {"segments": ["Machines", "Station", "Pressure/Flow"]}
    )
    assert slash_result["matches"][0]["elementId"] == "slash"
    assert (
        invoke_model_access_tool(model, "resolveBrowsePath", {"path": "machines/Station/Temperature"})["matches"] == []
    )
    assert (
        invoke_model_access_tool(model, "resolveBrowsePath", {"path": "Machines"})["matches"][0]["elementId"] == "root"
    )
    assert invoke_model_access_tool(model, "getBrowsePath", {"elementId": "temp2"}) == {
        "modelRevision": model_revision(model),
        "path": "Machines/Station/Motor/TemperatureSetpoint",
        "segments": ["Machines", "Station", "Motor", "TemperatureSetpoint"],
        "qualifiedSegments": [
            {"namespaceUri": "urn:browse", "name": "Machines"},
            {"namespaceUri": "urn:browse", "name": "Station"},
            {"namespaceUri": "urn:browse", "name": "Motor"},
            {"namespaceUri": "urn:browse", "name": "TemperatureSetpoint"},
        ],
    }
    assert invoke_model_access_tool(model, "getBrowsePath", {"elementId": "root"})["segments"] == ["Machines"]
    ambiguous = invoke_model_access_tool(model, "resolveBrowsePath", {"path": "Machines/Station"})
    assert [item["elementId"] for item in ambiguous["matches"]] == ["station-a", "station-b"]
    assert ambiguous["total"] == 2


def test_qualified_paths_and_display_paths_return_all_matches(model: BuildResult) -> None:
    for element_id, parent, browse_namespace, type_id in (
        ("identification-a", "station-a", "urn:browse-a", "ns=3;i=100"),
        ("identification-b", "station-a", "urn:browse-a", "ns=3;i=100"),
        ("identification-c", "station-b", "urn:browse-b", "ns=4;i=200"),
    ):
        model.nodes_by_id[element_id] = ModelNode(
            id=element_id,
            name="Identification",
            kind="property",
            source_node_id=element_id,
            metadata={
                "uaNodeId": f"ns=2;s={element_id}",
                "uaTypeNodeId": type_id,
            },
        )
        model.browse_name_by_id[element_id] = "Id"
        model.browse_name_namespace_uri_by_id[element_id] = browse_namespace
        model.parent_id_by_id[element_id] = parent
    model.namespace_uri_by_index = {2: "urn:instances", 3: "urn:types-a", 4: "urn:types-b"}
    model.browse_name_by_id["station-b"] = "Station"
    model.browse_name_namespace_uri_by_id["station-b"] = "urn:browse-b"

    display_result = invoke_model_access_tool(model, "resolveBrowsePath", {"path": "Machines/Station/Identification"})
    assert [item["elementId"] for item in display_result["matches"]] == [
        "identification-a",
        "identification-b",
        "identification-c",
    ]
    assert [item["typeDefinitionId"] for item in display_result["matches"]] == [
        "nsu=urn:types-a;i=100",
        "nsu=urn:types-a;i=100",
        "nsu=urn:types-b;i=200",
    ]
    assert [item["nodeId"] for item in display_result["matches"]] == [
        "nsu=urn:instances;s=identification-a",
        "nsu=urn:instances;s=identification-b",
        "nsu=urn:instances;s=identification-c",
    ]
    assert display_result["matches"][0]["browseName"] == {"namespaceUri": "urn:browse-a", "name": "Id"}

    qualified_path = [
        {"namespaceUri": "urn:browse", "name": "Machines"},
        {"namespaceUri": "urn:browse-b", "name": "Station"},
        {"namespaceUri": "urn:browse-b", "name": "Id"},
    ]
    qualified_result = invoke_model_access_tool(model, "resolveBrowsePath", {"qualifiedSegments": qualified_path})
    assert [item["elementId"] for item in qualified_result["matches"]] == ["identification-c"]
    assert qualified_result["matches"][0]["displayName"] == "Identification"


def test_qualified_paths_round_trip_composition_and_slash_names(model: BuildResult) -> None:
    model.browse_name_by_id.update({"slash": "Pressure/Flow", "temp2": "Setpoint", "component": "MotorBrowse"})
    model.browse_name_namespace_uri_by_id.update(
        {"slash": "urn:process", "temp2": "urn:signals", "component": "urn:components"}
    )
    for element_id in ("root", "station-a", "slash", "component", "temp2"):
        model.browse_name_by_id.setdefault(element_id, model.nodes_by_id[element_id].name)
        model.browse_name_namespace_uri_by_id.setdefault(element_id, "urn:browse")

    slash_path = invoke_model_access_tool(model, "getBrowsePath", {"elementId": "slash"})
    assert slash_path["path"] == "Machines/Station/Pressure/Flow"
    assert slash_path["qualifiedSegments"][-1] == {"namespaceUri": "urn:process", "name": "Pressure/Flow"}
    assert (
        invoke_model_access_tool(model, "resolveBrowsePath", {"qualifiedSegments": slash_path["qualifiedSegments"]})[
            "matches"
        ][0]["elementId"]
        == "slash"
    )

    composition_path = invoke_model_access_tool(model, "getBrowsePath", {"elementId": "temp2"})
    assert composition_path["qualifiedSegments"][-2] == {"namespaceUri": "urn:components", "name": "MotorBrowse"}
    assert (
        invoke_model_access_tool(
            model, "resolveBrowsePath", {"qualifiedSegments": composition_path["qualifiedSegments"]}
        )["matches"][0]["elementId"]
        == "temp2"
    )


def test_resolve_browse_path_pagination_is_deterministic_and_revision_checked(model: BuildResult) -> None:
    for index in range(5):
        element_id = f"same-{index}"
        model.nodes_by_id[element_id] = ModelNode(
            id=element_id,
            name="Same",
            kind="asset",
            source_node_id=element_id,
        )
        model.browse_name_by_id[element_id] = "Same"
        model.browse_name_namespace_uri_by_id[element_id] = "urn:browse"
        model.parent_id_by_id[element_id] = "root"

    first = invoke_model_access_tool(model, "resolveBrowsePath", {"segments": ["Machines", "Same"], "limit": 2})
    assert first["total"] == 5
    assert first["returned"] == 2
    assert first["nextOffset"] == 2
    assert [item["elementId"] for item in first["matches"]] == ["same-0", "same-1"]
    second = invoke_model_access_tool(
        model,
        "resolveBrowsePath",
        {"segments": ["Machines", "Same"], "limit": 2, "offset": 2, "modelRevision": first["modelRevision"]},
    )
    assert [item["elementId"] for item in second["matches"]] == ["same-2", "same-3"]
    with pytest.raises(HTTPException) as exc:
        invoke_model_access_tool(
            model,
            "resolveBrowsePath",
            {"segments": ["Machines", "Same"], "limit": 2, "offset": 2, "modelRevision": "stale"},
        )
    assert exc.value.status_code == 409


@pytest.mark.parametrize(
    "metadata",
    [
        {"uaNodeId": "ns=2;s=Temperature"},
        {"uaTypeNodeId": "ns=2;i=100"},
    ],
)
def test_unexpandable_node_ids_fail_explicitly(model: BuildResult, metadata: dict[str, str]) -> None:
    model.nodes_by_id["temp"].metadata.update(metadata)
    with pytest.raises(HTTPException) as exc:
        invoke_model_access_tool(model, "resolveBrowsePath", {"path": "Machines/Station/Temperature"})
    assert exc.value.status_code == 500


def test_unresolved_browse_name_namespace_fails_path_generation(model: BuildResult) -> None:
    model.browse_name_namespace_uri_by_id["temp"] = None
    with pytest.raises(HTTPException) as exc:
        invoke_model_access_tool(model, "getBrowsePath", {"elementId": "temp"})
    assert exc.value.status_code == 500
    with pytest.raises(HTTPException) as exc:
        invoke_model_access_tool(
            model,
            "resolveBrowsePath",
            {
                "qualifiedSegments": [
                    {"namespaceUri": "urn:browse", "name": "Machines"},
                    {"namespaceUri": "urn:browse", "name": "Station"},
                    {"namespaceUri": "urn:browse", "name": "Temperature"},
                ]
            },
        )
    assert exc.value.status_code == 500


@pytest.mark.parametrize("parent", ["temp", "missing"])
def test_invalid_parent_chains_fail_explicitly(model: BuildResult, parent: str) -> None:
    model.parent_id_by_id["temp"] = parent
    with pytest.raises(HTTPException) as exc:
        invoke_model_access_tool(model, "getBrowsePath", {"elementId": "temp"})
    assert exc.value.status_code == 500
    with pytest.raises(HTTPException) as exc:
        invoke_model_access_tool(model, "resolveBrowsePath", {"path": "Machines"})
    assert exc.value.status_code == 500


def test_paths_support_deep_models_without_recursion(model: BuildResult) -> None:
    for index in range(1100):
        element_id = f"deep-{index}"
        model.nodes_by_id[element_id] = ModelNode(
            id=element_id, name=str(index), kind="asset", source_node_id=element_id
        )
        model.browse_name_by_id[element_id] = str(index)
        model.browse_name_namespace_uri_by_id[element_id] = "urn:browse"
        model.parent_id_by_id[element_id] = f"deep-{index - 1}" if index else "root"
    result = invoke_model_access_tool(model, "getBrowsePath", {"elementId": "deep-1099"})
    assert len(result["segments"]) == 1101
    assert (
        invoke_model_access_tool(model, "resolveBrowsePath", {"segments": result["segments"]})["matches"][0][
            "elementId"
        ]
        == "deep-1099"
    )
    access_index = model._model_access_index_cache
    assert access_index is not None
    path_children = access_index.path_children
    assert path_children is not None
    assert sum(len(children) for by_name in path_children.values() for children in by_name.values()) == len(
        model.nodes_by_id
    )


def test_type_instances_are_deduplicated_sorted_and_subtype_aware(
    model: BuildResult, context: _ObjectTypeContext
) -> None:
    result = invoke_model_access_tool(model, "getInstancesOfType", {"typeElementId": "type-base", "limit": 2}, context)
    assert result == {
        "modelRevision": model_revision(model),
        "typeContextRevision": context.revision,
        "total": 3,
        "returned": 2,
        "offset": 0,
        "nextOffset": 2,
        "items": [["component", "Motor"], ["station-a", "Station"]],
    }
    direct = invoke_model_access_tool(
        model, "getInstancesOfType", {"typeElementId": "type-base", "includeSubtypes": False}, context
    )
    assert direct["items"] == [["station-a", "Station"]]
    assert invoke_model_access_tool(
        model,
        "getInstancesOfType",
        {"typeElementId": "type-base", "offset": 2, "typeContextRevision": context.revision},
        context,
    )["items"] == [["station-b", "Station"]]
    empty = invoke_model_access_tool(model, "getInstancesOfType", {"typeElementId": "type-empty"}, context)
    assert empty["items"] == [] and empty["total"] == 0
    with pytest.raises(HTTPException) as exc:
        invoke_model_access_tool(model, "getInstancesOfType", {"typeElementId": "unknown"}, context)
    assert exc.value.status_code == 404


def test_type_cycle_fails_and_context_replacement_rebuilds_indexes(
    model: BuildResult, context: _ObjectTypeContext
) -> None:
    invoke_model_access_tool(model, "getInstancesOfType", {"typeElementId": "type-base"}, context)
    replacement = _ObjectTypeContext(
        namespace_infos=[],
        object_types=[],
        element_ids_by_node_id={},
        items=context.items,
        source_type_to_element_id={},
    )
    assert (
        invoke_model_access_tool(model, "getInstancesOfType", {"typeElementId": "type-base"}, replacement)["items"]
        == []
    )
    context.object_types[0].parent_node_id = "ns=2;i=3"
    with pytest.raises(HTTPException) as exc:
        invoke_model_access_tool(model, "getInstancesOfType", {"typeElementId": "type-base"}, context)
    assert exc.value.status_code == 500


def test_type_instance_pagination_rejects_changed_context(model: BuildResult, context: _ObjectTypeContext) -> None:
    first_page = invoke_model_access_tool(
        model, "getInstancesOfType", {"typeElementId": "type-base", "limit": 1}, context
    )
    # The revision is derived from the served content, so a changed context is a content change.
    replacement = _ObjectTypeContext(
        namespace_infos=context.namespace_infos,
        object_types=[],
        element_ids_by_node_id=context.element_ids_by_node_id,
        items=context.items,
        source_type_to_element_id=context.source_type_to_element_id,
    )
    with pytest.raises(HTTPException) as exc:
        invoke_model_access_tool(
            model,
            "getInstancesOfType",
            {
                "typeElementId": "type-base",
                "offset": 1,
                "typeContextRevision": first_page["typeContextRevision"],
            },
            replacement,
        )
    assert exc.value.status_code == 409


def test_type_context_revision_covers_ancestry_and_aliases(context: _ObjectTypeContext) -> None:
    original = _object_type_context_revision(context)
    context.object_types[1].parent_node_id = "ns=2;i=3"
    changed_ancestry = _object_type_context_revision(context)
    context.source_type_to_element_id["nsu=urn:types;i=999"] = "type-base"
    changed_aliases = _object_type_context_revision(context)

    assert changed_ancestry != original
    assert changed_aliases != changed_ancestry


def test_type_aliases_and_index_only_instances(model: BuildResult, context: _ObjectTypeContext) -> None:
    context.source_type_to_element_id["nsu=urn:types;s=base"] = "type-base"
    model.nodes_by_id["other"].source_type_id = "nsu=urn:types;s=base"
    model.nodes_by_id["station-a"].source_type_id = None
    model.nodes_by_id["component"].source_type_id = "unmapped-source"
    model.nodes_by_id["station-b"].source_type_id = "nsu=urn:types;i=2"
    result = invoke_model_access_tool(model, "getInstancesOfType", {"typeElementId": "type-base"}, context)
    assert result["items"] == [
        ["component", "Motor"],
        ["other", "Other"],
        ["station-a", "Station"],
        ["station-b", "Station"],
    ]


def test_inferred_type_instance_lookup_normalizes_indexed_source_id(
    model: BuildResult, context: _ObjectTypeContext
) -> None:
    inferred_item = ObjectTypeResponse(
        elementId="type-inferred",
        displayName="Inferred",
        namespaceUri="urn:vendor",
        sourceTypeId="nsu=urn:vendor;i=9001",
        schema={},
    )
    context.namespace_infos = [
        OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
        OpcUaNamespaceInfo(uri="urn:unused", display_name="Unused"),
        OpcUaNamespaceInfo(uri="urn:vendor", display_name="Vendor"),
    ]
    context.items.append(inferred_item)
    context.source_type_to_element_id[inferred_item.sourceTypeId] = inferred_item.elementId
    inferred_instance = ModelNode(
        id="inferred-instance",
        name="Inferred instance",
        kind="asset",
        source_node_id="inferred-instance-source",
        source_type_id="ns=2;i=9001",
    )
    model.nodes_by_id[inferred_instance.id] = inferred_instance
    model.instances_by_type_id["ns=2;i=9001"] = [inferred_instance.id]
    model.revision = ""

    result = invoke_model_access_tool(model, "getInstancesOfType", {"typeElementId": "type-inferred"}, context)

    assert result["items"] == [["inferred-instance", "Inferred instance"]]


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"elementId": "root"}, [["station-a", "Station"], ["station-b", "Station"]]),
        ({"elementId": "station-a", "plane": "opcuaGraph"}, [["station-b", "Station"]]),
        ({"elementId": "station-a", "plane": "composition", "limit": 1}, [["component", "Motor"]]),
        ({"elementId": "station-a", "plane": "hierarchy"}, []),
    ],
)
def test_children_keep_planes_separate(
    model: BuildResult, arguments: dict[str, Any], expected: list[list[str]]
) -> None:
    result = invoke_model_access_tool(model, "getChildren", arguments)
    assert result["items"] == expected
    assert result["modelRevision"] == model_revision(model)


def test_composition_properties_batch_has_independent_pages_and_ignores_hierarchy(model: BuildResult) -> None:
    result = invoke_model_access_tool(
        model, "getCompositionProperties", {"elementIds": ["station-a", "root", "station-a"], "offset": 1, "limit": 1}
    )
    assert result["items"] == [
        {"elementId": "root", "total": 0, "returned": 0, "offset": 1, "properties": []},
        {
            "elementId": "station-a",
            "total": 3,
            "returned": 1,
            "offset": 1,
            "nextOffset": 2,
            "properties": [["temp", "Temperature"]],
        },
    ]
    with pytest.raises(HTTPException) as exc:
        invoke_model_access_tool(model, "getCompositionProperties", {"elementIds": ["temp"]})
    assert exc.value.status_code == 400


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        ("findElementsByName", {"text": "TEMPERATURE"}, [["temp", "Temperature"], ["temp2", "TemperatureSetpoint"]]),
        ("findElementsByName", {"text": "t", "offset": 2, "limit": 1}, [["action", "Start"]]),
        ("findElementsByName", {"text": "emperatur"}, [["temp", "Temperature"], ["temp2", "TemperatureSetpoint"]]),
        ("findElementsByName", {"text": "ns=2;i=1"}, []),
        ("findElementsByName", {"text": "not-present"}, []),
        (
            "findElementsByNamespace",
            {"namespaceUri": "urn:machines"},
            [["station-a", "Station"], ["temp", "Temperature"]],
        ),
        ("findElementsByNamespace", {"namespaceUri": "urn:missing"}, []),
        ("findElementsByRole", {"semanticRole": "asset"}, [["station-a", "Station"], ["station-b", "Station"]]),
        ("findElementsByRole", {"semanticRole": "datapoint", "offset": 10}, []),
    ],
)
def test_compact_indexed_searches(
    model: BuildResult, name: str, arguments: dict[str, Any], expected: list[list[str]]
) -> None:
    result = invoke_model_access_tool(model, name, arguments)
    assert result["items"] == expected
    assert result["returned"] == len(expected)
    assert result["modelRevision"] == model_revision(model)


def test_indexes_reused_and_invalidated_by_revision(model: BuildResult) -> None:
    invoke_model_access_tool(model, "resolveBrowsePath", {"path": "Other"})
    cached = model._model_access_index_cache
    invoke_model_access_tool(model, "findElementsByRole", {"semanticRole": "asset"})
    assert model._model_access_index_cache is cached
    model.nodes_by_id["other"].name = "Renamed"
    model.revision = ""
    assert invoke_model_access_tool(model, "resolveBrowsePath", {"path": "Other"})["matches"] == []
    assert (
        invoke_model_access_tool(model, "resolveBrowsePath", {"path": "Renamed"})["matches"][0]["elementId"] == "other"
    )
    assert model._model_access_index_cache is not cached
    replacement = BuildResult(
        nodes_by_id={},
        root_ids=[],
        children_by_id={},
        instances_by_type_id={},
        property_to_node={},
        action_to_method={},
    )
    assert invoke_model_access_tool(replacement, "findElementsByName", {"text": "Renamed"})["total"] == 0


def test_metadata_fallbacks_and_hierarchy_parent_precedence(model: BuildResult) -> None:
    model.nodes_by_id["other"].metadata["namespaceUri"] = "urn:fallback"
    model.nodes_by_id["other"].semantic_role = "component"
    model.nodes_by_id["other"].parent_id = "root"
    model.hierarchy_parent_by_id["temp"] = "other"
    assert invoke_model_access_tool(model, "findElementsByNamespace", {"namespaceUri": "urn:fallback"})["items"] == [
        ["other", "Other"]
    ]
    assert invoke_model_access_tool(model, "findElementsByRole", {"semanticRole": "component"})["items"] == [
        ["other", "Other"]
    ]
    assert (
        invoke_model_access_tool(model, "getBrowsePath", {"elementId": "temp"})["path"] == "Machines/Other/Temperature"
    )


def test_path_and_type_lookups_reuse_indexes_without_scanning_nodes(
    model: BuildResult, context: _ObjectTypeContext
) -> None:
    class NoNodeScan(dict[str, ModelNode]):
        def __iter__(self) -> NoReturn:
            pytest.fail("Indexed lookup must not iterate the model")

        def values(self) -> NoReturn:
            pytest.fail("Indexed lookup must not scan model values")

    invoke_model_access_tool(model, "resolveBrowsePath", {"path": "Other"})
    invoke_model_access_tool(model, "getInstancesOfType", {"typeElementId": "type-base"}, context)
    model.nodes_by_id = NoNodeScan(model.nodes_by_id)
    assert invoke_model_access_tool(model, "resolveBrowsePath", {"path": "Other"})["matches"][0]["elementId"] == "other"
    assert invoke_model_access_tool(model, "getInstancesOfType", {"typeElementId": "type-base"}, context)["total"] == 3
    assert invoke_model_access_tool(model, "findElementsByNamespace", {"namespaceUri": "urn:machines"})["total"] == 2
    assert invoke_model_access_tool(model, "findElementsByRole", {"semanticRole": "asset"})["total"] == 2


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("resolveBrowsePath", {}),
        ("resolveBrowsePath", {"path": "a", "segments": ["a"]}),
        ("resolveBrowsePath", {"qualifiedSegments": [{"namespaceUri": "urn:test", "name": "a"}], "path": "a"}),
        ("resolveBrowsePath", {"path": "/a"}),
        ("resolveBrowsePath", {"path": "a//b"}),
        ("resolveBrowsePath", {"segments": ["a", " "]}),
        ("resolveBrowsePath", {"segments": []}),
        ("resolveBrowsePath", {"qualifiedSegments": []}),
        ("resolveBrowsePath", {"qualifiedSegments": [{"namespaceUri": "urn:test"}]}),
        ("resolveBrowsePath", {"qualifiedSegments": [{"namespaceUri": "", "name": "a"}]}),
        ("resolveBrowsePath", {"segments": ["a"], "offset": 1}),
        ("resolveBrowsePath", {"segments": ["a"], "offset": 1, "modelRevision": " "}),
        ("getBrowsePath", {"elementId": " "}),
        ("getChildren", {"elementId": "root", "plane": "invalid"}),
        ("getChildren", {"elementId": "root", "limit": True}),
        ("getChildren", {"elementId": "root", "limit": 1.0}),
        ("getChildren", {"elementId": "root", "offset": -1}),
        ("getChildren", {"elementId": "root", "limit": 101}),
        ("getChildren", {"elementId": "root", "unexpected": True}),
        ("getInstancesOfType", {"typeElementId": "type-base", "offset": 1}),
        ("getCompositionProperties", {"elementIds": []}),
        ("getCompositionProperties", {"elementIds": ["root"] * 51}),
        ("getCompositionProperties", {"elementIds": [False]}),
        ("getInstancesOfType", {"typeElementId": "type-base", "includeSubtypes": 1}),
        ("searchModelElements", {}),
        ("searchModelElements", {"text": ""}),
        ("searchModelElements", {"text": "  ", "kind": "asset"}),
        ("findElementsByName", {"text": ""}),
        ("findElementsByNamespace", {"namespaceUri": 2}),
        ("findElementsByRole", {"semanticRole": "wrong"}),
    ],
)
def test_access_argument_validation(name: str, arguments: dict[str, Any]) -> None:
    with pytest.raises(HTTPException) as exc:
        _validate_model_tool_arguments(name, arguments)
    assert exc.value.status_code == 400


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("getBrowsePath", {"elementId": "missing"}),
        ("getChildren", {"elementId": "missing"}),
        ("getCompositionProperties", {"elementIds": ["root", "missing"]}),
    ],
)
def test_unknown_elements_fail_explicitly(model: BuildResult, name: str, arguments: dict[str, Any]) -> None:
    with pytest.raises(HTTPException) as exc:
        invoke_model_access_tool(model, name, arguments)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_all_access_tools_are_registered_read_only_and_never_build_or_contact_ua(
    model: BuildResult, context: _ObjectTypeContext
) -> None:
    app = FastAPI()
    forbidden = AsyncMock(side_effect=AssertionError("Cached model tools must not contact OPC UA or build a model"))
    install_gateway_state(
        app,
        GatewayState(
            model_cache=model,
            object_type_context_cache=_context_cache(model_revision(model), context),
            mcp_model_provider=forbidden,
            model_builder=_forbidden_builder(),
            opcua_client=_ForbiddenLiveAccess(),
        ),
    )
    request = Request({"type": "http", "app": app, "headers": []})
    tools = build_mcp_tools({"paths": {}})
    access_tool_names = _configured_access_tool_names()
    assert access_tool_names == set(MCP_MODEL_ACCESS_SCHEMAS).intersection(tools)
    for name, schema in MCP_MODEL_ACCESS_SCHEMAS.items():
        Draft202012Validator.check_schema(schema)
        if name not in access_tool_names:
            continue
        assert tools[name].input_schema == schema
        assert tools[name].annotations["readOnlyHint"] is True
        assert tools[name].annotations["destructiveHint"] is False
        assert tools[name].annotations["openWorldHint"] is False
        if name not in _ACCESS_ARGUMENTS:
            continue
        response = await invoke_mcp_tool(request, tools[name], _ACCESS_ARGUMENTS[name])
        assert response["status_code"] == 200
        assert response["body"]["modelRevision"] == model_revision(model)
    forbidden.assert_not_called()


_COMPOSITE_ARGUMENTS: dict[str, dict[str, Any]] = {
    "searchModelElements": {"text": "temp"},
    "getElementContext": {"elementId": "station-a"},
    "summarizeSubtree": {"rootElementId": "station-a"},
    "traceRelationshipPath": {"sourceElementId": "station-a", "targetElementId": "station-b"},
}


def test_mcp_tool_index_is_reused_until_the_revision_changes(model: BuildResult) -> None:
    """Search fields and relationship adjacency are derived once per model revision."""
    index = _mcp_tool_index(model)
    assert {
        ("temp", "HasComponent", "composition"),
        ("station-b", "nsu=urn:test;i=100", "opcuaGraph"),
        ("station-b", "nsu=urn:test;i=101", "opcuaGraph"),
    }.issubset(set(index.outgoing_by_id["station-a"]))
    assert index.incoming_by_id["temp"] == (("station-a", "HasComponent", "composition"),)
    assert "station" in "".join(index.searchable_by_id["station-a"])

    search = _search_model_elements(model, {"text": "station"})
    assert search["total"] == 2
    assert _trace_relationship_path(model, {"sourceElementId": "station-a", "targetElementId": "temp"})["found"] is True
    assert model._mcp_tool_index_cache is index

    model.revision = "next-revision"
    rebuilt = _mcp_tool_index(model)
    assert rebuilt is not index
    assert model._mcp_tool_index_cache is rebuilt


@pytest.mark.asyncio
async def test_composite_model_tools_read_the_cache_and_never_build(model: BuildResult) -> None:
    """The four composite tools run on the cached model only (`docs/MCP_SERVER_GUIDE.md`)."""
    app = FastAPI()
    provider = AsyncMock(side_effect=AssertionError("Composite tools must not build a model or contact OPC UA"))
    install_gateway_state(
        app,
        GatewayState(mcp_model_provider=provider, model_cache=model, opcua_client=_ForbiddenLiveAccess()),
    )
    request = Request({"type": "http", "app": app, "headers": []})
    tools = build_mcp_tools({"paths": {}}, overrides={})
    for name, arguments in _COMPOSITE_ARGUMENTS.items():
        response = await invoke_mcp_tool(request, tools[name], arguments)
        assert response["status_code"] == 200
        assert response["body"]["modelRevision"] == model_revision(model)
    provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_composite_model_tools_answer_503_without_cached_model() -> None:
    """A cache miss must answer 503 instead of starting a full address-space browse."""
    app = FastAPI()
    provider = AsyncMock(side_effect=AssertionError("A cache miss must not build a model"))
    install_gateway_state(app, GatewayState(mcp_model_provider=provider))
    request = Request({"type": "http", "app": app, "headers": []})
    tools = build_mcp_tools({"paths": {}}, overrides={})
    for name, arguments in _COMPOSITE_ARGUMENTS.items():
        with pytest.raises(HTTPException) as exc:
            await invoke_mcp_tool(request, tools[name], arguments)
        assert exc.value.status_code == 503
    provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_or_stale_cached_context_never_refreshes(model: BuildResult, context: _ObjectTypeContext) -> None:
    app = FastAPI()
    provider = AsyncMock(side_effect=AssertionError("Must not build a model"))
    install_gateway_state(app, GatewayState(mcp_model_provider=provider))
    request = Request({"type": "http", "app": app, "headers": []})
    tools = build_mcp_tools({"paths": {}})
    registered_argument_names = set(_ACCESS_ARGUMENTS).intersection(tools)
    for name in registered_argument_names:
        arguments = _ACCESS_ARGUMENTS[name]
        with pytest.raises(HTTPException) as exc:
            await invoke_mcp_tool(request, tools[name], arguments)
        assert exc.value.status_code == 503
    state = app.state
    state.model_cache = model
    if "getInstancesOfType" in registered_argument_names:
        caches: list[ObjectTypeContextCache | None] = [
            None,
            _context_cache("old", context),
            _context_cache(model_revision(model), None),
        ]
        for cache in caches:
            state.object_type_context_cache = cache
            with pytest.raises(HTTPException) as exc:
                await invoke_mcp_tool(request, tools["getInstancesOfType"], {"typeElementId": "type-base"})
            assert exc.value.status_code == 503
    provider.assert_not_called()


def test_model_access_json_rpc_preserves_compact_payloads(model: BuildResult, context: _ObjectTypeContext) -> None:
    app = FastAPI()
    app.include_router(router)
    install_gateway_state(
        app,
        GatewayState(
            mcp_tools=build_mcp_tools({"paths": {}}),
            model_cache=model,
            object_type_context_cache=_context_cache(model_revision(model), context),
            opcua_client=_ForbiddenLiveAccess(),
            model_builder=_forbidden_builder(),
        ),
    )
    with TestClient(app) as client:
        listed = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()
        registered_argument_names = set(_ACCESS_ARGUMENTS).intersection(app.state.mcp_tools)
        assert registered_argument_names.issubset({tool["name"] for tool in listed["result"]["tools"]})
        for name in registered_argument_names:
            arguments = _ACCESS_ARGUMENTS[name]
            response = client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            )
            result = response.json()["result"]
            assert result["isError"] is False
            body = result["structuredContent"]["body"]
            assert body == invoke_model_access_tool(model, name, arguments, context)
            assert body["modelRevision"] == model_revision(model)
