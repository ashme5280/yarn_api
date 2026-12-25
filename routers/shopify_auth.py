import asyncio
import base64
import hashlib
import json
import os
import secrets
import time
from typing import Any, Literal
from urllib.parse import urlencode
from uuid import uuid4

import httpx
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import exists, func, or_, select
from sqlalchemy.orm import Session, aliased

from deps import delta_e_76, get_db, require_admin, verify_shopify_app_proxy
from import_yarns import (
    Brand,
    ColorFamily,
    ColorTag,
    Currency,
    FiberContent,
    ToolSize,
    YarnColorway,
    YarnColorwayTag,
    YarnLine,
    YarnLineFiber,
    YarnWeight,
    hex_to_lab,
)
from models.palettes import (
    PaletteTag,
    SharedPalette,
    SharedPaletteReaction,
    SharedPaletteTag,
)
from routers.palettes import (
    ALLOWED_PHOTO_CONTENT_TYPES,
    MAX_PHOTO_BYTES,
    AddPaletteTagsRequest,
    CreateSharedPaletteRequest,
    ToggleReactionRequest,
    SharedPalettePhoto,
    _compute_can_delete,
    _delete_uploaded_photo_file,
    _get_or_create_tags,
    _r2_enabled,
    _serialize_palettes,
    _serialize_photo,
    _upload_photo_to_r2,
    create_shared_palette_record,
)
from routers.public import AIPaletteRequest, generate_ai_yarn_palette

router = APIRouter(prefix="/api/admin/shopify", tags=["admin-shopify"])
membership_router = APIRouter(tags=["membership"])
oauth_router = APIRouter(tags=["shopify-oauth"])
FREE_TIER_RESULT_LIMIT = 25
MEMBER_TIER_RESULT_LIMIT: int | None = None  # None = no limit, can see all results
MAX_PROXY_LIMIT = 500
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


def _escape_like(value: str) -> str:
    """Escapes SQL LIKE/ILIKE wildcard characters so user input is matched literally."""
    return (
        value.replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )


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
    _is_admin: bool = Depends(require_admin),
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

    return {
        "email": cleaned_email,
        "has_the_knotty_club_tag": has_club_tag,
        "tags": sorted(matched_tags),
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


async def _resolve_proxy_member(proxy_ctx: dict) -> tuple[str | None, bool]:
    """Returns (customer_email, is_member) from a verified Shopify App Proxy context."""
    customer_id = proxy_ctx.get("logged_in_customer_id")
    if not customer_id:
        return None, False
    try:
        email, is_member, _ = await check_customer_membership_by_id(str(customer_id))
        return email, is_member
    except HTTPException:
        return None, False


@proxy_router.get("/lookups")
def proxy_get_lookups(
    _proxy_ctx: dict = Depends(verify_shopify_app_proxy),
    db: Session = Depends(get_db),
):
    brands = [
        b for b in db.scalars(select(Brand.name).order_by(Brand.name.asc())).all() if b
    ]

    weight_rows = db.execute(
        select(YarnWeight.weight_number, YarnWeight.name)
        .join(YarnLine, YarnLine.yarn_weight_id == YarnWeight.id)
        .distinct()
        .order_by(YarnWeight.weight_number.asc())
    ).all()
    weights = [
        {"number": num, "name": name}
        for num, name in weight_rows
        if num is not None and name
    ]

    fibers = [
        f
        for f in db.scalars(
            select(FiberContent.name)
            .join(YarnLineFiber, YarnLineFiber.fiber_id == FiberContent.id)
            .distinct()
            .order_by(FiberContent.name.asc())
        ).all()
        if f
    ]

    color_families = [
        cf
        for cf in db.scalars(
            select(ColorFamily.name)
            .join(YarnColorway, YarnColorway.color_family_id == ColorFamily.id)
            .where(YarnColorway.is_hidden.is_(False))
            .distinct()
            .order_by(ColorFamily.name.asc())
        ).all()
        if cf
    ]

    color_tags = [
        t for t in db.scalars(select(ColorTag.name).order_by(ColorTag.name.asc())).all() if t
    ]

    return {
        "brands": brands,
        "weights": weights,
        "fibers": fibers,
        "color_families": color_families,
        "color_tags": color_tags,
    }


@proxy_router.get("/search")
async def proxy_search_yarns(
    q: str = Query(default="", max_length=100),
    brand: str | None = None,
    weight: str | None = None,
    fiber: str | None = None,
    color_family: str | None = None,
    tag: str | None = None,
    brand_color_name: str | None = None,
    undertone: str | None = None,
    hex: str | None = None,
    limit: int | None = Query(default=None, ge=1, le=MAX_PROXY_LIMIT),
    offset: int = Query(default=0, ge=0),
    proxy_ctx: dict = Depends(verify_shopify_app_proxy),
    db: Session = Depends(get_db),
):
    _, is_member = await _resolve_proxy_member(proxy_ctx)
    tier = "member" if is_member else "free"

    stmt = (
        select(YarnColorway, YarnLine, Brand, YarnWeight, ColorFamily)
        .join(YarnLine, YarnColorway.yarn_line_id == YarnLine.id)
        .join(Brand, YarnLine.brand_id == Brand.id)
        .outerjoin(YarnWeight, YarnLine.yarn_weight_id == YarnWeight.id)
        .outerjoin(ColorFamily, YarnColorway.color_family_id == ColorFamily.id)
        .where(YarnColorway.is_hidden.is_(False))
    )

    cleaned_q = q.strip()
    if cleaned_q:
        pattern = f"%{_escape_like(cleaned_q)}%"
        stmt = stmt.where(
            or_(
                func.lower(YarnColorway.brand_color_name).like(func.lower(pattern), escape="\\"),
                func.lower(YarnColorway.sku).like(func.lower(pattern), escape="\\"),
                func.lower(YarnLine.product_name).like(func.lower(pattern), escape="\\"),
                func.lower(Brand.name).like(func.lower(pattern), escape="\\"),
            )
        )

    if brand and brand.strip():
        stmt = stmt.where(Brand.name == brand.strip())

    if weight and weight.strip():
        w_str = weight.strip()
        if w_str.isdigit():
            stmt = stmt.where(YarnWeight.weight_number == int(w_str))
        else:
            stmt = stmt.where(YarnWeight.name.ilike(f"%{_escape_like(w_str)}%", escape="\\"))

    if fiber and fiber.strip():
        stmt = stmt.where(
            exists(
                select(YarnLineFiber.id)
                .join(FiberContent, FiberContent.id == YarnLineFiber.fiber_id)
                .where(
                    YarnLineFiber.yarn_line_id == YarnLine.id,
                    FiberContent.name.ilike(f"%{_escape_like(fiber.strip())}%", escape="\\"),
                )
            )
        )

    if brand_color_name and brand_color_name.strip():
        stmt = stmt.where(
            YarnColorway.brand_color_name.ilike(
                f"%{_escape_like(brand_color_name.strip())}%",
                escape="\\",
            )
        )

    if color_family and color_family.strip():
        stmt = stmt.where(ColorFamily.name == color_family.strip())

    if tag and tag.strip():
        stmt = stmt.where(
            exists(
                select(YarnColorwayTag.id)
                .join(ColorTag, ColorTag.id == YarnColorwayTag.tag_id)
                .where(
                    YarnColorwayTag.colorway_id == YarnColorway.id,
                    func.lower(ColorTag.name) == tag.strip().lower(),
                )
            )
        )

    if undertone and undertone.strip():
        tone = undertone.strip().lower()
        if tone == "red":
            stmt = stmt.where(YarnColorway.lab_a.is_not(None), YarnColorway.lab_a > 10.0)
        elif tone == "green":
            stmt = stmt.where(YarnColorway.lab_a.is_not(None), YarnColorway.lab_a < -10.0)
        elif tone == "yellow":
            stmt = stmt.where(YarnColorway.lab_b.is_not(None), YarnColorway.lab_b > 10.0)
        elif tone == "blue":
            stmt = stmt.where(YarnColorway.lab_b.is_not(None), YarnColorway.lab_b < -10.0)
        elif tone == "light":
            stmt = stmt.where(YarnColorway.lab_l.is_not(None), YarnColorway.lab_l >= 72.0)
        elif tone == "dark":
            stmt = stmt.where(YarnColorway.lab_l.is_not(None), YarnColorway.lab_l <= 32.0)
        elif tone == "muted":
            stmt = stmt.where(
                YarnColorway.lab_a.is_not(None),
                YarnColorway.lab_b.is_not(None),
                (YarnColorway.lab_a * YarnColorway.lab_a + YarnColorway.lab_b * YarnColorway.lab_b) <= 225.0,
            )

    target_lab: tuple[float, float, float] | None = None
    if hex and hex.strip():
        try:
            lab = hex_to_lab(hex.strip())
        except Exception:
            lab = None
        if lab and len(lab) == 3 and all(v is not None for v in lab):
            target_lab = (float(lab[0]), float(lab[1]), float(lab[2]))

    rows = db.execute(stmt).all()

    scored = []
    for colorway, yarn_line, brand_row, weight_row, cf_row in rows:
        de: float | None = None
        if target_lab is not None and None not in (
            colorway.lab_l,
            colorway.lab_a,
            colorway.lab_b,
        ):
            try:
                de = delta_e_76(
                    target_lab[0],
                    target_lab[1],
                    target_lab[2],
                    colorway.lab_l,
                    colorway.lab_a,
                    colorway.lab_b,
                )
            except TypeError:
                de = None
        scored.append((de, colorway, yarn_line, brand_row, weight_row, cf_row))

    if target_lab is not None:
        scored.sort(
            key=lambda item: (
                item[0] is None,
                item[0] if item[0] is not None else 999999.0,
                item[1].id,
            )
        )
    else:
        scored.sort(key=lambda item: item[1].id)

    total = len(scored)
    start = offset
    if is_member:
        end = (start + limit) if limit is not None else None
        page = scored[start:end]
        effective_limit = limit if limit is not None else MAX_PROXY_LIMIT
        has_more = (end < total) if end is not None else False
    else:
        effective_limit = (
            min(limit, FREE_TIER_RESULT_LIMIT)
            if limit is not None
            else FREE_TIER_RESULT_LIMIT
        )
        page = scored[start : start + effective_limit]
        has_more = (start + effective_limit) < total

    results = []
    for de, colorway, yarn_line, brand_row, weight_row, cf_row in page:
        item = {
            "id": colorway.id,
            "sku": colorway.sku,
            "brand": brand_row.name,
            "product_name": yarn_line.product_name,
            "color_name": colorway.brand_color_name,
            "color_code": colorway.brand_color_code,
            "hex": colorway.hex_color,
            "color_family": cf_row.name if cf_row else None,
            "weight_number": weight_row.weight_number if weight_row else None,
            "weight_name": weight_row.name if weight_row else None,
            "delta_e": de,
        }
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
        "total": total,
        "count": len(results),
        "limit": effective_limit,
        "offset": offset,
        "has_more": has_more,
        "results": results,
    }


@proxy_router.post("/api/suggestions/yarn-brand", status_code=status.HTTP_201_CREATED)
async def proxy_suggest_yarn_brand(
    payload: dict[str, Any],
    proxy_ctx: dict = Depends(verify_shopify_app_proxy),
    db: Session = Depends(get_db),
):
    from routers.suggestions import (
        YarnBrandSuggestionCreate,
        create_yarn_brand_suggestion_record,
    )

    customer_id = str(proxy_ctx.get("logged_in_customer_id") or "").strip()
    if not customer_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Member or admin access required.",
        )

    customer_email, is_member, _ = await check_customer_membership_by_id(customer_id)
    if not is_member:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The Knotty Club membership is required to suggest a yarn brand.",
        )

    req_model = YarnBrandSuggestionCreate.model_validate(payload)
    submitted_by = (customer_email or "").strip().lower() or f"shopify-{customer_id}@member.local"
    return create_yarn_brand_suggestion_record(db, req_model, submitted_by)


@proxy_router.post("/yarns/ai-palette")
async def proxy_generate_ai_yarn_palette(
    payload: AIPaletteRequest,
    request: Request,
    response: Response,
    proxy_ctx: dict = Depends(verify_shopify_app_proxy),
    db: Session = Depends(get_db),
):
    _, is_member = await _resolve_proxy_member(proxy_ctx)
    if not is_member:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The Knotty Club membership is required for AI palette generation.",
        )

    # Never allow hidden colorways through the storefront proxy
    safe_payload = payload.model_copy(update={"include_hidden": False})
    return await generate_ai_yarn_palette(
        payload=safe_payload,
        request=request,
        response=response,
        tier="member",
        db=db,
    )


@proxy_router.get("/api/palettes/tags")
def proxy_get_palette_tags(
    _proxy_ctx: dict = Depends(verify_shopify_app_proxy),
):
    from palette_and_color_tags import CURATED_PALETTE_TAGS

    return {"curated": list(CURATED_PALETTE_TAGS)}


@proxy_router.post("/api/palettes", status_code=status.HTTP_201_CREATED)
async def proxy_create_palette(
    payload: dict[str, Any],
    proxy_ctx: dict = Depends(verify_shopify_app_proxy),
    db: Session = Depends(get_db),
):
    customer_id = str(proxy_ctx.get("logged_in_customer_id") or "").strip()
    if not customer_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The Knotty Club membership is required to create shared palettes.",
        )

    customer_email, is_member, _ = await check_customer_membership_by_id(customer_id)
    if not is_member:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The Knotty Club membership is required to create shared palettes.",
        )

    req_model = CreateSharedPaletteRequest.model_validate(payload)
    actor_email = (customer_email or "").strip().lower() or f"shopify-{customer_id}@member.local"

    return create_shared_palette_record(
        db=db,
        payload=req_model,
        actor_email=actor_email,
        is_admin=False,
        allow_public_gallery=True,
    )


@proxy_router.get("/yarns/compare")
async def proxy_compare_yarns(
    ids: str = Query(...),
    proxy_ctx: dict = Depends(verify_shopify_app_proxy),
    db: Session = Depends(get_db),
):
    _, is_member = await _resolve_proxy_member(proxy_ctx)

    parsed_ids: list[int] = []
    for part in ids.split(","):
        cleaned = part.strip()
        if cleaned.isdigit():
            val = int(cleaned)
            if val not in parsed_ids:
                parsed_ids.append(val)

    if not parsed_ids:
        return {"tier": "member" if is_member else "free", "items": [], "matrix": {}}

    us_hook = aliased(ToolSize)
    uk_hook = aliased(ToolSize)
    us_needle = aliased(ToolSize)
    uk_needle = aliased(ToolSize)

    stmt = (
        select(
            YarnColorway,
            YarnLine,
            Brand.name.label("brand_name"),
            YarnWeight.weight_number,
            YarnWeight.name.label("weight_name"),
            Currency.code.label("currency_code"),
            ColorFamily.name.label("color_family_name"),
            us_hook.label.label("us_crochet_hook"),
            uk_hook.label.label("uk_crochet_hook"),
            us_needle.label.label("us_knitting_needle"),
            uk_needle.label.label("uk_knitting_needle"),
        )
        .join(YarnLine, YarnColorway.yarn_line_id == YarnLine.id)
        .join(Brand, YarnLine.brand_id == Brand.id)
        .outerjoin(YarnWeight, YarnLine.yarn_weight_id == YarnWeight.id)
        .outerjoin(Currency, YarnLine.currency_id == Currency.id)
        .outerjoin(ColorFamily, YarnColorway.color_family_id == ColorFamily.id)
        .outerjoin(us_hook, YarnLine.us_crochet_hook_id == us_hook.id)
        .outerjoin(uk_hook, YarnLine.uk_crochet_hook_id == uk_hook.id)
        .outerjoin(us_needle, YarnLine.us_knitting_needle_id == us_needle.id)
        .outerjoin(uk_needle, YarnLine.uk_knitting_needle_id == uk_needle.id)
        .where(
            YarnColorway.id.in_(parsed_ids),
            YarnColorway.is_hidden.is_(False),
        )
    )

    rows_by_id = {row[0].id: row for row in db.execute(stmt).all()}
    ordered = [rows_by_id[cid] for cid in parsed_ids if cid in rows_by_id]

    items = []
    for (
        cw,
        line,
        brand_name,
        weight_number,
        weight_name,
        currency_code,
        color_family_name,
        us_crochet_hook,
        uk_crochet_hook,
        us_knitting_needle,
        uk_knitting_needle,
    ) in ordered:
        entry = {
            "id": cw.id,
            "sku": cw.sku,
            "brand_color_name": cw.brand_color_name,
            "brand_color_code": cw.brand_color_code,
            "color_family": color_family_name,
            "hex_color": cw.hex_color,
            "yarn_line": {
                "brand": brand_name,
                "product_name": line.product_name,
                "currency": currency_code,
                "msrp": float(line.msrp) if line.msrp is not None else None,
                "weight_number": weight_number,
                "weight_name": weight_name,
                "us_crochet_hook": us_crochet_hook,
                "uk_crochet_hook": uk_crochet_hook,
                "us_knitting_needle": us_knitting_needle,
                "uk_knitting_needle": uk_knitting_needle,
                "care_instructions": line.care_instructions,
                "net_weight_amount": line.net_weight_amount,
                "net_weight_unit": line.net_weight_unit,
                "yards_length": line.yards_length,
                "meters_length": line.meters_length,
            },
        }
        if is_member:
            entry["lab"] = {"l": cw.lab_l, "a": cw.lab_a, "b": cw.lab_b}
        items.append(entry)

    matrix: dict[str, dict[str, float | None]] = {}
    if is_member:
        for a_row in ordered:
            a = a_row[0]
            a_key = str(a.id)
            matrix[a_key] = {}
            for b_row in ordered:
                b = b_row[0]
                b_key = str(b.id)
                if a.id == b.id:
                    matrix[a_key][b_key] = 0.0
                else:
                    matrix[a_key][b_key] = delta_e_76(
                        a.lab_l, a.lab_a, a.lab_b, b.lab_l, b.lab_a, b.lab_b
                    )

    return {
        "tier": "member" if is_member else "free",
        "items": items,
        "matrix": matrix,
    }


@proxy_router.get("/api/palettes/gallery")
async def proxy_list_gallery_palettes(
    tag: list[str] | None = Query(default=None),
    q: str | None = Query(default=None),
    sort: Literal["newest", "popular"] = Query(default="newest"),
    pinned_only: bool = Query(default=False),
    proxy_ctx: dict = Depends(verify_shopify_app_proxy),
    db: Session = Depends(get_db),
):
    customer_id = str(proxy_ctx.get("logged_in_customer_id") or "").strip()
    customer_email: str | None = None
    is_member = False

    if customer_id:
        customer_email, is_member, _ = await check_customer_membership_by_id(customer_id)

    # Non-members can still pin/filter via a scoped key without exposing member emails
    shop = str(proxy_ctx.get("shop") or "guest").strip().lower()
    if customer_email:
        viewer_email = customer_email.strip().lower()
    elif customer_id:
        viewer_email = f"shopify-{customer_id}@member.local"
    else:
        viewer_email = f"guest-{shop}@proxy.local"

    stmt = select(SharedPalette).where(
        SharedPalette.is_public_gallery.is_(True),
        SharedPalette.is_hidden.is_(False),
    )

    if pinned_only:
        pinned_subq = select(SharedPaletteReaction.palette_id).where(
            SharedPaletteReaction.member_email == viewer_email,
            SharedPaletteReaction.reaction_type == "crochet_hook",
        )
        stmt = stmt.where(SharedPalette.id.in_(pinned_subq))

    if q and q.strip():
        pattern = f"%{_escape_like(q.strip())}%"
        stmt = stmt.where(SharedPalette.title.ilike(pattern, escape="\\"))

    if tag:
        cleaned_tags = [t.strip().lower() for t in tag if t and t.strip()]
        for t_name in cleaned_tags:
            subq = (
                select(SharedPaletteTag.palette_id)
                .join(PaletteTag, SharedPaletteTag.tag_id == PaletteTag.id)
                .where(func.lower(PaletteTag.name) == t_name)
            )
            stmt = stmt.where(SharedPalette.id.in_(subq))

    stmt = stmt.order_by(SharedPalette.created_at.desc(), SharedPalette.id.desc())
    palettes = db.scalars(stmt).all()

    serialized = _serialize_palettes(
        db,
        palettes,
        viewer_email=viewer_email,
        viewer_is_admin=False,
    )

    if sort == "popular":
        serialized.sort(
            key=lambda p: (
                p["reactions"]["heart"],
                p["reactions"]["crochet_hook"],
                p["id"],
            ),
            reverse=True,
        )

    return {
        "tier": "member" if is_member else "free",
        "can_create": is_member,
        "count": len(serialized),
        "palettes": serialized,
    }


@proxy_router.post("/api/palettes/{palette_id}/react")
async def proxy_toggle_palette_reaction(
    palette_id: int,
    payload: dict[str, Any],
    proxy_ctx: dict = Depends(verify_shopify_app_proxy),
    db: Session = Depends(get_db),
):
    customer_id = str(proxy_ctx.get("logged_in_customer_id") or "").strip()
    if not customer_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The Knotty Club membership is required to react to gallery palettes.",
        )

    customer_email, is_member, _ = await check_customer_membership_by_id(customer_id)
    if not is_member:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The Knotty Club membership is required to react to gallery palettes.",
        )

    req_model = ToggleReactionRequest.model_validate(payload)
    actor_email = (customer_email or "").strip().lower() or f"shopify-{customer_id}@member.local"

    palette = db.scalar(
        select(SharedPalette).where(
            SharedPalette.id == palette_id,
            SharedPalette.is_public_gallery.is_(True),
            SharedPalette.is_hidden.is_(False),
        )
    )
    if not palette:
        raise HTTPException(status_code=404, detail="Gallery palette not found")

    existing = db.scalar(
        select(SharedPaletteReaction).where(
            SharedPaletteReaction.palette_id == palette_id,
            SharedPaletteReaction.member_email == actor_email,
            SharedPaletteReaction.reaction_type == req_model.reaction_type,
        )
    )
    if existing:
        db.delete(existing)
    else:
        db.add(
            SharedPaletteReaction(
                palette_id=palette_id,
                member_email=actor_email,
                reaction_type=req_model.reaction_type,
            )
        )

    db.commit()
    return _serialize_palettes(
        db,
        [palette],
        viewer_email=actor_email,
        viewer_is_admin=False,
    )[0]


@proxy_router.get("/api/palettes/{palette_id}/photos")
async def proxy_list_palette_photos(
    palette_id: int,
    proxy_ctx: dict = Depends(verify_shopify_app_proxy),
    db: Session = Depends(get_db),
):
    customer_id = str(proxy_ctx.get("logged_in_customer_id") or "").strip()
    customer_email, is_member, _ = (
        await check_customer_membership_by_id(customer_id)
        if customer_id
        else (None, False, [])
    )

    palette = db.scalar(select(SharedPalette).where(SharedPalette.id == palette_id))
    if not palette:
        raise HTTPException(status_code=404, detail="Palette not found")

    viewer_email = (customer_email or "").strip().lower() or None

    photos = db.scalars(
        select(SharedPalettePhoto)
        .where(
            SharedPalettePhoto.palette_id == palette_id,
            SharedPalettePhoto.status == "approved",
        )
        .order_by(SharedPalettePhoto.created_at.desc(), SharedPalettePhoto.id.desc())
    ).all()

    my_photos = []
    if is_member and viewer_email:
        my_rows = db.scalars(
            select(SharedPalettePhoto)
            .where(
                SharedPalettePhoto.palette_id == palette_id,
                func.lower(SharedPalettePhoto.submitted_by_email) == viewer_email,
                SharedPalettePhoto.status.in_(["pending", "rejected"]),
            )
            .order_by(SharedPalettePhoto.created_at.desc(), SharedPalettePhoto.id.desc())
        ).all()
        my_photos = [_serialize_photo(p, can_delete=True) for p in my_rows]

    return {
        "photos": [
            _serialize_photo(
                p,
                can_delete=bool(
                    is_member
                    and viewer_email
                    and (p.submitted_by_email or "").strip().lower() == viewer_email
                ),
            )
            for p in photos
        ],
        "my_photos": my_photos,
    }


@proxy_router.post("/api/palettes/{palette_id}/photos", status_code=status.HTTP_201_CREATED)
async def proxy_upload_palette_photo(
    palette_id: int,
    file: UploadFile = File(...),
    caption: str | None = Form(default=None),
    proxy_ctx: dict = Depends(verify_shopify_app_proxy),
    db: Session = Depends(get_db),
):
    customer_id = str(proxy_ctx.get("logged_in_customer_id") or "").strip()
    if not customer_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The Knotty Club membership is required to upload project photos.",
        )

    customer_email, is_member, _ = await check_customer_membership_by_id(customer_id)
    if not is_member:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The Knotty Club membership is required to upload project photos.",
        )

    palette = db.scalar(select(SharedPalette).where(SharedPalette.id == palette_id))
    if not palette:
        raise HTTPException(status_code=404, detail="Palette not found")

    content_type = (file.content_type or "").lower()
    ext = ALLOWED_PHOTO_CONTENT_TYPES.get(content_type)
    if not ext:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported image format. Please upload a JPEG, PNG, or WebP image.",
        )

    content = await file.read()
    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is empty.",
        )
    if len(content) > MAX_PHOTO_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Image exceeds the 5 MB size limit.",
        )

    if not _r2_enabled():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="R2 storage is not configured.",
        )

    object_key = f"pending/palette_photos/{uuid4().hex}{ext}"
    image_url = _upload_photo_to_r2(
        key=object_key,
        content=content,
        content_type=content_type,
    )

    actor_email = (customer_email or "").strip().lower() or f"shopify-{customer_id}@member.local"
    clean_caption = (caption or "").strip()[:280] or None

    photo = SharedPalettePhoto(
        palette_id=palette_id,
        image_url=image_url,
        caption=clean_caption,
        status="pending",
        submitted_by_email=actor_email,
        submitted_by_display_name=actor_email.split("@")[0],
        reviewed_by_email=None,
        reviewed_at=None,
    )
    db.add(photo)
    db.commit()
    db.refresh(photo)

    return {
        "photo": _serialize_photo(photo, can_delete=True),
        "requires_approval": True,
    }


@proxy_router.post("/api/palettes/{palette_id}/tags")
async def proxy_add_palette_tags(
    palette_id: int,
    payload: dict[str, Any],
    proxy_ctx: dict = Depends(verify_shopify_app_proxy),
    db: Session = Depends(get_db),
):
    customer_id = str(proxy_ctx.get("logged_in_customer_id") or "").strip()
    if not customer_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The Knotty Club membership is required to tag gallery palettes.",
        )

    customer_email, is_member, _ = await check_customer_membership_by_id(customer_id)
    if not is_member:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The Knotty Club membership is required to tag gallery palettes.",
        )

    req_model = AddPaletteTagsRequest.model_validate(payload)
    actor_email = (customer_email or "").strip().lower() or f"shopify-{customer_id}@member.local"

    palette = db.scalar(
        select(SharedPalette).where(
            SharedPalette.id == palette_id,
            SharedPalette.is_public_gallery.is_(True),
            SharedPalette.is_hidden.is_(False),
        )
    )
    if not palette:
        raise HTTPException(status_code=404, detail="Gallery palette not found")

    tags = _get_or_create_tags(db, req_model.tags, created_by_email=actor_email)
    existing_tag_ids = set(
        db.scalars(
            select(SharedPaletteTag.tag_id).where(SharedPaletteTag.palette_id == palette_id)
        ).all()
    )

    for tag in tags:
        if tag.id not in existing_tag_ids:
            db.add(
                SharedPaletteTag(
                    palette_id=palette_id,
                    tag_id=tag.id,
                    added_by_email=actor_email,
                )
            )
            existing_tag_ids.add(tag.id)

    db.commit()
    return _serialize_palettes(
        db,
        [palette],
        viewer_email=actor_email,
        viewer_is_admin=False,
    )[0]


@proxy_router.delete(
    "/api/palettes/{palette_id}/photos/{photo_id}",
    status_code=status.HTTP_200_OK,
)
async def proxy_delete_palette_photo(
    palette_id: int,
    photo_id: int,
    proxy_ctx: dict = Depends(verify_shopify_app_proxy),
    db: Session = Depends(get_db),
):
    customer_id = str(proxy_ctx.get("logged_in_customer_id") or "").strip()
    if not customer_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The Knotty Club membership is required to delete project photos.",
        )

    customer_email, is_member, _ = await check_customer_membership_by_id(customer_id)
    if not is_member:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The Knotty Club membership is required to delete project photos.",
        )

    photo = db.scalar(
        select(SharedPalettePhoto).where(
            SharedPalettePhoto.id == photo_id,
            SharedPalettePhoto.palette_id == palette_id,
        )
    )
    if not photo:
        raise HTTPException(status_code=404, detail="Project photo not found")

    viewer_email = (customer_email or "").strip().lower() or None
    if not _compute_can_delete(photo, viewer_email=viewer_email, viewer_is_admin=False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only delete project photos that you uploaded.",
        )

    _delete_uploaded_photo_file(photo.image_url)
    db.delete(photo)
    db.commit()
    return {"deleted": True, "id": photo_id}


@proxy_router.get("/api/palettes/share/{share_slug}")
async def proxy_get_shared_palette_by_slug(
    share_slug: str,
    proxy_ctx: dict = Depends(verify_shopify_app_proxy),
    db: Session = Depends(get_db),
):
    palette = db.scalar(
        select(SharedPalette).where(
            SharedPalette.share_slug == share_slug.strip(),
            SharedPalette.is_hidden.is_(False),
        )
    )
    if not palette:
        raise HTTPException(status_code=404, detail="Shared palette not found")

    customer_id = str(proxy_ctx.get("logged_in_customer_id") or "").strip()
    viewer_email: str | None = None
    viewer_is_admin = False

    if customer_id:
        customer_email, is_member, _ = await check_customer_membership_by_id(customer_id)
        if is_member:
            viewer_email = (
                (customer_email or "").strip().lower()
                or f"shopify-{customer_id}@member.local"
            )

    return _serialize_palettes(
        db,
        [palette],
        viewer_email=viewer_email,
        viewer_is_admin=viewer_is_admin,
    )[0]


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
