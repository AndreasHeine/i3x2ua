"""Content-derived model revision.

The revision changes only when the model content changes, so an equivalent periodic
rebuild keeps the same revision and HTTP clients can revalidate cheaply via ETag.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict

from i3x_server.schemas.state import BuildResult


def compute_model_revision(model: BuildResult) -> str:
    # Node identities and metadata are covered by the node hash. Relationship projections are
    # hashed independently because the OPC UA graph and native i3X hierarchy/composition are
    # deliberately separate from ModelNode serialization.
    digest = hashlib.sha256()
    for node_id in sorted(model.nodes_by_id):
        digest.update(model.nodes_by_id[node_id].model_dump_json().encode())
        digest.update(b"\n")
    extra = {
        "root_ids": model.root_ids,
        "action_to_method": model.action_to_method,
        "node_id_by_name": model.node_id_by_name,
        "node_id_by_type": model.node_id_by_type,
        "graph_relationship_names": sorted(model.graph_relationship_names),
        "graph_relationship_namespace_by_id": model.graph_relationship_namespace_by_id,
        "graph_relationship_display_name_by_id": model.graph_relationship_display_name_by_id,
        "graph_relationship_browse_name_by_id": model.graph_relationship_browse_name_by_id,
        "graph_relationship_inverse_by_id": model.graph_relationship_inverse_by_id,
        "graph_relationship_inverse_name_by_id": model.graph_relationship_inverse_name_by_id,
        "opcua_graph_edges": [asdict(edge) for edge in model.opcua_graph_edges],
        "i3x_semantic_decisions": [asdict(decision) for decision in model.i3x_semantic_decisions],
        "hierarchy_parent_by_id": model.hierarchy_parent_by_id,
        "hierarchy_children_by_id": model.hierarchy_children_by_id,
        "composition_parent_by_id": model.composition_parent_by_id,
        "composition_children_by_id": model.composition_children_by_id,
        "graph_related_by_id": model.graph_related_by_id,
        "i3x_hierarchy_relationships": model.i3x_hierarchy_relationships,
        "i3x_composition_relationships": model.i3x_composition_relationships,
        "browse_name_by_id": model.browse_name_by_id,
        "browse_name_namespace_uri_by_id": model.browse_name_namespace_uri_by_id,
        "expanded_type_definition_id_by_id": model.expanded_type_definition_id_by_id,
    }
    digest.update(json.dumps(extra, sort_keys=True, separators=(",", ":")).encode())
    return digest.hexdigest()[:32]


def model_revision(model: BuildResult) -> str:
    """Return the model revision, computing it once for models built outside ModelBuilder."""
    if not model.revision:
        model.revision = compute_model_revision(model)
    return model.revision
