"""Presentation mapping from the built i3X model onto the v1 object/object-type payloads.

The helpers here translate ``BuildResult`` planes into the contract models (object instances,
object types, relationships, namespaces). Node and namespace arithmetic is not duplicated here:
it comes from ``domain.utils``, so the API layer and the application services resolve the same
identifiers.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Literal

from i3x_server.api.v1.contracts import (
    Namespace,
    ObjectInstanceMetadata,
    ObjectInstanceResponse,
    ObjectTypeResponse,
    RelatedObjectResult,
    RelationshipType,
)
from i3x_server.application.ports.opcua import (
    OpcUaDataTypeSchemaMetadata,
    OpcUaNamespaceInfo,
    OpcUaObjectTypeInfo,
)
from i3x_server.application.services.model_query import _relationship_type_items as _model_relationship_type_items
from i3x_server.domain.utils import (
    I3X_NAMESPACE_URI,
    I3X_UNKNOWN_NAMESPACE_URI,
    canonical_namespace_uri,
    expanded_node_id,
    is_null_opcua_type_node_id,
    namespace_display_name,
    namespace_uri_for_node_id,
    namespace_uri_from_expanded_node_id,
    normalize_namespace_uri,
)
from i3x_server.schemas.i3x import ModelNode
from i3x_server.schemas.objecttype_schema import build_object_type_schema
from i3x_server.schemas.state import BuildResult


def _is_opcua_node_id(value: str) -> bool:
    """Whether a string is an OPC UA node id (``nsu=`` or an identifier form, with ``ns=`` optional)."""
    if value.startswith("nsu="):
        return True
    return bool(re.match(r"^(?:ns=\d+;)?[isgb]=.+$", value, flags=re.IGNORECASE))


def _to_namespace(item: OpcUaNamespaceInfo) -> Namespace:
    """Namespace response model for an upstream namespace definition."""
    return Namespace(uri=item.uri, displayName=namespace_display_name(item))


def _to_element_id(name: str) -> str:
    """i3X element id for a type name (``PumpUnitType`` becomes ``pump-unit-type``)."""
    normalized = re.sub(r"Type$", "-type", name)
    split = re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", normalized)
    lowered = split.replace("_", "-").lower()
    compact = re.sub(r"-+", "-", lowered).strip("-")
    return compact or "unknown-type"


def _to_urn_token(value: str) -> str:
    """Lowercase, hyphen-separated URN token; anything non-alphanumeric collapses to ``-``."""
    lowered = value.lower()
    token = re.sub(r"[^a-z0-9]+", "-", lowered).strip("-")
    return token or "unknown"


def _server_uri_for_namespace_infos(namespace_infos: list[OpcUaNamespaceInfo]) -> str:
    """Server URI the namespaces declare, or ``unknown-server`` when none carries one."""
    for item in namespace_infos:
        if isinstance(item.server_uri, str) and item.server_uri.strip():
            return item.server_uri.strip()
    return "unknown-server"


def _namespace_version_for_uri(namespace_uri: str, namespace_infos: list[OpcUaNamespaceInfo]) -> str:
    """Version the server declares for a namespace URI, or ``unknown-version``."""
    normalized_uri = normalize_namespace_uri(namespace_uri)
    for item in namespace_infos:
        if normalize_namespace_uri(item.uri) == normalized_uri:
            if isinstance(item.namespace_version, str) and item.namespace_version.strip():
                return item.namespace_version.strip()
            break
    return "unknown-version"


def _server_uri_token(server_uri: str) -> str:
    """URN token for the server URI, with the ``urn:`` prefix removed."""
    normalized = re.sub(r"^urn:", "", server_uri.strip(), flags=re.IGNORECASE)
    return _to_urn_token(normalized)


def _object_type_element_id(
    item: OpcUaObjectTypeInfo,
    namespace_uri: str,
    server_uri: str,
    namespace_version: str,
) -> str:
    """Element id of a listed object type: server, namespace, version, browse name, node id.

    The shape is shared with :func:`_virtual_object_type_element_id` so served types look the
    same whether or not the server listed them.
    """
    return ":".join(
        [
            "urn",
            _server_uri_token(server_uri),
            "objecttype",
            _to_urn_token(namespace_uri),
            f"v-{_to_urn_token(namespace_version)}",
            _to_urn_token(item.browse_name),
            _to_urn_token(item.node_id.split(";", 1)[-1]),
        ]
    )


def _virtual_object_type_element_id(
    namespace_uri: str,
    display_name: str,
    source_type_id: str,
    server_uri: str,
    namespace_version: str,
) -> str:
    """Element id for a type the server did not list; the browse name slot holds the display name."""
    return ":".join(
        [
            "urn",
            _server_uri_token(server_uri),
            "objecttype",
            _to_urn_token(namespace_uri),
            f"v-{_to_urn_token(namespace_version)}",
            _to_urn_token(display_name),
            _to_urn_token(source_type_id.split(";", 1)[-1]),
        ]
    )


def _object_type_element_ids_by_node_id(
    object_types: list[OpcUaObjectTypeInfo],
    namespace_infos: list[OpcUaNamespaceInfo],
) -> dict[str, str]:
    """Element id per listed object type, keyed by its upstream node id."""
    return {
        item.node_id: _object_type_element_id(
            item,
            namespace_uri_for_node_id(item.node_id, namespace_infos),
            _server_uri_for_namespace_infos(namespace_infos),
            _namespace_version_for_uri(namespace_uri_for_node_id(item.node_id, namespace_infos), namespace_infos),
        )
        for item in object_types
    }


def _relationship_type_items(model: BuildResult | None = None) -> list[RelationshipType]:
    """Relationship types for the response, validated from the model's canonical items."""
    return [RelationshipType.model_validate(item) for item in _model_relationship_type_items(model)]


def _find_model_node(model: BuildResult, element_id: str) -> ModelNode | None:
    """Model node for an element id.

    The id is looked up directly, then through the element-id index built with the model (name,
    type, source node id, case-folded source node id) - clients may address an element by any of
    those. The index keeps a lookup O(1); a bulk payload of unknown ids no longer scans the model
    once per id.
    """
    node = model.nodes_by_id.get(element_id)
    if node is not None:
        return node

    node_id = model.element_id_index().get(element_id) or model.folded_source_id_index().get(element_id.lower())
    if node_id is None:
        return None
    return model.nodes_by_id.get(node_id)


def _parent_id_for_node(model: BuildResult, node_id: str) -> str | None:
    """Return only the native i3X hierarchy parent; source browse and composition are separate."""
    return model.hierarchy_parent_by_id.get(node_id)


def _hierarchy_children_for_node(model: BuildResult, node: ModelNode) -> list[str]:
    """Children in the native i3X hierarchy plane."""
    return list(model.hierarchy_children_by_id.get(node.id, []))


def _composition_children_for_node(model: BuildResult, node: ModelNode) -> list[str]:
    """Children in the composition plane, i.e. the properties a node is composed of."""
    return list(model.composition_children_by_id.get(node.id, []))


def _relationships_for_node(model: BuildResult, node: ModelNode) -> dict[str, list[str]]:
    """Merge the three explicit projections for this response; no cached mixed map is authoritative."""
    relationships: dict[str, list[str]] = {}
    hierarchy_parent = model.i3x_hierarchy_relationships.get("HasParent", {}).get(node.id, [])
    if hierarchy_parent:
        relationships["HasParent"] = hierarchy_parent
    hierarchy_children = model.i3x_hierarchy_relationships.get("HasChildren", {}).get(node.id, [])
    if hierarchy_children:
        relationships["HasChildren"] = hierarchy_children
    composition_parent = model.i3x_composition_relationships.get("ComponentOf", {}).get(node.id, [])
    if composition_parent:
        relationships["ComponentOf"] = composition_parent
    composition_children = model.i3x_composition_relationships.get("HasComponent", {}).get(node.id, [])
    if composition_children:
        relationships["HasComponent"] = composition_children
    for relationship_id, target_id in model.graph_related_by_id.get(node.id, []):
        relationships.setdefault(relationship_id, []).append(target_id)
    return relationships


def _hierarchy_parent_relationship_type() -> RelationshipType:
    """Native hierarchy relationship; node kind does not change its semantics."""
    return RelationshipType(
        elementId="HasParent",
        displayName="HasParent",
        namespaceUri=I3X_NAMESPACE_URI,
        relationshipId="HasParent",
        reverseOf="HasChildren",
    )


def _relationship_type_for_name(name: str, node: ModelNode, model: BuildResult | None = None) -> RelationshipType:
    """Relationship type for a name in the i3X vocabulary; unknown names pass through as-is."""
    if name == "HasChildren":
        return RelationshipType(
            elementId="HasChildren",
            displayName="HasChildren",
            namespaceUri=I3X_NAMESPACE_URI,
            relationshipId="HasChildren",
            reverseOf="HasParent",
        )
    if name == "HasParent":
        return _hierarchy_parent_relationship_type()
    if name == "HasComponent":
        return RelationshipType(
            elementId="HasComponent",
            displayName="HasComponent",
            namespaceUri=I3X_NAMESPACE_URI,
            relationshipId="HasComponent",
            reverseOf="ComponentOf",
        )
    if name == "ComponentOf":
        return RelationshipType(
            elementId="ComponentOf",
            displayName="ComponentOf",
            namespaceUri=I3X_NAMESPACE_URI,
            relationshipId="ComponentOf",
            reverseOf="HasComponent",
        )
    if model is not None and name in model.graph_relationship_namespace_by_id:
        return RelationshipType(
            elementId=name,
            displayName=model.graph_relationship_display_name_by_id.get(name, name),
            namespaceUri=model.graph_relationship_namespace_by_id[name],
            relationshipId=model.graph_relationship_browse_name_by_id.get(name, name),
            reverseOf=model.graph_relationship_inverse_by_id.get(name, ""),
        )
    return RelationshipType(
        elementId=name,
        displayName=name,
        namespaceUri=I3X_NAMESPACE_URI,
        relationshipId=name,
        reverseOf="",
    )


def _resolve_type_namespace_uri(
    type_element_id: str,
    source_type_id_expanded: str,
    namespace_infos: list[OpcUaNamespaceInfo],
) -> str | None:
    """Namespace URI of a type, read from the element id and refined by the declared namespaces."""
    type_namespace_uri = namespace_uri_from_expanded_node_id(type_element_id)
    if type_namespace_uri is None and _is_opcua_node_id(type_element_id):
        resolved_type_namespace_uri = namespace_uri_for_node_id(type_element_id, namespace_infos)
        if resolved_type_namespace_uri:
            type_namespace_uri = resolved_type_namespace_uri
    if type_namespace_uri is None:
        type_namespace_uri = namespace_uri_from_expanded_node_id(source_type_id_expanded)
    if type_namespace_uri is not None:
        type_namespace_uri = canonical_namespace_uri(type_namespace_uri, namespace_infos)
    return type_namespace_uri


def _build_object_instance_metadata(
    model: BuildResult,
    node: ModelNode,
    type_namespace_uri: str | None,
    source_type_id_expanded: str,
) -> ObjectInstanceMetadata | None:
    """Metadata block for non-edge information; relationship navigation uses explicit projections."""
    composition_parent_id: str | None = None
    raw_composition_parent_by_id = getattr(model, "composition_parent_by_id", None)
    if isinstance(raw_composition_parent_by_id, dict):
        indexed_composition_parent = raw_composition_parent_by_id.get(node.id)
        if isinstance(indexed_composition_parent, str):
            composition_parent_id = indexed_composition_parent

    description = node.metadata.get("description")
    if not isinstance(description, str) or not description.strip():
        description = f"Derived from model node {node.name}"

    return ObjectInstanceMetadata(
        typeNamespaceUri=type_namespace_uri,
        sourceTypeId=source_type_id_expanded,
        description=description,
        compositionParentId=composition_parent_id,
    )


def _unknown_type_element_id(namespace_infos: list[OpcUaNamespaceInfo]) -> str:
    """Placeholder type element id for a node whose source type cannot be resolved."""
    namespace_uri = namespace_infos[0].uri if namespace_infos else I3X_UNKNOWN_NAMESPACE_URI
    namespace_uri = canonical_namespace_uri(namespace_uri, namespace_infos) if namespace_infos else namespace_uri
    return _virtual_object_type_element_id(
        namespace_uri,
        "UnknownType",
        "nsu=http://opcfoundation.org/UA/;i=0",
        _server_uri_for_namespace_infos(namespace_infos),
        _namespace_version_for_uri(namespace_uri, namespace_infos),
    )


def _resolved_type_element_id_for_node(
    node: ModelNode,
    namespace_infos: list[OpcUaNamespaceInfo],
    object_type_element_ids_by_node_id: dict[str, str],
    object_type_element_ids_by_source_type: dict[str, str],
) -> str:
    """Type element id for a node, resolved through the listed-type indexes or the placeholder.

    Properties carry their DataType rather than a source type id, and a null DataType
    (``nsu=...;i=0``) is the "no type" marker, so it maps to the placeholder type.
    """
    if node.kind == "property":
        raw_type_element_id = node.type or "unknown-type"
        type_element_id = expanded_node_id(raw_type_element_id, namespace_infos)
        if is_null_opcua_type_node_id(type_element_id):
            return _unknown_type_element_id(namespace_infos)
        return object_type_element_ids_by_source_type.get(type_element_id.lower(), type_element_id)

    source_type_id = node.source_type_id
    if not source_type_id:
        return _unknown_type_element_id(namespace_infos)

    source_type_id_expanded = expanded_node_id(source_type_id, namespace_infos)
    if is_null_opcua_type_node_id(source_type_id_expanded):
        return _unknown_type_element_id(namespace_infos)
    resolved = object_type_element_ids_by_node_id.get(source_type_id)
    if resolved is not None:
        return resolved
    return object_type_element_ids_by_source_type.get(source_type_id_expanded.lower(), source_type_id_expanded)


def _to_object_instance(
    model: BuildResult,
    node: ModelNode,
    include_metadata: bool,
    namespace_infos: list[OpcUaNamespaceInfo],
    object_type_element_ids_by_node_id: dict[str, str],
    object_type_element_ids_by_source_type: dict[str, str],
) -> ObjectInstanceResponse:
    """Object instance response for a model node, with metadata only when asked for."""
    source_type_id = node.source_type_id or node.source_node_id
    source_type_id_expanded = expanded_node_id(source_type_id, namespace_infos)
    type_element_id = _resolved_type_element_id_for_node(
        node,
        namespace_infos,
        object_type_element_ids_by_node_id,
        object_type_element_ids_by_source_type,
    )

    type_namespace_uri = _resolve_type_namespace_uri(type_element_id, source_type_id_expanded, namespace_infos)

    metadata = None
    if include_metadata:
        metadata = _build_object_instance_metadata(model, node, type_namespace_uri, source_type_id_expanded)

    return ObjectInstanceResponse(
        elementId=node.id,
        displayName=node.name,
        typeElementId=type_element_id,
        parentId=_parent_id_for_node(model, node.id),
        isComposition=bool(_composition_children_for_node(model, node)),
        isExtended=False,
        metadata=metadata,
    )


def _object_type_related_instances(
    model: BuildResult,
    type_node_id: str,
    namespace_infos: list[OpcUaNamespaceInfo],
    element_ids_by_node_id: dict[str, str],
    element_ids_by_source_type: dict[str, str],
) -> list[ObjectInstanceResponse]:
    """Instances the model reports for a type node id, with metadata."""
    instances_by_type_id = getattr(model, "instances_by_type_id", {})
    related: list[ObjectInstanceResponse] = []
    for instance_id in instances_by_type_id.get(type_node_id, []):
        node = model.nodes_by_id.get(instance_id)
        if node is None:
            continue
        related.append(
            _to_object_instance(
                model,
                node,
                include_metadata=True,
                namespace_infos=namespace_infos,
                object_type_element_ids_by_node_id=element_ids_by_node_id,
                object_type_element_ids_by_source_type=element_ids_by_source_type,
            )
        )
    return related


def _to_object_type(
    item: OpcUaObjectTypeInfo,
    model: BuildResult,
    namespace_infos: list[OpcUaNamespaceInfo],
    object_types_by_node_id: dict[str, OpcUaObjectTypeInfo],
    element_ids_by_node_id: dict[str, str],
    element_ids_by_source_type: dict[str, str],
    resolved_data_type_schemas: Mapping[str, Mapping[str, Any]] | None = None,
    data_type_schema_metadata: Mapping[str, OpcUaDataTypeSchemaMetadata] | None = None,
) -> ObjectTypeResponse:
    """Object type response: element id, source type, schema, and the instances of the type."""
    namespace_uri = namespace_uri_for_node_id(item.node_id, namespace_infos)
    element_id = _object_type_element_id(
        item,
        namespace_uri,
        _server_uri_for_namespace_infos(namespace_infos),
        _namespace_version_for_uri(namespace_uri, namespace_infos),
    )
    source_type_id = expanded_node_id(item.node_id, namespace_infos)
    related_instances = _object_type_related_instances(
        model,
        item.node_id,
        namespace_infos,
        element_ids_by_node_id,
        element_ids_by_source_type,
    )
    return ObjectTypeResponse(
        elementId=element_id,
        displayName=item.display_name,
        namespaceUri=namespace_uri,
        sourceTypeId=source_type_id,
        schema=build_object_type_schema(
            item,
            object_types_by_node_id,
            element_ids_by_node_id,
            namespace_infos,
            resolved_data_type_schemas=resolved_data_type_schemas,
            data_type_schema_metadata=data_type_schema_metadata,
        ),
        related={"instances": related_instances} if related_instances else None,
    )


def _build_related_objects_for_node(
    model: BuildResult,
    node: ModelNode,
    relationship_type_filter: str | None,
    include_metadata: bool,
    namespace_infos: list[OpcUaNamespaceInfo],
    object_type_element_ids_by_node_id: dict[str, str],
    object_type_element_ids_by_source_type: dict[str, str],
    relationship_plane_filter: str | None = None,
    include_unresolved: bool = False,
) -> list[RelatedObjectResult]:
    """Objects related to a node, optionally narrowed to one relationship type."""
    related: list[RelatedObjectResult] = []
    if relationship_plane_filter == "opcuaGraph":
        relationship_map: dict[str, list[str]] = {}
        for relationship_id, target_id in model.graph_related_by_id.get(node.id, []):
            relationship_map.setdefault(relationship_id, []).append(target_id)
    elif relationship_plane_filter == "hierarchy":
        outgoing = model.i3x_hierarchy_relationships.get("HasChildren", {}).get(node.id, [])
        incoming = model.i3x_hierarchy_relationships.get("HasParent", {}).get(node.id, [])
        relationship_map = {}
        if outgoing:
            relationship_map["HasChildren"] = outgoing
        if incoming:
            relationship_map["HasParent"] = incoming
    elif relationship_plane_filter == "composition":
        outgoing = model.i3x_composition_relationships.get("HasComponent", {}).get(node.id, [])
        incoming = model.i3x_composition_relationships.get("ComponentOf", {}).get(node.id, [])
        relationship_map = {}
        if outgoing:
            relationship_map["HasComponent"] = outgoing
        if incoming:
            relationship_map["ComponentOf"] = incoming
    else:
        relationship_map = _relationships_for_node(model, node)
    for relationship_name, target_ids in relationship_map.items():
        is_graph_relationship = (
            relationship_plane_filter == "opcuaGraph" or relationship_name in model.graph_relationship_names
        )
        if (
            is_graph_relationship
            and not model.graph_relationship_namespace_by_id.get(relationship_name)
            and not include_unresolved
        ):
            continue
        relationship = _relationship_type_for_name(relationship_name, node, model)
        if relationship_type_filter is not None and relationship.elementId != relationship_type_filter:
            continue
        relationship_plane: Literal["opcuaGraph", "hierarchy", "composition"]
        if is_graph_relationship:
            relationship_plane = "opcuaGraph"
        elif relationship_plane_filter == "hierarchy" or relationship_name in {"HasParent", "HasChildren"}:
            relationship_plane = "hierarchy"
        else:
            relationship_plane = "composition"
        for target_id in target_ids:
            target = model.nodes_by_id.get(target_id)
            if target is None:
                continue
            related.append(
                RelatedObjectResult(
                    sourceRelationship=relationship.elementId,
                    relationshipPlane=relationship_plane,
                    object=_to_object_instance(
                        model,
                        target,
                        include_metadata=include_metadata,
                        namespace_infos=namespace_infos,
                        object_type_element_ids_by_node_id=object_type_element_ids_by_node_id,
                        object_type_element_ids_by_source_type=object_type_element_ids_by_source_type,
                    ),
                )
            )
    if include_unresolved and relationship_plane_filter in (None, "opcuaGraph"):
        source_expanded_id = node.metadata.get("expandedNodeId")
        if not isinstance(source_expanded_id, str):
            source_expanded_id = next(
                (
                    expanded_id
                    for expanded_id, element_id in model.element_id_by_expanded_node_id.items()
                    if element_id == node.id
                ),
                None,
            )
        if source_expanded_id is not None:
            for edge in model.opcua_graph_edges:
                if edge.expanded_source_node_id == source_expanded_id:
                    target_expanded_id = edge.expanded_target_node_id
                    relationship_id = edge.expanded_reference_type_id
                    target_node_id = edge.target_node_id
                elif edge.expanded_target_node_id == source_expanded_id:
                    target_expanded_id = edge.expanded_source_node_id
                    relationship_id = model.graph_relationship_inverse_by_id.get(
                        edge.expanded_reference_type_id,
                        "",
                    )
                    target_node_id = edge.source_node_id
                else:
                    continue
                if not relationship_id or target_expanded_id in model.element_id_by_expanded_node_id:
                    continue
                if not model.graph_relationship_namespace_by_id.get(relationship_id) and not include_unresolved:
                    continue
                if relationship_type_filter is not None and relationship_id != relationship_type_filter:
                    continue
                related.append(
                    RelatedObjectResult(
                        sourceRelationship=relationship_id,
                        relationshipPlane="opcuaGraph",
                        object=None,
                        targetNodeId=target_node_id,
                    )
                )
    return related
