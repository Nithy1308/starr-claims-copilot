from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.schemas import (
    ClaimExtraction,
    ExtractedField,
    FinancialInfo,
    HospitalizationInfo,
    LineItem,
    PatientInfo,
)


def field(value, *, doc="test.pdf", page=1, confidence=0.9):
    return ExtractedField(
        value=None if value is None else str(value),
        confidence=confidence if value is not None else 0.0,
        source_document=doc if value is not None else None,
        source_page=page if value is not None else None,
        evidence=str(value) if value is not None else None,
        normalized_value=value,
    )


def make_extraction(
    items: list[tuple[str, str, str]] | None = None,
    *,
    patient_name="Priya Sharma",
    admission="2025-01-01",
    discharge="2025-01-03",
    diagnosis="Acute Appendicitis",
    total=None,
    age=45,
    hospital="City Care Hospital",
    invoice="INV-001",
    extra_fields: dict | None = None,
) -> ClaimExtraction:
    """items: list of (description, category, amount)."""
    line_items = [
        LineItem(
            description=desc,
            category=cat,
            amount=Decimal(str(amount)),
            source_document="bill.pdf",
            source_page=1,
            evidence=f"{desc} {amount}",
        )
        for desc, cat, amount in (items or [])
    ]
    if total is None:
        total = sum((i.amount for i in line_items), Decimal("0")) if line_items else None
    financial = FinancialInfo(
        total_billed=field(total),
        line_items=line_items,
    )
    extraction = ClaimExtraction(
        patient=PatientInfo(
            patient_name=field(patient_name, doc="discharge.pdf"),
            age=field(age, doc="discharge.pdf"),
            gender=field("Female", doc="discharge.pdf"),
        ),
        hospitalization=HospitalizationInfo(
            admission_date=field(admission, doc="discharge.pdf"),
            discharge_date=field(discharge, doc="discharge.pdf"),
            hospital_name=field(hospital),
            diagnosis=field(diagnosis, doc="discharge.pdf"),
            invoice_number=field(invoice),
        ),
        financial=financial,
    )
    if extra_fields:
        flat = {
            "patient_name": extraction.patient.patient_name,
            "age": extraction.patient.age,
            "gender": extraction.patient.gender,
            "patient_id": extraction.patient.patient_id,
            "admission_date": extraction.hospitalization.admission_date,
            "discharge_date": extraction.hospitalization.discharge_date,
            "hospital_name": extraction.hospitalization.hospital_name,
            "diagnosis": extraction.hospitalization.diagnosis,
            "invoice_number": extraction.hospitalization.invoice_number,
            "total_billed": extraction.financial.total_billed,
            "room_charges": extraction.financial.room_charges,
            "doctor_consultation": extraction.financial.doctor_consultation,
            "pharmacy": extraction.financial.pharmacy,
            "investigation_charges": extraction.financial.investigation_charges,
            "procedure_charges": extraction.financial.procedure_charges,
            "other_charges": extraction.financial.other_charges,
        }
        for key, value in extra_fields.items():
            if value is None:
                flat[key].value = None
                flat[key].normalized_value = None
            else:
                flat[key].value = str(value)
                flat[key].normalized_value = value
    return extraction


def make_pdf_bytes(lines: list[str]) -> bytes:
    import fitz  # PyMuPDF (test-only dependency)

    doc = fitz.open()
    page = doc.new_page()
    y = 50
    for line in lines:
        page.insert_text((40, y), line, fontsize=10)
        y += 15
    data = doc.tobytes()
    doc.close()
    return data
