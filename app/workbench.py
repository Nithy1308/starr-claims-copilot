"""Officer workbench services: actions with audit, grounded chat, analytics."""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from .audit import record_audit
from .config import get_settings
from .db import (
    AuditEvent,
    Claim,
    Document,
    DocumentPage,
    Job,
    OfficerAction,
    SoapTransaction,
    utcnow,
)
from .providers.llm import build_provider, safe_generate
from .schemas import ClaimExtraction, OfficerActionRequest
from .soap_adapter import SoapAdapter, SoapError

log = logging.getLogger(__name__)


def claim_summary_dict(claim: Claim) -> dict[str, Any]:
    def _iso(dt):
        return dt.isoformat() if dt else None

    return {
        "claim_id": claim.id,
        "policy_number": claim.policy_number,
        "status": claim.status,
        "stage": claim.stage,
        "progress": claim.progress,
        "patient_name": claim.patient_name,
        "total_billed": claim.total_billed,
        "recommended_decision": claim.recommended_decision,
        "recommended_payable": claim.recommended_payable,
        "final_decision": claim.final_decision,
        "final_payable": claim.final_payable,
        "display_decision": claim.final_decision or claim.recommended_decision,
        "display_payable": claim.final_payable if claim.final_payable is not None else claim.recommended_payable,
        "fraud_risk": claim.fraud_risk,
        "processing_seconds": claim.processing_seconds,
        "final_status": claim.final_status,
        "soap_reference": claim.soap_reference,
        "soap_status": claim.soap_status,
        "error": claim.error,
        "created_at": _iso(claim.created_at),
        "updated_at": _iso(claim.updated_at),
        "completed_at": _iso(claim.completed_at),
        "source": claim.source,
    }


def _document_dict(doc: Document, pages: list[DocumentPage]) -> dict[str, Any]:
    return {
        "id": doc.id,
        "filename": doc.filename,
        "content_type": doc.content_type,
        "sha256": doc.sha256,
        "size_bytes": doc.size_bytes,
        "status": doc.status,
        "error": doc.error,
        "page_count": doc.page_count,
        "duplicate_of_document_id": doc.duplicate_of_document_id,
        "duplicate_scope": doc.duplicate_scope,
        "encrypted": doc.encrypted,
        "created_at": doc.created_at.isoformat() if doc.created_at else None,
        "pages": [
            {
                "page_number": p.page_number,
                "classification": p.classification,
                "classification_confidence": p.classification_confidence,
                "text_source": p.text_source,
                "width": p.width,
                "height": p.height,
                "image_url": f"/api/claims/{doc.claim_id}/documents/{doc.id}/pages/{p.page_number}/image"
                if p.image_path else None,
                "text_excerpt": (p.text or "")[:1500],
            }
            for p in pages
        ],
    }


def claim_detail_dict(session: Session, claim: Claim) -> dict[str, Any]:
    docs = session.execute(select(Document).where(Document.claim_id == claim.id).order_by(Document.id)).scalars().all()
    pages = session.execute(
        select(DocumentPage).where(DocumentPage.claim_id == claim.id).order_by(DocumentPage.document_id, DocumentPage.page_number)
    ).scalars().all()
    pages_by_doc: dict[int, list[DocumentPage]] = {}
    for p in pages:
        pages_by_doc.setdefault(p.document_id, []).append(p)

    audit_events = session.execute(
        select(AuditEvent).where(AuditEvent.claim_id == claim.id).order_by(AuditEvent.id.asc())
    ).scalars().all()
    actions = session.execute(
        select(OfficerAction).where(OfficerAction.claim_id == claim.id).order_by(OfficerAction.id.asc())
    ).scalars().all()
    soap_txs = session.execute(
        select(SoapTransaction).where(SoapTransaction.claim_id == claim.id).order_by(SoapTransaction.id.asc())
    ).scalars().all()

    extraction = claim.extraction_json or {}
    flat_fields: dict[str, Any] = {}
    if extraction:
        for group in ("patient", "hospitalization", "financial"):
            for key, value in (extraction.get(group) or {}).items():
                if key == "line_items":
                    continue
                if isinstance(value, dict):
                    flat_fields[key] = value

    return {
        **claim_summary_dict(claim),
        "plan_code": claim.plan_code,
        "plan_name": claim.plan_name,
        "policy_snapshot": claim.policy_snapshot,
        "claim_type": claim.claim_type,
        "documents": [_document_dict(d, pages_by_doc.get(d.id, [])) for d in docs],
        "extraction": extraction,
        "fields": flat_fields,
        "field_conflicts": extraction.get("field_conflicts", []) if extraction else [],
        "adjudication": claim.adjudication_json,
        "fraud": claim.fraud_json,
        "reasoning": claim.reasoning_json,
        "explanation": claim.explanation_json,
        "result": claim.result_json,
        "officer_actions": [
            {
                "id": a.id,
                "officer": a.officer,
                "action": a.action,
                "previous_decision": a.previous_decision,
                "new_decision": a.new_decision,
                "previous_amount": a.previous_amount,
                "new_amount": a.new_amount,
                "reason": a.reason,
                "soap_reference": a.soap_reference,
                "created_at": a.created_at.isoformat() if a.created_at else None,
            }
            for a in actions
        ],
        "audit_events": [
            {
                "id": e.id,
                "event_type": e.event_type,
                "timestamp": e.timestamp.isoformat() if e.timestamp else None,
                "actor": e.actor,
                "input_reference": e.input_reference,
                "output": e.output_json,
                "explanation": e.explanation,
                "prev_hash": e.prev_hash,
                "event_hash": e.event_hash,
            }
            for e in audit_events
        ],
        "soap_transactions": [
            {
                "id": t.id,
                "operation": t.operation,
                "request_id": t.request_id,
                "http_status": t.http_status,
                "success": t.success,
                "attempt": t.attempt,
                "error": t.error,
                "duration_ms": t.duration_ms,
                "created_at": t.created_at.isoformat() if t.created_at else None,
                "response_excerpt": (t.response_xml or "")[:1200],
            }
            for t in soap_txs
        ],
        "chat": claim.chat_json or [],
    }


# ---------------------------------------------------------------------------
# Officer actions
# ---------------------------------------------------------------------------
def _derive_decision_from_amount(amount: Decimal, total_billed: Decimal | None) -> str:
    if amount <= 0:
        return "reject"
    if total_billed is not None and total_billed > 0 and amount >= total_billed:
        return "approve"
    return "partial"


def apply_officer_action(
    session: Session,
    claim: Claim,
    request: OfficerActionRequest,
    *,
    actor: str,
    role: str,
) -> dict[str, Any]:
    if role not in ("officer", "admin"):
        raise HTTPException(status_code=403, detail="Officer or admin role required")
    if claim.status != "ready":
        raise HTTPException(status_code=409, detail=f"Claim is not ready for action (status: {claim.status})")
    if request.action == "submit_soap":
        return submit_decision_to_core(session, claim, actor=actor, reason=request.reason)

    reason = (request.reason or "").strip()
    if request.action in ("override", "modify_amount", "request_info", "reject") and len(reason) < 3:
        raise HTTPException(status_code=422, detail="A reason is required for this action")

    previous_decision = claim.final_decision or claim.recommended_decision
    previous_amount = claim.final_payable if claim.final_payable is not None else claim.recommended_payable
    recommended_decision = claim.recommended_decision
    recommended_payable = claim.recommended_payable

    if request.action == "approve":
        decision = request.decision or "approve"
        if decision not in ("approve", "partial", "reject", "query"):
            raise HTTPException(status_code=422, detail="Invalid decision")
        amount = Decimal(str(request.payable_amount)) if request.payable_amount is not None else Decimal(str(recommended_payable or 0))
    elif request.action == "reject":
        decision = "reject"
        amount = Decimal("0")
    elif request.action == "override":
        if request.decision is None:
            raise HTTPException(status_code=422, detail="Override requires a decision")
        decision = request.decision
        amount = (
            Decimal(str(request.payable_amount)) if request.payable_amount is not None
            else (Decimal("0") if decision == "reject" else Decimal(str(recommended_payable or 0)))
        )
    elif request.action == "modify_amount":
        if request.payable_amount is None:
            raise HTTPException(status_code=422, detail="modify_amount requires payable_amount")
        amount = Decimal(str(request.payable_amount))
        decision = request.decision or _derive_decision_from_amount(
            amount, Decimal(str(claim.total_billed)) if claim.total_billed is not None else None
        )
    elif request.action == "request_info":
        decision = "query"
        amount = (
            Decimal(str(request.payable_amount)) if request.payable_amount is not None
            else Decimal(str(recommended_payable or 0))
        )
    else:  # pragma: no cover
        raise HTTPException(status_code=422, detail="Unsupported action")

    if amount < 0:
        raise HTTPException(status_code=422, detail="Payable amount cannot be negative")

    override = (
        decision != recommended_decision
        or (recommended_payable is not None and abs(float(amount) - float(recommended_payable)) > 0.009)
    )
    claim.final_decision = decision
    claim.final_payable = float(amount)
    claim.final_status = "officer_" + request.action
    claim.soap_status = "not_submitted"

    action_row = OfficerAction(
        claim_id=claim.id,
        officer=actor,
        action=request.action,
        previous_decision=previous_decision,
        new_decision=decision,
        previous_amount=float(previous_amount) if previous_amount is not None else None,
        new_amount=float(amount),
        reason=reason,
    )
    session.add(action_row)
    session.flush()
    record_audit(
        session, claim.id, "officer_action", actor=actor,
        input_reference=f"action={request.action};reason={reason or '(none)'}",
        output={
            "action_id": action_row.id,
            "action": request.action,
            "previous_decision": previous_decision,
            "new_decision": decision,
            "previous_amount": float(previous_amount) if previous_amount is not None else None,
            "new_amount": float(amount),
            "recommended_decision": recommended_decision,
            "recommended_payable": recommended_payable,
            "is_override": bool(override),
            "reason": reason,
            "role": role,
        },
        explanation=(
            f"Officer {actor} performed '{request.action}': decision {previous_decision} -> {decision}, "
            f"payable {previous_amount} -> {float(amount)}. Reason: {reason or 'not provided'}"
        ),
    )
    return {
        "claim_id": claim.id,
        "action": request.action,
        "decision": decision,
        "payable_amount": float(amount),
        "previous_decision": previous_decision,
        "previous_amount": float(previous_amount) if previous_amount is not None else None,
        "is_override": bool(override),
        "soap_status": claim.soap_status,
    }


def submit_decision_to_core(session: Session, claim: Claim, *, actor: str, reason: str = "") -> dict[str, Any]:
    if claim.soap_reference and claim.soap_status not in ("FAILED", None):
        # Idempotent: already submitted; return the recorded reference without a new core call.
        record_audit(
            session, claim.id, "soap_submission_skipped", actor=actor,
            input_reference=f"existing_reference={claim.soap_reference}",
            output={"reference_number": claim.soap_reference, "status": claim.soap_status},
            explanation="Decision already submitted to core; duplicate SOAP submission prevented.",
        )
        return {
            "claim_id": claim.id,
            "submitted": True,
            "already_submitted": True,
            "reference_number": claim.soap_reference,
            "status": claim.soap_status,
        }

    decision = claim.final_decision or claim.recommended_decision
    if not decision:
        raise HTTPException(status_code=409, detail="No decision available to submit")
    payable = claim.final_payable if claim.final_payable is not None else (claim.recommended_payable or 0)
    if decision == "reject":
        payable = 0
    remarks = (reason or "").strip()
    if not remarks:
        explanation = claim.explanation_json or {}
        remarks = str(explanation.get("summary") or claim.recommended_decision or "")[:900]
    request_id = request_id_for_claim(claim.id, decision, str(payable), remarks)

    record_audit(
        session, claim.id, "soap_request", actor="soap_adapter",
        input_reference=f"operation=SubmitClaimDecision;request_id={request_id}",
        output={"operation": "SubmitClaimDecision", "claim_id": claim.id, "decision": decision.upper(),
                "payable_amount": f"{Decimal(str(payable)):.2f}", "request_id": request_id,
                "remarks": remarks[:300]},
        explanation="Submitting claim decision to legacy core system via SOAP (credentials redacted).",
    )
    adapter = SoapAdapter()
    try:
        ack = adapter.submit_claim_decision(
            claim_id=claim.id,
            decision=decision,
            payable_amount=payable,
            remarks=remarks,
            request_id=request_id,
        )
    except SoapError as exc:
        claim.soap_status = "FAILED"
        record_audit(
            session, claim.id, "soap_response", actor="soap_adapter",
            input_reference=f"operation=SubmitClaimDecision;request_id={request_id}",
            output={"success": False, "error_code": exc.code, "fault": exc.faultstring, "request_id": request_id},
            explanation=f"SOAP SubmitClaimDecision failed: {exc.code} - {exc.faultstring}",
        )
        session.add(
            OfficerAction(
                claim_id=claim.id, officer=actor, action="submit_soap",
                previous_decision=decision, new_decision=decision,
                previous_amount=float(payable), new_amount=float(payable),
                reason=f"SOAP submission failed: {exc.code}", soap_reference=None,
            )
        )
        raise HTTPException(status_code=502, detail=f"SOAP submission failed ({exc.code}): {exc.faultstring or exc}")

    if claim.final_decision is None:
        claim.final_decision = decision
        claim.final_payable = float(payable)
    claim.soap_reference = ack.reference_number
    claim.soap_status = ack.status
    claim.final_status = "submitted_to_core"
    session.add(
        OfficerAction(
            claim_id=claim.id, officer=actor, action="submit_soap",
            previous_decision=decision, new_decision=decision,
            previous_amount=float(payable), new_amount=float(payable),
            reason=(reason or "Submitted final decision to core").strip(),
            soap_reference=ack.reference_number,
        )
    )
    record_audit(
        session, claim.id, "soap_response", actor="soap_adapter",
        input_reference=f"operation=SubmitClaimDecision;request_id={request_id}",
        output={"success": True, "reference_number": ack.reference_number, "status": ack.status,
                "request_id": request_id},
        explanation=f"Core accepted decision {decision.upper()} for claim {claim.id}; reference {ack.reference_number}.",
    )
    record_audit(
        session, claim.id, "final_status", actor=actor,
        input_reference="status=submitted_to_core",
        output={"status": claim.final_status, "decision": claim.final_decision,
                "payable_amount": claim.final_payable, "soap_reference": claim.soap_reference,
                "soap_status": claim.soap_status},
        explanation="Final claim decision submitted to legacy core system.",
    )
    return {
        "claim_id": claim.id,
        "submitted": True,
        "already_submitted": False,
        "decision": decision,
        "payable_amount": float(payable),
        "reference_number": ack.reference_number,
        "status": ack.status,
        "request_id": request_id,
    }


def request_id_for_claim(claim_id: str, decision: str, payable: str, remarks: str) -> str:
    import hashlib

    payload = f"{claim_id}|{decision.upper()}|{Decimal(payable).quantize(Decimal('0.01'))}|{(remarks or '')[:1000]}"
    return f"starr-{claim_id}-{hashlib.sha256(payload.encode()).hexdigest()[:20]}"


def reconcile_claim_status(session: Session, claim: Claim, *, actor: str) -> dict[str, Any]:
    adapter = SoapAdapter()
    try:
        status = adapter.get_claim_status(claim.id)
    except SoapError as exc:
        record_audit(
            session, claim.id, "soap_reconcile_failed", actor="soap_adapter",
            input_reference=f"operation=GetClaimStatus;claim_id={claim.id}",
            output={"error_code": exc.code, "fault": exc.faultstring},
            explanation=f"Status reconciliation failed: {exc.code} - {exc.faultstring}",
        )
        raise HTTPException(status_code=502, detail=f"SOAP status reconciliation failed ({exc.code})")
    previous = claim.soap_status
    if status.status:
        claim.soap_status = status.status
    if status.reference_number:
        claim.soap_reference = status.reference_number
    record_audit(
        session, claim.id, "soap_status_reconciled", actor=actor,
        input_reference=f"operation=GetClaimStatus;claim_id={claim.id}",
        output={"previous_status": previous, "status": status.status,
                "reference_number": status.reference_number,
                "payable_amount": str(status.payable_amount) if status.payable_amount is not None else None},
        explanation=f"Core claim status reconciled: {status.status or 'unknown'}.",
    )
    return {
        "claim_id": claim.id,
        "status": status.status,
        "reference_number": status.reference_number,
        "payable_amount": float(status.payable_amount) if status.payable_amount is not None else None,
        "previous_status": previous,
    }


# ---------------------------------------------------------------------------
# Grounded officer chat
# ---------------------------------------------------------------------------
def _build_chat_context(claim: Claim) -> dict[str, Any]:
    extraction = claim.extraction_json or {}
    flat = {}
    for group in ("patient", "hospitalization", "financial"):
        for key, value in (extraction.get(group) or {}).items():
            if key == "line_items":
                continue
            if isinstance(value, dict):
                flat[key] = value
    adj = claim.adjudication_json or {}
    reasoning = claim.reasoning_json or {}
    fraud = claim.fraud_json or {}
    return {
        "claim_id": claim.id,
        "policy_number": claim.policy_number,
        "plan_name": claim.plan_name,
        "status": claim.status,
        "fields": flat,
        "documents": extraction.get("pages") and [
            {
                "document": p.get("document_name"),
                "page": p.get("page_number"),
                "classification": (p.get("classification") or {}).get("document_type"),
                "text_excerpt": (p.get("text") or "")[:800],
            }
            for p in extraction.get("pages", [])
        ] or [],
        "line_items": adj.get("line_items", []),
        "deduction_steps": adj.get("deduction_steps", []),
        "deduction_summary": {
            "total_billed": adj.get("total_billed"),
            "eligible_amount": adj.get("eligible_amount"),
            "non_payable_deduction": adj.get("non_payable_deduction"),
            "room_rent_deduction": adj.get("room_rent_deduction"),
            "sub_limit_deduction": adj.get("sub_limit_deduction"),
            "copay_deduction": adj.get("copay_deduction"),
            "sum_insured_deduction": adj.get("sum_insured_deduction"),
            "total_deductions": adj.get("total_deductions"),
            "payable_amount": adj.get("payable_amount"),
            "decision": adj.get("decision"),
            "explanation": adj.get("explanation"),
        } if adj else {},
        "missing_information": adj.get("missing_information", []),
        "policy_reasoning": reasoning,
        "fraud": fraud,
        "explanation": claim.explanation_json or {},
        "warnings": extraction.get("warnings", []),
    }


def _deterministic_chat_answer(question: str, ctx: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    q = question.lower().strip()
    lines: list[str] = []
    sources: list[dict[str, Any]] = []
    fields = ctx.get("fields") or {}
    steps = [s for s in (ctx.get("deduction_steps") or []) if Decimal(str(s.get("deduction", "0"))) > 0]
    reasoning = ctx.get("policy_reasoning") or {}
    citations = reasoning.get("applicable_clauses") or []

    def fmt_field(name: str, label: str) -> str:
        f = fields.get(name)
        if not f or f.get("value") is None:
            return f"{label}: not extracted from the uploaded documents."
        return (
            f"{label}: {f.get('value')} (confidence {f.get('confidence')}, "
            f"source: {f.get('source_document')} page {f.get('source_page')})."
        )

    wants_deduction = any(k in q for k in ("deduct", "less", "reduc", "disallow", "cut", "why was this amount", "why is the payable"))
    wants_clause = any(k in q for k in ("clause", "policy", "citation", "wording", "covered", "coverage", "exclusion", "sub-limit", "sub limit"))
    wants_missing = any(k in q for k in ("missing", "document", "additional", "request", "pending"))
    wants_fraud = any(k in q for k in ("fraud", "flag", "risk", "suspicious", "duplicate", "mismatch"))
    wants_calc = any(k in q for k in ("how was", "how is", "calculate", "calculat", "payable", "breakdown", "final amount", "eligible"))
    wants_field = any(k in q for k in ("patient", "diagnosis", "admission", "discharge", "billed", "hospital", "age", "gender", "invoice"))

    # Select relevant policy citations for any answer
    def add_citations(clause_filter: list[str] | None = None):
        for c in citations:
            clause = str(c.get("clause", ""))
            if clause_filter is not None and clause not in clause_filter:
                continue
            sources.append(
                {
                    "type": "policy_clause",
                    "policy": c.get("policy_name"),
                    "policy_code": c.get("policy_code"),
                    "clause": clause,
                    "page": c.get("page"),
                    "quote": (c.get("quote") or "")[:500],
                }
            )

    if wants_deduction:
        if not steps:
            lines.append("No deductions were applied; the payable amount equals the eligible billed amount after coverage checks.")
        else:
            lines.append(f"{len(steps)} deduction(s) were applied:")
            for s in steps:
                clause = s.get("clause")
                cite = ""
                if clause:
                    cit = s.get("citation") or next((c for c in citations if str(c.get("clause")) == str(clause)), None)
                    if cit:
                        cite = f" — {cit.get('policy_name')} clause {cit.get('clause')}, page {cit.get('page')}"
                        sources.append({"type": "policy_clause", "policy": cit.get("policy_name"), "clause": cit.get("clause"), "page": cit.get("page"), "quote": (cit.get("quote") or "")[:500]})
                lines.append(
                    f"- {s.get('step')}: deducted Rs. {Decimal(str(s.get('deduction'))):,.2f} from Rs. {Decimal(str(s.get('base_amount'))):,.2f} "
                    f"(result Rs. {Decimal(str(s.get('resulting_amount'))):,.2f}). {s.get('explanation')}{cite}"
                )
        for item in ctx.get("line_items") or []:
            if Decimal(str(item.get("deduction", "0"))) > 0:
                lines.append(
                    f"Line item '{item.get('description')}': billed Rs. {item.get('billed_amount')}, deducted Rs. {item.get('deduction')}, "
                    f"payable Rs. {item.get('payable')}. Rule: {item.get('rule')} ({item.get('clause') or 'no clause'}). {item.get('reason')}"
                )
        lines.append(f"Final payable: Rs. {ctx.get('deduction_summary', {}).get('payable_amount', '0')} ({ctx.get('deduction_summary', {}).get('decision')}).")

    if wants_calc or (not wants_deduction and "deduction_summary" in ctx):
        ds = ctx.get("deduction_summary") or {}
        if ds:
            lines.append(
                "Calculation: eligible amount Rs. {eligible} - non-payable Rs. {np} - room rent/proportionate Rs. {room} "
                "- sub-limit Rs. {sub} - co-payment Rs. {copay} - sum insured excess Rs. {si} = final payable Rs. {payable} ({decision}).".format(
                    eligible=ds.get("eligible_amount", "0"),
                    np=ds.get("non_payable_deduction", "0"),
                    room=ds.get("room_rent_deduction", "0"),
                    sub=ds.get("sub_limit_deduction", "0"),
                    copay=ds.get("copay_deduction", "0"),
                    si=ds.get("sum_insured_deduction", "0"),
                    payable=ds.get("payable_amount", "0"),
                    decision=ds.get("decision"),
                )
            )

    if wants_clause:
        if citations:
            lines.append("Applicable policy clauses:")
            for c in citations[:6]:
                lines.append(
                    f"- {c.get('policy_name')} clause {c.get('clause')} (page {c.get('page')}): {(c.get('quote') or '')[:320]}..."
                )
            add_citations()
        else:
            lines.append("No policy clause citations are available for this claim.")

    if wants_missing:
        missing = ctx.get("missing_information") or []
        warnings = ctx.get("warnings") or []
        if missing:
            lines.append("Missing information requiring follow-up:")
            lines.extend(f"- {m}" for m in missing)
        else:
            lines.append("No critical information is flagged as missing.")
        if warnings:
            lines.append("Processing warnings: " + "; ".join(warnings[:6]))
        pages = ctx.get("documents") or []
        if pages:
            lines.append(
                "Documents processed: " + "; ".join(
                    f"{p.get('document')} p.{p.get('page')} ({p.get('classification')})" for p in pages
                )
            )

    if wants_fraud:
        fraud = ctx.get("fraud") or {}
        flags = fraud.get("flags") or []
        if flags:
            lines.append(f"Fraud risk: {fraud.get('risk_level')} (score {fraud.get('risk_score')}). {fraud.get('summary')}")
            for f in flags:
                lines.append(f"- {f.get('title')} [{f.get('severity')}]: {f.get('explanation')}")
        else:
            lines.append("No fraud signals were detected for this claim.")

    if wants_field:
        lines.append(fmt_field("patient_name", "Patient name"))
        lines.append(fmt_field("age", "Age"))
        lines.append(fmt_field("gender", "Gender"))
        lines.append(fmt_field("admission_date", "Admission date"))
        lines.append(fmt_field("discharge_date", "Discharge date"))
        lines.append(fmt_field("hospital_name", "Hospital"))
        lines.append(fmt_field("diagnosis", "Diagnosis"))
        lines.append(fmt_field("total_billed", "Total billed"))

    if not lines:
        ds = ctx.get("deduction_summary") or {}
        lines.append(
            f"Claim {ctx['claim_id']} (policy {ctx.get('policy_number')}): recommended decision {ctx.get('explanation', {}).get('summary', 'not available')}"
        )
        if ds:
            lines.append(
                f"Total billed Rs. {ds.get('total_billed')}, eligible Rs. {ds.get('eligible_amount')}, "
                f"deductions Rs. {ds.get('total_deductions')}, payable Rs. {ds.get('payable_amount')}."
            )
        lines.append("Ask about deductions, applicable policy clauses, missing documents, fraud flags, or specific extracted fields.")
    return "\n".join(lines), sources


def answer_claim_question(session: Session, claim: Claim, question: str, history: list[dict[str, str]], actor: str) -> dict[str, Any]:
    if claim.status != "ready":
        raise HTTPException(status_code=409, detail="Claim is not ready for questions")
    if not question.strip():
        raise HTTPException(status_code=422, detail="Question cannot be empty")
    ctx = _build_chat_context(claim)
    deterministic_answer, sources = _deterministic_chat_answer(question, ctx)
    provider = build_provider(get_settings())
    answer = deterministic_answer
    used_llm = False
    provider_name = "deterministic"
    if provider is not None and provider.available:
        system = (
            "You are a claims copilot assistant for a health insurance officer. "
            "Answer ONLY using the provided claim context: extracted fields with provenance, line-item adjudications, "
            "deduction steps, fraud signals and policy clause citations. "
            "Never invent values, policy clauses or calculations. Do not perform new arithmetic; quote the stored figures. "
            "When citing a policy clause include the policy name, clause number and page. "
            "If the context does not contain the answer, say so explicitly and suggest what document or field is missing."
        )
        import json

        compact_context = {
            "claim_id": ctx["claim_id"],
            "policy_number": ctx["policy_number"],
            "plan_name": ctx["plan_name"],
            "fields": {k: {"value": v.get("value"), "confidence": v.get("confidence"),
                           "source_document": v.get("source_document"), "source_page": v.get("source_page")}
                       for k, v in (ctx["fields"] or {}).items()},
            "deduction_summary": ctx.get("deduction_summary"),
            "deduction_steps": [
                {"step": s.get("step"), "rule": s.get("rule"), "base_amount": s.get("base_amount"),
                 "deduction": s.get("deduction"), "resulting_amount": s.get("resulting_amount"),
                 "clause": s.get("clause"), "explanation": s.get("explanation")}
                for s in ctx.get("deduction_steps", [])
            ],
            "line_items": [
                {"description": i.get("description"), "billed_amount": i.get("billed_amount"),
                 "deduction": i.get("deduction"), "payable": i.get("payable"), "rule": i.get("rule"),
                 "clause": i.get("clause"), "reason": i.get("reason"),
                 "source_document": i.get("source_document"), "source_page": i.get("source_page")}
                for i in ctx.get("line_items", [])
            ],
            "missing_information": ctx.get("missing_information"),
            "fraud": ctx.get("fraud"),
            "policy_clauses": [
                {"policy": c.get("policy_name"), "clause": c.get("clause"), "page": c.get("page"),
                 "quote": (c.get("quote") or "")[:1200]}
                for c in (ctx.get("policy_reasoning") or {}).get("applicable_clauses", [])
            ],
            "documents": ctx.get("documents"),
            "deterministic_answer_example": deterministic_answer,
        }
        prompt = (
            "CLAIM CONTEXT (JSON):\n" + json.dumps(compact_context, default=str) + "\n\n"
            f"OFFICER QUESTION: {question}\n\n"
            "Return a concise, grounded answer in plain text (or light markdown bullets). "
            "Quote the stored amounts and cite clauses with policy, clause number and page."
        )
        resp = safe_generate(provider, prompt, system=system, temperature=0.0, max_tokens=1200)
        if resp and resp.text.strip():
            answer = resp.text.strip()
            used_llm = True
            provider_name = resp.provider
            # Ensure policy sources list includes citations for UI regardless of LLM output
            if not sources:
                for c in (ctx.get("policy_reasoning") or {}).get("applicable_clauses", [])[:6]:
                    sources.append(
                        {
                            "type": "policy_clause",
                            "policy": c.get("policy_name"),
                            "clause": c.get("clause"),
                            "page": c.get("page"),
                            "quote": (c.get("quote") or "")[:500],
                        }
                    )

    turn = {
        "role": "officer",
        "question": question,
        "answer": answer,
        "sources": sources,
        "grounded": True,
        "provider": provider_name,
        "llm_used": used_llm,
        "timestamp": utcnow().isoformat(),
    }
    chat = list(claim.chat_json or [])
    chat.append(turn)
    claim.chat_json = chat
    record_audit(
        session, claim.id, "officer_chat", actor=actor,
        input_reference=f"question={question[:300]}",
        output={"answer_excerpt": answer[:1000], "sources": sources, "provider": provider_name, "llm_used": used_llm},
        explanation="Officer asked a grounded question about this claim; answer sourced from claim context and verified policy clauses.",
    )
    return {
        "claim_id": claim.id,
        "question": question,
        "answer": answer,
        "sources": sources,
        "grounded": True,
        "provider": provider_name,
        "llm_used": used_llm,
    }


# ---------------------------------------------------------------------------
# Dashboard & analytics
# ---------------------------------------------------------------------------
def analytics_summary(session: Session) -> dict[str, Any]:
    claims = session.execute(select(Claim).order_by(Claim.created_at.desc())).scalars().all()
    actions = session.execute(select(OfficerAction)).scalars().all()
    total = len(claims)
    by_status: dict[str, int] = {}
    for c in claims:
        by_status[c.status] = by_status.get(c.status, 0) + 1

    def display_decision(c: Claim) -> str | None:
        return c.final_decision or c.recommended_decision

    decided = [c for c in claims if c.status == "ready" and display_decision(c)]
    counts = {"approve": 0, "partial": 0, "reject": 0, "query": 0}
    for c in decided:
        d = display_decision(c)
        if d in counts:
            counts[d] += 1
    pending_review = [c for c in claims if c.status == "ready" and not c.final_decision]
    processing = [c for c in claims if c.status in ("queued", "processing")]
    fraud_alerts = [c for c in claims if c.fraud_json and (c.fraud_json.get("flags") or [])]
    high_fraud = [c for c in claims if (c.fraud_risk or "") == "high"]
    medium_fraud = [c for c in claims if (c.fraud_risk or "") == "medium"]
    processing_times = [c.processing_seconds for c in claims if c.processing_seconds is not None]
    avg_processing = sum(processing_times) / len(processing_times) if processing_times else 0.0

    # claims per day (last 14 days including today)
    today = datetime.now(timezone.utc).date()
    per_day: dict[str, int] = {}
    for i in range(13, -1, -1):
        per_day[(today - timedelta(days=i)).isoformat()] = 0
    for c in claims:
        if c.created_at:
            d = c.created_at.date().isoformat()
            if d in per_day:
                per_day[d] += 1

    reviewed = [c for c in claims if c.final_decision is not None]
    overrides = [
        c for c in reviewed
        if c.final_decision != c.recommended_decision
        or (c.recommended_payable is not None and c.final_payable is not None
            and abs(float(c.final_payable) - float(c.recommended_payable)) > 0.009)
    ]
    manual_decisions = len(reviewed)
    automated_decisions = len([c for c in decided if not c.final_decision])
    override_rate = (len(overrides) / len(reviewed) * 100) if reviewed else 0.0

    flag_counts: dict[str, int] = {}
    for c in claims:
        for f in ((c.fraud_json or {}).get("flags") or []):
            code = f.get("code", "UNKNOWN")
            flag_counts[code] = flag_counts.get(code, 0) + 1

    action_counts: dict[str, int] = {}
    for a in actions:
        action_counts[a.action] = action_counts.get(a.action, 0) + 1

    return {
        "dashboard": {
            "total_claims": total,
            "pending_claims": len(processing) + len(pending_review),
            "in_progress_claims": len(processing),
            "awaiting_review": len(pending_review),
            "approved_claims": counts["approve"],
            "partially_approved_claims": counts["partial"],
            "rejected_claims": counts["reject"],
            "query_claims": counts["query"],
            "claims_requiring_review": len(pending_review) + counts["query"],
            "average_processing_seconds": round(avg_processing, 3),
            "fraud_alerts": len(fraud_alerts),
            "high_risk_claims": len(high_fraud),
            "completed_claims": len(decided),
            "by_status": by_status,
        },
        "analytics": {
            "average_turnaround_seconds": round(avg_processing, 3),
            "claims_processed_per_day": [{"date": d, "count": n} for d, n in per_day.items()],
            "automated_decisions": automated_decisions,
            "manual_decisions": manual_decisions,
            "officer_reviewed_claims": len(reviewed),
            "override_count": len(overrides),
            "override_rate_percent": round(override_rate, 2),
            "fraud_statistics": {
                "claims_with_alerts": len(fraud_alerts),
                "high_risk": len(high_fraud),
                "medium_risk": len(medium_fraud),
                "low_risk": len([c for c in claims if c.fraud_risk == "low"]),
                "flags_by_code": flag_counts,
                "total_flags": sum(flag_counts.values()),
                "medium_or_high_rate_percent": round(
                    (len(fraud_alerts) / total * 100) if total else 0.0, 2
                ),
            },
            "officer_actions": action_counts,
        },
    }
