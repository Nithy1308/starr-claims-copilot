# Evaluation Hook Contract (Quick Reference)

Enable with `EVAL_HOOK_ENABLED=true`. Disabled endpoints return `404`.

## POST `/api/eval/claims`

Request JSON:

```json
{
  "claim_id": "string",
  "policy_number": "string",
  "files": ["https://.../file.pdf", "https://.../page.jpg"],
  "network": true
}
```

Response:

```json
{"status_url": "/api/eval/claims/{claim_id}/status"}
```

Notes:
- `files` entries must be `http(s)` URLs ending in `.pdf`, `.jpg`, `.jpeg` or `.png` (validation errors → `422`).
- Downloads happen asynchronously in the worker with SSRF protection (public IPs only; max 3 redirects; 50 MB limit). Set `network=false` to skip downloads.
- `claim_id` is idempotent: resubmitting an existing id returns its status URL without creating a new claim.

## GET `/api/eval/claims/{claim_id}/status`

Response while running:

```json
{"status": "queued", "result": null}
```

Response when complete:

```json
{
  "status": "ready",
  "result": {
    "decision": "partial",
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

- `status`: `queued | processing | ready | failed`
- `decision`: `approve | partial | reject | query`
- `payable_amount`: number (INR, rounded to 2 decimals)
- `fields`: nullable string values; dates ISO `YYYY-MM-DD`; `total_billed` numeric
- `fraud_flags`: array of signal code strings

Unknown claim id → `404`.
