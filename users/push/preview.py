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


def seal(pubkey, kid, routing_tuple, content):
    """Encrypt one preview with an independent ephemeral P-256 key and AES-GCM nonce."""
    aad = routing_bytes(routing_tuple)
    ephemeral = ec.generate_private_key(ec.SECP256R1())
    shared = ephemeral.exchange(ec.ECDH(), public_key(pubkey, kid))
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=bytes(32), info=b"sp-push-v1|" + aad).derive(shared)
    nonce = os.urandom(12)
    raw = json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode()
    point = ephemeral.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return {
        "kid": kid,
        "epk": encode(point),
        "iv": encode(nonce),
        "ct": encode(AESGCM(key).encrypt(nonce, raw, aad)),
    }
