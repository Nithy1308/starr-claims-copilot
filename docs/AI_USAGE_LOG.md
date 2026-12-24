# AI Usage Log

> Required disclosure of how AI tools were used while building the Starr Health Claims Copilot.

## Tools used
- **AI coding assistant** (pair-programming assistant in the IDE/CLI) for code generation, refactoring, test authoring and documentation drafting.
- **No external LLM API** was called with claim documents or member data. The runtime defaults to `LLM_PROVIDER=none`; all extraction, adjudication and fraud logic is deterministic. Optional local/Ollama or India-resident Bedrock providers exist only for wording interpretation/chat and are guarded by the data-residency check.

## How AI was used
1. **Design & scaffolding**: proposed module boundaries, Pydantic schemas, FastAPI routes, SQLAlchemy models, job queue, audit hash chain and workbench SPA structure.
2. **Extraction logic**: drafted classification keywords, field/date/amount parsers, line-item extraction and OCR reconciliation logic; then validated against the 20-claim gold set and corrected failures manually.
3. **Policy rules**: helped translate the three policy wordings into versioned YAML rule files and deterministic Decimal adjudication code; clause numbers and amounts were checked against the source PDFs/wording text.
4. **Fraud detection**: drafted advisory signal checks and severity aggregation; tuned thresholds against observed OCR noise vs planted inconsistencies (e.g., suppressing low-similarity OCR name variants while keeping real mismatches).
5. **Tests & evaluation**: generated synthetic cases, regression tests for OCR quirks, gold-set metrics (accuracy, MAE, F1, latency, cost) and documentation drafts.

## Human verification and guardrails
- Every AI-generated code change was executed locally: `pytest` (53 tests), synthetic gold set (17 cases) and the real 20-claim gold set via Docker end-to-end.
- Gold-set verification achieved 20/20 decisions and payables, 99/100 fields; discrepancies were investigated against source OCR/policy text.
- No secrets, credentials or real personal data were placed in prompts; sample data is fictional. `.env` and generated encrypted storage are excluded from version control.
- Policy clauses are cited from indexed wording and verified before display; the LLM never computes money or invents claim fields.
- AI suggestions were treated as drafts: amounts, clause numbers, rounding rules and decision precedence were confirmed against the official claims pack and policy wording documents.

## Prompting / workflow notes
- Prompts focused on specific modules and failing behaviours (e.g., OCR spacing, duplicate bill pages, total reconciliation, per-eye sub-limit, co-pay age gating), with test-driven verification after each change.
- Deterministic rules and tests remain the source of truth; optional LLM features are disabled by default for evaluation and can be enabled only with an India-resident provider.
