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


@pytest.mark.asyncio
async def test_event_source_fallback_adds_parent_and_preserves_graph_relationships() -> None:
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
    for name in ("LimitAlarm", "DeviationAlarm"):
        alarm = model.node_id_by_name[name]
        assert model.nodes_by_id[alarm].parent_id == temperature
        assert model.hierarchy_parent_by_id[alarm] == temperature
        assert alarm not in model.root_ids
        assert alarm in model.hierarchy_children_by_id[temperature]
        assert model.relationships_by_id[alarm]["HasParent"] == [temperature]
        assert model.relationships_by_id[alarm]["EventSourceOf"] == [temperature]
        assert model.relationships_by_id[alarm]["IsConditionOf"] == [temperature]
        assert alarm in model.relationships_by_id[temperature]["HasChildren"]
        assert alarm in model.relationships_by_id[temperature]["HasEventSource"]
        assert alarm in model.relationships_by_id[temperature]["HasCondition"]


@pytest.mark.asyncio
async def test_event_source_fallback_is_exposed_by_object_api(client: TestClient) -> None:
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
    assert {(item["sourceRelationship"], item["object"]["elementId"]) for item in edges} == {
        ("HasChildren", alarm),
        ("HasEventSource", alarm),
        ("HasCondition", alarm),
    }


@pytest.mark.asyncio
async def test_event_source_fallback_never_replaces_existing_parents() -> None:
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
    assert variable not in model.hierarchy_parent_by_id
    assert model.nodes_by_id[variable].parent_id == owner
    assert model.relationships_by_id[events]["HasEventSource"] == [alarm, variable]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reference_id", "name", "supertypes"),
    [
        ("ns=0;i=48", "HasNotifier", []),
        ("nsu=http://opcfoundation.org/UA/;i=36", "HasEventSource", []),
        ("ns=2;i=1234", "VendorEventSource", ["HasEventSource", "HierarchicalReferences"]),
    ],
)
async def test_event_source_fallback_includes_notifier_and_subtypes(
    reference_id: str, name: str, supertypes: list[str]
) -> None:
    model = await _build(
        [_node("Source", _ref("Target", reference_id, name)), _node("Target")], {reference_id: supertypes}
    )
    source = model.node_id_by_name["Source"]
    target = model.node_id_by_name["Target"]
    assert model.hierarchy_parent_by_id[target] == source
    assert model.relationships_by_id[source][name] == [target]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reference_id", "name", "supertypes"),
    [
        ("i=9006", "HasCondition", ["NonHierarchicalReferences"]),
        ("ns=2;i=1234", "HasEventSource", []),
        ("ns=2;i=1234", "HasEventSource", ["HasEventSource", "HierarchicalReferences"]),
        ("ns=2;i=1234", "VendorLink", ["VendorLink", "HasEventSource"]),
        ("ns=2;i=1234", "VendorLink", ["HasEventSource", "NonHierarchicalReferences", "HierarchicalReferences"]),
    ],
)
async def test_event_source_fallback_does_not_promote_unrelated_or_ambiguous_graph_links(
    reference_id: str, name: str, supertypes: list[str]
) -> None:
    model = await _build(
        [_node("Source", _ref("Target", reference_id, name)), _node("Target")], {reference_id: supertypes}
    )
    target = model.node_id_by_name["Target"]
    assert model.nodes_by_id[target].parent_id is None
    assert target in model.root_ids
    assert target not in model.hierarchy_parent_by_id


@pytest.mark.asyncio
async def test_event_source_fallback_is_deterministic_for_multiple_sources() -> None:
    nodes = [
        _node("SourceB", _ref("Target", "i=36", "HasEventSource")),
        _node("SourceA", _ref("Target", "i=36", "HasEventSource")),
        _node("Target"),
    ]
    first = await _build(nodes)
    second = await _build(list(reversed(nodes)))
    target = first.node_id_by_name["Target"]
    parent = first.hierarchy_parent_by_id[target]
    assert parent in {first.node_id_by_name["SourceA"], first.node_id_by_name["SourceB"]}
    assert second.hierarchy_parent_by_id[target] == parent
    assert first.relationships_by_id[first.node_id_by_name["SourceA"]]["HasEventSource"] == [target]
    assert first.relationships_by_id[first.node_id_by_name["SourceB"]]["HasEventSource"] == [target]


@pytest.mark.asyncio
async def test_event_source_fallback_skips_cycle_and_tries_next_candidate() -> None:
    nodes = [
        _node("A", _ref("B", "i=36", "HasEventSource")),
        _node("B", _ref("A", "i=47", "HasComponent")),
        _node("C", _ref("B", "i=36", "HasEventSource")),
    ]
    model = await _build(nodes)
    a, b, c = (model.node_id_by_name[name] for name in ("A", "B", "C"))
    assert model.hierarchy_parent_by_id[a] == b
    assert model.hierarchy_parent_by_id[b] == c
    assert model.relationships_by_id[a]["HasEventSource"] == [b]


@pytest.mark.asyncio
async def test_event_source_fallback_does_not_create_cycle_through_composition() -> None:
    model = await _build(
        [
            _node("A", _ref("B", "i=46", "HasProperty")),
            _node("B", _ref("A", "i=36", "HasEventSource"), node_class="Variable"),
        ]
    )
    a, b = (model.node_id_by_name[name] for name in ("A", "B"))
    assert model.composition_parent_by_id[b] == a
    assert model.nodes_by_id[a].parent_id is None
    assert model.relationships_by_id[b]["HasEventSource"] == [a]


@pytest.mark.asyncio
async def test_event_source_fallback_prevents_cycles_among_fallbacks() -> None:
    nodes = [
        _node("A", _ref("B", "i=36", "HasEventSource")),
        _node("B", _ref("A", "i=36", "HasEventSource")),
    ]
    first = await _build(nodes)
    second = await _build(list(reversed(nodes)))
    a, b = (first.node_id_by_name[name] for name in ("A", "B"))
    assert len(first.hierarchy_parent_by_id) == 1
    assert first.hierarchy_parent_by_id == second.hierarchy_parent_by_id
    assert first.relationships_by_id[a]["HasEventSource"] == [b]
    assert first.relationships_by_id[b]["HasEventSource"] == [a]
