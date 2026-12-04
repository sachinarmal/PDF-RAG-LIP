# CLAUDE.md

LIP extracts Maharashtra Legislative Assembly (Marathi/English) starred and unstarred Q&A bulletin PDFs into a SQL database. It has a CLI batch runner and a FastAPI dashboard. See README.md for user-facing docs.

## Commands

```bash
.venv/bin/python -m pytest -q                       # all tests (~1 min; the reference test OCRs MAR23-ASSEMBLY.pdf)
.venv/bin/python -m pytest -q tests/test_units.py   # fast unit tests only
.venv/bin/python -m lip ingest <dir|file> [--force] [--workers 2] [--llm] [--ocr auto|always|never]
.venv/bin/python -m lip search --minister "आबिटकर" --full
.venv/bin/python -m lip export --format xlsx|csv|json --out FILE
.venv/bin/python -m lip serve                       # http://127.0.0.1:8000, OpenAPI at /docs
.venv/bin/python -m lip --db sqlite:///scratch.db … # point any command at another DB
```

Always use `.venv/bin/python`. System Tesseract (`/opt/homebrew/bin`) must have the `mar` and `eng` traineddata.

## Layout (pipeline order)

- `lip/extract.py`: PDF → `ExtractedDocument` (list of `Line` with page, bbox, `kind` = text|table|separator). Chooses text-layer, hybrid-ocr or pure ocr per document.
- `lip/parser.py`: lines → `ParsedDocument` (header + `ParsedQuestion`s). Regex and layout based.
- `lip/schemas.py`: Pydantic `QuestionRecord` / `MLARecord`. Strict validation plus `needs_review`/`review_notes`.
- `lip/lookup.py`: MLA → party enrichment from the `mla_party_lookup` table, seeded from `data/mla_party_lookup.json`.
- `lip/pipeline.py`: hashing, skip-if-ingested, per-file isolation, concurrent `run_batch`, optional LLM pass.
- `lip/db.py`: SQLAlchemy 2.0 models, upserts, `search_questions`, `question_to_dict`.
- `lip/llm.py`: optional Claude verification with a grounding guard.
- `lip/export.py`, `lip/cli.py`, `lip/web/app.py`, `lip/web/static/index.html` (vanilla JS, no build step).
- `lip/textnorm.py`: Devanagari digits, dates, honorifics, garble detection, similarity.

## Things that are not obvious

- **The reference PDFs have a broken ToUnicode map.** Their Word legacy fonts (Kokila / DVBW-TTYogesh) make the text layer garbled and lossy: व/क/ज all become `ि`, and `पहिले` becomes `पवहले`. Never try to fix this with a character mapping table. `garble_score` > 0.02 switches the document to hybrid OCR.
- **Hybrid OCR takes the text layer's trusted tokens.** Digits, Latin words, `*`, quotes and `-----` overwrite OCR output (`repair_with_text_layer`, `_compose_token`). Lines that disagree are re-OCR'd with alternative settings, and `best_ocr_for_region` keeps the best-scoring candidate. Repair tweaks easily regress other lines: after any change to `extract.py`, run the full reference test and diff the extracted text of the whole document. Known traps: `ENT/नेत्ररोग`, `विशेषत:`, `रुग्णालयात`, curly quotes OCR'd as `*`/`?`.
- **Tables** come from `page.find_tables()`, are OCR'd cell by cell, and are emitted as Markdown inside `response_to_question`. Tables that continue onto the next page are merged. OCR masks out table regions.
- **Text must never be truncated, summarized or invented.** There are no length caps anywhere: columns are TEXT (LONGTEXT on MySQL), and the xlsx export spills into continuation columns. The LLM pass may only fix characters. Its guard requires ≥0.92 similarity and ±5% length on long fields, and an unchanged MLA count. Do not loosen these limits.
- **Question numbers are stored as ASCII digits**, and the schema rejects Devanagari digits. Raw text is kept alongside (e.g. `session_date_raw`, `mla_name_raw`).
- **Question type** comes from the header list title (तारांकित/अतारांकित) first, then from the `*` marker.
- **Idempotency:** a document is skipped when its SHA-256 has already been ingested, unless `--force`. Questions upsert on `(session_id, question_type, official_question_number)`, and an upsert replaces that question's MLA rows. Re-running must never create duplicates.
- **Party lookup** matches by constituency (exact normalized key, then fuzzy ≥0.85) with a name sanity check. The canonical name corrects OCR slips. Anything unmatched gets `"Unknown"`. The seed JSON covers only the 22 MLAs in the reference bulletin and is unverified.
- **SQLite** runs in WAL mode with foreign keys on, and writes go through `write_lock`. Keep code portable across SQLite, PostgreSQL and MySQL (no dialect-specific SQL outside `db.py`).
- **Batch progress** (`BATCHES` in `pipeline.py`) is in memory only. The `batches` table holds the counters.
- **Concurrency:** `OMP_THREAD_LIMIT=1` is set for Tesseract. Page workers = `max(2, 8 // workers)`.

## Testing expectations

- `tests/test_reference_pdf.py` is the ground truth: 18 questions with exact field values. It must stay green. When the parser or extractor changes, add assertions there rather than loosening existing ones.
- Only one real bulletin (starred) has been tested. Unstarred lists are covered only by the synthetic test in `tests/test_units.py`. When adding a new PDF format, add a fixture and ground-truth assertions.

## Conventions

- Python 3.15, type hints, dataclasses for internal structures, Pydantic only at the validation boundary.
- Config comes only from `LIP_*` environment variables (`lip/config.py`). Do not hard-code paths.
- Default Claude model: `claude-opus-5-5` (`LIP_LLM_MODEL`). Never make live, billed API calls in tests.
- The server binds to 127.0.0.1 and has no authentication, because `/api/ingest-dir` reads local paths. Do not change the default bind address.
- Do not commit `lip.db*`, `uploads/`, exports or `.venv` (see `.gitignore`).
