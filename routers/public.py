from pathlib import Path

from fastapi import APIRouter, Depends, Query
from fastapi.responses import FileResponse, HTMLResponse
from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session, aliased

from deps import delta_e_76, get_db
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

router = APIRouter()

INDEX_HTML_PATH = Path(__file__).resolve().parent.parent / "static/index.html"


@router.get("/", response_class=HTMLResponse)
def public_search_page():
    return FileResponse(INDEX_HTML_PATH)

COMPARE_HTML_PATH = Path(__file__).resolve().parent.parent / "static/compare.html"


@router.get("/compare", response_class=HTMLResponse)
def compare_colors_page():
    return FileResponse(COMPARE_HTML_PATH)


@router.get("/yarns/compare")
def compare_yarns(
    ids: str = Query(..., description="Comma-separated colorway IDs, e.g. 12,45,78"),
    db: Session = Depends(get_db),
):
    parsed_ids: list[int] = []
    for part in ids.split(","):
        cleaned = part.strip()
        if cleaned.isdigit():
            val = int(cleaned)
            if val not in parsed_ids:
                parsed_ids.append(val)

    if not parsed_ids:
        return {"items": [], "matrix": {}}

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
        .where(YarnColorway.id.in_(parsed_ids))
    )

    rows_by_id = {}
    for row in db.execute(stmt).all():
        cw = row[0]
        rows_by_id[cw.id] = row

    ordered_rows = [rows_by_id[cid] for cid in parsed_ids if cid in rows_by_id]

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
    ) in ordered_rows:
        items.append(
            {
                "id": cw.id,
                "sku": cw.sku,
                "brand_color_name": cw.brand_color_name,
                "brand_color_code": cw.brand_color_code,
                "brand_color_desc": cw.brand_color_desc,
                "color_family": color_family_name,
                "hex_color": cw.hex_color,
                "lab": {"l": cw.lab_l, "a": cw.lab_a, "b": cw.lab_b},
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
        )

    matrix: dict[str, dict[str, float | None]] = {}
    for a in items:
        a_key = str(a["id"])
        matrix[a_key] = {}
        for b in items:
            b_key = str(b["id"])
            if a["id"] == b["id"]:
                matrix[a_key][b_key] = 0.0
            else:
                matrix[a_key][b_key] = delta_e_76(
                    a["lab"]["l"],
                    a["lab"]["a"],
                    a["lab"]["b"],
                    b["lab"]["l"],
                    b["lab"]["a"],
                    b["lab"]["b"],
                )

    return {"items": items, "matrix": matrix}

@router.get("/lookups")
def get_lookups(db: Session = Depends(get_db)):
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


@router.get("/yarns/search")
def search_yarns(
    brand: str | None = None,
    weight: str | None = None,
    fiber: str | None = None,
    brand_color_name: str | None = None,
    color_desc: str | None = None,
    color_family: str | None = None,
    undertone: str | None = None,
    tag: str | None = None,
    hex: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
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
    )

    if brand and brand.strip():
        stmt = stmt.where(Brand.name == brand.strip())

    if weight and weight.strip():
        w_str = weight.strip()
        if w_str.isdigit():
            stmt = stmt.where(YarnWeight.weight_number == int(w_str))
        else:
            stmt = stmt.where(YarnWeight.name.ilike(f"%{w_str}%"))

    if fiber and fiber.strip():
        stmt = stmt.where(
            exists(
                select(YarnLineFiber.id)
                .join(FiberContent, FiberContent.id == YarnLineFiber.fiber_id)
                .where(
                    YarnLineFiber.yarn_line_id == YarnLine.id,
                    FiberContent.name.ilike(f"%{fiber.strip()}%"),
                )
            )
        )

    if brand_color_name and brand_color_name.strip():
        stmt = stmt.where(
            YarnColorway.brand_color_name.ilike(f"%{brand_color_name.strip()}%")
        )

    if color_desc and color_desc.strip():
        stmt = stmt.where(
            YarnColorway.brand_color_desc.ilike(f"%{color_desc.strip()}%")
        )

    if color_family and color_family.strip():
        stmt = stmt.where(ColorFamily.name == color_family.strip())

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

    target_lab: tuple[float | None, float | None, float | None] | None = None
    if hex and hex.strip():
        lab = hex_to_lab(hex.strip())
        if lab and lab[0] is not None:
            target_lab = lab

    rows = db.execute(stmt).all()

    scored = []
    for (
        cw,
        line,
        brand_name,
        weight_number,
        weight_name,
        currency_code,
        _color_family_name,
        us_crochet_hook,
        uk_crochet_hook,
        us_knitting_needle,
        uk_knitting_needle,
    ) in rows:
        de = (
            delta_e_76(
                target_lab[0],
                target_lab[1],
                target_lab[2],
                cw.lab_l,
                cw.lab_a,
                cw.lab_b,
            )
            if target_lab is not None
            else None
        )
        scored.append(
            (
                de,
                cw,
                line,
                brand_name,
                weight_number,
                weight_name,
                currency_code,
                us_crochet_hook,
                uk_crochet_hook,
                us_knitting_needle,
                uk_knitting_needle,
            )
        )

    if target_lab is not None:
        scored.sort(
            key=lambda item: (
                item[0] is None,
                item[0] if item[0] is not None else 999999.0,
                item[1].id,
            )
        )
    elif undertone and undertone.strip():
        tone = undertone.strip().lower()
        if tone == "red":
            scored.sort(key=lambda item: (item[1].lab_a is None, -(item[1].lab_a or 0.0), item[1].id))
        elif tone == "green":
            scored.sort(key=lambda item: (item[1].lab_a is None, item[1].lab_a or 0.0, item[1].id))
        elif tone == "yellow":
            scored.sort(key=lambda item: (item[1].lab_b is None, -(item[1].lab_b or 0.0), item[1].id))
        elif tone == "blue":
            scored.sort(key=lambda item: (item[1].lab_b is None, item[1].lab_b or 0.0, item[1].id))
        elif tone == "light":
            scored.sort(key=lambda item: (item[1].lab_l is None, -(item[1].lab_l or 0.0), item[1].id))
        elif tone == "dark":
            scored.sort(key=lambda item: (item[1].lab_l is None, item[1].lab_l or 0.0, item[1].id))
        elif tone == "muted":
            scored.sort(
                key=lambda item: (
                    item[1].lab_a is None or item[1].lab_b is None,
                    ((item[1].lab_a or 0.0) ** 2 + (item[1].lab_b or 0.0) ** 2),
                    item[1].id,
                )
            )
        else:
            scored.sort(key=lambda item: item[1].id)
    else:
        scored.sort(key=lambda item: item[1].id)

    total = len(scored)
    page = scored[offset : offset + limit]

    results = [
        {
            "id": cw.id,
            "sku": cw.sku,
            "brand_color_name": cw.brand_color_name,
            "brand_color_code": cw.brand_color_code,
            "hex_color": cw.hex_color,
            "delta_e": de,
            "yarn_line": {
                "brand": brand_name,
                "product_name": line.product_name,
                "currency": currency_code,
                "msrp": float(line.msrp) if line.msrp is not None else None,
                "weight_number": weight_number,
                "weight_name": weight_name,
                "us_crochet_hook": us_crochet_hook,
                "uk_crochet_hook": uk_crochet_hook,
                "crochet_gauge": None,
                "us_knitting_needle": us_knitting_needle,
                "uk_knitting_needle": uk_knitting_needle,
                "knit_gauge": None,
                "care_instructions": line.care_instructions,
                "net_weight_amount": line.net_weight_amount,
                "net_weight_unit": line.net_weight_unit,
                "yards_length": line.yards_length,
                "meters_length": line.meters_length,
            },
        }
        for (
            de,
            cw,
            line,
            brand_name,
            weight_number,
            weight_name,
            currency_code,
            us_crochet_hook,
            uk_crochet_hook,
            us_knitting_needle,
            uk_knitting_needle,
        ) in page
    ]

    return {"total": total, "results": results}
