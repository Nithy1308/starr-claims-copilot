# Starr Health — AI Health Insurance Claims Processing Copilot

An end-to-end, production-minded claims processing copilot for Starr Health: secure document ingestion (PDF + scanned images), provenance-tracked field extraction, policy-grounded reasoning, **deterministic Decimal adjudication**, fraud/quality detection, a human officer workbench, append-only hash-chained audit, idempotent SOAP integration with the legacy core, and a gold-set evaluation harness.

> All data in this repository (policies, wording, sample claims, gold set) is fictional and for demonstration/testing. Never commit real member data or credentials.

**Live demo:** https://starr-claims-copilot-ysq0.onrender.com · **Eval hook:** `POST /api/eval/claims`, `GET /api/eval/claims/{claim_id}/status`

> Hosted on Render's free tier (Singapore) for evaluation; it may cold-start after inactivity. The app code keeps India data-residency guards for AI providers; do not upload real patient data.

---

## 1. What it does

1. **Ingest** one or more claim documents (PDF/JPG/PNG) asynchronously. PDFs are read from the text layer and rendered page-by-page; scanned pages and images are OCR'd with Tesseract (English + Hindi in Docker) or a local vision model. Clean images are tried first and preprocessing is a fallback, preserving clean-scan accuracy; pages with no readable text are explicitly marked `unreadable`.
2. **Extract** structured fields (`patient_name`, `admission_date`, `discharge_date`, `diagnosis`, `total_billed`, line items) deterministically from the document text. Every value carries provenance: source document, page, evidence snippet, confidence and method. Missing values are never invented.
3. **Reason over policy** using versioned YAML rule sets, effective dates and a BM25 index over policy wording with **verified clause citations** (policy, clause number, page, quote). An optional India-resident LLM only interprets wording; it never invents claim fields or computes money.
4. **Adjudicate deterministically** using `Decimal` arithmetic with explicit deduction steps and clause citations: exclusions/non-payables → room-rent daily limit + proportionate deduction → disease sub-limits → waiting periods → co-pay → sum insured → billed-amount cap. Partial paise allocation always sums exactly.
5. **Detect fraud/quality signals** (duplicates, cross-claim reuse, total mismatch, date anomalies, patient/age mismatch, missing critical fields, etc.). Signals are advisory: claims are **never auto-rejected solely on fraud**; high risk routes to officer query.
6. **Present a workbench**: dashboard, filterable queue, new-claim upload with live progress, rich claim detail (documents, extracted fields with evidence, policy reasoning, adjudication, fraud, chat, audit), officer actions with mandatory override reasons, SOAP submission and reconciliation, provider/residency status, analytics.
7. **Integrate with SOAP core**: Login session handling/renewal, retries on `SYSTEM_BUSY`, fault parsing (`POLICY_NOT_FOUND`, `INVALID_REQUEST`, `SESSION_EXPIRED`), idempotent `SubmitClaimDecision` via deterministic `RequestId`, `GetClaimStatus` reconciliation, and persisted redacted SOAP audit records.
8. **Audit everything** in a tamper-evident hash chain (`prev_hash` / `event_hash`), with a verification endpoint that detects edits.
9. **Evaluate** with a validated gold set and exact evaluation hook contract.

### Requirement coverage

| Area | Implementation |
|---|---|
| Secure ingestion | Async DB-backed job queue; MIME/extension/magic-byte validation; size/page limits; encrypted-at-rest storage; SSRF-safe remote fetch for eval URLs |
| Extraction with provenance | `app/ingest.py`, `app/extraction.py`; page rendering + OCR fallback; conflict tracking; derived totals marked as derived |
| Policy grounding | `app/policy/index.py` (BM25), `app/policy/reasoner.py`, `policies/*_wording.txt`, verified citations |
| Deterministic adjudication | `app/rules/engine.py` (`Decimal`, `ROUND_HALF_UP`, step trace, citations) |
| Fraud detection | `app/fraud.py` (12+ advisory signals with severity/evidence) |
| SOAP integration | `app/soap_adapter.py` (sessions, retries, idempotency, fault handling, audit) |
| Configurable rules + handlers | `app/rules/policies/*.yaml`, `app/rules/loader.py`, `app/rules/handlers.py`; add plan or claim type without touching engine |
| Workbench | `app/static/index.html` + `/api/*` |
| Audit + analytics + eval | `app/audit.py`, `app/workbench.py`, `evals/run_evals.py`, `/api/eval/claims` |
| Bonuses | Grounded officer chat, RBAC, encryption at rest, SOAP credential redaction, SSRF protection, India data-residency guard, optional Redis session sharing, imports/analytics, Docker Compose |

---

## 2. Architecture at a glance

```
 Browser (vanilla JS SPA)
        │  JSON / multipart
        ▼
 FastAPI app  ───────────────────────────────────────────────┐
  /api/claims, /api/claims/{id}/..., /api/eval/claims, ...    │
  RBAC, upload validation, eval hook contract                 │
        │ enqueue job                                         │
        ▼                                                     │
 DB-backed job queue (jobs table; SQLite dev / PostgreSQL)    │
        │ claim_next_job (atomic lease + retries)             │
        ▼                                                     │
 Worker (in-process thread or `python -m app.worker`)         │
  download URLs (SSRF checks) → decrypt docs → parse PDF      │
  → render pages → OCR if needed → classify → extract fields  │
  → fraud signals → SOAP GetPolicy → resolve rule set         │
  → BM25 policy retrieval + verified citations                │
  → deterministic adjudication → persist result + audit chain │
        │                                                     │
        ├── encrypted documents/pages on disk (Fernet)        │
        ├── SoapAdapter → Starr core SOAP 1.1                 │
        └── officer actions → final decision → SOAP push      │
                                                              │
 Optional: Redis shared SOAP session cache ◄──────────────────┘
```

Key modules:

- `app/main.py` — FastAPI routes, lifecycle, in-process worker startup.
- `app/pipeline.py` — claim registration, job queue, ingestion, policy lookup, reasoning, fraud, adjudication, persistence.
- `app/rules/engine.py` — pure deterministic adjudication.
- `app/rules/policies/*.yaml` — versioned, effective-dated plan rules.
- `app/fraud.py` — advisory detection engine.
- `app/soap_adapter.py` — SOAP transport and session management.
- `app/workbench.py` — officer actions, SOAP submit/reconcile, chat, analytics.
- `app/security.py`, `app/audit.py`, `app/storage.py` — security primitives, audit chain, encrypted storage.
- `app/providers/llm.py`, `app/providers/ocr.py` — provider abstractions with India data-residency guard.

More detail: [`ARCHITECTURE.md`](ARCHITECTURE.md).

---

## 3. Quick start

### Local (Python 3.10+)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt   # or requirements.txt for runtime only
cp .env.example .env                  # recommended; sets EVAL_HOOK_ENABLED=true

uvicorn app.main:app --reload --port 8000
```

Open <http://localhost:8000> for the workbench and <http://localhost:8000/docs> for OpenAPI.

Optional separate worker (production / horizontal scaling):

```bash
WORKER_ENABLED=false uvicorn app.main:app --host 0.0.0.0 --port 8000
python -m app.worker
```

Generate sample claim PDFs:

```bash
python scripts/generate_sample_claim.py --out samples
```

Then either use the workbench **New Claim** tab or:

```bash
curl -X POST http://localhost:8000/api/claims \
  -F policy_number=POL-SMART-001 -F claim_id=DEMO-001 \
  -F files=@samples/bill.pdf -F files=@samples/discharge_summary.pdf
```

### Docker Compose (app + worker + PostgreSQL + Redis)

```bash
docker compose up --build -d
# Workbench: http://localhost:8000  (if port 8000 is busy: APP_PORT=8010 docker compose up --build -d)
docker compose logs -f app worker
```

The compose stack runs PostgreSQL for claims/jobs/audit, Redis for optional shared SOAP session tokens, two API workers, and a dedicated claim-processing worker. Data/documents live in the `appdata` volume. Tesseract is installed in the image for scanned documents.

### Configuration

All settings are environment variables (see `.env.example` and `app/config.py`). Highlights:

| Variable | Default | Purpose |
|---|---|---|
| `DATA_DIR` | `./data` | SQLite DB (when `DATABASE_URL` empty), encrypted docs/pages, generated key |
| `DATABASE_URL` | SQLite | PostgreSQL URL in production |
| `REDIS_URL` | empty | Optional Redis for shared SOAP session tokens |
| `WORKER_ENABLED` | `true` | In-process worker thread in the API process |
| `EVAL_HOOK_ENABLED` | `false` | Enables the mandatory evaluation endpoints (`.env.example`/compose set `true`) |
| `AUTH_ENABLED` / `*_API_KEY` | `false` | RBAC via `X-API-Key` (viewer < officer < admin) |
| `LLM_PROVIDER` | `none` | `none`, `local` (Ollama), `openai_compatible`, `bedrock` (`ap-south-1`), `anthropic` |
| `ALLOW_NON_INDIA_AI` | `false` | Non-India providers are refused unless explicitly set `true` |
| `OCR_PROVIDER` | `auto` | `auto`, `none`, `tesseract`, `local_vision` |
| `CORE_URL` etc. | sandbox | SOAP core endpoint/credentials/flags |
| `ENCRYPTION_KEY` | generated | Fernet key; if unset a key is generated at `DATA_DIR/.encryption_key` |

**Note on evaluation hook default:** `EVAL_HOOK_ENABLED` defaults to `false` in `app/config.py`; set it to `true` (as `.env.example` does) to expose `/api/eval/claims`. When disabled those endpoints return `404`.

---

## 4. Mandatory evaluation hook contract

Enabled when `EVAL_HOOK_ENABLED=true`.

### Submit

`POST /api/eval/claims`

```json
{
  "claim_id": "EVAL-001",
  "policy_number": "POL-SMART-001",
  "files": ["https://example.com/bill.pdf", "https://example.com/discharge.pdf"],
  "network": true
}
```

Response (HTTP 200):

```json
{"status_url": "/api/eval/claims/EVAL-001/status"}
```

- URLs are validated synchronously for scheme/extension and downloaded asynchronously by the worker. Downloads enforce SSRF protection (public IPs only, max 3 redirects, 50 MB limit). If `network` is `false`, URL files are not fetched and the claim is processed from any already-available documents (it will typically require review).
- Submitting an existing `claim_id` is idempotent and returns the existing claim's status URL.

### Poll

`GET /api/eval/claims/{claim_id}/status`

```json
{
  "status": "ready",
  "result": {
    "decision": "query",
    "payable_amount": 45833.33,
    "fields": {
      "patient_name": "Priya Sharma",
      "admission_date": "2026-01-20",
      "discharge_date": "2026-01-23",
      "diagnosis": "Acute Appendicitis",
      "total_billed": 56000
    },
    "fraud_flags": []
  }
}
```

- `status` is one of `queued`, `processing`, `ready`, `failed`; `result` is `null` until ready.
- `decision` is one of `approve`, `partial`, `reject`, `query`.
- `fraud_flags` is a list of string signal codes (e.g. `DUPLICATE_BILL_CROSS_CLAIM`, `TOTAL_MISMATCH`, `PATIENT_NAME_MISMATCH`).
- Unknown claim ids return `404`.
- Field keys/type: `total_billed` is numeric; dates are ISO `YYYY-MM-DD`; unavailable values are `null`.

The same result is also available on the workbench endpoint `GET /api/claims/{claim_id}/status`, and the full claim detail at `GET /api/claims/{claim_id}`.

---

## 5. Workbench & API reference

### HTTP API

| Method | Path | Role | Purpose |
|---|---|---|---|
| GET | `/healthz` | public | Liveness/readiness |
| GET | `/` | public | Workbench SPA |
| POST | `/api/claims` | officer | Multipart upload: `files[]`, `policy_number`, optional `claim_id`, `claim_type`, `pre_existing_conditions` |
| GET | `/api/claims` | viewer | List/filter claims (`status`, `decision`, `fraud_risk`, `q`, `limit`, `offset`) |
| GET | `/api/claims/{id}/status` | viewer | Queue status/progress + result when ready |
| GET | `/api/claims/{id}` | viewer | Full detail: docs/pages, fields+evidence, adjudication, fraud, reasoning, explanation, actions, SOAP, chat |
| POST | `/api/claims/{id}/actions` | officer | `approve`, `reject`, `override`, `modify_amount`, `request_info`, `submit_soap` (reason required for override/modify/request_info/reject) |
| POST | `/api/claims/{id}/reconcile` | officer | Fetch `GetClaimStatus` from core and reconcile record |
| POST | `/api/claims/{id}/requeue` | officer | Re-run processing for a finished/failed claim |
| POST | `/api/claims/{id}/chat` | viewer | Grounded Q&A with policy citations (deterministic, optional LLM) |
| GET | `/api/claims/{id}/audit` | viewer | Ordered audit events + hash-chain verification result |
| GET | `/api/claims/{id}/documents/{doc_id}/file` | viewer | Original document (decrypted; access audited) |
| GET | `/api/claims/{id}/documents/{doc_id}/pages/{n}/image` | viewer | Rendered page image (for viewer/evidence) |
| GET | `/api/analytics` | viewer | Operational dashboard + analytics metrics |
| GET | `/api/providers` | viewer | Active LLM/OCR provider, availability and data-residency policy |
| GET | `/api/soap/transactions` | viewer | Redacted SOAP call audit (optionally by `claim_id`) |
| POST/GET | `/api/eval/claims`, `/api/eval/claims/{id}/status` | — | Mandatory evaluation hook contract |

When `AUTH_ENABLED=true`, pass `X-API-Key` (roles: viewer/officer/admin) and optionally `X-Officer` for the actor display name. With auth disabled (demo default) the actor is `officer@local` with officer rights.

### Claim lifecycle

`queued → processing (documents → policy_lookup → completed) → ready` (or `failed`).

Results recorded at `ready` include the **recommended** decision; an officer action sets the **final** decision (`final_decision`, `final_payable`, `final_status`). The claim is not pushed to the core until an officer explicitly submits it (or calls `submit_soap`).

### Adjudication order and rules (from the official policy wordings)

Rules live in versioned, effective-dated YAML: `app/rules/policies/{smart,family,senior}.yaml`. Policy wording clauses are indexed with BM25 for verified citations.

1. **Exclusions / non-payables** — clause 5.1 non-payables (admission kit, toiletries, attendant charges, documentation charges, gloves, diet charges for attendant, telephone charges, cosmetic charges) and clause 5.2 exclusions (cosmetic treatment, self-inflicted injury, treatment outside India).
2. **Room rent limit** (clause 4.1) — Smart: 1% of sum insured per day normal / 2% ICU; Family: ₹6,000 normal / ₹12,000 ICU; Senior: ₹5,000 normal / ₹10,000 ICU. Hotel/room excess is disallowed.
3. **Proportionate deduction** (clause 4.2) — only where room limit was exceeded and only on specified eligible services (nursing, doctor visit, surgeon, anaesthetist, OT charges): factor `excess_room / billed_room` applied to matched services. Pharmacy, diagnostics, consumables, implants and non-payables are protected.
4. **Cataract sub-limit** (clause 4.3) — Smart ₹40,000, Family ₹35,000, Senior ₹30,000, applied **per eye** (bilateral claims ×2) and before co-pay.
5. **Waiting periods** (clauses 3.1/3.2) — 30-day initial illness waiting with accident/trauma/fracture exemptions; 24-month condition-specific waiting for cataract, inguinal hernia, knee replacement, hysterectomy and kidney stones. Failure rejects the payable while keeping the step trace.
6. **Co-pay** (clause 6.1) — Smart 10% for members aged ≥61; Family 0%; Senior 20% on the remaining admissible amount. **Change request (rules v2025.2):** daycare claims attract a flat 10% co-pay across all three plans regardless of age (`copay.by_claim_type.daycare`, `copay_ignore_age: true`).
7. **Sum insured cap** (clause 1.3) and billed-amount cap.
8. **Rounding** — when `round_to_rupee: true`, per-item proportionate deduction is rounded `ROUND_HALF_UP` to the rupee and final payable is a whole rupee. `total_billed − total_deductions == payable_amount` and line-item payables sum to the total.

`approve_threshold: 0.98` classifies a claim as `approve` when payable is at least 98% of total billed (matching pack gold semantics), otherwise `partial`; `reject` gives ₹0; `query` sends the claim to an officer.

**Query precedence:** missing critical information, impossible/future dates, tampered total (`stated_total_billed` vs line-item sum), patient/age mismatch, inconsistent hospital details, cross-claim duplicate invoices and other suspicious/inconsistency signals escalate the decision to `query` (even if the computed base outcome was approve/partial/reject), preserving the computed payable for officer context. Within-claim duplicate pages are deduplicated from totals and reported as `duplicate_page` without forcing a query (gold CLM007/CLM019); claims are never rejected solely on fraud signals.

**OCR reconciliation:** extraction deduplicates repeated bill pages by invoice number/content hash, repairs small OCR digit noise against room headers and printed totals, accepts spaced thousands/trailing punctuation (`107 , 400.00`, `Pharmacy ; 7,000.00`, `Room rent 4,500.00 :`), and uses the itemised sum as `total_billed` only when the printed total differs materially (retaining the printed figure as `stated_total_billed` for fraud evidence).

**Adding a plan**: add `app/rules/policies/<plan>.yaml` (new version file with `effective_from` for changes) and a wording file under `policies/`. **Adding a claim type**: add an entry under `claim_types.handlers` in the YAML (flags such as room-rent applicability, co-pay, waiting periods, required fields, allowed categories, handler name) or register a Python handler with `register_handler`. No engine changes required.

### Fraud / quality signals

Advisory flags include: duplicate document within claim, duplicate page content, duplicate/cross-claim bill, repeated invoice number, repeated claim amount/hospital/admission, impossible or future dates, excessive stay length, total vs line-item mismatch, patient name mismatch across documents or against the policy member, age mismatch across documents or against the policy record, inconsistent hospital names, missing critical fields. Each flag has code, title, severity, explanation and evidence. Risk level aggregates severities (`low`/`medium`/`high`).

---

## 6. SOAP core integration

The adapter targets the inspected contract:

- Endpoint: `https://d1zpa9eaxy19y4.cloudfront.net/core` (override with `CORE_URL`), SOAP 1.1 envelope, namespace `http://starrhealth.example/core/v1`, `SOAPAction` header.
- Operations: `Login(Username, Password) → SessionToken, ExpiresInSeconds`; `GetPolicy(SessionToken, PolicyNumber) → Policy(...)`; `SubmitClaimDecision(SessionToken, ClaimId, Decision, PayableAmount, Remarks, RequestId) → ReferenceNumber, Status`; `GetClaimStatus(SessionToken, ClaimId) → Status, ReferenceNumber, PayableAmount`.
- Faults: `SESSION_EXPIRED` (session invalidated + one renewal attempt), `SYSTEM_BUSY` (bounded exponential backoff retries), `POLICY_NOT_FOUND` and `INVALID_REQUEST` (non-retryable). SOAP faults returned with HTTP 500 are parsed before being treated as transport errors.
- Session tokens are cached per adapter (proactive renewal before the 5-minute expiry and before the server's 25-call limit); when `REDIS_URL` is configured, tokens are shared between workers via Redis with an in-memory fallback.
- `SubmitClaimDecision` uses a deterministic `RequestId` derived from `(claim_id, decision, payable_amount, remarks)`; duplicate officer submissions are prevented locally (`already_submitted: true`) and are safe to retry at the core.
- SOAP transactions (endpoint, operation, request id, status, timing, attempt, error) are persisted; XML is redacted before storage (`Username`, `Password`, `SessionToken` → `[REDACTED]`).
- If core lookup fails or is disabled, the plan can be inferred from the policy number when unambiguous (e.g. `POL-SMART-001`). Without a policy start date, waiting periods cannot be verified and the claim is routed to `query` with an explicit missing-information reason.

Try it against the sandbox:

```bash
python scripts/soap_smoke.py --policy POL-001 --claim SMOKE-001
python scripts/soap_smoke.py --claim SMOKE-001 --decision query --amount 0 --submit
```

`POL-001` and unknown policies return a `POLICY_NOT_FOUND` fault from the sandbox, which the adapter surfaces as a clean non-retried error and audits.

---

## 7. Security, privacy & data residency

- **Encryption at rest**: uploaded documents and rendered page images are encrypted with Fernet (AES-128-CBC + HMAC). The key comes from `ENCRYPTION_KEY` or is generated at `DATA_DIR/.encryption_key` (mode 0600).
- **Upload validation**: extension allow-list, size limit, PDF magic bytes, image magic bytes; filename sanitization; page-count limits.
- **SSRF protection**: remote eval URLs must be `http/https`, have an allowed extension, contain no credentials, resolve only to public IPs, and redirects are re-validated (max 3).
- **RBAC**: viewer/officer/admin via `X-API-Key`; officer actions enforce role; override/modify/request_info/reject require a written reason.
- **Audit trail**: append-only, hash-chained; `GET /api/claims/{id}/audit` verifies the chain and reports tampering. SOAP credentials/tokens are redacted before storage.
- **AI data residency**: local/Ollama and Amazon Bedrock (`ap-south-1` default) are treated as India-resident. `openai_compatible` and `anthropic` are blocked unless `ALLOW_NON_INDIA_AI=true` is explicitly set. The `/api/providers` endpoint exposes the active provider, region and policy state. When no provider is configured, the system runs fully deterministically (All core and fraud logic works without any LLM).
- **LLM guardrails**: claim fields are extracted deterministically; LLM output is only used for optional wording interpretation/chat and every proposed clause citation is verified against the retrieved corpus before being stored.

---

## 8. Testing and evaluation

```bash
python -m pytest -q              # 53 tests: real rules, extraction/OCR regressions, fraud, SOAP, API, eval contract, security, audit
python -m evals.run_evals        # synthetic gold-set evaluation -> evals/reports/{report.json,report.csv,dashboard.html}
```

The synthetic gold set (`evals/gold_set.py`, 17 cases) covers real-policy approvals, room limit + proportionate deduction, non-payables, waiting periods, per-eye cataract sub-limit, co-pay by plan/age, sum-insured cap, missing information, daycare claim type with age-independent 10% co-pay across all three plans, duplicate document/page, total mismatch, cross-claim duplicate and name mismatch. Current result:

```
Decision accuracy : 100.0%
Payable accuracy  : 100.0%
Field accuracy    : 100.0% (10 checks)
Fraud flags       : precision 1.00, recall 1.00, F1 1.00
```

**Real claims-pack evaluation (Docker end-to-end, SOAP live, 20-claim gold set):**

```bash
# inside the built image (or run evals/run_pack.py with OCR_PROVIDER=tesseract):
python -c "import sys,runpy; sys.path.insert(0,'/app'); sys.argv=['run_pack','--pack','/pack','--limit','20','--out','/out/pack_report.json','--no-fail']; runpy.run_path('/app/evals/run_pack.py', run_name='__main__')"
```

Latest verified result: **decision 20/20 (100%)**, **payable 20/20 (100%)**, **fields 99/100 (99%; the one miss is CLM016's discharge date, which is absent from the source documents)**. The pack runner additionally reports per-field precision/recall/F1, payable MAE/max error, latency per claim and per stage (from the audit trail), processing success rate, cost per claim (₹0 deterministic baseline) and fraud flags. The harness writes JSON/CSV/HTML and supports `--fail-under`.

---

## 9. Project structure

```
app/
  main.py              FastAPI app and routes
  pipeline.py          Claim registration, job queue, async processing stages
  worker.py            Worker loop / separate process entry point
  extraction.py        Deterministic classification and field/line-item extraction
  ingest.py            PDF/image decoding, rendering, OCR routing
  fraud.py             Fraud/quality detection
  workbench.py         Officer actions, SOAP submission, reconciliation, chat, analytics
  soap_adapter.py      SOAP 1.1 adapter, sessions, retries, idempotency
  audit.py             Hash-chained audit trail + SOAP redaction
  security.py          Encryption, RBAC, upload validation, SSRF-safe downloads
  storage.py           Encrypted document/page storage
  schemas.py           Pydantic models (API, extraction, adjudication, eval contract)
  db.py                SQLAlchemy models and session helpers
  config.py            Environment settings
  providers/           LLM and OCR provider abstractions
  rules/               Rule loader, claim-type handlers, versioned YAML plan rules
  policy/              Policy wording index (BM25) and citation-verified reasoner
  static/index.html    Vanilla JS workbench SPA
policies/              Policy wording corpus (clauses with page breaks)
evals/                 Gold set, runner, generated reports
tests/                 Pytest suite
scripts/               Sample document generator and SOAP smoke script
docs/                  EVAL_CONTRACT.md, DISCOVERY_PILOT_ROADMAP.md (M1), AI_USAGE_LOG.md
```

---

## 10. Assumptions, limits & production next steps

- **OCR**: Tesseract is invoked when installed; `LOCAL_VISION` uses an Ollama vision model. Without either, scanned pages are explicitly marked unreadable and the claim routes to `query` — no fabricated text. For printed-text PDFs extraction is fully deterministic and does not need OCR or an LLM.
- **SOAP sandbox**: the service contract was validated live (Login + fault handling). The sandbox has a limited set of valid policy numbers; use a real policy number from the sandbox for a complete GetPolicy path.
- **Job queue**: database-backed with atomic leases, retries/backoff and startup recovery. Redis is optional and only used for sharing SOAP session tokens across workers.
- **Document formats**: text-layer PDFs of printed bills/summaries extract reliably; handwriting, multi-column tables and unusual layouts may need layout-aware parsing or a vision model.
- **India compliance**: encryption at rest, data-residency guard, redaction and audit are implemented; for real production add KMS-managed keys, retention/deletion jobs, DPDP consent records, and formal penetration testing.
- **Suggested next enhancements**: PDF/A and ZIP upload bundles, multi-claim batch upload, hospital empanelment checks, configurable fraud score thresholds per plan, OCR confidence calibration, and SSO/OIDC for officer auth.

---

## 11. Feature status

| Requirement | Status | Evidence |
|---|---|---|
| M1 Discovery, pilot plan, roadmap | Done | [`docs/DISCOVERY_PILOT_ROADMAP.md`](docs/DISCOVERY_PILOT_ROADMAP.md) |
| M2 Secure ingestion + OCR/vision | Done | Async queue, encryption, raw-first OCR with fallback, Hindi+English Tesseract in Docker, `unreadable` handling |
| M3 Provenance-tracked extraction | Done | Field/page/evidence/confidence provenance; OCR reconciliation + duplicate-page exclusion; 99/100 gold fields |
| M4 Policy-grounded deterministic adjudication | Done | Versioned YAML rules for all 3 plans, verified clause citations, Decimal steps, per-eye sub-limit, co-pay, waiting periods |
| M5 Fraud/inconsistency + officer workbench | Done | Advisory flags, query precedence, override reasons, grounded chat, analytics, hash-chained audit |
| M6 SOAP integration | Done | Live GetPolicy, retries/session renewal, idempotent SubmitClaimDecision, reconciliation, redacted audit |
| G1 Evaluation metrics | Done | `evals/run_pack.py`: decision/payable/field metrics, MAE, F1, ∂ latency/stage, cost/claim |
| G2 Robustness/regressions | Done | 53 tests incl. pack OCR/name-noise/duplicate/total-mismatch regressions; graceful degraded paths |
| Bonuses | Partial | Grounded chat, RBAC, encryption, SSRF/residency guards, Hindi OCR package; deployment target pending external account |
| M7 Change request | Done | Daycare claim type + age-independent 10% co-pay across all plans, rules v2025.2, CHANGELOG entry, updated tests/evals |

## 12. Changelog

See [`CHANGELOG.md`](CHANGELOG.md).
