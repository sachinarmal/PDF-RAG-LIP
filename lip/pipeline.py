"""End-to-end pipeline: PDF → extract → parse → enrich → validate → (LLM) → SQL upsert."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from pydantic import ValidationError
from sqlalchemy import select

from .config import settings
from .db import Batch, Document, session_scope, upsert_question, upsert_session, write_lock
from .extract import extract_pdf
from .lookup import PartyLookup, ensure_seeded
from .parser import ParsedDocument, ParsedQuestion, parse_document
from .schemas import MLARecord, QuestionRecord

log = logging.getLogger(__name__)


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def discover_pdfs(inputs: Iterable[str | Path], recursive: bool = False) -> list[Path]:
    out: list[Path] = []
    for i in inputs:
        p = Path(i).expanduser()
        if p.is_dir():
            out += sorted(p.rglob("*.pdf") if recursive else p.glob("*.pdf"))
            out += sorted(p.rglob("*.PDF") if recursive else p.glob("*.PDF"))
        elif p.suffix.lower() == ".pdf" and p.exists():
            out.append(p)
    seen, uniq = set(), []
    for p in out:
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            uniq.append(rp)
    return uniq


# --------------------------------------------------------------------------- records
def build_records(parsed: ParsedDocument, lookup: PartyLookup) -> tuple[list[QuestionRecord], list[str]]:
    h = parsed.header
    records, errors = [], []
    for pq in parsed.questions:
        try:
            records.append(_record(pq, h, lookup))
        except ValidationError as e:
            errors.append(f"Q{pq.serial_no} ({pq.official_question_number}): {e.errors()[:3]}")
    return records, errors


def _qtype(header_type: str | None, star: bool) -> str:
    if header_type in ("Starred", "Unstarred"):
        return header_type
    return "Starred" if star else "Unstarred"


def _record(pq: ParsedQuestion, h, lookup: PartyLookup, overrides: dict | None = None) -> QuestionRecord:
    mlas = []
    src_mlas = (overrides or {}).get("mlas") or [
        {"honorific": m.honorific, "name": m.name, "constituency": m.constituency, "raw": m.raw} for m in pq.mlas
    ]
    for i, m in enumerate(src_mlas, start=1):
        match = lookup.match(m["name"], m.get("constituency"))
        name = match.canonical_name or m["name"]
        mlas.append(MLARecord(
            position=i, honorific=m.get("honorific"), name=name,
            name_raw=m.get("raw") or m["name"],
            constituency=match.canonical_constituency or m.get("constituency"),
            political_party=match.party, party_match=match.how,
        ))
    o = overrides or {}

    def fmt(m: MLARecord) -> str:
        return f"{m.honorific} {m.name}".strip() if m.honorific else m.name

    parties = list(dict.fromkeys(m.political_party for m in mlas)) or ["Unknown"]
    return QuestionRecord(
        state_and_assembly=h.state_and_assembly or "Unknown",
        session_date=h.session_date,
        session_date_raw=h.session_date_raw,
        session_type=(h.session_type or "Unknown") + (f", {h.session_year}" if h.session_year else ""),
        official_question_number=pq.official_question_number,
        question_type=_qtype(h.question_type, pq.has_star_marker),
        asking_mla_name="; ".join(fmt(m) for m in mlas) if mlas else "",
        mla_political_party="; ".join(parties),
        mla_constituency="; ".join(m.constituency or "?" for m in mlas) or None,
        responding_minister=o.get("responding_minister", pq.responding_minister),
        department_or_portfolio=o.get("department_or_portfolio", pq.department_or_portfolio),
        original_question=o.get("original_question", pq.original_question),
        response_to_question=o.get("response_to_question", pq.response_to_question),
        serial_no=pq.serial_no,
        subject=o.get("subject", pq.subject),
        has_star_marker=pq.has_star_marker,
        page_start=pq.page_start,
        page_end=pq.page_end,
        mlas=mlas,
        review_notes=list(pq.warnings) + list(o.get("_notes", [])),
        llm_verified=bool(o.get("_llm")),
    )


# --------------------------------------------------------------------------- one file
@dataclass
class FileResult:
    path: str
    status: str  # done | skipped | error
    document_id: int | None = None
    questions: int = 0
    created: int = 0
    updated: int = 0
    needs_review: int = 0
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    seconds: float = 0.0


def process_file(path: Path, *, batch_id: str | None = None, force: bool = False, use_llm: bool | None = None,
                 db_url: str | None = None, page_workers: int = 4) -> FileResult:
    t0 = datetime.now(timezone.utc)
    use_llm = settings.llm_enabled if use_llm is None else use_llm
    path = Path(path)
    digest = file_sha256(path)
    with write_lock, session_scope(db_url) as s:
        doc = s.execute(select(Document).filter_by(file_hash=digest)).scalar_one_or_none()
        if doc is not None and doc.status == "done" and not force:
            log.info("skip (already ingested, same hash): %s", path.name)
            return FileResult(str(path), "skipped", doc.id, doc.parsed_question_count or 0)
        if doc is None:
            doc = Document(filename=path.name, file_hash=digest)
            s.add(doc)
        doc.file_path, doc.file_size, doc.batch_id = str(path), path.stat().st_size, batch_id
        doc.status, doc.error = "processing", None
        s.flush()
        doc_id = doc.id

    res = FileResult(str(path), "done", doc_id)
    try:
        extracted = extract_pdf(str(path), page_workers=page_workers)
        parsed = parse_document(extracted)
        res.warnings = extracted.warnings + parsed.warnings
        if not parsed.questions:
            raise ValueError("no question blocks found — is this a Q&A bulletin?")
        with session_scope(db_url) as s:
            lookup = PartyLookup(s)
        records, errors = build_records(parsed, lookup)
        res.warnings += errors

        if use_llm:
            from .llm import LLMVerifier

            verifier = LLMVerifier()
            records = _llm_pass(verifier, str(path), parsed, records, lookup)

        with write_lock, session_scope(db_url) as s:
            doc = s.get(Document, doc_id)
            srow = upsert_session(s, parsed.header)
            doc.session_id = srow.id
            doc.page_count = extracted.page_count
            doc.list_type = parsed.header.list_type
            doc.question_type = parsed.header.question_type
            doc.declared_question_count = parsed.header.declared_question_count
            doc.extraction_method = extracted.method
            doc.garble_score = round(extracted.garble_score, 4)
            for rec in records:
                _, created = upsert_question(s, srow, doc, rec)
                res.created += created
                res.updated += not created
                res.needs_review += rec.needs_review
            res.questions = len(records)
            doc.parsed_question_count = len(records)
            doc.warnings = json.dumps(res.warnings, ensure_ascii=False) if res.warnings else None
            doc.status = "done"
            doc.processed_at = datetime.now(timezone.utc)
    except Exception as e:  # per-file isolation: one bad PDF never stops the batch
        log.error("failed %s: %s", path.name, e)
        res.status, res.error = "error", f"{type(e).__name__}: {e}"
        with write_lock, session_scope(db_url) as s:
            doc = s.get(Document, doc_id)
            doc.status = "error"
            doc.error = res.error + "\n" + traceback.format_exc(limit=5)
            doc.processed_at = datetime.now(timezone.utc)
    res.seconds = (datetime.now(timezone.utc) - t0).total_seconds()
    return res


def _llm_pass(verifier, pdf_path: str, parsed: ParsedDocument, records: list[QuestionRecord],
              lookup: PartyLookup) -> list[QuestionRecord]:
    by_no = {pq.official_question_number: pq for pq in parsed.questions}
    out = []
    for rec in records:
        pq = by_no[rec.official_question_number]
        draft = {
            "subject": pq.subject, "responding_minister": pq.responding_minister,
            "department_or_portfolio": pq.department_or_portfolio,
            "original_question": pq.original_question, "response_to_question": pq.response_to_question,
            "mlas": [{"honorific": m.honorific or "", "name": m.name, "constituency": m.constituency or "",
                      "raw": m.raw} for m in pq.mlas],
            "page_start": pq.page_start, "page_end": pq.page_end,
        }
        updates, notes = verifier.verify(pdf_path, draft)
        if not updates and notes:
            rec.review_notes = sorted(set(rec.review_notes + notes))
            out.append(rec)
            continue
        updates["_notes"] = notes
        updates["_llm"] = True
        try:
            out.append(_record(pq, parsed.header, lookup, updates))
        except ValidationError as e:
            rec.review_notes = sorted(set(rec.review_notes + [f"LLM result failed validation: {e.errors()[:1]}"]))
            out.append(rec)
    return out


# --------------------------------------------------------------------------- batches
@dataclass
class BatchProgress:
    id: str
    total: int
    done: int = 0
    failed: int = 0
    skipped: int = 0
    status: str = "running"
    files: dict[str, dict] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"id": self.id, "total": self.total, "done": self.done, "failed": self.failed,
                "skipped": self.skipped, "status": self.status, "files": list(self.files.values())}


BATCHES: dict[str, BatchProgress] = {}  # live progress for the web UI


def run_batch(paths: list[Path], *, workers: int | None = None, force: bool = False, use_llm: bool | None = None,
              db_url: str | None = None, source: str | None = None, batch_id: str | None = None,
              on_result: Callable[[FileResult], None] | None = None) -> BatchProgress:
    """Process many PDFs concurrently. Pages inside a file are OCR'd in parallel too, so
    total tesseract processes ≈ workers × page_workers; keep ``workers`` modest."""
    ensure_seeded(settings.party_lookup_path, db_url)
    workers = workers or settings.workers
    batch_id = batch_id or str(uuid.uuid4())
    prog = BATCHES.setdefault(batch_id, BatchProgress(batch_id, len(paths)))
    prog.total = len(paths)
    for p in paths:
        prog.files[str(p)] = {"file": Path(p).name, "status": "queued"}
    with write_lock, session_scope(db_url) as s:
        s.merge(Batch(id=batch_id, source=source, total=len(paths), status="running"))
    lock = threading.Lock()

    def _one(p: Path) -> FileResult:
        with lock:
            prog.files[str(p)]["status"] = "processing"
        return process_file(p, batch_id=batch_id, force=force, use_llm=use_llm, db_url=db_url,
                            page_workers=max(2, 8 // max(1, workers)))

    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        futs = {ex.submit(_one, p): p for p in paths}
        for fut in as_completed(futs):
            p = futs[fut]
            try:
                r = fut.result()
            except Exception as e:  # pragma: no cover - process_file already isolates errors
                r = FileResult(str(p), "error", error=str(e))
            with lock:
                if r.status == "done":
                    prog.done += 1
                elif r.status == "skipped":
                    prog.skipped += 1
                else:
                    prog.failed += 1
                prog.files[str(p)] = {"file": Path(p).name, "status": r.status, "document_id": r.document_id,
                                      "questions": r.questions, "created": r.created, "updated": r.updated,
                                      "needs_review": r.needs_review, "warnings": r.warnings,
                                      "error": r.error, "seconds": round(r.seconds, 1)}
            if on_result:
                on_result(r)
    prog.status = "finished_with_errors" if prog.failed else "finished"
    with write_lock, session_scope(db_url) as s:
        b = s.get(Batch, batch_id)
        b.done, b.failed, b.skipped, b.status = prog.done, prog.failed, prog.skipped, prog.status
        b.finished_at = datetime.now(timezone.utc)
    return prog
