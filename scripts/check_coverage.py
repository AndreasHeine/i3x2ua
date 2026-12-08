#!/usr/bin/env python3
"""Gate the coverage report written by ``pytest --cov-report=xml``.

Both CI (``.github/workflows/quality.yml``) and the local runner (``scripts/run_tests.py``) call this
script so the thresholds cannot drift apart. The report is parsed from ``coverage.xml``;
line and branch rates are gated separately because a combined ``--cov-fail-under`` would hide
uncovered error branches behind high line counts. Per-module rates are ratcheted against
``scripts/coverage-baseline.json``; changing those floors requires the explicit update option and
a review of the resulting baseline diff.

Usage::

    python scripts/check_coverage.py [--xml coverage.xml]
    python scripts/check_coverage.py --update-baseline  # deliberate reviewed ratchet update

Exit codes: 0 = both gates met, 1 = a gate failed or the report is missing/unparseable.
"""

from __future__ import annotations

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import TypedDict

# These aggregate gates are shared by CI and scripts/run_tests.py, so the local and CI checks cannot
# drift apart. Both sit below the rates printed on every run, which locks progress without blocking
# feature work on legacy gaps. Per-module floors are maintained in the reviewed baseline below.
TARGET_LINE_PERCENT = 85.0
TARGET_BRANCH_PERCENT = 75.0
BASELINE_PATH = Path(__file__).with_name("coverage-baseline.json")


class ModuleRate(TypedDict):
    line: float
    branch: float


def _read_report(xml_path: Path) -> ET.Element:
    if not xml_path.exists():
        raise ValueError(f"{xml_path} not found. Run pytest with --cov-report=xml first.")
    try:
        return ET.parse(xml_path).getroot()
    except (OSError, ET.ParseError) as exc:
        raise ValueError(f"{xml_path} is not valid XML: {exc}") from exc


def _rate_percent(root: ET.Element, attribute: str) -> float | None:
    raw = root.attrib.get(attribute)
    if raw is None:
        return None
    try:
        return float(raw) * 100.0
    except ValueError:
        return None


def _module_rates(root: ET.Element) -> dict[str, ModuleRate]:
    modules: dict[str, ModuleRate] = {}
    for module in root.findall(".//class"):
        filename = module.attrib.get("filename")
        line_percent = _rate_percent(module, "line-rate")
        branch_percent = _rate_percent(module, "branch-rate")
        if not filename or line_percent is None or branch_percent is None:
            raise ValueError("Coverage XML contains a module without filename, line-rate, or branch-rate")
        normalized_filename = filename.replace("\\", "/")
        if not normalized_filename.startswith("i3x_server/"):
            normalized_filename = f"i3x_server/{normalized_filename}"
        if normalized_filename in modules:
            raise ValueError(f"Coverage XML contains duplicate module {normalized_filename}")
        modules[normalized_filename] = {
            "line": round(line_percent, 2),
            "branch": round(branch_percent, 2),
        }
    if not modules:
        raise ValueError("Coverage XML contains no measured modules")
    return modules


def write_coverage_baseline(xml_path: Path, baseline_path: Path = BASELINE_PATH) -> int:
    """Explicitly record current per-module rates as the new reviewed ratchet floor."""
    root = _read_report(xml_path)
    line_percent = _rate_percent(root, "line-rate")
    branch_percent = _rate_percent(root, "branch-rate")
    if line_percent is None or branch_percent is None:
        raise ValueError("Coverage XML lacks aggregate line-rate/branch-rate attributes")
    if line_percent < TARGET_LINE_PERCENT or branch_percent < TARGET_BRANCH_PERCENT:
        raise ValueError("Coverage report does not meet the aggregate gates; refusing to lower module floors")
    modules = _module_rates(root)
    payload = {"modules": {name: modules[name] for name in sorted(modules)}}
    baseline_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return len(modules)


def _read_baseline(baseline_path: Path) -> dict[str, ModuleRate]:
    if not baseline_path.is_file():
        raise ValueError(f"Coverage baseline {baseline_path} not found")
    try:
        payload = json.loads(baseline_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Coverage baseline {baseline_path} is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("modules"), dict):
        raise ValueError(f"Coverage baseline {baseline_path} must contain a 'modules' object")

    modules: dict[str, ModuleRate] = {}
    for name, rates in payload["modules"].items():
        if (
            not isinstance(name, str)
            or not isinstance(rates, dict)
            or not isinstance(rates.get("line"), (int, float))
            or not isinstance(rates.get("branch"), (int, float))
            or not 0 <= rates["line"] <= 100
            or not 0 <= rates["branch"] <= 100
        ):
            raise ValueError(f"Coverage baseline has an invalid rate entry for {name!r}")
        modules[name] = {"line": float(rates["line"]), "branch": float(rates["branch"])}
    if not modules:
        raise ValueError(f"Coverage baseline {baseline_path} contains no modules")
    return modules


def check_coverage(xml_path: Path, baseline_path: Path = BASELINE_PATH) -> int:
    try:
        root = _read_report(xml_path)
        measured_modules = _module_rates(root)
        baseline_modules = _read_baseline(baseline_path)
    except ValueError as exc:
        print(f"Coverage check failed: {exc}")
        return 1

    line_percent = _rate_percent(root, "line-rate")
    branch_percent = _rate_percent(root, "branch-rate")
    if line_percent is None or branch_percent is None:
        print(
            f"Coverage check failed: {xml_path} lacks line-rate/branch-rate attributes "
            "(branch coverage requires [tool.coverage.run] branch = true)."
        )
        return 1

    branches_valid = int(root.attrib.get("branches-valid", "0"))
    branches_covered = int(root.attrib.get("branches-covered", "0"))
    print(f"Coverage report: {xml_path}")
    print(f"  line-rate:   {line_percent:.2f}% (gate >= {TARGET_LINE_PERCENT:.2f}%)")
    print(
        f"  branch-rate: {branch_percent:.2f}% (gate >= {TARGET_BRANCH_PERCENT:.2f}%), "
        f"{branches_valid} branch outcomes, {branches_covered} covered"
    )

    failures: list[str] = []
    if line_percent < TARGET_LINE_PERCENT:
        failures.append(f"line coverage {line_percent:.2f}% < {TARGET_LINE_PERCENT:.2f}%")
    if branch_percent < TARGET_BRANCH_PERCENT:
        failures.append(f"branch coverage {branch_percent:.2f}% < {TARGET_BRANCH_PERCENT:.2f}%")

    measured_names = set(measured_modules)
    baseline_names = set(baseline_modules)
    for name in sorted(measured_names - baseline_names):
        failures.append(f"module {name} has no coverage baseline; review and regenerate the baseline")
    for name in sorted(baseline_names - measured_names):
        failures.append(f"baseline module {name} is no longer measured; review and regenerate the baseline")

    print(f"Per-module coverage ratchet ({len(measured_modules)} modules):")
    for name in sorted(measured_names & baseline_names):
        measured = measured_modules[name]
        baseline = baseline_modules[name]
        print(
            f"  {name}: line {measured['line']:.2f}% (floor {baseline['line']:.2f}%), "
            f"branch {measured['branch']:.2f}% (floor {baseline['branch']:.2f}%)"
        )
        for rate in ("line", "branch"):
            if measured[rate] + 0.001 < baseline[rate]:
                failures.append(f"module {name} {rate} coverage {measured[rate]:.2f}% < baseline {baseline[rate]:.2f}%")

    if failures:
        print("Coverage gates failed: " + "; ".join(failures))
        return 1
    print("Coverage gates passed.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--xml", default="coverage.xml", help="Path to the coverage XML report.")
    parser.add_argument("--baseline", default=str(BASELINE_PATH), help="Path to the per-module coverage baseline.")
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="Replace the baseline with current measured rates; review this change before committing.",
    )
    args = parser.parse_args()
    xml_path = Path(args.xml)
    baseline_path = Path(args.baseline)
    if args.update_baseline:
        try:
            module_count = write_coverage_baseline(xml_path, baseline_path)
        except ValueError as exc:
            print(f"Coverage baseline update failed: {exc}")
            return 1
        print(
            f"Coverage baseline updated: {baseline_path} ({module_count} modules). Review the diff before committing."
        )
        return 0
    return check_coverage(xml_path, baseline_path)


if __name__ == "__main__":
    sys.exit(main())
