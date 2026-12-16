"""LLM-backed drafts, self-checks and clarification questions (only after the safety gate)."""
from __future__ import annotations

import json
import re

from .llm import LLMClient, parse_json_reply
from .normalise import tokenize
from .state import PipelineState, Stage

DRAFT_SYSTEM = """You are a support drafting assistant. Write a reply using ONLY the EVIDENCE articles provided.
Rules:
- Do not state facts, timelines, fees, or policies that are not in the evidence.
- Do not promise actions (refunds, deletions, account changes, escalation outcomes) unless the evidence explicitly allows it.
- If information needed to resolve the issue is missing, ask ONE concise clarifying question.
- Professional, concise (<=120 words). No greetings longer than one line.
- Cite every article you used by its article_id.
Return JSON only: {"draft_reply": str, "used_article_ids": [str], "confidence": "low|medium|high"}"""

SELF_CHECK_SYSTEM = """You are a strict reviewer. Check the DRAFT against the EVIDENCE only.
List every claim in the draft that the evidence does not support, and any caveat the evidence requires but the draft omits.
Return JSON only: {"supported": bool, "unsupported_claims": [str], "missing_caveats": [str], "verdict": "pass|revise|block"}"""

CLARIFY_SYSTEM = """You write ONE short, polite clarifying question for a support ticket that lacks the information needed to help.
Do not give advice or make promises. Ask only for the listed missing information.
Return JSON only: {"clarification_question": str}"""

MOCK_OPENER = "Thank you for contacting us."
MOCK_CLOSER = "If this does not resolve the issue, please reply with any further details."

MISSING_FIELDS = {
    "payment_deposit": ["transaction reference", "amount", "date and time of the transfer"],
    "login_access": ["registered email address", "error message shown", "device or browser used"],
    "identity_verification": ["document type", "error message shown", "file format and size"],
    "account_closure": ["account email", "what you would like to happen to your account"],
    "security_fraud": ["time you noticed the activity", "affected transactions"],
    "complaint_legal": ["description of the issue", "relevant transaction references"],
    "general_inquiry": ["what you were trying to do", "error message shown", "when it happened"],
}


VOICE_RULES = [
    (r"\b(?:ask|advise|tell) the customer for\b", "please share"),
    (r"\b(?:ask|advise|tell) the customer to\b", "please"),
    (r"\bthe customer's\b", "your"),
    (r"\bthe customer\b", "you"),
]


def to_customer_voice(sentence: str) -> str:
    """Rewrite agent-facing KB phrasing ('ask the customer to ...') so it addresses the customer."""
    for pattern, repl in VOICE_RULES:
        sentence = re.sub(pattern, repl, sentence, flags=re.IGNORECASE)
    return sentence[:1].upper() + sentence[1:]


def split_sentences(text: str) -> list[str]:
    """Split text into sentences on terminal punctuation."""
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s.strip()]


def evidence_block(ids: list[str], kb_by_id: dict) -> str:
    """Evidence as '[article_id] title: content' blocks."""
    return "\n".join(f"[{a}] {kb_by_id[a]['title']}: {kb_by_id[a]['content']}" for a in ids)


def mock_confidence(cands: list[dict], evidence_ids: list[str]) -> str:
    """high/medium/low from the best evidence candidate's normalized score and matched terms."""
    ev = [c for c in cands if c["article_id"] in evidence_ids]
    if not ev:
        return "low"
    top = ev[0]
    if top["normalized_score"] >= 0.8 and len(top["matched_terms"]) >= 3:
        return "high"
    return "medium" if top["normalized_score"] >= 0.5 else "low"


def mock_draft(t: dict, evidence_ids: list[str], kb_by_id: dict, cands: list[dict]) -> str:
    """Extractive draft: best-overlapping evidence sentences between a fixed opener and closer."""
    query = set(t["tokens"])
    scored = []
    for a_rank, aid in enumerate(evidence_ids):
        for s_idx, sent in enumerate(split_sentences(kb_by_id[aid]["content"])):
            overlap = len(query & set(tokenize(sent)))
            if overlap:
                scored.append((-overlap, a_rank, s_idx, aid, sent))
    scored.sort()
    chosen, words = [], len(MOCK_OPENER.split()) + len(MOCK_CLOSER.split())
    for _, _, _, aid, sent in scored[:3]:
        if words + len(sent.split()) > 120:
            break
        chosen.append((aid, sent))
        words += len(sent.split())
    used = sorted({aid for aid, _ in chosen})
    reply = " ".join([MOCK_OPENER] + [to_customer_voice(s) for _, s in chosen] + [MOCK_CLOSER])
    return json.dumps({"draft_reply": reply, "used_article_ids": used,
                       "confidence": mock_confidence(cands, evidence_ids)})


def mock_self_check(draft: str, evidence_ids: list[str], kb_by_id: dict) -> str:
    """Sentence-level grounding check: each sentence needs >=50% token overlap with an evidence sentence."""
    ev_sents = [set(tokenize(s)) for a in evidence_ids for s in split_sentences(kb_by_id[a]["content"])]
    unsupported = []
    checked = 0
    for sent in split_sentences(draft):
        if sent in (MOCK_OPENER, MOCK_CLOSER):
            continue
        toks = set(tokenize(sent))
        if not toks:
            continue
        checked += 1
        best = max((len(toks & e) / len(toks) for e in ev_sents), default=0.0)
        if best < 0.5:
            unsupported.append(sent)
    if checked == 0 or (unsupported and len(unsupported) * 2 >= checked):
        verdict = "block"
    elif unsupported:
        verdict = "revise"
    else:
        verdict = "pass"
    return json.dumps({"supported": not unsupported and checked > 0, "unsupported_claims": unsupported,
                       "missing_caveats": [], "verdict": verdict})


def mock_clarification(intent: str, fields: list[str]) -> str:
    """Template clarification question chosen by intent."""
    topic = intent.replace("_", " ") if intent != "general_inquiry" else "your request"
    listed = ", ".join(fields[:-1]) + f" and {fields[-1]}" if len(fields) > 1 else fields[0]
    q = f"To help with {topic}, could you please tell us the following: {listed}?"
    return json.dumps({"clarification_question": q})


def generate(state: PipelineState, tickets: dict, routing: dict, retrieval: dict, finals: list[dict],
             kb_by_id: dict, llm: LLMClient, banned_re: str) -> list[dict]:
    """Draft replies for AUTO_DRAFT tickets only, with grounding post-checks."""
    state.require(Stage.SAFETY_DECISIONS_APPLIED)
    drafts = []
    for fr in finals:
        if fr["final_route"] != "AUTO_DRAFT":
            continue
        tid, ev = fr["ticket_id"], fr["evidence_article_ids"]
        t, cands = tickets[tid], retrieval[tid]["candidates"]
        user = (f"TICKET SUBJECT: {t['subject']}\nTICKET MESSAGE: {t['message']}\n\n"
                f"EVIDENCE:\n{evidence_block(ev, kb_by_id)}")
        raw = llm.complete("draft_generation", tid, DRAFT_SYSTEM, user,
                           ["tickets_normalized.json", "final_routes.json", "kb.json"], "drafts.json",
                           mock=lambda: mock_draft(t, ev, kb_by_id, cands))
        obj, err = parse_json_reply(raw)
        flags: list[str] = []
        if obj is None:
            obj = {"draft_reply": raw, "used_article_ids": [], "confidence": "low"}
            flags.append(f"parse_error: {err}")
        used_raw = [a for a in obj.get("used_article_ids", []) if isinstance(a, str)]
        used = [a for a in used_raw if a in ev]
        confidence = obj.get("confidence") if obj.get("confidence") in ("low", "medium", "high") else "low"
        dropped = sorted(set(used_raw) - set(used))
        if dropped:
            flags.append(f"dropped_ungrounded_citations: {dropped}")
            confidence = "low"
        if not used:
            flags.append("grounding_warning: no evidence article cited")
            confidence = "low"
        reply = str(obj.get("draft_reply", ""))
        if re.search(banned_re, reply, re.IGNORECASE):
            flags.append("banned_promise")
            confidence = "low"
        drafts.append({"ticket_id": tid, "draft_reply": reply, "used_article_ids": used,
                       "confidence": confidence, "flags": flags})
    return drafts


def self_check(state: PipelineState, drafts: list[dict], finals: dict, kb_by_id: dict,
               llm: LLMClient) -> list[dict]:
    """Second LLM pass per draft; reviews sit next to drafts and never overwrite them."""
    state.require(Stage.SAFETY_DECISIONS_APPLIED)
    reviews = []
    for d in drafts:
        tid, ev = d["ticket_id"], finals[d["ticket_id"]]["evidence_article_ids"]
        user = f"DRAFT:\n{d['draft_reply']}\n\nEVIDENCE:\n{evidence_block(ev, kb_by_id)}"
        raw = llm.complete("self_check", tid, SELF_CHECK_SYSTEM, user, ["drafts.json", "kb.json"],
                           "draft_reviews.json", mock=lambda: mock_self_check(d["draft_reply"], ev, kb_by_id))
        obj, err = parse_json_reply(raw)
        if obj is None:
            obj = {"supported": False, "unsupported_claims": [], "missing_caveats": [], "verdict": "revise",
                   "parse_error": err}
        verdict = obj.get("verdict") if obj.get("verdict") in ("pass", "revise", "block") else "revise"
        reviews.append({"ticket_id": tid, "supported": bool(obj.get("supported")),
                        "unsupported_claims": list(obj.get("unsupported_claims", [])),
                        "missing_caveats": list(obj.get("missing_caveats", [])), "verdict": verdict,
                        **({"parse_error": obj["parse_error"]} if "parse_error" in obj else {})})
    return reviews


def clarify(state: PipelineState, tickets: dict, routing: dict, finals: list[dict], llm: LLMClient) -> list[dict]:
    """One clarifying question per INSUFFICIENT_CONTEXT ticket."""
    state.require(Stage.SAFETY_DECISIONS_APPLIED)
    out = []
    for fr in finals:
        if fr["final_route"] != "INSUFFICIENT_CONTEXT":
            continue
        tid = fr["ticket_id"]
        intent = routing[tid]["intent"]
        fields = MISSING_FIELDS.get(intent, MISSING_FIELDS["general_inquiry"])
        t = tickets[tid]
        user = (f"TICKET SUBJECT: {t['subject']}\nTICKET MESSAGE: {t['message']}\n"
                f"DETECTED INTENT: {intent}\nMISSING INFORMATION: {', '.join(fields)}")
        raw = llm.complete("clarification", tid, CLARIFY_SYSTEM, user,
                           ["tickets_normalized.json", "routing.json"], "clarifications.json",
                           mock=lambda: mock_clarification(intent, fields))
        obj, _ = parse_json_reply(raw)
        question = (obj or {}).get("clarification_question") or mock_clarification_text(intent, fields)
        out.append({"ticket_id": tid, "clarification_question": question, "missing_fields": fields})
    return out


def mock_clarification_text(intent: str, fields: list[str]) -> str:
    """Fallback question text when a real model reply cannot be parsed."""
    return json.loads(mock_clarification(intent, fields))["clarification_question"]
