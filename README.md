# YarnAPI

A searchable yarn catalog API and web interface built with **FastAPI**, **SQLAlchemy**, and **PostgreSQL** (with SQLite support for local development), featuring normalized lookup tables, multi-sheet Excel workbook import/upsert logic, perceptual color matching via **CIEDE2000**, AI theme palette generation via **OpenRouter**, side-by-side yarn comparison, and session-authenticated admin management.

## Features

* **Excel-to-Database Importer (`import_yarns.py`)**: Reads multi-sheet `.xlsx` workbooks (`Yarn_Table` plus lookup tabs such as `Brand_Lookup`, `Content_Lookup`, `Yarn_Weight_Lookup`, `ColorFamily_Lookup`, `ColorTags_Lookup`, and hook/needle lookup tabs), upserts normalized entities, deduplicates shared yarn lines, parses fiber percentages and color tags, and converts hex colors into CIELAB (`L*`, `a*`, `b*`) coordinates.
* **Perceptual Color Matching (`deps.py`)**: Implements **CIEDE2000** (`ciede2000`, with a `delta_e_76` alias for backwards compatibility) so colorway distance rankings reflect human color perception accurately across neutrals, heathers, blues/violets, and saturated shades.
* **Search, Comparison & AI Palette Endpoints (`main.py` / `routers/`)**:
  * `GET /yarns/search` — Filter by brand, weight number or name, fiber content (with optional minimum percentage), crochet hook size (`mm`), style, color family, color tags, brand colorway name, color description, undertone/shade, keyword query (`q`), and target hex color (`hex` + optional `max_delta_e`).
  * `GET /yarns/brand/{brand_name}` — Look up colorways for a brand validated against the `brands` lookup table.
  * `POST /yarns/ai-palette` — Generate cohesive theme palettes via OpenRouter (e.g., `openai/gpt-4o-mini`), snap target hex colors to catalog yarns, enforce theme validation and per-IP rate limiting, and return comparison IDs.
  * `/compare` — Side-by-side comparison view backed by selected colorway IDs (`yarnapi_compare_ids`).
  * `GET /lookups` — Return available filter options for frontend dropdowns.
  * `GET /health` — Lightweight service status check.
* **Session-Authenticated Admin Endpoints (`/api/admin/*`)**: Supports `/api/admin/session`, `/api/admin/login`, `/api/admin/logout`, and `/api/admin/colorways/{id}` for editing colorway names, hex swatches, color families, and tags.
* **Browser Search & Palette UI (`static/index.html`)**: Filter form with lookup-backed dropdowns, live color picker and quick/catalog swatch popover, AI Theme Palette Suggester with built-in and `localStorage`-persisted custom preset chips, floating selection dock, admin edit modal, and a results table showing square hex color swatches alongside SKU, colorway code, pricing, weight, hook/needle and gauge specs, care instructions, net weight, and length.

## Project Structure

YarnAPI/
├── import_yarns.py     # SQLAlchemy models, CIELAB conversion, and Excel importer
├── schemas.py          # Pydantic v2 API response models
├── deps.py             # DB engine/session, admin auth, tag sync, and CIEDE2000 helper
├── main.py             # FastAPI application, search/lookup/AI palette routes, and static mount
├── routers/            # Route modules (public search/palette, admin colorway endpoints)
├── static/
│   └── index.html      # Browser search UI, AI Theme Palette Suggester, and admin modal
├── pyproject.toml      # Project dependencies and environment configuration
├── requirements.txt    # Pip-installable dependency list
└── .gitignore
