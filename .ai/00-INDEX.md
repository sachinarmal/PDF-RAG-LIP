# LIP: context index

> Describes commit `80abfc6` (branch `main`). It records **what the code does today, not what it should do**. Read this first, then only the layer or domain doc your task needs.

## 1. Application archetype

**A Python monolith with three faces**: a library pipeline (`lip/`), a CLI (`python -m lip …`), and a FastAPI JSON API that also serves a single static HTML dashboard. All three share one process model and one database.

- **What it does:** batch-extracts Maharashtra Legislative Assembly (महाराष्ट्र विधानसभा) starred and unstarred question-and-answer bulletin PDFs. The PDFs are Marathi/English and often have a garbled Devanagari text layer. The app stores 12 fields per question in SQL and offers search, filtering and export (xlsx/csv/json).
- **Who uses it:** one analyst on their own machine. The server binds to `127.0.0.1` and has **no authentication**.
- **Integrations:**
  - **Tesseract OCR:** a local binary called through `pytesseract`. Needs the `mar` and `eng` traineddata.
  - **Anthropic Claude API:** optional, only when the `--llm` flag or `LIP_LLM=1` is set. Lives in `lip/llm.py`.
  - **No other systems.**
- **What it does NOT have**, so don't go looking for:
  - a message queue, Celery, cron or a scheduler
  - Docker or deployment configs
  - CI/CD (there is no `.github/`)
  - a linter or formatter config
  - users, sessions or auth
  - a frontend build step or JS framework
  - migrations (Alembic)
  - a cache layer
  - websockets (the UI polls)
  - background work other than in-process threads

## 2. Technology stack

| Concern | Choice (version installed in `.venv`) |
|---|---|
| Runtime | Python 3.15.2 (`.venv/`) |
| PDF | PyMuPDF (`pymupdf`) 1.28.2: text layer, rendering, `find_tables`. `pdfplumber` 0.11.11 is in `requirements.txt` but **not imported anywhere** |
| OCR | Tesseract 5.5.4 (Homebrew) via `pytesseract`; Pillow for images |
| Validation | Pydantic 2.14.4 (`lip/schemas.py`) |
| Persistence | SQLAlchemy 2.1.9 ORM. SQLite by default (`lip.db`, WAL mode); PostgreSQL/MySQL work via URL plus a driver |
| Web | FastAPI 0.165.0 + Uvicorn 0.55.0; `python-multipart` for uploads |
| Frontend | One file, `lip/web/static/index.html`: vanilla JS and inline CSS, no build |
| Export | openpyxl 3.1.5, stdlib `csv` and `json` |
| LLM (optional) | `anthropic` SDK 2.16.0, model `claude-opus-5-5` |
| Auth | none |
| Tests | pytest 9.2.0, with `httpx` for the FastAPI TestClient |
| CI/CD | none |

**Environment variables** (all are read in `lip/config.py` `Settings`; **none is required at boot** because all have defaults):

| Var | Default | Used |
|---|---|---|
| `LIP_DATABASE_URL` | `sqlite:///<repo>/lip.db` | boot (engine) |
| `LIP_UPLOAD_DIR` | `<repo>/uploads` | web boot and uploads |
| `LIP_PARTY_LOOKUP` | `<repo>/data/mla_party_lookup.json` | boot seeding (if the table is empty) |
| `LIP_OCR_DPI` / `LIP_OCR_LANG` / `LIP_OCR_MODE` | `300` / `mar+eng` / `auto` | runtime (extraction) |
| `LIP_WORKERS` | `2` | runtime (batch concurrency) |
| `LIP_LLM`, `LIP_LLM_MODEL`, `LIP_LLM_CONCURRENCY`, `LIP_LLM_RPM` | off, `claude-opus-5-5`, `2`, `30` | runtime, LLM pass only |
| `ANTHROPIC_API_KEY` | none | runtime, read by the SDK only when the LLM pass runs |
| `OMP_THREAD_LIMIT` | set to `1` by `lip/extract.py` at import | Tesseract threading |

**Commands** (run from the repo root):

```bash
.venv/bin/python -m pytest -q                       # all tests (reference test needs tesseract + mar)
.venv/bin/python -m pytest -q tests/test_units.py   # fast unit tests
.venv/bin/python -m lip serve                       # dashboard → http://127.0.0.1:8000 (/docs = OpenAPI)
.venv/bin/python -m lip ingest <dir|pdf…> [--force] [--workers N] [--llm] [--recursive] [--ocr auto|always|never]
.venv/bin/python -m lip search [filters] [--full]
.venv/bin/python -m lip export --format xlsx|csv|json --out FILE [filters]
.venv/bin/python -m lip seed-parties [file.json|file.csv]
.venv/bin/python -m lip documents
.venv/bin/python -m lip --db sqlite:///other.db <cmd>   # any command against another DB
```

There is no build step. Setup: `brew install tesseract tesseract-lang`, then `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`.

## 3. Folder map

★ entrypoint · ◆ domain logic · ▲ data/persistence

```
PDF-RAG-LIP/
├── lip/
│   ├── __main__.py          ★ `python -m lip` → cli.main
│   ├── cli.py               ★ argparse subcommands: ingest/search/export/seed-parties/documents/serve
│   ├── web/
│   │   ├── app.py           ★ FastAPI app, all HTTP routes, lifespan boot
│   │   └── static/index.html★ the whole dashboard (HTML + CSS + JS)
│   ├── pipeline.py          ◆ orchestration: hash → extract → parse → records → (LLM) → upsert; batches
│   ├── extract.py           ◆ PDF → Lines (text layer / hybrid OCR / pure OCR, tables)  [largest file]
│   ├── parser.py            ◆ Lines → header + questions (regex + layout)
│   ├── schemas.py           ◆ Pydantic QuestionRecord/MLARecord, review heuristics
│   ├── lookup.py            ◆▲ MLA→party lookup (seed + fuzzy match)
│   ├── llm.py               ◆ optional Claude verification + grounding guard
│   ├── textnorm.py          ◆ Devanagari digits, dates, honorifics, garble score, similarity
│   ├── export.py            ◆ xlsx/csv/json serialisers
│   ├── db.py                ▲ SQLAlchemy models, engine, upserts, search, dict mapping
│   ├── config.py              env-driven Settings singleton
│   └── __init__.py            __version__
├── data/mla_party_lookup.json ▲ seed for the mla_party_lookup table (22 MLAs, unverified)
├── tests/
│   ├── test_units.py          fast unit tests (synthetic lines, temporary SQLite)
│   └── test_reference_pdf.py  ground-truth end-to-end on MAR23-ASSEMBLY.pdf (skips without tesseract)
├── MAR23-ASSEMBLY.pdf         reference bulletin (test fixture)
├── lip.db*                  ▲ local SQLite DB (git-ignored)
├── uploads/                 ▲ uploaded PDFs, one subfolder per upload (git-ignored)
├── requirements.txt, README.md, CLAUDE.md
└── .ai/                       this documentation
```

## 4. Context lookup table

| If your task is about… | Read |
|---|---|
| CLI flags, HTTP routes, boot order, background threads, dashboard behaviour | `.ai/layers/01-entrypoints.md` |
| OCR/extraction quality, garbled text, tables | `.ai/layers/02-domain-logic.md` § extract |
| Field parsing (MLA, minister, department, question/answer split, header) | `.ai/layers/02-domain-logic.md` § parser |
| Validation rules, `needs_review`, review notes | `.ai/layers/02-domain-logic.md` § schemas |
| Party enrichment, lookup seed data | `.ai/layers/02-domain-logic.md` § lookup + `.ai/layers/03-data-and-state.md` |
| Claude/LLM pass | `.ai/layers/02-domain-logic.md` § llm |
| Batch processing, skip-by-hash, concurrency | `.ai/layers/02-domain-logic.md` § pipeline |
| Tables/columns, upserts, search filters, adding a column | `.ai/layers/03-data-and-state.md` |
| Export formats | `.ai/layers/02-domain-logic.md` § export + `.ai/layers/03-data-and-state.md` |
| Frontend state, filters in the UI | `.ai/layers/01-entrypoints.md` § dashboard + `.ai/layers/03-data-and-state.md` § frontend state |
| A business area not listed | `.ai/domains/` (empty so far; create one when needed) |
