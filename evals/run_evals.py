#!/usr/bin/env python3
"""Gold-set evaluation harness for the Starr Health Claims Copilot.

Runs the deterministic extraction/adjudication/fraud stages against a labelled gold set and
reports decision accuracy, payable accuracy, field accuracy and fraud-flag precision/recall.

Usage:
    python -m evals.run_evals
    python -m evals.run_evals --output-dir evals/reports
    python -m evals.run_evals --gold-set path/to/gold_set.json
"""
from __future__ import annotations

import argparse
import csv
import json
import time
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.fraud import detect_fraud
from app.pipeline import QUERY_TRIGGER_FRAUD_CODES, eval_fields
from app.rules.engine import adjudicate
from app.rules.loader import resolve_plan
from app.schemas import (
    ClaimExtraction,
    ExtractedField,
    FinancialInfo,
    HospitalizationInfo,
    LineItem,
    PatientInfo,
)

try:
    from evals.gold_set import CASES as PY_CASES
except Exception:  # pragma: no cover
    from gold_set import CASES as PY_CASES


def _field(value: Any, doc: str = "gold.pdf") -> ExtractedField:
    if value is None:
        return ExtractedField()
    return ExtractedField(
        value=str(value), normalized_value=value, confidence=0.95,
        source_document=doc, source_page=1, evidence=str(value),
    )


def build_extraction(case: dict[str, Any]) -> ClaimExtraction:
    items: list[LineItem] = []
    for entry in case.get("items") or []:
        desc, cat, amount = entry[0], entry[1], entry[2]
        qty = Decimal(str(entry[3])) if len(entry) > 3 else None
        rate = Decimal(str(entry[4])) if len(entry) > 4 else None
        items.append(LineItem(
            description=desc, category=cat, amount=Decimal(str(amount)),
            quantity=qty, unit_rate=rate, source_document="bill.pdf", source_page=1,
            evidence=f"{desc} {amount}",
        ))
    return ClaimExtraction(
        patient=PatientInfo(
            patient_name=_field(case.get("patient"), "discharge.pdf"),
            age=_field(case.get("age", 45), "discharge.pdf"),
            gender=_field("Female", "discharge.pdf"),
        ),
        hospitalization=HospitalizationInfo(
            admission_date=_field(case.get("adm"), "discharge.pdf"),
            discharge_date=_field(case.get("dis"), "discharge.pdf"),
            hospital_name=_field(case.get("hospital", "City Care Hospital"), "bill.pdf"),
            diagnosis=_field(case.get("dx"), "discharge.pdf"),
            invoice_number=_field(case.get("invoice", "INV-GOLD"), "bill.pdf"),
        ),
        financial=FinancialInfo(
            total_billed=_field(case.get("total"), "bill.pdf"),
            stated_total_billed=_field(case.get("stated_total", case.get("total")), "bill.pdf"),
            line_items=items,
        ),
    )


def run_case(case: dict[str, Any]) -> dict[str, Any]:
    started = time.time()
    extraction = build_extraction(case)
    if case.get("name_conflicts"):
        extraction.field_conflicts = [{
            "field": "patient_name",
            "chosen_value": case.get("patient"),
            "candidates": case["name_conflicts"],
        }]
    plan = resolve_plan(case.get("plan", "smart"))
    if plan is None:
        raise ValueError(f"No policy rule set for plan {case.get('plan')}")
    adjudication = adjudicate(
        policy=plan,
        extraction=extraction,
        policy_number="POL-GOLD",
        sum_insured=Decimal(str(case["si"])) if case.get("si") is not None else None,
        policy_start_date=date.fromisoformat(case["policy_start"]) if case.get("policy_start") else None,
        claim_type=case.get("claim_type", "standard"),
        pre_existing_conditions=case.get("pre_existing"),
    )
    docs = case.get("docs") or [{"document_id": 1, "filename": "bill.pdf", "sha256": "c" * 64}]
    fraud = detect_fraud(
        claim_id=case["id"],
        extraction=extraction,
        current_documents=docs,
        previous_document_matches=case.get("prev_matches") or [],
        previous_claims=case.get("prev_claims") or [],
        member_name=case.get("member_name"),
        member_age=case.get("member_age"),
    )
    decision = adjudication.decision
    explanation = adjudication.explanation
    query_flags = [f for f in fraud.flags if f.code in QUERY_TRIGGER_FRAUD_CODES]
    if query_flags and decision in ("approve", "partial", "reject"):
        decision = "query"
        explanation = (explanation + " Inconsistency/fraud signals require officer verification.").strip()
    fields = eval_fields(extraction).model_dump()
    detected_flags = sorted({f.code for f in fraud.flags})
    expected_flags = sorted(set(case.get("flags") or []))
    expected_decision = case["decision"]
    expected_payable = Decimal(str(case["payable"]))

    field_checks: dict[str, bool] = {}
    if case.get("fields"):
        for key, expected in case["fields"].items():
            actual = fields.get(key)
            if isinstance(expected, (int, float)) and actual is not None:
                ok = abs(float(actual) - float(expected)) <= 0.01
            else:
                ok = actual == expected
            field_checks[key] = ok

    return {
        "id": case["id"],
        "plan": plan.policy_code,
        "expected_decision": expected_decision,
        "actual_decision": decision,
        "decision_correct": decision == expected_decision,
        "expected_payable": float(expected_payable),
        "actual_payable": float(adjudication.payable_amount),
        "payable_correct": abs(adjudication.payable_amount - expected_payable) <= Decimal("0.01"),
        "expected_fraud_flags": expected_flags,
        "actual_fraud_flags": detected_flags,
        "expected_fields": case.get("fields") or {},
        "actual_fields": fields,
        "field_checks": field_checks,
        "missing_information": adjudication.missing_information,
        "deduction_steps": [
            {"step": s.step, "rule": s.rule, "deduction": float(s.deduction), "clause": s.clause}
            for s in adjudication.deduction_steps
        ],
        "explanation": explanation,
        "latency_ms": round((time.time() - started) * 1000, 2),
    }


def _prf(expected_all: set[str], actual_all: set[str], tp: int) -> dict[str, float]:
    precision = tp / len(actual_all) if actual_all else (1.0 if not expected_all else 0.0)
    recall = tp / len(expected_all) if expected_all else (1.0 if not actual_all else 0.0)
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    return {"precision": round(precision, 4), "recall": round(recall, 4), "f1": round(f1, 4),
            "true_positives": tp, "expected_total": len(expected_all), "actual_total": len(actual_all)}


def compute_metrics(results: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(results)
    decision_accuracy = sum(r["decision_correct"] for r in results) / n if n else 0.0
    payable_accuracy = sum(r["payable_correct"] for r in results) / n if n else 0.0
    field_total = sum(len(r["field_checks"]) for r in results)
    field_correct = sum(sum(1 for ok in r["field_checks"].values() if ok) for r in results)
    tp = sum(len(set(r["expected_fraud_flags"]) & set(r["actual_fraud_flags"])) for r in results)
    expected_flags = {f"{r['id']}:{f}" for r in results for f in r["expected_fraud_flags"]}
    actual_flags = {f"{r['id']}:{f}" for r in results for f in r["actual_fraud_flags"]}
    return {
        "cases": n,
        "decision_accuracy": round(decision_accuracy, 4),
        "payable_accuracy": round(payable_accuracy, 4),
        "field_extraction_accuracy": round(field_correct / field_total, 4) if field_total else None,
        "fields_checked": field_total,
        "fraud_detection": _prf(expected_flags, actual_flags, tp),
        "average_latency_ms": round(sum(r["latency_ms"] for r in results) / n, 2) if n else 0,
    }


def write_reports(results: list[dict[str, Any]], metrics: dict[str, Any], output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "report.json").write_text(
        json.dumps({"metrics": metrics, "results": results}, indent=2, default=str), encoding="utf-8"
    )
    with (output_dir / "report.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow([
            "case_id", "plan", "expected_decision", "actual_decision", "decision_correct",
            "expected_payable", "actual_payable", "payable_correct",
            "expected_fraud_flags", "actual_fraud_flags", "latency_ms",
        ])
        for r in results:
            writer.writerow([
                r["id"], r["plan"], r["expected_decision"], r["actual_decision"], r["decision_correct"],
                r["expected_payable"], r["actual_payable"], r["payable_correct"],
                "|".join(r["expected_fraud_flags"]), "|".join(r["actual_fraud_flags"]), r["latency_ms"],
            ])

    rows = "".join(
        f"<tr class='{'ok' if r['decision_correct'] and r['payable_correct'] else 'bad'}'>"
        f"<td>{r['id']}</td><td>{r['plan']}</td>"
        f"<td>{r['expected_decision']}</td><td>{r['actual_decision']}</td>"
        f"<td>{r['expected_payable']:,.2f}</td><td>{r['actual_payable']:,.2f}</td>"
        f"<td>{', '.join(r['expected_fraud_flags']) or '-'}</td>"
        f"<td>{', '.join(r['actual_fraud_flags']) or '-'}</td></tr>"
        for r in results
    )
    html = f"""<!doctype html><html><head><meta charset="utf-8"><title>Starr Claims Copilot - Evaluation</title>
<style>body{{font-family:system-ui,sans-serif;margin:24px;color:#0f172a}}table{{border-collapse:collapse;width:100%;font-size:13px}}
th,td{{border:1px solid #cbd5e1;padding:6px 8px;text-align:left}}th{{background:#f1f5f9}}tr.bad{{background:#fee2e2}}tr.ok{{background:#dcfce7}}
.cards{{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}}.card{{border:1px solid #cbd5e1;border-radius:8px;padding:12px 16px;min-width:150px}}
.card b{{display:block;font-size:22px}}</style></head><body>
<h1>Starr Health Claims Copilot &mdash; Gold Set Evaluation</h1>
<div class="cards">
<div class="card">Decision accuracy<b>{metrics['decision_accuracy'] * 100:.1f}%</b></div>
<div class="card">Payable accuracy<b>{metrics['payable_accuracy'] * 100:.1f}%</b></div>
<div class="card">Field accuracy<b>{'' if metrics['field_extraction_accuracy'] is None else f"{metrics['field_extraction_accuracy'] * 100:.1f}%"}</b></div>
<div class="card">Fraud F1<b>{metrics['fraud_detection']['f1']:.2f}</b></div>
<div class="card">Cases<b>{metrics['cases']}</b></div>
</div>
<table><thead><tr><th>Case</th><th>Plan</th><th>Expected decision</th><th>Actual decision</th>
<th>Expected payable</th><th>Actual payable</th><th>Expected flags</th><th>Detected flags</th></tr></thead>
<tbody>{rows}</tbody></table></body></html>"""
    (output_dir / "dashboard.html").write_text(html, encoding="utf-8")


def load_cases(gold_set: str | None) -> list[dict[str, Any]]:
    if not gold_set:
        return list(PY_CASES)
    payload = json.loads(Path(gold_set).read_text(encoding="utf-8"))
    return payload["cases"] if isinstance(payload, dict) else payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Starr claims gold-set evaluation")
    parser.add_argument("--gold-set", help="Path to a JSON gold set (defaults to the bundled Python gold set)")
    parser.add_argument("--output-dir", default="evals/reports", help="Directory for report.json/report.csv/dashboard.html")
    parser.add_argument("--fail-under", type=float, default=0.0, help="Exit non-zero if decision accuracy is below this")
    args = parser.parse_args(argv)

    cases = load_cases(args.gold_set)
    results = [run_case(c) for c in cases]
    metrics = compute_metrics(results)
    write_reports(results, metrics, Path(args.output_dir))

    print(f"Evaluated {metrics['cases']} gold-set claim(s)")
    print(f"  Decision accuracy : {metrics['decision_accuracy'] * 100:.1f}%")
    print(f"  Payable accuracy  : {metrics['payable_accuracy'] * 100:.1f}%")
    if metrics["field_extraction_accuracy"] is not None:
        print(f"  Field accuracy    : {metrics['field_extraction_accuracy'] * 100:.1f}% ({metrics['fields_checked']} checks)")
    fd = metrics["fraud_detection"]
    print(f"  Fraud flags       : precision {fd['precision']:.2f}, recall {fd['recall']:.2f}, F1 {fd['f1']:.2f}")
    failures = [r for r in results if not (r["decision_correct"] and r["payable_correct"])]
    for r in failures:
        print(f"  MISMATCH {r['id']}: decision {r['actual_decision']} (expected {r['expected_decision']}), "
              f"payable {r['actual_payable']} (expected {r['expected_payable']})")
    print(f"Reports written to {args.output_dir}/report.json, report.csv and dashboard.html")
    return 1 if metrics["decision_accuracy"] < args.fail_under else 0


if __name__ == "__main__":
    raise SystemExit(main())
