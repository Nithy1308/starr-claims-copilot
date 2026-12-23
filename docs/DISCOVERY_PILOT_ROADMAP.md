# Discovery, Pilot Plan and Rollout Roadmap (M1)

> This document synthesises discovery from the Starr Health claims pack (60 claims, 286 documents, three policy wordings, 20-claim gold set) and the SOAP core contract. No real member data was used.

## 1. Problem discovery

### Who is affected
- **Claims officers / adjudicators** review mixed PDFs and phone photos (bills, discharge summaries, prescriptions, ID cards, lab reports). Files are unlabelled, some pages are duplicated, and some documents are inconsistent or tampered.
- **Claims operations leads** need consistent policy application, auditability and turnaround-time visibility.
- **Finance / compliance** need payable amounts that reconcile exactly, clause-level justification, and a tamper-evident audit trail.
- **Members / providers** experience delays when claims bounce back for missing or inconsistent documents.

### Observed pain points (from the pack)
1. **Document chaos**: file names do not describe content; claims mix scanned PDFs and photos, with OCR noise (`107 , 400.00`, trailing `:`, `;`, `600.60` for `600.00`), duplicate bill pages and the same invoice appearing in more than one claim.
2. **Manual, error-prone arithmetic**: room-rent limits (1%/2% of sum insured per day or fixed caps), proportionate deductions only on specified services, cataract sub-limits per eye, co-pay, non-payables, waiting periods and sum-insured caps interact; rounding to the rupee matters for matching expected payouts.
3. **Policy interpretation burden**: officers must cite clauses (3.1, 3.2, 4.1–4.3, 5.1, 5.2, 6.1, 7.4) and distinguish initial waiting vs 24-month condition-specific waiting, and fraud/inconsistency (query) from rejection.
4. **Slow legacy lookups**: member/plan/SI/start-date data lives in a SOAP core with 2–6 s responses and expiring sessions.
5. **Fraud and inconsistency**: tampered totals (printed total vs line items), impossible dates (discharge before admission), planted name/age mismatches, cross-claim duplicate invoices and within-claim duplicate pages. Duplicate pages must not be double-counted, but also must not automatically trigger a query (gold CLM007/CLM019 confirms this).
6. **Audit and explainability**: every adjustment must be explainable to an officer and traceable for audit.

### Baselines and success targets
| Metric | Manual baseline (assumed) | Pilot target | Current measured on 20-claim gold set |
|---|---|---|---|
| Decision accuracy | ~85–90% | ≥95% | **100%** (20/20) |
| Payable exact match (₹1) | — | ≥90% | **100%** (20/20) |
| Field accuracy | — | ≥95% | **99%** (99/100; one unavailable discharge date in source docs) |
| Time per claim (document handling + policy lookup) | 10–20 min | <2 min | ~12–22 s end-to-end in Docker (local OCR/rules; includes SOAP) |
| Inference cost per claim | — | <₹5 | **₹0** deterministic local pipeline (LLM optional) |
| Audit completeness | Partial | 100% staged events | 100% hash-chained audit events |

## 2. Product solution

The copilot implements the workflow end-to-end:

1. **Ingest** PDFs/images asynchronously with validation, encryption and page-level provenance.
2. **Extract** classified fields and line items deterministically; reconcile OCR noise against printed totals; deduplicate repeated bill pages; never fabricate missing values.
3. **Adjudicate deterministically** with versioned YAML rules and Decimal arithmetic: exclusions/non-payables → room limit + proportionate deduction → per-eye cataract sub-limit → initial/condition-specific waiting → co-pay → sum-insured → rounding.
4. **Detect fraud/inconsistency** and route suspicious or inconsistent claims to `query` with officer-visible flags; duplicate pages alone are informational.
5. **Officer workbench** with evidence, clause citations, deduction trace, grounded chat, override/modify actions with mandatory reasons, SOAP submission/reconciliation and analytics.
6. **Evaluate continuously** on the real 20-claim gold set and a synthetic regression suite.

## 3. Pilot plan

### Scope
- One business unit / TPA queue handling Starr Smart Health, Starr Family Floater and Starr Senior Care claims.
- Start with **read-only recommendations** (human-in-the-loop); officers confirm or override every decision.
- Return claims tagged `query` to the requesting officer/process; only officer-approved decisions are pushed to the core.

### Phases
| Phase | Duration | Activities | Exit criteria |
|---|---|---|---|
| P0 — Shadow mode | 1 week | Run copilot on historical claims; compare against officer decisions; collect discrepancy reasons and OCR failures | Decision agreement ≥95%; no false auto-payment; audit chain valid |
| P1 — Assisted review | 2 weeks | Officers see recommendations, deduction trace and flags; overrides captured as labelled feedback | ≥30% reduction in handling time; override reason capture 100%; payable error ≤₹1 for clean claims |
| P2 — Scaled assisted review | 4 weeks | Larger queue, batch/import, monitoring dashboards, SLA alerts; tune OCR preprocessing and fraud thresholds | Stable ≥98% decision accuracy on sampled audit; ≤2% unrecoverable OCR rate |
| P3 — Guarded automation | 1 week | Optional straight-through processing only for low-risk `approve/partial` claims above confidence and agreement thresholds | Zero regulator/compliance exceptions; rollback plan tested |

### Success metrics / KPIs
- Decision accuracy and payable exact-match on weekly labelled samples; mean absolute payable error.
- Straight-through-processing (STP) rate and officer override rate by plan/flag.
- Document-to-text success rate and OCR quality by source type.
- Cycle time (upload → ready) and stage latency (OCR, extraction, policy lookup, adjudication).
- Fraud flag precision/recall and query rate; false-query rate.
- Cost per claim (inference + compute) and core lookup latency.
- Audit completeness and security incidents (0).

## 4. Rollout roadmap

1. **Hardening (0–1 month)**: private deployment in India region, KMS-managed encryption keys, retention/deletion jobs, DPDP consent metadata, SSO/OIDC for officers, load test worker queue, PostgreSQL + Redis HA.
2. **Integration (1–2 months)**: production SOAP endpoints, idempotent submission and reconciliation, provider/hospital master, batch/ZIP upload, email status notifications.
3. **Intelligence expansion (2–4 months)**: layout-aware OCR/vision for handwriting and multi-column bills, Hindi/regional OCR, feedback loop from officer overrides into regression gold sets, configurable fraud thresholds.
4. **Scale (4–6 months)**: multi-tenant/plan versioning, model/prompt monitoring, drift alerts, automated re-evaluation in CI, capacity planning and cost dashboards.

## 5. Risks and mitigations
- **OCR degradation on photos** → raw-image OCR first, preprocessing fallback, vision model fallback, explicit `unreadable` rather than fabricated text.
- **Policy ambiguity** → versioned rule YAML tied to effective dates and verified clause citations; every rule change covered by gold-set regression tests.
- **Fraud false positives blocking payment** → duplicate-page signals are informational; only explicit inconsistency/suspicious signals route to `query`; officers override with reason; metrics track false-query rate.
- **Core/SOAP downtime or slow responses** → bounded retries/backoff, session renewal, local rules continue, missing policy metadata routes to query, idempotent submission.
- **Data residency and privacy** → India-resident LLM guard, deterministic local pipeline, encryption at rest, redaction of credentials/tokens, audit trail.
- **Automation risk** → human-in-the-loop in all pilot phases; guardrails on STP eligibility; rollback to assisted review.

## 6. Decision log / assumptions
- Pack gold uses **per-item proportionate deduction rounded to the nearest rupee** and classifies `approve` when payable ≥98% of billed total (configurable `approve_threshold`).
- `total_billed` uses the reconciled line-item sum when the printed total is materially tampered; the printed figure is retained for fraud evidence.
- Inconsistency/suspicious flags take priority as `query`; a `query` still carries the computed payable (which may be ₹0 if waiting/exclusion rules apply).
- Real member data is never required for local demos; all bundled data is fictional.
