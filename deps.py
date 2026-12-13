import hmac
import math
import os
from pathlib import Path

from dotenv import load_dotenv
from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from import_yarns import Brand, ColorTag, YarnColorwayTag, YarnLine, hex_to_lab

load_dotenv(Path(__file__).resolve().parent / ".env", override=False)

ADMIN_PASSCODE = os.environ.get("ADMIN_PASSCODE", "")
SESSION_SECRET = os.environ.get("SESSION_SECRET", "dev-secret-change-me")
DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///./yarns.db")

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, connect_args=connect_args)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def require_admin(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> bool:
    if request.session.get("is_admin") is True:
        return True
    expected_token = getattr(request.app.state, "admin_token", None)
    if expected_token and x_admin_token and hmac.compare_digest(x_admin_token, expected_token):
        return True
    if not ADMIN_PASSCODE:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Admin passcode is not configured",
        )
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Admin authentication required",
    )


def delta_e_76(
    l1: float | None,
    a1: float | None,
    b1: float | None,
    l2: float | None,
    a2: float | None,
    b2: float | None,
) -> float | None:
    if None in (l1, a1, b1, l2, a2, b2):
        return None
    return round(math.sqrt((l1 - l2) ** 2 + (a1 - a2) ** 2 + (b1 - b2) ** 2), 2)


def normalize_tags(raw_tags: list[str]) -> list[str]:
    return sorted({t.strip().lower() for t in raw_tags if t and t.strip()})


def sync_colorway_tags(db: Session, colorway_id: int, desired_tags: list[str]) -> list[str]:
    normalized = normalize_tags(desired_tags)
    existing_tags = {t.name.lower(): t for t in db.scalars(select(ColorTag)).all()}

    target_tag_ids: set[int] = set()
    for name in normalized:
        tag_obj = existing_tags.get(name)
        if not tag_obj:
            tag_obj = ColorTag(name=name)
            db.add(tag_obj)
            db.flush()
            existing_tags[name] = tag_obj
        target_tag_ids.add(tag_obj.id)

    current_links = db.scalars(
        select(YarnColorwayTag).where(YarnColorwayTag.colorway_id == colorway_id)
    ).all()
    for link in current_links:
        if link.tag_id not in target_tag_ids:
            db.delete(link)

    existing_link_tag_ids = {link.tag_id for link in current_links}
    for tag_id in target_tag_ids - existing_link_tag_ids:
        db.add(YarnColorwayTag(colorway_id=colorway_id, tag_id=tag_id))

    return normalized


def parse_and_normalize_hex(raw_hex: str) -> tuple[str, float, float, float]:
    cleaned = raw_hex.strip().lstrip("#").upper()
    lab_l, lab_a, lab_b = hex_to_lab(cleaned)
    if lab_l is None or lab_a is None or lab_b is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid hex color. Provide a 6-digit hex value like '#36393F'.",
        )
    return f"#{cleaned}", lab_l, lab_a, lab_b


def get_or_create_brand_and_line(
    db: Session, brand_name: str, product_name: str
) -> tuple[Brand, YarnLine]:
    clean_brand = brand_name.strip()
    clean_line = product_name.strip()

    brand_obj = db.scalar(select(Brand).where(func.lower(Brand.name) == clean_brand.lower()))
    if not brand_obj:
        brand_obj = Brand(name=clean_brand)
        db.add(brand_obj)
        db.flush()

    line_obj = db.scalar(
        select(YarnLine).where(
            YarnLine.brand_id == brand_obj.id,
            func.lower(YarnLine.product_name) == clean_line.lower(),
        )
    )
    if not line_obj:
        line_obj = YarnLine(brand_id=brand_obj.id, product_name=clean_line)
        db.add(line_obj)
        db.flush()

    return brand_obj, line_obj
