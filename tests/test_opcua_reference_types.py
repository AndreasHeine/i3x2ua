from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from asyncua import ua
from asyncua.ua.attribute_ids import AttributeIds
from asyncua.ua.object_ids import ObjectIds

from i3x_server.domain.ports.opcua import OpcUaNamespaceInfo, OpcUaOperationalLimits, OpcUaReferenceTypeInfo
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


@pytest.mark.asyncio
async def test_load_reference_types_uses_fresh_cache_without_browsing(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _ReferenceTypeClient()
    client.endpoint = "opc.tcp://localhost:4840"  # type: ignore[attr-defined]
    cached = [
        OpcUaReferenceTypeInfo(
            node_id="i=35",
            browse_name="Organizes",
            display_name="Organizes",
            namespace_uri="http://opcfoundation.org/UA/",
            inverse_name="OrganizedBy",
            is_abstract=False,
        )
    ]
    client.reference_type_cache = (123.0, cached)
    monkeypatch.setattr(client, "is_metadata_cache_entry_fresh", lambda cached_at: cached_at == 123.0)

    assert await reference_types.load_reference_types(cast(Any, client)) is cached


@pytest.mark.asyncio
async def test_load_reference_types_skips_invalid_browse_results_and_incomplete_attributes() -> None:
    class FilteredClient(_ReferenceTypeClient):
        def __init__(self) -> None:
            super().__init__()
            malformed_name = self._description("ns=2;i=100", "Ignored")
            malformed_name.BrowseName = None
            self.nodes["ns=2;i=101"] = _Node("ns=2;i=101")
            non_reference = self._description("ns=0;i=35", "NotAReferenceType")
            non_reference.NodeClass = ua.NodeClass.Object
            already_seen = self._description("i=91", "VisitedRoot")
            valid_name = self._description("ns=2;i=101", "ValidButIncomplete")
            self.children = {"i=91": [non_reference, malformed_name, already_seen, valid_name]}

        async def read_attribute_pairs(
            self,
            node_attributes: list[tuple[_Node, AttributeIds]],
            *,
            batch_size: int,
        ) -> list[Any]:
            del node_attributes, batch_size
            return [ua.LocalizedText(Text="unused")]

    client = FilteredClient()

    assert await reference_types.load_reference_types(cast(Any, client)) == []


@pytest.mark.asyncio
async def test_load_reference_types_falls_back_for_display_name_and_normalizes_attributes() -> None:
    class AttributeClient(_ReferenceTypeClient):
        def __init__(self) -> None:
            super().__init__()
            description = self._description("ns=2;i=100", "CustomSignal")
            description.DisplayName = ua.LocalizedText(Text="")
            self.children = {"i=91": [description]}
            self.attributes[("ns=2;i=100", AttributeIds.InverseName)] = "SignalOf"
            self.attributes[("ns=2;i=100", AttributeIds.IsAbstract)] = "not-a-boolean"

    types = await reference_types.load_reference_types(cast(Any, AttributeClient()))

    assert len(types) == 1
    assert types[0].display_name == "CustomSignal"
    assert types[0].inverse_name == "SignalOf"
    assert types[0].is_abstract is None


@pytest.mark.asyncio
async def test_load_reference_types_enforces_catalog_limit_and_avoids_stale_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _ReferenceTypeClient()
    monkeypatch.setattr(reference_types, "get_settings", lambda: SimpleNamespace(opcua_browse_tree_max_nodes=0))
    with pytest.raises(ValueError, match="ReferenceTypes exceed the 0-node limit"):
        await reference_types.load_reference_types(cast(Any, client))

    monkeypatch.setattr(reference_types, "get_settings", lambda: SimpleNamespace(opcua_browse_tree_max_nodes=100))

    class MutatingClient(_ReferenceTypeClient):
        async def browse_references_descriptions(self, *args: Any, **kwargs: Any) -> list[tuple[_Node, list[Any]]]:
            result = await super().browse_references_descriptions(*args, **kwargs)
            self.model_metadata_generation += 1
            return result

    mutating_client = MutatingClient()
    await reference_types.load_reference_types(cast(Any, mutating_client))
    assert mutating_client.reference_type_cache is None


@pytest.mark.asyncio
async def test_load_reference_types_rebuilds_stale_cache() -> None:
    client = _ReferenceTypeClient()
    cached = [
        OpcUaReferenceTypeInfo(
            node_id="i=999",
            browse_name="Stale",
            display_name="Stale",
            namespace_uri="urn:stale",
            inverse_name=None,
            is_abstract=None,
        )
    ]
    client.reference_type_cache = (123.0, cached)

    result = await reference_types.load_reference_types(cast(Any, client))

    assert result is not cached
    assert {item.browse_name for item in result} == {
        "References",
        "NonHierarchicalReferences",
        "HierarchicalReferences",
        "CustomSignal",
        "Organizes",
    }
