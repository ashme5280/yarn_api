# YarnAPI

A searchable yarn catalog API and web interface built with **FastAPI**, **SQLAlchemy**, and **PostgreSQL** (with SQLite support for local development), featuring normalized lookup tables, multi-sheet Excel workbook import/upsert logic, perceptual color matching via **CIEDE2000**, AI theme palette generation via **OpenRouter**, side-by-side yarn comparison, shareable palette links, a member/admin community palette gallery with moderation & audit logs, moderated project photo uploads (Cloudflare R2), HMAC-signed handoff links to **Pattern_Generator**, and session-authenticated admin management.

## Features

* **Excel-to-Database Importer (`import_yarns.py`)**: Reads multi-sheet `.xlsx` workbooks (`Yarn_Table` plus lookup tabs such as `Brand_Lookup`, `Content_Lookup`, `Yarn_Weight_Lookup`, `ColorFamily_Lookup`, `ColorTags_Lookup`, and hook/needle lookup tabs), upserts normalized entities, deduplicates shared yarn lines, parses fiber percentages and color tags, converts hex colors into CIELAB (`L*`, `a*`, `b*`) coordinates, imports `models.palettes` after `Base` is defined, and exposes `create_all_tables()` so palette tables (`palette_tags`, `shared_palettes`, `shared_palette_items`, `shared_palette_tags`, and `shared_palette_reactions`) are created cleanly.
* **Perceptual Color Matching (`deps.py`)**: Implements **CIEDE2000** (`ciede2000`, with a `delta_e_76` alias for backwards compatibility) so colorway distance rankings reflect human color perception accurately across neutrals, heathers, blues/violets, and saturated shades.
* **Search, Comparison, Sharing & Community Gallery Endpoints (`main.py` / `routers/`)**:
  * `GET /yarns/search` — Filter by brand, weight number or name, fiber content (with optional minimum percentage), crochet hook size (`mm`), style, color family, color tags, brand colorway name, color description, undertone/shade, keyword query (`q`), and target hex color (`hex` + optional `max_delta_e`).
  * `GET /yarns/brand/{brand_name}` — Look up colorways for a brand validated against the `brands` lookup table.
  * `POST /yarns/ai-palette` — Generate cohesive theme palettes via OpenRouter (e.g., `openai/gpt-4o-mini`), snap target hex colors to catalog yarns, enforce theme validation and per-IP rate limiting, and return comparison IDs.
  * `/compare` (`compare.html`) — Side-by-side comparison view backed by selected colorway IDs (`yarnapi_compare_ids`) with live tag search, selected-tag summary, and an explicit gallery opt-in checkbox (`is_public_gallery`) so users can create a direct share link alone or also publish to the Community Gallery.
  * `GET /api/palettes/tags` — Return curated palette vibe tags and singular color tags (`groups`, `palette_tags`, `color_tags`, and `curated`).
  * `POST /api/palettes` — Create a shareable palette link (`/palette/{share_slug}`) and optionally list it in the Community Gallery (`is_public_gallery=true`) with optional anonymous authorship (`is_anonymous`) and validated curated tags.
  * `GET /api/palettes/share/{share_slug}` — Fetch a shared palette by slug (blocks hidden palettes with `404` for non-admin callers).
  * `GET /api/palettes/gallery` — List public gallery palettes for Member and Admin tiers with multi-tag filtering (`tag`), title search (`q`), `pinned_only`, and `newest`/`popular` sorting; non-admins only see non-hidden palettes.
  * `GET /api/palettes/{palette_id}/export` — Export a palette as `json`, `css`, or `csv`; supports `X-Service-Key` handoff reads for `Pattern_Generator` and rejects hidden palettes with `404` for non-admin callers.
  * `POST /api/palettes/{palette_id}/handoff-url` — Mint a short-lived HMAC-SHA256 handoff URL (`handoff.py`) to import a palette into `Pattern_Generator`; rejects hidden palettes with `404` for non-admin callers.
  * `POST /api/palettes/{palette_id}/react` — Toggle `heart` (`❤️`) or `crochet_hook` (`📌`) reactions for Members and Admins.
  * `POST /api/palettes/{palette_id}/tags` — Add custom community tags to a gallery palette.
  * `/palettes` (`static/palettes.html`) — Member and Admin community palette gallery with live tag search, multi-tag filtering, title search, sorting, clickable tag chips, custom tag forms, `❤️` / `📌` reactions, and admin moderation/audit-log modals.
  * `/palette/{share_slug}` (`static/palette_share.html`) — Shareable palette viewer with swatch strip, comparison link, and admin moderation/audit-log controls when signed in as Admin.
  * `GET /lookups` — Return available filter options for frontend dropdowns.
  * `GET /health` — Lightweight service status check.
* **Moderated Project Photos (`routers/palettes.py` + Cloudflare R2)**:
  * `GET /api/palettes/{palette_id}/photos` — Return approved project photos (plus pending items for admins and a member's own pending/rejected uploads).
  * `POST /api/palettes/{palette_id}/photos` — Upload JPEG, PNG, or WebP photos (up to 5 MB) to R2 (`pending/` for members, `approved/` for admins).
  * `POST /api/palette-photos/{photo_id}/approve` & `/reject` — Admin-only moderation that promotes pending R2 objects to `approved/`.
  * `DELETE /api/palette-photos/{photo_id}` — Owner or admin deletion that removes the stored R2 object or local upload file.
* **Session-Authenticated Admin & Moderation Endpoints (`/api/admin/*`)**:
  * Supports `/api/admin/session`, `/api/admin/login`, `/api/admin/logout`, and `/api/admin/colorways/{id}` for editing colorway names, hex swatches, color families, and tags.
  * `PATCH /api/admin/palettes/{palette_id}` — Admin-only title editing, gallery hide/unhide (`is_hidden`), and author redaction (`is_anonymous`), writing a diff to `palette_moderation_logs` and structured `admin_palette_moderation` logs.
  * `GET /api/admin/palettes/{palette_id}/audit-log` — Admin-only paginated moderation history (`limit`, `offset`) for a palette.
* **Browser Search & Palette UI (`static/index.html`, `compare.html`, `static/palettes.html`, `static/palette_share.html`)**: Filter form with lookup-backed dropdowns, live color picker and quick/catalog swatch popover, AI Theme Palette Suggester with built-in and `localStorage`-persisted custom preset chips, floating selection dock, admin edit modal, and a results table showing square hex color swatches alongside SKU, colorway code, pricing, weight, hook/needle and gauge specs, care instructions, net weight, and length.

## Project Structure

```text
YarnAPI/
├── import_yarns.py        # SQLAlchemy models, CIELAB conversion, create_all_tables(), and Excel importer
├── handoff.py             # HMAC-SHA256 signing & verification helpers for Pattern_Generator handoffs
├── models/
│   └── palettes.py        # PaletteTag, SharedPalette, SharedPaletteItem, SharedPaletteTag, SharedPaletteReaction
├── schemas.py             # Pydantic v2 API response models
├── deps.py                # DB engine/session, tier/admin auth, tag sync, and CIEDE2000 helper
├── palette_and_color_tags.py
│                          # Curated palette vibe tags and singular color tags
├── main.py                # FastAPI application, search/lookup/AI palette routes, and static mount
├── routers/
│   └── palettes.py        # Sharing, gallery, export, handoff, R2 photos, moderation & audit-log routes
├── static/
│   ├── index.html         # Browser search UI, AI Theme Palette Suggester, and admin modal
│   ├── palettes.html      # Member/Admin community palette gallery, reactions & admin modals
│   └── palette_share.html # Shareable palette viewer with admin moderation & audit-log dialog
├── compare.html           # Side-by-side comparison view & palette share/gallery publisher
├── pyproject.toml         # Project dependencies and environment configuration
├── requirements.txt       # Pip-installable dependency list (stdlib logging needs no entry)
└── .gitignore
```

## Setup & Database Initialization

1. Install dependencies in your environment (for example with `uv` or `pip`):
   ```bash
   uv sync
   ```
2. Configure environment variables as needed:
   * Palette handoff & service auth: `PALETTE_HANDOFF_SECRET`, `YARNAPI_SERVICE_KEY`, `PATTERN_GEN_URL`
   * Cloudflare R2 photo storage: `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET_NAME`, `R2_PUBLIC_BASE_URL`
3. Ensure database tables exist (including `palette_tags`, `shared_palette*`, `shared_palette_photos`, and `palette_moderation_logs`):
   ```bash
   uv run python -c "from import_yarns import create_all_tables; create_all_tables()"
   ```
   Or apply the `palette_moderation_logs` table via Alembic / SQL if you manage schema migrations separately.
4. Import workbook data as needed:
   ```bash
   uv run python import_yarns.py
   ```
