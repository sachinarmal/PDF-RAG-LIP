# CLAUDE.md

LIP turns Maharashtra Assembly Q&A bulletin PDFs (Marathi/English) into SQL rows. It is a Python monolith with a CLI, a FastAPI API and a static dashboard.

## MANDATORY WORKFLOW

**Step 1: Pre-Task Context Load.** Do this before inspecting source code.
1. Read `.ai/00-INDEX.md`.
2. Read the 3 newest entries in `.ai/CHANGELOG.md`.
3. Load ONLY the `.ai/layers/` or `.ai/domains/` doc that the index's lookup table points to for your task.

**Step 2: Code Modification**
- Check for reusable code before writing new code (see *Reuse Before You Write*).
- For a change that touches more than one file, first list the files you will touch and the helpers you will reuse.
- Stay in scope. Preserve the existing boundaries (see *Follow the Architecture*).

**Step 3: Documentation & Changelog Sync.** Do this only when code, config or tests changed.
- If routes, schemas/columns, dependencies, CLI flags or function interfaces changed, update the matching `.ai/layers/*.md` (or `.ai/domains/*.md`).
- If a business area needed deeper explanation, create `.ai/domains/<area>.md` and add it to the lookup table in `.ai/00-INDEX.md`.
- Add an entry at the **top** of `.ai/CHANGELOG.md`:
  ```
  ## [YYYY-MM-DD] - <Task Name>
  - **Scope**: <Modified files / directories>
  - **Summary**: <Brief functional summary of changes>
  - **Doc Updates**: <Which .ai/ context files were updated, or "none">
  ```

## Reuse Before You Write

- **Text and Devanagari** (`lip/textnorm.py`): `to_ascii_digits`, `to_dev_digits`, `nfc`, `clean_spaces`, `fix_common_ocr`, `parse_marathi_date`, `split_honorific`, `normalize_honorific_spacing`, `norm_key`, `similarity`, `garble_score`/`is_garbled`, `devanagari_letter_count`, `session_type_english`. Never write another digit converter or date parser.
- **OCR** (`lip/extract.py`): `best_ocr_for_region` is the only way to OCR a region. It already retries and scores against the text layer, and `repair_with_text_layer` is called inside it. Also `_render`, `_ocr_words` and `_table_markdown`.
- **DB** (`lip/db.py`):
  - `session_scope`, `write_lock`, `upsert_session` and `upsert_question` for all writes.
  - `search_questions` for every filtered read.
  - `question_to_dict` for every record serialisation (API, CLI, export).
- **Party matching** (`lip/lookup.py`): `PartyLookup.match`, `seed_lookup`, `ensure_seeded`.
- **Pipeline** (`lip/pipeline.py`): `discover_pdfs`, `file_sha256`, `run_batch`/`process_file`. The web and CLI both ingest through `run_batch`, and new entrypoints must too.
- **Export** (`lip/export.py`): add formats to `EXPORTERS`; column labels live in `FIELDS`.
- **Frontend** (`lip/web/static/index.html`): `$`, `esc` (always escape), `api()`, `params()`, `renderText()`.
- **Known duplicates. Don't add another copy:**
  - Filter plumbing exists in `cli._add_filters`/`cli._filters`, `web/app._filters` plus the `questions`/`export` signatures, `db.search_questions`, and `FILTERS` in `index.html`.
  - Honorifics are listed in both `textnorm.HONORIFICS` and `parser.HON`/`parser.MINISTER`.
  - When you change one copy, change all of them.

## Follow the Architecture

- **Layering:**
  - The entrypoints (`cli.py`, `web/app.py`) call `pipeline` / `db` / `export`.
  - `pipeline` runs `extract` → `parser` → `schemas` (via `_record`) → optional `llm` → `db`.
  - `extract` and `parser` never touch the DB.
  - `schemas.QuestionRecord` is the only gate into `db.upsert_question`.
- **Where new things go:**
  - New HTTP routes go in `lip/web/app.py`, under `/api/…`.
  - New CLI commands go in `lip/cli.py` `main()`, with lazy imports inside their branch.
  - New per-question fields: `ParsedQuestion` (parser) → `QuestionRecord` (schemas) → `Question` column + `upsert_question` field list (db) → `question_to_dict` → `export.FIELDS`.
- **Files already too big to grow:**
  - `lip/extract.py` (454 lines, fragile heuristics tuned on one PDF).
  - `lip/web/static/index.html` (HTML, CSS and JS in one file).
  - Prefer new helpers in a new module over growing these.
- **Code mirrored across boundaries that must change together:**
  - The filter lists (above).
  - The `questions.*` joined MLA strings and the `question_mlas` rows.
  - `question_to_dict` and `export.FIELDS` and `openQuestion()` in `index.html`.
- **Ask before** adding a library, a data store, a queue or scheduler, a build tool or JS framework, or Alembic.

## Keep Saved Data and Contracts Working

- There are **no migrations**: `Base.metadata.create_all` never alters existing tables. A new or renamed column will not reach an existing `lip.db` (or a Postgres/MySQL DB). Make new columns nullable or give them a default, and tell the user what `ALTER TABLE` is needed. Never silently rename a column or a `question_to_dict` key, because exports and the dashboard read those keys.
- **Natural keys are contracts:** `uq_question(session_id, question_type, official_question_number)`, `uq_session`, `documents.file_hash`, `mla_party_lookup.constituency_key`. Re-ingesting must never duplicate rows.
- **Text is never truncated, summarised or invented:**
  - Columns use `LongText`, there are no `max_length` limits on text in `QuestionRecord`, and xlsx spills past 32,767 characters.
  - Do not loosen the `llm._accept` thresholds.
  - `official_question_number` is ASCII digits only.
- **HTTP conventions:** errors use `HTTPException(status, "message")`, which returns `{"detail": "..."}`. Use 400 for bad input and 404 for an unknown id or path. List endpoints return `{"total", "items"}`. Batch starts return `{"batch_id", "files"}`.

## Prove It Works

- **Framework:** pytest. Tests live in `tests/`. Unit tests go in `tests/test_units.py` and use temporary SQLite URLs (`f"sqlite:///{tmp_path / 'x.db'}"`), never `lip.db`.
- **Commands:**
  - `.venv/bin/python -m pytest -q` runs everything.
  - `.venv/bin/python -m pytest -q tests/test_units.py` runs only the fast tests.
  - There is no lint or build step.
- **Expected output:** today the suite prints `10 passed` with 6 DeprecationWarnings from PyMuPDF/SWIG, which are third-party noise. Any new warning from `lip/` is not expected.
- **Extra tools:** `tests/test_reference_pdf.py` needs `tesseract` with `mar` and `MAR23-ASSEMBLY.pdf`, and **skips silently** without them. Report it if it was skipped.
- `tests/test_reference_pdf.py` is the ground truth (18 questions, exact field values). Any change to `extract.py` or `parser.py` must keep it green. Add assertions; never loosen existing ones.
- **Before saying "done":** run the full suite and report the pass/skip counts. For web changes, also start `.venv/bin/python -m lip serve` against a scratch DB and exercise the route or UI.

## Scope and Style

- Do only what was asked. Mention unrelated debt (see the `[AS-IS REALITY]` items in `.ai/`) instead of fixing it.
- **Python style:**
  - 4-space indents, double quotes, lines of at most 120 characters (a few existing lines are longer; don't add more).
  - `from __future__ import annotations` and type hints throughout.
  - A module docstring at the top of each file, with section banners like `# ------------- name`.
  - `@dataclass` for internal structures; Pydantic only in `schemas.py` and request bodies.
  - `log = logging.getLogger(__name__)`; no `print` outside `cli.py`.
- **JS style:** vanilla ES, 2-space indents, single quotes, template literals, no semicolon-free style.

## Safety

- Never log full question or answer text, MLA personal data or API keys. Existing logs print file names, counts and errors. The one exception is `llm.py`, which logs up to 20 "old → new" correction snippets at INFO; don't copy that pattern.
- **New routes:**
  - Validate request bodies with a Pydantic model (like `DirRequest`).
  - Validate uploads the way `upload` does (`_SAFE` filename, `.pdf` suffix, `%PDF` header).
  - Build file paths only from sanitised names under `settings.upload_dir`. Never join raw user input to a path.
- `/api/ingest-dir` reads arbitrary local paths and there is no auth. Keep the default bind at `127.0.0.1`.
- Secrets come only from environment variables (`ANTHROPIC_API_KEY`, credentials inside `LIP_DATABASE_URL`). Never commit `.env`. Never make live, billed Claude calls in tests.

## Styling (dashboard)

- Use the CSS custom properties defined in `:root` in `index.html`: `--bg --panel --ink --muted --line --accent --accent-2 --ok --warn --bad --chip`. Each has a dark-mode override in `@media (prefers-color-scheme: dark)`.
- Raw hex colours are allowed only in those `:root` blocks.
- Reuse the existing classes: `.card`, `.chip`, `.muted`, `.small`, `.row`, `.filters`, `.bar`, `.ghost` (button), `.warn`, and the status classes `st-<status>`.
- There is no icon library. The page uses Unicode glyphs (`●`, `‹`, `›`); don't add icon fonts or a CDN.
- Always pass dynamic text through `esc()` before putting it in `innerHTML`.

## Environment

- Use `.venv/bin/python` (Python 3.15). Tesseract comes from Homebrew (`brew install tesseract tesseract-lang`); check that `tesseract --list-langs` includes `mar`.
- `lip.db` at the repo root is the user's **real** data. For experiments use `--db sqlite:///<scratch>/x.db` or `LIP_DATABASE_URL=…`, and a scratch `LIP_UPLOAD_DIR`.
- To check UI changes, run `.venv/bin/python -m lip --db sqlite:///<scratch>/x.db serve --port 8001`, ingest `MAR23-ASSEMBLY.pdf` from the Folder card, and open http://127.0.0.1:8001. Ingesting one file takes about 30 s because of OCR.
