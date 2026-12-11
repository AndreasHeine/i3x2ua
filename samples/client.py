"""
Generic i3X discovery client example.

Demonstrates an efficient discovery pattern against any i3X server (such as
this project's OPC UA-backed implementation):

  1. GET  /info                   - capability/health check
  2. GET  /objects?root=true      - seed native hierarchy roots
  3. POST /objects/related       - batched breadth-first expansion using
                                         standard relationship identities
  4. POST /objects/list           - refresh discovered objects in batches
  5. POST /objecttypes/query      - batched, cached type/schema resolution
  6. POST /objects/value          - batched value read, matched back to
                                        schema property names via displayName

Usage:
    python client.py --base-url http://127.0.0.1:8000/v1

    # HTTPS with a self-signed cert behind an nginx basic-auth proxy:
    python client.py --base-url https://127.0.0.1:8443 --insecure \\
        --username "$NGINX_BASIC_AUTH_USER" --password "$NGINX_BASIC_AUTH_PASSWORD"

Options:
    --base-url URL          i3X server base URL (default: http://127.0.0.1:8000/v1)
    --max-nodes N            Cap on total discovered objects (default: 200)
    --max-depth N            Cap on BFS levels traversed from the roots (default: 1).
                              Use alongside --max-nodes on large
                              address spaces to bound both breadth and depth.
    --type-element-id ID     Skip the tree walk entirely and fetch only instances
                              of this typeElementId - the fast path when the type
                              of interest is already known on a huge address space.
    --no-values               Skip the final POST /objects/value pass (useful when
                              you only care about topology/types, not live data).
    --timeout N               HTTP/socket timeout per request in seconds (default: 10).
    --insecure                Disable TLS certificate verification (self-signed
                              dev certs).
    --username / --password  HTTP Basic Auth credentials, e.g. for an nginx
                              reverse proxy with NGINX_BASIC_AUTH_ENABLED=1.

Run the server first (see README), e.g.:
    python run.py
"""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, cast

_BATCH_SIZE = 50  # keep request bodies small and avoid server-side partial-content limits
_HIERARCHY_RELATIONSHIPS = {"HasParent", "HasChildren"}
_COMPOSITION_RELATIONSHIPS = {"HasComponent", "ComponentOf"}


def _relationship_plane(relationship_id: str) -> str:
    """Infer the standard i3X plane; other registered IDs identify OPC UA graph types."""
    if relationship_id in _HIERARCHY_RELATIONSHIPS:
        return "hierarchy"
    if relationship_id in _COMPOSITION_RELATIONSHIPS:
        return "composition"
    return "opcuaGraph"


class I3XRequestError(Exception):
    """Raised when an HTTP request to the i3X server fails."""


def _chunks(items: list[str], size: int) -> list[list[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


@dataclass
class DiscoveredObject:
    element_id: str
    display_name: str
    type_element_id: str
    is_composition: bool
    relationships_by_plane: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    parent_id: str | None = None  # set during BFS expansion; None means "root so far"


class I3XClient:
    """Thin REST client for the i3X API with built-in batching and caching."""

    def __init__(
        self,
        base_url: str,
        verify_ssl: bool = True,
        timeout: float = 10.0,
        username: str | None = None,
        password: str | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._ssl_context = ssl.create_default_context()
        if not verify_ssl:
            self._ssl_context.check_hostname = False
            self._ssl_context.verify_mode = ssl.CERT_NONE
        self._auth_header: str | None = None
        self._connection: http.client.HTTPConnection | None = None
        if username is not None:
            credentials = base64.b64encode(f"{username}:{password or ''}".encode()).decode("ascii")
            self._auth_header = f"Basic {credentials}"
        # Caches: resolved once, reused for the lifetime of the client.
        self.objects_by_id: dict[str, DiscoveredObject] = {}
        self.object_types_by_id: dict[str, dict[str, Any]] = {}

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"

        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if self._auth_header is not None:
            headers["Authorization"] = self._auth_header

        target = urllib.parse.urlsplit(url)
        request_target = urllib.parse.urlunsplit(("", "", target.path or "/", target.query, ""))
        try:
            status, raw = self._send(method, request_target, data, headers)
        except TimeoutError as exc:
            self._close_connection()
            raise I3XRequestError(f"{method} {path} -> timed out after {self.timeout:g}s") from exc
        except (OSError, http.client.HTTPException) as exc:
            self._close_connection()
            raise I3XRequestError(f"{method} {path} -> {exc}") from exc
        if status >= 400:
            detail = raw.decode("utf-8", errors="replace")
            raise I3XRequestError(f"{method} {path} -> HTTP {status}: {detail}")
        return cast("dict[str, Any]", json.loads(raw.decode("utf-8")))

    def _send(self, method: str, target: str, data: bytes | None, headers: dict[str, str]) -> tuple[int, bytes]:
        # Reuse one keep-alive connection; a fresh socket per request exhausts ephemeral ports under load.
        for attempt in range(2):
            connection = self._get_connection()
            reused = connection.sock is not None
            try:
                connection.request(method, target, body=data, headers=headers)
                response = connection.getresponse()
                return response.status, response.read()
            except (http.client.RemoteDisconnected, ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                self._close_connection()
                if not reused or attempt == 1:
                    raise
        raise AssertionError("unreachable")

    def _get_connection(self) -> http.client.HTTPConnection:
        if self._connection is None:
            parts = urllib.parse.urlsplit(self.base_url)
            if parts.scheme == "https":
                self._connection = http.client.HTTPSConnection(
                    parts.netloc, timeout=self.timeout, context=self._ssl_context
                )
            else:
                self._connection = http.client.HTTPConnection(parts.netloc, timeout=self.timeout)
        return self._connection

    def _close_connection(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._request("GET", path, params=params)

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", path, body=body)

    def _batch_post(self, path: str, element_ids: list[str], extra_body: dict[str, Any]) -> Iterator[dict[str, Any]]:
        """POST one chunked bulk request per slice of `element_ids` and yield each payload."""
        for chunk in _chunks(element_ids, _BATCH_SIZE):
            yield self._post(path, {"elementIds": chunk, **extra_body})

    @staticmethod
    def _failed_element_ids(payload: dict[str, Any]) -> list[str]:
        """ElementIds of failed items in a bulk response.

        A bulk call answers HTTP 200 even when individual items failed (404 for an
        unknown elementId, 502 upstream), so dropping them silently makes a tree or a
        value set look complete when it is not.
        """
        return [str(item.get("elementId", "?")) for item in payload.get("results", []) if not item.get("success")]

    @staticmethod
    def _report_failures(operation: str, failures: list[str]) -> None:
        if not failures:
            return
        preview = ", ".join(failures[:10])
        hidden = len(failures) - 10
        suffix = f" (+{hidden} more)" if hidden > 0 else ""
        print(f"Warning: {operation} reported {len(failures)} failed item(s): {preview}{suffix}", file=sys.stderr)

    def get_info(self) -> dict[str, Any]:
        return self._get("/info")

    def get_root_objects(self) -> list[dict[str, Any]]:
        payload = self._get("/objects", params={"root": "true", "includeMetadata": "true"})
        return cast("list[dict[str, Any]]", payload.get("result", []))

    def list_objects(self, element_ids: list[str]) -> list[dict[str, Any]]:
        """Batched lookup of Objects (with metadata) by elementId, chunked to _BATCH_SIZE."""
        results: list[dict[str, Any]] = []
        failures: list[str] = []
        for payload in self._batch_post("/objects/list", element_ids, {"includeMetadata": True}):
            failures.extend(self._failed_element_ids(payload))
            for item in payload.get("results", []):
                if item.get("success"):
                    results.append(item["result"])
        self._report_failures("POST /objects/list", failures)
        return results

    def related_objects(self, element_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        """Batched relationship traversal; standard relationship IDs identify native planes."""
        related_by_source: dict[str, list[dict[str, Any]]] = {}
        failures: list[str] = []
        for payload in self._batch_post("/objects/related", element_ids, {}):
            failures.extend(self._failed_element_ids(payload))
            for item in payload.get("results", []):
                if item.get("success"):
                    related_by_source[item["elementId"]] = item["result"]
        self._report_failures("POST /objects/related", failures)
        return related_by_source

    def query_object_types(self, type_element_ids: list[str]) -> list[dict[str, Any]]:
        """Batched, cache-aware ObjectType/schema resolution."""
        missing = [tid for tid in type_element_ids if tid not in self.object_types_by_id]
        failures: list[str] = []
        for payload in self._batch_post("/objecttypes/query", missing, {}):
            failures.extend(self._failed_element_ids(payload))
            for item in payload.get("results", []):
                if item.get("success"):
                    self.object_types_by_id[item["elementId"]] = item["result"]
        self._report_failures("POST /objecttypes/query", failures)
        return [self.object_types_by_id[tid] for tid in type_element_ids if tid in self.object_types_by_id]

    def get_values(self, element_ids: list[str], max_depth: int = 0) -> dict[str, dict[str, Any]]:
        """Batched current-value read; returns elementId -> CurrentValueResult."""
        values: dict[str, dict[str, Any]] = {}
        failures: list[str] = []
        for payload in self._batch_post("/objects/value", element_ids, {"maxDepth": max_depth}):
            failures.extend(self._failed_element_ids(payload))
            for item in payload.get("results", []):
                if item.get("success"):
                    values[item["elementId"]] = item["result"]
        self._report_failures("POST /objects/value", failures)
        return values

    def discover(self, max_nodes: int = 200, max_depth: int | None = None) -> None:
        """Breadth-first discovery seeded from root objects.

        Traverses explicit related-object edges. `parent_id` is set only by native
        hierarchy edges; composition and OPC UA graph links stay separate. Stops
        at whichever of max_nodes / max_depth is hit first.
        """
        roots = self.get_root_objects()
        queue: deque[str] = deque()
        for raw in roots:
            self._cache_object(raw)
            queue.append(raw["elementId"])

        depth = 0
        while queue and len(self.objects_by_id) < max_nodes:
            if max_depth is not None and depth >= max_depth:
                break
            depth += 1

            # Expand one whole BFS level per batch instead of one node at a time.
            level_ids = list(queue)
            queue.clear()

            edges_by_source = self.related_objects(level_ids)
            parent_by_child_id: dict[str, str] = {}
            candidate_ids: dict[str, None] = {}
            for element_id in level_ids:
                obj = self.objects_by_id[element_id]
                obj.relationships_by_plane.clear()
                for edge in edges_by_source.get(element_id, []):
                    relationship_id = edge["sourceRelationship"]
                    plane = _relationship_plane(relationship_id)
                    target_id = edge["object"]["elementId"]
                    obj.relationships_by_plane.setdefault(plane, {}).setdefault(relationship_id, []).append(target_id)
                    if plane == "hierarchy" and relationship_id == "HasChildren":
                        parent_by_child_id.setdefault(target_id, element_id)
                    if target_id not in self.objects_by_id:
                        candidate_ids.setdefault(target_id, None)

            next_ids = list(candidate_ids)
            if not next_ids:
                break

            # Respect max_nodes mid-level too, so huge levels don't overshoot the cap.
            remaining_budget = max_nodes - len(self.objects_by_id)
            if remaining_budget <= 0:
                break
            next_ids = next_ids[:remaining_budget]

            for raw in self.list_objects(next_ids):
                self._cache_object(raw)
                self.objects_by_id[raw["elementId"]].parent_id = parent_by_child_id.get(raw["elementId"])
                queue.append(raw["elementId"])

        # Resolve schemas for every type seen, once, batched.
        type_ids = sorted({obj.type_element_id for obj in self.objects_by_id.values()})
        self.query_object_types(type_ids)

    def discover_by_type(self, type_element_id: str) -> None:
        """Targeted discovery: fetch all instances of a known type directly.

        Skips the tree walk entirely - the most efficient path when the type
        of interest is already known on a large address space.
        """
        payload = self._get("/objects", params={"typeElementId": type_element_id, "includeMetadata": "true"})
        for raw in payload.get("result", []):
            self._cache_object(raw)
        self.query_object_types([type_element_id])

    def _cache_object(self, raw: dict[str, Any]) -> None:
        self.objects_by_id[raw["elementId"]] = DiscoveredObject(
            element_id=raw["elementId"],
            display_name=raw["displayName"],
            type_element_id=raw["typeElementId"],
            is_composition=bool(raw.get("isComposition")),
        )

    def print_tree(self) -> None:
        # O(n): parent_id is set during discover(), no need to rescan all objects per node.
        roots = [o for o in self.objects_by_id.values() if o.parent_id is None]
        visited: set[str] = set()
        for root in roots:
            self._print_node(root, indent=0, visited=visited)

    def _print_node(self, obj: DiscoveredObject, indent: int, visited: set[str]) -> None:
        # Relationships can be cyclic (a component pointing back at its parent), and the
        # same target may appear under HasChildren and HasComponent; without this guard the
        # walk recurses forever and prints duplicates.
        if obj.element_id in visited:
            return
        visited.add(obj.element_id)

        object_type = self.object_types_by_id.get(obj.type_element_id, {})
        type_name = object_type.get("displayName", obj.type_element_id)
        marker = "[composition]" if obj.is_composition else ""
        print(f"{'  ' * indent}- {obj.display_name} ({type_name}) {marker}".rstrip())

        children = list(obj.relationships_by_plane.get("hierarchy", {}).get("HasChildren", []))
        components = list(obj.relationships_by_plane.get("composition", {}).get("HasComponent", []))
        for child_id in children + components:
            child = self.objects_by_id.get(child_id)
            if child is not None:
                self._print_node(child, indent + 1, visited)
        for relationship_id, targets in obj.relationships_by_plane.get("opcuaGraph", {}).items():
            for target_id in targets:
                target = self.objects_by_id.get(target_id)
                if target is not None:
                    print(f"{'  ' * (indent + 1)}- [OPC UA {relationship_id}] {target.display_name}")

    def print_values_for_composition_roots(self) -> None:
        """Match component values back to their schema property names."""
        composition_roots = [o for o in self.objects_by_id.values() if o.is_composition]
        if not composition_roots:
            return

        values = self.get_values([o.element_id for o in composition_roots], max_depth=0)

        # BFS discovery may have stopped at --max-nodes before reaching some
        # component elementIds; resolve any we haven't cached yet, in one batch.
        missing_ids = sorted(
            {
                component_id
                for result in values.values()
                for component_id in (result.get("components") or {})
                if component_id not in self.objects_by_id
            }
        )
        for raw in self.list_objects(missing_ids):
            self._cache_object(raw)

        for obj in composition_roots:
            result = values.get(obj.element_id)
            if not result:
                continue
            components = result.get("components") or {}
            if not components:
                continue

            schema = self.object_types_by_id.get(obj.type_element_id, {}).get("schema", {})
            properties = schema.get("properties", {})
            print(f"\nValues for '{obj.display_name}' ({obj.type_element_id}):")
            for component_id, vqt in components.items():
                component = self.objects_by_id.get(component_id)
                property_name = component.display_name if component else component_id
                in_schema = " (declared in schema)" if property_name in properties else " (extended)"
                print(f"  {property_name}{in_schema} = {vqt['value']!r} [{vqt['quality']}]")


def main() -> int:
    parser = argparse.ArgumentParser(description="Generic i3X discovery client example")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000/v1", help="i3X server base URL")
    parser.add_argument("--max-nodes", type=int, default=200, help="Cap on discovered objects")
    parser.add_argument("--max-depth", type=int, default=1, help="Cap on BFS levels traversed from the roots")
    parser.add_argument(
        "--type-element-id",
        default=None,
        help="Skip the tree walk; fetch only instances of this typeElementId (fast path for huge address spaces)",
    )
    parser.add_argument("--no-values", action="store_true", help="Skip reading/printing current values")
    parser.add_argument("--timeout", type=float, default=10.0, help="HTTP/socket timeout in seconds")
    parser.add_argument("--insecure", action="store_true", help="Disable TLS certificate verification")
    parser.add_argument("--username", default=None, help="HTTP Basic Auth username (e.g. nginx proxy auth)")
    parser.add_argument("--password", default=None, help="HTTP Basic Auth password")
    args = parser.parse_args()

    client = I3XClient(
        args.base_url,
        verify_ssl=not args.insecure,
        timeout=args.timeout,
        username=args.username,
        password=args.password,
    )

    try:
        info = client.get_info()
        print(f"Connected to {info.get('serverName', 'i3X server')} (spec {info.get('specVersion')})")

        if args.type_element_id:
            client.discover_by_type(args.type_element_id)
        else:
            client.discover(max_nodes=args.max_nodes, max_depth=args.max_depth)
        print(f"\nDiscovered {len(client.objects_by_id)} object(s), {len(client.object_types_by_id)} type(s)\n")

        if args.type_element_id:
            for obj in client.objects_by_id.values():
                print(f"- {obj.display_name} ({obj.element_id})")
        else:
            client.print_tree()

        if not args.no_values:
            client.print_values_for_composition_roots()
    except I3XRequestError as exc:
        print(f"Request failed: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
