# YarnAPI

A searchable yarn catalog API and web interface built with **FastAPI**, **SQLAlchemy**, and **PostgreSQL**, featuring normalized lookup tables, Excel workbook import/upsert logic, and perceptual color matching via **CIELAB Delta E**.

## Features

* **Excel-to-PostgreSQL Importer (`import_yarns.py`)**: Reads multi-sheet `.xlsx` workbooks (`Yarn_Table` plus lookup tabs such as `Brand_Lookup`, `Content_Lookup`, `Yarn_Weight_Lookup`, `ColorFamily_Lookup`, `ColorTags_Lookup`, and hook/needle lookup tabs), upserts normalized entities, deduplicates shared yarn lines, parses fiber percentages and color tags, and converts hex colors into CIELAB (`L*`, `a*`, `b*`) coordinates.
* **Search & Filter Endpoints (`main.py`)**:
  * `GET /yarns/search` — Filter by brand, weight number or name, fiber content (with optional minimum percentage), crochet hook size (`mm`), style, color family, color tags, brand colorway name, color description, keyword query (`q`), and target hex color (`hex` + optional `max_delta_e`).
  * `GET /yarns/brand/{brand_name}` — Look up colorways for a brand validated against the `brands` lookup table.
  * `GET /lookups` — Return available filter options for frontend dropdowns.
  * `GET /health` — Lightweight service status check.
* **Browser Search UI (`static/index.html`)**: Filter form with lookup-backed dropdowns, live color picker, and a results table showing square hex color swatches alongside SKU, colorway code, pricing, weight, hook/needle and gauge specs, care instructions, net weight, and length.

## Project Structure

```text
YarnAPI/
├── import_yarns.py     # SQLAlchemy models, CIELAB conversion, and Excel importer
├── schemas.py          # Pydantic v2 API response models
├── main.py             # FastAPI application, search/lookup routes, and static UI mount
├── static/
│   └── index.html      # Browser search interface and results table
├── pyproject.toml      # Project dependencies and environment configuration
└── .gitignore
