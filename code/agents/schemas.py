"""Pydantic schemas and JSON parser for the Main ADK Orchestrator Agent output."""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic import BaseModel, Field


class CreativeRec(BaseModel):
    """One creative edit or new creative brief item emitted by the Main Agent."""

    ad_variant_id: str | None = None
    element: str
    reference: str | None = None
    proposed_change: str
    source_id: str | None = None
    reason: str


class MainAgentOutput(BaseModel):
    """Exact 5-field Main Agent output payload before deterministic Phase 4 conversion."""

    allocations: list[list[str | float | int]] = Field(default_factory=list)
    creative_recommendations: list[CreativeRec] = Field(default_factory=list)
    comparisons: list[dict[str, Any]] = Field(default_factory=list)
    evidence_refs: dict[str, str] = Field(default_factory=dict)
    rationale: str


def parse_agent_json(raw_text: str) -> dict[str, Any]:
    """Extract and validate the MainAgentOutput 5-field JSON object from raw LLM output."""
    cleaned = raw_text.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, flags=re.DOTALL)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    elif not cleaned.startswith("{"):
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            cleaned = cleaned[start : end + 1]

    parsed = json.loads(cleaned)
    validated = MainAgentOutput.model_validate(parsed)
    return validated.model_dump()
