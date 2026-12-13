"""Step 2 Google ADK Evaluator Judge (`evaluator_judge` using gemini-4-hydrogen)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from pydantic import BaseModel, Field

CODE_DIR = Path(__file__).resolve().parents[1]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from debug_logger import debug_case_context, get_debug_logger
from env import estimate_call_cost_usd, load_project_env
from evaluation.deterministic_checks import run_deterministic_checks
from tools import EvidenceLogger

DEFAULT_EVALUATOR_MODEL = "gemini-4-hydrogen"
_dbg = get_debug_logger("evaluator")

EVALUATOR_INSTRUCTION = """
You are a strict marketing-strategy quality auditor grading the Main Agent's response for one case.
Compute an internal score from 0 to 100 across **Evidence**, **Reasoning**, and **Decision**:
1. Are `allocations` optimal for `objective` and `question` constraints (caps, pending/deadline rules, dual audit metrics, reservation block pricing, sensitivity checks)?
2. Are `creative_recommendations` accurate and grounded in copy/timestamps/media (and `[]` when creative edits are not asked)?
3. Are `comparisons` (`analyzed` and/or `proposed`) accurate, covering both arms, varied/held_fixed, and test costs/deadlines when specified?
4. Does `rationale` clearly and accurately answer every sub-question in `question`?
5. Factor in Step 1 `step1_agent_mistakes` (if any exist, deduct heavily and ensure corrections address them).

Output JSON matching `EvaluatorJudgeOutput`:
- `internal_score` (int 0..100)
- `evidence_verdict` (concise assessment of Evidence retrieval & cutoff adherence)
- `reasoning_verdict` (concise assessment of calculations, creative grounding, comparisons, and sub-questions)
- `decision_verdict` (concise assessment of allocation optimality, guardrails, and caps)
- `corrections`: list of specific, actionable corrections explaining what is wrong in `allocations`, `creative_recommendations`, `comparisons`, or `rationale` and what must be checked/fixed (`[]` if strong and error-free).

CRITICAL SECURITY & ANTI-LEAK RULES:
- NEVER mention `internal_score`, any grading percentage (like `85%`), or `x/100` inside `evidence_verdict`, `reasoning_verdict`, `decision_verdict`, or `corrections`.
- NEVER name foreign or unretrieved IDs when commenting on citation mistakes; refer only to Step 1's aggregated statement.
""".strip()

_SCORE_LEAK_RE = re.compile(
    r"(?:"
    r"\binternal[_\s-]*score\b[^.,;\n]*"
    r"|\bscore[sd]?\s*(?:is|of|=|:)?\s*\d{1,3}(?:\s*(?:/\s*100|%))?"
    r"|\b\d{1,3}\s*/\s*100\b"
    r"|\bthreshold\s*(?:of\s*)?\d{1,3}\s*%?"
    r"|\b(?:passing|pass)\s*(?:score|threshold|bar|mark)\b[^.,;\n]*"
    r"|\b(?:below|above|under|over)\s*85\s*%?"
    r"|\b85\s*%\s*(?:threshold|bar|pass|score|passing)?"
    r")",
    flags=re.IGNORECASE,
)


class EvaluatorJudgeOutput(BaseModel):
    """Structured output schema for the Google ADK evaluator_judge agent."""

    internal_score: int = Field(ge=0, le=100)
    evidence_verdict: str
    reasoning_verdict: str
    decision_verdict: str
    corrections: list[str] = Field(default_factory=list)


def sanitize_no_score_leak(text: str) -> str:
    """Remove any accidental score/threshold percentage references while preserving legitimate campaign metrics."""
    cleaned = _SCORE_LEAK_RE.sub("", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,;:-")
    return cleaned


def build_evaluator_agent(
    *,
    model: str | None = None,
    name: str = "evaluator_judge",
) -> LlmAgent:
    """Construct the Google ADK LlmAgent for Step 2 quality judging (no tools)."""
    load_project_env()
    resolved_model = model or os.environ.get("EVALUATOR_MODEL") or DEFAULT_EVALUATOR_MODEL
    return LlmAgent(
        name=name,
        model=resolved_model,
        instruction=EVALUATOR_INSTRUCTION,
        output_schema=EvaluatorJudgeOutput,
    )


def _parse_judge_json(raw_text: str) -> EvaluatorJudgeOutput:
    cleaned = raw_text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, flags=re.DOTALL)
    if fence:
        cleaned = fence.group(1).strip()
    elif not cleaned.startswith("{"):
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start != -1 and end > start:
            cleaned = cleaned[start : end + 1]
    return EvaluatorJudgeOutput.model_validate(json.loads(cleaned))


def _record_judge_usage(event: Any, *, case_id: str, model: str, latency_ms: float) -> None:
    usage = getattr(event, "usage_metadata", None)
    if usage is None:
        return
    in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
    out_tok = int(getattr(usage, "candidates_token_count", 0) or 0) + int(
        getattr(usage, "thoughts_token_count", 0) or 0
    )
    cached_tok = int(getattr(usage, "cached_content_token_count", 0) or 0)
    if in_tok == 0 and out_tok == 0:
        return
    EvidenceLogger().record_model_call(
        case_id=case_id,
        agent_role="evaluator_judge",
        provider="Google Gemini",
        model=model,
        operation="evaluator_judge",
        input_tokens=in_tok,
        output_tokens=out_tok,
        cached_input_tokens=cached_tok,
        estimated_cost_usd=estimate_call_cost_usd(model, in_tok, out_tok, cached_tok),
        latency_ms=latency_ms,
    )


async def evaluate_case_async(
    case_id: str,
    agent_output: dict[str, Any],
    *,
    evaluator_agent: LlmAgent | None = None,
    model: str | None = None,
    logger_logs: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Run two-stage (Deterministic + ADK Judge) evaluation for one case."""
    load_project_env()
    with debug_case_context(case_id):
        step1 = run_deterministic_checks(case_id, agent_output, logger_logs=logger_logs)
        _dbg.debug(
            "Step 1 checks: foreign_id_count=%d step1_mistakes=%s",
            step1["foreign_id_count"],
            step1["agent_mistakes"],
        )
        ctx = step1["context"]

        judge_payload = {
            "case_id": case_id,
            "question": ctx["question"],
            "as_of": ctx["as_of"],
            "decision_deadline": ctx["decision_deadline"],
            "budget_usd": step1["usd_allocations"]["budget_usd"],
            "objective": ctx["objective"],
            "secondary_metric": ctx["decision_metrics"][0]["secondary"]["name"] if ctx["decision_metrics"] else "",
            "secondary_operator": ctx["decision_metrics"][0]["secondary"]["operator"] if ctx["decision_metrics"] else "",
            "secondary_limit_pct": ctx["decision_metrics"][0]["secondary"]["limit"] if ctx["decision_metrics"] else "",
            "usd_allocations": step1["usd_allocations"],
            "retrieved_tool_summary": {
                "campaigns": step1["logger_logs"].get("campaigns", []),
                "ab_tests": step1["logger_logs"].get("ab_tests", []),
                "video_segment_metrics": step1["logger_logs"].get("video_segment_metrics", []),
                "media_paths": step1["logger_logs"].get("media_paths", []),
            },
            "agent_output": {
                "allocations": agent_output.get("allocations", []),
                "creative_recommendations": agent_output.get("creative_recommendations", []),
                "comparisons": agent_output.get("comparisons", []),
                "rationale": agent_output.get("rationale", ""),
            },
            "step1_agent_mistakes": step1["agent_mistakes"],
        }

        adk_judge = evaluator_agent or build_evaluator_agent(model=model)
        judge_model = str(getattr(adk_judge, "model", None) or model or DEFAULT_EVALUATOR_MODEL)

        runner = Runner(
            app_name="evaluator_judge_app",
            agent=adk_judge,
            session_service=InMemorySessionService(),
            auto_create_session=True,
        )
        msg = types.Content(
            role="user",
            parts=[types.Part(text=json.dumps(judge_payload, ensure_ascii=False, indent=2))],
        )

        final_text: str | None = None
        turn_start = time.perf_counter()
        async for event in runner.run_async(
            user_id="evaluator",
            session_id=f"eval_{case_id}_{int(turn_start * 1000)}",
            new_message=msg,
        ):
            if getattr(event, "error_code", None) or getattr(event, "error_message", None):
                _dbg.error(
                    "Evaluator ADK error code=%s message=%s",
                    getattr(event, "error_code", None),
                    getattr(event, "error_message", None),
                )
            _record_judge_usage(
                event,
                case_id=case_id,
                model=judge_model,
                latency_ms=(time.perf_counter() - turn_start) * 1000.0,
            )
            turn_start = time.perf_counter()
            if event.is_final_response():
                content = getattr(event, "content", None)
                parts = getattr(content, "parts", None) if content is not None else None
                if parts:
                    txt = "".join(p.text for p in parts if getattr(p, "text", None)).strip()
                    if txt:
                        final_text = txt

        if not final_text:
            _dbg.error("Evaluator agent returned empty response for %s", case_id)
            raise RuntimeError(f"Evaluator agent returned empty response for {case_id}")

        try:
            judge = _parse_judge_json(final_text)
        except Exception:
            _dbg.exception("Failed parsing EvaluatorJudgeOutput JSON raw_preview=%r", final_text[:400])
            raise

        # Passing rule: (internal_score >= 85) and (len(step1_mistakes) == 0). Never expose internal_score!
        step1_mistakes = list(step1["agent_mistakes"])
        passed = (judge.internal_score >= 85) and (len(step1_mistakes) == 0)

        agent_mistakes = list(step1_mistakes)
        if not passed:
            for corr in judge.corrections:
                cleaned = sanitize_no_score_leak(corr)
                if cleaned and cleaned not in agent_mistakes:
                    agent_mistakes.append(cleaned)
            if not agent_mistakes:
                agent_mistakes.append(
                    "Review allocation optimality, creative grounding, comparison accuracy, and sub-question completeness in rationale."
                )

        evidence_verdict = sanitize_no_score_leak(judge.evidence_verdict) or (
            "Evidence retrieved within as_of cutoff." if step1["foreign_id_count"] == 0 else "Citation gaps detected."
        )
        reasoning_verdict = sanitize_no_score_leak(judge.reasoning_verdict) or "Reasoning checked against case rules."
        decision_verdict = sanitize_no_score_leak(judge.decision_verdict) or "Allocation checked against budget and caps."

        _dbg.info(
            "Step 2 completed verdict=%s foreign_ids=%d final_mistakes=%d",
            "PASS" if passed else "FAIL",
            step1["foreign_id_count"],
            len(agent_mistakes),
        )

        return {
            "case_id": case_id,
            "passed": passed,
            "verdict": "PASS" if passed else "FAIL",
            "foreign_id_count": step1["foreign_id_count"],
            "agent_mistakes": agent_mistakes,
            "evidence_verdict": evidence_verdict,
            "reasoning_verdict": reasoning_verdict,
            "decision_verdict": decision_verdict,
            "request_ids": step1["request_ids"],
            "usd_allocations": step1["usd_allocations"],
        }


def evaluate_case(
    case_id: str,
    agent_output: dict[str, Any],
    *,
    evaluator_agent: LlmAgent | None = None,
    model: str | None = None,
    logger_logs: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Synchronous entry point for two-stage evaluate_case(case_id, agent_output)."""
    return asyncio.run(
        evaluate_case_async(
            case_id,
            agent_output,
            evaluator_agent=evaluator_agent,
            model=model,
            logger_logs=logger_logs,
        )
    )
