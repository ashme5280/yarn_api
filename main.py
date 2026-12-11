from typing import Annotated
from pathlib import Path
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import Float, cast, create_engine, func, or_, select
from sqlalchemy.orm import Session, aliased, sessionmaker

from import_yarns import (
    Brand,
    ColorFamily,
    ColorTag,
    Currency,
    DATABASE_URL,
    FiberContent,
    FiberTreatment,
    ToolSize,
    YarnColorway,
    YarnColorwayTag,
    YarnForm,
    YarnLine,
    YarnLineFiber,
    YarnStyle,
    YarnWeight,
    hex_to_lab,
)
from schemas import (
    ColorwaySearchResponse,
    FiberBreakdown,
    YarnColorwayOut,
    YarnLineOut,
)

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

app = FastAPI(
    title="YarnAPI",
    description="Searchable yarn catalog with normalized specs and CIELAB Delta E color matching.",
    version="0.1.0",
)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def hydrate_colorways(
    db: Session, rows: list[tuple[YarnColorway, float | None]]
) -> list[YarnColorwayOut]:
    """Batch-loads related lookup labels, fibers, and color tags without N+1 queries."""
    if not rows:
        return []

    colorways = [cw for cw, _ in rows]
    cw_ids = [cw.id for cw in colorways]
    line_ids = list({cw.yarn_line_id for cw in colorways})

    us_crochet = aliased(ToolSize)
    uk_crochet = aliased(ToolSize)
    us_knit = aliased(ToolSize)
    uk_knit = aliased(ToolSize)

    line_rows = db.execute(
        select(
            YarnLine,
            Brand.name.label("brand_name"),
            YarnWeight.weight_number,
            YarnWeight.name.label("weight_name"),
            YarnForm.name.label("form_name"),
            FiberTreatment.name.label("treatment_name"),
            Currency.code.label("currency_code"),
            us_crochet.label.label("us_crochet_label"),
            uk_crochet.label.label("uk_crochet_label"),
            us_knit.label.label("us_knit_label"),
            uk_knit.label.label("uk_knit_label"),
        )
        .join(Brand, YarnLine.brand_id == Brand.id)
        .outerjoin(YarnWeight, YarnLine.yarn_weight_id == YarnWeight.id)
        .outerjoin(YarnForm, YarnLine.form_id == YarnForm.id)
        .outerjoin(FiberTreatment, YarnLine.fiber_treatment_id == FiberTreatment.id)
        .outerjoin(Currency, YarnLine.currency_id == Currency.id)
        .outerjoin(us_crochet, YarnLine.us_crochet_hook_id == us_crochet.id)
        .outerjoin(uk_crochet, YarnLine.uk_crochet_hook_id == uk_crochet.id)
        .outerjoin(us_knit, YarnLine.us_knitting_needle_id == us_knit.id)
        .outerjoin(uk_knit, YarnLine.uk_knitting_needle_id == uk_knit.id)
        .where(YarnLine.id.in_(line_ids))
    ).all()

    fiber_rows = db.execute(
        select(
            YarnLineFiber.yarn_line_id,
            FiberContent.name,
            FiberContent.category,
            YarnLineFiber.percentage,
        )
        .join(FiberContent, YarnLineFiber.fiber_id == FiberContent.id)
        .where(YarnLineFiber.yarn_line_id.in_(line_ids))
        .order_by(YarnLineFiber.percentage.desc())
    ).all()

    fibers_by_line: dict[int, list[FiberBreakdown]] = {}
    for line_id, f_name, f_cat, pct in fiber_rows:
        fibers_by_line.setdefault(line_id, []).append(
            FiberBreakdown(fiber=f_name, category=f_cat, percentage=pct)
        )

    lines_map: dict[int, YarnLineOut] = {}
    for r in line_rows:
        yl: YarnLine = r.YarnLine
        lines_map[yl.id] = YarnLineOut(
            id=yl.id,
            brand=r.brand_name,
            product_name=yl.product_name,
            country_of_origin=yl.country_of_origin,
            weight_number=r.weight_number,
            weight_name=r.weight_name,
            wpi=yl.wpi,
            strand_count=yl.strand_count,
            net_weight_amount=yl.net_weight_amount,
            net_weight_unit=yl.net_weight_unit,
            yards_length=yl.yards_length,
            meters_length=yl.meters_length,
            form=r.form_name,
            fiber_treatment=r.treatment_name,
            care_instructions=yl.care_instructions,
            us_crochet_hook=r.us_crochet_label,
            uk_crochet_hook=r.uk_crochet_label,
            us_knitting_needle=r.us_knit_label,
            uk_knitting_needle=r.uk_knit_label,
            crochet_gauge=getattr(yl, "crochet_gauge", None),
            knit_gauge=getattr(yl, "knit_gauge", None),
            msrp=float(yl.msrp) if yl.msrp is not None else None,
            currency=r.currency_code,
            fibers=fibers_by_line.get(yl.id, []),
        )

    style_map = dict(db.execute(select(YarnStyle.id, YarnStyle.name)).all())
    family_map = dict(db.execute(select(ColorFamily.id, ColorFamily.name)).all())

    tag_rows = db.execute(
        select(YarnColorwayTag.colorway_id, ColorTag.name)
        .join(ColorTag, YarnColorwayTag.tag_id == ColorTag.id)
        .where(YarnColorwayTag.colorway_id.in_(cw_ids))
    ).all()
    tags_by_cw: dict[int, list[str]] = {}
    for cw_id, tag_name in tag_rows:
        tags_by_cw.setdefault(cw_id, []).append(tag_name)

    results: list[YarnColorwayOut] = []
    for cw, delta_e in rows:
        results.append(
            YarnColorwayOut(
                id=cw.id,
                sku=cw.sku,
                upc=cw.upc,
                brand_color_name=cw.brand_color_name,
                brand_color_code=cw.brand_color_code,
                brand_color_desc=cw.brand_color_desc,
                is_solid=cw.is_solid,
                is_colorway=cw.is_colorway,
                uses_dyelot=cw.uses_dyelot,
                style=style_map.get(cw.style_id),
                color_family=family_map.get(cw.color_family_id),
                hex_color=cw.hex_color,
                lab_l=cw.lab_l,
                lab_a=cw.lab_a,
                lab_b=cw.lab_b,
                color_tags=tags_by_cw.get(cw.id, []),
                delta_e=round(float(delta_e), 2) if delta_e is not None else None,
                yarn_line=lines_map[cw.yarn_line_id],
            )
        )
    return results


app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/")
def serve_frontend():
    return FileResponse(Path("static/index.html"))


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/lookups")
def get_lookups(db: Session = Depends(get_db)):
    """Returns available filter values for frontend dropdowns."""
    return {
        "brands": db.scalars(select(Brand.name).order_by(Brand.name)).all(),
        "weights": [
            {"number": w.weight_number, "name": w.name}
            for w in db.scalars(select(YarnWeight).order_by(YarnWeight.weight_number)).all()
        ],
        "fibers": db.scalars(select(FiberContent.name).order_by(FiberContent.name)).all(),
        "styles": db.scalars(select(YarnStyle.name).order_by(YarnStyle.name)).all(),
        "color_families": db.scalars(select(ColorFamily.name).order_by(ColorFamily.name)).all(),
        "color_tags": db.scalars(select(ColorTag.name).order_by(ColorTag.name)).all(),
    }


@app.get("/yarns/brand/{brand_name}", response_model=list[YarnColorwayOut])
def get_yarns_by_brand(brand_name: str, db: Session = Depends(get_db)):
    normalized = brand_name.strip().lower()

    brand_exists = db.scalar(
        select(Brand.id).where(func.lower(Brand.name) == normalized)
    )
    if not brand_exists:
        valid_brands = db.scalars(select(Brand.name).order_by(Brand.name)).all()
        raise HTTPException(
            status_code=404,
            detail={
                "message": f"Brand '{brand_name}' not found in Brand lookup.",
                "available_brands": valid_brands,
            },
        )

    rows = db.scalars(
        select(YarnColorway)
        .join(YarnLine, YarnColorway.yarn_line_id == YarnLine.id)
        .join(Brand, YarnLine.brand_id == Brand.id)
        .where(func.lower(Brand.name) == normalized)
        .order_by(YarnLine.product_name.asc(), YarnColorway.brand_color_name.asc())
    ).all()

    return hydrate_colorways(db, [(cw, None) for cw in rows])


@app.get("/yarns/search", response_model=ColorwaySearchResponse)
def search_yarns(
    q: str | None = Query(None, description="Search product name, brand, or colorway name"),
    brand: str | None = Query(None, description="Brand name (case-insensitive)"),
    weight: str | None = Query(None, description="Weight number (e.g. '4') or name (e.g. 'Worsted')"),
    brand_color_name: str | None = Query(None, description="Brand colorway name filter"),
    color_desc: str | None = Query(None, description="Color description filter"),
    fiber: str | None = Query(None, description="Fiber content name (e.g. 'Wool', 'Acrylic', 'Cotton')"),
    min_fiber_pct: float | None = Query(None, ge=0, le=100, description="Minimum fiber percentage"),
    hook_mm: float | None = Query(None, gt=0, description="Recommended crochet hook size in mm (e.g. 5.5)"),
    style: str | None = Query(None, description="Colorway style (e.g. 'Solid', 'Variegated', 'Tonal')"),
    color_family: str | None = Query(None, description="Color family (e.g. 'Red', 'Blue', 'Neutral')"),
    tag: Annotated[list[str] | None, Query(description="Filter by one or more color tags")] = None,
    hex: str | None = Query(None, description="Target hex color (e.g. '#8E5B7E' or '8E5B7E') for Delta E ranking"),
    max_delta_e: float | None = Query(None, gt=0, description="Optional max CIELAB Delta E distance threshold"),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    stmt = (
        select(YarnColorway)
        .join(YarnLine, YarnColorway.yarn_line_id == YarnLine.id)
        .join(Brand, YarnLine.brand_id == Brand.id)
    )

    if q:
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                Brand.name.ilike(pattern),
                YarnLine.product_name.ilike(pattern),
                YarnColorway.brand_color_name.ilike(pattern),
                YarnColorway.sku.ilike(pattern),
            )
        )

    if brand:
        stmt = stmt.where(func.lower(Brand.name) == brand.strip().lower())

    if brand_color_name:
        stmt = stmt.where(YarnColorway.brand_color_name.ilike(f"%{brand_color_name.strip()}%"))

    if color_desc:
        stmt = stmt.where(YarnColorway.brand_color_desc.ilike(f"%{color_desc.strip()}%"))

    if weight:
        w_clean = weight.strip()
        stmt = stmt.join(YarnWeight, YarnLine.yarn_weight_id == YarnWeight.id)
        if w_clean.isdigit():
            stmt = stmt.where(YarnWeight.weight_number == int(w_clean))
        else:
            stmt = stmt.where(func.lower(YarnWeight.name) == w_clean.lower())

    if fiber:
        fiber_subq = (
            select(YarnLineFiber.yarn_line_id)
            .join(FiberContent, YarnLineFiber.fiber_id == FiberContent.id)
            .where(func.lower(FiberContent.name) == fiber.strip().lower())
        )
        if min_fiber_pct is not None:
            fiber_subq = fiber_subq.where(YarnLineFiber.percentage >= min_fiber_pct)
        stmt = stmt.where(YarnLine.id.in_(fiber_subq))

    if hook_mm is not None:
        us_hook = aliased(ToolSize)
        uk_hook = aliased(ToolSize)
        stmt = (
            stmt.outerjoin(us_hook, YarnLine.us_crochet_hook_id == us_hook.id)
            .outerjoin(uk_hook, YarnLine.uk_crochet_hook_id == uk_hook.id)
            .where(or_(us_hook.mm == hook_mm, uk_hook.mm == hook_mm))
        )

    if style:
        stmt = stmt.join(YarnStyle, YarnColorway.style_id == YarnStyle.id).where(
            func.lower(YarnStyle.name) == style.strip().lower()
        )

    if color_family:
        stmt = stmt.join(ColorFamily, YarnColorway.color_family_id == ColorFamily.id).where(
            func.lower(ColorFamily.name) == color_family.strip().lower()
        )

    if tag:
        lowered_tags = [t.strip().lower() for t in tag if t.strip()]
        if lowered_tags:
            tag_subq = (
                select(YarnColorwayTag.colorway_id)
                .join(ColorTag, YarnColorwayTag.tag_id == ColorTag.id)
                .where(func.lower(ColorTag.name).in_(lowered_tags))
            )
            stmt = stmt.where(YarnColorway.id.in_(tag_subq))

    normalized_hex: str | None = None
    delta_e_expr = None

    if hex:
        cleaned = hex.strip().lstrip("#").upper()
        lab_l, lab_a, lab_b = hex_to_lab(cleaned)
        if lab_l is None:
            raise HTTPException(
                status_code=422,
                detail="Invalid hex color. Provide a 6-digit hex value such as '#8E5B7E' or '8E5B7E'.",
            )
        normalized_hex = f"#{cleaned}"
        delta_e_expr = cast(
            func.sqrt(
                func.pow(YarnColorway.lab_l - lab_l, 2)
                + func.pow(YarnColorway.lab_a - lab_a, 2)
                + func.pow(YarnColorway.lab_b - lab_b, 2)
            ),
            Float,
        ).label("delta_e")

        stmt = stmt.where(
            YarnColorway.lab_l.is_not(None),
            YarnColorway.lab_a.is_not(None),
            YarnColorway.lab_b.is_not(None),
        )
        if max_delta_e is not None:
            stmt = stmt.where(delta_e_expr <= max_delta_e)

    # Count total matching rows before pagination
    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = db.scalar(count_stmt) or 0

    if delta_e_expr is not None:
        data_stmt = (
            stmt.add_columns(delta_e_expr)
            .order_by(delta_e_expr.asc(), YarnColorway.id.asc())
            .limit(limit)
            .offset(offset)
        )
        raw_rows = [(row[0], row[1]) for row in db.execute(data_stmt).all()]
    else:
        data_stmt = (
            stmt.order_by(Brand.name.asc(), YarnLine.product_name.asc(), YarnColorway.brand_color_name.asc())
            .limit(limit)
            .offset(offset)
        )
        raw_rows = [(cw, None) for cw in db.scalars(data_stmt).all()]

    hydrated = hydrate_colorways(db, raw_rows)
    return ColorwaySearchResponse(
        total=total,
        limit=limit,
        offset=offset,
        target_hex=normalized_hex,
        results=hydrated,
    )
