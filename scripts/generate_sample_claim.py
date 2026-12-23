#!/usr/bin/env python3
"""Generate synthetic sample claim documents (PDF) for demos and manual testing.

Usage: python scripts/generate_sample_claim.py --out samples
"""
from __future__ import annotations

import argparse
from pathlib import Path

BILL = [
    "City Care Hospital, 12 MG Road, Bengaluru",
    "HOSPITAL BILL",
    "Bill No: INV-2026-001   Bill Date: 01/02/2026",
    "Patient Name: Priya Sharma   Age / Sex: 45 / Female",
    "Date of Admission: 20/01/2026   Date of Discharge: 23/01/2026",
    "Room Charges 3 x 6000  18000.00",
    "Doctor Consultation  5000.00",
    "Pharmacy Charges  4000.00",
    "Investigation Charges  3000.00",
    "Procedure Charges OT Charges  25000.00",
    "Registration Fee  1000.00",
    "Grand Total  56000.00",
]
DISCHARGE = [
    "City Care Hospital, 12 MG Road, Bengaluru",
    "DISCHARGE SUMMARY",
    "Patient Name: Priya Sharma   Age: 45 / Female",
    "Date of Admission: 20/01/2026",
    "Discharge Date: 23/01/2026",
    "Final Diagnosis: Acute Appendicitis",
    "Hospital Name: City Care Hospital",
    "Course in Hospital: Laparoscopic appendectomy performed under general anaesthesia.",
]


def write_pdf(path: Path, lines: list[str]) -> None:
    try:
        import pymupdf as fitz
    except ImportError:  # older PyMuPDF
        import fitz

    doc = fitz.open()
    page = doc.new_page()
    y = 50
    for line in lines:
        page.insert_text((40, y), line, fontsize=10)
        y += 15
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)
    doc.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="samples")
    args = parser.parse_args()
    out = Path(args.out)
    write_pdf(out / "bill.pdf", BILL)
    write_pdf(out / "discharge_summary.pdf", DISCHARGE)
    print(f"Wrote {out / 'bill.pdf'} and {out / 'discharge_summary.pdf'}")


if __name__ == "__main__":
    main()
