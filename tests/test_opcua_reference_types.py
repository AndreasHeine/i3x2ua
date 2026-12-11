from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from asyncua import ua
from asyncua.ua.attribute_ids import AttributeIds
from asyncua.ua.object_ids import ObjectIds

from i3x_server.domain.ports.opcua import OpcUaNamespaceInfo, OpcUaOperationalLimits
from i3x_server.infrastructure.opcua import reference_types


class _NodeId:
    def __init__(self, value: str) -> None:
        self.value = value

    def to_string(self) -> str:
        return self.value


class _Node:
    def __init__(self, node_id: str) -> None:
        self.nodeid = _NodeId(node_id)


class _ReferenceTypeClient:
    def __init__(self) -> None:
        self.root = _Node("i=91")
        self.nodes = {
            "ns=0;i=31": _Node("ns=0;i=31"),
            "ns=0;i=32": _Node("ns=0;i=32"),
            "ns=0;i=33": _Node("ns=0;i=33"),
            "ns=2;i=100": _Node("ns=2;i=100"),
            "ns=0;i=35": _Node("ns=0;i=35"),
        }
        self.raw_client = SimpleNamespace(nodes=SimpleNamespace(reference_types=self.root))
        self.children = {
            "i=91": [
                self._description("ns=0;i=31", "References"),
            ],
            "ns=0;i=31": [
                self._description("ns=0;i=32", "NonHierarchicalReferences"),
                self._description("ns=0;i=33", "HierarchicalReferences"),
            ],
            "ns=0;i=32": [
                self._description(
                    "ns=2;i=100",
                    "CustomSignal",
                ),
            ],
            "ns=0;i=33": [self._description("ns=0;i=35", "Organizes")],
        }
        self.attributes: dict[tuple[str, AttributeIds], Any] = {}
        self.model_metadata_generation = 0
        self.reference_type_cache: Any = None
        self.operational_limits = OpcUaOperationalLimits(max_nodes_per_browse=2, max_nodes_per_read=8)
        self.attributes[("ns=0;i=31", AttributeIds.InverseName)] = ua.LocalizedText(Text="References")
        self.attributes[("ns=0;i=31", AttributeIds.IsAbstract)] = True
        self.attributes[("ns=0;i=32", AttributeIds.InverseName)] = ua.LocalizedText(Text="NonHierarchicalReferences")
        self.attributes[("ns=0;i=32", AttributeIds.IsAbstract)] = True
        self.attributes[("ns=0;i=33", AttributeIds.InverseName)] = ua.LocalizedText(Text="HierarchicalReferences")
        self.attributes[("ns=0;i=33", AttributeIds.IsAbstract)] = True
        self.attributes[("ns=2;i=100", AttributeIds.InverseName)] = ua.LocalizedText(Text="SignalOf")
        self.attributes[("ns=2;i=100", AttributeIds.IsAbstract)] = False
        self.attributes[("ns=0;i=35", AttributeIds.InverseName)] = ua.LocalizedText(Text="OrganizedBy")
        self.attributes[("ns=0;i=35", AttributeIds.IsAbstract)] = False

    @staticmethod
    def _description(node_id: str, name: str) -> Any:
        return SimpleNamespace(
            NodeId=_NodeId(node_id),
            NodeClass=ua.NodeClass.ReferenceType,
            BrowseName=ua.QualifiedName(Name=name, NamespaceIndex=2 if node_id.startswith("ns=2;") else 0),
            DisplayName=ua.LocalizedText(name),
        )

    async def get_operational_limits(self) -> OpcUaOperationalLimits:
        return self.operational_limits

    async def get_namespace_infos(self) -> list[OpcUaNamespaceInfo]:
        return [
            OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
            OpcUaNamespaceInfo(uri="urn:unused", display_name="Unused"),
            OpcUaNamespaceInfo(uri="urn:reference-types", display_name="Reference Types"),
        ]

    def raw_node(self, node_id: str) -> _Node:
        return self.nodes[node_id]

    async def browse_references_descriptions(
        self,
        nodes: list[_Node],
        *,
        max_nodes_per_browse: int,
        reference_type_id: int,
        browse_direction: ua.BrowseDirection,
        include_subtypes: bool,
    ) -> list[tuple[_Node, list[Any]]]:
        assert max_nodes_per_browse == 2
        assert reference_type_id == ObjectIds.HasSubtype
        assert browse_direction == ua.BrowseDirection.Forward
        assert include_subtypes is False
        return [(node, self.children.get(node.nodeid.to_string(), [])) for node in nodes]

    async def read_attribute_pairs(
        self,
        node_attributes: list[tuple[_Node, AttributeIds]],
        *,
        batch_size: int,
    ) -> list[Any]:
        assert batch_size == 8
        return [self.attributes.get((node.nodeid.to_string(), attribute)) for node, attribute in node_attributes]

    @staticmethod
    def extract_attribute_value(value: Any) -> Any:
        return value

    @staticmethod
    def is_metadata_cache_entry_fresh(cached_at: float) -> bool:
        del cached_at
        return False


@pytest.mark.asyncio
async def test_load_reference_types_discovers_catalog_metadata_and_supertype_lineage() -> None:
    client = _ReferenceTypeClient()

    types = await reference_types.load_reference_types(cast(Any, client))

    by_name = {item.browse_name: item for item in types}
    assert set(by_name) == {
        "References",
        "NonHierarchicalReferences",
        "HierarchicalReferences",
        "CustomSignal",
        "Organizes",
    }
    assert by_name["CustomSignal"].namespace_uri == "urn:reference-types"
    assert by_name["CustomSignal"].expanded_node_id == "nsu=urn:reference-types;i=100"
    assert by_name["CustomSignal"].display_name == "CustomSignal"
    assert by_name["CustomSignal"].inverse_name == "SignalOf"
    assert by_name["CustomSignal"].is_abstract is False
    assert by_name["CustomSignal"].supertype_browse_names == ("NonHierarchicalReferences", "References")
    assert by_name["Organizes"].supertype_browse_names == ("HierarchicalReferences", "References")
