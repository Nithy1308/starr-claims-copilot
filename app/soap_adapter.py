"""M6 SOAP/XML adapter for the Starr Health Core system.

The rest of the application never constructs SOAP envelopes. This adapter
handles Login sessions, expiration/renewal, transient retries, timeouts,
idempotent decision submission and response parsing based on the inspected
service contract:

  Login(Username, Password) -> SessionToken, ExpiresInSeconds
  GetPolicy(SessionToken, PolicyNumber) -> Policy(...)
  SubmitClaimDecision(SessionToken, ClaimId, Decision, PayableAmount, Remarks, RequestId)
      -> ReferenceNumber, Status
  GetClaimStatus(SessionToken, ClaimId) -> Status, ReferenceNumber, PayableAmount

Faults: SESSION_EXPIRED, POLICY_NOT_FOUND, INVALID_REQUEST, SYSTEM_BUSY.
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from xml.sax.saxutils import escape

import httpx

from .audit import redact_soap_xml
from .config import get_settings

log = logging.getLogger(__name__)

NS_SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
NS_CORE = "http://starrhealth.example/core/v1"
MAX_SESSION_CALLS = 24


class SoapError(RuntimeError):
    def __init__(self, message: str, code: str = "SOAP_ERROR", faultstring: str = "", retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.faultstring = faultstring
        self.retryable = retryable


class SoapFaultError(SoapError):
    pass


@dataclass
class CorePolicy:
    policy_number: str
    plan: str
    member_name: str | None = None
    age: int | None = None
    gender: str | None = None
    date_of_birth: date | None = None
    sum_insured: Decimal | None = None
    first_policy_start_date: date | None = None
    raw: dict[str, str] = field(default_factory=dict)


@dataclass
class DecisionAck:
    reference_number: str | None
    status: str


@dataclass
class ClaimStatusInfo:
    status: str | None
    reference_number: str | None
    payable_amount: Decimal | None


def _local(tag: str) -> str:
    return tag.split("}", 1)[1] if "}" in tag else tag


def _find_text(root: ET.Element, local_name: str) -> str | None:
    for element in root.iter():
        if _local(element.tag) == local_name:
            return (element.text or "").strip()
    return None


def _parse_iso_date(value: str | None) -> date | None:
    if not value:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(value.strip()[:10], fmt).date()
        except ValueError:
            continue
    return None


def build_envelope(operation: str, params: dict[str, Any]) -> str:
    body = "".join(
        f"<core:{key}>{escape(str(value))}</core:{key}>" for key, value in params.items() if value is not None
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<soapenv:Envelope xmlns:soapenv="{NS_SOAP}" xmlns:core="{NS_CORE}">'
        "<soapenv:Header/>"
        f"<soapenv:Body><core:{operation}>{body}</core:{operation}></soapenv:Body>"
        "</soapenv:Envelope>"
    )


def parse_response(xml_text: str) -> ET.Element:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise SoapError(f"Invalid SOAP XML response: {exc}", code="INVALID_XML") from exc
    for element in root.iter():
        if _local(element.tag) == "Fault":
            faultstring = _find_text(element, "faultstring") or "SOAP fault"
            code = _find_text(element, "ErrorCode") or _find_text(element, "faultcode") or "SOAP_FAULT"
            retryable = code == "SYSTEM_BUSY"
            raise SoapFaultError(
                f"SOAP fault {code}: {faultstring}", code=code, faultstring=faultstring, retryable=retryable
            )
    return root


class SoapAdapter:
    def __init__(
        self,
        *,
        endpoint: str | None = None,
        username: str | None = None,
        password: str | None = None,
        timeout: float | None = None,
        max_retries: int | None = None,
        transport: httpx.BaseTransport | None = None,
    ):
        settings = get_settings()
        self.endpoint = (endpoint or settings.core_url).rstrip("/")
        self.username = username if username is not None else settings.core_username
        self.password = password if password is not None else settings.core_password
        self.timeout = timeout or settings.core_timeout_seconds
        self.max_retries = max_retries if max_retries is not None else settings.core_max_retries
        self.transport = transport

        self._lock = threading.RLock()
        self._token: str | None = None
        self._expires_at: datetime | None = None
        self._session_calls = 0

    # ------------------------------------------------------------------
    # Low level transport
    # ------------------------------------------------------------------
    def _post(self, action: str, envelope: str, *, claim_id: str | None, request_id: str | None,
              operation: str, attempt: int = 1) -> str:
        start = time.time()
        headers = {
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": action,
        }
        response_text = ""
        http_status: int | None = None
        success = False
        error_text: str | None = None
        try:
            client_kwargs: dict[str, Any] = {"timeout": self.timeout}
            if self.transport is not None:
                client_kwargs["transport"] = self.transport
            with httpx.Client(**client_kwargs) as client:
                response = client.post(self.endpoint, content=envelope.encode("utf-8"), headers=headers)
                http_status = response.status_code
                response_text = response.text
            if http_status >= 400:
                # SOAP 1.1 faults are commonly returned with HTTP 500; parse the
                # fault before treating the status as a transport-level error.
                try:
                    parse_response(response_text)
                except SoapFaultError as fault:
                    error_text = f"{fault.code}: {fault.faultstring}"
                    raise
                retryable = http_status >= 500 or http_status == 429
                error_text = f"HTTP {http_status}"
                raise SoapError(
                    f"SOAP {action} HTTP error {http_status}",
                    code="HTTP_ERROR", retryable=retryable,
                )
            success = True
            return response_text
        except SoapFaultError:
            raise
        except httpx.TimeoutException as exc:
            error_text = f"timeout after {self.timeout}s"
            raise SoapError(f"SOAP {action} timed out", code="TIMEOUT", retryable=True) from exc
        except httpx.HTTPError as exc:
            error_text = str(exc)
            raise SoapError(f"SOAP {action} transport error: {exc}", code="TRANSPORT_ERROR", retryable=True) from exc
        finally:
            duration_ms = int((time.time() - start) * 1000)
            self._record_transaction(
                claim_id=claim_id, operation=operation, request_id=request_id, envelope=envelope,
                response_text=response_text, http_status=http_status, success=success,
                error=error_text, attempt=attempt, duration_ms=duration_ms,
            )

    def _record_transaction(self, **kwargs: Any) -> None:
        try:
            from .db import SoapTransaction, session_scope

            envelope = kwargs.pop("envelope")
            response_text = kwargs.pop("response_text")
            with session_scope() as session:
                session.add(
                    SoapTransaction(
                        claim_id=kwargs.get("claim_id"),
                        operation=kwargs["operation"],
                        request_id=kwargs.get("request_id"),
                        endpoint=self.endpoint,
                        request_xml=redact_soap_xml(envelope),
                        response_xml=redact_soap_xml(response_text)[:20000],
                        http_status=kwargs.get("http_status"),
                        success=kwargs.get("success", False),
                        attempt=kwargs.get("attempt", 1),
                        error=kwargs.get("error"),
                        duration_ms=kwargs.get("duration_ms", 0),
                    )
                )
        except Exception as exc:  # pragma: no cover
            log.warning("Failed to persist SOAP transaction audit: %s", exc)

    def _call(
        self,
        operation: str,
        params: dict[str, Any],
        *,
        claim_id: str | None = None,
        request_id: str | None = None,
        use_session: bool = True,
        _retry_count: int = 0,
    ) -> ET.Element:
        """Execute a SOAP operation with retries, session renewal and audit logging."""
        attempt = 0
        last_error: SoapError | None = None
        while attempt <= self.max_retries:
            attempt += 1
            token: str | None = None
            if use_session:
                token = self._get_session_token(claim_id=claim_id)
            call_params = dict(params)
            if use_session:
                call_params = {"SessionToken": token, **call_params}
            envelope = build_envelope(operation, call_params)
            try:
                response_text = self._post(
                    operation, envelope, claim_id=claim_id, request_id=request_id,
                    operation=operation, attempt=attempt,
                )
                root = parse_response(response_text)
                if use_session:
                    with self._lock:
                        self._session_calls += 1
                return root
            except SoapFaultError as exc:
                if exc.code == "SESSION_EXPIRED" and use_session and _retry_count == 0:
                    log.info("Core session expired during %s; renewing session", operation)
                    self._invalidate_session()
                    return self._call(
                        operation, params, claim_id=claim_id, request_id=request_id,
                        use_session=True, _retry_count=_retry_count + 1,
                    )
                if exc.code == "SYSTEM_BUSY" and attempt <= self.max_retries:
                    last_error = exc
                    time.sleep(min(2 ** (attempt - 1), 4) * 0.5)
                    continue
                raise
            except SoapError as exc:
                last_error = exc
                if exc.retryable and attempt <= self.max_retries:
                    time.sleep(min(2 ** (attempt - 1), 4) * 0.5)
                    continue
                raise
        raise last_error or SoapError(f"SOAP {operation} failed after retries", code="RETRIES_EXHAUSTED")

    # ------------------------------------------------------------------
    # Sessions (optional Redis-backed shared cache across workers)
    # ------------------------------------------------------------------
    def _redis_key(self) -> str:
        digest = hashlib.sha256(f"{self.endpoint}|{self.username}".encode("utf-8")).hexdigest()[:16]
        return f"starr:soap:session:{digest}"

    def _redis_client(self):
        settings = get_settings()
        if not settings.redis_url:
            return None
        try:
            import redis  # type: ignore

            return redis.Redis.from_url(settings.redis_url, socket_connect_timeout=1, socket_timeout=1)
        except Exception:  # pragma: no cover - optional dependency
            return None

    def _load_shared_token(self) -> tuple[str, datetime] | None:
        client = self._redis_client()
        if client is None:
            return None
        try:
            import json

            raw = client.get(self._redis_key())
            if not raw:
                return None
            payload = json.loads(raw)
            expires_at = datetime.fromisoformat(payload["expires_at"])
            if self._expires_at and self._expires_at != expires_at and self._token:
                # local session is at least as new
                return None
            if expires_at <= datetime.now(timezone.utc):
                return None
            return str(payload["token"]), expires_at
        except Exception:  # pragma: no cover
            return None

    def _store_shared_token(self, token: str, expires_at: datetime) -> None:
        client = self._redis_client()
        if client is None:
            return
        try:
            import json

            ttl = max(30, int((expires_at - datetime.now(timezone.utc)).total_seconds()))
            client.setex(
                self._redis_key(), ttl,
                json.dumps({"token": token, "expires_at": expires_at.isoformat()}),
            )
        except Exception:  # pragma: no cover
            pass

    def _invalidate_session(self) -> None:
        with self._lock:
            self._token = None
            self._expires_at = None
            self._session_calls = 0
        client = self._redis_client()
        if client is not None:
            try:  # pragma: no cover - optional dependency
                client.delete(self._redis_key())
            except Exception:
                pass

    def _get_session_token(self, claim_id: str | None = None) -> str:
        with self._lock:
            now = datetime.now(timezone.utc)
            expired = self._expires_at is not None and now >= self._expires_at
            if self._token and not expired and self._session_calls < MAX_SESSION_CALLS:
                return self._token
            shared = self._load_shared_token()
            if shared is not None:
                self._token, self._expires_at = shared
                self._session_calls = 0
                return self._token
        return self._login(claim_id=claim_id)

    def _login(self, claim_id: str | None = None) -> str:
        with self._lock:
            # Double-check after acquiring lock (another thread may have logged in)
            now = datetime.now(timezone.utc)
            if self._token and self._expires_at and now < self._expires_at and self._session_calls < MAX_SESSION_CALLS:
                return self._token
            envelope = build_envelope("Login", {"Username": self.username, "Password": self.password})
            attempt = 0
            last_error: SoapError | None = None
            while attempt <= self.max_retries:
                attempt += 1
                try:
                    response_text = self._post(
                        "Login", envelope, claim_id=claim_id, request_id=None, operation="Login", attempt=attempt
                    )
                    root = parse_response(response_text)
                    token = _find_text(root, "SessionToken")
                    if not token:
                        raise SoapError("Login response did not include SessionToken", code="INVALID_RESPONSE")
                    expires_in = int(_find_text(root, "ExpiresInSeconds") or 300)
                    self._token = token
                    self._expires_at = datetime.now(timezone.utc) + timedelta(seconds=max(30, expires_in - 30))
                    self._session_calls = 0
                    self._store_shared_token(self._token, self._expires_at)
                    return token
                except SoapError as exc:
                    last_error = exc
                    if exc.retryable and attempt <= self.max_retries:
                        time.sleep(min(2 ** (attempt - 1), 4) * 0.5)
                        continue
                    raise
            raise last_error or SoapError("Login failed", code="LOGIN_FAILED")

    # ------------------------------------------------------------------
    # Operations
    # ------------------------------------------------------------------
    def get_policy(self, policy_number: str, *, claim_id: str | None = None) -> CorePolicy:
        root = self._call("GetPolicy", {"PolicyNumber": policy_number}, claim_id=claim_id)
        raw: dict[str, str] = {}
        for element in root.iter():
            if _local(element.tag) == "Policy":
                for child in element:
                    raw[_local(child.tag)] = (child.text or "").strip()
                break
        if not raw:
            # Response may contain fields directly under GetPolicyResponse
            for key in ("PolicyNumber", "Plan", "MemberName", "Age", "Gender", "DateOfBirth",
                        "SumInsured", "FirstPolicyStartDate"):
                value = _find_text(root, key)
                if value is not None:
                    raw[key] = value
        if not raw.get("PolicyNumber") and not raw.get("Plan"):
            raise SoapError("GetPolicy response contained no policy data", code="INVALID_RESPONSE")
        age = None
        if raw.get("Age"):
            try:
                age = int(float(raw["Age"]))
            except ValueError:
                age = None
        sum_insured = None
        if raw.get("SumInsured"):
            try:
                sum_insured = Decimal(raw["SumInsured"].replace(",", ""))
            except Exception:
                sum_insured = None
        return CorePolicy(
            policy_number=raw.get("PolicyNumber", policy_number),
            plan=raw.get("Plan", ""),
            member_name=raw.get("MemberName") or None,
            age=age,
            gender=raw.get("Gender") or None,
            date_of_birth=_parse_iso_date(raw.get("DateOfBirth")),
            sum_insured=sum_insured,
            first_policy_start_date=_parse_iso_date(raw.get("FirstPolicyStartDate")),
            raw=raw,
        )

    def submit_claim_decision(
        self,
        *,
        claim_id: str,
        decision: str,
        payable_amount: Decimal | float | int,
        remarks: str,
        request_id: str | None = None,
    ) -> DecisionAck:
        decision_upper = decision.upper()
        if decision_upper not in ("APPROVE", "PARTIAL", "REJECT", "QUERY"):
            raise SoapError(f"Unsupported decision '{decision}'", code="INVALID_REQUEST")
        amount = Decimal(str(payable_amount)).quantize(Decimal("0.01"))
        if request_id is None:
            request_id = build_idempotency_key(claim_id, decision_upper, str(amount), remarks)
        root = self._call(
            "SubmitClaimDecision",
            {
                "ClaimId": claim_id,
                "Decision": decision_upper,
                "PayableAmount": f"{amount:.2f}",
                "Remarks": remarks[:1000],
                "RequestId": request_id,
            },
            claim_id=claim_id,
            request_id=request_id,
        )
        return DecisionAck(
            reference_number=_find_text(root, "ReferenceNumber"),
            status=_find_text(root, "Status") or "UNKNOWN",
        )

    def get_claim_status(self, claim_id: str) -> ClaimStatusInfo:
        root = self._call("GetClaimStatus", {"ClaimId": claim_id}, claim_id=claim_id)
        payable_raw = _find_text(root, "PayableAmount")
        payable = None
        if payable_raw:
            try:
                payable = Decimal(payable_raw.replace(",", ""))
            except Exception:
                payable = None
        return ClaimStatusInfo(
            status=_find_text(root, "Status"),
            reference_number=_find_text(root, "ReferenceNumber"),
            payable_amount=payable,
        )


def build_idempotency_key(claim_id: str, decision: str, payable_amount: str, remarks: str = "") -> str:
    payload = f"{claim_id}|{decision}|{payable_amount}|{remarks}".encode("utf-8")
    return f"starr-{claim_id}-{hashlib.sha256(payload).hexdigest()[:20]}"
