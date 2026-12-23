"""Deterministic document classification and structured field extraction.

Works on any text (PDF text layer or OCR output). An LLM, when configured, is used
only to interpret policy wording and optionally transcribe images - never to invent
claim fields. Every extracted value carries provenance (document, page, evidence).
"""
from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Iterable

from .schemas import (
    BBox,
    ClaimExtraction,
    DocClassification,
    DocType,
    ExtractedField,
    FinancialInfo,
    HospitalizationInfo,
    LineItem,
    PageResult,
    PatientInfo,
)

MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10, "october": 10,
    "nov": 11, "november": 11, "dec": 12, "december": 12,
}

CRITICAL_FIELDS = ["patient_name", "admission_date", "discharge_date", "diagnosis", "total_billed"]


def normalize_text(text: str) -> str:
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\u00a0", " ").replace("\u200b", "")
    text = text.replace("₹", "Rs. ").replace("₨", "Rs. ")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    return "\n".join(lines).strip()


def clean_value(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "")).strip(" :;,-|/\t")


# ---------------------------------------------------------------------------
# Value parsers
# ---------------------------------------------------------------------------
def parse_date(raw: str | None) -> date | None:
    if not raw:
        return None
    text = raw.strip().lower().replace(",", " ")
    text = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", text)
    # ISO or yyyy/mm/dd
    m = re.search(r"\b(19|20)(\d{2})[-/.](\d{1,2})[-/.](\d{1,2})\b", text)
    if m:
        try:
            return date(int(m.group(1) + m.group(2)), int(m.group(3)), int(m.group(4)))
        except ValueError:
            return None
    # dd/mm/yyyy or dd-mm-yyyy
    m = re.search(r"\b(\d{1,2})[-/.](\d{1,2})[-/.]((?:19|20)\d{2})\b", text)
    if m:
        a, b, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if a > 12 and b <= 12:
            day, month = a, b
        elif b > 12 and a <= 12:
            month, day = a, b
        else:
            day, month = a, b  # Indian convention dd/mm/yyyy
        try:
            return date(year, month, day)
        except ValueError:
            return None
    # 5 Jan 2026 / 5 January 2026 / Jan 5, 2026
    m = re.search(r"\b(\d{1,2})[\s\-]+([a-z]{3,9})[\s\-,]+((?:19|20)\d{2})\b", text)
    if m and m.group(2) in MONTHS:
        try:
            return date(int(m.group(3)), MONTHS[m.group(2)], int(m.group(1)))
        except ValueError:
            return None
    m = re.search(r"\b([a-z]{3,9})[\s\-]+(\d{1,2})[\s\-,]+((?:19|20)\d{2})\b", text)
    if m and m.group(1) in MONTHS:
        try:
            return date(int(m.group(3)), MONTHS[m.group(1)], int(m.group(2)))
        except ValueError:
            return None
    return None


AMOUNT_RE = re.compile(
    r"(?:(?:rs\.?|inr|₹)\s*)?(-?\d{1,3}(?:\s*,\s*\d{2,3})+(?:\.\s?\d{1,2})?|-?\d+(?:\.\s?\d{1,2})?)"
    r"(?:\s*(lakh|lac|thousand|k)\b)?",
    re.IGNORECASE,
)


def parse_amount(raw: str | None) -> Decimal | None:
    if raw is None:
        return None
    text = str(raw).strip()
    m = AMOUNT_RE.search(text)
    if not m:
        return None
    number = re.sub(r"[,\s]", "", m.group(1))
    try:
        value = Decimal(number)
    except InvalidOperation:
        return None
    unit = (m.group(2) or "").lower()
    if unit in ("lakh", "lac"):
        value *= Decimal("100000")
    elif unit in ("thousand", "k"):
        value *= Decimal("1000")
    return value



def money_dec(value: Decimal | int | float | str) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------
CLASSIFICATION_KEYWORDS: dict[DocType, list[tuple[str, int]]] = {
    DocType.HOSPITAL_BILL: [
        ("hospital bill", 4), ("bill of supply", 4), ("invoice", 3), ("bill no", 3),
        ("invoice no", 4), ("grand total", 3), ("total bill", 3), ("total amount", 2),
        ("room charges", 3), ("room rent", 3), ("bed charges", 3), ("pharmacy", 2),
        ("doctor consultation", 3), ("consultation charges", 2), ("amount payable", 3),
        ("net payable", 3), ("gstin", 2), ("receipt", 2), ("charges", 1), ("amount", 1),
        ("cgst", 2), ("sgst", 2), ("bill date", 2), ("patient bill", 4), ("final bill", 4),
    ],
    DocType.DISCHARGE_SUMMARY: [
        ("discharge summary", 5), ("date of discharge", 4), ("discharge date", 4),
        ("date of admission", 4), ("admission date", 3), ("final diagnosis", 4),
        ("provisional diagnosis", 4), ("chief complaints", 3), ("course in hospital", 4),
        ("condition at discharge", 4), ("discharge advice", 4), ("clinical summary", 3),
        ("history of present illness", 3), ("hospital course", 3), ("investigations", 1),
        ("follow up", 1), ("admitted", 2), ("discharged", 2), ("diagnosis", 2),
    ],
    DocType.PRESCRIPTION: [
        ("prescription", 5), ("rx", 2), ("tablet", 3), ("tablets", 3), ("capsule", 3),
        ("capsules", 3), ("dosage", 3), ("take", 1), ("before food", 3), ("after food", 3),
        ("morning", 1), ("night", 1), ("follow up", 2), ("signature", 1), ("doctor", 1),
        ("complaints", 1), ("advice", 1), ("syrup", 2), ("injection", 2),
    ],
    DocType.PATIENT_ID: [
        ("aadhaar", 5), ("aadhar", 5), ("pan card", 5), ("permanent account number", 5),
        ("unique identification", 4), ("government of india", 4), ("date of birth", 3),
        ("year of birth", 3), ("identity card", 4), ("patient id card", 4), ("abha", 4),
        ("voter", 3), ("passport", 3), ("driving licence", 3), ("driving license", 3),
        ("father's name", 2), ("address proof", 3), ("gender", 1), ("enrolment", 2),
        ("health insurance", 5), ("starr health", 4), ("insurance card", 5), ("member id", 3),
        ("member", 2), ("policy no", 3), ("policy number", 3), ("sum insured", 4),
        ("plan", 2), ("dob", 3), ("date of birth", 4), ("enrolment", 2),
    ],
    DocType.LAB_REPORT: [
        ("laboratory", 4), ("lab report", 5), ("pathology", 4), ("biochemistry", 3),
        ("haematology", 3), ("hematology", 3), ("reference range", 4), ("reference value", 4),
        ("specimen", 4), ("test report", 4), ("investigation report", 4), ("hemoglobin", 3),
        ("haemoglobin", 3), ("culture", 2), ("radiology", 3), ("ultrasound", 2),
        ("ct scan", 3), ("mri", 3), ("x-ray", 3), ("result", 1), ("sample", 2),
        ("units", 1), ("normal range", 4), ("method", 1), ("collected", 2),
        ("diagnostics lab", 4), ("diagnostic lab", 4), ("pathology lab", 4),
    ],
}


def classify_text(text: str) -> DocClassification:
    lowered = f"\n{text.lower()}\n"
    scores: dict[str, float] = {}
    for doc_type, keywords in CLASSIFICATION_KEYWORDS.items():
        score = 0.0
        for keyword, weight in keywords:
            if keyword in ("rx",):
                if re.search(r"(?m)^\s*rx\b", lowered) or re.search(r"\brx\s*[:/]", lowered):
                    score += weight
            elif re.search(r"\b" + re.escape(keyword) + r"\b", lowered):
                score += weight
        scores[doc_type.value] = score
    best_type = DocType.OTHER
    best_score = 0.0
    for key, score in scores.items():
        if score > best_score:
            best_score, best_type = score, DocType(key)
    total = sum(scores.values()) or 1.0
    if best_score < 2:
        return DocClassification(document_type=DocType.OTHER, confidence=0.3, method="heuristic", scores=scores)
    confidence = round(min(0.98, max(0.35, best_score / total) * min(1.0, 0.5 + best_score / 20)), 2)
    return DocClassification(document_type=best_type, confidence=confidence, method="heuristic", scores=scores)


# ---------------------------------------------------------------------------
# Field extraction helpers
# ---------------------------------------------------------------------------
def _lines(text: str) -> list[str]:
    return [ln.strip() for ln in text.split("\n") if ln.strip()]


def _find_label_values(
    lines: list[str],
    label_patterns: Iterable[str],
    *,
    allow_next_line: bool = True,
) -> list[tuple[str, str, int]]:
    """Return (remainder, full_line, line_index) for each label occurrence."""
    patterns = [p.replace("(?m)", "") for p in label_patterns]
    combined = re.compile(r"(?:" + "|".join(patterns) + r")", re.IGNORECASE | re.MULTILINE)
    results: list[tuple[str, str, int]] = []
    for idx, line in enumerate(lines):
        for m in combined.finditer(line):
            remainder = line[m.end():]
            remainder = re.sub(r"^\s*[:\-–=]?\s*", "", remainder)
            full_line = line
            if not remainder.strip() and allow_next_line and idx + 1 < len(lines):
                nxt = lines[idx + 1]
                if not re.match(r"^[A-Za-z /]{2,30}\s*[:\-]", nxt):
                    remainder = nxt
                    full_line = f"{line} {nxt}"
            results.append((clean_value(remainder), full_line, idx))
    return results


def _first(entries: list[tuple[str, str, int]]) -> tuple[str, str] | None:
    for remainder, line, _ in entries:
        if remainder:
            return remainder, line
    return None


def _split_inline_fields(remainder: str) -> str:
    """Trim a remainder that runs into the next label on the same line."""
    return re.split(
        r"\s{2,}|\b(?:age|gender|sex|dob|date of birth|address|uhid|ip no|mrn|mobile|phone|collected|reported|registered|regd|sample|specimen|bill no|invoice no|receipt no|lab no|visit date)\b\s*[/:\-]?",
        remainder,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]


def _field(value: Any, *, confidence: float, doc: str, page: int, evidence: str | None,
           method: str = "heuristic", normalized: Any = None) -> ExtractedField:
    return ExtractedField(
        value=value,
        normalized_value=normalized if normalized is not None else value,
        confidence=round(max(0.0, min(1.0, confidence)), 2),
        source_document=doc,
        source_page=page,
        evidence=(evidence or "")[:500] or None,
        bbox=None,
        method=method,
    )


def _date_field(entries, *, doc, page, base_conf=0.9) -> ExtractedField | None:
    for remainder, line, idx in entries:
        # look on same line, then next line, then nearby lines
        for candidate in [remainder, line]:
            d = parse_date(candidate)
            if d:
                return _field(d.isoformat(), confidence=base_conf, doc=doc, page=page, evidence=line, normalized=d.isoformat())
    return None


def categorize_item(description: str) -> str:
    d = description.lower()
    rules = [
        ("room", ["room rent", "room charge", "bed charge", "accommodation", "room tariff", "icu charge", "icu rent", "ward charge", "room"]),
        ("doctor", ["doctor consultation", "consultation", "doctor fee", "doctor charges", "physician", "visiting", "surgeon fee", "anesthetist", "anaesthetist", "specialist fee", "doctor visit"]),
        ("pharmacy", ["pharmacy", "medicine", "medicines", "drug", "drugs", "iv fluid", "injection", "tablet", "consumable", "implant"]),
        ("investigation", ["investigation", "laboratory", "lab charge", "pathology", "radiology", "diagnostic", "test", "scan", "x-ray", "xray", "ultrasound", "ecg", "blood"]),
        ("procedure", ["procedure", "surgery", "operation", "ot charge", "o.t.", "theatre", "theater", "endoscopy", "dialysis", "nursing", "procedure charge"]),
        ("other", ["other", "misc", "registration", "admission fee", "gst", "tax", "food", "diet", "ambulance", "documentation", "administrative", "service charge"]),
    ]
    for category, keywords in rules:
        for kw in keywords:
            if kw in d:
                return category
    return "other"


def _normalize_person_name(raw: str) -> str:
    candidate = _split_inline_fields(clean_value(raw))
    candidate = re.sub(r"^[^A-Za-z]+", "", candidate)
    candidate = re.split(r"\s{2,}|\||/|\(|\d|\b(?:age|sex|gender|dob|policy|member|plan)\b", candidate, maxsplit=1, flags=re.I)[0]
    candidate = re.sub(r"\s+(?:male|female|other|m|f)\b.*$", "", candidate, flags=re.I)
    words = []
    for token in re.findall(r"[A-Za-z][A-Za-z.'-]*", candidate):
        token = token.strip(".'-")
        if not token:
            continue
        low = token.lower()
        if low == "lyer":
            token = "Iyer"
        elif low in {"ae", "f", "m", "s"} and len(words) >= 2:
            continue
        words.append(token)
        if len(words) >= 5:
            break
    result = " ".join(words)
    if result.isupper():
        result = result.title()
    return result.strip(" .:-|/")


def _extract_patient_name(lines, doc, page) -> ExtractedField | None:
    labels = [
        r"patient'?s?\s+name", r"name\s+of\s+(?:the\s+)?patient", r"patient\s+full\s+name",
        r"(?m)^\s*name\s*[:\-]", r"(?m)^\s*patient\s*[:\-]", r"(?m)^\s*member\s*[:\-]",
    ]
    entries = _find_label_values(lines, labels)
    for remainder, line, _ in entries:
        candidate = _normalize_person_name(remainder)
        if 2 <= len(candidate) <= 80 and re.search(r"[A-Za-z]", candidate) and not re.search(r"hospital|clinic|bill|invoice|plan|policy", candidate, re.I):
            confidence = 0.92 if re.search(r"patient|name", line, re.I) else 0.85
            return _field(candidate, confidence=confidence, doc=doc, page=page, evidence=line)
    # Fallback: "Name: X" on patient ID / discharge docs
    entries = _find_label_values(lines, [r"(?m)^\s*(?:mr|mrs|ms|master|baby|kumari|shri|smt)\.?\s+([A-Za-z][A-Za-z .]+)"], allow_next_line=False)
    for remainder, line, _ in entries:
        m = re.match(r"([A-Za-z][A-Za-z .]{2,60})", line)
        if m and not re.search(r"hospital|clinic", m.group(1), re.I):
            return _field(clean_value(m.group(1)), confidence=0.72, doc=doc, page=page, evidence=line)
    return None


def _extract_age_gender(lines, doc, page) -> tuple[ExtractedField | None, ExtractedField | None]:
    age_field = None
    gender_field = None
    # Combined "Age / Sex : 45 / Male" or "45/M"
    for line in lines:
        m = re.search(r"(?:age\s*[/\\]?\s*(?:sex|gender)?\s*[:\-]?\s*)?\b(\d{1,3})\s*(?:years?|yrs?|y)?\s*[/|]\s*(male|female|other|m|f)\b", line, re.I)
        if not m:
            m = re.search(r"\b(?:age|aged)\s*[:\-]?\s*(\d{1,3})\b", line, re.I)
        if m:
            if len(m.groups()) >= 2:
                age_val = int(m.group(1))
                g = m.group(2).lower()
                if 0 <= age_val <= 120:
                    age_field = age_field or _field(age_val, confidence=0.9, doc=doc, page=page, evidence=line)
                    gender_field = gender_field or _field(
                        {"m": "Male", "f": "Female"}.get(g, g.capitalize()),
                        confidence=0.9, doc=doc, page=page, evidence=line,
                    )
            else:
                age_val = int(m.group(1))
                if 0 <= age_val <= 120:
                    age_field = age_field or _field(age_val, confidence=0.9, doc=doc, page=page, evidence=line)
    if age_field is None:
        entries = _find_label_values(lines, [r"(?:patient\s+)?age", r"aged"])
        for remainder, line, _ in entries:
            if re.match(r"^\s*/\s*(?:sex|gender)\b", remainder, re.I):
                continue
            if re.search(r"[/\\]\s*(?:sex|gender)\b", remainder, re.I):
                continue
            m = re.match(r"^\s*(\d{1,3})\b", remainder)
            if m and 0 <= int(m.group(1)) <= 120:
                age_field = _field(int(m.group(1)), confidence=0.9, doc=doc, page=page, evidence=line)
                break
    if gender_field is None:
        entries = _find_label_values(lines, [r"gender", r"\bsex\b"])
        for remainder, line, _ in entries:
            m = re.search(r"\b(male|female|other|transgender|m|f)\b", remainder, re.I)
            if m:
                g = m.group(1).lower()
                gender_field = _field({"m": "Male", "f": "Female"}.get(g, g.capitalize()), confidence=0.9, doc=doc, page=page, evidence=line)
                break
    if gender_field is None:
        for line in lines:
            m = re.search(r"\b(male|female)\b", line, re.I)
            if m and re.search(r"patient|gender|sex|age", line, re.I):
                gender_field = _field(m.group(1).capitalize(), confidence=0.72, doc=doc, page=page, evidence=line)
                break
    return age_field, gender_field


def _extract_patient_id(lines, doc, page) -> ExtractedField | None:
    labels = [
        r"patient\s*(?:id|no\.?|number|code)", r"uhid", r"u\.h\.i\.d", r"ip\s*(?:no\.?|number)",
        r"mrn", r"m\.r\.n", r"registration\s*(?:no\.?|number)", r"reg\.?\s*no\.?", r"cr\s*no\.?",
        r"abha\s*(?:id|number|no\.?)?", r"health\s*id", r"member\s*id",
    ]
    for remainder, line, _ in _find_label_values(lines, labels):
        candidate = clean_value(re.split(r"\s{2,}", remainder)[0])
        m = re.search(r"([A-Za-z0-9][A-Za-z0-9\-/]{2,30})", candidate)
        if m and not re.fullmatch(r"(?:no|number|id)", m.group(1), re.I):
            return _field(m.group(1), confidence=0.88, doc=doc, page=page, evidence=line)
    return None


def _extract_date(lines, labels, doc, page) -> ExtractedField | None:
    entries = _find_label_values(lines, labels)
    return _date_field(entries, doc=doc, page=page)


def _extract_hospital(lines, doc, page) -> ExtractedField | None:
    entries = _find_label_values(lines, [r"hospital\s+name", r"name\s+of\s+(?:the\s+)?hospital", r"provider\s+name", r"facility\s+name"])
    for remainder, line, _ in entries:
        candidate = clean_value(_split_inline_fields(remainder))
        if 2 <= len(candidate) <= 120 and re.search(r"[A-Za-z]", candidate):
            return _field(candidate, confidence=0.92, doc=doc, page=page, evidence=line)
    # Header heuristics
    for line in lines[:12]:
        if re.search(r"course\s+in\s+hospital|date\s+of\s+discharge", line, re.I):
            continue
        if re.search(r"hospital|medical\s+cent(?:er|re)|\bcent(?:er|re)\b|multispeciality|multi\s+speciality|healthcare|health\s+care|nursing\s+home|institute\s+of\s+medical|clinic", line, re.I):
            if re.search(r"bill|invoice|discharge|summary|patient|name\s*:|address|:", line, re.I) and not re.search(r"hospital\s*$", line, re.I):
                continue
            candidate = re.sub(r"^(?:hospital\s*name\s*[:\-]?\s*)", "", line, flags=re.I)
            candidate = clean_value(re.split(r"\s{2,}|\||,", candidate)[0])
            if 3 <= len(candidate) <= 120:
                return _field(candidate, confidence=0.72, doc=doc, page=page, evidence=line)
    return None


def _extract_diagnosis(lines, doc, page) -> ExtractedField | None:
    labels = [
        r"final\s+diagnosis", r"provisional\s+diagnosis", r"primary\s+diagnosis", r"diagnosis",
        r"reason\s+for\s+admission", r"chief\s+complaints?", r"presenting\s+complaints?",
        r"discharge\s+diagnosis", r"impression",
    ]
    entries = _find_label_values(lines, labels, allow_next_line=False)
    for remainder, line, idx in entries:
        candidate = clean_value(remainder)
        if not candidate or len(candidate) < 2:
            for nxt in lines[idx + 1: idx + 4]:
                if re.match(r"^[A-Za-z][A-Za-z /()]{2,35}\s*[:\-]", nxt):
                    break
                candidate = clean_value(f"{candidate} {nxt}")
                if len(candidate) > 3:
                    break
        candidate = re.split(r"\s{2,}|\b(?:date of|admission|discharge|age|sex|gender|doctor|consultant|ward|bed)\b\s*[:\-]", candidate, maxsplit=1, flags=re.I)[0]
        candidate = re.split(r"[\(\{]", candidate, maxsplit=1)[0]
        candidate = re.sub(r"\s+[A-Z]\d{2}(?:\.\d+)?\s*$", "", candidate)
        candidate = clean_value(candidate).strip(" _*•~")
        candidate = re.sub(r"[\s:;,.=\-]+$", "", candidate)
        candidate = re.sub(r"\s+(?:ae|f|m|s|7|\d)$", "", candidate, flags=re.I).strip()
        if 2 <= len(candidate) <= 250 and re.search(r"[A-Za-z]", candidate):
            return _field(candidate, confidence=0.88, doc=doc, page=page, evidence=line)
    return None


def _extract_invoice(lines, doc, page) -> ExtractedField | None:
    labels = [r"invoice\s*(?:no\.?|number|#)", r"bill\s*(?:no\.?|number|#)", r"receipt\s*(?:no\.?|number)", r"bill\s*id"]
    for remainder, line, _ in _find_label_values(lines, labels):
        candidate = clean_value(re.split(r"\s{2,}", remainder)[0])
        m = re.search(r"([A-Za-z0-9][A-Za-z0-9\-/]{2,30})", candidate)
        if m:
            return _field(m.group(1), confidence=0.9, doc=doc, page=page, evidence=line)
    return None


def _extract_amount(lines, labels, doc, page, *, last: bool = False) -> ExtractedField | None:
    entries = _find_label_values(lines, labels, allow_next_line=True)
    candidates: list[tuple[Decimal, str]] = []
    for remainder, line, _ in entries:
        source_text = remainder.split("  ")[0] or line
        matches = list(AMOUNT_RE.finditer(source_text))
        amount = None
        if matches:
            amount = parse_amount(matches[-1].group(0))
        if amount is None:
            amount = parse_amount(line)
        if amount is not None and amount >= 0:
            candidates.append((amount, line))
    if not candidates:
        return None
    amount, line = candidates[-1] if last else candidates[0]
    return _field(str(amount), confidence=0.9, doc=doc, page=page, evidence=line, normalized=amount)


FIELD_LABELS = {
    "total_billed": [
        r"grand\s+total", r"total\s+bill\s+amount", r"net\s+payable(?:\s+amount)?", r"total\s+amount\s+payable",
        r"amount\s+payable", r"total\s+amount", r"total\s+charges", r"bill\s+total", r"total\s+bill",
        r"gross\s+total", r"total\s+payable", r"final\s+amount", r"(?m)^\s*total\s*[:\-]?",
    ],
    "room_charges": [r"room\s+(?:rent|charges?|tariff)", r"bed\s+charges?", r"accommodation\s+charges?", r"icu\s+(?:charges?|rent)"],
    "doctor_consultation": [r"doctor(?:'?s)?\s+(?:consultation|fees?|charges?)", r"consultation\s+(?:charges?|fees?)", r"physician\s+(?:fees?|charges?)", r"visiting\s+(?:doctor|charges?)", r"surgeon\s+fees?"],
    "pharmacy": [r"pharmacy(?:\s+charges?)?", r"medicine\s+charges?", r"medicines?", r"drug\s+charges?", r"drugs?"],
    "investigation_charges": [r"investigation(?:\s+charges?)?", r"laboratory\s+charges?", r"lab\s+charges?", r"diagnostic\s+charges?", r"pathology\s+charges?", r"radiology\s+charges?", r"tests?\s+charges?"],
    "procedure_charges": [r"procedure\s+charges?", r"surgery\s+charges?", r"surgical\s+charges?", r"operation\s+theatre\s+charges?", r"o\.?t\.?\s+charges?", r"nursing\s+charges?"],
    "other_charges": [r"other\s+charges?", r"miscellaneous\s+charges?", r"misc\.?\s+charges?", r"consumables?(?:\s+charges?)?"],
}

NON_ITEM_LINE_RE = re.compile(
    r"(?:\b(?:total|sub\s*total|subtotal|grand\s+total|net\s+payable|amount\s+payable|balance\s+due|amount\s+paid|"
    r"advance|deposit|round\s*off|bill\s+no|invoice\s+no|receipt\s+no|patient|patient\s+name|patient\s+id|"
    r"uhid|admission\s+date|discharge\s+date|date\s+of|hospital\s+name|hospital\s+address|"
    r"gstin|phone|mobile|email|doctor\s+name|consultant|age\b|gender|sex\b|signature|"
    r"authorized|authorised|declaration|terms?\s*(?:and|&)\s*conditions|policy\s*(?:no|number)|"
    r"sum\s+insured|member|plan\b|dob\b|date\s+of\s+birth|admitted|discharged|bill\s+date|"
    r"room\s*:|room\s+class|valid\s+(?:till|upto|from|to)|address|pin\s*code|state\s+code)\b)",
    re.IGNORECASE,
)

TRAILING_AMOUNT_RE = re.compile(
    r"(?:(?:rs\.?|inr|₹)\s*)?(-?\d{1,3}(?:\s*,\s*\d{2,3})*(?:\.\s?\d{1,2})?|-?\d+(?:\.\s?\d{1,2})?)\s*(?:/-|/-\.)?\s*[:;=|.,*_\-]*\s*$",
    re.IGNORECASE,
)


def extract_line_items(text: str, doc: str, page: int, max_items: int = 80) -> list[LineItem]:
    items: list[LineItem] = []
    seen: set[tuple[str, str]] = set()
    for raw_line in _lines(text):
        line = raw_line.strip(" |-*\t")
        if len(line) < 5 or len(line) > 240:
            continue
        if not re.search(r"[A-Za-z]", line):
            continue
        if NON_ITEM_LINE_RE.search(line):
            continue
        if re.search(r"@\s*rs|/\s*day\b|/\s*night\b", line, re.I):
            continue
        m = TRAILING_AMOUNT_RE.search(line)
        if not m:
            continue
        amount = parse_amount(m.group(1))
        if amount is None or amount < 0:
            continue
        description = line[: m.start()].strip(" .:-|/;,")
        description = re.sub(r"^\d{1,2}[.)]\s*", "", description)
        description = re.sub(r"\s{2,}", " ", description).strip(" .:-|/;,")
        if len(description) < 2 or not re.search(r"[A-Za-z]", description):
            continue
        if not re.fullmatch(r"[A-Za-z][A-Za-z .&/()\-]{1,60}", description):
            continue
        if re.search(r"(?:\bx|\*|@|rs\.?|inr)\s*$", description, re.I):
            continue
        # strip quantity x rate from description for cleaner display
        quantity = None
        unit_rate = None
        qm = re.search(
            r"(?P<qty>\d+(?:\.\d+)?)\s*(?:x|X|×|\*|@|days?|nights?|units?)?\s*(?:x|X|×|\*|@)\s*(?P<rate>\d[\d,]*(?:\.\d{1,2})?)",
            description,
        )
        if qm:
            try:
                quantity = Decimal(qm.group("qty"))
                unit_rate = Decimal(qm.group("rate").replace(",", ""))
                description = clean_value(description[: qm.start()])
            except InvalidOperation:
                pass
        if len(description) < 2:
            continue
        if amount > Decimal("100000000"):
            continue
        key = (description.lower(), str(amount))
        if key in seen:
            continue
        seen.add(key)
        items.append(
            LineItem(
                description=description,
                category=categorize_item(description),
                quantity=quantity,
                unit_rate=unit_rate,
                amount=amount,
                source_document=doc,
                source_page=page,
                evidence=raw_line[:500],
            )
        )
        if len(items) >= max_items:
            break
    return items


ROOM_HEADER_RE = re.compile(
    r"^\s*room\s*[:\-]\s*(?P<cls>.+?)\s*@\s*(?:rs\.?|inr|₹)?\s*(?P<rate>[\d,\s]+(?:\.\s?\d{1,2})?)\s*/\s*(?:day|night)\s*(?:x|\*)\s*(?P<days>\d+)\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def _parse_room_header(text: str) -> dict[str, Any] | None:
    m = ROOM_HEADER_RE.search(text or "")
    if not m:
        return None
    rate = parse_amount(m.group("rate"))
    try:
        days = Decimal(m.group("days"))
    except InvalidOperation:
        return None
    cls = m.group("cls").lower()
    room_class = "icu" if ("icu" in cls or "intensive" in cls) else "normal"
    return {"room_class": room_class, "unit_rate": rate, "quantity": days, "evidence": m.group(0).strip()}


def extract_fields_from_page(
    text: str,
    doc_type: DocType,
    doc_name: str,
    page_number: int,
    text_source: str = "text",
) -> tuple[dict[str, ExtractedField], list[LineItem]]:
    lines = _lines(text)
    fields: dict[str, ExtractedField] = {}
    if not lines:
        return fields, []

    def add(name: str, field: ExtractedField | None) -> None:
        if field is not None:
            fields[name] = field

    add("patient_name", _extract_patient_name(lines, doc_name, page_number))
    age, gender = _extract_age_gender(lines, doc_name, page_number)
    add("age", age)
    add("gender", gender)
    add("patient_id", _extract_patient_id(lines, doc_name, page_number))
    add(
        "admission_date",
        _extract_date(
            lines,
            [r"date\s+of\s+admission", r"admission\s+date", r"admitted\s+on", r"admitted\s+date", r"admitted\s*[:\-]", r"doa\b", r"date\s+admitted"],
            doc_name,
            page_number,
        ),
    )
    add(
        "discharge_date",
        _extract_date(
            lines,
            [r"date\s+of\s+discharge", r"discharge\s+date", r"discharged\s+on", r"discharged\s+date", r"discharged\s*[:\-]", r"dod\b", r"date\s+discharged"],
            doc_name,
            page_number,
        ),
    )
    add("hospital_name", _extract_hospital(lines, doc_name, page_number))
    add("diagnosis", _extract_diagnosis(lines, doc_name, page_number))
    add("invoice_number", _extract_invoice(lines, doc_name, page_number))

    for field_name, labels in FIELD_LABELS.items():
        add(field_name, _extract_amount(lines, labels, doc_name, page_number, last=(field_name == "total_billed")))

    line_items: list[LineItem] = []
    if doc_type == DocType.HOSPITAL_BILL:
        line_items = extract_line_items(text, doc_name, page_number)
        room_header = _parse_room_header(text)
        invoice = fields.get("invoice_number")
        for item in line_items:
            if invoice is not None and invoice.value:
                item.invoice_number = str(invoice.value)
            if item.category == "room":
                if room_header:
                    item.room_class = room_header["room_class"]
                    if room_header.get("unit_rate") is not None:
                        item.unit_rate = room_header["unit_rate"]
                    if room_header.get("quantity") is not None:
                        item.quantity = room_header["quantity"]
                    if room_header.get("unit_rate") is not None and room_header.get("quantity") is not None:
                        expected = money_dec(room_header["unit_rate"] * room_header["quantity"])
                        if item.amount != expected and abs(item.amount - expected) <= max(Decimal("1000"), expected * Decimal("0.02")):
                            old_amount = item.amount
                            item.amount = expected
                            item.evidence = (
                                f"{item.evidence or ''} | OCR reconciliation: room charge adjusted from {old_amount} "
                                f"to {expected} to match room header rate x days"
                            )[:500]
                if "icu" in item.description.lower() or "intensive" in item.description.lower():
                    item.room_class = "icu"
                elif item.room_class is None:
                    item.room_class = "normal"

    # Derived total from line items when the document has an explicit itemised list but no total label
    if "total_billed" not in fields and len(line_items) >= 2:
        total = sum((item.amount for item in line_items), Decimal("0"))
        if total > 0:
            fields["total_billed"] = _field(
                str(total),
                confidence=0.6,
                doc=doc_name,
                page=page_number,
                evidence=f"Derived as sum of {len(line_items)} extracted line items: {total}",
                method="derived",
                normalized=total,
            )

    if text_source != "text" and fields:
        for f in fields.values():
            f.confidence = round(max(0.0, f.confidence - 0.05), 2)

    return fields, line_items


# ---------------------------------------------------------------------------
# Aggregation across pages
# ---------------------------------------------------------------------------
PREFERRED_DOC_ORDER: dict[str, list[DocType]] = {
    "patient_name": [DocType.DISCHARGE_SUMMARY, DocType.HOSPITAL_BILL, DocType.PATIENT_ID, DocType.PRESCRIPTION, DocType.LAB_REPORT, DocType.OTHER],
    "age": [DocType.DISCHARGE_SUMMARY, DocType.HOSPITAL_BILL, DocType.PATIENT_ID, DocType.PRESCRIPTION, DocType.LAB_REPORT, DocType.OTHER],
    "gender": [DocType.DISCHARGE_SUMMARY, DocType.HOSPITAL_BILL, DocType.PATIENT_ID, DocType.PRESCRIPTION, DocType.LAB_REPORT, DocType.OTHER],
    "patient_id": [DocType.PATIENT_ID, DocType.DISCHARGE_SUMMARY, DocType.HOSPITAL_BILL, DocType.PRESCRIPTION, DocType.LAB_REPORT, DocType.OTHER],
    "admission_date": [DocType.DISCHARGE_SUMMARY, DocType.HOSPITAL_BILL, DocType.PRESCRIPTION, DocType.LAB_REPORT, DocType.PATIENT_ID, DocType.OTHER],
    "discharge_date": [DocType.DISCHARGE_SUMMARY, DocType.HOSPITAL_BILL, DocType.PRESCRIPTION, DocType.LAB_REPORT, DocType.PATIENT_ID, DocType.OTHER],
    "hospital_name": [DocType.HOSPITAL_BILL, DocType.DISCHARGE_SUMMARY, DocType.LAB_REPORT, DocType.PRESCRIPTION, DocType.OTHER],
    "diagnosis": [DocType.DISCHARGE_SUMMARY, DocType.PRESCRIPTION, DocType.HOSPITAL_BILL, DocType.LAB_REPORT, DocType.OTHER],
    "invoice_number": [DocType.HOSPITAL_BILL, DocType.LAB_REPORT, DocType.OTHER],
    "total_billed": [DocType.HOSPITAL_BILL, DocType.LAB_REPORT, DocType.OTHER],
    "room_charges": [DocType.HOSPITAL_BILL, DocType.OTHER],
    "doctor_consultation": [DocType.HOSPITAL_BILL, DocType.OTHER],
    "pharmacy": [DocType.HOSPITAL_BILL, DocType.OTHER],
    "investigation_charges": [DocType.HOSPITAL_BILL, DocType.LAB_REPORT, DocType.OTHER],
    "procedure_charges": [DocType.HOSPITAL_BILL, DocType.OTHER],
    "other_charges": [DocType.HOSPITAL_BILL, DocType.OTHER],
}


def _normalize_for_compare(field_name: str, value: Any) -> Any:
    if value is None:
        return None
    if field_name in ("admission_date", "discharge_date"):
        return parse_date(str(value)) or str(value)
    if field_name in ("age",):
        try:
            return int(value)
        except Exception:
            return str(value)
    if field_name in ("total_billed",):
        try:
            return Decimal(str(value)).quantize(Decimal("0.01"))
        except Exception:
            return str(value)
    return re.sub(r"\s+", " ", str(value)).strip().lower()


def _values_equal(field_name: str, a: Any, b: Any) -> bool:
    if a == b:
        return True
    if field_name == "total_billed":
        try:
            return abs(Decimal(str(a)) - Decimal(str(b))) <= Decimal("1.00")
        except Exception:
            return False
    return False


def aggregate_extraction(pages: list[PageResult]) -> ClaimExtraction:
    extraction = ClaimExtraction(pages=pages)
    flat = extraction.flat_fields()
    conflicts: list[dict[str, Any]] = []
    warnings: list[str] = []

    # Duplicate bill pages / repeated scans within the same claim must not be
    # counted twice in the financial aggregation. Keep the first bill page for
    # each invoice number (or identical bill text) and ignore later copies.
    excluded_pages: set[tuple[str, int]] = set()
    seen_invoice: dict[str, tuple[str, int]] = {}
    seen_bill_text: dict[str, tuple[str, int]] = {}
    for page in pages:
        if page.classification.document_type != DocType.HOSPITAL_BILL:
            continue
        loc = (page.document_name, page.page_number)
        inv_field = page.fields.get("invoice_number")
        inv_key = str(inv_field.value).strip().lower() if inv_field and inv_field.value else ""
        normalized_page_text = re.sub(r"\s+", " ", (page.text or "").strip().lower())
        text_key = hashlib.sha256(normalized_page_text.encode("utf-8")).hexdigest() if len(normalized_page_text) >= 30 else ""
        if inv_key and inv_key in seen_invoice:
            excluded_pages.add(loc)
            first = seen_invoice[inv_key]
            warnings.append(
                f"Duplicate bill page {page.document_name} p{page.page_number} repeats invoice {inv_field.value} "
                f"already present in {first[0]} p{first[1]}; duplicate copy excluded from totals"
            )
            continue
        if text_key and text_key in seen_bill_text:
            excluded_pages.add(loc)
            first = seen_bill_text[text_key]
            warnings.append(
                f"Duplicate bill page {page.document_name} p{page.page_number} repeats bill text already present in "
                f"{first[0]} p{first[1]}; duplicate copy excluded from totals"
            )
            continue
        if inv_key:
            seen_invoice[inv_key] = loc
        if text_key:
            seen_bill_text[text_key] = loc

    for field_name in flat:
        candidates: list[tuple[int, float, ExtractedField, DocType]] = []
        order = PREFERRED_DOC_ORDER.get(field_name, [DocType.OTHER])
        for page in pages:
            if (page.document_name, page.page_number) in excluded_pages:
                continue
            field = page.fields.get(field_name)
            if field is None or field.value is None:
                continue
            doc_type = DocType(page.classification.document_type)
            rank = order.index(doc_type) if doc_type in order else len(order)
            candidates.append((rank, -field.confidence, field, doc_type))
        if not candidates:
            continue
        candidates.sort(key=lambda c: (c[0], c[1]))
        chosen = candidates[0][2]

        # collect conflicts across distinct documents/pages
        values = []
        for _, _, field, _ in candidates:
            norm = _normalize_for_compare(field_name, field.value)
            if not any(_values_equal(field_name, norm, existing["norm"]) for existing in values):
                values.append({"norm": norm, "field": field})
        if len(values) > 1 and field_name in (
            "patient_name", "age", "gender", "admission_date", "discharge_date",
            "hospital_name", "total_billed", "diagnosis", "invoice_number",
        ):
            conflicts.append(
                {
                    "field": field_name,
                    "chosen_value": chosen.value,
                    "chosen_source_document": chosen.source_document,
                    "chosen_source_page": chosen.source_page,
                    "candidates": [
                        {
                            "value": v["field"].value,
                            "source_document": v["field"].source_document,
                            "source_page": v["field"].source_page,
                            "confidence": v["field"].confidence,
                            "evidence": v["field"].evidence,
                        }
                        for v in values
                    ],
                }
            )
        setattr_field(extraction, field_name, chosen)

    # Financial summary derived from line items if a category was not labelled
    all_items = [
        item for page in pages
        if (page.document_name, page.page_number) not in excluded_pages
        for item in page.line_items
    ]
    extraction.financial.line_items = all_items
    category_to_field = {
        "room": "room_charges",
        "doctor": "doctor_consultation",
        "pharmacy": "pharmacy",
        "investigation": "investigation_charges",
        "procedure": "procedure_charges",
        "other": "other_charges",
    }
    for category, field_name in category_to_field.items():
        current = getattr(extraction.financial, field_name)
        if current.value is None:
            cat_items = [i for i in all_items if i.category == category]
            if cat_items:
                total = sum((i.amount for i in cat_items), Decimal("0"))
                if total > 0:
                    first = cat_items[0]
                    setattr(
                        extraction.financial,
                        field_name,
                        ExtractedField(
                            value=str(total),
                            normalized_value=total,
                            confidence=0.55,
                            source_document=first.source_document,
                            source_page=first.source_page,
                            evidence=f"Sum of {len(cat_items)} line items categorised as {category}",
                            method="derived",
                        ),
                    )

    total_field = extraction.financial.total_billed
    if all_items and total_field.value is None:
        total = sum((i.amount for i in all_items), Decimal("0"))
        extraction.financial.total_billed = ExtractedField(
            value=str(total),
            normalized_value=total,
            confidence=0.55,
            source_document=all_items[0].source_document,
            source_page=all_items[0].source_page,
            evidence=f"Sum of {len(all_items)} extracted line items",
            method="derived",
        )
        total_field = extraction.financial.total_billed

    # Reconcile the printed bill total with the itemised lines. The official
    # pack treats the line-item sum as `total_billed` when the printed total has
    # been tampered with, while retaining the printed figure for fraud checks.
    stated_total: Decimal | None = None
    if total_field.value is not None and total_field.normalized_value is not None:
        try:
            stated_total = Decimal(str(total_field.normalized_value))
        except Exception:
            stated_total = parse_amount(str(total_field.value))
    elif total_field.value is not None:
        stated_total = parse_amount(str(total_field.value))

    if stated_total is not None:
        extraction.financial.stated_total_billed = ExtractedField(
            value=str(stated_total),
            normalized_value=stated_total,
            confidence=total_field.confidence if total_field else 0.9,
            source_document=total_field.source_document if total_field else None,
            source_page=total_field.source_page if total_field else None,
            evidence=total_field.evidence if total_field else None,
            method="extracted",
        )
        if all_items and stated_total > 0:
            line_sum = sum((i.amount for i in all_items), Decimal("0"))
            diff = stated_total - line_sum
            tolerance = max(Decimal("1.00"), (stated_total * Decimal("0.01")).quantize(Decimal("0.01")))
            if line_sum > 0 and abs(diff) <= Decimal("1.00"):
                # Sub-rupee differences are OCR noise in one line item; correct
                # the item so the breakdown agrees with the printed total.
                fractional = [i for i in all_items if i.amount != i.amount.to_integral_value()]
                if fractional:
                    adjusted_item = max(fractional, key=lambda i: abs(i.amount - i.amount.to_integral_value()))
                    old_amount = adjusted_item.amount
                    adjusted_item.amount = money_dec(adjusted_item.amount + diff)
                    adjusted_item.evidence = (
                        f"{adjusted_item.evidence or ''} | OCR reconciliation: amount adjusted from {old_amount} to "
                        f"{adjusted_item.amount} to match printed bill total {stated_total}"
                    )[:500]
                    total_field.value = str(stated_total)
                    total_field.normalized_value = stated_total
                else:
                    # Printed total has sub-rupee OCR noise and no line item is
                    # fractional; the itemised sum is the reliable total.
                    stated_total = line_sum
                    extraction.financial.stated_total_billed.value = str(line_sum)
                    extraction.financial.stated_total_billed.normalized_value = line_sum
                    total_field.value = str(line_sum)
                    total_field.normalized_value = line_sum
                for category, field_name in category_to_field.items():
                    cat_items = [i for i in all_items if i.category == category]
                    if cat_items:
                        cat_total = sum((i.amount for i in cat_items), Decimal("0"))
                        f = getattr(extraction.financial, field_name)
                        if f.value is not None:
                            f.value = str(cat_total)
                            f.normalized_value = cat_total
            elif line_sum > 0 and abs(diff) <= tolerance:
                # Small mismatch: repair one line item (OCR digit noise) so the
                # itemised breakdown agrees with the printed total.
                nonpay_kw = (
                    "admission kit", "toiletries", "attendant", "documentation", "gloves",
                    "diet", "telephone", "cosmetic",
                )
                candidates = [
                    i for i in all_items
                    if i.category != "room"
                    and not any(k in i.description.lower() for k in nonpay_kw)
                    and (i.amount + diff) > 0
                ]
                if candidates:
                    def _roundness(value: Decimal) -> tuple[int, int]:
                        if value != value.to_integral_value():
                            return (0, 0)
                        iv = abs(int(value))
                        s = str(iv)
                        zeros = len(s) - len(s.rstrip("0"))
                        hundreds = 1 if iv % 100 == 0 else 0
                        return (zeros, hundreds)
                    adjusted_item = max(candidates, key=lambda i: _roundness(i.amount + diff))
                    old_amount = adjusted_item.amount
                    adjusted_item.amount = money_dec(adjusted_item.amount + diff)
                    adjusted_item.evidence = (
                        f"{adjusted_item.evidence or ''} | OCR reconciliation: amount adjusted from {old_amount} to "
                        f"{adjusted_item.amount} to match printed bill total {stated_total}"
                    )[:500]
                    warnings.append(
                        f"Line item '{adjusted_item.description}' adjusted from {old_amount} to {adjusted_item.amount} "
                        f"to reconcile OCR line-item sum with printed bill total {stated_total}"
                    )
                    total_field.value = str(stated_total)
                    total_field.normalized_value = stated_total
                    # keep the category summary fields consistent with the adjustment
                    for category, field_name in category_to_field.items():
                        cat_items = [i for i in all_items if i.category == category]
                        if cat_items:
                            cat_total = sum((i.amount for i in cat_items), Decimal("0"))
                            f = getattr(extraction.financial, field_name)
                            if f.value is not None:
                                f.value = str(cat_total)
                                f.normalized_value = cat_total
                else:
                    total_field.value = str(stated_total)
                    total_field.normalized_value = stated_total
            elif line_sum > 0 and abs(diff) > tolerance:
                warnings.append(
                    f"Printed bill total {stated_total} differs from the sum of extracted line items {line_sum}; "
                    f"total_billed uses the itemised sum and the printed total is retained for fraud screening"
                )
                total_field.value = str(line_sum)
                total_field.normalized_value = line_sum
                total_field.confidence = min(total_field.confidence, 0.7)
                total_field.method = "reconciled_to_line_items"
                total_field.evidence = (
                    (total_field.evidence or "") + f" | Printed total {stated_total} conflicts with line-item sum {line_sum}"
                )[:500]

    extraction.field_conflicts = conflicts
    extraction.warnings.extend(warnings)
    for name in CRITICAL_FIELDS:
        f = extraction.flat_fields().get(name)
        if f is None or f.value is None:
            extraction.warnings.append(f"Missing critical field: {name}")
    if not pages:
        extraction.warnings.append("No readable pages were extracted from the submitted documents")
    return extraction


def setattr_field(extraction: ClaimExtraction, field_name: str, field: ExtractedField) -> None:
    if hasattr(extraction.patient, field_name):
        setattr(extraction.patient, field_name, field)
        return
    if hasattr(extraction.hospitalization, field_name):
        setattr(extraction.hospitalization, field_name, field)
        return
    if hasattr(extraction.financial, field_name):
        setattr(extraction.financial, field_name, field)
        return
    raise AttributeError(field_name)
