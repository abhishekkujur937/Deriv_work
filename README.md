# Support Ticket Triage Pipeline

Reads support tickets and a knowledge base (KB), decides **in code** where each ticket should go, and only then
uses an LLM to draft replies for the tickets that are safe to answer automatically.

- **Routing, retrieval and safety are plain Python rules.** The LLM never chooses a route.
- **Runs with no API key.** The default LLM is a deterministic mock; OpenAI or Anthropic are optional.
- **Python standard library only.** No `pip install` needed unless you use a real LLM.
- **Works on any tickets / KB with the same schema.** Nothing is hardcoded to the sample data.

---

## 1. Quick start (2 minutes)

Requires **Python 3.10+**. Run from the repository root.

```bash
python run_pipeline.py --eval     # run everything on the sample data, then validate
python validate.py                # re-run the checks on ./outputs any time
```

`--eval` adds 6 extra labelled test tickets from `fixtures/tickets_extra.json`, so you see all 5 routes and a
route-accuracy score. Expected result: every check prints `PASS`, accuracy is `100.0% (10/10)`, exit code `0`.

To start fresh, delete the `outputs/` folder (or `make clean` if you have `make`).

---

## 2. Run with your own inputs

```bash
python run_pipeline.py --tickets path/to/tickets.json --kb path/to/kb.json --out my_outputs
python validate.py --out my_outputs
```

| Option | Default | Meaning |
|---|---|---|
| `--tickets` | `tickets.json` | Tickets file (JSON list) |
| `--kb` | `kb.json` | Knowledge base file (JSON list) |
| `--out` | `outputs` | Folder for all generated files |
| `--llm` | `mock` | `mock`, `openai` or `anthropic` |
| `--model` | per provider | Override the model, e.g. `gpt-4o` |
| `--eval` | off | Also include `fixtures/tickets_extra.json` |
| `--expected` | `expected_routes.json` | Labelled routes for the accuracy score (optional) |
| `--config` | `config.json` | Keyword lists and thresholds |

**Exit codes:** `0` = all checks passed, `1` = a validation check failed, `2` = an input file is missing,
not valid JSON, or not a JSON list.

### Input format

**Tickets** — a JSON list of objects:

```json
{
  "ticket_id": "t_001",
  "created_at": "2026-05-01T09:15:00Z",
  "channel": "email",
  "language": "en",
  "customer_tier": "standard",
  "subject": "Deposit still not showing",
  "message": "I made a bank transfer 3 hours ago but my balance still says 0. What should I do?",
  "attachments": [],
  "metadata": {"country": "MY", "logged_in": true}
}
```

**KB articles** — a JSON list of objects:

```json
{
  "article_id": "kb_001",
  "title": "Bank transfer deposits: expected processing times",
  "category": "payments",
  "tags": ["deposit", "bank_transfer", "processing_time"],
  "content": "Bank transfer deposits may take between 1 and 24 hours depending on the sending bank...",
  "safe_for_ai": true
}
```

**Bad data does not crash the run.** A ticket with an empty message, a bad date, a missing field or a duplicate
id is recorded in `validation_issues.json` and still gets exactly one route (usually `INSUFFICIENT_CONTEXT`).
KB articles with a broken schema are left out of the index and recorded too.

**Accuracy with your own data:** the score only covers ticket ids listed in `--expected`. For new tickets, pass
your own labels file in the same format as `expected_routes.json`, or ignore the score.

---

## 3. Using a real LLM (optional)

The key is read from an **environment variable**. Never put it in a file in this repo.

**Windows (PowerShell)**
```powershell
pip install openai
$env:OPENAI_API_KEY = "sk-..."
python run_pipeline.py --eval --llm openai
```

**macOS / Linux**
```bash
pip install openai
export OPENAI_API_KEY="sk-..."
python run_pipeline.py --eval --llm openai
```

For Anthropic: `pip install anthropic`, set `ANTHROPIC_API_KEY`, use `--llm anthropic`.
Default models: `gpt-4o-mini` (OpenAI), `claude-sonnet-5-5` (Anthropic); change with `--model`.

If the key or package is missing, the run prints a warning and **falls back to the mock**, so it never crashes.
To confirm the real LLM was used, check that `outputs/llm_calls.jsonl` shows `"provider": "openai"`.
Routes are identical with any provider, because the LLM does not decide them.

---

## 4. High-level design

```mermaid
flowchart TD
    A[tickets.json + kb.json] --> B[1. Load and validate<br/>bad tickets flagged, not dropped]
    B --> C[2. Normalise<br/>lowercase text, tokens, features]
    C --> D[3. Rule classification<br/>intent, urgency, risk, policy<br/>→ preliminary route]
    C --> E[4. BM25 retrieval<br/>top-3 KB articles per ticket]
    D --> F{5. Safety gate<br/>pure Python}
    E --> F
    F -->|AUTO_DRAFT| G[6. LLM draft<br/>sees only safe evidence]
    G --> H[7. LLM self-check<br/>+ code grounding checks]
    F -->|INSUFFICIENT_CONTEXT| I[LLM clarification question]
    F -->|HUMAN_REVIEW / ESCALATE_*| J[Review queue]
    I --> J
    H -->|verdict = block| J
    H --> K[Ops report + validation]
    J --> K
```

Everything above the safety gate is deterministic code. The LLM only acts **after** the gate, and only on the
tickets and articles the gate allows.

### Stage order is enforced

`pipeline/state.py` is a state machine with these stages, in this order:

```
INIT → INPUTS_LOADED → DATA_VALIDATED → TICKETS_NORMALISED → RULES_CLASSIFIED → KB_INDEXED
→ CANDIDATES_RETRIEVED → SAFETY_DECISIONS_APPLIED → DRAFTS_GENERATED → REVIEW_QUEUE_BUILT
→ REPORT_GENERATED → VALIDATION_COMPLETE → RESULTS_FINALISED
```

Skipping a stage raises `RuntimeError`, and the drafting code refuses to run before
`SAFETY_DECISIONS_APPLIED`. The stage history with timestamps is saved to `outputs/run_state.json`.

### The five routes

| Route | Meaning |
|---|---|
| `AUTO_DRAFT` | Safe to answer; an LLM draft is produced from approved KB articles |
| `HUMAN_REVIEW` | An agent must handle it (repeated failure, non-English, attachment on a verification issue, no KB match) |
| `INSUFFICIENT_CONTEXT` | Too short or vague; a clarification question is generated |
| `ESCALATE_POLICY` | Account closure, data deletion, GDPR, refund disputes |
| `ESCALATE_RISK` | Fraud, hacked account, legal threats, regulator, chargeback |

### How a route is decided

**Step 1: rules give a preliminary route** (first match wins):
1. risk / fraud / legal signal → `ESCALATE_RISK`
2. policy topic → `ESCALATE_POLICY`
3. too short, vague, or invalid → `INSUFFICIENT_CONTEXT`
4. needs a human (repeated failure, non-English, attachment on a verification issue) → `HUMAN_REVIEW`
5. otherwise → `AUTO_DRAFT`

**Step 2: the safety gate can only make it stricter**, checking in order:
1. Invalid ticket → `INSUFFICIENT_CONTEXT`
2. Escalations are kept, never relaxed
3. Best-matching article is relevant but not `safe_for_ai` → `ESCALATE_POLICY` (policy article) or `HUMAN_REVIEW`
   (a weak, below-threshold match is not treated as evidence and falls through to check 4)
4. No strong KB match → `HUMAN_REVIEW` (or `INSUFFICIENT_CONTEXT` if the ticket is vague)
5. Rule-based `HUMAN_REVIEW` / `INSUFFICIENT_CONTEXT` are kept
6. `AUTO_DRAFT` only if at least one `safe_for_ai` article scores above the threshold

The gate never upgrades a ticket to `AUTO_DRAFT`. Every decision is written to `final_routes.json` with a
readable `reason` and the list of `checks`; `routing.json` has the `rule_trace` and `signals` behind it.

### Keeping drafts grounded

- The LLM sees **only** the approved evidence articles for that ticket.
- Citations to articles outside that set are removed in code, and confidence is lowered.
- A regex flags promises such as "we will refund" or "guarantee".
- A second LLM call self-checks the draft against the evidence. A `block` verdict sends the ticket to the
  review queue. The draft itself is never overwritten.
- Every LLM call (mock included) is logged to `llm_calls.jsonl` with a hash of the prompt.

---

## 5. Output files (`outputs/`)

| File | What it holds |
|---|---|
| `ops_report.md` | **Start here.** Summary, route counts, retrieval quality, drafts, queue, safety rules, limitations, accuracy |
| `final_routes.json` | Final route per ticket with reason, evidence ids and every safety check |
| `routing.json` | Intent, urgency, flags, preliminary route, `signals`, `rule_trace` |
| `retrieval.json` | Top-3 KB articles per ticket: score, matched terms, tag hits, `safe_for_ai` |
| `drafts.json` | Draft replies (AUTO_DRAFT only) with cited articles, confidence, flags |
| `draft_reviews.json` | Self-check result for each draft (`pass` / `revise` / `block`) |
| `clarifications.json` | One question per INSUFFICIENT_CONTEXT ticket and the missing fields |
| `review_queue.json` | Every ticket a human must handle, sorted by urgency, with a next action |
| `tickets_normalized.json` | Cleaned text, tokens and features per ticket |
| `validation_issues.json` | Schema problems found in tickets and KB |
| `llm_calls.jsonl` | One line per LLM call: stage, ticket, provider, model, prompt hash |
| `run_state.json` | Stage history with timestamps and input file hashes |

---

## 6. Reviewer checklist

| What to verify | How |
|---|---|
| Runs from a clean checkout with no API key | Delete `outputs/`, then `python run_pipeline.py --eval` |
| All output checks pass | `python validate.py` → every line `PASS`, exit code 0 |
| Works on different data | `python run_pipeline.py --tickets your_tickets.json --kb your_kb.json --out test_out` |
| No ticket ids or sample phrases in the logic | Windows: `Select-String -Path pipeline\*.py -Pattern "t_00\|s_00\|kb_00"`<br/>macOS/Linux: `grep -rnE "t_00\|s_00\|kb_00" pipeline/` → no results |
| Drafting cannot run before the safety gate | See the command below → prints a `RuntimeError` |
| Why a ticket got its route | `reason` and `checks` in `final_routes.json`, `rule_trace` in `routing.json` |
| Drafts use only evidence | Compare `drafts.json` with the articles in `final_routes.json` → `evidence_article_ids` |

Stage-order check (should fail with `Stage SAFETY_DECISIONS_APPLIED required`):

```bash
python -c "from pathlib import Path; from pipeline.state import PipelineState; from pipeline.drafts import generate; generate(PipelineState(Path('outputs/guard_test')), {}, {}, {}, [], {}, None, '')"
```

---

## 7. Tuning

All keyword lists and thresholds live in **`config.json`**: intent keywords, policy and risk terms, urgency
terms, synonyms, `min_retrieval_score` (1.5), `min_matched_terms` (2), BM25 `k1`/`b`, and the banned-promise
regex. Edit it to adapt the rules to a new domain without touching code.

---

## 8. Project layout

```
├── run_pipeline.py          # entry point: runs every stage, then validation
├── validate.py              # output checks + route accuracy
├── config.json              # rules and thresholds
├── tickets.json, kb.json    # sample inputs from the problem statement
├── expected_routes.json     # labelled routes: 4 sample + 6 synthetic tickets
├── fixtures/tickets_extra.json  # 6 synthetic test tickets used with --eval
├── Makefile                 # make run / eval / validate / clean
└── pipeline/
    ├── state.py             # stage state machine
    ├── io_utils.py          # JSON, JSONL, hashing helpers
    ├── validate_inputs.py   # schema validation
    ├── normalise.py         # text cleaning, tokenizer
    ├── classify.py          # rule classification → preliminary route
    ├── retrieval.py         # BM25 index + tag boost
    ├── safety.py            # safety gate → final route
    ├── llm.py               # mock / OpenAI / Anthropic client + call logging
    ├── drafts.py            # drafts, self-check, clarifications
    ├── review_queue.py      # human review queue
    └── report.py            # ops_report.md + accuracy
```

---

## 9. Design decisions and limitations

**Decisions**
- Keyword matching uses word boundaries, so `sue` does not match "issue" and `now` does not match "know".
- Mock LLM is extractive: it builds drafts only from evidence sentences, so the default run is fully grounded and
  reproducible. KB articles are written for agents ("ask the customer to…"), so the mock rewrites those phrases to
  address the customer ("please…") without adding any new facts.
- "still" is not treated as a repeated-failure signal: in "my balance still says 0" it means "not yet", not
  "tried again". Explicit phrases ("tried twice", "keeps failing", "already tried") are used instead.
- **Deviation from the spec:** a general question with no topic keywords counts as "needs more context" only when
  it is also short (under 10 words). A clear question the KB doesn't cover (e.g. "is there a dark mode?") goes to
  `HUMAN_REVIEW` instead of asking the customer to repeat themselves.

**Limitations**
- Keyword rules miss paraphrases and typos.
- English only: every non-English ticket goes to a human.
- BM25 has no semantic understanding; synonyms are a small hand-written list.
- Thresholds were tuned on a small labelled set (10 tickets).
- The LLM self-check is a soft check and can miss small over-statements; the hard guarantees are the code checks.
- With a real LLM, wording of drafts can vary slightly between runs even at temperature 0; routes do not.

---

## Appendix: draft system prompt

```
You are a support drafting assistant. Write a reply using ONLY the EVIDENCE articles provided.
Rules:
- Do not state facts, timelines, fees, or policies that are not in the evidence.
- Do not promise actions (refunds, deletions, account changes, escalation outcomes) unless the evidence explicitly allows it.
- If information needed to resolve the issue is missing, ask ONE concise clarifying question.
- Professional, concise (<=120 words). No greetings longer than one line.
- Cite every article you used by its article_id.
Return JSON only: {"draft_reply": str, "used_article_ids": [str], "confidence": "low|medium|high"}
```
