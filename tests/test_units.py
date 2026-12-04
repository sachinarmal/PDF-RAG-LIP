from datetime import date

import pytest
from pydantic import ValidationError

from lip.extract import Line, ExtractedDocument, repair_with_text_layer
from lip.parser import parse_document, parse_mlas
from lip.schemas import MLARecord, QuestionRecord
from lip.textnorm import garble_score, is_garbled, parse_marathi_date, to_ascii_digits


def test_digits_and_dates():
    assert to_ascii_digits("३२०९८") == "32098"
    assert parse_marathi_date("सोमवार, दिनांक २३ मार्च, २०२६") == date(2026, 3, 23)
    assert parse_marathi_date("दिनांक ०४/११/२०२५") == date(2025, 11, 4)
    assert parse_marathi_date("23 March 2026") == date(2026, 3, 23)


def test_garble_detection():
    good = "महाराष्ट्र विधानसभा पहिले अधिवेशन सन्माननीय महिला व बालविकास मंत्री पुढील गोष्टींचा खुलासा करतील काय"
    bad = "महाराष्ट्र विधानसभा पवहले अवधिेशन सन्माननीय मवहला ि बालवििास मांत्री िैद्यिीय िुमारी मुुंबई"
    assert garble_score(good) == 0
    assert not is_garbled(good)
    assert is_garbled(bad)


def test_repair_uses_trusted_tokens():
    raw = "(१) *  ३२०९८   श्री.िरुण सरदेसाई (िाांद्रे पूिच) :"
    ocr = "(2) ' 32098 श्री.वरुण सरदेसाई (वांद्रे पूर्व) :"
    fixed, ok = repair_with_text_layer(raw, ocr)
    assert fixed.startswith("(१) * ३२०९८ श्री.वरुण")
    raw2 = "ENT/नेत्ररोग, िनरल ि प्लावस्टि सिशरी (Single)"
    ocr2 = "EMT/नेत्ररोग, जनरल ब प्लास्टिक सर्जरी (Singel)"
    fixed2, ok2 = repair_with_text_layer(raw2, ocr2)
    assert "ENT/" in fixed2 and "(Single)" in fixed2 and " व " in fixed2 and ok2


def test_parse_mlas_joint_and_parenthesised_names():
    m = parse_mlas("श्री.काशिनाथ महादु दाते सर (पारनेर), श्री.मुरजी (काका) पटेल (अंधेरी पूर्व)")
    assert [(x.name, x.constituency) for x in m] == [("काशिनाथ महादु दाते सर", "पारनेर"),
                                                       ("मुरजी (काका) पटेल", "अंधेरी पूर्व")]
    m = parse_mlas("डॉ.नितिन राऊत (नागपूर उत्तर)")
    assert m[0].honorific == "डॉ." and m[0].name == "नितिन राऊत"


def _L(page, text, x0=71, x1=528, kind="text", y=[0]):
    y[0] += 15
    return Line(page, text, x0, y[0], x1, y[0] + 12, kind)


def test_parser_on_synthetic_bulletin():
    lines = [
        _L(1, "महाराष्ट्र विधानसभा", 241, 359), _L(1, "हिवाळी अधिवेशन, २०२५", 243, 356),
        _L(1, "अतारांकित प्रश्नोत्तरांची यादी", 239, 359),
        _L(1, "गुरुवार, दिनांक ११ डिसेंबर, २०२५", 170, 428),
        _L(1, "-----", 221, 377, "separator"), _L(1, "प्रश्नांची एकूण संख्या - १", 239, 359),
        _L(1, "-----", 221, 377, "separator"),
        _L(1, "शाळांच्या दुरुस्तीबाबत", 180, 418),
        _L(1, "(१) ४५६७८ श्री.अ ब (पुणे), सौ.क ड (नाशिक) : सन्माननीय शालेय शिक्षण मंत्री पुढील"),
        _L(1, "गोष्टींचा खुलासा करतील काय :-", 71, 204),
        _L(1, "(१) राज्यातील शाळांची दुरुस्ती रखडली आहे, हे खरे आहे काय,"),
        _L(2, "(२) नसल्यास, विलंबाची कारणे काय आहेत ?", 71, 263),
        _L(2, "श्री. दादाजी भुसे : (१) हे खरे नाही.", 71, 272),
        _L(2, "| जिल्हा | शाळा |\n|---|---|\n| पुणे | १२ |", 71, 520, "table"),
        _L(2, "(२) प्रश्न उद्भवत नाही.", 71, 218),
        _L(2, "-----", 263, 336, "separator"),
    ]
    doc = ExtractedDocument("x.pdf", 2, lines, "text", 0.0, 595)
    p = parse_document(doc)
    h = p.header
    assert h.question_type == "Unstarred" and h.session_date == date(2025, 12, 11)
    assert h.session_type == "हिवाळी अधिवेशन" and h.session_year == 2025 and h.declared_question_count == 1
    (q,) = p.questions
    assert q.official_question_number == "45678" and not q.has_star_marker
    assert [m.name for m in q.mlas] == ["अ ब", "क ड"]
    assert q.department_or_portfolio == "शालेय शिक्षण"
    assert q.responding_minister == "श्री. दादाजी भुसे"
    assert q.original_question.endswith("विलंबाची कारणे काय आहेत ?")
    assert "| पुणे | १२ |" in q.response_to_question
    assert q.page_start == 1 and q.page_end == 2 and not p.warnings


def _rec(**kw):
    base = dict(
        state_and_assembly="महाराष्ट्र विधानसभा", session_date=date(2026, 3, 23), session_type="पहिले अधिवेशन, 2026",
        official_question_number="32098", question_type="Starred", asking_mla_name="श्री. वरुण सरदेसाई",
        mla_political_party="X", mla_constituency="वांद्रे पूर्व", responding_minister="कुमारी आदिती तटकरे",
        department_or_portfolio="महिला व बालविकास",
        original_question="सन्माननीय … :-\n\n(१) हे खरे आहे काय,\n\n(२) नसल्यास, विलंबाची कारणे काय आहेत ?",
        response_to_question="(१) हे खरे नाही.",
        mlas=[MLARecord(position=1, name="वरुण सरदेसाई", constituency="वांद्रे पूर्व", political_party="X", party_match="constituency")],
    )
    base.update(kw)
    return QuestionRecord(**base)


def test_schema_validation():
    assert not _rec().needs_review
    with pytest.raises(ValidationError):
        _rec(official_question_number="३२०९८")
    with pytest.raises(ValidationError):
        _rec(question_type="Short notice")
    r = _rec(responding_minister=None, original_question="(१) राज्यातील शाळांची दुरुस्ती रखडली आहे")
    assert r.needs_review and any("truncation" in n for n in r.review_notes)


def test_upsert_is_idempotent(tmp_path):
    from lip.db import Question, QuestionMLA, session_scope, upsert_question, upsert_session, Document
    from lip.parser import ParsedHeader
    from sqlalchemy import func, select

    url = f"sqlite:///{tmp_path / 't.db'}"
    h = ParsedHeader(state_and_assembly="महाराष्ट्र विधानसभा", session_type="पहिले अधिवेशन",
                     session_date=date(2026, 3, 23))
    for resp in ("first", "second"):
        with session_scope(url) as s:
            doc = s.execute(select(Document)).scalar_one_or_none() or Document(filename="a.pdf", file_hash="h")
            s.add(doc)
            s.flush()
            srow = upsert_session(s, h)
            upsert_question(s, srow, doc, _rec(response_to_question=resp))
    with session_scope(url) as s:
        assert s.execute(select(func.count(Question.id))).scalar_one() == 1
        assert s.execute(select(func.count(QuestionMLA.id))).scalar_one() == 1
        assert s.execute(select(Question.response_to_question)).scalar_one() == "second"


def test_party_lookup_fuzzy(tmp_path):
    from lip.config import settings
    from lip.db import session_scope
    from lip.lookup import PartyLookup, seed_lookup

    url = f"sqlite:///{tmp_path / 'l.db'}"
    seed_lookup(settings.party_lookup_path, url)
    with session_scope(url) as s:
        lk = PartyLookup(s)
    m = lk.match("बरुण सरदेसाई", "वांद्रे पूर्व")  # OCR slip in name
    assert m.canonical_name == "वरुण सरदेसाई" and m.party.startswith("Shiv Sena (Uddhav")
    assert lk.match("अज्ञात व्यक्ती", "अज्ञात मतदारसंघ").party == "Unknown"
