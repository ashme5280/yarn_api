from fastapi import FastAPI
from starlette.middleware.sessions import SessionMiddleware

from dotenv import load_dotenv
from deps import SESSION_SECRET, require_admin
from routers.admin_colorways import router as admin_colorways_router
from routers.public import router as public_router
from routers.shopify_auth import build_shopify_router

app = FastAPI()

app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET,
)

app.include_router(public_router)
app.include_router(admin_colorways_router)
app.include_router(build_shopify_router(require_admin))
