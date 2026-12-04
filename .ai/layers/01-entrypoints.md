# Layer 1: Entrypoints

All the ways execution enters the system. Code is cited as `file` + symbol.

## Process boot

### CLI: `python -m lip …`
1. `lip/__main__.py` calls `lip/cli.py` `main()`.
2. Importing `lip/config.py` builds the module-level `settings = Settings()`. Environment variables are read **once, at import**.
3. `main()` parses arguments and configures `logging.basicConfig` (`-v` gives DEBUG). `--db` **mutates** `settings.database_url`. `ingest --ocr` mutates `settings.ocr_mode`.
4. Each subcommand imports its modules lazily inside the `if a.cmd == …` branch.
5. The DB engine and tables are created on first use by `lip/db.py` `get_engine()`, which calls `Base.metadata.create_all`.

`[AS-IS REALITY]` The CLI configures itself by overwriting fields on the global `settings` singleton instead of passing values down. Anything that reads `settings` later sees the override. `lip/llm.py` `_limiter` is built from `settings` **at import**, so later changes to the LLM rate settings do not reach it.

### Web: `python -m lip serve`
1. `cli.main` runs `uvicorn.run("lip.web.app:app", host=127.0.0.1, port=8000)`. `--host` and `--port` are flags.
2. `lip/web/app.py` `lifespan()` runs, in this order:
   1. `get_engine()`, which creates the tables.
   2. `ensure_seeded(settings.party_lookup_path)`, which seeds `mla_party_lookup` only if the table is empty.
   3. Creates `settings.upload_dir`.
3. `/static` is mounted with `StaticFiles(directory=STATIC)`.
- **Middleware:** none. There is no CORS, auth, GZip or custom exception handler.
- Errors are FastAPI's default `HTTPException`, which returns JSON `{"detail": "<message>"}`.

`[AS-IS REALITY]` The version string `"1.0.0"` is hard-coded in `FastAPI(..., version="1.0.0")` and duplicates `lip/__init__.py` `__version__`.

## CLI subcommands (`lip/cli.py` `main`)

| Command | Does | Calls |
|---|---|---|
| `ingest inputs… [--workers] [--force] [--llm] [--recursive/-r] [--ocr]` | batch processing; prints a per-file `show()` line; exit code 1 if any file failed | `pipeline.discover_pdfs`, `pipeline.run_batch(on_result=show)` |
| `search [filters] [--limit 20] [--full]` | prints records | `db.search_questions`, `db.question_to_dict` |
| `export [filters] --format --out` | writes a file | `db.search_questions(limit=None)`, `export.EXPORTERS` |
| `seed-parties [file]` | upserts the lookup table (JSON or CSV) | `lookup.seed_lookup` |
| `documents` | lists `Document` rows | `db.Document` |
| `serve [--host] [--port]` | runs uvicorn | `lip.web.app:app` |

Filter flags are defined in `_add_filters()` and mapped to keyword arguments in `_filters()`.

## HTTP routes (`lip/web/app.py`)

There is no auth on any route.

| Method | Path | Handler | Notes |
|---|---|---|---|
| GET | `/` | `index` | serves `static/index.html` |
| GET | `/static/*` | StaticFiles mount | |
| GET | `/api/health` | `health` | `{ok, database: <dialect>, llm_enabled}` |
| POST | `/api/upload` | `upload` | multipart `files[]`, `force`, `llm`. Filename sanitised with `_SAFE`, must end `.pdf` and start with `%PDF`, otherwise **400**. Saved under `upload_dir/<12-hex>/`. Starts a batch via `_start` and returns `{batch_id, files}` |
| POST | `/api/ingest-dir` | `ingest_dir` | JSON body `DirRequest{path, recursive, force, llm}`. Missing path gives **404**, no PDFs gives **400**. **Reads any local path** |
| GET | `/api/batches/{batch_id}` | `batch_status` | in-memory `BATCHES` first, then the `batches` table plus its documents; **404** if unknown |
| GET | `/api/batches` | `batches` | latest `limit` (default 20) batch rows |
| GET | `/api/documents` | `documents` | every `Document`, newest first |
| GET | `/api/questions` | `questions` | filters plus `sort`, `desc`, `limit` (≤500, default 50), `offset`, `full`; returns `{total, items}` |
| GET | `/api/questions/{qid}` | `question` | full record; **404** if not found |
| GET | `/api/facets` | `facets` | distinct parties, departments, ministers and dates, plus counts |
| GET | `/api/export` | `export` | `format=xlsx|csv|json` (otherwise **400**) plus filters; attachment `assembly_questions.<fmt>` |

The filter query parameters are `q, party, mla, constituency, department, minister, question_type, date_from, date_to, number, document_id, needs_review`. `_filters()` in `app.py` turns them into keyword arguments for `db.search_questions`.

`[AS-IS REALITY]` The filter list is written out **five times**:
- `db.search_questions` signature
- `app.questions` signature
- `app.export` signature
- `app._filters`
- `cli._add_filters`/`cli._filters`

Plus the `FILTERS` array in `index.html`. Adding a filter means touching all of them. There is no shared filter model.

`[AS-IS REALITY]` `upload` reads each whole file into memory (`await f.read()`) with no size limit. Upload folders are never cleaned up.

## Background work

- **Batch threads:** `app._start()` creates a `uuid4` batch id, registers a `BatchProgress` in `pipeline.BATCHES`, and starts `threading.Thread(target=run_batch, daemon=True)`. Inside `run_batch`:
  - files run on a `ThreadPoolExecutor(workers)`
  - each file's pages run on a nested `ThreadPoolExecutor(page_workers)` in `extract.extract_pdf`
  - `page_workers = max(2, 8 // workers)`
- `[AS-IS REALITY]` These are daemon threads. Stopping the server mid-batch kills them, and the affected `Document` rows stay `status="processing"`. The next ingest re-processes them, because skipping only happens for `status == "done"`. In-memory `BATCHES` progress is lost on restart. `/api/batches/{id}` then falls back to the DB row, which may still say `running`.
- **Timers, cron, signals, jobs:** none. The dashboard polls instead (below).

## Dashboard (`lip/web/static/index.html`)

There is no router; it is one page with two tabs (`data-tab="records"` and `data-tab="docs"`).

- **Upload card:** drop zone `#drop` and file input `#file`, with checkboxes `#force` and `#llm`. `#uploadBtn` sends `POST /api/upload`, then `watchBatch(id)`.
- **Folder card:** `#dir` and `#rec`. `#dirBtn` sends `POST /api/ingest-dir`.
- **Batch card:** `watchBatch()` polls `GET /api/batches/{id}` every 1.5 s until `status !== 'running'`, then reloads facets, rows and docs.
- **Records tab:**
  - Filter inputs `#f-<name>` for each name in `FILTERS`.
  - `loadRows()` calls `GET /api/questions` (page size `PAGE`), pages with `#prev`/`#next`, and opens a detail dialog with `openQuestion(id)` (`GET /api/questions/{id}`).
  - `renderText()` renders paragraphs and Markdown pipe tables, escaping everything with `esc()`.
  - Export buttons (`[data-export]`) navigate to `/api/export?…`.
- **Documents tab:** `loadDocs()` calls `GET /api/documents`.
- **On load:** `loadFacets()` (`GET /api/facets`) fills the party, department and minister selects and the header stats. Then `loadRows()` runs.

## Tests as entrypoints

- `tests/test_units.py` calls the library functions directly and uses temporary SQLite URLs (`tmp_path`).
- `tests/test_reference_pdf.py` calls `pipeline.run_batch([PDF], workers=1, db_url=<tmp>)`. It is skipped if the PDF or `tesseract` is missing.
