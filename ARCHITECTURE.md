# Architecture — Starr Health Claims Copilot

## 1. Design goals

1. **Deterministic money and policy logic.** No LLM ever computes a payable amount or invents a claim field. All adjudication uses `Decimal` with explicit, auditable steps and verified policy citations.
2. **End-to-end traceability.** Every extracted value has a source document, page and evidence snippet. Every processing step appends hash-chained audit events. Every SOAP call is recorded (secrets redacted).
3. **Safe failure.** Missing or unreadable information produces an explicit `query` recommendation with missing-information reasons, never a guessed value. High fraud risk pauses automation. SOAP faults are classified and surfaced with their error code.
4. **Configurable rules, not code forks.** Plans and claim types are configuration; the engine is generic.
5. **Production-shaped, demo-friendly.** SQLite and an in-process worker make local startup a single command; the same code runs on PostgreSQL with dedicated workers and optional Redis via Docker Compose.

## 2. Runtime components

| Component | Responsibility |
|---|---|
| FastAPI (`app/main.py`) | REST API, SPA hosting, RBAC dependencies, upload validation, eval hook contract, lifespan startup/recovery |
| Job queue (`jobs` table, `app/pipeline.py`) | Atomic claim/lease via conditional `UPDATE`, retry with exponential backoff, stale-lease recovery |
| Worker (`app/worker.py`) | Poll loop; in-process thread in dev, standalone process in prod; startup recovery of orphaned queued/processing claims |
| Ingestion (`app/ingest.py`) | Decrypt document → PDF pages via pypdfium2 (text layer + 2× render) or image via Pillow; preprocessing; OCR routing; classification and extraction per page |
| Extraction (`app/extraction.py`) | Normalisation, Indian date/amount parsing, document classification, label/line-item extraction, cross-page aggregation with preferred-source ordering and conflict capture |
| Policy rules (`app/rules/`) | YAML rule sets loaded into versioned `PolicyRuleSet`, effective-date resolution by plan alias/policy number, claim-type handlers |
| Policy reasoning (`app/policy/`) | Pure-Python BM25 index over clause chunks with page numbers; verified citations; optional LLM interpretation constrained to retrieved sources |
| Adjudication (`app/rules/engine.py`) | Pure function `adjudicate(policy, extraction, ...)` producing line decisions, deduction steps, citations, missing info and payable |
| Fraud (`app/fraud.py`) | Pure function `detect_fraud(...)` producing coded, severity-weighted advisory flags |
| SOAP adapter (`app/soap_adapter.py`) | Envelope construction/parsing, Login/session cache, fault classification, retries, idempotency key, transaction audit |
| Workbench (`app/workbench.py`) | Officer action state machine, SOAP submit/reconcile, grounded chat, analytics |
| Security/storage (`app/security.py`, `app/storage.py`) | Fernet encryption, key management, RBAC, upload validation, SSRF-safe download, encrypted doc/page persistence |
| Audit (`app/audit.py`) | Canonical JSON hash chain per claim; verification; SOAP XML redaction |

## 3. Data model

- **claims**: identity, policy, source/network flag, status/stage/progress, claim type, pre-existing declarations, plan snapshot, extracted patient/total, recommended vs final decision/amount, fraud risk, SOAP reference/status, JSON snapshots of extraction, adjudication, fraud, reasoning, explanation, eval result and chat.
- **documents**: filename, type, size, source URL, encrypted storage path, SHA-256, processing status, error, duplicate links, page count.
- **document_pages**: per-page text/source (text layer vs OCR), rendered image path, classification + confidence, page hash, full page JSON (extraction + line items).
- **jobs**: DB-backed queue with lease (`locked_at`, `worker_id`), attempts/max attempts, `run_after` backoff, stage/progress/error.
- **audit_events**: append-only per-claim chain: `prev_hash`, `event_hash`, actor, input reference, output JSON, explanation.
- **officer_actions**: each action with before/after decision and amount, reason, actor, SOAP reference.
- **soap_transactions**: redacted request/response XML, operation, request id, HTTP status, attempt, duration, error.

SQLite is used by default; PostgreSQL is supported through `DATABASE_URL`. JSON columns hold structured snapshots so the workbench can render rich details without recomputation.

## 4. Processing pipeline (`process_claim`)

1. **Start** — set `processing`, clear prior page rows, append `processing_started`.
2. **Documents** — download pending URL documents (SSRF-safe), persist encrypted, detect within-claim duplicates, process each unique document:
   - PDF: text layer if ≥ 25 chars, else preprocess rendered image and OCR.
   - Image: EXIF transpose, render preview, preprocess (grayscale/contrast/denoise/deskew/upscale), OCR.
   - Classify page, extract fields/line items, persist `DocumentPage` rows and page images, append `document_processed` audits.
3. **Aggregation** — collect all page results, choose values by document-type preference, record conflicts, derive a total from items only when explicitly marked `method="derived"`, append one derived line for unallocated bill total differences.
4. **Policy lookup** — SOAP `GetPolicy` if enabled; record success/failure audit. On failure, infer plan from policy number when unambiguous; otherwise route to `query`.
5. **Fraud** — run `detect_fraud` with within-claim docs, cross-claim document hashes and up to 300 previous extraction summaries (duplicate invoice/amount detection).
6. **Adjudication** — run deterministic engine with rule set, sum insured, policy start date, claim type, pre-existing declarations; add extra missing information from lookup failures.
7. **Persist** — result contract (`decision`, `payable_amount`, `fields`, `fraud_flags`), snapshots, explanation, recommendation, clauses, fraud summary, and audits (`policy_reasoning`, `rules_executed`, `fraud_detected`, `recommendation_generated`, `final_status`).
8. **Failure** — if any stage raises, `run_claimed_job` records the error, schedules retry with backoff or marks failed after attempts, and appends `processing_failed`.

## 5. Adjudication engine

The engine builds an item list (extracted line items, else summary fields, else total as an un-itemised item). Items receive `LineAdjudication` records; deductions are applied via proportional allocation that distributes whole paise with largest-remainder logic so the sum of parts equals the target exactly.

Order:

1. **Exclusions** (diagnosis keywords) and **non-payables** (description keywords) — full disallowance with clause.
2. **Room rent limit** — per-day limit = min(fixed per-day cap, `limit_pct_si_per_day × sum_insured`) by room class (normal/ICU); room excess disallowed (clause 4.1). Proportionate deduction (clause 4.2) applies only to configured service keywords (nursing, doctor visit, surgeon, anaesthetist, OT), using `excess_room / billed_room`.
3. **Sub-limits** — cataract sub-limits (Smart ₹40,000 / Family ₹35,000 / Senior ₹30,000) applied per eye (×2 for bilateral) before co-pay (clause 4.3).
4. **Waiting periods** — 30-day initial waiting with accident/fracture exemptions (3.1); 24-month condition-specific waiting for cataract, inguinal hernia, knee replacement, hysterectomy and kidney stones (3.2); failure rejects payable while preserving the step trace.
5. **Co-pay** — rate by plan/age (Smart 10% aged ≥61, Family 0%, Senior 20%) on remaining admissible amount (clause 6.1); then sum-insured and billed caps.
6. **Rounding** — optional per-item proportionate deduction rounded `ROUND_HALF_UP` to the rupee and whole-rupee final payable (`round_to_rupee`); `approve_threshold` (0.98) drives approve vs partial.
6. **Sum insured cap.**
7. **Billed cap** — payable cannot exceed extracted total billed; residual sub-paise adjustments keep the arithmetic identity exact.

Decision mapping: `query` if total ≤ 0 and payable ≤ 0; else `reject` if payable ≤ 0; `approve` if payable ≥ total billed; otherwise `partial`. Any missing critical information upgrades the decision to `query`. The pipeline upgrades to `query` when fraud risk is high and the breakdown is approve/partial.

Policy reasoning is attached separately: deterministic clause retrieval over the wording corpus for clauses used (plus plan-required context), verified quotes with page numbers; optional LLM explanation is constrained to retrieved clauses.

## 6. Fraud engine

All signals are advisory with code/severity/evidence. Weights sum to a risk score: duplicate docs (low), duplicate pages (medium), cross-claim duplicate bill (high), repeated invoice (medium/high depending on hospital match), repeated amount+hospital+admission (medium), impossible/future/long dates (medium/high), total mismatch (medium/high by %/amount), patient name mismatch across docs (low–high by similarity) and vs policy (high), age mismatch (low/high) and vs policy (medium), inconsistent hospital (medium), missing critical fields (medium). Risk thresholds map score to low/medium/high. High risk prevents auto approval and routes to `query`.

## 7. SOAP integration

- Builds SOAP 1.1 envelopes with `core` namespace and sends `SOAPAction` headers.
- `parse_response` detects `Fault` regardless of HTTP status; extracts `faultstring` and `ErrorCode`; `SYSTEM_BUSY` is retryable, `SESSION_EXPIRED` triggers one session invalidation + renewal, `POLICY_NOT_FOUND`/`INVALID_REQUEST` raise immediately.
- Session is cached with expiry margin and a call counter under the server's 25-call limit; optional Redis sharing (`starr:soap:session:<hash>`) lets multiple workers reuse a token.
- Each HTTP attempt records a `SoapTransaction` with redacted XML.
- `SubmitClaimDecision` validates decision enum, quantises amount to paise, and derives a deterministic `RequestId` when not supplied. The workbench adds local idempotency in `submit_decision_to_core` and records officer actions and audit events for request/response.

## 8. Security model

- **At rest**: Fernet encryption for uploaded bytes and page PNGs. Key file generated with 0600. Raw filenames sanitised and hashed for storage paths.
- **Transport**: HTTPS core URL; outbound downloads use a fresh httpx client with timeouts and redirect validation.
- **Input**: extension allow-list, content-size limits, magic-byte validation, PDF page limit, filename sanitisation; Pydantic request validation.
- **Access**: optional API keys with role hierarchy; document/page views audited.
- **Audit**: SHA-256 over canonical JSON including previous hash; timestamps canonicalised to naive UTC to avoid SQLite round-trip drift.
- **Residency**: provider abstraction marks local/Bedrock-ap-south as India-resident; external providers blocked unless explicitly enabled.

## 9. Deployment topology

- **Single node (demo/dev)**: one uvicorn process with in-process worker and SQLite under `DATA_DIR`.
- **Compose/production baseline**: PostgreSQL for database, Redis for shared SOAP session cache, 2+ API workers with `WORKER_ENABLED=false`, one or more dedicated `python -m app.worker` containers, shared encrypted volume (or object storage with KMS in a cloud deployment), Tesseract baked into the image, optional Ollama sidecar or Bedrock `ap-south-1`.
- **Scaling**: workers coordinate via atomic job claiming in PostgreSQL; API processes are stateless except the shared volume and DB. For multi-node deployments replace local encrypted disk with encrypted object storage (SSE-KMS) while keeping the same `storage.py` interface.

## 10. Extension points

- Add a plan: new YAML under `app/rules/policies/` + wording file under `policies/`.
- Version rules: add a new YAML with the same `policy_code`, a later `effective_from` and optional `effective_to`; the loader resolves by admission date.
- Add a claim type: YAML `claim_types.handlers` entry (flags, required fields, allowed categories, `handler` name) or a Python handler class registered with `register_handler`.
- Add an LLM/OCR provider: implement `LLMProvider`/`OCRProvider` and wire into `build_provider`/`build_ocr_provider`.
