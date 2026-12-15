"""Cross-platform known answers generated separately with Node's crypto library."""

import base64
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from users.push import preview, providers
from users.v1.devices import Registration

FIXTURE = Path(__file__).resolve().parents[2] / "docs/mobile/push-ecies-vectors.json"
CASES = json.loads(FIXTURE.read_text(encoding="utf-8"))
VECTORS = {vector["id"]: vector for vector in CASES["vectors"]}


def decode(value: str) -> bytes:
    """Require the exact canonical unpadded base64url representation."""
    raw = base64.urlsafe_b64decode(value + "==")
    if preview.encode(raw) != value:
        raise ValueError("encoding")
    return raw


def private(value: str) -> ec.EllipticCurvePrivateKey:
    """Import a test-only unsigned big-endian P-256 scalar."""
    return ec.derive_private_key(int.from_bytes(decode(value), "big"), ec.SECP256R1())


def route_tuple(route: dict) -> tuple:
    """Read named fields in wire order regardless of the JSON parser’s object ordering."""
    return tuple(route[field] for field in providers.ROUTE)


@pytest.mark.parametrize("name", VECTORS)
def test_known_answer(name, monkeypatch):
    """Check both ECDH directions and the exact production serialization against fixed external bytes."""
    assert CASES["test_only"] and CASES["format_version"] == 1
    case = VECTORS[name]
    aad = preview.routing_bytes(route_tuple(case["route"]))
    assert aad == decode(case["aad"]) and b"sp-push-v1|" + aad == decode(case["hkdf_info"])
    ephemeral = private(case["ephemeral_private"])
    recipient = private(case["recipient_private"])
    public = decode(case["recipient_public"])
    assert recipient.public_key() == preview.public_key(public, case["kid"])
    peer = preview.public_key(decode(case["pv"]["epk"]), case["kid"])
    assert peer == ephemeral.public_key()
    shared = recipient.exchange(ec.ECDH(), peer)
    assert shared == decode(case["shared_x"]) == ephemeral.exchange(ec.ECDH(), recipient.public_key())
    key = preview.derive_key(shared, aad)
    assert key == decode(case["aes_key"])
    nonce, raw = decode(case["nonce"]), decode(case["plaintext"])
    assert AESGCM(key).decrypt(nonce, decode(case["pv"]["ct"]), aad) == raw
    assert json.loads(raw) == case["content"]
    assert {"kid": case["kid"], **preview.seal_bytes(recipient.public_key(), aad, raw, ephemeral, nonce)} == case["pv"]
    monkeypatch.setattr(preview, "os", SimpleNamespace(urandom=lambda size: nonce))
    monkeypatch.setattr(preview.ec, "generate_private_key", lambda curve: ephemeral)
    assert preview.seal(public, case["kid"], route_tuple(case["route"]), case["content"]) == case["pv"]


@pytest.mark.parametrize("name", VECTORS)
def test_provider_envelope_formats(name):
    """The FCM string and APNs object carry identical bytes, or omit an oversized preview."""
    case = VECTORS[name]
    data = dict(case["route"], pv=case["pv"])
    message = providers.Message("apns", "test", "sandbox", data)
    assert providers.apns_payload(message)[1]["pv"] == case["pv"]
    assert providers.fcm_message(message).data["pv"] == case["fcm_pv"]
    data["pv"] = dict(case["pv"], ct="a" * 4096)
    assert "pv" not in providers.apns_payload(message)[1]
    assert "pv" not in providers.fcm_message(message).data


def envelope_bytes(pv: dict, kid: str) -> tuple:
    """Reference receiver validation before authenticated decryption."""
    if not pv:
        raise ValueError("absent")
    if any(pv.get(field) is None for field in ("epk", "kid", "iv", "ct")):
        raise ValueError("envelope")
    if pv["kid"] != kid:
        raise ValueError("key_id")
    point, nonce, ciphertext = (decode(pv[field]) for field in ("epk", "iv", "ct"))
    if len(nonce) != 12:
        raise ValueError("nonce")
    if len(ciphertext) < 16:
        raise ValueError("ciphertext")
    try:
        return preview.public_key(point, kid), nonce, ciphertext
    except ValueError as exc:
        raise ValueError("point") from exc


def open_preview(case: dict, negative: dict) -> bytes:
    """Apply fixture overrides to a known answer as a native recipient would."""
    route = {**case["route"], **negative.get("route", {})}
    try:
        aad = preview.routing_bytes(route_tuple(route))
    except ValueError as exc:
        raise ValueError("route") from exc
    patch = negative.get("pv", {})
    pv = {**case["pv"], **patch} if patch is not None else None
    peer, nonce, ciphertext = envelope_bytes(pv, case["kid"])
    scalar = negative.get("recipient_private", case["recipient_private"])
    if not scalar:
        raise ValueError("key_unavailable")
    key = preview.derive_key(private(scalar).exchange(ec.ECDH(), peer), aad)
    return AESGCM(key).decrypt(nonce, ciphertext, aad)


@pytest.mark.parametrize("negative", CASES["negatives"], ids=lambda item: item["id"])
def test_rejected_preview(negative):
    """Every mutation must fail at the named stage, including malformed registration points."""
    case = VECTORS[negative["base"]]
    if negative["error"] == "authentication":
        with pytest.raises(InvalidTag):
            open_preview(case, negative)
    else:
        with pytest.raises(ValueError, match=f"^{negative['error']}$"):
            open_preview(case, negative)
    if negative.get("registration"):
        fields = {
            "preview_pubkey": negative["pv"].get("epk", case["recipient_public"]),
            "preview_kid": negative["pv"].get("kid", case["kid"]),
            "expected_token_generation": 0, "expected_registration_revision": 0,
            "session_id": case["route"]["session_id"], "operation_id": case["route"]["notification_id"],
            "push_provider": "apns", "apns_environment": "sandbox", "push_token": "test",
            "notifications_enabled": True, "app_version": "1", "os_version": "1",
            "timezone": "UTC", "locale": "en", "local_unread": 0,
        }
        request = SimpleNamespace(family=SimpleNamespace(device=SimpleNamespace(platform="ios")))
        serializer = Registration(data=fields, context={"request": request})
        assert not serializer.is_valid()
        assert set(serializer.errors) <= {"non_field_errors", "preview_kid", "preview_pubkey"}
