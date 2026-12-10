"""Bounded model-change refresh scheduling and internal subscription lifecycle."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress

from i3x_server.background_tasks import start_tracked_task
from i3x_server.domain.ports.opcua import OpcUaClientProtocol, OpcUaSubscriptionHandle

logger = logging.getLogger(__name__)


class ModelChangeRefreshCoordinator:
    """Coalesce notifications without losing changes arriving during a build.

    The window begins with the first event and is never extended by later events.
    A generation counter retains changes while the worker is sleeping or rebuilding.
    """

    def __init__(
        self, refresh: Callable[[], Awaitable[None]], *, debounce_seconds: float, retry_seconds: float = 30
    ) -> None:
        self._refresh = refresh
        self._debounce_seconds = debounce_seconds
        self._retry_seconds = retry_seconds
        self._generation = 0
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._closed = False

    def start(self) -> None:
        if self._task is None and not self._closed:
            self._task = start_tracked_task(self._run(), "model change refresh", logger)

    def notify(self) -> None:
        if not self._closed:
            self._generation += 1
            self._wake.set()

    async def close(self) -> None:
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run(self) -> None:
        completed = 0
        while True:
            await self._wake.wait()
            await asyncio.sleep(self._debounce_seconds)
            self._wake.clear()
            target = self._generation
            try:
                await self._refresh()
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
                logger.warning("Shared model build was cancelled; retrying in %.1f seconds", self._retry_seconds)
                await asyncio.sleep(self._retry_seconds)
            except Exception:
                logger.exception("Event-driven model refresh failed; retrying in %.1f seconds", self._retry_seconds)
                await asyncio.sleep(self._retry_seconds)
            else:
                completed = target
            if completed < self._generation:
                self._wake.set()


class ModelChangeMonitor:
    """Own the internal event subscription and restore it independently of API subscriptions."""

    def __init__(
        self, client: OpcUaClientProtocol, coordinator: ModelChangeRefreshCoordinator, *, retry_seconds: float = 30
    ) -> None:
        self._client = client
        self._coordinator = coordinator
        self._retry_seconds = retry_seconds
        self._subscription: OpcUaSubscriptionHandle | None = None
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._closed = False
        self._recreate_requested = asyncio.Event()
        self._monitor_wake = asyncio.Event()
        self._listener = self._on_reconnect

    async def start(self) -> None:
        self._coordinator.start()
        self._client.add_reconnect_listener(self._listener)
        try:
            await self._ensure_subscription()
        except BaseException:
            self._client.remove_reconnect_listener(self._listener)
            await self._coordinator.close()
            raise
        self._task = start_tracked_task(self._monitor(), "model change subscription monitor", logger)

    async def _notification(self) -> None:
        self._coordinator.notify()

    async def _subscription_lost(self) -> None:
        self._recreate_requested.set()
        self._monitor_wake.set()

    async def _ensure_subscription(self, *, force: bool = False) -> bool:
        async with self._lock:
            if self._closed:
                return False
            if (
                not force
                and self._subscription is not None
                and self._client.model_change_subscription_alive(self._subscription)
            ):
                return False
            if self._subscription is not None:
                with suppress(Exception):
                    await self._client.delete_subscription(self._subscription)
                self._subscription = None
            try:
                self._subscription = await self._client.create_model_change_subscription(
                    self._notification, self._subscription_lost
                )
            except Exception:
                logger.warning(
                    "Model change event subscription unavailable; periodic refresh follows its configured interval",
                    exc_info=True,
                )
                return False
            logger.info("Model change event subscription established")
            return True

    async def _on_reconnect(self) -> None:
        if self._closed:
            return
        # Events can be lost even when asyncua transferred the subscription successfully.
        self._coordinator.notify()
        await self._ensure_subscription()

    async def _monitor(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._monitor_wake.wait(), timeout=self._retry_seconds)
            except TimeoutError:
                pass
            self._monitor_wake.clear()
            force = self._recreate_requested.is_set()
            self._recreate_requested.clear()
            if await self._ensure_subscription(force=force):
                # Reconcile the period when the monitor was unavailable or explicitly lost.
                self._coordinator.notify()

    async def close(self) -> None:
        self._closed = True
        self._client.remove_reconnect_listener(self._listener)
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
        async with self._lock:
            if self._subscription is not None:
                with suppress(Exception):
                    await self._client.delete_subscription(self._subscription)
                self._subscription = None
        await self._coordinator.close()
