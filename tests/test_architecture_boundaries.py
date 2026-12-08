from __future__ import annotations

import ast
from pathlib import Path

_SCHEMA_MODULES = (
    "i3x_server/schemas/opcua_value.py",
    "i3x_server/schemas/objecttype_schema.py",
    "i3x_server/schemas/objecttype_annotations.py",
)
_RETIRED_API_MEMBERS: dict[str, dict[str, set[str]]] = {
    "i3x_server/application/services/model_query.py": {
        "ModelQueryService": {"get_objects", "get_object_types", "get_namespace_infos"},
    },
    "i3x_server/application/services/subscription.py": {
        "SubscriptionAppService": {"delete_subscriptions", "list_subscriptions"},
    },
    "i3x_server/application/dependencies.py": {
        "get_object_value_service": set(),
    },
    "i3x_server/application/services/subscription_mapper.py": {
        "map_public_sync_batches": set(),
        "PublicSubscriptionBatchDto": set(),
    },
}
_RETIRED_FILES = ("i3x_server/application/services/object_value.py",)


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


def test_retired_parallel_application_mappers_are_removed() -> None:
    root = Path(__file__).resolve().parents[1]
    violations: list[str] = []

    for relative_path in _RETIRED_FILES:
        if (root / relative_path).exists():
            violations.append(f"{relative_path}: retired module still exists")

    for relative_path, retired_members in _RETIRED_API_MEMBERS.items():
        source_path = root / relative_path
        tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
        for node in tree.body:
            if not isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            names = retired_members.get(node.name)
            if names is not None:
                if names:
                    existing = names & {
                        child.name for child in node.body if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef)
                    }
                    violations.extend(f"{relative_path}:{node.name}.{name}" for name in sorted(existing))
                else:
                    violations.append(f"{relative_path}:{node.name}")

    assert violations == []
