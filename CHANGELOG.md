# Changelog

## 2026-12-24 — Change request: daycare claim type and age-independent co-pay

- **New claim type:** `daycare` for same-day procedures (selectable in the workbench upload form). No inpatient room-rent limit or proportionate deduction applies; waiting periods still apply.
- **New co-pay rule:** 10% co-pay on daycare claims across **Smart, Family and Senior**, regardless of member age (`copay.by_claim_type.daycare: 0.10` with `copay_ignore_age: true`). Existing standard-claim co-pay rules are unchanged.
- Versioned plan rules bumped to `2025.2`; the engine now supports claim-type-level `copay_ignore_age` without code changes for further claim types.
- Updated eval harness/gold set with three daycare co-pay cases (Smart/Family/Senior) and unit tests covering room-rent exclusion and age-independent co-pay.
- **OCR regression fix:** prefer the dedicated `eng` Tesseract model for English documents and ignore stray Devanagari characters from the combined model; `eng+hin` is used only as fallback for non-English pages. This restores CLM001 payable extraction (total ₹51,950 → ₹51,300 approve) and halves OCR work on English claims.

## 2026-12-23 — Real policy alignment, OCR resilience and evaluation metrics

- Rewrote `app/rules/policies/{smart,family,senior}.yaml` to match the official policy wordings: room limits (Smart 1%/2% SI, Family ₹6k/₹12k, Senior ₹5k/₹10k), clause 4.2 proportionate services only, per-eye cataract sub-limit (₹40k/₹35k/₹30k), 24-month specific waiting, Smart co-pay aged ≥61, non-payables/exclusions, `round_to_rupee` and `approve_threshold: 0.98`.
- Extraction: spaced-thousands/trailing-punctuation amount parsing, room-header reconciliation, sub-rupee line repair against printed totals, printed-vs-itemised total reconciliation (`stated_total_billed`), duplicate bill page exclusion, diagnosis punctuation cleanup, hospital header filtering, OCR-variant patient name tolerance (0.78 threshold) to avoid false name mismatches.
- OCR ingestion: use clean rendered/raw images first, preprocessing only as fallback; this fixed Tesseract misreads (missed non-payables, corrupted digits) and matches pack gold. Added `tesseract-ocr-hin` to the Docker image for Hindi support.
- Fraud/pipeline: query-trigger flags now escalate any base decision (including reject) to `query`, preserving computed payable; canonical fraud flag mapping; total mismatch uses stated total.
- Evaluation: `evals/run_pack.py` now reports per-field precision/recall/F1, payable MAE/max error, latency per claim/stage from the audit trail, processing success rate and cost per claim; `evals/gold_set.py` and tests updated for real rules (51 tests passing).
- Verified Docker end-to-end on the 20-claim gold set: decision 20/20, payable 20/20, fields 99/100 (CLM016 discharge date absent from source docs).
- Added `docs/DISCOVERY_PILOT_ROADMAP.md` (M1) and `docs/AI_USAGE_LOG.md`; updated README/ARCHITECTURE feature status and rule documentation.


All notable changes to the Starr Health Claims Copilot are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions use semantic versioning.

## [1.0.0] - 2026-12-22

### Added
- FastAPI backend with a complete claims workbench API, RBAC hooks, health check and Swagger docs.
- Asynchronous processing through a database-backed job queue with atomic leases, retries/backoff, startup recovery and optional separate worker process.
- Document ingestion for PDF (text layer + rendered pages) and images, with Tesseract/local-vision OCR routing, preprocessing (EXIF, deskew, denoise, contrast, upscale) and encrypted storage.
- Deterministic extraction with Indian date/amount formats, document classification, line-item parsing, cross-page aggregation, conflict capture, derived/unallocated item handling and per-field provenance.
- Versioned, effective-dated YAML policy rules for Smart, Family and Senior plans, plus claim-type handlers (standard and day-care).
- Pure-Python BM25 policy wording index with verified clause citations and optional LLM reasoning constrained to retrieved sources.
- Deterministic `Decimal` adjudication engine: exclusions/non-payables, room-rent limit + proportionate deduction, sub-limits, initial/condition/pre-existing waiting periods, co-pay, sum-insured and billed caps, with exact paise allocation and full deduction trace.
- Fraud/quality engine with duplicate, cross-claim, invoice, amount, date, total-mismatch, name/age mismatch, hospital inconsistency and missing-field signals; high risk routes to query and never auto-rejects.
- SOAP 1.1 adapter for Login, GetPolicy, SubmitClaimDecision and GetClaimStatus with session caching/renewal, `SYSTEM_BUSY` retries, fault parsing from HTTP 500, deterministic idempotency keys, optional Redis session sharing, transaction audit and credential redaction.
- Mandatory evaluation hook contract: `POST /api/eval/claims` and `GET /api/eval/claims/{id}/status` with SSRF-safe remote file downloads.
- Append-only SHA-256 hash-chained audit trail with verification endpoint and tamper detection.
- Officer workbench (vanilla JS SPA): dashboard, queue filters, upload/polling, claim detail tabs (overview, documents with page viewer/evidence, policy, adjudication, fraud, grounded chat, audit), override/modify/request-info/reject/submit-SOAP actions, reconciliation, provider and SOAP status, analytics.
- Grounded officer chat using stored claim context and verified policy clauses, with optional LLM summarisation over compact claim context.
- Security: Fernet encryption at rest, upload validation, SSRF protection, RBAC (viewer/officer/admin), India data-residency guard for LLM providers.
- Gold-set evaluation harness with 14 labelled cases and JSON/CSV/HTML reports (100% decision, payable and field accuracy on the bundled set).
- Test suite: 45 tests covering rules, extraction, fraud, SOAP, API, eval contract, security and audit.
- Dockerfile (Tesseract included, non-root user, healthcheck) and Docker Compose stack (PostgreSQL, Redis, API, worker).
- Project docs: README, architecture notes, `.env.example`, Makefile, CI workflow, sample document generator and SOAP smoke script.

### Fixed during development
- SQLAlchemy relationship mismatch between `Claim.audit_events` and `audit_events.claim_id` resolved with a proper foreign key.
- Audit hash verification mismatch caused by timezone-aware timestamps round-tripping as naive datetimes in SQLite; timestamps are now canonicalised to naive UTC for hashing and verification.
- Waiting-period disallowance was not included in `total_deductions`, breaking the arithmetic identity; added a waiting-period deduction accumulator.
- Room-rent field extraction previously captured the quantity token instead of the trailing amount; labelled amounts now use the last amount on the line.
- Patient-name extraction no longer includes trailing inline labels such as `Age /`; name splitting handles `Age / Sex` and similar inline labels.
- SOAP faults returned with HTTP 500 (`POLICY_NOT_FOUND`) were previously retried as transport errors; faults are now parsed and classified before retry decisions.
- Worker attempt counter was double-incremented on claim acquisition; attempts are refreshed from the persisted job row.
- Day-care claim type was falling back to standard handling; added explicit handler configuration to all plan YAML files.
- Removed duplicate schema field, unused imports and deprecated inline regex flags in extraction label matching.

### Known limitations
- Handwritten and complex multi-column documents rely on OCR/vision quality; without Tesseract or a local vision model, scanned pages are explicitly unreadable.
- The SOAP sandbox exposes a limited set of valid policies; unknown numbers return `POLICY_NOT_FOUND`.
- Redis is optional and used only for shared SOAP session tokens; the job queue itself is database-backed.
