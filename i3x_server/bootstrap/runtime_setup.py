"""Runtime wiring for the gateway lifespan.

The lifespan is a sequence of lifecycle steps, each owned here so ``app_factory`` stays a
composition root: build the collaborators, connect the upstream, install the termination signal
handlers, wire MCP state, start the model tasks, and shut everything down in reverse order.

``_run_model_preload`` / ``_run_periodic_model_refresh`` keep their names because they are the
patched seams of the startup tests, and every step reads the settings through the shared
``settings`` snapshot or ``get_settings()`` exactly as the lifecycle did before.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import types
from contextlib import suppress
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any

from fastapi import FastAPI

from i3x_server import logging_format, telemetry
from i3x_server.api.mcp.jsonrpc import shutdown_mcp_transport
from i3x_server.api.v1.objecttype_helpers import warm_object_type_context
from i3x_server.application.services.model_cache import build_model
from i3x_server.application.services.model_change_refresh import ModelChangeMonitor, ModelChangeRefreshCoordinator
from i3x_server.application.state import GatewayState, gateway_state
from i3x_server.background_tasks import start_tracked_task
from i3x_server.config.settings import Settings, get_settings, settings
from i3x_server.domain.ports.opcua import OpcUaClientProtocol
from i3x_server.infrastructure.opcua.client import OpcUaClient, model_refresh_budget
from i3x_server.infrastructure.subscriptions.service import SubscriptionService
from i3x_server.mcp.invocation import get_api_prefix, init_mcp_metrics
from i3x_server.mcp.tool_definitions import build_mcp_tools, load_overrides, load_prompt_overrides
from i3x_server.model import semantic_overrides
from i3x_server.model.semantic_profiles import SemanticProfile
from i3x_server.prompts.registry import PromptRegistry
from i3x_server.schemas.state import BuildResult

logger = logging.getLogger(__name__)


def _configure_logging() -> None:
    """Install the log level and rendering format (plain text unless ``I3X_LOG_FORMAT=json``).

    The formatter, the asyncua noise reduction, and the uvicorn handler styling live in
    :mod:`i3x_server.logging_format`; this stays the lifespan seam the startup tests patch.
    """
    runtime = get_settings()
    logging_format.configure_logging(runtime.log_level, runtime.log_format)


def _prepare_otel_environment() -> None:
    """Seed the standard OTEL environment variables from the gateway settings.

    ``setdefault`` keeps deployment-supplied values authoritative: an operator setting
    ``OTEL_SERVICE_NAME`` in the environment wins over ``I3X_OTEL_SERVICE_NAME``.
    """
    if not settings.otel_enabled:
        return
    os.environ.setdefault("OTEL_SERVICE_NAME", settings.otel_service_name)
    if settings.otel_otlp_endpoint:
        os.environ.setdefault("OTEL_EXPORTER_OTLP_ENDPOINT", settings.otel_otlp_endpoint)


def diagnose_otel_capability() -> None:
    """State at startup when tracing is enabled but automatic OTLP export cannot run.

    Registry images install the ``otel`` extra, so this fires only when a deployment turns
    ``I3X_OTEL_ENABLED`` on in an environment without the SDK/exporter. FastAPI raises
    ``FastAPIError`` for the same condition and its lifespan guard swallows it into the
    ``fastapi`` logger, so an operator would see tracing advertised and simply missing; the
    gateway names the missing modules and the remedy on its own logger instead.
    """
    if not settings.otel_enabled:
        return
    missing = telemetry.missing_otel_export_modules()
    if not missing:
        return
    # The standard variable is what actually reaches the exporter, and deployment may set it
    # without the gateway setting, so it is reported with precedence over the setting.
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or settings.otel_otlp_endpoint or "unset"
    logger.warning(
        "OpenTelemetry enabled but automatic export cannot run modules=%s endpoint=%s; "
        "tracing and metrics are not exported. Install the 'otel' extra or set I3X_OTEL_ENABLED=false",
        ",".join(missing),
        endpoint,
    )


def _installed_client(state: GatewayState) -> OpcUaClientProtocol:
    """Lifecycle helpers run after startup installed the client; a missing client is a bug."""
    client = state.opcua_client
    if client is None:
        raise RuntimeError("OPC UA client is not installed on the app state")
    return client


def build_opcua_client() -> OpcUaClient:
    """Construct the asyncua adapter from the settings snapshot."""
    return OpcUaClient(
        endpoint=settings.opcua_endpoint,
        username=settings.opcua_username,
        password=settings.opcua_password,
        security_mode=settings.opcua_security_mode,
        security_policy=settings.opcua_security_policy,
        client_cert_path=settings.opcua_client_cert_path,
        client_key_path=settings.opcua_client_key_path,
        client_key_password=settings.opcua_client_key_password,
        server_cert_path=settings.opcua_server_cert_path,
        browse_concurrency=settings.opcua_browse_concurrency,
        read_concurrency=settings.opcua_read_concurrency,
        refresh_concurrency=settings.opcua_refresh_concurrency,
        browse_roots=settings.opcua_browse_roots,
        metadata_cache_ttl_seconds=settings.opcua_metadata_cache_ttl_seconds,
        connection_monitor_interval_seconds=settings.opcua_connection_monitor_interval_seconds,
        reconnect_request_timeout_seconds=settings.opcua_reconnect_request_timeout_seconds,
        reconnect_max_delay_seconds=settings.opcua_reconnect_max_delay_seconds,
    )


def build_subscription_service(opcua_client: OpcUaClientProtocol) -> SubscriptionService:
    """Construct the subscription runtime from the settings snapshot."""
    return SubscriptionService(
        opcua_client=opcua_client,
        interval_seconds=settings.subscription_interval_seconds,
        max_updates_per_subscription=settings.subscription_max_updates,
        ttl_seconds=settings.subscription_ttl_seconds,
        seed_initial_values=settings.subscriptions_initial_values,
        native_timeout_refresh_mode=settings.subscription_native_timeout_refresh_mode,
        native_timeout_refresh_keepalives=settings.subscription_native_timeout_refresh_keepalives,
        native_timeout_refresh_max_seconds=settings.subscription_native_timeout_refresh_max_seconds,
        max_concurrent_native_admissions=settings.subscription_max_concurrent_native_admissions,
        native_backoff_seconds=settings.subscription_native_backoff_seconds,
        max_subscriptions=settings.subscription_max_count,
        max_subscriptions_per_client=settings.subscription_max_per_client,
        subtree_max_nodes=settings.subscription_subtree_max_nodes,
        # The same server-imposed composition bound that bounds value/history recursion.
        subtree_max_depth=settings.composition_max_depth,
        native_max_bins=settings.subscription_native_max_bins,
        native_max_monitored_items=settings.subscription_native_max_monitored_items,
    )


def load_semantic_profiles() -> tuple[SemanticProfile, ...]:
    """Load the semantic profiles for this startup from ``overrides/semantic_overrides.json``.

    Delegates to :func:`i3x_server.model.semantic_overrides.load_semantic_profiles`: an absent
    file keeps the built-ins, a present-but-invalid file raises ``SemanticOverridesError`` so
    startup fails with a clear error instead of serving defaults the operator did not configure.
    The lifespan loads once; restarting re-reads the file and applies the changes.
    """
    return semantic_overrides.load_semantic_profiles()


async def connect_upstream(opcua_client: OpcUaClient, runtime: Settings) -> str:
    """Connect the upstream and report the startup mode the lifespan records.

    ``I3X_ALLOW_DEGRADED_STARTUP=1`` turns an unreachable upstream into a degraded start
    (empty model plus the retry supervisor) instead of aborting startup; by default the failure
    propagates, so a misconfigured deployment never serves an empty model silently.
    """
    skip_connect = runtime.skip_opcua_connect
    logger.info(
        "App startup opcua_endpoint=%s skip_connect=%s log_level=%s "
        "browse_concurrency=%d read_concurrency=%d refresh_concurrency=%d "
        "metadata_cache_ttl_seconds=%d connection_monitor_interval_seconds=%d "
        "reconnect_request_timeout_seconds=%.1f reconnect_max_delay_seconds=%.1f "
        "auth_configured=%s security_mode=%s mcp_enabled=%s",
        settings.opcua_endpoint,
        skip_connect,
        settings.log_level,
        settings.opcua_browse_concurrency,
        settings.opcua_read_concurrency,
        settings.opcua_refresh_concurrency,
        settings.opcua_metadata_cache_ttl_seconds,
        settings.opcua_connection_monitor_interval_seconds,
        settings.opcua_reconnect_request_timeout_seconds,
        settings.opcua_reconnect_max_delay_seconds,
        bool(settings.opcua_username and settings.opcua_password),
        settings.opcua_security_mode,
        runtime.enable_mcp,
    )
    if skip_connect:
        return "skipped"
    try:
        await opcua_client.connect()
    except Exception as exc:
        if not runtime.allow_degraded_startup:
            raise
        logger.warning(
            "OPC UA connect failed at startup endpoint=%s error=%s; serving in degraded mode "
            "(empty model) with a background retry supervisor (I3X_ALLOW_DEGRADED_STARTUP=1)",
            settings.opcua_endpoint,
            exc,
        )
        return "degraded"
    return "connected"


async def _warm_object_type_context(app: FastAPI, model: BuildResult) -> None:
    started = perf_counter()
    try:
        context = await warm_object_type_context(app, model, _installed_client(gateway_state(app)))
    except Exception:
        logger.exception("Object type context warm-up failed; will build on first request")
        return
    logger.info(
        "Object type context warmed items=%d duration_s=%.3f",
        len(context.items),
        perf_counter() - started,
    )


async def _run_model_preload(app: FastAPI) -> None:
    state = gateway_state(app)
    try:
        started = asyncio.get_running_loop().time()
        client = _installed_client(state)
        client.reset_runtime_metrics()
        build_started = asyncio.get_running_loop().time()
        # Background refresh work runs under the dedicated refresh budget so a rebuild
        # cannot consume the read budget that request handlers share. The walk goes
        # through the shared build pipeline, so lazy callers join it and the swap is
        # serialized under the model lock.
        preload = await build_model(app, force=True, throttle=lambda: model_refresh_budget(client))
        build_duration_s = asyncio.get_running_loop().time() - build_started
        metrics = client.snapshot_runtime_metrics()
        duration_s = asyncio.get_running_loop().time() - started
        logger.info(
            "Model preload finished nodes=%d roots=%d properties=%d actions=%d build_s=%.3f total_s=%.3f",
            len(preload.nodes_by_id),
            len(preload.root_ids),
            len(preload.property_to_node),
            len(preload.action_to_method),
            build_duration_s,
            duration_s,
        )
        logger.info(
            "Model preload metrics duration_s=%.3f rpc_calls=%d browse_calls=%d browse_nodes=%d "
            "browse_initial_references=%d browse_next_calls=%d browse_next_references=%d "
            "read_calls=%d read_nodes=%d history_read_calls=%d history_read_nodes=%d method_calls=%d "
            "browse_tree_calls=%d browse_tree_nodes=%d namespace_reads=%d namespaces=%d "
            "namespace_info_builds=%d namespace_info_count=%d object_type_reads=%d object_type_count=%d",
            duration_s,
            metrics.browse_calls
            + metrics.browse_next_calls
            + metrics.read_calls
            + metrics.history_read_calls
            + metrics.method_calls,
            metrics.browse_calls,
            metrics.browse_nodes,
            metrics.browse_initial_references,
            metrics.browse_next_calls,
            metrics.browse_next_references,
            metrics.read_calls,
            metrics.read_nodes,
            metrics.history_read_calls,
            metrics.history_read_nodes,
            metrics.method_calls,
            metrics.browse_tree_calls,
            metrics.browse_tree_nodes_last,
            metrics.namespace_reads,
            metrics.namespace_count_last,
            metrics.namespace_info_builds,
            metrics.namespace_info_count_last,
            metrics.object_type_reads,
            metrics.object_type_count_last,
        )
        async with model_refresh_budget(client):
            if settings.model_preload_blocking:
                await _warm_object_type_context(app, preload)
            else:
                # Keep background preload from holding model-only requests behind type warm-up.
                # The task copies the refresh-budget context, so warm-up stays throttled.
                state.object_type_warm_task = start_tracked_task(
                    _warm_object_type_context(app, preload),
                    "object type context warm-up",
                    logger,
                )
    except Exception:
        logger.exception("Model preload failed")
        if settings.fail_startup_on_model_preload_error and settings.model_preload_blocking:
            raise
        logger.warning("Continuing without preloaded model; model will build lazily on demand")


async def _run_periodic_model_refresh(app: FastAPI) -> None:
    state = gateway_state(app)
    interval_seconds = settings.model_refresh_interval_seconds
    if interval_seconds <= 0:
        logger.info("Periodic model refresh disabled interval_s=%d", interval_seconds)
        return

    logger.info("Periodic model refresh enabled interval_s=%d", interval_seconds)
    while True:
        await asyncio.sleep(interval_seconds)
        preload_task = state.model_preload_task
        if preload_task is not None and not preload_task.done():
            logger.info("Periodic model refresh waiting for preload completion")
            try:
                await preload_task
            except Exception:
                logger.exception("Periodic model refresh observed preload failure; continuing")

        started = perf_counter()
        try:
            # One build pipeline: the refresh joins an in-flight lazy walk instead of
            # browsing the server a second time, and lazy callers join this walk through
            # the shared slot. The walk runs outside the model lock so readers keep
            # serving the previous revision; the pipeline publishes only the newest walk,
            # so a stale result never replaces a fresher revision. Under the refresh
            # budget the rebuild's round-trips do not consume the read budget that
            # request handlers share.
            client = _installed_client(state)
            built = await build_model(app, force=True, throttle=lambda: model_refresh_budget(_installed_client(state)))
            logger.info(
                "Periodic model refresh finished nodes=%d roots=%d properties=%d actions=%d duration_s=%.3f",
                len(built.nodes_by_id),
                len(built.root_ids),
                len(built.property_to_node),
                len(built.action_to_method),
                perf_counter() - started,
            )
            async with model_refresh_budget(client):
                await _warm_object_type_context(app, built)
        except Exception:
            logger.exception("Periodic model refresh failed")


async def _run_event_model_refresh(app: FastAPI) -> None:
    """Publish a walk started after metadata invalidation, not an older shared walk."""
    state = gateway_state(app)
    client = _installed_client(state)
    previous = state.model_build_task
    if previous is not None and not previous.done():
        # Do not cancel a build shared with requests if this worker is shut down.
        try:
            await asyncio.shield(previous)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            logger.warning("Earlier model build was cancelled; event refresh will retry")
        except Exception:
            logger.warning("Earlier model build failed; event refresh will retry", exc_info=True)
    async with model_refresh_budget(client):
        await client.invalidate_model_metadata()
    sequence_before_refresh = state.model_build_sequence
    while True:
        built = await build_model(app, force=True, throttle=lambda: model_refresh_budget(client))
        if state.model_published_sequence > sequence_before_refresh:
            break
        # A walk started before invalidation completed. Joining it does not satisfy this event.
    async with model_refresh_budget(client):
        await _warm_object_type_context(app, built)
    logger.info("Event-driven model refresh finished nodes=%d roots=%d", len(built.nodes_by_id), len(built.root_ids))


async def _start_model_change_monitor(app: FastAPI, state: GatewayState, runtime: Settings) -> None:
    if not runtime.model_change_event_refresh_enabled or state.model_change_monitor is not None:
        return
    if runtime.model_refresh_interval_seconds <= 0:
        logger.warning(
            "Model change event refresh enabled with I3X_MODEL_REFRESH_INTERVAL_SECONDS=0; "
            "if the server does not support or stops delivering events, there is no automatic fallback"
        )
    coordinator = ModelChangeRefreshCoordinator(
        lambda: _run_event_model_refresh(app), debounce_seconds=runtime.model_change_debounce_seconds
    )
    monitor = ModelChangeMonitor(_installed_client(state), coordinator)
    await monitor.start()
    state.model_change_monitor = monitor


def _empty_model_result() -> BuildResult:
    """Empty model placeholder for ``skip_opcua_connect`` and degraded startup."""
    return BuildResult(
        nodes_by_id={},
        root_ids=[],
        children_by_id={},
        instances_by_type_id={},
        property_to_node={},
        action_to_method={},
    )


async def _retry_opcua_connect(app: FastAPI, opcua_client: OpcUaClient) -> None:
    """Startup supervisor for a failed first connect (degraded mode).

    asyncua's reconnect supervisor only exists *after* a successful connect, so a startup
    failure would otherwise leave the process serving forever without an upstream. This loop
    retries with exponential backoff bounded by ``opcua_reconnect_max_delay_seconds``, then
    builds the model and hands periodic refresh back to ``_run_periodic_model_refresh``.
    """
    runtime = get_settings()
    state = gateway_state(app)
    attempt = 0
    while True:
        delay = min(
            runtime.opcua_startup_retry_interval_seconds * 2**attempt,
            runtime.opcua_reconnect_max_delay_seconds,
        )
        await asyncio.sleep(delay)
        attempt += 1
        try:
            await opcua_client.connect()
        except Exception as exc:
            logger.warning(
                "OPC UA startup retry failed endpoint=%s attempt=%d next_delay_s=%.1f error=%s",
                runtime.opcua_endpoint,
                attempt,
                delay,
                exc,
            )
            continue
        state.ua_startup_mode = "connected"
        logger.info("OPC UA startup retry connected endpoint=%s attempt=%d", runtime.opcua_endpoint, attempt)
        await _start_model_change_monitor(app, state, runtime)
        if runtime.model_preload_on_startup:
            try:
                await _run_model_preload(app)
            except Exception:
                logger.exception("Model preload after startup retry failed; model builds lazily on demand")
        if runtime.model_refresh_interval_seconds > 0 and state.model_refresh_task is None:
            state.model_refresh_task = start_tracked_task(
                _run_periodic_model_refresh(app),
                "periodic model refresh",
                logger,
            )
        return


def configure_mcp_state(app: FastAPI, state: GatewayState) -> None:
    """Derive the MCP tool catalog and prompt registry from the OpenAPI document."""
    openapi_spec = app.openapi()
    if not isinstance(openapi_spec, dict):
        raise ValueError(f"OpenAPI spec must be dict, got {type(openapi_spec)}")

    state.mcp_tools = build_mcp_tools(openapi_spec)
    # The overrides file may be rejected by validation (runtime then applies nothing).
    # Record whether it was applied so `i3x://mcp-overrides` cannot be mistaken for the
    # effective catalog (L11).
    state.mcp_overrides_applied = bool(load_overrides())
    state.mcp_api_prefix = get_api_prefix(openapi_spec)
    # A startup owns its transport sessions; a previous lifespan in the same process
    # (tests, repeated create_app) must not carry its queues over.
    state.mcp_transport_sessions = {}
    prompt_overrides = load_prompt_overrides()
    state.mcp_prompts = PromptRegistry.load_from_overrides(
        prompt_overrides,
    )
    logger.info(
        "MCP prompt registry loaded from overrides count=%d",
        len(state.mcp_prompts.list_metadata()),
    )


@dataclass(slots=True)
class ShutdownSignalHandlers:
    """Termination signal handlers installed by :func:`install_shutdown_signal_handlers`."""

    loop: asyncio.AbstractEventLoop
    signals: list[signal.Signals]
    async_signums: set[signal.Signals] = field(default_factory=set)
    originals: dict[int, Any] = field(default_factory=dict)

    def restore(self) -> None:
        """Deregister the handlers the lifespan installed.

        Without this, a later shutdown in the same process (tests, repeated ``create_app()``)
        fires ``_close_streams`` on a closed event loop (``RuntimeError: Event loop is
        closed``) and chained handlers accumulate onto the previous app's handler.
        """
        for sig in self.signals:
            if sig in self.async_signums:
                with suppress(Exception):
                    self.loop.remove_signal_handler(sig)
            original_handler = self.originals.get(sig)
            if original_handler is not None:
                with suppress(Exception):
                    signal.signal(sig, original_handler)


def install_shutdown_signal_handlers(app: FastAPI, subscription_service: SubscriptionService) -> ShutdownSignalHandlers:
    """Install a chained termination-signal handler and return it for shutdown.

    Active SSE streaming connections must be closed *before* Uvicorn's "Waiting for connections
    to close" phase. Both registration paths displace Uvicorn's own exit handler - ``signal.signal()``
    on Windows, ``loop.add_signal_handler()`` on Unix - so the displaced handler is captured first and
    run after the early close; without that, ``should_exit`` is never set and the
    ``--timeout-graceful-shutdown`` bound never applies. On Unix, asyncio's ``add_signal_handler`` is
    tried first so the callback already runs on the event loop thread.
    """
    loop = asyncio.get_running_loop()

    def _close_streams() -> None:
        """Called from the asyncio event loop when a termination signal fires."""
        subscription_service.initiate_shutdown()
        shutdown_mcp_transport(app)

    def _async_handler(sig: int) -> None:
        """Asyncio-path callback: close the streams, then chain the handler this replaced."""
        _close_streams()
        previous = handlers.originals.get(sig)
        if callable(previous):
            previous(sig, None)

    def _make_chained(handlers: ShutdownSignalHandlers, sig: int) -> None:
        old = handlers.originals.get(sig)

        def _handler(signum: int, frame: types.FrameType | None) -> None:
            handlers.loop.call_soon_threadsafe(_close_streams)
            if callable(old):
                old(signum, frame)

        signal.signal(sig, _handler)

    signals = [signal.SIGINT]
    if hasattr(signal, "SIGTERM"):
        signals.append(signal.SIGTERM)
    handlers = ShutdownSignalHandlers(loop=loop, signals=signals)
    for sig in signals:
        # Whatever is installed right now is Uvicorn's exit handler, and both registrations below
        # replace it, so it has to be saved before either runs.
        handlers.originals[sig] = signal.getsignal(sig)
        try:
            # On Unix, prefer asyncio's loop handler so we stay on the event loop thread.
            loop.add_signal_handler(sig, _async_handler, sig)
            handlers.async_signums.add(sig)
        except (NotImplementedError, OSError, RuntimeError):
            # Windows: asyncio does not support add_signal_handler; chain with signal.signal.
            try:
                _make_chained(handlers, sig)
            except (ValueError, OSError):
                # signal.signal() only works from the main thread.
                # In test environments the lifespan runs in a worker thread, so skip
                # signal registration silently rather than crashing.
                pass
    return handlers


async def start_model_tasks(app: FastAPI, state: GatewayState, startup_mode: str, opcua_client: OpcUaClient) -> None:
    """Seed the model cache and start the background model tasks for the startup mode."""
    if startup_mode == "skipped":
        state.model_cache = _empty_model_result()
        return
    if startup_mode == "degraded":
        state.model_cache = _empty_model_result()
        state.opcua_retry_task = start_tracked_task(
            _retry_opcua_connect(app, opcua_client),
            "OPC UA startup retry",
            logger,
        )
        return

    state.model_cache = None
    # Monitor before preload so events during the initial browse schedule another walk.
    await _start_model_change_monitor(app, state, settings)
    if settings.model_preload_on_startup:
        if settings.model_preload_blocking:
            logger.info("Model preload at startup enabled (blocking)")
            await _run_model_preload(app)
        else:
            logger.info("Model preload at startup enabled (background)")
            state.model_preload_task = start_tracked_task(_run_model_preload(app), "model preload", logger)
    state.model_refresh_task = start_tracked_task(
        _run_periodic_model_refresh(app),
        "periodic model refresh",
        logger,
    )


async def shutdown_runtime(
    app: FastAPI,
    state: GatewayState,
    opcua_client: OpcUaClient,
    subscription_service: SubscriptionService,
    signal_handlers: ShutdownSignalHandlers,
) -> None:
    """Close the runtime in reverse startup order: signals, tasks, subscriptions, upstream."""
    logger.info("App shutdown started")
    signal_handlers.restore()
    # Background tasks must not outlive the app: cancel and await each one so their
    # cleanup runs before the client disconnect below.
    for task in (
        state.model_refresh_task,
        state.model_preload_task,
        state.opcua_retry_task,
        state.object_type_warm_task,
        state.object_type_refresh_task,
    ):
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
    if state.model_change_monitor is not None:
        await state.model_change_monitor.close()
        state.model_change_monitor = None
    await subscription_service.close()
    # Close every legacy MCP SSE stream and drop the transport session map. The signal handler
    # only covers terminated processes; a plain shutdown (uvicorn exit, TestClient context)
    # must not leave sessions - and their queues - alive.
    shutdown_mcp_transport(app)
    # Degraded startup may never have established a session; disconnecting an unconnected
    # client would raise during shutdown and mask the real startup failure.
    if state.ua_startup_mode == "degraded":
        logger.info("OPC UA disconnect skipped endpoint=%s (never connected)", settings.opcua_endpoint)
    elif state.ua_startup_mode != "skipped":
        await opcua_client.disconnect()
    logger.info("App shutdown finished")


def configure_otel_metrics() -> None:
    """Register the MCP metric instruments once telemetry is enabled."""
    if settings.otel_enabled:
        init_mcp_metrics()
