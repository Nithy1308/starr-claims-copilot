import time

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import session_scope, Claim
from app.main import app
from app.soap_adapter import DecisionAck, ClaimStatusInfo
from app.worker import start_worker_thread
from tests.helpers import make_pdf_bytes

BILL_LINES = [
    "City Care Hospital",
    "FINAL BILL / INVOICE",
    "Bill No: INV-2026-001   Bill Date: 01/02/2026",
    "Patient: Priya Sharma   Age / Sex: 45 / Female",
    "Policy No: POL-SMART-001",
    "Admitted: 20/01/2026   Discharged: 23/01/2026",
    "Room: Single room @ Rs 6,000/day x 3",
    "Room rent 18,000.00",
    "Doctor visit charges 5,000.00",
    "Pharmacy 4,000.00",
    "Diagnostics 3,000.00",
    "OT charges 25,000.00",
    "Admission kit 1,000.00",
    "TOTAL 56,000.00",
]
DISCHARGE_LINES = [
    "City Care Hospital",
    "DISCHARGE SUMMARY",
    "Name: Priya Sharma   Age: 45 years   Sex: F",
    "Date of admission: 20/01/2026",
    "Date of discharge: 23/01/2026",
    "Diagnosis: Acute Appendicitis",
    "Hospital Name: City Care Hospital",
]


@pytest.fixture()
def worker():
    init_thread, stop = start_worker_thread()
    try:
        yield
    finally:
        stop.set()
        init_thread.join(timeout=5)


@pytest.fixture()
def client():
    with TestClient(app) as c:
        yield c


def poll_eval(client, claim_id, timeout=15):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        r = client.get(f"/api/eval/claims/{claim_id}/status")
        assert r.status_code in (200, 202)
        last = r.json()
        if last["status"] in ("ready", "failed"):
            return last
        time.sleep(0.1)
    raise AssertionError(f"Eval claim did not finish: {last}")


def poll_claim(client, claim_id, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/api/claims/{claim_id}/status")
        assert r.status_code in (200, 202)
        data = r.json()
        if data["status"] in ("ready", "failed"):
            return data
        time.sleep(0.1)
    raise AssertionError("Claim did not finish")


def fake_download(url, **kwargs):
    if "discharge" in url:
        return make_pdf_bytes(DISCHARGE_LINES), "discharge.pdf", "application/pdf"
    return make_pdf_bytes(BILL_LINES), "bill.pdf", "application/pdf"


def test_health_and_frontend(client):
    r = client.get("/healthz")
    assert r.status_code in (200, 202)
    assert r.json()["status"] == "ok"
    assert r.json()["eval_hook_enabled"] is True
    r = client.get("/")
    assert r.status_code in (200, 202)
    assert "Starr" in r.text


def test_eval_contract_end_to_end(client, worker, monkeypatch):
    monkeypatch.setattr("app.pipeline.download_remote_file", fake_download)
    payload = {
        "claim_id": "EVAL-001",
        "policy_number": "POL-SMART-001",
        "files": ["https://example.com/bill.pdf", "https://example.com/discharge.pdf"],
        "network": True,
    }
    r = client.post("/api/eval/claims", json=payload)
    assert r.status_code == 200, r.text
    assert r.json() == {"status_url": "/api/eval/claims/EVAL-001/status"}

    result = poll_eval(client, "EVAL-001")
    assert result["status"] == "ready"
    body = result["result"]
    assert set(body.keys()) == {"decision", "payable_amount", "fields", "fraud_flags"}
    assert body["decision"] in ("approve", "partial", "reject", "query")
    assert body["fields"] == {
        "patient_name": "Priya Sharma",
        "admission_date": "2026-01-20",
        "discharge_date": "2026-01-23",
        "diagnosis": "Acute Appendicitis",
        "total_billed": 56000,
    }
    assert body["fraud_flags"] == []
    assert body["payable_amount"] == 47000.0


def test_eval_validation_and_disabled_hook(client, monkeypatch):
    r = client.post("/api/eval/claims", json={
        "claim_id": "EVAL-BAD", "policy_number": "P", "files": ["file:///etc/passwd"], "network": True})
    assert r.status_code == 422
    r = client.post("/api/eval/claims", json={
        "claim_id": "EVAL-BAD2", "policy_number": "P", "files": ["https://example.com/a.exe"], "network": True})
    assert r.status_code == 422
    assert client.get("/api/eval/claims/DOES-NOT-EXIST/status").status_code == 404
    monkeypatch.setattr(get_settings(), "eval_hook_enabled", False)
    r = client.post("/api/eval/claims", json={
        "claim_id": "EVAL-OFF", "policy_number": "P", "files": ["https://example.com/a.pdf"], "network": True})
    assert r.status_code == 404


def test_upload_processing_officer_actions_and_audit(client, worker, monkeypatch):
    files = [
        ("files", ("bill.pdf", make_pdf_bytes(BILL_LINES), "application/pdf")),
        ("files", ("discharge.pdf", make_pdf_bytes(DISCHARGE_LINES), "application/pdf")),
    ]
    r = client.post("/api/claims", data={"claim_id": "CLM-001", "policy_number": "POL-SMART-001"}, files=files)
    assert r.status_code == 202, r.text
    assert r.json()["claim_id"] == "CLM-001"
    status = poll_claim(client, "CLM-001")
    assert status["status"] == "ready"
    assert status["result"]["decision"] == "query"  # core lookup disabled => policy start unavailable
    assert status["result"]["payable_amount"] == 47000.0

    detail = client.get("/api/claims/CLM-001").json()
    assert detail["patient_name"] == "Priya Sharma"
    assert detail["recommended_decision"] == "query"
    assert detail["fraud"]["risk_level"] == "low"
    assert detail["adjudication"]["decision_breakdown"] == "partial"
    assert len(detail["documents"]) == 2
    assert all(d["status"] == "processed" for d in detail["documents"])
    doc_id = detail["documents"][0]["id"]
    file_resp = client.get(f"/api/claims/CLM-001/documents/{doc_id}/file")
    assert file_resp.status_code == 200
    assert file_resp.content.startswith(b"%PDF")

    # Officer action requires reason
    r = client.post("/api/claims/CLM-001/actions", json={"action": "override", "decision": "partial", "payable_amount": 45000})
    assert r.status_code == 422
    r = client.post("/api/claims/CLM-001/actions", json={
        "action": "override", "decision": "partial", "payable_amount": 45000, "reason": "Verified bill and policy start date"})
    assert r.status_code == 200, r.text
    assert r.json()["decision"] == "partial"
    assert r.json()["payable_amount"] == 45000.0

    # Chat is grounded in claim data
    r = client.post("/api/claims/CLM-001/chat", json={"question": "Why was the payable amount reduced?"})
    assert r.status_code in (200, 202)
    chat = r.json()
    assert chat["grounded"] is True
    assert "47,000" in chat["answer"] or "47000" in chat["answer"] or "Room" in chat["answer"]
    assert chat["sources"]

    # Audit chain remains valid after officer actions/chat
    audit = client.get("/api/claims/CLM-001/audit").json()
    assert audit["chain_valid"] is True
    assert audit["event_count"] >= 10
    event_types = [e["event_type"] for e in audit["events"]]
    assert "claim_created" in event_types
    assert "extraction_completed" in event_types
    assert "rules_executed" in event_types
    assert "fraud_detected" in event_types
    assert "officer_action" in event_types
    assert "officer_chat" in event_types

    # Analytics endpoint
    analytics = client.get("/api/analytics").json()
    assert analytics["dashboard"]["total_claims"] == 1
    assert analytics["dashboard"]["partially_approved_claims"] == 1


def test_soap_submission_idempotency_and_reconciliation(client, worker, monkeypatch):
    class FakeAdapter:
        def __init__(self):
            self.calls = []

        def submit_claim_decision(self, **kwargs):
            self.calls.append(("submit", kwargs))
            return DecisionAck(reference_number="REF-777", status="ACCEPTED")

        def get_claim_status(self, claim_id):
            return ClaimStatusInfo(status="ACCEPTED", reference_number="REF-777", payable_amount=45000)

        def get_policy(self, policy_number, claim_id=None):
            return None

    fake = FakeAdapter()
    monkeypatch.setattr("app.workbench.SoapAdapter", lambda *a, **k: fake)
    monkeypatch.setattr("app.pipeline._fresh_adapter", lambda: fake)

    files = [
        ("files", ("bill.pdf", make_pdf_bytes(BILL_LINES), "application/pdf")),
        ("files", ("discharge.pdf", make_pdf_bytes(DISCHARGE_LINES), "application/pdf")),
    ]
    r = client.post("/api/claims", data={"claim_id": "CLM-SOAP", "policy_number": "POL-SMART-001"}, files=files)
    assert r.status_code == 202
    assert poll_claim(client, "CLM-SOAP")["status"] == "ready"

    r = client.post("/api/claims/CLM-SOAP/actions", json={
        "action": "modify_amount", "payable_amount": 45000, "reason": "Officer negotiated settlement"})
    assert r.status_code == 200, r.text

    r = client.post("/api/claims/CLM-SOAP/actions", json={"action": "submit_soap", "reason": "Send final decision"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["submitted"] is True and body["already_submitted"] is False
    assert body["reference_number"] == "REF-777"

    r2 = client.post("/api/claims/CLM-SOAP/actions", json={"action": "submit_soap", "reason": "Retry"})
    assert r2.status_code == 200
    assert r2.json()["already_submitted"] is True
    assert r2.json()["reference_number"] == "REF-777"
    submit_calls = [c for c in fake.calls if c[0] == "submit"]
    assert len(submit_calls) == 1

    # Idempotency request id must be deterministic for same decision/amount/remarks
    from app.workbench import request_id_for_claim
    assert request_id_for_claim("CLM-SOAP", "partial", "45000.0", "x") == request_id_for_claim("CLM-SOAP", "partial", "45000.0", "x")

    r = client.post("/api/claims/CLM-SOAP/reconcile")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ACCEPTED"
    assert r.json()["reference_number"] == "REF-777"


def test_requeue_reprocesses_stored_documents(client, worker):
    files = [("files", ("bill.pdf", make_pdf_bytes(BILL_LINES), "application/pdf"))]
    r = client.post("/api/claims", data={"claim_id": "RERUN-001", "policy_number": "POL-SMART-001"}, files=files)
    assert r.status_code in (200, 202)
    poll_claim(client, "RERUN-001")
    first = client.get("/api/claims/RERUN-001").json()
    assert first["status"] == "ready"
    assert first["fields"]["patient_name"]["value"] == "Priya Sharma"
    assert first["documents"][0]["pages"]

    r = client.post("/api/claims/RERUN-001/requeue")
    assert r.status_code == 200 and r.json()["requeued"] is True
    poll_claim(client, "RERUN-001")
    second = client.get("/api/claims/RERUN-001").json()
    assert second["status"] == "ready"
    assert second["fields"]["patient_name"]["value"] == "Priya Sharma"
    assert second["documents"][0]["pages"]
    assert second["adjudication"]["payable_amount"] == first["adjudication"]["payable_amount"]
