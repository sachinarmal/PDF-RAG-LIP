"""Devanagari / Marathi text normalisation helpers."""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from difflib import SequenceMatcher

DEV_DIGITS = "०१२३४५६७८९"
_TO_ASCII = str.maketrans(DEV_DIGITS, "0123456789")
_TO_DEV = str.maketrans("0123456789", DEV_DIGITS)

MARATHI_MONTHS = {
    "जानेवारी": 1, "फेब्रुवारी": 2, "मार्च": 3, "एप्रिल": 4, "मे": 5, "जून": 6,
    "जुलै": 7, "ऑगस्ट": 8, "ॲागस्ट": 8, "अॅागस्ट": 8, "सप्टेंबर": 9, "ऑक्टोबर": 10,
    "नोव्हेंबर": 11, "डिसेंबर": 12,
}
ENGLISH_MONTHS = {m.lower(): i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July", "August",
     "September", "October", "November", "December"], start=1)}

HONORIFICS = ["श्रीमती", "श्री.", "सौ.", "डॉ.", "कुमारी", "कु.", "ॲड.", "अॅड.", "अ‍ॅड.", "प्रा.", "ले.", "कॅप्टन"]

# Dependent vowel signs / modifiers that must follow a consonant (or nukta / another sign
# in a few legitimate combinations such as  ं after a matra).
_MATRAS = set(chr(c) for c in range(0x093E, 0x094D)) | {"ॢ", "ॣ"}
_MODIFIERS = {"ँ", "ं", "ः"}  # ँ ं ः
_VIRAMA = "्"
_NUKTA = "़"


def to_ascii_digits(s: str) -> str:
    return s.translate(_TO_ASCII)


def to_dev_digits(s: str) -> str:
    return s.translate(_TO_DEV)


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def is_consonant(ch: str) -> bool:
    o = ord(ch)
    return 0x0915 <= o <= 0x0939 or 0x0958 <= o <= 0x095F or o in (0x0978, 0x0979, 0x097A)


def devanagari_letter_count(s: str) -> int:
    return sum(1 for ch in s if 0x0900 <= ord(ch) <= 0x097F and ch not in DEV_DIGITS)


def garble_score(text: str) -> float:
    """Fraction of Devanagari dependent signs that appear in an impossible position.

    Correct Unicode Devanagari never has a vowel sign (matra) at the start of a word or
    directly after another vowel sign (e.g. ``ाां`` / ``ुुं`` / ``िै``). Word-generated PDFs
    with broken ToUnicode CMaps (legacy Kokila / DVOT fonts) produce exactly these
    patterns, so the ratio is a robust, language-agnostic garbling signal.
    """
    bad = total = 0
    prev = " "
    for ch in text:
        if ch in _MATRAS:
            total += 1
            if not (is_consonant(prev) or prev == _NUKTA):
                bad += 1
        prev = ch
    return bad / total if total else 0.0


def is_garbled(text: str, threshold: float = 0.02) -> bool:
    return devanagari_letter_count(text) > 20 and garble_score(text) > threshold


def clean_spaces(s: str) -> str:
    s = s.replace(" ", " ").replace("​", "")
    s = re.sub(r"[ \t]+", " ", s)
    return s.strip()


_STANDALONE_VA = re.compile(r"(?<=[ऀ-ॿ,)]) (?:ब|a|ब्|q) (?=[ऀ-ॿ(])")


def fix_common_ocr(s: str) -> str:
    """Light, safe post-corrections for Tesseract Marathi output."""
    s = nfc(s)
    # The conjunction 'व' ("and") is frequently read as 'ब' or Latin 'a' by Tesseract;
    # a standalone 'ब' is not a Marathi word, so this substitution is safe.
    for _ in range(2):
        s = _STANDALONE_VA.sub(" व ", s)
    s = s.replace("“", "\"").replace("”", "\"").replace("‘", "'").replace("’", "'")
    return s


def normalize_honorific_spacing(name: str) -> str:
    name = clean_spaces(name)
    name = re.sub(r"^(श्री|सौ|डॉ|कु|प्रा|ॲड|अॅड)\s*\.\s*", r"\1. ", name)
    return name


def split_honorific(name: str) -> tuple[str | None, str]:
    name = normalize_honorific_spacing(name)
    for h in sorted(HONORIFICS, key=len, reverse=True):
        if name.startswith(h):
            return h, name[len(h):].strip(" .")
    return None, name


def similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


def norm_key(s: str) -> str:
    """Key used for fuzzy-ish lookups (constituency / names)."""
    s = nfc(to_ascii_digits(s or ""))
    s = re.sub(r"[\s.\-–—,()'\"]+", "", s)
    return s.lower()


def parse_marathi_date(text: str) -> date | None:
    """Parse e.g. 'सोमवार, दिनांक २३ मार्च, २०२६' or '23 March 2026' or '२३/०३/२०२६'."""
    t = to_ascii_digits(nfc(text))
    m = re.search(r"(\d{1,2})\s*([ऀ-ॿ‍]+|[A-Za-z]+)\s*,?\s*(\d{4})", t)
    if m:
        day, mon, year = int(m.group(1)), m.group(2), int(m.group(3))
        month = MARATHI_MONTHS.get(mon) or ENGLISH_MONTHS.get(mon.lower())
        if month is None:  # tolerate OCR noise on month names
            best = max(MARATHI_MONTHS, key=lambda k: similarity(k, mon))
            if similarity(best, mon) >= 0.6:
                month = MARATHI_MONTHS[best]
        if month:
            try:
                return date(year, month, day)
            except ValueError:
                return None
    m = re.search(r"(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})", t)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None
    return None


SESSION_TYPES_EN = {
    "अर्थसंकल्पीय": "Budget Session",
    "पावसाळी": "Monsoon Session",
    "हिवाळी": "Winter Session",
    "विशेष": "Special Session",
    "पहिले": "First Session",
    "दुसरे": "Second Session",
    "तिसरे": "Third Session",
    "चौथे": "Fourth Session",
}


def session_type_english(session_type: str) -> str | None:
    for k, v in SESSION_TYPES_EN.items():
        if k in (session_type or ""):
            return v
    return None
