"""Command-line interface.

    python -m lip ingest /path/to/folder [more.pdf ...] [--workers 2] [--force] [--llm] [--recursive]
    python -m lip search --party BJP --department आरोग्य --q कर्करोग
    python -m lip export --format xlsx --out results.xlsx [filters...]
    python -m lip seed-parties data/mla_party_lookup.json
    python -m lip documents
    python -m lip serve --port 8000
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date
from pathlib import Path

from .config import settings


def _add_filters(p: argparse.ArgumentParser) -> None:
    p.add_argument("--q", help="full-text search in question/answer/subject/MLA")
    p.add_argument("--party")
    p.add_argument("--mla")
    p.add_argument("--constituency")
    p.add_argument("--department")
    p.add_argument("--minister")
    p.add_argument("--question-type", choices=["Starred", "Unstarred"])
    p.add_argument("--date-from", type=date.fromisoformat)
    p.add_argument("--date-to", type=date.fromisoformat)
    p.add_argument("--number", help="official question number")
    p.add_argument("--needs-review", action="store_true", default=None)


def _filters(a) -> dict:
    return dict(q=a.q, party=a.party, mla=a.mla, constituency=a.constituency, department=a.department,
                minister=a.minister, question_type=a.question_type, date_from=a.date_from, date_to=a.date_to,
                number=a.number, needs_review=a.needs_review)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lip", description="Maharashtra Assembly Q&A PDF → SQL extractor")
    ap.add_argument("--db", help=f"SQLAlchemy URL (default {settings.database_url})")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("ingest", help="process PDFs / folders of PDFs")
    pi.add_argument("inputs", nargs="+")
    pi.add_argument("--workers", type=int, default=settings.workers, help="files processed concurrently")
    pi.add_argument("--force", action="store_true", help="re-process files already ingested (same hash)")
    pi.add_argument("--llm", action="store_true", help="Claude vision verification pass (needs API key)")
    pi.add_argument("--recursive", "-r", action="store_true")
    pi.add_argument("--ocr", choices=["auto", "always", "never"], default=None)

    ps = sub.add_parser("search", help="query stored records")
    _add_filters(ps)
    ps.add_argument("--limit", type=int, default=20)
    ps.add_argument("--full", action="store_true", help="print full question & answer text")

    pe = sub.add_parser("export", help="export filtered records")
    _add_filters(pe)
    pe.add_argument("--format", choices=["xlsx", "csv", "json"], default="xlsx")
    pe.add_argument("--out", required=True)

    pseed = sub.add_parser("seed-parties", help="load/refresh MLA→party lookup (JSON or CSV)")
    pseed.add_argument("file", nargs="?", default=str(settings.party_lookup_path))

    sub.add_parser("documents", help="list ingested documents and their status")

    pv = sub.add_parser("serve", help="run the web dashboard / API")
    pv.add_argument("--host", default="127.0.0.1")
    pv.add_argument("--port", type=int, default=8000)

    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if a.db:
        settings.database_url = a.db

    if a.cmd == "ingest":
        from .pipeline import discover_pdfs, run_batch

        if a.ocr:
            settings.ocr_mode = a.ocr
        paths = discover_pdfs(a.inputs, a.recursive)
        if not paths:
            print("No PDF files found.", file=sys.stderr)
            return 1
        print(f"Processing {len(paths)} PDF(s) with {a.workers} worker(s)…")

        def show(r):
            tag = {"done": "OK  ", "skipped": "SKIP", "error": "FAIL"}[r.status]
            extra = (f"{r.questions} questions ({r.created} new, {r.updated} updated, "
                     f"{r.needs_review} need review) in {r.seconds:.0f}s") if r.status == "done" else (r.error or "already ingested")
            print(f"[{tag}] {Path(r.path).name}: {extra}")
            for w in r.warnings[:10]:
                print(f"        warning: {w}")

        prog = run_batch(paths, workers=a.workers, force=a.force, use_llm=a.llm or None,
                         source=", ".join(a.inputs), on_result=show)
        print(f"Batch {prog.id}: {prog.done} done, {prog.skipped} skipped, {prog.failed} failed")
        return 1 if prog.failed else 0

    if a.cmd in ("search", "export"):
        from .db import question_to_dict, search_questions, session_scope

        with session_scope() as s:
            total, rows = search_questions(s, **_filters(a), limit=None if a.cmd == "export" else a.limit)
            data = [question_to_dict(r) for r in rows]
        if a.cmd == "export":
            from .export import EXPORTERS

            fn, _ = EXPORTERS[a.format]
            Path(a.out).write_bytes(fn(data))
            print(f"Exported {len(data)} record(s) → {a.out}")
            return 0
        print(f"{total} matching record(s)")
        for d in data:
            print("─" * 80)
            print(f"#{d['official_question_number']} [{d['question_type']}] {d['session_date']}  {d['subject']}")
            print(f"  MLA: {d['asking_mla_name']}  |  {d['mla_constituency']}  |  {d['mla_political_party']}")
            print(f"  Minister: {d['responding_minister']}  |  Dept: {d['department_or_portfolio']}")
            if a.full:
                print("\n  QUESTION:\n" + d["original_question"] + "\n\n  ANSWER:\n" + d["response_to_question"])
        return 0

    if a.cmd == "seed-parties":
        from .lookup import seed_lookup

        n = seed_lookup(Path(a.file))
        print(f"Upserted {n} lookup row(s). Re-run `ingest --force` to re-enrich existing records.")
        return 0

    if a.cmd == "documents":
        from sqlalchemy import select

        from .db import Document, session_scope

        with session_scope() as s:
            for d in s.execute(select(Document).order_by(Document.id)).scalars():
                print(f"{d.id:>4}  {d.status:<10} {d.parsed_question_count or 0:>3}q  "
                      f"{d.extraction_method or '-':<10} {d.filename}  {d.error or ''}".rstrip())
        return 0

    if a.cmd == "serve":
        import uvicorn

        uvicorn.run("lip.web.app:app", host=a.host, port=a.port)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
