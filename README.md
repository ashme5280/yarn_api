# YarnAPI

A searchable yarn catalog API and web interface built with **FastAPI**, **SQLAlchemy**, and **PostgreSQL** (with SQLite support for local development), featuring normalized lookup tables, multi-sheet Excel workbook import/upsert logic, perceptual color matching via **CIEDE2000**, AI theme palette generation via **OpenRouter**, side-by-side yarn comparison, shareable palette links, a member/admin community palette gallery with searchable tags and reactions, and session-authenticated admin management.

## Features

* **Excel-to-Database Importer (`import_yarns.py`)**: Reads multi-sheet `.xlsx` workbooks (`Yarn_Table` plus lookup tabs such as `Brand_Lookup`, `Content_Lookup`, `Yarn_Weight_Lookup`, `ColorFamily_Lookup`, `ColorTags_Lookup`, and hook/needle lookup tabs), upserts normalized entities, deduplicates shared yarn lines, parses fiber percentages and color tags, converts hex colors into CIELAB (`L*`, `a*`, `b*`) coordinates, imports `models.palettes` after `Base` is defined, and exposes `create_all_tables()` so palette tables (`palette_tags`, `shared_palettes`, `shared_palette_items`, `shared_palette_tags`, and `shared_palette_reactions`) are created cleanly.
* **Perceptual Color Matching (`deps.py`)**: Implements **CIEDE2000** (`ciede2000`, with a `delta_e_76` alias for backwards compatibility) so colorway distance rankings reflect human color perception accurately across neutrals, heathers, blues/violets, and saturated shades.
* **Search, Comparison, Sharing & Community Gallery Endpoints (`main.py` / `routers/`)**:
  * `GET /yarns/search` — Filter by brand, weight number or name, fiber content (with optional minimum percentage), crochet hook size (`mm`), style, color family, color tags, brand colorway name, color description, undertone/shade, keyword query (`q`), and target hex color (`hex` + optional `max_delta_e`).
  * `GET /yarns/brand/{brand_name}` — Look up colorways for a brand validated against the `brands` lookup table.
  * `POST /yarns/ai-palette` — Generate cohesive theme palettes via OpenRouter (e.g., `openai/gpt-4o-mini`), snap target hex colors to catalog yarns, enforce theme validation and per-IP rate limiting, and return comparison IDs.
  * `/compare` (`compare.html`) — Side-by-side comparison view backed by selected colorway IDs (`yarnapi_compare_ids`) with live tag search, selected-tag summary, and an explicit gallery opt-in checkbox (`is_public_gallery`) so users can create a direct share link alone or also publish to the Community Gallery.
  * `GET /api/palettes/tags` — Return curated palette vibe tags and singular color tags (`groups`, `palette_tags`, `color_tags`, and `curated`).
  * `POST /api/palettes` — Create a shareable palette link (`/palette/{share_slug}`) and optionally list it in the Community Gallery (`is_public_gallery=true`) with validated curated tags.
  * `GET /api/palettes/share/{share_slug}` — Fetch a shared palette by slug.
  * `GET /api/palettes/gallery` — List public gallery palettes for Member and Admin tiers with multi-tag filtering (`tag`), title search (`q`), and `newest`/`popular` sorting.
  * `POST /api/palettes/{palette_id}/react` — Toggle `heart` (`❤️`) or `crochet_hook` (`📌`) reactions for Members and Admins.
  * `POST /api/palettes/{palette_id}/tags` — Add custom community tags to a gallery palette.
  * `/palettes` (`static/palettes.html`) — Member and Admin community palette gallery with live tag search, multi-tag filtering, title search, sorting, clickable tag chips, custom tag forms, and `❤️` / `📌` reactions.
  * `GET /lookups` — Return available filter options for frontend dropdowns.
  * `GET /health` — Lightweight service status check.
* **Session-Authenticated Admin Endpoints (`/api/admin/*`)**: Supports `/api/admin/session`, `/api/admin/login`, `/api/admin/logout`, and `/api/admin/colorways/{id}` for editing colorway names, hex swatches, color families, and tags.
* **Browser Search & Palette UI (`static/index.html`, `compare.html`, `static/palettes.html`)**: Filter form with lookup-backed dropdowns, live color picker and quick/catalog swatch popover, AI Theme Palette Suggester with built-in and `localStorage`-persisted custom preset chips, floating selection dock, admin edit modal, and a results table showing square hex color swatches alongside SKU, colorway code, pricing, weight, hook/needle and gauge specs, care instructions, net weight, and length.

## Project Structure

```text
YarnAPI/
├── import_yarns.py        # SQLAlchemy models, CIELAB conversion, create_all_tables(), and Excel importer
├── models/
│   └── palettes.py        # PaletteTag, SharedPalette, SharedPaletteItem, SharedPaletteTag, SharedPaletteReaction
├── schemas.py             # Pydantic v2 API response models
├── deps.py                # DB engine/session, tier/admin auth, tag sync, and CIEDE2000 helper
├── palette_and_color_tags.py
│                          # Curated palette vibe tags and singular color tags
├── main.py                # FastAPI application, search/lookup/AI palette routes, and static mount
├── routers/               # Route modules (palette sharing/gallery, admin colorway endpoints)
├── static/
│   ├── index.html         # Browser search UI, AI Theme Palette Suggester, and admin modal
│   └── palettes.html      # Member/Admin community palette gallery with tag search & reactions
├── compare.html           # Side-by-side comparison view & palette share/gallery publisher
├── pyproject.toml         # Project dependencies and environment configuration
├── requirements.txt       # Pip-installable dependency list
└── .gitignore
```

## Setup & Database Initialization

1. Install dependencies in your environment (for example with `uv` or `pip`):
   ```bash
   uv sync
   ```
2. Ensure database tables exist (including `palette_tags` and `shared_palette*` tables):
   ```bash
   uv run python -c "from import_yarns import create_all_tables; create_all_tables()"
   ```
3. Import workbook data as needed:
   ```bash
   uv run python import_yarns.py
   ```
