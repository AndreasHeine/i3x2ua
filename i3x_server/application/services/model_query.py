"""
Model query orchestration service.

Handles retrieval and filtering of i3X model structure (namespaces, object types,
relationship types, and objects).
"""

from __future__ import annotations

import logging
from collections import Counter
from typing import Any

from i3x_server.application.errors import ApplicationServiceError
from i3x_server.config.settings import get_settings
from i3x_server.domain.ports.opcua import OpcUaClientProtocol, OpcUaNamespaceInfo, OpcUaReferenceTypeInfo
from i3x_server.domain.utils import (
    I3X_NAMESPACE_URI,
    display_name_for_uri,
    namespace_display_name,
    normalize_namespace_uri,
)
from i3x_server.logging_format import log_upstream_failure
from i3x_server.model.mapper import classify_opcua_reference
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


def _relationship_type_items(model: BuildResult | None = None) -> list[dict[str, str]]:
    items = [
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
    graph_names = {name for name in graph_names if name not in existing}
    emitted = set(existing)
    for name in sorted(graph_names):
        namespace_uri = model.graph_relationship_namespace_by_id[name]
        display_name = model.graph_relationship_display_name_by_id.get(name, name)
        # Prefer the inverse the address space actually models: the natural relationship name of the
        # opposite direction (e.g. `MonitoredBy`) or the reference type's `InverseName` attribute
        # (e.g. `NotifierOf`); `inverseOf_<name>` is only invented when the source defines neither
        # (spec :397 requires one).
        reverse_name = inverse_by_id.get(name) or f"inverseOf_{name}"
        if reverse_name.startswith("inverseOf_"):
            reverse_display = f"inverseOf_{display_name}"
        else:
            reverse_display = model.graph_relationship_display_name_by_id.get(
                reverse_name, reverse_name.rsplit(":", 1)[-1]
            )
        relationship_id = name.rsplit(";", 1)[-1].split("=", 1)[-1] if name.startswith("nsu=") else name
        items.append(
            {
                "elementId": name,
                "displayName": display_name,
                "namespaceUri": namespace_uri,
                "relationshipId": relationship_id,
                "reverseOf": reverse_name,
            }
        )
        emitted.add(name)
        if reverse_name in graph_names or reverse_name in emitted:
            # The reverse is a registered relationship itself, or was already emitted as the
            # reverse of another forward; a second record would duplicate the elementId and leave
            # a dangling `reverseOf` chain.
            continue
        inverse_relationship_id = (
            reverse_name.rsplit(";", 1)[-1].split("=", 1)[-1]
            if reverse_name.startswith("nsu=")
            else reverse_name
        )
        items.append(
            {
                "elementId": reverse_name,
                "displayName": reverse_display,
                "namespaceUri": namespace_uri,
                "relationshipId": inverse_relationship_id,
                "reverseOf": name,
            }
        )
        emitted.add(reverse_name)
    return items


def _catalog_relationship_type_items(
    items: list[dict[str, str]],
    reference_types: list[OpcUaReferenceTypeInfo],
) -> list[dict[str, str]]:
    """Append unused, concrete graph ReferenceTypes with a registered reverse relationship."""
    reserved_names = {"HasParent", "HasChildren", "HasComponent", "ComponentOf", "OrganizedBy"}
    base_by_key: dict[tuple[str, str], dict[str, str]] = {}
    for item in items:
        # Synthetic inverses and reserved i3X relationships are registry entries, not
        # declarations of an OPC UA ReferenceType with the same BrowseName.
        if item["elementId"].startswith("inverseOf_") or item["elementId"] in reserved_names:
            continue
        base_by_key.setdefault((item["namespaceUri"], item["relationshipId"]), item)

    reference_types_by_key: dict[tuple[str, str], OpcUaReferenceTypeInfo] = {}
    ambiguous_keys: set[tuple[str, str]] = set()
    for reference_type in reference_types:
        namespace_uri = reference_type.namespace_uri
        name = reference_type.browse_name
        if not namespace_uri or not name or reference_type.is_abstract is not False:
            continue
        relationship_class = classify_opcua_reference(
            reference_type_node_id=reference_type.node_id,
            reference_browse_name=name,
            supertype_browse_names=list(reference_type.supertype_browse_names),
        )
        if relationship_class != "graph":
            continue
        key = (namespace_uri, name)
        if key in reference_types_by_key:
            ambiguous_keys.add(key)
            continue
        reference_types_by_key[key] = reference_type
    for key in ambiguous_keys:
        logger.warning("Skipping ambiguous OPC UA ReferenceType BrowseName namespace_uri=%s browse_name=%s", *key)
        reference_types_by_key.pop(key, None)

    declaration_by_key = dict(reference_types_by_key)
    catalog_by_key: dict[tuple[str, str], OpcUaReferenceTypeInfo] = {}
    for key, reference_type in reference_types_by_key.items():
        existing = base_by_key.get(key)
        if existing is None:
            catalog_by_key[key] = reference_type
            continue
        # An observed graph type keeps the canonical OPC UA elementId, but uses the
        # source's human-readable DisplayName and unqualified BrowseName member.
        existing["displayName"] = reference_type.display_name or reference_type.browse_name
        existing["relationshipId"] = reference_type.browse_name

    if not catalog_by_key:
        return items

    name_counts = Counter(item["relationshipId"] for item in items)
    name_counts.update(name for _, name in catalog_by_key)
    claimed_ids = {item["elementId"] for item in items}
    id_by_key = {key: item["elementId"] for key, item in base_by_key.items()}

    def allocate_id(name: str, namespace_uri: str, *, reference_type: OpcUaReferenceTypeInfo) -> str | None:
        del name, namespace_uri
        expanded_reference_type_id = getattr(reference_type, "expanded_node_id", None)
        candidate = expanded_reference_type_id or reference_type.node_id
        if not isinstance(candidate, str) or not candidate:
            logger.warning("Skipping relationship type with no OPC UA NodeId browse_name=%s", reference_type.browse_name)
            return None
        if candidate in claimed_ids:
            logger.warning("Skipping duplicate OPC UA relationship type id=%s", candidate)
            return None
        claimed_ids.add(candidate)
        return candidate

    new_keys = [key for key in sorted(catalog_by_key) if key not in id_by_key]
    for key in new_keys:
        namespace_uri, name = key
        reference_type = catalog_by_key[key]
        relationship_id = allocate_id(name, namespace_uri, reference_type=reference_type)
        if relationship_id is not None:
            id_by_key[key] = relationship_id

    additions: list[dict[str, str]] = []
    emitted_ids = set(claimed_ids)
    for key in new_keys:
        reference_type = catalog_by_key[key]
        forward_id = id_by_key.get(key)
        if forward_id is None:
            continue
        namespace_uri, browse_name = key
        inverse_name = reference_type.inverse_name or ""
        inverse_key = (namespace_uri, inverse_name)
        inverse_type = declaration_by_key.get(inverse_key)
        reverse_id: str | None = None
        if inverse_type is not None and inverse_type.inverse_name == browse_name:
            reverse_id = id_by_key.get(inverse_key)
        elif inverse_key in base_by_key:
            existing_inverse = base_by_key[inverse_key]
            if existing_inverse["reverseOf"] == forward_id:
                reverse_id = existing_inverse["elementId"]
        elif (
            inverse_name
            and inverse_name != browse_name
            and inverse_name not in reserved_names
            and not inverse_name.startswith("inverseOf_")
            and inverse_key not in catalog_by_key
        ):
            inverse_reference_type = inverse_type
            if inverse_reference_type is not None:
                reverse_id = id_by_key.get(inverse_key)
                if reverse_id is None:
                    reverse_id = allocate_id(
                        inverse_name,
                        namespace_uri,
                        reference_type=inverse_reference_type,
                    )
                    if reverse_id is not None:
                        id_by_key[inverse_key] = reverse_id
            else:
                reverse_id = f"inverseOf_{forward_id}"
            if reverse_id is not None:
                reverse_display_name = inverse_name
                additions.append(
                    {
                        "elementId": reverse_id,
                        "displayName": reverse_display_name,
                        "namespaceUri": namespace_uri,
                        "relationshipId": inverse_name,
                        "reverseOf": forward_id,
                    }
                )
                emitted_ids.add(reverse_id)
        if reverse_id is None or reverse_id == forward_id:
            reverse_id = f"inverseOf_{forward_id}"
            if reverse_id in emitted_ids:
                reverse_id = f"{namespace_uri}:{reverse_id}"
            if reverse_id in emitted_ids:
                logger.warning("Could not allocate inverse for OPC UA ReferenceType %s", reference_type.node_id)
                continue
            emitted_ids.add(reverse_id)
            additions.append(
                {
                    "elementId": reverse_id,
                    "displayName": f"inverseOf_{reference_type.display_name}",
                    "namespaceUri": namespace_uri,
                    "relationshipId": f"inverseOf_{browse_name}",
                    "reverseOf": forward_id,
                }
            )
        additions.append(
            {
                "elementId": forward_id,
                "displayName": reference_type.display_name,
                "namespaceUri": namespace_uri,
                "relationshipId": browse_name,
                "reverseOf": reverse_id,
            }
        )
    return [*items, *additions]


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
