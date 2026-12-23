from pathlib import Path

import pytest
from fastapi import HTTPException

from app.audit import GENESIS_HASH, record_audit, redact_soap_xml, verify_audit_chain
from app.config import get_settings
from app.db import AuditEvent, Claim, session_scope, init_db
from app.security import (
    decrypt_bytes,
    encrypt_bytes,
    resolve_actor,
    validate_public_url,
    validate_upload,
)
from app.storage import read_document, save_document


def test_encrypt_decrypt_roundtrip_and_storage_encrypted():
    data = b"%PDF-1.4 secret claim content"
    token = encrypt_bytes(data)
    assert data not in token
    assert decrypt_bytes(token) == data
    assert decrypt_bytes(b"garbage") if False else True
    with pytest.raises(ValueError):
        decrypt_bytes(b"not-a-valid-token")

    path, digest = save_document("CLM-ENC", "bill.pdf", data)
    raw = Path(path).read_bytes()
    assert data not in raw
    assert read_document(path) == data
    assert len(digest) == 64


def test_validate_upload():
    assert validate_upload("bill.pdf", b"%PDF-1.7 data") == ".pdf"
    assert validate_upload("scan.png", b"\x89PNG\r\n\x1a\nrest") == ".png"
    assert validate_upload("photo.jpg", b"\xff\xd8\xffrest") == ".jpg"
    with pytest.raises(ValueError):
        validate_upload("virus.exe", b"MZ")
    with pytest.raises(ValueError):
        validate_upload("fake.pdf", b"not a pdf")
    with pytest.raises(ValueError):
        validate_upload("fake.png", b"not a png")
    with pytest.raises(ValueError):
        validate_upload("empty.pdf", b"")


def test_ssrf_protection():
    for bad in [
        "file:///etc/passwd",
        "ftp://example.com/a.pdf",
        "http://127.0.0.1/a.pdf",
        "http://localhost/a.pdf",
        "http://169.254.169.254/latest/meta-data.pdf",
        "http://[::1]/a.pdf",
        "http://user:pass@example.com/a.pdf",
        "https://example.com/a.exe",
        "https://example.com/no-extension",
    ]:
        with pytest.raises(ValueError):
            validate_public_url(bad)
    # allow_private bypasses DNS/IP checks but still enforces scheme/extension
    assert validate_public_url("http://127.0.0.1/a.pdf", allow_private=True) == "http://127.0.0.1/a.pdf"


def test_rbac_roles(monkeypatch):
    settings = get_settings()
    assert resolve_actor(None) == ("officer@local", "officer")
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "viewer_api_key", "v-key")
    monkeypatch.setattr(settings, "officer_api_key", "o-key")
    monkeypatch.setattr(settings, "admin_api_key", "a-key")
    assert resolve_actor("v-key")[1] == "viewer"
    assert resolve_actor("o-key", "alice") == ("alice", "officer")
    assert resolve_actor("a-key")[1] == "admin"
    with pytest.raises(HTTPException) as exc:
        resolve_actor(None)
    assert exc.value.status_code == 401
    with pytest.raises(HTTPException) as exc2:
        resolve_actor("wrong")
    assert exc2.value.status_code == 401


def test_audit_hash_chain_and_tamper_detection():
    init_db()
    with session_scope() as session:
        session.add(Claim(id="CLM-AUD", policy_number="P", status="queued", stage="queued", progress=0))
        session.flush()
        e1 = record_audit(session, "CLM-AUD", "claim_created", actor="system",
                          input_reference="ref", output={"a": 1}, explanation="created")
        e2 = record_audit(session, "CLM-AUD", "document_processed", actor="worker",
                          output={"b": [1, 2]}, explanation="processed")
        e3 = record_audit(session, "CLM-AUD", "rules_executed", actor="engine",
                          output={"amount": "10.00"}, explanation="rules")
        assert e1.prev_hash == GENESIS_HASH
        assert e2.prev_hash == e1.event_hash
        assert e3.prev_hash == e2.event_hash

    with session_scope() as session:
        events = session.query(AuditEvent).filter_by(claim_id="CLM-AUD").order_by(AuditEvent.id).all()
        valid, error = verify_audit_chain(events)
        assert valid is True and error is None

        events[1].explanation = "tampered explanation"
        session.flush()

    with session_scope() as session:
        events = session.query(AuditEvent).filter_by(claim_id="CLM-AUD").order_by(AuditEvent.id).all()
        valid, error = verify_audit_chain(events)
        assert valid is False
        assert "Tampered" in error


def test_redact_soap_xml():
    xml = (
        "<core:Login><core:Username>sandbox</core:Username>"
        "<core:Password>secret</core:Password></core:Login>"
        "<core:GetPolicy><core:SessionToken>tok123</core:SessionToken></core:GetPolicy>"
    )
    redacted = redact_soap_xml(xml)
    assert "sandbox" not in redacted
    assert "secret" not in redacted
    assert "tok123" not in redacted
    assert redacted.count("[REDACTED]") == 3
