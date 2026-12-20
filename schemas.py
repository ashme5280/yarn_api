from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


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
    is_hidden: bool = False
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


class AdminColorwayCreate(BaseModel):
    brand: str = Field(..., min_length=1, max_length=120)
    product_name: str = Field(..., min_length=1, max_length=160)
    brand_color_name: str = Field(..., min_length=1, max_length=120)
    brand_color_code: str | None = Field(default=None, max_length=40)
    sku: str | None = Field(default=None, max_length=80)
    hex_color: str = Field(..., min_length=6, max_length=7)
    is_hidden: bool = False
    tags: list[str] = Field(default_factory=list)


class AdminColorwayUpdate(BaseModel):
    brand_color_name: str | None = Field(default=None, min_length=1, max_length=120)
    brand_color_code: str | None = Field(default=None, max_length=40)
    sku: str | None = Field(default=None, min_length=1, max_length=80)
    hex_color: str | None = Field(default=None, min_length=6, max_length=7)
    is_hidden: bool | None = None
    tags: list[str] | None = None


class AdminColorwayVisibility(BaseModel):
    is_hidden: bool


class AdminColorwayOut(BaseModel):
    id: int
    brand: str
    product_name: str
    sku: str
    brand_color_name: str
    brand_color_code: str | None
    hex_color: str | None
    is_hidden: bool
    tags: list[str]


class YarnBrandSuggestionCreate(BaseModel):
    brand_name: str = Field(..., min_length=1, max_length=120)
    website: str | None = Field(default=None, max_length=255)
    notes: str | None = Field(default=None, max_length=2000)

    @field_validator("brand_name", mode="before")
    @classmethod
    def strip_brand_name(cls, v):
        return v.strip() if isinstance(v, str) else v

    @field_validator("website", "notes", mode="before")
    @classmethod
    def strip_optional_strings(cls, v):
        if isinstance(v, str):
            v = v.strip()
            return v or None
        return v


class YarnBrandSuggestionStatusUpdate(BaseModel):
    status: Literal["pending", "reviewed", "added"]


class YarnBrandSuggestionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    brand_name: str
    website: str | None = None
    notes: str | None = None
    submitted_by: str | None = None
    status: str
    created_at: datetime
