"""Strict Pydantic schema validated before anything is written to SQL."""

from __future__ import annotations

import re
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_DEV_DIGITS = re.compile(r"[०-९]")


class MLARecord(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    position: int = Field(ge=1)
    honorific: str | None = None
    name: str = Field(min_length=2, max_length=255)
    name_raw: str | None = None
    constituency: str | None = Field(default=None, max_length=255)
    political_party: str = "Unknown"
    party_match: Literal["constituency", "constituency+name", "name", "none"] = "none"


class QuestionRecord(BaseModel):
    """One question/answer, i.e. required fields 1–12 plus provenance."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    # 1–12
    state_and_assembly: str = Field(min_length=3)
    session_date: date | None
    session_date_raw: str | None = None
    session_type: str = Field(min_length=2)
    official_question_number: str = Field(pattern=r"^\d{1,7}$")
    question_type: Literal["Starred", "Unstarred"]
    asking_mla_name: str = Field(min_length=2)
    mla_political_party: str = Field(min_length=1)
    mla_constituency: str | None = None
    responding_minister: str | None = None
    department_or_portfolio: str | None = None
    original_question: str = Field(min_length=20)
    response_to_question: str
    # provenance / extras
    serial_no: int | None = None
    subject: str | None = None
    has_star_marker: bool = False
    page_start: int | None = None
    page_end: int | None = None
    mlas: list[MLARecord] = Field(min_length=1)
    needs_review: bool = False
    review_notes: list[str] = Field(default_factory=list)
    llm_verified: bool = False

    @field_validator("official_question_number")
    @classmethod
    def _ascii_digits(cls, v: str) -> str:
        if _DEV_DIGITS.search(v):
            raise ValueError("official_question_number must use ASCII digits")
        return v

    @model_validator(mode="after")
    def _integrity(self) -> "QuestionRecord":
        notes = list(self.review_notes)
        if self.page_start and self.page_end and self.page_end < self.page_start:
            raise ValueError("page_end < page_start")
        if not self.responding_minister:
            notes.append("responding_minister missing")
        if not self.department_or_portfolio:
            notes.append("department_or_portfolio missing")
        if not self.response_to_question.strip():
            notes.append("response_to_question empty")
        # completeness heuristics (guards against silent truncation)
        if not re.search(r"\(\s*[०-९0-9]+\s*\)", self.original_question):
            notes.append("original_question has no numbered sub-questions")
        if not re.search(r"[?？]\s*$|काय\s*[,?]?\s*$", self.original_question):
            notes.append("original_question does not end with a question mark — possible truncation")
        if any(m.political_party == "Unknown" for m in self.mlas):
            notes.append("party unknown for at least one MLA (add to mla_party_lookup)")
        if any(m.constituency is None for m in self.mlas):
            notes.append("constituency missing for at least one MLA")
        object.__setattr__(self, "review_notes", sorted(set(notes)))
        critical = [n for n in notes if not n.startswith("party unknown")]
        object.__setattr__(self, "needs_review", bool(critical) or self.needs_review)
        return self
