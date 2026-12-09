"""Environment-driven settings (``I3X_*``) and the runtime flag readers.

``settings`` is the process-wide snapshot; ``get_settings()`` re-parses the environment, and the
flag readers consult it so a test or a deployment that changes the env takes effect immediately."""

import base64
import json
import os
import re
from typing import Annotated, Any
from uuid import UUID

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from i3x_server.domain.ports.opcua import SecurityMode


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="I3X_", env_file=".env", extra="ignore")

    opcua_endpoint: str = Field(default="opc.tcp://opcua.umati.app:4843")
    opcua_username: str | None = Field(default=None)
    opcua_password: str | None = Field(default=None)
    # Kept as ``str`` so lenient env values (e.g. ``none``) still parse; the adapter normalizes
    # the mode before it reaches the asyncua security string.
    opcua_security_mode: str = Field(default=SecurityMode.NONE)
    opcua_security_policy: str | None = Field(default=None)
    opcua_client_cert_path: str | None = Field(default=None)
    opcua_client_key_path: str | None = Field(default=None)
    opcua_client_key_password: str | None = Field(default=None)
    opcua_server_cert_path: str | None = Field(default=None)
    opcua_browse_concurrency: int = Field(default=128, ge=1)
    # Bound startup and refresh model traversal state/output for large upstream address spaces;
    # operators may raise this after sizing memory or narrow the configured browse roots.
    opcua_browse_tree_max_nodes: int = Field(default=50_000, ge=1)
    opcua_read_concurrency: int = Field(default=64, ge=1)
    opcua_refresh_concurrency: int = Field(default=32, ge=1)
    opcua_browse_roots: Annotated[list[str] | None, NoDecode] = None
    opcua_metadata_cache_ttl_seconds: int = Field(default=300, ge=0)
    opcua_connection_monitor_interval_seconds: int = Field(default=5, ge=0)
    opcua_reconnect_request_timeout_seconds: float = Field(default=10.0, gt=0)
    opcua_reconnect_max_delay_seconds: float = Field(default=30.0, ge=1)
    model_refresh_interval_seconds: int = Field(default=0, ge=0)
    model_change_event_refresh_enabled: bool = Field(default=False)
    model_change_debounce_seconds: float = Field(default=30, ge=0)
    model_preload_on_startup: bool = Field(default=True)
    model_preload_blocking: bool = Field(default=False)
    fail_startup_on_model_preload_error: bool = Field(default=False)
    subscriptions_initial_values: bool = Field(default=True)
    subscription_interval_seconds: float = Field(default=5.0, gt=0)
    subscription_max_updates: int = Field(default=10000, ge=1)
    subscription_ttl_seconds: int = Field(default=300, ge=1)
    subscription_native_timeout_refresh_mode: str = Field(default="adaptive")
    subscription_native_timeout_refresh_keepalives: int = Field(default=3, ge=1)
    subscription_native_timeout_refresh_max_seconds: float = Field(default=30.0, gt=0)
    subscription_max_concurrent_native_admissions: int = Field(default=4, ge=1)
    subscription_native_backoff_seconds: float = Field(default=30.0, gt=0)
    # Admission control: the gateway must bound what one process (and therefore the upstream
    # OPC UA server) is asked to track. Limits are gateway-side, not spec-side; exceeding them
    # is answered with the regular i3X error envelope instead of silently truncating.
    subscription_max_count: int = Field(default=1000, ge=1)
    # The process-wide cap alone lets one client occupy the whole budget, so each client scope
    # gets its own admission limit. Clients without a ``clientId`` are indistinguishable and
    # therefore share one bucket.
    subscription_max_per_client: int = Field(default=100, ge=1)
    subscription_subtree_max_nodes: int = Field(default=5000, ge=1)
    # Process-local floors for native OPC UA admissions. Servers that expose no capability
    # variables (i=24096/24097/...) report no limit at all; without a floor the bin count and
    # the total monitored items would grow without bound.
    subscription_native_max_bins: int = Field(default=100, ge=1)
    subscription_native_max_monitored_items: int = Field(default=10000, ge=1)
    # Opt-in request rate limit per client IP (requests/minute, 0 = disabled). The limiter is a
    # gateway concern outside the i3X contract, so tripping it answers 429 with the spec-neutral
    # error envelope.
    request_rate_limit_per_minute: int = Field(default=0, ge=0)
    # Concurrent OPC UA write round-trips for one bulk current-value request. Items targeting
    # the same node stay sequential (request order), so the bound only parallelises distinct
    # nodes - enough to pipeline writes without flooding the server session.
    write_concurrency: int = Field(default=8, ge=1)
    # Decoded size a base64-encoded ByteString may reach (current-value writes, historical
    # writes, and MCP header values). Requests are attacker-sized, so the bound must be applied
    # before the decode can allocate the payload.
    base64_max_decode_bytes: int = Field(default=1_048_576, ge=1)
    # Bulk value writes retain decoded ByteStrings until their grouped OPC UA writes complete. Bound
    # the aggregate retained payload per request independently of the per-value ceiling above.
    base64_max_total_decode_bytes: int = Field(default=4_194_304, ge=1)
    log_level: str = Field(default="INFO")
    # Log rendering: ``text`` keeps the historical ``asctime level name message`` layout,
    # ``json`` emits one JSON object per line. Default text so existing log consumers are unaffected.
    log_format: str = Field(default="text")
    cors_allowed_origins: list[str] = Field(default_factory=list)
    # Origins a browser is allowed to call the MCP endpoints from. Empty falls back to the CORS
    # origins (minus "*"). A present ``Origin`` header must match one of these exactly; it is
    # never matched against the request's own host, which is attacker-controlled via ``Host``.
    mcp_allowed_origins: list[str] = Field(default_factory=list)
    # SSE streams one connecting address may open on the legacy MCP transport. Sessions are
    # already capped process-wide, but each session can hold an unbounded number of streams.
    mcp_max_sse_streams_per_client: int = Field(default=8, ge=1)
    # Audit principal: the ``x-principal`` request header is trusted only when this is enabled.
    # Default false keeps audit records at "anonymous", so a caller cannot forge who performed a
    # write by sending an arbitrary header.
    trust_principal_header: bool = Field(default=False)
    otel_enabled: bool = Field(default=False)
    otel_service_name: str = Field(default="i3x2ua")
    otel_otlp_endpoint: str | None = Field(default=None)
    enable_writes: bool = Field(default=False)
    enable_mcp: bool = Field(default=False)
    skip_opcua_connect: bool = Field(default=False)
    # Opt-in degraded startup: if the first OPC UA connect fails, serve anyway (empty model)
    # and let the startup supervisor retry the upstream instead of crash-looping the process.
    allow_degraded_startup: bool = Field(default=False)
    opcua_startup_retry_interval_seconds: float = Field(default=5.0, gt=0)
    enable_type_browsename_lookup: bool = Field(default=False)
    type_browsename_lookup_timeout_s: float = Field(default=0.05, ge=0)
    type_browsename_lookup_max: int = Field(default=20, ge=0)
    composition_max_depth: int = Field(default=32, ge=0)
    composition_max_nodes: int = Field(default=2000, ge=0)
    # A history query asks the upstream for every sample in the requested span, so the span
    # itself must be bounded (0 = unbounded, like the composition limits).
    history_max_range_days: int = Field(default=30, ge=0)
    mcp_include_opcua_metadata: bool = Field(default=False)
    debug_subscription_stream: bool = Field(default=False)

    @field_validator("*", mode="before")
    @classmethod
    def _strip_env_whitespace(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("subscription_native_timeout_refresh_mode")
    @classmethod
    def _validate_subscription_native_timeout_refresh_mode(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in {"hybrid", "strict", "adaptive"}:
            raise ValueError("subscription_native_timeout_refresh_mode must be one of: hybrid, strict, adaptive")
        return normalized

    @field_validator("log_format")
    @classmethod
    def _validate_log_format(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in {"text", "json"}:
            raise ValueError("log_format must be one of: text, json")
        return normalized

    @field_validator("opcua_browse_roots", mode="before")
    @classmethod
    def _validate_opcua_browse_roots(cls, value: Any) -> list[str] | None:
        if value is None:
            return None
        if isinstance(value, str):
            text = value.strip()
            value = json.loads(text) if text.startswith("[") else [text]
        if not isinstance(value, list) or not value:
            raise ValueError("opcua_browse_roots must be a non-empty ExpandedNodeId or JSON array")
        roots: list[str] = []
        for root in value:
            if not isinstance(root, str):
                raise ValueError("opcua_browse_roots entries must be strings")
            root = root.strip()
            match = re.fullmatch(r"nsu=([^;\s]+);([isgb])=(.+)", root, flags=re.DOTALL)
            if match is None:
                raise ValueError(f"Invalid browse root {root!r}; expected nsu=<URI>;<i|s|g|b>=<identifier>")
            kind, identifier = match.group(2, 3)
            if kind == "i" and (not identifier.isascii() or not identifier.isdecimal() or int(identifier) > 0xFFFFFFFF):
                raise ValueError(f"Invalid numeric browse root {root!r}")
            if kind == "g":
                UUID(identifier)
            elif kind == "b":
                base64.b64decode(identifier, validate=True)
            elif kind == "s" and any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in identifier):
                raise ValueError(f"Browse root string identifier contains control characters: {root!r}")
            if root not in roots:
                roots.append(root)
        return roots


settings = Settings()

_MAX_CACHED_SETTINGS = 16
_settings_cache: dict[tuple[Any, ...], Settings] = {}


def get_settings() -> Settings:
    """Return a settings snapshot, re-parsed only when its source environment changed.

    Parsing reads ``.env`` and runs every validator, which is far too expensive for
    per-item and per-SSE-event call sites. The cache key covers the ``I3X_*`` environment
    values (any case, matching pydantic-settings' case-insensitive lookup), the ``.env``
    file identity, and the working directory, so an env change still reparses immediately.
    """
    env_state = tuple(sorted((key, value) for key, value in os.environ.items() if key.upper().startswith("I3X_")))
    try:
        env_file_state = os.stat(".env")
        file_state: tuple[int, int] | None = (env_file_state.st_mtime_ns, env_file_state.st_size)
    except OSError:
        file_state = None
    key = (env_state, file_state, os.getcwd())
    cached = _settings_cache.get(key)
    if cached is not None:
        return cached
    parsed = Settings()
    _settings_cache[key] = parsed
    while len(_settings_cache) > _MAX_CACHED_SETTINGS:
        _settings_cache.pop(next(iter(_settings_cache)))
    return parsed


def stream_debug_enabled() -> bool:
    """Whether subscription stream internals emit debug diagnostics.

    Read per call through ``get_settings()`` so the toggle reacts to the current environment,
    like every other documented env knob.
    """
    return get_settings().debug_subscription_stream


def writes_enabled() -> bool:
    """Whether value and history writes are allowed at all (upstream permissions still apply)."""
    return get_settings().enable_writes


def trust_principal_header() -> bool:
    """Whether the ``x-principal`` request header may name the audit principal.

    Default false: the header is attacker-controlled, so audit records stay "anonymous" unless
    an operator explicitly opts in (e.g. behind a trusted proxy that sets the header).
    """
    return get_settings().trust_principal_header


def base64_decode_limit_bytes() -> int:
    """The decoded size a base64-encoded ByteString is allowed to reach.

    Read per call through ``get_settings()`` so the bound reacts to the current environment.
    """
    return get_settings().base64_max_decode_bytes


def base64_total_decode_limit_bytes() -> int:
    """The aggregate decoded ByteString budget for one bulk write request."""
    return get_settings().base64_max_total_decode_bytes


def history_max_range_days() -> int:
    """The largest history span a query may request, in days (0 = unbounded)."""
    return get_settings().history_max_range_days
