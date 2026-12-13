"""Google ADK 2.16.1 Main Orchestrator Agent wiring, evaluator retry loop, and execution runner."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import time
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

CODE_DIR = Path(__file__).resolve().parents[1]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from agents.prompts import MAIN_AGENT_INSTRUCTION, format_client_request
from agents.schemas import MainAgentOutput, parse_agent_json
from data import Data
from debug_logger import debug_case_context, get_debug_logger
from env import estimate_call_cost_usd, load_project_env
from tools import (
    EvidenceLogger,
    campaign_brief_tool,
    inspect_media_tool,
    inspect_performance_metrics,
)
from validation import ValidationError, validate_and_convert_case

DEFAULT_AGENT_MODEL = "gemini-4-neon"
_dbg = get_debug_logger("main_agent")


def build_main_agent(
    *,
    model: str | None = None,
    name: str = "campaign_orchestrator",
) -> LlmAgent:
    """Construct the Google ADK LlmAgent wired with all 3 campaign/performance/media tools."""
    load_project_env()
    resolved_model = model or os.environ.get("MAIN_AGENT_MODEL") or DEFAULT_AGENT_MODEL
    return LlmAgent(
        name=name,
        model=resolved_model,
        instruction=MAIN_AGENT_INSTRUCTION,
        tools=[
            campaign_brief_tool,
            inspect_performance_metrics,
            inspect_media_tool,
        ],
        output_schema=MainAgentOutput,
    )


def _record_usage_from_event(event: Any, *, case_id: str, model: str, latency_ms: float) -> None:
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
        agent_role="campaign_orchestrator",
        provider="Google Gemini",
        model=model,
        operation="adk_turn",
        input_tokens=in_tok,
        output_tokens=out_tok,
        cached_input_tokens=cached_tok,
        estimated_cost_usd=estimate_call_cost_usd(model, in_tok, out_tok, cached_tok),
        latency_ms=latency_ms,
    )


def _extract_final_text(event: Any) -> str | None:
    content = getattr(event, "content", None)
    parts = getattr(content, "parts", None) if content is not None else None
    if not parts:
        return None
    texts = [p.text for p in parts if getattr(p, "text", None)]
    return "".join(texts).strip() if texts else None


async def _run_adk_message(
    runner: Runner,
    *,
    case_id: str,
    user_id: str,
    session_id: str,
    text: str,
    model_name: str,
) -> str:
    msg = types.Content(role="user", parts=[types.Part(text=text)])
    final_text: str | None = None
    turn_start = time.perf_counter()

    async for event in runner.run_async(
        user_id=user_id,
        session_id=session_id,
        new_message=msg,
    ):
        if getattr(event, "error_code", None) or getattr(event, "error_message", None):
            _dbg.error(
                "ADK event error session=%s code=%s message=%s",
                session_id,
                getattr(event, "error_code", None),
                getattr(event, "error_message", None),
            )
        content = getattr(event, "content", None)
        for part in (getattr(content, "parts", None) or []):
            if getattr(part, "function_call", None):
                fc = part.function_call
                _dbg.debug("LLM tool_call -> %s(%s)", getattr(fc, "name", "?"), getattr(fc, "args", {}))
        _record_usage_from_event(
            event,
            case_id=case_id,
            model=model_name,
            latency_ms=(time.perf_counter() - turn_start) * 1000.0,
        )
        turn_start = time.perf_counter()
        if event.is_final_response():
            extracted = _extract_final_text(event)
            if extracted:
                final_text = extracted

    if not final_text:
        _dbg.error("Agent returned empty final response for session=%s", session_id)
        raise RuntimeError(f"Agent produced empty final response for {case_id}")
    return final_text


async def run_case_pipeline_async(
    case_id: str,
    *,
    model: str | None = None,
    evaluator_model: str | None = None,
    agent: LlmAgent | None = None,
    evaluator_agent: LlmAgent | None = None,
    max_retries: int = 2,
    max_repair_turns: int = 1,
    fallback_on_validation_error: bool = True,
    enable_evaluator: bool = True,
) -> dict[str, Any]:
    """Run main_agent -> evaluate_case (up to max_retries=2 with <previous_mistakes>) -> Phase 4 validation."""
    load_project_env()
    data = Data()
    req_df = data.get_requests()
    matched = req_df[req_df["case_id"] == case_id]
    if matched.empty:
        raise KeyError(f"Unknown case_id '{case_id}'")
    req_row = matched.iloc[0].to_dict()

    adk_agent = agent or build_main_agent(model=model)
    agent_model_name = str(getattr(adk_agent, "model", None) or model or DEFAULT_AGENT_MODEL)

    if enable_evaluator:
        from evaluation.evaluator_agent import evaluate_case_async

    logger = EvidenceLogger()
    logger.set_active_case(case_id)
    previous_mistakes: list[str] = []
    agent_output: dict[str, Any] = {}
    eval_result: dict[str, Any] | None = None
    runner: Runner | None = None
    user_id = "orchestrator"
    last_session_id = f"session_{case_id}_0"
    case_start = time.perf_counter()

    with debug_case_context(case_id):
        _dbg.info("Starting pipeline model=%s enable_evaluator=%s max_retries=%d", agent_model_name, enable_evaluator, max_retries)
        try:
            total_attempts = (1 + max(0, max_retries)) if enable_evaluator else 1
            for attempt in range(total_attempts):
                session_service = InMemorySessionService()
                runner = Runner(
                    app_name="campaign_orchestrator_app",
                    agent=adk_agent,
                    session_service=session_service,
                    auto_create_session=True,
                )
                last_session_id = f"session_{case_id}_attempt_{attempt}"
                _dbg.info("Main agent attempt=%d/%d mistakes_passed=%d", attempt, total_attempts - 1, len(previous_mistakes))
                prompt_text = format_client_request(
                    req_row,
                    previous_mistakes=previous_mistakes if attempt > 0 else None,
                )
                raw_text = await _run_adk_message(
                    runner,
                    case_id=case_id,
                    user_id=user_id,
                    session_id=last_session_id,
                    text=prompt_text,
                    model_name=agent_model_name,
                )
                try:
                    agent_output = parse_agent_json(raw_text)
                except Exception:
                    _dbg.exception("Failed parsing MainAgentOutput JSON on attempt=%d raw_preview=%r", attempt, raw_text[:400])
                    raise

                if not enable_evaluator:
                    break

                eval_result = await evaluate_case_async(
                    case_id,
                    agent_output,
                    evaluator_agent=evaluator_agent,
                    model=evaluator_model,
                )
                if eval_result["passed"]:
                    _dbg.info("Evaluator PASS on attempt=%d", attempt)
                    break
                previous_mistakes = list(eval_result["agent_mistakes"])
                _dbg.warning("Evaluator FAIL on attempt=%d mistakes=%s", attempt, previous_mistakes)

            # Phase 4 deterministic conversion & validation (with optional schema/cap repair turn)
            row: dict[str, Any] | None = None
            assert runner is not None
            for repair_idx in range(max_repair_turns + 1):
                try:
                    row = validate_and_convert_case(case_id, agent_output, auto_repair=False)
                    break
                except ValidationError as exc:
                    _dbg.warning("Phase 4 ValidationError repair_idx=%d violations=%s", repair_idx, exc.violations)
                    if repair_idx < max_repair_turns:
                        repair_prompt = (
                            "Your previous JSON violated deterministic validation constraints:\n"
                            f"{json.dumps(exc.violations, ensure_ascii=False)}\n"
                            "Fix ONLY the violations while keeping all retrieved evidence accurate, "
                            "and return ONLY valid JSON matching MainAgentOutput."
                        )
                        raw_text = await _run_adk_message(
                            runner,
                            case_id=case_id,
                            user_id=user_id,
                            session_id=last_session_id,
                            text=repair_prompt,
                            model_name=agent_model_name,
                        )
                        agent_output = parse_agent_json(raw_text)
                        continue
                    if fallback_on_validation_error:
                        _dbg.warning("Falling back to deterministic baseline auto_repair for %s", case_id)
                        row = validate_and_convert_case(case_id, agent_output, auto_repair=True)
                        break
                    raise

            assert row is not None
            _dbg.info(
                "Completed case elapsed_ms=%.1f alloc_count=%d unallocated=%s",
                (time.perf_counter() - case_start) * 1000.0,
                len(row["allocations_json"]),
                row["unallocated_budget_usd"],
            )
            return {
                "row": row,
                "agent_output": agent_output,
                "evaluation": eval_result,
            }
        except Exception:
            _dbg.exception("Unhandled failure processing case %s", case_id)
            raise
        finally:
            logger.set_active_case(None)


async def run_case_with_adk(
    case_id: str,
    *,
    model: str | None = None,
    evaluator_model: str | None = None,
    agent: LlmAgent | None = None,
    evaluator_agent: LlmAgent | None = None,
    max_retries: int = 2,
    max_repair_turns: int = 1,
    fallback_on_validation_error: bool = True,
    enable_evaluator: bool = True,
) -> dict[str, Any]:
    """Run one case through the Main ADK Agent, Evaluator, and Phase 4 converter, returning the CSV row."""
    outcome = await run_case_pipeline_async(
        case_id,
        model=model,
        evaluator_model=evaluator_model,
        agent=agent,
        evaluator_agent=evaluator_agent,
        max_retries=max_retries,
        max_repair_turns=max_repair_turns,
        fallback_on_validation_error=fallback_on_validation_error,
        enable_evaluator=enable_evaluator,
    )
    return outcome["row"]


def run_case(
    case_id: str,
    *,
    model: str | None = None,
    evaluator_model: str | None = None,
    agent: LlmAgent | None = None,
    evaluator_agent: LlmAgent | None = None,
    max_retries: int = 2,
    max_repair_turns: int = 1,
    fallback_on_validation_error: bool = True,
    enable_evaluator: bool = True,
) -> dict[str, Any]:
    """Synchronous convenience wrapper around run_case_with_adk."""
    return asyncio.run(
        run_case_with_adk(
            case_id,
            model=model,
            evaluator_model=evaluator_model,
            agent=agent,
            evaluator_agent=evaluator_agent,
            max_retries=max_retries,
            max_repair_turns=max_repair_turns,
            fallback_on_validation_error=fallback_on_validation_error,
            enable_evaluator=enable_evaluator,
        )
    )
