from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request, status
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.middleware.sessions import SessionMiddleware

from deps import (
    SESSION_SECRET,
    engine,
    get_user_tier,
    is_actual_admin_request,
    require_admin,
)
import models.suggestions  # noqa: F401 — registers YarnBrandSuggestion on Base.metadata
from models.palettes import Base
from routers.admin_colorways import router as admin_colorways_router
from routers.palettes import router as palettes_router
from routers.public import router as public_router
from routers.shopify_auth import (
    build_shopify_router,
    membership_router,
    oauth_router,
    proxy_router,
)
from routers.suggestions import router as suggestions_router

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    Base.metadata.create_all(bind=engine)
    yield


app = FastAPI(title="YarnAPI", lifespan=lifespan)

app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET,
    same_site="lax",
    https_only=True,
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class AdminViewAsRequest(BaseModel):
    view_as: str | None = None  # "free", "member", or None


@app.get("/api/auth/tier")
def get_tier_status(
    request: Request,
    x_admin_token: str | None = Header(default=None),
):
    actual_admin = is_actual_admin_request(request, x_admin_token)
    effective_tier = get_user_tier(request, x_admin_token)
    return {
        "tier": effective_tier,
        "is_member": effective_tier in ("member", "admin"),
        "is_admin": effective_tier == "admin",
        "is_actual_admin": actual_admin,
        "view_as": request.session.get("admin_view_as") if actual_admin else None,
    }


@app.post("/api/admin/view-as")
def update_admin_view_as(
    payload: AdminViewAsRequest,
    request: Request,
    x_admin_token: str | None = Header(default=None),
):
    if not is_actual_admin_request(request, x_admin_token):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin authentication required.",
        )

    if payload.view_as in (None, ""):
        request.session.pop("admin_view_as", None)
        view_as = None
    elif payload.view_as in ("free", "member"):
        request.session["admin_view_as"] = payload.view_as
        view_as = payload.view_as
    else:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="view_as must be 'free', 'member', or null.",
        )

    effective_tier = get_user_tier(request, x_admin_token)
    return {
        "tier": effective_tier,
        "is_member": effective_tier in ("member", "admin"),
        "is_admin": effective_tier == "admin",
        "is_actual_admin": True,
        "view_as": view_as,
    }


app.include_router(public_router)
app.include_router(admin_colorways_router)
app.include_router(membership_router)
app.include_router(oauth_router)
app.include_router(palettes_router)
app.include_router(suggestions_router)
app.include_router(build_shopify_router(require_admin))
app.include_router(proxy_router)
