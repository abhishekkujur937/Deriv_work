"""Entry point: runs every pipeline stage in order, then validates the outputs."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from pipeline import drafts as drafting
from pipeline import review_queue
from pipeline.classify import classify
from pipeline.io_utils import load_json, save_json, sha256_file
from pipeline.llm import LLMClient
from pipeline.normalise import normalise
from pipeline.report import build_report, compute_accuracy
from pipeline.retrieval import BM25Index, retrieve
from pipeline.safety import apply_safety
from pipeline.state import PipelineState, Stage
from pipeline.validate_inputs import FatalInputError, validate_kb, validate_tickets
from validate import run_checks

ROOT = Path(__file__).resolve().parent


def parse_args() -> argparse.Namespace:
    """CLI arguments."""
    p = argparse.ArgumentParser(description="Support ticket triage pipeline")
    p.add_argument("--tickets", default="tickets.json")
    p.add_argument("--kb", default="kb.json")
    p.add_argument("--config", default=str(ROOT / "config.json"))
    p.add_argument("--out", default="outputs")
    p.add_argument("--llm", default="mock", choices=["mock", "anthropic", "openai"])
    p.add_argument("--model", default=None)
    p.add_argument("--eval", action="store_true", help="also merge fixtures/tickets_extra.json")
    p.add_argument("--expected", default=str(ROOT / "expected_routes.json"))
    return p.parse_args()


def load_list(path: Path) -> list:
    """Load a JSON file that must be a list; raise FatalInputError otherwise."""
    try:
        data = load_json(path)
    except FileNotFoundError:
        raise FatalInputError(f"file not found: {path}")
    except ValueError as exc:
        raise FatalInputError(f"{path} is not valid JSON: {exc}")
    if not isinstance(data, list):
        raise FatalInputError(f"{path} must contain a JSON list")
    return data


def main() -> int:
    """Run the pipeline; returns the process exit code."""
    args = parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "llm_calls.jsonl").write_text("", encoding="utf-8")
    cfg = load_json(Path(args.config))
    ticket_paths = [Path(args.tickets)] + ([ROOT / "fixtures" / "tickets_extra.json"] if args.eval else [])
    state = PipelineState(out, {"tickets": [str(p) for p in ticket_paths], "kb": args.kb,
                                "llm": args.llm, "eval": args.eval})

    try:
        raw_tickets = [t for p in ticket_paths for t in load_list(p)]
        raw_kb = load_list(Path(args.kb))
    except FatalInputError as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        return 2
    state.meta["input_hashes"] = {str(p): sha256_file(p) for p in ticket_paths + [Path(args.kb)]}
    state.advance(Stage.INPUTS_LOADED)
    print(f"[load] {len(raw_tickets)} tickets, {len(raw_kb)} KB articles")

    tickets, t_issues = validate_tickets(raw_tickets)
    kb, kb_issues = validate_kb(raw_kb)
    save_json(out / "validation_issues.json", {"tickets": t_issues, "kb": kb_issues})
    state.advance(Stage.DATA_VALIDATED)
    print(f"[validate] {sum(t['valid'] for t in tickets)}/{len(tickets)} tickets valid, "
          f"{len(kb)} KB articles usable, {len(t_issues) + len(kb_issues)} issues")

    norm = normalise(tickets)
    save_json(out / "tickets_normalized.json", norm)
    state.advance(Stage.TICKETS_NORMALISED)
    print(f"[normalise] {len(norm)} tickets")

    routing = classify(norm, cfg)
    save_json(out / "routing.json", routing)
    state.advance(Stage.RULES_CLASSIFIED)
    print(f"[classify] preliminary: {_count(routing, 'preliminary_route')}")

    index = BM25Index(kb, **cfg["bm25"])
    state.advance(Stage.KB_INDEXED)
    print(f"[index] BM25 over {len(kb)} articles")

    retrieval = retrieve(norm, index, cfg)
    save_json(out / "retrieval.json", retrieval)
    state.advance(Stage.CANDIDATES_RETRIEVED)
    print(f"[retrieve] retrieval_ok for {sum(r['retrieval_ok'] for r in retrieval)}/{len(retrieval)} tickets")

    kb_by_id = {a["article_id"]: a for a in kb}
    finals = apply_safety(norm, routing, retrieval, kb_by_id, cfg)
    save_json(out / "final_routes.json", finals)
    state.advance(Stage.SAFETY_DECISIONS_APPLIED)
    print(f"[safety] final: {_count(finals, 'final_route')}")

    llm = LLMClient(args.llm, out / "llm_calls.jsonl", args.model)
    t_map = {t["ticket_id"]: t for t in norm}
    r_map = {r["ticket_id"]: r for r in routing}
    v_map = {r["ticket_id"]: r for r in retrieval}
    f_map = {f["ticket_id"]: f for f in finals}
    drafts = drafting.generate(state, t_map, r_map, v_map, finals, kb_by_id, llm, cfg["banned_promise_regex"])
    reviews = drafting.self_check(state, drafts, f_map, kb_by_id, llm)
    clarifications = drafting.clarify(state, t_map, r_map, finals, llm)
    save_json(out / "drafts.json", drafts)
    save_json(out / "draft_reviews.json", reviews)
    save_json(out / "clarifications.json", clarifications)
    state.advance(Stage.DRAFTS_GENERATED)
    print(f"[drafts] {len(drafts)} drafts, {len(reviews)} self-checks, {len(clarifications)} clarifications "
          f"via {llm.provider}/{llm.model}")

    queue = review_queue.build(t_map, r_map, v_map, finals, reviews)
    save_json(out / "review_queue.json", queue)
    state.advance(Stage.REVIEW_QUEUE_BUILT)
    print(f"[queue] {len(queue)} tickets queued for humans")

    accuracy = compute_accuracy(Path(args.expected), finals)
    report = build_report(finals, r_map, v_map, drafts, reviews, queue, cfg, llm.provider, llm.model, accuracy)
    (out / "ops_report.md").write_text(report, encoding="utf-8")
    state.advance(Stage.REPORT_GENERATED)
    print("[report] ops_report.md written")

    ok = run_checks(out, Path(args.expected))
    state.meta["validation_passed"] = ok
    state.advance(Stage.VALIDATION_COMPLETE)
    state.advance(Stage.RESULTS_FINALISED)
    print(f"[done] outputs in {out}/ — validation {'PASSED' if ok else 'FAILED'}")
    return 0 if ok else 1


def _count(records: list[dict], key: str) -> dict:
    """Count records by a key, sorted by key."""
    counts: dict[str, int] = {}
    for r in records:
        counts[r[key]] = counts.get(r[key], 0) + 1
    return dict(sorted(counts.items()))


if __name__ == "__main__":
    sys.exit(main())
