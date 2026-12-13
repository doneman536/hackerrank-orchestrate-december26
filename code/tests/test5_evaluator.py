"""Unit tests for Two-Stage Evaluator, ADK Retry Loop (<previous_mistakes>), and Report Generators."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

CODE_DIR = Path(__file__).resolve().parents[1]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from agents import build_main_agent, run_case_pipeline_async  # noqa: E402
from data import Data, SAMPLE_REQUESTS_PATH  # noqa: E402
from evaluation import (  # noqa: E402
    DEFAULT_EVALUATOR_MODEL,
    EvaluatorJudgeOutput,
    build_evaluator_agent,
    evaluate_case_async,
    generate_evaluation_report,
    generate_usage_report,
    parse_evidence_prefix,
    run_deterministic_checks,
)
from tools import EvidenceLogger, campaign_brief_tool, inspect_performance_metrics  # noqa: E402


class TestEvaluatorAndReports(unittest.TestCase):
    """Offline verification of Step 1 deterministic checks, Step 2 ADK judge, retries, and reports."""

    def setUp(self) -> None:
        EvidenceLogger.reset()
        Data.reset()

    def tearDown(self) -> None:
        Data.reset()
        EvidenceLogger.reset()

    def test_prefix_parsing_order_and_aggregated_foreign_id_rule(self) -> None:
        """Parse prefixes in exact order (ad-limit_ before ad_) and aggregate foreign/unretrieved IDs without leakage."""
        self.assertEqual(parse_evidence_prefix("ad-limit_01"), ("ad-limit_", "ad_limits"))
        self.assertEqual(parse_evidence_prefix("ad_12"), ("ad_", "ads"))
        self.assertEqual(parse_evidence_prefix("ab-test_01"), ("ab-test_", "ab_tests"))
        self.assertEqual(parse_evidence_prefix("outcome-report_02"), ("outcome-report_", "outcome_reports"))
        self.assertEqual(parse_evidence_prefix("secondary-report_02"), ("secondary-report_", "secondary_reports"))
        self.assertEqual(parse_evidence_prefix("video-segment_02"), ("video-segment_", "video_segment_metrics"))
        self.assertEqual(parse_evidence_prefix("media/starbucks/clip.mp4"), ("media/", "media_paths"))
        self.assertEqual(parse_evidence_prefix("unknown_123"), (None, None))

        Data(SAMPLE_REQUESTS_PATH)
        # Retrieve only campaign_brief and metrics WITHOUT video segments for case_01
        campaign_brief_tool("campaign_03", case_id="case_01")
        inspect_performance_metrics("case_01", include_video_segments=False)

        agent_output = {
            "allocations": [["ad_12", "scope_110", 55], ["ad_13", "scope_29", 110]],
            "creative_recommendations": [],
            "comparisons": [],
            "evidence_refs": {
                "case_01": "Valid retrieved case",
                "campaign_03": "Valid brief",
                "ad-limit_01": "Valid retrieved Boston limit",
                "ab-test_01": "Valid retrieved AB test",
                "ab-test_99": "FOREIGN ID - must NOT appear in mistakes text",
                "secondary-report_04": "Valid retrieved pending Seattle report",
                "video-segment_02": "Valid DB row BUT NOT RETRIEVED via tool!",
                "bogus_id_xyz": "Unparsed ID - must NOT appear in mistakes text",
            },
            "rationale": "Fund Boston text ad_12 ($55) and Seattle video ad_13 ($110).",
        }

        res = run_deterministic_checks("case_01", agent_output)
        # ab-test_99 (foreign), video-segment_02 (not retrieved in logs), bogus_id_xyz (unparsed) -> 3 mistakes
        self.assertEqual(res["foreign_id_count"], 3)
        joined = "\n".join(res["agent_mistakes"])
        self.assertIn(
            "3 mistakes have been made in citing IDs that do not belong to this case or were not retrieved from tools.",
            res["agent_mistakes"],
        )
        # Must NOT leak any invalid/unretrieved ID names
        self.assertNotIn("ab-test_99", joined)
        self.assertNotIn("video-segment_02", joined)
        self.assertNotIn("bogus_id_xyz", joined)
        # Must also flag missing video-segment retrieval since case_01 asks about opening video scene
        self.assertTrue(any("Video segment metrics" in m for m in res["agent_mistakes"]))

    def test_step1_cap_budget_ineligible_and_peer_sanity_checks(self) -> None:
        """Step 1 flags budget overruns, ineligible/peer allocations, cap violations, and missing ab-tests."""
        Data(SAMPLE_REQUESTS_PATH)
        inspect_performance_metrics("case_19")

        bad_output = {
            "allocations": [
                ["ad_82", "scope_74", 200],  # exceeds $182 budget
                ["ad_81", "scope_74", 10],   # fails 7% substitution guardrail
                ["ad_82", "scope_28", 10],   # scope_28 has max_spend_usd == 0
                ["ad_85", "scope_74", 10],   # peer / foreign ad to case_19
            ],
            "creative_recommendations": [],
            "comparisons": [],
            "evidence_refs": {"case_19": "Budget check"},
            "rationale": "Test sanity violations.",
        }
        res = run_deterministic_checks("case_19", bad_output)
        joined = "\n".join(res["agent_mistakes"])
        self.assertIn("exceeds budget_usd", joined)
        self.assertIn("secondary metric", joined)
        self.assertIn("max_spend_usd", joined)
        self.assertIn("ineligible scope, peer ad, missing placement", joined)
        self.assertNotIn("ad_85", joined)

    def test_step2_threshold_gating_and_no_percentage_leak(self) -> None:
        """Enforce internal >= 85 passing rule & len(agent_mistakes)==0 without leaking score percentages."""
        Data(SAMPLE_REQUESTS_PATH)
        eval_agent = build_evaluator_agent()
        self.assertEqual(eval_agent.model, DEFAULT_EVALUATOR_MODEL)
        self.assertIs(eval_agent.output_schema, EvaluatorJudgeOutput)

        campaign_brief_tool("campaign_18", case_id="case_19")
        inspect_performance_metrics("case_19")
        valid_output = {
            "allocations": [["ad_82", "scope_74", 81]],
            "creative_recommendations": [],
            "comparisons": [],
            "evidence_refs": {"case_19": "$182 budget", "scope_74": "Atlanta $81 cap", "ad_82": "Settled winner"},
            "rationale": "Commit $81 to ad_82 in Atlanta while keeping 4.76% <= 7% limit; revisit ad_84 after Jul 8.",
        }

        async def run_with_judge(score: int, corrections: list[str]) -> dict[str, Any]:
            judge_json = json.dumps(
                {
                    "internal_score": score,
                    "evidence_verdict": f"Checked cutoff as_of=2026-07-07 (internal_score={score}, threshold 85%).",
                    "reasoning_verdict": f"4.76% rate <= 7% passed; scored {score}/100 cleanly.",
                    "decision_verdict": "Allocated $182 cleanly.",
                    "corrections": [f"{c} (below 85% bar)" for c in corrections],
                }
            )

            async def fake_eval_run_async(self_r: Any, **kwargs: Any) -> Any:
                yield SimpleNamespace(
                    usage_metadata=SimpleNamespace(
                        prompt_token_count=300,
                        candidates_token_count=90,
                        thoughts_token_count=10,
                        cached_content_token_count=0,
                    ),
                    is_final_response=lambda: True,
                    content=SimpleNamespace(parts=[SimpleNamespace(text=judge_json)]),
                )

            with patch("evaluation.evaluator_agent.Runner.run_async", fake_eval_run_async):
                return await evaluate_case_async("case_19", valid_output, evaluator_agent=eval_agent)

        # Case A: score 84 (< 85) -> FAIL, and no 85% / score leak!
        res_84 = asyncio.run(run_with_judge(84, ["Clarify Chicago slot constraint"]))
        self.assertFalse(res_84["passed"])
        self.assertEqual(res_84["verdict"], "FAIL")
        self.assertNotIn("internal_score", res_84)
        combined_text = " ".join(
            [res_84["evidence_verdict"], res_84["reasoning_verdict"], res_84["decision_verdict"], *res_84["agent_mistakes"]]
        )
        self.assertNotIn("85%", combined_text)
        self.assertNotIn("84/100", combined_text)
        self.assertNotIn("internal_score", combined_text)
        # Preserve legitimate metric percentages
        self.assertIn("4.76%", res_84["reasoning_verdict"])
        self.assertIn("7%", res_84["reasoning_verdict"])

        # Case B: score 85 (>= 85) + 0 Step 1 mistakes -> PASS
        res_85 = asyncio.run(run_with_judge(85, []))
        self.assertTrue(res_85["passed"])
        self.assertEqual(res_85["verdict"], "PASS")
        self.assertEqual(res_85["agent_mistakes"], [])

        # Case C: score 95 (>= 85) BUT non-zero Step 1 mistakes -> FAIL
        bad_cite_output = dict(valid_output, evidence_refs={"case_19": "ok", "scope_9999": "foreign"})
        res_foreign = asyncio.run(
            evaluate_case_async_helper(bad_cite_output, eval_agent=eval_agent)
        )
        self.assertFalse(res_foreign["passed"])
        self.assertEqual(res_foreign["foreign_id_count"], 1)

    def test_retry_loop_with_previous_mistakes_and_reports(self) -> None:
        """Mock main_agent + evaluator_judge across retry loop (<previous_mistakes>) and generate reports."""
        Data(SAMPLE_REQUESTS_PATH)
        main_agent = build_main_agent()
        eval_agent = build_evaluator_agent()
        self.assertEqual(main_agent.model, "gemini-4-neon")
        self.assertEqual(eval_agent.model, "gemini-4-hydrogen")

        main_prompts: list[str] = []
        main_calls = 0
        eval_calls = 0

        async def fake_main_run_async(self_r: Any, *, new_message: Any, **kwargs: Any) -> Any:
            nonlocal main_calls
            main_calls += 1
            main_prompts.append(new_message.parts[0].text)
            if main_calls == 1:
                # Attempt 0: retrieves metrics WITHOUT video segments & cites bogus ID
                inspect_performance_metrics("case_01", include_video_segments=False)
                payload = {
                    "allocations": [["ad_13", "scope_110", 55]],  # fails 12% > 10% uninstall
                    "creative_recommendations": [],
                    "comparisons": [],
                    "evidence_refs": {"scope_999": "foreign citation", "scope_110": "ok"},
                    "rationale": "Attempt 0 faulty draft.",
                }
            else:
                # Attempt 1 (retry): calls brief + video segments + returns clean grounded answer
                campaign_brief_tool("campaign_03", case_id="case_01")
                inspect_performance_metrics("case_01", include_video_segments=True, include_ad_copy=True)
                payload = {
                    "allocations": [["ad_12", "scope_110", 55], ["ad_13", "scope_29", 110]],
                    "creative_recommendations": [
                        {
                            "ad_variant_id": "ad_13",
                            "element": "video opening",
                            "reference": "00:03–00:04",
                            "proposed_change": "Open with the phone pickup shot.",
                            "source_id": "video-segment_02",
                            "reason": "Drew 36 CTA clicks across 690 starts.",
                        }
                    ],
                    "comparisons": [],
                    "evidence_refs": {
                        "case_01": "$180 budget, 10% uninstall cap",
                        "campaign_03": "Starbucks campaign brief",
                        "scope_110": "Boston eligible",
                        "scope_29": "Seattle $110 cap",
                        "ad-limit_01": "ad_12 $55 Boston cap",
                        "ab-test_01": "Boston text vs video test",
                        "video-segment_02": "00:03–00:04 phone shot",
                    },
                    "rationale": "Fund ad_12 ($55) in Boston and ad_13 ($110) in Seattle; test ad_13 opening from 00:03-00:04.",
                }

            yield SimpleNamespace(
                usage_metadata=SimpleNamespace(
                    prompt_token_count=400,
                    candidates_token_count=100,
                    thoughts_token_count=20,
                    cached_content_token_count=50,
                ),
                is_final_response=lambda: True,
                content=SimpleNamespace(parts=[SimpleNamespace(text=json.dumps(payload))]),
            )

        async def fake_eval_run_async(self_r: Any, **kwargs: Any) -> Any:
            nonlocal eval_calls
            eval_calls += 1
            score = 62 if eval_calls == 1 else 94
            corrs = ["Fix Boston allocation guardrail failure and retrieve video segments."] if eval_calls == 1 else []
            judge_payload = {
                "internal_score": score,
                "evidence_verdict": "All retrieved IDs verified at as_of.",
                "reasoning_verdict": "CPO rankings, AB test arms, and pending deadline explained.",
                "decision_verdict": "Respects $55 Boston cap, $110 Seattle cap, and $180 budget.",
                "corrections": corrs,
            }
            yield SimpleNamespace(
                usage_metadata=SimpleNamespace(
                    prompt_token_count=250,
                    candidates_token_count=80,
                    thoughts_token_count=10,
                    cached_content_token_count=0,
                ),
                is_final_response=lambda: True,
                content=SimpleNamespace(parts=[SimpleNamespace(text=json.dumps(judge_payload))]),
            )

        async def fake_dispatch_run_async(self_r: Any, *, new_message: Any, **kwargs: Any) -> Any:
            if self_r.agent.name == "campaign_orchestrator":
                async for ev in fake_main_run_async(self_r, new_message=new_message, **kwargs):
                    yield ev
            else:
                async for ev in fake_eval_run_async(self_r, **kwargs):
                    yield ev

        with patch.dict(
            os.environ,
            {
                "ORCHESTRATE_MODEL_PRICES": json.dumps(
                    {
                        "gemini-4-neon": {"input": 2.0, "output": 8.0, "cached_input": 0.5},
                        "gemini-4-hydrogen": {"input": 1.0, "output": 4.0, "cached_input": 0.25},
                    }
                )
            },
        ):
            with patch("google.adk.runners.Runner.run_async", fake_dispatch_run_async):
                outcome = asyncio.run(
                    run_case_pipeline_async(
                        "case_01",
                        agent=main_agent,
                        evaluator_agent=eval_agent,
                        max_retries=2,
                        enable_evaluator=True,
                    )
                )

        self.assertEqual(main_calls, 2)
        self.assertEqual(eval_calls, 2)
        self.assertEqual(len(main_prompts), 2)
        self.assertNotIn("<previous_mistakes>", main_prompts[0])
        self.assertIn("<previous_mistakes>", main_prompts[1])
        self.assertIn("1 mistakes have been made in citing IDs", main_prompts[1])
        self.assertNotIn("scope_999", main_prompts[1])
        self.assertTrue(outcome["evaluation"]["passed"])
        self.assertEqual(outcome["row"]["unallocated_budget_usd"], 15)

        with tempfile.TemporaryDirectory() as tmp_name:
            tmp_dir = Path(tmp_name)
            eval_md = generate_evaluation_report(
                [outcome["evaluation"]],
                output_path=tmp_dir / "evaluation.md",
                expected_case_ids=["case_01"],
            )
            usage_md = generate_usage_report(
                EvidenceLogger().get_model_calls(),
                num_requests=1,
                output_path=tmp_dir / "usage_report.md",
            )
            eval_text = eval_md.read_text(encoding="utf-8")
            usage_text = usage_md.read_text(encoding="utf-8")

        self.assertIn("### case_01 — PASS", eval_text)
        self.assertIn("Evidence:", eval_text)
        self.assertIn("Reasoning:", eval_text)
        self.assertIn("Decision:", eval_text)
        self.assertIn("Trace Request IDs:", eval_text)
        self.assertNotIn("85%", eval_text)
        self.assertNotIn("94", eval_text)

        self.assertIn("gemini-4-neon", usage_text)
        self.assertIn("gemini-4-hydrogen", usage_text)
        self.assertIn("campaign_orchestrator", usage_text)
        self.assertIn("evaluator_judge", usage_text)
        self.assertIn("Total Model Calls:** 4", usage_text)
        self.assertIn("$0.00", usage_text)


async def evaluate_case_async_helper(agent_output: dict[str, Any], *, eval_agent: Any) -> dict[str, Any]:
    judge_json = json.dumps(
        {
            "internal_score": 95,
            "evidence_verdict": "Citation check",
            "reasoning_verdict": "Solid",
            "decision_verdict": "Optimal",
            "corrections": [],
        }
    )

    async def fake_eval_run_async(self_r: Any, **kwargs: Any) -> Any:
        yield SimpleNamespace(
            usage_metadata=None,
            is_final_response=lambda: True,
            content=SimpleNamespace(parts=[SimpleNamespace(text=judge_json)]),
        )

    with patch("evaluation.evaluator_agent.Runner.run_async", fake_eval_run_async):
        return await evaluate_case_async("case_19", agent_output, evaluator_agent=eval_agent)


if __name__ == "__main__":
    unittest.main(verbosity=2)
