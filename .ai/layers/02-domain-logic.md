# Layer 2: Domain logic

The business rules live in `lip/`. The pipeline flows one way:

```
pipeline.process_file
  ├─ file_sha256 ─► skip if Document(file_hash).status == "done" and not force
  ├─ extract.extract_pdf      PDF → ExtractedDocument(lines: list[Line])
  ├─ parser.parse_document    lines → ParsedDocument(header, questions)
  ├─ pipeline.build_records   ParsedQuestion + PartyLookup → schemas.QuestionRecord (validated)
  ├─ pipeline._llm_pass       optional: llm.LLMVerifier.verify → _record(overrides)
  └─ db.upsert_session / db.upsert_question   (under db.write_lock)
```

## extract (`lip/extract.py`)

**Problem:** the reference bulletins come from MS Word with legacy Devanagari fonts (Kokila, DVBW-TTYogesh) whose ToUnicode CMap is broken. The text layer is garbled **lossily**: व/क/ज all become `ि`, so `पहिले` comes out as `पवहले`. It cannot be fixed with a character table. The layer is still exact for geometry, digits, Latin words, `*`, quotes and `-----` rules.

- **Data types:**
  - `Line(page, text, x0, y0, x1, y1, kind, raw, source)` where `kind` is `text | table | separator`.
  - `ExtractedDocument(path, page_count, lines, method, garble_score, page_width, warnings)`.
- `extract_pdf(path, ocr_mode, dpi, lang, page_workers)`:
  - Computes `textnorm.garble_score` over all the text.
  - Sets `use_ocr` from `ocr_mode` (`auto` means OCR if garbled or there is no text).
  - Processes pages in parallel with `_page_lines`, then joins tables across pages with `_merge_cross_page_tables`.
  - `method` is `text | hybrid-ocr | ocr`.
- `_page_lines(doc_path, pno, use_ocr, dpi, lang)`, which opens its own `pymupdf` handle per thread:
  1. Gets visual lines from the text layer (`_text_layer_lines`). If there are none, it falls back to `_pure_ocr_page`.
  2. Finds tables with `page.find_tables()` (at least 2×2) and blanks their areas before OCR.
  3. Runs whole-page OCR with `_ocr_words(img, lang, psm=6)`. Each word goes to the text-layer line box containing its centre.
  4. Lines with Devanagari go through `best_ocr_for_region(page, rect, raw, first_ocr, dpi, lang, psm=7)`. Others keep the raw text.
  5. Skips page numbers in the top 11% of the page. Marks lines like `-----` as `separator`.
  6. Tables become a `Line(kind="table")` whose `text` is Markdown from `_table_markdown`. Cells are OCR'd by `_extract_table`, which uses `best_ocr_for_region` with psm 6.
- `repair_with_text_layer(raw, ocr) -> (text, consistent)` overwrites OCR with trusted text-layer tokens, in steps:
  1. leading markers `(१) * ३२०९८`
  2. per-token composition via `_compose_token`, used when the token counts match
  3. digit groups
  4. Latin words
  5. a missing `*`
  6. surplus `*`/`?` turned back into curly quotes
- `_score(raw, text, consistent)` returns a penalty (lower is better) for count mismatches, Latin junk, word-count difference, and a length shortfall of more than 6%.
- `best_ocr_for_region` tries the first OCR result, then psm 7 at `(dpi, lang)`, `(dpi, "mar")`, `(dpi*4/3, lang)` and `(dpi*4/3, "mar")`. It keeps the lowest score and stops early at 0.

`[AS-IS REALITY]` `Line.rows` is not a dataclass field. Table lines get it monkey-patched (`ln.rows = rows  # type: ignore`), and `_merge_cross_page_tables` reads it with `getattr`.

`[AS-IS REALITY]` The repair heuristics are tuned to one reference PDF. Small changes regress other lines (seen with `ENT/नेत्ररोग`, `विशेषत:`, `रुग्णालयात`). Treat `extract.py` as fragile: at 454 lines it is the largest file.

`[AS-IS REALITY]` `pdfplumber` is listed in `requirements.txt` but is never imported. All PDF work uses PyMuPDF.

## parser (`lip/parser.py`)

- **Regexes:**
  - `QSTART` matches `(n) [*] NNNNN rest…`, the start of a question.
  - `MINISTER` matches honorific + name + `:` at the start of the answer.
  - `SUBQ` matches a sub-question marker.
  - `MLA_SPLIT` splits on `,`, `व` or `आणि` before an honorific.
  - `FOOTER` matches `विधान भवन…`.
  - `HON` is the honorific alternation.
- **Data types:** `ParsedMLA(raw, honorific, name, constituency)`, `ParsedQuestion`, `ParsedHeader` and `ParsedDocument(header, questions, warnings)`.
- `parse_document(doc)`:
  1. Cuts the footer if it is in the second half of the document.
  2. Builds a `_Layout`, then finds the `QSTART` lines. The header is everything before the last separator ahead of the first question (`_parse_header`).
  3. For each question: the **subject** is the text between the previous boundary and the start. The **body** ends at the next `separator`. If there is none, the fallback trims centred lines (the next subject) and records a warning.
  4. Compares `header.declared_question_count` with the number of questions parsed.
- `_parse_header(lines)` reads, in order, the assembly (`विधानसभा`), session type and year (`अधिवेशन`), list type (`यादी`+`प्रश्न`), and date.
  - The list type sets `question_type`: `अतारांकित` means Unstarred and `तारांकित` means Starred.
  - The date splits on `/` into the Gregorian date and the alternative calendar date.
  - It also reads the declared count (`एकूण संख्या`) and the department list lines.
- `_parse_question(lay, qlines, subject)`:
  1. The lead-in ends at the first accumulated text matching `करतील\s*काय|खुलासा\s+करावा|:-$`. It searches the first 8 lines.
  2. The MLA segment is the text before `: सन्माननीय`. The department is the text after `सन्माननीय` up to `मंत्री पुढील|यांनी`.
  3. The minister line is the first `MINISTER` match after the lead-in that does not contain `सन्माननीय`.
  4. `original_question` is `"सन्माननीय …"` plus the reflowed body. `response_to_question` is the reflowed answer.
- `_Layout.paragraphs(lines)` reflows wrapped lines into paragraphs using indentation and line width. Tables pass through as Markdown blocks.
- `parse_mlas(segment)`: the constituency is the **last** parenthetical group, so names like `मुरजी (काका) पटेल` survive. The honorific comes from `textnorm.split_honorific`.

`[AS-IS REALITY]` `ParsedHeader.departments` is parsed but never persisted or used.

## schemas (`lip/schemas.py`): the validation boundary

- `MLARecord`: `extra="forbid"`, name 2–255 characters, `party_match` ∈ `constituency | constituency+name | name | none`.
- `QuestionRecord`: fields 1–12 plus provenance.
  - `official_question_number` matches `^\d{1,7}$` and **must be ASCII**. `_ascii_digits` rejects Devanagari digits.
  - `question_type` is `Literal["Starred","Unstarred"]`. `mlas` needs at least 1 entry. `original_question` needs at least 20 characters.
  - **No max length on text.**
- `_integrity` (an after-validator) appends review notes:
  - missing minister or department
  - empty response
  - no `(n)` sub-questions
  - no closing `?`/`काय`, flagged as possible truncation
  - unknown party
  - missing constituency
- `needs_review` is True if any note **other than "party unknown…"** exists.

## lookup (`lip/lookup.py`)

- `seed_lookup(path, db_url, source)` idempotently upserts rows keyed by `norm_key(constituency)`, from JSON (`{"entries": [...]}` or a list) or CSV. `ensure_seeded` seeds only when the table is empty.
- `PartyLookup(session)` takes an in-memory snapshot. `match(name, constituency) -> Match`:
  1. Matches the constituency key exactly, then by fuzzy similarity of at least 0.85.
  2. Rejects the match if the stored MLA name's similarity is below 0.5 (a different sitting member).
  3. Falls back to a name match of at least 0.9.
  4. If the name similarity is at least 0.7, the canonical `mla_name` replaces the OCR name. The raw name stays in `name_raw`.
  5. If nothing matches, the party is `"Unknown"`.

## pipeline (`lip/pipeline.py`)

- `discover_pdfs(inputs, recursive)` globs `*.pdf` and `*.PDF` and removes duplicates by resolved path.
- `file_sha256(path)` computes the hash.
- `build_records(parsed, lookup)` calls `_record` per question and **collects** `ValidationError`s as warnings rather than aborting the file.
- `_record(pq, header, lookup, overrides)` builds the record:
  - **Denormalises** for fields 6–8: MLA names, parties and constituencies are joined with `"; "`.
  - `session_type` becomes `"<type>, <year>"`.
  - `question_type = _qtype(header.question_type, star)`: the header wins, then the star marker.
- `process_file(path, …)`:
  1. Under `write_lock`, checks the hash and either skips or marks the row `processing`.
  2. Outside the lock, runs extract, parse, build and the optional LLM pass.
  3. Under `write_lock`, upserts. **Any exception** marks the `Document` as `error` with a 5-frame traceback. This isolates each file.
- `run_batch(paths, workers, force, use_llm, db_url, source, batch_id, on_result)` uses a thread pool. It keeps `BatchProgress` in `BATCHES` and the `Batch` row in step.

`[AS-IS REALITY]` `_record` takes LLM output through an `overrides` dict with magic keys `_notes` and `_llm`, mixed in with field keys.

## llm (`lip/llm.py`): optional

- `LLMVerifier.verify(pdf_path, draft) -> (updates, notes)` sends the page PNGs (`_page_images`, 200 dpi) plus the draft JSON.
  - It calls `client.beta.messages.stream(model=settings.llm_model, max_tokens=64000, betas=["server-side-fallback-2026-07-01"], fallbacks="default", output_config={"effort": "medium", "format": {json_schema: _SCHEMA}})`.
  - Every API error, refusal, `max_tokens` stop or invalid JSON keeps the OCR result and adds a note.
- **Grounding guard** `_accept(old, new, long)`:
  - Long fields need similarity ≥ 0.92 and length within ±5%.
  - Short fields need similarity ≥ 0.6 and a length ratio between 0.6 and 1.6.
  - A change in the number of MLAs is rejected.
- `RateLimiter` combines a semaphore with RPM spacing. The module-level `_limiter` is created when the module is imported.

`[AS-IS REALITY]` `verify` logs up to 20 of the model's `corrections` strings at INFO level (`log.info("LLM corrections: …")`). These are fragments of bulletin text in the logs.

## export (`lip/export.py`)

- `FIELDS` holds the ordered `(key, label)` pairs; labels are `"1. State and Assembly"` to `"12. Response to question"`, then the extras.
- `to_json`, `to_csv` (UTF-8 **with BOM**, QUOTE_ALL) and `to_xlsx` (sheet `questions` with spill columns past `EXCEL_CELL_LIMIT` = 32767, plus sheet `question_mlas`).
- `EXPORTERS` maps each format to `(fn, mime)`.

## textnorm (`lip/textnorm.py`): shared helpers

- Digits and dates: `to_ascii_digits`, `to_dev_digits`, `parse_marathi_date` (Marathi and English month names with a fuzzy match, or `dd/mm/yyyy`).
- Garble detection: `garble_score` (share of matras that don't follow a consonant) and `is_garbled` (threshold 0.02).
- Cleanup: `nfc`, `clean_spaces`, `fix_common_ocr`.
- Names: `split_honorific` (uses `HONORIFICS`) and `normalize_honorific_spacing`.
- Matching: `norm_key` and `similarity`, which is `difflib.SequenceMatcher`.
- Session types: `session_type_english` (uses `SESSION_TYPES_EN`).
- Also `devanagari_letter_count` and `is_consonant`.

`[AS-IS REALITY]` There are two honorific lists: `textnorm.HONORIFICS` and the regexes `parser.HON`/`parser.MINISTER`. They differ (`HONORIFICS` also has `ले.` and `कॅप्टन`). Add a new honorific to all of them.
