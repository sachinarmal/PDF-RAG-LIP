"""FastAPI web dashboard + JSON API.

Run:  python -m lip serve   (or: uvicorn lip.web.app:app --reload)
Binds to 127.0.0.1 by default: the folder-ingest endpoint reads local paths, so do not
expose this service publicly without adding authentication.
"""

from __future__ import annotations

import re
import threading
from contextlib import asynccontextmanager
import uuid
from datetime import date
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import func, select

from ..config import settings
from ..db import Batch, Document, Question, QuestionMLA, get_engine, question_to_dict, search_questions, session_scope
from ..export import EXPORTERS
from ..lookup import ensure_seeded
from ..pipeline import BATCHES, BatchProgress, discover_pdfs, run_batch

STATIC = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    get_engine()
    ensure_seeded(settings.party_lookup_path)
    settings.upload_dir.mkdir(parents=True, exist_ok=True)
    yield


app = FastAPI(title="LIP — Assembly Q&A extractor", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/health")
def health():
    return {"ok": True, "database": settings.database_url.split("://")[0], "llm_enabled": settings.llm_enabled}


# ----------------------------------------------------------------------- ingestion
def _start(paths: list[Path], force: bool, llm: bool, source: str) -> str:
    batch_id = str(uuid.uuid4())
    BATCHES[batch_id] = BatchProgress(batch_id, len(paths))
    threading.Thread(
        target=run_batch, kwargs=dict(paths=paths, force=force, use_llm=llm or None, source=source,
                                      batch_id=batch_id), daemon=True,
    ).start()
    return batch_id


_SAFE = re.compile(r"[^\w.\-ऀ-ॿ ]+")


@app.post("/api/upload")
async def upload(files: list[UploadFile] = File(...), force: bool = Form(False), llm: bool = Form(False)):
    up = settings.upload_dir / uuid.uuid4().hex[:12]
    up.mkdir(parents=True, exist_ok=True)
    paths = []
    for f in files:
        name = _SAFE.sub("_", Path(f.filename or "upload.pdf").name)
        if not name.lower().endswith(".pdf"):
            raise HTTPException(400, f"{f.filename}: only PDF files are accepted")
        data = await f.read()
        if not data.startswith(b"%PDF"):
            raise HTTPException(400, f"{f.filename}: not a PDF")
        dest = up / name
        dest.write_bytes(data)
        paths.append(dest)
    if not paths:
        raise HTTPException(400, "no files")
    return {"batch_id": _start(paths, force, llm, "upload"), "files": [p.name for p in paths]}


class DirRequest(BaseModel):
    path: str
    recursive: bool = False
    force: bool = False
    llm: bool = False


@app.post("/api/ingest-dir")
def ingest_dir(req: DirRequest):
    p = Path(req.path).expanduser()
    if not p.exists():
        raise HTTPException(404, f"path not found: {p}")
    paths = discover_pdfs([p], req.recursive)
    if not paths:
        raise HTTPException(400, "no PDF files found there")
    return {"batch_id": _start(paths, req.force, req.llm, str(p)), "files": [x.name for x in paths]}


@app.get("/api/batches/{batch_id}")
def batch_status(batch_id: str):
    if batch_id in BATCHES:
        return BATCHES[batch_id].as_dict()
    with session_scope() as s:
        b = s.get(Batch, batch_id)
        if not b:
            raise HTTPException(404, "unknown batch")
        docs = s.execute(select(Document).filter_by(batch_id=batch_id)).scalars().all()
        return {"id": b.id, "total": b.total, "done": b.done, "failed": b.failed, "skipped": b.skipped,
                "status": b.status, "files": [{"file": d.filename, "status": d.status, "document_id": d.id,
                                                "questions": d.parsed_question_count, "error": d.error} for d in docs]}


@app.get("/api/batches")
def batches(limit: int = 20):
    with session_scope() as s:
        rows = s.execute(select(Batch).order_by(Batch.created_at.desc()).limit(limit)).scalars().all()
        return [{"id": b.id, "source": b.source, "status": b.status, "total": b.total, "done": b.done,
                 "failed": b.failed, "skipped": b.skipped, "created_at": b.created_at.isoformat()} for b in rows]


@app.get("/api/documents")
def documents():
    with session_scope() as s:
        rows = s.execute(select(Document).order_by(Document.id.desc())).scalars().all()
        return [{"id": d.id, "filename": d.filename, "status": d.status, "pages": d.page_count,
                 "questions": d.parsed_question_count, "declared": d.declared_question_count,
                 "method": d.extraction_method, "list_type": d.list_type, "error": d.error,
                 "processed_at": d.processed_at.isoformat() if d.processed_at else None,
                 "session_date": d.session.session_date.isoformat() if d.session and d.session.session_date else None}
                for d in rows]


# --------------------------------------------------------------------------- search
def _filters(q, party, mla, constituency, department, minister, question_type, date_from, date_to, number,
             document_id, needs_review):
    return dict(q=q or None, party=party or None, mla=mla or None, constituency=constituency or None,
                department=department or None, minister=minister or None, question_type=question_type or None,
                date_from=date_from, date_to=date_to, number=number or None, document_id=document_id,
                needs_review=needs_review)


@app.get("/api/questions")
def questions(q: str | None = None, party: str | None = None, mla: str | None = None,
              constituency: str | None = None, department: str | None = None, minister: str | None = None,
              question_type: str | None = None, date_from: date | None = None, date_to: date | None = None,
              number: str | None = None, document_id: int | None = None, needs_review: bool | None = None,
              sort: str = "session_date", desc: bool = True, limit: int = Query(50, le=500), offset: int = 0,
              full: bool = False):
    f = _filters(q, party, mla, constituency, department, minister, question_type, date_from, date_to, number,
                 document_id, needs_review)
    with session_scope() as s:
        total, rows = search_questions(s, **f, sort=sort, desc=desc, limit=limit, offset=offset)
        return {"total": total, "items": [question_to_dict(r, full=full) for r in rows]}


@app.get("/api/questions/{qid}")
def question(qid: int):
    with session_scope() as s:
        r = s.get(Question, qid)
        if not r:
            raise HTTPException(404, "not found")
        return question_to_dict(r)


@app.get("/api/facets")
def facets():
    with session_scope() as s:
        def col(c):
            return [v for (v,) in s.execute(select(c).distinct().where(c.isnot(None)).order_by(c)).all()]

        return {
            "parties": col(QuestionMLA.political_party),
            "departments": col(Question.department_or_portfolio),
            "ministers": col(Question.responding_minister),
            "dates": [d.isoformat() for d in col(Question.session_date)],
            "counts": {
                "questions": s.execute(select(func.count(Question.id))).scalar_one(),
                "documents": s.execute(select(func.count(Document.id))).scalar_one(),
                "needs_review": s.execute(select(func.count(Question.id)).where(Question.needs_review)).scalar_one(),
            },
        }


@app.get("/api/export")
def export(format: str = "xlsx", q: str | None = None, party: str | None = None, mla: str | None = None,
           constituency: str | None = None, department: str | None = None, minister: str | None = None,
           question_type: str | None = None, date_from: date | None = None, date_to: date | None = None,
           number: str | None = None, document_id: int | None = None, needs_review: bool | None = None):
    if format not in EXPORTERS:
        raise HTTPException(400, "format must be xlsx, csv or json")
    f = _filters(q, party, mla, constituency, department, minister, question_type, date_from, date_to, number,
                 document_id, needs_review)
    with session_scope() as s:
        _, rows = search_questions(s, **f, limit=None)
        data = [question_to_dict(r) for r in rows]
    fn, mime = EXPORTERS[format]
    return Response(fn(data), media_type=mime,
                    headers={"Content-Disposition": f'attachment; filename="assembly_questions.{format}"'})
