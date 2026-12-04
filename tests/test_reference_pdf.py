"""Integration test against the reference bulletin (MAR23-ASSEMBLY.pdf). Needs Tesseract + mar."""

import shutil
from datetime import date
from pathlib import Path

import pytest

PDF = Path(__file__).resolve().parent.parent / "MAR23-ASSEMBLY.pdf"
pytestmark = pytest.mark.skipif(not PDF.exists() or not shutil.which("tesseract"),
                                reason="reference PDF or tesseract not available")


@pytest.fixture(scope="module")
def ingested(tmp_path_factory):
    from lip.pipeline import run_batch

    url = f"sqlite:///{tmp_path_factory.mktemp('db') / 'ref.db'}"
    prog = run_batch([PDF], workers=1, db_url=url)
    return url, prog


def test_batch_and_counts(ingested):
    url, prog = ingested
    assert prog.done == 1 and prog.failed == 0
    from lip.db import Question, session_scope, Document
    from sqlalchemy import select, func

    with session_scope(url) as s:
        assert s.execute(select(func.count(Question.id))).scalar_one() == 18
        d = s.execute(select(Document)).scalar_one()
        assert d.declared_question_count == 18 and d.extraction_method == "hybrid-ocr"


def test_ground_truth_fields(ingested):
    url, _ = ingested
    from lip.db import question_to_dict, search_questions, session_scope

    with session_scope(url) as s:
        _, rows = search_questions(s, limit=None, sort="official_question_number", desc=False)
        q = {r.official_question_number: question_to_dict(r) for r in rows}
    first = q["32098"]
    assert first["state_and_assembly"] == "महाराष्ट्र विधानसभा"
    assert first["session_date"] == date(2026, 3, 23).isoformat()
    assert first["session_type"] == "पहिले अधिवेशन, 2026"
    assert first["question_type"] == "Starred"
    assert first["asking_mla_name"] == "श्री. वरुण सरदेसाई"
    assert first["mla_constituency"] == "वांद्रे पूर्व"
    assert first["responding_minister"] == "कुमारी आदिती तटकरे"
    assert first["department_or_portfolio"] == "महिला व बालविकास"
    assert first["original_question"].rstrip().endswith("(५) नसल्यास, विलंबाची कारणे काय आहेत ?")
    # table spanning pages 2→3 is merged into one Markdown table (6 data rows each)
    assert first["response_to_question"].count("| फेब्रुवारी २६ |") == 3
    assert first["response_to_question"].rstrip().endswith("(३), (४) व (५) प्रश्न उद्भवत नाही.")

    joint = q["23967"]
    assert [m["mla_name"] for m in joint["mlas"]] == ["सुधीर मुनगंटीवार", "मोहन मते", "नितिन राऊत"]
    assert joint["responding_minister"] == "श्री. हसन मुश्रीफ"
    assert q["23135"]["mlas"][1]["mla_name"] == "मुरजी (काका) पटेल"
    assert q["31047"]["department_or_portfolio"] == "मराठी भाषा"
    assert q["31567"]["responding_minister"] == "श्री. जयकुमार गोरे"
    assert q["31832"]["original_question"].count("ENT/नेत्ररोग") == 1
    assert all(v["mla_political_party"] != "Unknown" for v in q.values())
    assert all(v["response_to_question"] for v in q.values())
