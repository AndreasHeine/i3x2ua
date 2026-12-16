from __future__ import annotations

import asyncio
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from asyncua import ua
from asyncua.client.client import Client
from asyncua.client.ua_client import UaClient, UaClientState
from asyncua.client.ua_session import UaSession
from asyncua.common.subscription import Subscription
from asyncua.common.utils import Buffer
from asyncua.ua.attribute_ids import AttributeIds
from asyncua.ua.status_codes import StatusCodes
from asyncua.ua.uaerrors import UaError, UaStatusCodeError

from i3x_server.application.services.model_query import ModelQueryService
from i3x_server.domain.ports.opcua import (
    DataValueDTO,
    OpcUaDataChangeHandler,
    OpcUaNodeInfo,
    OpcUaReferenceTypeInfo,
)
from i3x_server.infrastructure.opcua.batching import chunked, halved_size, split_batch
from i3x_server.infrastructure.opcua.browse import _gather_cancelled_on_failure, browse_tree
from i3x_server.infrastructure.opcua.client import (
    OpcUaClient,
    OpcUaNamespaceInfo,
    OpcUaOperationalLimits,
    model_refresh_budget,
)
from i3x_server.infrastructure.opcua.connection import _assert_file_exists
from i3x_server.infrastructure.opcua.object_types import _to_json_compatible
from i3x_server.infrastructure.opcua.values import _to_explicit_ua_variant
from i3x_server.model.builder import ModelBuilder


def _status_error(code: int) -> UaStatusCodeError:
    return UaStatusCodeError(code)  # type: ignore[no-untyped-call]


@pytest.mark.asyncio
async def test_reference_names_come_from_reference_types_not_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    refs = [
        ua.ReferenceDescription(
            NodeId=ua.ExpandedNodeId(ua.Int32(index), ua.Int16(2)),
            ReferenceTypeId=ua.NodeId(ua.Int32(type_id), ua.Int16(namespace)),
            BrowseName=ua.QualifiedName(target_name, 2),
        )
        for index, type_id, namespace, target_name in [
            (1001, 36, 0, "JobOrderResults"),
            (1002, 36, 0, "MyVar"),
            (1003, 5001, 2, "AckedState"),
        ]
    ]
    reads: list[str] = []
    inverse_reads: list[str] = []

    async def read_names(nodes: list[Any], attr: AttributeIds, batch_size: int | None = None) -> list[ua.DataValue]:
        del batch_size
        node_ids = [node.nodeid.to_string() for node in nodes]
        if attr == AttributeIds.InverseName:
            inverse_reads.extend(node_ids)
            # Real asyncua shape: LocalizedText attribute value; some servers publish bare strings.
            inverse_names = {"i=36": ua.LocalizedText("EventSourceOf"), "ns=2;i=5001": "MonitoredBy"}
            return [ua.DataValue(ua.Variant(inverse_names[node_id])) for node_id in node_ids]
        assert attr == AttributeIds.BrowseName
        reads.extend(node_ids)
        names = {"i=36": "HasEventSource", "ns=2;i=5001": "Monitors"}
        return [ua.DataValue(ua.Variant(ua.QualifiedName(names[node_id]))) for node_id in node_ids]

    monkeypatch.setattr(client, "read_attribute_batch_limited", read_names)
    cache: dict[str, str] = {}
    inverse: dict[str, str] = {}
    await client.read_reference_type_browse_names(refs, cache, inverse)
    converted = client.to_reference_infos(refs, cache, inverse)
    assert [ref.reference_browse_name for ref in converted] == ["HasEventSource", "HasEventSource", "Monitors"]
    assert [ref.reference_inverse_name for ref in converted] == ["EventSourceOf", "EventSourceOf", "MonitoredBy"]
    assert [ref.target_node_id for ref in converted] == [ref.NodeId.to_string() for ref in refs]
    assert [ref.reference_type_id for ref in converted] == [ref.ReferenceTypeId.to_string() for ref in refs]
    assert reads == ["i=36", "ns=2;i=5001"]
    assert inverse_reads == ["i=36", "ns=2;i=5001"]
    await client.read_reference_type_browse_names(refs, cache, inverse)
    assert reads == ["i=36", "ns=2;i=5001"]
    assert inverse_reads == ["i=36", "ns=2;i=5001"]


@pytest.mark.asyncio
async def test_reference_type_inverse_name_read_failure_degrades(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A server that rejects the ``InverseName`` read must not fail the model browse."""
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    refs = [
        ua.ReferenceDescription(
            NodeId=ua.ExpandedNodeId(ua.Int32(1001), ua.Int16(2)),
            ReferenceTypeId=ua.NodeId(ua.Int32(36)),
            BrowseName=ua.QualifiedName("MyVar", 2),
        )
    ]

    async def read_names(nodes: list[Any], attr: AttributeIds, batch_size: int | None = None) -> list[ua.DataValue]:
        del batch_size
        if attr == AttributeIds.InverseName:
            raise RuntimeError("server rejects attribute read")
        return [ua.DataValue(ua.Variant(ua.QualifiedName("HasEventSource"))) for _ in nodes]

    monkeypatch.setattr(client, "read_attribute_batch_limited", read_names)
    caplog.set_level("WARNING", logger="i3x_server.infrastructure.opcua.node_reading")
    names: dict[str, str] = {}
    inverse: dict[str, str] = {}
    await client.read_reference_type_browse_names(refs, names, inverse)
    assert names == {"i=36": "HasEventSource"}
    assert inverse == {}
    assert "inverse names unavailable" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_name", [None, ua.QualifiedName(""), ua.QualifiedName(None)])
async def test_reference_type_name_failure_does_not_use_target_name(
    monkeypatch: pytest.MonkeyPatch, invalid_name: Any
) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    refs = [
        ua.ReferenceDescription(
            NodeId=ua.ExpandedNodeId(ua.Int32(1001), ua.Int16(2)),
            ReferenceTypeId=ua.NodeId(ua.Int32(36)),
            BrowseName=ua.QualifiedName("JobOrderResults", 2),
        )
    ]

    async def read_names(nodes: list[Any], attr: AttributeIds, batch_size: int | None = None) -> list[ua.DataValue]:
        del nodes, attr, batch_size
        return [ua.DataValue(ua.Variant(invalid_name))]

    monkeypatch.setattr(client, "read_attribute_batch_limited", read_names)
    with pytest.raises(ValueError, match="Cannot read BrowseName for reference type"):
        await client.read_reference_type_browse_names(refs, {})


@pytest.mark.asyncio
async def test_browse_tree_to_relationship_types_uses_type_names(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    client.limits_cache = OpcUaOperationalLimits(max_nodes_per_browse=1, max_nodes_per_read=1)
    reads: list[str] = []

    async def read_infos(entries: list[tuple[Any, str | None]]) -> list[OpcUaNodeInfo]:
        return [
            OpcUaNodeInfo(
                node_id=node.nodeid.to_string(),
                parent_node_id=parent_id,
                browse_name="MyVar" if parent_id else "Objects",
                display_name="MyVar" if parent_id else "Objects",
                node_class="Object",
                data_type=None,
            )
            for node, parent_id in entries
        ]

    async def browse_refs(
        nodes: list[Any],
        max_nodes_per_browse: int,
        reference_type_id: int = 0,
        browse_direction: ua.BrowseDirection = ua.BrowseDirection.Forward,
        include_subtypes: bool = True,
    ) -> list[tuple[Any, list[ua.ReferenceDescription]]]:
        del max_nodes_per_browse, reference_type_id, browse_direction, include_subtypes
        output: list[tuple[Any, list[ua.ReferenceDescription]]] = []
        for node in nodes:
            source_id = node.nodeid.to_string()
            target_id = {"i=85": 1001, "ns=2;i=1001": 1002}.get(source_id)
            refs = (
                [
                    ua.ReferenceDescription(
                        NodeId=ua.ExpandedNodeId(ua.Int32(target_id), ua.Int16(2)),
                        ReferenceTypeId=ua.NodeId(ua.Int32(36)),
                        BrowseName=ua.QualifiedName("MyVar", 2),
                    )
                ]
                if target_id is not None
                else []
            )
            output.append((node, refs))
        return output

    async def read_names(nodes: list[Any], attr: AttributeIds, batch_size: int | None = None) -> list[ua.DataValue]:
        del batch_size
        if attr == AttributeIds.InverseName:
            return [ua.DataValue(ua.Variant(ua.LocalizedText("EventSourceOf"))) for _ in nodes]
        assert attr == AttributeIds.BrowseName
        reads.extend(node.nodeid.to_string() for node in nodes)
        return [ua.DataValue(ua.Variant(ua.QualifiedName("HasEventSource"))) for _ in nodes]

    async def namespaces() -> list[OpcUaNamespaceInfo]:
        return [
            OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="OPC UA"),
            OpcUaNamespaceInfo(uri="urn:server", display_name="Server"),
            OpcUaNamespaceInfo(uri="urn:instances", display_name="Instances"),
        ]

    async def supertypes(reference_type_id: str) -> list[str]:
        assert reference_type_id == "i=36"
        return ["HasEventSource", "NonHierarchicalReferences"]

    monkeypatch.setattr(client, "read_node_infos_limited", read_infos)
    monkeypatch.setattr(client, "browse_references_descriptions", browse_refs)
    monkeypatch.setattr(client, "browse_children_descriptions", browse_refs)
    monkeypatch.setattr(client, "read_attribute_batch_limited", read_names)
    monkeypatch.setattr(client, "get_namespace_infos", namespaces)
    monkeypatch.setattr(client, "resolve_reference_type_supertype_browse_names", supertypes)
    model = await ModelBuilder(client).build()
    items = await ModelQueryService(client, model).get_relationship_types("http://opcfoundation.org/UA/")
    forward_id = "nsu=http://opcfoundation.org/UA/;i=36"
    inverse_id = f"opcua_inverse:{forward_id}"
    assert {item["elementId"] for item in items} == {forward_id, inverse_id}
    by_id = {item["elementId"]: item for item in items}
    assert by_id[forward_id]["relationshipId"] == "HasEventSource"
    assert by_id[inverse_id]["relationshipId"] == "EventSourceOf"
    assert {item["displayName"] for item in items} == {"HasEventSource", "EventSourceOf"}
    assert by_id[forward_id]["reverseOf"] == inverse_id
    assert by_id[inverse_id]["reverseOf"] == forward_id
    assert all("inverseName" not in item for item in items)
    assert reads == ["i=36"]
    assert model.graph_relationship_names == {forward_id, inverse_id}
    assert model.graph_relationship_inverse_by_id[forward_id] == inverse_id
    assert (
        sum(
            1
            for relationships in model.graph_related_by_id.values()
            for relationship_id, _target_id in relationships
            if relationship_id == forward_id
        )
        == 2
    )
    assert (
        sum(
            1
            for relationships in model.graph_related_by_id.values()
            for relationship_id, _target_id in relationships
            if relationship_id == inverse_id
        )
        == 2
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("child_count", [2, 3])
async def test_browse_tree_enforces_total_node_budget(monkeypatch: pytest.MonkeyPatch, child_count: int) -> None:
    """The traversal accepts exactly the budget, but rejects an additional unique node."""
    monkeypatch.setenv("I3X_OPCUA_BROWSE_TREE_MAX_NODES", "3")
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    client.limits_cache = OpcUaOperationalLimits(max_nodes_per_browse=2, max_nodes_per_read=2)

    class _NodeId:
        def __init__(self, value: str) -> None:
            self.value = value

        def to_string(self) -> str:
            return self.value

    nodes = {node_id: SimpleNamespace(nodeid=_NodeId(node_id)) for node_id in ("root", "child-1", "child-2", "child-3")}
    raw_node_calls: list[str] = []

    async def resolve_roots() -> list[Any]:
        return [nodes["root"]]

    async def read_node_infos(entries: list[tuple[Any, str | None]]) -> list[OpcUaNodeInfo]:
        return [
            OpcUaNodeInfo(
                node_id=node.nodeid.to_string(),
                parent_node_id=parent_id,
                browse_name=node.nodeid.to_string(),
                display_name=node.nodeid.to_string(),
                node_class="Object",
                data_type=None,
            )
            for node, parent_id in entries
        ]

    async def browse_all_references(
        node_batch: list[Any],
        max_nodes_per_browse: int,
        reference_type_id: int = 0,
        browse_direction: ua.BrowseDirection = ua.BrowseDirection.Forward,
    ) -> list[tuple[Any, list[Any]]]:
        del max_nodes_per_browse, reference_type_id
        assert browse_direction == ua.BrowseDirection.Both
        return [(node, []) for node in node_batch]

    async def browse_children(node_batch: list[Any], max_nodes_per_browse: int) -> list[tuple[Any, list[Any]]]:
        del max_nodes_per_browse
        children = [SimpleNamespace(NodeId=_NodeId(f"child-{index}")) for index in range(1, child_count + 1)]
        cycle_to_root = [SimpleNamespace(NodeId=_NodeId("root"))]
        return [
            (
                node,
                children
                if node.nodeid.to_string() == "root"
                else cycle_to_root
                if node.nodeid.to_string() == "child-1"
                else [],
            )
            for node in node_batch
        ]

    def raw_node(node_id: _NodeId) -> Any:
        raw_node_calls.append(node_id.to_string())
        return nodes[node_id.to_string()]

    monkeypatch.setattr(client, "resolve_browse_roots", resolve_roots)
    monkeypatch.setattr(client, "read_node_infos_limited", read_node_infos)
    monkeypatch.setattr(client, "browse_references_descriptions", browse_all_references)
    monkeypatch.setattr(client, "browse_children_descriptions", browse_children)
    monkeypatch.setattr(client, "raw_node", raw_node)

    if child_count == 3:
        with pytest.raises(ValueError, match="browse tree exceeds.*3-node"):
            await browse_tree(client)
        assert raw_node_calls == ["child-1", "child-2", "child-3"]
    else:
        assert len(await browse_tree(client)) == 3
        assert raw_node_calls == ["child-1", "child-2", "root"]


class _FakeNode:
    def __init__(self, value: Any = None, error: Exception | None = None) -> None:
        self._value = value
        self._error = error

    async def read_value(self) -> Any:
        if self._error is not None:
            raise self._error
        return self._value

    async def read_data_value(self) -> Any:
        if self._error is not None:
            raise self._error
        return self._value

    async def read_raw_history(
        self,
        starttime: datetime | None,
        endtime: datetime | None,
        numvalues: int,
        return_bounds: bool,
    ) -> Any:
        del starttime, endtime, numvalues, return_bounds
        if self._error is not None:
            raise self._error
        return self._value


class _FakeClient:
    def __init__(self, node_error: Exception | None = None) -> None:
        self.security_string: str | None = None
        self.connected = False
        self.disconnected = False
        self._node_error = node_error

    async def set_security_string(self, value: str) -> None:
        self.security_string = value

    async def connect(
        self,
        auto_reconnect: bool,
        reconnect_max_delay: float,
        reconnect_request_timeout: float,
    ) -> None:
        del auto_reconnect, reconnect_max_delay, reconnect_request_timeout
        self.connected = True

    async def disconnect(self) -> None:
        self.disconnected = True

    def get_node(self, _node_id: str) -> _FakeNode:
        return _FakeNode(3, error=self._node_error)

    async def create_subscription(self, publishing_interval_ms: float, handler: Any) -> Any:
        return SimpleNamespace(interval=publishing_interval_ms, handler=handler)


class _FakeSubscription:
    def __init__(self) -> None:
        self.deleted = False
        self.nodes: list[Any] = []

    async def subscribe_data_change(self, nodes: list[Any]) -> list[int]:
        self.nodes = nodes
        return [1 for _ in nodes]

    async def delete(self) -> None:
        self.deleted = True


class _FakeUaClient:
    def __init__(self) -> None:
        self.browse_calls = 0
        self.browse_next_calls = 0
        self.browse_next_batches: list[list[bytes]] = []
        self.fail_browse_once = False
        self.fail_browse_next_once = False
        self.browse_continuation_point: bytes | None = None

    async def browse(self, params: Any) -> list[Any]:
        self.browse_calls += 1
        if self.fail_browse_once:
            self.fail_browse_once = False
            raise RuntimeError("connection is closed")
        return [
            SimpleNamespace(
                References=[],
                ContinuationPoint=self.browse_continuation_point,
            )
            for _ in params.NodesToBrowse
        ]

    async def browse_next(self, params: Any) -> list[Any]:
        self.browse_next_calls += 1
        self.browse_next_batches.append(list(params.ContinuationPoints))
        if self.fail_browse_next_once:
            self.fail_browse_next_once = False
            raise RuntimeError("connection is not open")
        return [SimpleNamespace(References=[], ContinuationPoint=None) for _ in params.ContinuationPoints]


class _FakeNodeId:
    def __init__(self, value: str) -> None:
        self._value = value

    def to_string(self) -> str:
        return self._value


class _FakeBrowseNode:
    def __init__(self, value: str) -> None:
        self.nodeid = _FakeNodeId(value)


def test_chunk_and_json_helpers() -> None:
    assert chunked(["a", "b", "c"], 2) == [["a", "b"], ["c"]]
    assert chunked([1, 2, 3], 2) == [[1, 2], [3]]

    raw = {
        "now": datetime(2026, 1, 1, 12, 0, 0),
        "list": [1, {"nested": (2, 3)}],
        "other": object(),
    }
    out = _to_json_compatible(raw)
    assert isinstance(out["now"], str)
    assert out["list"][1]["nested"] == [2, 3]
    assert isinstance(out["other"], str)


def test_batching_helpers_split_and_clamp() -> None:
    """Consolidated batch arithmetic: halving keeps the first half non-empty, sizes clamp to 1."""
    assert split_batch([1, 2, 3, 4]) == ([1, 2], [3, 4])
    assert split_batch([1, 2, 3]) == ([1], [2, 3])
    assert split_batch([1]) == ([1], [])
    assert halved_size([1, 2, 3, 4]) == 2
    assert halved_size([1]) == 1
    assert chunked([1, 2], 0) == [[1], [2]]
    assert chunked([], 3) == []


def test_to_json_compatible_encodes_byte_payloads_as_base64() -> None:
    """Raw ByteString values must use the gateway's base64 convention, not a Python repr.

    ``str(b'\\xff\\x00')`` would publish ``"b'\\xff\\x00'"`` on the read path while the write path
    expects base64 (``history.py``), so a round-trip of the same ByteString fails.
    """
    assert _to_json_compatible(b"\xff\x00") == "/wA="
    assert _to_json_compatible(bytearray(b"\xff\x00")) == "/wA="
    assert _to_json_compatible(memoryview(b"\xff\x00")) == "/wA="
    assert _to_json_compatible({"raw": b"\xff\x00"}) == {"raw": "/wA="}
    assert _to_json_compatible([b"\xff\x00"]) == ["/wA="]


@pytest.mark.asyncio
async def test_gather_cancelled_on_failure_cancels_and_awaits_siblings() -> None:
    """A failing sibling must not keep issuing requests against a possibly dying session."""
    started = asyncio.Event()
    cancelled = asyncio.Event()
    baseline = len(asyncio.all_tasks())

    async def failing() -> None:
        # Deterministic ordering: fail only after the sibling is parked, never after a fixed sleep.
        await started.wait()
        raise RuntimeError("browse failed")

    async def slow() -> str:
        started.set()
        try:
            # Park indefinitely; the failure path must cancel it.
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "never reached"

    with pytest.raises(RuntimeError, match="browse failed"):
        await _gather_cancelled_on_failure([failing(), slow()])

    assert started.is_set()
    assert cancelled.is_set()
    # No orphaned tasks survive the failure path.
    assert len(asyncio.all_tasks()) == baseline


@pytest.mark.asyncio
async def test_gather_cancelled_on_failure_returns_results_in_order() -> None:
    others_done = asyncio.Event()
    remaining = 2  # the non-zero siblings that must complete before value(0) resumes

    async def value(index: int) -> int:
        nonlocal remaining
        if index == 0:
            # Park until the siblings have completed, so completion order differs from
            # input order without relying on wall-clock sleeps.
            await others_done.wait()
        else:
            remaining -= 1
            if remaining == 0:
                others_done.set()
            await asyncio.sleep(0)
        return index

    assert await _gather_cancelled_on_failure([value(index) for index in range(3)]) == [0, 1, 2]


def test_to_explicit_ua_variant_builds_typed_variant() -> None:
    variant = _to_explicit_ua_variant(60, "Double")

    assert variant is not None
    assert variant.VariantType == ua.VariantType.Double
    assert variant.Value == 60


def test_to_explicit_ua_variant_returns_none_for_unknown_type() -> None:
    assert _to_explicit_ua_variant(60, "UnknownType") is None


def test_to_explicit_ua_variant_preserves_schema_approved_null() -> None:
    variant = _to_explicit_ua_variant(None, "Double")

    assert variant is not None
    assert variant.VariantType == ua.VariantType.Null
    assert variant.Value is None


def test_assert_file_exists(tmp_path: Path) -> None:
    present = tmp_path / "present.pem"
    present.write_text("x", encoding="utf-8")
    _assert_file_exists(present, "cert")
    with pytest.raises(FileNotFoundError):
        _assert_file_exists(tmp_path / "missing.pem", "cert")


@pytest.mark.asyncio
async def test_read_positive_int_and_retry_detection() -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    cast(Any, client).raw_client = SimpleNamespace(get_node=lambda _id: _FakeNode(7))
    assert await client.read_positive_int("ns=0;i=1") == 7

    cast(Any, client).raw_client = SimpleNamespace(get_node=lambda _id: _FakeNode(0))
    assert await client.read_positive_int("ns=0;i=1") is None

    cast(Any, client).raw_client = SimpleNamespace(get_node=lambda _id: _FakeNode(error=RuntimeError("boom")))
    assert await client.read_positive_int("ns=0;i=1") is None

    assert client.should_retry_after_disconnect(RuntimeError("connection is closed")) is True
    assert client.should_retry_after_disconnect(RuntimeError("Connection reset by peer")) is True
    assert client.should_retry_after_disconnect(RuntimeError("BadSessionClosed")) is True
    assert client.should_retry_after_disconnect(RuntimeError("different error")) is False


def test_retry_detection_distinguishes_connection_loss_from_timeouts() -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")

    assert client.should_retry_after_disconnect(_status_error(StatusCodes.BadSessionClosed)) is True
    assert client.should_retry_after_disconnect(_status_error(StatusCodes.BadNodeIdUnknown)) is False
    assert client.should_retry_after_disconnect(ConnectionError("client is disconnected")) is True
    assert client.should_retry_after_disconnect(TimeoutError()) is False
    assert client.should_retry_after_disconnect(asyncio.TimeoutError()) is False
    assert (
        client.should_retry_after_disconnect(ConnectionError("Timed out waiting for client to reconnect after 10s"))
        is False
    )


def test_history_gap_classification_uses_status_codes_not_error_text() -> None:
    """History gaps are the bad status codes; a good status with no data is not a gap."""

    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")

    assert client.is_history_missing_or_unsupported(_status_error(StatusCodes.BadHistoryOperationUnsupported)) is True
    assert client.is_history_missing_or_unsupported(_status_error(StatusCodes.BadNoData)) is True
    assert client.is_history_missing_or_unsupported(_status_error(StatusCodes.BadNoDataAvailable)) is True
    assert client.is_history_missing_or_unsupported(_status_error(StatusCodes.GoodNoData)) is False
    assert client.is_history_missing_or_unsupported(_status_error(StatusCodes.BadUserAccessDenied)) is False
    assert client.is_history_missing_or_unsupported(_status_error(StatusCodes.BadTooManyOperations)) is False

    # Servers that answer outside the status-code path still classify by their wording.
    assert client.is_history_missing_or_unsupported(RuntimeError("HistoryOperationUnsupported")) is True
    assert client.is_history_missing_or_unsupported(RuntimeError("BadHistoryOperationUnsupported")) is True
    assert client.is_history_missing_or_unsupported(RuntimeError("HistoryRead not supported")) is True
    assert client.is_history_missing_or_unsupported(RuntimeError("BadNoData")) is True
    assert client.is_history_missing_or_unsupported(RuntimeError("No data exists for the requested time range")) is True
    assert client.is_history_missing_or_unsupported(RuntimeError("GoodNoData")) is False
    assert client.is_history_missing_or_unsupported(RuntimeError("different error")) is False


def test_batch_limit_classification_uses_status_codes_not_error_text() -> None:
    """The batch split fires on BadTooManyOperations; the other "too many" codes do not."""

    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")

    assert client.is_too_many_operations_error(_status_error(StatusCodes.BadTooManyOperations)) is True
    assert client.is_too_many_operations_error(_status_error(StatusCodes.BadTooManyMatches)) is False
    assert client.is_too_many_operations_error(_status_error(StatusCodes.BadTooManySessions)) is False
    assert client.is_too_many_operations_error(_status_error(StatusCodes.BadTooManyMonitoredItems)) is False
    assert client.is_too_many_operations_error(RuntimeError("too many operations")) is True
    assert client.is_too_many_operations_error(RuntimeError("different error")) is False


def _client_with_real_uaclient() -> tuple[OpcUaClient, UaClient]:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840", reconnect_request_timeout_seconds=0.2)
    uaclient = UaClient()
    cast(Any, client).raw_client = SimpleNamespace(uaclient=uaclient)
    return client, uaclient


def test_apply_client_state_maps_asyncua_states() -> None:
    client, uaclient = _client_with_real_uaclient()

    client.apply_client_state(UaClientState.CONNECTED)
    assert client.get_connection_snapshot().state == "Connected"

    client.apply_client_state(UaClientState.RECONNECTING)
    assert client.get_connection_snapshot().state == "Reconnecting"

    uaclient._disconnect_requested = True
    client.apply_client_state(UaClientState.DISCONNECTED)
    assert client.get_connection_snapshot().state == "Disconnected"


@pytest.mark.asyncio
async def test_wait_for_reconnect_returns_once_connected() -> None:
    client, uaclient = _client_with_real_uaclient()
    uaclient._set_state(UaClientState.RECONNECTING)

    waiter = asyncio.create_task(client.wait_for_reconnect(RuntimeError("connection is closed")))

    # Deterministic: the waiter parks once it has registered its state listener; yield
    # cooperatively until that registration happens instead of guessing a wall-clock delay.
    async def listener_registered() -> None:
        while not uaclient._state_listeners:  # noqa: ASYNC110
            await asyncio.sleep(0)

    await asyncio.wait_for(listener_registered(), timeout=1)
    assert not waiter.done()
    uaclient._set_state(UaClientState.CONNECTED)

    await asyncio.wait_for(waiter, timeout=1)


@pytest.mark.asyncio
async def test_wait_for_reconnect_raises_connection_error_on_timeout() -> None:
    client, uaclient = _client_with_real_uaclient()
    uaclient._set_state(UaClientState.RECONNECTING)

    with pytest.raises(ConnectionError, match="did not reconnect"):
        await client.wait_for_reconnect(RuntimeError("connection is closed"))


@pytest.mark.asyncio
async def test_wait_for_reconnect_reports_lost_session_to_asyncua(monkeypatch: pytest.MonkeyPatch) -> None:
    client, uaclient = _client_with_real_uaclient()
    uaclient._set_state(UaClientState.CONNECTED)
    notified: list[bool] = []
    monkeypatch.setattr(uaclient, "notify_transport_lost", lambda: notified.append(True))

    await client.wait_for_reconnect(_status_error(StatusCodes.BadSessionIdInvalid))
    await client.wait_for_reconnect(RuntimeError("connection is closed"))

    assert notified == [True]


@pytest.mark.asyncio
async def test_read_history_values_treats_unsupported_history_as_empty() -> None:
    class _HistoryUaClient:
        async def history_read(self, params: Any) -> list[Any]:
            results = []
            for item in params.NodesToRead:
                if item.NodeId.to_string() == "ns=2;s=bad":
                    status = ua.StatusCode(ua.UInt32(StatusCodes.BadHistoryOperationUnsupported))
                    results.append(ua.HistoryReadResult(StatusCode=status))
                else:
                    results.append(
                        ua.HistoryReadResult(HistoryData=ua.HistoryData(DataValues=[ua.DataValue(ua.Variant(1))]))
                    )
            return results

    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    cast(Any, client).raw_client = SimpleNamespace(
        get_node=lambda node_id: SimpleNamespace(nodeid=ua.NodeId.from_string(node_id)),
        uaclient=_HistoryUaClient(),
    )
    client.limits_cache = OpcUaOperationalLimits(None, None, 10)

    values = await client.read_history_values(["ns=2;s=good", "ns=2;s=bad"], None, None)

    assert len(values["ns=2;s=good"]) == 1
    assert values["ns=2;s=bad"] == []


@pytest.mark.asyncio
async def test_read_history_values_propagates_unrelated_history_status() -> None:
    """Only missing/unsupported history reads as empty; any other status stays an error."""

    class _HistoryUaClient:
        async def history_read(self, params: Any) -> list[Any]:
            del params
            return [ua.HistoryReadResult(StatusCode=ua.StatusCode(ua.UInt32(StatusCodes.BadUserAccessDenied)))]

    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    cast(Any, client).raw_client = SimpleNamespace(
        get_node=lambda node_id: SimpleNamespace(nodeid=ua.NodeId.from_string(node_id)),
        uaclient=_HistoryUaClient(),
    )
    client.limits_cache = OpcUaOperationalLimits(None, None, 10)

    with pytest.raises(UaError):
        await client.read_history_values(["ns=2;s=denied"], None, None)


@pytest.mark.asyncio
async def test_read_history_batch_splits_on_too_many_operations_status() -> None:
    """A server-side batch limit reported as a status code halves the batch."""

    class _HistoryUaClient:
        def __init__(self) -> None:
            self.batch_sizes: list[int] = []

        async def history_read(self, params: Any) -> list[Any]:
            self.batch_sizes.append(len(params.NodesToRead))
            if len(params.NodesToRead) > 1:
                raise _status_error(StatusCodes.BadTooManyOperations)
            node_id = params.NodesToRead[0].NodeId.to_string()
            return [
                ua.HistoryReadResult(
                    HistoryData=ua.HistoryData(DataValues=[ua.DataValue(ua.Variant(f"{node_id}:value"))])
                )
            ]

    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    fake_uaclient = _HistoryUaClient()
    cast(Any, client).raw_client = SimpleNamespace(
        get_node=lambda node_id: SimpleNamespace(nodeid=ua.NodeId.from_string(node_id)),
        uaclient=fake_uaclient,
    )

    results = await client.read_history_batch(ua.ReadRawModifiedDetails(), ["ns=2;s=first", "ns=2;s=second"], None)

    assert fake_uaclient.batch_sizes == [2, 1, 1]
    assert [result.StatusCode.is_good() for result in results] == [True, True]


@pytest.mark.asyncio
async def test_read_history_values_batches_nodes_and_continuation_points() -> None:
    class _HistoryUaClient:
        def __init__(self) -> None:
            self.calls: list[list[tuple[str, bytes | None]]] = []

        async def history_read(self, params: Any) -> list[Any]:
            batch = [(item.NodeId.to_string(), item.ContinuationPoint) for item in params.NodesToRead]
            self.calls.append(batch)
            if batch[0][1] is None:
                return [
                    ua.HistoryReadResult(
                        ContinuationPoint=f"cp:{node_id}".encode(),
                        HistoryData=ua.HistoryData(DataValues=[ua.DataValue(ua.Variant(f"{node_id}:first"))]),
                    )
                    for node_id, _ in batch
                ]
            return [
                ua.HistoryReadResult(
                    HistoryData=ua.HistoryData(DataValues=[ua.DataValue(ua.Variant(f"{node_id}:next"))])
                )
                for node_id, _ in batch
            ]

    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    fake_uaclient = _HistoryUaClient()
    cast(Any, client).raw_client = SimpleNamespace(
        get_node=lambda node_id: SimpleNamespace(nodeid=ua.NodeId.from_string(node_id)),
        uaclient=fake_uaclient,
    )
    client.limits_cache = OpcUaOperationalLimits(None, None, 10)

    values = await client.read_history_values(["ns=2;s=first", "ns=2;s=second"], None, None)

    assert [len(value) for value in values.values()] == [2, 2]
    assert fake_uaclient.calls == [
        [("ns=2;s=first", None), ("ns=2;s=second", None)],
        [("ns=2;s=first", b"cp:ns=2;s=first"), ("ns=2;s=second", b"cp:ns=2;s=second")],
    ]
    metrics = client.snapshot_runtime_metrics()
    assert metrics.history_read_calls == 2
    assert metrics.history_read_nodes == 2


@pytest.mark.asyncio
async def test_multi_attribute_read_batches_different_attributes() -> None:
    class _ReadUaClient:
        def __init__(self) -> None:
            self.batches: list[list[tuple[str, int]]] = []

        async def read(self, params: Any) -> list[ua.DataValue]:
            batch = [(item.NodeId.to_string(), item.AttributeId) for item in params.NodesToRead]
            self.batches.append(batch)
            return [ua.DataValue(ua.Variant(attribute_id)) for _, attribute_id in batch]

    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    fake_uaclient = _ReadUaClient()
    cast(Any, client).raw_client = SimpleNamespace(uaclient=fake_uaclient)
    nodes = [
        SimpleNamespace(nodeid=ua.NodeId.from_string("ns=2;s=first")),
        SimpleNamespace(nodeid=ua.NodeId.from_string("ns=2;s=second")),
    ]

    values = await client.read_attribute_pairs(
        [
            (nodes[0], AttributeIds.BrowseName),
            (nodes[0], AttributeIds.DisplayName),
            (nodes[1], AttributeIds.BrowseName),
            (nodes[1], AttributeIds.DisplayName),
        ],
        batch_size=3,
    )

    assert len(fake_uaclient.batches) == 2
    assert [len(batch) for batch in fake_uaclient.batches] == [3, 1]
    assert len(values) == 4


@pytest.mark.asyncio
async def test_node_description_is_read_with_required_node_attributes(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    client.limits_cache = OpcUaOperationalLimits(
        max_nodes_per_browse=10,
        max_nodes_per_read=10,
        max_nodes_per_history_read_data=None,
    )
    node = SimpleNamespace(nodeid=ua.NodeId.from_string("ns=2;s=Device"))
    attribute_batches: list[list[AttributeIds]] = []
    values_by_attribute = {
        AttributeIds.BrowseName: ua.QualifiedName("Device", 7),
        AttributeIds.DisplayName: ua.LocalizedText("Device"),
        AttributeIds.NodeClass: ua.NodeClass.Object,
        AttributeIds.Description: ua.LocalizedText("Device description"),
        AttributeIds.EventNotifier: 0,
    }

    async def read_attributes(
        node_attributes: list[tuple[Any, AttributeIds]], batch_size: int | None = None
    ) -> list[ua.DataValue]:
        del batch_size
        attribute_batches.append([attribute for _, attribute in node_attributes])
        return [
            ua.DataValue(ua.Variant(values_by_attribute[attribute]))
            if attribute in values_by_attribute
            else ua.DataValue()
            for _, attribute in node_attributes
        ]

    async def read_type_definitions(nodes: list[Any]) -> dict[str, str | None]:
        del nodes
        return {}

    monkeypatch.setattr(client, "read_attribute_pairs", read_attributes)
    monkeypatch.setattr(client, "read_type_definitions", read_type_definitions)

    result = await client.read_node_infos_limited([(node, None)])

    assert attribute_batches == [
        [
            AttributeIds.BrowseName,
            AttributeIds.DisplayName,
            AttributeIds.NodeClass,
            AttributeIds.Description,
            AttributeIds.DataType,
            AttributeIds.AccessLevel,
            AttributeIds.UserAccessLevel,
            AttributeIds.EventNotifier,
            AttributeIds.Executable,
            AttributeIds.UserExecutable,
        ]
    ]
    assert result[0].description == "Device description"
    assert result[0].browse_name_namespace_index == 7


@pytest.mark.asyncio
async def test_fallback_node_description_is_read_with_node_names(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    node = SimpleNamespace(nodeid=ua.NodeId.from_string("ns=2;s=Reset"))
    requested_attributes: list[AttributeIds] = []
    values_by_attribute = {
        AttributeIds.BrowseName: ua.QualifiedName("Reset", 7),
        AttributeIds.DisplayName: ua.LocalizedText("Reset"),
        AttributeIds.NodeClass: ua.NodeClass.Method,
        AttributeIds.Description: ua.LocalizedText("Reset method"),
    }

    async def read_attributes(
        node_attributes: list[tuple[Any, AttributeIds]], batch_size: int | None = None
    ) -> list[ua.DataValue]:
        del batch_size
        requested_attributes.extend(attribute for _, attribute in node_attributes)
        return [
            ua.DataValue(ua.Variant(values_by_attribute[attribute]))
            if attribute in values_by_attribute
            else ua.DataValue()
            for _, attribute in node_attributes
        ]

    monkeypatch.setattr(client, "read_attribute_pairs", read_attributes)

    result = await client.read_node_info(node, None)

    assert requested_attributes == [
        AttributeIds.BrowseName,
        AttributeIds.DisplayName,
        AttributeIds.NodeClass,
        AttributeIds.Description,
        AttributeIds.DataType,
        AttributeIds.AccessLevel,
        AttributeIds.UserAccessLevel,
        AttributeIds.EventNotifier,
        AttributeIds.Executable,
        AttributeIds.UserExecutable,
    ]
    assert result.description == "Reset method"
    assert result.browse_name_namespace_index == 7


@pytest.mark.asyncio
async def test_fallback_variable_access_levels_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    node = SimpleNamespace(nodeid=ua.NodeId.from_string("ns=2;s=Temperature"))
    requested_attributes: list[AttributeIds] = []
    values_by_attribute = {
        AttributeIds.BrowseName: ua.QualifiedName("Temperature"),
        AttributeIds.DisplayName: ua.LocalizedText("Temperature"),
        AttributeIds.NodeClass: ua.NodeClass.Variable,
        AttributeIds.Description: ua.LocalizedText(None),
        AttributeIds.DataType: ua.NodeId(ua.Int32(11)),
        AttributeIds.AccessLevel: 3,
        AttributeIds.UserAccessLevel: 2,
    }

    async def read_attributes(
        node_attributes: list[tuple[Any, AttributeIds]], batch_size: int | None = None
    ) -> list[ua.DataValue]:
        del batch_size
        requested_attributes.extend(attribute for _, attribute in node_attributes)
        return [
            ua.DataValue(ua.Variant(values_by_attribute[attribute]))
            if attribute in values_by_attribute
            else ua.DataValue()
            for _, attribute in node_attributes
        ]

    async def read_type_definition() -> ua.NodeId:
        return ua.NodeId(ua.Int32(63))

    monkeypatch.setattr(client, "read_attribute_pairs", read_attributes)
    monkeypatch.setattr(node, "read_type_definition", read_type_definition, raising=False)

    result = await client.read_node_info(node, None)

    assert requested_attributes == [
        AttributeIds.BrowseName,
        AttributeIds.DisplayName,
        AttributeIds.NodeClass,
        AttributeIds.Description,
        AttributeIds.DataType,
        AttributeIds.AccessLevel,
        AttributeIds.UserAccessLevel,
        AttributeIds.EventNotifier,
        AttributeIds.Executable,
        AttributeIds.UserExecutable,
    ]
    assert result.access_level == 3
    assert result.user_access_level == 2


@pytest.mark.asyncio
async def test_fallback_method_executable_attributes_are_class_specific(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    node = SimpleNamespace(nodeid=ua.NodeId.from_string("ns=2;s=Reset"))
    requested_attributes: list[AttributeIds] = []
    values_by_attribute = {
        AttributeIds.BrowseName: ua.QualifiedName("Reset"),
        AttributeIds.DisplayName: ua.LocalizedText("Reset"),
        AttributeIds.NodeClass: ua.NodeClass.Method,
        AttributeIds.Description: ua.LocalizedText(None),
        AttributeIds.Executable: True,
        AttributeIds.UserExecutable: False,
    }

    async def read_attributes(
        node_attributes: list[tuple[Any, AttributeIds]], batch_size: int | None = None
    ) -> list[ua.DataValue]:
        del batch_size
        requested_attributes.extend(attribute for _, attribute in node_attributes)
        return [
            ua.DataValue(ua.Variant(values_by_attribute[attribute]))
            if attribute in values_by_attribute
            else ua.DataValue(StatusCode=ua.StatusCode(ua.UInt32(StatusCodes.BadAttributeIdInvalid)))
            for _, attribute in node_attributes
        ]

    monkeypatch.setattr(client, "read_attribute_pairs", read_attributes)

    result = await client.read_node_info(node, None)

    assert requested_attributes == [
        AttributeIds.BrowseName,
        AttributeIds.DisplayName,
        AttributeIds.NodeClass,
        AttributeIds.Description,
        AttributeIds.DataType,
        AttributeIds.AccessLevel,
        AttributeIds.UserAccessLevel,
        AttributeIds.EventNotifier,
        AttributeIds.Executable,
        AttributeIds.UserExecutable,
    ]
    assert result.executable is True
    assert result.user_executable is False


@pytest.mark.asyncio
async def test_batch_variable_access_levels_are_included_in_node_info(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    client.limits_cache = OpcUaOperationalLimits(max_nodes_per_browse=None, max_nodes_per_read=10)
    node = SimpleNamespace(nodeid=ua.NodeId.from_string("ns=2;s=Temperature"))
    requested_attributes: list[AttributeIds] = []
    values_by_attribute = {
        AttributeIds.BrowseName: ua.QualifiedName("Temperature"),
        AttributeIds.DisplayName: ua.LocalizedText("Temperature"),
        AttributeIds.NodeClass: ua.NodeClass.Variable,
        AttributeIds.Description: ua.LocalizedText(None),
        AttributeIds.DataType: ua.NodeId(ua.Int32(11)),
        AttributeIds.AccessLevel: 1,
        AttributeIds.UserAccessLevel: 3,
    }

    async def read_attributes(
        node_attributes: list[tuple[Any, AttributeIds]], batch_size: int | None = None
    ) -> list[ua.DataValue]:
        del batch_size
        requested_attributes.extend(attribute for _, attribute in node_attributes)
        return [
            ua.DataValue(ua.Variant(values_by_attribute[attribute]))
            if attribute in values_by_attribute
            else ua.DataValue()
            for _, attribute in node_attributes
        ]

    async def read_type_definitions(nodes: list[Any]) -> dict[str, str | None]:
        del nodes
        return {}

    monkeypatch.setattr(client, "read_attribute_pairs", read_attributes)
    monkeypatch.setattr(client, "read_type_definitions", read_type_definitions)

    result = await client.read_node_infos_limited([(node, None)])

    assert requested_attributes == [
        AttributeIds.BrowseName,
        AttributeIds.DisplayName,
        AttributeIds.NodeClass,
        AttributeIds.Description,
        AttributeIds.DataType,
        AttributeIds.AccessLevel,
        AttributeIds.UserAccessLevel,
        AttributeIds.EventNotifier,
        AttributeIds.Executable,
        AttributeIds.UserExecutable,
    ]
    assert result[0].access_level == 1
    assert result[0].user_access_level == 3


@pytest.mark.asyncio
async def test_node_info_candidate_attributes_are_read_once_for_mixed_node_classes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    client.limits_cache = OpcUaOperationalLimits(max_nodes_per_browse=None, max_nodes_per_read=20)
    object_node = SimpleNamespace(nodeid=ua.NodeId.from_string("ns=2;s=Device"))
    variable_node = SimpleNamespace(nodeid=ua.NodeId.from_string("ns=2;s=Temperature"))
    entries = [(object_node, None), (variable_node, "ns=2;s=Device")]
    node_ids = {
        object_node.nodeid.to_string(): (
            ua.QualifiedName("Device"),
            ua.LocalizedText("Device"),
            ua.NodeClass.Object,
        ),
        variable_node.nodeid.to_string(): (
            ua.QualifiedName("Temperature"),
            ua.LocalizedText("Temperature"),
            ua.NodeClass.Variable,
        ),
    }
    attribute_batches: list[list[AttributeIds]] = []

    async def read_attributes(
        node_attributes: list[tuple[Any, AttributeIds]], batch_size: int | None = None
    ) -> list[ua.DataValue]:
        del batch_size
        attribute_batches.append([attribute for _, attribute in node_attributes])
        values: list[ua.DataValue] = []
        for node, attribute in node_attributes:
            browse_name, display_name, node_class = node_ids[node.nodeid.to_string()]
            values_by_attribute: dict[AttributeIds, Any] = {
                AttributeIds.BrowseName: browse_name,
                AttributeIds.DisplayName: display_name,
                AttributeIds.NodeClass: node_class,
                AttributeIds.Description: ua.LocalizedText(None),
            }
            if node_class == ua.NodeClass.Object:
                values_by_attribute[AttributeIds.EventNotifier] = 1
            else:
                values_by_attribute.update(
                    {
                        AttributeIds.DataType: ua.NodeId(ua.Int32(11)),
                        AttributeIds.AccessLevel: 1,
                        AttributeIds.UserAccessLevel: 3,
                    }
                )
            value = values_by_attribute.get(attribute)
            values.append(ua.DataValue(ua.Variant(value)) if value is not None else ua.DataValue())
        return values

    async def read_type_definitions(nodes: list[Any]) -> dict[str, str | None]:
        assert nodes == [object_node, variable_node]
        return {}

    monkeypatch.setattr(client, "read_attribute_pairs", read_attributes)
    monkeypatch.setattr(client, "read_type_definitions", read_type_definitions)

    result = await client.read_node_infos_limited(entries)

    assert len(attribute_batches) == 1
    assert len(attribute_batches[0]) == 20
    assert [node.access_level for node in result] == [None, 1]
    assert [node.event_notifier for node in result] == [True, False]


@pytest.mark.asyncio
async def test_subscription_capabilities_read_as_one_batch() -> None:
    class _ReadUaClient:
        def __init__(self) -> None:
            self.calls = 0

        async def read(self, params: Any) -> list[ua.DataValue]:
            self.calls += 1
            return [ua.DataValue(ua.Variant(10)) for _ in params.NodesToRead]

    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    fake_uaclient = _ReadUaClient()
    cast(Any, client).raw_client = SimpleNamespace(
        get_node=lambda node_id: SimpleNamespace(nodeid=ua.NodeId.from_string(node_id)),
        uaclient=fake_uaclient,
    )
    client.limits_cache = OpcUaOperationalLimits(None, 10)

    capabilities = await client.get_subscription_capabilities()

    assert fake_uaclient.calls == 1
    assert capabilities.max_monitored_items_per_call == 10
    assert capabilities.max_subscriptions == 10
    assert capabilities.max_monitored_items == 10
    assert capabilities.max_subscriptions_per_session == 10
    assert capabilities.max_monitored_items_per_subscription == 10


@pytest.mark.asyncio
async def test_subscription_wrapper_methods() -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    fake = _FakeClient()
    cast(Any, client).raw_client = fake

    # The handler is never called by these wrapper methods, and the subscription handle is
    # opaque by contract, so its publishing interval is read back dynamically.
    created = await client.create_datachange_subscription(500.0, handler=cast(OpcUaDataChangeHandler, object()))
    assert cast(Any, created).interval == 500.0

    subscription = _FakeSubscription()
    handles = await client.subscribe_data_changes(subscription, ["ns=1;i=1", "ns=1;i=2"])
    assert handles == [1, 1]
    assert len(subscription.nodes) == 2

    await client.delete_subscription(subscription)
    assert subscription.deleted is True


def test_get_monitored_item_handles_maps_node_ids_to_current_server_handles() -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")

    def _item(node_id: str, server_handle: int) -> SimpleNamespace:
        return SimpleNamespace(node=SimpleNamespace(nodeid=ua.NodeId.from_string(node_id)), server_handle=server_handle)

    subscription = SimpleNamespace(
        is_deleted=False,
        subscription_id=7,
        _monitored_items={1: _item("ns=2;s=a", 101), 2: _item("ns=2;i=5", 102)},
    )

    handles = client.get_monitored_item_handles(subscription, ["ns=2;s=a", "ns=2;i=5", "ns=2;s=gone"])
    assert handles == {"ns=2;s=a": 101, "ns=2;i=5": 102}

    subscription.subscription_id = None
    assert client.get_monitored_item_handles(subscription, ["ns=2;s=a"]) is None
    subscription.subscription_id = 7
    subscription.is_deleted = True
    assert client.get_monitored_item_handles(subscription, ["ns=2;s=a"]) is None


@pytest.mark.asyncio
async def test_configure_security_none_and_missing_config(tmp_path: Path) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840", security_mode="None")
    cast(Any, client).raw_client = _FakeClient()
    await client.configure_security_if_needed()
    assert client.using_security is False

    with pytest.raises(ValueError):
        bad = OpcUaClient(endpoint="opc.tcp://localhost:4840", security_mode="Sign")
        cast(Any, bad).raw_client = _FakeClient()
        await bad.configure_security_if_needed()

    cert = tmp_path / "client-cert.pem"
    key = tmp_path / "client-key.pem"
    cert.write_text("cert", encoding="utf-8")
    key.write_text("key", encoding="utf-8")

    secure = OpcUaClient(
        endpoint="opc.tcp://localhost:4840",
        security_mode="Sign",
        security_policy="Basic256Sha256",
        client_cert_path=str(cert),
        client_key_path=str(key),
        client_key_password="pw",
    )
    secure_fake = _FakeClient()
    cast(Any, secure).raw_client = secure_fake
    await secure.configure_security_if_needed()
    assert secure.using_security is True
    assert secure_fake.security_string is not None
    assert "Basic256Sha256,Sign" in secure_fake.security_string


@pytest.mark.asyncio
async def test_handle_reconnected_calls_listeners_even_if_one_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")

    called: list[str] = []

    async def ok_listener() -> None:
        called.append("ok")

    async def failing_listener() -> None:
        called.append("fail")
        raise RuntimeError("listener failed")

    client.add_reconnect_listener(failing_listener)
    client.add_reconnect_listener(ok_listener)

    typedef_loads = 0

    async def _count_typedef_load() -> None:
        nonlocal typedef_loads
        typedef_loads += 1

    monkeypatch.setattr(client, "load_additional_typedefinitions", _count_typedef_load)

    client.on_asyncua_reconnected(True)
    await client.handle_reconnected()
    assert called == ["fail", "ok"]
    assert typedef_loads == 0

    client.on_asyncua_reconnected(False)
    await client.handle_reconnected()
    assert typedef_loads == 1
    await client.handle_reconnected()
    assert typedef_loads == 1


@pytest.mark.asyncio
async def test_reconnect_handler_loop_runs_follow_up_work_outside_supervisor() -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    handled = asyncio.Event()

    async def listener() -> None:
        handled.set()

    client.add_reconnect_listener(listener)
    task = asyncio.create_task(client.reconnect_handler_loop())
    try:
        client.on_asyncua_reconnected(True)
        await asyncio.wait_for(handled.wait(), timeout=1)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def test_supervised_client_reports_finished_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    asyncua_client = cast(Any, client).raw_client
    assert asyncua_client.reconnected_callback == client.on_asyncua_reconnected

    async def _base_finalize(self: Any, reused: bool) -> None:
        del self, reused

    monkeypatch.setattr(Client, "_finalize_reconnect", _base_finalize)
    client.set_connection_state("Reconnecting")

    asyncio.run(asyncua_client._finalize_reconnect(False))

    assert client.get_connection_snapshot().state == "Connected"
    assert client.reconnected_event.is_set()


def test_reconnect_keeps_browse_metadata_as_stale_and_clears_limits() -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840", metadata_cache_ttl_seconds=0)

    cast(Any, client).limits_cache = object()
    cast(Any, client).subscription_caps_cache = object()
    cast(Any, client).namespace_infos_cache = (1.0, ["old-ns"])
    cast(Any, client).object_type_cache = (1.0, ["old-type"])
    cast(Any, client).reference_type_cache = (1.0, ["old-reference-type"])

    client.on_asyncua_reconnected(True)

    assert cast(Any, client).limits_cache is None
    assert cast(Any, client).subscription_caps_cache is None
    ns_cached_at, ns_value = cast(Any, client).namespace_infos_cache
    types_cached_at, types_value = cast(Any, client).object_type_cache
    reference_types_cached_at, reference_types_value = cast(Any, client).reference_type_cache
    assert ns_value == ["old-ns"]
    assert types_value == ["old-type"]
    assert reference_types_value == ["old-reference-type"]
    # Even with TTL 0 (never expire) the reconnect must force a refresh.
    assert not client.is_metadata_cache_entry_fresh(ns_cached_at)
    assert not client.is_metadata_cache_entry_fresh(types_cached_at)
    assert not client.is_metadata_cache_entry_fresh(reference_types_cached_at)


@pytest.mark.asyncio
async def test_reference_type_catalog_load_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    expected = [
        OpcUaReferenceTypeInfo(
            node_id="ns=2;i=100",
            browse_name="ConnectedTo",
            display_name="Connected To",
            namespace_uri="urn:references",
            inverse_name="ConnectedFrom",
            is_abstract=False,
        )
    ]
    calls = 0

    async def _load_reference_types() -> list[OpcUaReferenceTypeInfo]:
        nonlocal calls
        calls += 1
        cast(Any, client).reference_type_cache = (time.perf_counter(), expected)
        return expected

    monkeypatch.setattr(client, "_load_reference_types", _load_reference_types)

    first = await client.get_reference_types()
    second = await client.get_reference_types()

    assert first is second is expected
    assert calls == 1


@pytest.mark.asyncio
async def test_metadata_invalidated_by_reconnect_is_served_stale_without_blocking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    cast(Any, client).object_type_cache = client.invalidate_metadata_entry((time.perf_counter(), ["stale"]))
    release = asyncio.Event()
    calls = 0

    async def _slow_load() -> list[Any]:
        nonlocal calls
        calls += 1
        await release.wait()
        fresh: list[Any] = ["fresh"]
        cast(Any, client).object_type_cache = (time.perf_counter(), fresh)
        return fresh

    monkeypatch.setattr(client, "_load_object_types", _slow_load)

    results = await asyncio.wait_for(asyncio.gather(*(client.get_object_types() for _ in range(10))), 1)

    assert all(cast(list[Any], result) == ["stale"] for result in results)
    assert calls == 1
    release.set()
    await cast(Any, client).metadata_load_tasks["object_types"]
    assert cast(list[Any], await client.get_object_types()) == ["fresh"]


@pytest.mark.asyncio
async def test_operational_limits_and_subscription_caps_are_loaded_once_for_concurrent_callers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    release = asyncio.Event()
    calls = {"limits": 0, "caps": 0}
    limits = OpcUaOperationalLimits(max_nodes_per_browse=10, max_nodes_per_read=20)
    caps = object()

    async def _slow_limits() -> OpcUaOperationalLimits:
        calls["limits"] += 1
        await release.wait()
        cast(Any, client).limits_cache = limits
        return limits

    async def _slow_caps() -> Any:
        calls["caps"] += 1
        await release.wait()
        cast(Any, client).subscription_caps_cache = caps
        return caps

    monkeypatch.setattr(client, "_load_operational_limits", _slow_limits)
    monkeypatch.setattr(client, "_load_subscription_capabilities", _slow_caps)

    limit_waiters = [asyncio.create_task(client.get_operational_limits()) for _ in range(20)]
    caps_waiters = [asyncio.create_task(client.get_subscription_capabilities()) for _ in range(20)]
    await asyncio.sleep(0)
    release.set()

    assert all(result is limits for result in await asyncio.gather(*limit_waiters))
    assert all(result is caps for result in await asyncio.gather(*caps_waiters))
    assert calls == {"limits": 1, "caps": 1}


@pytest.mark.asyncio
async def test_expired_metadata_cache_serves_stale_while_one_background_reload_runs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    cast(Any, client).object_type_cache = (-1e9, ["stale"])
    calls = 0
    release = asyncio.Event()

    async def _slow_load() -> list[Any]:
        nonlocal calls
        calls += 1
        await release.wait()
        fresh: list[Any] = ["fresh"]
        cast(Any, client).object_type_cache = (time.perf_counter(), fresh)
        return fresh

    monkeypatch.setattr(client, "_load_object_types", _slow_load)

    caplog.set_level("INFO", logger="i3x_server.infrastructure.opcua.metadata_cache")
    results = await asyncio.wait_for(asyncio.gather(*(client.get_object_types() for _ in range(20))), 1)

    stale_logs = [r for r in caplog.records if "serving stale metadata" in r.getMessage()]
    assert len(stale_logs) == 1
    assert all(r.levelname == "WARNING" and "key=object_types" in r.getMessage() for r in stale_logs)
    assert all(cast(list[Any], result) == ["stale"] for result in results)
    assert calls == 1
    release.set()
    await cast(Any, client).metadata_load_tasks["object_types"]
    await asyncio.sleep(0)
    assert cast(list[Any], await client.get_object_types()) == ["fresh"]
    assert calls == 1
    assert cast(Any, client).metadata_load_tasks == {}
    recovered_logs = [r for r in caplog.records if "metadata refresh recovered" in r.getMessage()]
    assert len(recovered_logs) == 1
    assert "suppressed_events=19" in recovered_logs[0].getMessage()
    assert cast(Any, client).stale_metadata_incidents == {}

    cast(Any, client).object_type_cache = (-1e9, ["stale-again"])
    assert cast(list[Any], await client.get_object_types()) == ["stale-again"]
    await cast(Any, client).metadata_load_tasks["object_types"]
    await asyncio.sleep(0)
    assert len([r for r in caplog.records if "serving stale metadata" in r.getMessage()]) == 2
    assert len([r for r in caplog.records if "metadata refresh recovered" in r.getMessage()]) == 2


@pytest.mark.asyncio
async def test_failed_background_metadata_reload_keeps_serving_stale_value(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    cast(Any, client).namespace_infos_cache = (-1e9, ["stale"])

    async def _failing_load() -> list[Any]:
        raise RuntimeError("browse failed")

    monkeypatch.setattr(client, "_load_namespace_infos", _failing_load)

    caplog.set_level("INFO", logger="i3x_server.infrastructure.opcua.metadata_cache")
    assert cast(list[Any], await client.get_namespace_infos()) == ["stale"]
    with pytest.raises(RuntimeError):
        await cast(Any, client).metadata_load_tasks["namespace_infos"]
    assert cast(list[Any], await client.get_namespace_infos()) == ["stale"]
    with pytest.raises(RuntimeError):
        await cast(Any, client).metadata_load_tasks["namespace_infos"]

    stale_logs = [r for r in caplog.records if "serving stale metadata" in r.getMessage()]
    assert len(stale_logs) == 1
    assert cast(Any, client).stale_metadata_incidents["namespace_infos"][1] == 1
    assert not [r for r in caplog.records if "metadata refresh recovered" in r.getMessage()]


@pytest.mark.asyncio
async def test_cold_metadata_cache_is_loaded_once_for_concurrent_callers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    calls = 0
    release = asyncio.Event()

    async def _slow_load() -> list[Any]:
        nonlocal calls
        calls += 1
        await release.wait()
        return ["fresh"]

    monkeypatch.setattr(client, "_load_object_types", _slow_load)

    waiters = [asyncio.create_task(client.get_object_types()) for _ in range(20)]
    await asyncio.sleep(0)
    assert not any(waiter.done() for waiter in waiters)
    release.set()
    results = await asyncio.gather(*waiters)

    assert calls == 1
    assert all(cast(list[Any], result) == ["fresh"] for result in results)
    assert cast(Any, client).metadata_load_tasks == {}


@pytest.mark.asyncio
async def test_metadata_load_failure_is_shared_and_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    calls = 0

    async def _failing_load() -> list[Any]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        raise RuntimeError("browse failed")

    monkeypatch.setattr(client, "_load_namespace_infos", _failing_load)

    results = await asyncio.gather(*(client.get_namespace_infos() for _ in range(5)), return_exceptions=True)

    assert calls == 1
    assert all(isinstance(result, RuntimeError) for result in results)
    with pytest.raises(RuntimeError):
        await client.get_namespace_infos()
    assert calls == 2


@pytest.mark.asyncio
async def test_cancelled_caller_does_not_cancel_shared_metadata_load(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    release = asyncio.Event()

    async def _slow_load() -> list[Any]:
        await release.wait()
        return ["fresh"]

    monkeypatch.setattr(client, "_load_object_types", _slow_load)

    cancelled = asyncio.create_task(client.get_object_types())
    survivor = asyncio.create_task(client.get_object_types())
    await asyncio.sleep(0)
    cancelled.cancel()
    release.set()

    assert cast(list[Any], await survivor) == ["fresh"]
    with pytest.raises(asyncio.CancelledError):
        await cancelled


@pytest.mark.asyncio
async def test_browse_retry_after_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    fake_uaclient = _FakeUaClient()
    fake_uaclient.fail_browse_once = True
    cast(Any, client).raw_client = SimpleNamespace(uaclient=fake_uaclient)

    reconnect_calls = 0

    async def _fake_wait_for_reconnect(exc: Exception) -> None:
        del exc
        nonlocal reconnect_calls
        reconnect_calls += 1

    monkeypatch.setattr(client, "wait_for_reconnect", _fake_wait_for_reconnect)

    fake_node = _FakeBrowseNode("ns=1;i=100")
    out = await client.browse_references_descriptions(
        [fake_node],
        max_nodes_per_browse=10,
        reference_type_id=33,
    )

    assert reconnect_calls == 1
    assert fake_uaclient.browse_calls == 2
    assert len(out) == 1


@pytest.mark.asyncio
async def test_browse_next_retry_after_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    fake_uaclient = _FakeUaClient()
    fake_uaclient.fail_browse_next_once = True
    fake_uaclient.browse_continuation_point = b"cp1"
    cast(Any, client).raw_client = SimpleNamespace(uaclient=fake_uaclient)

    reconnect_calls = 0

    async def _fake_wait_for_reconnect(exc: Exception) -> None:
        del exc
        nonlocal reconnect_calls
        reconnect_calls += 1

    monkeypatch.setattr(client, "wait_for_reconnect", _fake_wait_for_reconnect)

    fake_node = _FakeBrowseNode("ns=1;i=200")
    out = await client.browse_references_descriptions(
        [fake_node],
        max_nodes_per_browse=10,
        reference_type_id=33,
    )

    assert reconnect_calls == 1
    assert fake_uaclient.browse_next_calls == 2
    assert len(out) == 1


@pytest.mark.asyncio
async def test_browse_next_batches_continuation_points() -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    fake_uaclient = _FakeUaClient()
    fake_uaclient.browse_continuation_point = b"next"
    cast(Any, client).raw_client = SimpleNamespace(uaclient=fake_uaclient)

    out = await client.browse_references_descriptions(
        [_FakeBrowseNode("ns=1;i=1"), _FakeBrowseNode("ns=1;i=2")],
        max_nodes_per_browse=10,
        reference_type_id=33,
    )

    assert fake_uaclient.browse_next_batches == [[b"next", b"next"]]
    assert len(out) == 2


@pytest.mark.asyncio
async def test_read_values_splits_batches_on_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BatchLimitedClient:
        def get_node(self, node_id: str) -> SimpleNamespace:
            return SimpleNamespace(node_id=node_id)

        async def read_values(self, nodes: list[Any]) -> list[Any]:
            if len(nodes) > 1:
                raise RuntimeError("too many operations")
            return [f"value-{nodes[0].node_id}"]

    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    cast(Any, client).raw_client = _BatchLimitedClient()

    async def _limits() -> OpcUaOperationalLimits:
        return OpcUaOperationalLimits(max_nodes_per_browse=None, max_nodes_per_read=10)

    monkeypatch.setattr(client, "get_operational_limits", _limits)

    values = await client.read_values(["a", "b", "c"])
    assert values == ["value-a", "value-b", "value-c"]


@pytest.mark.asyncio
async def test_read_values_returns_none_for_failing_single_node(monkeypatch: pytest.MonkeyPatch) -> None:
    class _AlwaysFailingClient:
        def get_node(self, node_id: str) -> SimpleNamespace:
            return SimpleNamespace(node_id=node_id)

        async def read_values(self, nodes: list[Any]) -> list[Any]:
            del nodes
            raise RuntimeError("read failed")

    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    cast(Any, client).raw_client = _AlwaysFailingClient()

    async def _limits() -> OpcUaOperationalLimits:
        return OpcUaOperationalLimits(max_nodes_per_browse=None, max_nodes_per_read=10)

    monkeypatch.setattr(client, "get_operational_limits", _limits)

    values = await client.read_values(["only-node"])
    assert values == [None]


@pytest.mark.asyncio
async def test_read_values_propagates_transport_failure_instead_of_no_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lost transport must read as a failure, not as a missing value (GoodNoData)."""

    class _TimeoutClient:
        def get_node(self, node_id: str) -> SimpleNamespace:
            return SimpleNamespace(node_id=node_id)

        async def read_values(self, nodes: list[Any]) -> list[Any]:
            del nodes
            raise TimeoutError("read timed out")

    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    cast(Any, client).raw_client = _TimeoutClient()

    async def _limits() -> OpcUaOperationalLimits:
        return OpcUaOperationalLimits(max_nodes_per_browse=None, max_nodes_per_read=10)

    monkeypatch.setattr(client, "get_operational_limits", _limits)

    with pytest.raises(TimeoutError):
        await client.read_values(["a", "b"])

    # A split half that hits a transport failure aborts the whole read the same way.
    class _SplitTimeoutClient:
        def get_node(self, node_id: str) -> SimpleNamespace:
            return SimpleNamespace(node_id=node_id)

        async def read_values(self, nodes: list[Any]) -> list[Any]:
            if len(nodes) > 1:
                raise RuntimeError("too many operations")
            raise TimeoutError("read timed out")

    cast(Any, client).raw_client = _SplitTimeoutClient()
    with pytest.raises(TimeoutError):
        await client.read_values(["a", "b"])


@pytest.mark.asyncio
async def test_get_namespace_infos_tolerates_partial_metadata_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    class _NodeId:
        def __init__(self, value: str) -> None:
            self._value = value

        def to_string(self) -> str:
            return self._value

    class _Node:
        def __init__(
            self,
            node_id: str,
            display_name: str | None = None,
            value: Any = None,
            value_error: Exception | None = None,
        ) -> None:
            self.nodeid = _NodeId(node_id)
            self._display_name = display_name
            self._value = value
            self._value_error = value_error

        async def read_display_name(self) -> SimpleNamespace:
            return SimpleNamespace(Text=self._display_name or "")

        async def read_value(self) -> Any:
            if self._value_error is not None:
                raise self._value_error
            return self._value

    class _NamespaceMetaClient:
        def __init__(self) -> None:
            self._nodes: dict[str, _Node] = {
                "i=2254": _Node("i=2254", value=["urn:test:server"]),
                "i=11715": _Node("i=11715"),
                "component-ok": _Node("component-ok", display_name="Component Ok"),
                "component-fail": _Node("component-fail", display_name="Component Fail"),
                "uri-ok": _Node("uri-ok", value="urn:ok"),
                "uri-fail": _Node("uri-fail", value_error=TimeoutError("metadata timeout")),
                "version-ok": _Node("version-ok", value="2.0"),
            }

        def get_node(self, node_id: Any) -> _Node:
            key = node_id.to_string() if hasattr(node_id, "to_string") else str(node_id)
            return self._nodes[key]

    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    cast(Any, client).raw_client = _NamespaceMetaClient()

    async def _namespaces() -> list[str]:
        return ["urn:ok", "urn:fail"]

    async def _limits() -> OpcUaOperationalLimits:
        return OpcUaOperationalLimits(max_nodes_per_browse=16, max_nodes_per_read=16)

    async def browse_children_descriptions(nodes: list[Any], max_nodes_per_browse: int) -> list[tuple[Any, list[Any]]]:
        del max_nodes_per_browse
        if len(nodes) == 1 and nodes[0].nodeid.to_string() == "i=11715":
            return [
                (
                    nodes[0],
                    [
                        SimpleNamespace(BrowseName=SimpleNamespace(Name="Namespace"), NodeId="component-ok"),
                        SimpleNamespace(BrowseName=SimpleNamespace(Name="Namespace"), NodeId="component-fail"),
                    ],
                )
            ]
        return [
            (
                nodes[0],
                [
                    SimpleNamespace(BrowseName=SimpleNamespace(Name="NamespaceUri"), NodeId="uri-ok"),
                    SimpleNamespace(BrowseName=SimpleNamespace(Name="NamespaceVersion"), NodeId="version-ok"),
                ],
            ),
            (
                nodes[1],
                [SimpleNamespace(BrowseName=SimpleNamespace(Name="NamespaceUri"), NodeId="uri-fail")],
            ),
        ]

    monkeypatch.setattr(client, "get_namespaces", _namespaces)
    monkeypatch.setattr(client, "get_operational_limits", _limits)
    monkeypatch.setattr(client, "browse_children_descriptions", browse_children_descriptions)

    infos = await client.get_namespace_infos()

    assert infos == [
        OpcUaNamespaceInfo(
            uri="urn:ok",
            display_name="Component Ok",
            namespace_version="2.0",
            server_uri="urn:test:server",
        ),
        OpcUaNamespaceInfo(uri="urn:fail", display_name="", server_uri="urn:test:server"),
    ]


class _RefTypeNode:
    def __init__(self, node_id: str, browse_name: str) -> None:
        self.nodeid = SimpleNamespace(to_string=lambda: node_id)
        self._browse_name = browse_name

    async def read_browse_name(self) -> SimpleNamespace:
        return SimpleNamespace(Name=self._browse_name)


class _RefTypeClient:
    """Reference type tree where HasComponent and HasProperty share ancestors."""

    SUPERTYPES = {
        "HasComponent": "Aggregates",
        "HasProperty": "Aggregates",
        "Aggregates": "HasChild",
        "HasChild": "HierarchicalReferences",
        "HierarchicalReferences": "References",
        "References": None,
    }

    def __init__(self) -> None:
        self.browsed: list[str] = []

    def get_node(self, node_id: Any) -> _RefTypeNode:
        key = node_id.to_string() if hasattr(node_id, "to_string") else str(node_id)
        return _RefTypeNode(key, key)


def _ref_type_browse_stub(fake_client: _RefTypeClient) -> Any:
    async def browse_references_descriptions(
        nodes: list[Any],
        max_nodes_per_browse: int,
        reference_type_id: int,
        browse_direction: Any = None,
        include_subtypes: bool = True,
    ) -> list[tuple[Any, list[Any]]]:
        del max_nodes_per_browse, reference_type_id, browse_direction, include_subtypes
        node = nodes[0]
        node_id = node.nodeid.to_string()
        fake_client.browsed.append(node_id)
        supertype = _RefTypeClient.SUPERTYPES[node_id]
        if supertype is None:
            return [(node, [])]
        return [(node, [SimpleNamespace(NodeId=SimpleNamespace(to_string=lambda s=supertype: s))])]

    return browse_references_descriptions


@pytest.mark.asyncio
async def test_reference_type_supertypes_cache_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """The node-id keyed chain cache must not accumulate every reference type ever browsed."""
    fake_client = _RefTypeClient()
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    cast(Any, client).raw_client = fake_client
    monkeypatch.setattr(
        "i3x_server.infrastructure.opcua.metadata_cache._REFERENCE_TYPE_SUPERTYPES_CACHE_MAX_ENTRIES", 2
    )
    monkeypatch.setattr(client, "browse_references_descriptions", _ref_type_browse_stub(fake_client))

    assert await client.resolve_reference_type_supertype_browse_names("HasComponent") == [
        "HasComponent",
        "Aggregates",
        "HasChild",
        "HierarchicalReferences",
        "References",
    ]
    assert len(client._reference_type_supertypes_cache) == 2
    assert set(client._reference_type_supertypes_cache) == {"Aggregates", "HasComponent"}

    # Resident entries are hits; ancestors evicted past the cap are browsed again.
    fake_client.browsed.clear()
    assert await client.resolve_reference_type_supertype_browse_names("HasComponent") == [
        "HasComponent",
        "Aggregates",
        "HasChild",
        "HierarchicalReferences",
        "References",
    ]
    assert fake_client.browsed == []

    fake_client.browsed.clear()
    assert await client.resolve_reference_type_supertype_browse_names("HasChild") == [
        "HasChild",
        "HierarchicalReferences",
        "References",
    ]
    # The evicted ancestors are browsed again, and the cache stays bounded.
    assert fake_client.browsed == ["HasChild", "HierarchicalReferences", "References"]
    assert len(client._reference_type_supertypes_cache) == 2
    assert set(client._reference_type_supertypes_cache) == {"HierarchicalReferences", "HasChild"}


def test_metadata_dict_cache_read_promotes_and_evicts() -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840", metadata_cache_ttl_seconds=0)
    cache: dict[str, tuple[float, list[str]]] = {}

    for key in ("a", "b", "c"):
        client._metadata_dict_cache_write(cache, key, [key], max_entries=2)
    assert list(cache) == ["b", "c"]

    assert client._metadata_dict_cache_read(cache, "b") == ["b"]
    assert list(cache) == ["c", "b"]

    client._metadata_dict_cache_write(cache, "d", ["d"], max_entries=2)
    assert list(cache) == ["b", "d"]
    assert client._metadata_dict_cache_read(cache, "c") is None


def test_metadata_dict_cache_read_drops_stale_entries() -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840", metadata_cache_ttl_seconds=1)
    cache: dict[str, tuple[float, list[str]]] = {"a": (float("-inf"), ["stale"])}

    assert client._metadata_dict_cache_read(cache, "a") is None
    assert cache == {}


@pytest.mark.asyncio
async def test_resolve_reference_type_supertypes_caches_every_ancestor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_client = _RefTypeClient()
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    cast(Any, client).raw_client = fake_client
    monkeypatch.setattr(client, "browse_references_descriptions", _ref_type_browse_stub(fake_client))

    assert await client.resolve_reference_type_supertype_browse_names("HasComponent") == [
        "HasComponent",
        "Aggregates",
        "HasChild",
        "HierarchicalReferences",
        "References",
    ]
    assert fake_client.browsed == [
        "HasComponent",
        "Aggregates",
        "HasChild",
        "HierarchicalReferences",
        "References",
    ]

    # The shared ancestors are already cached, so only HasProperty itself is browsed.
    fake_client.browsed.clear()
    assert await client.resolve_reference_type_supertype_browse_names("HasProperty") == [
        "HasProperty",
        "Aggregates",
        "HasChild",
        "HierarchicalReferences",
        "References",
    ]
    assert fake_client.browsed == ["HasProperty"]

    fake_client.browsed.clear()
    assert await client.resolve_reference_type_supertype_browse_names("HasChild") == [
        "HasChild",
        "HierarchicalReferences",
        "References",
    ]
    assert fake_client.browsed == []


class _BatchReadNode:
    def __init__(self, node_id: str) -> None:
        self.nodeid = node_id

    async def read_data_value(self) -> ua.DataValue:
        return ua.DataValue(ua.Variant(f"single:{self.nodeid}"))


class _BatchReadClient:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.batches: list[list[str]] = []

    def get_node(self, node_id: Any) -> _BatchReadNode:
        return _BatchReadNode(str(node_id))

    async def read_attributes(self, nodes: list[_BatchReadNode], attr: Any = None) -> list[ua.DataValue]:
        assert attr == AttributeIds.Value
        self.batches.append([node.nodeid for node in nodes])
        if self.error is not None:
            raise self.error
        return [ua.DataValue(ua.Variant(f"batch:{node.nodeid}")) for node in nodes]


def _variant_values(values: list[DataValueDTO]) -> list[Any]:
    """Payloads of the DTOs the client hands out at the port boundary."""
    return [value.value.value if value.value is not None else None for value in values]


def _batch_read_client(monkeypatch: pytest.MonkeyPatch, fake: _BatchReadClient) -> OpcUaClient:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    cast(Any, client).raw_client = fake

    async def _limits() -> OpcUaOperationalLimits:
        return OpcUaOperationalLimits(max_nodes_per_browse=None, max_nodes_per_read=3)

    monkeypatch.setattr(client, "get_operational_limits", _limits)
    return client


@pytest.mark.asyncio
async def test_read_data_values_uses_one_read_call_per_max_nodes_chunk(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _BatchReadClient()
    client = _batch_read_client(monkeypatch, fake)
    node_ids = [f"ns=2;i={idx}" for idx in range(7)]

    values = await client.read_data_values(node_ids)

    assert fake.batches == [node_ids[0:3], node_ids[3:6], node_ids[6:7]]
    assert _variant_values(values) == [f"batch:{node_id}" for node_id in node_ids]


@pytest.mark.asyncio
async def test_read_data_values_falls_back_to_per_node_reads_when_batch_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _BatchReadClient(error=RuntimeError("batched read failed"))
    client = _batch_read_client(monkeypatch, fake)
    node_ids = ["ns=2;i=1", "ns=2;i=2"]

    values = await client.read_data_values(node_ids)

    assert fake.batches == [node_ids]
    assert _variant_values(values) == [f"single:{node_id}" for node_id in node_ids]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        TimeoutError(),
        ConnectionError("Timed out waiting for client to reconnect (state=channel_open)"),
        _status_error(StatusCodes.BadTimeout),
        _status_error(StatusCodes.BadSessionClosed),
    ],
)
async def test_read_data_values_does_not_fan_out_transport_failures(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")

    async def fail_batch(nodes: list[Any], attr: AttributeIds) -> list[ua.DataValue]:
        raise error

    async def unexpected_fallback(node_ids: list[str]) -> list[ua.DataValue]:
        pytest.fail("A transport failure must not launch per-node reads")

    monkeypatch.setattr(client, "read_attribute_batch_limited", fail_batch)
    monkeypatch.setattr(client, "read_data_values_per_node", unexpected_fallback)
    with pytest.raises(type(error)):
        await client.read_data_values(["i=2256", "i=2259"])


@pytest.mark.asyncio
async def test_reconnect_activation_precedes_queued_application_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840", browse_concurrency=2)
    supervised = client.raw_client
    transport = supervised.uaclient
    protocol = transport._make_protocol()
    sent: list[str] = []
    supervised._supervisor_task = asyncio.current_task()
    transport.enter_reconnecting()

    async def send(
        request: Any, timeout: float | None = None, message_type: bytes = ua.MessageType.SecureMessage
    ) -> Buffer:
        sent.append(type(request).__name__)
        return Buffer(b"")

    async def teardown() -> None:
        pass

    async def activate() -> bool:
        transport._set_state(UaClientState.SOCKET_OPEN)
        await asyncio.sleep(0)
        transport._set_state(UaClientState.CHANNEL_OPEN)
        await asyncio.sleep(0)
        await transport._send_request(ua.ActivateSessionRequest())
        transport._set_state(UaClientState.CONNECTED)
        return True

    async def finalize(self: Client, reused: bool) -> None:
        assert reused

    monkeypatch.setattr(protocol, "send_request", send)
    monkeypatch.setattr(supervised, "_teardown_transport_only", teardown)
    monkeypatch.setattr(supervised, "_try_reactivate_existing_session", activate)
    monkeypatch.setattr(Client, "_finalize_reconnect", finalize)
    reads = [asyncio.create_task(transport._send_request(ua.ReadRequest())) for _ in range(8)]
    try:
        await asyncio.sleep(0)
        assert await asyncio.wait_for(supervised._reconnect_with_backoff(), timeout=1)
        await asyncio.wait_for(asyncio.gather(*reads), timeout=1)
        assert sent == ["ActivateSessionRequest"] + ["ReadRequest"] * 8
        assert client.reconnected_event.is_set()
        assert client.get_connection_snapshot().state == "Connected"
        assert supervised.nodes.server_state.session is transport.session
    finally:
        for task in reads:
            task.cancel()
        await asyncio.gather(*reads, return_exceptions=True)
        supervised._supervisor_task = None


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [UaClientState.CONNECTING, UaClientState.SOCKET_OPEN, UaClientState.CHANNEL_OPEN])
async def test_application_requests_wait_for_session_during_reconnect(
    monkeypatch: pytest.MonkeyPatch, state: UaClientState
) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840", reconnect_request_timeout_seconds=0.01)
    supervised = client.raw_client
    transport = supervised.uaclient
    protocol = transport._make_protocol()
    supervised._supervisor_task = asyncio.current_task()
    transport._set_state(state)
    sent: list[Any] = []

    async def send(
        request: Any, timeout: float | None = None, message_type: bytes = ua.MessageType.SecureMessage
    ) -> Buffer:
        sent.append(request)
        return Buffer(b"")

    monkeypatch.setattr(protocol, "send_request", send)
    try:
        with pytest.raises(ConnectionError, match="waiting for client to reconnect"):
            await transport._send_request(ua.ReadRequest())
        assert not sent
    finally:
        supervised._supervisor_task = None


@pytest.mark.asyncio
async def test_application_request_concurrency_is_shared(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840", browse_concurrency=2)
    transport = client.raw_client.uaclient
    transport._set_state(UaClientState.CONNECTED)
    protocol = transport._make_protocol()
    release = asyncio.Event()
    at_capacity = asyncio.Event()
    active = 0
    maximum = 0

    async def send(
        request: Any, timeout: float | None = None, message_type: bytes = ua.MessageType.SecureMessage
    ) -> Buffer:
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        if active == 2:
            at_capacity.set()
        try:
            await release.wait()
            return Buffer(b"")
        finally:
            active -= 1

    monkeypatch.setattr(protocol, "send_request", send)
    requests = [asyncio.create_task(transport._send_request(ua.ReadRequest())) for _ in range(6)]
    try:
        await asyncio.wait_for(at_capacity.wait(), timeout=1)
        assert maximum == 2
    finally:
        release.set()
        await asyncio.gather(*requests)
    assert maximum == 2


@pytest.mark.asyncio
async def test_reconnect_handshake_has_an_overall_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840", reconnect_request_timeout_seconds=0.1)
    client.raw_client.uaclient._make_protocol()
    client.raw_client.uaclient._set_state(UaClientState.CHANNEL_OPEN)

    async def stalled_activation(self: Client) -> bool:
        await asyncio.Event().wait()
        return True

    monkeypatch.setattr(Client, "_try_reactivate_existing_session", stalled_activation)
    # The client's own handshake deadline (0.1s) must fire before the outer safety net:
    # only the inner TimeoutError runs the disconnect handler below (disconnect_socket),
    # so the state assertions discriminate without comparing wall-clock elapsed time.
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(client.raw_client._try_reactivate_existing_session(), timeout=1)
    assert client.raw_client.uaclient.state is UaClientState.DISCONNECTED
    assert client.raw_client.uaclient.protocol is None


@pytest.mark.asyncio
async def test_request_deadline_includes_waiting_for_shared_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840", browse_concurrency=1)
    transport = client.raw_client.uaclient
    transport._set_state(UaClientState.CONNECTED)
    protocol = transport._make_protocol()
    occupied = asyncio.Event()
    release = asyncio.Event()
    sends = 0

    async def send(
        request: Any, timeout: float | None = None, message_type: bytes = ua.MessageType.SecureMessage
    ) -> Buffer:
        nonlocal sends
        sends += 1
        occupied.set()
        await release.wait()
        return Buffer(b"")

    monkeypatch.setattr(protocol, "send_request", send)
    first = asyncio.create_task(transport._send_request(ua.ReadRequest()))
    try:
        await asyncio.wait_for(occupied.wait(), timeout=1)
        with pytest.raises(TimeoutError):
            await transport._send_request(ua.ReadRequest(), timeout=0.01)
        assert sends == 1
    finally:
        release.set()
        await first
    await transport._send_request(ua.ReadRequest())
    assert sends == 2


@pytest.mark.asyncio
async def test_publish_does_not_occupy_application_request_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840", browse_concurrency=1)
    transport = client.raw_client.uaclient
    transport._set_state(UaClientState.CONNECTED)
    protocol = transport._make_protocol()
    publishing = asyncio.Event()
    release = asyncio.Event()

    async def send(
        request: Any, timeout: float | None = None, message_type: bytes = ua.MessageType.SecureMessage
    ) -> Buffer:
        if isinstance(request, ua.PublishRequest):
            assert timeout == 0
            publishing.set()
            await release.wait()
        return Buffer(b"")

    monkeypatch.setattr(protocol, "send_request", send)
    publish = asyncio.create_task(transport._send_request(ua.PublishRequest(), timeout=0))
    try:
        await asyncio.wait_for(publishing.wait(), timeout=1)
        # A publish must not consume the application budget: the read completes on its own,
        # so no wall-clock timeout is needed to prove it was not queued behind the publish.
        await transport._send_request(ua.ReadRequest())
    finally:
        release.set()
        await publish


@pytest.mark.asyncio
async def test_session_requests_forward_authentication_token_and_skip_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    """asyncua 2.2 passes an explicit session; the override must hand its token to the protocol.

    Without this the request would carry the default token and run the readiness hook a
    second time, so session-scoped service calls (activate/close, publish) would be sent
    against the wrong session.
    """
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840")
    transport = client.raw_client.uaclient
    protocol = transport._make_protocol()
    transport._set_state(UaClientState.CONNECTED)
    session = UaSession(transport)
    session.authentication_token = ua.NodeId(ua.Int32(42))
    calls: list[tuple[Any, dict[str, Any]]] = []

    async def send(
        request: Any,
        timeout: float | None = None,
        message_type: bytes = ua.MessageType.SecureMessage,
        *,
        authentication_token: Any = None,
        skip_pre_request_hook: bool = False,
    ) -> Buffer:
        calls.append(
            (request, {"authentication_token": authentication_token, "skip_pre_request_hook": skip_pre_request_hook})
        )
        return Buffer(b"")

    monkeypatch.setattr(protocol, "send_request", send)
    # Application request: still budgeted, but carries the session token.
    await transport._send_request(ua.ReadRequest(), session=session)
    # Publish bypasses the application budget and must carry the token too.
    await transport._send_request(ua.PublishRequest(), session=session)
    assert [type(request).__name__ for request, _ in calls] == ["ReadRequest", "PublishRequest"]
    for _, kwargs in calls:
        assert kwargs["authentication_token"] == session.authentication_token
        assert kwargs["skip_pre_request_hook"] is True


@pytest.mark.asyncio
async def test_per_node_transport_failure_cancels_pending_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840", browse_concurrency=2)
    waiting = asyncio.Event()
    cancelled = asyncio.Event()
    started: list[str] = []

    class FailingNode:
        def __init__(self, node_id: str) -> None:
            self.node_id = node_id

        async def read_data_value(self) -> ua.DataValue:
            started.append(self.node_id)
            if self.node_id == "i=1":
                await waiting.wait()
                raise TimeoutError()
            waiting.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
            return ua.DataValue()

    async def limits() -> OpcUaOperationalLimits:
        return OpcUaOperationalLimits(max_nodes_per_browse=None, max_nodes_per_read=2)

    monkeypatch.setattr(client.raw_client, "get_node", FailingNode)
    monkeypatch.setattr(client, "get_operational_limits", limits)
    with pytest.raises(TimeoutError):
        await client.read_data_values_per_node(["i=1", "i=2", "i=3"])
    assert started == ["i=1", "i=2"]
    assert cancelled.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("recreation_fails", [False, True])
async def test_stalled_subscription_restore_does_not_block_reconnect_completion(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, recreation_fails: bool
) -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840", reconnect_request_timeout_seconds=0.1)
    supervised = client.raw_client
    subscription = Subscription(supervised.uaclient.session, ua.CreateSubscriptionParameters())
    subscription.subscription_id = 1
    supervised._subscriptions = [subscription]
    recreated = False
    cancelled = False

    async def restore() -> None:
        nonlocal cancelled
        try:
            await asyncio.Event().wait()
        finally:
            cancelled = True

    async def recreate() -> None:
        nonlocal recreated
        recreated = True
        if recreation_fails:
            raise ConnectionError("server unavailable")

    monkeypatch.setattr(subscription, "restore", restore)
    monkeypatch.setattr(subscription, "recreate", recreate)
    await asyncio.wait_for(supervised._finalize_reconnect(True), timeout=1)
    assert cancelled
    assert recreated
    assert client.reconnected_event.is_set()
    assert "subscription restore timed out" in caplog.text
    if recreation_fails:
        assert "subscription recovery failed" in caplog.text


@pytest.mark.asyncio
async def test_model_refresh_budget_overrides_read_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Background refresh round-trips use the smaller refresh budget, not the read budget."""
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840", read_concurrency=8, refresh_concurrency=2)

    async def limits() -> OpcUaOperationalLimits:
        return OpcUaOperationalLimits(max_nodes_per_browse=None, max_nodes_per_read=1)

    monkeypatch.setattr(client, "get_operational_limits", limits)

    counters = {"active": 0, "peak": 0}
    release = asyncio.Event()
    at_capacity = asyncio.Event()
    at_full_read_budget = asyncio.Event()
    node_ids = [f"i={index}" for index in range(12)]

    async def read_batch(batch: list[str]) -> list[Any]:
        counters["active"] += 1
        counters["peak"] = max(counters["peak"], counters["active"])
        if counters["active"] >= 2:
            at_capacity.set()
        if counters["active"] >= 8:
            at_full_read_budget.set()
        try:
            await release.wait()
            return [f"value-{node_id}" for node_id in batch]
        finally:
            counters["active"] -= 1

    monkeypatch.setattr(client, "read_values_batch_with_fallback", read_batch)

    async def read_under_refresh_budget() -> list[Any]:
        async with model_refresh_budget(client):
            return await client.read_values(node_ids)

    assert client.read_slot() is client._read_semaphore

    refresh_read = asyncio.create_task(read_under_refresh_budget())
    await asyncio.wait_for(at_capacity.wait(), timeout=1)
    # Tasks created inside the scope inherit the budget through their copied context.
    assert client.read_slot() is client._read_semaphore
    release.set()
    assert await refresh_read == [f"value-{node_id}" for node_id in node_ids]
    assert counters["peak"] == 2

    counters["peak"] = 0
    release.clear()
    outside = asyncio.create_task(client.read_values(node_ids))
    # Deterministic: proceed once the full read budget is occupied, not after a fixed sleep.
    await asyncio.wait_for(at_full_read_budget.wait(), timeout=1)
    release.set()
    assert await outside == [f"value-{node_id}" for node_id in node_ids]
    assert counters["peak"] == 8
    assert client.read_slot() is client._read_semaphore


@pytest.mark.asyncio
async def test_model_refresh_budget_is_a_noop_without_a_refresh_semaphore() -> None:
    client = OpcUaClient(endpoint="opc.tcp://localhost:4840", refresh_concurrency=2)
    async with model_refresh_budget(SimpleNamespace()):
        assert client.read_slot() is client._read_semaphore
