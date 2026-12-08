from __future__ import annotations

import logging
from pathlib import Path

import pytest

from i3x_server.api.v1.common_helpers import _fetch_namespace_infos

PROJECT_ROOT = Path(__file__).resolve().parents[1]
_UPSTREAM_SECRET = "upstream-namespace-secret-unique-token"


@pytest.mark.asyncio
async def test_namespace_info_fallback_logs_failure_without_cause_text(caplog: pytest.LogCaptureFixture) -> None:
    class _FailingNamespaceClient:
        async def get_namespace_infos(self) -> list[object]:
            raise RuntimeError(_UPSTREAM_SECRET)

    caplog.set_level(logging.WARNING, logger="i3x_server.upstream")
    result = await _fetch_namespace_infos(_FailingNamespaceClient())  # type: ignore[arg-type]

    assert result == []
    assert "upstream failure code=OpcUaNamespaceInfoError" in caplog.text
    assert "Failed to resolve OPC UA namespace metadata" in caplog.text
    assert _UPSTREAM_SECRET not in caplog.text


def test_lifecycle_background_tasks_use_the_failure_reporter() -> None:
    paths = (
        PROJECT_ROOT / "i3x_server" / "bootstrap" / "runtime_setup.py",
        PROJECT_ROOT / "i3x_server" / "api" / "v1" / "objecttype_helpers.py",
    )
    for path in paths:
        source = path.read_text(encoding="utf-8")
        assert "start_tracked_task(" in source, f"{path.relative_to(PROJECT_ROOT)} must track its long-lived tasks"
        assert "asyncio.create_task(" not in source, (
            f"{path.relative_to(PROJECT_ROOT)} must not start lifecycle tasks outside the failure reporter"
        )
