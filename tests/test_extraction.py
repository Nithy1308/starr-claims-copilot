from datetime import date
from decimal import Decimal

from app.extraction import (
    aggregate_extraction,
    classify_text,
    extract_fields_from_page,
    normalize_text,
    parse_amount,
    parse_date,
)
from app.schemas import DocType, PageResult, DocClassification


def test_parse_date_indian_and_iso_formats():
    assert parse_date("20/01/2026") == date(2026, 1, 20)
    assert parse_date("20-01-2026") == date(2026, 1, 20)
    assert parse_date("2026-01-20") == date(2026, 1, 20)
    assert parse_date("20 Jan 2026") == date(2026, 1, 20)
    assert parse_date("January 20, 2026") == date(2026, 1, 20)
    assert parse_date("31/02/2026") is None
    assert parse_date("not a date") is None


def test_parse_amount_indian_formats():
    assert parse_amount("Rs. 56,000.00") == Decimal("56000.00")
    assert parse_amount("INR 1,20,000") == Decimal("120000")
    assert parse_amount("1.5 lakh") == Decimal("150000")
    assert parse_amount("2 Lac") == Decimal("200000")
    assert parse_amount("50 thousand") == Decimal("50000")
    assert parse_amount("₹ 4,500") == Decimal("4500")


def test_normalize_text():
    text = normalize_text("  Room   Charges \u00a0₹ 5,000  \r\n")
    assert "₹" not in text
    assert "Rs." in text
    assert "Room Charges Rs. 5,000" in text


def test_classify_text():
    bill = "CITY HOSPITAL\nHOSPITAL BILL\nBill No: 1\nRoom Charges 5000\nGrand Total 10000"
    assert classify_text(bill).document_type == DocType.HOSPITAL_BILL
    discharge = "DISCHARGE SUMMARY\nDate of Admission: 01/01/2026\nFinal Diagnosis: Fever\nCondition at discharge: Stable"
    assert classify_text(discharge).document_type == DocType.DISCHARGE_SUMMARY
    lab = "PATHOLOGY LAB REPORT\nSpecimen: Blood\nHemoglobin 13.5 g/dL Reference Range 12-16"
    assert classify_text(lab).document_type == DocType.LAB_REPORT
    assert classify_text("random scribble") .document_type == DocType.OTHER


def test_extract_fields_from_bill():
    text = """City Care Hospital
FINAL BILL / INVOICE
Bill No: INV-2026-001   Bill Date: 01/02/2026
Patient: Priya Sharma   Age / Sex: 45 / Female
Admitted: 20/01/2026   Discharged: 23/01/2026
Room: Single room @ Rs 6,000/day x 3
Room rent 18,000.00
Doctor visit charges 5,000.00
Registration Fee 1,000.00
TOTAL 24,000.00
"""
    fields, items = extract_fields_from_page(normalize_text(text), DocType.HOSPITAL_BILL, "bill.pdf", 1)
    assert fields["patient_name"].value == "Priya Sharma"
    assert fields["age"].value == 45
    assert fields["gender"].value == "Female"
    assert fields["admission_date"].value == "2026-01-20"
    assert fields["discharge_date"].value == "2026-01-23"
    assert fields["invoice_number"].value == "INV-2026-001"
    assert Decimal(fields["total_billed"].normalized_value) == Decimal("24000.00")
    assert fields["patient_name"].source_document == "bill.pdf"
    assert fields["patient_name"].source_page == 1
    assert fields["patient_name"].evidence
    descs = [i.description.lower() for i in items]
    assert any("room rent" in d for d in descs)
    room = next(i for i in items if "room" in i.description.lower())
    assert room.quantity == Decimal("3")
    assert room.unit_rate == Decimal("6000")
    assert room.amount == Decimal("18000.00")
    assert room.category == "room"


def test_aggregate_prefers_discharge_for_clinical_fields():
    bill_text = """Hospital Bill
Patient Name: Priya Sharma
Date of Admission: 20/01/2026
Grand Total 10000.00
Room Charges 10000.00
"""
    dis_text = """DISCHARGE SUMMARY
Patient Name: Priya Sharma
Date of Admission: 20/01/2026
Date of Discharge: 23/01/2026
Final Diagnosis: Acute Appendicitis
Hospital Name: City Care Hospital
"""
    b_fields, b_items = extract_fields_from_page(bill_text, DocType.HOSPITAL_BILL, "bill.pdf", 1)
    d_fields, _ = extract_fields_from_page(dis_text, DocType.DISCHARGE_SUMMARY, "discharge.pdf", 1)
    pages = [
        PageResult(document_name="bill.pdf", page_number=1, text=bill_text,
                   classification=DocClassification(document_type=DocType.HOSPITAL_BILL),
                   fields=b_fields, line_items=b_items),
        PageResult(document_name="discharge.pdf", page_number=1, text=dis_text,
                   classification=DocClassification(document_type=DocType.DISCHARGE_SUMMARY),
                   fields=d_fields),
    ]
    extraction = aggregate_extraction(pages)
    assert extraction.patient.patient_name.value == "Priya Sharma"
    assert extraction.hospitalization.diagnosis.value == "Acute Appendicitis"
    assert extraction.hospitalization.discharge_date.value == "2026-01-23"
    assert extraction.financial.total_billed.normalized_value == Decimal("10000.00")
    assert not extraction.field_conflicts


def test_aggregate_records_conflicts_and_never_invents():
    text1 = "DISCHARGE SUMMARY\nPatient Name: Priya Sharma\nDate of Admission: 20/01/2026\nFinal Diagnosis: Fever"
    text2 = "HOSPITAL BILL\nPatient Name: Priya Sarma\nDate of Admission: 21/01/2026\nGrand Total 5000.00"
    f1, _ = extract_fields_from_page(text1, DocType.DISCHARGE_SUMMARY, "a.pdf", 1)
    f2, i2 = extract_fields_from_page(text2, DocType.HOSPITAL_BILL, "b.pdf", 1)
    pages = [
        PageResult(document_name="a.pdf", page_number=1, text=text1,
                   classification=DocClassification(document_type=DocType.DISCHARGE_SUMMARY), fields=f1),
        PageResult(document_name="b.pdf", page_number=1, text=text2,
                   classification=DocClassification(document_type=DocType.HOSPITAL_BILL), fields=f2, line_items=i2),
    ]
    extraction = aggregate_extraction(pages)
    fields = {c["field"] for c in extraction.field_conflicts}
    assert "patient_name" in fields
    assert "admission_date" in fields
    assert extraction.hospitalization.discharge_date.value is None
    assert extraction.hospitalization.discharge_date.confidence == 0.0
