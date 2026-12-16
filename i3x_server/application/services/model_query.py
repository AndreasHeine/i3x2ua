"""
Model query orchestration service.

Handles retrieval and filtering of i3X model structure (namespaces, object types,
relationship types, and objects).
"""

from __future__ import annotations

import logging
import re
from typing import Any

from i3x_server.application.errors import ApplicationServiceError
from i3x_server.config.settings import get_settings
from i3x_server.domain.ports.opcua import OpcUaClientProtocol, OpcUaNamespaceInfo, OpcUaReferenceTypeInfo
from i3x_server.domain.utils import (
    I3X_NAMESPACE_URI,
    display_name_for_uri,
    namespace_display_name,
    normalize_namespace_uri,
    synthetic_opcua_inverse_id,
    synthetic_opcua_inverse_name,
)
from i3x_server.logging_format import log_upstream_failure
from i3x_server.schemas.state import BuildResult
from i3x_server.version import get_server_version

logger = logging.getLogger(__name__)


class NamespaceSnapshotCache:
    """Application-level holder for the namespace snapshot shared by all services.

    ``ModelQueryService`` instances are built per request, so a service-local cache never
    persists. The OPC UA client owns TTL invalidation and returns a new list object after a
    refresh or reconnect; the holder detects that identity change and rebuilds the converted
    view, so request-scoped services share one conversion instead of redoing it per request.
    """

    def __init__(self) -> None:
        self._infos: list[OpcUaNamespaceInfo] | None = None
        self._namespaces: list[Namespace] | None = None

    async def infos(self, opcua_client: OpcUaClientProtocol) -> list[OpcUaNamespaceInfo]:
        """Return the current namespace infos, refreshed when the client hands us a new list."""
        infos = await opcua_client.get_namespace_infos()
        if infos is not self._infos:
            self._infos = infos
            self._namespaces = None
        return infos

    async def namespaces(self, opcua_client: OpcUaClientProtocol) -> list[Namespace]:
        """Return the response view of the current namespace infos as a shallow copy."""
        infos = await self.infos(opcua_client)
        if self._namespaces is None:
            self._namespaces = [_to_namespace(item) for item in infos]
        return list(self._namespaces)


class Namespace:
    """Namespace response model."""

    def __init__(self, uri: str, displayName: str):
        self.uri = uri
        self.displayName = displayName

    def model_dump(self) -> dict[str, Any]:
        return {"uri": self.uri, "displayName": self.displayName}


class ServerCapabilities:
    """Server capability indicators."""

    def __init__(self, query: dict[str, Any], update: dict[str, Any], subscribe: dict[str, Any]):
        self.query = query
        self.update = update
        self.subscribe = subscribe

    def model_dump(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "update": self.update,
            "subscribe": self.subscribe,
        }


class ServerInfo:
    """Server info response model."""

    def __init__(
        self,
        specVersion: str,
        serverVersion: str | None = None,
        serverName: str | None = None,
        capabilities: ServerCapabilities | None = None,
    ):
        self.specVersion = specVersion
        self.serverVersion = serverVersion
        self.serverName = serverName
        self.capabilities = capabilities

    def model_dump(self) -> dict[str, Any]:
        return {
            "specVersion": self.specVersion,
            "serverVersion": self.serverVersion,
            "serverName": self.serverName,
            "capabilities": self.capabilities.model_dump() if self.capabilities else None,
        }


def _to_namespace(item: OpcUaNamespaceInfo) -> Namespace:
    return Namespace(uri=item.uri, displayName=namespace_display_name(item))


def _build_server_info(
    server_version: str | None = None,
    server_name: str | None = None,
    history_update_supported: bool | None = None,
) -> ServerInfo:
    from i3x_server.domain.utils import server_name_from_openapi

    writes_enabled = bool(get_settings().enable_writes)

    return ServerInfo(
        specVersion="1.0",
        serverVersion=server_version or get_server_version(),
        serverName=server_name or server_name_from_openapi(),
        capabilities=ServerCapabilities(
            # Honest declaration: the history endpoint is always implemented and never errors on a
            # range without stored samples (GoodNoData), unlike update.history, which depends on the
            # upstream server actually exposing history writes (spec :599-601, :1294).
            query={"history": True},
            update={
                "current": writes_enabled,
                "history": writes_enabled and history_update_supported is not False,
            },
            subscribe={"stream": True},
        ),
    )


def _relationship_type_items(model: BuildResult | None = None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = [
        {
            "elementId": "HasParent",
            "displayName": "HasParent",
            "namespaceUri": I3X_NAMESPACE_URI,
            "relationshipId": "HasParent",
            "reverseOf": "HasChildren",
        },
        {
            "elementId": "HasChildren",
            "displayName": "HasChildren",
            "namespaceUri": I3X_NAMESPACE_URI,
            "relationshipId": "HasChildren",
            "reverseOf": "HasParent",
        },
        {
            "elementId": "HasComponent",
            "displayName": "HasComponent",
            "namespaceUri": I3X_NAMESPACE_URI,
            "relationshipId": "HasComponent",
            "reverseOf": "ComponentOf",
        },
        {
            "elementId": "ComponentOf",
            "displayName": "ComponentOf",
            "namespaceUri": I3X_NAMESPACE_URI,
            "relationshipId": "ComponentOf",
            "reverseOf": "HasComponent",
        },
    ]
    if model is None:
        return items

    graph_names = getattr(model, "graph_relationship_names", None) or set()
    inverse_by_id = getattr(model, "graph_relationship_inverse_by_id", None) or {}
    existing = {item["elementId"] for item in items}
    graph_names = {
        name for name in graph_names if name not in existing and model.graph_relationship_namespace_by_id.get(name)
    }
    emitted = set(existing)
    for name in sorted(graph_names):
        if name in emitted:
            continue
        namespace_uri = model.graph_relationship_namespace_by_id[name]
        display_name = model.graph_relationship_display_name_by_id.get(name, name)
        browse_name = model.graph_relationship_browse_name_by_id.get(name, name)
        reverse_name = inverse_by_id.get(name, name)
        items.append(
            {
                "elementId": name,
                "displayName": display_name,
                "namespaceUri": namespace_uri,
                "relationshipId": browse_name,
                "reverseOf": reverse_name,
            }
        )
        emitted.add(name)
    return items


def _catalog_relationship_type_items(
    items: list[dict[str, Any]],
    reference_types: list[OpcUaReferenceTypeInfo],
) -> list[dict[str, Any]]:
    """Add declared ReferenceTypes and registered synthetic inverses using canonical IDs."""

    def canonical_id(reference_type: OpcUaReferenceTypeInfo) -> str | None:
        candidate = getattr(reference_type, "expanded_node_id", None)
        if isinstance(candidate, str) and candidate.startswith("nsu="):
            return candidate
        node_identifier = reference_type.node_id.split(";", 1)[-1]
        if reference_type.namespace_uri and re.fullmatch(r"[isgb]=.+", node_identifier, flags=re.IGNORECASE):
            return f"nsu={reference_type.namespace_uri};{node_identifier}"
        logger.warning(
            "Skipping OPC UA ReferenceType without canonical NodeId namespace_uri=%s browse_name=%s",
            reference_type.namespace_uri,
            reference_type.browse_name,
        )
        return None

    declarations_by_id = {
        relationship_id: reference_type
        for reference_type in reference_types
        if reference_type.namespace_uri
        and reference_type.browse_name
        and (relationship_id := canonical_id(reference_type)) is not None
    }
    items_by_id = {item["elementId"]: item for item in items}
    inverse_id_by_id: dict[str, str] = {}
    synthetic_source_by_id: dict[str, str] = {}
    for relationship_id, reference_type in declarations_by_id.items():
        inverse_name = reference_type.inverse_name
        inverse_candidates = {
            candidate_id
            for candidate_id, candidate in declarations_by_id.items()
            if candidate_id != relationship_id
            and candidate.browse_name == inverse_name
            and candidate.inverse_name == reference_type.browse_name
        }
        inverse_id = relationship_id
        if len(inverse_candidates) == 1:
            inverse_id = next(iter(inverse_candidates))
            inverse_type = declarations_by_id[inverse_id]
            reciprocal_candidates = {
                candidate_id
                for candidate_id, candidate in declarations_by_id.items()
                if candidate.browse_name == inverse_type.inverse_name
                and candidate.inverse_name == inverse_type.browse_name
            }
            if reciprocal_candidates != {relationship_id}:
                inverse_id = relationship_id
        if inverse_id == relationship_id:
            inverse_id = synthetic_opcua_inverse_id(relationship_id)
            synthetic_source_by_id[inverse_id] = relationship_id
        inverse_id_by_id[relationship_id] = inverse_id
        inverse_id_by_id[inverse_id] = relationship_id

    included_ids = {
        relationship_id
        for relationship_id, reference_type in declarations_by_id.items()
        if reference_type.is_abstract is False
    }
    included_ids.update(relationship_id for relationship_id in items_by_id if relationship_id in declarations_by_id)
    for relationship_id in tuple(included_ids):
        included_ids.add(inverse_id_by_id[relationship_id])

    for relationship_id in sorted(included_ids):
        item = items_by_id.get(relationship_id)
        declared_type = declarations_by_id.get(relationship_id)
        if declared_type is not None:
            item_data = {
                "elementId": relationship_id,
                "displayName": declared_type.display_name or declared_type.browse_name,
                "namespaceUri": declared_type.namespace_uri,
                "relationshipId": declared_type.browse_name,
                "reverseOf": inverse_id_by_id[relationship_id],
            }
        else:
            forward_id = synthetic_source_by_id[relationship_id]
            forward_type = declarations_by_id[forward_id]
            inverse_name = synthetic_opcua_inverse_name(forward_type.browse_name, forward_type.inverse_name)
            item_data = {
                "elementId": relationship_id,
                "displayName": inverse_name,
                "namespaceUri": forward_type.namespace_uri,
                "relationshipId": inverse_name,
                "reverseOf": forward_id,
            }
        if item is None:
            items.append(item_data)
            items_by_id[relationship_id] = item_data
        else:
            item.update(item_data)
    return items


class ModelQueryService:
    """Orchestrates model structure queries."""

    def __init__(
        self,
        opcua_client: OpcUaClientProtocol,
        model: BuildResult,
        namespace_cache: NamespaceSnapshotCache | None = None,
    ):
        """Initialize service with dependencies.

        Args:
            opcua_client: OPC UA protocol client
            model: Pre-built model structure
            namespace_cache: Optional shared namespace snapshot; when omitted the service
                caches namespace infos locally for its own lifetime.
        """
        self.opcua_client = opcua_client
        self.model = model
        self._namespace_cache = namespace_cache
        self._local_namespace_infos: list[OpcUaNamespaceInfo] | None = None

    async def get_server_info(self) -> ServerInfo:
        """Retrieve server information.

        Returns:
            ServerInfo with capabilities
        """
        history_update_supported = getattr(self.opcua_client, "history_update_supported", None)
        return _build_server_info(
            history_update_supported=history_update_supported() if callable(history_update_supported) else None,
        )

    async def get_namespaces(self) -> list[Namespace]:
        """Retrieve upstream namespaces and namespaces used by published relationship types.

        Returns:
            List of namespace objects with display names

        Raises:
            HTTPException: If namespace retrieval fails
        """
        try:
            if self._namespace_cache is not None:
                namespaces = await self._namespace_cache.namespaces(self.opcua_client)
            else:
                if self._local_namespace_infos is None:
                    self._local_namespace_infos = await self.opcua_client.get_namespace_infos()
                namespaces = [_to_namespace(item) for item in self._local_namespace_infos]
        except Exception as exc:
            message = "Failed to read OPC UA namespaces"
            log_upstream_failure("OpcUaNamespaceError", message, exc)
            raise ApplicationServiceError(502, "OpcUaNamespaceError", message) from exc

        # Relationship types can use namespaces synthesized by the i3X mapping, which are not
        # necessarily present in the upstream OPC UA NamespaceArray. Keep the upstream snapshot
        # untouched and merge against the current model on each call.
        merged = list(namespaces)
        known_uris = {item.uri for item in merged}
        relationship_items = await self.get_relationship_types()
        relationship_namespace_uris = {item["namespaceUri"] for item in relationship_items}
        for uri in sorted(relationship_namespace_uris - known_uris):
            display_name = "i3X" if uri == I3X_NAMESPACE_URI else display_name_for_uri(uri)
            merged.append(Namespace(uri=uri, displayName=display_name))
        return merged

    async def get_relationship_types(
        self,
        namespace_uri: str | None = None,
    ) -> list[Any]:
        """Retrieve mapped graph types and safe declared ReferenceTypes.

        Args:
            namespace_uri: Optional namespace URI filter

        Returns:
            List of relationship type responses
        """
        items = _relationship_type_items(self.model)
        get_reference_types = getattr(self.opcua_client, "get_reference_types", None)
        if callable(get_reference_types):
            try:
                reference_types = await get_reference_types()
            except Exception as exc:
                log_upstream_failure(
                    "OpcUaReferenceTypeError",
                    "Failed to read OPC UA ReferenceType declarations; using mapped relationship types only",
                    exc,
                )
                reference_types = []
            if isinstance(reference_types, list):
                items = _catalog_relationship_type_items(items, reference_types)
        if namespace_uri is None:
            return items
        # Namespace comparison follows mapping profile rule 6: canonicalized URIs,
        # so `https://cesmii.org/i3x/` matches the stored `https://cesmii.org/i3x`.
        normalized_filter = normalize_namespace_uri(namespace_uri)
        return [item for item in items if normalize_namespace_uri(str(item["namespaceUri"])) == normalized_filter]
