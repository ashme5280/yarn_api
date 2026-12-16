import hmac
import math
import os
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from import_yarns import Brand, ColorTag, YarnColorwayTag, YarnLine, hex_to_lab

load_dotenv(Path(__file__).resolve().parent / ".env", override=False)

ADMIN_PASSCODE = os.environ.get("ADMIN_PASSCODE", "")
SESSION_SECRET = os.environ.get("SESSION_SECRET", "dev-secret-change-me")
DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///./yarns.db")
MEMBER_REQUIRED_TAG = "the-knotty-club"

UserTier = Literal["free", "member", "admin"]

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, connect_args=connect_args)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def is_admin_request(
    request: Request,
    x_admin_token: str | None = None,
) -> bool:
    if request.session.get("is_admin") is True:
        return True
    expected_token = getattr(request.app.state, "admin_token", None)
    if expected_token and x_admin_token and hmac.compare_digest(x_admin_token, expected_token):
        return True
    return False


def has_knotty_club_membership(request: Request) -> bool:
    """Checks session flags/tag lists populated by Shopify Customer Account OAuth."""
    if request.session.get("is_knotty_club_member") is True:
        return True

    for key in ("member_tags", "customer_tags", "tags"):
        raw_tags = request.session.get(key)
        if isinstance(raw_tags, str):
            tags = {t.strip().lower() for t in raw_tags.split(",") if t.strip()}
        elif isinstance(raw_tags, (list, tuple, set)):
            tags = {str(t).strip().lower() for t in raw_tags if str(t).strip()}
        else:
            tags = set()

        if MEMBER_REQUIRED_TAG in tags:
            return True

    return False


def is_member_request(
    request: Request,
    x_admin_token: str | None = None,
) -> bool:
    """Admin is a superset of Member; otherwise requires the-knotty-club tag."""
    return is_admin_request(request, x_admin_token) or has_knotty_club_membership(request)


def get_user_tier(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> UserTier:
    if is_admin_request(request, x_admin_token):
        return "admin"
    if has_knotty_club_membership(request):
        return "member"
    return "free"


def require_member(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> UserTier:
    tier = get_user_tier(request, x_admin_token)
    if tier in ("member", "admin"):
        return tier
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Active 'the-knotty-club' membership required for AI palette features.",
    )


def require_admin(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> bool:
    if is_admin_request(request, x_admin_token):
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


PreviewTier = Literal["free", "member"]


def is_actual_admin_request(
    request: Request,
    x_admin_token: str | None = None,
) -> bool:
    """Checks real admin credentials regardless of any active 'View as' preview mode."""
    if request.session.get("is_admin") is True:
        return True
    expected_token = getattr(request.app.state, "admin_token", None)
    if expected_token and x_admin_token and hmac.compare_digest(x_admin_token, expected_token):
        return True
    return False


is_admin_request = is_actual_admin_request


def has_knotty_club_membership(request: Request) -> bool:
    """Checks session flags/tag lists populated by Shopify Customer Account OAuth or tag check."""
    if request.session.get("is_knotty_club_member") is True:
        return True

    for key in ("member_tags", "customer_tags", "tags"):
        raw_tags = request.session.get(key)
        if isinstance(raw_tags, str):
            tags = {t.strip().lower() for t in raw_tags.split(",") if t.strip()}
        elif isinstance(raw_tags, (list, tuple, set)):
            tags = {str(t).strip().lower() for t in raw_tags if str(t).strip()}
        else:
            tags = set()

        if MEMBER_REQUIRED_TAG in tags:
            return True

    return False


def get_user_tier(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> UserTier:
    if is_actual_admin_request(request, x_admin_token):
        preview = request.session.get("admin_view_as")
        if preview in ("free", "member"):
            return preview
        return "admin"
    if has_knotty_club_membership(request):
        return "member"
    return "free"


def is_member_request(
    request: Request,
    x_admin_token: str | None = None,
) -> bool:
    """True when effective tier is member or admin."""
    return get_user_tier(request, x_admin_token) in ("member", "admin")


def require_member(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> UserTier:
    tier = get_user_tier(request, x_admin_token)
    if tier in ("member", "admin"):
        return tier
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Active 'the-knotty-club' membership required for AI palette features.",
    )


def require_admin(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> bool:
    if is_actual_admin_request(request, x_admin_token):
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


def ciede2000(
    l1: float | None,
    a1: float | None,
    b1: float | None,
    l2: float | None,
    a2: float | None,
    b2: float | None,
    kl: float = 1.0,
    kc: float = 1.0,
    kh: float = 1.0,
) -> float | None:
    """Compute CIEDE2000 (ΔE*00) perceptual color difference between two L*a*b* colors."""
    if None in (l1, a1, b1, l2, a2, b2):
        return None

    c1 = math.hypot(a1, b1)
    c2 = math.hypot(a2, b2)
    c_bar = 0.5 * (c1 + c2)
    c_bar_7 = c_bar ** 7
    pow_25_7 = 25.0 ** 7
    g = 0.5 * (1.0 - math.sqrt(c_bar_7 / (c_bar_7 + pow_25_7)))

    a1_prime = (1.0 + g) * a1
    a2_prime = (1.0 + g) * a2

    c1_prime = math.hypot(a1_prime, b1)
    c2_prime = math.hypot(a2_prime, b2)

    def _hue_angle_deg(b_val: float, a_prime_val: float) -> float:
        if abs(b_val) < 1e-12 and abs(a_prime_val) < 1e-12:
            return 0.0
        angle = math.degrees(math.atan2(b_val, a_prime_val))
        return angle if angle >= 0.0 else angle + 360.0

    h1_prime = _hue_angle_deg(b1, a1_prime)
    h2_prime = _hue_angle_deg(b2, a2_prime)

    delta_l_prime = l2 - l1
    delta_c_prime = c2_prime - c1_prime

    c_prod = c1_prime * c2_prime
    if abs(c_prod) < 1e-12:
        delta_h_prime = 0.0
    else:
        dh = h2_prime - h1_prime
        if abs(dh) <= 180.0:
            delta_h_prime = dh
        elif dh > 180.0:
            delta_h_prime = dh - 360.0
        else:
            delta_h_prime = dh + 360.0

    delta_big_h_prime = (
        2.0 * math.sqrt(max(0.0, c_prod)) * math.sin(math.radians(0.5 * delta_h_prime))
    )

    l_bar_prime = 0.5 * (l1 + l2)
    c_bar_prime = 0.5 * (c1_prime + c2_prime)

    if abs(c_prod) < 1e-12:
        h_bar_prime = h1_prime + h2_prime
    else:
        if abs(h1_prime - h2_prime) <= 180.0:
            h_bar_prime = 0.5 * (h1_prime + h2_prime)
        elif (h1_prime + h2_prime) < 360.0:
            h_bar_prime = 0.5 * (h1_prime + h2_prime + 360.0)
        else:
            h_bar_prime = 0.5 * (h1_prime + h2_prime - 360.0)

    t = (
        1.0
        - 0.17 * math.cos(math.radians(h_bar_prime - 30.0))
        + 0.24 * math.cos(math.radians(2.0 * h_bar_prime))
        + 0.32 * math.cos(math.radians(3.0 * h_bar_prime + 6.0))
        - 0.20 * math.cos(math.radians(4.0 * h_bar_prime - 63.0))
    )

    delta_theta = 30.0 * math.exp(-(((h_bar_prime - 275.0) / 25.0) ** 2))
    c_bar_prime_7 = c_bar_prime ** 7
    r_c = 2.0 * math.sqrt(c_bar_prime_7 / (c_bar_prime_7 + pow_25_7))

    l_diff_sq = (l_bar_prime - 50.0) ** 2
    s_l = 1.0 + (0.015 * l_diff_sq) / math.sqrt(20.0 + l_diff_sq)
    s_c = 1.0 + 0.045 * c_bar_prime
    s_h = 1.0 + 0.015 * c_bar_prime * t

    r_t = -math.sin(math.radians(2.0 * delta_theta)) * r_c

    term_l = delta_l_prime / (kl * s_l)
    term_c = delta_c_prime / (kc * s_c)
    term_h = delta_big_h_prime / (kh * s_h)

    de00 = math.sqrt(
        term_l ** 2 + term_c ** 2 + term_h ** 2 + r_t * term_c * term_h
    )
    return round(de00, 2)


# Keep alias so existing callers importing delta_e_76 automatically use CIEDE2000
delta_e_76 = ciede2000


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
