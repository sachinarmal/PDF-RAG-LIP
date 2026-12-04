"""Layout-aware PDF text extraction with a hybrid text-layer + OCR strategy.

Many Maharashtra Legislature bulletins are produced from MS Word with legacy Devanagari
fonts (Kokila / DVOT / DVBW) whose ToUnicode maps are broken: ``पहिले अधिवेशन`` extracts as
``पवहले अवधिेशन`` and several consonants collapse onto the same code point, so the text
layer *cannot* be repaired by a character map. The layer is still perfectly reliable for:

* geometry (line boxes, reading order, indentation, table grid),
* digits (``३२०९८``), Latin words (``ENT``, ``HIV``), ``*`` markers and ``-----`` rules.

So for a garbled document we OCR each page with Tesseract (``mar+eng``), assign every OCR
word to the text-layer line whose box contains it, and then overwrite OCR's digits /
Latin tokens / leading markers with the trusted text-layer tokens. Tables are detected
from the vector grid (PyMuPDF ``find_tables``) and OCR'd cell by cell into Markdown.
Pages without any text layer (scans) fall back to pure OCR line grouping.
"""

from __future__ import annotations

import io
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import pymupdf
from PIL import Image

from .config import settings
from .textnorm import (
    clean_spaces,
    devanagari_letter_count,
    fix_common_ocr,
    garble_score,
    is_garbled,
    nfc,
)

log = logging.getLogger(__name__)
os.environ.setdefault("OMP_THREAD_LIMIT", "1")  # one tesseract thread per call; we parallelise pages

_LETTER = re.compile(r"[A-Za-zऀ-॥॰-ॿ]")
_DIGIT_GROUP = re.compile(r"[0-9०-९]+")
_LATIN_WORD = re.compile(r"[A-Za-z]+")


@dataclass
class Line:
    page: int
    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    kind: str = "text"  # text | table | separator
    raw: str = ""  # text-layer string (possibly garbled)
    source: str = "text"  # text | hybrid | ocr | table


@dataclass
class ExtractedDocument:
    path: str
    page_count: int
    lines: list[Line]
    method: str  # text | hybrid-ocr | ocr
    garble_score: float
    page_width: float
    warnings: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- OCR utils
def _tesseract():
    import pytesseract  # imported lazily so text-only installs work

    return pytesseract


def _render(page: pymupdf.Page, dpi: int, clip=None) -> Image.Image:
    pix = page.get_pixmap(dpi=dpi, clip=clip)
    return Image.open(io.BytesIO(pix.tobytes("png")))


def _ocr_text(img: Image.Image, lang: str, psm: int) -> str:
    return _tesseract().image_to_string(img, lang=lang, config=f"--psm {psm}")


def _ocr_words(img: Image.Image, lang: str, psm: int = 6) -> list[dict]:
    pt = _tesseract()
    d = pt.image_to_data(img, lang=lang, config=f"--psm {psm}", output_type=pt.Output.DICT)
    words = []
    for i, txt in enumerate(d["text"]):
        txt = (txt or "").strip()
        if not txt or float(d["conf"][i]) < 0:
            continue
        words.append(
            {
                "text": txt,
                "x0": d["left"][i], "y0": d["top"][i],
                "x1": d["left"][i] + d["width"][i], "y1": d["top"][i] + d["height"][i],
                "key": (d["block_num"][i], d["par_num"][i], d["line_num"][i]),
            }
        )
    return words


# --------------------------------------------------------------------- text-layer lines
def _text_layer_lines(page: pymupdf.Page) -> list[tuple[pymupdf.Rect, str]]:
    """Visual lines (spans on the same baseline merged left→right)."""
    raw = []
    for b in page.get_text("dict")["blocks"]:
        for l in b.get("lines", []):
            for s in l["spans"]:
                if s["text"].strip():
                    raw.append((pymupdf.Rect(s["bbox"]), s["text"]))
    raw.sort(key=lambda t: (round(t[0].y1, 0), t[0].x0))
    rows: list[list[tuple[pymupdf.Rect, str]]] = []
    for r, t in raw:
        placed = False
        for row in rows[-3:]:
            rr = row[0][0]
            ov = min(rr.y1, r.y1) - max(rr.y0, r.y0)
            if ov > 0.55 * min(rr.height, r.height):
                row.append((r, t))
                placed = True
                break
        if not placed:
            rows.append([(r, t)])
    out = []
    for row in rows:
        row.sort(key=lambda t: t[0].x0)
        rect = pymupdf.Rect(row[0][0])
        text = ""
        for r, t in row:
            if text and r.x0 - rect.x1 > 2 and not text.endswith(" "):
                text += " "
            text += t
            rect |= r
        out.append((rect, text))
    out.sort(key=lambda t: (t[0].y0, t[0].x0))
    return out


def _inside(rect: pymupdf.Rect, boxes: list[pymupdf.Rect]) -> bool:
    c = pymupdf.Point((rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2)
    return any(b.contains(c) for b in boxes)


# ----------------------------------------------------------------- token-level repair
def _leading_nonletter(s: str) -> str:
    m = _LETTER.search(s)
    return s[: m.start()] if m else s


_DEV_RUN = re.compile(r"[ऀ-॥॰-ॿ‌‍]+")


def _compose_token(r_tok: str, o_tok: str) -> str | None:
    """Combine one text-layer token with the matching OCR token (see step 1b).

    Returns None when the OCR token has no Devanagari to contribute although the text
    layer says there should be some (i.e. OCR dropped part of the word)."""
    runs = list(_DEV_RUN.finditer(r_tok))
    if not runs:
        return r_tok  # digits / Latin / punctuation only: text layer is authoritative
    if len(runs) > 1:
        return o_tok  # e.g. 'बी.व्हि.जी.' — keep OCR, later steps fix digits/Latin
    pre, suf = r_tok[: runs[0].start()], r_tok[runs[0].end():]
    oruns = list(_DEV_RUN.finditer(o_tok))
    if not oruns:
        return None
    if not pre and not suf:
        return o_tok  # pure Devanagari word: nothing trusted to contribute
    longest = max(oruns, key=lambda m: len(m.group()))
    span = o_tok[oruns[0].start(): oruns[-1].end()]
    junk = len(span) - sum(len(m.group()) for m in oruns)
    core = span if junk <= 1 else longest.group()
    return pre + core + suf


def repair_with_text_layer(raw: str, ocr: str) -> tuple[str, bool]:
    """Overwrite OCR tokens that the (garbled) text layer encodes reliably.

    Returns (repaired_text, consistent) where ``consistent`` says whether digit and Latin
    token counts agreed between the two sources.
    """
    raw = nfc(raw)
    ocr = nfc(clean_spaces(ocr))
    consistent = True
    # 1. leading markers such as "(१) *  ३२०९८ " or "(२) " are pure digits/punctuation
    rp, op = _leading_nonletter(raw).strip(), _leading_nonletter(ocr)
    if rp:
        ocr = clean_spaces(rp) + " " + ocr[len(op):].lstrip()
    # 1b. token-level composition when whitespace tokenisation agrees: the non-Devanagari
    #     parts of each token (Latin, digits, '/', '%', brackets, commas…) come from the
    #     text layer, the Devanagari letters from OCR.
    rt, ot = raw.split(), ocr.split()
    if len(rt) == len(ot):
        composed = []
        for r_tok, o_tok in zip(rt, ot):
            c = _compose_token(r_tok, o_tok)
            if c is None:
                consistent = False
                c = o_tok
            composed.append(c)
        ocr = " ".join(composed)
    # 2. digit groups
    rd, od = _DIGIT_GROUP.findall(raw), list(_DIGIT_GROUP.finditer(ocr))
    if len(rd) == len(od):
        for m, good in zip(reversed(od), reversed(rd)):
            ocr = ocr[: m.start()] + good + ocr[m.end():]
    else:
        consistent = False
    # 3. Latin words
    rl, ol = _LATIN_WORD.findall(raw), list(_LATIN_WORD.finditer(ocr))
    if len(rl) == len(ol):
        for m, good in zip(reversed(ol), reversed(rl)):
            ocr = ocr[: m.start()] + good + ocr[m.end():]
    else:
        consistent = False
    # 4. asterisk marker present in text layer but lost by OCR
    if "*" in raw and "*" not in ocr:
        consistent = False
    # 5. Tesseract reads curly closing quotes (’ ”) as '*' or '?'; the text layer's
    #    punctuation counts are trustworthy, so turn surplus ones back into quotes.
    quote = "'" if ("’" in raw or "'" in raw) else '"'
    for ch in ("*", "?"):
        surplus = ocr.count(ch) - raw.count(ch)
        if surplus > 0:
            # prefer occurrences glued to a word and not at end of line
            idxs = [i for i, c in enumerate(ocr) if c == ch and i < len(ocr.rstrip()) - 1]
            for i in reversed(idxs[:surplus]):
                ocr = ocr[:i] + quote + ocr[i + 1:]
    return fix_common_ocr(clean_spaces(ocr)), consistent


def _score(raw: str, text: str, consistent: bool) -> float:
    """Lower is better: disagreement with trusted text-layer facts."""
    if not text:
        return 1e6
    pen = 0.0
    if not consistent:
        pen += 3
    if _LATIN_WORD.search(text) and not _LATIN_WORD.search(raw):
        pen += 2  # OCR hallucinated Latin for Devanagari glyphs
    if len(_DIGIT_GROUP.findall(text)) != len(_DIGIT_GROUP.findall(raw)):
        pen += 2
    pen += abs(len(text.split()) - len(raw.split()))
    # garbled text keeps ~1 code point per glyph, so a much shorter result means OCR
    # silently dropped characters
    rel = (len(raw) - len(text)) / max(1, len(raw))
    pen += max(0.0, rel - 0.06) * 20
    return pen


def best_ocr_for_region(page, rect, raw: str, first: str | None, dpi: int, lang: str, psm: int = 7) -> str:
    """OCR a region, retrying with alternative settings until the result agrees with the
    text layer's trusted tokens; returns the best-scoring candidate."""
    best_t, best_s = "", 1e9

    def consider(ocr: str):
        nonlocal best_t, best_s
        ocr = clean_spaces(ocr.replace("\n", " "))
        if not ocr:
            return
        t, ok = repair_with_text_layer(raw, ocr)
        sc = _score(raw, t, ok)
        if sc < best_s:
            best_t, best_s = t, sc

    if first:
        consider(first)
    attempts = [(dpi, lang), (dpi, "mar"), (int(dpi * 4 / 3), lang), (int(dpi * 4 / 3), "mar")]
    for d, lg in attempts:
        if best_s == 0:
            break
        consider(_ocr_text(_render(page, d, clip=rect), lg, psm))
    return best_t


# --------------------------------------------------------------------------- tables
def _md_escape(s: str) -> str:
    return clean_spaces(s.replace("\n", " ")).replace("|", "\\|")


def _table_markdown(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    ncol = max(len(r) for r in rows)
    rows = [r + [""] * (ncol - len(r)) for r in rows]
    out = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * ncol]
    out += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(out)


def _extract_table(page, table, ocr: bool, dpi: int, lang: str) -> list[list[str]]:
    rows: list[list[str]] = []
    for row in table.rows:
        cells = []
        for cb in row.cells:
            if cb is None:
                cells.append("")
                continue
            rect = pymupdf.Rect(cb)
            raw = nfc(page.get_textbox(rect))
            txt = clean_spaces(raw.replace("\n", " "))
            if ocr and devanagari_letter_count(raw) > 0:
                txt = best_ocr_for_region(page, rect + (1, 1, -1, -1), txt, None, dpi, lang, psm=6)
            cells.append(_md_escape(txt))
        if any(c for c in cells):
            rows.append(cells)
    return rows


# --------------------------------------------------------------------- page drivers
def _page_lines(doc_path: str, pno: int, use_ocr: bool, dpi: int, lang: str) -> list[Line]:
    doc = pymupdf.open(doc_path)  # one handle per thread (PyMuPDF is not thread-safe)
    try:
        page = doc[pno]
        H = page.rect.height
        tl = _text_layer_lines(page)
        try:
            tables = [t for t in page.find_tables().tables if t.row_count >= 2 and t.col_count >= 2]
        except Exception:  # pragma: no cover - table finder is best-effort
            tables = []
        tboxes = [pymupdf.Rect(t.bbox) for t in tables]
        page_no = pno + 1
        out: list[Line] = []

        if not tl:  # scanned page: pure OCR
            return _pure_ocr_page(page, page_no, dpi, lang)

        words: list[dict] = []
        scale = 72.0 / dpi
        img = None
        if use_ocr:
            img = _render(page, dpi)
            if tboxes:  # blank tables so they don't pollute line OCR
                from PIL import ImageDraw

                dr = ImageDraw.Draw(img)
                for b in tboxes:
                    dr.rectangle([b.x0 / scale, b.y0 / scale, b.x1 / scale, b.y1 / scale], fill="white")
            words = _ocr_words(img, lang, 6)
            for w in words:
                w["cx"] = (w["x0"] + w["x1"]) / 2 * scale
                w["cy"] = (w["y0"] + w["y1"]) / 2 * scale

        lines_geo = [(r, t) for r, t in tl if not _inside(r, tboxes)]
        assigned: dict[int, list[dict]] = {i: [] for i in range(len(lines_geo))}
        for w in words:
            best, bestd = None, 1e9
            for i, (r, _) in enumerate(lines_geo):
                if r.x0 - 6 <= w["cx"] <= r.x1 + 6 and r.y0 - 3 <= w["cy"] <= r.y1 + 3:
                    d = abs((r.y0 + r.y1) / 2 - w["cy"])
                    if d < bestd:
                        best, bestd = i, d
            if best is not None:
                assigned[best].append(w)

        for i, (r, raw) in enumerate(lines_geo):
            raw_c = clean_spaces(nfc(raw))
            # running page number at the top of the page
            if r.y1 < 0.11 * H and re.fullmatch(r"[0-9०-९]{1,3}", raw_c):
                continue
            kind = "separator" if re.fullmatch(r"[-–—_ ]{5,}", raw_c) else "text"
            if not use_ocr or devanagari_letter_count(raw_c) == 0:
                out.append(Line(page_no, raw_c, r.x0, r.y0, r.x1, r.y1, kind, raw_c, "text"))
                continue
            ws = sorted(assigned[i], key=lambda w: w["x0"])
            ocr_txt = " ".join(w["text"] for w in ws)
            rect = pymupdf.Rect(r.x0 - 2, r.y0 - 1.5, r.x1 + 2, r.y1 + 1.5)
            text = best_ocr_for_region(page, rect, raw_c, ocr_txt, dpi, lang, psm=7)
            out.append(Line(page_no, text, r.x0, r.y0, r.x1, r.y1, kind, raw_c, "hybrid"))

        for t, b in zip(tables, tboxes):
            rows = _extract_table(page, t, use_ocr, dpi, lang)
            if rows:
                ln = Line(page_no, _table_markdown(rows), b.x0, b.y0, b.x1, b.y1, "table", "", "table")
                ln.rows = rows  # type: ignore[attr-defined]
                out.append(ln)
        out.sort(key=lambda l: (l.y0, l.x0))
        return out
    finally:
        doc.close()


def _pure_ocr_page(page, page_no: int, dpi: int, lang: str) -> list[Line]:
    img = _render(page, dpi)
    words = _ocr_words(img, lang, 4)
    scale = 72.0 / dpi
    groups: dict[tuple, list[dict]] = {}
    for w in words:
        groups.setdefault(w["key"], []).append(w)
    out = []
    for ws in groups.values():
        ws.sort(key=lambda w: w["x0"])
        text = fix_common_ocr(clean_spaces(" ".join(w["text"] for w in ws)))
        x0 = min(w["x0"] for w in ws) * scale
        y0 = min(w["y0"] for w in ws) * scale
        x1 = max(w["x1"] for w in ws) * scale
        y1 = max(w["y1"] for w in ws) * scale
        if y1 < 0.08 * page.rect.height and re.fullmatch(r"[0-9०-९]{1,3}", text):
            continue
        kind = "separator" if re.fullmatch(r"[-–—_ ]{5,}", text) else "text"
        out.append(Line(page_no, text, x0, y0, x1, y1, kind, "", "ocr"))
    out.sort(key=lambda l: (l.y0, l.x0))
    return out


def _merge_cross_page_tables(lines: list[Line]) -> list[Line]:
    out: list[Line] = []
    for ln in lines:
        prev = out[-1] if out else None
        if (
            ln.kind == "table" and prev is not None and prev.kind == "table"
            and prev.page == ln.page - 1
            and len(getattr(prev, "rows", [[]])[0]) == len(getattr(ln, "rows", [[]])[0])
        ):
            rows = prev.rows + [r for r in ln.rows if r != prev.rows[0]]  # type: ignore[attr-defined]
            prev.rows = rows  # type: ignore[attr-defined]
            prev.text = _table_markdown(rows)
            continue
        out.append(ln)
    return out


def extract_pdf(path: str, ocr_mode: str | None = None, dpi: int | None = None,
                lang: str | None = None, page_workers: int = 4) -> ExtractedDocument:
    ocr_mode = ocr_mode or settings.ocr_mode
    dpi = dpi or settings.ocr_dpi
    lang = lang or settings.ocr_lang
    doc = pymupdf.open(path)
    n = doc.page_count
    width = doc[0].rect.width if n else 595
    full = "".join(doc[i].get_text() for i in range(n))
    doc.close()
    score = garble_score(full)
    no_text = devanagari_letter_count(full) < 20 and len(full.strip()) < 50 * max(n, 1)
    if ocr_mode == "always":
        use_ocr = True
    elif ocr_mode == "never":
        use_ocr = False
    else:
        use_ocr = is_garbled(full) or no_text
    warnings = []
    if ocr_mode == "never" and is_garbled(full):
        warnings.append(f"text layer looks garbled (score {score:.2f}) but OCR is disabled")
    with ThreadPoolExecutor(max_workers=max(1, page_workers)) as ex:
        pages = list(ex.map(lambda p: _page_lines(path, p, use_ocr, dpi, lang), range(n)))
    lines = _merge_cross_page_tables([l for pl in pages for l in pl])
    method = "ocr" if no_text else ("hybrid-ocr" if use_ocr else "text")
    log.info("extracted %s: %d pages, %d lines, method=%s, garble=%.3f", path, n, len(lines), method, score)
    return ExtractedDocument(path, n, lines, method, score, width, warnings)
