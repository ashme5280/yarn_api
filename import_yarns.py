import re
import os
from pathlib import Path
from dotenv import load_dotenv
from typing import Any
import openpyxl
from sqlalchemy import (
    Boolean,
    Column,
    Float,
    ForeignKey,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    create_engine,
    select,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import DeclarativeBase, Session


load_dotenv(Path(__file__).resolve().parent / ".env", override=False)

DATABASE_URL = os.environ.get(
    "DATABASE_URL",
    "postgresql+psycopg://postgres:postgres@localhost:5432/yarn_db",
)
EXCEL_PATH = Path("LoopsandThreads.xlsx")


# ---------------------------------------------------------------------------
# 1. SQLAlchemy Models (Normalized Schema Matching Lookup Tabs)
# ---------------------------------------------------------------------------
class Base(DeclarativeBase):
    pass


import models.palettes


def get_engine(database_url: str | None = None):
    return create_engine(database_url or DATABASE_URL)


def create_all_tables(database_url: str | None = None) -> None:
    engine = get_engine(database_url)
    Base.metadata.create_all(engine)


class Brand(Base):
    __tablename__ = "brands"
    id = Column(Integer, primary_key=True)
    name = Column(String(120), unique=True, nullable=False)
    country_code = Column(String(10))


class Currency(Base):
    __tablename__ = "currencies"
    id = Column(Integer, primary_key=True)
    code = Column(String(10), unique=True, nullable=False)
    name = Column(String(80))
    symbol = Column(String(10))


class YarnForm(Base):
    __tablename__ = "yarn_forms"
    id = Column(Integer, primary_key=True)
    name = Column(String(60), unique=True, nullable=False)


class YarnStyle(Base):
    __tablename__ = "yarn_styles"
    id = Column(Integer, primary_key=True)
    name = Column(String(60), unique=True, nullable=False)


class FiberTreatment(Base):
    __tablename__ = "fiber_treatments"
    id = Column(Integer, primary_key=True)
    name = Column(String(80), unique=True, nullable=False)


class YarnWeight(Base):
    __tablename__ = "yarn_weights"
    id = Column(Integer, primary_key=True)
    weight_number = Column(Integer, unique=True, nullable=False)
    name = Column(String(60), unique=True, nullable=False)
    common_names = Column(String(150))


class FiberContent(Base):
    __tablename__ = "fiber_contents"
    id = Column(Integer, primary_key=True)
    name = Column(String(80), unique=True, nullable=False)
    category = Column(String(40))


class ColorFamily(Base):
    __tablename__ = "color_families"
    id = Column(Integer, primary_key=True)
    name = Column(String(60), unique=True, nullable=False)
    reference_hex = Column(String(7))


class ColorTag(Base):
    __tablename__ = "color_tags"
    id = Column(Integer, primary_key=True)
    name = Column(String(60), unique=True, nullable=False)


class ToolSize(Base):
    """Stores US/UK Crochet Hooks and Knitting Needles from the 4 tool lookup tabs."""

    __tablename__ = "tool_sizes"
    id = Column(Integer, primary_key=True)
    tool_system = Column(String(30), nullable=False)  # us_crochet, uk_crochet, us_knit, uk_knit
    label = Column(String(60), nullable=False)
    mm = Column(Float)
    __table_args__ = (UniqueConstraint("tool_system", "label", name="uq_tool_system_label"),)


class YarnLine(Base):
    __tablename__ = "yarn_lines"
    id = Column(Integer, primary_key=True)
    brand_id = Column(Integer, ForeignKey("brands.id"), nullable=False)
    product_name = Column(String(160), nullable=False)
    country_of_origin = Column(String(10))
    yarn_weight_id = Column(Integer, ForeignKey("yarn_weights.id"))
    wpi = Column(Integer)
    strand_count = Column(Integer)
    net_weight_amount = Column(Float)
    net_weight_unit = Column(String(10))
    yards_length = Column(Float)
    meters_length = Column(Float)
    form_id = Column(Integer, ForeignKey("yarn_forms.id"))
    fiber_treatment_id = Column(Integer, ForeignKey("fiber_treatments.id"))
    care_instructions = Column(String(255))
    us_crochet_hook_id = Column(Integer, ForeignKey("tool_sizes.id"))
    uk_crochet_hook_id = Column(Integer, ForeignKey("tool_sizes.id"))
    us_knitting_needle_id = Column(Integer, ForeignKey("tool_sizes.id"))
    uk_knitting_needle_id = Column(Integer, ForeignKey("tool_sizes.id"))
    msrp = Column(Numeric(10, 2))
    currency_id = Column(Integer, ForeignKey("currencies.id"))

    __table_args__ = (UniqueConstraint("brand_id", "product_name", name="uq_brand_product"),)


class YarnLineFiber(Base):
    __tablename__ = "yarn_line_fibers"
    id = Column(Integer, primary_key=True)
    yarn_line_id = Column(Integer, ForeignKey("yarn_lines.id", ondelete="CASCADE"), nullable=False)
    fiber_id = Column(Integer, ForeignKey("fiber_contents.id"), nullable=False)
    percentage = Column(Float, nullable=False)
    __table_args__ = (UniqueConstraint("yarn_line_id", "fiber_id", name="uq_line_fiber"),)


class YarnColorway(Base):
    __tablename__ = "yarn_colorways"
    id = Column(Integer, primary_key=True)
    yarn_line_id = Column(Integer, ForeignKey("yarn_lines.id", ondelete="CASCADE"), nullable=False, index=True)
    sku = Column(String(80), unique=True, nullable=False)
    upc = Column(String(40))
    brand_color_name = Column(String(120), nullable=False)
    brand_color_code = Column(String(40))
    brand_color_desc = Column(String(255))
    is_solid = Column(Boolean, default=True)
    is_colorway = Column(Boolean, default=True)
    uses_dyelot = Column(Boolean, default=True)
    style_id = Column(Integer, ForeignKey("yarn_styles.id"))
    color_family_id = Column(Integer, ForeignKey("color_families.id"))
    hex_color = Column(String(7))
    lab_l = Column(Float)
    lab_a = Column(Float)
    lab_b = Column(Float)
    is_hidden = Column(
        Boolean,
        default=False,
        server_default="false",
        nullable=False,
        index=True,
    )


class YarnColorwayTag(Base):
    __tablename__ = "yarn_colorway_tags"
    id = Column(Integer, primary_key=True)
    colorway_id = Column(Integer, ForeignKey("yarn_colorways.id", ondelete="CASCADE"), nullable=False)
    tag_id = Column(Integer, ForeignKey("color_tags.id"), nullable=False)
    __table_args__ = (UniqueConstraint("colorway_id", "tag_id", name="uq_colorway_tag"),)


def parse_excel_tags(raw_tags: str | list[str] | None) -> list[str]:
    """Normalizes tags from an Excel cell (e.g. 'plum, dusty rose, heather') or list."""
    if not raw_tags:
        return []
    parts = raw_tags.split(",") if isinstance(raw_tags, str) else raw_tags
    return sorted({str(t).strip().lower() for t in parts if str(t).strip()})


def add_colorway_tags_preserving_existing(
    db: Session,
    colorway_id: int,
    raw_tags: str | list[str] | None,
) -> None:
    """
    Adds any tags from the Excel row without deleting tags already linked
    in YarnColorwayTag (such as tags added via the admin profile UI).
    """
    tags = parse_excel_tags(raw_tags)
    if not tags:
        return

    tag_stmt = (
        pg_insert(ColorTag)
        .values([{"name": t} for t in tags])
        .on_conflict_do_nothing(index_elements=[ColorTag.name])
    )
    db.execute(tag_stmt)
    db.flush()

    tag_ids = db.scalars(select(ColorTag.id).where(ColorTag.name.in_(tags))).all()
    if not tag_ids:
        return

    link_rows = [{"colorway_id": colorway_id, "tag_id": tid} for tid in tag_ids]
    link_stmt = (
        pg_insert(YarnColorwayTag)
        .values(link_rows)
        .on_conflict_do_nothing(constraint="uq_colorway_tag")
    )
    db.execute(link_stmt)


# ---------------------------------------------------------------------------
# 2. Hex -> CIELAB (D65 Standard Illuminant) Conversion
# ---------------------------------------------------------------------------
def hex_to_lab(hex_str: str | None) -> tuple[float | None, float | None, float | None]:
    if not hex_str:
        return None, None, None
    cleaned = hex_str.strip().lstrip("#")
    if len(cleaned) != 6:
        return None, None, None

    r, g, b = (int(cleaned[i : i + 2], 16) / 255.0 for i in (0, 2, 4))

    def pivot_rgb(c: float) -> float:
        return ((c + 0.055) / 1.055) ** 2.4 if c > 0.04045 else c / 12.92

    r_lin, g_lin, b_lin = pivot_rgb(r), pivot_rgb(g), pivot_rgb(b)

    x = r_lin * 0.4124564 + g_lin * 0.3575761 + b_lin * 0.1804375
    y = r_lin * 0.2126729 + g_lin * 0.7151522 + b_lin * 0.0721750
    z = r_lin * 0.0193339 + g_lin * 0.1191920 + b_lin * 0.9503041

    xn, yn, zn = 0.95047, 1.00000, 1.08883

    def pivot_xyz(t: float) -> float:
        return t ** (1 / 3) if t > 0.008856 else (7.787 * t) + (16 / 116)

    fx, fy, fz = pivot_xyz(x / xn), pivot_xyz(y / yn), pivot_xyz(z / zn)
    L = round((116 * fy) - 16, 4)
    a = round(500 * (fx - fy), 4)
    b_val = round(200 * (fy - fz), 4)
    return L, a, b_val


def parse_and_normalize_hex(raw_hex: str | None) -> tuple[str | None, float | None, float | None, float | None]:
    if raw_hex is None or not str(raw_hex).strip():
        return None, None, None, None
    cleaned = str(raw_hex).strip().lstrip("#").upper()
    if len(cleaned) != 6 or not re.fullmatch(r"[0-9A-F]{6}", cleaned):
        raise ValueError(f"Invalid hex color '{raw_hex}'. Expected a 6-digit hex value like '#0F6B7A'.")
    lab_l, lab_a, lab_b = hex_to_lab(cleaned)
    return f"#{cleaned}", lab_l, lab_a, lab_b


def get_or_create_brand_and_line(
    db: Session,
    brand_name: str,
    product_name: str,
) -> tuple[Brand, YarnLine]:
    clean_brand = brand_name.strip()
    clean_line = product_name.strip()

    brand_obj = db.scalar(select(Brand).where(Brand.name.ilike(clean_brand)))
    if not brand_obj:
        brand_obj = Brand(name=clean_brand)
        db.add(brand_obj)
        db.flush()

    line_obj = db.scalar(
        select(YarnLine).where(
            YarnLine.brand_id == brand_obj.id,
            YarnLine.product_name.ilike(clean_line),
        )
    )
    if not line_obj:
        line_obj = YarnLine(brand_id=brand_obj.id, product_name=clean_line)
        db.add(line_obj)
        db.flush()

    return brand_obj, line_obj


def sync_colorway_tags(db: Session, colorway_id: int, desired_tags: list[str]) -> list[str]:
    normalized = parse_excel_tags(desired_tags)

    existing_links = db.scalars(
        select(YarnColorwayTag).where(YarnColorwayTag.colorway_id == colorway_id)
    ).all()

    if not normalized:
        for link in existing_links:
            db.delete(link)
        return []

    tag_stmt = (
        pg_insert(ColorTag)
        .values([{"name": t} for t in normalized])
        .on_conflict_do_nothing(index_elements=[ColorTag.name])
    )
    db.execute(tag_stmt)
    db.flush()

    tag_rows = db.scalars(select(ColorTag).where(ColorTag.name.in_(normalized))).all()
    desired_tag_ids = {t.id for t in tag_rows}

    for link in existing_links:
        if link.tag_id not in desired_tag_ids:
            db.delete(link)

    existing_tag_ids = {link.tag_id for link in existing_links}
    for tid in desired_tag_ids - existing_tag_ids:
        db.add(YarnColorwayTag(colorway_id=colorway_id, tag_id=tid))

    return normalized


# ---------------------------------------------------------------------------
# 3. Excel Helpers
# ---------------------------------------------------------------------------
def read_sheet_dicts(wb: openpyxl.Workbook, sheet_name: str) -> list[dict[str, Any]]:
    if sheet_name not in wb.sheetnames:
        return []
    ws = wb[sheet_name]
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []
    headers = [str(h).strip().lower() if h is not None else "" for h in rows[0]]
    records = []
    for r in rows[1:]:
        if all(cell is None or str(cell).strip() == "" for cell in r):
            continue
        records.append({headers[i]: r[i] for i in range(len(headers)) if headers[i]})
    return records


def parse_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    return str(val).strip().upper() in {"TRUE", "1", "YES", "Y"}


def extract_mm(label: str | None) -> float | None:
    if not label:
        return None
    match = re.search(r"(\d+(?:\.\d+)?)\s*mm", str(label), re.IGNORECASE)
    return float(match.group(1)) if match else None


def _clean_numeric_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "null", "n/a", "na", "-"}:
        return None
    return text


def parse_int(value: Any) -> int | None:
    text = _clean_numeric_text(value)
    if not text:
        return None
    match = re.search(r"[-+]?\d+", text.replace(",", ""))
    return int(match.group(0)) if match else None


def parse_float(value: Any) -> float | None:
    text = _clean_numeric_text(value)
    if not text:
        return None
    match = re.search(r"[-+]?\d+(?:\.\d+)?", text.replace(",", ""))
    return float(match.group(0)) if match else None


# ---------------------------------------------------------------------------
# 4. Sync Lookup Tabs
# ---------------------------------------------------------------------------
def sync_lookups(session: Session, wb: openpyxl.Workbook) -> dict[str, dict[str, int]]:
    cache: dict[str, dict[str, int]] = {}

    def upsert_simple(sheet: str, model, name_col_candidates: list[str], extra_fn=None) -> dict[str, int]:
        mapping: dict[str, int] = {}
        for row in read_sheet_dicts(wb, sheet):
            raw_name = next((row.get(c) for c in name_col_candidates if row.get(c) is not None), None)
            if not raw_name:
                continue
            clean_name = str(raw_name).strip()
            values = {"name": clean_name}
            if extra_fn:
                values.update(extra_fn(row))

            stmt = (
                pg_insert(model)
                .values(**values)
                .on_conflict_do_update(index_elements=["name"], set_=values)
                .returning(model.id)
            )
            obj_id = session.execute(stmt).scalar_one()
            mapping[clean_name.lower()] = obj_id
        return mapping

    cache["brand"] = upsert_simple(
        "Brand_Lookup",
        Brand,
        ["brandvalue", "brand", "name", "brandname"],
        lambda r: {"country_code": str(r.get("countryoforigin") or r.get("country_code") or "").strip() or None},
    )
    cache["form"] = upsert_simple("Form_Lookup", YarnForm, ["formvalue", "form", "name"])
    cache["style"] = upsert_simple("Style_Lookup", YarnStyle, ["stylevalue", "style", "name"])
    cache["treatment"] = upsert_simple(
        "FiberTreatment_Lookup",
        FiberTreatment,
        ["treatmentvalue", "fibertreatmentvalue", "treatment", "fibertreatment", "name"],
    )
    cache["content"] = upsert_simple(
        "Content_Lookup",
        FiberContent,
        ["contentvalue", "content", "fiber_name", "name"],
        lambda r: {"category": str(r.get("fiber_category") or r.get("category") or "").strip() or None},
    )
    cache["colorfamily"] = upsert_simple(
        "ColorFamily_Lookup",
        ColorFamily,
        ["colorfamilyvalue", "colorfamily", "color_family", "name"],
        lambda r: {"reference_hex": str(r.get("reference_hex") or "").strip() or None},
    )
    cache["colortag"] = upsert_simple(
        "ColorTags_Lookup",
        ColorTag,
        ["colortagsvalue", "colortagvalue", "colortag", "tag", "name"],
    )

    curr_map: dict[str, int] = {}
    for row in read_sheet_dicts(wb, "Currency_Lookup"):
        code = str(row.get("currencyvalue") or row.get("currency") or row.get("code") or "").strip().upper()
        if not code:
            continue
        vals = {
            "code": code,
            "name": str(row.get("name") or row.get("currency_name") or "").strip() or None,
            "symbol": str(row.get("symbol") or "").strip() or None,
        }
        stmt = (
            pg_insert(Currency)
            .values(**vals)
            .on_conflict_do_update(index_elements=["code"], set_=vals)
            .returning(Currency.id)
        )
        curr_map[code.lower()] = session.execute(stmt).scalar_one()
    cache["currency"] = curr_map

    weight_map: dict[str, int] = {}
    for row in read_sheet_dicts(wb, "Yarn_Weight_Lookup"):
        w_num = row.get("yarnweightnumber") if row.get("yarnweightnumber") is not None else row.get("yarnweight")
        w_name = row.get("yarnweightvalue") or row.get("name")
        if w_num is None or not w_name:
            continue
        w_num_int = int(w_num)
        w_name_str = str(w_name).strip()
        vals = {
            "weight_number": w_num_int,
            "name": w_name_str,
            "common_names": str(row.get("yarnweightnames") or row.get("common_names") or "").strip() or None,
        }
        stmt = (
            pg_insert(YarnWeight)
            .values(**vals)
            .on_conflict_do_update(index_elements=["weight_number"], set_=vals)
            .returning(YarnWeight.id)
        )
        w_id = session.execute(stmt).scalar_one()
        weight_map[str(w_num_int)] = w_id
        weight_map[w_name_str.lower()] = w_id
    cache["yarnweight"] = weight_map

    tool_tabs = {
        "us_crochet": (
            "USCrochetHooks_Lookup",
            ["uscrochethookvalue", "uscrochethook", "size", "label"],
            "uscrochethooksizemm",
        ),
        "uk_crochet": (
            "UKCrochetHooks_Lookup",
            ["ukcrochethookvalue", "ukcrochethook", "size", "label"],
            "ukcrochethooksizemm",
        ),
        "us_knit": (
            "USKnittingNeedle_Lookup",
            ["usknittingvalue", "usknittingneedle", "size", "label"],
            "usknittingsizemm",
        ),
        "uk_knit": (
            "UKKnittingNeedle_Lookup",
            ["ukknittingvalue", "ukknittingneedle", "size", "label"],
            "ukknittingsizemm",
        ),
    }
    for system_key, (sheet_name, cols, mm_col) in tool_tabs.items():
        t_map: dict[str, int] = {}
        for row in read_sheet_dicts(wb, sheet_name):
            raw_label = next((row.get(c) for c in cols if row.get(c) is not None), None)
            if not raw_label:
                continue
            label_str = str(raw_label).strip()
            mm_val = extract_mm(row.get(mm_col)) if row.get(mm_col) is not None else extract_mm(label_str)
            vals = {"tool_system": system_key, "label": label_str, "mm": mm_val}
            stmt = (
                pg_insert(ToolSize)
                .values(**vals)
                .on_conflict_do_update(constraint="uq_tool_system_label", set_=vals)
                .returning(ToolSize.id)
            )
            t_map[label_str.lower()] = session.execute(stmt).scalar_one()
        cache[system_key] = t_map

    return cache


def lookup_id(
    cache: dict[str, dict[str, int]],
    bucket: str,
    raw_val: Any,
    row_num: int,
    strict: bool = False,
) -> int | None:
    if raw_val is None or str(raw_val).strip() == "":
        return None
    key = str(raw_val).strip().lower()
    if key in cache.get(bucket, {}):
        return cache[bucket][key]
    if strict:
        raise ValueError(f"Row {row_num}: '{raw_val}' not found in {bucket} lookup table.")
    return None


# ---------------------------------------------------------------------------
# 5. Upsert Yarn_Table Rows
# ---------------------------------------------------------------------------
def import_yarns(excel_path: Path, database_url: str) -> None:
    engine = create_engine(database_url)
    Base.metadata.create_all(engine)

    wb = openpyxl.load_workbook(excel_path, data_only=True)

    with Session(engine) as session:
        lookups = sync_lookups(session, wb)
        yarn_rows = read_sheet_dicts(wb, "Yarn_Table")

        for idx, row in enumerate(yarn_rows, start=2):
            raw_brand = str(row.get("brand") or "").strip()
            brand_id = lookup_id(lookups, "brand", raw_brand, idx, strict=False)
            if brand_id is None and raw_brand:
                b_stmt = (
                    pg_insert(Brand)
                    .values(name=raw_brand)
                    .on_conflict_do_update(index_elements=["name"], set_={"name": raw_brand})
                    .returning(Brand.id)
                )
                brand_id = session.execute(b_stmt).scalar_one()
                lookups["brand"][raw_brand.lower()] = brand_id
            product_name = str(row["productname"]).strip()

            line_vals = {
                "brand_id": brand_id,
                "product_name": product_name,
                "country_of_origin": str(row.get("countryoforigin") or "").strip() or None,
                "yarn_weight_id": lookup_id(lookups, "yarnweight", row.get("yarnweight"), idx),
                "wpi": parse_int(row.get("wpi")),
                "strand_count": parse_int(row.get("strandcount")),
                "net_weight_amount": parse_float(row.get("netweightamount")),
                "net_weight_unit": str(row.get("netweightunit") or "").strip() or None,
                "yards_length": parse_float(row.get("yardslength")),
                "meters_length": parse_float(row.get("meterslength")),
                "form_id": lookup_id(lookups, "form", row.get("form"), idx),
                "fiber_treatment_id": lookup_id(lookups, "treatment", row.get("fibertreatment"), idx),
                "care_instructions": str(row.get("careinstructions") or "").strip() or None,
                "us_crochet_hook_id": lookup_id(lookups, "us_crochet", row.get("uscrochethook"), idx),
                "uk_crochet_hook_id": lookup_id(lookups, "uk_crochet", row.get("ukcrochethook"), idx),
                "us_knitting_needle_id": lookup_id(lookups, "us_knit", row.get("usknittingneedle"), idx),
                "uk_knitting_needle_id": lookup_id(lookups, "uk_knit", row.get("ukknittingneedle"), idx),
                "msrp": parse_float(row.get("msrp")),
                "currency_id": lookup_id(lookups, "currency", row.get("currency"), idx),
            }

            line_stmt = (
                pg_insert(YarnLine)
                .values(**line_vals)
                .on_conflict_do_update(constraint="uq_brand_product", set_=line_vals)
                .returning(YarnLine.id)
            )
            yarn_line_id = session.execute(line_stmt).scalar_one()

            for slot in (1, 2, 3):
                pct_val = parse_float(row.get(f"percentagecontent{slot}"))
                fiber_name = row.get(f"content{slot}")
                if pct_val is not None and fiber_name:
                    fiber_id = lookup_id(lookups, "content", fiber_name, idx, strict=True)
                    fiber_stmt = (
                        pg_insert(YarnLineFiber)
                        .values(yarn_line_id=yarn_line_id, fiber_id=fiber_id, percentage=pct_val)
                        .on_conflict_do_update(
                            constraint="uq_line_fiber",
                            set_={"percentage": pct_val},
                        )
                    )
                    session.execute(fiber_stmt)

            hex_code = str(row.get("hexcolor") or "").strip().upper() or None
            lab_l, lab_a, lab_b = hex_to_lab(hex_code)

            colorway_vals = {
                "yarn_line_id": yarn_line_id,
                "sku": str(row["sku"]).strip(),
                "upc": str(row.get("upc") or "").strip() or None,
                "brand_color_name": str(row["brandcolorname"]).strip(),
                "brand_color_code": str(row.get("brandcolorcode") or "").strip() or None,
                "brand_color_desc": str(row.get("brandcolordesc") or "").strip() or None,
                "is_solid": parse_bool(row.get("solid")),
                "is_colorway": parse_bool(row.get("colorway")),
                "uses_dyelot": parse_bool(row.get("dyelot")),
                "style_id": lookup_id(lookups, "style", row.get("style"), idx),
                "color_family_id": lookup_id(lookups, "colorfamily", row.get("colorfamily"), idx),
                "hex_color": hex_code,
                "lab_l": lab_l,
                "lab_a": lab_a,
                "lab_b": lab_b,
            }
            colorway_set = {k: v for k, v in colorway_vals.items() if k != "is_hidden"}

            cw_stmt = (
                pg_insert(YarnColorway)
                .values(**colorway_vals)
                .on_conflict_do_update(index_elements=["sku"], set_=colorway_set)
                .returning(YarnColorway.id)
            )
            colorway_id = session.execute(cw_stmt).scalar_one()

            for slot in (1, 2, 3):
                tag_name = row.get(f"colortag{slot}")
                if tag_name and str(tag_name).strip():
                    tag_id = lookup_id(lookups, "colortag", tag_name, idx, strict=True)
                    tag_stmt = (
                        pg_insert(YarnColorwayTag)
                        .values(colorway_id=colorway_id, tag_id=tag_id)
                        .on_conflict_do_nothing(constraint="uq_colorway_tag")
                    )
                    session.execute(tag_stmt)

            extra_tag_cell = row.get("colortags") or row.get("tags")
            if extra_tag_cell:
                add_colorway_tags_preserving_existing(session, colorway_id, extra_tag_cell)

        session.commit()
        print(f"Successfully imported {len(yarn_rows)} rows from {excel_path.name}.")


def get_engine(database_url: str | None = None):
    return create_engine(database_url or DATABASE_URL)


def create_all_tables(database_url: str | None = None) -> None:
    engine = get_engine(database_url)
    Base.metadata.create_all(engine)


if __name__ == "__main__":
    import sys

    files = [Path(p) for p in sys.argv[1:]] if len(sys.argv) > 1 else [
        Path("ILoveThisYarnBrand.xlsx"),
        Path("LoopsandThreads.xlsx"),
        Path("PremierYarnBrand.xlsx"),
    ]
    for excel_path in files:
        if not excel_path.exists():
            print(f"Skipping missing file: {excel_path}")
            continue
        import_yarns(excel_path, DATABASE_URL)
