"""Rule-based parser: extracted lines → bulletin header + question records."""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, field
from datetime import date

from .extract import ExtractedDocument, Line
from .textnorm import (
    clean_spaces,
    normalize_honorific_spacing,
    parse_marathi_date,
    session_type_english,
    split_honorific,
    to_ascii_digits,
)

HON = r"(?:श्रीमती|श्री|सौ|डॉ|कुमारी|कु|ॲड|अॅड|अ‍ॅड|प्रा)\s*\.?"
QSTART = re.compile(r"^\(\s*([०-९0-9]{1,3})\s*\)\s*(\*?)\s*([०-९0-9]{3,6})\s+(.*)$")
MINISTER = re.compile(
    r"^\s*((?:श्रीमती|श्री\s*\.|सौ\s*\.|डॉ\s*\.|कुमारी|कु\s*\.|ॲड\s*\.|अॅड\s*\.|प्रा\s*\.)\s*[^:()०-९0-9\n]{2,60}?)\s*:\s*(.*)$"
)
SUBQ = re.compile(r"^\(\s*[०-९0-9]{1,2}\s*\)|^[०-९0-9]{1,2}\s*[.)]\s")
MLA_SPLIT = re.compile(r"\s*(?:,|\s+व\s+|\s+आणि\s+)\s*(?=" + HON + ")")
FOOTER = re.compile(r"^\s*विधान\s*भवन")


@dataclass
class ParsedMLA:
    raw: str
    honorific: str | None
    name: str
    constituency: str | None


@dataclass
class ParsedQuestion:
    serial_no: int | None
    official_question_number: str
    has_star_marker: bool
    subject: str
    mlas: list[ParsedMLA]
    department_or_portfolio: str | None
    responding_minister: str | None
    original_question: str
    response_to_question: str
    page_start: int
    page_end: int
    warnings: list[str] = field(default_factory=list)


@dataclass
class ParsedHeader:
    state_and_assembly: str | None = None
    session_type: str | None = None
    session_type_en: str | None = None
    session_year: int | None = None
    list_type: str | None = None
    question_type: str | None = None  # Starred / Unstarred
    session_date: date | None = None
    session_date_raw: str | None = None
    alt_calendar_date_raw: str | None = None
    declared_question_count: int | None = None
    departments: list[str] = field(default_factory=list)


@dataclass
class ParsedDocument:
    header: ParsedHeader
    questions: list[ParsedQuestion]
    warnings: list[str] = field(default_factory=list)


# ----------------------------------------------------------------------------- helpers
class _Layout:
    def __init__(self, lines: list[Line]):
        xs0 = [round(l.x0) for l in lines if l.kind == "text" and len(l.text) > 40]
        xs1 = [l.x1 for l in lines if l.kind == "text" and len(l.text) > 40]
        self.left = statistics.mode(xs0) if xs0 else 72
        self.right = statistics.quantiles(xs1, n=10)[-1] if len(xs1) >= 10 else (max(xs1) if xs1 else 520)

    def is_centered(self, l: Line) -> bool:
        return l.x0 > self.left + 8 and l.x1 < self.right - 8

    def paragraphs(self, lines: list[Line]) -> str:
        """Re-flow wrapped PDF lines into paragraphs; tables become Markdown blocks."""
        parts: list[str] = []
        cur = ""
        prev: Line | None = None
        for l in lines:
            if l.kind == "separator":
                continue
            if l.kind == "table":
                if cur:
                    parts.append(cur)
                    cur = ""
                parts.append(l.text)
                prev = None
                continue
            t = clean_spaces(l.text)
            if not t:
                continue
            new_para = (
                prev is None
                or bool(SUBQ.match(t))
                or l.x0 > self.left + 12
                or (prev.x1 < self.right - 35)
            )
            if new_para:
                if cur:
                    parts.append(cur)
                cur = t
            else:
                cur = f"{cur} {t}"
            prev = l
        if cur:
            parts.append(cur)
        return "\n\n".join(p for p in parts if p.strip()).strip()


def _join(lines: list[Line]) -> str:
    return clean_spaces(" ".join(l.text for l in lines if l.kind == "text"))


def parse_mlas(segment: str) -> list[ParsedMLA]:
    segment = clean_spaces(segment).strip(" :,")
    out = []
    for part in MLA_SPLIT.split(segment):
        part = part.strip(" ,:")
        if not part:
            continue
        m = re.search(r"\(([^()]*)\)\s*$", part)
        constituency = clean_spaces(m.group(1)) if m else None
        name_part = part[: m.start()].strip() if m else part
        hon, name = split_honorific(name_part)
        out.append(ParsedMLA(part, hon, clean_spaces(name.replace(" - ", "-").replace("- ", "-").replace(" -", "-")), constituency))
    return out


def _parse_header(lines: list[Line]) -> ParsedHeader:
    h = ParsedHeader()
    for l in lines:
        t = clean_spaces(l.text)
        if not t or l.kind != "text":
            continue
        if h.state_and_assembly is None and re.search(r"विधान\s*(सभा|परिषद)|विधानसभा|विधानपरिषद", t):
            h.state_and_assembly = t
        elif h.session_type is None and "अधिवेशन" in t:
            m = re.match(r"(.*?अधिवेशन)\s*,?\s*([०-९0-9]{4})?", t)
            h.session_type = clean_spaces(m.group(1)) if m else t
            if m and m.group(2):
                h.session_year = int(to_ascii_digits(m.group(2)))
            h.session_type_en = session_type_english(h.session_type)
        elif h.list_type is None and "यादी" in t and "प्रश्न" in t:
            h.list_type = t
            if "अतारांकित" in t:
                h.question_type = "Unstarred"
            elif "तारांकित" in t:
                h.question_type = "Starred"
        elif h.session_date_raw is None and ("दिनांक" in t or re.search(r"\d{1,2}\s+\w+,?\s+\d{4}", to_ascii_digits(t))):
            greg, _, alt = t.partition("/")
            h.session_date_raw = clean_spaces(greg)
            h.alt_calendar_date_raw = clean_spaces(alt) or None
            h.session_date = parse_marathi_date(greg)
        elif "एकूण संख्या" in t or "एकुण संख्या" in t:
            m = re.search(r"([०-९0-9]+)\s*$", t)
            if m:
                h.declared_question_count = int(to_ascii_digits(m.group(1)))
        else:
            m = re.match(r"^\(?\s*[०-९0-9]{1,2}\s*\)\s*(.+?मंत्री)\s*$", t)
            if m:
                h.departments.append(clean_spaces(m.group(1)))
    if h.session_year is None and h.session_date:
        h.session_year = h.session_date.year
    return h


def _parse_question(lay: _Layout, qlines: list[Line], subject: str) -> ParsedQuestion:
    warnings: list[str] = []
    m = QSTART.match(clean_spaces(qlines[0].text))
    assert m
    serial = int(to_ascii_digits(m.group(1)))
    star = m.group(2) == "*"
    number = to_ascii_digits(m.group(3))

    # --- locate end of the "lead-in" (…खुलासा करतील काय :-)
    lead_end = 0
    acc = ""
    for i, l in enumerate(qlines[:8]):
        acc += " " + l.text
        if re.search(r"करतील\s*काय|खुलासा\s+करावा|:-\s*$", acc):
            lead_end = i
            break
    lead_lines = qlines[: lead_end + 1]
    lead = _join(lead_lines)
    lead = QSTART.match(lead).group(4) if QSTART.match(lead) else lead

    # MLA segment / department
    mla_seg, dept = lead, None
    mm = re.search(r"[:：]\s*सन्माननीय\s+", lead)
    if mm:
        mla_seg = lead[: mm.start()]
        rest = lead[mm.end():]
        dm = re.match(r"(.*?)\s*(?:मंत्री|मंत्रीमहोदय)?\s*(?:पुढील|यांनी)\s", rest)
        dept_text = dm.group(1) if dm else rest.split("पुढील")[0]
        dept = clean_spaces(re.sub(r"\s*मंत्री\s*$", "", dept_text)) or None
        if dept and re.fullmatch(r"मुख्य", dept):
            dept = "मुख्यमंत्री"
        lead_prompt = "सन्माननीय " + rest
    else:
        warnings.append("could not locate 'सन्माननीय <department> मंत्री' lead-in")
        lead_prompt = lead
    mlas = parse_mlas(mla_seg)
    if not mlas:
        warnings.append("no asking MLA parsed")

    # --- minister / answer split
    ans_idx = None
    for i in range(lead_end + 1, len(qlines)):
        l = qlines[i]
        if l.kind == "text" and MINISTER.match(clean_spaces(l.text)) and "सन्माननीय" not in l.text:
            ans_idx = i
            break
    minister = None
    if ans_idx is None:
        warnings.append("responding minister line not found")
        q_body_lines, a_lines = qlines[lead_end + 1:], []
    else:
        q_body_lines = qlines[lead_end + 1: ans_idx]
        mm2 = MINISTER.match(clean_spaces(qlines[ans_idx].text))
        minister = normalize_honorific_spacing(mm2.group(1))
        first = Line(**{**qlines[ans_idx].__dict__, "text": mm2.group(2)})
        a_lines = ([first] if mm2.group(2).strip() else []) + qlines[ans_idx + 1:]

    lead_prompt = clean_spaces(lead_prompt)
    original = lead_prompt + ("\n\n" + lay.paragraphs(q_body_lines) if q_body_lines else "")
    response = lay.paragraphs(a_lines)
    if not response:
        warnings.append("empty response text")
    return ParsedQuestion(
        serial_no=serial,
        official_question_number=number,
        has_star_marker=star,
        subject=subject,
        mlas=mlas,
        department_or_portfolio=dept,
        responding_minister=minister,
        original_question=original.strip(),
        response_to_question=response,
        page_start=qlines[0].page,
        page_end=qlines[-1].page,
        warnings=warnings,
    )


def parse_document(doc: ExtractedDocument) -> ParsedDocument:
    lines = list(doc.lines)
    # cut printer's footer ("विधान भवन : … सचिव")
    for i, l in enumerate(lines):
        if l.kind == "text" and FOOTER.match(l.text) and i > len(lines) // 2:
            lines = lines[:i]
            break
    lay = _Layout(lines)
    starts = [i for i, l in enumerate(lines) if l.kind == "text" and QSTART.match(clean_spaces(l.text))]
    warnings: list[str] = []
    if not starts:
        return ParsedDocument(_parse_header(lines), [], ["no question blocks found"])
    first = starts[0]
    # header = everything up to the last separator before the first question's subject
    seps_before = [i for i in range(first) if lines[i].kind == "separator"]
    header_end = seps_before[-1] if seps_before else max(0, first - 2)
    header = _parse_header(lines[:header_end])

    questions: list[ParsedQuestion] = []
    prev_boundary = header_end
    for n, s in enumerate(starts):
        nxt = starts[n + 1] if n + 1 < len(starts) else len(lines)
        # subject: lines between previous boundary and this start
        subj_lines = [l for l in lines[prev_boundary + 1: s] if l.kind == "text"]
        subject = _join(subj_lines)
        # body end: first separator after start; fallback to centred subject lines of next q
        end = None
        for j in range(s + 1, nxt):
            if lines[j].kind == "separator":
                end = j
                break
        if end is None:
            end = nxt
            while end - 1 > s and lines[end - 1].kind == "text" and lay.is_centered(lines[end - 1]) and n + 1 < len(starts):
                end -= 1
            warnings.append(f"Q{n + 1}: no separator after answer; used layout heuristic")
        q = _parse_question(lay, lines[s:end], subject)
        questions.append(q)
        prev_boundary = end if end < nxt and lines[end].kind == "separator" else end - 1

    if header.declared_question_count is not None and header.declared_question_count != len(questions):
        warnings.append(
            f"declared question count {header.declared_question_count} != parsed {len(questions)}"
        )
    return ParsedDocument(header, questions, warnings)
