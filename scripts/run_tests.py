"""Run project checks in sequence.

Commands mirror the non-Docker quality gates in ``.github/workflows/quality.yml``: Python
lint/type/import/tests/coverage, frontend install/lint/check/test/audit/build, pip-audit,
package build/metadata, and headless i3X conformance. The secured nginx conformance job remains
CI-only because it requires a Docker daemon and a separate proxy/gateway orchestration.

The coverage gate itself lives in ``scripts/check_coverage.py`` (line and branch thresholds),
which CI uses too, so local and CI gates cannot drift apart.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from shutil import which

BASE_COMMAND = ["uv", "run", "--group", "dev"]
REPO_ROOT = Path(__file__).resolve().parents[1]
CONFORMANCE_REPORT_PATH = Path(tempfile.gettempdir()) / f"i3x-conformance-report-local-{os.getpid()}.json"

COMMANDS: list[list[str]] = [
    [*BASE_COMMAND, "ruff", "check", "."],
    # ``--check`` mirrors CI: the runner reports formatting drift instead of rewriting files.
    [*BASE_COMMAND, "ruff", "format", "--check", "."],
    [*BASE_COMMAND, "mypy", "."],
    [*BASE_COMMAND, "lint-imports"],
    ["npm", "--prefix", "frontend", "ci"],
    ["npm", "--prefix", "frontend", "run", "lint"],
    ["npm", "--prefix", "frontend", "run", "check"],
    ["npm", "--prefix", "frontend", "run", "test"],
    ["npm", "--prefix", "frontend", "run", "audit"],
    ["npm", "--prefix", "frontend", "run", "build"],
    ["uv", "run", "--extra", "otel", "--group", "dev", "pytest", "-q", "--cov=i3x_server", "--cov-report=term-missing"],
    [*BASE_COMMAND, "python", "scripts/check_coverage.py"],
    [*BASE_COMMAND, "pip-audit"],
    ["uv", "build"],
    [*BASE_COMMAND, "python", "scripts/check_package_metadata.py"],
    [
        *BASE_COMMAND,
        "python",
        "scripts/run_conformance_headless.py",
        "--json",
        str(CONFORMANCE_REPORT_PATH),
    ],
]


def _prepare_command(
    command: list[str], *, platform: str = sys.platform, npm_path: str | None = None
) -> tuple[list[str], bool]:
    """Use cmd.exe for Windows npm batch launchers; use direct execution everywhere else."""
    if command and command[0] == "npm" and platform == "win32":
        resolved_npm = npm_path or which("npm.cmd") or which("npm")
        if resolved_npm is not None:
            return [resolved_npm, *command[1:]], True
    return command, False


def main() -> int:
    for command in COMMANDS:
        print(f"\n>>> Running: {' '.join(command)}")
        prepared_command, use_shell = _prepare_command(command)
        try:
            completed = subprocess.run(prepared_command, check=False, cwd=REPO_ROOT, shell=use_shell)
        except OSError as exc:
            print(f"\nUnable to start command {' '.join(command)}: {exc}")
            return 127
        if completed.returncode != 0:
            print(f"\nCommand failed with exit code {completed.returncode}: {' '.join(command)}")
            return completed.returncode

    print("\nAll checks completed successfully.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
