"""Deterministic adjudication engine.

All monetary calculations use Decimal and are reproducible from the extracted
fields, the policy rule YAML and the claim facts. The LLM never touches amounts.
"""
from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from typing import Any, Iterable

from ..extraction import categorize_item, parse_amount, parse_date
from ..policy.index import PolicyIndex, get_policy_index
from ..policy.reasoner import reason_about_policy
from ..providers.llm import LLMProvider
from ..schemas import (
    AdjudicationResult,
    ClaimExtraction,
    DeductionStep,
    LineAdjudication,
    LineItem,
    PolicyCitation,
    PolicyReasoning,
)
from .handlers import ClaimTypeHandler, get_handler
from .loader import PolicyRuleSet

log = logging.getLogger(__name__)

MONEY = Decimal("0.01")


def money(value: Decimal | int | float | str) -> Decimal:
    return Decimal(str(value)).quantize(MONEY, rounding=ROUND_HALF_UP)


def _num(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except Exception:
        return None


def _rupees(value: Decimal) -> str:
    return f"Rs. {value:,.2f}"


def _add_months(start: date, months: int) -> date:
    year = start.year + (start.month - 1 + months) // 12
    month = (start.month - 1 + months) % 12 + 1
    day = min(start.day, [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28,
                          31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1])
    return date(year, month, day)


def _contains_any(text: str, keywords: Iterable[str]) -> str | None:
    lowered = (text or "").lower()
    for kw in keywords:
        if kw and kw.lower() in lowered:
            return kw
    return None


class AdjudicationContext:
    def __init__(
        self,
        *,
        policy: PolicyRuleSet,
        policy_number: str,
        sum_insured: Decimal | None,
        policy_start_date: date | None,
        member_name: str | None,
        member_age: int | None,
        provider: LLMProvider | None,
        index: PolicyIndex | None,
        claim_type: str | None,
    ):
        self.policy = policy
        self.data: dict[str, Any] = policy.data
        self.policy_code = policy.policy_code
        self.plan_name = policy.plan_name
        self.policy_number = policy_number
        self.sum_insured = sum_insured
        self.policy_start_date = policy_start_date
        self.member_name = member_name
        self.member_age = member_age
        self.provider = provider
        self.index = index or get_policy_index()
        self.claim_type = claim_type or self.data.get("claim_types", {}).get("default", "standard")
        self.handler: ClaimTypeHandler = get_handler(self.claim_type, self.data)
        self.clauses_used: list[str] = []
        self._citation_cache: dict[str, PolicyCitation] = {}

    def use_clause(self, clause: str | None) -> None:
        if clause and clause not in self.clauses_used:
            self.clauses_used.append(clause)

    def citation(self, clause: str | None) -> PolicyCitation | None:
        if not clause:
            return None
        if clause not in self._citation_cache:
            cit = self.index.citation(self.policy_code, clause, fallback_name=self.plan_name)
            if cit is None:
                cit = PolicyCitation(
                    policy_code=self.policy_code,
                    policy_name=self.plan_name,
                    clause=clause,
                    page=0,
                    quote="",
                    document="",
                )
            self._citation_cache[clause] = cit
        return self._citation_cache[clause]

    def clauses_config(self) -> dict[str, Any]:
        return self.data


def _new_item(item: LineItem, *, category: str | None = None) -> LineAdjudication:
    cat = category or item.category or categorize_item(item.description)
    return LineAdjudication(
        description=item.description,
        category=cat,
        billed_amount=money(item.amount),
        eligible=True,
        rule="standard_eligible",
        deduction=Decimal("0.00"),
        payable=money(item.amount),
        reason="Eligible medical expense as billed",
        clause=None,
        clause_citation=None,
        source_document=item.source_document,
        source_page=item.source_page,
        evidence=item.evidence,
        computed=False,
        meta={
            "quantity": str(item.quantity) if item.quantity is not None else None,
            "unit_rate": str(item.unit_rate) if item.unit_rate is not None else None,
            "invoice_number": item.invoice_number,
            "room_class": item.room_class,
            "adjustments": [],
        },
    )


def _charge_item(
    ctx: AdjudicationContext,
    item: LineAdjudication,
    amount: Decimal,
    *,
    rule: str,
    clause: str | None,
    reason: str,
    mark_ineligible: bool = False,
) -> Decimal:
    amount = money(amount)
    if amount <= 0:
        return Decimal("0.00")
    amount = min(amount, item.payable)
    if amount <= 0:
        return Decimal("0.00")
    item.payable = money(item.payable - amount)
    item.deduction = money(item.deduction + amount)
    if mark_ineligible:
        item.eligible = False
    item.rule = rule
    item.reason = reason
    item.clause = clause
    item.clause_citation = ctx.citation(clause) if clause else None
    item.meta.setdefault("adjustments", []).append(
        {"rule": rule, "clause": clause, "amount": str(amount), "reason": reason}
    )
    return amount


def _allocate_proportional(
    ctx: AdjudicationContext,
    items: list[LineAdjudication],
    amount: Decimal,
    *,
    rule: str,
    clause: str | None,
    reason: str,
) -> Decimal:
    """Deduct `amount` across items in proportion to their current payable, in paise."""
    amount = money(amount)
    targets = [i for i in items if i.eligible and i.payable > 0]
    available = sum((i.payable for i in targets), Decimal("0.00"))
    if amount <= 0 or available <= 0:
        return Decimal("0.00")
    amount = min(amount, available)
    caps = {id(i): i.payable for i in targets}
    deductions: dict[int, Decimal] = {id(i): Decimal("0.00") for i in targets}
    remaining = amount
    guard = 0
    while remaining > 0 and guard < 100:
        guard += 1
        active = [i for i in targets if caps[id(i)] - deductions[id(i)] > 0]
        if not active:
            break
        active_total = sum((caps[id(i)] - deductions[id(i)] for i in active), Decimal("0.00"))
        distributed = Decimal("0.00")
        for item in active:
            avail = caps[id(item)] - deductions[id(item)]
            share = (remaining * avail / active_total).quantize(MONEY, rounding=ROUND_DOWN)
            share = min(share, avail, remaining - distributed)
            if share > 0:
                deductions[id(item)] += share
                distributed += share
        if distributed <= 0:
            item = max(active, key=lambda x: caps[id(x)] - deductions[id(x)])
            avail = caps[id(item)] - deductions[id(item)]
            share = min(avail, remaining)
            deductions[id(item)] += share
            distributed = share
        remaining = money(remaining - distributed)
    # apply
    total_applied = Decimal("0.00")
    for item in targets:
        d = deductions[id(item)]
        if d > 0:
            total_applied += _charge_item(ctx, item, d, rule=rule, clause=clause, reason=reason)
    return total_applied


def _step(
    ctx: AdjudicationContext,
    steps: list[DeductionStep],
    *,
    step: str,
    rule: str,
    base: Decimal,
    deduction: Decimal,
    clause: str | None,
    explanation: str,
    details: dict[str, Any] | None = None,
) -> None:
    steps.append(
        DeductionStep(
            step=step,
            rule=rule,
            base_amount=money(base),
            deduction=money(deduction),
            resulting_amount=money(base - deduction),
            clause=clause,
            citation=ctx.citation(clause) if clause else None,
            explanation=explanation,
            details=details or {},
        )
    )


def adjudicate(
    *,
    policy: PolicyRuleSet,
    extraction: ClaimExtraction,
    policy_number: str = "",
    sum_insured: Decimal | None = None,
    policy_start_date: date | None = None,
    member_name: str | None = None,
    member_age: int | None = None,
    claim_type: str | None = None,
    pre_existing_conditions: list[str] | None = None,
    provider: LLMProvider | None = None,
    index: PolicyIndex | None = None,
    claim_diagnosis_override: str | None = None,
    extra_missing_information: list[str] | None = None,
) -> AdjudicationResult:
    ctx = AdjudicationContext(
        policy=policy,
        policy_number=policy_number,
        sum_insured=money(sum_insured) if sum_insured is not None else None,
        policy_start_date=policy_start_date,
        member_name=member_name,
        member_age=member_age,
        provider=provider,
        index=index,
        claim_type=claim_type,
    )
    data = policy.data
    flat = extraction.flat_fields()
    warnings: list[str] = list(extraction.warnings)
    missing: list[str] = []

    def field_val(name: str):
        f = flat.get(name)
        return f.value if f and f.value is not None else None

    patient_name = field_val("patient_name")
    diagnosis = (claim_diagnosis_override or field_val("diagnosis") or "").strip()
    admission_raw = field_val("admission_date")
    discharge_raw = field_val("discharge_date")
    admission = parse_date(str(admission_raw)) if admission_raw else None
    discharge = parse_date(str(discharge_raw)) if discharge_raw else None
    total_billed = parse_amount(field_val("total_billed")) if field_val("total_billed") is not None else None

    effective_si = ctx.sum_insured or money(data.get("default_sum_insured", 0))
    if ctx.sum_insured is None:
        warnings.append(
            f"Sum insured not supplied by core policy; using plan default {_rupees(effective_si)} for {policy.plan_name}"
        )

    # ---- Required information checks -------------------------------------
    if not patient_name:
        missing.append("Patient name is missing from all documents")
    if not admission:
        missing.append("Admission date is missing or could not be parsed")
    if not discharge:
        missing.append("Discharge date is missing or could not be parsed")
    if admission and discharge and discharge < admission:
        missing.append("Discharge date is earlier than admission date; dates require verification")
    if not diagnosis:
        missing.append("Diagnosis is missing from all documents")
    if total_billed is None and not extraction.financial.line_items:
        missing.append("Total billed amount and itemised bill lines are both missing")
    if ctx.policy_start_date is None:
        missing.append("Policy start date is unavailable; waiting periods could not be verified")
    for extra in ctx.handler.extra_missing_information():
        missing.append(f"Claim type '{ctx.claim_type}' requires: {extra}")
    for extra in extra_missing_information or []:
        if extra and extra not in missing:
            missing.append(extra)

    # ---- Build line items ------------------------------------------------
    raw_items: list[LineItem] = list(extraction.financial.line_items)
    raw_items = ctx.handler.preprocess_items(raw_items)
    items: list[LineAdjudication] = [_new_item(i) for i in raw_items]

    if not items:
        for fname, cat in (
            ("room_charges", "room"),
            ("doctor_consultation", "doctor"),
            ("pharmacy", "pharmacy"),
            ("investigation_charges", "investigation"),
            ("procedure_charges", "procedure"),
            ("other_charges", "other"),
        ):
            amount = parse_amount(field_val(fname)) if field_val(fname) is not None else None
            if amount is not None and amount > 0:
                f = flat[fname]
                items.append(
                    _new_item(
                        LineItem(
                            description=f"{fname.replace('_', ' ').title()} (from bill summary)",
                            category=cat,
                            amount=amount,
                            source_document=f.source_document,
                            source_page=f.source_page,
                            evidence=f.evidence,
                        )
                    )
                )
    if not items and total_billed is not None and total_billed > 0:
        f = flat.get("total_billed")
        items.append(
            _new_item(
                LineItem(
                    description="Total billed amount (not itemised)",
                    category="other",
                    amount=total_billed,
                    source_document=f.source_document if f else None,
                    source_page=f.source_page if f else None,
                    evidence=f.evidence if f else None,
                )
            )
        )

    # Reconcile bill total with extracted line items without inventing data:
    # - if total exceeds itemised sum, add an explicitly labelled unallocated line
    # - if itemised sum exceeds total, it is capped later
    items_sum = sum((i.billed_amount for i in items), Decimal("0.00"))
    if total_billed is None and items:
        total_billed = items_sum
        warnings.append("Total billed amount derived as the sum of extracted line items")
    elif total_billed is not None and items and total_billed > items_sum:
        tolerance = max(Decimal("1.00"), (total_billed * Decimal("0.01")).quantize(MONEY))
        if total_billed - items_sum > tolerance:
            diff = money(total_billed - items_sum)
            tf = flat.get("total_billed")
            items.append(
                LineAdjudication(
                    description="Unallocated charges (bill total less extracted line items)",
                    category="other",
                    billed_amount=diff,
                    eligible=True,
                    rule="standard_eligible",
                    deduction=Decimal("0.00"),
                    payable=diff,
                    reason="Eligible amount not itemised on the bill; verified against extracted total",
                    source_document=tf.source_document if tf else None,
                    source_page=tf.source_page if tf else None,
                    evidence=tf.evidence if tf else None,
                    computed=True,
                    meta={"adjustments": [], "derived_from": "total_billed"},
                )
            )
            warnings.append(
                f"Bill total exceeds extracted line items by {_rupees(diff)}; added an unallocated eligible line for officer review"
            )
    if total_billed is not None and items_sum > total_billed + Decimal("1.00"):
        warnings.append("Sum of extracted line items exceeds extracted bill total; payable is capped at the bill total")

    if total_billed is None:
        total_billed = Decimal("0.00")
    total_billed = money(total_billed)
    eligible_amount = sum((i.billed_amount for i in items), Decimal("0.00"))
    if eligible_amount < total_billed and not items:
        eligible_amount = total_billed

    # ---- Global exclusions ----------------------------------------------
    exclusion_cfg = data.get("exclusions") or []
    matched_global_exclusions: list[tuple[str, str, str]] = []  # name, clause, keyword
    diagnosis_lower = diagnosis.lower()
    for ex in exclusion_cfg:
        kw = _contains_any(diagnosis_lower, ex.get("keywords", []))
        if kw:
            matched_global_exclusions.append((ex.get("name", "exclusion"), str(ex.get("clause", "")), kw))
            ctx.use_clause(str(ex.get("clause", "")) or None)

    non_payable_cfg = data.get("non_payables") or []

    def match_non_payable(description: str, category: str) -> tuple[str, str, str] | None:
        for np_item in non_payable_cfg:
            kw = _contains_any(description, np_item.get("keywords", []))
            if kw:
                return np_item.get("name", "non_payable"), str(np_item.get("clause", "")), kw
        return None

    steps: list[DeductionStep] = []
    non_payable_deduction = Decimal("0.00")
    room_rent_deduction = Decimal("0.00")
    sub_limit_deduction = Decimal("0.00")
    copay_deduction = Decimal("0.00")
    sum_insured_deduction = Decimal("0.00")
    billed_cap_deduction = Decimal("0.00")
    waiting_period_deduction = Decimal("0.00")
    allowed_categories = ctx.handler.allowed_categories()

    # ---- Step 1: exclusions and non-payable items -----------------------
    for item in items:
        if matched_global_exclusions:
            name, clause, kw = matched_global_exclusions[0]
            d = _charge_item(
                ctx, item, item.payable,
                rule=f"exclusion:{name}",
                clause=clause or None,
                reason=f"Diagnosis matches policy exclusion '{name}' (keyword: {kw})",
                mark_ineligible=True,
            )
            non_payable_deduction += d
            _step(ctx, steps, step="exclusion", rule=f"exclusion:{name}", base=item.billed_amount,
                  deduction=d, clause=clause or None,
                  explanation=f"Excluded condition '{name}' matched keyword '{kw}' in diagnosis")
            continue
        if allowed_categories is not None and item.category not in allowed_categories:
            d = _charge_item(
                ctx, item, item.payable, rule=f"claim_type:{ctx.claim_type}",
                clause=None, reason=f"Category '{item.category}' is not covered under claim type '{ctx.claim_type}'",
                mark_ineligible=True,
            )
            non_payable_deduction += d
            _step(ctx, steps, step="claim_type_exclusion", rule=f"claim_type:{ctx.claim_type}",
                  base=item.billed_amount, deduction=d, clause=None,
                  explanation=f"Category '{item.category}' excluded by claim type handler '{ctx.claim_type}'")
            continue
        np_match = match_non_payable(item.description, item.category)
        if np_match:
            name, clause, kw = np_match
            ctx.use_clause(clause or None)
            d = _charge_item(
                ctx, item, item.payable,
                rule=f"non_payable:{name}",
                clause=clause or None,
                reason=f"Non-payable item per clause {clause} ({name}; matched '{kw}')",
                mark_ineligible=True,
            )
            non_payable_deduction += d
            _step(ctx, steps, step="non_payable", rule=f"non_payable:{name}", base=item.billed_amount,
                  deduction=d, clause=clause or None,
                  explanation=f"'{item.description}' is a non-payable item ({name}) under clause {clause}",
                  details={"description": item.description, "matched_keyword": kw})

    eligible_items = [i for i in items if i.eligible]

    # ---- Step 2: room rent limit and proportionate deduction ------------
    room_cfg = data.get("room_rent") or {}
    round_to_rupee = bool(data.get("round_to_rupee", False))
    proportionate_keywords = [str(k).lower() for k in (room_cfg.get("proportionate_keywords") or [])]

    def room_limit_for(item: LineAdjudication) -> tuple[Decimal | None, str]:
        cls = str(item.meta.get("room_class") or "").lower()
        if not cls:
            desc = item.description.lower()
            cls = "icu" if ("icu" in desc or "intensive" in desc) else "normal"
        fixed_raw = room_cfg.get("icu_limit_per_day") if cls == "icu" else room_cfg.get("limit_per_day")
        pct_raw = room_cfg.get("icu_limit_pct_si_per_day") if cls == "icu" else room_cfg.get("limit_pct_si_per_day")
        limits: list[Decimal] = []
        if fixed_raw is not None:
            limits.append(money(fixed_raw))
        if pct_raw is not None and effective_si > 0:
            limits.append(money(effective_si * Decimal(str(pct_raw))))
        if not limits:
            return None, cls
        return min(limits), cls

    if ctx.handler.room_rent_limit_applies:
        room_items = [i for i in eligible_items if i.category == "room" and i.payable > 0]
        if room_items:
            stay_days: int | None = None
            if admission and discharge and discharge >= admission:
                stay_days = max(1, (discharge - admission).days)
            room_clause = room_cfg.get("clause") or "4.1"
            ctx.use_clause(room_clause)
            room_billed_total = sum((i.billed_amount for i in room_items), Decimal("0.00"))
            per_item_excess: list[tuple[LineAdjudication, Decimal, Decimal, Decimal, Decimal, str]] = []
            for item in room_items:
                qty = _num(item.meta.get("quantity"))
                rate = _num(item.meta.get("unit_rate"))
                if rate is not None and qty is not None and qty > 0:
                    days = qty
                    daily = rate
                elif rate is not None and rate > 0:
                    days = qty if qty and qty > 0 else Decimal(stay_days or max(1, int(item.billed_amount / rate)))
                    if stay_days and qty is None:
                        days = Decimal(stay_days)
                    daily = rate
                else:
                    days = qty if qty and qty > 0 else Decimal(stay_days or 1)
                    daily = item.billed_amount / days if days > 0 else item.billed_amount
                room_limit, room_cls = room_limit_for(item)
                if room_limit is not None and daily > room_limit:
                    allowed = min(item.billed_amount, money(room_limit * days))
                    excess = money(item.billed_amount - allowed)
                    per_item_excess.append((item, excess, daily, days, room_limit, room_cls))
            if per_item_excess:
                room_excess_applied = Decimal("0.00")
                used_limits = []
                for item, excess, daily, days, room_limit, room_cls in per_item_excess:
                    used_limits.append(room_limit)
                    d = _charge_item(
                        ctx, item, excess,
                        rule="room_rent_limit",
                        clause=room_clause,
                        reason=(
                            f"Room rent {_rupees(daily)}/day ({room_cls}) exceeds admissible limit "
                            f"{_rupees(room_limit)}/day for {days.normalize()} day(s); excess disallowed"
                        ),
                    )
                    room_excess_applied += d
                room_after = room_billed_total - room_excess_applied
                factor = (room_after / room_billed_total) if room_billed_total > 0 else Decimal("1")
                limit_text = ", ".join(sorted({_rupees(x) for x in used_limits}))
                _step(
                    ctx, steps, step="room_rent_limit", rule="room_rent_limit",
                    base=room_billed_total, deduction=room_excess_applied,
                    clause=room_clause,
                    explanation=(
                        f"Room rent limited to {limit_text} per day under clause {room_clause}. "
                        f"Room charges of {_rupees(room_billed_total)} reduced to {_rupees(room_after)}."
                    ),
                    details={"daily_limit": limit_text, "admissible_room_rent": str(room_after)},
                )
                proportionate_applied = Decimal("0.00")
                if room_cfg.get("proportionate", True) and ctx.handler.room_rent_proportionate_applies and factor < 1:
                    clause_p = room_cfg.get("proportionate_clause") or "4.2"
                    ctx.use_clause(clause_p)
                    if proportionate_keywords:
                        other_items = [
                            i for i in eligible_items
                            if i.category != "room" and i.payable > 0
                            and any(k in i.description.lower() for k in proportionate_keywords)
                        ]
                    else:
                        other_items = [i for i in eligible_items if i.category != "room" and i.payable > 0]
                    other_total = sum((i.payable for i in other_items), Decimal("0.00"))
                    reduction = (Decimal("1") - factor)
                    for item in other_items:
                        raw_d = item.payable * reduction
                        d = raw_d.quantize(Decimal("1"), rounding=ROUND_HALF_UP) if round_to_rupee else money(raw_d)
                        if d > 0:
                            proportionate_applied += _charge_item(
                                ctx, item, d,
                                rule="room_rent_proportionate",
                                clause=clause_p,
                                reason=(
                                    f"Proportionate reduction because room rent exceeded the admissible limit "
                                    f"(allowed {_rupees(room_after)} of {_rupees(room_billed_total)} room charges)"
                                ),
                            )
                    factor_pct = (factor * Decimal("100")).quantize(Decimal("0.01"))
                    _step(
                        ctx, steps, step="room_rent_proportionate", rule="room_rent_proportionate",
                        base=other_total, deduction=proportionate_applied, clause=clause_p,
                        explanation=(
                            f"Nursing, doctor visit, surgeon, anaesthetist and OT charges reduced proportionately "
                            f"by factor {factor_pct}% (admissible room rent / actual room rent), per clause {clause_p}."
                        ),
                        details={"factor": str(factor), "room_after": str(room_after), "room_billed": str(room_billed_total)},
                    )
                room_rent_deduction = room_excess_applied + proportionate_applied

    # ---- Step 3: disease-specific sub-limits ----------------------------
    for sub in data.get("sub_limits") or []:
        keywords = sub.get("keywords", [])
        limit = money(sub.get("limit", 0))
        if sub.get("per_eye") and any(k in diagnosis.lower() for k in ("bilateral", "both eyes", "both eye")):
            limit = limit * 2
        clause = str(sub.get("clause", "")) or None
        matched_diag = _contains_any(diagnosis, keywords)
        matched_items = [i for i in eligible_items if i.payable > 0 and _contains_any(i.description, keywords)]
        remaining_total = sum((i.payable for i in eligible_items), Decimal("0.00"))
        deduction_applied = Decimal("0.00")
        if matched_diag:
            if remaining_total > limit:
                ctx.use_clause(clause)
                deduction_applied = _allocate_proportional(
                    ctx, eligible_items, remaining_total - limit,
                    rule=f"sub_limit:{sub.get('condition', 'condition')}",
                    clause=clause,
                    reason=f"Disease-specific sub-limit of {_rupees(limit)} applies to {sub.get('condition', 'condition')}",
                )
                _step(ctx, steps, step="sub_limit", rule=f"sub_limit:{sub.get('condition', 'condition')}",
                      base=remaining_total, deduction=deduction_applied, clause=clause,
                      explanation=(
                          f"Diagnosis matches '{sub.get('condition')}'; admissible amount capped at sub-limit "
                          f"{_rupees(limit)} under clause {clause}."
                      ),
                      details={"condition": sub.get("condition"), "sub_limit": str(limit)})
        elif matched_items:
            matched_total = sum((i.payable for i in matched_items), Decimal("0.00"))
            if matched_total > limit:
                ctx.use_clause(clause)
                deduction_applied = _allocate_proportional(
                    ctx, matched_items, matched_total - limit,
                    rule=f"sub_limit:{sub.get('condition', 'condition')}",
                    clause=clause,
                    reason=f"Disease-specific sub-limit of {_rupees(limit)} applies to {sub.get('condition', 'condition')}",
                )
                _step(ctx, steps, step="sub_limit", rule=f"sub_limit:{sub.get('condition', 'condition')}",
                      base=matched_total, deduction=deduction_applied, clause=clause,
                      explanation=(
                          f"Line items match '{sub.get('condition')}'; admissible amount capped at sub-limit "
                          f"{_rupees(limit)} under clause {clause}."
                      ),
                      details={"condition": sub.get("condition"), "sub_limit": str(limit)})
        sub_limit_deduction += deduction_applied

    # ---- Step 4: waiting periods ----------------------------------------
    waiting_rejected: str | None = None
    wp_cfg = data.get("waiting_periods") or {}
    if ctx.handler.waiting_periods_apply and ctx.policy_start_date and admission:
        remaining_total = sum((i.payable for i in eligible_items), Decimal("0.00"))
        if remaining_total > 0:
            days_since_start = (admission - ctx.policy_start_date).days
            initial_days = int(wp_cfg.get("initial_days", 0) or 0)
            clause_initial = str(wp_cfg.get("clause_initial", "3.1"))
            exempt_keywords = [str(k).lower() for k in (wp_cfg.get("initial_exempt_keywords") or [])]
            accident_exempt = bool(_contains_any(diagnosis, exempt_keywords)) if exempt_keywords else False
            if initial_days > 0 and days_since_start < initial_days and not accident_exempt:
                ctx.use_clause(clause_initial)
                applied = _allocate_proportional(
                    ctx, eligible_items, remaining_total, rule="waiting_period_initial",
                    clause=clause_initial,
                    reason=f"Admission falls within the {initial_days}-day initial waiting period",
                )
                _step(ctx, steps, step="waiting_period_initial", rule="waiting_period_initial",
                      base=remaining_total, deduction=applied, clause=clause_initial,
                      explanation=(
                          f"Admission on {admission.isoformat()} is {days_since_start} day(s) after policy start "
                          f"{ctx.policy_start_date.isoformat()}, within the {initial_days}-day initial waiting period."
                      ))
                waiting_period_deduction += applied
                waiting_rejected = f"Initial waiting period of {initial_days} days has not been completed"
            if waiting_rejected is None:
                for spec in wp_cfg.get("specific") or []:
                    kw = _contains_any(diagnosis, spec.get("keywords", [])) or _contains_any(
                        " ".join(i.description for i in eligible_items), spec.get("keywords", [])
                    )
                    spec_days = int(spec.get("days", 0) or 0)
                    spec_months = int(spec.get("months", 0) or 0)
                    if spec_months > 0:
                        completion = _add_months(ctx.policy_start_date, spec_months)
                        in_waiting = admission < completion
                        period_text = f"{spec_months} months"
                        completion_text = f"; waiting period completes on {completion.isoformat()}"
                    else:
                        in_waiting = days_since_start < spec_days
                        period_text = f"{spec_days} days"
                        completion_text = ""
                    if kw and in_waiting:
                        clause_spec = str(spec.get("clause", "3.2"))
                        ctx.use_clause(clause_spec)
                        remaining_total = sum((i.payable for i in eligible_items), Decimal("0.00"))
                        applied = _allocate_proportional(
                            ctx, eligible_items, remaining_total, rule=f"waiting_period:{spec.get('condition')}",
                            clause=clause_spec,
                            reason=(
                                f"{spec.get('condition', 'Condition')} is subject to a {period_text} waiting period; "
                                f"only {days_since_start} day(s) elapsed"
                            ),
                        )
                        _step(ctx, steps, step="waiting_period_specific", rule=f"waiting_period:{spec.get('condition')}",
                              base=remaining_total, deduction=applied, clause=clause_spec,
                              explanation=(
                                  f"Condition '{spec.get('condition')}' matched keyword '{kw}'. "
                                  f"Waiting period of {period_text} not completed (elapsed {days_since_start} days"
                                  f"{completion_text})."
                              ))
                        waiting_period_deduction += applied
                        waiting_rejected = f"{spec.get('condition')} waiting period of {period_text} has not been completed"
                        break
            if waiting_rejected is None and pre_existing_conditions:
                ped_months = int(wp_cfg.get("pre_existing_months", 24) or 0)
                clause_ped = str(wp_cfg.get("clause_pre_existing", "3.2"))
                for condition in pre_existing_conditions:
                    kw = _contains_any(diagnosis, [condition]) or _contains_any(" ".join([diagnosis] + [i.description for i in eligible_items]), [condition])
                    if kw and admission < _add_months(ctx.policy_start_date, ped_months):
                        ctx.use_clause(clause_ped)
                        remaining_total = sum((i.payable for i in eligible_items), Decimal("0.00"))
                        applied = _allocate_proportional(
                            ctx, eligible_items, remaining_total, rule="waiting_period_pre_existing",
                            clause=clause_ped,
                            reason=(
                                f"Pre-existing condition '{condition}' is within the {ped_months}-month waiting period"
                            ),
                        )
                        _step(ctx, steps, step="waiting_period_pre_existing", rule="waiting_period_pre_existing",
                              base=remaining_total, deduction=applied, clause=clause_ped,
                              explanation=(
                                  f"Diagnosis matches declared pre-existing condition '{condition}'; "
                                  f"{ped_months}-month waiting period completes on {_add_months(ctx.policy_start_date, ped_months).isoformat()}."
                              ))
                        waiting_period_deduction += applied
                        waiting_rejected = f"Pre-existing disease waiting period of {ped_months} months has not been completed"
                        break

    # ---- Step 5: co-payment ---------------------------------------------
    copay_cfg = data.get("copay") or {}
    if ctx.handler.copay_applies:
        rate = ctx.handler.copay_rate(copay_cfg)
        age_min = copay_cfg.get("age_min")
        age_max = copay_cfg.get("age_max")
        copay_age = ctx.member_age
        if copay_age is None and flat.get("age") and flat["age"].value is not None:
            try:
                copay_age = int(flat["age"].value)
            except Exception:
                copay_age = None
        if not ctx.handler.copay_ignore_age:
            if age_min is not None and (copay_age is None or copay_age < int(age_min)):
                rate = Decimal("0")
            if age_max is not None and (copay_age is None or copay_age > int(age_max)):
                rate = Decimal("0")
        remaining_total = sum((i.payable for i in eligible_items), Decimal("0.00"))
        if rate > 0 and remaining_total > 0:
            clause_copay = str(copay_cfg.get("clause", "6.1"))
            ctx.use_clause(clause_copay)
            target = money(remaining_total * rate)
            applied = _allocate_proportional(
                ctx, eligible_items, target, rule="copay", clause=clause_copay,
                reason=f"Co-payment of {(rate * 100).normalize()}% applicable under the policy",
            )
            copay_deduction = applied
            _step(ctx, steps, step="copay", rule="copay", base=remaining_total, deduction=applied,
                  clause=clause_copay,
                  explanation=(
                      f"Co-payment of {(rate * 100).normalize()}% applied to the admissible amount after other deductions "
                      f"({_rupees(remaining_total)}), per clause {clause_copay}."
                  ),
                  details={"copay_rate": str(rate)})

    # ---- Step 6: sum insured cap ----------------------------------------
    remaining_total = sum((i.payable for i in eligible_items), Decimal("0.00"))
    if effective_si > 0 and remaining_total > effective_si:
        clause_si = str(data.get("sum_insured_clause", "7.1"))
        ctx.use_clause(clause_si)
        applied = _allocate_proportional(
            ctx, eligible_items, remaining_total - effective_si, rule="sum_insured",
            clause=clause_si,
            reason=f"Amount exceeds sum insured of {_rupees(effective_si)}",
        )
        sum_insured_deduction = applied
        _step(ctx, steps, step="sum_insured", rule="sum_insured", base=remaining_total, deduction=applied,
              clause=clause_si,
              explanation=(
                  f"Total admissible amount {_rupees(remaining_total)} exceeds the sum insured "
                  f"{_rupees(effective_si)}; excess disallowed per clause {clause_si}."
              ),
              details={"sum_insured": str(effective_si)})

    # ---- Step 7: billed amount cap --------------------------------------
    payable_total = sum((i.payable for i in eligible_items), Decimal("0.00"))
    if total_billed > 0 and payable_total > total_billed:
        applied = _allocate_proportional(
            ctx, eligible_items, payable_total - total_billed, rule="billed_amount_cap",
            clause=None, reason="Payable capped at the total amount billed",
        )
        billed_cap_deduction = applied
        _step(ctx, steps, step="billed_amount_cap", rule="billed_amount_cap", base=payable_total,
              deduction=applied, clause=None,
              explanation=f"Payable capped at the extracted total billed amount {_rupees(total_billed)}")

    payable = sum((i.payable for i in eligible_items), Decimal("0.00"))
    if eligible_amount <= 0:
        eligible_amount = total_billed
    payable = money(payable)
    if round_to_rupee:
        payable = payable.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    total_deductions = non_payable_deduction + room_rent_deduction + sub_limit_deduction + waiting_period_deduction + copay_deduction + sum_insured_deduction + billed_cap_deduction
    if round_to_rupee:
        # Keep the financial identity exact after whole-rupee rounding.
        total_deductions = money(eligible_amount - payable)
    else:
        # Ensure arithmetic identity holds exactly; adjust only for sub-paise residuals.
        expected_payable = money(eligible_amount - total_deductions)
        if abs(expected_payable - payable) > Decimal("0.01") and items:
            residual = money(payable - expected_payable)
            if residual > 0:
                billed_cap_deduction += residual
            total_deductions = non_payable_deduction + room_rent_deduction + sub_limit_deduction + waiting_period_deduction + copay_deduction + sum_insured_deduction + billed_cap_deduction
    payable = money(payable)

    # ---- Decision mapping ------------------------------------------------
    approve_threshold = Decimal(str(data.get("approve_threshold", 1)))
    if total_billed <= 0 and payable <= 0:
        breakdown = "query"
    elif payable <= 0:
        breakdown = "reject"
    elif payable >= total_billed * approve_threshold:
        breakdown = "approve"
    else:
        breakdown = "partial"

    if breakdown == "query":
        decision = "query"
    elif missing:
        decision = "query"
    else:
        decision = breakdown

    # ---- Policy reasoning (retrieval + optional LLM interpretation) -----
    summary_facts = (
        f"Plan: {policy.plan_name} ({policy.policy_code}, rules v{policy.version}). "
        f"Claim type: {ctx.claim_type}. Diagnosis: {diagnosis or 'unknown'}. "
        f"Admission: {admission.isoformat() if admission else 'unknown'}, "
        f"Discharge: {discharge.isoformat() if discharge else 'unknown'}. "
        f"Sum insured: {effective_si}. Total billed: {total_billed}. "
        f"Deterministic payable: {payable}. Breakdown decision: {breakdown}. "
        f"Applied clauses: {', '.join(ctx.clauses_used) or 'none'}."
    )
    reasoning = reason_about_policy(
        policy_code=policy.policy_code,
        policy_data=data,
        plan_name=policy.plan_name,
        claim_summary=summary_facts,
        clauses_used=ctx.clauses_used,
        missing_information=missing,
        provider=provider,
        index=ctx.index,
    )
    if reasoning.missing_information:
        for m in reasoning.missing_information:
            if m not in missing:
                missing.append(m)

    # ---- Explanation -----------------------------------------------------
    explanation_parts: list[str] = []
    explanation_parts.append(
        f"Plan {policy.plan_name} (rules v{policy.version}, claim type '{ctx.claim_type}'). "
        f"Total billed {_rupees(total_billed)}; sum insured {_rupees(effective_si)}."
    )
    if step_summary := [
        f"{s.step.replace('_', ' ')}: -{_rupees(s.deduction)} ({s.explanation})"
        for s in steps if s.deduction > 0
    ]:
        explanation_parts.append("Deductions applied: " + " | ".join(step_summary))
    if waiting_rejected:
        explanation_parts.append(f"Coverage declined: {waiting_rejected}.")
    explanation_parts.append(
        f"Final payable {_rupees(payable)} => {decision.upper()}"
        + (f" (deterministic breakdown: {breakdown})" if decision != breakdown else "")
        + "."
    )
    if missing:
        explanation_parts.append("Requires officer verification: " + "; ".join(missing) + ".")
    if reasoning.explanation:
        explanation_parts.append("Policy interpretation: " + reasoning.explanation)

    # ---- Fill line item citations / clauses ------------------------------
    for item in items:
        if item.clause and item.clause_citation is None:
            item.clause_citation = ctx.citation(item.clause)

    return AdjudicationResult(
        plan_code=policy.policy_code,
        plan_name=policy.plan_name,
        rules_version=policy.version,
        total_billed=total_billed,
        sum_insured=money(effective_si),
        eligible_amount=money(eligible_amount),
        non_payable_deduction=money(non_payable_deduction),
        room_rent_deduction=money(room_rent_deduction),
        sub_limit_deduction=money(sub_limit_deduction),
        copay_deduction=money(copay_deduction),
        sum_insured_deduction=money(sum_insured_deduction),
        total_deductions=money(total_deductions),
        payable_amount=payable,
        decision=decision,
        decision_breakdown=breakdown if breakdown in ("approve", "partial", "reject") else "reject",
        explanation=" ".join(explanation_parts),
        missing_information=list(dict.fromkeys(missing)),
        line_items=items,
        deduction_steps=steps,
        policy_reasoning=reasoning,
        warnings=list(dict.fromkeys(warnings)),
        trace_id=f"{policy.policy_code}:{policy.version}:{ctx.claim_type}",
    )
