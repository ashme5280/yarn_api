import base64
import hashlib
import hmac
import json
import time
from typing import Any


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(token: str) -> bytes:
    padding = "=" * (-len(token) % 4)
    return base64.urlsafe_b64decode(token + padding)


def sign_handoff_token(payload: dict[str, Any], secret: str, ttl_seconds: int = 300) -> str:
    now = int(time.time())
    claims = {**payload, "iat": now, "exp": now + ttl_seconds}
    body = _b64url_encode(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    sig = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{_b64url_encode(sig)}"


def verify_handoff_token(token: str, secret: str) -> dict[str, Any]:
    try:
        body, sig_b64 = token.split(".", 1)
    except ValueError as exc:
        raise ValueError("Malformed handoff token") from exc

    expected_sig = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    actual_sig = _b64url_decode(sig_b64)
    if not hmac.compare_digest(expected_sig, actual_sig):
        raise ValueError("Invalid handoff signature")

    claims = json.loads(_b64url_decode(body).decode("utf-8"))
    if int(claims.get("exp", 0)) < int(time.time()):
        raise ValueError("Handoff token expired")
    return claims
