from datetime import date
from decimal import Decimal

from app.extraction import aggregate_extraction, classify_text, extract_fields_from_page, parse_amount
from app.fraud import detect_fraud
from app.rules.engine import adjudicate
from app.rules.loader import resolve_plan
from app.schemas import DocClassification, DocType, PageResult
from tests.helpers import field, make_extraction


def _page(text: str, doc: str = "bill.pdf") -> PageResult:
    cls = classify_text(text)
    fields, items = extract_fields_from_page(text, DocType(cls.document_type), doc, 1)
    return PageResult(document_name=doc, page_number=1, text=text, text_source="text",
                      classification=cls, fields=fields, line_items=items)


def test_spaced_thousands_and_trailing_colon_amounts():
    assert parse_amount("TOTAL 107 , 400.00") == Decimal("107400.00")
    bill = """City Care Hospital
FINAL BILL / INVOICE
Bill No: APO/2026/1
Patient: Ramesh Iyer
Admitted: 2026-10-05
Discharged: 2026-10-06
Room: Single room @ Rs 4,500/day x 1
Room rent 4,500.00 :
Pharmacy ; 7,000.00
TOTAL 11 , 500.00
"""
    classes = classify_text(bill)
    assert classes.document_type == DocType.HOSPITAL_BILL
    fields, items = extract_fields_from_page(bill, DocType.HOSPITAL_BILL, "bill.pdf", 1)
    assert Decimal(fields["total_billed"].normalized_value) == Decimal("11500.00")
    amounts = {i.description.lower(): i.amount for i in items}
    assert amounts["room rent"] == Decimal("4500.00")
    assert amounts["pharmacy"] == Decimal("7000.00")


def test_duplicate_bill_page_is_deduplicated_from_totals():
    bill = """City Care Hospital
FINAL BILL / INVOICE
Bill No: SUN/2026/91722
Patient: Lalitha Bhatt
Admitted: 2026-10-04
Discharged: 2026-10-07
Room: Single room @ Rs 4,200/day x 3
Room rent 12,600.00
Nursing charges 2,400.00
TOTAL 15,000.00
"""
    pages = [_page(bill, "scan_02.pdf"), _page(bill, "scan_03.pdf")]
    ex = aggregate_extraction(pages)
    assert Decimal(ex.financial.total_billed.normalized_value) == Decimal("15000.00")
    assert sum(i.amount for i in ex.financial.line_items) == Decimal("15000.00")
    assert any("Duplicate bill page" in w for w in ex.warnings)


def test_ocr_name_variant_noise_is_not_flagged_but_real_mismatch_is():
    noisy = make_extraction()
    noisy.field_conflicts = [{
        "field": "patient_name",
        "chosen_value": "Mohan Das",
        "candidates": [
            {"value": "Mohan Das", "source_document": "discharge.pdf"},
            {"value": "Mohan Dac", "source_document": "id_card.jpg"},
        ],
    }]
    report = detect_fraud(claim_id="T1", extraction=noisy,
                          current_documents=[{"sha256": "a" * 64, "filename": "bill.pdf", "status": "processed"}],
                          member_name="Mohan Das", member_age=63)
    assert "PATIENT_NAME_MISMATCH" not in {f.code for f in report.flags}

    planted = make_extraction()
    planted.field_conflicts = [{
        "field": "patient_name",
        "chosen_value": "Ramesh Joshi",
        "candidates": [
            {"value": "Ramesh Joshi", "source_document": "discharge.pdf"},
            {"value": "Ramesh Pillai", "source_document": "bill.pdf"},
        ],
    }]
    report = detect_fraud(claim_id="T2", extraction=planted,
                          current_documents=[{"sha256": "b" * 64, "filename": "bill.pdf", "status": "processed"}],
                          member_name="Ramesh Pillai", member_age=61)
    assert "PATIENT_NAME_MISMATCH" in {f.code for f in report.flags}


def test_total_mismatch_uses_stated_total_and_reconciled_total():
    ex = make_extraction(items=[("Room rent", "room", "12000"), ("Pharmacy", "pharmacy", "3000")], total="15000")
    ex.financial.stated_total_billed = field("30000")
    report = detect_fraud(claim_id="T3", extraction=ex,
                          current_documents=[{"sha256": "c" * 64, "filename": "bill.pdf", "status": "processed"}],
                          member_name="Priya Sharma", member_age=45)
    assert "TOTAL_MISMATCH" in {f.code for f in report.flags}


def test_ocr_prefers_english_and_ignores_stray_devanagari(monkeypatch):
    from app.providers.ocr import OCRResult, TesseractOCRProvider

    provider = TesseractOCRProvider("tesseract")
    provider.binary = "tesseract"
    calls = []

    def fake_run(image_bytes, lang):
        calls.append(lang)
        if lang == "eng":
            return OCRResult(text="Patient: Geeta Menon\nPharmacy : 5,300.00\nTOTAL 51,950.00", method="tesseract:eng")
        return OCRResult(text="Patient: Geeta Menon\nPharmacy है 5,300.00\nTOTAL 51,950.00", method="tesseract:eng+hin")

    monkeypatch.setattr(provider, "_run", fake_run)
    result = provider.extract_text(b"img")
    assert result.method == "tesseract:eng"
    assert "Pharmacy : 5,300.00" in result.text
    assert calls == ["eng"]

    def fake_hindi_run(image_bytes, lang):
        if lang == "eng":
            return OCRResult(text="", method="tesseract:eng")
        return OCRResult(text="रोगी का नाम: गीता मेनन\nकुल राशि: 51950", method="tesseract:eng+hin")

    monkeypatch.setattr(provider, "_run", fake_hindi_run)
    hindi = provider.extract_text(b"img")
    assert hindi.method == "tesseract:eng+hin"
    assert "रोगी" in hindi.text


def test_approve_threshold_from_policy_yaml():
    plan = resolve_plan("smart")
    near_full = adjudicate(
        policy=plan,
        extraction=make_extraction(items=[("Admission kit", "other", "650")], total="51950"),
        policy_number="POL-1",
        sum_insured=Decimal("500000"),
        policy_start_date=date(2024, 1, 1),
    )
    assert near_full.decision == "approve"  # payable 51300 / 51950 = 98.75% >= 98%
    lower = adjudicate(
        policy=plan,
        extraction=make_extraction(items=[("Admission kit", "other", "2000")], total="50000"),
        policy_number="POL-1",
        sum_insured=Decimal("500000"),
        policy_start_date=date(2024, 1, 1),
    )
    assert lower.decision == "partial"
