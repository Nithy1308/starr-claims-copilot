"""Structured Pydantic models shared across ingestion, adjudication and API layers."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class DocType(str, Enum):
    HOSPITAL_BILL = "hospital_bill"
    DISCHARGE_SUMMARY = "discharge_summary"
    PRESCRIPTION = "prescription"
    PATIENT_ID = "patient_id"
    LAB_REPORT = "lab_report"
    OTHER = "other"


class DocClassification(BaseModel):
    document_type: DocType = DocType.OTHER
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    method: str = "heuristic"
    scores: dict[str, float] = Field(default_factory=dict)


class BBox(BaseModel):
    x: float
    y: float
    width: float
    height: float


class ExtractedField(BaseModel):
    """A single extracted value with full provenance.

    `value` is None when the document does not contain the field; we never invent
    values. `confidence` is 0 for missing values.
    """

    model_config = ConfigDict(use_enum_values=True)

    value: Any = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    source_document: str | None = None
    source_page: int | None = None
    evidence: str | None = None
    bbox: BBox | None = None
    method: str = "heuristic"
    normalized_value: Any = None

    @property
    def missing(self) -> bool:
        return self.value is None


class LineItem(BaseModel):
    description: str
    category: str = "other"
    quantity: Decimal | None = None
    unit_rate: Decimal | None = None
    amount: Decimal
    source_document: str | None = None
    source_page: int | None = None
    evidence: str | None = None
    invoice_number: str | None = None
    room_class: str | None = None


class PatientInfo(BaseModel):
    patient_name: ExtractedField = Field(default_factory=ExtractedField)
    age: ExtractedField = Field(default_factory=ExtractedField)
    gender: ExtractedField = Field(default_factory=ExtractedField)
    patient_id: ExtractedField = Field(default_factory=ExtractedField)


class HospitalizationInfo(BaseModel):
    admission_date: ExtractedField = Field(default_factory=ExtractedField)
    discharge_date: ExtractedField = Field(default_factory=ExtractedField)
    hospital_name: ExtractedField = Field(default_factory=ExtractedField)
    diagnosis: ExtractedField = Field(default_factory=ExtractedField)
    invoice_number: ExtractedField = Field(default_factory=ExtractedField)


class FinancialInfo(BaseModel):
    total_billed: ExtractedField = Field(default_factory=ExtractedField)
    stated_total_billed: ExtractedField = Field(default_factory=ExtractedField)
    room_charges: ExtractedField = Field(default_factory=ExtractedField)
    doctor_consultation: ExtractedField = Field(default_factory=ExtractedField)
    pharmacy: ExtractedField = Field(default_factory=ExtractedField)
    investigation_charges: ExtractedField = Field(default_factory=ExtractedField)
    procedure_charges: ExtractedField = Field(default_factory=ExtractedField)
    other_charges: ExtractedField = Field(default_factory=ExtractedField)
    line_items: list[LineItem] = Field(default_factory=list)


class PageResult(BaseModel):
    document_id: int | None = None
    document_name: str
    page_number: int
    width: int | None = None
    height: int | None = None
    text: str = ""
    text_source: str = "none"
    classification: DocClassification = Field(default_factory=DocClassification)
    fields: dict[str, ExtractedField] = Field(default_factory=dict)
    line_items: list[LineItem] = Field(default_factory=list)
    image_path: str | None = None
    warnings: list[str] = Field(default_factory=list)


class ClaimExtraction(BaseModel):
    patient: PatientInfo = Field(default_factory=PatientInfo)
    hospitalization: HospitalizationInfo = Field(default_factory=HospitalizationInfo)
    financial: FinancialInfo = Field(default_factory=FinancialInfo)
    pages: list[PageResult] = Field(default_factory=list)
    field_conflicts: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    def flat_fields(self) -> dict[str, ExtractedField]:
        return {
            "patient_name": self.patient.patient_name,
            "age": self.patient.age,
            "gender": self.patient.gender,
            "patient_id": self.patient.patient_id,
            "admission_date": self.hospitalization.admission_date,
            "discharge_date": self.hospitalization.discharge_date,
            "hospital_name": self.hospitalization.hospital_name,
            "diagnosis": self.hospitalization.diagnosis,
            "invoice_number": self.hospitalization.invoice_number,
            "total_billed": self.financial.total_billed,
            "stated_total_billed": self.financial.stated_total_billed,
            "room_charges": self.financial.room_charges,
            "doctor_consultation": self.financial.doctor_consultation,
            "pharmacy": self.financial.pharmacy,
            "investigation_charges": self.financial.investigation_charges,
            "procedure_charges": self.financial.procedure_charges,
            "other_charges": self.financial.other_charges,
        }


class PolicyCitation(BaseModel):
    policy_code: str
    policy_name: str
    clause: str
    page: int
    quote: str
    document: str = ""


class PolicyReasoning(BaseModel):
    source: str = "deterministic_retrieval"
    plan_matched: str | None = None
    applicable_clauses: list[PolicyCitation] = Field(default_factory=list)
    excluded_conditions: list[str] = Field(default_factory=list)
    waiting_period_notes: list[str] = Field(default_factory=list)
    coverage_conditions: list[str] = Field(default_factory=list)
    missing_information: list[str] = Field(default_factory=list)
    explanation: str = ""
    llm_used: bool = False


class LineAdjudication(BaseModel):
    description: str
    category: str
    billed_amount: Decimal
    eligible: bool
    rule: str
    deduction: Decimal = Decimal("0")
    payable: Decimal
    reason: str
    clause: str | None = None
    clause_citation: PolicyCitation | None = None
    source_document: str | None = None
    source_page: int | None = None
    evidence: str | None = None
    computed: bool = False
    meta: dict[str, Any] = Field(default_factory=dict)


class DeductionStep(BaseModel):
    step: str
    rule: str
    base_amount: Decimal
    deduction: Decimal
    resulting_amount: Decimal
    clause: str | None = None
    citation: PolicyCitation | None = None
    explanation: str = ""
    details: dict[str, Any] = Field(default_factory=dict)


class AdjudicationResult(BaseModel):
    plan_code: str
    plan_name: str
    rules_version: str
    total_billed: Decimal
    sum_insured: Decimal
    eligible_amount: Decimal
    non_payable_deduction: Decimal
    room_rent_deduction: Decimal
    sub_limit_deduction: Decimal
    copay_deduction: Decimal
    sum_insured_deduction: Decimal
    total_deductions: Decimal
    payable_amount: Decimal
    decision: Literal["approve", "partial", "reject", "query"]
    decision_breakdown: Literal["approve", "partial", "reject"] = "approve"
    explanation: str
    missing_information: list[str] = Field(default_factory=list)
    line_items: list[LineAdjudication] = Field(default_factory=list)
    deduction_steps: list[DeductionStep] = Field(default_factory=list)
    policy_reasoning: PolicyReasoning = Field(default_factory=PolicyReasoning)
    warnings: list[str] = Field(default_factory=list)
    trace_id: str = ""


class FraudSignal(BaseModel):
    code: str
    title: str
    severity: Literal["low", "medium", "high"]
    explanation: str
    evidence: dict[str, Any] = Field(default_factory=dict)


class FraudReport(BaseModel):
    risk_level: Literal["low", "medium", "high"] = "low"
    risk_score: float = 0.0
    flags: list[FraudSignal] = Field(default_factory=list)
    summary: str = "No fraud signals detected."


class DecisionExplanation(BaseModel):
    summary: str = ""
    decision_reasons: list[str] = Field(default_factory=list)
    deduction_reasons: list[dict[str, Any]] = Field(default_factory=list)
    fraud_reasons: list[str] = Field(default_factory=list)
    missing_information: list[str] = Field(default_factory=list)
    next_steps: list[str] = Field(default_factory=list)


class EvalFields(BaseModel):
    patient_name: str | None = None
    admission_date: str | None = None
    discharge_date: str | None = None
    diagnosis: str | None = None
    total_billed: float | int | None = None


class EvalResult(BaseModel):
    decision: Literal["approve", "partial", "reject", "query"]
    payable_amount: float | int
    fields: EvalFields
    fraud_flags: list[str] = Field(default_factory=list)


class EvalStatusResponse(BaseModel):
    status: Literal["queued", "processing", "ready", "failed"]
    result: EvalResult | None = None


class EvalClaimRequest(BaseModel):
    claim_id: str
    policy_number: str
    files: list[str]
    network: bool = True


class OfficerActionRequest(BaseModel):
    action: Literal["approve", "reject", "override", "modify_amount", "request_info", "submit_soap"]
    decision: Literal["approve", "partial", "reject", "query"] | None = None
    payable_amount: float | None = None
    reason: str = ""


class ChatRequest(BaseModel):
    question: str
    history: list[dict[str, str]] = Field(default_factory=list)


class ClaimSummary(BaseModel):
    claim_id: str
    policy_number: str
    status: str
    patient_name: str | None = None
    total_billed: float | None = None
    recommended_decision: str | None = None
    recommended_payable: float | None = None
    final_decision: str | None = None
    final_payable: float | None = None
    fraud_risk: str | None = None
    processing_seconds: float | None = None
    created_at: datetime
    updated_at: datetime
