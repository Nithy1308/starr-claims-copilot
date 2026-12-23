#!/usr/bin/env python3
"""Evaluate the copilot against an unpacked Starr claims pack.

Usage:
    python -m evals.run_pack --pack /path/to/unpacked --limit 20
    python -m evals.run_pack --pack /path/to/unpacked --claims CLM001,CLM002

The pack directory must contain claims_index.json, gold_set_20.json and claims/.
Set OCR_PROVIDER=tesseract (or run inside the Docker image which ships Tesseract).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

MIME = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}


def _norm_text(value: Any) -> str:
    return " ".join(str(value or "").lower().replace(",", "").split()).strip(" .")


def _compare_fields(expected: dict[str, Any], actual: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in ("patient_name", "admission_date", "discharge_date", "diagnosis"):
        exp, act = _norm_text(expected.get(key)), _norm_text(actual.get(key))
        out[key] = {"expected": expected.get(key), "actual": actual.get(key), "match": exp == act}
    try:
        exp_total = Decimal(str(expected.get("total_billed")))
        act_total = Decimal(str(actual.get("total_billed")))
        out["total_billed"] = {
            "expected": expected.get("total_billed"), "actual": actual.get("total_billed"),
            "match": abs(exp_total - act_total) <= Decimal("0.01"),
        }
    except Exception:
        out["total_billed"] = {"expected": expected.get("total_billed"), "actual": actual.get("total_billed"), "match": False}
    return out


def _norm_field_key(key: str) -> str:
    return key


def _stage_latencies(session, claim_id: str) -> dict[str, float]:
    """Derive per-stage latency (ms) from the append-only audit trail."""
    from datetime import datetime

    from app.db import AuditEvent

    events = session.execute(
        AuditEvent.__table__.select().where(AuditEvent.claim_id == claim_id).order_by(AuditEvent.id)
    ).mappings().all()
    marks: dict[str, datetime] = {}
    for ev in events:
        et = ev["event_type"]
        ts = ev["timestamp"]
        if isinstance(ts, datetime):
            marks.setdefault(et, ts)
    def _ms(start_name: str, end_name: str, start_fallback: str | None = None) -> float | None:
        start = marks.get(start_name) or (marks.get(start_fallback) if start_fallback else None)
        end = marks.get(end_name)
        if start is None or end is None:
            return None
        return round(max(0.0, (end - start).total_seconds() * 1000), 1)
    stages: dict[str, float] = {}
    ingest = _ms("processing_started", "extraction_completed")
    # Better: document processing ends at the last document_processed, before extraction_completed.
    doc_marks = [ev["timestamp"] for ev in events if ev["event_type"] == "document_processed" and isinstance(ev["timestamp"], datetime)]
    if "processing_started" in marks and doc_marks:
        stages["ingest_ocr"] = round(max(0.0, (max(doc_marks) - marks["processing_started"]).total_seconds() * 1000), 1)
    if doc_marks and "extraction_completed" in marks:
        stages["extract_aggregate"] = round(max(0.0, (marks["extraction_completed"] - max(doc_marks)).total_seconds() * 1000), 1)
    lookup_end = marks.get("soap_get_policy") or marks.get("soap_get_policy_failed")
    if "extraction_completed" in marks and lookup_end:
        stages["policy_lookup"] = round(max(0.0, (lookup_end - marks["extraction_completed"]).total_seconds() * 1000), 1)
    rules_end = marks.get("fraud_detected") or marks.get("rules_executed")
    if lookup_end and rules_end:
        stages["adjudicate_and_fraud"] = round(max(0.0, (rules_end - lookup_end).total_seconds() * 1000), 1)
    if marks.get("final_status") and rules_end:
        stages["finalize"] = round(max(0.0, (marks["final_status"] - rules_end).total_seconds() * 1000), 1)
    if not stages and ingest is not None:
        stages["pipeline_total"] = ingest
    return stages


def _field_metrics(results: list[dict[str, Any]]) -> dict[str, Any]:
    keys = ("patient_name", "admission_date", "discharge_date", "diagnosis", "total_billed")
    per_field: dict[str, dict[str, float]] = {}
    tp = fp = fn = 0
    for key in keys:
        correct = total = 0
        for r in results:
            chk = (r.get("fields") or {}).get(key)
            if not chk:
                continue
            total += 1
            if chk.get("match"):
                correct += 1
        if total:
            acc = round(correct / total, 4)
            per_field[key] = {"accuracy": acc, "correct": correct, "total": total,
                              "precision": acc, "recall": acc, "f1": acc}
            tp += correct
            fp += total - correct
            fn += total - correct
    precision = tp / (tp + fp) if (tp + fp) else 1.0
    recall = tp / (tp + fn) if (tp + fn) else 1.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    return {
        "micro_precision": round(precision, 4),
        "micro_recall": round(recall, 4),
        "micro_f1": round(f1, 4),
        "per_field": per_field,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pack", required=True)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--claims", default="", help="Comma-separated claim ids to evaluate")
    parser.add_argument("--out", default="evals/reports/pack_report.json")
    parser.add_argument("--no-fail", action="store_true")
    args = parser.parse_args()

    pack = Path(args.pack).expanduser().resolve()
    os.environ.setdefault("WORKER_ENABLED", "false")
    os.environ.setdefault("AUTH_ENABLED", "false")
    os.environ.setdefault("LLM_PROVIDER", "none")
    os.environ.setdefault("EVAL_HOOK_ENABLED", "true")
    if not os.environ.get("DATA_DIR"):
        tmp = tempfile.mkdtemp(prefix="starr_pack_")
        os.environ["DATA_DIR"] = tmp
    else:
        tmp = os.environ["DATA_DIR"]
    # Ensure a clean database for each evaluation run.
    for f in Path(tmp).glob("app.db*"):
        try:
            f.unlink()
        except OSError:
            pass

    import logging
    logging.basicConfig(level=logging.WARNING)
    from app.db import init_db, session_scope
    from app.pipeline import PendingDocument, process_claim, register_claim

    init_db()
    index = {c["claim_id"]: c for c in json.loads((pack / "claims_index.json").read_text())}
    gold = {g["claim_id"]: g for g in json.loads((pack / "gold_set_20.json").read_text())}
    claim_ids = [c.strip() for c in args.claims.split(",") if c.strip()] or list(gold)[: args.limit]

    results = []
    totals = {"decision": 0, "payable": 0, "fields": 0, "field_checks": 0, "claims": 0}
    for cid in claim_ids:
        entry = index[cid]
        pending = []
        for fname in entry["files"]:
            path = pack / "claims" / cid / fname
            pending.append(PendingDocument(filename=fname, content=path.read_bytes(),
                                           content_type=MIME.get(path.suffix.lower(), "application/octet-stream")))
        t0 = time.time()
        with session_scope() as session:
            register_claim(session, claim_id=cid, policy_number=entry["policy_number"], pending_documents=pending, source="pack_eval")
        try:
            process_claim(cid, worker_id="pack_eval")
            error = None
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
        elapsed = round(time.time() - t0, 2)
        with session_scope() as session:
            from app.db import Claim
            claim = session.get(Claim, cid)
            result = dict(claim.result_json or {}) if claim else {}
            adjudication = dict(claim.adjudication_json or {}) if claim and claim.adjudication_json else {}
            extraction = dict(claim.extraction_json or {}) if claim and claim.extraction_json else {}
            fraud = dict(claim.fraud_json or {}) if claim and claim.fraud_json else {}
            stage = claim.stage if claim else None
            status = claim.status if claim else None
            stage_latencies = _stage_latencies(session, cid)
        exp = gold.get(cid)
        row: dict[str, Any] = {
            "claim_id": cid, "policy_number": entry["policy_number"], "elapsed_s": elapsed,
            "status": status, "stage": stage, "error": error,
            "actual": {k: result.get(k) for k in ("decision", "payable_amount", "fields", "fraud_flags")},
            "stage_latency_ms": stage_latencies,
            "deduction_steps": [
                {"rule": s.get("rule"), "base": s.get("base_amount"), "deduction": s.get("deduction"),
                 "result": s.get("resulting_amount"), "clause": s.get("clause")}
                for s in (adjudication.get("deduction_steps") or [])
            ],
            "line_items": [
                {"desc": i.get("description"), "cat": i.get("category"), "amount": i.get("amount")}
                for i in ((extraction.get("financial") or {}).get("line_items") or [])
            ],
            "missing_information": adjudication.get("missing_information") or [],
            "warnings": adjudication.get("warnings") or [],
            "fraud": {"risk": fraud.get("risk_level"), "flags": [f.get("code") for f in (fraud.get("flags") or [])]},
        }
        totals["claims"] += 1
        if exp:
            row["expected"] = {k: exp.get(k) for k in ("decision", "payable_amount", "reason", "policy_clauses",
                                                      "patient_name", "admission_date", "discharge_date", "diagnosis", "total_billed")}
            d_ok = str(result.get("decision")) == str(exp.get("decision"))
            try:
                p_ok = abs(Decimal(str(result.get("payable_amount") or 0)) - Decimal(str(exp.get("payable_amount") or 0))) <= Decimal("0.01")
            except Exception:
                p_ok = False
            fields = _compare_fields(exp, result.get("fields") or {})
            row.update({"decision_match": d_ok, "payable_match": p_ok, "fields": fields})
            totals["decision"] += int(d_ok)
            totals["payable"] += int(p_ok)
            for chk in fields.values():
                totals["field_checks"] += 1
                totals["fields"] += int(chk["match"])
        results.append(row)
        print(f"{cid}: exp={row.get('expected',{}).get('decision')}/{row.get('expected',{}).get('payable_amount')} "
              f"act={result.get('decision')}/{result.get('payable_amount')} "
              f"dec={'OK' if (not exp or row.get('decision_match')) else 'X'} pay={'OK' if (not exp or row.get('payable_match')) else 'X'} "
              f"time={elapsed}s flags={row['actual']['fraud_flags']} missing={row['missing_information'][:2]}", flush=True)

    # G1: richer evaluation metrics (fields, payable error, cost and latency per stage)
    gold_rows = [r for r in results if r.get("expected")]
    gold_evaluated = len(gold_rows)
    payable_errors: list[Decimal] = []
    for r in gold_rows:
        try:
            payable_errors.append(abs(Decimal(str(r["actual"].get("payable_amount") or 0)) - Decimal(str(r["expected"].get("payable_amount") or 0))))
        except Exception:
            pass
    payable_mae = round(float(sum(payable_errors) / len(payable_errors)), 2) if payable_errors else None
    payable_max_error = round(float(max(payable_errors)), 2) if payable_errors else None
    stage_totals: dict[str, list[float]] = {}
    for r in results:
        for stage, ms in (r.get("stage_latency_ms") or {}).items():
            stage_totals.setdefault(stage, []).append(ms)
    latency_ms_per_stage = {
        stage: round(sum(vals) / len(vals), 1) for stage, vals in sorted(stage_totals.items())
    }
    total_latency_ms = round(sum(r.get("elapsed_s", 0) for r in results) / max(1, len(results)) * 1000, 1)
    cost_per_claim = float(os.environ.get("EVAL_ASSUMED_COST_PER_CLAIM_INR", "0") or 0)
    report = {
        "pack": str(pack),
        "claims": totals["claims"],
        "decision_accuracy": round(totals["decision"] / max(1, gold_evaluated), 4) if gold_evaluated else None,
        "payable_accuracy": round(totals["payable"] / max(1, gold_evaluated), 4) if gold_evaluated else None,
        "payable_exact_accuracy": round(totals["payable"] / max(1, gold_evaluated), 4) if gold_evaluated else None,
        "payable_mae_inr": payable_mae,
        "payable_max_error_inr": payable_max_error,
        "field_accuracy": round(totals["fields"] / max(1, totals["field_checks"]), 4) if gold else None,
        "field_metrics": _field_metrics(results) if gold_evaluated else None,
        "latency_ms_per_claim": total_latency_ms,
        "latency_ms_per_stage": latency_ms_per_stage,
        "cost_per_claim_inr": cost_per_claim,
        "total_cost_inr": round(cost_per_claim * totals["claims"], 2),
        "cost_basis": "Local deterministic extraction/rules (LLM_PROVIDER=none) — INR 0 inference cost unless EVAL_ASSUMED_COST_PER_CLAIM_INR is set.",
        "processing_success_rate": round(sum(1 for r in results if r.get("status") == "ready") / max(1, len(results)), 4),
        "gold_claims_evaluated": gold_evaluated,
        "totals": totals,
        "results": results,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, default=str))
    print(f"\nEvaluated {totals['claims']} pack claims | decision {report['decision_accuracy']} | "
          f"payable {report['payable_accuracy']} | fields {report['field_accuracy']} | report {out}")
    return 0 if args.no_fail else (0 if all(r.get("decision_match", True) and r.get("payable_match", True) for r in results) else 1)


if __name__ == "__main__":
    raise SystemExit(main())
