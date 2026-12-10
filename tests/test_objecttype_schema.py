from __future__ import annotations

import logging
import sys
import types
import typing
from copy import deepcopy
from dataclasses import dataclass, field, make_dataclass
from types import SimpleNamespace
from typing import Any, cast

import pytest
from asyncua import ua
from asyncua.ua.object_ids import ObjectIds
from jsonschema import Draft202012Validator

from i3x_server.api.v1.object_helpers import _object_type_element_id
from i3x_server.domain.ports.opcua import OpcUaDataTypeSchemaMetadata
from i3x_server.infrastructure.opcua.client import OpcUaNamespaceInfo, OpcUaObjectTypeInfo, OpcUaObjectTypeMemberInfo
from i3x_server.schemas import objecttype_annotations, objecttype_registry, objecttype_schema
from i3x_server.schemas.objecttype_schema import build_object_type_schema
from i3x_server.schemas.opcua_value import normalize_opcua_value


def test_schema_fragment_deduplication_preserves_content_and_shares_containers() -> None:
    original = [
        {"properties": {"a": {"type": "string"}, "b": {"type": "string"}}, "required": ["a"]},
        {"properties": {"a": {"type": "string"}}, "required": ["a"]},
    ]
    before = deepcopy(original)
    result = objecttype_schema.deduplicate_schema_fragments(original)
    assert result == before
    assert original == before
    assert result[0] is not original[0]
    assert result[0]["properties"]["a"] is result[0]["properties"]["b"]
    assert result[0]["properties"]["a"] is result[1]["properties"]["a"]
    assert result[0]["required"] is result[1]["required"]
    separate = objecttype_schema.deduplicate_schema_fragments(original)
    assert separate[0]["properties"]["a"] is not result[0]["properties"]["a"]
    response = deepcopy(result[0])
    response["properties"]["a"]["type"] = "number"
    assert result[1]["properties"]["a"]["type"] == "string"
    assert original == before


def test_schema_fragment_deduplication_preserves_order_and_scalar_types() -> None:
    schemas: list[dict[str, Any]] = [
        {"const": True},
        {"const": 1},
        {"const": 1.0},
        {"enum": [True]},
        {"enum": [1]},
        {"a": {}, "b": []},
        {"b": [], "a": {}},
    ]
    result = objecttype_schema.deduplicate_schema_fragments(schemas)
    assert len({id(schema) for schema in result}) == len(schemas)
    assert type(result[0]["const"]) is bool
    assert type(result[1]["const"]) is int
    assert type(result[2]["const"]) is float
    assert list(result[-2]) == ["a", "b"]
    assert list(result[-1]) == ["b", "a"]
    assert objecttype_schema.deduplicate_schema_fragments([]) == []


def test_argument_schema_accepts_canonical_dimensions() -> None:
    from i3x_server.api.v1.common_helpers import _to_json_safe_value

    schema = objecttype_schema.build_data_type_schema("ns=0;i=296", [])
    assert schema is not None
    validator = Draft202012Validator(schema)
    for rank, dimensions in [(-1, []), (0, []), (1, [10])]:
        argument = ua.Argument(Name="Input", ValueRank=rank, ArrayDimensions=dimensions)
        serialized = _to_json_safe_value(normalize_opcua_value(argument))
        validator.validate(serialized)
        assert serialized["ArrayDimensions"] == (None if rank <= 0 else dimensions)


@pytest.mark.parametrize(
    ("type_name", "expected"),
    [
        ("Boolean", {"type": "boolean"}),
        ("SByte", {"type": "integer"}),
        ("Byte", {"type": "integer"}),
        ("Int16", {"type": "integer"}),
        ("UInt16", {"type": "integer"}),
        ("Int32", {"type": "integer"}),
        ("UInt32", {"type": "integer"}),
        ("Int64", {"type": "integer"}),
        ("UInt64", {"type": "integer"}),
        ("Float", {"type": "number"}),
        ("Double", {"type": "number"}),
        ("String", {"type": "string"}),
        ("Guid", {"type": "string"}),
        ("ByteString", {"type": "string", "contentEncoding": "base64"}),
        ("XmlElement", {"type": "string"}),
        ("DateTime", {"type": "string", "format": "date-time"}),
        ("Number", {"type": "number"}),
        ("Integer", {"type": "integer"}),
        ("UInteger", {"type": "integer"}),
        ("Enumeration", {"type": "integer"}),
    ],
)
def test_builtin_scalar_schema_is_independent_of_nodeid_representation(
    type_name: str,
    expected: dict[str, str],
) -> None:
    identifier = getattr(ObjectIds, type_name)
    for token in (
        ua.NodeId(ua.Int32(identifier), ua.Int16(0)).to_string(),
        f"ns=0;i={identifier}",
        f"nsu=http://opcfoundation.org/UA/;i={identifier}",
        type_name,
    ):
        assert objecttype_schema.json_schema_for_opcua_type(token) == expected, token


@pytest.mark.parametrize(
    "token",
    [
        "ns=2;i=11",
        "ns=2;i=26",
        "nsu=urn:custom:Double;i=11",
        "ns=0;s=Double",
        "s=Boolean",
        "i=999999",
        "UnknownScalar",
        "",
        None,
    ],
)
def test_scalar_schema_does_not_guess_builtin_types_from_unresolved_nodeids(token: str | None) -> None:
    schema = objecttype_schema.json_schema_for_opcua_type(token)
    assert schema == {}
    validator = Draft202012Validator(schema)
    values: list[Any] = [None, True, 42, 1.5, "text", [], {}, {"value": 42}]
    for value in values:
        validator.validate(value)


@pytest.mark.parametrize("data_type", [None, "ns=2;i=999999"])
@pytest.mark.parametrize("include_opcua_fields", [True, False])
@pytest.mark.parametrize("is_array", [True, False])
def test_unresolved_member_schema_preserves_metadata_and_array_shape(
    data_type: str | None,
    include_opcua_fields: bool,
    is_array: bool,
) -> None:
    member = OpcUaObjectTypeMemberInfo(
        node_id="ns=2;i=2000",
        browse_name="Values",
        display_name="Values",
        description="Values of an unresolved datatype",
        node_class="Variable",
        data_type=data_type,
        modelling_rule="Mandatory",
        value=None,
        schema_value=None,
        is_array=is_array,
        value_rank=1 if is_array else -1,
    )
    item = OpcUaObjectTypeInfo(
        node_id="ns=2;i=1000",
        parent_node_id=None,
        browse_name="UnknownValuesType",
        display_name="UnknownValuesType",
        properties={"Values": data_type},
        members=[member],
    )
    schema = build_object_type_schema(
        item,
        {item.node_id: item},
        {item.node_id: "unknown-values"},
        [
            OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
            OpcUaNamespaceInfo(uri="urn:unused", display_name="Unused"),
            OpcUaNamespaceInfo(uri="urn:custom", display_name="Custom"),
        ],
        include_opcua_fields=include_opcua_fields,
    )
    prop = schema["properties"]["Values"]
    if is_array:
        assert prop["type"] == "array"
        assert prop["items"] == {}
    else:
        assert "type" not in prop
    assert prop["description"] == member.description
    if include_opcua_fields and data_type:
        assert prop["x-opcua-dataTypeId"] == "nsu=urn:custom;i=999999"
    elif not include_opcua_fields:
        assert not any(key.startswith("x-opcua-") for key in prop)
    validator = Draft202012Validator(schema)
    values: list[Any] = [None, True, 42, 1.5, "text", [], {}]
    validator.validate({"Values": values})
    if is_array:
        assert not validator.is_valid({"Values": 42})
    else:
        for value in values:
            validator.validate({"Values": value})
    assert not validator.is_valid({})


def test_resolved_custom_scalar_datatype_schema_applies_to_scalar_and_array_members() -> None:
    namespace_infos = [
        OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
        OpcUaNamespaceInfo(uri="urn:unused", display_name="Unused"),
        OpcUaNamespaceInfo(uri="urn:custom", display_name="Custom"),
    ]
    members = [
        OpcUaObjectTypeMemberInfo(
            node_id=f"ns=2;i={2000 + index}",
            browse_name=name,
            display_name=name,
            description=None,
            node_class="Variable",
            data_type="ns=2;i=3001",
            is_array=is_array,
            value_rank=1 if is_array else -1,
        )
        for index, (name, is_array) in enumerate((("Value", False), ("Values", True)))
    ]
    item = OpcUaObjectTypeInfo(
        node_id="ns=2;i=1000",
        parent_node_id=None,
        browse_name="CustomScalarType",
        display_name="CustomScalarType",
        properties={member.browse_name: member.data_type for member in members},
        members=members,
    )
    schema = build_object_type_schema(
        item,
        {item.node_id: item},
        {item.node_id: "custom-scalar-type"},
        namespace_infos,
        resolved_data_type_schemas={"nsu=urn:custom;i=3001": {"type": "integer", "minimum": 0, "maximum": 255}},
    )

    assert schema["properties"]["Value"]["type"] == "integer"
    assert schema["properties"]["Value"]["minimum"] == 0
    assert schema["properties"]["Value"]["maximum"] == 255
    assert schema["properties"]["Values"]["type"] == "array"
    assert schema["properties"]["Values"]["items"] == {
        "type": "integer",
        "minimum": 0,
        "maximum": 255,
    }
    validator = Draft202012Validator(schema)
    validator.validate({"Value": 255, "Values": [0, 255]})
    assert not validator.is_valid({"Value": 256, "Values": [1]})
    assert not validator.is_valid({"Value": 1, "Values": [-1]})


@pytest.mark.parametrize("include_opcua_fields", [True, False])
def test_process_value_schema_accepts_numbers_in_inherited_definitions(include_opcua_fields: bool) -> None:
    data_type = ua.NodeId(ua.Int32(ObjectIds.Number), ua.Int16(0)).to_string()

    def member(name: str, node_id: str, *, is_array: bool = False) -> OpcUaObjectTypeMemberInfo:
        return OpcUaObjectTypeMemberInfo(
            node_id=node_id,
            browse_name=name,
            display_name=name,
            description=None,
            node_class="Variable",
            data_type=data_type,
            modelling_rule="Mandatory" if name == "AnalogSignal" else "Optional",
            value=None,
            schema_value=None,
            variant_type="Null",
            is_array=is_array,
            value_rank=1 if is_array else -1,
        )

    parent = OpcUaObjectTypeInfo(
        node_id="ns=1;i=1022",
        parent_node_id=None,
        browse_name="AnalogSignalType",
        display_name="AnalogSignalType",
        properties={"AnalogSignal": data_type},
        members=[member("AnalogSignal", "ns=1;i=2000")],
    )
    item = OpcUaObjectTypeInfo(
        node_id="ns=1;i=1003",
        parent_node_id=parent.node_id,
        browse_name="ProcessValueType",
        display_name="ProcessValueType",
        properties={"AnalogSignal": data_type, "ProcessValueSetpoint": data_type, "Samples": data_type},
        members=[
            member("AnalogSignal", "ns=1;i=2001"),
            member("ProcessValueSetpoint", "ns=1;i=2002"),
            member("Samples", "ns=1;i=2003", is_array=True),
        ],
    )
    schema = build_object_type_schema(
        item,
        {parent.node_id: parent, item.node_id: item},
        {parent.node_id: "analog-signal-type", item.node_id: "process-value-type"},
        [
            OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
            OpcUaNamespaceInfo(uri="urn:test", display_name="Test"),
        ],
        include_opcua_fields=include_opcua_fields,
    )

    assert schema["properties"]["AnalogSignal"]["type"] == "number"
    assert schema["properties"]["ProcessValueSetpoint"]["type"] == "number"
    assert schema["properties"]["Samples"]["items"]["type"] == "number"
    for definition in schema["$defs"].values():
        assert definition["properties"]["AnalogSignal"]["type"] == "number"
    assert schema["required"] == ["AnalogSignal"]
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    for analog_signal in (12, 12.5):
        validator.validate({"AnalogSignal": analog_signal, "ProcessValueSetpoint": 15.0, "Samples": [1, 2.5]})
    for payload in (
        {"AnalogSignal": "12.5"},
        {"AnalogSignal": True},
        {"AnalogSignal": 12.5, "ProcessValueSetpoint": "15"},
        {"AnalogSignal": 12.5, "Samples": ["1"]},
        {},
    ):
        assert not validator.is_valid(payload)


@dataclass(slots=True)
class FakeJobOrderState:
    State: ua.String | None = None


@dataclass(slots=True)
class FakeJobOrderAndState:
    JobOrderId: ua.String | None = None
    Quantity: ua.Double | None = None
    State: FakeJobOrderState = field(default_factory=FakeJobOrderState)


class Variant:
    def __init__(self, value: Any, variant_type_name: str, is_array: bool) -> None:
        self.Value = value
        self.VariantType = SimpleNamespace(name=variant_type_name)
        self.Dimensions = [0] if is_array else None


def test_object_type_element_id_is_stable_without_namespace_index() -> None:
    namespace_infos = [
        OpcUaNamespaceInfo(
            uri="http://opcfoundation.org/UA/Machinery/",
            display_name="Machinery",
            namespace_version="2.0",
            server_uri="urn:company:server-a",
        )
    ]
    first = OpcUaObjectTypeInfo(
        node_id="ns=3;i=1014",
        parent_node_id=None,
        browse_name="MonitoringType",
        display_name="MonitoringType",
        properties={},
    )
    same_type_with_new_index = OpcUaObjectTypeInfo(
        node_id="ns=4;i=1014",
        parent_node_id=None,
        browse_name="MonitoringType",
        display_name="MonitoringType",
        properties={},
    )

    first_id = _object_type_element_id(
        first,
        namespace_infos[0].uri,
        namespace_infos[0].server_uri or "",
        namespace_infos[0].namespace_version or "",
    )
    second_id = _object_type_element_id(
        same_type_with_new_index,
        namespace_infos[0].uri,
        namespace_infos[0].server_uri or "",
        namespace_infos[0].namespace_version or "",
    )

    assert first_id == second_id
    assert first_id == (
        "urn:company-server-a:objecttype:http-opcfoundation-org-ua-machinery:v-2-0:monitoringtype:i-1014"
    )


class DataValue:
    def __init__(self, variant: Variant) -> None:
        self.Value = variant


class ExtensionObject:
    def __init__(self, type_id: str, body: Any) -> None:
        self.TypeId = type_id
        self.Body = body


@dataclass(slots=True)
class RecursiveParameterDataType:
    ID: ua.String | None = None
    Value: Any | None = None
    Subparameters: list[RecursiveParameterDataType] = field(default_factory=list)


@dataclass(slots=True)
class RecursiveWorkMasterDataType:
    ID: ua.String | None = None
    Parameters: list[RecursiveParameterDataType] = field(default_factory=list)


@dataclass(slots=True)
class RecursiveJobOrderDataType:
    JobOrderID: ua.String | None = None
    Description: list[str] = field(default_factory=list)
    WorkMasterID: list[RecursiveWorkMasterDataType] = field(default_factory=list)
    JobOrderParameters: list[RecursiveParameterDataType] = field(default_factory=list)


@dataclass(slots=True)
class RecursiveJobOrderAndStateDataType:
    JobOrder: RecursiveJobOrderDataType | None = None
    State: list[str] = field(default_factory=list)


def _assert_schema_type_contains(schema: dict[str, Any], expected: str) -> None:
    schema_type = schema["type"]
    if isinstance(schema_type, list):
        assert expected in schema_type
    else:
        assert schema_type == expected


def _extract_ref(schema: dict[str, Any]) -> str | None:
    if "$ref" in schema and isinstance(schema["$ref"], str):
        return schema["$ref"]
    all_of = schema.get("allOf")
    if isinstance(all_of, list) and all_of and isinstance(all_of[0], dict):
        candidate = all_of[0].get("$ref")
        if isinstance(candidate, str):
            return candidate
    return None


def _def_key_from_ref(ref: str) -> str:
    return ref.split("#/$defs/", 1)[1]


def test_structured_array_schema_inferred_from_datatype_registry_when_value_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ua, "extension_objects_by_datatype", {"ns=1;i=3015": FakeJobOrderAndState})

    member = OpcUaObjectTypeMemberInfo(
        node_id="ns=22;i=6033",
        browse_name="JobOrderList",
        display_name="JobOrderList",
        description="List of job orders",
        node_class="Variable",
        data_type="ns=1;i=3015",
        modelling_rule="Mandatory",
        value=[],
        schema_value=DataValue(Variant([], "ExtensionObject", True)),
        variant_type="ExtensionObject",
        is_array=True,
    )

    item = OpcUaObjectTypeInfo(
        node_id="ns=22;i=1002",
        parent_node_id=None,
        browse_name="ISA95JobOrderReceiverObjectType",
        display_name="ISA95JobOrderReceiverObjectType",
        properties={"JobOrderList": "ns=1;i=3015"},
        members=[member],
    )

    schema = build_object_type_schema(
        item=item,
        object_types_by_node_id={item.node_id: item},
        element_ids_by_node_id={item.node_id: "urn:opcua:objecttype:isa95joborderreceiver"},
        namespace_infos=[
            OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
            OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/ISA95-JOBCONTROL_V2/", display_name="ISA95"),
        ],
    )

    job_order_list_schema = schema["properties"]["JobOrderList"]
    assert job_order_list_schema["type"] == "array"
    assert isinstance(job_order_list_schema["items"].get("$ref"), str)
    item_ref = job_order_list_schema["items"]["$ref"]
    assert item_ref.startswith("#/$defs/")
    assert "x-opcua-structureTypeId" not in job_order_list_schema
    item_def = schema["$defs"][_def_key_from_ref(item_ref)]
    assert item_def["x-opcua-structureDataType"] == ("nsu=http://opcfoundation.org/UA/ISA95-JOBCONTROL_V2/;i=3015")

    assert item_def["type"] == "object"
    _assert_schema_type_contains(item_def["properties"]["JobOrderId"], "string")
    _assert_schema_type_contains(item_def["properties"]["Quantity"], "number")
    assert isinstance(item_def["properties"]["State"].get("$ref"), str)
    state_def = schema["$defs"][_def_key_from_ref(item_def["properties"]["State"]["$ref"])]
    _assert_schema_type_contains(state_def["properties"]["State"], "string")


def test_structured_array_schema_inferred_when_placeholder_extension_object_and_valuerank_array(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ua, "extension_objects_by_datatype", {"ns=22;i=3015": FakeJobOrderAndState})

    member = OpcUaObjectTypeMemberInfo(
        node_id="ns=22;i=6033",
        browse_name="JobOrderList",
        display_name="JobOrderList",
        description="List of job orders",
        node_class="Variable",
        data_type="ns=22;i=3015",
        modelling_rule="Mandatory",
        value={"TypeId": "i=0", "Body": None},
        schema_value=DataValue(Variant(ExtensionObject("i=0", None), "ExtensionObject", False)),
        variant_type="ExtensionObject",
        is_array=False,
        value_rank=1,
        array_dimensions=[1],
    )

    item = OpcUaObjectTypeInfo(
        node_id="ns=22;i=1002",
        parent_node_id=None,
        browse_name="ISA95JobOrderReceiverObjectType",
        display_name="ISA95JobOrderReceiverObjectType",
        properties={"JobOrderList": "ns=22;i=3015"},
        members=[member],
    )

    schema = build_object_type_schema(
        item=item,
        object_types_by_node_id={item.node_id: item},
        element_ids_by_node_id={item.node_id: "urn:opcua:objecttype:isa95joborderreceiver"},
        namespace_infos=[
            OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
            OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/ISA95-JOBCONTROL_V2/", display_name="ISA95"),
        ],
    )

    job_order_list_schema = schema["properties"]["JobOrderList"]
    assert job_order_list_schema["type"] == "array"
    assert job_order_list_schema["x-opcua-dataTypeId"] in {
        "ns=22;i=3015",
        "nsu=http://opcfoundation.org/UA/ISA95-JOBCONTROL_V2/;i=3015",
    }
    assert job_order_list_schema["x-opcua-valueRank"] == 1
    assert job_order_list_schema["x-opcua-arrayDimensions"] == [1]
    assert isinstance(job_order_list_schema["items"].get("$ref"), str)
    assert job_order_list_schema["items"]["$ref"].startswith("#/$defs/")


def test_recursive_datatype_annotations_resolve_nested_subschemas(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ua, "RecursiveParameterDataType", RecursiveParameterDataType, raising=False)
    monkeypatch.setattr(ua, "RecursiveWorkMasterDataType", RecursiveWorkMasterDataType, raising=False)
    monkeypatch.setattr(ua, "RecursiveJobOrderDataType", RecursiveJobOrderDataType, raising=False)
    monkeypatch.setattr(ua, "RecursiveJobOrderAndStateDataType", RecursiveJobOrderAndStateDataType, raising=False)
    monkeypatch.setattr(
        ua,
        "extension_objects_by_datatype",
        {
            "ns=22;i=3015": RecursiveJobOrderAndStateDataType,
        },
    )

    member = OpcUaObjectTypeMemberInfo(
        node_id="ns=22;i=6033",
        browse_name="JobOrderList",
        display_name="JobOrderList",
        description="List of job orders",
        node_class="Variable",
        data_type="ns=22;i=3015",
        modelling_rule="Mandatory",
        value=[],
        schema_value=DataValue(Variant([], "ExtensionObject", True)),
        variant_type="ExtensionObject",
        is_array=True,
        value_rank=1,
    )

    item = OpcUaObjectTypeInfo(
        node_id="ns=22;i=1002",
        parent_node_id=None,
        browse_name="ISA95JobOrderReceiverObjectType",
        display_name="ISA95JobOrderReceiverObjectType",
        properties={"JobOrderList": "ns=22;i=3015"},
        members=[member],
    )

    schema = build_object_type_schema(
        item=item,
        object_types_by_node_id={item.node_id: item},
        element_ids_by_node_id={item.node_id: "urn:opcua:objecttype:isa95joborderreceiver"},
        namespace_infos=[
            OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
            OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/ISA95-JOBCONTROL_V2/", display_name="ISA95"),
        ],
    )

    items_schema = schema["properties"]["JobOrderList"]["items"]
    assert isinstance(items_schema.get("$ref"), str)
    items_ref = items_schema["$ref"]
    assert items_ref.startswith("#/$defs/")
    items_def = schema["$defs"][_def_key_from_ref(items_ref)]
    job_order_schema = items_def["properties"]["JobOrder"]
    assert isinstance(job_order_schema.get("$ref"), str)
    assert job_order_schema["$ref"].startswith("#/$defs/")
    job_order_def = schema["$defs"][_def_key_from_ref(job_order_schema["$ref"])]
    _assert_schema_type_contains(job_order_def["properties"]["JobOrderID"], "string")
    assert job_order_def["properties"]["Description"]["type"] == "array"
    assert isinstance(job_order_def["properties"]["WorkMasterID"]["items"].get("$ref"), str)
    assert job_order_def["properties"]["WorkMasterID"]["items"]["$ref"].startswith("#/$defs/")
    parameter_schema = job_order_def["properties"]["JobOrderParameters"]["items"]
    assert isinstance(parameter_schema.get("$ref"), str)
    assert parameter_schema["$ref"].startswith("#/$defs/")
    parameter_def = schema["$defs"][_def_key_from_ref(parameter_schema["$ref"])]
    _assert_schema_type_contains(parameter_def["properties"]["ID"], "string")
    assert isinstance(parameter_def["properties"]["Subparameters"]["items"].get("$ref"), str)
    assert parameter_def["properties"]["Subparameters"]["items"]["$ref"].startswith("#/$defs/")


def test_unresolved_datatype_annotation_falls_back_to_object() -> None:
    schema = objecttype_annotations._schema_for_annotation_string(
        "ua.UnknownCustomDataType", objecttype_registry._SchemaRegistry()
    )
    assert schema["type"] == "object"
    assert schema["title"] == "UnknownCustomDataType"


def test_forwardref_annotation_is_resolved_as_structure(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Nested:
        __annotations__ = {"ID": "ua.String"}

    monkeypatch.setattr(ua, "ForwardRefNested", _Nested, raising=False)

    class _ForwardRef:
        __forward_arg__ = "ua.ForwardRefNested"

    schema = objecttype_annotations._schema_for_annotation(_ForwardRef(), objecttype_registry._SchemaRegistry())
    assert schema == {"$ref": "#/$defs/Nested"}


def test_non_dataclass_structured_class_with_annotations_is_resolved(monkeypatch: pytest.MonkeyPatch) -> None:
    class _AnnotatedOnlyType:
        __annotations__ = {"JobOrderID": "ua.String", "Priority": "ua.Int16"}

    monkeypatch.setattr(ua, "AnnotatedOnlyType", _AnnotatedOnlyType, raising=False)
    schema = objecttype_annotations._schema_for_annotation_string(
        "ua.AnnotatedOnlyType", objecttype_registry._SchemaRegistry()
    )
    assert schema == {"$ref": "#/$defs/AnnotatedOnlyType"}


def test_dataclass_docstring_vartype_override_applies_for_ambiguous_annotations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _DocNested:
        __annotations__ = {"ID": "ua.String"}

    @dataclass(slots=True)
    class _DocCarrier:
        """
        :vartype JobOrder: ua.DocNested
        """

        JobOrder: ua.String | None = None

    monkeypatch.setattr(ua, "DocNested", _DocNested, raising=False)

    registry = objecttype_registry._SchemaRegistry()
    schema = objecttype_annotations._structure_schema_for_type(_DocCarrier, registry)
    assert schema["properties"]["JobOrder"] == {"$ref": "#/$defs/DocNested"}


def test_dataclass_ua_types_override_applies_for_ambiguous_annotations(monkeypatch: pytest.MonkeyPatch) -> None:
    class _UaNested:
        __annotations__ = {"ID": "ua.String"}

    @dataclass(slots=True)
    class _UaCarrier:
        JobOrder: ua.String | None = None

    cast(Any, _UaCarrier).ua_types = [("JobOrder", "ua.UaNested")]
    monkeypatch.setattr(ua, "UaNested", _UaNested, raising=False)

    registry = objecttype_registry._SchemaRegistry()
    schema = objecttype_annotations._structure_schema_for_type(_UaCarrier, registry)
    assert schema["properties"]["JobOrder"] == {"$ref": "#/$defs/UaNested"}


def test_module_path_resolution_inlines_structured_annotation() -> None:
    schema = objecttype_annotations._schema_for_annotation_string(
        "asyncua.common.structures104.isa95joborderdatatype",
        objecttype_registry._SchemaRegistry(),
    )
    assert schema["type"] == "object"
    assert schema["title"] == "isa95joborderdatatype"


def test_loaded_structures_module_name_resolution_supports_recursive_arrays() -> None:
    module = types.ModuleType("asyncua.common.structures999")
    module_any = cast(Any, module)

    @dataclass(slots=True)
    class _Parameter:
        Subparameters: list[Any] = field(default_factory=list)

    module_any.ISA95ParameterDataType = _Parameter
    sys.modules[module.__name__] = module
    try:
        schema = objecttype_annotations._schema_for_annotation_string(
            "ua.ISA95ParameterDataType",
            objecttype_registry._SchemaRegistry(),
        )
        assert schema == {"$ref": "#/$defs/Parameter"}
    finally:
        sys.modules.pop(module.__name__, None)


def test_localizedtext_deduplicates_across_distinct_runtime_types(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("asyncua.common.structures902")
    module_any = cast(Any, module)

    localized_text_runtime = make_dataclass(
        "LocalizedText",
        [("Locale", str | None, None), ("Text", str | None, None)],
        slots=True,
    )
    localized_text_runtime.__module__ = module.__name__
    module_any.LocalizedText = localized_text_runtime
    sys.modules[module.__name__] = module

    localized_text_ua = make_dataclass(
        "LocalizedText",
        [("Locale", str | None, None), ("Text", str | None, None)],
        slots=True,
    )
    monkeypatch.setattr(ua, "LocalizedText", localized_text_ua)

    try:
        registry = objecttype_registry._SchemaRegistry()
        from_ua = objecttype_annotations._schema_for_annotation_string("ua.LocalizedText", registry)
        from_module = objecttype_annotations._schema_for_annotation_string(
            "asyncua.common.structures902.LocalizedText",
            registry,
        )

        assert from_ua == {"$ref": "#/$defs/LocalizedText"}
        assert from_module == {"$ref": "#/$defs/LocalizedText"}
        assert list(registry.defs.keys()) == ["LocalizedText"]
    finally:
        sys.modules.pop(module.__name__, None)


def test_localizedtext_deduplicates_between_value_and_annotation_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    @dataclass(slots=True)
    class LocalizedText:
        Encoding: int = 0
        Locale: str | None = None
        Text: str | None = None

    monkeypatch.setattr(ua, "LocalizedText", LocalizedText)
    registry = objecttype_registry._SchemaRegistry()

    value_ref = objecttype_schema._reference_or_register_structure(
        "py-structure:test.localizedtextvalue",
        LocalizedText(),
        registry,
        {},
    )
    annotation_ref = objecttype_annotations._schema_for_annotation_string("ua.LocalizedText", registry)

    assert value_ref == {"$ref": "#/$defs/LocalizedText"}
    assert annotation_ref == {"$ref": "#/$defs/LocalizedText"}
    assert list(registry.defs.keys()) == ["LocalizedText"]
    localized_text_def = registry.defs["LocalizedText"]
    assert "Encoding" not in localized_text_def["properties"]
    assert set(localized_text_def["properties"].keys()) == {"Locale", "Text"}


def test_isa95_workmaster_deduplicates_between_annotation_and_datatype_paths() -> None:
    @dataclass(slots=True)
    class ISA95WorkMasterDataType:
        ID: str | None = None

    registry = objecttype_registry._SchemaRegistry()

    from_annotation = objecttype_annotations._reference_or_register_structure_from_type(
        "py-annotation:test.isa95workmasterdatatype",
        ISA95WorkMasterDataType,
        registry,
        {},
    )
    from_datatype = objecttype_annotations._reference_or_register_structure_from_type(
        "opcua-datatype:nsu=http://opcfoundation.org/ua/isa95-jobcontrol_v2/;i=3007",
        ISA95WorkMasterDataType,
        registry,
        {"x-opcua-structureDataType": "nsu=http://opcfoundation.org/UA/ISA95-JOBCONTROL_V2/;i=3007"},
    )

    assert from_annotation == {"$ref": "#/$defs/ISA95WorkMasterDataType"}
    assert from_datatype == {"$ref": "#/$defs/ISA95WorkMasterDataType"}
    assert "ISA95WorkMasterDataType_2" not in registry.defs
    assert registry.defs["ISA95WorkMasterDataType"]["x-opcua-structureDataType"] == (
        "nsu=http://opcfoundation.org/UA/ISA95-JOBCONTROL_V2/;i=3007"
    )


def test_expand_schema_refs_inlines_nested_refs() -> None:
    defs = {
        "nested": {"type": "object", "properties": {"x": {"type": "string"}}},
        "outer": {"type": "object", "properties": {"inner": {"$ref": "#/$defs/nested"}}},
    }
    schema = {"$ref": "#/$defs/outer"}
    expanded = objecttype_registry._expand_schema_refs(schema, defs)
    assert expanded["properties"]["inner"]["properties"]["x"]["type"] == "string"


def test_expand_schema_refs_preserves_recursive_boundary_ref() -> None:
    defs = {
        "recursive": {
            "type": "object",
            "properties": {
                "children": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/recursive"},
                }
            },
        }
    }
    schema = {"$ref": "#/$defs/recursive"}
    expanded = objecttype_registry._expand_schema_refs(schema, defs)
    assert expanded["type"] == "object"
    assert expanded["properties"]["children"]["type"] == "array"
    assert expanded["properties"]["children"]["items"]["$ref"] == "#/$defs/recursive"


def test_generated_dep_annotation_is_evaluated_in_owner_module_context() -> None:
    module = types.ModuleType("generated.owner")
    module_any = cast(Any, module)

    @dataclass(slots=True)
    class _Nested:
        ID: ua.String | None = None

    module_any._dep_0 = _Nested
    sys.modules[module.__name__] = module
    try:
        carrier_cls = type("Carrier", (), {"__module__": module.__name__, "__annotations__": {"Child": "_dep_0"}})
        _Carrier: type[Any] = dataclass(carrier_cls)
        registry = objecttype_registry._SchemaRegistry()
        schema = objecttype_annotations._structure_schema_for_type(_Carrier, registry)
        child_ref = _extract_ref(schema["properties"]["Child"])
        assert child_ref == "#/$defs/Nested"
    finally:
        sys.modules.pop(module.__name__, None)


def test_generated_annotation_resolves_type_expressions_without_executing() -> None:
    """Safe parsing keeps the shapes that real annotations use."""
    owner = type("Owner", (), {"__module__": __name__})

    assert objecttype_annotations._evaluate_generated_annotation("ua.String", owner) is ua.String
    assert objecttype_annotations._evaluate_generated_annotation("typing.Optional[int]", owner) == int | None
    assert objecttype_annotations._evaluate_generated_annotation("list[ua.String]", owner) == list[ua.String]
    assert objecttype_annotations._evaluate_generated_annotation("ua.String | None", owner) == ua.String | None
    assert (
        objecttype_annotations._evaluate_generated_annotation("typing.Literal['value']", owner)
        == typing.Literal["value"]
    )


@pytest.mark.parametrize("annotation", ["'list[ua.Int32]' | None", "None | 'list[ua.Int32]'"])
def test_generated_annotation_resolves_quoted_union_operand(annotation: str) -> None:
    assert objecttype_annotations._evaluate_generated_annotation(annotation, ua.Variant, "Dimensions") == (
        list[ua.Int32] | None
    )


def test_variant_dimensions_schema_without_annotation_warning(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger=objecttype_annotations.__name__):
        schema = objecttype_annotations._structure_schema_for_type(ua.Variant, objecttype_registry._SchemaRegistry())
    assert schema["properties"]["Dimensions"] == {
        "type": ["array", "null"],
        "items": {"type": "integer"},
    }
    assert not caplog.records


def test_generated_annotation_never_executes_code(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Annotation strings come from upstream metadata: expressions must degrade, never run."""
    module = types.ModuleType("generated.evil")
    calls: list[str] = []

    def evil() -> str:
        calls.append("evil")
        return "payload"

    module_any = cast(Any, module)
    module_any.evil = evil
    module_any.system = evil
    sys.modules[module.__name__] = module
    try:
        owner = type("Owner", (), {"__module__": module.__name__})
        with caplog.at_level(logging.WARNING):
            assert objecttype_annotations._evaluate_generated_annotation("__import__('os').system('id')", owner) is None
            assert objecttype_annotations._evaluate_generated_annotation("evil()", owner) is None
            # Attribute traversal onto interpreter internals is rejected as well.
            assert objecttype_annotations._evaluate_generated_annotation("evil.__globals__", owner) is None
            assert objecttype_annotations._evaluate_generated_annotation("[x for x in range(3)]", owner) is None
            assert objecttype_annotations._evaluate_generated_annotation("1 +", owner) is None
            assert objecttype_annotations._evaluate_generated_annotation("'evil()' | None", owner) is None

        assert calls == []
        assert "not evaluated" in caplog.text
        assert "not parsed" in caplog.text
    finally:
        sys.modules.pop(module.__name__, None)


def test_uint32_annotation_maps_to_integer() -> None:
    schema = objecttype_annotations._schema_for_annotation(ua.UInt32, objecttype_registry._SchemaRegistry())
    assert schema["type"] == "integer"


def test_enum_annotation_string_maps_to_integer_enum() -> None:
    schema = objecttype_annotations._schema_for_annotation_string(
        "ua.ServerState", objecttype_registry._SchemaRegistry()
    )
    assert schema["type"] == "integer"
    assert isinstance(schema.get("enum"), list)
    assert schema.get("x-opcua-enumNames")


def test_enum_strings_enrich_structured_datatype_fields_recursively() -> None:
    root_type_id = "nsu=urn:plant;i=100"
    nested_type_id = "nsu=urn:plant;i=101"
    enum_type_id = "nsu=urn:plant;i=102"
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "Status": {"$ref": "#/$defs/StatusValue"},
            "Details": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"Mode": {"type": "string", "enum": ["Normal"]}},
                },
            },
        },
        "$defs": {"StatusValue": {"type": "integer"}},
    }
    metadata = {
        root_type_id: OpcUaDataTypeSchemaMetadata(fields=(("Status", enum_type_id), ("Details", nested_type_id))),
        nested_type_id: OpcUaDataTypeSchemaMetadata(fields=(("Mode", enum_type_id),)),
        enum_type_id: OpcUaDataTypeSchemaMetadata(enum_strings=("NORMAL", "FAILURE")),
    }

    objecttype_schema._apply_data_type_schema_metadata(schema, root_type_id, metadata)

    assert schema["$defs"]["StatusValue"] == {
        "type": "integer",
        "enum": [0, 1],
        "x-opcua-enumStrings": ["NORMAL", "FAILURE"],
    }
    mode_schema = schema["properties"]["Details"]["items"]["properties"]["Mode"]
    assert mode_schema == {
        "type": "integer",
        "enum": [0, 1],
        "x-opcua-enumStrings": ["NORMAL", "FAILURE"],
    }


@pytest.mark.parametrize(
    ("original", "expected"),
    [
        (
            {"type": ["integer", "null"]},
            {"type": ["integer", "null"], "enum": [0, 1, None], "x-opcua-enumStrings": ["NORMAL", "FAILURE"]},
        ),
        (
            {"type": "integer", "enum": [0, 1]},
            {"type": "integer", "enum": [0, 1], "x-opcua-enumStrings": ["NORMAL", "FAILURE"]},
        ),
        (
            {"type": "integer", "enum": [10, 20]},
            {"type": "integer", "enum": [10, 20]},
        ),
    ],
)
def test_enum_metadata_preserves_nullable_and_existing_integer_values(
    original: dict[str, Any], expected: dict[str, Any]
) -> None:
    schema = deepcopy(original)
    objecttype_schema._apply_data_type_schema_metadata(
        schema,
        "nsu=urn:plant;i=102",
        {"nsu=urn:plant;i=102": OpcUaDataTypeSchemaMetadata(enum_strings=("NORMAL", "FAILURE"))},
    )

    assert schema == expected
    validator = Draft202012Validator(schema)
    for value in expected["enum"]:
        assert validator.is_valid(value)
    assert not validator.is_valid(99)


def test_enum_metadata_follows_union_and_recursive_references() -> None:
    root_id = "nsu=urn:plant;i=100"
    enum_id = "nsu=urn:plant;i=101"
    schema: dict[str, Any] = {
        "$ref": "#/$defs/Node",
        "$defs": {
            "Node": {
                "type": "object",
                "properties": {
                    "Next": {"anyOf": [{"type": "null"}, {"$ref": "#/$defs/Node"}]},
                    "State": {"oneOf": [{"type": "null"}, {"type": "integer"}]},
                },
            }
        },
    }
    objecttype_schema._apply_data_type_schema_metadata(
        schema,
        root_id,
        {
            root_id: OpcUaDataTypeSchemaMetadata(fields=(("Next", root_id), ("State", enum_id))),
            enum_id: OpcUaDataTypeSchemaMetadata(enum_strings=("NORMAL", "FAILURE")),
        },
    )

    state = schema["$defs"]["Node"]["properties"]["State"]
    assert state["oneOf"] == [
        {"type": "null"},
        {"type": "integer", "enum": [0, 1], "x-opcua-enumStrings": ["NORMAL", "FAILURE"]},
    ]
    validator = Draft202012Validator(schema)
    assert validator.is_valid({"State": 1, "Next": {"State": None, "Next": None}})
    assert not validator.is_valid({"State": 2})
    assert not validator.is_valid({"Next": {"State": 2}})


def test_structured_datatype_schema_applies_enum_strings_to_declared_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @dataclass(slots=True)
    class _Carrier:
        State: int

    data_type_id = "nsu=urn:plant;i=100"
    enum_type_id = "nsu=urn:plant;i=102"
    monkeypatch.setattr(objecttype_schema, "_resolve_structure_type", lambda _type_id: _Carrier)

    schema = objecttype_schema.build_data_type_schema(
        data_type_id,
        [OpcUaNamespaceInfo(uri="urn:plant", display_name="Plant")],
        data_type_schema_metadata={
            data_type_id: OpcUaDataTypeSchemaMetadata(fields=(("State", enum_type_id),)),
            enum_type_id: OpcUaDataTypeSchemaMetadata(enum_strings=("NORMAL", "FAILURE")),
        },
    )

    assert schema is not None
    assert schema["properties"]["State"] == {
        "type": "integer",
        "enum": [0, 1],
        "x-opcua-enumStrings": ["NORMAL", "FAILURE"],
    }


def test_server_status_datatype_state_schema_maps_to_integer() -> None:
    schema = objecttype_schema.build_data_type_schema(
        "nsu=http://opcfoundation.org/UA/;i=862",
        [OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA")],
    )
    assert isinstance(schema, dict)
    state_schema = schema["properties"]["State"]
    assert state_schema["type"] == "integer"
    assert isinstance(state_schema.get("enum"), list)


@pytest.mark.parametrize(
    ("data_type_id", "field_name"),
    [
        ("nsu=http://opcfoundation.org/UA/;i=853", "ServerState"),
        ("nsu=http://opcfoundation.org/UA/;i=862", "State"),
        ("nsu=http://opcfoundation.org/UA/;i=12079", "AxisScaleType"),
        ("nsu=http://opcfoundation.org/UA/;i=19316", "Status"),
    ],
)
def test_enum_like_fields_in_standard_datatypes_do_not_degrade_to_object(
    data_type_id: str,
    field_name: str,
) -> None:
    schema = objecttype_schema.build_data_type_schema(
        data_type_id,
        [OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA")],
    )
    # These standard datatypes ship with the pinned asyncua build; skipping silently would turn
    # this regression guard into a no-op when the dependency is bumped (L12).
    assert isinstance(schema, dict), f"Datatype schema unavailable in this asyncua build: {data_type_id}"
    properties = schema.get("properties")
    assert isinstance(properties, dict), f"Datatype schema has no properties: {data_type_id}"
    assert field_name in properties, f"Field unavailable in this asyncua build: {data_type_id}.{field_name}"

    field_schema = properties[field_name]
    assert isinstance(field_schema, dict)
    assert field_schema.get("type") == "integer"


def test_guess_generated_dependency_type_prefers_parameter_for_joborderparameters() -> None:
    module = types.ModuleType("asyncua.common.structures777")
    module_any = cast(Any, module)

    @dataclass(slots=True)
    class ISA95JobOrderDataType:
        pass

    @dataclass(slots=True)
    class ISA95ParameterDataType:
        pass

    ISA95JobOrderDataType.__module__ = module.__name__
    ISA95ParameterDataType.__module__ = module.__name__

    module_any.ISA95JobOrderDataType = ISA95JobOrderDataType
    module_any.ISA95ParameterDataType = ISA95ParameterDataType
    sys.modules[module.__name__] = module
    try:
        guessed = objecttype_annotations._guess_generated_dependency_type("JobOrderParameters", ISA95JobOrderDataType)
        assert guessed is ISA95ParameterDataType
    finally:
        sys.modules.pop(module.__name__, None)


def test_guess_generated_dependency_type_prefers_workmaster_for_workmasterid() -> None:
    module = types.ModuleType("asyncua.common.structures778")
    module_any = cast(Any, module)

    @dataclass(slots=True)
    class ISA95WorkMasterDataType:
        pass

    @dataclass(slots=True)
    class ISA95ParameterDataType:
        pass

    ISA95WorkMasterDataType.__module__ = module.__name__
    ISA95ParameterDataType.__module__ = module.__name__

    module_any.ISA95WorkMasterDataType = ISA95WorkMasterDataType
    module_any.ISA95ParameterDataType = ISA95ParameterDataType
    sys.modules[module.__name__] = module
    try:
        guessed = objecttype_annotations._guess_generated_dependency_type("WorkMasterID", ISA95WorkMasterDataType)
        assert guessed is ISA95WorkMasterDataType
    finally:
        sys.modules.pop(module.__name__, None)


def test_guess_generated_dependency_type_prefers_personnel_for_personnelrequirements() -> None:
    module = types.ModuleType("asyncua.common.structures779")
    module_any = cast(Any, module)

    @dataclass(slots=True)
    class ISA95PersonnelDataType:
        pass

    @dataclass(slots=True)
    class ISA95ParameterDataType:
        pass

    ISA95PersonnelDataType.__module__ = module.__name__
    ISA95ParameterDataType.__module__ = module.__name__

    module_any.ISA95PersonnelDataType = ISA95PersonnelDataType
    module_any.ISA95ParameterDataType = ISA95ParameterDataType
    sys.modules[module.__name__] = module
    try:
        guessed = objecttype_annotations._guess_generated_dependency_type(
            "PersonnelRequirements", ISA95PersonnelDataType
        )
        assert guessed is ISA95PersonnelDataType
    finally:
        sys.modules.pop(module.__name__, None)


def test_build_data_type_schema_resolves_expanded_node_id_via_namespace_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    @dataclass(slots=True)
    class _StandardStruct:
        Name: ua.String | None = None

    monkeypatch.setattr(ua, "extension_objects_by_datatype", {"ns=0;i=96": _StandardStruct})
    schema = objecttype_schema.build_data_type_schema(
        "nsu=http://opcfoundation.org/UA/;i=96",
        [OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA")],
    )

    assert isinstance(schema, dict)
    assert schema["type"] == "object"
    assert schema["title"] == "RolePermissionType"
    assert schema["x-opcua-structureDataType"] == "nsu=http://opcfoundation.org/UA/;i=96"


def test_nodeid_datatype_schema_uses_discriminated_identifier_branches() -> None:
    schema = objecttype_schema.build_data_type_schema(
        "nsu=http://opcfoundation.org/UA/;i=17",
        [OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA")],
    )

    assert isinstance(schema, dict)
    assert schema.get("title") == "NodeId"
    assert isinstance(schema.get("oneOf"), list)

    branches = schema["oneOf"]
    branch_by_const = {
        branch["properties"]["NodeIdType"]["const"]: branch
        for branch in branches
        if isinstance(branch, dict)
        and isinstance(branch.get("properties"), dict)
        and isinstance(branch["properties"].get("NodeIdType"), dict)
        and "const" in branch["properties"]["NodeIdType"]
    }

    assert branch_by_const[2]["properties"]["Identifier"]["type"] == "integer"
    assert branch_by_const[3]["properties"]["Identifier"]["type"] == "string"
    assert branch_by_const[4]["properties"]["Identifier"]["type"] == "string"
    assert branch_by_const[4]["properties"]["Identifier"]["format"] == "uuid"
    assert branch_by_const[5]["properties"]["Identifier"]["type"] == "string"
    assert branch_by_const[5]["properties"]["Identifier"]["contentEncoding"] == "base64"


def test_nodeid_annotation_schema_keeps_nodeidtype_identifier_dependency() -> None:
    registry = objecttype_registry._SchemaRegistry()
    ref = objecttype_annotations._schema_for_annotation_string("ua.NodeId", registry)
    assert ref == {"$ref": "#/$defs/NodeId"}

    nodeid_def = registry.defs["NodeId"]
    assert isinstance(nodeid_def.get("oneOf"), list)

    branches = nodeid_def["oneOf"]
    branch_by_const = {
        branch["properties"]["NodeIdType"]["const"]: branch
        for branch in branches
        if isinstance(branch, dict)
        and isinstance(branch.get("properties"), dict)
        and isinstance(branch["properties"].get("NodeIdType"), dict)
        and "const" in branch["properties"]["NodeIdType"]
    }
    assert branch_by_const[3]["properties"]["Identifier"] == {"type": "string"}
    assert branch_by_const[4]["properties"]["Identifier"]["format"] == "uuid"
    assert branch_by_const[5]["properties"]["Identifier"]["contentEncoding"] == "base64"


def test_nodeid_annotation_and_datatype_use_single_canonical_definition() -> None:
    registry = objecttype_registry._SchemaRegistry()

    annotation_ref = objecttype_annotations._schema_for_annotation_string("ua.NodeId", registry)
    datatype_ref = objecttype_schema._schema_from_data_type(
        "nsu=http://opcfoundation.org/UA/;i=17",
        [OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA")],
        registry,
    )

    assert annotation_ref == {"$ref": "#/$defs/NodeId"}
    assert datatype_ref == {"$ref": "#/$defs/NodeId"}
    assert "NodeId" in registry.defs
    assert "NodeId_2" not in registry.defs


def test_nodeid_structure_value_and_annotation_share_single_canonical_definition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class NodeId:
        __annotations__ = {
            "Identifier": int,
            "NamespaceIndex": int,
            "NodeIdType": int,
        }

        def __init__(self) -> None:
            self.Identifier = 42
            self.NamespaceIndex = 2
            self.NodeIdType = 2

    monkeypatch.setattr(ua, "NodeId", NodeId)

    registry = objecttype_registry._SchemaRegistry()
    value_ref = objecttype_schema._reference_or_register_structure(
        "py-structure:test.nodeid",
        NodeId(),
        registry,
        {},
    )
    annotation_ref = objecttype_annotations._schema_for_annotation_string("ua.NodeId", registry)

    assert value_ref == {"$ref": "#/$defs/NodeId"}
    assert annotation_ref == {"$ref": "#/$defs/NodeId"}
    assert "NodeId_2" not in registry.defs
    assert isinstance(registry.defs["NodeId"].get("oneOf"), list)


def test_dedupe_defs_rewrites_local_refs_to_first_definition() -> None:
    schema: dict[str, Any] = {
        "$defs": {
            "Alpha": {
                "type": "object",
                "properties": {
                    "v": {"type": "integer"},
                },
            },
            "Alpha_2": {
                "type": "object",
                "properties": {
                    "v": {"type": "integer"},
                },
            },
            "Wrapper": {
                "type": "object",
                "properties": {
                    "nested": {"$ref": "#/$defs/Alpha_2"},
                },
            },
        },
        "allOf": [{"$ref": "#/$defs/Alpha_2"}],
    }

    objecttype_registry._dedupe_defs_and_rewrite_local_refs(schema)

    assert set(schema["$defs"].keys()) == {"Alpha", "Wrapper"}
    assert schema["allOf"][0]["$ref"] == "#/$defs/Alpha"
    assert schema["$defs"]["Wrapper"]["properties"]["nested"]["$ref"] == "#/$defs/Alpha"


def _namespace_infos() -> list[OpcUaNamespaceInfo]:
    return [
        OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
        OpcUaNamespaceInfo(uri="urn:namespace-a", display_name="NamespaceA"),
        OpcUaNamespaceInfo(uri="urn:namespace-b", display_name="NamespaceB"),
    ]


def test_same_browse_name_ancestors_keep_separate_definitions() -> None:
    """Ancestors sharing a BrowseName must not share one ``$defs`` entry (M12).

    Two ObjectTypes in different namespaces can have the same BrowseName, and one is commonly a
    subtype of the other. Keying an unresolved ancestor by BrowseName alone made ``set_definition``
    overwrite the ancestor's schema, so both ``allOf`` entries pointed at the descendant's schema and
    write validation checked the wrong required fields.
    """
    base = OpcUaObjectTypeInfo(
        node_id="ns=3;i=1000",
        parent_node_id="ns=2;i=1000",
        browse_name="SharedBase",
        display_name="SharedBase (namespace B)",
        properties={"Beta": "ns=0;i=6"},
        members=[
            OpcUaObjectTypeMemberInfo(
                node_id="ns=3;i=2001",
                browse_name="Beta",
                display_name="Beta",
                description=None,
                node_class="Variable",
                data_type="ns=0;i=6",
                modelling_rule="Mandatory",
                value=None,
            )
        ],
    )
    parent = OpcUaObjectTypeInfo(
        node_id="ns=2;i=1000",
        parent_node_id=None,
        browse_name="SharedBase",
        display_name="SharedBase (namespace A)",
        properties={"Alpha": "ns=0;i=6"},
        members=[
            OpcUaObjectTypeMemberInfo(
                node_id="ns=2;i=2001",
                browse_name="Alpha",
                display_name="Alpha",
                description=None,
                node_class="Variable",
                data_type="ns=0;i=6",
                modelling_rule="Mandatory",
                value=None,
            )
        ],
    )
    derived = OpcUaObjectTypeInfo(
        node_id="ns=2;i=3000",
        parent_node_id="ns=3;i=1000",
        browse_name="DerivedType",
        display_name="DerivedType",
        properties={"Gamma": "ns=0;i=6"},
        members=[
            OpcUaObjectTypeMemberInfo(
                node_id="ns=2;i=3001",
                browse_name="Gamma",
                display_name="Gamma",
                description=None,
                node_class="Variable",
                data_type="ns=0;i=6",
                modelling_rule="Mandatory",
                value=None,
            )
        ],
    )

    schema = build_object_type_schema(
        derived,
        {base.node_id: base, parent.node_id: parent, derived.node_id: derived},
        {derived.node_id: "derived-type"},
        _namespace_infos(),
    )

    definition_names = list(schema["$defs"])
    assert len(definition_names) == 3, definition_names
    ref_names = [entry["$ref"].split("#/$defs/", 1)[1] for entry in schema["allOf"]]
    assert len(set(ref_names)) == 3, ref_names

    # Both ancestors contribute their mandatory fields.
    assert schema["required"] == ["Alpha", "Beta", "Gamma"]
    validator = Draft202012Validator(schema)
    assert not validator.is_valid({"Alpha": 1, "Gamma": 1})
    assert not validator.is_valid({"Beta": 1, "Gamma": 1})
    assert validator.is_valid({"Alpha": 1, "Beta": 1, "Gamma": 1})


@pytest.mark.parametrize("value_rank", [-2, -3])
def test_one_or_more_dimension_value_rank_is_modelled_as_array(value_rank: int) -> None:
    """ValueRank -2 (OneOrMoreDimensions) and -3 (ScalarOrOneDimension) allow array values."""
    member = OpcUaObjectTypeMemberInfo(
        node_id="ns=2;i=2000",
        browse_name="Values",
        display_name="Values",
        description=None,
        node_class="Variable",
        data_type="ns=0;i=6",
        modelling_rule="Optional",
        value=None,
        value_rank=value_rank,
    )
    item = OpcUaObjectTypeInfo(
        node_id="ns=2;i=1000",
        parent_node_id=None,
        browse_name="DimensionedType",
        display_name="DimensionedType",
        properties={"Values": "ns=0;i=6"},
        members=[member],
    )
    schema = build_object_type_schema(
        item,
        {item.node_id: item},
        {item.node_id: "dimensioned-type"},
        _namespace_infos(),
    )

    prop = schema["properties"]["Values"]
    assert prop["type"] == "array"
    assert prop["items"] == {"type": "integer"}
    assert prop["x-opcua-valueRank"] == value_rank
    validator = Draft202012Validator(schema)
    assert validator.is_valid({"Values": [1, 2]})


def test_object_member_keeps_resolved_datatype_schema_and_array_shape() -> None:
    """A NodeClass ``Object`` member must not discard its DataType schema or its ValueRank shape."""
    members = [
        OpcUaObjectTypeMemberInfo(
            node_id="ns=2;i=2000",
            browse_name="ScalarObject",
            display_name="ScalarObject",
            description=None,
            node_class="Object",
            data_type="ns=2;i=3001",
            modelling_rule="Optional",
            value=None,
            value_rank=-1,
        ),
        OpcUaObjectTypeMemberInfo(
            node_id="ns=2;i=2001",
            browse_name="ObjectList",
            display_name="ObjectList",
            description=None,
            node_class="Object",
            data_type="ns=2;i=3001",
            modelling_rule="Optional",
            value=None,
            value_rank=-2,
        ),
    ]
    item = OpcUaObjectTypeInfo(
        node_id="ns=2;i=1000",
        parent_node_id=None,
        browse_name="ObjectMemberType",
        display_name="ObjectMemberType",
        properties={member.browse_name: member.data_type for member in members},
        members=members,
    )
    schema = build_object_type_schema(
        item,
        {item.node_id: item},
        {item.node_id: "object-member-type"},
        _namespace_infos(),
        resolved_data_type_schemas={"nsu=urn:namespace-b;i=3001": {"type": "integer", "minimum": 0}},
    )

    assert schema["properties"]["ScalarObject"]["type"] == "integer"
    assert schema["properties"]["ScalarObject"]["minimum"] == 0
    assert schema["properties"]["ObjectList"]["type"] == "array"
    assert schema["properties"]["ObjectList"]["items"] == {"type": "integer", "minimum": 0}
    validator = Draft202012Validator(schema)
    assert validator.is_valid({"ScalarObject": 7, "ObjectList": [0, 1]})
    assert not validator.is_valid({"ScalarObject": -1})
    assert not validator.is_valid({"ObjectList": [7, "text"]})


@pytest.mark.parametrize(
    ("annotation", "expected"),
    [
        # ``X | Y`` yields ``types.UnionType``; ``typing.Union[...]`` yields ``typing.Union`` - both
        # appear in annotations coming from asyncua dataclasses and pydantic models.
        (int | str, {"anyOf": [{"type": "integer"}, {"type": "string"}]}),
        (typing.Union[int, str], {"anyOf": [{"type": "integer"}, {"type": "string"}]}),  # noqa: UP007
        (int | None, {"type": ["integer", "null"]}),
        (
            int | str | None,
            {"anyOf": [{"type": "integer"}, {"type": "string"}, {"type": "null"}]},
        ),
        (type(None), {"type": "null"}),
        (
            list[int | str],
            {"type": "array", "items": {"anyOf": [{"type": "integer"}, {"type": "string"}]}},
        ),
    ],
)
def test_annotation_unions_keep_all_members(annotation: Any, expected: dict[str, Any]) -> None:
    """``Union[int, str]`` must stay a union instead of collapsing to the string fallback."""
    registry = objecttype_registry._SchemaRegistry()
    assert objecttype_annotations._schema_for_annotation(annotation, registry) == expected
