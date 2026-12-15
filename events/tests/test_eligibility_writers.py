"""Enforce the mutation boundary even for writes that bypass our queryset managers."""

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TABLE_WRITE = re.compile(
    r"\b(?:UPDATE|INSERT\s+INTO|DELETE\s+FROM)\s+(?:ONLY\s+)?(?:\w+\.)?events_(?:videoasset|event)\b",
    flags=re.IGNORECASE,
)


def direct_writes(source):
    """Find direct manager chains, local aliases, and literal SQL writes."""
    tree = ast.parse(source)
    for scope in [tree, *(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef))]:
        tracked = {"VideoAsset", "Event"}
        for node in sorted(ast.walk(scope), key=lambda n: getattr(n, "lineno", 0)):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if TABLE_WRITE.search(node.value.replace('"', "")):
                    yield node.lineno
            if not isinstance(node, (ast.Assign, ast.Call)):
                continue
            expression = node.value if isinstance(node, ast.Assign) else node
            if not isinstance(expression, (ast.Call, ast.Attribute, ast.Name)):
                continue
            root = expression
            while isinstance(root, (ast.Attribute, ast.Call)):
                root = root.func if isinstance(root, ast.Call) else root.value
            if not isinstance(root, ast.Name) or root.id not in tracked:
                continue
            if isinstance(node, ast.Assign):
                tracked.update(target.id for target in node.targets if isinstance(target, ast.Name))
            elif isinstance(node.func, ast.Attribute) and node.func.attr in (
                "update",
                "bulk_update",
                "bulk_create",
            ):
                yield node.lineno


@pytest.mark.parametrize(
    "example",
    [
        'Event.objects.filter(pk=1).update(status="PUBLISHED")',
        "assets = VideoAsset.objects.all()\nassets.bulk_update(rows, fields)",
        """cursor.execute('UPDATE "events_videoasset" SET media_version = 1')""",
    ],
)
def test_direct_writes_detected(example):
    """The rule covers ORM operations and SQL regardless of quoting."""
    assert list(direct_writes(example))


def test_only_eligibility_mutates_events_and_assets():
    """Production writers must delegate to the eligibility service."""
    failures = set()
    for app in ("events", "users", "arbisoft_sessions_portal"):
        for path in (ROOT / app).rglob("*.py"):
            relative = path.relative_to(ROOT)
            if {"migrations", "tests"}.intersection(relative.parts) or str(
                relative
            ) == "events/services/eligibility.py":
                continue
            for line in direct_writes(path.read_text(encoding="utf-8")):
                failures.add(f"{relative}:{line}")
    assert not failures
