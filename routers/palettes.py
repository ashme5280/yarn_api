import base64
import csv
from datetime import datetime, timezone
import hashlib
import hmac
import io
import json
import logging
import os
from pathlib import Path
import secrets
import time
from typing import Any, Literal
from urllib.parse import urlparse
from uuid import uuid4

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response as FastAPIResponse,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, JSON, String, Text, func, or_, select, update
from sqlalchemy.orm import Mapped, Session, mapped_column

from deps import get_db, get_user_tier, require_member
from handoff import verify_handoff_token
from import_yarns import (
    Brand,
    YarnColorway,
    YarnLine,
)
from models.palettes import (
    Base,
    PaletteTag,
    SharedPalette,
    SharedPaletteItem,
    SharedPaletteReaction,
    SharedPaletteTag,
)
from palette_and_color_tags import PALETTE_VIBE_TAGS, SINGULAR_COLOR_TAGS

logger = logging.getLogger(__name__)
router = APIRouter()

ALLOWED_REACTIONS = {"heart", "crochet_hook"}
ALLOWED_PHOTO_CONTENT_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}
MAX_PHOTO_BYTES = 5 * 1024 * 1024  # 5 MB
BASE_DIR = Path(__file__).resolve().parent.parent
UPLOAD_DIR = BASE_DIR / "static" / "uploads" / "palette_photos"

R2_ACCOUNT_ID = os.environ.get("R2_ACCOUNT_ID", "").strip()
R2_ACCESS_KEY_ID = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
R2_SECRET_ACCESS_KEY = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
R2_BUCKET_NAME = os.environ.get("R2_BUCKET_NAME", "").strip()
R2_PUBLIC_BASE_URL = os.environ.get("R2_PUBLIC_BASE_URL", "").rstrip("/")

CURATED_PALETTE_TAGS = list(dict.fromkeys([*PALETTE_VIBE_TAGS, *SINGULAR_COLOR_TAGS]))

HANDOFF_SECRET = os.environ.get("PALETTE_HANDOFF_SECRET", "")
SERVICE_API_KEY = os.environ.get("YARNAPI_SERVICE_KEY", "")
PATTERN_GEN_BASE_URL = os.environ.get("PATTERN_GEN_URL", "https://patterns.ashme5280.com").rstrip("/")


def _r2_enabled() -> bool:
    return bool(
        R2_ACCOUNT_ID
        and R2_ACCESS_KEY_ID
        and R2_SECRET_ACCESS_KEY
        and R2_BUCKET_NAME
        and R2_PUBLIC_BASE_URL
    )


def _r2_client():
    if not (R2_ACCOUNT_ID and R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY and R2_BUCKET_NAME):
        return None
    account_id = R2_ACCOUNT_ID.strip().removeprefix("https://").split(".", 1)[0]
    return boto3.client(
        "s3",
        endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
        aws_access_key_id=R2_ACCESS_KEY_ID.strip(),
        aws_secret_access_key=R2_SECRET_ACCESS_KEY.strip(),
        region_name="auto",
        config=Config(
            signature_version="s3v4",
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            connect_timeout=10,
            read_timeout=30,
        ),
    )


def _public_url_for_key(key: str) -> str:
    clean_key = key.lstrip("/")
    if R2_PUBLIC_BASE_URL:
        return f"{R2_PUBLIC_BASE_URL}/{clean_key}"
    return f"https://{R2_BUCKET_NAME}.{R2_ACCOUNT_ID}.r2.dev/{clean_key}"


def _key_from_url(image_url: str | None) -> str | None:
    if not image_url:
        return None
    if R2_PUBLIC_BASE_URL and image_url.startswith(f"{R2_PUBLIC_BASE_URL}/"):
        return image_url[len(R2_PUBLIC_BASE_URL) + 1 :]
    parsed = urlparse(image_url)
    if parsed.netloc.endswith(".r2.dev") and parsed.path.startswith("/"):
        return parsed.path.lstrip("/")
    return None


def _upload_photo_to_r2(key: str, content: bytes, content_type: str) -> str:
    client = _r2_client()
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="R2 storage is not configured.",
        )
    try:
        client.put_object(
            Bucket=R2_BUCKET_NAME,
            Key=key,
            Body=content,
            ContentType=content_type,
        )
    except (BotoCoreError, ClientError) as exc:
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
        logger.exception("R2 put_object failed (%s) bucket=%s key=%s", code, R2_BUCKET_NAME, key)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to upload photo to R2 ({code}).",
        ) from exc

    return _public_url_for_key(key)


def _promote_r2_photo_if_pending(image_url: str | None) -> str | None:
    if not _r2_enabled():
        return image_url
    key = _key_from_url(image_url)
    if not key or not key.startswith("pending/"):
        return image_url
    approved_key = "approved/" + key[len("pending/") :]
    client = _r2_client()
    if client is None:
        return image_url
    try:
        client.copy_object(
            Bucket=R2_BUCKET_NAME,
            CopySource={"Bucket": R2_BUCKET_NAME, "Key": key},
            Key=approved_key,
        )
        client.delete_object(Bucket=R2_BUCKET_NAME, Key=key)
    except (BotoCoreError, ClientError):
        return image_url
    return _public_url_for_key(approved_key)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def sign_handoff_token(
    payload: dict[str, Any],
    secret: str,
    ttl_seconds: int = 300,
    *,
    audience: str = "pattern_generator",
    scope: str = "palette_import",
) -> str:
    now = int(time.time())
    claims = {
        **payload,
        "jti": payload.get("jti") or uuid4().hex,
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


def _is_service_request(x_service_key: str | None) -> bool:
    return bool(
        SERVICE_API_KEY
        and x_service_key
        and hmac.compare_digest(x_service_key, SERVICE_API_KEY)
    )


class SharedPalettePhoto(Base):
    """Project photos attached to a shared palette; member uploads require admin approval."""

    __tablename__ = "shared_palette_photos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    palette_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("shared_palettes.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    image_url: Mapped[str] = mapped_column(String(500), nullable=False)
    caption: Mapped[str | None] = mapped_column(String(280), nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending", index=True
    )  # "pending" | "approved" | "rejected"
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_cover: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    submitted_by_email: Mapped[str] = mapped_column(String(255), nullable=False)
    submitted_by_display_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    reviewed_by_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


PHOTO_ORDER_BY = (
    SharedPalettePhoto.is_cover.desc(),
    SharedPalettePhoto.position.asc(),
    SharedPalettePhoto.id.asc(),
)


class PaletteModerationLog(Base):
    """Persistent audit trail for admin moderation edits on shared palettes."""

    __tablename__ = "palette_moderation_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    palette_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("shared_palettes.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    actor_email: Mapped[str] = mapped_column(String(255), nullable=False)
    changes_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


class ModerationLogEntry(BaseModel):
    id: int
    palette_id: int
    actor_email: str
    changes: dict[str, dict[str, Any]]
    reason: str | None = None
    created_at: str | None = None


class PaletteAuditLogResponse(BaseModel):
    palette_id: int
    share_slug: str
    count: int
    entries: list[ModerationLogEntry]


class ReorderPalettePhotosRequest(BaseModel):
    photo_ids: list[int] = Field(..., min_length=1)
    reason: str | None = Field(default=None, max_length=280)


def seed_curated_palette_tags(db: Session) -> None:
    existing = {
        name.lower()
        for name in db.scalars(select(PaletteTag.name)).all()
        if name
    }
    added = False
    for tag_name in CURATED_PALETTE_TAGS:
        clean = tag_name.strip().lower()
        if clean and clean not in existing:
            db.add(PaletteTag(name=clean, is_curated=True))
            existing.add(clean)
            added = True
    if added:
        db.commit()


def _get_or_create_tags(
    db: Session,
    raw_tags: list[str],
    created_by_email: str | None = None,
) -> list[PaletteTag]:
    """Normalizes, deduplicates, and returns PaletteTag rows for submitted tag names."""
    seen: set[str] = set()
    tags: list[PaletteTag] = []

    for raw_tag in raw_tags:
        clean_tag = (raw_tag or "").strip().lower()
        if not clean_tag or len(clean_tag) > 60 or clean_tag in seen:
            continue
        seen.add(clean_tag)

        tag_obj = db.scalar(
            select(PaletteTag).where(func.lower(PaletteTag.name) == clean_tag)
        )
        if not tag_obj:
            tag_obj = PaletteTag(name=clean_tag, is_curated=False)
            db.add(tag_obj)
            db.flush()

        tags.append(tag_obj)

    return tags


def _current_email(request: Request) -> str | None:
    email = (request.session.get("member_email") or "").strip().lower()
    return email or None


def _actor_identifier(request: Request, tier: str) -> str:
    email = _current_email(request)
    if email:
        return email
    if tier == "admin":
        return "admin@yarnapi"
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Verified member email required to interact with gallery palettes.",
    )


def _viewer_identifier(request: Request, tier: str | None = None) -> str | None:
    email = _current_email(request)
    if email:
        return email
    if tier == "admin":
        return "admin@yarnapi"
    return None


def _require_admin_tier(tier: str) -> None:
    if tier != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required for this moderation action.",
        )


def _compute_can_delete(
    photo: SharedPalettePhoto,
    viewer_email: str | None,
    viewer_is_admin: bool,
) -> bool:
    if viewer_is_admin:
        return True
    clean_viewer = (viewer_email or "").strip().lower()
    clean_owner = (photo.submitted_by_email or "").strip().lower()
    return bool(clean_viewer and clean_owner and clean_viewer == clean_owner)


def _delete_uploaded_photo_file(image_url: str | None) -> None:
    """Safely removes a stored photo file from R2 or UPLOAD_DIR."""
    if not image_url:
        return
    r2_key = _key_from_url(image_url)
    if r2_key and _r2_enabled():
        client = _r2_client()
        if client is not None:
            client.delete_object(Bucket=R2_BUCKET_NAME, Key=r2_key)
        return
    filename = Path(image_url).name
    if not filename:
        return
    upload_root = UPLOAD_DIR.resolve()
    target = (upload_root / filename).resolve()
    if target.parent == upload_root and target.is_file():
        target.unlink(missing_ok=True)


def _promote_next_cover_if_needed(db: Session, palette_id: int) -> None:
    """Ensures an approved cover photo exists if any approved photos remain."""
    has_cover = db.scalar(
        select(SharedPalettePhoto.id).where(
            SharedPalettePhoto.palette_id == palette_id,
            SharedPalettePhoto.status == "approved",
            SharedPalettePhoto.is_cover.is_(True),
        )
    )
    if has_cover is not None:
        return
    next_photo = db.scalar(
        select(SharedPalettePhoto)
        .where(
            SharedPalettePhoto.palette_id == palette_id,
            SharedPalettePhoto.status == "approved",
        )
        .order_by(SharedPalettePhoto.position.asc(), SharedPalettePhoto.id.asc())
    )
    if next_photo is not None:
        next_photo.is_cover = True


def _serialize_photo(photo: SharedPalettePhoto, can_delete: bool = False) -> dict:
    return {
        "id": photo.id,
        "palette_id": photo.palette_id,
        "url": photo.image_url,
        "caption": photo.caption,
        "status": photo.status,
        "position": int(getattr(photo, "position", 0) or 0),
        "is_cover": bool(getattr(photo, "is_cover", False)),
        "submitted_by_display_name": photo.submitted_by_display_name or "Member",
        "can_delete": can_delete,
        "created_at": photo.created_at.isoformat() if photo.created_at else None,
        "reviewed_at": photo.reviewed_at.isoformat() if photo.reviewed_at else None,
    }


class PaletteSlotInput(BaseModel):
    colorway_id: int
    role_label: str | None = None


class CreateSharedPaletteRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=140)
    description: str | None = Field(default=None, max_length=1000)
    items: list[PaletteSlotInput] = Field(..., min_length=1, max_length=12)
    is_public_gallery: bool = False
    is_anonymous: bool = False
    tags: list[str] = Field(default_factory=list)


class ToggleReactionRequest(BaseModel):
    reaction_type: Literal["heart", "crochet_hook"]


class AddPaletteTagsRequest(BaseModel):
    tags: list[str] = Field(..., min_length=1, max_length=10)


class ExportSlot(BaseModel):
    position: int
    role_label: str | None = None
    colorway_id: int
    sku: str | None = None
    brand: str
    product_name: str
    brand_color_name: str
    hex_color: str | None = None
    weight_number: int | None = None
    weight_name: str | None = None
    is_hidden: bool = False


class PaletteExport(BaseModel):
    palette_id: int
    title: str
    description: str | None = None
    tags: list[str] = []
    slots: list[ExportSlot]


class HandoffUrlResponse(BaseModel):
    import_url: str
    expires_in: int


def _serialize_palettes(
    db: Session,
    palettes: list[SharedPalette],
    viewer_email: str | None = None,
    viewer_is_admin: bool = False,
) -> list[dict]:
    if not palettes:
        return []

    palette_ids = [p.id for p in palettes]

    item_rows = db.execute(
        select(
            SharedPaletteItem,
            YarnColorway,
            YarnLine.product_name,
            Brand.name,
        )
        .join(YarnColorway, SharedPaletteItem.colorway_id == YarnColorway.id)
        .join(YarnLine, YarnColorway.yarn_line_id == YarnLine.id)
        .join(Brand, YarnLine.brand_id == Brand.id)
        .where(SharedPaletteItem.palette_id.in_(palette_ids))
        .order_by(SharedPaletteItem.position.asc(), SharedPaletteItem.id.asc())
    ).all()

    items_by_palette: dict[int, list[dict]] = {pid: [] for pid in palette_ids}
    for item, cw, product_name, brand_name in item_rows:
        items_by_palette[item.palette_id].append(
            {
                "colorway_id": cw.id,
                "position": item.position,
                "role_label": item.role_label,
                "brand": brand_name,
                "product_name": product_name,
                "brand_color_name": cw.brand_color_name,
                "hex_color": cw.hex_color,
                "sku": cw.sku,
            }
        )

    tag_rows = db.execute(
        select(SharedPaletteTag.palette_id, PaletteTag.name, PaletteTag.is_curated)
        .join(PaletteTag, SharedPaletteTag.tag_id == PaletteTag.id)
        .where(SharedPaletteTag.palette_id.in_(palette_ids))
        .order_by(PaletteTag.name.asc())
    ).all()

    tags_by_palette: dict[int, list[dict]] = {pid: [] for pid in palette_ids}
    for pid, tname, is_curated in tag_rows:
        tags_by_palette[pid].append({"name": tname, "is_curated": is_curated})

    reaction_rows = db.execute(
        select(
            SharedPaletteReaction.palette_id,
            SharedPaletteReaction.reaction_type,
            SharedPaletteReaction.member_email,
        ).where(SharedPaletteReaction.palette_id.in_(palette_ids))
    ).all()

    counts_by_palette: dict[int, dict[str, int]] = {
        pid: {"heart": 0, "crochet_hook": 0} for pid in palette_ids
    }
    viewer_reactions: dict[int, list[str]] = {pid: [] for pid in palette_ids}
    for pid, rtype, mem_email in reaction_rows:
        if rtype in counts_by_palette[pid]:
            counts_by_palette[pid][rtype] += 1
        if viewer_email and mem_email == viewer_email:
            viewer_reactions[pid].append(rtype)

    photo_rows = db.scalars(
        select(SharedPalettePhoto)
        .where(SharedPalettePhoto.palette_id.in_(palette_ids))
        .order_by(*PHOTO_ORDER_BY)
    ).all()

    norm_viewer = (viewer_email or "").strip().lower()
    approved_by_palette: dict[int, list[dict]] = {pid: [] for pid in palette_ids}
    pending_by_palette: dict[int, list[dict]] = {pid: [] for pid in palette_ids}
    my_by_palette: dict[int, list[dict]] = {pid: [] for pid in palette_ids}

    for photo in photo_rows:
        owner = (photo.submitted_by_email or "").strip().lower()
        is_owner = bool(norm_viewer and owner == norm_viewer)
        can_del = _compute_can_delete(
            photo,
            viewer_email=norm_viewer,
            viewer_is_admin=viewer_is_admin,
        )
        serialized_photo = _serialize_photo(photo, can_delete=can_del)

        if photo.status == "approved":
            approved_by_palette[photo.palette_id].append(serialized_photo)
        elif photo.status == "pending" and viewer_is_admin:
            pending_by_palette[photo.palette_id].append(serialized_photo)

        if is_owner and photo.status in {"pending", "rejected"}:
            my_by_palette[photo.palette_id].append(serialized_photo)

    result = []
    for p in palettes:
        is_anon = bool(getattr(p, "is_anonymous", False))
        is_hidden = bool(getattr(p, "is_hidden", False))
        payload = {
            "id": p.id,
            "share_slug": p.share_slug,
            "share_url": f"/palette/{p.share_slug}",
            "title": p.title,
            "description": p.description,
            "is_anonymous": is_anon,
            "is_hidden": is_hidden,
            "creator_display_name": None if is_anon else (p.creator_display_name or "Knotty Club Member"),
            "is_public_gallery": p.is_public_gallery,
            "created_at": p.created_at.isoformat() if p.created_at else None,
            "items": items_by_palette[p.id],
            "tags": tags_by_palette[p.id],
            "reactions": counts_by_palette[p.id],
            "viewer_reactions": viewer_reactions[p.id],
            "photos": approved_by_palette[p.id],
            "my_photos": my_by_palette[p.id],
        }
        if viewer_is_admin:
            payload["pending_photos"] = pending_by_palette[p.id]
            payload["creator_email"] = p.creator_email
        result.append(payload)
    return result


def _compute_saved_etag(
    palettes: list[SharedPalette],
    items_by_palette: dict[int, list[dict]],
    extra: dict[str, Any],
) -> str:
    manifest = {
        "extra": extra,
        "palettes": [
            {
                "id": p.id,
                "title": p.title,
                "description": p.description,
                "is_public_gallery": bool(p.is_public_gallery),
                "is_anonymous": bool(p.is_anonymous),
                "is_hidden": bool(getattr(p, "is_hidden", False)),
                "created_at": p.created_at.isoformat() if p.created_at else None,
                "items": items_by_palette.get(p.id, []),
            }
            for p in palettes
        ],
    }
    digest = hashlib.sha256(
        json.dumps(manifest, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:16]
    return f'W/"{digest}"'


def _parse_if_none_match(header_val: str | None) -> set[str]:
    if not header_val:
        return set()
    tokens = {part.strip() for part in header_val.split(",") if part.strip()}
    return {t.removeprefix("W/").strip('"') for t in tokens}


class AdminPaletteModerationRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=140)
    is_hidden: bool | None = None
    is_anonymous: bool | None = None


@router.patch("/api/admin/palettes/{palette_id}")
def admin_moderate_palette(
    palette_id: int,
    payload: AdminPaletteModerationRequest,
    request: Request,
    db: Session = Depends(get_db),
    tier: str = Depends(require_member),
):
    """Admin-only: update palette title, hide/unhide from gallery, or redact Shared by name."""
    _require_admin_tier(tier)

    palette = db.scalar(select(SharedPalette).where(SharedPalette.id == palette_id))
    if not palette:
        raise HTTPException(status_code=404, detail="Palette not found")

    actor = _actor_identifier(request, tier)
    changes: dict[str, dict[str, Any]] = {}

    if payload.title is not None:
        cleaned = payload.title.strip()
        if not cleaned:
            raise HTTPException(status_code=422, detail="Title cannot be blank.")
        if cleaned != palette.title:
            changes["title"] = {"from": palette.title, "to": cleaned}
            palette.title = cleaned

    if payload.is_hidden is not None:
        next_hidden = bool(payload.is_hidden)
        if next_hidden != bool(palette.is_hidden):
            changes["is_hidden"] = {"from": bool(palette.is_hidden), "to": next_hidden}
            palette.is_hidden = next_hidden

    if payload.is_anonymous is not None:
        next_anon = bool(payload.is_anonymous)
        if next_anon != bool(palette.is_anonymous):
            changes["is_anonymous"] = {"from": bool(palette.is_anonymous), "to": next_anon}
            palette.is_anonymous = next_anon
        if next_anon:
            palette.creator_display_name = None
        elif not palette.creator_display_name and palette.creator_email:
            palette.creator_display_name = palette.creator_email.split("@")[0]

    if changes:
        db.add(
            PaletteModerationLog(
                palette_id=palette.id,
                actor_email=actor,
                changes_json=changes,
            )
        )

    db.commit()
    db.refresh(palette)

    if changes:
        logger.info(
            "admin_palette_moderation %s",
            json.dumps(
                {
                    "actor": actor,
                    "palette_id": palette.id,
                    "share_slug": palette.share_slug,
                    "changes": changes,
                    "ip": request.client.host if request.client else None,
                },
                sort_keys=True,
            ),
        )

    return _serialize_palettes(
        db, [palette], viewer_email=actor, viewer_is_admin=True
    )[0]


@router.post("/api/admin/palette-photos/{photo_id}/set-cover")
def admin_set_cover_photo(
    photo_id: int,
    request: Request,
    db: Session = Depends(get_db),
    tier: str = Depends(require_member),
):
    """Admin-only: marks an approved photo as the profile/cover photo and moves it to position 0."""
    _require_admin_tier(tier)
    photo = db.scalar(select(SharedPalettePhoto).where(SharedPalettePhoto.id == photo_id))
    if not photo:
        raise HTTPException(status_code=404, detail="Project photo not found")
    if photo.status != "approved":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only approved photos can be set as the cover photo.",
        )

    actor = _actor_identifier(request, tier)
    prev_cover_id = db.scalar(
        select(SharedPalettePhoto.id).where(
            SharedPalettePhoto.palette_id == photo.palette_id,
            SharedPalettePhoto.is_cover.is_(True),
            SharedPalettePhoto.id != photo.id,
        )
    )

    db.execute(
        update(SharedPalettePhoto)
        .where(SharedPalettePhoto.palette_id == photo.palette_id)
        .values(is_cover=False)
    )
    photo.is_cover = True

    siblings = db.scalars(
        select(SharedPalettePhoto)
        .where(
            SharedPalettePhoto.palette_id == photo.palette_id,
            SharedPalettePhoto.status == "approved",
            SharedPalettePhoto.id != photo.id,
        )
        .order_by(SharedPalettePhoto.position.asc(), SharedPalettePhoto.id.asc())
    ).all()
    photo.position = 0
    for idx, sib in enumerate(siblings, start=1):
        sib.position = idx

    db.add(
        PaletteModerationLog(
            palette_id=photo.palette_id,
            actor_email=actor,
            changes_json={"cover_photo_id": {"from": prev_cover_id, "to": photo.id}},
            reason="Set profile/cover photo",
        )
    )
    db.commit()
    db.refresh(photo)
    return {"photo": _serialize_photo(photo, can_delete=True)}


@router.patch("/api/admin/palettes/{palette_id}/photos/reorder")
def admin_reorder_palette_photos(
    palette_id: int,
    payload: ReorderPalettePhotosRequest,
    request: Request,
    db: Session = Depends(get_db),
    tier: str = Depends(require_member),
):
    """Admin-only: reorders approved photos on a palette and aligns is_cover with index 0."""
    _require_admin_tier(tier)
    actor = _actor_identifier(request, tier)

    approved = db.scalars(
        select(SharedPalettePhoto)
        .where(
            SharedPalettePhoto.palette_id == palette_id,
            SharedPalettePhoto.status == "approved",
        )
        .order_by(*PHOTO_ORDER_BY)
    ).all()
    if not approved:
        raise HTTPException(status_code=404, detail="No approved photos for palette")

    before_ids = [p.id for p in approved]
    by_id = {p.id: p for p in approved}
    unknown = [pid for pid in payload.photo_ids if pid not in by_id]
    if unknown:
        raise HTTPException(status_code=400, detail=f"Invalid photo IDs: {unknown}")

    seen: set[int] = set()
    ordered: list[SharedPalettePhoto] = []
    for pid in payload.photo_ids:
        if pid not in seen:
            seen.add(pid)
            ordered.append(by_id[pid])
    for p in approved:
        if p.id not in seen:
            ordered.append(p)

    for idx, p in enumerate(ordered):
        p.position = idx
        p.is_cover = idx == 0

    after_ids = [p.id for p in ordered]
    if after_ids != before_ids:
        db.add(
            PaletteModerationLog(
                palette_id=palette_id,
                actor_email=actor,
                changes_json={"photo_order": {"from": before_ids, "to": after_ids}},
                reason=(payload.reason or "").strip() or "Reordered palette photos",
            )
        )
    db.commit()
    return {"palette_id": palette_id, "photo_ids": after_ids, "cover_photo_id": after_ids[0]}


@router.get(
    "/api/admin/palettes/{palette_id}/audit-log",
    response_model=PaletteAuditLogResponse,
)
def admin_get_palette_audit_log(
    palette_id: int,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    tier: str = Depends(require_member),
):
    """Admin-only: returns moderation history for a shared palette."""
    _require_admin_tier(tier)

    palette = db.scalar(select(SharedPalette).where(SharedPalette.id == palette_id))
    if not palette:
        raise HTTPException(status_code=404, detail="Palette not found")

    rows = db.scalars(
        select(PaletteModerationLog)
        .where(PaletteModerationLog.palette_id == palette_id)
        .order_by(PaletteModerationLog.created_at.desc(), PaletteModerationLog.id.desc())
        .offset(offset)
        .limit(limit)
    ).all()

    entries = [
        ModerationLogEntry(
            id=row.id,
            palette_id=row.palette_id,
            actor_email=row.actor_email,
            changes=row.changes_json or {},
            reason=row.reason,
            created_at=row.created_at.isoformat() if row.created_at else None,
        )
        for row in rows
    ]

    return PaletteAuditLogResponse(
        palette_id=palette.id,
        share_slug=palette.share_slug,
        count=len(entries),
        entries=entries,
    )


def _load_palette_export_rows(db: Session, palette_id: int) -> tuple[SharedPalette, list[ExportSlot]]:
    palette = db.scalar(select(SharedPalette).where(SharedPalette.id == palette_id))
    if not palette:
        raise HTTPException(status_code=404, detail="Palette not found")

    rows = db.execute(
        select(SharedPaletteItem, YarnColorway, YarnLine, Brand.name)
        .join(YarnColorway, SharedPaletteItem.colorway_id == YarnColorway.id)
        .join(YarnLine, YarnColorway.yarn_line_id == YarnLine.id)
        .join(Brand, YarnLine.brand_id == Brand.id)
        .where(SharedPaletteItem.palette_id == palette_id)
        .order_by(SharedPaletteItem.position.asc(), SharedPaletteItem.id.asc())
    ).all()

    slots = [
        ExportSlot(
            position=item.position,
            role_label=item.role_label,
            colorway_id=cw.id,
            sku=cw.sku,
            brand=brand_name,
            product_name=line.product_name,
            brand_color_name=cw.brand_color_name,
            hex_color=cw.hex_color,
            weight_number=getattr(line, "weight_number", None),
            weight_name=getattr(line, "weight_name", None),
            is_hidden=bool(getattr(cw, "is_hidden", False)),
        )
        for item, cw, line, brand_name in rows
    ]
    return palette, slots


@router.get("/palettes", response_class=HTMLResponse)
def member_palettes_gallery_page(_: str = Depends(require_member)):
    """Member & Admin community palette gallery page."""
    return FileResponse("static/palettes.html")


@router.get("/palette/{share_slug}", response_class=HTMLResponse)
def shared_palette_viewer_page(
    share_slug: str,
    db: Session = Depends(get_db),
    tier: str = Depends(get_user_tier),
):
    """Renders the shareable palette viewer page for /palette/{share_slug}."""
    palette = db.scalar(
        select(SharedPalette).where(SharedPalette.share_slug == share_slug.strip())
    )
    if not palette or (bool(getattr(palette, "is_hidden", False)) and tier != "admin"):
        raise HTTPException(status_code=404, detail="Shared palette not found")

    html_path = Path("static/palette_share.html")
    if html_path.exists():
        return FileResponse(html_path)

    return HTMLResponse(
        f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Shared Palette — YarnAPI</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #f6f3ee; color: #22201e; margin: 0; padding: 24px; }}
    .wrap {{ max-width: 900px; margin: 0 auto; background: #fff; border: 1px solid #dfd8cd; border-radius: 12px; padding: 24px; box-shadow: 0 4px 18px rgba(34,32,30,0.06); }}
    .swatches {{ display: flex; height: 96px; border-radius: 8px; overflow: hidden; margin: 16px 0; border: 1px solid #dfd8cd; }}
    .swatch {{ flex: 1; display: flex; align-items: flex-end; justify-content: center; padding: 6px; color: #fff; font-weight: 700; font-size: 0.78rem; text-shadow: 0 1px 3px rgba(0,0,0,0.6); }}
    .btn {{ display: inline-block; padding: 8px 14px; border-radius: 8px; background: #3d5a4c; color: #fff; text-decoration: none; font-weight: 600; font-size: 0.9rem; margin-right: 8px; }}
    .btn-sec {{ background: #f0ebe3; color: #22201e; border: 1px solid #dfd8cd; }}
  </style>
</head>
<body>
  <div class="wrap" id="root">Loading palette <code>{share_slug}</code>...</div>
  <script>
    (async function() {{
      const root = document.getElementById("root");
      const res = await fetch("/api/palettes/share/" + encodeURIComponent({share_slug!r}));
      if (!res.ok) {{
        root.innerHTML = "<h2>Palette not found</h2><p>This shared palette link may be invalid or removed.</p><a class='btn' href='/'>Back to Yarn Studio</a>";
        return;
      }}
      const p = await res.json();
      const items = p.items || [];
      const ids = items.map(i => i.colorway_id).filter(Boolean);
      const compareHref = ids.length ? "/compare?ids=" + encodeURIComponent(ids.join(",")) : "/compare";
      const swatches = items.map(i => `<div class="swatch" style="background:${{i.hex_color || '#888'}}">${{i.hex_color || ''}}</div>`).join("");
      const list = items.map(i => `<li><strong>${{i.brand || ''}}</strong> — ${{i.brand_color_name || ''}} (${{i.hex_color || ''}})</li>`).join("");
      root.innerHTML = `
        <div style="margin-bottom:12px;">
          <a class="btn" href="${{compareHref}}">Compare These Colors</a>
          <a class="btn btn-sec" href="/">Back to Yarn Studio</a>
        </div>
        <h1 style="margin:8px 0 4px;">${{p.title || "Shared Palette"}}</h1>
        <div style="color:#666059;font-size:0.88rem;">Shared by ${{p.creator_display_name || "Member"}}</div>
        ${{p.description ? `<p>${{p.description}}</p>` : ""}}
        <div class="swatches">${{swatches}}</div>
        <ul>${{list}}</ul>
      `;
    }})();
  </script>
</body>
</html>"""
    )


@router.get("/api/palettes/tags")
def get_palette_tags():
    all_tags = list(dict.fromkeys([*PALETTE_VIBE_TAGS, *SINGULAR_COLOR_TAGS]))
    return {
        "groups": [
            {
                "key": "palette_vibes",
                "label": "Palette & Vibe Tags",
                "tags": PALETTE_VIBE_TAGS,
            },
            {
                "key": "color_tags",
                "label": "Color Tags",
                "tags": SINGULAR_COLOR_TAGS,
            },
        ],
        "palette_tags": PALETTE_VIBE_TAGS,
        "color_tags": SINGULAR_COLOR_TAGS,
        "curated": all_tags,
    }


def create_shared_palette_record(
    db: Session,
    payload: CreateSharedPaletteRequest,
    actor_email: str,
    is_admin: bool = False,
    allow_public_gallery: bool = True,
) -> dict:
    """Persists a shared palette and returns its serialized representation."""
    clean_actor = actor_email.strip().lower()
    if not clean_actor:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Verified member email required to create a shared palette.",
        )

    seed_curated_palette_tags(db)

    publish_public = bool(payload.is_public_gallery and allow_public_gallery)
    is_anonymous = bool(publish_public and payload.is_anonymous)
    slug = secrets.token_urlsafe(8)

    palette = SharedPalette(
        share_slug=slug,
        title=payload.title.strip(),
        description=(payload.description or "").strip() or None,
        creator_email=clean_actor,
        creator_display_name=None if is_anonymous else clean_actor.split("@")[0],
        is_public_gallery=publish_public,
        is_anonymous=is_anonymous,
    )
    db.add(palette)
    db.flush()

    for idx, item in enumerate(payload.items):
        db.add(
            SharedPaletteItem(
                palette_id=palette.id,
                colorway_id=item.colorway_id,
                position=idx,
                role_label=(item.role_label or "").strip() or None,
            )
        )

    if publish_public and payload.tags:
        curated_map = {
            t.name.lower(): t
            for t in db.scalars(
                select(PaletteTag).where(PaletteTag.is_curated.is_(True))
            ).all()
        }
        for raw_tag in payload.tags:
            clean_tag = raw_tag.strip().lower()
            tag_obj = curated_map.get(clean_tag)
            if tag_obj:
                db.add(
                    SharedPaletteTag(
                        palette_id=palette.id,
                        tag_id=tag_obj.id,
                        added_by_email=clean_actor,
                    )
                )

    db.commit()
    return _serialize_palettes(
        db,
        [palette],
        viewer_email=clean_actor,
        viewer_is_admin=is_admin,
    )[0]


@router.post("/api/palettes", status_code=status.HTTP_201_CREATED)
def create_shared_palette(
    payload: CreateSharedPaletteRequest,
    request: Request,
    db: Session = Depends(get_db),
    tier: str = Depends(require_member),
):
    """Creates a shareable palette link and optionally publishes it to the Member+Admin gallery."""
    actor = _actor_identifier(request, tier)
    return create_shared_palette_record(
        db=db,
        payload=payload,
        actor_email=actor,
        is_admin=(tier == "admin"),
        allow_public_gallery=True,
    )


@router.get("/api/palettes/share/{share_slug}")
def get_shared_palette_by_slug(
    share_slug: str,
    request: Request,
    db: Session = Depends(get_db),
    tier: str = Depends(get_user_tier),
):
    """Public share link endpoint accessible by Free, Member, and Admin tiers."""
    palette = db.scalar(
        select(SharedPalette).where(SharedPalette.share_slug == share_slug.strip())
    )
    if not palette or (bool(getattr(palette, "is_hidden", False)) and tier != "admin"):
        raise HTTPException(status_code=404, detail="Shared palette not found")

    viewer = _viewer_identifier(request, tier)
    return _serialize_palettes(
        db, [palette], viewer_email=viewer, viewer_is_admin=(tier == "admin")
    )[0]


@router.get("/api/palettes/gallery")
def list_gallery_palettes(
    request: Request,
    tag: list[str] | None = Query(default=None),
    q: str | None = Query(default=None),
    sort: Literal["newest", "popular"] = Query(default="newest"),
    pinned_only: bool = Query(default=False),
    db: Session = Depends(get_db),
    tier: str = Depends(require_member),
):
    """Lists gallery palettes for Members and Admins, filterable by tags, title, or user's pinned favorites."""
    viewer = _viewer_identifier(request, tier)
    is_admin = tier == "admin"
    stmt = select(SharedPalette).where(SharedPalette.is_public_gallery.is_(True))
    if not is_admin:
        stmt = stmt.where(SharedPalette.is_hidden.is_(False))

    if pinned_only:
        if not viewer:
            return {"count": 0, "palettes": []}
        pinned_subq = select(SharedPaletteReaction.palette_id).where(
            SharedPaletteReaction.member_email == viewer,
            SharedPaletteReaction.reaction_type == "crochet_hook",
        )
        stmt = stmt.where(SharedPalette.id.in_(pinned_subq))

    if q and q.strip():
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(SharedPalette.title.ilike(pattern))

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
        db, palettes, viewer_email=viewer, viewer_is_admin=is_admin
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

    return {"count": len(serialized), "palettes": serialized}


@router.get("/api/palettes/saved")
def get_saved_palettes(
    request: Request,
    response: FastAPIResponse,
    db: Session = Depends(get_db),
    tier: str = Depends(get_user_tier),
    x_handoff_token: str | None = Header(default=None, alias="X-Handoff-Token"),
    customer_id: str | None = Query(default=None),
    scope: Literal["all", "mine"] = Query(default="all"),
    pinned: bool = Query(default=False),
    target_hex: str | None = Query(default=None),
):
    """Returns palettes for scope='all' (public gallery + owned) or scope='mine', with ETag/304."""
    secret = (
        os.environ.get("PALETTE_HANDOFF_SECRET")
        or os.environ.get("HANDOFF_SECRET")
        or HANDOFF_SECRET
    )

    creator_email: str | None = None
    is_admin = tier == "admin"

    if x_handoff_token:
        if not secret:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Palette handoff is not configured.",
            )
        try:
            claims = verify_handoff_token(
                x_handoff_token,
                secret,
                expected_audience="yarn_api",
                expected_scope="palettes_read",
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=str(exc),
            ) from exc

        creator_email = (claims.get("email") or "").strip().lower()
        if not creator_email:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Handoff token missing email claim.",
            )
        sub = str(claims.get("sub") or "").strip().lower()
        if customer_id and sub and customer_id.strip().lower() != sub:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Customer mismatch.",
            )
        if claims.get("tier") == "admin":
            is_admin = True
    else:
        if tier not in {"member", "admin"}:
            raise HTTPException(status_code=403, detail="Member or Admin access required")
        creator_email = _current_email(request)
        if not creator_email and not is_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Verified member email required.",
            )

    stmt = select(SharedPalette).where(SharedPalette.is_hidden.is_(False))
    if scope == "mine":
        if not creator_email:
            return {"count": 0, "items": [], "pinned_filter_applied": False}
        stmt = stmt.where(func.lower(SharedPalette.creator_email) == creator_email)
    else:
        if creator_email:
            stmt = stmt.where(
                or_(
                    SharedPalette.is_public_gallery.is_(True),
                    func.lower(SharedPalette.creator_email) == creator_email,
                )
            )
        else:
            stmt = stmt.where(SharedPalette.is_public_gallery.is_(True))
    stmt = stmt.order_by(SharedPalette.created_at.desc(), SharedPalette.id.desc())

    palettes = db.scalars(stmt).all()
    serialized = _serialize_palettes(
        db,
        palettes,
        viewer_email=creator_email,
        viewer_is_admin=is_admin,
    )

    items_by_palette = {p["id"]: p.get("items", []) for p in serialized}
    etag = _compute_saved_etag(
        palettes,
        items_by_palette,
        {
            "scope": scope,
            "pinned": pinned,
            "target_hex": (target_hex or "").strip().lower(),
        },
    )

    if etag.removeprefix("W/").strip('"') in _parse_if_none_match(
        request.headers.get("if-none-match")
    ):
        return FastAPIResponse(status_code=status.HTTP_304_NOT_MODIFIED, headers={"ETag": etag})

    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "private, max-age=0, must-revalidate"
    return {
        "count": len(serialized),
        "items": serialized,
        "pinned_filter_applied": False,
    }


@router.get("/api/palettes/{palette_id}/export")
def export_palette(
    palette_id: int,
    format: Literal["json", "css", "csv"] = Query(default="json"),
    x_service_key: str | None = Header(default=None),
    db: Session = Depends(get_db),
    tier: str = Depends(get_user_tier),
):
    """Exports a palette as JSON, CSS variables, or CSV; supports service-key handoff reads."""
    is_service = _is_service_request(x_service_key)
    if not is_service and tier not in {"member", "admin"}:
        raise HTTPException(status_code=403, detail="Member or Admin access required")

    palette, slots = _load_palette_export_rows(db, palette_id)
    is_hidden = bool(getattr(palette, "is_hidden", False))
    if not is_service and tier != "admin":
        if is_hidden:
            raise HTTPException(status_code=404, detail="Palette not found")
        if not palette.is_public_gallery:
            raise HTTPException(status_code=403, detail="Palette is not public")

    tag_names = db.scalars(
        select(PaletteTag.name)
        .join(SharedPaletteTag, SharedPaletteTag.tag_id == PaletteTag.id)
        .where(SharedPaletteTag.palette_id == palette_id)
        .order_by(PaletteTag.name.asc())
    ).all()

    if format == "json":
        return PaletteExport(
            palette_id=palette.id,
            title=palette.title,
            description=palette.description,
            tags=list(tag_names),
            slots=slots,
        )

    if format == "css":
        lines = [f":root {{ /* {palette.title} */"]
        for s in slots:
            slug = (s.role_label or f"slot-{s.position}").lower().replace(" ", "-")
            lines.append(f"  --yarn-{slug}: {s.hex_color or '#cccccc'};")
        lines.append("}")
        return PlainTextResponse("\n".join(lines), media_type="text/css")

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["position", "role", "hex", "brand", "yarn_line", "color_name", "sku", "weight", "hidden"]
    )
    for s in slots:
        writer.writerow([
            s.position,
            s.role_label or "",
            s.hex_color or "",
            s.brand,
            s.product_name,
            s.brand_color_name,
            s.sku or "",
            s.weight_number or "",
            s.is_hidden,
        ])
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="palette-{palette_id}.csv"'},
    )


@router.post("/api/palettes/{palette_id}/handoff-url", response_model=HandoffUrlResponse)
def create_handoff_url(
    palette_id: int,
    db: Session = Depends(get_db),
    tier: str = Depends(require_member),
):
    """Mints a short-lived HMAC-signed handoff URL to import a palette into Pattern_Generator."""
    secret = (
        os.environ.get("PALETTE_HANDOFF_SECRET")
        or os.environ.get("HANDOFF_SECRET")
        or HANDOFF_SECRET
    )
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Palette handoff is not configured.",
        )

    palette = db.scalar(select(SharedPalette).where(SharedPalette.id == palette_id))
    if not palette:
        raise HTTPException(status_code=404, detail="Palette not found")

    if tier != "admin" and bool(getattr(palette, "is_hidden", False)):
        raise HTTPException(status_code=404, detail="Palette not found")

    ttl = 300
    token = sign_handoff_token(
        payload={
            "source": "yarnapi",
            "palette_id": palette.id,
            "nonce": secrets.token_urlsafe(12),
            "tier": tier,
        },
        secret=secret,
        ttl_seconds=ttl,
        audience="pattern_generator",
        scope="palette_import",
    )
    return HandoffUrlResponse(
        import_url=f"{PATTERN_GEN_BASE_URL}/palettes/import?token={token}",
        expires_in=ttl,
    )


@router.post("/api/palettes/{palette_id}/react")
def toggle_palette_reaction(
    palette_id: int,
    payload: ToggleReactionRequest,
    request: Request,
    db: Session = Depends(get_db),
    tier: str = Depends(require_member),
):
    """Toggles a ❤️ like (vote) or 📌 pin (favorite) reaction for a Member or Admin."""
    actor = _actor_identifier(request, tier)
    palette = db.scalar(
        select(SharedPalette).where(
            SharedPalette.id == palette_id,
            SharedPalette.is_public_gallery.is_(True),
        )
    )
    if not palette:
        raise HTTPException(status_code=404, detail="Gallery palette not found")

    existing = db.scalar(
        select(SharedPaletteReaction).where(
            SharedPaletteReaction.palette_id == palette_id,
            SharedPaletteReaction.member_email == actor,
            SharedPaletteReaction.reaction_type == payload.reaction_type,
        )
    )
    if existing:
        db.delete(existing)
    else:
        db.add(
            SharedPaletteReaction(
                palette_id=palette_id,
                member_email=actor,
                reaction_type=payload.reaction_type,
            )
        )

    db.commit()
    return _serialize_palettes(
        db, [palette], viewer_email=actor, viewer_is_admin=(tier == "admin")
    )[0]


@router.post("/api/palettes/{palette_id}/tags")
def add_community_tags_to_palette(
    palette_id: int,
    payload: AddPaletteTagsRequest,
    request: Request,
    db: Session = Depends(get_db),
    tier: str = Depends(require_member),
):
    """Allows Members and Admins to add custom tags to a gallery palette."""
    actor = _actor_identifier(request, tier)
    palette = db.scalar(
        select(SharedPalette).where(
            SharedPalette.id == palette_id,
            SharedPalette.is_public_gallery.is_(True),
        )
    )
    if not palette:
        raise HTTPException(status_code=404, detail="Gallery palette not found")

    tags = _get_or_create_tags(db, payload.tags, created_by_email=actor)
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
                    added_by_email=actor,
                )
            )
            existing_tag_ids.add(tag.id)

    db.commit()
    return _serialize_palettes(
        db, [palette], viewer_email=actor, viewer_is_admin=(tier == "admin")
    )[0]


@router.get("/api/palettes/{palette_id}/photos")
def list_palette_photos(
    palette_id: int,
    request: Request,
    include_pending: bool = Query(default=False),
    db: Session = Depends(get_db),
    tier: str = Depends(get_user_tier),
):
    """Returns approved project photos for a palette, plus pending ones for admins and own non-approved photos."""
    palette = db.scalar(select(SharedPalette).where(SharedPalette.id == palette_id))
    if not palette:
        raise HTTPException(status_code=404, detail="Palette not found")

    is_admin = tier == "admin"
    viewer_email = _current_email(request)
    stmt = select(SharedPalettePhoto).where(SharedPalettePhoto.palette_id == palette_id)
    if not (is_admin and include_pending):
        stmt = stmt.where(SharedPalettePhoto.status == "approved")

    stmt = stmt.order_by(*PHOTO_ORDER_BY)
    photos = db.scalars(stmt).all()

    my_photos = []
    if viewer_email:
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
                    is_admin
                    or (
                        viewer_email
                        and (p.submitted_by_email or "").strip().lower() == viewer_email
                    )
                ),
            )
            for p in photos
        ],
        "my_photos": my_photos,
    }


@router.post("/api/palettes/{palette_id}/photos", status_code=status.HTTP_201_CREATED)
async def upload_palette_photo(
    palette_id: int,
    request: Request,
    file: UploadFile = File(...),
    caption: str | None = Form(default=None),
    db: Session = Depends(get_db),
    tier: str = Depends(require_member),
):
    """Uploads a project photo for a palette. Member uploads start pending; admin uploads are approved."""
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

    actor = _actor_identifier(request, tier)
    is_admin = tier == "admin"
    now = datetime.now(timezone.utc)
    clean_caption = (caption or "").strip()[:280] or None

    if _r2_enabled():
        prefix = "approved" if is_admin else "pending"
        object_key = f"{prefix}/palette_photos/{uuid4().hex}{ext}"
        image_url = _upload_photo_to_r2(
            key=object_key,
            content=content,
            content_type=content_type,
        )
    else:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="R2 storage is not configured.",
        )

    next_pos = 0
    make_cover = False
    if is_admin:
        existing_approved_ids = db.scalars(
            select(SharedPalettePhoto.id).where(
                SharedPalettePhoto.palette_id == palette_id,
                SharedPalettePhoto.status == "approved",
            )
        ).all()
        max_pos = db.scalar(
            select(func.max(SharedPalettePhoto.position)).where(
                SharedPalettePhoto.palette_id == palette_id,
                SharedPalettePhoto.status == "approved",
            )
        )
        next_pos = 0 if max_pos is None else int(max_pos) + 1
        has_cover = db.scalar(
            select(SharedPalettePhoto.id).where(
                SharedPalettePhoto.palette_id == palette_id,
                SharedPalettePhoto.status == "approved",
                SharedPalettePhoto.is_cover.is_(True),
            )
        )
        make_cover = not existing_approved_ids or has_cover is None

    photo = SharedPalettePhoto(
        palette_id=palette_id,
        image_url=image_url,
        caption=clean_caption,
        status="approved" if is_admin else "pending",
        position=next_pos,
        is_cover=make_cover,
        submitted_by_email=actor,
        submitted_by_display_name=actor.split("@")[0],
        reviewed_by_email=actor if is_admin else None,
        reviewed_at=now if is_admin else None,
    )
    db.add(photo)
    db.commit()
    db.refresh(photo)

    return {
        "photo": _serialize_photo(photo, can_delete=True),
        "requires_approval": not is_admin,
    }


@router.post("/api/palette-photos/{photo_id}/approve")
def approve_palette_photo(
    photo_id: int,
    request: Request,
    db: Session = Depends(get_db),
    tier: str = Depends(require_member),
):
    """Admin-only: approves a pending member project photo so it appears in the gallery."""
    _require_admin_tier(tier)
    photo = db.scalar(select(SharedPalettePhoto).where(SharedPalettePhoto.id == photo_id))
    if not photo:
        raise HTTPException(status_code=404, detail="Project photo not found")

    actor = _actor_identifier(request, tier)
    photo.image_url = _promote_r2_photo_if_pending(photo.image_url) or photo.image_url
    photo.status = "approved"
    photo.reviewed_by_email = actor
    photo.reviewed_at = datetime.now(timezone.utc)

    max_pos = db.scalar(
        select(func.max(SharedPalettePhoto.position)).where(
            SharedPalettePhoto.palette_id == photo.palette_id,
            SharedPalettePhoto.status == "approved",
            SharedPalettePhoto.id != photo.id,
        )
    )
    photo.position = 0 if max_pos is None else int(max_pos) + 1
    _promote_next_cover_if_needed(db, photo.palette_id)

    db.commit()
    db.refresh(photo)
    return {"photo": _serialize_photo(photo, can_delete=True)}


@router.post("/api/palette-photos/{photo_id}/reject")
def reject_palette_photo(
    photo_id: int,
    request: Request,
    db: Session = Depends(get_db),
    tier: str = Depends(require_member),
):
    """Admin-only: rejects a pending member project photo."""
    _require_admin_tier(tier)
    photo = db.scalar(select(SharedPalettePhoto).where(SharedPalettePhoto.id == photo_id))
    if not photo:
        raise HTTPException(status_code=404, detail="Project photo not found")

    actor = _actor_identifier(request, tier)
    photo.status = "rejected"
    photo.is_cover = False
    photo.reviewed_by_email = actor
    photo.reviewed_at = datetime.now(timezone.utc)
    _promote_next_cover_if_needed(db, photo.palette_id)
    db.commit()
    db.refresh(photo)
    return {"photo": _serialize_photo(photo, can_delete=True)}


@router.delete("/api/palette-photos/{photo_id}", status_code=status.HTTP_200_OK)
def delete_palette_photo(
    photo_id: int,
    request: Request,
    db: Session = Depends(get_db),
    tier: str = Depends(require_member),
):
    """Allows a member to delete their own photo, or an admin to delete any photo."""
    photo = db.scalar(select(SharedPalettePhoto).where(SharedPalettePhoto.id == photo_id))
    if not photo:
        raise HTTPException(status_code=404, detail="Project photo not found")

    viewer_email = _current_email(request)
    if not _compute_can_delete(
        photo,
        viewer_email=viewer_email,
        viewer_is_admin=(tier == "admin"),
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only delete project photos that you uploaded.",
        )

    palette_id = photo.palette_id
    _delete_uploaded_photo_file(photo.image_url)
    db.delete(photo)
    db.flush()
    _promote_next_cover_if_needed(db, palette_id)
    db.commit()
    return {"deleted": True, "id": photo_id}
