import base64
import binascii
import hashlib
import hmac
import json
import time
from typing import Any


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(token: str) -> bytes:
    if not token or not isinstance(token, str):
        raise ValueError("Invalid base64url segment")
    padding = "=" * (-len(token) % 4)
    try:
        return base64.urlsafe_b64decode(token.encode("ascii") + padding.encode("ascii"))
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise ValueError("Malformed base64url segment") from exc


def sign_handoff_token(payload: dict[str, Any], secret: str, ttl_seconds: int = 300) -> str:
    if not secret:
        raise ValueError("Handoff secret must be non-empty")
    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive")

    now = int(time.time())
    claims = {**payload, "iat": now, "exp": now + ttl_seconds}
    body = _b64url_encode(
        json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    sig = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{_b64url_encode(sig)}"


def verify_handoff_token(
    token: str,
    secret: str,
    *,
    leeway_seconds: int = 10,
    expected_source: str | None = None,
) -> dict[str, Any]:
    if not secret:
        raise ValueError("Handoff secret must be non-empty")
    if not isinstance(token, str) or "." not in token:
        raise ValueError("Malformed handoff token")

    body, sig_b64 = token.split(".", 1)
    if not body or not sig_b64:
        raise ValueError("Malformed handoff token")

    expected_sig = hmac.new(
        secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256
    ).digest()
    actual_sig = _b64url_decode(sig_b64)
    if not hmac.compare_digest(expected_sig, actual_sig):
        raise ValueError("Invalid handoff signature")

    try:
        raw_claims = json.loads(_b64url_decode(body).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Malformed handoff claims") from exc

    if not isinstance(raw_claims, dict):
        raise ValueError("Malformed handoff claims")

    now = int(time.time())
    try:
        exp = int(raw_claims.get("exp", 0))
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid exp claim") from exc

    if exp + max(0, leeway_seconds) < now:
        raise ValueError("Handoff token expired")

    if expected_source is not None and raw_claims.get("source") != expected_source:
        raise ValueError("Invalid handoff source")

    return raw_claims
