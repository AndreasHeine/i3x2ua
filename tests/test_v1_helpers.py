from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import HTTPException
from jsonschema import Draft202012Validator
from pydantic import AwareDatetime

from i3x_server.api.v1 import (
    object_helpers,
    object_value_helpers,
    objecttype_helpers,
    objecttype_runtime_flags,
    objecttype_schema_utils,
    objecttype_type_resolution,
    objecttype_ua_names,
    write_validation,
)
from i3x_server.api.v1.common_helpers import _error_detail_from_payload, _namespace_index_from_node_id, _not_implemented
from i3x_server.api.v1.contracts import (
    GetObjectHistoryRequest,
    ObjectTypeResponse,
    ValueUpdateItemRequest,
    WriteVQTRequest,
)
from i3x_server.api.v1.write_validation import WriteValidationError, WriteValueValidator
from i3x_server.application.services.model_query import _relationship_type_items
from i3x_server.application.state import GatewayState
from i3x_server.domain.ports.opcua import DataValueDTO, OpcUaDataTypeSchemaMetadata
from i3x_server.domain.utils import display_name_for_uri
from i3x_server.infrastructure.opcua.client import (
    OpcUaClientProtocol,
    OpcUaNamespaceInfo,
    OpcUaObjectTypeInfo,
    OpcUaObjectTypeMemberInfo,
)
from i3x_server.model.revision import model_revision
from i3x_server.schemas.i3x import ModelNode
from i3x_server.schemas.opcua_value import normalize_timestamp, severity_quality
from i3x_server.schemas.state import BuildResult, OpcUaGraphEdge
from tests.conftest import CountingNodeMap, data_value_dto


def _rfc3339(timestamp: str) -> AwareDatetime:
    """A timestamp for ``WriteVQTRequest``.

    The field is declared as an aware datetime, but its ``before`` validator only accepts an
    RFC 3339 string, which pydantic converts afterwards. The cast states that the string is
    handed over as the declared field type.
    """
    return cast(AwareDatetime, timestamp)


@pytest.mark.parametrize("raw_code", [None, "not-a-number", object()])
def test_error_detail_from_payload_handles_non_integer_code(raw_code: object) -> None:
    detail = _error_detail_from_payload({"code": raw_code, "message": "Bad"})
    assert detail is None


def test_relationship_type_helpers_use_model_namespaces() -> None:
    model = _sample_model()
    model.graph_relationship_names = {"ConnectedTo"}
    model.graph_relationship_namespace_by_id = {"ConnectedTo": "urn:example:custom"}
    expected = _relationship_type_items(model)
    assert [item.model_dump() for item in object_helpers._relationship_type_items(model)] == expected


def test_object_instance_metadata_uses_node_description_or_fallback() -> None:
    model = _sample_model()
    node = model.nodes_by_id["asset-root"]

    node.metadata["description"] = " OPC UA description "
    metadata = object_helpers._build_object_instance_metadata(model, node, None, "nsu=urn:example;s=Root")
    assert metadata is not None
    assert metadata.description == " OPC UA description "

    node.metadata["description"] = " "
    metadata = object_helpers._build_object_instance_metadata(model, node, None, "nsu=urn:example;s=Root")
    assert metadata is not None
    assert metadata.description == "Derived from model node Root"

    model.composition_parent_by_id = None  # type: ignore[assignment]
    metadata = object_helpers._build_object_instance_metadata(model, node, None, "nsu=urn:example;s=Root")
    assert metadata is not None
    assert metadata.compositionParentId is None


def test_object_helper_relationship_projections_and_type_resolution() -> None:
    model = _sample_model()
    root = model.nodes_by_id["asset-root"]
    namespace_infos = [OpcUaNamespaceInfo(uri="urn:example", display_name="Example")]
    model.i3x_hierarchy_relationships = {"HasChildren": {"asset-root": ["asset-child"]}}
    model.i3x_composition_relationships = {"HasComponent": {"asset-root": ["prop-a", "asset-child"]}}

    assert object_helpers._is_opcua_node_id("nsu=urn:example;i=1") is True
    assert object_helpers._is_opcua_node_id("NS=2;I=1") is True
    assert object_helpers._is_opcua_node_id("not-an-id") is False
    assert object_helpers._to_namespace(namespace_infos[0]).model_dump() == {
        "uri": "urn:example",
        "displayName": "Example",
    }
    assert object_helpers._hierarchy_children_for_node(model, root) == ["asset-child"]
    assert object_helpers._composition_children_for_node(model, root) == ["prop-a", "asset-child"]
    assert object_helpers._parent_id_for_node(model, "asset-child") == "asset-root"
    assert object_helpers._relationships_for_node(model, root) == {
        "HasChildren": ["asset-child"],
        "HasComponent": ["prop-a", "asset-child"],
    }

    assert object_helpers._relationship_type_for_name("HasChildren", root).reverseOf == "HasParent"
    assert object_helpers._relationship_type_for_name("HasParent", root).reverseOf == "HasChildren"
    assert object_helpers._relationship_type_for_name("HasComponent", root).reverseOf == "ComponentOf"
    assert object_helpers._relationship_type_for_name("ComponentOf", root).reverseOf == "HasComponent"
    assert object_helpers._relationship_type_for_name("Unknown", root).namespaceUri == "https://cesmii.org/i3x"

    model.graph_relationship_namespace_by_id["ConnectedTo"] = "urn:example"
    model.graph_relationship_display_name_by_id["ConnectedTo"] = "Connected To"
    model.graph_relationship_browse_name_by_id["ConnectedTo"] = "ConnectedTo"
    model.graph_relationship_inverse_by_id["ConnectedTo"] = "ConnectedFrom"
    graph_type = object_helpers._relationship_type_for_name("ConnectedTo", root, model)
    assert (graph_type.displayName, graph_type.reverseOf) == ("Connected To", "ConnectedFrom")

    assert object_helpers._resolve_type_namespace_uri("ns=1;i=11", "nsu=urn:example;s=Root", namespace_infos) == (
        "urn:example"
    )
    assert object_helpers._resolve_type_namespace_uri("unqualified", "nsu=urn:example;s=Root", namespace_infos) == (
        "urn:example"
    )


def _sample_model() -> BuildResult:
    root = ModelNode(
        id="asset-root",
        name="Root",
        kind="asset",
        type=None,
        children=["asset-child", "prop-a"],
        source_node_id="ns=2;s=Root",
    )
    child_asset = ModelNode(
        id="asset-child",
        name="Child",
        kind="asset",
        type=None,
        children=["prop-b"],
        source_node_id="ns=2;s=Child",
    )
    prop_a = ModelNode(
        id="prop-a",
        name="Temperature",
        kind="property",
        type="ns=1;i=11",
        children=[],
        source_node_id="ns=2;s=Temperature",
    )
    prop_b = ModelNode(
        id="prop-b",
        name="Pressure",
        kind="property",
        type="ns=1;i=11",
        children=[],
        source_node_id="ns=2;s=Pressure",
    )
    return BuildResult(
        nodes_by_id={
            root.id: root,
            child_asset.id: child_asset,
            prop_a.id: prop_a,
            prop_b.id: prop_b,
        },
        root_ids=[root.id],
        children_by_id={
            root.id: [child_asset.id, prop_a.id],
            child_asset.id: [prop_b.id],
            prop_a.id: [],
            prop_b.id: [],
        },
        instances_by_type_id={},
        property_to_node={"prop-a": "ns=2;s=Temperature", "prop-b": "ns=2;s=Pressure"},
        action_to_method={},
        hierarchy_children_by_id={
            root.id: [child_asset.id],
            child_asset.id: [],
            prop_a.id: [],
            prop_b.id: [],
        },
        composition_children_by_id={
            root.id: [prop_a.id, child_asset.id],
            child_asset.id: [prop_b.id],
            prop_a.id: [],
            prop_b.id: [],
        },
        hierarchy_parent_by_id={child_asset.id: root.id},
        composition_parent_by_id={prop_a.id: root.id, child_asset.id: root.id, prop_b.id: child_asset.id},
    )


def test_display_name_for_uri_variants() -> None:
    # The display-name rule lives in the domain layer (single implementation).
    assert display_name_for_uri("https://cesmii.org/i3x") == "I3X"
    assert display_name_for_uri("https://example.com/ns/device_model") == "Device Model"
    assert display_name_for_uri("https://example.com/ns/a12") == "A12"


def test_namespace_index_from_node_id_covers_indexed_default_and_invalid_forms() -> None:
    """An explicit ``ns=`` index wins; bare identifiers are namespace 0; anything else is None."""
    assert _namespace_index_from_node_id("ns=3;i=1") == 3
    assert _namespace_index_from_node_id("ns=0;s=Machine") == 0
    assert _namespace_index_from_node_id("i=42") == 0
    assert _namespace_index_from_node_id("s=Machine") == 0
    assert _namespace_index_from_node_id("nsu=http://example.com/Custom/;i=42") is None
    assert _namespace_index_from_node_id("asset-root") is None


def test_unknown_type_placeholder_uses_declared_namespace_when_unresolved() -> None:
    infos = [
        OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
        OpcUaNamespaceInfo(uri="http://example.com/custom", display_name="Custom"),
    ]
    placeholder = objecttype_type_resolution._unknown_type_placeholder("unknown-type", infos)
    assert placeholder.namespaceUri == "http://opcfoundation.org/UA/"


def test_element_and_urn_token_helpers() -> None:
    assert object_helpers._to_element_id("MachineType") == "machine-type"
    assert object_helpers._to_element_id("__") == "unknown-type"
    assert object_helpers._to_urn_token("HTTP://Example.COM/Plant 01") == "http-example-com-plant-01"


def test_builtin_ua_datatype_helper_detection() -> None:
    assert objecttype_ua_names._is_builtin_ua_datatype_node_id("nsu=http://opcfoundation.org/UA/;i=12") is True
    assert objecttype_ua_names._is_builtin_ua_datatype_node_id("nsu=http://opcfoundation.org/UA/;i=11492") is False


def test_unconstrained_datatype_wrapper_accepts_null_and_arrays_without_overlapping_branches() -> None:
    schema = objecttype_schema_utils._wrapped_value_schema(
        {},
        display_name="Unknown",
        source_type_id="nsu=urn:custom;i=999999",
    )
    assert "oneOf" not in schema
    validator = Draft202012Validator(schema)
    values: list[Any] = [None, True, 42, 1.5, "text", [], {}, [None, 42]]
    for value in values:
        validator.validate(value)


def test_unresolved_builtin_datatype_fallback_is_unconstrained(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(objecttype_type_resolution, "build_data_type_schema", lambda *_args: None)
    response = objecttype_type_resolution._datatype_object_type_from_source_type_id(
        "nsu=http://opcfoundation.org/UA/;i=24",
        [OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA")],
    )
    assert response is not None
    schema = response.model_dump(by_alias=True)["schema"]
    assert "oneOf" not in schema
    validator = Draft202012Validator(schema)
    values: list[Any] = [None, True, 42, 1.5, "text", [], {}, [None, 42]]
    for value in values:
        validator.validate(value)


@pytest.mark.asyncio
async def test_data_type_schema_metadata_expands_nested_field_ids() -> None:
    source_type_id = "nsu=urn:plant;i=100"

    class Client:
        async def resolve_data_type_schema_metadata(
            self,
            type_ids: list[str],
        ) -> dict[str, OpcUaDataTypeSchemaMetadata]:
            assert type_ids == ["ns=1;i=100"]
            return {
                "ns=1;i=100": OpcUaDataTypeSchemaMetadata(fields=(("Mode", "ns=1;i=101"),)),
                "ns=1;i=101": OpcUaDataTypeSchemaMetadata(enum_strings=("NORMAL", "FAILURE")),
            }

    namespace_infos = [
        OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
        OpcUaNamespaceInfo(uri="urn:plant", display_name="Plant"),
    ]
    result = await objecttype_type_resolution._resolve_data_type_schema_metadata(
        {source_type_id},
        namespace_infos,
        cast(OpcUaClientProtocol, Client()),
    )

    assert result == {
        source_type_id: OpcUaDataTypeSchemaMetadata(fields=(("Mode", "nsu=urn:plant;i=101"),)),
        "nsu=urn:plant;i=101": OpcUaDataTypeSchemaMetadata(enum_strings=("NORMAL", "FAILURE")),
    }


@pytest.mark.asyncio
async def test_data_type_schema_metadata_resolution_failure_is_nonfatal(caplog: pytest.LogCaptureFixture) -> None:
    class Client:
        async def resolve_data_type_schema_metadata(self, type_ids: list[str]) -> dict[str, Any]:
            assert type_ids == ["ns=1;i=100"]
            raise RuntimeError("metadata unavailable")

    infos = [
        OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
        OpcUaNamespaceInfo(uri="urn:plant", display_name="Plant"),
    ]
    result = await objecttype_type_resolution._resolve_data_type_schema_metadata(
        {"nsu=urn:plant;i=100"}, infos, cast(OpcUaClientProtocol, Client())
    )

    assert result == {}
    assert "DataType schema metadata resolution failed" in caplog.text
    assert "metadata unavailable" in caplog.text


@pytest.mark.asyncio
async def test_data_type_schema_metadata_ignores_invalid_inputs_and_results() -> None:
    class Client:
        async def resolve_data_type_schema_metadata(self, type_ids: list[str]) -> dict[Any, Any]:
            assert type_ids == ["ns=1;i=100"]
            return {
                12: OpcUaDataTypeSchemaMetadata(enum_strings=("ignored",)),
                "ns=1;i=101": "invalid metadata",
                "ns=1;i=100": OpcUaDataTypeSchemaMetadata(
                    fields=(("State", "ns=1;i=102"), ("", "ns=1;i=103"), ("Missing", ""))
                ),
            }

    infos = [
        OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
        OpcUaNamespaceInfo(uri="urn:plant", display_name="Plant"),
    ]
    result = await objecttype_type_resolution._resolve_data_type_schema_metadata(
        {"", "not-a-node-id", "nsu=urn:plant;i=100"}, infos, cast(OpcUaClientProtocol, Client())
    )

    assert result == {"nsu=urn:plant;i=100": OpcUaDataTypeSchemaMetadata(fields=(("State", "nsu=urn:plant;i=102"),))}


@pytest.mark.parametrize(
    ("builtin_node_id", "expected"),
    [
        ("ns=0;i=3", {"type": "integer", "minimum": 0, "maximum": 255}),
        ("ns=0;i=5", {"type": "integer", "minimum": 0, "maximum": 65535}),
    ],
)
def test_custom_scalar_datatype_uses_nearest_concrete_builtin_ancestor(
    builtin_node_id: str,
    expected: dict[str, Any],
) -> None:
    hierarchy = [
        SimpleNamespace(node_id="ns=2;i=3001", browse_name="VendorWord"),
        SimpleNamespace(node_id="ns=0;i=28", browse_name="UInteger"),
        SimpleNamespace(node_id=builtin_node_id, browse_name="Byte" if builtin_node_id == "ns=0;i=3" else "UInt16"),
        SimpleNamespace(node_id="ns=0;i=27", browse_name="Integer"),
        SimpleNamespace(node_id="ns=0;i=26", browse_name="Number"),
    ]
    namespace_infos = [
        OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
        OpcUaNamespaceInfo(uri="urn:unused", display_name="Unused"),
        OpcUaNamespaceInfo(uri="http://www.siemens.com/simatic-s7-opcua", display_name="Siemens"),
    ]

    assert objecttype_type_resolution._scalar_schema_from_type_hierarchy(hierarchy, namespace_infos) == expected
    assert objecttype_type_resolution._scalar_schema_from_type_hierarchy(
        hierarchy[:2] + hierarchy[3:], namespace_infos
    ) == {"type": "integer"}


@pytest.mark.asyncio
async def test_custom_scalar_datatype_hierarchies_are_batched_and_keyed_by_expanded_id() -> None:
    source_type_id = "nsu=http://www.siemens.com/simatic-s7-opcua;i=3001"

    class Client:
        async def resolve_type_definition_hierarchies(self, type_ids: list[str]) -> dict[str, list[Any]]:
            assert type_ids == ["ns=1;i=3001"]
            return {
                "ns=1;i=3001": [
                    SimpleNamespace(node_id=source_type_id, browse_name="BYTE"),
                    SimpleNamespace(node_id="ns=0;i=28", browse_name="UInteger"),
                    SimpleNamespace(node_id="ns=0;i=3", browse_name="Byte"),
                ]
            }

    namespace_infos = [
        OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
        OpcUaNamespaceInfo(uri="http://www.siemens.com/simatic-s7-opcua", display_name="Siemens"),
    ]
    result = await objecttype_type_resolution._resolve_custom_scalar_datatype_schemas(
        {source_type_id},
        namespace_infos,
        Client(),  # type: ignore[arg-type]
    )

    assert result == {
        source_type_id: objecttype_type_resolution._ResolvedCustomDataType(
            {"type": "integer", "minimum": 0, "maximum": 255},
            "BYTE",
        )
    }


@pytest.mark.asyncio
async def test_object_type_context_applies_resolved_custom_datatype_schema() -> None:
    source_type_id = "nsu=http://www.siemens.com/simatic-s7-opcua;i=3001"
    member = OpcUaObjectTypeInfo(
        node_id="ns=2;i=1000",
        parent_node_id=None,
        browse_name="DeviceType",
        display_name="DeviceType",
        properties={"Value": source_type_id},
        members=[
            OpcUaObjectTypeMemberInfo(
                node_id="ns=2;i=1001",
                browse_name="Value",
                display_name="Value",
                description=None,
                node_class="Variable",
                data_type=source_type_id,
                value_rank=-1,
            )
        ],
    )

    class Client:
        async def resolve_type_definition_hierarchies(self, type_ids: list[str]) -> dict[str, list[Any]]:
            assert type_ids == ["ns=2;i=3001"]
            return {
                "ns=2;i=3001": [
                    SimpleNamespace(node_id=source_type_id, browse_name="BYTE"),
                    SimpleNamespace(node_id="ns=0;i=28", browse_name="UInteger"),
                    SimpleNamespace(node_id="ns=0;i=3", browse_name="Byte"),
                ]
            }

    model = BuildResult(
        {
            "property": ModelNode(
                id="property",
                name="Value",
                kind="property",
                type=source_type_id,
                source_node_id="ns=2;i=1001",
            )
        },
        [],
        {},
        {},
        {},
        {},
    )
    context = await objecttype_helpers._build_object_type_context(
        model,
        [
            OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
            OpcUaNamespaceInfo(uri="urn:unused", display_name="Unused"),
            OpcUaNamespaceInfo(uri="http://www.siemens.com/simatic-s7-opcua", display_name="Siemens"),
        ],
        Client(),  # type: ignore[arg-type]
        [member],
    )

    device_type = next(item for item in context.items if item.displayName == "DeviceType")
    assert device_type.schema_["properties"]["Value"]["minimum"] == 0
    assert device_type.schema_["properties"]["Value"]["maximum"] == 255
    datatype = next(item for item in context.items if item.sourceTypeId == source_type_id)
    assert datatype.displayName == "BYTE"
    assert datatype.elementId.endswith(":byte:i-3001")
    scalar_branch = next(branch for branch in datatype.schema_["oneOf"] if branch.get("type") == "integer")
    assert scalar_branch == {"type": "integer", "minimum": 0, "maximum": 255}


@pytest.mark.asyncio
async def test_object_type_context_applies_enum_strings_to_custom_enum_datatype(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(objecttype_runtime_flags, "_include_mcp_opcua_metadata", lambda: True)
    source_type_id = "nsu=urn:plant;i=6450"
    member = OpcUaObjectTypeInfo(
        node_id="ns=2;i=1000",
        parent_node_id=None,
        browse_name="MachineType",
        display_name="MachineType",
        properties={"State": source_type_id},
        members=[
            OpcUaObjectTypeMemberInfo(
                node_id="ns=2;i=1001",
                browse_name="State",
                display_name="State",
                description=None,
                node_class="Variable",
                data_type=source_type_id,
                value_rank=-1,
            )
        ],
    )

    class Client:
        async def resolve_data_type_schema_metadata(
            self,
            type_ids: list[str],
        ) -> dict[str, OpcUaDataTypeSchemaMetadata]:
            assert type_ids == ["ns=1;i=6450"]
            return {"ns=1;i=6450": OpcUaDataTypeSchemaMetadata(enum_strings=("NORMAL", "FAILURE"))}

        async def resolve_type_definition_hierarchies(self, type_ids: list[str]) -> dict[str, list[Any]]:
            assert type_ids == ["ns=1;i=6450"]
            return {
                "ns=1;i=6450": [
                    SimpleNamespace(node_id=source_type_id, browse_name="MachineState"),
                    SimpleNamespace(node_id="ns=0;i=29", browse_name="Enumeration"),
                ]
            }

    namespace_infos = [
        OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
        OpcUaNamespaceInfo(uri="urn:plant", display_name="Plant"),
    ]
    model = BuildResult(
        {
            "property": ModelNode(
                id="property",
                name="State",
                kind="property",
                type=source_type_id,
                source_node_id="ns=2;i=1001",
            )
        },
        [],
        {},
        {},
        {},
        {},
    )

    context = await objecttype_helpers._build_object_type_context(
        model,
        namespace_infos,
        cast(OpcUaClientProtocol, Client()),
        [member],
    )

    machine_type = next(item for item in context.items if item.displayName == "MachineType")
    assert machine_type.schema_["properties"]["State"]["enum"] == [0, 1]
    assert machine_type.schema_["properties"]["State"]["x-opcua-enumStrings"] == ["NORMAL", "FAILURE"]
    datatype = next(item for item in context.items if item.sourceTypeId == source_type_id)
    scalar_branch = next(branch for branch in datatype.schema_["oneOf"] if branch.get("type") == "integer")
    assert scalar_branch["enum"] == [0, 1]
    assert scalar_branch["x-opcua-enumStrings"] == ["NORMAL", "FAILURE"]


def test_custom_scalar_datatype_object_type_uses_resolved_primitive_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(objecttype_type_resolution, "build_data_type_schema", lambda *_args: {"type": "object"})
    source_type_id = "nsu=http://www.siemens.com/simatic-s7-opcua;i=3001"
    response = objecttype_type_resolution._datatype_object_type_from_source_type_id(
        source_type_id,
        [
            OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
            OpcUaNamespaceInfo(uri="http://www.siemens.com/simatic-s7-opcua", display_name="Siemens"),
        ],
        {"type": "integer", "minimum": 0, "maximum": 255},
        "BYTE",
    )

    assert response is not None
    assert response.displayName == "BYTE"
    assert response.elementId.endswith(":byte:i-3001")
    scalar_branch = next(branch for branch in response.schema_["oneOf"] if branch.get("type") == "integer")
    array_branch = next(branch for branch in response.schema_["oneOf"] if branch.get("type") == "array")
    assert scalar_branch == {"type": "integer", "minimum": 0, "maximum": 255}
    assert array_branch["items"] == scalar_branch


def test_standard_ua_datatype_scalar_schema_detection() -> None:
    schema = objecttype_type_resolution._scalar_schema_for_standard_ua_datatype_node_id(
        "nsu=http://opcfoundation.org/UA/;i=95"
    )
    assert schema == {"type": "integer"}

    structured = objecttype_type_resolution._scalar_schema_for_standard_ua_datatype_node_id(
        "nsu=http://opcfoundation.org/UA/;i=865"
    )
    assert structured == {"type": "object"}

    enum_like = objecttype_type_resolution._scalar_schema_for_standard_ua_datatype_node_id(
        "nsu=http://opcfoundation.org/UA/;i=852"
    )
    assert enum_like == {"type": "integer"}

    role_permission = objecttype_type_resolution._scalar_schema_for_standard_ua_datatype_node_id(
        "nsu=http://opcfoundation.org/UA/;i=96"
    )
    assert role_permission == {"type": "object"}

    type_like = objecttype_type_resolution._scalar_schema_for_standard_ua_datatype_node_id(
        "nsu=http://opcfoundation.org/UA/;i=61"
    )
    assert type_like is None

    non_datatype = objecttype_type_resolution._scalar_schema_for_standard_ua_datatype_node_id(
        "nsu=http://opcfoundation.org/UA/;i=11492"
    )
    assert non_datatype is None


def test_generic_object_type_from_source_type_id() -> None:
    """Generic inference and the live BrowseName lookup live in ``objecttype_type_resolution``."""
    infos = [
        OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
        OpcUaNamespaceInfo(uri="http://example.com/custom", display_name="Custom"),
    ]

    class _NoopClient:
        async def read_browse_name(self, node_id: str) -> str | None:
            return None

    client = cast(Any, _NoopClient())

    standard = asyncio.run(
        objecttype_type_resolution._generic_object_type_from_source_type_id(
            "nsu=http://opcfoundation.org/UA/;i=865",
            infos,
            client,
            {},
            {"remaining": 0},
        )
    )
    assert standard is not None
    assert standard.displayName == "SessionDiagnosticsDataType"
    assert standard.schema_["type"] == "object"

    custom = asyncio.run(
        objecttype_type_resolution._generic_object_type_from_source_type_id(
            "nsu=http://example.com/custom;s=Vendor.TypeA",
            infos,
            client,
            {},
            {"remaining": 0},
        )
    )
    assert custom is not None
    assert custom.displayName == "TypeA"
    assert custom.namespaceUri == "http://example.com/custom"


def test_find_node_and_parent_helpers() -> None:
    model = _sample_model()
    assert object_helpers._find_model_node(model, "prop-a") is not None
    assert object_helpers._find_model_node(model, "Temperature") is not None
    assert object_helpers._find_model_node(model, "ns=1;i=11") is not None
    assert object_helpers._find_model_node(model, "missing") is None
    assert object_helpers._parent_id_for_node(model, "prop-b") is None
    assert object_helpers._parent_id_for_node(model, "asset-root") is None


def test_related_objects_filter_relationship_planes_and_unresolved_source_edges() -> None:
    model = _sample_model()
    root = model.nodes_by_id["asset-root"]
    relationship_id = "nsu=urn:graph;i=2"
    model.graph_relationship_names = {relationship_id, "Unregistered"}
    model.graph_relationship_namespace_by_id = {relationship_id: "urn:graph"}
    model.graph_relationship_display_name_by_id = {relationship_id: "Connected To"}
    model.graph_relationship_browse_name_by_id = {relationship_id: "ConnectedTo"}
    model.graph_relationship_inverse_by_id = {relationship_id: "nsu=urn:graph;i=3"}
    model.graph_related_by_id["asset-root"] = [
        (relationship_id, "asset-child"),
        ("Unregistered", "missing-node"),
    ]
    model.i3x_hierarchy_relationships = {"HasChildren": {"asset-root": ["asset-child"]}}
    model.i3x_composition_relationships = {"HasComponent": {"asset-root": ["prop-a", "asset-child"]}}
    model.element_id_by_expanded_node_id = {"nsu=urn:graph;s=root": "asset-root"}
    model.opcua_graph_edges = (
        OpcUaGraphEdge(
            edge_id="forward",
            source_node_id="ns=1;s=root",
            target_node_id="ns=1;s=missing",
            reference_type_id="ns=1;i=2",
            reference_browse_name="ConnectedTo",
            reference_type_namespace_uri="urn:graph",
            expanded_source_node_id="nsu=urn:graph;s=root",
            expanded_target_node_id="nsu=urn:graph;s=missing",
            expanded_reference_type_id="nsu=urn:graph;i=2",
        ),
        OpcUaGraphEdge(
            edge_id="reverse-known",
            source_node_id="ns=1;s=known",
            target_node_id="ns=1;s=root",
            reference_type_id="ns=1;i=4",
            reference_browse_name="Other",
            reference_type_namespace_uri="urn:graph",
            expanded_source_node_id="nsu=urn:graph;s=known",
            expanded_target_node_id="nsu=urn:graph;s=root",
            expanded_reference_type_id="nsu=urn:graph;i=4",
        ),
        OpcUaGraphEdge(
            edge_id="unrelated",
            source_node_id="ns=1;s=other",
            target_node_id="ns=1;s=elsewhere",
            reference_type_id="ns=1;i=2",
            reference_browse_name="ConnectedTo",
            reference_type_namespace_uri="urn:graph",
            expanded_source_node_id="nsu=urn:graph;s=other",
            expanded_target_node_id="nsu=urn:graph;s=elsewhere",
            expanded_reference_type_id="nsu=urn:graph;i=2",
        ),
    )
    model.element_id_by_expanded_node_id["nsu=urn:graph;s=known"] = "asset-child"
    model.graph_relationship_inverse_by_id["nsu=urn:graph;i=4"] = "nsu=urn:graph;i=3"

    related = object_helpers._build_related_objects_for_node(
        model,
        root,
        relationship_type_filter=None,
        include_metadata=False,
        namespace_infos=[],
        object_type_element_ids_by_node_id={},
        object_type_element_ids_by_source_type={},
    )
    assert {item.sourceRelationship for item in related} == {"HasChildren", "HasComponent", relationship_id}

    graph_only = object_helpers._build_related_objects_for_node(
        model,
        root,
        relationship_type_filter=relationship_id,
        include_metadata=False,
        namespace_infos=[],
        object_type_element_ids_by_node_id={},
        object_type_element_ids_by_source_type={},
        relationship_plane_filter="opcuaGraph",
        include_unresolved=True,
    )
    assert len(graph_only) == 2
    assert all(item.relationshipPlane == "opcuaGraph" for item in graph_only)
    assert {item.targetNodeId for item in graph_only if item.object is None} == {"ns=1;s=missing"}

    hierarchy = object_helpers._build_related_objects_for_node(
        model,
        root,
        relationship_type_filter=None,
        include_metadata=False,
        namespace_infos=[],
        object_type_element_ids_by_node_id={},
        object_type_element_ids_by_source_type={},
        relationship_plane_filter="hierarchy",
    )
    assert {item.sourceRelationship for item in hierarchy} == {"HasChildren"}

    composition = object_helpers._build_related_objects_for_node(
        model,
        root,
        relationship_type_filter=None,
        include_metadata=False,
        namespace_infos=[],
        object_type_element_ids_by_node_id={},
        object_type_element_ids_by_source_type={},
        relationship_plane_filter="composition",
    )
    assert {item.sourceRelationship for item in composition} == {"HasComponent"}


def test_collect_value_component_nodes_respects_depth() -> None:
    """`maxDepth` counts composition levels (spec IMPLEMENTATION_GUIDE.md:1105-1110)."""
    model = _sample_model()
    root = model.nodes_by_id["asset-root"]
    assert object_value_helpers._collect_value_component_nodes(model, root, max_depth=1) == ([], False)

    nodes, truncated = object_value_helpers._collect_value_component_nodes(model, root, max_depth=2)
    assert [node.id for node in nodes] == ["prop-a", "prop-b"]
    assert truncated is False

    nodes, truncated = object_value_helpers._collect_value_component_nodes(model, root, max_depth=0)
    assert [node.id for node in nodes] == ["prop-a", "prop-b"]
    assert truncated is False


def test_collect_value_component_nodes_reports_server_depth_cap() -> None:
    """A server cap below the requested depth must be reported, not silently swallowed (:1113-1119)."""
    model = _sample_model()
    root = model.nodes_by_id["asset-root"]

    nodes, truncated = object_value_helpers._collect_value_component_nodes(model, root, max_depth=0, max_levels=1)
    assert [node.id for node in nodes] == ["prop-a"]
    assert truncated is True

    # Unlimited requests whose tree is shallower than the cap are complete, not truncated.
    nodes, truncated = object_value_helpers._collect_value_component_nodes(model, root, max_depth=2, max_levels=5)
    assert [node.id for node in nodes] == ["prop-a", "prop-b"]
    assert truncated is False


def test_collect_value_component_nodes_reports_node_budget() -> None:
    model = _sample_model()
    root = model.nodes_by_id["asset-root"]

    nodes, truncated = object_value_helpers._collect_value_component_nodes(model, root, max_depth=0, max_nodes=1)
    assert [node.id for node in nodes] == ["prop-a"]
    assert truncated is True

    # The budget exactly covers the whole tree, so the result is complete.
    nodes, truncated = object_value_helpers._collect_value_component_nodes(model, root, max_depth=0, max_nodes=2)
    assert [node.id for node in nodes] == ["prop-a", "prop-b"]
    assert truncated is False


def test_collect_history_lookup_reports_truncation() -> None:
    model = _sample_model()
    lookup, node_ids, truncated = object_value_helpers._collect_history_lookup_and_node_ids(
        model, [("asset-root", model.nodes_by_id["asset-root"])], max_depth=0, max_levels=1
    )
    assert truncated is True
    assert [node.id for node in lookup[0][3]] == ["prop-a"]
    assert node_ids == ["ns=2;s=Temperature"]


def test_parse_iso_and_history_range_validation() -> None:
    start = object_value_helpers._parse_iso_datetime("2026-01-01T12:00:00", "startTime")
    assert start.tzinfo is not None

    body = GetObjectHistoryRequest(
        elementIds=["x"],
        startTime="2026-01-01T00:00:00Z",
        endTime="2026-01-01T01:00:00Z",
        maxDepth=1,
    )
    parsed_start, parsed_end = object_value_helpers._parse_history_time_range(body)
    assert parsed_start is not None
    assert parsed_end is not None
    assert parsed_start <= parsed_end

    with pytest.raises(HTTPException):
        object_value_helpers._parse_iso_datetime("not-a-time", "startTime")

    bad = GetObjectHistoryRequest(
        elementIds=["x"],
        startTime="2026-01-02T00:00:00Z",
        endTime="2026-01-01T00:00:00Z",
        maxDepth=1,
    )
    with pytest.raises(HTTPException):
        object_value_helpers._parse_history_time_range(bad)


def test_history_range_span_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    """``I3X_HISTORY_MAX_RANGE_DAYS`` bounds the requested span (L14)."""
    monkeypatch.setenv("I3X_HISTORY_MAX_RANGE_DAYS", "30")

    wide = GetObjectHistoryRequest(
        elementIds=["x"],
        startTime="2026-01-01T00:00:00Z",
        endTime="2026-02-01T00:00:01Z",
        maxDepth=1,
    )
    with pytest.raises(HTTPException) as exc_info:
        object_value_helpers._parse_history_time_range(wide)
    assert exc_info.value.status_code == 400
    detail = exc_info.value.detail
    assert isinstance(detail, dict)
    assert detail["error"]["message"] == "History range exceeds the maximum of 30 days"
    assert "30" in detail["responseDetail"]["detail"]

    # The bound is inclusive: a span of exactly 30 days is served.
    exact = GetObjectHistoryRequest(
        elementIds=["x"],
        startTime="2026-01-01T00:00:00Z",
        endTime="2026-01-31T00:00:00Z",
        maxDepth=1,
    )
    assert object_value_helpers._parse_history_time_range(exact)[0] is not None

    # 0 disables the bound, like the other composition limits.
    monkeypatch.setenv("I3X_HISTORY_MAX_RANGE_DAYS", "0")
    assert object_value_helpers._parse_history_time_range(wide)[0] is not None


def test_quality_timestamp_and_history_conversion_helpers() -> None:
    assert severity_quality(None) == "Good"
    assert severity_quality(0x00000000) == "Good"
    assert severity_quality(0x00020000) == "Good"  # GoodNoData severity stays Good
    assert severity_quality(0x40000000) == "Uncertain"
    assert severity_quality(0x80000000) == "Bad"

    naive_dt = datetime(2026, 1, 1, 12, 0, 0)
    aware_dt = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    assert normalize_timestamp(naive_dt).endswith("Z")
    assert normalize_timestamp(aware_dt).endswith("Z")
    assert normalize_timestamp("invalid").endswith("Z")

    data_value = data_value_dto(123, "Good", aware_dt)
    vqt = object_value_helpers._to_vqt_from_history_value(data_value)
    assert vqt.value == 123
    assert vqt.quality == "Good"
    assert vqt.timestamp.endswith("Z")


def test_not_implemented_helper() -> None:
    with pytest.raises(HTTPException) as exc_info:
        _not_implemented("x")
    assert exc_info.value.status_code == 501


def _context_model() -> BuildResult:
    return BuildResult(
        nodes_by_id={"n1": ModelNode(id="n1", name="n1", kind="asset", source_node_id="n1")},
        root_ids=["n1"],
        children_by_id={},
        instances_by_type_id={},
        property_to_node={},
        action_to_method={},
    )


class _EmptyOpcUaClient:
    async def get_namespace_infos(self) -> list[object]:
        return []

    async def get_object_types(self) -> list[object]:
        return []


@pytest.mark.asyncio
async def test_type_context_shares_schemas_without_changing_responses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Schema sharing of the single production context builder (``objecttype_helpers``)."""
    types = [
        OpcUaObjectTypeInfo(f"i={index}", None, f"Type{index}", f"Type{index}", {"Name": "i=12"})
        for index in (10001, 10002)
    ]
    model = _context_model()
    client = cast(OpcUaClientProtocol, _EmptyOpcUaClient())
    with monkeypatch.context() as patch:
        patch.setattr(objecttype_helpers, "deduplicate_schema_fragments", list)
        original = await objecttype_helpers._build_object_type_context(model, [], client, types)
    compact = await objecttype_helpers._build_object_type_context(model, [], client, types)
    assert [item.model_dump_json() for item in compact.items] == [item.model_dump_json() for item in original.items]
    seen: dict[str, object] = {}
    duplicates = 0

    def check(value: Any) -> None:
        nonlocal duplicates
        if isinstance(value, (dict, list)):
            key = json.dumps(value, separators=(",", ":"), ensure_ascii=True)
            if key in seen:
                assert seen[key] is value
                duplicates += 1
            seen[key] = value
            for child in value.values() if isinstance(value, dict) else value:
                check(child)

    for item in compact.items:
        check(item.schema_)
    assert duplicates > 0


@pytest.mark.asyncio
async def test_object_type_context_cache_hit_skips_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    model = _context_model()
    builds = 0

    async def _build(**_kwargs: Any) -> objecttype_helpers._ObjectTypeContext:
        nonlocal builds
        builds += 1
        return objecttype_helpers._ObjectTypeContext([], [], {}, [], {})

    monkeypatch.setattr(objecttype_helpers, "_build_object_type_context", _build)
    lock = asyncio.Lock()
    request = SimpleNamespace(app=SimpleNamespace(state=GatewayState(object_type_lock=lock)))
    client = cast(Any, _EmptyOpcUaClient())

    first = await objecttype_helpers._get_object_type_context(request, model, client)

    await lock.acquire()
    try:
        second = await asyncio.wait_for(objecttype_helpers._get_object_type_context(request, model, client), 1)
    finally:
        lock.release()

    assert second is first
    assert builds == 1


@pytest.mark.asyncio
async def test_object_type_context_cache_hits_for_equivalent_rebuilt_model(monkeypatch: pytest.MonkeyPatch) -> None:
    builds = 0

    async def _build(**_kwargs: Any) -> objecttype_helpers._ObjectTypeContext:
        nonlocal builds
        builds += 1
        return objecttype_helpers._ObjectTypeContext([], [], {}, [], {})

    monkeypatch.setattr(objecttype_helpers, "_build_object_type_context", _build)
    request = SimpleNamespace(app=SimpleNamespace(state=GatewayState(object_type_lock=asyncio.Lock())))
    client = cast(Any, _EmptyOpcUaClient())
    model_a = _context_model()
    model_b = _context_model()

    first = await objecttype_helpers._get_object_type_context(request, model_a, client)
    second = await objecttype_helpers._get_object_type_context(request, model_b, client)

    assert second is first
    assert builds == 1
    assert request.app.state.object_type_refresh_task is None

    changed = _context_model()
    changed.nodes_by_id["n2"] = ModelNode(id="n2", name="n2", kind="asset", source_node_id="n2")
    stale = await objecttype_helpers._get_object_type_context(request, changed, client)
    assert stale is first
    # ``app.state`` is Starlette's dynamic bag, so the refresh task the helper started is read
    # from it rather than relying on the ``is None`` assertion further up.
    refresh_task = cast(Any, request.app.state).object_type_refresh_task
    assert refresh_task is not None
    await refresh_task
    third = await objecttype_helpers._get_object_type_context(request, changed, client)

    assert third is not first
    assert builds == 2


@pytest.mark.asyncio
async def test_object_type_context_serves_stale_while_rebuild_holds_lock(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    builds = 0
    release = asyncio.Event()

    async def _build(**_kwargs: Any) -> objecttype_helpers._ObjectTypeContext:
        nonlocal builds
        builds += 1
        if builds > 1:
            await release.wait()
        return objecttype_helpers._ObjectTypeContext([], [], {}, [], {})

    monkeypatch.setattr(objecttype_helpers, "_build_object_type_context", _build)
    state = GatewayState(object_type_lock=asyncio.Lock())
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    client = cast(Any, _EmptyOpcUaClient())
    first = await objecttype_helpers._get_object_type_context(request, _context_model(), client)

    newest = _context_model()
    newest.nodes_by_id["n2"] = ModelNode(id="n2", name="n2", kind="asset", source_node_id="n2")
    state.model_cache = newest
    request_model = _context_model()
    request_model.nodes_by_id["old"] = ModelNode(id="old", name="old", kind="asset", source_node_id="old")
    with caplog.at_level("WARNING"):
        results = await asyncio.wait_for(
            asyncio.gather(
                *(objecttype_helpers._get_object_type_context(request, request_model, client) for _ in range(10))
            ),
            1,
        )

    stale_logs = [r for r in caplog.records if "stale object type context" in r.getMessage()]
    assert len(stale_logs) == 10
    assert all(r.levelname == "WARNING" for r in stale_logs)
    assert all(result is first for result in results)
    refresh_task = state.object_type_refresh_task
    assert refresh_task is not None
    await asyncio.sleep(0)
    assert state.object_type_lock.locked()
    release.set()
    await refresh_task
    assert builds == 2
    cache = state.object_type_context_cache
    assert cache is not None
    slot = cache.current_slot()
    assert slot is not None
    assert slot.model_token == model_revision(newest)
    assert slot.context is not first


@pytest.mark.asyncio
async def test_object_type_context_cold_cache_and_warm_up_wait_for_build(monkeypatch: pytest.MonkeyPatch) -> None:
    builds = 0

    async def _build(**_kwargs: Any) -> objecttype_helpers._ObjectTypeContext:
        nonlocal builds
        builds += 1
        return objecttype_helpers._ObjectTypeContext([], [], {}, [], {})

    monkeypatch.setattr(objecttype_helpers, "_build_object_type_context", _build)
    app = SimpleNamespace(state=GatewayState(object_type_lock=asyncio.Lock()))
    client = cast(Any, _EmptyOpcUaClient())
    model = _context_model()
    first = await objecttype_helpers._get_object_type_context(SimpleNamespace(app=app), model, client)

    changed = _context_model()
    changed.nodes_by_id["n2"] = ModelNode(id="n2", name="n2", kind="asset", source_node_id="n2")
    warmed = await objecttype_helpers.warm_object_type_context(app, changed, client)

    assert builds == 2
    assert warmed is not first
    cache = app.state.object_type_context_cache
    assert cache is not None
    slot = cache.current_slot()
    assert slot is not None
    assert slot.model_token == model_revision(changed)
    assert app.state.object_type_refresh_task is None


@pytest.mark.asyncio
async def test_object_type_context_cache_is_a_bounded_lru(monkeypatch: pytest.MonkeyPatch) -> None:
    """Alternating token triples must not thrash a single context slot."""
    builds = 0

    async def _build(**_kwargs: Any) -> objecttype_helpers._ObjectTypeContext:
        nonlocal builds
        builds += 1
        return objecttype_helpers._ObjectTypeContext([], [], {}, [], {})

    monkeypatch.setattr(objecttype_helpers, "_build_object_type_context", _build)
    monkeypatch.setattr(objecttype_helpers, "_OBJECT_TYPE_CONTEXT_CACHE_MAX_ENTRIES", 3)
    request = SimpleNamespace(app=SimpleNamespace(state=GatewayState(object_type_lock=asyncio.Lock())))
    client = cast(Any, _EmptyOpcUaClient())

    models = [_context_model() for _ in range(5)]
    for index, model in enumerate(models):
        model.nodes_by_id[f"n{index}"] = ModelNode(
            id=f"n{index}",
            name=f"n{index}",
            kind="asset",
            source_node_id=f"n{index}",
        )

    contexts = [
        await objecttype_helpers._get_object_type_context(request, model, client, allow_stale=False) for model in models
    ]
    assert builds == 5
    cache = request.app.state.object_type_context_cache
    assert cache is not None
    assert len(cache.entries) == 3
    slot = cache.current_slot()
    assert slot is not None
    assert slot.context is contexts[-1]

    # The three most recently used contexts still hit, in any order.
    builds = 0
    for index in (2, 4, 3):
        assert await objecttype_helpers._get_object_type_context(request, models[index], client) is contexts[index]
    assert builds == 0

    # The evicted token serves the most-recently-used context while it is rebuilt.
    stale = await objecttype_helpers._get_object_type_context(request, models[0], client)
    assert stale is contexts[3]
    await request.app.state.object_type_refresh_task
    assert builds == 1
    cache = request.app.state.object_type_context_cache
    assert cache is not None
    assert len(cache.entries) == 3
    slot = cache.current_slot()
    assert slot is not None
    assert slot.model_token == model_revision(models[0])

    rebuilt = await objecttype_helpers._get_object_type_context(request, models[0], client)
    assert rebuilt is not contexts[0]
    assert builds == 1


@pytest.mark.asyncio
async def test_failed_background_object_type_refresh_keeps_stale_context(monkeypatch: pytest.MonkeyPatch) -> None:
    builds = 0

    async def _build(**_kwargs: Any) -> objecttype_helpers._ObjectTypeContext:
        nonlocal builds
        builds += 1
        if builds > 1:
            raise RuntimeError("rebuild failed")
        return objecttype_helpers._ObjectTypeContext([], [], {}, [], {})

    monkeypatch.setattr(objecttype_helpers, "_build_object_type_context", _build)
    request = SimpleNamespace(app=SimpleNamespace(state=GatewayState(object_type_lock=asyncio.Lock())))
    client = cast(Any, _EmptyOpcUaClient())
    first = await objecttype_helpers._get_object_type_context(request, _context_model(), client)
    changed = _context_model()
    changed.nodes_by_id["n2"] = ModelNode(id="n2", name="n2", kind="asset", source_node_id="n2")

    assert await objecttype_helpers._get_object_type_context(request, changed, client) is first
    await request.app.state.object_type_refresh_task
    cache = request.app.state.object_type_context_cache
    assert cache is not None
    slot = cache.current_slot()
    assert slot is not None
    assert slot.context is first
    assert await objecttype_helpers._get_object_type_context(request, changed, client) is first


@pytest.mark.asyncio
async def test_object_type_definition_change_with_same_node_id_rebuilds_and_changes_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    builds = 0

    async def _build(**kwargs: Any) -> objecttype_helpers._ObjectTypeContext:
        nonlocal builds
        builds += 1
        served = {item.node_id: item.display_name for item in kwargs["object_types"]}
        return objecttype_helpers._ObjectTypeContext([], [], served, [], {})

    monkeypatch.setattr(objecttype_helpers, "_build_object_type_context", _build)

    class _TypesClient(_EmptyOpcUaClient):
        def __init__(self) -> None:
            self.types = [SimpleNamespace(node_id="ns=1;i=1", display_name="Pump")]

        async def get_object_types(self) -> list[object]:
            return list(self.types)

    client = _TypesClient()
    app = SimpleNamespace(state=GatewayState(object_type_lock=asyncio.Lock()))
    model = _context_model()
    first = await objecttype_helpers.warm_object_type_context(app, model, cast(Any, client))

    client.types = [SimpleNamespace(node_id="ns=1;i=1", display_name="Pump v2")]
    changed = await objecttype_helpers.warm_object_type_context(app, model, cast(Any, client))

    assert builds == 2
    assert changed.revision != first.revision

    # A fresh process rebuilding from the same inputs serves the same revision.
    other_app = SimpleNamespace(state=GatewayState(object_type_lock=asyncio.Lock()))
    rebuilt = await objecttype_helpers.warm_object_type_context(other_app, model, cast(Any, client))
    assert rebuilt.revision == changed.revision


def test_object_types_token_is_memoized_per_object_types_list(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    original = objecttype_helpers._object_types_token

    def _counting(object_types: list[Any]) -> str:
        nonlocal calls
        calls += 1
        return original(object_types)

    monkeypatch.setattr(objecttype_helpers, "_object_types_token", _counting)
    request = SimpleNamespace(app=SimpleNamespace(state=GatewayState()))
    cached_list: list[Any] = [SimpleNamespace(node_id="ns=1;i=1", display_name="Pump")]

    first = objecttype_helpers._memoized_object_types_token(request, cached_list)
    assert objecttype_helpers._memoized_object_types_token(request, cached_list) == first
    assert calls == 1

    # An equal but distinct list (a metadata reload) is hashed again and yields the same token.
    reloaded: list[Any] = [SimpleNamespace(node_id="ns=1;i=1", display_name="Pump")]
    assert objecttype_helpers._memoized_object_types_token(request, reloaded) == first
    changed: list[Any] = [SimpleNamespace(node_id="ns=1;i=1", display_name="Pump v2")]
    assert objecttype_helpers._memoized_object_types_token(request, changed) != first
    assert calls == 3


def test_object_types_token_is_stable_for_unrepresentable_member_values() -> None:
    def _types(value: object, display_name: str = "Pump") -> list[Any]:
        member = SimpleNamespace(node_id="ns=1;i=2", browse_name="m", display_name="M", value=value)
        return [SimpleNamespace(node_id="ns=1;i=1", display_name=display_name, properties={}, members=[member])]

    assert objecttype_helpers._object_types_token(_types(object())) == objecttype_helpers._object_types_token(
        _types(object())
    )
    assert objecttype_helpers._object_types_token(_types(None)) != objecttype_helpers._object_types_token(
        _types(None, display_name="Pump v2")
    )


def _revision_context(
    schemas: list[dict[str, Any]],
    object_types_token: str = "types-token",
) -> objecttype_helpers._ObjectTypeContext:
    """Context whose served items differ only in the schema content given."""
    items = [
        ObjectTypeResponse(
            elementId=f"type-{index}",
            displayName=f"Type {index}",
            namespaceUri="urn:types",
            sourceTypeId=f"nsu=urn:types;i={index}",
            schema=schema,
        )
        for index, schema in enumerate(schemas, 1)
    ]
    object_types: list[Any] = [
        SimpleNamespace(
            node_id=f"ns=2;i={index}",
            parent_node_id=None,
            browse_name=f"Type {index}",
            display_name=f"Type {index}",
            properties={},
            members=[],
        )
        for index in range(1, len(schemas) + 1)
    ]
    return objecttype_helpers._ObjectTypeContext(
        [
            OpcUaNamespaceInfo(
                uri="urn:types", display_name="Types", namespace_version="2", server_uri="opc.tcp://s:4840"
            )
        ],
        object_types,
        {},
        items,
        {},
        object_types_token=object_types_token,
    )


def test_object_type_context_revision_covers_schema_and_related_content() -> None:
    """Equal tags must mean equal representations: every served field belongs to the token."""
    number = _revision_context([{"type": "number"}])
    same = _revision_context([{"type": "number"}])
    integer = _revision_context([{"type": "integer"}])
    nested = _revision_context([{"type": "object", "properties": {"a": {"type": "string"}}}])

    assert number.revision == same.revision
    assert number.revision != integer.revision
    assert integer.revision != nested.revision

    # Schema-key order is part of the representation the body serialises.
    reordered = _revision_context([{"properties": {"a": {"type": "string"}}, "type": "object"}])
    assert nested.revision != reordered.revision

    related = _revision_context([{"type": "number"}])
    related.items[0].related = {"subtypes": ["type-2"]}
    assert related.revision != number.revision

    versioned = _revision_context([{"type": "number"}])
    versioned.items[0].version = "2"
    assert versioned.revision != number.revision

    # The token of the type definitions is part of the content, too.
    other_types = _revision_context([{"type": "number"}], object_types_token="other-types-token")
    assert other_types.revision != number.revision


def test_object_type_context_revision_reuses_the_memoized_object_types_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hashing a context must not hash every type definition a second time."""
    calls = 0
    original = objecttype_helpers._object_types_token

    def _counting(object_types: list[Any]) -> str:
        nonlocal calls
        calls += 1
        return original(object_types)

    monkeypatch.setattr(objecttype_helpers, "_object_types_token", _counting)

    memoized = _revision_context([{"type": "number"}], object_types_token="types-token")
    assert memoized.revision
    assert calls == 0

    # A context built outside the request path has no memoized token and derives one.
    unmemorized = _revision_context([{"type": "number"}], object_types_token="")
    assert unmemorized.revision
    assert calls == 1


@pytest.mark.asyncio
async def test_build_object_type_context_warms_the_revision_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The content token is produced during the build, and hashing it does not block the loop."""
    main_thread = threading.current_thread()
    hashed_in_thread: list[bool] = []
    original = objecttype_helpers._object_type_context_revision

    def _recording(context: Any) -> str:
        hashed_in_thread.append(threading.current_thread() is not main_thread)
        return original(context)

    monkeypatch.setattr(objecttype_helpers, "_object_type_context_revision", _recording)
    types = [
        OpcUaObjectTypeInfo(f"i={index}", None, f"Type{index}", f"Type{index}", {"Name": "i=12"})
        for index in (10001, 10002)
    ]
    context = await objecttype_helpers._build_object_type_context(
        _context_model(), [], cast(OpcUaClientProtocol, _EmptyOpcUaClient()), types, object_types_token="types-token"
    )

    assert context.revision
    assert hashed_in_thread == [True]
    # The token is cached on the context: reading it again hashes nothing.
    assert context.revision == context.revision
    assert hashed_in_thread == [True]


@pytest.mark.asyncio
async def test_object_type_context_revision_hashed_once_per_cache_miss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cache hits serve the stored token; only a rebuild hashes the context."""
    hashes = 0
    original = objecttype_helpers._object_type_context_revision

    def _counting(context: Any) -> str:
        nonlocal hashes
        hashes += 1
        return original(context)

    monkeypatch.setattr(objecttype_helpers, "_object_type_context_revision", _counting)
    request = SimpleNamespace(app=SimpleNamespace(state=GatewayState(object_type_lock=asyncio.Lock())))
    client = cast(OpcUaClientProtocol, _EmptyOpcUaClient())
    model = _context_model()

    first = await objecttype_helpers._get_object_type_context(request, model, client)
    second = await objecttype_helpers._get_object_type_context(request, model, client)

    assert second is first
    assert first.revision
    assert hashes == 1


def test_parent_id_for_node_reads_only_native_hierarchy_projection() -> None:
    model = _sample_model()
    assert object_helpers._parent_id_for_node(model, "asset-child") == "asset-root"
    assert object_helpers._parent_id_for_node(model, "prop-b") is None
    assert object_helpers._parent_id_for_node(model, "asset-root") is None


class _AcceptingValidator:
    """Schema validator stub: every value passes, so the pairing logic is what is exercised."""

    async def validate(self, node: ModelNode, value: Any) -> None:
        return None


class _ShortBatchReadClient:
    """Write stub whose batched value read answers fewer values than the ids it was given."""

    def __init__(self, data_values: list[Any]) -> None:
        self._data_values = data_values
        self.writes: list[str] = []

    async def read_write_access(self, node_id: str) -> tuple[bool, bool]:
        return (False, False)

    async def read_data_values(self, node_ids: list[str]) -> list[Any]:
        return self._data_values

    async def read_variant_type(self, node_id: str) -> str | None:
        return "Double"

    async def write_value(self, node_id: str, value: Any, **kwargs: Any) -> None:
        self.writes.append(node_id)


@pytest.mark.asyncio
async def test_bulk_write_noop_read_length_mismatch_is_not_mispaired() -> None:
    """A short batched read must not pair a value with the wrong id; both items degrade to 403."""
    timestamp = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
    matching_for_prop_a = data_value_dto(10.0, "Good", timestamp)
    updates = [
        ValueUpdateItemRequest(
            elementId="prop-a",
            value=WriteVQTRequest(value=10.0, quality="Good", timestamp=_rfc3339("2026-01-01T10:00:00Z")),
        ),
        ValueUpdateItemRequest(
            elementId="prop-b",
            value=WriteVQTRequest(value=20.0, quality="Good", timestamp=_rfc3339("2026-01-01T10:00:00Z")),
        ),
    ]

    outcomes = await object_value_helpers._write_object_values_bulk(
        model=_sample_model(),
        opcua_client=cast(OpcUaClientProtocol, _ShortBatchReadClient([matching_for_prop_a])),
        updates=updates,
        schema_validator=cast(WriteValueValidator, _AcceptingValidator()),
    )
    # With unaligned pairing ``prop-a`` would look like an exact no-op and answer 200.
    assert outcomes == [
        ("prop-a", False, 403, "target_not_writable"),
        ("prop-b", False, 403, "target_not_writable"),
    ]


@pytest.mark.asyncio
async def test_bulk_write_prefetch_mismatch_raises_instead_of_mispairing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A mispaired prefetch container is a programming error and must surface, not shift ids."""
    real_gather = asyncio.gather

    async def short_gather(*awaitables: Any, return_exceptions: bool = False) -> list[Any]:
        results = await real_gather(*awaitables, return_exceptions=return_exceptions)
        return results[:-1]

    updates = [ValueUpdateItemRequest(elementId="prop-a", value=WriteVQTRequest(value=10.0))]
    # Narrow scope: ``asyncio.gather`` is a shared module attribute (the module the helper
    # resolves ``asyncio`` to is this one), so only this call is patched and it is restored here.
    with monkeypatch.context() as item_patch:
        item_patch.setattr(asyncio, "gather", short_gather)
        with pytest.raises(ValueError, match="zip"):
            await object_value_helpers._write_object_values_bulk(
                model=_sample_model(),
                opcua_client=cast(OpcUaClientProtocol, _ShortBatchReadClient([])),
                updates=updates,
                schema_validator=cast(WriteValueValidator, _AcceptingValidator()),
            )


def _preserved_data_value(quality: str, timestamp: datetime) -> DataValueDTO:
    return data_value_dto(1.0, quality, timestamp)


class _BulkWriteFake:
    """Writable-node stub: records writes and answers batched reads with the last written VQT."""

    def __init__(
        self,
        *,
        write_failures: dict[str, Exception] | None = None,
        read_error: Exception | None = None,
        answer_quality: str | None = None,
        write_gate: asyncio.Event | None = None,
        gate_arrivals: int = 0,
    ) -> None:
        self.writes: list[tuple[str, Any, dict[str, Any]]] = []
        self.read_requests: list[list[str]] = []
        self.last_vqt: dict[str, tuple[str, datetime]] = {}
        self.in_flight = 0
        self.max_in_flight = 0
        self._write_failures = write_failures or {}
        self._read_error = read_error
        self._answer_quality = answer_quality
        self._write_gate = write_gate
        self._gate_arrivals = gate_arrivals
        self._arrivals = 0

    async def read_write_access(self, node_id: str) -> tuple[bool, bool]:
        del node_id
        return (True, True)

    async def read_variant_type(self, node_id: str) -> str | None:
        del node_id
        return "Double"

    async def write_value(self, node_id: str, value: Any, **kwargs: Any) -> None:
        self._arrivals += 1
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self._write_gate is not None and self._arrivals >= self._gate_arrivals:
                self._write_gate.set()
            # Cooperative yield so concurrent admissions overlap deterministically; the gate
            # then holds them until every arrival is in flight (a serialized regression
            # never reaches the gate and the outer guard fails instead of a timing guess).
            await asyncio.sleep(0)
            if self._write_gate is not None:
                await self._write_gate.wait()
            failure = self._write_failures.get(node_id)
            if failure is not None:
                raise failure
            self.writes.append((node_id, value, kwargs))
            self.last_vqt[node_id] = (kwargs["quality"], kwargs["timestamp"])
        finally:
            self.in_flight -= 1

    async def read_data_values(self, node_ids: list[str]) -> list[Any]:
        self.read_requests.append(list(node_ids))
        if self._read_error is not None:
            raise self._read_error
        answers: list[Any] = []
        for node_id in node_ids:
            quality, timestamp = self.last_vqt.get(node_id, ("Good", datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)))
            answers.append(_preserved_data_value(self._answer_quality or quality, timestamp))
        return answers


async def _run_bulk(client: _BulkWriteFake, updates: list[ValueUpdateItemRequest]) -> list[tuple[str, bool, int, str]]:
    return await object_value_helpers._write_object_values_bulk(
        model=_sample_model(),
        opcua_client=cast(OpcUaClientProtocol, client),
        updates=updates,
        schema_validator=cast(WriteValueValidator, _AcceptingValidator()),
    )


@pytest.mark.asyncio
async def test_bulk_write_read_back_is_one_batch_and_outcomes_keep_request_order() -> None:
    """N writes cost one Read after the write phase, not one read per write (L6)."""
    client = _BulkWriteFake()
    updates = [
        ValueUpdateItemRequest(
            elementId="prop-a",
            value=WriteVQTRequest(value=1.0, quality="Good", timestamp=_rfc3339("2026-01-01T10:00:00Z")),
        ),
        ValueUpdateItemRequest(
            elementId="prop-b",
            value=WriteVQTRequest(value=2.0, quality="Uncertain", timestamp=_rfc3339("2026-01-01T10:00:01Z")),
        ),
    ]

    outcomes = await _run_bulk(client, updates)

    assert outcomes == [("prop-a", True, 200, "ok"), ("prop-b", True, 200, "ok")]
    assert client.read_requests == [["ns=2;s=Temperature", "ns=2;s=Pressure"]]
    # Verification moves out of the write round-trip into the batched read.
    assert all(write[2]["verify_metadata"] is False for write in client.writes)


@pytest.mark.asyncio
async def test_bulk_write_same_node_items_stay_sequential_in_request_order() -> None:
    """Duplicate node ids keep request order; the last write's VQT stands for the group."""
    client = _BulkWriteFake()
    updates = [
        ValueUpdateItemRequest(
            elementId="prop-a",
            value=WriteVQTRequest(value=1.0, quality="Good", timestamp=_rfc3339("2026-01-01T10:00:00Z")),
        ),
        ValueUpdateItemRequest(
            elementId="prop-a",
            value=WriteVQTRequest(value=2.0, quality="Uncertain", timestamp=_rfc3339("2026-01-01T10:00:01Z")),
        ),
    ]

    outcomes = await _run_bulk(client, updates)

    assert outcomes == [("prop-a", True, 200, "ok"), ("prop-a", True, 200, "ok")]
    assert [write[1] for write in client.writes] == [1.0, 2.0]
    assert client.max_in_flight == 1
    # Only the node's final state is read back - once, not per item.
    assert client.read_requests == [["ns=2;s=Temperature"]]


@pytest.mark.asyncio
async def test_bulk_write_distinct_nodes_run_concurrently() -> None:
    """Writes to distinct nodes pipeline; a serialized regression deadlocks the gating fake."""
    gate = asyncio.Event()
    client = _BulkWriteFake(write_gate=gate, gate_arrivals=2)
    updates = [
        ValueUpdateItemRequest(elementId="prop-a", value=WriteVQTRequest(value=1.0)),
        ValueUpdateItemRequest(elementId="prop-b", value=WriteVQTRequest(value=2.0)),
    ]

    outcomes = await asyncio.wait_for(_run_bulk(client, updates), timeout=5)

    assert outcomes == [("prop-a", True, 200, "ok"), ("prop-b", True, 200, "ok")]
    assert client.max_in_flight == 2


@pytest.mark.asyncio
async def test_bulk_write_concurrency_limit_bounds_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    """``I3X_WRITE_CONCURRENCY=1`` restores strictly sequential write round-trips."""
    monkeypatch.setenv("I3X_WRITE_CONCURRENCY", "1")
    client = _BulkWriteFake()
    updates = [
        ValueUpdateItemRequest(elementId="prop-a", value=WriteVQTRequest(value=1.0)),
        ValueUpdateItemRequest(elementId="prop-b", value=WriteVQTRequest(value=2.0)),
    ]

    outcomes = await asyncio.wait_for(_run_bulk(client, updates), timeout=5)

    assert outcomes == [("prop-a", True, 200, "ok"), ("prop-b", True, 200, "ok")]
    assert client.max_in_flight == 1


@pytest.mark.asyncio
async def test_bulk_write_partial_failure_attributes_only_failed_item() -> None:
    """A write rejection classifies per item; the batched read covers only surviving nodes."""
    client = _BulkWriteFake(write_failures={"ns=2;s=Temperature": Exception("boom")})
    updates = [
        ValueUpdateItemRequest(elementId="prop-a", value=WriteVQTRequest(value=1.0)),
        ValueUpdateItemRequest(elementId="prop-b", value=WriteVQTRequest(value=2.0)),
    ]

    outcomes = await _run_bulk(client, updates)

    assert outcomes == [("prop-a", False, 502, "opcua_write_failed"), ("prop-b", True, 200, "ok")]
    assert client.read_requests == [["ns=2;s=Pressure"]]


@pytest.mark.asyncio
async def test_bulk_write_metadata_mismatch_fails_the_whole_node_group() -> None:
    """A server that does not preserve VQT metadata fails every item of the node (501)."""
    client = _BulkWriteFake(answer_quality="Bad")
    updates = [
        ValueUpdateItemRequest(
            elementId="prop-a",
            value=WriteVQTRequest(value=1.0, quality="Good", timestamp=_rfc3339("2026-01-01T10:00:00Z")),
        ),
        ValueUpdateItemRequest(
            elementId="prop-a",
            value=WriteVQTRequest(value=2.0, quality="Good", timestamp=_rfc3339("2026-01-01T10:00:01Z")),
        ),
    ]

    outcomes = await _run_bulk(client, updates)

    assert [outcome[:3] for outcome in outcomes] == [("prop-a", False, 501), ("prop-a", False, 501)]
    assert all("did not preserve" in outcome[3] for outcome in outcomes)


@pytest.mark.asyncio
async def test_bulk_write_read_back_failure_reports_uncertain_outcome() -> None:
    """A failed batched read-back turns surviving writes into 502 outcome-uncertain items."""
    client = _BulkWriteFake(
        write_failures={"ns=2;s=Temperature": Exception("boom")}, read_error=RuntimeError("short read")
    )
    updates = [
        ValueUpdateItemRequest(elementId="prop-a", value=WriteVQTRequest(value=1.0)),
        ValueUpdateItemRequest(elementId="prop-b", value=WriteVQTRequest(value=2.0)),
    ]

    outcomes = await _run_bulk(client, updates)

    assert outcomes[0] == ("prop-a", False, 502, "opcua_write_failed")
    assert outcomes[1][0] == "prop-b"
    assert outcomes[1][1] is False
    assert outcomes[1][2] == 502
    assert "could not be verified" in outcomes[1][3]


def test_find_model_node_uses_an_index_instead_of_scanning_every_node() -> None:
    """Bulk payloads that address elements by name/type/node id must not pay a model scan per id."""
    model = _sample_model()
    nodes = CountingNodeMap(model.nodes_by_id)
    model.nodes_by_id = nodes

    assert object_helpers._find_model_node(model, "prop-a") is not None
    assert object_helpers._find_model_node(model, "Temperature") is not None
    derived_passes = nodes.passes
    assert derived_passes == 1

    for query in ("Pressure", "ns=1;i=11", "ns=2;s=TEMPERATURE", "ns=2;s=Pressure", "asset-child"):
        assert object_helpers._find_model_node(model, query) is not None
    assert object_helpers._find_model_node(model, "missing-id") is None

    # The lookup index is derived once; resolving a query must not pass over the nodes again.
    assert nodes.passes == derived_passes


def test_find_model_node_matches_source_node_id_regardless_of_case() -> None:
    model = _sample_model()
    node = object_helpers._find_model_node(model, "NS=2;S=TEMPERATURE")
    assert node is not None
    assert node.id == "prop-a"


def test_find_model_node_prefers_an_exact_spelling_over_a_case_folded_one() -> None:
    """An exact name/type/node-id match wins over a case-folded source id match."""
    earlier = ModelNode(
        id="prop-earlier",
        name="Earlier",
        kind="property",
        type="Double",
        children=[],
        source_node_id="ns=2;s=shared-id",
    )
    later = ModelNode(
        id="prop-later",
        name="ns=2;S=SHARED-ID",
        kind="property",
        type="Double",
        children=[],
        source_node_id="ns=2;s=Other",
    )
    model = BuildResult(
        nodes_by_id={"prop-earlier": earlier, "prop-later": later},
        root_ids=["prop-earlier"],
        children_by_id={"prop-earlier": [], "prop-later": []},
        instances_by_type_id={},
        property_to_node={},
        action_to_method={},
    )

    node = object_helpers._find_model_node(model, "ns=2;S=SHARED-ID")
    assert node is not None
    assert node.id == "prop-later"

    # The folded source id still resolves when no exact spelling matches.
    assert object_helpers._find_model_node(model, "NS=2;S=shared-id") == earlier


class _CountingItems(list[ObjectTypeResponse]):
    """Item list that records iteration, so object-type lookup must resolve through an index."""

    def __init__(self, items: list[ObjectTypeResponse]) -> None:
        super().__init__(items)
        self.passes = 0

    def __iter__(self) -> Any:
        self.passes += 1
        return super().__iter__()


def _context_items(element_ids: list[str], schema: dict[str, Any]) -> _CountingItems:
    return _CountingItems(
        [
            ObjectTypeResponse(
                elementId=element_id,
                displayName=element_id,
                namespaceUri="urn:types",
                sourceTypeId=f"nsu=urn:types;i={index}",
                schema=schema,
            )
            for index, element_id in enumerate(element_ids, 1)
        ]
    )


def _write_context(items: list[ObjectTypeResponse]) -> objecttype_helpers._ObjectTypeContext:
    return objecttype_helpers._ObjectTypeContext([], [], {}, items, {})


def test_object_type_context_lookup_is_indexed_once() -> None:
    items = _context_items(["type-1", "type-2", "type-3"], {"type": "number"})
    context = _write_context(items)

    assert context.object_type_for_element_id("type-2") is items[1]
    assert context.object_type_for_element_id("type-2") is items[1]
    assert context.object_type_for_element_id("missing") is None
    assert items.passes == 1


@pytest.mark.asyncio
async def test_write_validator_resolves_each_item_through_the_index(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bulk write must not scan every object type for every item."""
    items = _context_items(["machine-type"], {"type": "number"})
    context = _write_context(items)

    async def _context(*_args: Any, **_kwargs: Any) -> objecttype_helpers._ObjectTypeContext:
        return context

    monkeypatch.setattr(write_validation, "_get_object_type_context", _context)

    node = ModelNode(id="prop-a", name="Temperature", kind="property", type="machine-type", source_node_id="ns=2;s=T")
    validator = WriteValueValidator(
        cast(Any, SimpleNamespace()),
        _sample_model(),
        cast(OpcUaClientProtocol, SimpleNamespace()),
    )

    await validator.validate(node, 42.5)
    await validator.validate(node, 1.0)
    with pytest.raises(WriteValidationError) as exc_info:
        await validator.validate(node, "not a number")

    assert exc_info.value.status_code == 400
    assert items.passes == 1
