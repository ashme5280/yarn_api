import asyncio
import base64
import hashlib
import json
import os
import secrets
import time
from typing import Any
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from deps import get_db, verify_shopify_app_proxy
from import_yarns import Brand, YarnColorway, YarnLine


router = APIRouter(prefix="/api/admin/shopify", tags=["admin-shopify"])
membership_router = APIRouter(tags=["membership"])
oauth_router = APIRouter(tags=["shopify-oauth"])
FREE_TIER_RESULT_LIMIT = 5
MEMBER_TIER_RESULT_LIMIT = 50
proxy_router = APIRouter(prefix="/proxy/yarn", tags=["shopify-proxy"])

SHOPIFY_SHOP_RAW = os.environ.get("SHOPIFY_SHOP", "").strip()
SHOPIFY_SHOP = (
    SHOPIFY_SHOP_RAW.removeprefix("https://")
    .removeprefix("http://")
    .split("/", 1)[0]
    .removesuffix(".myshopify.com")
)

SHOPIFY_CLIENT_ID = os.environ.get("SHOPIFY_CLIENT_ID", "").strip()
SHOPIFY_CLIENT_SECRET = os.environ.get("SHOPIFY_CLIENT_SECRET", "").strip()
SHOPIFY_ADMIN_CLIENT_ID = (
    os.environ.get("SHOPIFY_ADMIN_CLIENT_ID")
    or os.environ.get("SHOPIFY_API_CLIENT_ID")
    or ""
).strip()
SHOPIFY_ADMIN_CLIENT_SECRET = (
    os.environ.get("SHOPIFY_ADMIN_CLIENT_SECRET")
    or os.environ.get("SHOPIFY_API_SECRET")
    or ""
).strip()
SHOPIFY_ADMIN_ACCESS_TOKEN = os.environ.get("SHOPIFY_ADMIN_ACCESS_TOKEN", "").strip()
SHOPIFY_API_VERSION = os.environ.get("SHOPIFY_API_VERSION", "2026-10").strip()
SHOPIFY_OAUTH_AUTHORIZE_URL = os.environ.get("SHOPIFY_OAUTH_AUTHORIZE_URL", "").strip()
SHOPIFY_OAUTH_TOKEN_URL = os.environ.get("SHOPIFY_OAUTH_TOKEN_URL", "").strip()
SHOPIFY_REDIRECT_URI = os.environ.get("SHOPIFY_REDIRECT_URI", "").strip()

MEMBER_TAG = "the-knotty-club"

CUSTOMER_TAGS_QUERY = """
query FindCustomerTags($query: String!) {
  customers(first: 5, query: $query) {
    edges {
      node {
        id
        email
        tags
      }
    }
  }
}
"""

CUSTOMER_BY_ID_QUERY = """
query FindCustomerById($id: ID!) {
  customer(id: $id) {
    id
    email
    tags
  }
}
"""

PRODUCTS_QUERY = """
query SearchProducts($first: Int!, $query: String) {
  products(first: $first, query: $query) {
    edges {
      node {
        id
        title
        vendor
        productType
        variants(first: 20) {
          edges {
            node {
              id
              title
              sku
              price
            }
          }
        }
      }
    }
  }
}
"""

_shopify_token_cache: dict[str, Any] = {
    "access_token": None,
    "expires_at": 0.0,
    "scope": "",
}
_token_lock = asyncio.Lock()


class VerifyMemberRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)


def _normalize_tags(raw_tags: Any) -> set[str]:
    if isinstance(raw_tags, list):
        return {str(t).strip().lower() for t in raw_tags if str(t).strip()}
    if isinstance(raw_tags, str):
        return {t.strip().lower() for t in raw_tags.split(",") if t.strip()}
    return set()


def _extract_email_from_id_token(id_token: str | None) -> str | None:
    if not id_token or "." not in id_token:
        return None
    try:
        payload_b64 = id_token.split(".")[1]
        padding = "=" * (-len(payload_b64) % 4)
        decoded = base64.urlsafe_b64decode(payload_b64 + padding)
        claims = json.loads(decoded.decode("utf-8"))
        email = (claims.get("email") or "").strip().lower()
        return email or None
    except Exception:
        return None


def _generate_pkce_pair() -> tuple[str, str]:
    """Generates a PKCE code_verifier and base64url S256 code_challenge."""
    code_verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return code_verifier, code_challenge


def _clear_shopify_session(request: Request) -> None:
    for key in (
        "shopify_authenticated",
        "shopify_access_token",
        "shopify_oauth_state",
        "shopify_pkce_verifier",
        "shopify_post_login_redirect",
        "member_email",
        "member_tags",
        "is_knotty_club_member",
    ):
        request.session.pop(key, None)


async def get_shopify_admin_token(force_refresh: bool = False) -> str:
    if SHOPIFY_ADMIN_ACCESS_TOKEN:
        return SHOPIFY_ADMIN_ACCESS_TOKEN

    now = time.time()
    cached_token = _shopify_token_cache["access_token"]
    expires_at = float(_shopify_token_cache["expires_at"])

    if not force_refresh and cached_token and now < (expires_at - 120):
        return str(cached_token)

    async with _token_lock:
        now = time.time()
        cached_token = _shopify_token_cache["access_token"]
        expires_at = float(_shopify_token_cache["expires_at"])
        if not force_refresh and cached_token and now < (expires_at - 120):
            return str(cached_token)

        if not (SHOPIFY_SHOP and SHOPIFY_ADMIN_CLIENT_ID and SHOPIFY_ADMIN_CLIENT_SECRET):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "Shopify Admin credentials not configured "
                    "(SHOPIFY_SHOP and SHOPIFY_ADMIN_ACCESS_TOKEN, or "
                    "SHOPIFY_ADMIN_CLIENT_ID + SHOPIFY_ADMIN_CLIENT_SECRET)."
                ),
            )

        token_url = f"https://{SHOPIFY_SHOP}.myshopify.com/admin/oauth/access_token"
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                token_url,
                data={
                    "grant_type": "client_credentials",
                    "client_id": SHOPIFY_ADMIN_CLIENT_ID,
                    "client_secret": SHOPIFY_ADMIN_CLIENT_SECRET,
                },
            )

        if resp.status_code != 200:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Shopify token exchange failed ({resp.status_code}): {resp.text}",
            )

        payload = resp.json()
        token = payload.get("access_token")
        if not token:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Shopify token response missing access_token.",
            )

        expires_in = int(payload.get("expires_in", 86399))
        _shopify_token_cache["access_token"] = token
        _shopify_token_cache["expires_at"] = now + expires_in
        _shopify_token_cache["scope"] = payload.get("scope", "")
        return str(token)


async def shopify_admin_graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
    if not SHOPIFY_SHOP:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="SHOPIFY_SHOP is not configured.",
        )

    url = f"https://{SHOPIFY_SHOP}.myshopify.com/admin/api/{SHOPIFY_API_VERSION}/graphql.json"
    body: dict[str, Any] = {"query": query}
    if variables:
        body["variables"] = variables

    for attempt in range(2):
        force_refresh = attempt == 1
        token = await get_shopify_admin_token(force_refresh=force_refresh)

        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                url,
                json=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Shopify-Access-Token": token,
                },
            )

        if resp.status_code == 401 and attempt == 0:
            continue

        if resp.status_code != 200:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Shopify GraphQL HTTP error ({resp.status_code}): {resp.text}",
            )

        data = resp.json()
        if data.get("errors"):
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={"message": "Shopify GraphQL errors", "errors": data["errors"]},
            )
        return data.get("data", {})

    raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Shopify request failed after retry.")


async def fetch_authenticated_customer_profile(
    access_token: str,
    token_data: dict[str, Any],
) -> tuple[str | None, set[str]]:
    """Resolves the signed-in Shopify customer's email and tags."""
    customer_email = _extract_email_from_id_token(token_data.get("id_token"))

    if not customer_email and access_token and SHOPIFY_SHOP:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                userinfo_resp = await client.get(
                    f"https://{SHOPIFY_SHOP}.myshopify.com/customer/api/openid/userinfo",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
            if userinfo_resp.status_code == 200:
                info = userinfo_resp.json()
                customer_email = (info.get("email") or "").strip().lower() or None
        except Exception:
            customer_email = None

    if not customer_email:
        return None, set()

    data = await shopify_admin_graphql(
        CUSTOMER_TAGS_QUERY,
        variables={"query": f"email:{customer_email}"},
    )
    edges = (data.get("customers") or {}).get("edges") or []
    matched_tags: set[str] = set()
    for edge in edges:
        node = edge.get("node") or {}
        node_email = (node.get("email") or "").strip().lower()
        if node_email == customer_email:
            matched_tags.update(_normalize_tags(node.get("tags")))

    return customer_email, matched_tags


@oauth_router.get("/auth/shopify/login")
async def shopify_login(request: Request, next: str = "/"):
    if not (SHOPIFY_CLIENT_ID and SHOPIFY_OAUTH_AUTHORIZE_URL and SHOPIFY_REDIRECT_URI):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Shopify customer login is not configured.",
        )

    state = secrets.token_urlsafe(24)
    code_verifier, code_challenge = _generate_pkce_pair()

    request.session["shopify_oauth_state"] = state
    request.session["shopify_pkce_verifier"] = code_verifier
    request.session["shopify_post_login_redirect"] = next if next.startswith("/") else "/"

    params = {
        "client_id": SHOPIFY_CLIENT_ID,
        "response_type": "code",
        "redirect_uri": SHOPIFY_REDIRECT_URI,
        "scope": "openid email customer-account-api:full",
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return RedirectResponse(
        url=f"{SHOPIFY_OAUTH_AUTHORIZE_URL}?{urlencode(params)}",
        status_code=status.HTTP_302_FOUND,
    )


@oauth_router.get("/auth/shopify/callback")
async def shopify_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
):
    expected_state = request.session.pop("shopify_oauth_state", None)
    code_verifier = request.session.pop("shopify_pkce_verifier", None)
    redirect_to = request.session.pop("shopify_post_login_redirect", "/") or "/"

    if error or not code or not state or state != expected_state or not code_verifier:
        _clear_shopify_session(request)
        return RedirectResponse(url=f"{redirect_to}?shopify_auth=failed", status_code=status.HTTP_302_FOUND)

    token_payload: dict[str, str] = {
        "grant_type": "authorization_code",
        "client_id": SHOPIFY_CLIENT_ID,
        "code": code,
        "redirect_uri": SHOPIFY_REDIRECT_URI,
        "code_verifier": code_verifier,
    }
    auth_pair = (SHOPIFY_CLIENT_ID, SHOPIFY_CLIENT_SECRET) if SHOPIFY_CLIENT_SECRET else None

    async with httpx.AsyncClient(timeout=15.0) as client:
        token_resp = await client.post(
            SHOPIFY_OAUTH_TOKEN_URL,
            data=token_payload,
            auth=auth_pair,
        )

    if token_resp.status_code != 200:
        _clear_shopify_session(request)
        return RedirectResponse(url=f"{redirect_to}?shopify_auth=failed", status_code=status.HTTP_302_FOUND)

    token_data = token_resp.json()
    access_token = token_data.get("access_token")
    if not access_token:
        _clear_shopify_session(request)
        return RedirectResponse(url=f"{redirect_to}?shopify_auth=failed", status_code=status.HTTP_302_FOUND)

    customer_email, tags = await fetch_authenticated_customer_profile(access_token, token_data)
    normalized_tags = {str(t).strip().lower() for t in (tags or []) if str(t).strip()}
    has_club_tag = MEMBER_TAG in normalized_tags

    request.session["shopify_authenticated"] = True
    request.session["member_email"] = (customer_email or "").strip().lower() or None
    request.session["member_tags"] = sorted(normalized_tags)
    request.session["is_knotty_club_member"] = has_club_tag

    return RedirectResponse(url=redirect_to, status_code=status.HTTP_302_FOUND)


@oauth_router.post("/api/membership/logout")
def shopify_logout(request: Request):
    _clear_shopify_session(request)
    return {"ok": True}


@membership_router.post("/api/membership/verify-tag")
async def verify_knotty_club_membership(
    payload: VerifyMemberRequest,
    request: Request,
):
    cleaned_email = payload.email.strip().lower()
    data = await shopify_admin_graphql(
        CUSTOMER_TAGS_QUERY,
        variables={"query": f"email:{cleaned_email}"},
    )
    edges = (data.get("customers") or {}).get("edges") or []

    matched_tags: set[str] = set()
    for edge in edges:
        node = edge.get("node") or {}
        node_email = (node.get("email") or "").strip().lower()
        if node_email == cleaned_email:
            matched_tags.update(_normalize_tags(node.get("tags")))

    has_club_tag = MEMBER_TAG in matched_tags
    request.session["shopify_authenticated"] = True
    request.session["member_email"] = cleaned_email
    request.session["member_tags"] = sorted(matched_tags)
    request.session["is_knotty_club_member"] = has_club_tag

    return {
        "email": cleaned_email,
        "has_the_knotty_club_tag": has_club_tag,
        "tier": "admin" if request.session.get("is_admin") is True else ("member" if has_club_tag else "free"),
    }


@membership_router.post("/api/membership/clear")
def clear_member_session(request: Request):
    _clear_shopify_session(request)
    return {
        "has_the_knotty_club_tag": False,
        "tier": "admin" if request.session.get("is_admin") is True else "free",
    }


async def check_customer_membership_by_id(customer_id: str) -> tuple[str | None, bool, list[str]]:
    """Looks up a Shopify customer's tags via Admin GraphQL using their numeric App Proxy ID."""
    gid = f"gid://shopify/Customer/{customer_id}"
    data = await shopify_admin_graphql(CUSTOMER_BY_ID_QUERY, variables={"id": gid})
    customer = data.get("customer") or {}
    email = (customer.get("email") or "").strip().lower() or None
    tags = _normalize_tags(customer.get("tags"))
    return email, (MEMBER_TAG in tags), sorted(tags)


@proxy_router.get("/search")
async def proxy_search_yarns(
    q: str = Query(default="", max_length=100),
    limit: int = Query(default=20, ge=1, le=50),
    proxy_ctx: dict = Depends(verify_shopify_app_proxy),
    db: Session = Depends(get_db),
):
    customer_id = proxy_ctx["logged_in_customer_id"]
    is_member = False

    if customer_id:
        _, is_member, _ = await check_customer_membership_by_id(customer_id)

    # Enforce tier caps server-side
    max_results = MEMBER_TIER_RESULT_LIMIT if is_member else FREE_TIER_RESULT_LIMIT
    effective_limit = min(limit, max_results)
    tier = "member" if is_member else "free"

    stmt = (
        select(YarnColorway, YarnLine, Brand)
        .join(YarnLine, YarnColorway.yarn_line_id == YarnLine.id)
        .join(Brand, YarnLine.brand_id == Brand.id)
        .where(YarnColorway.is_hidden.is_(False))
    )

    cleaned_q = q.strip()
    if cleaned_q:
        pattern = f"%{cleaned_q}%"
        stmt = stmt.where(
            or_(
                func.lower(YarnColorway.brand_color_name).like(func.lower(pattern)),
                func.lower(YarnColorway.sku).like(func.lower(pattern)),
                func.lower(YarnLine.product_name).like(func.lower(pattern)),
                func.lower(Brand.name).like(func.lower(pattern)),
            )
        )

    rows = db.execute(stmt.limit(effective_limit + 1)).all()
    has_more = len(rows) > effective_limit
    rows = rows[:effective_limit]

    results = []
    for colorway, yarn_line, brand in rows:
        item = {
            "id": colorway.id,
            "sku": colorway.sku,
            "brand": brand.name,
            "product_name": yarn_line.product_name,
            "color_name": colorway.brand_color_name,
            "color_code": colorway.brand_color_code,
            "hex": colorway.hex_color,
        }
        # Only expose CIELAB color data to active members
        if is_member:
            item.update(
                {
                    "lab_l": colorway.lab_l,
                    "lab_a": colorway.lab_a,
                    "lab_b": colorway.lab_b,
                }
            )
        results.append(item)

    return {
        "tier": tier,
        "query": cleaned_q,
        "count": len(results),
        "limit": effective_limit,
        "has_more": has_more,
        "results": results,
    }


def build_shopify_router(require_admin_dep) -> APIRouter:
    """Attaches admin guard to routes so there is no circular import with main.py."""
    guarded_router = APIRouter(
        prefix="/api/admin/shopify",
        tags=["admin-shopify"],
        dependencies=[Depends(require_admin_dep)],
    )

    @guarded_router.get("/products")
    async def list_shopify_products(
        search_query: str | None = Query(default=None),
        limit: int = Query(default=25, ge=1, le=50),
    ):
        data = await shopify_admin_graphql(
            PRODUCTS_QUERY,
            variables={"first": limit, "query": search_query},
        )
        edges = (data.get("products") or {}).get("edges") or []
        products = []
        for edge in edges:
            node = edge.get("node") or {}
            variants = [
                v_edge.get("node") or {}
                for v_edge in ((node.get("variants") or {}).get("edges") or [])
            ]
            products.append(
                {
                    "id": node.get("id"),
                    "title": node.get("title"),
                    "vendor": node.get("vendor"),
                    "product_type": node.get("productType"),
                    "variants": variants,
                }
            )
        return {
            "count": len(products),
            "granted_scopes": _shopify_token_cache.get("scope", ""),
            "products": products,
        }

    return guarded_router
