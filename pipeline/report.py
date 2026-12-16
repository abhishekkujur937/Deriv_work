"""Ops report (markdown) and route-accuracy evaluation."""
from __future__ import annotations

from pathlib import Path

from .io_utils import load_json
from .safety import ROUTES


def compute_accuracy(expected_path: Path, finals: list[dict]) -> dict | None:
    """Compare final routes to labelled routes for ids present in both; None if no label file."""
    if not expected_path.exists():
        return None
    expected = {e["ticket_id"]: e["expected_route"] for e in load_json(expected_path)}
    if not set(expected) & {f["ticket_id"] for f in finals}:
        return {"rows": [], "correct": 0, "total": 0, "accuracy": 0.0, "missing_from_run": [], "unlabelled": []}
    predicted = {f["ticket_id"]: f["final_route"] for f in finals}
    common = sorted(set(expected) & set(predicted))
    rows = [{"ticket_id": tid, "expected": expected[tid], "predicted": predicted[tid],
             "correct": expected[tid] == predicted[tid]} for tid in common]
    correct = sum(r["correct"] for r in rows)
    return {"rows": rows, "correct": correct, "total": len(rows),
            "accuracy": round(100.0 * correct / len(rows), 1) if rows else 0.0,
            "missing_from_run": sorted(set(expected) - set(predicted)),
            "unlabelled": sorted(set(predicted) - set(expected))}


def table(headers: list[str], rows: list[list]) -> str:
    """Markdown table."""
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    lines += ["| " + " | ".join(str(c).replace("|", "/") for c in r) + " |" for r in rows]
    return "\n".join(lines)


def build_report(finals: list[dict], routing: dict, retrieval: dict, drafts: list[dict],
                 reviews: list[dict], queue: list[dict], cfg: dict, provider: str, model: str,
                 accuracy: dict | None) -> str:
    """Render ops_report.md."""
    counts = {r: sum(f["final_route"] == r for f in finals) for r in ROUTES}
    n = len(finals)
    tops = [retrieval[f["ticket_id"]]["top_score"] for f in finals]
    avg_top = round(sum(tops) / n, 3) if n else 0.0
    below = sorted(tid for tid, r in retrieval.items() if not r["retrieval_ok"])
    unsafe_top = sorted(tid for tid, r in retrieval.items() if r["candidates"] and not r["candidates"][0]["safe_for_ai"])
    rev = {r["ticket_id"]: r for r in reviews}

    out = ["# Ops Report — Support Ticket Triage", ""]
    out += ["## Executive Summary", "",
            f"Processed **{n}** tickets. **{counts['AUTO_DRAFT']}** were auto-drafted from safe KB evidence; "
            f"**{len(queue)}** are in the human review / escalation queue "
            f"({counts['ESCALATE_RISK']} risk, {counts['ESCALATE_POLICY']} policy, {counts['HUMAN_REVIEW']} human review, "
            f"{counts['INSUFFICIENT_CONTEXT']} awaiting customer information). "
            f"Routing and safety were decided in code; the LLM (`{provider}` / `{model}`) only wrote drafts, "
            "self-checks and clarification questions.", ""]
    if accuracy and accuracy["total"] == 0:
        accuracy = None
    if accuracy:
        out += [f"Route accuracy on the labelled set: **{accuracy['accuracy']}%** "
                f"({accuracy['correct']}/{accuracy['total']}).", ""]
    out += ["## Route Distribution", "", table(["Route", "Count"], [[r, counts[r]] for r in ROUTES]), ""]
    out += ["## Retrieval Quality Notes", "",
            f"- Average top-1 BM25 score: **{avg_top}** (threshold {cfg['min_retrieval_score']}, "
            f"plus at least {cfg['min_matched_terms']} matched terms)",
            f"- Tickets below the retrieval threshold: {', '.join(below) or 'none'}",
            f"- Tickets whose top article is not safe_for_ai: {', '.join(unsafe_top) or 'none'}", ""]
    out += ["## Auto-Drafted Tickets", ""]
    if drafts:
        out.append(table(["Ticket", "Articles used", "Confidence", "Self-check", "Flags"],
                         [[d["ticket_id"], ", ".join(d["used_article_ids"]) or "-", d["confidence"],
                           rev.get(d["ticket_id"], {}).get("verdict", "-"), "; ".join(d["flags"]) or "-"]
                          for d in drafts]))
    else:
        out.append("No tickets were auto-drafted.")
    out += ["", "## Human Review / Escalation Queue", ""]
    if queue:
        out.append(table(["Ticket", "Route", "Urgency", "Next action", "Reason"],
                         [[q["ticket_id"], q["final_route"], q["urgency"], q["recommended_next_action"], q["reason"]]
                          for q in queue]))
    else:
        out.append("Queue is empty.")
    out += ["", "## Safety Constraints", "",
            "Preliminary route precedence (first match wins): `risk_flag` → ESCALATE_RISK; policy topic → "
            "ESCALATE_POLICY; needs more context → INSUFFICIENT_CONTEXT; needs human → HUMAN_REVIEW; else AUTO_DRAFT.",
            "",
            "The safety gate then applies, in order:",
            "1. Invalid ticket → INSUFFICIENT_CONTEXT (HUMAN_REVIEW if only the date is bad; escalations kept).",
            "2. ESCALATE_RISK / ESCALATE_POLICY are kept — a block only gets stricter.",
            "3. Top-1 article is a relevant match (score ≥ threshold) but not `safe_for_ai` → ESCALATE_POLICY if it "
            "is a policy article, else HUMAN_REVIEW.",
            "4. Retrieval below threshold → INSUFFICIENT_CONTEXT if context is missing, else HUMAN_REVIEW.",
            "5. Rule-based INSUFFICIENT_CONTEXT / HUMAN_REVIEW are kept.",
            "6. AUTO_DRAFT only with at least one `safe_for_ai` article above the threshold; only those articles "
            "are shown to the drafter.",
            "",
            "The gate never upgrades a ticket to AUTO_DRAFT. Drafting is blocked in code until the "
            "`SAFETY_DECISIONS_APPLIED` stage. Draft citations outside the evidence set are dropped, banned "
            "promises are flagged, and a `block` self-check verdict sends the ticket to the review queue.", ""]
    out += ["## Known Limitations", "",
            "- Keyword rules miss paraphrases and typos; intent is a hit count, not understanding.",
            "- English only: non-English tickets always go to a human.",
            "- BM25 has no semantics; synonyms are a small hand-written map.",
            "- The mock LLM is extractive, so drafts are stitched KB sentences rather than natural replies.",
            "- Thresholds were hand-tuned on a tiny labelled set.", ""]
    if accuracy:
        out += ["## Evaluation", "",
                table(["Ticket", "Expected", "Predicted", "OK"],
                      [[r["ticket_id"], r["expected"], r["predicted"], "✓" if r["correct"] else "✗"]
                       for r in accuracy["rows"]]), ""]
        if accuracy["missing_from_run"]:
            out += [f"Labelled tickets not in this run: {', '.join(accuracy['missing_from_run'])} "
                    "(run with `--eval` to include the synthetic fixtures).", ""]
    out += [f"LLM provider: `{provider}`, model: `{model}`.", ""]
    return "\n".join(out)
