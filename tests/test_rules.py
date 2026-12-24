from datetime import date
from decimal import Decimal

from app.config import get_settings
from app.rules.engine import adjudicate
from app.rules.loader import resolve_plan
from tests.helpers import make_extraction


def run(plan_name="smart", *, items=None, policy_start=date(2024, 1, 1), si=500000, **kwargs):
    plan = resolve_plan(plan_name)
    claim_type = kwargs.pop("claim_type", "standard")
    pre_existing = kwargs.pop("pre_existing", None)
    extraction = kwargs.pop("extraction", None) or make_extraction(items or [], **kwargs)
    return adjudicate(
        policy=plan,
        extraction=extraction,
        policy_number="POL-1",
        sum_insured=Decimal(str(si)) if si is not None else None,
        policy_start_date=policy_start,
        claim_type=claim_type,
        pre_existing_conditions=pre_existing,
    )


def test_partial_room_rent_proportionate_and_non_payable():
    result = run(items=[
        ("Room Charges", "room", "18000"),
        ("Doctor visit charges", "doctor", "5000"),
        ("Pharmacy Charges", "pharmacy", "4000"),
        ("Investigation Charges", "investigation", "3000"),
        ("Procedure Charges OT Charges", "procedure", "25000"),
        ("Admission kit", "other", "1000"),
    ], admission="2026-01-20", discharge="2026-01-23", total="56000")
    assert result.decision == "partial"
    assert result.decision_breakdown == "partial"
    assert result.non_payable_deduction == Decimal("1000.00")
    # Smart 1% SI/day = 5000/day x 3 days = 15000 cap; room excess 3000;
    # proportionate only on doctor visit + OT (clause 4.2): 30000 * 3000/18000 = 5000.
    assert result.room_rent_deduction == Decimal("8000.00")
    assert result.total_deductions == Decimal("9000.00")
    assert result.payable_amount == Decimal("47000.00")
    assert result.total_billed == Decimal("56000.00")
    assert result.total_billed - result.total_deductions == result.payable_amount
    assert any(i.clause for i in result.deduction_steps)


def test_full_approve_within_limits():
    result = run(items=[
        ("Room Charges", "room", "8000"),
        ("Doctor Consultation", "doctor", "5000"),
        ("Pharmacy Charges", "pharmacy", "3000"),
    ], discharge="2025-01-03", total="16000")
    assert result.decision == "approve"
    assert result.total_deductions == Decimal("0.00")
    assert result.payable_amount == Decimal("16000.00")


def test_initial_waiting_period_rejects_claim():
    result = run(items=[("Doctor Consultation", "doctor", "5000")],
                 admission="2025-01-10", discharge="2025-01-12", policy_start=date(2025, 1, 1))
    assert result.decision == "reject"
    assert result.payable_amount == Decimal("0.00")
    assert result.total_deductions == Decimal("5000.00")
    assert any(s.step == "waiting_period_initial" for s in result.deduction_steps)


def test_cataract_specific_waiting_period():
    result = run(items=[("Procedure Charges", "procedure", "30000")],
                 diagnosis="Cataract right eye", admission="2025-06-01", discharge="2025-06-02",
                 policy_start=date(2025, 1, 1))
    assert result.decision == "reject"
    assert result.payable_amount == Decimal("0")


def test_pre_existing_waiting_period():
    result = run(items=[("Procedure Charges", "procedure", "30000")],
                 diagnosis="Cataract right eye", admission="2025-06-01", discharge="2025-06-02",
                 policy_start=date(2025, 1, 1), pre_existing=["cataract"])
    assert result.decision == "reject"
    assert result.payable_amount == Decimal("0")


def test_cataract_sub_limit():
    result = run(items=[
        ("Procedure Charges", "procedure", "50000"),
        ("Pharmacy Charges", "pharmacy", "2000"),
    ], diagnosis="Cataract right eye", admission="2025-06-01", discharge="2025-06-02",
        policy_start=date(2022, 1, 1), total="52000")
    assert result.decision == "partial"
    assert result.sub_limit_deduction == Decimal("12000.00")
    assert result.payable_amount == Decimal("40000.00")


def test_family_copay():
    result = run(plan_name="family", items=[("Doctor Consultation", "doctor", "10000")],
                 admission="2025-06-01", discharge="2025-06-02", si=300000)
    assert result.plan_code == "family"
    # Starr Family Floater has no co-pay (clause 6.1); full bill is payable.
    assert result.decision == "approve"
    assert result.copay_deduction == Decimal("0.00")
    assert result.payable_amount == Decimal("10000.00")


def test_senior_copay_and_room_limit():
    result = run(plan_name="senior", items=[
        ("Room Charges", "room", "8000"),
        ("Doctor visit charges", "doctor", "2000"),
    ], admission="2025-06-01", discharge="2025-06-02", si=1000000, total="10000")
    assert result.plan_code == "senior"
    # Senior room cap INR 5,000/day: excess 3,000 + proportionate 750 (2,000 x 3,000/8,000);
    # then 20% co-pay (clause 6.1) on remaining 6,250 = 1,250.
    assert result.room_rent_deduction == Decimal("3750.00")
    assert result.copay_deduction == Decimal("1250.00")
    assert result.payable_amount == Decimal("5000.00")


def test_sum_insured_cap():
    result = run(items=[("Doctor Consultation", "doctor", "15000")], si=10000)
    assert result.decision == "partial"
    assert result.sum_insured_deduction == Decimal("5000.00")
    assert result.payable_amount == Decimal("10000.00")


def test_missing_information_queries_claim():
    result = run(items=[], patient_name=None, admission=None, discharge=None,
                 diagnosis=None, total=None)
    assert result.decision == "query"
    assert result.payable_amount == Decimal("0")
    assert len(result.missing_information) >= 4


def test_policy_start_missing_queries_claim():
    result = run(items=[("Doctor Consultation", "doctor", "5000")], policy_start=None)
    assert result.decision == "query"
    assert any("Policy start date" in m for m in result.missing_information)


def test_daycare_claim_type_skips_room_deduction_and_applies_copay():
    result = run(items=[
        ("Room Charges", "room", "12000"),
        ("Procedure Charges", "procedure", "3000"),
    ], admission="2025-06-01", discharge="2025-06-01", claim_type="daycare", total="15000")
    assert result.decision == "partial"
    assert result.room_rent_deduction == Decimal("0.00")
    assert result.copay_deduction == Decimal("1500.00")
    assert result.payable_amount == Decimal("13500.00")
    assert any(step.rule == "copay" for step in result.deduction_steps)


def test_daycare_copay_is_age_independent_and_plan_specific():
    for plan in ("smart", "family", "senior"):
        result = run(plan, items=[
            ("Room Charges", "room", "12000"),
            ("Procedure Charges", "procedure", "3000"),
        ], admission="2025-06-01", discharge="2025-06-01", claim_type="daycare",
            total="15000", age=70)
        assert result.decision == "partial"
        assert result.room_rent_deduction == Decimal("0.00")
        assert result.copay_deduction == Decimal("1500.00")
        assert result.payable_amount == Decimal("13500.00")


def test_handler_copay_default_fallback_and_preprocess_items():
    from copy import deepcopy
    from dataclasses import replace

    from app.rules.handlers import ClaimTypeHandler, register_handler
    from app.schemas import LineItem

    class PreprocessHandler(ClaimTypeHandler):
        def preprocess_items(self, items):
            return [
                LineItem(
                    description="Pharmacy Charges",
                    category="pharmacy",
                    amount=item.amount,
                    source_document=item.source_document,
                    source_page=item.source_page,
                    evidence=item.evidence,
                )
                for item in items
            ]

    register_handler("test_preprocess", PreprocessHandler)
    plan = resolve_plan("smart")
    data = deepcopy(plan.data)
    data["claim_types"]["handlers"]["custom"] = {"handler": "test_preprocess"}
    data["copay"]["by_claim_type"] = {"default": 0.05}
    custom_plan = replace(plan, data=data)
    extraction = make_extraction(
        items=[("Room Charges", "room", "10000")],
        admission="2025-06-01",
        discharge="2025-06-01",
        total="10000",
        age=70,
    )
    result = adjudicate(
        policy=custom_plan,
        extraction=extraction,
        policy_number="POL-1",
        sum_insured=Decimal("500000"),
        policy_start_date=date(2024, 1, 1),
        claim_type="custom",
    )
    assert result.line_items[0].description == "Pharmacy Charges"
    assert result.line_items[0].category == "pharmacy"
    assert result.copay_deduction == Decimal("500.00")
    assert result.payable_amount == Decimal("9500.00")


def test_decimal_rounding_is_exact():
    result = run(items=[
        ("Room Charges", "room", "6000"),
        ("Doctor visit charges", "doctor", "4000"),
    ], admission="2025-06-01", discharge="2025-06-02", total="10000")
    # Room excess 1000 + proportionate 4000 x 1000/6000 = 666.67, rounded to
    # the nearest rupee per item (pack convention) => 667; payable 8333.
    assert result.payable_amount == Decimal("8333.00")
    assert sum(i.payable for i in result.line_items) == result.payable_amount
    assert (result.total_billed - result.total_deductions) == result.payable_amount
