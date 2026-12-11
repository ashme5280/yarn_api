from pydantic import BaseModel, ConfigDict


class FiberBreakdown(BaseModel):
    fiber: str
    category: str | None = None
    percentage: float


class YarnLineOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    brand: str
    product_name: str
    country_of_origin: str | None = None
    weight_number: int | None = None
    weight_name: str | None = None
    wpi: int | None = None
    strand_count: int | None = None
    net_weight_amount: float | None = None
    net_weight_unit: str | None = None
    yards_length: float | None = None
    meters_length: float | None = None
    form: str | None = None
    fiber_treatment: str | None = None
    care_instructions: str | None = None
    us_crochet_hook: str | None = None
    uk_crochet_hook: str | None = None
    us_knitting_needle: str | None = None
    uk_knitting_needle: str | None = None
    crochet_gauge: str | None = None
    knit_gauge: str | None = None
    msrp: float | None = None
    currency: str | None = None
    fibers: list[FiberBreakdown] = []


class YarnColorwayOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    sku: str
    upc: str | None = None
    brand_color_name: str
    brand_color_code: str | None = None
    brand_color_desc: str | None = None
    is_solid: bool
    is_colorway: bool
    uses_dyelot: bool
    style: str | None = None
    color_family: str | None = None
    hex_color: str | None = None
    lab_l: float | None = None
    lab_a: float | None = None
    lab_b: float | None = None
    color_tags: list[str] = []
    delta_e: float | None = None
    yarn_line: YarnLineOut


class ColorwaySearchResponse(BaseModel):
    total: int
    limit: int
    offset: int
    target_hex: str | None = None
    results: list[YarnColorwayOut]
