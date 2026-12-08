from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from scripts.check_coverage import check_coverage, write_coverage_baseline


def _write_report(
    path: Path,
    modules: dict[str, tuple[float, float]],
    *,
    line_rate: float = 0.90,
    branch_rate: float = 0.80,
) -> None:
    root = ET.Element(
        "coverage",
        {
            "line-rate": str(line_rate),
            "branch-rate": str(branch_rate),
            "branches-valid": "100",
            "branches-covered": "80",
        },
    )
    packages = ET.SubElement(root, "packages")
    package = ET.SubElement(packages, "package", {"name": "i3x_server"})
    classes = ET.SubElement(package, "classes")
    for filename, (line_rate, branch_rate) in modules.items():
        ET.SubElement(
            classes,
            "class",
            {
                "name": Path(filename).stem,
                "filename": filename,
                "line-rate": str(line_rate),
                "branch-rate": str(branch_rate),
            },
        )
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def _write_baseline(path: Path, modules: dict[str, dict[str, float | None]]) -> None:
    path.write_text(json.dumps({"modules": modules}, indent=2), encoding="utf-8")


def test_per_module_coverage_ratchet_passes_at_the_recorded_floor(tmp_path: Path) -> None:
    report = tmp_path / "coverage.xml"
    baseline = tmp_path / "coverage-baseline.json"
    _write_report(report, {"i3x_server/api/example.py": (0.80, 0.70)})
    _write_baseline(baseline, {"i3x_server/api/example.py": {"line": 80.0, "branch": 70.0}})

    assert check_coverage(report, baseline) == 0


@pytest.mark.parametrize("rates", [(0.79, 0.70), (0.80, 0.69)])
def test_per_module_coverage_ratchet_rejects_a_regression(tmp_path: Path, rates: tuple[float, float]) -> None:
    report = tmp_path / "coverage.xml"
    baseline = tmp_path / "coverage-baseline.json"
    _write_report(report, {"i3x_server/api/example.py": rates})
    _write_baseline(baseline, {"i3x_server/api/example.py": {"line": 80.0, "branch": 70.0}})

    assert check_coverage(report, baseline) == 1


def test_per_module_coverage_ratchet_rejects_unbaselined_modules(tmp_path: Path) -> None:
    report = tmp_path / "coverage.xml"
    baseline = tmp_path / "coverage-baseline.json"
    _write_report(report, {"i3x_server/api/new_module.py": (0.95, 0.90)})
    _write_baseline(baseline, {})

    assert check_coverage(report, baseline) == 1


def test_baseline_update_records_the_current_module_rates(tmp_path: Path) -> None:
    report = tmp_path / "coverage.xml"
    baseline = tmp_path / "coverage-baseline.json"
    _write_report(report, {"i3x_server/api/example.py": (0.83, 0.71)})

    assert write_coverage_baseline(report, baseline) == 1
    assert json.loads(baseline.read_text(encoding="utf-8")) == {
        "modules": {"i3x_server/api/example.py": {"line": 83.0, "branch": 71.0}}
    }


def test_baseline_update_refuses_to_replace_floors_when_aggregate_gate_fails(tmp_path: Path) -> None:
    report = tmp_path / "coverage.xml"
    baseline = tmp_path / "coverage-baseline.json"
    baseline.write_text('{"modules":{"existing.py":{"line":90,"branch":90}}}', encoding="utf-8")
    _write_report(report, {"i3x_server/api/example.py": (0.50, 0.40)}, line_rate=0.84)

    with pytest.raises(ValueError, match="does not meet the aggregate gates"):
        write_coverage_baseline(report, baseline)
    assert json.loads(baseline.read_text(encoding="utf-8")) == {"modules": {"existing.py": {"line": 90, "branch": 90}}}
