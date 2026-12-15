"""Assert the wire contract in the published OpenAPI document."""

import pytest
from drf_spectacular.generators import SchemaGenerator
from jsonschema import Draft4Validator

BASE = "/api/v1/"
ASSET = BASE + "events/videoasset/{event_slug}/"
SETTINGS = BASE + "me/notification-settings/"


@pytest.fixture(scope="module", name="schema")
def api_schema():
    """Generate once using the same hooks as the schema endpoint."""
    return SchemaGenerator().get_schema(public=True)


def error_schema(operation, status):
    """Read the JSON error envelope without relying on prose descriptions."""
    return operation["responses"][status]["content"]["application/json"]["schema"]


def test_complete_mutations(schema):
    """PATCH requires all four fields and a stale revision returns current state."""
    schemas = schema["components"]["schemas"]
    patch = schema["paths"][SETTINGS]["patch"]
    body = patch["requestBody"]
    assert body["required"]
    name = body["content"]["application/json"]["schema"]["$ref"].split("/")[-1]
    assert set(schemas[name]["required"]) == {"mutation_id", "base_revision", "field", "value"}
    assert schemas["ValidationRequest"]["properties"]["licenses"]["maxItems"] == 200
    follow = schema["paths"][BASE + "me/follows/{kind}/{target_id}/"]["put"]
    for operation, state in [(patch, {"field": "followed", "value": False}), (follow, {"following": True})]:
        validator = Draft4Validator(error_schema(operation, "409"))
        error = {"code": "revision_conflict", "detail": "Conflict"}
        assert not validator.is_valid(error)
        validator.validate({**error, **state, "revision": 2})
        validator.validate({**error, "code": "idempotency_conflict"})


def test_media_paths(schema):
    """The thumbnail alternatives are exact and only HLS file objects can be ranged."""
    paths = schema["paths"]
    thumb = paths[ASSET + "thumbnail/{width}.{ext}"]["get"]
    params = {param["name"]: param["schema"] for param in thumb["parameters"]}
    assert set(params["width"]["enum"]) == {"320", "640", "1280"}
    assert set(params["ext"]["enum"]) == {"webp", "jpg"}
    hls = paths[ASSET + "hls/{object_name}"]["get"]["responses"]
    files = {"video/mp4", "video/iso.segment", "text/vtt"}
    assert set(hls["200"]["content"]) == files | {"application/vnd.apple.mpegurl"}
    assert set(hls["206"]["content"]) == files
    assert "404" in hls
    assert "content" not in paths[BASE + "me/downloads/{license_id}/file/"]["get"]["responses"]["409"]


def test_policy_and_authentication(schema):
    """Keep proof endpoints, version exemptions and slug resolution aligned with Appendix R."""
    paths = schema["paths"]
    for path, operations in paths.items():
        if not path.startswith(BASE):
            continue
        for operation in operations.values():
            if path in {BASE + "app-config/", BASE + "users/logout/", BASE + "users/logout/revoke/"}:
                assert "426" not in operation["responses"]
            else:
                assert error_schema(operation, "426")["properties"]["code"]["enum"] == ["app_update_required"]
            if operation.get("security"):
                assert "token_invalid" in error_schema(operation, "401")["properties"]["code"]["enum"]
            if "{event_slug}" in path:
                assert "ambiguous_slug" in error_schema(operation, "409")["properties"]["code"]["enum"]
    for route, status, code in [
        ("users/login/google-id-token/", "409", "login_superseded"),
        ("users/login/email/mobile/", "409", "installation_mismatch"),
        ("users/token/refresh/", "401", "reattest_required"),
        ("users/reattest/", "401", "token_reused"),
        ("users/reattest/", "409", "token_ownership_conflict"),
        ("me/downloads/", "409", "idempotency_conflict"),
    ]:
        assert code in error_schema(paths[BASE + route]["post"], status)["properties"]["code"]["enum"]
