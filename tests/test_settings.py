from __future__ import annotations

import pytest
from pydantic import ValidationError
from pytest import MonkeyPatch

from i3x_server.config.settings import Settings, stream_debug_enabled, trust_principal_header, writes_enabled


def test_settings_trim_whitespace_from_env_values(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("I3X_MODEL_PRELOAD_ON_STARTUP", " true ")
    monkeypatch.setenv("I3X_MODEL_PRELOAD_BLOCKING", " false ")
    monkeypatch.setenv("I3X_SUBSCRIPTIONS_INITIAL_VALUES", " 1 ")

    settings = Settings()

    assert settings.model_preload_on_startup is True
    assert settings.model_preload_blocking is False
    assert settings.subscriptions_initial_values is True


def test_settings_can_disable_opcua_schema_fields(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("I3X_MCP_INCLUDE_OPCUA_METADATA", "false")

    settings = Settings()

    assert settings.mcp_include_opcua_metadata is False


def test_settings_opcua_request_budgets(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("I3X_OPCUA_BROWSE_CONCURRENCY", "128")
    monkeypatch.setenv("I3X_OPCUA_READ_CONCURRENCY", "48")
    monkeypatch.setenv("I3X_OPCUA_REFRESH_CONCURRENCY", "16")

    settings = Settings()

    assert settings.opcua_browse_concurrency == 128
    assert settings.opcua_read_concurrency == 48
    assert settings.opcua_refresh_concurrency == 16


def test_settings_opcua_browse_tree_node_budget(monkeypatch: MonkeyPatch) -> None:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.opcua_browse_tree_max_nodes == 50_000

    monkeypatch.setenv("I3X_OPCUA_BROWSE_TREE_MAX_NODES", "3")
    assert Settings().opcua_browse_tree_max_nodes == 3

    monkeypatch.setenv("I3X_OPCUA_BROWSE_TREE_MAX_NODES", "0")
    with pytest.raises(ValidationError):
        Settings()


def test_settings_opcua_request_budget_defaults() -> None:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.opcua_read_concurrency == 64
    assert settings.opcua_refresh_concurrency == 32


def test_settings_base64_total_decode_budget(monkeypatch: MonkeyPatch) -> None:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.base64_max_total_decode_bytes == 4 * 1024 * 1024

    monkeypatch.setenv("I3X_BASE64_MAX_TOTAL_DECODE_BYTES", "4096")
    assert Settings().base64_max_total_decode_bytes == 4096

    monkeypatch.setenv("I3X_BASE64_MAX_TOTAL_DECODE_BYTES", "0")
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize("name", ["I3X_OPCUA_READ_CONCURRENCY", "I3X_OPCUA_REFRESH_CONCURRENCY"])
def test_settings_reject_zero_request_budgets(monkeypatch: MonkeyPatch, name: str) -> None:
    monkeypatch.setenv(name, "0")
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("nsu=urn:plant;s=Machine1", ["nsu=urn:plant;s=Machine1"]),
        (
            '["nsu=urn:plant;s=Machine1","nsu=urn:plant;s=Machine2","nsu=urn:plant;s=Machine1"]',
            ["nsu=urn:plant;s=Machine1", "nsu=urn:plant;s=Machine2"],
        ),
        ("nsu=urn:plant;s=Machine;part=1,2", ["nsu=urn:plant;s=Machine;part=1,2"]),
        ("nsu=urn:plant;i=4294967295", ["nsu=urn:plant;i=4294967295"]),
        (
            "nsu=urn:plant;g=12345678-1234-1234-1234-123456789abc",
            ["nsu=urn:plant;g=12345678-1234-1234-1234-123456789abc"],
        ),
        ("nsu=urn:plant;b=AQID", ["nsu=urn:plant;b=AQID"]),
    ],
)
def test_settings_browse_roots(monkeypatch: MonkeyPatch, raw: str, expected: list[str]) -> None:
    monkeypatch.setenv("I3X_OPCUA_BROWSE_ROOTS", raw)
    assert Settings().opcua_browse_roots == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        " ",
        "[]",
        "[",
        "[1]",
        '[""]',
        "null",
        "ns=2;s=Machine1",
        "nsu=;s=Machine1",
        "nsu=urn:plant;s=",
        "svr=1;nsu=urn:plant;i=42",
        "srv=1;nsu=urn:plant;i=42",
        "nsu=urn:plant;unknown=1;i=42",
        "nsu=urn:plant;i=-1",
        "nsu=urn:plant;i=4294967296",
        "nsu=urn:plant;i=1;unknown=1",
        "nsu=urn:plant;g=bad",
        "nsu=urn:plant;b=!!!",
        '["nsu=urn:plant;s=Machine\\n1"]',
    ],
)
def test_settings_reject_invalid_browse_roots(monkeypatch: MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("I3X_OPCUA_BROWSE_ROOTS", raw)
    with pytest.raises(ValidationError):
        Settings()


def test_settings_default_browse_roots(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.delenv("I3X_OPCUA_BROWSE_ROOTS", raising=False)
    assert Settings(_env_file=None).opcua_browse_roots is None  # type: ignore[call-arg]


def test_settings_security_defaults() -> None:
    """Neither the MCP origin allowlist nor principal trust is enabled by default."""
    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.mcp_allowed_origins == []
    assert settings.trust_principal_header is False


def test_settings_mcp_origins_and_principal_trust(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("I3X_MCP_ALLOWED_ORIGINS", '["https://trusted.example", "https://app.example"]')
    monkeypatch.setenv("I3X_TRUST_PRINCIPAL_HEADER", "1")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.mcp_allowed_origins == ["https://trusted.example", "https://app.example"]
    assert settings.trust_principal_header is True


def test_runtime_flag_helpers_track_current_environment(monkeypatch: MonkeyPatch) -> None:
    """The flag helpers go through ``get_settings()``, so env changes apply immediately."""
    monkeypatch.setenv("I3X_ENABLE_WRITES", "1")
    monkeypatch.setenv("I3X_TRUST_PRINCIPAL_HEADER", "1")
    monkeypatch.setenv("I3X_DEBUG_SUBSCRIPTION_STREAM", "1")

    assert writes_enabled() is True
    assert trust_principal_header() is True
    assert stream_debug_enabled() is True

    monkeypatch.setenv("I3X_ENABLE_WRITES", "0")
    monkeypatch.setenv("I3X_TRUST_PRINCIPAL_HEADER", "0")
    monkeypatch.setenv("I3X_DEBUG_SUBSCRIPTION_STREAM", "0")

    assert writes_enabled() is False
    assert trust_principal_header() is False
    assert stream_debug_enabled() is False
