"""Optional AI verification pass using Claude vision (enable with ``--llm`` / ``LIP_LLM=1``).

The rule-based OCR pipeline is authoritative. Claude is shown the rendered page images
plus the extracted record and asked only to fix OCR character errors. Every proposed
change goes through a *grounding guard*: it is accepted only if it stays very close to the
OCR text (high similarity, near-identical length, same number of MLAs), so the model can
correct ``बरुण`` → ``वरुण`` but cannot rewrite, summarise, truncate or invent content.
"""

from __future__ import annotations

import base64
import json
import logging
import threading
import time

import pymupdf

from .config import settings
from .textnorm import similarity

log = logging.getLogger(__name__)

_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["subject", "mlas", "responding_minister", "department_or_portfolio",
                 "original_question", "response_to_question", "corrections"],
    "properties": {
        "subject": {"type": "string"},
        "mlas": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["honorific", "name", "constituency"],
                "properties": {
                    "honorific": {"type": "string"},
                    "name": {"type": "string"},
                    "constituency": {"type": "string"},
                },
            },
        },
        "responding_minister": {"type": "string"},
        "department_or_portfolio": {"type": "string"},
        "original_question": {"type": "string"},
        "response_to_question": {"type": "string"},
        "corrections": {"type": "array", "items": {"type": "string"}},
    },
}

_SYSTEM = (
    "You proofread OCR output of Maharashtra Legislative Assembly question-and-answer bulletins "
    "(Marathi, Devanagari script, with some English). You receive page images and a JSON record "
    "extracted from them. Return the same record with OCR character errors corrected so that every "
    "field matches the printed page exactly. Rules: keep the existing structure, paragraph breaks "
    "and Markdown tables; never summarise, translate, reorder, shorten or add content; keep "
    "Devanagari digits as printed; if a field is already correct return it unchanged. List each "
    "change you made in `corrections` as 'old → new'."
)


class RateLimiter:
    """Concurrency cap + minimum spacing between request starts (requests per minute)."""

    def __init__(self, max_concurrency: int, rpm: int):
        self.sem = threading.BoundedSemaphore(max(1, max_concurrency))
        self.interval = 60.0 / max(1, rpm)
        self._lock = threading.Lock()
        self._next = 0.0

    def __enter__(self):
        self.sem.acquire()
        with self._lock:
            now = time.monotonic()
            wait = max(0.0, self._next - now)
            self._next = max(now, self._next) + self.interval
        if wait:
            time.sleep(wait)
        return self

    def __exit__(self, *exc):
        self.sem.release()


_limiter = RateLimiter(settings.llm_max_concurrency, settings.llm_requests_per_minute)


def _page_images(pdf_path: str, first: int, last: int, dpi: int = 200) -> list[dict]:
    blocks = []
    with pymupdf.open(pdf_path) as doc:
        for p in range(first - 1, min(last, doc.page_count)):
            png = doc[p].get_pixmap(dpi=dpi).tobytes("png")
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                       "data": base64.standard_b64encode(png).decode()}})
    return blocks


def _accept(old: str | None, new: str | None, long: bool) -> bool:
    if not new or old is None:
        return False
    if old == new:
        return True
    ratio = len(new) / max(1, len(old))
    if long:
        return similarity(old, new) >= 0.92 and 0.95 <= ratio <= 1.05
    return similarity(old, new) >= 0.6 and 0.6 <= ratio <= 1.6


class LLMVerifier:
    def __init__(self, model: str | None = None):
        import anthropic  # lazy import: optional dependency

        self.anthropic = anthropic
        self.client = anthropic.Anthropic(max_retries=4)
        self.model = model or settings.llm_model

    def verify(self, pdf_path: str, draft: dict) -> tuple[dict, list[str]]:
        """Return (accepted_updates, notes). ``draft`` holds the rule-based fields."""
        payload = {k: draft[k] for k in ("subject", "mlas", "responding_minister", "department_or_portfolio",
                                        "original_question", "response_to_question")}
        content = _page_images(pdf_path, draft["page_start"], draft["page_end"])
        content.append({"type": "text", "text": "Extracted record (JSON):\n" + json.dumps(payload, ensure_ascii=False)})
        notes: list[str] = []
        try:
            with _limiter:
                with self.client.beta.messages.stream(
                    model=self.model,
                    max_tokens=64000,
                    system=_SYSTEM,
                    betas=["server-side-fallback-2026-07-01"],
                    fallbacks="default",
                    output_config={"effort": "medium",
                                   "format": {"type": "json_schema", "schema": _SCHEMA}},
                    messages=[{"role": "user", "content": content}],
                ) as stream:
                    msg = stream.get_final_message()
        except self.anthropic.RateLimitError as e:
            return {}, [f"LLM rate-limited, kept OCR result ({e.status_code})"]
        except self.anthropic.APIStatusError as e:
            return {}, [f"LLM API error {e.status_code}, kept OCR result"]
        except self.anthropic.APIConnectionError:
            return {}, ["LLM connection error, kept OCR result"]

        if msg.stop_reason == "refusal":
            return {}, ["LLM declined, kept OCR result"]
        if msg.stop_reason == "max_tokens":
            return {}, ["LLM output truncated, kept OCR result"]
        text = next((b.text for b in msg.content if b.type == "text"), "")
        try:
            out = json.loads(text)
        except json.JSONDecodeError:
            return {}, ["LLM returned invalid JSON, kept OCR result"]

        updates: dict = {}
        for field, long in (("subject", False), ("responding_minister", False),
                            ("department_or_portfolio", False), ("original_question", True),
                            ("response_to_question", True)):
            new = out.get(field)
            if new == draft.get(field):
                continue
            if _accept(draft.get(field), new, long):
                updates[field] = new
            else:
                notes.append(f"LLM change to {field} rejected by grounding guard")
        new_mlas = out.get("mlas") or []
        if len(new_mlas) == len(draft["mlas"]):
            merged = []
            for old, new in zip(draft["mlas"], new_mlas):
                m = dict(old)
                for k in ("name", "constituency"):
                    if new.get(k) and _accept(old.get(k), new[k], False):
                        m[k] = new[k]
                merged.append(m)
            updates["mlas"] = merged
        elif new_mlas:
            notes.append("LLM changed number of MLAs — rejected")
        if out.get("corrections"):
            log.info("LLM corrections: %s", out["corrections"][:20])
        return updates, notes
