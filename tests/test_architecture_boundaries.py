from __future__ import annotations

import ast
from pathlib import Path

_SCHEMA_MODULES = (
    "i3x_server/schemas/opcua_value.py",
    "i3x_server/schemas/objecttype_schema.py",
    "i3x_server/schemas/objecttype_annotations.py",
)


def test_schema_modules_do_not_import_asyncua() -> None:
    violations: list[str] = []
    root = Path(__file__).resolve().parents[1]

    for relative_path in _SCHEMA_MODULES:
        source_path = root / relative_path
        tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "asyncua" or alias.name.startswith("asyncua."):
                        violations.append(f"{relative_path}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.module == "asyncua" or (node.module or "").startswith("asyncua."):
                    violations.append(f"{relative_path}: from {node.module} import")

    assert violations == []
