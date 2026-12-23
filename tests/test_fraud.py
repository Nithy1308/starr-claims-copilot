from app.fraud import detect_fraud
from app.schemas import DocClassification, DocType, PageResult
from tests.helpers import make_extraction


def run(extraction, **kwargs):
    return detect_fraud(
        claim_id="CLM-1",
        extraction=extraction,
        current_documents=kwargs.pop("current_documents", [
            {"document_id": 1, "filename": "bill.pdf", "sha256": "a" * 64},
        ]),
        **kwargs,
    )


def codes(report):
    return {f.code for f in report.flags}


def test_clean_claim_has_no_flags():
    report = run(make_extraction([("Doctor Consultation", "doctor", "5000")], total="5000"))
    assert report.risk_level == "low"
    assert report.flags == []


def test_duplicate_document_in_claim():
    extraction = make_extraction([("Doctor Consultation", "doctor", "5000")], total="5000")
    report = run(extraction, current_documents=[
        {"document_id": 1, "filename": "bill.pdf", "sha256": "a" * 64},
        {"document_id": 2, "filename": "bill-copy.pdf", "sha256": "a" * 64},
    ])
    assert "DUPLICATE_DOCUMENT_IN_CLAIM" in codes(report)


def test_duplicate_pages():
    extraction = make_extraction([("Doctor Consultation", "doctor", "5000")], total="5000")
    page_text = "DISCHARGE SUMMARY Patient Name: Priya Sharma Diagnosis: Fever " * 2
    extraction.pages = [
        PageResult(document_name="d1.pdf", page_number=1, text=page_text,
                   classification=DocClassification(document_type=DocType.DISCHARGE_SUMMARY)),
        PageResult(document_name="d2.pdf", page_number=1, text=page_text,
                   classification=DocClassification(document_type=DocType.DISCHARGE_SUMMARY)),
    ]
    report = run(extraction)
    assert "DUPLICATE_PAGE" in codes(report)
    assert report.risk_level == "medium"


def test_cross_claim_duplicate_and_invoice_and_amount():
    extraction = make_extraction([("Doctor Consultation", "doctor", "5000")], total="5000",
                                 admission="2026-01-20", discharge="2026-01-22", invoice="INV-9")
    report = run(
        extraction,
        previous_document_matches=[{"sha256": "b" * 64, "other_claim_id": "CLM-OLD", "filename": "bill.pdf"}],
        previous_claims=[{
            "claim_id": "CLM-OLD", "invoice_number": "INV-9", "total_billed": "5000",
            "hospital_name": "City Care Hospital", "admission_date": "2026-01-20",
        }],
    )
    found = codes(report)
    assert "DUPLICATE_BILL_CROSS_CLAIM" in found
    assert "REPEATED_INVOICE_NUMBER" in found
    assert "REPEATED_CLAIM_AMOUNT" in found
    assert report.risk_level == "high"


def test_total_mismatch():
    extraction = make_extraction([
        ("Room Charges", "room", "10000"),
        ("Doctor Consultation", "doctor", "2000"),
    ], total="20000")
    report = run(extraction)
    assert "TOTAL_MISMATCH" in codes(report)


def test_patient_name_and_age_mismatch_across_documents():
    extraction = make_extraction([("Doctor Consultation", "doctor", "5000")], total="5000")
    extraction.field_conflicts = [
        {"field": "patient_name", "candidates": [
            {"value": "Priya Sharma", "source_document": "a.pdf"},
            {"value": "Rahul Verma", "source_document": "b.pdf"},
        ]},
        {"field": "age", "candidates": [
            {"value": 45, "source_document": "a.pdf"},
            {"value": 52, "source_document": "b.pdf"},
        ]},
    ]
    report = run(extraction)
    found = codes(report)
    assert "PATIENT_NAME_MISMATCH" in found
    assert "AGE_MISMATCH" in found
    assert report.risk_level == "high"


def test_policy_member_mismatch():
    extraction = make_extraction([("Doctor Consultation", "doctor", "5000")], total="5000")
    report = run(extraction, member_name="Rahul Verma", member_age=60)
    found = codes(report)
    assert "PATIENT_NAME_MISMATCH_POLICY" in found
    assert "AGE_MISMATCH_POLICY" in found


def test_impossible_dates_and_missing_fields():
    extraction = make_extraction([("Doctor Consultation", "doctor", "5000")], total="5000",
                                 admission="2027-01-01", discharge="2026-12-30")
    report = run(extraction)
    assert "TOTAL_MISMATCH" not in codes(report)
    assert any(c.startswith("DATE") or c == "IMPOSSIBLE_DATES" for c in codes(report))

    empty = make_extraction([], patient_name=None, admission=None, discharge=None, diagnosis=None, total=None)
    report2 = run(empty)
    assert "MISSING_CRITICAL_FIELDS" in codes(report2)
