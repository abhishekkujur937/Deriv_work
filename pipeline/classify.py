"""Deterministic rule-based classification -> routing.json."""
from __future__ import annotations

import re

from .validate_inputs import forced_route_for_invalid


def kw_hits(text: str, keywords: list[str]) -> list[str]:
    """Keywords that occur in `text` on word boundaries, in lexicon order."""
    hits = []
    for kw in keywords:
        if re.search(r"(?<![a-z0-9])" + re.escape(kw.lower()) + r"(?![a-z0-9])", text):
            hits.append(kw)
    return hits


def classify_intent(text: str, intents: dict[str, list[str]]) -> tuple[str, dict[str, list[str]]]:
    """Highest keyword-hit intent (config order breaks ties), else general_inquiry."""
    hits = {name: kw_hits(text, kws) for name, kws in intents.items()}
    best, best_n = "general_inquiry", 0
    for name in intents:
        if len(hits[name]) > best_n:
            best, best_n = name, len(hits[name])
    return best, {k: v for k, v in hits.items() if v}


def classify_urgency(t: dict, cfg: dict, repeat: list[str], signals: list[str]) -> str:
    """low / medium / high from term lexicons, tier and repeat signals."""
    u = cfg["urgency"]
    text = t["text_lower"]
    vip = t["tier"] in cfg["vip_tiers"]
    high = kw_hits(text, u["high_terms"])
    urgent = kw_hits(text, u["urgent_terms"])
    money = kw_hits(text, u["money_account_terms"])
    if high:
        signals += [f"urgency_high:{h}" for h in high]
        return "high"
    if urgent and money:
        signals.append(f"urgency_high:{urgent[0]}+{money[0]}")
        return "high"
    if vip and repeat:
        signals.append("urgency_high:vip+repeat")
        return "high"
    medium = kw_hits(text, u["medium_terms"])
    if medium or repeat or vip:
        signals += [f"urgency_medium:{m}" for m in medium] + (["urgency_medium:vip"] if vip else [])
        return "medium"
    return "low"


def classify_ticket(t: dict, cfg: dict) -> dict:
    """Apply all rules to one normalised ticket and return its routing record."""
    text = t["text_lower"]
    signals: list[str] = []
    trace: list[str] = []

    intent, intent_hits = classify_intent(text, cfg["intents"])
    domain_hits = sorted({kw for kws in intent_hits.values() for kw in kws})
    signals += [f"kw:{kw}" for kw in domain_hits]
    trace.append(f"intent={intent} (hits: {intent_hits or 'none'})")

    repeat = kw_hits(text, cfg["repeat_terms"])
    signals += [f"repeat_attempt:{r}" for r in repeat]
    urgency = classify_urgency(t, cfg, repeat, signals)
    trace.append(f"urgency={urgency}")

    policy_hits = kw_hits(text, cfg["policy_terms"])
    contains_policy = intent == "account_closure" or bool(policy_hits)
    signals += [f"policy:{p}" for p in policy_hits]
    trace.append(f"contains_policy_topic={contains_policy}"
                 + (f" (intent account_closure)" if intent == "account_closure" else "")
                 + (f" (terms: {policy_hits})" if policy_hits else ""))

    risk_terms = kw_hits(text, cfg["risk_terms"])
    risk_flag = intent in ("security_fraud", "complaint_legal") or bool(risk_terms)
    signals += [f"risk:{r}" for r in risk_terms]
    trace.append(f"risk_flag={risk_flag}")

    vague = kw_hits(text, cfg["vague_terms"])
    ctx_reasons = []
    if t["word_count"] < cfg["min_words"] or t["text_length"] < cfg["min_chars"]:
        ctx_reasons.append(f"too short ({t['word_count']} words, {t['text_length']} chars)")
    if intent == "general_inquiry" and not domain_hits and t["word_count"] < cfg["general_min_words"]:
        ctx_reasons.append("general inquiry with no domain keywords")
    if vague and not domain_hits:
        ctx_reasons.append(f"vague phrasing only ({vague})")
    if not t["valid"]:
        ctx_reasons.append("ticket failed validation")
    needs_more_context = bool(ctx_reasons)
    trace.append(f"needs_more_context={needs_more_context}" + (f" ({'; '.join(ctx_reasons)})" if ctx_reasons else ""))

    human_reasons = []
    if contains_policy:
        human_reasons.append("policy topic")
    if risk_flag:
        human_reasons.append("risk flag")
    if repeat:
        human_reasons.append(f"repeated failure ({repeat})")
    if t["language"] and not t["language"].startswith("en"):
        human_reasons.append(f"non-English language ({t['language']})")
        signals.append(f"language:{t['language']}")
    if t["attachment_count"] and intent == "identity_verification":
        human_reasons.append("attachment on verification issue")
    if not t["valid"] and t["text_length"] > 0:
        human_reasons.append("invalid ticket with a message")
    needs_human = bool(human_reasons)
    trace.append(f"needs_human={needs_human}" + (f" ({'; '.join(human_reasons)})" if human_reasons else ""))

    if risk_flag:
        route, why = "ESCALATE_RISK", "risk_flag"
    elif contains_policy:
        route, why = "ESCALATE_POLICY", "contains_policy_topic"
    elif not t["valid"]:
        route, why = forced_route_for_invalid(t), "invalid ticket"
    elif needs_more_context:
        route, why = "INSUFFICIENT_CONTEXT", "needs_more_context"
    elif needs_human:
        route, why = "HUMAN_REVIEW", "needs_human"
    else:
        route, why = "AUTO_DRAFT", "no blocking rule matched"
    trace.append(f"preliminary_route={route} (first match: {why})")

    return {
        "ticket_id": t["ticket_id"],
        "intent": intent,
        "urgency": urgency,
        "contains_policy_topic": contains_policy,
        "risk_flag": risk_flag,
        "needs_more_context": needs_more_context,
        "needs_human": needs_human,
        "preliminary_route": route,
        "signals": signals,
        "rule_trace": trace,
    }


def classify(tickets: list[dict], cfg: dict) -> list[dict]:
    """Classify every normalised ticket."""
    return [classify_ticket(t, cfg) for t in tickets]
