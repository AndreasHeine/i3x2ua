"""Event-driven refresh coalescing, races, failures, and lifecycle."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from i3x_server.application.services.model_cache import build_model
from i3x_server.application.services.model_change_refresh import ModelChangeMonitor, ModelChangeRefreshCoordinator
from i3x_server.application.state import GatewayState, install_gateway_state
from i3x_server.bootstrap import app_factory, runtime_setup
from i3x_server.config.settings import Settings, settings
from i3x_server.domain.ports.opcua import OpcUaClientProtocol
from i3x_server.model.builder import ModelBuilder
from i3x_server.schemas.state import BuildResult


async def _eventually(predicate: Any) -> None:
    async with asyncio.timeout(2):
        while not predicate():  # noqa: ASYNC110 - observes an arbitrary test predicate
            await asyncio.sleep(0.001)


def test_model_change_settings_defaults_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.model_change_event_refresh_enabled is False
    assert settings.model_change_debounce_seconds == 30
    monkeypatch.setenv("I3X_MODEL_CHANGE_EVENT_REFRESH_ENABLED", "true")
    monkeypatch.setenv("I3X_MODEL_CHANGE_DEBOUNCE_SECONDS", "0")
    assert Settings().model_change_event_refresh_enabled is True
    assert Settings().model_change_debounce_seconds == 0
    monkeypatch.setenv("I3X_MODEL_CHANGE_DEBOUNCE_SECONDS", "-1")
    with pytest.raises(ValidationError):
        Settings()


async def test_burst_is_coalesced_and_next_burst_refreshes() -> None:
    refresh = AsyncMock()
    coordinator = ModelChangeRefreshCoordinator(refresh, debounce_seconds=0.03, retry_seconds=0.01)
    coordinator.start()
    try:
        for _ in range(10):
            coordinator.notify()
        await _eventually(lambda: refresh.await_count == 1)
        await asyncio.sleep(0.05)
        assert refresh.await_count == 1
        coordinator.notify()
        await _eventually(lambda: refresh.await_count == 2)
    finally:
        await coordinator.close()


async def test_continuous_events_do_not_postpone_first_refresh() -> None:
    refresh = AsyncMock()
    coordinator = ModelChangeRefreshCoordinator(refresh, debounce_seconds=0.03, retry_seconds=0.01)
    coordinator.start()
    try:
        coordinator.notify()
        for _ in range(12):
            await asyncio.sleep(0.005)
            coordinator.notify()
        assert refresh.await_count >= 1
    finally:
        await coordinator.close()


async def test_event_during_build_causes_a_follow_up_build() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def refresh() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()

    coordinator = ModelChangeRefreshCoordinator(refresh, debounce_seconds=0, retry_seconds=0.01)
    coordinator.start()
    try:
        coordinator.notify()
        await asyncio.wait_for(entered.wait(), 2)
        coordinator.notify()
        release.set()
        await _eventually(lambda: calls == 2)
    finally:
        await coordinator.close()


async def test_failed_build_is_retried_without_another_event() -> None:
    refresh = AsyncMock(side_effect=[RuntimeError("failure"), None])
    coordinator = ModelChangeRefreshCoordinator(refresh, debounce_seconds=0, retry_seconds=0.01)
    coordinator.start()
    try:
        coordinator.notify()
        await _eventually(lambda: refresh.await_count == 2)
        await asyncio.sleep(0.02)
        assert refresh.await_count == 2
    finally:
        await coordinator.close()


async def test_cancelled_shared_build_is_retried_without_stopping_the_worker() -> None:
    refresh = AsyncMock(side_effect=[asyncio.CancelledError(), None])
    coordinator = ModelChangeRefreshCoordinator(refresh, debounce_seconds=0, retry_seconds=0.01)
    coordinator.start()
    try:
        coordinator.notify()
        await _eventually(lambda: refresh.await_count == 2)
    finally:
        await coordinator.close()


async def test_close_cancels_an_active_refresh() -> None:
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def refresh() -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    coordinator = ModelChangeRefreshCoordinator(refresh, debounce_seconds=0, retry_seconds=0.01)
    coordinator.start()
    coordinator.notify()
    await asyncio.wait_for(entered.wait(), 2)
    await coordinator.close()
    assert cancelled.is_set()


async def test_close_cancels_pending_work_and_ignores_notifications() -> None:
    refresh = AsyncMock()
    coordinator = ModelChangeRefreshCoordinator(refresh, debounce_seconds=1, retry_seconds=0.01)
    coordinator.start()
    coordinator.notify()
    await coordinator.close()
    coordinator.notify()
    await asyncio.sleep(0)
    refresh.assert_not_awaited()


async def test_event_refresh_does_not_join_a_build_started_before_invalidation(monkeypatch: pytest.MonkeyPatch) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0
    model = BuildResult(
        nodes_by_id={},
        root_ids=[],
        children_by_id={},
        instances_by_type_id={},
        property_to_node={},
        action_to_method={},
    )

    class Builder:
        async def build(self) -> BuildResult:
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await release.wait()
            return model

    class Client:
        invalidate_model_metadata = AsyncMock()

    client = Client()
    app = FastAPI()
    install_gateway_state(
        app, GatewayState(model_builder=cast(ModelBuilder, Builder()), opcua_client=cast(OpcUaClientProtocol, client))
    )
    monkeypatch.setattr(runtime_setup, "_warm_object_type_context", AsyncMock())
    earlier = asyncio.create_task(build_model(app, force=True))
    await entered.wait()
    event_refresh = asyncio.create_task(runtime_setup._run_event_model_refresh(app))
    await asyncio.sleep(0)
    release.set()
    await earlier
    await asyncio.wait_for(event_refresh, 2)
    assert calls == 2
    client.invalidate_model_metadata.assert_awaited_once()
    assert app.state.model_cache is model


async def test_event_refresh_retries_after_an_earlier_walk_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    model = BuildResult(
        nodes_by_id={},
        root_ids=[],
        children_by_id={},
        instances_by_type_id={},
        property_to_node={},
        action_to_method={},
    )

    async def fail() -> BuildResult:
        entered.set()
        await release.wait()
        raise ValueError("earlier walk failed")

    calls = 0

    async def build() -> BuildResult:
        nonlocal calls
        calls += 1
        return await fail() if calls == 1 else model

    builder = SimpleNamespace(build=build)
    client = SimpleNamespace(invalidate_model_metadata=AsyncMock())
    app = FastAPI()
    install_gateway_state(
        app, GatewayState(model_builder=cast(ModelBuilder, builder), opcua_client=cast(OpcUaClientProtocol, client))
    )
    monkeypatch.setattr(runtime_setup, "_warm_object_type_context", AsyncMock())
    earlier = asyncio.create_task(build_model(app, force=True))
    await entered.wait()
    refresh = asyncio.create_task(runtime_setup._run_event_model_refresh(app))
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(ValueError, match="earlier walk failed"):
        await earlier
    await asyncio.wait_for(refresh, 2)
    assert app.state.model_cache is model


async def test_event_refresh_recovers_from_cancelled_earlier_walk(monkeypatch: pytest.MonkeyPatch) -> None:
    entered = asyncio.Event()
    model = BuildResult(
        nodes_by_id={},
        root_ids=[],
        children_by_id={},
        instances_by_type_id={},
        property_to_node={},
        action_to_method={},
    )
    calls = 0

    async def build() -> BuildResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await asyncio.Event().wait()
        return model

    client = SimpleNamespace(invalidate_model_metadata=AsyncMock())
    app = FastAPI()
    install_gateway_state(
        app,
        GatewayState(
            model_builder=cast(ModelBuilder, SimpleNamespace(build=build)),
            opcua_client=cast(OpcUaClientProtocol, client),
        ),
    )
    monkeypatch.setattr(runtime_setup, "_warm_object_type_context", AsyncMock())
    earlier = asyncio.create_task(build_model(app, force=True))
    await entered.wait()
    refresh = asyncio.create_task(runtime_setup._run_event_model_refresh(app))
    await asyncio.sleep(0)
    earlier.cancel()
    with pytest.raises(asyncio.CancelledError):
        await earlier
    await asyncio.wait_for(refresh, 2)
    assert app.state.model_cache is model


async def test_event_refresh_rebuilds_after_walk_started_during_invalidation(monkeypatch: pytest.MonkeyPatch) -> None:
    invalidation_started = asyncio.Event()
    invalidation_release = asyncio.Event()
    walk_started = asyncio.Event()
    walk_release = asyncio.Event()
    calls = 0
    model = BuildResult(
        nodes_by_id={},
        root_ids=[],
        children_by_id={},
        instances_by_type_id={},
        property_to_node={},
        action_to_method={},
    )

    class Builder:
        async def build(self) -> BuildResult:
            nonlocal calls
            calls += 1
            if calls == 1:
                walk_started.set()
                await walk_release.wait()
            return model

    class Client:
        async def invalidate_model_metadata(self) -> None:
            invalidation_started.set()
            await invalidation_release.wait()

    app = FastAPI()
    install_gateway_state(
        app, GatewayState(model_builder=cast(ModelBuilder, Builder()), opcua_client=cast(OpcUaClientProtocol, Client()))
    )
    monkeypatch.setattr(runtime_setup, "_warm_object_type_context", AsyncMock())
    refresh = asyncio.create_task(runtime_setup._run_event_model_refresh(app))
    await invalidation_started.wait()
    earlier = asyncio.create_task(build_model(app, force=True))
    await walk_started.wait()
    invalidation_release.set()
    await asyncio.sleep(0)
    walk_release.set()
    await earlier
    await asyncio.wait_for(refresh, 2)
    assert calls == 2


async def test_monitor_retries_and_reconciles_then_restores_after_reconnect() -> None:
    refresh = AsyncMock()
    coordinator = ModelChangeRefreshCoordinator(refresh, debounce_seconds=0, retry_seconds=0.01)

    class Client:
        def __init__(self) -> None:
            self.create_model_change_subscription = AsyncMock(
                side_effect=[RuntimeError("unsupported"), object(), object()]
            )
            self.delete_subscription = AsyncMock()
            self.listener: Any = None
            self.alive = True

        def add_reconnect_listener(self, listener: Any) -> None:
            self.listener = listener

        def remove_reconnect_listener(self, listener: Any) -> None:
            assert self.listener == listener
            self.listener = None

        def model_change_subscription_alive(self, subscription: Any) -> bool:
            return self.alive

    client = Client()
    monitor = ModelChangeMonitor(cast(OpcUaClientProtocol, client), coordinator, retry_seconds=0.01)
    await monitor.start()
    try:
        await _eventually(lambda: refresh.await_count == 1)
        client.alive = False
        await client.listener()
        client.alive = True
        await _eventually(lambda: refresh.await_count == 2)
        assert client.create_model_change_subscription.await_count == 3
        assert client.delete_subscription.await_count == 1
    finally:
        await monitor.close()
    assert client.listener is None
    assert client.delete_subscription.await_count == 2


async def test_bad_subscription_status_recreates_the_internal_subscription() -> None:
    refresh = AsyncMock()
    coordinator = ModelChangeRefreshCoordinator(refresh, debounce_seconds=0, retry_seconds=0.01)

    class Client:
        def __init__(self) -> None:
            self.next_id = 0
            self.active: object | None = None
            self.status_handlers: list[Any] = []
            self.deleted: list[Any] = []
            self.listener: Any = None

        async def create_model_change_subscription(self, notify: Any, lost: Any) -> object:
            self.next_id += 1
            self.active = object()
            self.status_handlers.append(lost)
            return self.active

        def model_change_subscription_alive(self, subscription: Any) -> bool:
            return subscription is self.active

        async def delete_subscription(self, subscription: Any) -> None:
            self.deleted.append(subscription)
            if subscription is self.active:
                self.active = None

        def add_reconnect_listener(self, listener: Any) -> None:
            self.listener = listener

        def remove_reconnect_listener(self, listener: Any) -> None:
            self.listener = None

    client = Client()
    monitor = ModelChangeMonitor(cast(OpcUaClientProtocol, client), coordinator, retry_seconds=1)
    await monitor.start()
    try:
        first = client.active
        assert first is not None
        await client.status_handlers[0]()
        await _eventually(lambda: client.next_id == 2)
        assert client.deleted == [first]
        await _eventually(lambda: refresh.await_count >= 1)
    finally:
        await monitor.close()


async def test_lifecycle_starts_monitor_before_blocking_preload_and_closes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.opcua_fake import FakeOpcUaClient

    client = FakeOpcUaClient()
    client.disconnect = AsyncMock()  # type: ignore[attr-defined]
    app = FastAPI()
    state = install_gateway_state(app, GatewayState(opcua_client=client, ua_startup_mode="connected"))
    monkeypatch.setattr(settings, "model_change_event_refresh_enabled", True)
    monkeypatch.setattr(settings, "model_preload_on_startup", True)
    monkeypatch.setattr(settings, "model_preload_blocking", True)
    monkeypatch.setattr(settings, "model_refresh_interval_seconds", 0)

    async def preload(_: FastAPI) -> None:
        assert state.model_change_monitor is not None
        assert len(client.listeners) == 1

    monkeypatch.setattr(runtime_setup, "_run_model_preload", preload)
    await runtime_setup.start_model_tasks(app, state, "connected", cast(Any, client))
    assert state.model_change_monitor is not None
    await runtime_setup.shutdown_runtime(
        app,
        state,
        cast(Any, client),
        cast(Any, SimpleNamespace(close=AsyncMock())),
        cast(Any, SimpleNamespace(restore=Mock())),
    )
    assert state.model_change_monitor is None
    assert client.listeners == []
    assert len(client.deleted_subscriptions) == 1
    client.disconnect.assert_awaited_once()


async def test_disabled_or_skipped_startup_does_not_create_event_monitor(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.opcua_fake import FakeOpcUaClient

    client = FakeOpcUaClient()
    app = FastAPI()
    state = install_gateway_state(app, GatewayState(opcua_client=client))
    monkeypatch.setattr(settings, "model_change_event_refresh_enabled", True)
    await runtime_setup.start_model_tasks(app, state, "skipped", cast(Any, client))
    assert state.model_change_monitor is None
    assert client.listeners == []
    monkeypatch.setattr(settings, "model_change_event_refresh_enabled", False)
    monkeypatch.setattr(settings, "model_preload_on_startup", False)
    monkeypatch.setattr(settings, "model_refresh_interval_seconds", 0)
    await runtime_setup.start_model_tasks(app, state, "connected", cast(Any, client))
    assert state.model_change_monitor is None
    assert client.listeners == []
    assert state.model_refresh_task is not None
    await state.model_refresh_task


async def test_startup_failure_still_shuts_down_the_monitor(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.opcua_fake import FakeOpcUaClient

    client = FakeOpcUaClient()
    shutdown = AsyncMock()
    monkeypatch.setattr(runtime_setup, "build_opcua_client", lambda: client)
    monkeypatch.setattr(runtime_setup, "connect_upstream", AsyncMock(return_value="connected"))
    monkeypatch.setattr(runtime_setup, "build_subscription_service", lambda _: object())
    monkeypatch.setattr(runtime_setup, "install_shutdown_signal_handlers", lambda *_: object())
    monkeypatch.setattr(runtime_setup, "start_model_tasks", AsyncMock(side_effect=RuntimeError("preload failed")))
    monkeypatch.setattr(runtime_setup, "shutdown_runtime", shutdown)
    monkeypatch.setenv("I3X_ENABLE_MCP", "false")
    app = FastAPI()
    install_gateway_state(app, GatewayState())
    with pytest.raises(RuntimeError, match="preload failed"):
        async with app_factory.lifespan(app):
            pass
    shutdown.assert_awaited_once()


async def test_event_monitor_warns_when_periodic_fallback_is_disabled(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from tests.opcua_fake import FakeOpcUaClient

    client = FakeOpcUaClient()
    app = FastAPI()
    state = install_gateway_state(app, GatewayState(opcua_client=client))
    runtime = Settings(
        _env_file=None,
        model_change_event_refresh_enabled=True,
        model_refresh_interval_seconds=0,
    )  # type: ignore[call-arg]
    await runtime_setup._start_model_change_monitor(app, state, runtime)
    try:
        warning = " ".join(record.getMessage() for record in caplog.records)
        assert "I3X_MODEL_REFRESH_INTERVAL_SECONDS=0" in warning
        assert "no automatic fallback" in warning.lower()
    finally:
        assert state.model_change_monitor is not None
        await state.model_change_monitor.close()


async def test_degraded_startup_creates_monitor_after_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.opcua_fake import FakeOpcUaClient

    client = FakeOpcUaClient()
    client.connect = AsyncMock()  # type: ignore[attr-defined]
    app = FastAPI()
    state = install_gateway_state(app, GatewayState(opcua_client=client, ua_startup_mode="degraded"))
    runtime = Settings(  # type: ignore[call-arg]
        _env_file=None,
        model_change_event_refresh_enabled=True,
        model_preload_on_startup=False,
        model_refresh_interval_seconds=0,
        opcua_startup_retry_interval_seconds=0.001,
    )
    monkeypatch.setattr(runtime_setup, "get_settings", lambda: runtime)
    await asyncio.wait_for(runtime_setup._retry_opcua_connect(app, cast(Any, client)), 2)
    assert state.ua_startup_mode == "connected"
    assert state.model_change_monitor is not None
    assert len(client.listeners) == 1
    await state.model_change_monitor.close()
    assert client.listeners == []
