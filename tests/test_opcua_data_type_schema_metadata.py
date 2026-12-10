from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from asyncua import ua
from asyncua.ua.attribute_ids import AttributeIds
from asyncua.ua.object_ids import ObjectIds

from i3x_server.domain.ports.opcua import OpcUaDataTypeSchemaMetadata
from i3x_server.infrastructure.opcua import object_types


class _MetadataClient:
    endpoint = "opc.tcp://test"

    def __init__(self) -> None:
        definition = ua.StructureDefinition()
        definition.Fields = [ua.StructureField(Name="State", DataType=ua.NodeId(ua.Int32(102), ua.Int16(2)))]
        self.definitions: dict[str, Any] = {"ns=2;i=100": definition}
        self.enum_property_id = "ns=2;i=201"
        self.enum_type_id = "ns=2;i=102"

    async def get_operational_limits(self) -> Any:
        return SimpleNamespace(max_nodes_per_read=32, max_nodes_per_browse=32)

    def raw_node(self, node_id: str) -> Any:
        return SimpleNamespace(nodeid=ua.NodeId.from_string(node_id))

    async def read_attribute_batch_limited(self, nodes: list[Any], attribute: Any) -> list[Any]:
        assert attribute == AttributeIds.DataTypeDefinition
        return [self.definitions.get(node.nodeid.to_string()) for node in nodes]

    def extract_attribute_value(self, value: Any) -> Any:
        return value

    async def browse_references_descriptions(
        self,
        nodes: list[Any],
        max_nodes_per_browse: int,
        reference_type_id: int,
        *,
        include_subtypes: bool,
    ) -> list[tuple[Any, list[Any]]]:
        assert reference_type_id == ObjectIds.HasProperty
        assert include_subtypes is False
        results: list[tuple[Any, list[Any]]] = []
        for node in nodes:
            refs: list[Any] = []
            if node.nodeid.to_string() == self.enum_type_id:
                refs.extend(
                    [
                        SimpleNamespace(
                            BrowseName=ua.QualifiedName("EnumStrings", 2),
                            NodeId=ua.ExpandedNodeId(ua.Int32(202), ua.Int16(2)),
                        ),
                        SimpleNamespace(
                            BrowseName=ua.QualifiedName("EnumStrings", 0),
                            NodeId=ua.ExpandedNodeId(ua.Int32(201), ua.Int16(2)),
                        ),
                    ]
                )
            results.append((node, refs))
        return results

    async def read_values(self, node_ids: list[str]) -> list[Any]:
        assert node_ids == [self.enum_property_id]
        return [[ua.LocalizedText("NORMAL"), ua.LocalizedText("FAILURE")]]


@pytest.mark.asyncio
async def test_resolve_data_type_schema_metadata_finds_nested_enum_strings() -> None:
    result = await object_types.resolve_data_type_schema_metadata(
        _MetadataClient(),  # type: ignore[arg-type]
        ["ns=2;i=100"],
    )

    assert result == {
        "ns=2;i=100": OpcUaDataTypeSchemaMetadata(fields=(("State", "ns=2;i=102"),)),
        "ns=2;i=102": OpcUaDataTypeSchemaMetadata(enum_strings=("NORMAL", "FAILURE")),
    }


@pytest.mark.asyncio
async def test_resolve_data_type_schema_metadata_ignores_unreadable_enum_strings() -> None:
    class ReadFailureClient(_MetadataClient):
        async def read_values(self, node_ids: list[str]) -> list[Any]:
            del node_ids
            raise RuntimeError("EnumStrings access denied")

    result = await object_types.resolve_data_type_schema_metadata(
        ReadFailureClient(),  # type: ignore[arg-type]
        ["ns=2;i=100"],
    )

    assert result == {"ns=2;i=100": OpcUaDataTypeSchemaMetadata(fields=(("State", "ns=2;i=102"),))}
