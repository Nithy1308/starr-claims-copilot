"""Append-only, hash-chained audit trail."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import AuditEvent, utcnow

GENESIS_HASH = "0" * 64


def _timestamp_str(value: datetime) -> str:
    """Canonical naive-UTC timestamp string (SQLite drops tzinfo on round-trip)."""
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.isoformat()


def _json_default(value: Any):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return str(value)


def _canonical(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=_json_default)


def compute_event_hash(prev_hash: str, claim_id: str, event_type: str, timestamp: str, actor: str,
                       input_reference: str | None, output_json: Any, explanation: str) -> str:
    payload = {
        "prev_hash": prev_hash,
        "claim_id": claim_id,
        "event_type": event_type,
        "timestamp": timestamp,
        "actor": actor,
        "input_reference": input_reference,
        "output_json": output_json,
        "explanation": explanation,
    }
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def record_audit(
    session: Session,
    claim_id: str,
    event_type: str,
    *,
    actor: str = "system",
    input_reference: str | None = None,
    output: Any = None,
    explanation: str = "",
) -> AuditEvent:
    """Append an audit event. Caller commits the session."""
    last = session.execute(
        select(AuditEvent).where(AuditEvent.claim_id == claim_id).order_by(AuditEvent.id.desc()).limit(1)
    ).scalar_one_or_none()
    prev_hash = last.event_hash if last else GENESIS_HASH
    now = utcnow()
    if hasattr(output, "model_dump"):
        output = output.model_dump(mode="json")
    event = AuditEvent(
        claim_id=claim_id,
        event_type=event_type,
        timestamp=now,
        actor=actor,
        input_reference=input_reference,
        output_json=output,
        explanation=explanation,
        prev_hash=prev_hash,
    )
    event.event_hash = compute_event_hash(
        prev_hash,
        claim_id,
        event_type,
        _timestamp_str(now),
        actor,
        input_reference,
        output,
        explanation,
    )
    session.add(event)
    session.flush()
    return event


def verify_audit_chain(events: list[AuditEvent]) -> tuple[bool, str | None]:
    prev = GENESIS_HASH
    for event in sorted(events, key=lambda e: e.id):
        if event.prev_hash != prev:
            return False, f"Broken chain at audit event {event.id}"
        expected = compute_event_hash(
            event.prev_hash,
            event.claim_id,
            event.event_type,
            _timestamp_str(event.timestamp),
            event.actor,
            event.input_reference,
            event.output_json,
            event.explanation,
        )
        if expected != event.event_hash:
            return False, f"Tampered event {event.id}"
        prev = event.event_hash
    return True, None


_SECRET_XML_RE = re.compile(
    r"(<(?:[A-Za-z0-9_]+:)?(?:Password|SessionToken|Username)>)(.*?)(</(?:[A-Za-z0-9_]+:)?(?:Password|SessionToken|Username)>)",
    re.DOTALL | re.IGNORECASE,
)


def redact_soap_xml(xml: str) -> str:
    """Remove credentials and session tokens before persisting SOAP XML."""
    return _SECRET_XML_RE.sub(lambda m: m.group(1) + "[REDACTED]" + m.group(3), xml or "")
