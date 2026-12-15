import base64
import json
import os
import re
from uuid import UUID

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


def encode(raw):
    """Use unpadded base64url for all wire bytes."""
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def public_key(raw, kid):
    """Reject compressed, malformed and off-curve points."""
    raw = bytes(raw)
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,16}", kid) or len(raw) != 65 or raw[0] != 4:
        raise ValueError("Invalid preview key")
    return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)


def routing_bytes(route):
    """Bind the ciphertext to every canonical routing identifier."""
    version, origin, session, notification, event, kind = route
    if version != "1" or origin not in ("staff-prod", "staff-staging"):
        raise ValueError("Invalid version or origin")
    if (
        str(UUID(session)) != session
        or str(UUID(notification)) != notification
        or not re.fullmatch("[1-9][0-9]*", event)
        or kind not in ("new_session", "followed_match")
    ):
        raise ValueError("Noncanonical push route")
    return "|".join(route).encode()


def derive_key(shared: bytes, aad: bytes) -> bytes:
    """Derive the route-specific AES-256 key from the 32-byte ECDH x coordinate."""
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=bytes(32), info=b"sp-push-v1|" + aad).derive(shared)


def seal_bytes(
    recipient: ec.EllipticCurvePublicKey, aad: bytes, raw: bytes, ephemeral: ec.EllipticCurvePrivateKey, nonce: bytes
) -> dict:
    """Deterministic wire primitive. Only seal() supplies randomness for live traffic."""
    if len(nonce) != 12:
        raise ValueError("Expected a 96-bit preview nonce")
    key = derive_key(ephemeral.exchange(ec.ECDH(), recipient), aad)
    point = ephemeral.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return {
        "epk": encode(point),
        "iv": encode(nonce),
        "ct": encode(AESGCM(key).encrypt(nonce, raw, aad)),
    }


def seal(pubkey, kid, routing_tuple, content):
    """Encrypt one preview with an independent ephemeral P-256 key and AES-GCM nonce."""
    recipient = public_key(pubkey, kid)
    aad = routing_bytes(routing_tuple)
    raw = json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode()
    ephemeral = ec.generate_private_key(ec.SECP256R1())
    return {"kid": kid, **seal_bytes(recipient, aad, raw, ephemeral, os.urandom(12))}
