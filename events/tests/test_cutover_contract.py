"""Check the documented proxy contract against Django's route names."""

import re
from pathlib import Path
from uuid import UUID

import pytest

from django.apps import apps
from django.urls import reverse

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "method,route,args,allowed",
    [
        ("POST", "review-login", [], True),
        ("POST", "download-issue", [], True),
        ("GET", "download-options", ["session"], True),
        ("POST", "download-validate", [], True),
        ("GET", "download-file", [UUID(int=1)], True),
        ("POST", "download-file", [UUID(int=1)], False),
        ("DELETE", "download-abort", [UUID(int=1)], True),
        ("DELETE", "download-delete", [UUID(int=1)], True),
        ("POST", "download-renew", [UUID(int=1)], True),
        ("GET", "hls", ["session", "master.m3u8"], True),
        ("HEAD", "hls", ["session", "s/360/0.m4s"], True),
        ("POST", "hls", ["session", "master.m3u8"], False),
        ("GET", "progress-list", [], True),
        ("PUT", "progress-update", [3], True),
        ("POST", "progress-batch", [], True),
        ("PUT", "device-registration", [UUID(int=1)], True),
        ("DELETE", "device-push", [UUID(int=1)], True),
        ("POST", "device-revoke-others", [], True),
        ("PUT", "follow", ["tag", 3], True),
        ("PATCH", "notification-settings", [], True),
        ("POST", "notifications-read", [], True),
        ("POST", "mobile-refresh", [], True),
        ("POST", "offline-logout", [], True),
        ("GET", "thumbnail", ["session", 640, "webp"], True),
        ("HEAD", "video-asset-stream", ["session"], True),
        ("OPTIONS", "caption", ["session", "en"], True),
        ("POST", "google-id-token", [], False),
        ("POST", "login_user", [], False),
        ("POST", "video-asset-create", [], False),
        ("POST", "tag-list", [], False),
        ("GET", "user-search", [], False),
    ],
)
def test_documented_review_matrix(method, route, args, allowed):
    """Exercise only the runbook expressions, without contacting an nginx deployment."""
    guide = (ROOT / "docs/mobile/infra-changes.md").read_text(encoding="utf-8")
    routes = guide.split("map $request_uri $route_id {")[1].split("\n}")[0]
    methods = guide.split("$review_ok {")[1].split("\n}")[0]
    assert "default other;" in routes and "default 0;" in methods
    path = reverse(route, args=args)
    patterns = re.findall(r"~(\S+) (\w+);", routes.replace('"', ""))
    label = next((name for pattern, name in patterns if re.match(pattern, path)), "other")
    rules = re.findall(r"~(\S+) 1;", methods)
    assert any(re.match(rule, f"{method}:{label}") for rule in rules) is allowed


def test_database_diagram_covers_both_apps():
    """Keep every concrete backend model in the schema inventory."""
    diagram = (ROOT / "DATABASE_DESIGN.md").read_text(encoding="utf-8")
    entities = set(re.findall(r"^    (\w+) \{$", diagram, flags=re.MULTILINE))
    models = {model.__name__ for app in ("events", "users") for model in apps.get_app_config(app).get_models()}
    assert not models - entities
