"""Document policy, authentication and resolver failures shared by the v1 views."""

from users.config import EXEMPT
from users.subscriptions import FIELDS

FAMILY = ("token_invalid", "token_revoked", "account_inactive", "session_replaced", "session_expired_hard")
LOGIN = ("installation_mismatch", "login_superseded", "idempotency_conflict")
MUTATION = ("revision_conflict", "idempotency_conflict")
GOOGLE = "users/login/google-id-token/"
REVIEW = "users/login/email/mobile/"
REFRESH = "users/token/refresh/"
ATTEST = "users/reattest/"
SETTINGS = "me/notification-settings/"
FOLLOW = "me/follows/{kind}/{target_id}/"
DEVICE = "me/devices/{device_id}/"
PROGRESS = "me/progress/{event_id}/"
UPLOAD = "events/videoassets/{session_id}/"
CONFLICTS = {
    ("post", GOOGLE): (*LOGIN, "identity_conflict"),
    ("post", REVIEW): LOGIN,
    ("post", REFRESH): ("installation_mismatch",),
    ("post", ATTEST): ("installation_mismatch", "idempotency_conflict", "token_ownership_conflict"),
    ("post", "events/videoasset/{event_slug}/view/"): ("idempotency_conflict",),
    ("post", "me/downloads/"): ("idempotency_conflict",),
    ("put", DEVICE): (*MUTATION, "token_ownership_conflict"),
    ("delete", DEVICE + "push/"): ("revision_conflict",),
    ("post", DEVICE + "revoke/"): ("idempotency_conflict",),
    ("post", "me/devices/revoke-others/"): ("idempotency_conflict",),
    ("patch", SETTINGS): MUTATION,
    ("put", FOLLOW): MUTATION,
    ("put", PROGRESS): (*MUTATION, "media_changed"),
    ("post", "events/videoassets/"): ("too_many_active_uploads", "client_key_conflict"),
    ("patch", UPLOAD): ("upload_in_progress", "session_not_active", "offset_mismatch"),
    ("delete", UPLOAD): ("upload_in_progress", "session_not_active", "video_in_use"),
    ("post", UPLOAD + "finalize/"): ("session_not_finalizable",),
}
MAINTENANCE = {
    GOOGLE, REVIEW, REFRESH, "events/", "events/all/", "events/recommendations/{event_slug}/",
    "events/videoasset/{event_slug}/", "events/videoasset/{event_slug}/playback/", "me/progress/",
    "me/downloads/", "me/downloads/{license_id}/renew-url/",
}


def denial(*codes, extra=None):
    """Keep actionable codes local to each operation, including the fields needed for recovery."""
    properties = {"code": {"type": "string", "enum": list(codes)}, "detail": {"type": "string"}}
    schema = {"type": "object", "properties": properties, "required": ["code", "detail"]}
    if extra:
        code, fields = extra
        properties.update(fields)
        schema["oneOf"] = [
            {"properties": {"code": {"enum": [code]}}, "required": list(fields)},
            {"not": {"properties": {"code": {"enum": [code]}}}},
        ]
    return {"description": ", ".join(codes), "content": {"application/json": {"schema": schema}}}


def authentication_errors(route, operation):
    """A media grant, a body credential and a bearer token have different expiry semantics."""
    security = {name for item in operation.get("security", []) for name in item}
    if route in (GOOGLE, REVIEW, "users/logout/", "users/logout/revoke/"):
        return ("token_invalid",)
    if route in (ATTEST, REFRESH):
        return (*FAMILY, "token_reused") + (("reattest_required",) if route == REFRESH else ())
    if "mediaGrant" in security:
        codes = ("token_invalid",) if "/thumbnail/" in route else FAMILY
        if "downloadGrant" in security:
            codes += ("download_token_expired",)
        if "jwtAuth" in security:
            codes += ("token_not_valid",)
        return (*codes, "stream_token_expired")
    if "downloadGrant" in security:
        return ("token_invalid", "download_token_expired")
    if not security:
        return ()
    codes = ("token_invalid",) if security == {"jwtAuth"} else FAMILY
    if route in ("me/downloads/", "me/downloads/validate/"):
        codes += ("reattest_required",)
    return (*codes, "token_not_valid")


def conflict_fields(route, schemas):
    """Require canonical state on a revision conflict, while keeping receipt errors independent."""
    if route in (GOOGLE, REVIEW):
        return "login_superseded", {"last_login_seq": {"type": "integer"}}
    if route in (SETTINGS, FOLLOW):
        result = schemas["PreferenceResult" if route == SETTINGS else "FollowResult"]
        return "revision_conflict", {k: v for k, v in result["properties"].items() if k != "mutation_id"}
    if route in (DEVICE, DEVICE + "push/"):
        return "revision_conflict", schemas["Snapshot"]["properties"]
    if route == PROGRESS:
        return "revision_conflict", {"canonical": {"$ref": "#/components/schemas/SavedPosition"}}
    return None


def operation_errors(method, path, operation, schemas):
    """Apply the actual middleware exemptions and per-method conflicts after enum extraction."""
    route = path.removeprefix("/api/v1/")
    responses = operation["responses"]
    if path not in EXEMPT:
        responses["426"] = denial("app_update_required")
    if codes := authentication_errors(route, operation):
        responses["401"] = denial(*codes)
    conflicts = CONFLICTS.get((method, route), ())
    if "{event_slug}" in route:
        conflicts += ("ambiguous_slug",)
    if conflicts:
        responses["409"] = denial(*conflicts, extra=conflict_fields(route, schemas))
    if "/captions/" in route or route.endswith("/file/"):
        responses["409"]["description"] += " (empty body for a spent cellular GET attempt)"
    if route == "users/login":
        responses["409"] = {
            "description": "The legacy web login masks an identity conflict.",
            "content": {"application/json": {"schema": {"type": "array", "items": {"type": "string"}}}},
        }
    if route in MAINTENANCE:
        responses["503"] = denial("maintenance")
    if route in (GOOGLE, ATTEST):
        responses["400"] = denial("google_token_invalid", "invalid")
        responses["403"] = denial("domain_not_allowed", "wrong_subject" if route == ATTEST else "account_inactive")
        unavailable = ("google_unavailable", "maintenance") if route == GOOGLE else ("google_unavailable",)
        responses["503"] = denial(*unavailable)
    if route in (GOOGLE, REVIEW, REFRESH, ATTEST):
        responses["429"] = denial("throttled")
    if route == REVIEW:
        responses["403"] = denial("reviewer_only")
        responses["429"] = denial("reviewer_locked", "throttled")


def mobile_contract(result, **_kwargs):
    """Fill gaps in DRF's inferred JSON fields, nested list limits and shared response policies."""
    schemas = result["components"]["schemas"]
    schemas["ValidationRequest"]["properties"]["licenses"]["maxItems"] = 200
    time = {"type": "string", "pattern": "^([01][0-9]|2[0-3]):[0-5][0-9]$"}
    hours = {
        "type": "object", "nullable": True, "required": ["start", "end"], "additionalProperties": False,
        "properties": {"start": time, "end": time},
    }
    for key in ("PreferenceRequest", "PreferenceResult"):
        schema = schemas[key]
        schema["properties"]["value"] = {"oneOf": [{"type": "boolean"}, hours]}
        schema["oneOf"] = [
            {"properties": {
                "field": {"enum": [field]}, "value": hours if field == "quiet_hours" else {"type": "boolean"}
            }}
            for field in FIELDS
        ]
    for path, operations in result["paths"].items():
        if path.startswith("/api/v1/"):
            for method, operation in operations.items():
                operation_errors(method, path, operation, schemas)
    return result
