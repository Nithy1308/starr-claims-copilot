"""LLM-assisted policy clause reasoning with deterministic citation verification."""
from __future__ import annotations

import logging
import re
from typing import Any

from ..providers.llm import LLMProvider, parse_json_response, safe_generate
from ..schemas import PolicyCitation, PolicyReasoning
from .index import PolicyIndex, get_policy_index

log = logging.getLogger(__name__)


def _citation_from_chunk(chunk) -> PolicyCitation:
    return PolicyCitation(
        policy_code=chunk.policy_code,
        policy_name=chunk.policy_name,
        clause=chunk.clause,
        page=chunk.page,
        quote=chunk.text[:1500],
        document=chunk.document,
    )


def reason_about_policy(
    *,
    policy_code: str,
    policy_data: dict[str, Any],
    plan_name: str,
    claim_summary: str,
    clauses_used: list[str],
    missing_information: list[str],
    provider: LLMProvider | None = None,
    index: PolicyIndex | None = None,
) -> PolicyReasoning:
    index = index or get_policy_index()
    plan_display = plan_name or policy_data.get("plan_name", policy_code)

    # 1) Deterministic retrieval of relevant clauses (always available)
    query_terms = [claim_summary, "room rent", "proportionate deduction", "co-payment", "waiting period",
                   "sub-limit", "non-payable", "exclusions", "sum insured"]
    query = " ".join(query_terms)
    retrieved = index.search(query, policy_code=policy_code, k=10)

    citations: list[PolicyCitation] = []
    seen: set[str] = set()
    for clause in clauses_used:
        cit = index.citation(policy_code, clause, fallback_name=plan_display)
        if cit and cit.clause not in seen:
            citations.append(cit)
            seen.add(cit.clause)
    for _, chunk in retrieved:
        if chunk.clause in seen:
            continue
        citations.append(_citation_from_chunk(chunk))
        seen.add(chunk.clause)
        if len(citations) >= 10:
            break
    # Keep only verified citations (quote must be sourced from index chunk)
    citations = [c for c in citations if index.verify_citation(policy_code, c.clause, c.quote) or not index.chunks]

    reasoning = PolicyReasoning(
        source="deterministic_retrieval",
        plan_matched=plan_display,
        applicable_clauses=citations,
        missing_information=list(missing_information),
        coverage_conditions=[
            "Covered expenses are subject to room rent limits, waiting periods, sub-limits, co-payment and the sum insured.",
            "Every deduction must be supported by an explicit policy clause.",
        ],
        waiting_period_notes=[
            "Initial waiting period, pre-existing disease waiting period and disease-specific waiting periods are evaluated deterministically against the policy commencement date."
        ],
        excluded_conditions=[],
        explanation="",
    )

    if provider is None or not provider.available:
        return reasoning

    # 2) Optional LLM interpretation grounded strictly in retrieved clauses
    context_lines = []
    for c in citations:
        context_lines.append(f"[{c.clause}] (page {c.page}) {c.quote}")
    system = (
        "You are a health insurance policy analyst. You interpret policy wording only. "
        "You must NOT calculate, estimate or invent any payable amount or deduction. "
        "Only rely on the supplied policy clause excerpts and claim facts. "
        "Respond with valid JSON only."
    )
    prompt = (
        "POLICY EXCERPTS:\n" + "\n\n".join(context_lines) + "\n\n"
        f"CLAIM FACTS:\n{claim_summary}\n\n"
        f"DETERMINISTICALLY APPLIED CLAUSES: {', '.join(clauses_used) or 'none'}\n\n"
        "Return JSON with keys: explanation (string, 2-4 sentences), "
        "coverage_conditions (list of strings), excluded_conditions (list of strings), "
        "waiting_period_notes (list of strings), missing_information (list of strings), "
        "cited_clauses (list of objects with 'clause' and 'quote', where quote is copied verbatim from the excerpts above)."
    )
    response = safe_generate(provider, prompt, system=system, json_mode=True, temperature=0.0, max_tokens=1800)
    if response is None:
        return reasoning
    try:
        data = parse_json_response(response.text)
        if not isinstance(data, dict):
            return reasoning
    except Exception as exc:
        log.warning("LLM policy reasoning returned invalid JSON: %s", exc)
        return reasoning

    verified: list[PolicyCitation] = []
    seen_llm: set[str] = set()
    for item in data.get("cited_clauses") or []:
        if not isinstance(item, dict):
            continue
        clause = str(item.get("clause", "")).strip()
        quote = str(item.get("quote", "")).strip()
        if not clause or not quote:
            continue
        if not index.verify_citation(policy_code, clause, quote):
            log.info("Dropping unverified LLM citation clause=%s", clause)
            continue
        chunk = index.get_clause(policy_code, clause)
        if chunk is None or clause in seen_llm:
            continue
        seen_llm.add(clause)
        verified.append(
            PolicyCitation(
                policy_code=chunk.policy_code,
                policy_name=chunk.policy_name,
                clause=chunk.clause,
                page=chunk.page,
                quote=quote,
                document=chunk.document,
            )
        )
    # Merge: used clauses first (verified from index), then LLM verified, then rest
    merged = [c for c in citations if c.clause in set(clauses_used)] + verified
    for c in citations:
        if c.clause not in {m.clause for m in merged}:
            merged.append(c)

    reasoning.source = "llm+retrieval"
    reasoning.llm_used = True
    reasoning.applicable_clauses = merged
    reasoning.explanation = _clean_text(data.get("explanation"))
    reasoning.coverage_conditions = _clean_list(data.get("coverage_conditions")) or reasoning.coverage_conditions
    reasoning.excluded_conditions = _clean_list(data.get("excluded_conditions"))
    reasoning.waiting_period_notes = _clean_list(data.get("waiting_period_notes")) or reasoning.waiting_period_notes
    llm_missing = _clean_list(data.get("missing_information"))
    reasoning.missing_information = list(dict.fromkeys(reasoning.missing_information + llm_missing))
    return reasoning


def _clean_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", value).strip()[:2000]


def _clean_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    out = []
    for item in value:
        if isinstance(item, str):
            cleaned = re.sub(r"\s+", " ", item).strip()
            if cleaned:
                out.append(cleaned[:500])
    return out[:20]
