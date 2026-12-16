"""Validate pipeline outputs; exits non-zero if any check fails."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from pipeline.report import compute_accuracy  # noqa: E402
from pipeline.safety import ROUTES  # noqa: E402

REQUIRED = ["validation_issues.json", "tickets_normalized.json", "routing.json", "retrieval.json",
            "final_routes.json", "drafts.json", "draft_reviews.json", "clarifications.json",
            "review_queue.json", "ops_report.md", "llm_calls.jsonl", "run_state.json"]
LLM_KEYS = {"stage", "ticket_id", "timestamp", "provider", "model", "prompt_hash",
            "input_artifacts", "output_artifact"}


def _load(path: Path):
    """Read JSON, returning None on any error."""
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def input_ticket_ids(out: Path) -> list[str] | None:
    """Unique string ticket ids from the input files recorded in run_state.json."""
    state = _load(out / "run_state.json") or {}
    paths = state.get("meta", {}).get("tickets")
    if not paths:
        return None
    ids: list[str] = []
    for p in paths:
        for t in _load(Path(p)) or []:
            tid = t.get("ticket_id") if isinstance(t, dict) else None
            if isinstance(tid, str) and tid.strip() and tid not in ids:
                ids.append(tid)
    return ids


def run_checks(out: Path, expected: Path | None = None) -> bool:
    """Run every check, print PASS/FAIL lines, return overall success."""
    results: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        results.append((name, ok, detail))

    missing = [f for f in REQUIRED if not (out / f).exists()]
    check("required artifacts exist", not missing, f"missing: {missing}" if missing else "")
    bad_json = [f.name for f in sorted(out.glob("*.json")) if _load(f) is None]
    check("all .json files parse", not bad_json, str(bad_json) if bad_json else "")

    calls, bad_lines = [], []
    if (out / "llm_calls.jsonl").exists():
        for i, line in enumerate((out / "llm_calls.jsonl").read_text(encoding="utf-8").splitlines(), 1):
            try:
                rec = json.loads(line)
                if not LLM_KEYS <= set(rec):
                    raise ValueError("missing keys")
                calls.append(rec)
            except ValueError:
                bad_lines.append(i)
    check("llm_calls.jsonl lines parse with required keys", not bad_lines, f"bad lines: {bad_lines}" if bad_lines else "")

    if missing or bad_json:
        return _print(results)

    norm = _load(out / "tickets_normalized.json")
    finals = _load(out / "final_routes.json")
    drafts = _load(out / "drafts.json")
    reviews = _load(out / "draft_reviews.json")
    clar = _load(out / "clarifications.json")
    queue = _load(out / "review_queue.json")
    retrieval = _load(out / "retrieval.json")

    norm_ids = [t["ticket_id"] for t in norm]
    check("ticket_ids unique in tickets_normalized.json", len(norm_ids) == len(set(norm_ids)))

    final_ids = [f["ticket_id"] for f in finals]
    inputs = input_ticket_ids(out)
    expected_ids = set(norm_ids) if inputs is None else set(inputs) | {i for i in norm_ids if i.startswith("__missing_id_")}
    check("every input ticket has exactly one final route",
          len(final_ids) == len(set(final_ids)) and set(final_ids) == expected_ids,
          f"routes={len(final_ids)} inputs={len(expected_ids)}")
    bad_routes = [f["ticket_id"] for f in finals if f.get("final_route") not in ROUTES]
    check("final routes are in the allowed set", not bad_routes, str(bad_routes) if bad_routes else "")

    auto = {f["ticket_id"] for f in finals if f["final_route"] == "AUTO_DRAFT"}
    draft_ids = {d["ticket_id"] for d in drafts}
    check("drafts exactly cover AUTO_DRAFT tickets", draft_ids == auto,
          f"drafts={sorted(draft_ids)} auto={sorted(auto)}")
    non_auto = {f["ticket_id"] for f in finals} - auto
    queued = {q["ticket_id"] for q in queue}
    check("every non-AUTO_DRAFT ticket is in review_queue", non_auto <= queued,
          f"missing: {sorted(non_auto - queued)}" if non_auto - queued else "")

    bad_cands = [r["ticket_id"] for r in retrieval for c in r["candidates"]
                 if "article_id" not in c or not isinstance(c.get("score"), (int, float))]
    check("retrieval candidates have article_id and numeric score", not bad_cands)
    empty_reason = [f["ticket_id"] for f in finals if not isinstance(f.get("reason"), str) or not f["reason"].strip()]
    check("every route reason is non-empty", not empty_reason, str(empty_reason) if empty_reason else "")

    stages = {"draft_generation": len(drafts), "self_check": len(reviews), "clarification": len(clar)}
    actual = {s: sum(c["stage"] == s for c in calls) for s in stages}
    check("llm_calls count == drafts + reviews + clarifications",
          len(calls) == sum(stages.values()) and actual == stages, f"expected {stages}, logged {actual}")

    insuff = {f["ticket_id"] for f in finals if f["final_route"] == "INSUFFICIENT_CONTEXT"}
    clar_ids = {c["ticket_id"] for c in clar}
    check("clarifications only for INSUFFICIENT_CONTEXT", clar_ids <= insuff)
    check("reviews only for drafted tickets", {r["ticket_id"] for r in reviews} <= draft_ids)

    ok = _print(results)
    if expected is not None:
        acc = compute_accuracy(expected, finals)
        if acc and acc["total"] == 0:
            print("\nRoute evaluation: no labelled tickets in this run")
        elif acc:
            print("\nRoute evaluation (expected vs predicted):")
            for r in acc["rows"]:
                print(f"  {'OK  ' if r['correct'] else 'MISS'} {r['ticket_id']:<10} "
                      f"expected={r['expected']:<22} predicted={r['predicted']}")
            print(f"  accuracy: {acc['accuracy']}% ({acc['correct']}/{acc['total']})")
            if acc["missing_from_run"]:
                print(f"  labelled but not in this run: {', '.join(acc['missing_from_run'])}")
    return ok


def _print(results: list[tuple[str, bool, str]]) -> bool:
    """Print PASS/FAIL per check and return overall success."""
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not ok else ""))
    return all(ok for _, ok, _ in results)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Validate pipeline outputs")
    ap.add_argument("--out", default="outputs")
    ap.add_argument("--expected", default=str(ROOT / "expected_routes.json"))
    a = ap.parse_args()
    sys.exit(0 if run_checks(Path(a.out), Path(a.expected)) else 1)
