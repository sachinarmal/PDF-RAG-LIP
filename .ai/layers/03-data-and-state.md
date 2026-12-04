# Layer 3: Data and state

## Where data lives

| Store | What | Defined by |
|---|---|---|
| SQL database (`settings.database_url`; default SQLite `lip.db` at the repo root) | everything that persists | `lip/db.py` models |
| `uploads/<12-hex>/` | PDFs received through `POST /api/upload` | `lip/web/app.py` `upload` |
| `data/mla_party_lookup.json` | seed for the `mla_party_lookup` table | `lip/lookup.py` `seed_lookup` |
| Process memory | live batch progress, `pipeline.BATCHES: dict[str, BatchProgress]` | `lip/pipeline.py` |

## Engine and sessions (`lip/db.py`)

- `get_engine(url)` caches one engine per URL in `_engines` and runs `Base.metadata.create_all`. On SQLite it also sets `check_same_thread=False`, `timeout=60`, `PRAGMA foreign_keys=ON` and `PRAGMA journal_mode=WAL` on every connection.
- `session_scope(url)` is a context manager that commits on success and rolls back on an exception. It uses `expire_on_commit=False`, so ORM objects stay readable after the `with` block.
- `write_lock` is a module-level `threading.RLock`. All writes in `pipeline.process_file` and `pipeline.run_batch` hold it, because SQLite allows only one writer. Reads do not take it.
- `LongText = Text().with_variant(mysql.LONGTEXT(), "mysql")` is used for long texts so nothing is truncated on MySQL.

## Schema

```
batches (id uuid PK, source, status running|finished|finished_with_errors, total, done, failed, skipped, created_at, finished_at)
sessions (id, state_and_assembly, session_type, session_type_en, session_year, session_date, session_date_raw, alt_calendar_date_raw)
    UNIQUE uq_session(state_and_assembly, session_type, session_date)
documents (id, filename, file_path, file_hash UNIQUE, file_size, page_count, session_id→sessions SET NULL,
           batch_id→batches SET NULL, list_type, question_type, declared_question_count, parsed_question_count,
           extraction_method text|hybrid-ocr|ocr, garble_score, status pending|processing|done|error,
           error LongText, warnings LongText(JSON list), created_at, processed_at)
questions (id, document_id→documents CASCADE, session_id→sessions CASCADE, serial_no,
           fields 1–12: state_and_assembly, session_date, session_date_raw, session_type, official_question_number,
           question_type, asking_mla_name, mla_political_party, mla_constituency, responding_minister,
           department_or_portfolio, original_question LongText, response_to_question LongText,
           subject, has_star_marker, page_start, page_end, needs_review, review_notes(JSON list text),
           llm_verified, created_at, updated_at)
    UNIQUE uq_question(session_id, question_type, official_question_number)
    INDEX ix_questions_session_qtype(session_date, question_type) + single-column indexes
question_mlas (id, question_id→questions CASCADE, position, honorific, mla_name, mla_name_raw, constituency,
               political_party default 'Unknown', party_match)   UNIQUE uq_question_mla(question_id, position)
mla_party_lookup (id, constituency, constituency_key UNIQUE, constituency_en, mla_name, party, party_short, source)
```

The ORM classes are `Batch`, `SessionRow` (table `sessions`), `Document`, `Question`, `QuestionMLA` and `MLAPartyLookup`. `Question.mlas` uses `cascade="all, delete-orphan"` and is ordered by `position`.

`[AS-IS REALITY]` Fields 6–8 are **denormalised twice**:
- `questions.asking_mla_name`, `mla_political_party` and `mla_constituency` are `"; "`-joined strings (export-friendly).
- `question_mlas` has the same data one row per MLA.

Both are written together in `pipeline._record` and `db.upsert_question`. Keep them consistent.

`[AS-IS REALITY]` `questions.session_type` holds `"<type>, <year>"` (for example `पहिले अधिवेशन, 2026`), but `sessions.session_type` holds the type **without** the year. `questions.state_and_assembly`, `session_date` and `session_type` also repeat values from `sessions`.

## Writes

- `db.upsert_session(s, header)` uses the natural key `(state_and_assembly or "Unknown", session_type or "Unknown", session_date)` and updates the other columns.
- `db.upsert_question(s, session_row, document, rec)` uses the natural key `(session_id, question_type, official_question_number)`. It overwrites every field, moves `document_id` to the latest document, and **deletes and re-adds all `question_mlas` rows** (`q.mlas.clear()` then append). It returns `(row, created)`.
- **Document lifecycle** (`pipeline.process_file`): `pending` → `processing` → `done | error`. Skip-if-ingested checks `file_hash` and requires `status == "done"`; `--force` overrides it.
- `lookup.seed_lookup` upserts by `constituency_key`.

## Reads

- `db.search_questions(s, *, filters…, sort, desc, limit, offset) -> (total, rows)`.
  - `q` runs `LIKE %q%` over the question, answer, subject and asking MLA name.
  - `party`, `mla` and `constituency` filter through a subquery on `question_mlas`. `party` also matches `mla_party_lookup.party_short`, so `BJP` and `SS(UBT)` work.
  - `sort` must be in `SORTABLE` (otherwise it falls back to `session_date`), with `serial_no` as the tie-break.
  - `limit=None` means all rows, used by export.
- `db.question_to_dict(qrow, full=True)` is **the API/export contract**: the dict shape returned by `/api/questions*` and fed to `export.EXPORTERS`.

`[AS-IS REALITY]` `question_to_dict(full=False)` cuts `original_question` and `response_to_question` to 240 characters. Only the list endpoint uses this (`/api/questions?full=false`, the default). Never use `full=False` for exports or storage.

`[AS-IS REALITY]` Full-text search is a plain `LIKE`, with no FTS index. On SQLite, `LIKE` is case-insensitive for ASCII only, which doesn't matter for Devanagari.

## Migrations

**None.** `create_all` creates missing tables but **never alters existing ones**.

`[AS-IS REALITY]` Adding or renaming a column in `lip/db.py` will **not** update an existing `lip.db`. There is no Alembic. Today the options are a manual `ALTER TABLE` or deleting the local DB and re-ingesting. Ask the user before choosing either.

## Frontend state (`lip/web/static/index.html`)

- Module-level JS variables: `files` (chosen uploads), `offset`, `total`, `PAGE` (page size) and `pollTimer`/`debounce`.
- `FILTERS` maps to the input ids `#f-<name>`.
- There is no `localStorage`, router or URL state; a reload resets the filters.
- The server is the source of truth: every filter change calls `GET /api/questions` again (250 ms debounce).
