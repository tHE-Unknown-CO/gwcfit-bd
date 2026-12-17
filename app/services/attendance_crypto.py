"""Cryptographic helpers for PulseFit ISO 7816-4 NFC APDU v1 and opaque single-use QR tokens."""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
import struct
from functools import lru_cache
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

PROTOCOL_VERSION_V1 = 1
DOMAIN_SEPARATOR_V1 = b"PULSEFIT-ATT-NFC-V1"
ENROLL_DOMAIN_PREFIX_V1 = b"PULSEFIT-ENROLL-V1:"
QR_TOKEN_PREFIX = "pfqr1:"

ACTION_CODES: dict[str, int] = {
    "auto": 0x00,
    "check_in": 0x01,
    "check_out": 0x02,
}


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def hash_device_identifier(raw_identifier: str) -> str:
    """Hash a client device installation ID into a 64-char hex digest."""
    normalized = raw_identifier.strip().lower().encode("utf-8")
    return sha256_hex(b"pulsefit-device-v1:" + normalized)


def hash_client_ip(ip_address: str | None) -> str | None:
    if not ip_address:
        return None
    return sha256_hex(b"pulsefit-ip-v1:" + ip_address.strip().encode("utf-8"))


@lru_cache(maxsize=8)
def _derive_qr_hmac_key(secret_material: str) -> bytes:
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"pulsefit-att-qr-v1",
        info=b"token-hash",
    )
    return hkdf.derive(secret_material.encode("utf-8"))


def generate_opaque_qr_token() -> str:
    """Generate a 256-bit random opaque QR token containing zero member/gym PII."""
    return f"{QR_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"


def is_opaque_qr_token(token: str) -> bool:
    return token.startswith(QR_TOKEN_PREFIX) and len(token) >= len(QR_TOKEN_PREFIX) + 32


def hash_qr_token(raw_token: str, secret_material: str) -> str:
    """Compute keyed HMAC-SHA256 digest of a raw QR token (never store plaintext)."""
    key = _derive_qr_hmac_key(secret_material)
    return hmac.new(key, raw_token.strip().encode("utf-8"), hashlib.sha256).hexdigest()


def generate_nfc_nonce() -> tuple[bytes, str, str]:
    """Return (raw_32_bytes, standard_b64, sha256_hex)."""
    raw = secrets.token_bytes(32)
    return raw, base64.b64encode(raw).decode("ascii"), sha256_hex(raw)


def compute_reader_context_hash8(
    gym_id: UUID,
    reader_device_id: UUID | None,
    session_id: UUID,
) -> bytes:
    """First 8 bytes of SHA-256 binding a challenge to gym, reader device, and session."""
    reader_part = str(reader_device_id) if reader_device_id is not None else "none"
    material = f"{gym_id}|{reader_part}|{session_id}".encode("utf-8")
    return hashlib.sha256(material).digest()[:8]


def build_nfc_transcript_v1(
    *,
    version: int,
    credential_id: UUID,
    challenge_id: UUID,
    nonce_bytes: bytes,
    expires_at_epoch_sec: int,
    reader_context_hash8: bytes,
    action_code: int,
    counter: int,
) -> bytes:
    """Build the canonical 105-byte signed message shared by Kotlin, Swift, and Python."""
    if version != PROTOCOL_VERSION_V1:
        raise ValueError("Unsupported protocol version.")
    if len(nonce_bytes) != 32:
        raise ValueError("Challenge nonce must be exactly 32 bytes.")
    if len(reader_context_hash8) != 8:
        raise ValueError("reader_context_hash8 must be exactly 8 bytes.")
    if action_code not in (0, 1, 2):
        raise ValueError("Invalid action_code.")
    if counter < 0 or counter > 0xFFFFFFFF:
        raise ValueError("Counter must be an unsigned 32-bit integer.")
    if expires_at_epoch_sec < 0:
        raise ValueError("Expiry epoch must be non-negative.")

    return (
        DOMAIN_SEPARATOR_V1
        + struct.pack(">B", version)
        + credential_id.bytes
        + challenge_id.bytes
        + nonce_bytes
        + struct.pack(">Q", expires_at_epoch_sec)
        + reader_context_hash8
        + struct.pack(">B", action_code)
        + struct.pack(">I", counter)
    )


def build_enrollment_proof_message(
    *,
    user_id: UUID,
    gym_id: UUID,
    device_fingerprint_hash: str,
    proof_nonce: str,
) -> bytes:
    return ENROLL_DOMAIN_PREFIX_V1 + f"{user_id}|{gym_id}|{device_fingerprint_hash}|{proof_nonce}".encode("utf-8")


def parse_and_normalize_p256_spki(public_key_spki_b64: str) -> tuple[ec.EllipticCurvePublicKey, str, str]:
    """Validate an X.509 SPKI DER ECDSA P-256 public key and return (key_obj, normalized_b64, sha256_hex)."""
    cleaned = "".join(public_key_spki_b64.split())
    try:
        raw_der = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Public key must be valid base64-encoded SPKI DER.") from exc

    if len(raw_der) < 64 or len(raw_der) > 256:
        raise ValueError("Unexpected ECDSA P-256 SPKI key length.")

    try:
        key = serialization.load_der_public_key(raw_der)
    except ValueError as exc:
        raise ValueError("Invalid X.509 SPKI public key encoding.") from exc

    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("Only NIST P-256 (secp256r1) ECDSA public keys are supported.")

    normalized_der = key.public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return key, base64.b64encode(normalized_der).decode("ascii"), sha256_hex(normalized_der)


def verify_p256_raw_signature(
    public_key: ec.EllipticCurvePublicKey,
    signature_raw_b64: str,
    message: bytes,
) -> bool:
    """Verify a 64-byte IEEE P1363 (r || s) ECDSA P-256 SHA-256 signature."""
    cleaned = "".join(signature_raw_b64.split())
    try:
        raw_sig = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError):
        return False

    if len(raw_sig) != 64:
        return False

    r = int.from_bytes(raw_sig[:32], "big")
    s = int.from_bytes(raw_sig[32:], "big")
    if r <= 0 or s <= 0:
        return False

    der_sig = encode_dss_signature(r, s)
    try:
        public_key.verify(der_sig, message, ec.ECDSA(hashes.SHA256()))
        return True
    except InvalidSignature:
        return False
