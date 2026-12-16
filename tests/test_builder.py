from __future__ import annotations

from typing import cast

import pytest

from i3x_server.application.services.model_query import ModelQueryService
from i3x_server.domain.ports.opcua import OpcUaNamespaceInfo, OpcUaReferenceTypeInfo, OpcUaTypeDefinitionInfo
from i3x_server.infrastructure.opcua.client import OpcUaClientProtocol, OpcUaNodeInfo, OpcUaReferenceInfo
from i3x_server.model.builder import ModelBuilder
from i3x_server.model.mapper import infer_kind, map_type, stable_i3x_id
from i3x_server.model.revision import model_revision
from i3x_server.schemas.state import BuildResult
from tests.conftest import CountingNodeMap


class FakeOpcuaForBuilder:
    async def browse_tree(self) -> list[OpcUaNodeInfo]:
        return [
            OpcUaNodeInfo(
                node_id="ns=2;s=Machine",
                parent_node_id=None,
                browse_name="Machine",
                display_name="Machine",
                node_class="Object",
                data_type=None,
                type_definition_id="ns=1;i=1001",
                event_notifier=False,
            ),
            OpcUaNodeInfo(
                node_id="ns=2;s=Temperature",
                parent_node_id="ns=2;s=Machine",
                browse_name="Temperature",
                display_name="Temperature",
                node_class="Variable",
                data_type="ns=1;i=11",
                type_definition_id=None,
                event_notifier=False,
            ),
            OpcUaNodeInfo(
                node_id="ns=2;s=Reset",
                parent_node_id="ns=2;s=Machine",
                browse_name="Reset",
                display_name="Reset",
                node_class="Method",
                data_type=None,
                type_definition_id=None,
                event_notifier=False,
            ),
        ]


@pytest.mark.asyncio
async def test_model_builder_shares_validated_relationship_containers() -> None:
    for client in (FakeOpcuaForBuilder(), FakeOpcuaWithOutgoingReferences(), FakeOpcuaWithGraphReference()):
        model = await ModelBuilder(cast(OpcUaClientProtocol, client)).build()
        for node in model.nodes_by_id.values():
            assert not hasattr(node, "relationships")

    isolated = await ModelBuilder(cast(OpcUaClientProtocol, FakeOpcuaWithNamespaceInfo("i=85", []))).build()
    node = next(iter(isolated.nodes_by_id.values()))
    assert not hasattr(node, "relationships")


def _graph_relationship_id(model: BuildResult, member_name: str, namespace_uri: str) -> str:
    matches = [
        relationship_id
        for relationship_id, browse_name in model.graph_relationship_browse_name_by_id.items()
        if browse_name == member_name
        and model.graph_relationship_namespace_by_id.get(relationship_id) == namespace_uri
        and relationship_id in model.graph_relationship_names
    ]
    assert len(matches) == 1, (member_name, namespace_uri, matches)
    return matches[0]


@pytest.mark.asyncio
async def test_model_builder_shares_validated_child_lists() -> None:
    for client in (FakeOpcuaForBuilder(), FakeOpcuaWithOutgoingReferences(), FakeOpcuaWithGraphReference()):
        model = await ModelBuilder(cast(OpcUaClientProtocol, client)).build()
        assert model.children_by_id.keys() == model.nodes_by_id.keys()
        for node_id, node in model.nodes_by_id.items():
            assert model.children_by_id[node_id] == node.children
            assert model.hierarchy_children_by_id[node_id] is not node.children
            assert model.composition_children_by_id[node_id] is not node.children

    isolated = await ModelBuilder(cast(OpcUaClientProtocol, FakeOpcuaWithNamespaceInfo("i=85", []))).build()
    node = next(iter(isolated.nodes_by_id.values()))
    assert node.children == []
    assert isolated.children_by_id[node.id] is node.children


@pytest.mark.asyncio
async def test_model_builder_shares_applied_profile_lists() -> None:
    model = await ModelBuilder(cast(OpcUaClientProtocol, FakeOpcuaForBuilder())).build()
    for node_id, node in model.nodes_by_id.items():
        assert node.metadata["appliedProfileIds"] == ["generic"]
        assert model.applied_profile_ids_by_id[node_id] is node.metadata["appliedProfileIds"]

    profile_lists = list(model.applied_profile_ids_by_id.values())
    assert len({id(profile_ids) for profile_ids in profile_lists}) == len(profile_lists)


@pytest.mark.asyncio
async def test_model_builder_maps_opcua_description_to_metadata() -> None:
    class FakeOpcuaWithDescription:
        async def browse_tree(self) -> list[OpcUaNodeInfo]:
            return [
                OpcUaNodeInfo(
                    node_id="ns=2;s=Machine",
                    parent_node_id=None,
                    browse_name="Machine",
                    display_name="Machine",
                    node_class="Object",
                    data_type=None,
                    description="Machine description",
                )
            ]

    model = await ModelBuilder(cast(OpcUaClientProtocol, FakeOpcuaWithDescription())).build()

    node = next(iter(model.nodes_by_id.values()))
    assert node.metadata["description"] == "Machine description"


@pytest.mark.asyncio
async def test_model_builder_preserves_qualified_browse_name() -> None:
    class FakeOpcuaWithQualifiedBrowseName:
        def __init__(self, browse_namespace_uri: str = "urn:browse-names") -> None:
            self.browse_namespace_uri = browse_namespace_uri

        async def browse_tree(self) -> list[OpcUaNodeInfo]:
            return [
                OpcUaNodeInfo(
                    node_id="ns=2;s=Machine",
                    parent_node_id=None,
                    browse_name="MachineBrowse",
                    display_name="Machine",
                    node_class="Object",
                    data_type=None,
                    type_definition_id="ns=2;i=100",
                    browse_name_namespace_index=3,
                )
            ]

        async def get_namespace_infos(self) -> list[OpcUaNamespaceInfo]:
            return [
                OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="OPC UA"),
                OpcUaNamespaceInfo(uri="urn:instances", display_name="Instances"),
                OpcUaNamespaceInfo(uri="urn:types", display_name="Types"),
                OpcUaNamespaceInfo(uri=self.browse_namespace_uri, display_name="Browse Names"),
            ]

    model = await ModelBuilder(cast(OpcUaClientProtocol, FakeOpcuaWithQualifiedBrowseName())).build()
    node = next(iter(model.nodes_by_id.values()))
    assert node.name == "Machine"
    assert model.browse_name_by_id[node.id] == "MachineBrowse"
    assert model.browse_name_namespace_uri_by_id[node.id] == "urn:browse-names"
    assert model.expanded_type_definition_id_by_id[node.id] == "nsu=urn:types;i=100"

    previous_revision = model.revision
    remapped_model = await ModelBuilder(
        cast(OpcUaClientProtocol, FakeOpcuaWithQualifiedBrowseName("urn:updated-browse-names"))
    ).build()
    remapped_id = next(iter(remapped_model.nodes_by_id))
    assert remapped_model.browse_name_namespace_uri_by_id[remapped_id] == "urn:updated-browse-names"
    assert model_revision(remapped_model) != previous_revision


@pytest.mark.asyncio
async def test_model_builder_maps_variable_access_levels_and_writability() -> None:
    class FakeOpcuaWithAccessLevels:
        async def browse_tree(self) -> list[OpcUaNodeInfo]:
            return [
                OpcUaNodeInfo(
                    node_id="ns=2;s=Temperature",
                    parent_node_id=None,
                    browse_name="Temperature",
                    display_name="Temperature",
                    node_class="Variable",
                    data_type="Double",
                    access_level=3,
                    user_access_level=2,
                )
            ]

    model = await ModelBuilder(cast(OpcUaClientProtocol, FakeOpcuaWithAccessLevels())).build()

    node = next(iter(model.nodes_by_id.values()))
    assert node.metadata["accessLevel"] == 3
    assert node.metadata["userAccessLevel"] == 2
    assert node.metadata["writable"] is True


@pytest.mark.asyncio
async def test_model_builder_indexes_node_id_and_expanded_node_id() -> None:
    namespace_infos = [
        OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="OPC UA"),
        OpcUaNamespaceInfo(uri="urn:vendor:types", display_name="Types"),
        OpcUaNamespaceInfo(uri="urn:vendor:plant", display_name="Plant"),
    ]
    model = await ModelBuilder(
        cast(
            OpcUaClientProtocol,
            FakeOpcuaWithNamespaceInfo("ns=2;i=1001", namespace_infos),
        )
    ).build()

    node = next(iter(model.nodes_by_id.values()))
    expanded_node_id = "nsu=urn:vendor:plant;i=1001"
    assert node.metadata["uaNodeId"] == "ns=2;i=1001"
    assert node.metadata["expandedNodeId"] == expanded_node_id
    assert model.element_id_by_node_id["ns=2;i=1001"] == node.id
    assert model.element_id_by_expanded_node_id[expanded_node_id] == node.id
    assert model.namespace_uri_by_index[2] == "urn:vendor:plant"


@pytest.mark.asyncio
async def test_model_builder_indexes_every_element_id_spelling() -> None:
    """The build indexes name, type, source node id, and the case-folded source node id."""
    model = await ModelBuilder(cast(OpcUaClientProtocol, FakeOpcuaForBuilder())).build()

    temperature_id = model.element_id_by_node_id["ns=2;s=Temperature"]
    machine_id = model.element_id_by_node_id["ns=2;s=Machine"]
    index = model.element_id_index()
    assert index["ns=2;s=Temperature"] == temperature_id
    assert index["Temperature"] == temperature_id
    assert index["Machine"] == machine_id
    assert model.folded_source_id_index()["ns=2;s=machine"] == machine_id

    # Warming the index during the build keeps request-time lookups off the derivation path.
    nodes = CountingNodeMap(model.nodes_by_id)
    model.nodes_by_id = nodes
    assert model.element_id_index()["ns=2;s=Temperature"] == temperature_id
    assert nodes.passes == 0


@pytest.mark.asyncio
async def test_model_builder_shares_hierarchy_parent_index() -> None:
    for client in (FakeOpcuaForBuilder(), FakeOpcuaWithOutgoingReferences(), FakeOpcuaWithGraphReference()):
        model = await ModelBuilder(cast(OpcUaClientProtocol, client)).build()
        assert model.parent_by_id is model.hierarchy_parent_by_id
        assert model.composition_parent_by_id is not model.parent_by_id
        assert model.parent_id_by_id is not model.parent_by_id


def test_manually_constructed_model_preserves_independent_parent_indexes() -> None:
    parents = {"child": "fallback-parent"}
    hierarchy_parents = {"child": "hierarchy-parent"}
    model = BuildResult(
        nodes_by_id={},
        root_ids=[],
        children_by_id={},
        instances_by_type_id={},
        property_to_node={},
        action_to_method={},
        parent_by_id=parents,
        hierarchy_parent_by_id=hierarchy_parents,
    )
    assert model.parent_by_id is parents
    assert model.hierarchy_parent_by_id is hierarchy_parents
    assert model.parent_by_id is not model.hierarchy_parent_by_id


class FakeOpcuaWithNamespaceInfo:
    def __init__(self, node_id: str, namespace_infos: list[OpcUaNamespaceInfo]) -> None:
        self._node_id = node_id
        self._namespace_infos = namespace_infos

    async def browse_tree(self) -> list[OpcUaNodeInfo]:
        return [
            OpcUaNodeInfo(
                node_id=self._node_id,
                parent_node_id=None,
                browse_name="Machine",
                display_name="Machine",
                node_class="Object",
                data_type=None,
                type_definition_id="ns=0;i=58",
                event_notifier=False,
            )
        ]

    async def get_namespace_infos(self) -> list[OpcUaNamespaceInfo]:
        return self._namespace_infos


class FakeOpcuaWithOutgoingReferences:
    async def browse_tree(self) -> list[OpcUaNodeInfo]:
        return [
            OpcUaNodeInfo(
                node_id="ns=2;s=Machine",
                parent_node_id=None,
                browse_name="Machine",
                display_name="Machine",
                node_class="Object",
                data_type=None,
                type_definition_id="ns=1;i=1001",
                event_notifier=False,
                outgoing_references=[
                    OpcUaReferenceInfo(
                        target_node_id="ns=2;s=Temperature",
                        reference_type_id="ns=0;i=46",
                        reference_browse_name="HasProperty",
                    ),
                    OpcUaReferenceInfo(
                        target_node_id="ns=2;s=Reset",
                        reference_type_id="ns=0;i=35",
                        reference_browse_name="Organizes",
                    ),
                ],
            ),
            OpcUaNodeInfo(
                node_id="ns=2;s=Temperature",
                parent_node_id="ns=2;s=Machine",
                browse_name="Temperature",
                display_name="Temperature",
                node_class="Variable",
                data_type="ns=1;i=11",
                type_definition_id=None,
                event_notifier=False,
            ),
            OpcUaNodeInfo(
                node_id="ns=2;s=Reset",
                parent_node_id="ns=2;s=Machine",
                browse_name="Reset",
                display_name="Reset",
                node_class="Method",
                data_type=None,
                type_definition_id=None,
                event_notifier=False,
            ),
        ]


class FakeOpcuaWithGraphReference:
    async def browse_tree(self) -> list[OpcUaNodeInfo]:
        return [
            OpcUaNodeInfo(
                node_id="ns=2;s=Machine",
                parent_node_id=None,
                browse_name="Machine",
                display_name="Machine",
                node_class="Object",
                data_type=None,
                type_definition_id="ns=1;i=1001",
                event_notifier=False,
                outgoing_references=[
                    OpcUaReferenceInfo(
                        target_node_id="ns=2;s=Sensor",
                        reference_type_id="ns=0;i=32",
                        reference_browse_name="Locations",
                    ),
                ],
            ),
            OpcUaNodeInfo(
                node_id="ns=2;s=Sensor",
                parent_node_id=None,
                browse_name="Sensor",
                display_name="Sensor",
                node_class="Object",
                data_type=None,
                type_definition_id="ns=1;i=1002",
                event_notifier=False,
            ),
        ]


class FakeOpcuaWithHasEventSourceAndHasComponent:
    async def browse_tree(self) -> list[OpcUaNodeInfo]:
        return [
            OpcUaNodeInfo(
                node_id="ns=2;s=Server",
                parent_node_id=None,
                browse_name="Server",
                display_name="Server",
                node_class="Object",
                data_type=None,
                type_definition_id=None,
                event_notifier=False,
                outgoing_references=[
                    OpcUaReferenceInfo(
                        target_node_id="ns=2;s=JobOrderResults",
                        reference_type_id="ns=0;i=36",
                        reference_browse_name="HasEventSource",
                    ),
                ],
            ),
            OpcUaNodeInfo(
                node_id="ns=2;s=JobOrderControl",
                parent_node_id=None,
                browse_name="JobOrderControl",
                display_name="JobOrderControl",
                node_class="Object",
                data_type=None,
                type_definition_id=None,
                event_notifier=False,
                outgoing_references=[
                    OpcUaReferenceInfo(
                        target_node_id="ns=2;s=JobOrderResults",
                        reference_type_id="ns=0;i=47",
                        reference_browse_name="HasComponent",
                    ),
                ],
            ),
            OpcUaNodeInfo(
                node_id="ns=2;s=JobOrderResults",
                parent_node_id="ns=2;s=JobOrderControl",
                browse_name="JobOrderResults",
                display_name="JobOrderResults",
                node_class="Object",
                data_type=None,
                type_definition_id=None,
                event_notifier=False,
            ),
        ]


class FakeOpcuaWithReferenceSubtypeResolution:
    async def browse_tree(self) -> list[OpcUaNodeInfo]:
        return [
            OpcUaNodeInfo(
                node_id="ns=2;s=Machine",
                parent_node_id=None,
                browse_name="Machine",
                display_name="Machine",
                node_class="Object",
                data_type=None,
                type_definition_id="ns=1;i=1001",
                event_notifier=False,
                outgoing_references=[
                    OpcUaReferenceInfo(
                        target_node_id="ns=2;s=Addon",
                        reference_type_id="ns=2;i=5001",
                        reference_browse_name="VendorRelationship",
                    ),
                ],
            ),
            OpcUaNodeInfo(
                node_id="ns=2;s=Addon",
                parent_node_id="ns=2;s=Machine",
                browse_name="Addon",
                display_name="Addon",
                node_class="Object",
                data_type=None,
                type_definition_id="ns=1;i=1002",
                event_notifier=False,
            ),
        ]

    async def resolve_reference_type_supertype_browse_names(self, reference_type_id: str) -> list[str]:
        if reference_type_id == "ns=2;i=5001":
            return ["HasComponent", "Aggregates", "HierarchicalReferences"]
        return []


class FakeOpcuaWithAmbiguousReferenceSubtypeResolution:
    async def get_namespace_infos(self) -> list[OpcUaNamespaceInfo]:
        return [
            OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="OPC UA"),
            OpcUaNamespaceInfo(uri="urn:example:server", display_name="Server"),
            OpcUaNamespaceInfo(uri="urn:example:vendor", display_name="Vendor"),
        ]

    async def browse_tree(self) -> list[OpcUaNodeInfo]:
        return [
            OpcUaNodeInfo(
                node_id="ns=2;s=Machine",
                parent_node_id=None,
                browse_name="Machine",
                display_name="Machine",
                node_class="Object",
                data_type=None,
                type_definition_id="ns=1;i=1001",
                event_notifier=False,
                outgoing_references=[
                    OpcUaReferenceInfo(
                        target_node_id="ns=2;s=Addon",
                        reference_type_id="ns=2;i=6001",
                        reference_browse_name="VendorHasComponentLike",
                    ),
                ],
            ),
            OpcUaNodeInfo(
                node_id="ns=2;s=Addon",
                parent_node_id="ns=2;s=Machine",
                browse_name="Addon",
                display_name="Addon",
                node_class="Object",
                data_type=None,
                type_definition_id="ns=1;i=1002",
                event_notifier=False,
            ),
        ]

    async def resolve_reference_type_supertype_browse_names(self, reference_type_id: str) -> list[str]:
        if reference_type_id == "ns=2;i=6001":
            return ["HasComponent", "HierarchicalReferences", "NonHierarchicalReferences"]
        return []


@pytest.mark.asyncio
async def test_model_builder_build_maps_nodes_children_properties_and_actions() -> None:
    builder = ModelBuilder(cast(OpcUaClientProtocol, FakeOpcuaForBuilder()))
    result = await builder.build()

    assert len(result.nodes_by_id) == 3
    assert len(result.root_ids) == 1
    assert len(result.property_to_node) == 1
    assert len(result.action_to_method) == 1
    assert result.instances_by_type_id == {"ns=1;i=1001": [result.root_ids[0]]}

    property_id = next(iter(result.property_to_node.keys()))
    action_id = next(iter(result.action_to_method.keys()))
    root_id = result.root_ids[0]
    assert property_id not in result.children_by_id[root_id]
    assert action_id in result.children_by_id[root_id]
    assert result.parent_by_id[action_id] == root_id
    assert property_id not in result.parent_by_id
    assert result.property_to_node[property_id] == "ns=2;s=Temperature"
    assert result.action_to_method[action_id] == ("ns=2;s=Machine", "ns=2;s=Reset")
    assert result.node_id_by_name["Machine"] == root_id
    assert result.node_id_by_type["ns=1;i=11"] == property_id

    assert result.hierarchy_children_by_id[root_id] == [action_id]
    assert result.composition_children_by_id[root_id] == [property_id]
    assert result.hierarchy_parent_by_id[action_id] == root_id
    assert result.composition_parent_by_id[property_id] == root_id

    assert result.i3x_hierarchy_relationships["HasChildren"][root_id] == [action_id]
    assert result.i3x_hierarchy_relationships["HasParent"][action_id] == [root_id]
    assert result.i3x_composition_relationships["HasComponent"][root_id] == [property_id]
    assert result.i3x_composition_relationships["ComponentOf"][property_id] == [root_id]

    # Containers with composition children are assets, not properties (L3).
    assert result.semantic_role_by_id[root_id] == "asset"
    assert result.semantic_role_by_id[property_id] == "datapoint"
    assert result.semantic_role_by_id[action_id] == "component"


@pytest.mark.asyncio
async def test_model_builder_prefers_outgoing_reference_metadata_when_present() -> None:
    builder = ModelBuilder(cast(OpcUaClientProtocol, FakeOpcuaWithOutgoingReferences()))
    result = await builder.build()

    root_id = result.root_ids[0]
    property_id = next(iter(result.property_to_node.keys()))
    action_id = next(iter(result.action_to_method.keys()))

    assert result.composition_children_by_id[root_id] == [property_id]
    assert result.hierarchy_children_by_id[root_id] == [action_id]
    assert result.i3x_composition_relationships["HasComponent"][root_id] == [property_id]
    assert result.i3x_hierarchy_relationships["HasChildren"][root_id] == [action_id]


@pytest.mark.asyncio
async def test_model_builder_element_ids_ignore_namespace_index_reordering() -> None:
    standard = OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="OPC UA")
    process_values = OpcUaNamespaceInfo(
        uri="http://opcfoundation.org/UA/Machinery/ProcessValues/",
        display_name="Process Values",
    )
    other = OpcUaNamespaceInfo(uri="urn:example:other", display_name="Other")

    first_builder = ModelBuilder(
        cast(
            OpcUaClientProtocol,
            FakeOpcuaWithNamespaceInfo("ns=1;s=Machine", [standard, process_values]),
        )
    )
    reordered_builder = ModelBuilder(
        cast(
            OpcUaClientProtocol,
            FakeOpcuaWithNamespaceInfo("ns=2;s=Machine", [standard, other, process_values]),
        )
    )

    first_result = await first_builder.build()
    reordered_result = await reordered_builder.build()

    expected_id = stable_i3x_id(
        "nsu=http://opcfoundation.org/UA/Machinery/ProcessValues/;s=Machine",
        "asset",
    )
    assert first_result.root_ids == [expected_id]
    assert reordered_result.root_ids == [expected_id]
    assert first_result.nodes_by_id[expected_id].source_node_id == "ns=1;s=Machine"
    assert reordered_result.nodes_by_id[expected_id].source_node_id == "ns=2;s=Machine"


@pytest.mark.asyncio
async def test_model_builder_stores_graph_relationships_bidirectionally() -> None:
    builder = ModelBuilder(cast(OpcUaClientProtocol, FakeOpcuaWithGraphReference()))
    result = await builder.build()

    machine_id = result.node_id_by_name["Machine"]
    sensor_id = result.node_id_by_name["Sensor"]
    relationship_id = _graph_relationship_id(result, "Locations", "http://opcfoundation.org/UA/")
    inverse_id = result.graph_relationship_inverse_by_id[relationship_id]

    assert (relationship_id, sensor_id) in result.graph_related_by_id[machine_id]
    assert (inverse_id, machine_id) in result.graph_related_by_id[sensor_id]
    assert relationship_id in result.graph_relationship_names
    assert result.graph_relationship_namespace_by_id[relationship_id] == "http://opcfoundation.org/UA/"


def _assert_symmetric_inverse_registry(result: BuildResult) -> None:
    """Every RelationshipType's registered reverse points back to its forward identity."""
    inverse_by_id = result.graph_relationship_inverse_by_id
    assert len(set(inverse_by_id.values())) == len(inverse_by_id)
    for relationship_id, reverse_id in inverse_by_id.items():
        if reverse_id in inverse_by_id:
            assert inverse_by_id[reverse_id] == relationship_id


@pytest.mark.asyncio
async def test_model_builder_prefers_the_natural_inverse_relationship() -> None:
    """An InverseName without a reciprocal ReferenceType gets a synthetic inverse identity."""

    class Client(FakeOpcuaWithGraphReference):
        async def browse_tree(self) -> list[OpcUaNodeInfo]:
            nodes = await super().browse_tree()
            nodes[0].outgoing_references = [
                OpcUaReferenceInfo(
                    target_node_id="ns=2;s=Sensor",
                    reference_type_id="ns=0;i=32",
                    reference_browse_name="Monitors",
                    reference_inverse_name="MonitoredBy",
                )
            ]
            nodes[1].outgoing_references = [
                OpcUaReferenceInfo(
                    target_node_id="ns=2;s=Machine",
                    reference_type_id="ns=0;i=32",
                    reference_browse_name="Monitors",
                    reference_inverse_name="MonitoredBy",
                    is_forward=False,
                )
            ]
            return nodes

    client = cast(OpcUaClientProtocol, Client())
    result = await ModelBuilder(client).build()

    machine_id = result.node_id_by_name["Machine"]
    sensor_id = result.node_id_by_name["Sensor"]
    relationship_id = _graph_relationship_id(result, "Monitors", "http://opcfoundation.org/UA/")
    inverse_id = result.graph_relationship_inverse_by_id[relationship_id]

    assert (relationship_id, sensor_id) in result.graph_related_by_id[machine_id]
    assert (inverse_id, machine_id) in result.graph_related_by_id[sensor_id]
    assert inverse_id == f"opcua_inverse:{relationship_id}"
    assert result.graph_relationship_inverse_name_by_id[relationship_id] == "MonitoredBy"
    assert result.graph_relationship_inverse_by_id[inverse_id] == relationship_id

    items = await ModelQueryService(client, result).get_relationship_types()
    by_id = {item["elementId"]: item for item in items}
    assert by_id[relationship_id]["reverseOf"] == inverse_id
    assert by_id[inverse_id]["relationshipId"] == "MonitoredBy"
    assert by_id[inverse_id]["reverseOf"] == relationship_id
    assert all("inverseName" not in item for item in items)


@pytest.mark.asyncio
async def test_model_builder_uses_reference_type_inverse_name_for_synthetic_type() -> None:
    """An unpaired direction uses a registered inverse type derived from its canonical ID."""

    class Client(FakeOpcuaWithGraphReference):
        async def browse_tree(self) -> list[OpcUaNodeInfo]:
            nodes = await super().browse_tree()
            nodes[0].outgoing_references = [
                OpcUaReferenceInfo(
                    target_node_id="ns=2;s=Sensor",
                    reference_type_id="ns=0;i=34",
                    reference_browse_name="HasNotifier",
                    reference_inverse_name="NotifierOf",
                )
            ]
            return nodes

    client = cast(OpcUaClientProtocol, Client())
    result = await ModelBuilder(client).build()

    machine_id = result.node_id_by_name["Machine"]
    sensor_id = result.node_id_by_name["Sensor"]
    relationship_id = _graph_relationship_id(result, "HasNotifier", "http://opcfoundation.org/UA/")
    inverse_id = f"opcua_inverse:{relationship_id}"

    assert (relationship_id, sensor_id) in result.graph_related_by_id[machine_id]
    assert (inverse_id, machine_id) in result.graph_related_by_id[sensor_id]
    assert result.graph_relationship_inverse_name_by_id[relationship_id] == "NotifierOf"
    assert result.graph_relationship_inverse_by_id[relationship_id] == inverse_id
    assert result.graph_relationship_inverse_by_id[inverse_id] == relationship_id
    assert result.graph_relationship_browse_name_by_id[inverse_id] == "NotifierOf"

    items = await ModelQueryService(client, result).get_relationship_types()
    by_id = {item["elementId"]: item for item in items}
    assert by_id[relationship_id]["reverseOf"] == inverse_id
    assert by_id[inverse_id]["reverseOf"] == relationship_id
    assert by_id[inverse_id]["relationshipId"] == "NotifierOf"
    assert all("inverseName" not in item for item in items)


@pytest.mark.asyncio
async def test_model_builder_inverse_name_attribute_reuses_mutual_relationship_id() -> None:
    """An attribute inverse whose relationship points back at the forward keeps its natural id."""

    class Client(FakeOpcuaWithGraphReference):
        async def browse_tree(self) -> list[OpcUaNodeInfo]:
            nodes = await super().browse_tree()
            nodes[0].outgoing_references = [
                OpcUaReferenceInfo(
                    target_node_id="ns=2;s=Sensor",
                    reference_type_id="ns=0;i=34",
                    reference_browse_name="HasNotifier",
                    reference_inverse_name="NotifierOf",
                )
            ]
            nodes[1].outgoing_references = [
                OpcUaReferenceInfo(
                    target_node_id="ns=2;s=Machine",
                    reference_type_id="ns=1;i=5001",
                    reference_browse_name="NotifierOf",
                    reference_inverse_name="HasNotifier",
                )
            ]
            return nodes

        async def get_namespace_infos(self) -> list[OpcUaNamespaceInfo]:
            return [
                OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="OPC UA"),
                OpcUaNamespaceInfo(uri="urn:example:custom", display_name="Custom"),
            ]

    client = cast(OpcUaClientProtocol, Client())
    result = await ModelBuilder(client).build()

    machine_id = result.node_id_by_name["Machine"]
    sensor_id = result.node_id_by_name["Sensor"]
    has_notifier_id = _graph_relationship_id(result, "HasNotifier", "http://opcfoundation.org/UA/")
    notifier_of_id = _graph_relationship_id(result, "NotifierOf", "urn:example:custom")

    assert (has_notifier_id, sensor_id) in result.graph_related_by_id[machine_id]
    assert (notifier_of_id, machine_id) in result.graph_related_by_id[sensor_id]
    assert result.graph_relationship_inverse_by_id[has_notifier_id] == notifier_of_id, (
        result.graph_relationship_display_name_by_id,
        result.graph_relationship_namespace_by_id,
        result.graph_relationship_inverse_by_id,
    )
    assert result.graph_relationship_inverse_by_id[notifier_of_id] == has_notifier_id
    _assert_symmetric_inverse_registry(result)


@pytest.mark.asyncio
async def test_model_builder_does_not_reuse_an_unpaired_inverse_browse_name() -> None:
    """InverseName is metadata unless a reciprocal ReferenceType declaration resolves it."""

    class Client(FakeOpcuaWithGraphReference):
        async def browse_tree(self) -> list[OpcUaNodeInfo]:
            nodes = await super().browse_tree()
            nodes[0].outgoing_references = [
                OpcUaReferenceInfo(
                    target_node_id="ns=2;s=Sensor",
                    reference_type_id="ns=0;i=34",
                    reference_browse_name="HasNotifier",
                    reference_inverse_name="NotifierOf",
                )
            ]
            nodes.append(
                OpcUaNodeInfo(
                    node_id="ns=2;s=Alarm",
                    parent_node_id=None,
                    browse_name="Alarm",
                    display_name="Alarm",
                    node_class="Object",
                    data_type=None,
                    type_definition_id="ns=1;i=1003",
                    event_notifier=False,
                )
            )
            nodes[1].outgoing_references = [
                OpcUaReferenceInfo(
                    target_node_id="ns=2;s=Alarm",
                    reference_type_id="ns=1;i=5001",
                    reference_browse_name="NotifierOf",
                )
            ]
            return nodes

        async def get_namespace_infos(self) -> list[OpcUaNamespaceInfo]:
            return [
                OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="OPC UA"),
                OpcUaNamespaceInfo(uri="urn:example:custom", display_name="Custom"),
            ]

    client = cast(OpcUaClientProtocol, Client())
    result = await ModelBuilder(client).build()

    machine_id = result.node_id_by_name["Machine"]
    sensor_id = result.node_id_by_name["Sensor"]
    alarm_id = result.node_id_by_name["Alarm"]
    has_notifier_id = _graph_relationship_id(result, "HasNotifier", "http://opcfoundation.org/UA/")
    has_notifier_inverse_id = f"opcua_inverse:{has_notifier_id}"
    notifier_of_id = _graph_relationship_id(result, "NotifierOf", "urn:example:custom")
    assert result.graph_relationship_namespace_by_id[has_notifier_id] == "http://opcfoundation.org/UA/"
    assert result.graph_relationship_namespace_by_id[notifier_of_id] == "urn:example:custom"
    assert (has_notifier_id, sensor_id) in result.graph_related_by_id[machine_id]
    assert (has_notifier_inverse_id, machine_id) in result.graph_related_by_id[sensor_id]
    assert (notifier_of_id, alarm_id) in result.graph_related_by_id[sensor_id]
    assert result.graph_relationship_inverse_by_id[has_notifier_id] == has_notifier_inverse_id
    assert result.graph_relationship_inverse_by_id[has_notifier_inverse_id] == has_notifier_id
    assert result.graph_relationship_inverse_name_by_id[has_notifier_id] == "NotifierOf"
    _assert_symmetric_inverse_registry(result)
    items = await ModelQueryService(client, result).get_relationship_types()
    by_id = {item["elementId"]: item for item in items}
    assert by_id[has_notifier_id]["reverseOf"] == has_notifier_inverse_id
    assert by_id[has_notifier_inverse_id]["relationshipId"] == "NotifierOf"
    assert by_id[has_notifier_inverse_id]["reverseOf"] == has_notifier_id
    assert by_id[notifier_of_id]["reverseOf"] == f"opcua_inverse:{notifier_of_id}"
    assert all("inverseName" not in item for item in items)


@pytest.mark.asyncio
async def test_model_builder_uses_declared_inverse_reference_type_ids_and_display_names() -> None:
    class Client(FakeOpcuaWithGraphReference):
        async def browse_tree(self) -> list[OpcUaNodeInfo]:
            nodes = await super().browse_tree()
            nodes[0].outgoing_references = [
                OpcUaReferenceInfo(
                    target_node_id="ns=2;s=Sensor",
                    reference_type_id="ns=2;i=100",
                    reference_browse_name="RoutesTo",
                    reference_inverse_name="RoutedFrom",
                )
            ]
            return nodes

        async def get_namespace_infos(self) -> list[OpcUaNamespaceInfo]:
            return [
                OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="OPC UA"),
                OpcUaNamespaceInfo(uri="urn:instances", display_name="Instances"),
                OpcUaNamespaceInfo(uri="urn:routes", display_name="Routes"),
            ]

        async def get_reference_types(self) -> list[OpcUaReferenceTypeInfo]:
            return [
                OpcUaReferenceTypeInfo(
                    node_id="ns=2;i=100",
                    browse_name="RoutesTo",
                    display_name="Routes To",
                    namespace_uri="urn:routes",
                    inverse_name="RoutedFrom",
                    is_abstract=False,
                    expanded_node_id="nsu=urn:routes;i=100",
                ),
                OpcUaReferenceTypeInfo(
                    node_id="ns=2;i=101",
                    browse_name="RoutedFrom",
                    display_name="Routed From",
                    namespace_uri="urn:routes",
                    inverse_name="RoutesTo",
                    is_abstract=False,
                    expanded_node_id="nsu=urn:routes;i=101",
                ),
            ]

    client = cast(OpcUaClientProtocol, Client())
    result = await ModelBuilder(client).build()

    machine_id = result.node_id_by_name["Machine"]
    sensor_id = result.node_id_by_name["Sensor"]
    forward_id = "nsu=urn:routes;i=100"
    inverse_id = "nsu=urn:routes;i=101"
    assert result.graph_relationship_inverse_by_id[forward_id] == inverse_id
    assert result.graph_relationship_inverse_by_id[inverse_id] == forward_id
    assert result.graph_relationship_display_name_by_id[forward_id] == "Routes To"
    assert result.graph_relationship_browse_name_by_id[forward_id] == "RoutesTo"
    assert result.graph_relationship_inverse_name_by_id[forward_id] == "RoutedFrom"
    assert (forward_id, sensor_id) in result.graph_related_by_id[machine_id]
    assert (inverse_id, machine_id) in result.graph_related_by_id[sensor_id]

    items = await ModelQueryService(client, result).get_relationship_types("urn:routes")
    by_id = {item["elementId"]: item for item in items}
    assert by_id[forward_id]["displayName"] == "Routes To"
    assert by_id[forward_id]["relationshipId"] == "RoutesTo"
    assert by_id[forward_id]["reverseOf"] == inverse_id
    assert by_id[inverse_id]["displayName"] == "Routed From"
    assert by_id[inverse_id]["reverseOf"] == forward_id
    assert all("inverseName" not in item for item in items)


@pytest.mark.asyncio
async def test_model_builder_never_inverts_reserved_relationship_names() -> None:
    """Reserved i3X hierarchy/composition names must not become graph inverses (:450/:467)."""

    class Client(FakeOpcuaWithGraphReference):
        async def browse_tree(self) -> list[OpcUaNodeInfo]:
            nodes = await super().browse_tree()
            nodes[0].outgoing_references = [
                OpcUaReferenceInfo(
                    target_node_id="ns=2;s=Sensor",
                    reference_type_id="ns=1;i=5001",
                    reference_browse_name="HasNotifierLike",
                    reference_inverse_name="HasParent",
                )
            ]
            return nodes

        async def get_namespace_infos(self) -> list[OpcUaNamespaceInfo]:
            return [
                OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="OPC UA"),
                OpcUaNamespaceInfo(uri="urn:example:custom", display_name="Custom"),
            ]

    client = cast(OpcUaClientProtocol, Client())
    result = await ModelBuilder(client).build()

    machine_id = result.node_id_by_name["Machine"]
    sensor_id = result.node_id_by_name["Sensor"]
    relationship_id = _graph_relationship_id(result, "HasNotifierLike", "urn:example:custom")
    inverse_id = result.graph_relationship_inverse_by_id[relationship_id]

    assert (relationship_id, sensor_id) in result.graph_related_by_id[machine_id]
    assert (inverse_id, machine_id) in result.graph_related_by_id[sensor_id]
    assert inverse_id == f"opcua_inverse:{relationship_id}"
    assert result.graph_relationship_inverse_name_by_id[relationship_id] == "HasParent"
    _assert_symmetric_inverse_registry(result)


@pytest.mark.asyncio
async def test_model_builder_preserves_multiple_original_hierarchy_edges_without_synthetic_edges() -> None:

    class Client(FakeOpcuaWithGraphReference):
        async def browse_tree(self) -> list[OpcUaNodeInfo]:
            nodes = await super().browse_tree()
            nodes[0].outgoing_references = [
                OpcUaReferenceInfo(
                    target_node_id="ns=2;s=Sensor",
                    reference_type_id="ns=0;i=35",
                    reference_browse_name="Organizes",
                ),
                OpcUaReferenceInfo(
                    target_node_id="ns=2;s=Sensor",
                    reference_type_id="ns=0;i=32",
                    reference_browse_name="Locations",
                ),
            ]
            nodes.append(
                OpcUaNodeInfo(
                    node_id="ns=2;s=Line",
                    parent_node_id=None,
                    browse_name="Line",
                    display_name="Line",
                    node_class="Object",
                    data_type=None,
                    type_definition_id="ns=1;i=1001",
                    event_notifier=False,
                    outgoing_references=[
                        OpcUaReferenceInfo(
                            target_node_id="ns=2;s=Sensor",
                            reference_type_id="ns=0;i=35",
                            reference_browse_name="Organizes",
                        ),
                    ],
                )
            )
            return nodes

    client = cast(OpcUaClientProtocol, Client())
    result = await ModelBuilder(client).build()

    machine_id = result.node_id_by_name["Machine"]
    sensor_id = result.node_id_by_name["Sensor"]
    line_id = result.node_id_by_name["Line"]
    organizes_id = _graph_relationship_id(result, "Organizes", "http://opcfoundation.org/UA/")
    locations_id = _graph_relationship_id(result, "Locations", "http://opcfoundation.org/UA/")

    assert (organizes_id, sensor_id) in result.graph_related_by_id[machine_id]
    assert (organizes_id, sensor_id) in result.graph_related_by_id[line_id]
    assert (locations_id, sensor_id) in result.graph_related_by_id[machine_id]
    assert sensor_id not in result.hierarchy_parent_by_id
    assert any(
        decision.status == "rejected_conflict" and decision.plane == "hierarchy"
        for decision in result.i3x_semantic_decisions
    )
    assert "OrganizedBy" not in result.graph_relationship_display_name_by_id.values()
    _assert_symmetric_inverse_registry(result)


@pytest.mark.asyncio
async def test_model_builder_splits_shared_inverse_names_by_namespace() -> None:
    """Two forwards publishing the same inverse name get distinct ids, so the chain stays symmetric."""

    class Client(FakeOpcuaWithGraphReference):
        async def browse_tree(self) -> list[OpcUaNodeInfo]:
            nodes = await super().browse_tree()
            nodes[0].outgoing_references = [
                OpcUaReferenceInfo(
                    target_node_id="ns=2;s=Sensor",
                    reference_type_id="ns=0;i=5001",
                    reference_browse_name="SuppliesTo",
                    reference_inverse_name="SuppliedBy",
                )
            ]
            nodes.append(
                OpcUaNodeInfo(
                    node_id="ns=2;s=Line",
                    parent_node_id=None,
                    browse_name="Line",
                    display_name="Line",
                    node_class="Object",
                    data_type=None,
                    type_definition_id="ns=1;i=1001",
                    event_notifier=False,
                    outgoing_references=[
                        OpcUaReferenceInfo(
                            target_node_id="ns=2;s=Sensor",
                            reference_type_id="ns=1;i=5002",
                            reference_browse_name="Feeds",
                            reference_inverse_name="SuppliedBy",
                        ),
                    ],
                )
            )
            return nodes

        async def get_namespace_infos(self) -> list[OpcUaNamespaceInfo]:
            return [
                OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="OPC UA"),
                OpcUaNamespaceInfo(uri="urn:example:custom", display_name="Custom"),
            ]

    client = cast(OpcUaClientProtocol, Client())
    result = await ModelBuilder(client).build()

    machine_id = result.node_id_by_name["Machine"]
    line_id = result.node_id_by_name["Line"]
    sensor_id = result.node_id_by_name["Sensor"]

    supplies_id = _graph_relationship_id(result, "SuppliesTo", "http://opcfoundation.org/UA/")
    feeds_id = _graph_relationship_id(result, "Feeds", "urn:example:custom")
    supplies_inverse = result.graph_relationship_inverse_by_id[supplies_id]
    feeds_inverse = result.graph_relationship_inverse_by_id[feeds_id]
    assert supplies_inverse == f"opcua_inverse:{supplies_id}"
    assert feeds_inverse == f"opcua_inverse:{feeds_id}"
    assert (feeds_id, sensor_id) in result.graph_related_by_id[line_id]
    assert (feeds_inverse, line_id) in result.graph_related_by_id[sensor_id]
    assert (supplies_id, sensor_id) in result.graph_related_by_id[machine_id]
    assert (supplies_inverse, machine_id) in result.graph_related_by_id[sensor_id]
    _assert_symmetric_inverse_registry(result)

    items = await ModelQueryService(client, result).get_relationship_types()
    assert len(items) == len(set(item["elementId"] for item in items))
    by_id = {item["elementId"]: item for item in items}
    assert by_id[feeds_inverse]["reverseOf"] == feeds_id
    assert by_id[supplies_inverse]["relationshipId"] == "SuppliedBy"
    assert by_id[supplies_inverse]["reverseOf"] == supplies_id
    assert all("inverseName" not in item for item in items)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reference_type_id", "expected_namespace"),
    [
        ("i=32", "http://opcfoundation.org/UA/"),
        ("ns=0;i=32", "http://opcfoundation.org/UA/"),
        ("ns=1;i=5001", "urn:example:references"),
        ("nsu=urn:example:expanded;i=5001", "urn:example:expanded"),
    ],
)
async def test_graph_relationship_namespace_flows_from_reference_type_to_query(
    reference_type_id: str, expected_namespace: str
) -> None:
    class Client(FakeOpcuaWithGraphReference):
        async def browse_tree(self) -> list[OpcUaNodeInfo]:
            nodes = await super().browse_tree()
            nodes[0].outgoing_references[0].reference_type_id = reference_type_id
            return nodes

        async def get_namespace_infos(self) -> list[OpcUaNamespaceInfo]:
            return [
                OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="OPC UA"),
                OpcUaNamespaceInfo(uri="urn:example:references", display_name="Reference types"),
                OpcUaNamespaceInfo(uri="urn:example:instances", display_name="Instances"),
            ]

    client = cast(OpcUaClientProtocol, Client())
    result = await ModelBuilder(client).build()
    relationship_id = next(
        relationship_id
        for relationship_id, namespace_uri in result.graph_relationship_namespace_by_id.items()
        if namespace_uri == expected_namespace
        and result.graph_relationship_display_name_by_id.get(relationship_id) == "Locations"
    )
    inverse_id = result.graph_relationship_inverse_by_id[relationship_id]
    service = ModelQueryService(client, result)
    items = await service.get_relationship_types(expected_namespace)
    assert {item["elementId"] for item in items} == {relationship_id, inverse_id}
    assert all(item["namespaceUri"] == expected_namespace for item in items)
    assert await service.get_relationship_types("https://opcfoundation.org/UA/") == []


@pytest.mark.asyncio
async def test_graph_relationship_with_unresolved_namespace_retains_indexed_identity() -> None:
    class Client(FakeOpcuaWithGraphReference):
        async def browse_tree(self) -> list[OpcUaNodeInfo]:
            nodes = await super().browse_tree()
            nodes[0].outgoing_references[0].reference_type_id = "ns=9;i=5001"
            return nodes

    result = await ModelBuilder(cast(OpcUaClientProtocol, Client())).build()
    assert "ns=9;i=5001" in result.opcua_graph_edges[0].reference_type_id or any(
        edge.reference_type_id == "ns=9;i=5001" for edge in result.opcua_graph_edges
    )
    relationship_types = await ModelQueryService(cast(OpcUaClientProtocol, Client()), result).get_relationship_types()
    assert all(item["namespaceUri"] for item in relationship_types)
    assert all(item["elementId"] != "ns=9;i=5001" for item in relationship_types)


@pytest.mark.asyncio
async def test_graph_relationship_name_collision_qualifies_ids_and_edges() -> None:
    class Client(FakeOpcuaWithGraphReference):
        async def browse_tree(self) -> list[OpcUaNodeInfo]:
            nodes = await super().browse_tree()
            nodes[0].outgoing_references.append(
                OpcUaReferenceInfo(
                    target_node_id="ns=2;s=Sensor",
                    reference_type_id="nsu=urn:example:custom;i=5001",
                    reference_browse_name="Locations",
                )
            )
            return nodes

    client = cast(OpcUaClientProtocol, Client())
    result = await ModelBuilder(client).build()
    machine_id = result.node_id_by_name["Machine"]
    sensor_id = result.node_id_by_name["Sensor"]
    expected = {
        relationship_id: namespace_uri
        for relationship_id, namespace_uri in result.graph_relationship_namespace_by_id.items()
        if result.graph_relationship_display_name_by_id.get(relationship_id) == "Locations"
    }
    assert set(expected.values()) == {"http://opcfoundation.org/UA/", "urn:example:custom"}
    service = ModelQueryService(client, result)
    for relationship_id, namespace_uri in expected.items():
        inverse_id = result.graph_relationship_inverse_by_id[relationship_id]
        assert inverse_id == f"opcua_inverse:{relationship_id}"
        assert (relationship_id, sensor_id) in result.graph_related_by_id[machine_id]
        assert (inverse_id, machine_id) in result.graph_related_by_id[sensor_id]
        assert (relationship_id, sensor_id) in result.graph_related_by_id[machine_id]
        items = await service.get_relationship_types(namespace_uri)
        assert {item["elementId"] for item in items} == {relationship_id, inverse_id}
        assert {item["displayName"] for item in items} == {"Locations", "inverseOf_Locations"}
        assert all("inverseName" not in item for item in items)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["HasParent", "HasComponent", "inverseOf_Locations", "urn:reserved", "Has:Space %"])
async def test_graph_relationship_reserved_name_keeps_unique_ids(name: str) -> None:
    class Client(FakeOpcuaWithGraphReference):
        async def resolve_reference_type_supertype_browse_names(self, reference_type_id: str) -> list[str]:
            return ["NonHierarchicalReferences"]

        async def browse_tree(self) -> list[OpcUaNodeInfo]:
            nodes = await super().browse_tree()
            nodes[0].outgoing_references[0].reference_browse_name = name
            return nodes

    client = cast(OpcUaClientProtocol, Client())
    result = await ModelBuilder(client).build()
    items = await ModelQueryService(client, result).get_relationship_types()
    ids = [item["elementId"] for item in items]
    assert len(ids) == len(set(ids)) == 6
    graph_id = next(
        relationship_id
        for relationship_id, browse_name in result.graph_relationship_browse_name_by_id.items()
        if browse_name == name and relationship_id in result.graph_relationship_names
    )
    assert graph_id == "nsu=http://opcfoundation.org/UA/;i=32"
    assert result.graph_relationship_display_name_by_id[graph_id] == name
    inverse_id = result.graph_relationship_inverse_by_id[graph_id]
    assert inverse_id == f"opcua_inverse:{graph_id}"
    assert result.graph_relationship_inverse_by_id[inverse_id] == graph_id
    machine_id = result.node_id_by_name["Machine"]
    sensor_id = result.node_id_by_name["Sensor"]
    assert (graph_id, sensor_id) in result.graph_related_by_id[machine_id]
    assert (inverse_id, machine_id) in result.graph_related_by_id[sensor_id]


@pytest.mark.asyncio
async def test_expanded_relationship_ids_distinguish_member_name_collisions() -> None:
    class Client(FakeOpcuaWithGraphReference):
        async def browse_tree(self) -> list[OpcUaNodeInfo]:
            nodes = await super().browse_tree()
            nodes[0].outgoing_references = [
                OpcUaReferenceInfo(
                    target_node_id="ns=2;s=Sensor",
                    reference_type_id=f"nsu={namespace_uri};i={index}",
                    reference_browse_name=name,
                )
                for index, (namespace_uri, name) in enumerate(
                    [
                        ("urn:example", "part:Locations"),
                        ("urn:example:part", "Locations"),
                        ("urn:other", "Locations"),
                    ],
                    start=5001,
                )
            ]
            return nodes

    result = await ModelBuilder(cast(OpcUaClientProtocol, Client())).build()
    ids_by_member = {
        namespace_uri: relationship_id
        for relationship_id, namespace_uri in result.graph_relationship_namespace_by_id.items()
        if result.graph_relationship_display_name_by_id.get(relationship_id) in {"part:Locations", "Locations"}
        and relationship_id in result.graph_relationship_names
    }
    assert set(ids_by_member) == {"urn:example", "urn:example:part", "urn:other"}
    assert len(set(ids_by_member.values())) == 3


@pytest.mark.asyncio
async def test_multiple_opcua_hierarchy_parents_do_not_invent_graph_relationships() -> None:
    class Client(FakeOpcuaWithGraphReference):
        async def browse_tree(self) -> list[OpcUaNodeInfo]:
            nodes = await super().browse_tree()
            ref = nodes[0].outgoing_references[0]
            ref.reference_type_id = "i=35"
            ref.reference_browse_name = "Organizes"
            nodes.append(
                OpcUaNodeInfo(
                    node_id="ns=2;s=Other",
                    parent_node_id=None,
                    browse_name="Other",
                    display_name="Other",
                    node_class="Object",
                    data_type=None,
                    outgoing_references=[
                        OpcUaReferenceInfo(
                            target_node_id="ns=2;s=Sensor",
                            reference_type_id="i=35",
                            reference_browse_name="Organizes",
                        )
                    ],
                )
            )
            return nodes

    client = cast(OpcUaClientProtocol, Client())
    result = await ModelBuilder(client).build()
    assert "OrganizedBy" not in result.graph_relationship_namespace_by_id
    items = await ModelQueryService(client, result).get_relationship_types("https://cesmii.org/i3x")
    assert {item["elementId"] for item in items} == {
        "HasParent",
        "HasChildren",
        "HasComponent",
        "ComponentOf",
    }


@pytest.mark.asyncio
async def test_model_builder_keeps_has_event_source_as_graph_not_secondary_parent() -> None:
    builder = ModelBuilder(cast(OpcUaClientProtocol, FakeOpcuaWithHasEventSourceAndHasComponent()))
    result = await builder.build()

    server_id = result.node_id_by_name["Server"]
    control_id = result.node_id_by_name["JobOrderControl"]
    results_id = result.node_id_by_name["JobOrderResults"]

    assert result.hierarchy_parent_by_id[results_id] == control_id
    assert result.i3x_hierarchy_relationships["HasChildren"][control_id] == [results_id]
    assert result.i3x_hierarchy_relationships["HasParent"][results_id] == [control_id]
    has_event_source_id = _graph_relationship_id(result, "HasEventSource", "http://opcfoundation.org/UA/")
    assert (has_event_source_id, results_id) in result.graph_related_by_id[server_id]
    assert (result.graph_relationship_inverse_by_id[has_event_source_id], server_id) in result.graph_related_by_id[
        results_id
    ]
    assert has_event_source_id in result.graph_relationship_names
    assert "OrganizedBy" not in result.graph_relationship_display_name_by_id.values()


@pytest.mark.asyncio
async def test_model_builder_uses_reference_supertypes_for_subtype_classification() -> None:
    builder = ModelBuilder(cast(OpcUaClientProtocol, FakeOpcuaWithReferenceSubtypeResolution()))
    result = await builder.build()

    machine_id = result.node_id_by_name["Machine"]
    addon_id = result.node_id_by_name["Addon"]

    assert result.i3x_hierarchy_relationships["HasChildren"][machine_id] == [addon_id]
    assert result.i3x_hierarchy_relationships["HasParent"][addon_id] == [machine_id]


@pytest.mark.asyncio
async def test_model_builder_nonhierarchical_supertype_takes_precedence() -> None:
    builder = ModelBuilder(cast(OpcUaClientProtocol, FakeOpcuaWithAmbiguousReferenceSubtypeResolution()))
    result = await builder.build()

    machine_id = result.node_id_by_name["Machine"]
    addon_id = result.node_id_by_name["Addon"]

    relationship_id = next(
        relationship_id
        for relationship_id, member_name in result.graph_relationship_display_name_by_id.items()
        if member_name == "VendorHasComponentLike" and relationship_id in result.graph_relationship_names
    )
    inverse_id = result.graph_relationship_inverse_by_id[relationship_id]
    assert (relationship_id, addon_id) in result.graph_related_by_id[machine_id]
    assert (inverse_id, machine_id) in result.graph_related_by_id[addon_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_fails", [False, True])
async def test_model_builder_applies_profile_from_type_definition_ancestor(batch_fails: bool) -> None:
    class FakeOpcuaWithTypeDefinitionHierarchy:
        async def browse_tree(self) -> list[OpcUaNodeInfo]:
            return [
                OpcUaNodeInfo(
                    node_id="ns=1;s=Machine",
                    parent_node_id=None,
                    browse_name="Machine",
                    display_name="Machine",
                    node_class="Object",
                    data_type=None,
                    type_definition_id="ns=2;i=26",
                )
            ]

        async def get_namespace_infos(self) -> list[OpcUaNamespaceInfo]:
            return [
                OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
                OpcUaNamespaceInfo(uri="urn:example:showcase", display_name="Showcase"),
                OpcUaNamespaceInfo(
                    uri="http://opcfoundation.org/UA/MachineTool/",
                    display_name="MachineTool",
                ),
                OpcUaNamespaceInfo(
                    uri="http://opcfoundation.org/UA/Machinery/",
                    display_name="Machinery",
                ),
                OpcUaNamespaceInfo(
                    uri="http://opcfoundation.org/UA/DI/",
                    display_name="DI",
                ),
            ]

        async def resolve_type_definition_hierarchy(
            self,
            type_definition_id: str,
        ) -> list[OpcUaTypeDefinitionInfo]:
            assert type_definition_id == "ns=2;i=26"
            return [
                OpcUaTypeDefinitionInfo(
                    node_id="ns=2;i=26",
                    browse_name="MachineToolType",
                ),
                OpcUaTypeDefinitionInfo(
                    node_id="ns=3;i=1004",
                    browse_name="MachineryItemIdentificationType",
                ),
                OpcUaTypeDefinitionInfo(
                    node_id="ns=4;i=1005",
                    browse_name="FunctionalGroupType",
                ),
            ]

        async def resolve_type_definition_hierarchies(
            self,
            type_definition_ids: list[str],
        ) -> dict[str, list[OpcUaTypeDefinitionInfo]]:
            assert type_definition_ids == ["ns=2;i=26"]
            if batch_fails:
                raise RuntimeError("Batch request failed")
            return {"ns=2;i=26": await self.resolve_type_definition_hierarchy("ns=2;i=26")}

    builder = ModelBuilder(cast(OpcUaClientProtocol, FakeOpcuaWithTypeDefinitionHierarchy()))
    result = await builder.build()

    machine_id = result.node_id_by_name["Machine"]
    assert result.applied_profile_ids_by_id[machine_id] == ["machinery", "generic"]
    assert result.semantic_role_by_id[machine_id] == "asset"
    assert result.mapping_confidence_by_id[machine_id] == "high"


@pytest.mark.asyncio
async def test_model_builder_profile_relationship_flags_override_reference_classification() -> None:
    """A Machinery identity override forces the incoming relationship over classification.

    The identification AddIn (OPC 40001-1 §8.3) is referenced here with ``HasProperty``,
    which the generic classifier maps to composition; the namespace-scoped override on
    ``MachineryComponentIdentificationType`` forces it onto the hierarchy plane instead.
    A plain Variable child keeps its generic composition classification.
    """

    class FakeOpcuaWithForcedRelationshipOverrides:
        async def browse_tree(self) -> list[OpcUaNodeInfo]:
            return [
                OpcUaNodeInfo(
                    node_id="ns=1;s=Root",
                    parent_node_id=None,
                    browse_name="Root",
                    display_name="Root",
                    node_class="Object",
                    data_type=None,
                    outgoing_references=[
                        OpcUaReferenceInfo(
                            target_node_id="ns=1;s=Identification",
                            reference_type_id="ns=0;i=46",
                            reference_browse_name="HasProperty",
                        ),
                        OpcUaReferenceInfo(
                            target_node_id="ns=1;s=Temp",
                            reference_type_id="ns=0;i=46",
                            reference_browse_name="HasProperty",
                        ),
                    ],
                ),
                OpcUaNodeInfo(
                    node_id="ns=1;s=Identification",
                    parent_node_id="ns=1;s=Root",
                    browse_name="Identification",
                    display_name="Identification",
                    node_class="Object",
                    data_type=None,
                    type_definition_id="ns=2;i=27",
                ),
                OpcUaNodeInfo(
                    node_id="ns=1;s=Temp",
                    parent_node_id="ns=1;s=Root",
                    browse_name="Temp",
                    display_name="Temp",
                    node_class="Variable",
                    data_type="Double",
                ),
            ]

        async def get_namespace_infos(self) -> list[OpcUaNamespaceInfo]:
            return [
                OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="UA"),
                OpcUaNamespaceInfo(uri="urn:example:showcase", display_name="Showcase"),
                OpcUaNamespaceInfo(
                    uri="http://opcfoundation.org/UA/MachineTool/",
                    display_name="MachineTool",
                ),
                OpcUaNamespaceInfo(
                    uri="http://opcfoundation.org/UA/Machinery/",
                    display_name="Machinery",
                ),
                OpcUaNamespaceInfo(
                    uri="http://opcfoundation.org/UA/DI/",
                    display_name="DI",
                ),
            ]

        async def resolve_type_definition_hierarchy(
            self,
            type_definition_id: str,
        ) -> list[OpcUaTypeDefinitionInfo]:
            type_info_by_id = {
                "ns=2;i=27": [
                    OpcUaTypeDefinitionInfo(
                        node_id="ns=3;i=1005",
                        browse_name="MachineryComponentIdentificationType",
                    ),
                    OpcUaTypeDefinitionInfo(
                        node_id="ns=4;i=1005",
                        browse_name="FunctionalGroupType",
                    ),
                ],
            }
            return type_info_by_id[type_definition_id]

    builder = ModelBuilder(cast(OpcUaClientProtocol, FakeOpcuaWithForcedRelationshipOverrides()))
    result = await builder.build()

    root_id = result.node_id_by_name["Root"]
    identification_id = result.node_id_by_name["Identification"]
    temp_id = result.node_id_by_name["Temp"]

    assert result.applied_profile_ids_by_id[identification_id] == ["machinery", "generic"]
    assert result.hierarchy_children_by_id[root_id] == [identification_id]
    assert result.composition_children_by_id[root_id] == [temp_id]
    assert result.i3x_hierarchy_relationships["HasChildren"][root_id] == [identification_id]
    assert result.i3x_composition_relationships["HasComponent"][root_id] == [temp_id]


def test_mapper_helper_functions() -> None:
    node = OpcUaNodeInfo(
        node_id="ns=2;s=Temperature",
        parent_node_id="ns=2;s=Machine",
        browse_name="Temperature",
        display_name="Temperature",
        node_class="Variable",
        data_type="Double",
        event_notifier=False,
    )
    assert stable_i3x_id(node.node_id, "property").startswith("property-")
    assert infer_kind(node) == "property"
    assert map_type(node, "property") == "Double"
    assert map_type(node, "asset") is None
