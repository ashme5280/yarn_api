import os
import base64
import hashlib
import hmac
import json
import time
import uuid
from typing import Any


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(token: str) -> bytes:
    padding = "=" * (-len(token) % 4)
    return base64.urlsafe_b64decode((token + padding).encode("ascii"))


def sign_handoff_token(
    payload: dict[str, Any],
    secret: str,
    ttl_seconds: int = 300,
    *,
    audience: str = "pattern_generator",
    scope: str = "palette_import",
) -> str:
    if not secret:
        raise ValueError("Handoff secret must be non-empty")

    now = int(time.time())
    claims: dict[str, Any] = {
        **payload,
        "jti": payload.get("jti") or uuid.uuid4().hex,
        "aud": audience,
        "scope": scope,
        "iat": now,
        "exp": now + ttl_seconds,
    }
    body = _b64url_encode(
        json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    sig = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{_b64url_encode(sig)}"


def verify_handoff_token(
    token: str,
    secret: str,
    *,
    expected_audience: str | None = None,
    expected_scope: str | None = None,
    clock_skew_seconds: int = 5,
) -> dict[str, Any]:
    if not secret:
        raise ValueError("Handoff secret must be non-empty")

    try:
        body, sig_b64 = token.split(".", 1)
    except (AttributeError, ValueError) as exc:
        raise ValueError("Malformed handoff token") from exc

    expected_sig = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    try:
        actual_sig = _b64url_decode(sig_b64)
        raw_claims = _b64url_decode(body)
        claims = json.loads(raw_claims.decode("utf-8"))
    except Exception as exc:
        raise ValueError("Invalid handoff token encoding") from exc

    if not isinstance(claims, dict):
        raise ValueError("Invalid handoff claims")

    if not hmac.compare_digest(expected_sig, actual_sig):
        raise ValueError("Invalid handoff signature")

    now = int(time.time())
    exp = int(claims.get("exp", 0))
    if exp <= now - clock_skew_seconds:
        raise ValueError("Handoff token expired")

    if expected_audience is not None and claims.get("aud") != expected_audience:
        raise ValueError("Invalid handoff audience")

    if expected_scope is not None and claims.get("scope") != expected_scope:
        raise ValueError("Invalid handoff scope")

    return claims

if __name__ == "__main__":
    import httpx

    base_url = os.environ.get("YARN_API_BASE_URL", "http://localhost:8001").rstrip("/")
    secret = os.environ["HANDOFF_SECRET"]
    customer_id = os.environ["TEST_CUSTOMER_ID"]
    customer_email = os.environ.get("TEST_CUSTOMER_EMAIL", "test@example.com")

    token = sign_handoff_token(
        payload={"sub": str(customer_id), "email": customer_email},
        secret=secret,
        ttl_seconds=60,
        audience="yarn_api",
        scope="palettes_read",
    )

    headers = {"X-Handoff-Token": token}
    params = {
        "customer_id": str(customer_id),
        "pinned": "true",
        "target_hex": "#c8a986",
    }

    with httpx.Client(timeout=10.0) as client:
        r1 = client.get(f"{base_url}/api/palettes/saved", params=params, headers=headers)
        print("First request:", r1.status_code, "ETag:", r1.headers.get("etag"))
        data = r1.json()
        print("Palette count:", len(data.get("items", [])))

        etag = r1.headers.get("etag")
        if etag:
            r2 = client.get(
                f"{base_url}/api/palettes/saved",
                params=params,
                headers={**headers, "If-None-Match": etag},
            )
            print("Conditional request:", r2.status_code)
