from __future__ import annotations

from typing import cast

import pytest
from fastapi.testclient import TestClient

from i3x_server.domain.ports.opcua import OpcUaClientProtocol, OpcUaNamespaceInfo, OpcUaNodeInfo, OpcUaReferenceInfo
from i3x_server.model.builder import ModelBuilder
from i3x_server.schemas.state import BuildResult
from tests.conftest import fastapi_app


def _node(name: str, *references: OpcUaReferenceInfo, node_class: str = "Object") -> OpcUaNodeInfo:
    return OpcUaNodeInfo(
        node_id=f"ns=2;s={name}",
        parent_node_id=None,
        browse_name=name,
        display_name=name,
        node_class=node_class,
        data_type=None,
        outgoing_references=list(references),
    )


def _ref(target: str, reference_id: str, name: str, inverse: str | None = None) -> OpcUaReferenceInfo:
    return OpcUaReferenceInfo(
        target_node_id=f"ns=2;s={target}",
        reference_type_id=reference_id,
        reference_browse_name=name,
        reference_inverse_name=inverse,
    )


class _Client:
    def __init__(self, nodes: list[OpcUaNodeInfo], supertypes: dict[str, list[str]] | None = None) -> None:
        self.nodes = nodes
        self.supertypes = supertypes or {}

    async def browse_tree(self) -> list[OpcUaNodeInfo]:
        return self.nodes

    async def get_namespace_infos(self) -> list[OpcUaNamespaceInfo]:
        return [
            OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="OPC UA"),
            OpcUaNamespaceInfo(uri="urn:server", display_name="Server"),
            OpcUaNamespaceInfo(uri="urn:test", display_name="Test"),
        ]

    async def resolve_reference_type_supertype_browse_names(self, reference_id: str) -> list[str]:
        return self.supertypes.get(reference_id, [])


async def _build(nodes: list[OpcUaNodeInfo], supertypes: dict[str, list[str]] | None = None) -> BuildResult:
    return await ModelBuilder(cast(OpcUaClientProtocol, _Client(nodes, supertypes))).build()


def _relationship_id(model: BuildResult, member_name: str) -> str:
    matches = [
        relationship_id
        for relationship_id, display_name in model.graph_relationship_display_name_by_id.items()
        if display_name == member_name and relationship_id in model.graph_relationship_names
    ]
    assert len(matches) == 1, (member_name, matches)
    return matches[0]


@pytest.mark.asyncio
async def test_has_event_source_builds_hierarchy_while_has_condition_stays_graph_only() -> None:
    model = await _build(
        [
            _node(
                "Temperature",
                _ref("LimitAlarm", "i=36", "HasEventSource", "EventSourceOf"),
                _ref("LimitAlarm", "i=9006", "HasCondition", "IsConditionOf"),
                _ref("DeviationAlarm", "i=36", "HasEventSource", "EventSourceOf"),
                _ref("DeviationAlarm", "i=9006", "HasCondition", "IsConditionOf"),
            ),
            _node("LimitAlarm"),
            _node("DeviationAlarm"),
        ],
        {"i=9006": ["NonHierarchicalReferences"]},
    )
    temperature = model.node_id_by_name["Temperature"]
    event_source_id = _relationship_id(model, "HasEventSource")
    condition_id = _relationship_id(model, "HasCondition")
    for name in ("LimitAlarm", "DeviationAlarm"):
        alarm = model.node_id_by_name[name]
        assert model.nodes_by_id[alarm].parent_id == temperature
        assert model.hierarchy_parent_by_id[alarm] == temperature
        assert alarm not in model.root_ids
        assert (event_source_id, alarm) in model.graph_related_by_id[temperature]
        assert (condition_id, alarm) in model.graph_related_by_id[temperature]


@pytest.mark.asyncio
async def test_event_source_edges_are_exposed_in_both_hierarchy_and_graph(client: TestClient) -> None:
    model = await _build(
        [
            _node(
                "Temperature",
                _ref("Alarm", "i=36", "HasEventSource", "EventSourceOf"),
                _ref("Alarm", "i=9006", "HasCondition", "IsConditionOf"),
            ),
            _node("Alarm"),
        ],
        {"i=9006": ["NonHierarchicalReferences"]},
    )
    fastapi_app(client).state.model_cache = model
    temperature = model.node_id_by_name["Temperature"]
    alarm = model.node_id_by_name["Alarm"]

    roots = client.get("/v1/objects", params={"root": "true"})
    assert roots.status_code == 200
    assert {item["elementId"] for item in roots.json()["result"]} == {temperature}
    objects = client.post("/v1/objects/list", json={"elementIds": [alarm]})
    assert objects.status_code == 200
    assert objects.json()["results"][0]["result"]["parentId"] == temperature
    related = client.post("/v1/objects/related", json={"elementIds": [temperature]})
    assert related.status_code == 200
    edges = related.json()["results"][0]["result"]
    assert {(item["sourceRelationship"], item["relationshipPlane"], item["object"]["elementId"]) for item in edges} == {
        ("HasChildren", "hierarchy", alarm),
        (_relationship_id(model, "HasEventSource"), "opcuaGraph", alarm),
        (_relationship_id(model, "HasCondition"), "opcuaGraph", alarm),
    }


@pytest.mark.asyncio
async def test_event_source_edges_do_not_replace_semantically_mapped_parents() -> None:
    model = await _build(
        [
            _node("Events", _ref("Alarm", "i=36", "HasEventSource"), _ref("Variable", "i=36", "HasEventSource")),
            _node("Owner", _ref("Alarm", "i=47", "HasComponent"), _ref("Variable", "i=46", "HasProperty")),
            _node("Alarm"),
            _node("Variable", node_class="Variable"),
        ]
    )
    owner = model.node_id_by_name["Owner"]
    events = model.node_id_by_name["Events"]
    alarm = model.node_id_by_name["Alarm"]
    variable = model.node_id_by_name["Variable"]
    assert model.hierarchy_parent_by_id[alarm] == owner
    assert model.composition_parent_by_id[variable] == owner
    assert model.hierarchy_parent_by_id[variable] == events
    assert model.nodes_by_id[variable].parent_id == events
    event_source_id = _relationship_id(model, "HasEventSource")
    assert (event_source_id, alarm) in model.graph_related_by_id[events]
    assert (event_source_id, variable) in model.graph_related_by_id[events]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reference_id", "name", "supertypes", "hierarchy"),
    [
        ("ns=0;i=48", "HasNotifier", [], False),
        ("nsu=http://opcfoundation.org/UA/;i=36", "HasEventSource", [], True),
        ("ns=2;i=1234", "VendorEventSource", ["HasEventSource", "HierarchicalReferences"], True),
    ],
)
async def test_event_source_family_references_remain_original_graph_edges(
    reference_id: str, name: str, supertypes: list[str], hierarchy: bool
) -> None:
    model = await _build(
        [_node("Source", _ref("Target", reference_id, name)), _node("Target")], {reference_id: supertypes}
    )
    source = model.node_id_by_name["Source"]
    target = model.node_id_by_name["Target"]
    relationship_id = _relationship_id(model, name)
    if hierarchy:
        assert model.hierarchy_parent_by_id[target] == source
        assert model.nodes_by_id[target].parent_id == source
    else:
        assert target not in model.hierarchy_parent_by_id
    assert (relationship_id, target) in model.graph_related_by_id[source]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reference_id", "name", "supertypes", "hierarchy"),
    [
        ("i=9006", "HasCondition", ["NonHierarchicalReferences"], False),
        ("ns=2;i=1234", "HasEventSource", [], True),
        ("ns=2;i=1234", "HasEventSource", ["HasEventSource", "HierarchicalReferences"], True),
        ("ns=2;i=1234", "VendorLink", ["VendorLink", "HasEventSource"], True),
        ("ns=2;i=1234", "VendorLink", ["HasEventSource", "NonHierarchicalReferences", "HierarchicalReferences"], False),
    ],
)
async def test_event_source_classification_respects_hierarchy_and_nonhierarchical_ancestry(
    reference_id: str, name: str, supertypes: list[str], hierarchy: bool
) -> None:
    model = await _build(
        [_node("Source", _ref("Target", reference_id, name)), _node("Target")], {reference_id: supertypes}
    )
    source = model.node_id_by_name["Source"]
    target = model.node_id_by_name["Target"]
    if hierarchy:
        assert model.nodes_by_id[target].parent_id == source
        assert target not in model.root_ids
        assert model.hierarchy_parent_by_id[target] == source
    else:
        assert model.nodes_by_id[target].parent_id is None
        assert target in model.root_ids
        assert target not in model.hierarchy_parent_by_id


@pytest.mark.asyncio
async def test_event_source_graph_is_preserved_for_multiple_sources() -> None:
    nodes = [
        _node("SourceB", _ref("Target", "i=36", "HasEventSource")),
        _node("SourceA", _ref("Target", "i=36", "HasEventSource")),
        _node("Target"),
    ]
    first = await _build(nodes)
    second = await _build(list(reversed(nodes)))
    target = first.node_id_by_name["Target"]
    relationship_id = _relationship_id(first, "HasEventSource")
    source_a = first.node_id_by_name["SourceA"]
    source_b = first.node_id_by_name["SourceB"]
    assert target not in first.hierarchy_parent_by_id
    assert (relationship_id, target) in first.graph_related_by_id[source_a]
    assert (relationship_id, target) in first.graph_related_by_id[source_b]
    assert set(first.opcua_graph_edges) == set(second.opcua_graph_edges)


@pytest.mark.asyncio
async def test_event_source_edges_do_not_create_structural_cycles() -> None:
    nodes = [
        _node("A", _ref("B", "i=36", "HasEventSource")),
        _node("B", _ref("A", "i=47", "HasComponent")),
        _node("C", _ref("B", "i=36", "HasEventSource")),
    ]
    model = await _build(nodes)
    a, b, c = (model.node_id_by_name[name] for name in ("A", "B", "C"))
    event_source_id = _relationship_id(model, "HasEventSource")
    assert model.hierarchy_parent_by_id[a] == b
    assert b not in model.hierarchy_parent_by_id
    assert (event_source_id, b) in model.graph_related_by_id[a]
    assert (event_source_id, b) in model.graph_related_by_id[c]


@pytest.mark.asyncio
async def test_event_source_hierarchy_rejects_composition_that_would_create_cycle() -> None:
    model = await _build(
        [
            _node("A", _ref("B", "i=46", "HasProperty")),
            _node("B", _ref("A", "i=36", "HasEventSource"), node_class="Variable"),
        ]
    )
    a, b = (model.node_id_by_name[name] for name in ("A", "B"))
    assert model.hierarchy_parent_by_id[a] == b
    assert model.nodes_by_id[a].parent_id == b
    assert b not in model.composition_parent_by_id
    assert any(
        decision.status == "rejected_cycle" and decision.plane == "composition"
        for decision in model.i3x_semantic_decisions
    )
    event_source_id = _relationship_id(model, "HasEventSource")
    assert (event_source_id, a) in model.graph_related_by_id[b]


@pytest.mark.asyncio
async def test_reciprocal_event_source_edges_remain_acyclic_and_deterministic() -> None:
    nodes = [
        _node("A", _ref("B", "i=36", "HasEventSource")),
        _node("B", _ref("A", "i=36", "HasEventSource")),
    ]
    first = await _build(nodes)
    second = await _build(list(reversed(nodes)))
    a, b = (first.node_id_by_name[name] for name in ("A", "B"))
    assert len(first.hierarchy_parent_by_id) == 1
    assert first.hierarchy_parent_by_id == second.hierarchy_parent_by_id
    ((child_id, parent_id),) = first.hierarchy_parent_by_id.items()
    assert {child_id, parent_id} == {a, b}
    event_source_id = _relationship_id(first, "HasEventSource")
    assert (event_source_id, b) in first.graph_related_by_id[a]
    assert (event_source_id, a) in first.graph_related_by_id[b]
