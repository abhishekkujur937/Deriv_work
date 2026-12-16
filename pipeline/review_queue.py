"""Human review queue for every ticket the AI must not answer on its own."""
from __future__ import annotations

NEXT_ACTIONS = {
    ("ESCALATE_POLICY", "account_closure"):
        "Escalate to policy specialist; confirm balance withdrawal before closure; do not promise immediate deletion",
    ("ESCALATE_POLICY", "*"): "Escalate to policy specialist; do not send AI advice on policy matters",
    ("ESCALATE_RISK", "*"): "Escalate to risk/fraud team; secure account; do not send AI advice",
    ("HUMAN_REVIEW", "identity_verification"): "Review document upload error and attachment manually",
    ("HUMAN_REVIEW", "login_access"): "Verify whether there is an incident affecting password reset emails",
    ("HUMAN_REVIEW", "payment_deposit"): "Agent to trace the payment and reply in the customer's language",
    ("INSUFFICIENT_CONTEXT", "payment_deposit"): "Ask customer for transaction reference, amount and transfer time",
    ("INSUFFICIENT_CONTEXT", "*"): "Send the clarification question and wait for the customer's reply",
    ("AUTO_DRAFT", "*"): "Draft failed self-check; agent to rewrite using the cited evidence",
}
FALLBACK = "Agent to review ticket and evidence"
URGENCY_ORDER = {"high": 0, "medium": 1, "low": 2}


def next_action(route: str, intent: str) -> str:
    """Rule-mapped next action for (route, intent)."""
    return NEXT_ACTIONS.get((route, intent)) or NEXT_ACTIONS.get((route, "*")) or FALLBACK


def summary(intent: str, t: dict) -> str:
    """Deterministic summary: intent plus the first 15 words of subject + message."""
    words = f"{t['subject']} {t['message']}".split()[:15]
    return f"{intent}: {' '.join(words)}"


def build(tickets: dict, routing: dict, retrieval: dict, finals: list[dict], reviews: list[dict]) -> list[dict]:
    """Queue items sorted by urgency (high first), then created_at, then ticket_id."""
    blocked = {r["ticket_id"] for r in reviews if r["verdict"] == "block"}
    queue = []
    for fr in finals:
        tid, route = fr["ticket_id"], fr["final_route"]
        if route == "AUTO_DRAFT" and tid not in blocked:
            continue
        rt, t = routing[tid], tickets[tid]
        item = {
            "ticket_id": tid,
            "final_route": route,
            "urgency": rt["urgency"],
            "created_at": t["created_at_iso"],
            "summary": summary(rt["intent"], t),
            "top_evidence": [{"article_id": c["article_id"], "score": c["score"], "safe_for_ai": c["safe_for_ai"]}
                             for c in retrieval[tid]["candidates"]],
            "recommended_next_action": next_action(route, rt["intent"]),
            "reason": fr["reason"],
        }
        if tid in blocked:
            item["note"] = "self_check_failed"
        queue.append(item)
    queue.sort(key=lambda q: (URGENCY_ORDER.get(q["urgency"], 3), q["created_at"] or "9999", q["ticket_id"]))
    return queue
