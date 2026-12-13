"""Step 3 Final Report Generators (evaluation.md & usage_report.md) and End-to-End CLI."""

from __future__ import annotations

import argparse
import asyncio
import logging
from pathlib import Path
import sys
from typing import Any

CODE_DIR = Path(__file__).resolve().parents[1]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from agents.main_agent import run_case_pipeline_async
from data import Data, REAL_REQUESTS_PATH, SAMPLE_REQUESTS_PATH
from debug_logger import configure_debug_logger, get_debug_logger
from env import load_project_env
from evaluation.evaluator_agent import sanitize_no_score_leak
from tools import EvidenceLogger
from validation import write_output_csv


def generate_evaluation_report(
    eval_results: list[dict[str, Any]],
    *,
    output_path: Path | None = None,
    expected_case_ids: list[str] | None = None,
) -> Path:
    """Write code/evaluation/evaluation.md with overall summary and one verdict per case_id (no numeric scores)."""
    target = Path(output_path) if output_path is not None else (Data().root_path / "code" / "evaluation" / "evaluation.md")
    target.parent.mkdir(parents=True, exist_ok=True)

    by_case = {str(r["case_id"]): r for r in eval_results}
    ordered_ids = (
        [str(cid) for cid in expected_case_ids]
        if expected_case_ids is not None
        else [str(r["case_id"]) for r in eval_results]
    )

    total = len(ordered_ids)
    passed_cnt = sum(1 for cid in ordered_ids if by_case[cid]["passed"])
    failed_cnt = total - passed_cnt
    foreign_total = sum(int(by_case[cid].get("foreign_id_count", 0)) for cid in ordered_ids)

    lines: list[str] = [
        "# Evaluation Report",
        "",
        "## Summary",
        "",
        f"- **Total Evaluated Cases:** {total}",
        f"- **PASS:** {passed_cnt}",
        f"- **FAIL:** {failed_cnt}",
        f"- **Cases with Citation/Foreign-ID Mistakes:** {sum(1 for cid in ordered_ids if int(by_case[cid].get('foreign_id_count', 0)) > 0)} (total invalid ID citations: {foreign_total})",
        "",
        "## Per-Case Verdicts",
        "",
    ]

    for cid in ordered_ids:
        res = by_case[cid]
        verdict = "PASS" if res["passed"] else "FAIL"
        req_ids = ", ".join(res.get("request_ids") or []) or "none"
        ev_text = sanitize_no_score_leak(res.get("evidence_verdict", ""))
        re_text = sanitize_no_score_leak(res.get("reasoning_verdict", ""))
        de_text = sanitize_no_score_leak(res.get("decision_verdict", ""))

        lines.append(f"### {cid} — {verdict}")
        lines.append(f"- **Evidence:** {ev_text}")
        lines.append(f"- **Reasoning:** {re_text}")
        lines.append(f"- **Decision:** {de_text}")
        lines.append(f"- **Trace Request IDs:** {req_ids}")
        if not res["passed"] and res.get("agent_mistakes"):
            cleaned_mistakes = [sanitize_no_score_leak(m) for m in res["agent_mistakes"] if sanitize_no_score_leak(m)]
            if cleaned_mistakes:
                lines.append(f"- **Unresolved Issues:** {'; '.join(cleaned_mistakes)}")
        lines.append("")

    target.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8", newline="\n")
    return target


def generate_usage_report(
    model_calls: list[dict[str, Any]] | None = None,
    *,
    num_requests: int | None = None,
    output_path: Path | None = None,
) -> Path:
    """Aggregate EvidenceLogger().get_model_calls() into code/evaluation/usage_report.md."""
    data = Data()
    target = Path(output_path) if output_path is not None else (data.root_path / "code" / "evaluation" / "usage_report.md")
    target.parent.mkdir(parents=True, exist_ok=True)

    calls = list(model_calls) if model_calls is not None else EvidenceLogger().get_model_calls()
    req_count = num_requests if num_requests is not None else len(data.get_requests())
    denom = max(1, req_count)

    by_role_model: dict[tuple[str, str, str], dict[str, Any]] = {}
    total_calls = 0
    total_in = 0
    total_cached = 0
    total_out = 0
    total_tokens = 0
    known_costs: list[float] = []

    for call in calls:
        provider = str(call.get("provider") or "Google Gemini")
        model = str(call.get("model") or "unknown")
        role = str(call.get("agent_role") or "unknown")
        key = (provider, model, role)
        bucket = by_role_model.setdefault(
            key,
            {
                "calls": 0,
                "input_tokens": 0,
                "cached_input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "cost_values": [],
            },
        )
        in_tok = int(call.get("input_tokens", 0) or 0)
        cached_tok = int(call.get("cached_input_tokens", 0) or 0)
        out_tok = int(call.get("output_tokens", 0) or 0)
        tot_tok = int(call.get("total_tokens", in_tok + out_tok) or (in_tok + out_tok))
        cost_val = call.get("estimated_cost_usd")

        bucket["calls"] += 1
        bucket["input_tokens"] += in_tok
        bucket["cached_input_tokens"] += cached_tok
        bucket["output_tokens"] += out_tok
        bucket["total_tokens"] += tot_tok

        total_calls += 1
        total_in += in_tok
        total_cached += cached_tok
        total_out += out_tok
        total_tokens += tot_tok
        if cost_val is not None:
            f_cost = float(cost_val)
            bucket["cost_values"].append(f_cost)
            known_costs.append(f_cost)

    avg_tokens = round(total_tokens / denom, 2)
    has_all_costs = total_calls > 0 and len(known_costs) == total_calls
    total_cost_str = f"${sum(known_costs):.6f}" if has_all_costs else (
        f"${sum(known_costs):.6f} (partial)" if known_costs else "N/A (configure ORCHESTRATE_MODEL_PRICES)"
    )
    avg_cost_str = f"${sum(known_costs) / denom:.6f}" if known_costs else "N/A"

    lines: list[str] = [
        "# Token Usage & Cost Report",
        "",
        "## Overall Totals",
        "",
        f"- **Requests Processed:** {req_count}",
        f"- **Total Model Calls:** {total_calls}",
        f"- **Input Tokens:** {total_in:,}",
        f"- **Cached Input Tokens:** {total_cached:,}",
        f"- **Output Tokens:** {total_out:,}",
        f"- **Total Tokens:** {total_tokens:,}",
        f"- **Average Tokens per Request:** {avg_tokens:,.2f}",
        f"- **Estimated Total Cost (USD):** {total_cost_str}",
        f"- **Estimated Average Cost per Request (USD):** {avg_cost_str}",
        "",
        "## Breakdown by Provider, Model, and Agent Role",
        "",
        "| Provider | Model | Agent Role | Calls | Input Tokens | Cached Input Tokens | Output Tokens | Total Tokens | Estimated Cost (USD) |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]

    for (provider, model, role), stats in sorted(by_role_model.items()):
        c_list = stats["cost_values"]
        row_cost = f"${sum(c_list):.6f}" if len(c_list) == stats["calls"] else (
            f"${sum(c_list):.6f} (partial)" if c_list else "N/A"
        )
        lines.append(
            f"| {provider} | {model} | {role} | {stats['calls']} | {stats['input_tokens']:,} | "
            f"{stats['cached_input_tokens']:,} | {stats['output_tokens']:,} | {stats['total_tokens']:,} | {row_cost} |"
        )

    lines.append("")
    target.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    return target


async def run_evaluation_pipeline_async(
    *,
    use_sample: bool = False,
    case_ids: list[str] | None = None,
    limit: int | None = None,
    max_retries: int = 2,
    agent_model: str | None = None,
    evaluator_model: str | None = None,
    output_csv_path: Path | None = None,
    evaluation_md_path: Path | None = None,
    usage_md_path: Path | None = None,
) -> dict[str, Any]:
    """Execute Main Agent -> Two-Stage Evaluator -> Phase 4 CSV Writer + Reports."""
    load_project_env()
    dbg = get_debug_logger("pipeline")
    Data.reset()
    data = Data(SAMPLE_REQUESTS_PATH if use_sample else REAL_REQUESTS_PATH)
    EvidenceLogger.reset()

    req_ids = [str(cid) for cid in data.get_requests()["case_id"].tolist()]
    if case_ids is not None:
        target_ids = case_ids
    elif limit is not None:
        target_ids = req_ids[:limit]
    else:
        target_ids = req_ids

    dbg.info("Starting evaluation pipeline count=%d use_sample=%s", len(target_ids), use_sample)
    csv_rows: list[dict[str, Any]] = []
    eval_results: list[dict[str, Any]] = []

    for idx, cid in enumerate(target_ids, start=1):
        dbg.info("Processing [%d/%d] %s", idx, len(target_ids), cid)
        outcome = await run_case_pipeline_async(
            cid,
            model=agent_model,
            evaluator_model=evaluator_model,
            max_retries=max_retries,
            enable_evaluator=True,
        )
        csv_rows.append(outcome["row"])
        if outcome["evaluation"] is not None:
            eval_results.append(outcome["evaluation"])

    written_csv = write_output_csv(
        csv_rows,
        output_path=output_csv_path,
        expected_case_ids=target_ids,
    )
    written_eval_md = generate_evaluation_report(
        eval_results,
        output_path=evaluation_md_path,
        expected_case_ids=target_ids,
    )
    written_usage_md = generate_usage_report(
        EvidenceLogger().get_model_calls(),
        num_requests=len(target_ids),
        output_path=usage_md_path,
    )
    return {
        "cases_processed": len(target_ids),
        "output_csv": written_csv,
        "evaluation_md": written_eval_md,
        "usage_report_md": written_usage_md,
        "eval_results": eval_results,
    }


def run_evaluation_pipeline(**kwargs: Any) -> dict[str, Any]:
    """Synchronous wrapper for run_evaluation_pipeline_async."""
    return asyncio.run(run_evaluation_pipeline_async(**kwargs))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run full ADK Orchestrator + Evaluator + output.csv pipeline.")
    parser.add_argument("--sample", action="store_true", help="Run against dataset/sample_marketing_requests.csv")
    parser.add_argument("--case", action="append", dest="case_ids", help="Run specific case_id(s)")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of requests processed")
    parser.add_argument("--max-retries", type=int, default=2, help="Evaluator retry budget per case (default 2)")
    parser.add_argument("--verbose", action="store_true", help="Print INFO/DEBUG debug_logger lines to console")
    args = parser.parse_args(argv)

    configure_debug_logger(console_level=logging.INFO if args.verbose else logging.WARNING, force=True)

    summary = run_evaluation_pipeline(
        use_sample=args.sample,
        case_ids=args.case_ids,
        limit=args.limit,
        max_retries=args.max_retries,
    )
    print(
        f"Processed {summary['cases_processed']} case(s) -> "
        f"{summary['output_csv']}, {summary['evaluation_md']}, {summary['usage_report_md']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
