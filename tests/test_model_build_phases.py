"""Unit tests for the ``ModelBuilder`` phase modules (PR-11 decomposition).

The phases degrade on OPC UA failures instead of poisoning the model: a failed namespace,
supertype or hierarchy lookup drops only what it could not resolve, and cancellation still
propagates. The graph and mapping phases are asserted on their own, so the relationship rules
stay testable without a full browse.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any, cast

import pytest

from i3x_server.domain.ports.opcua import (
    OpcUaClientProtocol,
    OpcUaNamespaceInfo,
    OpcUaNodeInfo,
    OpcUaReferenceInfo,
    OpcUaReferenceTypeInfo,
    OpcUaTypeDefinitionInfo,
)
from i3x_server.model import build_phases, node_mapping, reference_graph
from i3x_server.model.semantic_profiles import SemanticProfile
from i3x_server.schemas.i3x import ModelNode

_LOGGER = "i3x_server.model.build_phases"


def _client(double: Any) -> OpcUaClientProtocol:
    """Hand a phase double to a phase that declares the full port as its collaborator.

    The phases probe their optional seams with ``getattr``, so a double implements only what the
    phase under test reads; the cast states that this seam subset is what the port sees.
    """
    return cast(OpcUaClientProtocol, double)


class _FatalFailure(BaseException):
    """A failure the phase must not degrade into a partially built model."""


class _NamespaceClient:
    """Client with the namespace seam; the outcome may be a failure to raise."""

    def __init__(self, infos: list[OpcUaNamespaceInfo] | Exception) -> None:
        self._infos = infos

    async def get_namespace_infos(self) -> list[OpcUaNamespaceInfo]:
        if isinstance(self._infos, Exception):
            raise self._infos
        return self._infos


class _NoSeamClient:
    """Test double without any optional metadata seam."""

    async def browse_tree(self) -> list[OpcUaNodeInfo]:
        return []


class _SupertypeClient:
    # Entries may carry non-string names on purpose: the phase must drop them rather than
    # crash the classifier, so the double is allowed to hand over malformed values.
    def __init__(self, outcomes: dict[str, list[Any] | BaseException]) -> None:
        self._outcomes = outcomes
        self.requested: list[str] = []

    async def resolve_reference_type_supertype_browse_names(self, reference_type_id: str) -> list[str]:
        self.requested.append(reference_type_id)
        outcome = self._outcomes.get(reference_type_id)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome or []


class _HierarchyClient:
    """Seam client whose batch and individual resolutions can each be made to fail.

    ``batch=None`` removes the batch seam entirely, so the individual seam is exercised.
    """

    def __init__(
        self,
        batch: dict[str, list[Any]] | Exception | None = None,
        individual: dict[str, list[OpcUaTypeDefinitionInfo] | Exception] | None = None,
    ) -> None:
        self._batch = batch
        self._individual = individual or {}
        self.batch_requested: list[str] | None = None
        self.individual_requested: list[str] = []
        if batch is None:
            # The batch seam must be *absent*, not merely falsy: ``object.__setattr__`` installs
            # the None that ``getattr`` in the phase reads, which a typed attribute could not.
            object.__setattr__(self, "resolve_type_definition_hierarchies", None)

    async def resolve_type_definition_hierarchies(self, type_definition_ids: list[str]) -> dict[str, list[Any]]:
        self.batch_requested = type_definition_ids
        if isinstance(self._batch, Exception):
            raise self._batch
        assert self._batch is not None
        return self._batch

    async def resolve_type_definition_hierarchy(self, type_definition_id: str) -> list[OpcUaTypeDefinitionInfo]:
        self.individual_requested.append(type_definition_id)
        outcome = self._individual[type_definition_id]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _instance(type_id: str) -> OpcUaNodeInfo:
    return OpcUaNodeInfo(
        node_id="ns=2;s=Machine",
        parent_node_id=None,
        browse_name="Machine",
        display_name="Machine",
        node_class="Object",
        data_type=None,
        type_definition_id=type_id,
    )


def _node(node_id: str, *, class_name: str = "Object", parent: str | None = None) -> OpcUaNodeInfo:
    identifier = node_id.split(";", 1)[1]
    browse_name = identifier.split("=", 1)[1] if "=" in identifier else identifier
    return OpcUaNodeInfo(node_id, parent, browse_name, browse_name, class_name, None)


def _namespace_infos() -> list[OpcUaNamespaceInfo]:
    return [
        OpcUaNamespaceInfo(uri="urn:base", display_name="base"),
        OpcUaNamespaceInfo(uri="urn:x", display_name="x"),
        OpcUaNamespaceInfo(uri="urn:y", display_name="y"),
    ]


def _graph(
    nodes: list[OpcUaNodeInfo],
    reference_type_declarations: list[OpcUaReferenceTypeInfo] | None = None,
) -> reference_graph.GraphResult:
    by_source = {node.node_id: node for node in nodes}
    _, active_profiles_by_source = build_phases.build_active_profiles(by_source, {}, {})
    return reference_graph.build_reference_graph(
        opc_nodes=nodes,
        by_source_node=by_source,
        namespace_infos=_namespace_infos(),
        reference_type_declarations=reference_type_declarations,
        reference_supertypes_by_id={},
        type_definition_hierarchy_by_id={},
        active_profiles_by_source=active_profiles_by_source,
    )


async def test_collect_namespace_infos_degrades_to_empty_on_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger=_LOGGER)
    infos, namespace_uri_by_index = await build_phases.collect_namespace_infos(
        _client(_NamespaceClient(RuntimeError("server rejected the namespace browse")))
    )

    assert infos == []
    assert namespace_uri_by_index == {}
    assert "Namespace info resolution failed" in caplog.text

    # Clients without the seam resolve nothing rather than raising.
    assert await build_phases.collect_namespace_infos(_client(_NoSeamClient())) == ([], {})


async def test_collect_namespace_infos_skips_blank_uris() -> None:
    infos, namespace_uri_by_index = await build_phases.collect_namespace_infos(
        _client(
            _NamespaceClient(
                [
                    OpcUaNamespaceInfo(uri="urn:cesmii", display_name="cesmii"),
                    OpcUaNamespaceInfo(uri="", display_name="blank"),
                ]
            )
        )
    )

    assert namespace_uri_by_index == {0: "urn:cesmii"}
    assert len(infos) == 2


async def test_resolve_reference_supertypes_resolves_each_id_once() -> None:
    nodes = [
        OpcUaNodeInfo(
            node_id="ns=0;i=1",
            parent_node_id=None,
            browse_name="A",
            display_name="A",
            node_class="Object",
            data_type=None,
            outgoing_references=[
                OpcUaReferenceInfo("ns=0;i=2", "ns=1;i=200", "Locations"),
                OpcUaReferenceInfo("ns=0;i=3", "ns=1;i=200", "Locations"),
            ],
        )
    ]
    client = _SupertypeClient({"ns=1;i=200": ["NonHierarchicalReferences", 7]})

    supertypes = await build_phases.resolve_reference_supertypes(_client(client), nodes)

    # Distinct ids only; non-string names are dropped rather than crashing the classifier.
    assert client.requested == ["ns=1;i=200"]
    assert supertypes == {"ns=1;i=200": ["NonHierarchicalReferences"]}
    assert await build_phases.resolve_reference_supertypes(_client(client), []) == {}
    assert await build_phases.resolve_reference_supertypes(_client(_NoSeamClient()), nodes) == {}


async def test_resolve_reference_supertypes_keeps_surviving_chains(caplog: pytest.LogCaptureFixture) -> None:
    nodes = [
        OpcUaNodeInfo(
            node_id="ns=0;i=1",
            parent_node_id=None,
            browse_name="A",
            display_name="A",
            node_class="Object",
            data_type=None,
            outgoing_references=[
                OpcUaReferenceInfo("ns=0;i=2", "ns=1;i=200", "Locations"),
                OpcUaReferenceInfo("ns=0;i=3", "ns=1;i=201", "Monitors"),
            ],
        )
    ]
    caplog.set_level(logging.WARNING, logger=_LOGGER)
    client = _SupertypeClient({"ns=1;i=200": RuntimeError("browse failed"), "ns=1;i=201": ["ReferenceType"]})

    supertypes = await build_phases.resolve_reference_supertypes(_client(client), nodes)

    assert supertypes == {"ns=1;i=201": ["ReferenceType"]}
    assert "Reference supertype resolution failed for reference_type_id=ns=1;i=200" in caplog.text


async def test_resolve_reference_supertypes_propagates_base_exceptions() -> None:
    nodes = [
        OpcUaNodeInfo(
            node_id="ns=0;i=1",
            parent_node_id=None,
            browse_name="A",
            display_name="A",
            node_class="Object",
            data_type=None,
            outgoing_references=[OpcUaReferenceInfo("ns=0;i=2", "ns=1;i=200", "Locations")],
        )
    ]
    client = _SupertypeClient({"ns=1;i=200": _FatalFailure()})

    # Only ordinary ``Exception`` failures degrade the model; a BaseException from the
    # concurrent resolution must not be swallowed into a partially built model.
    with pytest.raises(_FatalFailure):
        await build_phases.resolve_reference_supertypes(_client(client), nodes)


async def test_collect_reference_type_infos_handles_missing_failed_and_malformed_seams(
    caplog: pytest.LogCaptureFixture,
) -> None:
    declaration = OpcUaReferenceTypeInfo("i=35", "Organizes", "Organizes", "urn:ua", "OrganizedBy", False)

    class ReferenceTypeClient:
        def __init__(self, result: Any) -> None:
            self.result = result

        async def get_reference_types(self) -> Any:
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

    assert await build_phases.collect_reference_type_infos(_client(_NoSeamClient())) == []
    assert await build_phases.collect_reference_type_infos(_client(ReferenceTypeClient([declaration, object()]))) == [
        declaration
    ]

    caplog.set_level(logging.WARNING, logger=_LOGGER)
    assert (
        await build_phases.collect_reference_type_infos(
            _client(ReferenceTypeClient(RuntimeError("reference browse failed")))
        )
        == []
    )
    assert "ReferenceType declaration resolution failed" in caplog.text


async def test_resolve_type_hierarchies_falls_back_after_batch_failure(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=_LOGGER)
    client = _HierarchyClient(
        RuntimeError("batch browse failed"),
        {"ns=1;i=500": [OpcUaTypeDefinitionInfo(node_id="ns=1;i=499", browse_name="MachineBase")]},
    )

    hierarchies = await build_phases.resolve_type_hierarchies(
        _client(client),
        [_instance("ns=1;i=500")],
        {1: "urn:example"},
    )

    assert "Batch type definition hierarchy resolution failed; retrying individual types" in caplog.text
    assert client.individual_requested == ["ns=1;i=500"]
    # A missing namespace_uri is resolved from the namespace table instead of being invented.
    resolved = OpcUaTypeDefinitionInfo(node_id="ns=1;i=499", browse_name="MachineBase", namespace_uri="urn:example")
    assert hierarchies == {"ns=1;i=500": (resolved,)}


async def test_resolve_type_hierarchies_isolates_a_broken_chain(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=_LOGGER)
    client = _HierarchyClient(
        None,
        {
            "ns=1;i=500": RuntimeError("chain browse failed"),
            "ns=1;i=501": [OpcUaTypeDefinitionInfo(node_id="ns=1;i=501", browse_name="Good", namespace_uri="urn:ex")],
        },
    )

    hierarchies = await build_phases.resolve_type_hierarchies(
        _client(client),
        [_instance("ns=1;i=500"), _instance("ns=1;i=501")],
        {},
    )

    assert list(hierarchies) == ["ns=1;i=501"]
    assert "Type definition hierarchy resolution failed for type_definition_id=ns=1;i=500" in caplog.text


async def test_resolve_type_hierarchies_batch_skips_missing_and_malformed_entries() -> None:
    client = _HierarchyClient({"ns=1;i=500": ["not a type info", OpcUaTypeDefinitionInfo("ns=1;i=500", "T")]})

    hierarchies = await build_phases.resolve_type_hierarchies(
        _client(client),
        [_instance("ns=1;i=500"), _instance("ns=1;i=501")],
        {},
    )

    assert client.batch_requested == ["ns=1;i=500", "ns=1;i=501"]
    assert client.individual_requested == []
    # The id the batch did not return is skipped; the malformed entry is dropped, so only the
    # well-formed type info of the returned chain survives (with no namespace table to resolve).
    assert hierarchies == {"ns=1;i=500": (OpcUaTypeDefinitionInfo(node_id="ns=1;i=500", browse_name="T"),)}


async def test_resolve_type_hierarchies_without_seams_returns_empty() -> None:
    assert await build_phases.resolve_type_hierarchies(_client(_NoSeamClient()), [_instance("ns=1;i=500")], {}) == {}


async def test_build_active_profiles_keys_every_source_node() -> None:
    nodes = {
        "ns=2;s=Machine": _instance("ns=1;i=500"),
        "ns=2;s=Temp": OpcUaNodeInfo("ns=2;s=Temp", "ns=2;s=Machine", "Temp", "Temp", "Variable", "Double"),
    }
    hierarchies = await build_phases.resolve_type_hierarchies(
        _client(_HierarchyClient({"ns=1;i=500": [OpcUaTypeDefinitionInfo("ns=1;i=500", "MachineType")]})),
        list(nodes.values()),
        {2: "urn:example"},
    )

    namespace_uri_by_source, active_profiles_by_source = build_phases.build_active_profiles(
        nodes,
        hierarchies,
        {2: "urn:example"},
    )

    assert namespace_uri_by_source == {"ns=2;s=Machine": "urn:example", "ns=2;s=Temp": "urn:example"}
    assert set(active_profiles_by_source) == set(nodes)


_MACHINERY_NAMESPACE_INFOS = {
    2: "http://opcfoundation.org/UA/MachineTool/",
    3: "http://opcfoundation.org/UA/Machinery/",
    4: "http://opcfoundation.org/UA/DI/",
}


async def test_build_active_profiles_activates_machinery_from_canonical_namespace_ancestor() -> None:
    """The Machinery chain spans two namespaces and must still activate the profile.

    ``MachineryItemIdentificationType`` is in the Machinery namespace (OPC 40001-1 §8.3)
    and its ``FunctionalGroupType`` ancestor is in the DI namespace (OPC 10000-100
    §4.4.1); the namespace constraint is satisfied on the Machinery entry alone.
    """
    nodes = {"ns=2;s=Machine": _instance("ns=2;i=26")}
    hierarchies = await build_phases.resolve_type_hierarchies(
        _client(
            _HierarchyClient(
                {
                    "ns=2;i=26": [
                        OpcUaTypeDefinitionInfo(node_id="ns=2;i=26", browse_name="MachineToolType"),
                        OpcUaTypeDefinitionInfo(
                            node_id="ns=3;i=1004",
                            browse_name="MachineryItemIdentificationType",
                        ),
                        OpcUaTypeDefinitionInfo(node_id="ns=4;i=1005", browse_name="FunctionalGroupType"),
                    ]
                }
            )
        ),
        list(nodes.values()),
        _MACHINERY_NAMESPACE_INFOS,
    )

    _, active_profiles_by_source = build_phases.build_active_profiles(
        nodes,
        hierarchies,
        _MACHINERY_NAMESPACE_INFOS,
    )

    assert active_profiles_by_source["ns=2;s=Machine"].profile_ids == ("machinery", "generic")


async def test_build_active_profiles_di_functional_group_ancestor_stays_generic() -> None:
    """A DI ``FunctionalGroupType`` ancestor alone is not Machinery evidence."""
    nodes = {"ns=2;s=Group": _instance("ns=2;i=30")}
    hierarchies = await build_phases.resolve_type_hierarchies(
        _client(
            _HierarchyClient(
                {"ns=2;i=30": [OpcUaTypeDefinitionInfo(node_id="ns=4;i=1005", browse_name="FunctionalGroupType")]}
            )
        ),
        list(nodes.values()),
        _MACHINERY_NAMESPACE_INFOS,
    )

    _, active_profiles_by_source = build_phases.build_active_profiles(
        nodes,
        hierarchies,
        _MACHINERY_NAMESPACE_INFOS,
    )

    assert active_profiles_by_source["ns=2;s=Group"].profile_ids == ("generic",)


def test_map_nodes_records_machinery_evidence_and_keeps_hasaddin_hierarchy() -> None:
    """Machinery profile evidence lands on the mapped model; ``HasAddIn`` stays hierarchy.

    Machinery references AddIns with ``HasAddIn``, a Core ``HasComponent`` subtype
    (OPC 10000-5 §11.21); the generic target-class-aware mapping keeps the object AddIn
    on the structural hierarchy plane, and the profile override forces it explicitly.
    """
    machine = _node("ns=2;s=Machine")
    machine.type_definition_id = "ns=2;i=26"
    identification = _node("ns=2;s=Identification", parent="ns=2;s=Machine")
    identification.type_definition_id = "ns=2;i=27"
    machine.outgoing_references = [OpcUaReferenceInfo("ns=2;s=Identification", "ns=0;i=17604", "HasAddIn")]

    nodes = [machine, identification]
    by_source = {node.node_id: node for node in nodes}
    hierarchies = {
        "ns=2;i=26": (
            OpcUaTypeDefinitionInfo(
                node_id="ns=2;i=26",
                browse_name="MachineToolType",
                namespace_uri="http://opcfoundation.org/UA/MachineTool/",
            ),
            OpcUaTypeDefinitionInfo(
                node_id="ns=3;i=1004",
                browse_name="MachineryItemIdentificationType",
                namespace_uri="http://opcfoundation.org/UA/Machinery/",
            ),
            OpcUaTypeDefinitionInfo(
                node_id="ns=4;i=1005",
                browse_name="FunctionalGroupType",
                namespace_uri="http://opcfoundation.org/UA/DI/",
            ),
        ),
        "ns=2;i=27": (
            OpcUaTypeDefinitionInfo(
                node_id="ns=3;i=1005",
                browse_name="MachineryComponentIdentificationType",
                namespace_uri="http://opcfoundation.org/UA/Machinery/",
            ),
            OpcUaTypeDefinitionInfo(
                node_id="ns=4;i=1005",
                browse_name="FunctionalGroupType",
                namespace_uri="http://opcfoundation.org/UA/DI/",
            ),
        ),
    }
    namespace_uri_by_source, active_profiles_by_source = build_phases.build_active_profiles(by_source, hierarchies, {})
    graph = reference_graph.build_reference_graph(
        opc_nodes=nodes,
        by_source_node=by_source,
        namespace_infos=_namespace_infos(),
        reference_supertypes_by_id={},
        type_definition_hierarchy_by_id=hierarchies,
        active_profiles_by_source=active_profiles_by_source,
    )

    mapping = node_mapping.map_nodes(
        by_source_node=by_source,
        graph=graph,
        type_definition_hierarchy_by_id=hierarchies,
        namespace_uri_by_source=namespace_uri_by_source,
        active_profiles_by_source=active_profiles_by_source,
    )

    machine_id = graph.mapped_id_by_source["ns=2;s=Machine"]
    identification_id = graph.mapped_id_by_source["ns=2;s=Identification"]

    assert mapping.applied_profile_ids_by_id[machine_id] == ["machinery", "generic"]
    assert mapping.applied_profile_ids_by_id[identification_id] == ["machinery", "generic"]
    assert graph.hierarchy_parent_by_id[identification_id] == machine_id
    assert graph.hierarchy_children_by_id[machine_id] == [identification_id]
    assert mapping.nodes_by_id[identification_id].semantic_role == "asset"
    assert mapping.mapping_confidence_by_id[machine_id] == "high"


def test_source_graph_preserves_reference_to_unresolved_target() -> None:
    nodes = [_node("ns=0;i=1")]
    nodes[0].outgoing_references = [
        OpcUaReferenceInfo(
            target_node_id="ns=0;i=999",
            reference_type_id="nsu=http://opcfoundation.org/UA/;i=35",
            reference_browse_name="Organizes",
        )
    ]

    graph = _graph(nodes)

    assert graph.opcua_graph_edges
    edge = graph.opcua_graph_edges[0]
    assert edge.target_node_id == "ns=0;i=999"
    assert edge.expanded_target_node_id == "nsu=http://opcfoundation.org/UA/;i=999"
    assert edge.reference_browse_name == "Organizes"


def test_source_graph_deduplicates_both_browse_directions_as_one_canonical_edge() -> None:
    nodes = [_node("ns=0;i=1"), _node("ns=0;i=2")]
    nodes[0].outgoing_references = [OpcUaReferenceInfo("ns=0;i=2", "i=35", "Organizes", is_forward=True)]
    nodes[1].outgoing_references = [OpcUaReferenceInfo("ns=0;i=1", "i=35", "Organizes", is_forward=False)]

    graph = _graph(nodes)

    assert len(graph.opcua_graph_edges) == 1
    edge = graph.opcua_graph_edges[0]
    assert edge.source_node_id == "ns=0;i=1"
    assert edge.target_node_id == "ns=0;i=2"
    assert edge.expanded_source_node_id == "nsu=http://opcfoundation.org/UA/;i=1"
    assert edge.expanded_target_node_id == "nsu=http://opcfoundation.org/UA/;i=2"
    organizes_id = "nsu=http://opcfoundation.org/UA/;i=35"
    inverse_id = graph.graph_relationship_inverse_by_id[organizes_id]
    source_id = graph.mapped_id_by_source["ns=0;i=1"]
    target_id = graph.mapped_id_by_source["ns=0;i=2"]
    assert graph.graph_related_by_id[source_id].count((organizes_id, target_id)) == 1
    assert graph.graph_related_by_id[target_id].count((inverse_id, source_id)) == 1


def test_source_graph_preserves_organizes_when_profile_maps_hierarchy() -> None:
    nodes = [_node("ns=0;i=1"), _node("ns=0;i=2")]
    nodes[0].outgoing_references = [
        OpcUaReferenceInfo(
            target_node_id="ns=0;i=2",
            reference_type_id="nsu=http://opcfoundation.org/UA/;i=35",
            reference_browse_name="Organizes",
            reference_inverse_name="OrganizedBy",
        )
    ]

    graph = _graph(nodes)

    assert graph.opcua_graph_edges
    edge = graph.opcua_graph_edges[0]
    assert edge.reference_type_id == "nsu=http://opcfoundation.org/UA/;i=35"
    assert edge.reference_browse_name == "Organizes"
    assert edge.source_node_id == "ns=0;i=1"
    assert edge.target_node_id == "ns=0;i=2"
    assert edge.expanded_source_node_id == "nsu=http://opcfoundation.org/UA/;i=1"
    assert edge.expanded_target_node_id == "nsu=http://opcfoundation.org/UA/;i=2"
    assert any(
        decision.source_edge_id == edge.edge_id and decision.plane == "hierarchy" and decision.status == "mapped"
        for decision in graph.i3x_semantic_decisions
    )


def test_source_graph_is_independent_of_semantic_profile_classification() -> None:
    nodes = [_node("ns=2;i=1"), _node("ns=2;i=2")]
    nodes[0].outgoing_references = [OpcUaReferenceInfo("ns=2;i=2", "ns=2;i=9001", "VendorLink")]
    by_source = {node.node_id: node for node in nodes}
    hierarchy_profile = SemanticProfile(
        profile_id="hierarchy-test",
        priority=10,
        namespace_uri="",
        hierarchy_references=("VendorLink",),
    )
    graph_profile = SemanticProfile(
        profile_id="graph-test",
        priority=10,
        namespace_uri="",
        graph_references=("VendorLink",),
    )

    def build(profile: SemanticProfile) -> reference_graph.GraphResult:
        _, profiles_by_source = build_phases.build_active_profiles(
            by_source,
            {},
            {2: "urn:x"},
            (profile,),
        )
        return reference_graph.build_reference_graph(
            opc_nodes=nodes,
            by_source_node=by_source,
            namespace_infos=_namespace_infos(),
            reference_supertypes_by_id={},
            type_definition_hierarchy_by_id={},
            active_profiles_by_source=profiles_by_source,
        )

    hierarchy = build(hierarchy_profile)
    graph_only = build(graph_profile)

    assert hierarchy.opcua_graph_edges == graph_only.opcua_graph_edges
    assert hierarchy.graph_related_by_id == graph_only.graph_related_by_id
    assert hierarchy.hierarchy_children_by_id != graph_only.hierarchy_children_by_id


def test_source_edges_preserve_reference_type_member_and_namespace_provenance() -> None:
    nodes = [_node("ns=2;i=1"), _node("ns=2;i=2")]
    nodes[0].outgoing_references = [OpcUaReferenceInfo("ns=2;i=2", "ns=2;i=9001", "VendorLink", "LinkedFrom")]
    graph = _graph(nodes)

    edge = graph.opcua_graph_edges[0]
    assert edge.source_node_id == "ns=2;i=1"
    assert edge.target_node_id == "ns=2;i=2"
    assert edge.reference_type_id == "ns=2;i=9001"
    assert edge.expanded_source_node_id == "nsu=urn:y;i=1"
    assert edge.expanded_target_node_id == "nsu=urn:y;i=2"
    assert edge.expanded_reference_type_id == "nsu=urn:y;i=9001"
    assert edge.reference_type_namespace_uri == "urn:y"
    assert edge.reference_browse_name == "VendorLink"
    assert edge.inverse_reference_browse_name == "LinkedFrom"


def test_reference_graph_uses_expanded_node_ids_for_ua_graph_relationships() -> None:
    nodes = [_node("ns=0;i=1"), _node("ns=0;i=2")]
    nodes[0].outgoing_references = [
        OpcUaReferenceInfo(
            target_node_id="ns=0;i=2",
            reference_type_id="nsu=http://opcfoundation.org/UA/;i=9006",
            reference_browse_name="HasCondition",
            reference_inverse_name="IsConditionOf",
        )
    ]
    nodes[1].outgoing_references = [
        OpcUaReferenceInfo(
            target_node_id="ns=0;i=1",
            reference_type_id="nsu=http://opcfoundation.org/UA/;i=9007",
            reference_browse_name="IsConditionOf",
            reference_inverse_name="HasCondition",
        )
    ]

    graph = _graph(nodes)
    source_id = graph.mapped_id_by_source["ns=0;i=1"]
    target_id = graph.mapped_id_by_source["ns=0;i=2"]

    forward_id = "nsu=http://opcfoundation.org/UA/;i=9006"
    inverse_id = "nsu=http://opcfoundation.org/UA/;i=9007"
    assert graph.graph_relationship_names == {forward_id, inverse_id}
    assert (forward_id, target_id) in graph.graph_related_by_id[source_id]
    assert (inverse_id, source_id) in graph.graph_related_by_id[target_id]
    assert graph.graph_relationship_inverse_by_id[forward_id] == inverse_id
    assert graph.graph_relationship_inverse_by_id[inverse_id] == forward_id


def test_reference_graph_preserves_each_original_edge_for_multiple_hierarchy_parents() -> None:
    nodes = [_node("ns=0;i=1"), _node("ns=0;i=2"), _node("ns=0;i=3")]
    nodes[0].outgoing_references = [OpcUaReferenceInfo("ns=0;i=3", "i=35", "Organizes")]
    nodes[1].outgoing_references = [OpcUaReferenceInfo("ns=0;i=3", "i=35", "Organizes")]

    graph = _graph(nodes)
    child_id = graph.mapped_id_by_source["ns=0;i=3"]
    parent_id = graph.mapped_id_by_source["ns=0;i=1"]
    other_parent_id = graph.mapped_id_by_source["ns=0;i=2"]

    # Equal-priority parents are diagnosed rather than selected arbitrarily.
    assert child_id not in graph.hierarchy_parent_by_id
    organizes_id = "nsu=http://opcfoundation.org/UA/;i=35"
    assert graph.graph_related_by_id[parent_id] == [(organizes_id, child_id)]
    assert graph.graph_related_by_id[other_parent_id] == [(organizes_id, child_id)]
    assert (organizes_id, child_id) in graph.graph_related_by_id[parent_id]
    assert (organizes_id, child_id) in graph.graph_related_by_id[other_parent_id]
    assert any(decision.status == "rejected_conflict" for decision in graph.i3x_semantic_decisions)


def test_reference_graph_uses_discovered_parent_to_resolve_addin_property_ownership() -> None:
    machine = _node("ns=0;i=1")
    identification = _node("ns=0;i=2", parent="ns=0;i=1")
    serial_number = _node("ns=0;i=3", class_name="Variable", parent="ns=0;i=2")
    machine.outgoing_references = [
        OpcUaReferenceInfo("ns=0;i=2", "ns=0;i=17604", "HasAddIn"),
        # Some servers expose the same Variable directly on the machine as well as under its
        # Identification AddIn. The browse tree still identifies the AddIn as its owner.
        OpcUaReferenceInfo("ns=0;i=3", "ns=0;i=46", "HasProperty"),
    ]
    identification.outgoing_references = [OpcUaReferenceInfo("ns=0;i=3", "ns=0;i=46", "HasProperty")]

    graph = _graph([machine, identification, serial_number])
    machine_id = graph.mapped_id_by_source[machine.node_id]
    identification_id = graph.mapped_id_by_source[identification.node_id]
    serial_number_id = graph.mapped_id_by_source[serial_number.node_id]

    assert graph.hierarchy_parent_by_id[identification_id] == machine_id
    assert graph.composition_parent_by_id[serial_number_id] == identification_id
    assert len(graph.opcua_graph_edges) == 3
    has_property_id = "nsu=http://opcfoundation.org/UA/;i=46"
    assert (has_property_id, serial_number_id) in graph.graph_related_by_id[machine_id]
    assert (has_property_id, serial_number_id) in graph.graph_related_by_id[identification_id]


def test_reference_graph_keeps_composition_conflict_without_matching_discovered_parent() -> None:
    first_owner = _node("ns=0;i=1")
    second_owner = _node("ns=0;i=2")
    unrelated_parent = _node("ns=0;i=3")
    unrelated_child = _node("ns=0;i=5")
    serial_number = _node("ns=0;i=4", class_name="Variable", parent=unrelated_parent.node_id)
    first_owner.outgoing_references = [OpcUaReferenceInfo(serial_number.node_id, "ns=0;i=46", "HasProperty")]
    second_owner.outgoing_references = [OpcUaReferenceInfo(serial_number.node_id, "ns=0;i=46", "HasProperty")]
    unrelated_parent.outgoing_references = [OpcUaReferenceInfo(unrelated_child.node_id, "ns=0;i=35", "Organizes")]

    graph = _graph([first_owner, second_owner, unrelated_parent, unrelated_child, serial_number])
    serial_number_id = graph.mapped_id_by_source[serial_number.node_id]

    assert serial_number_id not in graph.composition_parent_by_id
    assert any(
        decision.status == "rejected_conflict" and decision.plane == "composition"
        for decision in graph.i3x_semantic_decisions
    )


def test_reference_graph_uses_discovered_hierarchy_parent_to_resolve_tied_candidates() -> None:
    first_parent = _node("ns=0;i=1")
    discovered_parent = _node("ns=0;i=2")
    child = _node("ns=0;i=3", parent=discovered_parent.node_id)
    first_parent.outgoing_references = [OpcUaReferenceInfo(child.node_id, "i=35", "Organizes")]
    discovered_parent.outgoing_references = [OpcUaReferenceInfo(child.node_id, "i=35", "Organizes")]

    graph = _graph([first_parent, discovered_parent, child])
    child_id = graph.mapped_id_by_source[child.node_id]
    discovered_parent_id = graph.mapped_id_by_source[discovered_parent.node_id]

    assert graph.hierarchy_parent_by_id[child_id] == discovered_parent_id
    assert any(decision.status == "rejected_conflict" for decision in graph.i3x_semantic_decisions)
    assert any(
        decision.status == "mapped" and decision.plane == "hierarchy" for decision in graph.i3x_semantic_decisions
    )


def test_reference_graph_uses_discovered_composition_parent_for_duplicate_declarations() -> None:
    owner = _node("ns=0;i=1")
    child = _node("ns=0;i=2", class_name="Variable", parent=owner.node_id)
    # Distinct ReferenceType IDs with the same BrowseName produce tied composition candidates
    # from the discovered owner; the browse parent disambiguates ownership.
    owner.outgoing_references = [
        OpcUaReferenceInfo(child.node_id, "ns=1;i=200", "HasProperty"),
        OpcUaReferenceInfo(child.node_id, "ns=2;i=201", "HasProperty"),
    ]

    graph = _graph([owner, child])
    child_id = graph.mapped_id_by_source[child.node_id]
    owner_id = graph.mapped_id_by_source[owner.node_id]

    assert graph.composition_parent_by_id[child_id] == owner_id
    assert graph.composition_children_by_id[owner_id] == [child_id]


def test_reference_graph_emits_decision_for_duplicate_hierarchy_declarations_from_owner() -> None:
    owner = _node("ns=0;i=1")
    child = _node("ns=0;i=2", parent=owner.node_id)
    owner.outgoing_references = [
        OpcUaReferenceInfo(child.node_id, "ns=1;i=200", "Organizes"),
        OpcUaReferenceInfo(child.node_id, "ns=2;i=201", "Organizes"),
    ]

    graph = _graph([owner, child])
    child_id = graph.mapped_id_by_source[child.node_id]
    owner_id = graph.mapped_id_by_source[owner.node_id]

    assert graph.hierarchy_parent_by_id[child_id] == owner_id
    assert (
        sum(decision.status == "mapped" and decision.plane == "hierarchy" for decision in graph.i3x_semantic_decisions)
        == 2
    )


def test_reference_graph_records_lower_priority_composition_candidate() -> None:
    owner = _node("ns=0;i=1")
    child = _node("ns=0;i=2", class_name="Variable", parent=owner.node_id)
    owner.outgoing_references = [
        OpcUaReferenceInfo(child.node_id, "i=47", "HasComponent"),
        OpcUaReferenceInfo(child.node_id, "i=46", "HasProperty"),
    ]

    graph = _graph([owner, child])

    assert any(
        decision.status == "rejected_lower_priority" and decision.plane == "composition"
        for decision in graph.i3x_semantic_decisions
    )


def test_reference_graph_does_not_create_unresolved_decision_without_reference_type_id() -> None:
    source = _node("ns=0;i=1")
    source.outgoing_references = [
        cast(OpcUaReferenceInfo, SimpleNamespace(target_node_id="ns=0;i=999", reference_type_id=None))
    ]

    graph = _graph([source])

    assert graph.opcua_graph_edges == ()
    assert graph.i3x_semantic_decisions == ()


def test_distinct_organizes_and_has_component_edges_coexist_with_one_native_parent() -> None:
    nodes = [_node("ns=0;i=1"), _node("ns=0;i=2"), _node("ns=0;i=3")]
    nodes[0].outgoing_references = [OpcUaReferenceInfo("ns=0;i=3", "i=35", "Organizes")]
    nodes[1].outgoing_references = [OpcUaReferenceInfo("ns=0;i=3", "i=47", "HasComponent")]

    graph = _graph(nodes)
    machines_id = graph.mapped_id_by_source["ns=0;i=1"]
    machine1_id = graph.mapped_id_by_source["ns=0;i=2"]
    machine2_id = graph.mapped_id_by_source["ns=0;i=3"]

    assert graph.hierarchy_parent_by_id[machine2_id] == machines_id
    assert ("nsu=http://opcfoundation.org/UA/;i=35", machine2_id) in graph.graph_related_by_id[machines_id]
    assert ("nsu=http://opcfoundation.org/UA/;i=47", machine2_id) in graph.graph_related_by_id[machine1_id]
    assert graph.opcua_graph_edges and len(graph.opcua_graph_edges) == 2


def test_unpaired_reference_type_gets_a_synthetic_reciprocal_relationship_type() -> None:
    nodes = [_node("ns=0;i=1"), _node("ns=0;i=2")]
    nodes[0].outgoing_references = [
        OpcUaReferenceInfo(
            "ns=0;i=2",
            "i=47",
            "HasComponent",
            reference_inverse_name="ComponentOf",
        )
    ]

    graph = _graph(nodes)
    source_id = graph.mapped_id_by_source["ns=0;i=1"]
    target_id = graph.mapped_id_by_source["ns=0;i=2"]
    relationship_id = "nsu=http://opcfoundation.org/UA/;i=47"
    inverse_id = f"opcua_inverse:{relationship_id}"

    assert graph.graph_relationship_inverse_by_id[relationship_id] == inverse_id
    assert graph.graph_relationship_inverse_by_id[inverse_id] == relationship_id
    assert graph.graph_relationship_inverse_name_by_id[relationship_id] == "ComponentOf"
    assert graph.graph_relationship_names == {relationship_id, inverse_id}
    assert graph.graph_relationship_browse_name_by_id[inverse_id] == "ComponentOf"
    assert (relationship_id, target_id) in graph.graph_related_by_id[source_id]
    assert (inverse_id, source_id) in graph.graph_related_by_id[target_id]


def test_ambiguous_reciprocal_inverse_name_does_not_pair_multiple_reference_type_ids() -> None:
    nodes = [_node("ns=0;i=1"), _node("ns=0;i=2"), _node("ns=0;i=3")]
    nodes[0].outgoing_references = [
        OpcUaReferenceInfo("ns=0;i=2", "ns=1;i=200", "Feeds", reference_inverse_name="SuppliedBy"),
        OpcUaReferenceInfo("ns=0;i=3", "ns=2;i=201", "Feeds", reference_inverse_name="SuppliedBy"),
    ]
    declarations = [
        OpcUaReferenceTypeInfo(
            "ns=1;i=200", "Feeds", "Feeds X", "urn:x", "SuppliedBy", False, expanded_node_id="nsu=urn:x;i=200"
        ),
        OpcUaReferenceTypeInfo(
            "ns=2;i=201", "Feeds", "Feeds Y", "urn:y", "SuppliedBy", False, expanded_node_id="nsu=urn:y;i=201"
        ),
        OpcUaReferenceTypeInfo(
            "ns=0;i=202",
            "SuppliedBy",
            "Supplied By",
            "urn:base",
            "Feeds",
            False,
            expanded_node_id="nsu=urn:base;i=202",
        ),
    ]

    graph = _graph(nodes, declarations)
    first_id = "nsu=urn:x;i=200"
    second_id = "nsu=urn:y;i=201"
    inverse_id = "nsu=urn:base;i=202"
    source_id = graph.mapped_id_by_source["ns=0;i=1"]
    first_target_id = graph.mapped_id_by_source["ns=0;i=2"]
    second_target_id = graph.mapped_id_by_source["ns=0;i=3"]

    first_inverse_id = f"opcua_inverse:{first_id}"
    second_inverse_id = f"opcua_inverse:{second_id}"
    assert graph.graph_relationship_inverse_by_id[first_id] == first_inverse_id
    assert graph.graph_relationship_inverse_by_id[first_inverse_id] == first_id
    assert graph.graph_relationship_inverse_by_id[second_id] == second_inverse_id
    assert graph.graph_relationship_inverse_by_id[second_inverse_id] == second_id
    assert inverse_id not in graph.graph_relationship_names
    assert first_inverse_id in graph.graph_relationship_names
    assert second_inverse_id in graph.graph_relationship_names
    assert (first_id, first_target_id) in graph.graph_related_by_id[source_id]
    assert (first_inverse_id, source_id) in graph.graph_related_by_id[first_target_id]
    assert (second_id, second_target_id) in graph.graph_related_by_id[source_id]
    assert (second_inverse_id, source_id) in graph.graph_related_by_id[second_target_id]


def test_reference_graph_uses_unique_synthetic_inverse_ids_for_ambiguous_inverse_names() -> None:
    nodes = [_node("ns=0;i=1"), _node("ns=0;i=2"), _node("ns=0;i=3"), _node("ns=0;i=4")]
    # "Locations" publishes InverseName "Widget", but the observed Widget declarations do
    # not form a reciprocal ReferenceType pair, so the forward ID remains the reverse ID.
    nodes[0].outgoing_references = [
        OpcUaReferenceInfo("ns=0;i=2", "ns=1;i=200", "Locations", reference_inverse_name="Widget")
    ]
    nodes[2].outgoing_references = [OpcUaReferenceInfo("ns=0;i=3", "ns=1;i=201", "Widget")]
    nodes[3].outgoing_references = [OpcUaReferenceInfo("ns=0;i=4", "ns=2;i=302", "Widget")]

    graph = _graph(nodes)
    source_id = graph.mapped_id_by_source["ns=0;i=1"]
    target_id = graph.mapped_id_by_source["ns=0;i=2"]

    locations_id = "nsu=urn:x;i=200"
    inverse_id = f"opcua_inverse:{locations_id}"
    assert graph.graph_relationship_namespace_by_id[locations_id] == "urn:x"
    assert graph.graph_relationship_inverse_by_id[locations_id] == inverse_id
    assert graph.graph_relationship_inverse_by_id[inverse_id] == locations_id
    assert graph.graph_relationship_inverse_name_by_id[locations_id] == "Widget"
    assert graph.graph_relationship_browse_name_by_id[inverse_id] == "Widget"
    assert (locations_id, target_id) in graph.graph_related_by_id[source_id]
    assert (inverse_id, source_id) in graph.graph_related_by_id[target_id]


def test_map_nodes_does_not_promote_composition_parent_to_hierarchy_parent() -> None:
    nodes = [_node("ns=0;i=1"), _node("ns=0;i=2"), _node("ns=0;i=3", class_name="Variable", parent="ns=0;i=1")]
    nodes[0].outgoing_references = [
        # Hierarchy child: the i3X parentId comes from the hierarchy selection.
        OpcUaReferenceInfo("ns=0;i=2", "i=35", "Organizes"),
        # Composition child (Variable target) has no native hierarchy parent.
        OpcUaReferenceInfo("ns=0;i=3", "i=47", "HasComponent"),
    ]
    graph = _graph(nodes)
    by_source = {node.node_id: node for node in nodes}

    mapping = node_mapping.map_nodes(
        by_source_node=by_source,
        graph=graph,
        type_definition_hierarchy_by_id={},
        namespace_uri_by_source={},
        active_profiles_by_source=build_phases.build_active_profiles(by_source, {}, {})[1],
    )

    hierarchy_child_id = graph.mapped_id_by_source["ns=0;i=2"]
    composition_child_id = graph.mapped_id_by_source["ns=0;i=3"]
    root_id = graph.mapped_id_by_source["ns=0;i=1"]

    assert mapping.root_ids == [root_id]
    assert mapping.parent_id_by_id[hierarchy_child_id] == root_id
    assert mapping.parent_id_by_id[composition_child_id] is None
    assert mapping.nodes_by_id[hierarchy_child_id].parent_id == root_id
    assert mapping.nodes_by_id[composition_child_id].parent_id is None
    assert mapping.nodes_by_id[composition_child_id].children == []
    assert graph.composition_children_by_id[root_id] == [composition_child_id]


def test_map_nodes_exposes_writable_and_type_metadata() -> None:
    variable = _node("ns=1;s=Temp", class_name="Variable")
    variable.user_access_level = 0x02
    variable.data_type = "Double"
    graph = _graph([variable])

    mapping = node_mapping.map_nodes(
        by_source_node={variable.node_id: variable},
        graph=graph,
        type_definition_hierarchy_by_id={},
        namespace_uri_by_source={},
        active_profiles_by_source={},
    )

    element_id = graph.mapped_id_by_source[variable.node_id]
    mapped = mapping.nodes_by_id[element_id]
    assert mapped.kind == "property"
    assert mapped.type == "Double"
    assert mapped.metadata["writable"] is True
    assert mapping.property_to_node == {element_id: variable.node_id}


def test_build_element_id_index_canonicalizes_namespace_uri_ids() -> None:
    variable = _node("ns=1;s=Temp", class_name="Variable")
    graph = _graph([variable])
    mapping = node_mapping.map_nodes(
        by_source_node={variable.node_id: variable},
        graph=graph,
        type_definition_hierarchy_by_id={},
        namespace_uri_by_source={"ns=1;s=Temp": "urn:x"},
        active_profiles_by_source={},
    )

    element_id = graph.mapped_id_by_source[variable.node_id]
    by_node_id, by_expanded_node_id = node_mapping.build_element_id_index(mapping.nodes_by_id, {1: "urn:x"})

    # The indexed spelling resolves through the raw index, the expanded one through the
    # expanded index; both canonical forms point at the same element.
    assert by_node_id["ns=1;s=Temp"] == element_id
    assert by_expanded_node_id["nsu=urn:x;s=Temp"] == element_id
    assert "nsu=urn:x;s=Temp" not in by_node_id


def test_build_element_id_index_keeps_unresolved_and_rejects_malformed_canonical_ids() -> None:
    unresolved = ModelNode(
        id="unresolved",
        name="Unresolved",
        kind="asset",
        type=None,
        children=[],
        source_node_id="ns=9;i=7",
        metadata={"uaNodeId": "ns=9;i=7", "expandedNodeId": "ns=9;i=8"},
    )
    malformed = ModelNode(
        id="malformed",
        name="Malformed",
        kind="asset",
        type=None,
        children=[],
        source_node_id="ns=9;i=not-a-number",
        metadata={"uaNodeId": "ns=9;i=not-a-number", "expandedNodeId": "nsu=urn:x;i=invalid"},
    )

    by_node_id, by_expanded_node_id = node_mapping.build_element_id_index(
        {unresolved.id: unresolved, malformed.id: malformed}, {}
    )

    assert by_node_id == {"ns=9;i=7": "unresolved", "ns=9;i=not-a-number": "malformed"}
    assert by_expanded_node_id == {"ns=9;i=8": "unresolved", "nsu=urn:x;i=invalid": "malformed"}
