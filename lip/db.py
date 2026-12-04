"""SQLAlchemy models, engine setup, idempotent upserts and search queries.

Works on SQLite (default), PostgreSQL and MySQL/MariaDB. Long Marathi texts use
``Text`` (``LONGTEXT`` on MySQL) so nothing is ever truncated by the database.
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from datetime import date, datetime, timezone
from typing import Iterator

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    func,
    or_,
    select,
)
from sqlalchemy.dialects import mysql
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker

from .config import settings

LongText = Text().with_variant(mysql.LONGTEXT(), "mysql")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Batch(Base):
    __tablename__ = "batches"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    source: Mapped[str | None] = mapped_column(String(1024))
    status: Mapped[str] = mapped_column(String(16), default="running")
    total: Mapped[int] = mapped_column(Integer, default=0)
    done: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SessionRow(Base):
    __tablename__ = "sessions"
    __table_args__ = (UniqueConstraint("state_and_assembly", "session_type", "session_date", name="uq_session"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    state_and_assembly: Mapped[str] = mapped_column(String(255))
    session_type: Mapped[str] = mapped_column(String(255))
    session_type_en: Mapped[str | None] = mapped_column(String(64))
    session_year: Mapped[int | None] = mapped_column(Integer)
    session_date: Mapped[date | None] = mapped_column(Date, index=True)
    session_date_raw: Mapped[str | None] = mapped_column(String(255))
    alt_calendar_date_raw: Mapped[str | None] = mapped_column(String(255))
    documents: Mapped[list["Document"]] = relationship(back_populates="session")


class Document(Base):
    __tablename__ = "documents"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    filename: Mapped[str] = mapped_column(String(512), index=True)
    file_path: Mapped[str | None] = mapped_column(String(2048))
    file_hash: Mapped[str] = mapped_column(String(64), unique=True)
    file_size: Mapped[int | None] = mapped_column(Integer)
    page_count: Mapped[int | None] = mapped_column(Integer)
    session_id: Mapped[int | None] = mapped_column(ForeignKey("sessions.id", ondelete="SET NULL"), index=True)
    batch_id: Mapped[str | None] = mapped_column(ForeignKey("batches.id", ondelete="SET NULL"), index=True)
    list_type: Mapped[str | None] = mapped_column(String(255))
    question_type: Mapped[str | None] = mapped_column(String(16))
    declared_question_count: Mapped[int | None] = mapped_column(Integer)
    parsed_question_count: Mapped[int | None] = mapped_column(Integer)
    extraction_method: Mapped[str | None] = mapped_column(String(32))
    garble_score: Mapped[float | None] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    error: Mapped[str | None] = mapped_column(LongText)
    warnings: Mapped[str | None] = mapped_column(LongText)  # JSON list
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    session: Mapped[SessionRow | None] = relationship(back_populates="documents")
    questions: Mapped[list["Question"]] = relationship(back_populates="document")


class Question(Base):
    __tablename__ = "questions"
    __table_args__ = (
        UniqueConstraint("session_id", "question_type", "official_question_number", name="uq_question"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"), index=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"), index=True)
    serial_no: Mapped[int | None] = mapped_column(Integer)
    # --- required fields 1–12 (flat, export-friendly) -------------------------------
    state_and_assembly: Mapped[str] = mapped_column(String(255))
    session_date: Mapped[date | None] = mapped_column(Date, index=True)
    session_date_raw: Mapped[str | None] = mapped_column(String(255))
    session_type: Mapped[str] = mapped_column(String(255))
    official_question_number: Mapped[str] = mapped_column(String(16), index=True)
    question_type: Mapped[str] = mapped_column(String(16), index=True)
    asking_mla_name: Mapped[str] = mapped_column(Text)
    mla_political_party: Mapped[str] = mapped_column(String(512), index=True)
    mla_constituency: Mapped[str | None] = mapped_column(String(1024))
    responding_minister: Mapped[str | None] = mapped_column(String(255), index=True)
    department_or_portfolio: Mapped[str | None] = mapped_column(String(255), index=True)
    original_question: Mapped[str] = mapped_column(LongText)
    response_to_question: Mapped[str] = mapped_column(LongText)
    # --- extras -----------------------------------------------------------------------
    subject: Mapped[str | None] = mapped_column(Text)
    has_star_marker: Mapped[bool] = mapped_column(Boolean, default=False)
    page_start: Mapped[int | None] = mapped_column(Integer)
    page_end: Mapped[int | None] = mapped_column(Integer)
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    review_notes: Mapped[str | None] = mapped_column(Text)  # JSON list
    llm_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)

    document: Mapped[Document] = relationship(back_populates="questions")
    session: Mapped[SessionRow] = relationship()
    mlas: Mapped[list["QuestionMLA"]] = relationship(
        back_populates="question", cascade="all, delete-orphan", order_by="QuestionMLA.position"
    )


class QuestionMLA(Base):
    __tablename__ = "question_mlas"
    __table_args__ = (UniqueConstraint("question_id", "position", name="uq_question_mla"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    question_id: Mapped[int] = mapped_column(ForeignKey("questions.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer)
    honorific: Mapped[str | None] = mapped_column(String(32))
    mla_name: Mapped[str] = mapped_column(String(255), index=True)
    mla_name_raw: Mapped[str | None] = mapped_column(String(512))
    constituency: Mapped[str | None] = mapped_column(String(255), index=True)
    political_party: Mapped[str] = mapped_column(String(255), default="Unknown", index=True)
    party_match: Mapped[str | None] = mapped_column(String(32))
    question: Mapped[Question] = relationship(back_populates="mlas")


class MLAPartyLookup(Base):
    __tablename__ = "mla_party_lookup"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    constituency: Mapped[str] = mapped_column(String(255))
    constituency_key: Mapped[str] = mapped_column(String(255), unique=True)
    constituency_en: Mapped[str | None] = mapped_column(String(255))
    mla_name: Mapped[str | None] = mapped_column(String(255))
    party: Mapped[str] = mapped_column(String(255), index=True)
    party_short: Mapped[str | None] = mapped_column(String(32))
    source: Mapped[str | None] = mapped_column(String(512))


Index("ix_questions_session_qtype", Question.session_date, Question.question_type)


# --------------------------------------------------------------------------- engine
_engines: dict[str, Engine] = {}
_lock = threading.Lock()
write_lock = threading.RLock()  # serialises writes (needed for SQLite, harmless elsewhere)


def get_engine(url: str | None = None) -> Engine:
    url = url or settings.database_url
    with _lock:
        if url not in _engines:
            kw: dict = {"future": True, "pool_pre_ping": True}
            if url.startswith("sqlite"):
                kw["connect_args"] = {"check_same_thread": False, "timeout": 60}
            eng = create_engine(url, **kw)
            if url.startswith("sqlite"):

                @event.listens_for(eng, "connect")
                def _fk_on(dbapi_conn, _):  # enforce FKs + better concurrency on SQLite
                    cur = dbapi_conn.cursor()
                    cur.execute("PRAGMA foreign_keys=ON")
                    cur.execute("PRAGMA journal_mode=WAL")
                    cur.close()

            Base.metadata.create_all(eng)
            _engines[url] = eng
        return _engines[url]


@contextmanager
def session_scope(url: str | None = None) -> Iterator[Session]:
    s = sessionmaker(bind=get_engine(url), expire_on_commit=False)()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


# --------------------------------------------------------------------------- upserts
def upsert_session(s: Session, header) -> SessionRow:
    key = dict(
        state_and_assembly=header.state_and_assembly or "Unknown",
        session_type=header.session_type or "Unknown",
        session_date=header.session_date,
    )
    row = s.execute(select(SessionRow).filter_by(**key)).scalar_one_or_none()
    if row is None:
        row = SessionRow(**key)
        s.add(row)
    row.session_type_en = header.session_type_en
    row.session_year = header.session_year
    row.session_date_raw = header.session_date_raw
    row.alt_calendar_date_raw = header.alt_calendar_date_raw
    s.flush()
    return row


def upsert_question(s: Session, session_row: SessionRow, document: Document, rec) -> tuple[Question, bool]:
    """Insert or update by natural key (session, question_type, official number)."""
    q = s.execute(
        select(Question).filter_by(
            session_id=session_row.id,
            question_type=rec.question_type,
            official_question_number=rec.official_question_number,
        )
    ).scalar_one_or_none()
    created = q is None
    if created:
        q = Question(session_id=session_row.id, official_question_number=rec.official_question_number,
                     question_type=rec.question_type)
        s.add(q)
    q.document_id = document.id
    for f in (
        "serial_no", "state_and_assembly", "session_date", "session_date_raw", "session_type",
        "asking_mla_name", "mla_political_party", "mla_constituency", "responding_minister",
        "department_or_portfolio", "original_question", "response_to_question", "subject",
        "has_star_marker", "page_start", "page_end", "needs_review", "llm_verified",
    ):
        setattr(q, f, getattr(rec, f))
    q.review_notes = json.dumps(rec.review_notes, ensure_ascii=False) if rec.review_notes else None
    q.mlas.clear()
    s.flush()
    for m in rec.mlas:
        q.mlas.append(QuestionMLA(
            position=m.position, honorific=m.honorific, mla_name=m.name, mla_name_raw=m.name_raw,
            constituency=m.constituency, political_party=m.political_party, party_match=m.party_match,
        ))
    s.flush()
    return q, created


# --------------------------------------------------------------------------- queries
SORTABLE = {
    "session_date": Question.session_date,
    "official_question_number": Question.official_question_number,
    "department_or_portfolio": Question.department_or_portfolio,
    "id": Question.id,
}


def search_questions(s: Session, *, q: str | None = None, party: str | None = None, mla: str | None = None,
                     constituency: str | None = None, department: str | None = None, minister: str | None = None,
                     question_type: str | None = None, date_from: date | None = None, date_to: date | None = None,
                     number: str | None = None, document_id: int | None = None, needs_review: bool | None = None,
                     sort: str = "session_date", desc: bool = True, limit: int | None = 50, offset: int = 0):
    stmt = select(Question)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(
            Question.original_question.like(like), Question.response_to_question.like(like),
            Question.subject.like(like), Question.asking_mla_name.like(like),
        ))
    if party or mla or constituency:
        sub = select(QuestionMLA.question_id)
        if party:  # full name ("Bharatiya Janata Party") or short code ("BJP", "SS(UBT)")
            shorts = select(MLAPartyLookup.party).where(MLAPartyLookup.party_short.like(f"%{party}%"))
            sub = sub.where(or_(QuestionMLA.political_party.like(f"%{party}%"),
                                QuestionMLA.political_party.in_(shorts)))
        if mla:
            sub = sub.where(or_(QuestionMLA.mla_name.like(f"%{mla}%"), QuestionMLA.mla_name_raw.like(f"%{mla}%")))
        if constituency:
            sub = sub.where(QuestionMLA.constituency.like(f"%{constituency}%"))
        stmt = stmt.where(Question.id.in_(sub))
    if department:
        stmt = stmt.where(Question.department_or_portfolio.like(f"%{department}%"))
    if minister:
        stmt = stmt.where(Question.responding_minister.like(f"%{minister}%"))
    if question_type:
        stmt = stmt.where(Question.question_type == question_type)
    if date_from:
        stmt = stmt.where(Question.session_date >= date_from)
    if date_to:
        stmt = stmt.where(Question.session_date <= date_to)
    if number:
        stmt = stmt.where(Question.official_question_number == number)
    if document_id:
        stmt = stmt.where(Question.document_id == document_id)
    if needs_review is not None:
        stmt = stmt.where(Question.needs_review == needs_review)
    total = s.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
    col = SORTABLE.get(sort, Question.session_date)
    stmt = stmt.order_by(col.desc() if desc else col.asc(), Question.serial_no.asc())
    if limit:
        stmt = stmt.limit(limit).offset(offset)
    return total, list(s.execute(stmt).scalars())


def question_to_dict(qrow: Question, full: bool = True) -> dict:
    d = {
        "id": qrow.id,
        "document_id": qrow.document_id,
        "source_file": qrow.document.filename if qrow.document else None,
        "serial_no": qrow.serial_no,
        "state_and_assembly": qrow.state_and_assembly,
        "session_date": qrow.session_date.isoformat() if qrow.session_date else None,
        "session_date_raw": qrow.session_date_raw,
        "session_type": qrow.session_type,
        "official_question_number": qrow.official_question_number,
        "question_type": qrow.question_type,
        "asking_mla_name": qrow.asking_mla_name,
        "mla_political_party": qrow.mla_political_party,
        "mla_constituency": qrow.mla_constituency,
        "responding_minister": qrow.responding_minister,
        "department_or_portfolio": qrow.department_or_portfolio,
        "subject": qrow.subject,
        "original_question": qrow.original_question if full else qrow.original_question[:240],
        "response_to_question": qrow.response_to_question if full else qrow.response_to_question[:240],
        "page_start": qrow.page_start,
        "page_end": qrow.page_end,
        "needs_review": qrow.needs_review,
        "review_notes": json.loads(qrow.review_notes) if qrow.review_notes else [],
        "llm_verified": qrow.llm_verified,
        "mlas": [
            {"position": m.position, "honorific": m.honorific, "mla_name": m.mla_name,
             "mla_name_raw": m.mla_name_raw, "constituency": m.constituency,
             "political_party": m.political_party, "party_match": m.party_match}
            for m in qrow.mlas
        ],
    }
    return d
