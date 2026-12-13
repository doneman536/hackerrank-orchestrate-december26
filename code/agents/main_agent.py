"""Google ADK 2.16.1 Main Orchestrator Agent wiring and single-case execution runner."""

from __future__ import annotations

import asyncio
import json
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
from tools import (
    EvidenceLogger,
    campaign_brief_tool,
    inspect_media_tool,
    inspect_performance_metrics,
)
from validation import ValidationError, validate_and_convert_case

DEFAULT_AGENT_MODEL = "gemini-2.5-pro"


def build_main_agent(
    *,
    model: str = DEFAULT_AGENT_MODEL,
    name: str = "campaign_orchestrator",
) -> LlmAgent:
    """Construct the Google ADK LlmAgent wired with all 3 campaign/performance/media tools."""
    return LlmAgent(
        name=name,
        model=model,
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
        raise RuntimeError(f"Agent produced empty final response for {case_id}")
    return final_text


async def run_case_with_adk(
    case_id: str,
    *,
    model: str = DEFAULT_AGENT_MODEL,
    agent: LlmAgent | None = None,
    max_repair_turns: int = 1,
    fallback_on_validation_error: bool = True,
) -> dict[str, Any]:
    """Run one case through the Main ADK Agent, validate deterministically, and convert to output.csv row."""
    data = Data()
    req_df = data.get_requests()
    matched = req_df[req_df["case_id"] == case_id]
    if matched.empty:
        raise KeyError(f"Unknown case_id '{case_id}'")
    req_row = matched.iloc[0].to_dict()

    adk_agent = agent or build_main_agent(model=model)
    session_service = InMemorySessionService()
    runner = Runner(
        app_name="campaign_orchestrator_app",
        agent=adk_agent,
        session_service=session_service,
        auto_create_session=True,
    )
    session_id = f"session_{case_id}"
    user_id = "orchestrator"

    logger = EvidenceLogger()
    logger.set_active_case(case_id)
    try:
        prompt_text = format_client_request(req_row)
        raw_text = await _run_adk_message(
            runner,
            case_id=case_id,
            user_id=user_id,
            session_id=session_id,
            text=prompt_text,
            model_name=model,
        )
        agent_output = parse_agent_json(raw_text)

        for attempt in range(max_repair_turns + 1):
            try:
                return validate_and_convert_case(case_id, agent_output, auto_repair=False)
            except ValidationError as exc:
                if attempt < max_repair_turns:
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
                        session_id=session_id,
                        text=repair_prompt,
                        model_name=model,
                    )
                    agent_output = parse_agent_json(raw_text)
                    continue
                if fallback_on_validation_error:
                    return validate_and_convert_case(case_id, agent_output, auto_repair=True)
                raise
    finally:
        logger.set_active_case(None)

    raise RuntimeError(f"Unreachable state in run_case_with_adk for {case_id}")


def run_case(
    case_id: str,
    *,
    model: str = DEFAULT_AGENT_MODEL,
    agent: LlmAgent | None = None,
    max_repair_turns: int = 1,
    fallback_on_validation_error: bool = True,
) -> dict[str, Any]:
    """Synchronous convenience wrapper around run_case_with_adk."""
    return asyncio.run(
        run_case_with_adk(
            case_id,
            model=model,
            agent=agent,
            max_repair_turns=max_repair_turns,
            fallback_on_validation_error=fallback_on_validation_error,
        )
    )
