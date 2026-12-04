"""MLA → constituency → political party enrichment (SQL seed table + JSON/CSV import)."""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import MLAPartyLookup, session_scope
from .textnorm import norm_key, similarity


def load_entries(path: Path) -> list[dict]:
    if path.suffix.lower() == ".csv":
        with open(path, newline="", encoding="utf-8-sig") as f:
            return [dict(r) for r in csv.DictReader(f)]
    data = json.loads(path.read_text(encoding="utf-8"))
    return data["entries"] if isinstance(data, dict) else data


def seed_lookup(path: Path, db_url: str | None = None, source: str | None = None) -> int:
    """Idempotently upsert lookup rows keyed by normalised constituency."""
    entries = load_entries(path)
    n = 0
    with session_scope(db_url) as s:
        for e in entries:
            if not e.get("constituency") or not e.get("party"):
                continue
            key = norm_key(e["constituency"])
            row = s.execute(select(MLAPartyLookup).filter_by(constituency_key=key)).scalar_one_or_none()
            if row is None:
                row = MLAPartyLookup(constituency_key=key)
                s.add(row)
            row.constituency = e["constituency"].strip()
            row.constituency_en = (e.get("constituency_en") or "").strip() or None
            row.mla_name = (e.get("mla_name") or "").strip() or None
            row.party = e["party"].strip()
            row.party_short = (e.get("party_short") or "").strip() or None
            row.source = source or str(path.name)
            n += 1
    return n


@dataclass
class Match:
    party: str
    party_short: str | None
    canonical_name: str | None
    canonical_constituency: str | None
    how: str  # constituency | constituency+name | name | none


class PartyLookup:
    """In-memory snapshot of the ``mla_party_lookup`` table with fuzzy matching.

    OCR can garble a letter or two of a name or constituency (``बरुण`` for ``वरुण``), so we
    match the constituency first (exact normalised key, then ≥0.85 similarity) and use the
    lookup's canonical spelling to correct the MLA name when it is a close match.
    """

    def __init__(self, s: Session):
        self.rows = list(s.execute(select(MLAPartyLookup)).scalars())
        self.by_key = {r.constituency_key: r for r in self.rows}

    def match(self, name: str, constituency: str | None) -> Match:
        row, how = None, "none"
        if constituency:
            k = norm_key(constituency)
            row = self.by_key.get(k)
            if row is None and self.rows:
                cand = max(self.rows, key=lambda r: similarity(r.constituency_key, k))
                if similarity(cand.constituency_key, k) >= 0.85:
                    row = cand
            if row is not None:
                how = "constituency"
                if row.mla_name and similarity(norm_key(row.mla_name), norm_key(name)) < 0.5:
                    # constituency matched but the sitting member is someone else (by-election?)
                    row, how = None, "none"
        if row is None and name and self.rows:
            nk = norm_key(name)
            cand = max(self.rows, key=lambda r: similarity(norm_key(r.mla_name or ""), nk))
            if similarity(norm_key(cand.mla_name or ""), nk) >= 0.9:
                row, how = cand, "name"
        if row is None:
            return Match("Unknown", None, None, None, "none")
        canonical = None
        if row.mla_name:
            sim = similarity(norm_key(row.mla_name), norm_key(name))
            if sim >= 0.7:
                canonical = row.mla_name
                if how == "constituency" and sim >= 0.7:
                    how = "constituency+name"
        return Match(row.party, row.party_short, canonical, row.constituency, how)


def ensure_seeded(path: Path, db_url: str | None = None) -> None:
    with session_scope(db_url) as s:
        empty = s.execute(select(MLAPartyLookup.id).limit(1)).first() is None
    if empty and path.exists():
        seed_lookup(path, db_url)
