"""Claim processing pipeline and database-backed asynchronous job queue."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .audit import record_audit
from .config import get_settings
from .db import (
    Claim,
    Document,
    DocumentPage,
    Job,
    SoapTransaction,
    session_scope,
    utcnow,
)
from .extraction import aggregate_extraction, parse_date, parse_amount
from .fraud import detect_fraud
from .ingest import process_document
from .policy.index import get_policy_index
from .rules.engine import adjudicate, money
from .rules.loader import PolicyRuleSet, resolve_plan
from .providers.llm import build_provider
from .schemas import (
    AdjudicationResult,
    ClaimExtraction,
    DecisionExplanation,
    EvalFields,
    EvalResult,
    FraudReport,
    PageResult,
)
from .security import (
    download_remote_file,
    sha256_bytes,
    validate_upload,
)
from .soap_adapter import CorePolicy, SoapAdapter, SoapError
from .storage import read_document, save_document

log = logging.getLogger(__name__)


@dataclass
class PendingDocument:
    filename: str
    content_type: str = "application/octet-stream"
    content: bytes | None = None
    source_url: str | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _to_number(value: Decimal | float | int | None) -> float | int | None:
    if value is None:
        return None
    d = Decimal(str(value))
    if d == d.to_integral_value():
        return int(d)
    return float(d.quantize(Decimal("0.01")))


def _jsonable(obj: Any) -> Any:
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    return obj


def eval_fields(extraction: ClaimExtraction) -> EvalFields:
    flat = extraction.flat_fields()

    def v(name: str):
        f = flat.get(name)
        return f.value if f and f.value is not None else None

    admission = parse_date(v("admission_date")) if v("admission_date") else None
    discharge = parse_date(v("discharge_date")) if v("discharge_date") else None
    total = parse_amount(v("total_billed")) if v("total_billed") is not None else None
    return EvalFields(
        patient_name=str(v("patient_name")) if v("patient_name") is not None else None,
        admission_date=admission.isoformat() if admission else (str(v("admission_date")) if v("admission_date") else None),
        discharge_date=discharge.isoformat() if discharge else (str(v("discharge_date")) if v("discharge_date") else None),
        diagnosis=str(v("diagnosis")) if v("diagnosis") is not None else None,
        total_billed=_to_number(total),
    )


CANONICAL_FRAUD_FLAGS = {
    "DUPLICATE_DOCUMENT_IN_CLAIM": "duplicate_document",
    "DUPLICATE_PAGE": "duplicate_page",
    "DUPLICATE_BILL_CROSS_CLAIM": "duplicate_bill",
    "REPEATED_INVOICE_NUMBER": "duplicate_bill",
    "REPEATED_CLAIM_AMOUNT": "repeated_claim_amount",
    "IMPOSSIBLE_DATES": "impossible_dates",
    "UNPARSEABLE_DATE": "unparseable_date",
    "FUTURE_DATE": "future_date",
    "TOTAL_MISMATCH": "total_mismatch",
    "PATIENT_NAME_MISMATCH": "name_age_mismatch",
    "PATIENT_NAME_MISMATCH_POLICY": "name_age_mismatch",
    "AGE_MISMATCH": "name_age_mismatch",
    "AGE_MISMATCH_POLICY": "name_age_mismatch",
    "INCONSISTENT_HOSPITAL": "inconsistent_hospital",
    "LONG_HOSPITAL_STAY": "long_hospital_stay",
    "MISSING_CRITICAL_FIELDS": "missing_critical_fields",
}

QUERY_TRIGGER_FRAUD_CODES = {
    "DUPLICATE_BILL_CROSS_CLAIM",
    "REPEATED_INVOICE_NUMBER",
    "IMPOSSIBLE_DATES",
    "FUTURE_DATE",
    "TOTAL_MISMATCH",
    "PATIENT_NAME_MISMATCH",
    "PATIENT_NAME_MISMATCH_POLICY",
    "AGE_MISMATCH",
    "AGE_MISMATCH_POLICY",
    "INCONSISTENT_HOSPITAL",
}


def build_eval_result(decision: str, payable: Decimal | float | int | None,
                      extraction: ClaimExtraction, fraud: FraudReport) -> dict[str, Any]:
    fields = eval_fields(extraction).model_dump()
    flags: list[str] = []
    for flag in fraud.flags:
        canonical = CANONICAL_FRAUD_FLAGS.get(flag.code, flag.code.lower())
        if canonical not in flags:
            flags.append(canonical)
    return EvalResult(
        decision=decision if decision in ("approve", "partial", "reject", "query") else "query",
        payable_amount=_to_number(payable) or 0,
        fields=EvalFields(**fields),
        fraud_flags=flags,
    ).model_dump(mode="json")


def _claim_extraction_summary(claim: Claim) -> dict[str, Any] | None:
    if not claim.extraction_json:
        return None
    flat = {}
    for group in ("patient", "hospitalization", "financial"):
        for key, value in (claim.extraction_json.get(group) or {}).items():
            if key == "line_items":
                continue
            if isinstance(value, dict):
                flat[key] = value.get("value")
    return {
        "claim_id": claim.id,
        "invoice_number": flat.get("invoice_number"),
        "total_billed": flat.get("total_billed"),
        "hospital_name": flat.get("hospital_name"),
        "admission_date": flat.get("admission_date"),
        "patient_name": flat.get("patient_name"),
        "diagnosis": flat.get("diagnosis"),
    }


def _find_previous_document_matches(session: Session, claim_id: str, hashes: list[str]) -> list[dict[str, Any]]:
    hashes = [h for h in hashes if h]
    if not hashes:
        return []
    rows = session.execute(
        select(Document, Claim)
        .join(Claim, Document.claim_id == Claim.id)
        .where(Document.sha256.in_(hashes), Document.claim_id != claim_id)
        .order_by(Document.id.desc())
        .limit(50)
    ).all()
    matches = []
    seen = set()
    for doc, other_claim in rows:
        key = (doc.sha256, other_claim.id)
        if key in seen:
            continue
        seen.add(key)
        matches.append(
            {
                "sha256": doc.sha256,
                "filename": doc.filename,
                "other_claim_id": other_claim.id,
                "other_filename": doc.filename,
            }
        )
    return matches


def _find_previous_claims(session: Session, claim_id: str, limit: int = 300) -> list[dict[str, Any]]:
    claims = session.execute(
        select(Claim).where(Claim.id != claim_id, Claim.extraction_json.is_not(None))
        .order_by(Claim.created_at.desc()).limit(limit)
    ).scalars().all()
    out = []
    for c in claims:
        summary = _claim_extraction_summary(c)
        if summary:
            out.append(summary)
    return out


# ---------------------------------------------------------------------------
# Claim registration and queueing
# ---------------------------------------------------------------------------
def register_claim(
    session: Session,
    *,
    claim_id: str,
    policy_number: str,
    pending_documents: list[PendingDocument],
    source: str = "api",
    network: bool = True,
    claim_type: str = "standard",
    pre_existing_conditions: list[str] | None = None,
) -> tuple[Claim, bool]:
    """Create a claim with pending documents and enqueue it. Idempotent by claim_id."""
    existing = session.get(Claim, claim_id)
    if existing is not None:
        return existing, False

    claim = Claim(
        id=claim_id,
        policy_number=policy_number,
        source=source,
        network=network,
        status="queued",
        stage="queued",
        progress=0,
        claim_type=claim_type or "standard",
        pre_existing_json=pre_existing_conditions or None,
    )
    session.add(claim)
    session.flush()
    record_audit(
        session, claim_id, "claim_created", actor="system",
        input_reference=f"policy={policy_number};source={source}",
        output={"policy_number": policy_number, "source": source, "network": network, "claim_type": claim.claim_type},
        explanation="Claim record created and queued for asynchronous processing.",
    )

    seen_hashes: dict[str, int] = {}
    for pending in pending_documents:
        content = pending.content
        filename = Path(pending.filename or "document").name
        ctype = pending.content_type or "application/octet-stream"
        digest = ""
        storage_path = None
        size = 0
        status = "pending_download"
        duplicate_of = None
        scope = None
        encrypted = True
        error = None
        if content is not None:
            try:
                validate_upload(filename, content)
                storage_path, digest = save_document(claim_id, filename, content)
                size = len(content)
                status = "uploaded"
                if digest in seen_hashes:
                    duplicate_of = seen_hashes[digest]
                    scope = "claim"
                    status = "duplicate"
                else:
                    seen_hashes[digest] = 0
            except ValueError as exc:
                status = "failed"
                error = str(exc)
        doc = Document(
            claim_id=claim_id,
            filename=filename,
            content_type=ctype,
            sha256=digest,
            size_bytes=size,
            source_url=pending.source_url,
            storage_path=storage_path,
            encrypted=encrypted,
            status=status,
            duplicate_of_document_id=duplicate_of,
            duplicate_scope=scope,
            error=error,
        )
        session.add(doc)
        session.flush()
        if digest and digest in seen_hashes and seen_hashes[digest] == 0:
            seen_hashes[digest] = doc.id
        record_audit(
            session, claim_id, "document_uploaded", actor="system",
            input_reference=pending.source_url or filename,
            output={"document_id": doc.id, "filename": filename, "sha256": digest, "size_bytes": size,
                    "status": status, "error": error},
            explanation=(
                f"Document '{filename}' stored encrypted." if status == "uploaded"
                else f"Document '{filename}' rejected during validation." if status == "failed"
                else f"Document '{filename}' flagged as duplicate within this claim."
                if status == "duplicate" else f"Document '{filename}' registered for secure download."
            ),
        )

    session.add(
        Job(
            claim_id=claim_id,
            status="queued",
            attempts=0,
            max_attempts=get_settings().max_retries,
            progress=0,
            stage="queued",
        )
    )
    session.flush()
    return claim, True


# ---------------------------------------------------------------------------
# Worker job claiming
# ---------------------------------------------------------------------------
def enqueue_existing_claim(session: Session, claim: Claim, max_attempts: int | None = None) -> Job:
    existing_job = session.execute(
        select(Job).where(Job.claim_id == claim.id, Job.status.in_(["queued", "processing"]))
        .order_by(Job.id.desc()).limit(1)
    ).scalar_one_or_none()
    if existing_job:
        return existing_job
    job = Job(
        claim_id=claim.id, status="queued", attempts=0,
        max_attempts=max_attempts or get_settings().max_retries, progress=0, stage="queued",
    )
    session.add(job)
    claim.status = "queued"
    claim.error = None
    session.flush()
    return job


def claim_next_job(worker_id: str) -> tuple[int, str, int, int] | None:
    """Atomically claim the next runnable job. Returns (job_id, claim_id, attempts, max_attempts)."""
    settings = get_settings()
    now = utcnow()
    with session_scope() as session:
        # recover stale leases
        stale_before = now - timedelta(seconds=settings.job_lease_seconds)
        stale_jobs = session.execute(
            select(Job).where(Job.status == "processing", Job.locked_at.is_not(None), Job.locked_at < stale_before)
        ).scalars().all()
        for job in stale_jobs:
            if job.attempts >= job.max_attempts:
                job.status = "failed"
                job.error = "Worker lease expired and retries exhausted"
                claim = session.get(Claim, job.claim_id)
                if claim and claim.status == "processing":
                    claim.status = "failed"
                    claim.error = job.error
            else:
                job.status = "queued"
                job.stage = "retry_queued"
                job.locked_at = None
                job.run_after = now
        session.flush()

        candidates = session.execute(
            select(Job).where(Job.status == "queued", Job.run_after <= now).order_by(Job.id.asc()).limit(20)
        ).scalars().all()
        for candidate in candidates:
            result = session.execute(
                update(Job)
                .where(Job.id == candidate.id, Job.status == "queued")
                .values(status="processing", worker_id=worker_id, locked_at=now,
                        attempts=Job.attempts + 1, updated_at=now)
            )
            if result.rowcount == 1:
                session.flush()
                session.refresh(candidate)
                return candidate.id, candidate.claim_id, candidate.attempts, candidate.max_attempts
    return None


def run_claimed_job(job_id: int, claim_id: str, attempts: int, max_attempts: int, worker_id: str) -> None:
    try:
        process_claim(claim_id, worker_id=worker_id, job_id=job_id, attempt=attempts)
    except Exception as exc:  # noqa: BLE001
        log.exception("Claim processing failed for %s (attempt %s/%s)", claim_id, attempts, max_attempts)
        with session_scope() as session:
            job = session.get(Job, job_id)
            claim = session.get(Claim, claim_id)
            error_text = f"{type(exc).__name__}: {str(exc)[:800]}"
            if job:
                job.error = error_text
                if attempts < max_attempts:
                    backoff = min(2 ** (attempts - 1), 30)
                    job.status = "queued"
                    job.stage = "retry_scheduled"
                    job.run_after = utcnow() + timedelta(seconds=backoff)
                    job.locked_at = None
                else:
                    job.status = "failed"
                    job.stage = "failed"
            if claim:
                claim.status = "failed" if attempts >= max_attempts else "queued"
                claim.stage = "failed" if attempts >= max_attempts else "retry_scheduled"
                claim.error = error_text
                if attempts >= max_attempts:
                    claim.completed_at = utcnow()
                record_audit(
                    session, claim_id, "processing_failed", actor=worker_id,
                    output={"attempt": attempts, "max_attempts": max_attempts, "error": error_text,
                            "will_retry": attempts < max_attempts},
                    explanation=(
                        f"Processing attempt {attempts} failed: {error_text}. "
                        + ("Retry scheduled." if attempts < max_attempts else "Maximum retries exhausted.")
                    ),
                )


def recover_pending_jobs(limit: int = 50) -> int:
    """On startup, requeue claims left queued/processing without an active job."""
    with session_scope() as session:
        claims = session.execute(
            select(Claim).where(Claim.status.in_(["queued", "processing"])).limit(limit)
        ).scalars().all()
        count = 0
        for claim in claims:
            active = session.execute(
                select(Job).where(Job.claim_id == claim.id, Job.status.in_(["queued", "processing"])).limit(1)
            ).scalar_one_or_none()
            if not active:
                enqueue_existing_claim(session, claim)
                count += 1
        return count


# ---------------------------------------------------------------------------
# Core claim processing
# ---------------------------------------------------------------------------
def _fresh_adapter() -> SoapAdapter:
    return SoapAdapter()


def process_claim(claim_id: str, *, worker_id: str = "worker", job_id: int | None = None, attempt: int = 1) -> dict[str, Any]:
    settings = get_settings()
    started = time.time()

    # ---- Stage: start ------------------------------------------------
    with session_scope() as session:
        claim = session.get(Claim, claim_id)
        if claim is None:
            raise ValueError(f"Claim {claim_id} not found")
        if claim.status == "ready" and not claim.error:
            return claim.result_json or {}
        claim.status = "processing"
        claim.stage = "documents"
        claim.progress = 5
        claim.error = None
        claim.started_at = claim.started_at or utcnow()
        policy_number = claim.policy_number
        network = bool(claim.network)
        claim_type = claim.claim_type
        if job_id:
            job = session.get(Job, job_id)
            if job:
                job.status = "processing"
                job.stage = "documents"
                job.progress = 5
        session.execute(DocumentPage.__table__.delete().where(DocumentPage.claim_id == claim_id))
        # Reset stored documents so a requeue/re-run actually reprocesses them
        # instead of skipping already-"processed" rows and losing all pages.
        for doc in session.execute(
            select(Document).where(Document.claim_id == claim_id)
        ).scalars().all():
            if doc.storage_path and doc.status != "pending_download":
                doc.status = "uploaded"
                doc.error = None
                doc.duplicate_of_document_id = None
                doc.duplicate_scope = None
                doc.page_count = 0
        record_audit(
            session, claim_id, "processing_started", actor=worker_id,
            output={"attempt": attempt, "job_id": job_id},
            explanation="Asynchronous claim processing started.",
        )

    # ---- Stage: documents download + ingestion ----------------------
    adapter = _fresh_adapter()
    with session_scope() as session:
        claim = session.get(Claim, claim_id)
        documents = session.execute(select(Document).where(Document.claim_id == claim_id).order_by(Document.id.asc())).scalars().all()
        doc_audit: list[dict[str, Any]] = []
        # Download pending URL documents
        for doc in documents:
            if doc.storage_path and doc.status not in ("pending_download",):
                continue
            if not doc.source_url:
                if doc.status not in ("duplicate", "failed"):
                    doc.status = "failed"
                    doc.error = "No file content or source URL available"
                continue
            if not network:
                doc.status = "failed"
                doc.error = "Remote download disabled because network=false"
                continue
            try:
                content, url_filename, ctype = download_remote_file(doc.source_url, allow_private=False)
                filename = Path(url_filename).name or doc.filename
                validate_upload(filename, content)
                storage_path, digest = save_document(claim_id, filename, content)
                doc.filename = filename
                doc.content_type = doc.content_type if doc.content_type != "application/octet-stream" else ctype
                doc.size_bytes = len(content)
                doc.sha256 = digest
                doc.storage_path = storage_path
                doc.status = "uploaded"
                doc.error = None
            except ValueError as exc:
                doc.status = "failed"
                doc.error = str(exc)[:500]
        # Within-claim duplicate detection after downloads
        claimed_hashes: dict[str, int] = {}
        for doc in documents:
            if doc.status in ("failed", "duplicate"):
                continue
            if doc.sha256:
                if doc.sha256 in claimed_hashes and claimed_hashes[doc.sha256] != doc.id:
                    doc.status = "duplicate"
                    doc.duplicate_of_document_id = claimed_hashes[doc.sha256]
                    doc.duplicate_scope = "claim"
                    doc.error = None
                else:
                    claimed_hashes[doc.sha256] = doc.id
        session.flush()

        # Process unique documents
        processable = [d for d in documents if d.status == "uploaded"]
        pages: list[PageResult] = []
        for index, doc in enumerate(processable):
            doc.status = "processing"
            session.flush()
            doc_pages = process_document(claim_id, doc)
            if doc_pages:
                doc.status = "processed"
                doc.page_count = len(doc_pages)
                for page in doc_pages:
                    page_hash = None
                    if len((page.text or "").strip()) >= 20:
                        import hashlib
                        import re
                        page_hash = hashlib.sha256(re.sub(r"\s+", " ", page.text).strip().lower().encode()).hexdigest()
                    session.add(
                        DocumentPage(
                            document_id=doc.id,
                            claim_id=claim_id,
                            page_number=page.page_number,
                            width=page.width,
                            height=page.height,
                            text=page.text,
                            text_source=page.text_source,
                            page_hash=page_hash,
                            image_path=page.image_path,
                            classification=str(page.classification.document_type),
                            classification_confidence=page.classification.confidence,
                            page_json=page.model_dump(mode="json"),
                        )
                    )
                pages.extend(doc_pages)
            else:
                if doc.status != "failed":
                    doc.status = "failed"
                    doc.error = doc.error or "No readable pages were extracted"
            doc_audit.append(
                {
                    "document_id": doc.id,
                    "filename": doc.filename,
                    "status": doc.status,
                    "page_count": doc.page_count,
                    "error": doc.error,
                    "pages": [
                        {
                            "page": p.page_number,
                            "classification": str(p.classification.document_type),
                            "confidence": p.classification.confidence,
                            "text_source": p.text_source,
                            "fields_found": sorted(p.fields.keys()),
                            "line_items_found": len(p.line_items),
                            "warnings": p.warnings,
                        }
                        for p in doc_pages
                    ],
                }
            )
            session.flush()
            claim.progress = 10 + int(40 * (index + 1) / max(1, len(processable)))
            claim.stage = "documents"
            if job_id:
                job = session.get(Job, job_id)
                if job:
                    job.progress = claim.progress
                    job.stage = "documents"
            record_audit(
                session, claim_id, "document_processed", actor=worker_id,
                input_reference=f"document_id={doc.id};filename={doc.filename};sha256={doc.sha256}",
                output=doc_audit[-1],
                explanation=(
                    f"Document '{doc.filename}' processed into {doc.page_count} page(s)"
                    + (f" with error: {doc.error}" if doc.error else "")
                    + "."
                ),
            )

        # Build aggregate extraction from persisted page results (works across retries)
        all_pages: list[PageResult] = []
        for page_row in session.execute(
            select(DocumentPage).where(DocumentPage.claim_id == claim_id).order_by(DocumentPage.document_id, DocumentPage.page_number)
        ).scalars().all():
            if page_row.page_json:
                all_pages.append(PageResult.model_validate(page_row.page_json))
        extraction = aggregate_extraction(all_pages)
        for doc in documents:
            if doc.status == "failed" and doc.error:
                extraction.warnings.append(f"Document '{doc.filename}' could not be processed: {doc.error}")
            elif doc.status == "duplicate":
                extraction.warnings.append(f"Document '{doc.filename}' was skipped as a duplicate within this claim")
        extraction.warnings = list(dict.fromkeys(extraction.warnings))

        claim.extraction_json = extraction.model_dump(mode="json")
        claim.patient_name = extraction.patient.patient_name.value
        total_val = extraction.financial.total_billed.value
        total_dec = parse_amount(total_val) if total_val is not None else None
        claim.total_billed = float(total_dec) if total_dec is not None else None
        claim.progress = 55
        claim.stage = "extraction_complete"
        record_audit(
            session, claim_id, "extraction_completed", actor=worker_id,
            input_reference=f"{len(all_pages)} page(s) from {len(documents)} document(s)",
            output={
                "fields": {
                    name: {
                        "value": f.value,
                        "confidence": f.confidence,
                        "source_document": f.source_document,
                        "source_page": f.source_page,
                        "method": f.method,
                    }
                    for name, f in extraction.flat_fields().items() if f.value is not None
                },
                "missing_fields": [n for n in ("patient_name", "admission_date", "discharge_date", "diagnosis", "total_billed")
                                   if extraction.flat_fields()[n].value is None],
                "line_item_count": len(extraction.financial.line_items),
                "field_conflicts": len(extraction.field_conflicts),
                "warnings": extraction.warnings,
            },
            explanation="Structured extraction completed across all readable pages with provenance.",
        )

    # ---- Stage: policy lookup ---------------------------------------
    policy_info: CorePolicy | None = None
    policy_lookup_error: str | None = None
    with session_scope() as session:
        claim = session.get(Claim, claim_id)
        claim.stage = "policy_lookup"
        claim.progress = 60
        if job_id:
            job = session.get(Job, job_id)
            if job:
                job.stage = "policy_lookup"
                job.progress = 60

    if settings.core_lookup_enabled and policy_number:
        try:
            policy_info = adapter.get_policy(policy_number, claim_id=claim_id)
            with session_scope() as session:
                record_audit(
                    session, claim_id, "soap_get_policy", actor="soap_adapter",
                    input_reference=f"policy_number={policy_number}",
                    output={"plan": policy_info.plan, "member_name": policy_info.member_name,
                            "age": policy_info.age, "gender": policy_info.gender,
                            "sum_insured": str(policy_info.sum_insured) if policy_info.sum_insured is not None else None,
                            "first_policy_start_date": policy_info.first_policy_start_date.isoformat()
                            if policy_info.first_policy_start_date else None},
                    explanation="Policy retrieved from legacy core system via SOAP GetPolicy.",
                )
        except SoapError as exc:
            policy_lookup_error = f"{exc.code}: {exc.faultstring or exc}"
            with session_scope() as session:
                record_audit(
                    session, claim_id, "soap_get_policy_failed", actor="soap_adapter",
                    input_reference=f"policy_number={policy_number}",
                    output={"error_code": exc.code, "fault": exc.faultstring},
                    explanation=f"SOAP GetPolicy failed: {exc.code} - {exc.faultstring}",
                )

    # ---- Stage: adjudication + fraud --------------------------------
    provider = build_provider(settings)
    with session_scope() as session:
        claim = session.get(Claim, claim_id)
        extraction = ClaimExtraction.model_validate(claim.extraction_json)
        admission_raw = extraction.hospitalization.admission_date.value
        admission_date = parse_date(str(admission_raw)) if admission_raw else None
        effective_on = admission_date or date.today()

        plan_text = policy_info.plan if policy_info else policy_number
        rule_set: PolicyRuleSet | None = resolve_plan(plan_text, policy_number, effective_on=effective_on)
        extra_missing: list[str] = []
        warnings_extra: list[str] = []
        if policy_info is None:
            if settings.core_lookup_enabled:
                extra_missing.append(
                    f"Policy {policy_number} could not be retrieved from the core system"
                    + (f" ({policy_lookup_error})" if policy_lookup_error else "")
                )
            if rule_set is not None:
                warnings_extra.append(
                    f"Core policy unavailable; plan '{rule_set.plan_name}' inferred from policy number '{policy_number}'"
                )
        if policy_info is not None and rule_set is None:
            extra_missing.append(
                f"No rule configuration matches core plan '{policy_info.plan}'; policy adjudication could not be performed"
            )
        if rule_set is None and policy_info is None:
            extra_missing.append("No matching policy plan rule set was found")

        policy_start = policy_info.first_policy_start_date if policy_info else None
        sum_insured = policy_info.sum_insured if policy_info else None
        member_name = policy_info.member_name if policy_info else None
        member_age = policy_info.age if policy_info else None
        pre_existing = list(claim.pre_existing_json or [])

        # ---- Fraud detection ----
        docs = session.execute(select(Document).where(Document.claim_id == claim_id).order_by(Document.id.asc())).scalars().all()
        current_documents = [
            {"document_id": d.id, "filename": d.filename, "sha256": d.sha256, "status": d.status}
            for d in docs if d.sha256 and d.status != "failed"
        ]
        hashes = [d["sha256"] for d in current_documents]
        previous_matches = _find_previous_document_matches(session, claim_id, hashes)
        previous_claims = _find_previous_claims(session, claim_id)
        fraud = detect_fraud(
            claim_id=claim_id,
            extraction=extraction,
            current_documents=current_documents,
            previous_document_matches=previous_matches,
            previous_claims=previous_claims,
            member_name=member_name,
            member_age=member_age,
        )

        if rule_set is None:
            adjudication: AdjudicationResult | None = None
            final_decision = "query"
            final_payable: Decimal | None = Decimal("0.00")
            explanation_text = (
                "Claim requires officer review: no applicable policy rule set could be resolved"
                + (f" for plan '{policy_info.plan}'" if policy_info else f" for policy '{policy_number}'")
                + ". " + "; ".join(extra_missing)
            )
            reasoning_json = {
                "source": "none",
                "plan_matched": policy_info.plan if policy_info else None,
                "applicable_clauses": [],
                "excluded_conditions": [],
                "waiting_period_notes": [],
                "coverage_conditions": [],
                "missing_information": extra_missing,
                "explanation": explanation_text,
                "llm_used": False,
            }
            explanation = DecisionExplanation(
                summary=explanation_text,
                decision_reasons=extra_missing,
                deduction_reasons=[],
                fraud_reasons=[f"{f.title}: {f.explanation}" for f in fraud.flags],
                missing_information=extra_missing,
                next_steps=["Verify the policy number and plan mapping, then reprocess the claim."],
            )
            adjudication_payload = None
            fraud_risk = fraud.risk_level
            # Add missing-critical-fields flags already in fraud
        else:
            adjudication = adjudicate(
                policy=rule_set,
                extraction=extraction,
                policy_number=policy_number,
                sum_insured=sum_insured,
                policy_start_date=policy_start,
                member_name=member_name,
                member_age=member_age,
                claim_type=claim_type,
                pre_existing_conditions=pre_existing,
                provider=provider,
                index=get_policy_index(),
                extra_missing_information=extra_missing,
            )
            adjudication.warnings = list(dict.fromkeys(adjudication.warnings + warnings_extra))
            final_decision = adjudication.decision
            final_payable = adjudication.payable_amount
            fraud_risk = fraud.risk_level
            override_reasons: list[str] = []
            query_flags = [f for f in fraud.flags if f.code in QUERY_TRIGGER_FRAUD_CODES]
            if query_flags and final_decision in ("approve", "partial", "reject"):
                final_decision = "query"
                override_reasons.append(
                    "Fraud or inconsistency signals detected ("
                    + ", ".join(sorted({CANONICAL_FRAUD_FLAGS.get(f.code, f.code.lower()) for f in query_flags}))
                    + "); automatic payment withheld for officer verification "
                    "(claims are never rejected solely on fraud signals)."
                )
            if query_flags and final_decision == "query" and not override_reasons:
                override_reasons.append(
                    "Fraud or inconsistency signals ("
                    + ", ".join(sorted({CANONICAL_FRAUD_FLAGS.get(f.code, f.code.lower()) for f in query_flags}))
                    + ") require officer verification before payment."
                )
            explanation = DecisionExplanation(
                summary=" ".join(
                    [adjudication.explanation]
                    + override_reasons
                    + ([f"Fraud risk: {fraud.summary}"] if fraud.flags else [])
                ),
                decision_reasons=[
                    f"{s.step}: {s.explanation}" for s in adjudication.deduction_steps if s.deduction > 0
                ] + override_reasons,
                deduction_reasons=[
                    {
                        "step": s.step,
                        "rule": s.rule,
                        "base_amount": str(s.base_amount),
                        "deduction": str(s.deduction),
                        "resulting_amount": str(s.resulting_amount),
                        "clause": s.clause,
                        "explanation": s.explanation,
                    }
                    for s in adjudication.deduction_steps
                ],
                fraud_reasons=[f"{f.title} ({f.severity}): {f.explanation}" for f in fraud.flags],
                missing_information=adjudication.missing_information,
                next_steps=(
                    ["Review missing information and request additional documents."]
                    if adjudication.missing_information else
                    ["Review fraud alerts before approving."] if fraud.risk_level == "high" else
                    ["Officer may accept or override the recommendation and submit to the core system."]
                ),
            )
            reasoning_json = adjudication.policy_reasoning.model_dump(mode="json")
            adjudication_payload = adjudication.model_dump(mode="json")
            audit_clause_list = [s.clause for s in adjudication.deduction_steps if s.clause]
            if adjudication.policy_reasoning.applicable_clauses:
                audit_clause_list = [c.clause for c in adjudication.policy_reasoning.applicable_clauses]

        # ---- Persist results ----
        result_json = build_eval_result(final_decision, final_payable, extraction, fraud)
        claim.adjudication_json = adjudication_payload
        claim.fraud_json = fraud.model_dump(mode="json")
        claim.reasoning_json = reasoning_json
        claim.explanation_json = explanation.model_dump(mode="json")
        claim.result_json = result_json
        claim.recommended_decision = final_decision
        claim.recommended_payable = float(final_payable) if final_payable is not None else 0.0
        claim.fraud_risk = fraud.risk_level
        claim.status = "ready"
        claim.stage = "completed"
        claim.progress = 100
        claim.final_status = "pending_review"
        claim.error = None
        claim.completed_at = utcnow()
        claim.processing_seconds = round(time.time() - started, 3)
        claim.plan_code = rule_set.policy_code if rule_set else None
        claim.plan_name = rule_set.plan_name if rule_set else (policy_info.plan if policy_info else None)
        claim.policy_snapshot = {
            "policy_number": policy_number,
            "core_policy": policy_info.raw if policy_info else None,
            "core_lookup_error": policy_lookup_error,
            "plan_code": rule_set.policy_code if rule_set else None,
            "plan_name": rule_set.plan_name if rule_set else None,
            "rules_version": rule_set.version if rule_set else None,
            "rules_file": rule_set.source_file if rule_set else None,
            "effective_from": rule_set.effective_from.isoformat() if rule_set else None,
            "claim_type": claim_type,
        }
        if job_id:
            job = session.get(Job, job_id)
            if job:
                job.status = "done"
                job.stage = "completed"
                job.progress = 100
                job.error = None

        record_audit(
            session, claim_id, "policy_reasoning", actor="policy_reasoner",
            input_reference=f"policy={policy_number};plan={claim.plan_name};clauses={audit_clause_list if rule_set else []}",
            output=reasoning_json,
            explanation=(
                f"Policy reasoning completed for plan {claim.plan_name} using source '{reasoning_json.get('source')}' "
                f"with {len(reasoning_json.get('applicable_clauses') or [])} verified clause citation(s)."
            ),
        )
        record_audit(
            session, claim_id, "rules_executed", actor="rules_engine",
            input_reference=(
                f"plan={claim.plan_code};rules_version={rule_set.version};claim_type={claim_type}" if rule_set else "no_rule_set"
            ),
            output=(
                {
                    "total_billed": str(adjudication.total_billed),
                    "eligible_amount": str(adjudication.eligible_amount),
                    "non_payable_deduction": str(adjudication.non_payable_deduction),
                    "room_rent_deduction": str(adjudication.room_rent_deduction),
                    "sub_limit_deduction": str(adjudication.sub_limit_deduction),
                    "copay_deduction": str(adjudication.copay_deduction),
                    "sum_insured_deduction": str(adjudication.sum_insured_deduction),
                    "total_deductions": str(adjudication.total_deductions),
                    "payable_amount": str(adjudication.payable_amount),
                    "decision_breakdown": adjudication.decision_breakdown,
                    "steps": [s.model_dump(mode="json") for s in adjudication.deduction_steps],
                }
                if adjudication else {"error": "policy rule set not resolved"}
            ),
            explanation=(
                f"Deterministic rules engine computed payable amount {adjudication.payable_amount} "
                f"({adjudication.decision_breakdown})." if adjudication else "Rules engine skipped: no policy plan resolved."
            ),
        )
        record_audit(
            session, claim_id, "fraud_detected", actor="fraud_engine",
            input_reference=f"documents={len(current_documents)};previous_claims_checked={len(previous_claims)}",
            output=fraud.model_dump(mode="json"),
            explanation=fraud.summary,
        )
        record_audit(
            session, claim_id, "recommendation_generated", actor="pipeline",
            input_reference=f"decision={final_decision};payable={final_payable}",
            output={
                "decision": final_decision,
                "payable_amount": str(final_payable) if final_payable is not None else None,
                "fraud_risk": fraud.risk_level,
                "explanation": explanation.summary,
                "missing_information": explanation.missing_information,
            },
            explanation=explanation.summary,
        )
        record_audit(
            session, claim_id, "final_status", actor="pipeline",
            input_reference="status=ready",
            output={"status": "ready", "recommended_decision": final_decision, "recommended_payable": str(final_payable)},
            explanation="Claim processing completed and queued for officer review.",
        )
        return result_json
