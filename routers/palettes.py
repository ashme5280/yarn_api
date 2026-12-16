import secrets
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from deps import get_db, get_user_tier, require_member
from import_yarns import (
    Brand,
    YarnColorway,
    YarnLine,
)
from models.palettes import (
    PaletteTag,
    SharedPalette,
    SharedPaletteItem,
    SharedPaletteReaction,
    SharedPaletteTag,
)
from palette_and_color_tags import PALETTE_VIBE_TAGS, SINGULAR_COLOR_TAGS

router = APIRouter()

ALLOWED_REACTIONS = {"heart", "crochet_hook"}

CURATED_PALETTE_TAGS = list(dict.fromkeys([*PALETTE_VIBE_TAGS, *SINGULAR_COLOR_TAGS]))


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


def _actor_identifier(request: Request, tier: str) -> str:
    email = (request.session.get("member_email") or "").strip().lower()
    if email:
        return email
    if tier == "admin":
        return "admin@yarnapi"
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Verified member email required to interact with gallery palettes.",
    )


class PaletteSlotInput(BaseModel):
    colorway_id: int
    role_label: str | None = None


class CreateSharedPaletteRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=140)
    description: str | None = Field(default=None, max_length=1000)
    items: list[PaletteSlotInput] = Field(..., min_length=1, max_length=12)
    is_public_gallery: bool = False
    tags: list[str] = Field(default_factory=list)


class ToggleReactionRequest(BaseModel):
    reaction_type: Literal["heart", "crochet_hook"]


class AddPaletteTagsRequest(BaseModel):
    tags: list[str] = Field(..., min_length=1, max_length=10)


def _serialize_palettes(
    db: Session,
    palettes: list[SharedPalette],
    viewer_email: str | None = None,
) -> list[dict]:
    if not palettes:
        return []

    palette_ids = [p.id for p in palettes]

    # Load colorway items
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

    # Load tags
    tag_rows = db.execute(
        select(SharedPaletteTag.palette_id, PaletteTag.name, PaletteTag.is_curated)
        .join(PaletteTag, SharedPaletteTag.tag_id == PaletteTag.id)
        .where(SharedPaletteTag.palette_id.in_(palette_ids))
        .order_by(PaletteTag.name.asc())
    ).all()

    tags_by_palette: dict[int, list[dict]] = {pid: [] for pid in palette_ids}
    for pid, tname, is_curated in tag_rows:
        tags_by_palette[pid].append({"name": tname, "is_curated": is_curated})

    # Load reactions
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

    result = []
    for p in palettes:
        result.append(
            {
                "id": p.id,
                "share_slug": p.share_slug,
                "share_url": f"/palette/{p.share_slug}",
                "title": p.title,
                "description": p.description,
                "creator_display_name": p.creator_display_name or "Knotty Club Member",
                "is_public_gallery": p.is_public_gallery,
                "created_at": p.created_at.isoformat() if p.created_at else None,
                "items": items_by_palette[p.id],
                "tags": tags_by_palette[p.id],
                "reactions": counts_by_palette[p.id],
                "viewer_reactions": viewer_reactions[p.id],
            }
        )
    return result


@router.get("/palettes", response_class=HTMLResponse)
def member_palettes_gallery_page(_: str = Depends(require_member)):
    """Member & Admin community palette gallery page."""
    return FileResponse("static/palettes.html")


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


@router.post("/api/palettes", status_code=status.HTTP_201_CREATED)
def create_shared_palette(
    payload: CreateSharedPaletteRequest,
    request: Request,
    db: Session = Depends(get_db),
    tier: str = Depends(require_member),
):
    """Creates a shareable palette link and optionally publishes it to the Member+Admin gallery."""
    seed_curated_palette_tags(db)
    actor = _actor_identifier(request, tier)

    slug = secrets.token_urlsafe(8)
    palette = SharedPalette(
        share_slug=slug,
        title=payload.title.strip(),
        description=(payload.description or "").strip() or None,
        creator_email=actor,
        creator_display_name=actor.split("@")[0],
        is_public_gallery=payload.is_public_gallery,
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

    # When publishing to gallery, restrict initial creator tags to the curated list
    if payload.is_public_gallery and payload.tags:
        curated_map = {
            t.name.lower(): t
            for t in db.scalars(select(PaletteTag).where(PaletteTag.is_curated.is_(True))).all()
        }
        for raw_tag in payload.tags:
            clean_tag = raw_tag.strip().lower()
            tag_obj = curated_map.get(clean_tag)
            if tag_obj:
                db.add(
                    SharedPaletteTag(
                        palette_id=palette.id,
                        tag_id=tag_obj.id,
                        added_by_email=actor,
                    )
                )

    db.commit()
    return _serialize_palettes(db, [palette], viewer_email=actor)[0]


@router.get("/api/palettes/share/{share_slug}")
def get_shared_palette_by_slug(
    share_slug: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Public share link endpoint accessible by Free, Member, and Admin tiers."""
    palette = db.scalar(
        select(SharedPalette).where(SharedPalette.share_slug == share_slug.strip())
    )
    if not palette:
        raise HTTPException(status_code=404, detail="Shared palette not found")

    viewer = (request.session.get("member_email") or "").strip().lower() or None
    return _serialize_palettes(db, [palette], viewer_email=viewer)[0]


@router.get("/api/palettes/gallery")
def list_gallery_palettes(
    request: Request,
    tag: list[str] | None = Query(default=None),
    q: str | None = Query(default=None),
    sort: Literal["newest", "popular"] = Query(default="newest"),
    db: Session = Depends(get_db),
    tier: str = Depends(require_member),
):
    """Lists gallery palettes for Members and Admins, filterable by one or more tags."""
    stmt = select(SharedPalette).where(SharedPalette.is_public_gallery.is_(True))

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

    viewer = (request.session.get("member_email") or "").strip().lower() or (
        "admin@yarnapi" if tier == "admin" else None
    )
    serialized = _serialize_palettes(db, palettes, viewer_email=viewer)

    if sort == "popular":
        serialized.sort(
            key=lambda p: (
                p["reactions"]["heart"] + p["reactions"]["crochet_hook"],
                p["id"],
            ),
            reverse=True,
        )

    return {"count": len(serialized), "palettes": serialized}


@router.post("/api/palettes/{palette_id}/react")
def toggle_palette_reaction(
    palette_id: int,
    payload: ToggleReactionRequest,
    request: Request,
    db: Session = Depends(get_db),
    tier: str = Depends(require_member),
):
    """Toggles a ❤️ (heart) or 🪝 (crochet_hook) reaction for a Member or Admin."""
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
    return _serialize_palettes(db, [palette], viewer_email=actor)[0]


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

    for raw_tag in payload.tags:
        clean_tag = raw_tag.strip().lower()
        if not clean_tag or len(clean_tag) > 60:
            continue

        tag_obj = db.scalar(
            select(PaletteTag).where(func.lower(PaletteTag.name) == clean_tag)
        )
        if not tag_obj:
            tag_obj = PaletteTag(name=clean_tag, is_curated=False)
            db.add(tag_obj)
            db.flush()

        already_linked = db.scalar(
            select(SharedPaletteTag).where(
                SharedPaletteTag.palette_id == palette_id,
                SharedPaletteTag.tag_id == tag_obj.id,
            )
        )
        if not already_linked:
            db.add(
                SharedPaletteTag(
                    palette_id=palette_id,
                    tag_id=tag_obj.id,
                    added_by_email=actor,
                )
            )

    db.commit()
    return _serialize_palettes(db, [palette], viewer_email=actor)[0]
