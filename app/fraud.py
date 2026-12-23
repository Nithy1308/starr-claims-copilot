"""M4 fraud and quality detection engine.

Signals are advisory: the pipeline never rejects a claim solely because of a
fraud flag. Each flag carries a severity, evidence and explanation.
"""
from __future__ import annotations

import difflib
import hashlib
import re
from datetime import date
from decimal import Decimal
from typing import Any

from .extraction import parse_amount, parse_date
from .schemas import ClaimExtraction, FraudReport, FraudSignal

SEVERITY_WEIGHT = {"low": 1.0, "medium": 2.0, "high": 3.5}


def _norm_name(name: str | None) -> str:
    return re.sub(r"[^a-z ]", "", (name or "").lower()).strip()


def _name_similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, _norm_name(a), _norm_name(b)).ratio()


def _add(flags: list[FraudSignal], code: str, title: str, severity: str, explanation: str, evidence: dict[str, Any]):
    flags.append(FraudSignal(code=code, title=title, severity=severity, explanation=explanation, evidence=evidence))


def detect_fraud(
    *,
    claim_id: str,
    extraction: ClaimExtraction,
    current_documents: list[dict[str, Any]],
    previous_document_matches: list[dict[str, Any]] | None = None,
    previous_claims: list[dict[str, Any]] | None = None,
    member_name: str | None = None,
    member_age: int | None = None,
    today: date | None = None,
) -> FraudReport:
    flags: list[FraudSignal] = []
    today = today or date.today()
    flat = extraction.flat_fields()

    def val(name: str):
        f = flat.get(name)
        return f.value if f and f.value is not None else None

    # 1. Duplicate documents within the same claim
    by_hash: dict[str, list[dict[str, Any]]] = {}
    for doc in current_documents:
        by_hash.setdefault(doc["sha256"], []).append(doc)
    for digest, docs in by_hash.items():
        if len(docs) > 1:
            _add(
                flags, "DUPLICATE_DOCUMENT_IN_CLAIM", "Duplicate document uploaded in same claim", "low",
                f"The same file content ({digest[:12]}...) was uploaded {len(docs)} times in this claim.",
                {"sha256": digest, "documents": [d.get("filename") for d in docs]},
            )

    # 2. Duplicate pages inside the claim (same text content on different pages)
    seen_pages: dict[str, list[dict[str, Any]]] = {}
    for page in extraction.pages:
        if len((page.text or "").strip()) < 30:
            continue
        digest = hashlib.sha256(re.sub(r"\s+", " ", page.text).strip().lower().encode("utf-8")).hexdigest()
        seen_pages.setdefault(digest, []).append({"document": page.document_name, "page": page.page_number})
    for digest, locations in seen_pages.items():
        if len(locations) > 1:
            _add(
                flags, "DUPLICATE_PAGE", "Duplicate page content detected", "medium",
                f"Identical page content appears {len(locations)} times across the claim documents.",
                {"page_hash": digest, "locations": locations},
            )

    # 3. Duplicate bills across different claims (same file or same invoice number)
    for match in previous_document_matches or []:
        _add(
            flags, "DUPLICATE_BILL_CROSS_CLAIM", "Document already submitted in another claim", "high",
            f"The same document content was submitted earlier under claim {match.get('other_claim_id')}.",
            {
                "sha256": match.get("sha256"),
                "filename": match.get("filename"),
                "other_claim_id": match.get("other_claim_id"),
                "other_filename": match.get("other_filename"),
            },
        )

    invoice_no = val("invoice_number")
    total_billed = parse_amount(val("total_billed")) if val("total_billed") is not None else None
    hospital = val("hospital_name")
    admission = parse_date(val("admission_date")) if val("admission_date") else None

    if invoice_no:
        for other in previous_claims or []:
            if str(other.get("invoice_number") or "").lower() == str(invoice_no).lower():
                same_hospital = _norm_name(hospital) and _norm_name(hospital) == _norm_name(other.get("hospital_name"))
                severity = "high" if same_hospital or not other.get("hospital_name") else "medium"
                _add(
                    flags, "REPEATED_INVOICE_NUMBER", "Invoice number already used in another claim", severity,
                    f"Invoice number {invoice_no} also appears in claim {other.get('claim_id')}.",
                    {"invoice_number": invoice_no, "other_claim_id": other.get("claim_id"),
                     "other_hospital": other.get("hospital_name")},
                )

    # 4. Repeated claim amounts (same hospital + same total in another claim)
    if total_billed is not None and total_billed > 0:
        for other in previous_claims or []:
            other_total = parse_amount(other.get("total_billed")) if other.get("total_billed") is not None else None
            if other_total is None:
                continue
            if abs(other_total - total_billed) <= Decimal("0.01"):
                same_hospital = _norm_name(hospital) and _norm_name(hospital) == _norm_name(other.get("hospital_name"))
                same_admission = admission and other.get("admission_date") and admission.isoformat() == str(other.get("admission_date"))[:10]
                if same_hospital and same_admission:
                    _add(
                        flags, "REPEATED_CLAIM_AMOUNT", "Identical claim amount, hospital and admission date in another claim", "medium",
                        f"Claim {other.get('claim_id')} has the same hospital, admission date and billed amount ({total_billed}).",
                        {"other_claim_id": other.get("claim_id"), "total_billed": str(total_billed), "hospital": hospital},
                    )
                elif same_hospital:
                    _add(
                        flags, "REPEATED_CLAIM_AMOUNT", "Identical billed amount at same hospital in another claim", "low",
                        f"Claim {other.get('claim_id')} has the same hospital and billed amount ({total_billed}).",
                        {"other_claim_id": other.get("claim_id"), "total_billed": str(total_billed), "hospital": hospital},
                    )

    # 5. Impossible admission / discharge dates
    admission_raw = val("admission_date")
    discharge_raw = val("discharge_date")
    discharge = parse_date(discharge_raw) if discharge_raw else None
    if admission_raw and not admission:
        _add(flags, "UNPARSEABLE_DATE", "Admission date could not be parsed", "low",
             f"Admission date value '{admission_raw}' is not a valid date.", {"field": "admission_date", "value": str(admission_raw)})
    if discharge_raw and not discharge:
        _add(flags, "UNPARSEABLE_DATE", "Discharge date could not be parsed", "low",
             f"Discharge date value '{discharge_raw}' is not a valid date.", {"field": "discharge_date", "value": str(discharge_raw)})
    if admission and discharge:
        if discharge < admission:
            _add(
                flags, "IMPOSSIBLE_DATES", "Discharge date is before admission date", "high",
                f"Admission date {admission.isoformat()} is after discharge date {discharge.isoformat()}.",
                {"admission_date": admission.isoformat(), "discharge_date": discharge.isoformat()},
            )
        else:
            stay_days = (discharge - admission).days
            if stay_days > 60:
                _add(
                    flags, "LONG_HOSPITAL_STAY", "Unusually long hospital stay", "medium",
                    f"Hospitalisation spans {stay_days} days, which is unusually long and requires verification.",
                    {"admission_date": admission.isoformat(), "discharge_date": discharge.isoformat(), "days": stay_days},
                )
    for field_name, parsed in (("admission_date", admission), ("discharge_date", discharge)):
        if parsed and parsed > today:
            _add(
                flags, "FUTURE_DATE", "Date is in the future", "high",
                f"{field_name.replace('_', ' ').title()} {parsed.isoformat()} is after today ({today.isoformat()}).",
                {"field": field_name, "value": parsed.isoformat(), "today": today.isoformat()},
            )

    # 6. Total mismatch between printed bill total and line-item sum
    raw_items = extraction.financial.line_items
    stated_raw = val("stated_total_billed")
    stated_total = parse_amount(stated_raw) if stated_raw is not None else total_billed
    if stated_total is not None and raw_items:
        items_sum = sum((i.amount for i in raw_items), Decimal("0"))
        diff = abs(stated_total - items_sum)
        tolerance = max(Decimal("1.00"), (stated_total * Decimal("0.01")).quantize(Decimal("0.01")))
        if diff > tolerance:
            pct = (diff / stated_total * Decimal("100")) if stated_total > 0 else Decimal("100")
            severity = "high" if pct > Decimal("10") or diff > Decimal("10000") else "medium"
            _add(
                flags, "TOTAL_MISMATCH", "Bill total does not match line-item sum", severity,
                f"Printed total {stated_total} differs from the sum of {len(raw_items)} line items ({items_sum}) by {diff} ({pct.quantize(Decimal('0.1'))}%).",
                {"total_billed": str(stated_total), "reconciled_total_billed": str(total_billed),
                 "line_item_sum": str(items_sum), "difference": str(diff),
                 "difference_pct": str(pct.quantize(Decimal("0.01")))},
            )

    # 7. Patient name mismatch across documents and against policy record
    name_conflicts = [c for c in extraction.field_conflicts if c.get("field") == "patient_name"]
    for conflict in name_conflicts:
        candidates = conflict.get("candidates") or []
        names = [str(c.get("value")) for c in candidates if c.get("value")]
        distinct = []
        for n in names:
            if not any(_name_similarity(n, d) >= 0.9 for d in distinct):
                distinct.append(n)
        if len(distinct) > 1:
            worst = min(
                (_name_similarity(distinct[i], distinct[j]) for i in range(len(distinct)) for j in range(i + 1, len(distinct))),
                default=1.0,
            )
            if worst >= 0.78:
                continue
            severity = "high" if worst < 0.65 else "medium" if worst < 0.85 else "low"
            _add(
                flags, "PATIENT_NAME_MISMATCH", "Patient name differs across documents", severity,
                f"Patient name appears differently across documents: {', '.join(distinct)}.",
                {"candidates": candidates, "similarity": round(worst, 2)},
            )
    patient_name = val("patient_name")
    if patient_name and member_name and _name_similarity(str(patient_name), member_name) < 0.7:
        _add(
            flags, "PATIENT_NAME_MISMATCH_POLICY", "Patient name does not match policy record", "high",
            f"Extracted patient name '{patient_name}' differs from policy member name '{member_name}'.",
            {"extracted_name": patient_name, "policy_member_name": member_name,
             "similarity": round(_name_similarity(str(patient_name), member_name), 2)},
        )

    # 8. Age mismatch across documents and against policy record
    age_field = flat.get("age")
    age_conflicts = [c for c in extraction.field_conflicts if c.get("field") == "age"]
    for conflict in age_conflicts:
        ages = sorted({int(c["value"]) for c in conflict.get("candidates", []) if str(c.get("value", "")).isdigit()})
        if len(ages) > 1:
            spread = max(ages) - min(ages)
            _add(
                flags, "AGE_MISMATCH", "Age differs across documents", "high" if spread >= 2 else "low",
                f"Patient age differs across documents: {ages}.",
                {"ages": ages, "candidates": conflict.get("candidates")},
            )
    extracted_age = None
    if age_field and age_field.value is not None:
        try:
            extracted_age = int(age_field.value)
        except Exception:
            extracted_age = None
    if extracted_age is not None and member_age is not None and abs(extracted_age - member_age) > 1:
        _add(
            flags, "AGE_MISMATCH_POLICY", "Patient age does not match policy record", "medium",
            f"Extracted age {extracted_age} differs from policy member age {member_age}.",
            {"extracted_age": extracted_age, "policy_member_age": member_age},
        )

    # 9. Inconsistent hospital details across documents
    for conflict in extraction.field_conflicts:
        if conflict.get("field") == "hospital_name":
            names = [str(c.get("value")) for c in conflict.get("candidates", []) if c.get("value")]
            distinct = []
            for n in names:
                if not any(_name_similarity(n, d) >= 0.85 for d in distinct):
                    distinct.append(n)
            if len(distinct) > 1:
                _add(
                    flags, "INCONSISTENT_HOSPITAL", "Hospital details differ across documents", "medium",
                    f"Hospital name differs across documents: {', '.join(distinct)}.",
                    {"candidates": conflict.get("candidates")},
                )

    # 10. Missing critical fields (quality signal)
    critical = ["patient_name", "admission_date", "discharge_date", "diagnosis", "total_billed"]
    missing_fields = [name for name in critical if not val(name)]
    if missing_fields:
        _add(
            flags, "MISSING_CRITICAL_FIELDS", "Some critical fields could not be extracted", "low",
            "The following fields are missing and require officer review: " + ", ".join(missing_fields) + ".",
            {"missing_fields": missing_fields},
        )

    # Risk aggregation
    risk_score = sum(SEVERITY_WEIGHT.get(f.severity, 1.0) for f in flags)
    has_high = any(f.severity == "high" for f in flags)
    has_medium = any(f.severity == "medium" for f in flags)
    if has_high or risk_score >= 6:
        risk = "high"
    elif has_medium or risk_score >= 2:
        risk = "medium"
    else:
        risk = "low"
    if flags:
        summary = f"{len(flags)} signal(s) detected ({risk} risk): " + "; ".join(f.title for f in flags) + "."
    else:
        summary = "No fraud signals detected."
    return FraudReport(risk_level=risk, risk_score=round(risk_score, 2), flags=flags, summary=summary)
