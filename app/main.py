"""FastAPI application: claim APIs, mandatory evaluation hook, workbench and SOAP integration."""
from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from .audit import verify_audit_chain
from .config import get_settings
from .db import (
    AuditEvent,
    Claim,
    Document,
    DocumentPage,
    OfficerAction,
    init_db,
    get_db,
)
from .pipeline import PendingDocument, enqueue_existing_claim, register_claim
from .providers.llm import build_provider
from .security import require_role
from .storage import read_document, read_page_image
from .workbench import (
    analytics_summary,
    answer_claim_question,
    apply_officer_action,
    claim_detail_dict,
    claim_summary_dict,
    reconcile_claim_status,
)
from .schemas import ChatRequest, EvalClaimRequest, EvalStatusResponse, OfficerActionRequest

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("starr")

settings = get_settings()
STATIC_DIR = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.ensure_dirs()
    init_db()
    stop_event = None
    worker_thread = None
    if settings.worker_enabled:
        from .worker import start_worker_thread

        worker_thread, stop_event = start_worker_thread()
        log.info("In-process claims worker started")
    yield
    if stop_event is not None:
        stop_event.set()
    if worker_thread is not None:
        worker_thread.join(timeout=5)
    log.info("Application shutdown complete")


app = FastAPI(
    title="Starr Health Claims Copilot",
    version="1.0.0",
    description=(
        "AI-powered health insurance claims processing copilot: document ingestion, policy reasoning, "
        "deterministic adjudication, fraud detection, officer workbench, audit trail and SOAP core integration."
    ),
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Health & frontend
# ---------------------------------------------------------------------------
@app.get("/healthz")
def healthz() -> dict[str, Any]:
    return {
        "status": "ok",
        "app": settings.app_name,
        "environment": settings.environment,
        "eval_hook_enabled": settings.eval_hook_enabled,
    }


@app.get("/", include_in_schema=False)
def index():
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        return JSONResponse({"message": "Claims Copilot API", "docs": "/docs"})
    return FileResponse(index_file, media_type="text/html")


# ---------------------------------------------------------------------------
# Regular claim ingestion
# ---------------------------------------------------------------------------
@app.post("/api/claims", status_code=202)
async def upload_claim(
    files: list[UploadFile] = File(...),
    policy_number: str = Form(...),
    claim_id: str | None = Form(default=None),
    claim_type: str = Form(default="standard"),
    pre_existing_conditions: str | None = Form(default=None),
    actor_role: tuple[str, str] = Depends(require_role("officer")),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    if not files:
        raise HTTPException(status_code=422, detail="At least one document is required")
    if len(files) > 40:
        raise HTTPException(status_code=422, detail="Too many files")
    settings_local = get_settings()
    max_bytes = settings_local.max_upload_mb * 1024 * 1024
    pending: list[PendingDocument] = []
    for upload in files:
        content = await upload.read(max_bytes + 1)
        if len(content) > max_bytes:
            raise HTTPException(status_code=413, detail=f"File {upload.filename} exceeds {settings_local.max_upload_mb} MB")
        try:
            # validate now for fast feedback; storage happens in register_claim
            from .security import validate_upload

            validate_upload(upload.filename or "document", content)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"{upload.filename}: {exc}")
        pending.append(
            PendingDocument(
                filename=Path(upload.filename or "document").name,
                content_type=upload.content_type or "application/octet-stream",
                content=content,
            )
        )
    resolved_claim_id = (claim_id or f"CLM-{uuid.uuid4().hex[:10].upper()}").strip()
    if not resolved_claim_id or len(resolved_claim_id) > 100:
        raise HTTPException(status_code=422, detail="Invalid claim id")
    if not policy_number.strip():
        raise HTTPException(status_code=422, detail="policy_number is required")
    pre_existing: list[str] = []
    if pre_existing_conditions:
        pre_existing = [p.strip() for p in pre_existing_conditions.split(",") if p.strip()]
    claim, created = register_claim(
        session,
        claim_id=resolved_claim_id,
        policy_number=policy_number.strip(),
        pending_documents=pending,
        source="api",
        network=False,
        claim_type=claim_type or "standard",
        pre_existing_conditions=pre_existing,
    )
    session.commit()
    return {
        "claim_id": claim.id,
        "created": created,
        "status": claim.status,
        "status_url": f"/api/claims/{claim.id}/status",
        "detail_url": f"/api/claims/{claim.id}",
    }


@app.get("/api/claims/{claim_id}/status")
def get_claim_status(
    claim_id: str,
    actor: tuple[str, str] = Depends(require_role("viewer")),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    claim = session.get(Claim, claim_id)
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found")
    return {
        "claim_id": claim.id,
        "status": claim.status,
        "stage": claim.stage,
        "progress": claim.progress,
        "error": claim.error,
        "result": claim.result_json if claim.status == "ready" else None,
    }


# ---------------------------------------------------------------------------
# Mandatory evaluation hook (exact contract preserved)
# ---------------------------------------------------------------------------
def _require_eval_enabled() -> None:
    if not get_settings().eval_hook_enabled:
        raise HTTPException(status_code=404, detail="Evaluation hook is disabled")


def _basic_url_check(url: str) -> None:
    import urllib.parse

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=422, detail=f"Unsupported URL scheme: {url}")
    if not parsed.hostname:
        raise HTTPException(status_code=422, detail=f"Invalid URL: {url}")
    suffix = Path(parsed.path).suffix.lower()
    if suffix not in (".pdf", ".jpg", ".jpeg", ".png"):
        raise HTTPException(status_code=422, detail=f"Unsupported file extension for URL: {url}")


@app.post("/api/eval/claims")
def eval_submit_claim(
    payload: EvalClaimRequest,
    session: Session = Depends(get_db),
) -> dict[str, str]:
    _require_eval_enabled()
    claim_id = (payload.claim_id or "").strip()
    if not claim_id or len(claim_id) > 100:
        raise HTTPException(status_code=422, detail="claim_id is required")
    if not payload.policy_number.strip():
        raise HTTPException(status_code=422, detail="policy_number is required")
    if not payload.files:
        raise HTTPException(status_code=422, detail="files must contain at least one URL")
    for url in payload.files:
        _basic_url_check(url)
    pending = [
        PendingDocument(
            filename=Path(url.split("?")[0]).name or "document",
            content_type="application/octet-stream",
            content=None,
            source_url=url,
        )
        for url in payload.files
    ]
    claim, _created = register_claim(
        session,
        claim_id=claim_id,
        policy_number=payload.policy_number.strip(),
        pending_documents=pending,
        source="eval",
        network=bool(payload.network),
        claim_type="standard",
    )
    session.commit()
    return {"status_url": f"/api/eval/claims/{claim_id}/status"}


@app.get("/api/eval/claims/{claim_id}/status", response_model=None)
def eval_claim_status(
    claim_id: str,
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    _require_eval_enabled()
    claim = session.get(Claim, claim_id)
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found")
    status = claim.status if claim.status in ("queued", "processing", "ready", "failed") else "failed"
    result = claim.result_json if (status == "ready" and claim.result_json) else None
    return EvalStatusResponse(status=status, result=result).model_dump(mode="json")


# ---------------------------------------------------------------------------
# Workbench APIs
# ---------------------------------------------------------------------------
@app.get("/api/claims")
def list_claims(
    status: str | None = Query(default=None),
    decision: str | None = Query(default=None),
    fraud_risk: str | None = Query(default=None),
    q: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    actor: tuple[str, str] = Depends(require_role("viewer")),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    claims = session.execute(select(Claim).order_by(Claim.created_at.desc())).scalars().all()
    rows = [c for c in claims]
    if status:
        rows = [c for c in rows if c.status == status]
    if decision:
        rows = [c for c in rows if (c.final_decision or c.recommended_decision) == decision]
    if fraud_risk:
        rows = [c for c in rows if c.fraud_risk == fraud_risk]
    if q:
        needle = q.strip().lower()
        rows = [
            c for c in rows
            if needle in c.id.lower()
            or needle in (c.policy_number or "").lower()
            or needle in (c.patient_name or "").lower()
            or needle in (c.plan_name or "").lower()
        ]
    total = len(rows)
    page = rows[offset: offset + limit]
    return {"claims": [claim_summary_dict(c) for c in page], "total": total, "limit": limit, "offset": offset}


@app.get("/api/claims/{claim_id}")
def get_claim_detail(
    claim_id: str,
    actor: tuple[str, str] = Depends(require_role("viewer")),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    claim = session.get(Claim, claim_id)
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found")
    return claim_detail_dict(session, claim)


@app.post("/api/claims/{claim_id}/actions")
def post_claim_action(
    claim_id: str,
    payload: OfficerActionRequest,
    actor_role: tuple[str, str] = Depends(require_role("officer")),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    actor, role = actor_role
    claim = session.get(Claim, claim_id)
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found")
    try:
        result = apply_officer_action(session, claim, payload, actor=actor, role=role)
    except HTTPException:
        session.commit()
        raise
    session.commit()
    return result


@app.post("/api/claims/{claim_id}/reconcile")
def post_reconcile(
    claim_id: str,
    actor_role: tuple[str, str] = Depends(require_role("officer")),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    claim = session.get(Claim, claim_id)
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found")
    actor, _ = actor_role
    try:
        result = reconcile_claim_status(session, claim, actor=actor)
    except HTTPException:
        session.commit()
        raise
    session.commit()
    return result


@app.post("/api/claims/{claim_id}/requeue")
def requeue_claim(
    claim_id: str,
    actor_role: tuple[str, str] = Depends(require_role("officer")),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    claim = session.get(Claim, claim_id)
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found")
    if claim.status in ("queued", "processing"):
        return {"claim_id": claim.id, "status": claim.status, "requeued": False}
    actor, _ = actor_role
    from .audit import record_audit

    claim.status = "queued"
    claim.stage = "requeued"
    claim.error = None
    claim.progress = 0
    claim.final_decision = None
    claim.final_payable = None
    claim.final_status = None
    claim.soap_reference = None
    claim.soap_status = None
    enqueue_existing_claim(session, claim)
    record_audit(
        session, claim.id, "claim_requeued", actor=actor,
        input_reference="action=requeue",
        output={"status": "queued"},
        explanation="Officer requeued the claim for reprocessing.",
    )
    session.commit()
    return {"claim_id": claim.id, "status": "queued", "requeued": True}


@app.post("/api/claims/{claim_id}/chat")
def claim_chat(
    claim_id: str,
    payload: ChatRequest,
    actor_role: tuple[str, str] = Depends(require_role("viewer")),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    claim = session.get(Claim, claim_id)
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found")
    actor, _ = actor_role
    result = answer_claim_question(session, claim, payload.question, payload.history, actor)
    session.commit()
    return result


@app.get("/api/claims/{claim_id}/audit")
def claim_audit(
    claim_id: str,
    actor: tuple[str, str] = Depends(require_role("viewer")),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    claim = session.get(Claim, claim_id)
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found")
    events = session.execute(
        select(AuditEvent).where(AuditEvent.claim_id == claim_id).order_by(AuditEvent.id.asc())
    ).scalars().all()
    valid, error = verify_audit_chain(events)
    return {
        "claim_id": claim_id,
        "chain_valid": valid,
        "chain_error": error,
        "event_count": len(events),
        "events": [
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
            for e in events
        ],
    }


@app.get("/api/claims/{claim_id}/documents/{document_id}/file")
def get_document_file(
    claim_id: str,
    document_id: int,
    actor_role: tuple[str, str] = Depends(require_role("viewer")),
    session: Session = Depends(get_db),
) -> Response:
    doc = session.get(Document, document_id)
    if doc is None or doc.claim_id != claim_id:
        raise HTTPException(status_code=404, detail="Document not found")
    if not doc.storage_path:
        raise HTTPException(status_code=409, detail="Document content is not available")
    try:
        content = read_document(doc.storage_path)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Unable to read stored document: {exc}")
    media_type = doc.content_type or "application/octet-stream"
    if doc.filename.lower().endswith(".pdf"):
        media_type = "application/pdf"
    elif doc.filename.lower().endswith(".png"):
        media_type = "image/png"
    elif doc.filename.lower().endswith((".jpg", ".jpeg")):
        media_type = "image/jpeg"
    actor, _ = actor_role
    from .audit import record_audit

    record_audit(
        session, claim_id, "document_viewed", actor=actor,
        input_reference=f"document_id={doc.id};filename={doc.filename}",
        output={"document_id": doc.id},
        explanation=f"Document '{doc.filename}' accessed by {actor}.",
    )
    session.commit()
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'inline; filename="{doc.filename}"', "Cache-Control": "no-store"},
    )


@app.get("/api/claims/{claim_id}/documents/{document_id}/pages/{page_number}/image")
def get_page_image(
    claim_id: str,
    document_id: int,
    page_number: int,
    actor: tuple[str, str] = Depends(require_role("viewer")),
    session: Session = Depends(get_db),
) -> Response:
    page = session.execute(
        select(DocumentPage).where(
            DocumentPage.claim_id == claim_id,
            DocumentPage.document_id == document_id,
            DocumentPage.page_number == page_number,
        )
    ).scalar_one_or_none()
    if page is None or not page.image_path:
        raise HTTPException(status_code=404, detail="Page image not found")
    try:
        image = read_page_image(page.image_path)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Unable to read page image: {exc}")
    return Response(content=image, media_type="image/png", headers={"Cache-Control": "no-store"})


@app.get("/api/analytics")
def get_analytics(
    actor: tuple[str, str] = Depends(require_role("viewer")),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    return analytics_summary(session)


@app.get("/api/providers")
def get_providers(actor: tuple[str, str] = Depends(require_role("viewer"))) -> dict[str, Any]:
    from .providers.ocr import build_ocr_provider

    llm = build_provider(get_settings())
    ocr = build_ocr_provider()
    info = llm.info()
    return {
        "llm": {
            "provider": info.name,
            "model": info.model,
            "available": info.available,
            "processing_region": info.processing_region,
            "data_residency": info.data_residency,
            "reason": info.reason,
        },
        "ocr": {
            "provider": ocr.name,
            "available": ocr.available,
        },
        "data_residency_policy": {
            "non_india_ai_allowed": get_settings().allow_non_india_ai,
            "documents_encrypted_at_rest": True,
            "note": "Non-India LLM providers are blocked unless ALLOW_NON_INDIA_AI=true is explicitly set.",
        },
    }


@app.get("/api/soap/transactions")
def list_soap_transactions(
    claim_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    actor: tuple[str, str] = Depends(require_role("viewer")),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    from .db import SoapTransaction

    stmt = select(SoapTransaction).order_by(SoapTransaction.id.desc()).limit(limit)
    if claim_id:
        stmt = select(SoapTransaction).where(SoapTransaction.claim_id == claim_id).order_by(SoapTransaction.id.desc()).limit(limit)
    txs = session.execute(stmt).scalars().all()
    return {
        "transactions": [
            {
                "id": t.id,
                "claim_id": t.claim_id,
                "operation": t.operation,
                "request_id": t.request_id,
                "http_status": t.http_status,
                "success": t.success,
                "attempt": t.attempt,
                "error": t.error,
                "duration_ms": t.duration_ms,
                "created_at": t.created_at.isoformat() if t.created_at else None,
                "request_xml": t.request_xml,
                "response_xml": t.response_xml,
            }
            for t in txs
        ]
    }
