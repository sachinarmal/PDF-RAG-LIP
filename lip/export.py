"""Export filtered question records to .xlsx / .csv / .json without truncation."""

from __future__ import annotations

import csv
import io
import json

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

FIELDS = [
    ("state_and_assembly", "1. State and Assembly"),
    ("session_date", "2. Session date"),
    ("session_type", "3. Session type"),
    ("official_question_number", "4. Official question number"),
    ("question_type", "5. Question type"),
    ("asking_mla_name", "6. Asking MLA name"),
    ("mla_political_party", "7. MLA political party"),
    ("mla_constituency", "8. MLA constituency"),
    ("responding_minister", "9. Responding minister"),
    ("department_or_portfolio", "10. Department or portfolio"),
    ("original_question", "11. Original question"),
    ("response_to_question", "12. Response to question"),
    ("subject", "Subject"),
    ("session_date_raw", "Session date (as printed)"),
    ("serial_no", "Serial no."),
    ("page_start", "Page from"),
    ("page_end", "Page to"),
    ("source_file", "Source file"),
    ("needs_review", "Needs review"),
    ("review_notes", "Review notes"),
    ("id", "Record id"),
]
EXCEL_CELL_LIMIT = 32767  # hard Excel limit; longer text is continued in extra columns


def _flat(d: dict) -> dict:
    d = dict(d)
    d["review_notes"] = "; ".join(d.get("review_notes") or [])
    return d


def to_json(rows: list[dict]) -> bytes:
    return json.dumps(rows, ensure_ascii=False, indent=2).encode("utf-8")


def to_csv(rows: list[dict]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, quoting=csv.QUOTE_ALL)
    w.writerow([k for k, _ in FIELDS])
    for r in map(_flat, rows):
        w.writerow(["" if r.get(k) is None else r.get(k) for k, _ in FIELDS])
    return ("﻿" + buf.getvalue()).encode("utf-8")  # BOM so Excel opens Devanagari correctly


def to_xlsx(rows: list[dict]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "questions"
    flat = list(map(_flat, rows))
    # spill columns for any text exceeding Excel's per-cell limit
    spill: dict[str, int] = {}
    for r in flat:
        for k, _ in FIELDS:
            v = r.get(k)
            if isinstance(v, str) and len(v) > EXCEL_CELL_LIMIT:
                spill[k] = max(spill.get(k, 1), -(-len(v) // EXCEL_CELL_LIMIT))
    headers, keys = [], []
    for k, label in FIELDS:
        n = spill.get(k, 1)
        for i in range(n):
            headers.append(label if i == 0 else f"{label} (cont. {i + 1})")
            keys.append((k, i))
    ws.append(headers)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1F4E79")
        c.alignment = Alignment(wrap_text=True, vertical="top")
    for r in flat:
        row = []
        for k, i in keys:
            v = r.get(k)
            if isinstance(v, str) and spill.get(k, 1) > 1:
                v = v[i * EXCEL_CELL_LIMIT:(i + 1) * EXCEL_CELL_LIMIT]
            elif i > 0:
                v = None
            row.append(v)
        ws.append(row)
    widths = {"original_question": 80, "response_to_question": 80, "subject": 50, "asking_mla_name": 35}
    for idx, (k, _) in enumerate(keys, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = widths.get(k, 18)
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions

    # second sheet: one row per (question, MLA) for per-MLA / per-party analysis
    ws2 = wb.create_sheet("question_mlas")
    ws2.append(["question_id", "official_question_number", "session_date", "position", "honorific",
                "mla_name", "mla_name_raw", "constituency", "political_party", "party_match"])
    for r in rows:
        for m in r.get("mlas", []):
            ws2.append([r["id"], r["official_question_number"], r["session_date"], m["position"], m["honorific"],
                        m["mla_name"], m["mla_name_raw"], m["constituency"], m["political_party"], m["party_match"]])
    for c in ws2[1]:
        c.font = Font(bold=True)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


EXPORTERS = {
    "json": (to_json, "application/json"),
    "csv": (to_csv, "text/csv; charset=utf-8"),
    "xlsx": (to_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
}
