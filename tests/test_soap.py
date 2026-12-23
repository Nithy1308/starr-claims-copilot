import time
from decimal import Decimal

import httpx
import pytest

from app.soap_adapter import (
    SoapAdapter,
    SoapError,
    SoapFaultError,
    build_envelope,
    build_idempotency_key,
    parse_response,
)

NS = 'xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" xmlns:core="http://starrhealth.example/core/v1"'


def envelope(body: str) -> str:
    return f'<?xml version="1.0"?><soapenv:Envelope {NS}><soapenv:Body>{body}</soapenv:Body></soapenv:Envelope>'


LOGIN_OK = envelope("<core:LoginResponse><core:SessionToken>TOK1</core:SessionToken><core:ExpiresInSeconds>300</core:ExpiresInSeconds></core:LoginResponse>")
LOGIN_OK2 = envelope("<core:LoginResponse><core:SessionToken>TOK2</core:SessionToken><core:ExpiresInSeconds>300</core:ExpiresInSeconds></core:LoginResponse>")
POLICY_OK = envelope(
    "<core:GetPolicyResponse><core:Policy>"
    "<core:PolicyNumber>POL-100</core:PolicyNumber><core:Plan>Smart</core:Plan>"
    "<core:MemberName>Priya Sharma</core:MemberName><core:Age>45</core:Age><core:Gender>Female</core:Gender>"
    "<core:DateOfBirth>1980-05-10</core:DateOfBirth><core:SumInsured>500000</core:SumInsured>"
    "<core:FirstPolicyStartDate>2024-01-01</core:FirstPolicyStartDate>"
    "</core:Policy></core:GetPolicyResponse>"
)
SUBMIT_OK = envelope("<core:SubmitClaimDecisionResponse><core:ReferenceNumber>REF-9</core:ReferenceNumber><core:Status>ACCEPTED</core:Status></core:SubmitClaimDecisionResponse>")
STATUS_OK = envelope("<core:GetClaimStatusResponse><core:Status>ACCEPTED</core:Status><core:ReferenceNumber>REF-9</core:ReferenceNumber><core:PayableAmount>1234.50</core:PayableAmount></core:GetClaimStatusResponse>")


def fault(code: str, message: str = "fault") -> str:
    return envelope(
        f"<soapenv:Fault><faultcode>soapenv:Server</faultcode><faultstring>{message}</faultstring>"
        f"<detail><core:ErrorCode>{code}</core:ErrorCode></detail></soapenv:Fault>"
    )


def test_build_envelope_and_escape():
    xml = build_envelope("GetPolicy", {"SessionToken": "a&b", "PolicyNumber": "POL<1>", "Skip": None})
    assert "core:GetPolicy" in xml
    assert "a&amp;b" in xml
    assert "POL&lt;1&gt;" in xml
    assert "Skip" not in xml
    assert 'xmlns:core="http://starrhealth.example/core/v1"' in xml


def test_parse_response_fault_variants():
    with pytest.raises(SoapFaultError) as exc:
        parse_response(fault("POLICY_NOT_FOUND", "No such policy"))
    assert exc.value.code == "POLICY_NOT_FOUND"
    assert exc.value.faultstring == "No such policy"
    assert exc.value.retryable is False

    with pytest.raises(SoapFaultError) as exc2:
        parse_response(fault("SYSTEM_BUSY"))
    assert exc2.value.retryable is True

    with pytest.raises(SoapError):
        parse_response("<not-xml")


def test_full_flow_with_session_renewal_and_retry():
    calls = {"Login": 0, "GetPolicy": 0, "SubmitClaimDecision": 0, "GetClaimStatus": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        action = request.headers.get("SOAPAction", "")
        for op in calls:
            if f"<core:{op}>" in body:
                calls[op] += 1
                if op == "GetPolicy" and calls[op] == 1:
                    return httpx.Response(500, text=fault("SESSION_EXPIRED", "Session expired"))
                if op == "GetPolicy":
                    return httpx.Response(200, text=POLICY_OK)
                if op == "Login":
                    return httpx.Response(200, text=LOGIN_OK if calls[op] == 1 else LOGIN_OK2)
                if op == "SubmitClaimDecision":
                    # SYSTEM_BUSY first, then success
                    if calls[op] == 1:
                        return httpx.Response(500, text=fault("SYSTEM_BUSY", "Busy"))
                    return httpx.Response(200, text=SUBMIT_OK)
                if op == "GetClaimStatus":
                    return httpx.Response(200, text=STATUS_OK)
        return httpx.Response(500, text=fault("INVALID_REQUEST", f"unknown action {action}"))

    adapter = SoapAdapter(endpoint="https://core.test/core", username="u", password="p",
                          transport=httpx.MockTransport(handler), max_retries=2, timeout=5)
    policy = adapter.get_policy("POL-100", claim_id="CLM-1")
    assert policy.plan == "Smart"
    assert policy.member_name == "Priya Sharma"
    assert policy.age == 45
    assert policy.sum_insured == Decimal("500000")
    assert policy.first_policy_start_date.isoformat() == "2024-01-01"
    assert calls["Login"] == 2  # renewed after SESSION_EXPIRED
    assert calls["GetPolicy"] == 2

    ack = adapter.submit_claim_decision(claim_id="CLM-1", decision="partial", payable_amount=Decimal("1234.50"),
                                        remarks="ok", request_id="req-1")
    assert ack.reference_number == "REF-9"
    assert ack.status == "ACCEPTED"
    assert calls["SubmitClaimDecision"] == 2

    info = adapter.get_claim_status("CLM-1")
    assert info.status == "ACCEPTED"
    assert info.reference_number == "REF-9"
    assert info.payable_amount == Decimal("1234.50")


def test_policy_not_found_is_not_retried_and_fault_parsed_from_http_500():
    calls = {"GetPolicy": 0, "Login": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        if "<core:Login>" in body:
            calls["Login"] += 1
            return httpx.Response(200, text=LOGIN_OK)
        if "<core:GetPolicy>" in body:
            calls["GetPolicy"] += 1
            return httpx.Response(500, text=fault("POLICY_NOT_FOUND", "No such policy"))
        return httpx.Response(500, text=fault("INVALID_REQUEST"))

    adapter = SoapAdapter(endpoint="https://core.test/core", transport=httpx.MockTransport(handler),
                          max_retries=3, timeout=5)
    start = time.time()
    with pytest.raises(SoapFaultError) as exc:
        adapter.get_policy("NOPE")
    assert exc.value.code == "POLICY_NOT_FOUND"
    assert calls["GetPolicy"] == 1
    assert time.time() - start < 2


def test_session_reused_across_calls():
    logins = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        if "<core:Login>" in body:
            logins["n"] += 1
            return httpx.Response(200, text=LOGIN_OK)
        if "<core:GetPolicy>" in body:
            return httpx.Response(200, text=POLICY_OK)
        if "<core:GetClaimStatus>" in body:
            return httpx.Response(200, text=STATUS_OK)
        return httpx.Response(500, text=fault("INVALID_REQUEST"))

    adapter = SoapAdapter(endpoint="https://core.test/core", transport=httpx.MockTransport(handler))
    adapter.get_policy("POL-100")
    adapter.get_claim_status("CLM-1")
    assert logins["n"] == 1


def test_idempotency_key_deterministic_and_sensitive():
    k1 = build_idempotency_key("CLM-1", "PARTIAL", "100.00", "note")
    k2 = build_idempotency_key("CLM-1", "PARTIAL", "100.00", "note")
    k3 = build_idempotency_key("CLM-1", "PARTIAL", "100.01", "note")
    assert k1 == k2
    assert k1 != k3
    assert k1.startswith("starr-CLM-1-")
