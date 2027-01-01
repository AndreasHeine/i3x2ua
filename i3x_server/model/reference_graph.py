"""Reference-graph phase for ``ModelBuilder.build``.

Turns the browsed address space into the i3X relationship graph: identity mapping
(``expandedNodeId`` -> ``stable_i3x_id``), hierarchy/composition parent selection,
qualified graph relationship ids, and the inverse pairing required by i3X.
``builder.py`` supplies the resolved inputs (namespaces, reference supertypes, type
hierarchies, profiles) and assembles the ``BuildResult`` from the returned
:class:`GraphResult`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from i3x_server.domain.ports.opcua import (
    OpcUaNamespaceInfo,
    OpcUaNodeInfo,
    OpcUaReferenceTypeInfo,
    OpcUaTypeDefinitionInfo,
)
from i3x_server.domain.utils import (
    expanded_node_id,
    namespace_uri_from_expanded_node_id,
    synthetic_opcua_inverse_id,
    synthetic_opcua_inverse_name,
)
from i3x_server.model.mapper import classify_opcua_reference_with_confidence, infer_kind, stable_i3x_id
from i3x_server.model.semantic_profiles import forced_relationship_class_for_node
from i3x_server.schemas.state import I3xSemanticDecision, OpcUaGraphEdge

if TYPE_CHECKING:
    from i3x_server.model.semantic_profiles import ResolvedProfileSet


@dataclass(slots=True)
class GraphResult:
    """Everything the graph phase derives for the node mapping and ``BuildResult``.

    Keys are OPC UA source node ids where the phase works before mapping (``*_by_source``)
    and i3X element ids afterwards (``*_by_id``).
    """

    identity_node_id_by_source: dict[str, str]
    mapped_id_by_source: dict[str, str]
    hierarchy_parent_by_id: dict[str, str]
    composition_parent_by_id: dict[str, str]
    hierarchy_children_by_id: dict[str, list[str]]
    composition_children_by_id: dict[str, list[str]]
    graph_related_by_id: dict[str, list[tuple[str, str]]]
    graph_relationship_names: set[str]
    graph_relationship_namespace_by_id: dict[str, str]
    graph_relationship_display_name_by_id: dict[str, str]
    graph_relationship_browse_name_by_id: dict[str, str]
    graph_relationship_inverse_by_id: dict[str, str]
    graph_relationship_inverse_name_by_id: dict[str, str | None]
    opcua_graph_edges: tuple[OpcUaGraphEdge, ...]
    i3x_semantic_decisions: tuple[I3xSemanticDecision, ...]


def _hierarchy_relationship_priority(reference_name: str | None) -> int:
    normalized = reference_name.lower().strip() if isinstance(reference_name, str) else ""
    if normalized == "organizes":
        return 0
    if normalized == "hascomponent":
        return 1
    if normalized == "hasorderedcomponent":
        return 2
    return 99


def _would_create_parent_cycle(
    child_id: str,
    parent_id: str,
    hierarchy_parent_by_id: dict[str, str],
    composition_parent_by_id: dict[str, str],
) -> bool:
    """Follow the same hierarchy-first parent selection used by the mapped nodes."""
    seen: set[str] = set()
    current: str | None = parent_id
    while current is not None:
        if current == child_id or current in seen:
            return True
        seen.add(current)
        current = hierarchy_parent_by_id.get(current) or composition_parent_by_id.get(current)
    return False


def build_reference_graph(
    *,
    opc_nodes: list[OpcUaNodeInfo],
    by_source_node: dict[str, OpcUaNodeInfo],
    namespace_infos: list[OpcUaNamespaceInfo],
    reference_type_declarations: list[OpcUaReferenceTypeInfo] | None = None,
    reference_supertypes_by_id: dict[str, list[str]],
    type_definition_hierarchy_by_id: dict[str, tuple[OpcUaTypeDefinitionInfo, ...]],
    active_profiles_by_source: dict[str, ResolvedProfileSet],
) -> GraphResult:
    """Build independent OPC UA source-graph and native i3X projections.

    Source edges are recorded before, and independently from, semantic classification. The
    semantic profiles only affect the native hierarchy/composition projections.
    """
    child_sources_by_parent: dict[str, list[str]] = {}
    for node in opc_nodes:
        if node.parent_node_id is not None:
            child_sources_by_parent.setdefault(node.parent_node_id, []).append(node.node_id)

    identity_node_id_by_source = {
        source_id: expanded_node_id(node.node_id, namespace_infos) for source_id, node in by_source_node.items()
    }
    mapped_id_by_source = {
        source_id: stable_i3x_id(identity_node_id_by_source[source_id], infer_kind(node))
        for source_id, node in by_source_node.items()
    }
    # Canonical ReferenceType identity is its ExpandedNodeId. BrowseName and InverseName are
    # metadata, never identity. One node with inconsistent browse metadata is kept under its
    # canonical ID and resolved deterministically rather than duplicating the type.
    type_metadata: dict[str, tuple[str, str]] = {}
    inverse_member_by_id: dict[str, str] = {}
    source_edges: list[OpcUaGraphEdge] = []
    observed_edges: list[tuple[str, str, str]] = []
    seen_source_edges: set[tuple[str, str, str]] = set()
    hierarchy_candidates: dict[str, list[tuple[int, str, str, str | None]]] = {}
    composition_candidates: dict[str, list[tuple[int, str, str, str | None]]] = {}
    decisions: list[I3xSemanticDecision] = []

    for source_id, source_node in by_source_node.items():
        entries: list[tuple[str, str | None, str | None, str | None, bool]] = []
        outgoing = getattr(source_node, "outgoing_references", [])
        if outgoing:
            for reference in outgoing:
                target_id = getattr(reference, "target_node_id", None)
                if isinstance(target_id, str):
                    entries.append(
                        (
                            target_id,
                            getattr(reference, "reference_type_id", None),
                            getattr(reference, "reference_browse_name", None),
                            getattr(reference, "reference_inverse_name", None),
                            bool(getattr(reference, "is_forward", True)),
                        )
                    )
        else:
            for child_source_id in child_sources_by_parent.get(source_id, []):
                child = by_source_node[child_source_id]
                name = "HasProperty" if child.node_class == "Variable" else "Organizes"
                # This is a discovery-tree fallback, not an OPC UA ReferenceDescription.
                entries.append((child_source_id, None, name, None, True))

        for target_source_id, reference_type_id, browse_name, inverse_name, is_forward in entries:
            edge_id: str | None = None
            expanded_reference_type_id: str | None = None
            namespace_uri: str | None = None
            member_name = browse_name or reference_type_id or "UnknownReferenceType"
            if isinstance(reference_type_id, str) and reference_type_id:
                expanded_reference_type_id = expanded_node_id(reference_type_id, namespace_infos)
                namespace_uri = namespace_uri_from_expanded_node_id(expanded_reference_type_id)
                prior = type_metadata.get(expanded_reference_type_id)
                candidate = (namespace_uri or "", member_name)
                if prior is None or candidate < prior:
                    type_metadata[expanded_reference_type_id] = candidate
                member_name = type_metadata[expanded_reference_type_id][1]
                if inverse_name:
                    previous_inverse = inverse_member_by_id.get(expanded_reference_type_id)
                    if previous_inverse is None or inverse_name < previous_inverse:
                        inverse_member_by_id[expanded_reference_type_id] = inverse_name

                canonical_source_id, canonical_target_id = (
                    (source_id, target_source_id) if is_forward else (target_source_id, source_id)
                )
                dedupe_key = (canonical_source_id, canonical_target_id, expanded_reference_type_id)
                if dedupe_key in seen_source_edges:
                    continue
                seen_source_edges.add(dedupe_key)
                source_expanded_id = expanded_node_id(canonical_source_id, namespace_infos)
                target_expanded_id = expanded_node_id(canonical_target_id, namespace_infos)
                edge_id = f"{source_expanded_id}|{expanded_reference_type_id}|{target_expanded_id}"
                source_edges.append(
                    OpcUaGraphEdge(
                        edge_id=edge_id,
                        source_node_id=canonical_source_id,
                        target_node_id=canonical_target_id,
                        reference_type_id=reference_type_id,
                        reference_browse_name=member_name,
                        reference_type_namespace_uri=namespace_uri,
                        expanded_source_node_id=source_expanded_id,
                        expanded_target_node_id=target_expanded_id,
                        expanded_reference_type_id=expanded_reference_type_id,
                        inverse_reference_browse_name=inverse_member_by_id.get(expanded_reference_type_id),
                    )
                )
                observed_edges.append((canonical_source_id, canonical_target_id, expanded_reference_type_id))

            # Semantic interpretation is deliberately separate from source edge preservation.
            semantic_source_id, semantic_target_id = (
                (source_id, target_source_id) if is_forward else (target_source_id, source_id)
            )
            semantic_source_node = by_source_node.get(semantic_source_id)
            semantic_target_node = by_source_node.get(semantic_target_id)
            if semantic_source_node is None or semantic_target_node is None:
                if edge_id is not None:
                    decisions.append(
                        I3xSemanticDecision(
                            source_edge_id=edge_id,
                            plane="none",
                            relationship_id=expanded_reference_type_id or member_name,
                            status="unresolved_endpoint",
                            diagnostic="An endpoint is outside the discovered node scope; source edge retained.",
                        )
                    )
                continue

            semantic_source_profile = active_profiles_by_source.get(semantic_source_id)
            classification, _confidence = classify_opcua_reference_with_confidence(
                reference_type_node_id=reference_type_id,
                reference_browse_name=member_name,
                supertype_browse_names=reference_supertypes_by_id.get(reference_type_id or ""),
                target_node_class=semantic_target_node.node_class,
                profiles=semantic_source_profile.profiles if semantic_source_profile else (),
            )
            forced = forced_relationship_class_for_node(
                semantic_target_node,
                active_profiles_by_source.get(semantic_target_id),
                type_definition_hierarchy_by_id.get(semantic_target_node.type_definition_id or "", ()),
            )
            if forced is not None:
                classification = forced
            semantic_child_id = mapped_id_by_source[semantic_target_id]
            semantic_edge_id = edge_id or (f"tree-fallback|{semantic_source_id}|{semantic_target_id}|{member_name}")
            decision_plane = "none"
            relationship_member = member_name
            if classification == "hierarchy":
                decision_plane = "hierarchy"
                relationship_member = "HasChildren"
                hierarchy_candidates.setdefault(semantic_child_id, []).append(
                    (
                        _hierarchy_relationship_priority(member_name),
                        semantic_source_id,
                        member_name,
                        semantic_edge_id,
                    )
                )
            elif classification == "composition":
                decision_plane = "composition"
                relationship_member = "HasComponent"
                composition_candidates.setdefault(semantic_child_id, []).append(
                    (
                        _hierarchy_relationship_priority(member_name),
                        semantic_source_id,
                        member_name,
                        semantic_edge_id,
                    )
                )
            if decision_plane == "none":
                decisions.append(
                    I3xSemanticDecision(
                        source_edge_id=semantic_edge_id,
                        plane="none",
                        relationship_id=relationship_member,
                        status="graph_only",
                        mapping_rule_id="semantic-profile-classification",
                    )
                )

    # Resolve at most one hierarchy/composition parent per child deterministically. Cyclic
    # candidates are rejected with a diagnostic; source edges above remain untouched.
    hierarchy_parent_by_id: dict[str, str] = {}
    composition_parent_by_id: dict[str, str] = {}
    hierarchy_children_by_id: dict[str, list[str]] = {element_id: [] for element_id in mapped_id_by_source.values()}
    composition_children_by_id: dict[str, list[str]] = {element_id: [] for element_id in mapped_id_by_source.values()}

    source_id_by_mapped_id = {mapped_id: source_id for source_id, mapped_id in mapped_id_by_source.items()}

    def discovered_parent_candidate(
        child_id: str,
        best_candidates: list[tuple[int, str, str, str | None]],
    ) -> tuple[int, str, str, str | None] | None:
        child_source_id = source_id_by_mapped_id[child_id]
        discovered_parent_id = by_source_node[child_source_id].parent_node_id
        if discovered_parent_id is None:
            return None
        matching_parents = [
            parent_candidate for parent_candidate in best_candidates if parent_candidate[1] == discovered_parent_id
        ]
        return matching_parents[0] if matching_parents else None

    for child_id in sorted(hierarchy_candidates):
        candidates = sorted(hierarchy_candidates[child_id], key=lambda item: (item[0], item[1], item[2]))
        best_priority = candidates[0][0]
        best_candidates = [parent_candidate for parent_candidate in candidates if parent_candidate[0] == best_priority]
        if len(best_candidates) != 1:
            discovered_parent = discovered_parent_candidate(child_id, best_candidates)
            if discovered_parent is not None:
                for parent_candidate in best_candidates:
                    if parent_candidate[1] == discovered_parent[1]:
                        if parent_candidate != discovered_parent:
                            decisions.append(
                                I3xSemanticDecision(
                                    source_edge_id=parent_candidate[3] or "",
                                    plane="hierarchy",
                                    relationship_id="HasChildren",
                                    status="mapped",
                                    mapping_rule_id="semantic-profile-classification",
                                )
                            )
                        continue
                    _priority, _parent_source_id, member_name, source_edge_id = parent_candidate
                    decisions.append(
                        I3xSemanticDecision(
                            source_edge_id=source_edge_id or "",
                            plane="hierarchy",
                            relationship_id="HasChildren",
                            status="rejected_conflict",
                            diagnostic=(
                                f"Rejected {member_name!r}: the discovered browse parent "
                                "selects a different equally prioritized parent."
                            ),
                        )
                    )
                candidates = [discovered_parent] + [
                    parent_candidate for parent_candidate in candidates if parent_candidate[0] != best_priority
                ]
                best_candidates = [discovered_parent]
            else:
                for _priority, _parent_source_id, member_name, source_edge_id in candidates:
                    is_conflict = _priority == best_priority
                    decisions.append(
                        I3xSemanticDecision(
                            source_edge_id=source_edge_id or "",
                            plane="hierarchy",
                            relationship_id="HasChildren",
                            status="rejected_conflict" if is_conflict else "rejected_lower_priority",
                            diagnostic=f"Rejected {member_name!r}: {len(best_candidates)} equally prioritized parents."
                            if is_conflict
                            else f"Rejected {member_name!r}: lower hierarchy priority than conflicting candidates.",
                        )
                    )
                continue
        selected_parent = False
        for candidate_index, (
            candidate_priority,
            parent_source_id,
            member_name,
            source_edge_id,
        ) in enumerate(candidates):
            parent_id = mapped_id_by_source[parent_source_id]
            if _would_create_parent_cycle(child_id, parent_id, hierarchy_parent_by_id, composition_parent_by_id):
                decisions.append(
                    I3xSemanticDecision(
                        source_edge_id=source_edge_id or "",
                        plane="hierarchy",
                        relationship_id="HasChildren",
                        status="rejected_cycle",
                        diagnostic=f"Rejected {member_name!r}: would create a hierarchy cycle.",
                    )
                )
                continue
            hierarchy_parent_by_id[child_id] = parent_id
            hierarchy_children_by_id.setdefault(parent_id, []).append(child_id)
            decisions.append(
                I3xSemanticDecision(
                    source_edge_id=source_edge_id or "",
                    plane="hierarchy",
                    relationship_id="HasChildren",
                    status="mapped",
                    mapping_rule_id=(
                        "semantic-profile-classification"
                        if candidate_priority == best_priority
                        else "cycle-safe-priority-fallback"
                    ),
                )
            )
            selected_parent = True
            for _lower_priority, _lower_parent, lower_name, lower_edge_id in candidates[candidate_index + 1 :]:
                decisions.append(
                    I3xSemanticDecision(
                        source_edge_id=lower_edge_id or "",
                        plane="hierarchy",
                        relationship_id="HasChildren",
                        status="rejected_lower_priority",
                        diagnostic=f"Rejected {lower_name!r}: lower hierarchy priority than selected parent.",
                    )
                )
            break
        if not selected_parent:
            continue

    for child_id in sorted(composition_candidates):
        candidates = sorted(composition_candidates[child_id], key=lambda item: (item[0], item[1], item[2]))
        best_priority = candidates[0][0]
        best_candidates = [parent_candidate for parent_candidate in candidates if parent_candidate[0] == best_priority]
        if len(best_candidates) != 1:
            discovered_parent = discovered_parent_candidate(child_id, best_candidates)
            if discovered_parent is not None:
                for parent_candidate in best_candidates:
                    if parent_candidate[1] == discovered_parent[1]:
                        if parent_candidate != discovered_parent:
                            decisions.append(
                                I3xSemanticDecision(
                                    source_edge_id=parent_candidate[3] or "",
                                    plane="composition",
                                    relationship_id="HasComponent",
                                    status="mapped",
                                    mapping_rule_id="semantic-profile-classification",
                                )
                            )
                        continue
                    _priority, _parent_source_id, member_name, source_edge_id = parent_candidate
                    decisions.append(
                        I3xSemanticDecision(
                            source_edge_id=source_edge_id or "",
                            plane="composition",
                            relationship_id="HasComponent",
                            status="rejected_conflict",
                            diagnostic=(
                                f"Rejected {member_name!r}: the discovered browse parent "
                                "selects a different equally prioritized parent."
                            ),
                        )
                    )
                candidates = [discovered_parent] + [
                    parent_candidate for parent_candidate in candidates if parent_candidate[0] != best_priority
                ]
                best_candidates = [discovered_parent]
            else:
                for _priority, _parent_source_id, member_name, source_edge_id in candidates:
                    is_conflict = _priority == best_priority
                    decisions.append(
                        I3xSemanticDecision(
                            source_edge_id=source_edge_id or "",
                            plane="composition",
                            relationship_id="HasComponent",
                            status="rejected_conflict" if is_conflict else "rejected_lower_priority",
                            diagnostic=f"Rejected {member_name!r}: {len(best_candidates)} equally prioritized parents."
                            if is_conflict
                            else f"Rejected {member_name!r}: lower composition priority than conflicting candidates.",
                        )
                    )
                continue
        selected_parent = False
        for candidate_index, (
            candidate_priority,
            parent_source_id,
            member_name,
            source_edge_id,
        ) in enumerate(candidates):
            parent_id = mapped_id_by_source[parent_source_id]
            if _would_create_parent_cycle(child_id, parent_id, hierarchy_parent_by_id, composition_parent_by_id):
                decisions.append(
                    I3xSemanticDecision(
                        source_edge_id=source_edge_id or "",
                        plane="composition",
                        relationship_id="HasComponent",
                        status="rejected_cycle",
                        diagnostic=f"Rejected {member_name!r}: would create an ownership cycle.",
                    )
                )
                continue
            composition_parent_by_id[child_id] = parent_id
            composition_children_by_id.setdefault(parent_id, []).append(child_id)
            decisions.append(
                I3xSemanticDecision(
                    source_edge_id=source_edge_id or "",
                    plane="composition",
                    relationship_id="HasComponent",
                    status="mapped",
                    mapping_rule_id=(
                        "semantic-profile-classification"
                        if candidate_priority == best_priority
                        else "cycle-safe-priority-fallback"
                    ),
                )
            )
            selected_parent = True
            for _lower_priority, _lower_parent, lower_name, lower_edge_id in candidates[candidate_index + 1 :]:
                decisions.append(
                    I3xSemanticDecision(
                        source_edge_id=lower_edge_id or "",
                        plane="composition",
                        relationship_id="HasComponent",
                        status="rejected_lower_priority",
                        diagnostic=f"Rejected {lower_name!r}: lower composition priority than selected parent.",
                    )
                )
            break
        if not selected_parent:
            continue

    # Pair reciprocal OPC UA ReferenceTypes by their declared BrowseName/InverseName. When no
    # reciprocal node exists, register a stable synthetic i3X inverse so reverse traversal and
    # RelationshipType.reverseOf still reference a registered elementId.
    declaration_by_id: dict[str, OpcUaReferenceTypeInfo] = {}
    for declaration_info in reference_type_declarations or ():
        declaration_id = expanded_node_id(
            declaration_info.expanded_node_id or declaration_info.node_id, namespace_infos
        )
        declaration_by_id[declaration_id] = declaration_info

    inverse_by_id: dict[str, str] = {}
    inverse_name_by_id: dict[str, str | None] = {}

    def browse_name_for(type_id: str) -> str | None:
        declaration = declaration_by_id.get(type_id)
        if declaration is not None:
            return declaration.browse_name
        metadata = type_metadata.get(type_id)
        return metadata[1] if metadata is not None else None

    def inverse_name_for(type_id: str) -> str | None:
        declaration = declaration_by_id.get(type_id)
        if declaration is not None and declaration.inverse_name:
            return declaration.inverse_name
        return inverse_member_by_id.get(type_id)

    for type_id in sorted(tuple(type_metadata)):
        namespace, member = type_metadata[type_id]
        inverse_member = inverse_name_for(type_id)
        inverse_name_by_id[type_id] = inverse_member
        if type_id in inverse_by_id:
            continue

        inverse_candidates = {
            candidate_id
            for candidate_id in set(declaration_by_id) | set(type_metadata)
            if candidate_id != type_id
            and browse_name_for(candidate_id) == inverse_member
            and inverse_name_for(candidate_id) == member
        }
        if len(inverse_candidates) == 1:
            inverse_type_id = next(iter(inverse_candidates))
            inverse_declaration = declaration_by_id.get(inverse_type_id)
            if inverse_declaration is not None:
                inverse_namespace = inverse_declaration.namespace_uri
                inverse_member_name = inverse_declaration.browse_name
            else:
                inverse_namespace = namespace_uri_from_expanded_node_id(inverse_type_id)
                inverse_member_name = browse_name_for(inverse_type_id) or member
            inverse_inverse_name = inverse_name_for(inverse_type_id)
            reciprocal_candidates = {
                candidate_id
                for candidate_id in set(declaration_by_id) | set(type_metadata)
                if candidate_id != inverse_type_id
                and browse_name_for(candidate_id) == inverse_inverse_name
                and inverse_name_for(candidate_id) == inverse_member_name
            }
            if reciprocal_candidates == {type_id}:
                type_metadata[inverse_type_id] = (inverse_namespace or namespace, inverse_member_name)
                inverse_by_id[type_id] = inverse_type_id
                inverse_by_id[inverse_type_id] = type_id
                inverse_name_by_id[inverse_type_id] = inverse_inverse_name
            else:
                inverse_type_id = synthetic_opcua_inverse_id(type_id)
                synthetic_member_name = synthetic_opcua_inverse_name(member, inverse_member)
                type_metadata[inverse_type_id] = (namespace, synthetic_member_name)
                inverse_by_id[type_id] = inverse_type_id
                inverse_by_id[inverse_type_id] = type_id
                inverse_name_by_id[inverse_type_id] = member
        else:
            inverse_type_id = synthetic_opcua_inverse_id(type_id)
            synthetic_member_name = synthetic_opcua_inverse_name(member, inverse_member)
            type_metadata[inverse_type_id] = (namespace, synthetic_member_name)
            inverse_by_id[type_id] = inverse_type_id
            inverse_by_id[inverse_type_id] = type_id
            inverse_name_by_id[inverse_type_id] = member

    for type_id in type_metadata:
        inverse_by_id.setdefault(type_id, type_id)
        inverse_name_by_id.setdefault(type_id, inverse_member_by_id.get(type_id))

    graph_relationship_namespace_by_id = {type_id: namespace for type_id, (namespace, _) in type_metadata.items()}
    graph_relationship_browse_name_by_id = {type_id: member for type_id, (_, member) in type_metadata.items()}
    graph_relationship_display_name_by_id = {
        type_id: (declaration_by_id[type_id].display_name or member if type_id in declaration_by_id else member)
        for type_id, (_namespace, member) in type_metadata.items()
    }
    graph_relationship_names = set(type_metadata)
    graph_relationship_inverse_by_id = inverse_by_id

    # A traversal adjacency is a node-oriented view of the preserved source edges. Reverse
    # traversal uses a declared inverse ReferenceType when available, otherwise the same
    # canonical ReferenceType identity with its InverseName retained separately.
    graph_related_by_id: dict[str, list[tuple[str, str]]] = {
        element_id: [] for element_id in mapped_id_by_source.values()
    }
    for source_id, target_source_id, type_id in observed_edges:
        if source_id not in mapped_id_by_source or target_source_id not in mapped_id_by_source:
            continue
        source_element_id = mapped_id_by_source[source_id]
        target_element_id = mapped_id_by_source[target_source_id]
        graph_related_by_id[source_element_id].append((type_id, target_element_id))
        graph_related_by_id[target_element_id].append((graph_relationship_inverse_by_id[type_id], source_element_id))

    source_edges.sort(key=lambda edge: edge.edge_id)
    for edges in graph_related_by_id.values():
        edges[:] = sorted(set(edges))
    decisions.sort(key=lambda decision: (decision.source_edge_id, decision.plane, decision.status))

    return GraphResult(
        identity_node_id_by_source=identity_node_id_by_source,
        mapped_id_by_source=mapped_id_by_source,
        hierarchy_parent_by_id=hierarchy_parent_by_id,
        composition_parent_by_id=composition_parent_by_id,
        hierarchy_children_by_id=hierarchy_children_by_id,
        composition_children_by_id=composition_children_by_id,
        graph_related_by_id=graph_related_by_id,
        graph_relationship_names=graph_relationship_names,
        graph_relationship_namespace_by_id=graph_relationship_namespace_by_id,
        graph_relationship_display_name_by_id=graph_relationship_display_name_by_id,
        graph_relationship_browse_name_by_id=graph_relationship_browse_name_by_id,
        graph_relationship_inverse_by_id=graph_relationship_inverse_by_id,
        graph_relationship_inverse_name_by_id=inverse_name_by_id,
        opcua_graph_edges=tuple(source_edges),
        i3x_semantic_decisions=tuple(decisions),
    )
