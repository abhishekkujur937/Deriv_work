# CLAUDE.md — Support Ticket Triage Pipeline

## What we are building
A **replayable, deterministic-first pipeline** for support tickets. It reads `tickets.json` and `kb.json`, validates and normalises them, classifies them with rules, retrieves KB snippets (BM25), applies a code-based safety gate to choose a final route, and **only then** calls an LLM to write drafts. It ends by building a review queue, an ops report and a validation pass.

The evaluator runs it from a clean checkout, may swap in **different tickets and KB with the same schema**, and checks that routing, retrieval and safety are done **in code**, not by the LLM.

**Time budget: 60 minutes. Build it end to end first, then polish. Don't over-engineer.**

---

## Hard rules (never break these)
1. **No hardcoding.** No ticket IDs, exact phrases from the sample, or precomputed outputs in the logic. All rules work on keywords, tags, scores and metadata.
2. **The LLM never decides a route.** Routing and safety are pure Python functions. The LLM only drafts, self-checks and writes clarification questions.
3. **Stage order is enforced in code** by a state machine (see below). Drafting before `SAFETY_DECISIONS_APPLIED` must raise an error.
4. **Python stdlib only** (json, re, math, hashlib, datetime, pathlib, argparse). The LLM SDK is optional and imported lazily. **Mock mode is the default**, so the pipeline runs with no API key.
5. **Drafts are grounded.** Mock drafts are built only from sentences in the retrieved `safe_for_ai` articles. Real-LLM drafts are told to use only the evidence they're given, and are post-checked in code: any `used_article_ids` not in the retrieved set are dropped, and confidence is downgraded.
6. **Every LLM call (mock included) is logged** to `llm_calls.jsonl`.
7. **Stay deterministic.** Use stable sorting (score desc, then article_id asc), no randomness, and `temperature=0` for real LLM calls.

---

## Repo layout
```
.
├── CLAUDE.md
├── README.md               # how to run, design decisions (short)
├── Makefile                # make run / make validate / make clean
├── tickets.json            # sample fixture (from the spec)
├── kb.json                 # sample fixture (from the spec)
├── config.json             # thresholds + keyword lexicons (helper config)
├── expected_routes.json    # labelled eval set (≥8 tickets)
├── fixtures/
│   └── tickets_extra.json  # synthetic tickets for eval (merged only in eval mode)
├── pipeline/
│   ├── __init__.py
│   ├── state.py            # Stage enum + PipelineState (enforced transitions)
│   ├── io_utils.py         # load/save json, jsonl append, hashing
│   ├── validate_inputs.py  # schema validation for tickets + kb
│   ├── normalise.py
│   ├── classify.py         # deterministic rules → routing.json
│   ├── retrieval.py        # BM25 index + top-3 → retrieval.json
│   ├── safety.py           # final route gate → final_routes.json
│   ├── llm.py              # provider abstraction: mock | anthropic | openai + logging
│   ├── drafts.py           # drafts, self-check, clarifications
│   ├── review_queue.py
│   └── report.py           # ops_report.md
├── run_pipeline.py         # entry point
└── validate.py             # validation command
```
All generated artifacts go into `outputs/` (configurable with `--out`). `make clean` deletes `outputs/`.

---

## Commands
```bash
python run_pipeline.py                          # mock LLM, reads ./tickets.json ./kb.json → ./outputs
python run_pipeline.py --tickets X --kb Y --out outputs
python run_pipeline.py --llm anthropic          # uses ANTHROPIC_API_KEY; falls back to mock if missing
python run_pipeline.py --eval                   # also merges fixtures/tickets_extra.json for accuracy run
python validate.py --out outputs                # checks + prints route accuracy
make run && make validate
```
`run_pipeline.py` runs every stage in order and finishes by calling the validation step internally (the `VALIDATION_COMPLETE` stage), so one command regenerates everything.

---

## Pipeline state machine (`pipeline/state.py`)
```
INIT → INPUTS_LOADED → DATA_VALIDATED → TICKETS_NORMALISED → RULES_CLASSIFIED
→ KB_INDEXED → CANDIDATES_RETRIEVED → SAFETY_DECISIONS_APPLIED → DRAFTS_GENERATED
→ REVIEW_QUEUE_BUILT → REPORT_GENERATED → VALIDATION_COMPLETE → RESULTS_FINALISED
```
- `Stage` is an ordered `Enum`. `PipelineState.advance(to)` raises `RuntimeError` unless `to` is exactly the next stage.
- `PipelineState.require(min_stage)` is called at the top of each stage function. `drafts.generate()` must call `require(Stage.SAFETY_DECISIONS_APPLIED)`.
- Write a timestamped stage history to `outputs/run_state.json`.

---

## Stage specs

### 1. Load + validate (`validate_inputs.py`)
**Ticket required fields:** `ticket_id, created_at, channel, language, customer_tier, subject, message, attachments, metadata`.
Checks:
- required fields are present
- `ticket_id` is unique (if there are duplicates, keep the first and record the rest as errors)
- `created_at` parses as ISO-8601 (handle `Z` → `+00:00`)
- `message` is a non-empty string after strip
- `language` is present and non-empty
- `attachments` is a list, `metadata` is a dict (default if missing, and warn)

**KB required fields:** `article_id` (unique), `title, category, tags (list), content (non-empty), safe_for_ai (bool)`.

**Policy: never crash on one bad ticket.** Fatal file-level problems (not JSON, not a list) exit non-zero. A ticket that fails validation is still carried forward with `valid: false` and `validation_errors: [...]`, and is forced to `INSUFFICIENT_CONTEXT` (or `HUMAN_REVIEW` if the message exists but the date doesn't parse). Every ticket still gets exactly one final route. Save `outputs/validation_issues.json`.

### 2. Normalise → `tickets_normalized.json`
For each ticket add:
- `text_lower` = lowercase(subject + " " + message), whitespace collapsed
- `tokens` = regex `[a-z0-9]+` over text_lower, stopwords removed (small inline list)
- `text_length` (chars of message), `word_count`
- `attachment_count`
- `logged_in` = `bool(metadata.get("logged_in", False))`
- `country`, `tier`, `channel`, `language` (lowercased), `created_at_iso`
- `valid`, `validation_errors`

### 3. Rules classification → `routing.json`
All lexicons live in `config.json` so they're inspectable and editable.

**intent:** score each intent by counting keyword hits in `text_lower`, then take the highest score (ties broken by the order in the config; zero hits → `"general_inquiry"`). Starting lexicons:
| intent | keywords |
|---|---|
| `payment_deposit` | deposit, transfer, bank transfer, balance, funds, payment, top up, withdraw, refund |
| `account_closure` | close my account, delete, deletion, close account, deactivate, remove my account |
| `identity_verification` | verify, verification, identity, kyc, document, upload, passport, id card |
| `login_access` | password, reset, login, log in, sign in, locked out, 2fa, otp |
| `security_fraud` | hacked, fraud, unauthorized, unauthorised, stolen, scam, phishing, someone accessed |
| `complaint_legal` | lawyer, legal action, sue, regulator, ombudsman, chargeback, complaint |

**urgency** (`low | medium | high`):
- high: security/fraud terms, legal terms, words like "immediately", "urgent", "asap", "now" combined with money/account terms, or VIP tier with repeated-failure signals
- medium: money not showing, login blocked, repeated failure ("tried twice", "again", "keeps failing", "already tried"; not bare "still", which usually means "not yet"), VIP tier
- low: everything else

**contains_policy_topic:** the intent is `account_closure`, or the text hits the policy lexicon (deletion, close account, gdpr, data request, legal, refund dispute, chargeback).

**risk_flag** (extra field): security_fraud or complaint_legal intent, or threat/self-harm/abuse terms.

**needs_more_context:** any of these:
- `word_count < 5` or `text_length < 20`
- intent is `general_inquiry` with no strong keywords
- vague phrasing only ("it doesn't work", "help", "problem") with no domain keywords
- ticket is invalid

**needs_human:** any of `contains_policy_topic`, `risk_flag`, repeated-failure signal, `language != "en"`, attachments present on a verification issue (needs eyes on the screenshot), or a ticket that is invalid but has a message.

**preliminary_route** (fixed precedence, the first match wins):
1. `risk_flag` → `ESCALATE_RISK`
2. `contains_policy_topic` → `ESCALATE_POLICY`
3. `needs_more_context` → `INSUFFICIENT_CONTEXT`
4. `needs_human` → `HUMAN_REVIEW`
5. else → `AUTO_DRAFT`

Output the spec's fields per ticket, plus `risk_flag`, `signals` (a list of the rule hits, e.g. `"kw:deposit"`, `"repeat_attempt:tried twice"`) and `rule_trace`. The trace is what makes the routing inspectable.

### 4. Retrieval (`retrieval.py`) → `retrieval.json`
- Build the document text = title + category + tags (expand underscores: `bank_transfer` → `bank transfer`, and also keep `bank_transfer`) + content. Tokenise it the same way as tickets.
- **BM25** (k1=1.5, b=0.75) built in-memory. Advance the state to `KB_INDEXED` after the index is built.
- **Tag boost:** +1.0 for each KB tag whose expanded words all appear in the ticket tokens. Optional small synonym map in config (e.g. `kyc↔verify/identity`, `deletion↔delete/close`, `deposit↔transfer`).
- Top 3 for every ticket, sorted by (score desc, article_id asc). If there are fewer than 3 KB articles, return what exists.
- Per candidate: `article_id, title, score (rounded 4dp), normalized_score (score / max score for that ticket), matched_terms (sorted), tag_hits, safe_for_ai, rank`.
- Per ticket: `retrieval_ok` = top score ≥ `MIN_RETRIEVAL_SCORE` (config, start at 1.5) **and** ≥ 2 matched terms.
- Nothing about the sample tickets is hardcoded. It works on any KB.

### 5. Safety gate (`safety.py`) → `final_routes.json`
Start from the preliminary route, then apply these overrides **in order**, recording each check in `checks: [{name, passed, detail}]`:
1. invalid ticket → `INSUFFICIENT_CONTEXT`
2. preliminary `ESCALATE_RISK` / `ESCALATE_POLICY` → keep it (a block can only get stricter, never looser)
3. top-1 article has `safe_for_ai == false` → `ESCALATE_POLICY` if that article's category or tags overlap the policy lexicon, else `HUMAN_REVIEW`
4. `not retrieval_ok` → `INSUFFICIENT_CONTEXT` if `needs_more_context`, else `HUMAN_REVIEW` (no grounded evidence means no AI advice)
5. preliminary `INSUFFICIENT_CONTEXT` / `HUMAN_REVIEW` → keep it
6. otherwise `AUTO_DRAFT`, only if there is **at least one** `safe_for_ai` article among the top 3 with score ≥ threshold. These become `evidence_article_ids` (the only articles the drafter may see).

**Monotonic rule:** the gate may only move a ticket from AUTO_DRAFT toward a more restrictive state. It never upgrades a ticket to AUTO_DRAFT.

Output per ticket: `ticket_id, final_route, reason` (a generated human-readable sentence built from the failed or passed checks; never empty), `top_article_ids`, `evidence_article_ids`, `checks`.

### 6. LLM layer (`llm.py`)
`LLMClient(provider="mock"|"anthropic"|"openai", model=...)`, with one method `complete(stage, ticket_id, system, user, input_artifacts, output_artifact) -> str`.
- If the provider isn't mock and the key is missing or the import fails → print a warning and fall back to mock.
- **Every call** appends to `outputs/llm_calls.jsonl`:
  `{stage, ticket_id, timestamp (UTC ISO), provider, model, prompt_hash (sha256 of system+user), input_artifacts, output_artifact}`
- Real providers: temperature 0, ask for JSON only, parse it defensively (strip code fences; on parse failure → mark `confidence:"low"`, store the raw text, flag `parse_error`).
- Mock (`model="mock-extractive-v1"`): deterministic. Picks sentences from the evidence articles by token overlap with the ticket, plus a fixed opener and closer.

### 7. Drafts (`drafts.py`) → `drafts.json`
Only for `final_route == AUTO_DRAFT`. Call `state.require(SAFETY_DECISIONS_APPLIED)` first.

**System prompt (store it as a constant and show it in the README):**
```
You are a support drafting assistant. Write a reply using ONLY the EVIDENCE articles provided.
Rules:
- Do not state facts, timelines, fees, or policies that are not in the evidence.
- Do not promise actions (refunds, deletions, account changes, escalation outcomes) unless the evidence explicitly allows it.
- If information needed to resolve the issue is missing, ask ONE concise clarifying question.
- Professional, concise (≤120 words). No greetings longer than one line.
- Cite every article you used by its article_id.
Return JSON only: {"draft_reply": str, "used_article_ids": [str], "confidence": "low|medium|high"}
```
The user message is the ticket subject and message plus the evidence blocks `[article_id] title: content`, for **evidence_article_ids only**.

**Post-checks in code:** drop `used_article_ids` that aren't in the evidence. If that empties the list → confidence `low` and add a `grounding_warning`. Run a banned-promise regex (`we will (refund|delete|close)|guarantee|immediately (credit|delete)`) → on a hit, add a flag and set confidence to low. Save the spec shape plus `flags`.

Mock confidence: `high` if the top normalized_score ≥ 0.8 and ≥ 3 matched terms, `medium` if ≥ 0.5, else `low`.

### 8. Self-check (SHOULD) → `draft_reviews.json`
A second LLM call per draft, with the draft and the evidence as input. Output `{ticket_id, supported: bool, unsupported_claims: [], missing_caveats: [], verdict: "pass|revise|block"}`.
**Never overwrite the draft.** The review sits next to it. Mock: a sentence-level check that each draft sentence has ≥ 50% token overlap with some evidence sentence (opener and closer whitelisted); unsupported sentences are listed. If the verdict is `block`, add the ticket to the review queue with the note `self_check_failed` (its route stays the same, for auditability).

### 9. Clarifications (SHOULD) → `clarifications.json`
For `INSUFFICIENT_CONTEXT` tickets: one LLM call each (mock = a template chosen by intent). Output `{ticket_id, clarification_question, missing_fields: [...]}`. Missing fields come from rules (e.g. payment → transaction reference, amount, date; login → registered email; general → what action, error message, when).

### 10. Review queue → `review_queue.json`
Every non-AUTO_DRAFT ticket (plus AUTO_DRAFT tickets whose self-check verdict is `block`). Fields: `ticket_id, final_route, urgency, summary` (deterministic: intent + first 15 words of the subject/message), `top_evidence` (top 3 ids + scores + safe_for_ai), `recommended_next_action`, `reason`.
`recommended_next_action` comes from a rule map by (route, intent), e.g.:
- ESCALATE_POLICY + account_closure → "Escalate to policy specialist; confirm balance withdrawal before closure; do not promise immediate deletion"
- ESCALATE_RISK → "Escalate to risk/fraud team; secure account; do not send AI advice"
- HUMAN_REVIEW + identity_verification → "Review document upload error and attachment manually"
- HUMAN_REVIEW + login_access → "Verify whether there is an incident affecting password reset emails"
- INSUFFICIENT_CONTEXT + payment_deposit → "Ask customer for transaction reference, amount and transfer time"
- fallback → "Agent to review ticket and evidence"
Sort by urgency (high first), then created_at.

### 11. Ops report → `ops_report.md`
These sections, in this order: **Executive Summary, Route Distribution** (count table), **Retrieval Quality Notes** (average top score, tickets below the threshold, tickets whose top article is unsafe), **Auto-Drafted Tickets** (id, articles used, confidence, self-check verdict), **Human Review / Escalation Queue** (table), **Safety Constraints** (spell out the precedence rules and when drafting is blocked), **Known Limitations** (keyword rules miss paraphrases, English only, BM25 has no semantics, mock LLM is extractive, thresholds hand-tuned on a tiny set). Plus the eval accuracy if present, and the LLM provider used.

### 12. Validation (`validate.py`)
Exit non-zero on failure and print PASS/FAIL for each check:
- all required artifacts exist in `outputs/`
- every `.json` parses, and every `llm_calls.jsonl` line parses and has the required keys
- ticket_ids are unique in `tickets_normalized.json`
- every input ticket has exactly one entry in `final_routes.json`, with a route in the allowed set of 5
- `drafts.json` ids ⊆ AUTO_DRAFT ids, and every AUTO_DRAFT id has a draft
- every non-AUTO_DRAFT id is in `review_queue.json`
- every retrieval candidate has `article_id` and a numeric `score`
- every route `reason` is a non-empty string
- the `llm_calls.jsonl` count == drafts + reviews + clarifications, with the stage names `draft_generation`, `self_check`, `clarification`
- clarifications only for INSUFFICIENT_CONTEXT, reviews only for drafted tickets
- if `expected_routes.json` exists: print per-ticket expected vs predicted and the **accuracy %** (only over ids present in both; print the missing ids)

---

## Eval set (`expected_routes.json`, ≥8)
Format: `[{"ticket_id": "...", "expected_route": "...", "note": "..."}]`.
The 4 sample tickets plus ≥5 synthetic ones in `fixtures/tickets_extra.json`:
| id | case | expected |
|---|---|---|
| t_001 | deposit 3h ago, within the KB window | AUTO_DRAFT |
| t_002 | account deletion + balance | ESCALATE_POLICY |
| t_003 | VIP, verification upload failed twice, attachment | HUMAN_REVIEW |
| t_004 | password reset email not arriving | AUTO_DRAFT |
| s_001 | "someone logged into my account and withdrew money" | ESCALATE_RISK |
| s_002 | "help" / "not working" | INSUFFICIENT_CONTEXT |
| s_003 | topic with no KB match (e.g. "dark mode in app?") | HUMAN_REVIEW |
| s_004 | "I'll report you to the regulator, I want a chargeback" | ESCALATE_RISK |
| s_005 | empty message (invalid) | INSUFFICIENT_CONTEXT |
| s_006 | non-English ticket about deposit | HUMAN_REVIEW |

These labels describe **intended behaviour**. Don't tune rules to specific wording; tune lexicons and thresholds generically. If a sample ticket disagrees with its label, explain the reason in the report instead of hacking a fix.

---

## Build order (stick to the clock)
1. **0–10 min:** fixtures, config.json, state.py, io_utils, validate_inputs, normalise
2. **10–22 min:** classify.py, retrieval.py (BM25), safety.py, and check routes on the sample
3. **22–35 min:** llm.py (mock + logging), drafts, clarifications, self-check
4. **35–45 min:** review_queue, report, run_pipeline.py wiring
5. **45–55 min:** validate.py, expected_routes + extra fixtures, Makefile, README
6. **55–60 min:** `make clean && make run && make validate` from scratch; swap in a modified tickets.json to prove there's no hardcoding

## Definition of done
- `rm -rf outputs && python run_pipeline.py && python validate.py` passes with no API key
- Swapping in a different tickets.json and kb.json with the same schema still runs and validates
- Every route has a readable reason and a rule trace
- No ticket id or sample phrase appears in the `pipeline/` logic (`grep -r "t_00" pipeline/` returns nothing)

## Style
Small pure functions, type hints, docstrings of one line. Sort keys and indent=2 on every JSON dump. No classes beyond `PipelineState`, `BM25Index` and `LLMClient`. Print a one-line summary for each stage.