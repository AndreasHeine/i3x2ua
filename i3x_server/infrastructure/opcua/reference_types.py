"""Browse the OPC UA ReferenceTypes folder into a cached declaration catalog."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from time import perf_counter
from typing import TYPE_CHECKING, Any

from asyncua import ua
from asyncua.ua import NodeClass
from asyncua.ua.attribute_ids import AttributeIds
from asyncua.ua.object_ids import ObjectIds

from i3x_server.config.settings import get_settings
from i3x_server.domain.ports.opcua import (
    DEFAULT_MAX_NODES_PER_BROWSE,
    DEFAULT_MAX_NODES_PER_READ,
    OpcUaReferenceTypeInfo,
)
from i3x_server.domain.utils import expanded_node_id, namespace_uri_from_expanded_node_id

if TYPE_CHECKING:
    from i3x_server.infrastructure.opcua.client import OpcUaClient

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _ReferenceTypeDraft:
    node_id: str
    browse_name: str
    display_name: str
    namespace_uri: str | None
    expanded_node_id: str
    supertype_browse_names: tuple[str, ...]
    node: Any


async def load_reference_types(client: OpcUaClient) -> list[OpcUaReferenceTypeInfo]:
    """Enumerate all ReferenceType declarations, retaining inverse and lineage metadata."""
    started = perf_counter()
    metadata_generation = client.model_metadata_generation
    cached = client.reference_type_cache
    if cached is not None:
        cached_at, cached_value = cached
        if client.is_metadata_cache_entry_fresh(cached_at):
            logger.debug(
                "OPC UA ReferenceTypes cache hit endpoint=%s age_s=%.3f",
                client.endpoint,
                started - cached_at,
            )
            return cached_value

    limits = await client.get_operational_limits()
    max_nodes_per_browse = limits.max_nodes_per_browse or DEFAULT_MAX_NODES_PER_BROWSE
    max_nodes_per_read = limits.max_nodes_per_read or DEFAULT_MAX_NODES_PER_READ
    namespace_infos = await client.get_namespace_infos()
    namespace_limit = get_settings().opcua_browse_tree_max_nodes

    root = client.raw_client.nodes.reference_types
    root_id = root.nodeid.to_string()
    pending: list[tuple[Any, tuple[str, ...]]] = [(root, ())]
    visited = {root_id}
    drafts: list[_ReferenceTypeDraft] = []

    while pending:
        batch_entries = pending[:max_nodes_per_browse]
        del pending[:max_nodes_per_browse]
        browsed = await client.browse_references_descriptions(
            [node for node, _ in batch_entries],
            max_nodes_per_browse=max_nodes_per_browse,
            reference_type_id=ObjectIds.HasSubtype,
            browse_direction=ua.BrowseDirection.Forward,
            include_subtypes=False,
        )
        lineage_by_parent = {node.nodeid.to_string(): lineage for node, lineage in batch_entries}
        for parent, refs in browsed:
            parent_id = parent.nodeid.to_string()
            parent_lineage = lineage_by_parent.get(parent_id, ())
            for ref in refs:
                if ref.NodeClass != NodeClass.ReferenceType:
                    continue
                node_id = ref.NodeId.to_string()
                if node_id in visited:
                    continue
                visited.add(node_id)
                browse_name = getattr(getattr(ref, "BrowseName", None), "Name", None)
                if not isinstance(browse_name, str) or not browse_name:
                    continue
                display_name = getattr(getattr(ref, "DisplayName", None), "Text", None)
                if not isinstance(display_name, str) or not display_name:
                    display_name = browse_name
                expanded_id = expanded_node_id(node_id, namespace_infos)
                uri = namespace_uri_from_expanded_node_id(expanded_id)
                type_node = client.raw_node(node_id)
                drafts.append(
                    _ReferenceTypeDraft(
                        node_id=node_id,
                        browse_name=browse_name,
                        display_name=display_name,
                        namespace_uri=uri,
                        expanded_node_id=expanded_id,
                        supertype_browse_names=tuple(reversed(parent_lineage)),
                        node=type_node,
                    )
                )
                if len(drafts) > namespace_limit:
                    raise ValueError(f"OPC UA ReferenceTypes exceed the {namespace_limit}-node limit")
                pending.append((type_node, (*parent_lineage, browse_name)))

    attribute_requests = [
        (draft.node, attribute) for draft in drafts for attribute in (AttributeIds.InverseName, AttributeIds.IsAbstract)
    ]
    attribute_values = await client.read_attribute_pairs(attribute_requests, batch_size=max_nodes_per_read)

    output: list[OpcUaReferenceTypeInfo] = []
    for index, draft in enumerate(drafts):
        values = attribute_values[index * 2 : index * 2 + 2]
        if len(values) != 2:
            logger.warning("Incomplete ReferenceType attribute response node_id=%s", draft.node_id)
            continue
        inverse_value, abstract_value = (client.extract_attribute_value(value) for value in values)
        inverse_name = getattr(inverse_value, "Text", None)
        if not isinstance(inverse_name, str) and isinstance(inverse_value, str):
            inverse_name = inverse_value
        is_abstract = abstract_value if isinstance(abstract_value, bool) else None
        output.append(
            OpcUaReferenceTypeInfo(
                node_id=draft.node_id,
                browse_name=draft.browse_name,
                display_name=draft.display_name,
                namespace_uri=draft.namespace_uri,
                inverse_name=inverse_name if isinstance(inverse_name, str) else None,
                is_abstract=is_abstract,
                supertype_browse_names=draft.supertype_browse_names,
                expanded_node_id=draft.expanded_node_id,
            )
        )

    output.sort(key=lambda item: (item.namespace_uri or "", item.browse_name, item.node_id))
    logger.info(
        "OPC UA ReferenceTypes discovered count=%d duration_s=%.3f",
        len(output),
        perf_counter() - started,
    )
    if client.model_metadata_generation == metadata_generation:
        client.reference_type_cache = (perf_counter(), output)
    return output
