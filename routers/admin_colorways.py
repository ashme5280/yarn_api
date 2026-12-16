import csv
import hmac
import io
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Header, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from deps import (
    ADMIN_PASSCODE,
    get_db,
    get_or_create_brand_and_line,
    parse_and_normalize_hex,
    require_admin,
    sync_colorway_tags,
)
from import_yarns import Brand, ColorFamily, ColorTag, YarnColorway, YarnColorwayTag, YarnLine
from schemas import AdminColorwayVisibility

router = APIRouter(tags=["admin-colorways"])

ADMIN_HTML_PATH = Path(__file__).resolve().parent.parent / "static/admin_colorways.html"


class AdminLoginRequest(BaseModel):
    passcode: str


class ColorwayAdminCreate(BaseModel):
    brand: str = Field(..., min_length=1)
    product_name: str = Field(..., min_length=1)
    brand_color_name: str = Field(..., min_length=1)
    brand_color_code: str | None = None
    sku: str | None = None
    upc: str | None = None
    brand_color_desc: str | None = None
    color_family: str | None = None
    hex_color: str = Field(..., min_length=6, max_length=7)
    is_hidden: bool = False
    tags: list[str] = Field(default_factory=list)


class ColorwayAdminUpdate(BaseModel):
    brand_color_name: str | None = Field(default=None, min_length=1)
    brand_color_code: str | None = None
    brand_color_desc: str | None = None
    sku: str | None = None
    upc: str | None = None
    color_family: str | None = None
    hex_color: str | None = Field(default=None, min_length=6, max_length=7)
    is_hidden: bool | None = None
    tags: list[str] | None = None


def _resolve_color_family(db: Session, raw_name: str | None) -> ColorFamily | None:
    if raw_name is None:
        return None
    cleaned = raw_name.strip()
    if not cleaned:
        return None
    cf = db.scalar(
        select(ColorFamily).where(func.lower(ColorFamily.name) == cleaned.lower())
    )
    if not cf:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid color family '{cleaned}'.",
        )
    return cf


def _normalize_sku(raw_sku: str | None) -> str:
    cleaned = (raw_sku or "").strip()
    return cleaned if cleaned else f"MANUAL-{uuid.uuid4().hex[:10].upper()}"


def _parse_csv_bool(raw_val: str | None, default: bool = False) -> bool:
    if raw_val is None or not str(raw_val).strip():
        return default
    return str(raw_val).strip().upper() in {"TRUE", "1", "YES", "Y"}


@router.get("/admin/colorways", response_class=HTMLResponse)
def admin_colorways_page():
    return FileResponse(ADMIN_HTML_PATH)


@router.post("/api/admin/login")
def admin_login(payload: AdminLoginRequest, request: Request):
    if not ADMIN_PASSCODE:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Admin passcode is not configured",
        )
    if not hmac.compare_digest(payload.passcode, ADMIN_PASSCODE):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin passcode",
        )
    request.session["is_admin"] = True
    return {"is_admin": True}


@router.post("/api/admin/logout")
def admin_logout(request: Request):
    request.session.clear()
    return {"is_admin": False}


@router.get("/api/admin/session")
def admin_session_status(
    request: Request,
    x_admin_token: str | None = Header(default=None),
):
    expected_token = getattr(request.app.state, "admin_token", None)
    is_admin = bool(
        request.session.get("is_admin") is True
        or (expected_token and x_admin_token and hmac.compare_digest(x_admin_token, expected_token))
    )
    return {"is_admin": is_admin}


@router.get("/api/admin/colorways")
def list_admin_colorways(
    q: str | None = None,
    include_hidden: bool = True,
    limit: int = 100,
    offset: int = 0,
    db: Session = Depends(get_db),
    _: bool = Depends(require_admin),
):
    base_stmt = (
        select(YarnColorway, YarnLine.product_name, Brand.name, ColorFamily.name)
        .join(YarnLine, YarnColorway.yarn_line_id == YarnLine.id)
        .join(Brand, YarnLine.brand_id == Brand.id)
        .outerjoin(ColorFamily, YarnColorway.color_family_id == ColorFamily.id)
    )
    if not include_hidden:
        base_stmt = base_stmt.where(YarnColorway.is_hidden.is_(False))

    if q and q.strip():
        pattern = f"%{q.strip()}%"
        base_stmt = base_stmt.where(
            or_(
                Brand.name.ilike(pattern),
                YarnLine.product_name.ilike(pattern),
                ColorFamily.name.ilike(pattern),
                YarnColorway.brand_color_name.ilike(pattern),
                YarnColorway.brand_color_code.ilike(pattern),
                YarnColorway.hex_color.ilike(pattern),
                YarnColorway.sku.ilike(pattern),
            )
        )

    subq = base_stmt.subquery()
    total = db.scalar(select(func.count()).select_from(subq)) or 0
    rows = db.execute(
        base_stmt.order_by(YarnColorway.id.asc()).offset(offset).limit(limit)
    ).all()

    return {
        "total": total,
        "count": len(rows),
        "colorways": [
            {
                "id": cw.id,
                "sku": cw.sku,
                "upc": cw.upc,
                "brand": brand_name,
                "product_name": product_name,
                "color_family": color_family_name,
                "brand_color_name": cw.brand_color_name,
                "brand_color_code": cw.brand_color_code,
                "brand_color_desc": cw.brand_color_desc,
                "hex_color": cw.hex_color,
                "is_hidden": cw.is_hidden,
            }
            for cw, product_name, brand_name, color_family_name in rows
        ],
    }


@router.post("/api/admin/colorways", status_code=status.HTTP_201_CREATED)
def create_colorway_admin_profile(
    payload: ColorwayAdminCreate,
    db: Session = Depends(get_db),
    _: bool = Depends(require_admin),
):
    norm_hex, lab_l, lab_a, lab_b = parse_and_normalize_hex(payload.hex_color)
    brand_obj, line_obj = get_or_create_brand_and_line(
        db, payload.brand, payload.product_name
    )
    cf_obj = _resolve_color_family(db, payload.color_family)
    sku_val = _normalize_sku(payload.sku)

    existing_sku = db.scalar(select(YarnColorway).where(YarnColorway.sku == sku_val))
    if existing_sku:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"A colorway with SKU '{sku_val}' already exists.",
        )

    cw = YarnColorway(
        yarn_line_id=line_obj.id,
        color_family_id=cf_obj.id if cf_obj else None,
        brand_color_name=payload.brand_color_name.strip(),
        brand_color_code=(payload.brand_color_code or "").strip() or None,
        brand_color_desc=(payload.brand_color_desc or "").strip() or None,
        sku=sku_val,
        upc=(payload.upc or "").strip() or None,
        hex_color=norm_hex,
        lab_l=lab_l,
        lab_a=lab_a,
        lab_b=lab_b,
        is_hidden=payload.is_hidden,
    )
    db.add(cw)
    db.flush()

    updated_tags = sync_colorway_tags(db, cw.id, payload.tags)
    db.commit()
    db.refresh(cw)

    return {
        "id": cw.id,
        "sku": cw.sku,
        "upc": cw.upc,
        "brand": brand_obj.name,
        "product_name": line_obj.product_name,
        "brand_color_name": cw.brand_color_name,
        "brand_color_code": cw.brand_color_code,
        "brand_color_desc": cw.brand_color_desc,
        "color_family": cf_obj.name if cf_obj else None,
        "hex_color": cw.hex_color,
        "is_hidden": cw.is_hidden,
        "tags": updated_tags,
    }


@router.get("/api/admin/colorways/template.csv")
def download_colorways_template(_: bool = Depends(require_admin)):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "brand",
            "product_name",
            "brand_color_name",
            "brand_color_code",
            "sku",
            "upc",
            "color_family",
            "hex_color",
            "brand_color_desc",
            "is_hidden",
            "tags",
        ]
    )
    writer.writerow(
        [
            "I Love This Yarn",
            "I Love This Yarn",
            "Ivory",
            "20 Ivory",
            "839324",
            "",
            "white",
            "#F3EDE0",
            "Warm off-white staple",
            "false",
            "neutral,cream",
        ]
    )
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="yarn_colorways_template.csv"'
        },
    )


@router.post("/api/admin/colorways/import")
async def import_colorways_csv(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    _: bool = Depends(require_admin),
):
    if not file.filename or not file.filename.lower().endswith(".csv"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please upload a .csv file.",
        )

    raw_bytes = await file.read()
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw_bytes.decode("cp1252")

    reader = csv.DictReader(io.StringIO(text))

    created_count = 0
    updated_count = 0
    errors: list[dict[str, str | int]] = []

    CSV_COLUMN_ALIASES = {
        "productname": "product_name",
        "brandcolorname": "brand_color_name",
        "brandcolorcode": "brand_color_code",
        "colordescription": "brand_color_desc",
        "brandcolordesc": "brand_color_desc",
        "colorfamily": "color_family",
        "hexcolor": "hex_color",
        "yarnweight": "yarn_weight",
        "countryoforigin": "country_of_origin",
        "netweightamount": "net_weight_amount",
        "netweightunit": "net_weight_unit",
        "yardslength": "yards_length",
        "meterslength": "meters_length",
        "fibertreatment": "fiber_treatment",
        "careinstructions": "care_instructions",
        "uscrochethook": "us_crochet_hook",
        "ukcrochethook": "uk_crochet_hook",
        "usknittingneedle": "us_knitting_needle",
        "ukknittingneedle": "uk_knitting_needle",
        "pricecurrency": "price_currency",
        "priceamount": "price_amount",
    }

    def _canonicalize_csv_row(raw_row: dict) -> dict:
        cleaned: dict = {}
        for k, v in raw_row.items():
            if k is None:
                continue
            key = k.strip().lower().replace(" ", "_")
            target_key = CSV_COLUMN_ALIASES.get(key, key)
            if target_key not in cleaned or not str(cleaned[target_key] or "").strip():
                cleaned[target_key] = v
        return cleaned

    for row_num, raw_row in enumerate(reader, start=2):
        row = _canonicalize_csv_row(raw_row)

        brand_val = str(row.get("brand") or "").strip()
        line_val = str(row.get("product_name") or row.get("line") or "").strip()
        name_val = str(row.get("brand_color_name") or row.get("color_name") or "").strip()
        code_val = str(row.get("brand_color_code") or row.get("code") or "").strip() or None
        raw_sku_val = str(row.get("sku") or "").strip() or None
        upc_val = str(row.get("upc") or "").strip() or None
        cf_raw = str(row.get("color_family") or "").strip()
        hex_raw = str(row.get("hex_color") or row.get("hex") or "").strip()
        desc_val = str(row.get("brand_color_desc") or row.get("description") or "").strip() or None
        hidden_raw = row.get("is_hidden") or row.get("hidden")

        tag_parts: list[str] = []
        for tag_key in ("tags", "colortags", "colortag1", "colortag2", "colortag3"):
            val = row.get(tag_key)
            if val is not None and str(val).strip():
                tag_parts.extend(str(val).split(","))
        tags_raw = ",".join(t.strip() for t in tag_parts if t and t.strip())

        if not (brand_val and line_val and name_val and hex_raw):
            errors.append(
                {
                    "row": row_num,
                    "error": "Missing required field (brand, product_name, brand_color_name, or hex_color).",
                }
            )
            continue

        try:
            norm_hex, lab_l, lab_a, lab_b = parse_and_normalize_hex(hex_raw)
            cf_obj = _resolve_color_family(db, cf_raw) if cf_raw else None
        except HTTPException as exc:
            errors.append({"row": row_num, "error": str(exc.detail)})
            continue

        brand_obj, line_obj = get_or_create_brand_and_line(db, brand_val, line_val)

        existing = None
        if raw_sku_val:
            existing = db.scalar(
                select(YarnColorway).where(
                    YarnColorway.yarn_line_id == line_obj.id,
                    YarnColorway.sku == raw_sku_val,
                )
            )

        if existing:
            existing.brand_color_name = name_val
            existing.brand_color_code = code_val
            existing.brand_color_desc = desc_val
            existing.color_family_id = cf_obj.id if cf_obj else None
            existing.upc = upc_val
            existing.hex_color = norm_hex
            existing.lab_l = lab_l
            existing.lab_a = lab_a
            existing.lab_b = lab_b
            if hidden_raw is not None and str(hidden_raw).strip() != "":
                existing.is_hidden = _parse_csv_bool(str(hidden_raw), existing.is_hidden)
            cw_id = existing.id
            updated_count += 1
        else:
            new_cw = YarnColorway(
                yarn_line_id=line_obj.id,
                color_family_id=cf_obj.id if cf_obj else None,
                brand_color_name=name_val,
                brand_color_code=code_val,
                brand_color_desc=desc_val,
                sku=_normalize_sku(raw_sku_val),
                upc=upc_val,
                hex_color=norm_hex,
                lab_l=lab_l,
                lab_a=lab_a,
                lab_b=lab_b,
                is_hidden=_parse_csv_bool(str(hidden_raw) if hidden_raw is not None else None, False),
            )
            db.add(new_cw)
            db.flush()
            cw_id = new_cw.id
            created_count += 1

        if tags_raw:
            parsed_tags = [t.strip() for t in tags_raw.split(",") if t.strip()]
            sync_colorway_tags(db, cw_id, parsed_tags)

    db.commit()
    return {
        "created": created_count,
        "updated": updated_count,
        "errors": errors,
    }


@router.get("/api/admin/colorways/export.csv")
def export_colorways_csv(
    q: str | None = None,
    db: Session = Depends(get_db),
    _: bool = Depends(require_admin),
):
    stmt = (
        select(YarnColorway, YarnLine.product_name, Brand.name, ColorFamily.name)
        .join(YarnLine, YarnColorway.yarn_line_id == YarnLine.id)
        .join(Brand, YarnLine.brand_id == Brand.id)
        .outerjoin(ColorFamily, YarnColorway.color_family_id == ColorFamily.id)
    )
    if q and q.strip():
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                Brand.name.ilike(pattern),
                YarnLine.product_name.ilike(pattern),
                ColorFamily.name.ilike(pattern),
                YarnColorway.brand_color_name.ilike(pattern),
                YarnColorway.brand_color_code.ilike(pattern),
                YarnColorway.hex_color.ilike(pattern),
                YarnColorway.sku.ilike(pattern),
            )
        )

    rows = db.execute(stmt.order_by(YarnColorway.id.asc())).all()
    colorway_ids = [cw.id for cw, _, _, _ in rows]

    tags_by_cw: dict[int, list[str]] = {cw_id: [] for cw_id in colorway_ids}
    if colorway_ids:
        tag_rows = db.execute(
            select(YarnColorwayTag.colorway_id, ColorTag.name)
            .join(ColorTag, ColorTag.id == YarnColorwayTag.tag_id)
            .where(YarnColorwayTag.colorway_id.in_(colorway_ids))
            .order_by(ColorTag.name.asc())
        ).all()
        for cw_id, tag_name in tag_rows:
            if tag_name:
                tags_by_cw[cw_id].append(tag_name)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "brand",
            "product_name",
            "brand_color_name",
            "brand_color_code",
            "sku",
            "upc",
            "color_family",
            "hex_color",
            "brand_color_desc",
            "is_hidden",
            "tags",
        ]
    )

    for cw, product_name, brand_name, color_family_name in rows:
        writer.writerow(
            [
                brand_name or "",
                product_name or "",
                cw.brand_color_name or "",
                cw.brand_color_code or "",
                cw.sku or "",
                cw.upc or "",
                color_family_name or "",
                cw.hex_color or "",
                cw.brand_color_desc or "",
                "true" if cw.is_hidden else "false",
                ",".join(tags_by_cw.get(cw.id, [])),
            ]
        )

    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="yarn_colorways_export.csv"'
        },
    )


@router.get("/api/admin/colorways/{colorway_id}")
def get_colorway_admin_profile(
    colorway_id: int,
    db: Session = Depends(get_db),
    _: bool = Depends(require_admin),
):
    row = db.execute(
        select(YarnColorway, YarnLine.product_name, Brand.name, ColorFamily.name)
        .join(YarnLine, YarnColorway.yarn_line_id == YarnLine.id)
        .join(Brand, YarnLine.brand_id == Brand.id)
        .outerjoin(ColorFamily, YarnColorway.color_family_id == ColorFamily.id)
        .where(YarnColorway.id == colorway_id)
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Colorway not found")

    cw, product_name, brand_name, color_family_name = row
    assigned_tags = sorted(
        db.scalars(
            select(ColorTag.name)
            .join(YarnColorwayTag, YarnColorwayTag.tag_id == ColorTag.id)
            .where(YarnColorwayTag.colorway_id == cw.id)
        ).all()
    )
    available_tags = db.scalars(select(ColorTag.name).order_by(ColorTag.name.asc())).all()
    available_color_families = [
        cf
        for cf in db.scalars(select(ColorFamily.name).order_by(ColorFamily.name.asc())).all()
        if cf
    ]

    return {
        "id": cw.id,
        "sku": cw.sku,
        "upc": cw.upc,
        "brand": brand_name,
        "product_name": product_name,
        "brand_color_name": cw.brand_color_name,
        "brand_color_code": cw.brand_color_code,
        "brand_color_desc": cw.brand_color_desc,
        "color_family": color_family_name,
        "available_color_families": available_color_families,
        "hex_color": cw.hex_color,
        "is_hidden": cw.is_hidden,
        "tags": assigned_tags,
        "available_tags": available_tags,
    }


@router.patch("/api/admin/colorways/{colorway_id}")
def update_colorway_admin_profile(
    colorway_id: int,
    payload: ColorwayAdminUpdate,
    db: Session = Depends(get_db),
    _: bool = Depends(require_admin),
):
    cw = db.scalar(select(YarnColorway).where(YarnColorway.id == colorway_id))
    if not cw:
        raise HTTPException(status_code=404, detail="Colorway not found")

    if payload.brand_color_name is not None:
        cw.brand_color_name = payload.brand_color_name.strip()
    if payload.brand_color_code is not None:
        cw.brand_color_code = payload.brand_color_code.strip() or None
    if payload.brand_color_desc is not None:
        cw.brand_color_desc = payload.brand_color_desc.strip() or None
    if payload.sku is not None and payload.sku.strip():
        cw.sku = payload.sku.strip()
    if payload.upc is not None:
        cw.upc = payload.upc.strip() or None
    if payload.is_hidden is not None:
        cw.is_hidden = payload.is_hidden
    if payload.color_family is not None:
        cf_obj = _resolve_color_family(db, payload.color_family)
        cw.color_family_id = cf_obj.id if cf_obj else None
    if payload.hex_color is not None:
        norm_hex, lab_l, lab_a, lab_b = parse_and_normalize_hex(payload.hex_color)
        cw.hex_color = norm_hex
        cw.lab_l = lab_l
        cw.lab_a = lab_a
        cw.lab_b = lab_b

    updated_tags = (
        sync_colorway_tags(db, cw.id, payload.tags)
        if payload.tags is not None
        else sorted(
            db.scalars(
                select(ColorTag.name)
                .join(YarnColorwayTag, YarnColorwayTag.tag_id == ColorTag.id)
                .where(YarnColorwayTag.colorway_id == cw.id)
            ).all()
        )
    )
    db.commit()
    db.refresh(cw)

    current_cf = (
        db.scalar(select(ColorFamily.name).where(ColorFamily.id == cw.color_family_id))
        if cw.color_family_id is not None
        else None
    )

    return {
        "id": cw.id,
        "sku": cw.sku,
        "brand_color_name": cw.brand_color_name,
        "brand_color_code": cw.brand_color_code,
        "brand_color_desc": cw.brand_color_desc,
        "color_family": current_cf,
        "hex_color": cw.hex_color,
        "is_hidden": cw.is_hidden,
        "tags": updated_tags,
    }


@router.post("/api/admin/colorways/{colorway_id}/hide")
def set_colorway_hidden(
    colorway_id: int,
    payload: AdminColorwayVisibility,
    db: Session = Depends(get_db),
    _: bool = Depends(require_admin),
):
    """Hide or unhide a colorway from Free/Member tiers without deleting it."""
    cw = db.scalar(select(YarnColorway).where(YarnColorway.id == colorway_id))
    if not cw:
        raise HTTPException(status_code=404, detail="Colorway not found")

    cw.is_hidden = payload.is_hidden
    db.commit()
    db.refresh(cw)
    return {
        "id": cw.id,
        "sku": cw.sku,
        "brand_color_name": cw.brand_color_name,
        "is_hidden": cw.is_hidden,
    }


@router.delete("/api/admin/colorways/{colorway_id}")
def delete_colorway_admin_profile(
    colorway_id: int,
    db: Session = Depends(get_db),
    _: bool = Depends(require_admin),
):
    cw = db.scalar(select(YarnColorway).where(YarnColorway.id == colorway_id))
    if not cw:
        raise HTTPException(status_code=404, detail="Colorway not found")

    db.delete(cw)
    db.commit()
    return {"deleted": True, "id": colorway_id}
