"""Code-only safety gate that decides the final route -> final_routes.json."""
from __future__ import annotations

from .classify import kw_hits
from .validate_inputs import forced_route_for_invalid

ROUTES = ["AUTO_DRAFT", "HUMAN_REVIEW", "INSUFFICIENT_CONTEXT", "ESCALATE_POLICY", "ESCALATE_RISK"]


def is_policy_article(art: dict, policy_terms: list[str]) -> bool:
    """True if the article's category or tags overlap the policy lexicon."""
    text = " ".join([art["category"], art["category"].replace("_", " ")]
                    + [x for t in art["tags"] for x in (t, t.replace("_", " "))]).lower()
    return bool(kw_hits(text, policy_terms))


def gate_ticket(t: dict, rt: dict, rv: dict, kb_by_id: dict, cfg: dict) -> dict:
    """Apply the ordered safety checks to one ticket."""
    prelim = rt["preliminary_route"]
    cands = rv["candidates"]
    checks: list[dict] = []
    route: str | None = None
    decisive = ""

    def check(name: str, passed: bool, detail: str) -> bool:
        checks.append({"name": name, "passed": passed, "detail": detail})
        return passed

    # 1. invalid ticket
    if not check("ticket_valid", t["valid"], "ticket passed validation" if t["valid"]
                 else f"validation errors: {t['validation_errors']}"):
        route = prelim if prelim.startswith("ESCALATE") else forced_route_for_invalid(t)
        decisive = "the ticket failed input validation"
    # 2. escalations are sticky
    if route is None and not check("not_escalated", not prelim.startswith("ESCALATE"),
                                    f"preliminary route is {prelim}"):
        route = prelim
        decisive = ("rules flagged a risk/fraud/legal signal" if prelim == "ESCALATE_RISK"
                    else "rules flagged a policy topic") + " (escalations are never relaxed)"
    # 3. top-1 article must be safe for AI (only when it is a relevant match; weak matches fall to check 4)
    if route is None:
        top = cands[0] if cands else None
        relevant = bool(top) and top["score"] >= cfg["min_retrieval_score"]
        unsafe = relevant and not top["safe_for_ai"]
        detail = ("no KB articles" if not top else
                  f"top article {top['article_id']} safe_for_ai={top['safe_for_ai']}"
                  + ("" if relevant else f" (score {top['score']} below threshold, not treated as evidence)"))
        if not check("top_article_safe", not unsafe, detail):
            art = kb_by_id[top["article_id"]]
            route = "ESCALATE_POLICY" if is_policy_article(art, cfg["policy_terms"]) else "HUMAN_REVIEW"
            decisive = f"the best-matching article {top['article_id']} is not approved for AI use"
    # 4. retrieval must give grounded evidence
    if route is None and not check("retrieval_ok", rv["retrieval_ok"],
                                   f"top score {rv['top_score']} vs threshold {cfg['min_retrieval_score']}, "
                                   f"matched terms {cands[0]['matched_terms'] if cands else []}"):
        route = "INSUFFICIENT_CONTEXT" if rt["needs_more_context"] else "HUMAN_REVIEW"
        decisive = "no KB article matched strongly enough to ground an answer"
    # 5. rule-based holds are kept
    if route is None and not check("no_rule_hold", prelim == "AUTO_DRAFT", f"preliminary route is {prelim}"):
        route = prelim
        key = "needs_more_context=" if prelim == "INSUFFICIENT_CONTEXT" else "needs_human="
        why = next((line for line in rt["rule_trace"] if line.startswith(key)), key)
        decisive = "rules require " + ("more information from the customer" if prelim == "INSUFFICIENT_CONTEXT"
                                       else "a human agent") + f" [{why}]"
    # 6. AUTO_DRAFT only with safe, strong evidence
    evidence = [c["article_id"] for c in cands
                if c["safe_for_ai"] and c["score"] >= cfg["min_retrieval_score"]]
    if route is None:
        if check("safe_evidence_available", bool(evidence), f"safe evidence articles: {evidence}"):
            route = "AUTO_DRAFT"
            decisive = f"all safety checks passed with safe evidence {evidence}"
        else:
            route = "HUMAN_REVIEW"
            decisive = "no safe_for_ai article scored above the threshold"
    if route != "AUTO_DRAFT":
        evidence = []
    reason = f"{route}: {decisive}. Preliminary rule route was {prelim}."
    return {
        "ticket_id": t["ticket_id"],
        "preliminary_route": prelim,
        "final_route": route,
        "reason": reason,
        "top_article_ids": [c["article_id"] for c in cands],
        "evidence_article_ids": evidence,
        "checks": checks,
    }


def apply_safety(tickets: list[dict], routing: list[dict], retrieval: list[dict],
                 kb_by_id: dict, cfg: dict) -> list[dict]:
    """Run the gate for every ticket; never upgrades a ticket to AUTO_DRAFT."""
    rmap = {r["ticket_id"]: r for r in routing}
    vmap = {r["ticket_id"]: r for r in retrieval}
    out = []
    for t in tickets:
        rec = gate_ticket(t, rmap[t["ticket_id"]], vmap[t["ticket_id"]], kb_by_id, cfg)
        if rec["final_route"] == "AUTO_DRAFT" and rec["preliminary_route"] != "AUTO_DRAFT":
            raise RuntimeError(f"safety gate tried to upgrade {t['ticket_id']} to AUTO_DRAFT")
        out.append(rec)
    return out
