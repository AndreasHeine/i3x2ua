from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

import scripts.run_benchmark as benchmark
import scripts.run_conformance_headless as conformance_headless
import scripts.run_conformancetest as conformance
import scripts.run_stresstest as stress
import scripts.run_tests as test_runner

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_runner_paths_are_anchored_at_repository_root() -> None:
    assert benchmark.REPO_ROOT == REPO_ROOT
    assert conformance.REPO_ROOT == REPO_ROOT
    assert conformance.CONFORMANCE_TESTS_DIR == REPO_ROOT / "i3X" / "conformance-tests"
    assert conformance_headless._load_orchestrator() is conformance
    assert stress.REPO_ROOT == REPO_ROOT
    assert stress.DISCOVERY_COMMAND[0] == str(REPO_ROOT / "samples" / "client.py")
    assert stress.SUBSCRIPTION_COMMAND[0] == str(REPO_ROOT / "samples" / "subscription_client.py")
    assert test_runner.REPO_ROOT == REPO_ROOT


def test_benchmark_help_works_when_invoked_outside_repository(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "run_benchmark.py"), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "Benchmark sample-client request latency" in result.stdout


def test_test_runner_executes_checks_from_repository_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    run = Mock(return_value=subprocess.CompletedProcess(args=[], returncode=0))
    monkeypatch.setattr("scripts.run_tests.subprocess.run", run)

    assert test_runner.main() == 0
    capsys.readouterr()

    assert run.call_count == len(test_runner.COMMANDS)
    assert all(call.kwargs["cwd"] == REPO_ROOT for call in run.call_args_list)


def test_local_runner_includes_the_non_docker_ci_quality_gates() -> None:
    command_text = "\n".join(" ".join(command) for command in test_runner.COMMANDS)

    for required in (
        "--extra otel",
        "pip-audit",
        "npm --prefix frontend ci",
        "npm --prefix frontend run lint",
        "npm --prefix frontend run check",
        "npm --prefix frontend run test",
        "npm --prefix frontend run audit",
        "npm --prefix frontend run build",
        "uv build",
        "check_package_metadata.py",
        "run_conformance_headless.py",
    ):
        assert required in command_text, f"local test runner is missing CI gate: {required}"

    conformance = next(
        command for command in test_runner.COMMANDS if "run_conformance_headless.py" in " ".join(command)
    )
    assert "--json" in conformance, "the runner must activate the conformance verdict gate"
    report_path = Path(conformance[conformance.index("--json") + 1])
    assert report_path.is_absolute()
    assert not report_path.is_relative_to(REPO_ROOT), "generated reports must stay outside the working tree"


def test_runner_reports_a_missing_tool_and_stops_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    run = Mock(side_effect=FileNotFoundError("tool not installed"))
    monkeypatch.setattr("scripts.run_tests.subprocess.run", run)

    assert test_runner.main() == 127
    output = capsys.readouterr().out
    assert "Unable to start command" in output
    assert "tool not installed" in output
    assert run.call_count == 1


def test_windows_npm_commands_use_the_cmd_launcher() -> None:
    command, use_shell = test_runner._prepare_command(
        ["npm", "--prefix", "frontend", "ci"],
        platform="win32",
        npm_path=r"C:\Program Files\nodejs\npm.cmd",
    )

    assert command == [r"C:\Program Files\nodejs\npm.cmd", "--prefix", "frontend", "ci"]
    assert use_shell is True
