# LIP: Maharashtra Assembly Q&A PDF → SQL

Batch-extracts Maharashtra Legislative Assembly (`महाराष्ट्र विधानसभा`) starred and unstarred question-and-answer bulletins into a relational SQL database. It provides a CLI batch runner and a web dashboard/API with search and export.

## Quick start

```bash
brew install tesseract tesseract-lang          # needs the `mar` + `eng` traineddata
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

# batch-ingest a folder (skips files already ingested, matched by SHA-256)
.venv/bin/python -m lip ingest /Users/shivam/Desktop/Claude/PDF-RAG-LIP/ --workers 2

# query / export
.venv/bin/python -m lip search --party BJP --department आरोग्य --full
.venv/bin/python -m lip export --format xlsx --out questions.xlsx --date-from 2026-03-01

# web dashboard + JSON API  →  http://127.0.0.1:8000  (OpenAPI docs at /docs)
.venv/bin/python -m lip serve
```

Database: `LIP_DATABASE_URL` (default `sqlite:///lip.db`). PostgreSQL and MySQL work unchanged, for example
`postgresql+psycopg://user:pw@host/db` or `mysql+pymysql://user:pw@host/db?charset=utf8mb4`. Install the matching driver.

## How extraction works

The reference bulletins are MS Word exports that use legacy Devanagari fonts (Kokila / DVBW-TTYogesh) with **broken ToUnicode maps**. For example, `पहिले अधिवेशन` extracts as `पवहले अवधिेशन`, and व/क/ज all collapse to `ि`. That mapping is lossy, so no character table can repair it. The pipeline (`lip/extract.py`) handles it as follows:

1. **Garble detection.** It measures how often a vowel sign appears where Unicode forbids one (`garble_score`). Clean PDFs use the text layer directly. Garbled PDFs switch to hybrid OCR, and PDFs with no text layer (scans) use pure OCR.
2. **Hybrid OCR.** Tesseract (`mar+eng`) OCRs each page. Every OCR word is assigned to the **text-layer line** whose box contains it, so reading order, line breaks and indentation come from the PDF itself.
3. **Trusted-token repair.** The garbled layer is still exact for digits, Latin words, `*` markers, quotes and `-----` rules, so these overwrite OCR's guesses: token by token when tokenization agrees, otherwise by count. Lines that disagree with the text layer (digit/Latin/word-count/length mismatch) are re-OCR'd with alternative settings (single-line mode, `mar`-only, higher DPI), and the best-agreeing candidate is kept.
4. **Tables.** Tables are detected from the vector grid (`find_tables`), OCR'd cell by cell, emitted as Markdown, and merged when they continue onto the next page.
5. **Parsing** (`lip/parser.py`). The parser reads the header block (assembly, session, list type, date in Gregorian and Shaka calendars, declared count) and the question blocks `(n) * NNNNN`. It splits subject, MLA(s) and constituency, `सन्माननीय <dept> मंत्री`, sub-questions, `minister :` and the answer, up to the `-----` separator. It also strips the footer and checks the declared count against the parsed count.
6. **Enrichment** (`lip/lookup.py`). Party comes from the `mla_party_lookup` table (seeded from `data/mla_party_lookup.json`), matched by constituency with fuzzy fallback. The lookup's canonical spelling also corrects OCR slips in names (`बरुण` → `वरुण`); the raw OCR name is kept in `question_mlas.mla_name_raw`. Unmapped MLAs get `"Unknown"`.
7. **Validation** (`lip/schemas.py`). A strict Pydantic model runs before every write: ASCII question numbers, `Starred|Unstarred`, at least one MLA, and no length caps. Completeness heuristics flag possible truncation, a missing minister and similar problems into `needs_review` / `review_notes` instead of silently writing bad data.
8. **Optional Claude pass** (`--llm`, needs `ANTHROPIC_API_KEY`). Claude (`claude-opus-5-5`, structured JSON output) compares each record with the page images and proposes OCR fixes. A **grounding guard** accepts a change only if it is nearly identical to the OCR text (≥ 92 % similarity, ±5 % length for long fields, same MLA count), so it can fix letters but cannot summarize, truncate or invent. Requests are capped by `LIP_LLM_CONCURRENCY` and `LIP_LLM_RPM`.

## Schema

| table | purpose |
|---|---|
| `sessions` | assembly + session type + date (unique) |
| `documents` | one row per PDF: SHA-256 (unique, used for skip-if-ingested), status `processing/done/error`, error text, warnings, extraction method, declared vs. parsed counts, batch id |
| `questions` | fields 1–12 (`state_and_assembly`, `session_date`, `session_type`, `official_question_number`, `question_type`, `asking_mla_name`, `mla_political_party`, `mla_constituency`, `responding_minister`, `department_or_portfolio`, `original_question`, `response_to_question`) plus subject, pages and review flags. Natural key `(session_id, question_type, official_question_number)` gives idempotent upserts. |
| `question_mlas` | one row per asking MLA (joint questions keep every co-asker) with constituency and party, so you can query per MLA or per party |
| `mla_party_lookup` | constituency → MLA → party seed table |
| `batches` | batch runs and their counters |

Indexes cover `official_question_number`, `session_date`, `question_type`, the political party columns, `department_or_portfolio`, minister, MLA name and constituency. Long texts are `TEXT` (`LONGTEXT` on MySQL).

## Party lookup

`data/mla_party_lookup.json` is seeded with the 22 MLAs in the reference bulletin, taken from the 2024 election results. **Verify and extend it** for other bulletins:

```bash
.venv/bin/python -m lip seed-parties my_full_member_list.csv   # columns: constituency,constituency_en,mla_name,party,party_short
.venv/bin/python -m lip ingest ./pdfs --force                  # re-enrich existing records
```

## API

`POST /api/upload` (multipart `files[]`, `force`, `llm`) · `POST /api/ingest-dir` `{path, recursive, force}` · `GET /api/batches/{id}` · `GET /api/documents` · `GET /api/questions?q=&party=&mla=&constituency=&department=&minister=&question_type=&date_from=&date_to=&number=&needs_review=&limit=&offset=` · `GET /api/questions/{id}` · `GET /api/facets` · `GET /api/export?format=xlsx|csv|json&<same filters>`

The server binds to `127.0.0.1` because `ingest-dir` reads local paths. Add authentication before exposing it.

Exports: xlsx has a `questions` sheet and a per-MLA `question_mlas` sheet, and text longer than Excel's 32,767-character cell limit spills into continuation columns. CSV is UTF-8 with a BOM so Excel shows Devanagari. JSON holds full records.

## Tests

```bash
.venv/bin/python -m pytest -q     # unit tests + end-to-end ground-truth test on MAR23-ASSEMBLY.pdf
```
