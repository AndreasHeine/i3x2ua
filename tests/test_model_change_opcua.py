"""Native model-change event monitoring and metadata invalidation contracts."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest
from asyncua import ua
from asyncua.ua.object_ids import ObjectIds
from asyncua.ua.status_codes import StatusCodes

from i3x_server.infrastructure.opcua.client import OpcUaClient


class FakeSubscription:
    def __init__(self) -> None:
        self.subscribe_events = AsyncMock(return_value=42)
        self.delete = AsyncMock()
        self.subscription_id = 1
        self.is_deleted = False
        self._monitored_items: dict[int, Any] = {}


async def test_event_monitor_uses_server_and_subtype_filters() -> None:
    client = OpcUaClient("opc.tcp://localhost:4840")
    subscription = FakeSubscription()
    client.raw_client.create_subscription = AsyncMock(return_value=subscription)  # type: ignore[method-assign]
    notify = AsyncMock()
    subscription_lost = AsyncMock()
    handle = await client.create_model_change_subscription(notify, subscription_lost)
    assert handle is subscription
    call = subscription.subscribe_events.await_args
    assert call is not None
    args = call.kwargs
    assert args["sourcenode"] == ObjectIds.Server
    filter_ = args["evfilter"]
    assert len(filter_.SelectClauses) == 1
    assert filter_.SelectClauses[0].BrowsePath[0].Name == "EventType"
    elements = filter_.WhereClause.Elements
    ids = {
        element.FilterOperands[0].Value.Value.Identifier
        for element in elements
        if element.FilterOperator == ua.FilterOperator.OfType
    }
    assert ids == {
        ObjectIds.BaseModelChangeEventType,
        ObjectIds.SemanticChangeEventType,
    }
    assert len(elements) == 3
    assert sum(len(element.FilterOperands) for element in elements) == 4
    assert args["queuesize"] > 1
    create_call = client.raw_client.create_subscription.await_args
    assert create_call is not None
    bridge = create_call.args[1]
    await bridge.event_notification(object())
    await bridge.status_change_notification(
        ua.StatusChangeNotification(Status=ua.StatusCode(ua.UInt32(StatusCodes.BadSubscriptionIdInvalid)))
    )
    assert notify.await_count == 2
    subscription_lost.assert_awaited_once()
    await bridge.status_change_notification(
        ua.StatusChangeNotification(Status=ua.StatusCode(ua.UInt32(StatusCodes.Good)))
    )
    assert notify.await_count == 3
    subscription_lost.assert_awaited_once()


async def test_event_monitor_cleans_up_if_monitored_item_fails() -> None:
    client = OpcUaClient("opc.tcp://localhost:4840")
    subscription = FakeSubscription()
    subscription.subscribe_events.side_effect = RuntimeError("unsupported")
    client.raw_client.create_subscription = AsyncMock(return_value=subscription)  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="unsupported"):
        await client.create_model_change_subscription(AsyncMock(), AsyncMock())
    subscription.delete.assert_awaited_once()


async def test_invalidate_waits_for_inflight_metadata_before_dropping_caches() -> None:
    client = OpcUaClient("opc.tcp://localhost:4840", metadata_cache_ttl_seconds=0)
    started = asyncio.Event()
    release = asyncio.Event()

    async def old_load() -> list[Any]:
        started.set()
        await release.wait()
        client.namespace_infos_cache = (1.0, [])
        return []

    client._load_namespace_infos = old_load  # type: ignore[method-assign]
    loading = asyncio.create_task(client.get_namespace_infos())
    await started.wait()
    client.store_reference_type_supertypes("i=1", ["old"])
    invalidation = asyncio.create_task(client.invalidate_model_metadata())
    await asyncio.sleep(0)
    assert not invalidation.done()
    release.set()
    await loading
    await invalidation
    assert client.namespace_infos_cache is None
    assert client.cached_reference_type_supertypes("i=1") is None


async def test_invalidation_discards_finished_coalesced_metadata_load() -> None:
    client = OpcUaClient("opc.tcp://localhost:4840")
    completed: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    completed.set_result(["old"])
    client.metadata_load_tasks["namespace_infos"] = completed
    client.namespace_infos_cache = (1.0, [])
    await client.invalidate_model_metadata()
    assert "namespace_infos" not in client.metadata_load_tasks


async def test_real_server_delivers_base_model_and_semantic_events(unused_tcp_port: int) -> None:
    from asyncua.server.server import Server

    server = Server()
    await server.init()
    endpoint = f"opc.tcp://127.0.0.1:{unused_tcp_port}/model-events/"
    server.set_endpoint(endpoint)
    base_model = await server.get_event_generator(ObjectIds.BaseModelChangeEventType)
    semantic = await server.get_event_generator(ObjectIds.SemanticChangeEventType)
    unrelated = await server.get_event_generator(ObjectIds.SystemEventType)
    async with server:
        client = OpcUaClient(endpoint)
        await client.connect()
        notify = AsyncMock()
        try:
            subscription = await client.create_model_change_subscription(notify, AsyncMock())
            assert client.model_change_subscription_alive(subscription)
            await base_model.trigger()
            async with asyncio.timeout(4):
                while notify.await_count < 1:  # noqa: ASYNC110 - observes an AsyncMock
                    await asyncio.sleep(0.01)
            await semantic.trigger()
            async with asyncio.timeout(4):
                while notify.await_count < 2:  # noqa: ASYNC110 - observes an AsyncMock
                    await asyncio.sleep(0.01)
            await unrelated.trigger()
            await asyncio.sleep(1.2)
            assert notify.await_count == 2
            await client.delete_subscription(subscription)
        finally:
            await client.disconnect()


async def test_real_model_change_rebuilds_dynamic_nodes(unused_tcp_port: int, monkeypatch: pytest.MonkeyPatch) -> None:
    from asyncua.server.server import Server
    from fastapi import FastAPI

    from i3x_server.application.services.model_cache import build_model
    from i3x_server.application.services.model_change_refresh import ModelChangeMonitor, ModelChangeRefreshCoordinator
    from i3x_server.application.state import GatewayState, install_gateway_state
    from i3x_server.bootstrap import runtime_setup
    from i3x_server.model.builder import ModelBuilder

    server = Server()
    await server.init()
    endpoint = f"opc.tcp://127.0.0.1:{unused_tcp_port}/model-refresh/"
    server.set_endpoint(endpoint)
    namespace = ua.Int16(await server.register_namespace("urn:model-events"))
    machine = await server.nodes.objects.add_object(ua.NodeId(ua.String("machine"), namespace), "Machine")
    # asyncua's test-server filter evaluator treats OfType as exact-type equality;
    # standards-compliant servers match this Base event filter for General subtypes.
    base_model = await server.get_event_generator(ObjectIds.BaseModelChangeEventType)
    async with server:
        client = OpcUaClient(endpoint, browse_roots=["nsu=urn:model-events;s=machine"])
        await client.connect()
        app = FastAPI()
        install_gateway_state(app, GatewayState(opcua_client=client, model_builder=ModelBuilder(client)))
        monkeypatch.setattr(runtime_setup, "_warm_object_type_context", AsyncMock())
        coordinator = ModelChangeRefreshCoordinator(
            lambda: runtime_setup._run_event_model_refresh(app), debounce_seconds=0.01, retry_seconds=0.1
        )
        monitor = ModelChangeMonitor(client, coordinator, retry_seconds=1)
        await monitor.start()
        try:
            initial = await build_model(app, force=True)
            assert all(node.source_node_id != f"ns={namespace};s=result" for node in initial.nodes_by_id.values())
            await machine.add_object(ua.NodeId(ua.String("result"), namespace), "Result")
            # Use the base event because asyncua's test server does not implement OfType
            # subtype matching; compliant servers match GeneralModelChange here too.
            await base_model.trigger()
            async with asyncio.timeout(10):
                while not any(  # noqa: ASYNC110 - observes the published model
                    node.source_node_id == f"ns={namespace};s=result"
                    for node in app.state.model_cache.nodes_by_id.values()
                ):
                    await asyncio.sleep(0.01)
        finally:
            await monitor.close()
            await client.disconnect()
