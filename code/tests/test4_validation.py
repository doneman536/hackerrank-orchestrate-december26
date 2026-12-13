"""Unit tests for Phase 3 Main ADK Agent wiring and Phase 4 deterministic validation & CSV output."""

from __future__ import annotations

import asyncio
import csv
import json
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

from agents import (  # noqa: E402
    MAIN_AGENT_INSTRUCTION,
    MainAgentOutput,
    build_main_agent,
    format_client_request,
    parse_agent_json,
    run_case_with_adk,
)
from data import Data, SAMPLE_REQUESTS_PATH  # noqa: E402
from tools import EvidenceLogger  # noqa: E402
from validation import (  # noqa: E402
    OUTPUT_HEADER,
    ValidationError,
    build_case_context,
    solve_baseline_allocations,
    validate_and_convert_case,
    write_output_csv,
)


class TestPhase3AndPhase4(unittest.TestCase):
    """Verify deterministic metrics, validator rules, CSV writer, and ADK agent orchestration."""

    def setUp(self) -> None:
        EvidenceLogger.reset()
        Data.reset()

    def tearDown(self) -> None:
        Data.reset()
        EvidenceLogger.reset()

    def test_sample_output_37_parity_and_validation(self) -> None:
        """All 37 sample_output.csv rows match deterministic decision_metrics_json & pass validator."""
        data = Data(SAMPLE_REQUESTS_PATH)
        sample_csv = data.dataset_dir / "sample_output.csv"
        with sample_csv.open("r", encoding="utf-8", newline="") as handle:
            sample_rows = list(csv.DictReader(handle))

        self.assertEqual(len(sample_rows), 37)

        converted_rows: list[dict[str, Any]] = []
        for srow in sample_rows:
            cid = srow["case_id"]
            ctx = build_case_context(cid)

            exp_dm = json.loads(srow["decision_metrics_json"])
            got_by_pair = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in ctx["decision_metrics"]}
            exp_by_pair = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in exp_dm}
            self.assertEqual(set(got_by_pair.keys()), set(exp_by_pair.keys()), f"Pair mismatch in {cid}")

            for pair, exp_m in exp_by_pair.items():
                got_m = got_by_pair[pair]
                self.assertEqual(got_m["primary"], exp_m["primary"], f"{cid} {pair} primary mismatch")
                self.assertEqual(
                    set(got_m["secondary"].keys()),
                    {"name", "unit", "value", "status", "limit", "operator", "meets_limit"},
                )
                for sec_key, sec_val in got_m["secondary"].items():
                    self.assertEqual(
                        sec_val,
                        exp_m["secondary"].get(sec_key),
                        f"{cid} {pair} secondary.{sec_key} mismatch",
                    )
                if "spend_usd" in exp_m:
                    self.assertEqual(got_m["spend_usd"], exp_m["spend_usd"], f"{cid} {pair} spend mismatch")
                if "qualifying_outcomes" in exp_m:
                    self.assertEqual(
                        got_m["qualifying_outcomes"],
                        exp_m["qualifying_outcomes"],
                        f"{cid} {pair} outcomes mismatch",
                    )

            exp_allocs = json.loads(srow["allocations_json"])
            agent_allocs = [[a["ad_variant_id"], a["scope"]["scope_id"], a["allocation_usd"]] for a in exp_allocs]
            exp_refs = {ref["source_id"]: ref["detail"] for ref in json.loads(srow["evidence_refs_json"])}
            agent_payload = {
                "allocations": agent_allocs,
                "creative_recommendations": json.loads(srow["creative_recommendations_json"]),
                "comparisons": json.loads(srow["comparisons_json"]),
                "evidence_refs": exp_refs,
                "rationale": srow["rationale"],
            }
            converted = validate_and_convert_case(cid, agent_payload)
            self.assertEqual(
                str(converted["unallocated_budget_usd"]),
                str(srow["unallocated_budget_usd"]),
                f"{cid} unallocated mismatch",
            )
            converted_rows.append(converted)

        # Verify atomic LF UTF-8 CSV write and full round-trip on all 37 sample rows.
        with tempfile.TemporaryDirectory() as tmp_name:
            out_path = Path(tmp_name) / "sample_out.csv"
            write_output_csv(
                converted_rows,
                output_path=out_path,
                expected_case_ids=[r["case_id"] for r in sample_rows],
            )
            raw = out_path.read_bytes()
            self.assertNotIn(b"\r\n", raw)
            with out_path.open("r", encoding="utf-8", newline="") as handle:
                reader = csv.DictReader(handle)
                self.assertEqual(reader.fieldnames, OUTPUT_HEADER)
                round_trip = list(reader)
            self.assertEqual(len(round_trip), 37)

    def test_edge_cases_36_58_59_382_and_multi_delivery_zero_outcomes(self) -> None:
        """Verify case_36, case_58, case_59, case_382, case_100, case_107, and case_55/109."""
        Data()  # REAL_REQUESTS_PATH (500 cases)

        # case_36: question-text effective signed contribution ($22 for ad_09, $25 for ad_11)
        ctx_36 = build_case_context("case_36")
        dm_36 = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in ctx_36["decision_metrics"]}
        self.assertEqual(dm_36[("ad_09", "scope_1379")]["primary"]["value"], 4819.36)
        self.assertEqual(dm_36[("ad_11", "scope_1379")]["primary"]["value"], 4259.36)
        self.assertEqual(solve_baseline_allocations(ctx_36), [["ad_09", "scope_1379", 125]])

        # case_58: multi-delivery ad_184 pending outcomes vs settled ad_131
        ctx_58 = build_case_context("case_58")
        dm_58 = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in ctx_58["decision_metrics"]}
        self.assertEqual(dm_58[("ad_184", "scope_241")]["spend_usd"], 615.9)
        self.assertIsNone(dm_58[("ad_184", "scope_241")]["qualifying_outcomes"])
        self.assertEqual(dm_58[("ad_184", "scope_241")]["primary"]["status"], "pending")
        self.assertEqual(dm_58[("ad_184", "scope_241")]["secondary"]["value"], 8.77)
        self.assertEqual(solve_baseline_allocations(ctx_58), [["ad_131", "scope_241", 120]])

        with self.assertRaises(ValidationError) as err_58:
            validate_and_convert_case(
                "case_58",
                {
                    "allocations": [["ad_184", "scope_241", 120]],
                    "creative_recommendations": [],
                    "comparisons": [],
                    "evidence_refs": {},
                    "rationale": "Attempt pending ad.",
                },
            )
        self.assertIn("pending", err_58.exception.violations[0])

        # case_59: active ad_limits contribution ($9.20/$6.30 - $0.55) ignoring future 2026-07-25 $11.45
        ctx_59 = build_case_context("case_59")
        dm_59 = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in ctx_59["decision_metrics"]}
        self.assertEqual(dm_59[("ad_101", "scope_340")]["primary"]["value"], 359.8)
        self.assertEqual(dm_59[("ad_102", "scope_340")]["primary"]["value"], 240.8)
        self.assertEqual(solve_baseline_allocations(ctx_59), [["ad_101", "scope_340", 135]])

        with self.assertRaises(ValidationError):
            validate_and_convert_case(
                "case_59",
                {
                    "allocations": [["ad_101", "scope_340", 65], ["ad_102", "scope_340", 70]],
                    "creative_recommendations": [],
                    "comparisons": [],
                    "evidence_refs": {},
                    "rationale": "Split reservation.",
                },
            )

        # case_382: sibling live_mode_misrouting_rate audit + >= 95% first-attempt share
        ctx_382 = build_case_context("case_382")
        self.assertEqual(solve_baseline_allocations(ctx_382), [["ad_107", "scope_525", 140]])
        sib = ctx_382["cohorts_by_pair"][("ad_107", "scope_525")]["sibling_audits"]["live_mode_misrouting_rate"]
        self.assertEqual(sib, {"status": "confirmed", "numerator": 0, "denominator": 376})

        # Confirm zero-misroute guard rejects simulated non-zero misroute
        ctx_382["cohorts_by_pair"][("ad_107", "scope_525")]["sibling_audits"]["live_mode_misrouting_rate"][
            "numerator"
        ] = 2
        with patch("validation.post_validator.build_case_context", return_value=ctx_382):
            with self.assertRaises(ValidationError) as err_382:
                validate_and_convert_case(
                    "case_382",
                    {
                        "allocations": [["ad_107", "scope_525", 140]],
                        "creative_recommendations": [],
                        "comparisons": [],
                        "evidence_refs": {},
                        "rationale": "Misrouted test.",
                    },
                )
            self.assertIn("live_mode_misrouting_rate", err_382.exception.violations[0])

        # case_100: active ad_limit ($95) wins over provisional ($75) & excludes future ($160)
        ok_100 = validate_and_convert_case(
            "case_100",
            {
                "allocations": [["ad_127", "scope_1383", 95]],
                "creative_recommendations": [],
                "comparisons": [],
                "evidence_refs": {},
                "rationale": "Respect current signed $95 clearance.",
            },
        )
        self.assertEqual(ok_100["allocations_json"][0]["allocation_usd"], 95)
        with self.assertRaises(ValidationError):
            validate_and_convert_case(
                "case_100",
                {
                    "allocations": [["ad_127", "scope_1383", 120]],
                    "creative_recommendations": [],
                    "comparisons": [],
                    "evidence_refs": {},
                    "rationale": "Exceed active $95 limit using future $160 limit.",
                },
            )

        # case_55: zero qualifying_outcomes -> primary.status == "unavailable" and un-fundable
        ctx_55 = build_case_context("case_55")
        dm_55 = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in ctx_55["decision_metrics"]}
        self.assertEqual(dm_55[("ad_46", "scope_338")]["qualifying_outcomes"], 0)
        self.assertEqual(dm_55[("ad_46", "scope_338")]["primary"]["status"], "unavailable")
        self.assertIsNone(dm_55[("ad_46", "scope_338")]["primary"]["value"])

        # case_107: multi-delivery pooling sums spend, outcomes, and numerator/denominator
        ctx_107 = build_case_context("case_107")
        dm_107 = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in ctx_107["decision_metrics"]}
        self.assertEqual(dm_107[("ad_156", "scope_160")]["spend_usd"], 582.48)
        self.assertEqual(dm_107[("ad_156", "scope_160")]["qualifying_outcomes"], 168)
        self.assertEqual(dm_107[("ad_156", "scope_160")]["primary"]["value"], 3.47)
        self.assertEqual(dm_107[("ad_156", "scope_160")]["secondary"]["value"], 8.55)

    def test_evidence_filtering_core_injection_and_auto_repair(self) -> None:
        """Reject hallucinated/post-cutoff evidence IDs, auto-inject core IDs, and verify auto_repair."""
        Data(SAMPLE_REQUESTS_PATH)
        out = validate_and_convert_case(
            "case_19",
            {
                "allocations": [["ad_82", "scope_28", 120]],
                "creative_recommendations": [],
                "comparisons": [],
                "evidence_refs": {
                    "case_19": "Approved Atlanta spend.",
                    "secondary-report_339": "POST-CUTOFF LEAK SHOULD BE REJECTED",
                    "hallucinated_999": "FABRICATED ID SHOULD BE REJECTED",
                },
                "rationale": "Allocate within budget using settled candidates.\nAvoid pending candidate.",
            },
            auto_repair=True,
        )
        ref_ids = {r["source_id"] for r in out["evidence_refs_json"]}
        self.assertNotIn("secondary-report_339", ref_ids)
        self.assertNotIn("hallucinated_999", ref_ids)
        self.assertIn("case_19", ref_ids)
        self.assertIn("scope_74", ref_ids)
        self.assertNotIn("\n", out["rationale"])

        # Reject invalid allocation in strict mode (auto_repair=False), repair cleanly when auto_repair=True
        bad_payload = {
            "allocations": [["ad_81", "scope_28", 182]],  # fails guardrail or exceeds budget
            "creative_recommendations": [],
            "comparisons": [],
            "evidence_refs": {},
            "rationale": "Bad candidate test.",
        }
        with self.assertRaises(ValidationError):
            validate_and_convert_case("case_19", bad_payload, auto_repair=False)
        repaired = validate_and_convert_case("case_19", bad_payload, auto_repair=True)
        self.assertLessEqual(
            sum(a["allocation_usd"] for a in repaired["allocations_json"]),
            182,
        )

    def test_phase3_adk_agent_wiring_and_repair_loop(self) -> None:
        """Verify build_main_agent(), prompt wrapping, JSON parsing, and 1-turn repair in run_case_with_adk."""
        Data(SAMPLE_REQUESTS_PATH)
        agent = build_main_agent()
        self.assertEqual(agent.name, "campaign_orchestrator")
        self.assertEqual(agent.model, "gemini-4-neon")
        self.assertIs(agent.output_schema, MainAgentOutput)
        self.assertEqual(
            [fn.__name__ for fn in agent.tools],
            ["campaign_brief_tool", "inspect_performance_metrics", "inspect_media_tool"],
        )
        self.assertIn("<client_request>", MAIN_AGENT_INSTRUCTION)

        req_row = Data().get_requests()[Data().get_requests()["case_id"] == "case_01"].iloc[0].to_dict()
        prompt = format_client_request(req_row)
        self.assertTrue(prompt.startswith("<client_request>"))
        self.assertTrue(prompt.endswith("</client_request>"))
        self.assertIn('"case_id": "case_01"', prompt)

        valid_case01 = json.dumps(
            {
                "allocations": [["ad_12", "scope_110", 55], ["ad_13", "scope_29", 110]],
                "creative_recommendations": [],
                "comparisons": [],
                "evidence_refs": {"case_01": "$180 budget"},
                "rationale": "Fund Boston text ad_12 ($55 cap) and Seattle video ad_13 ($110 cap).",
            }
        )
        invalid_case01 = json.dumps(
            {
                "allocations": [["ad_13", "scope_110", 55]],  # ad_13 in Boston fails 12% > 10% uninstall limit!
                "creative_recommendations": [],
                "comparisons": [],
                "evidence_refs": {},
                "rationale": "Wrongly pick failing ad_13 in Boston.",
            }
        )
        parsed = parse_agent_json(f"```json\n{valid_case01}\n```")
        self.assertEqual(parsed["allocations"], [["ad_12", "scope_110", 55], ["ad_13", "scope_29", 110]])

        turn_outputs = [invalid_case01, valid_case01]
        turn_prompts: list[str] = []

        async def fake_run_async(
            self_runner: Any,
            *,
            user_id: str,
            session_id: str,
            new_message: Any,
            **kwargs: Any,
        ) -> Any:
            turn_prompts.append(new_message.parts[0].text)
            payload_text = turn_outputs.pop(0)
            yield SimpleNamespace(
                usage_metadata=SimpleNamespace(
                    prompt_token_count=500,
                    candidates_token_count=120,
                    thoughts_token_count=30,
                    cached_content_token_count=100,
                ),
                is_final_response=lambda: True,
                content=SimpleNamespace(parts=[SimpleNamespace(text=payload_text)]),
            )

        with patch("agents.main_agent.Runner.run_async", fake_run_async):
            result = asyncio.run(
                run_case_with_adk("case_01", agent=agent, max_repair_turns=1, enable_evaluator=False)
            )

        self.assertEqual(len(turn_prompts), 2)
        self.assertIn("disallowed", turn_prompts[1])
        self.assertEqual(result["unallocated_budget_usd"], 15)
        self.assertEqual(len(result["allocations_json"]), 2)
        model_calls = EvidenceLogger().get_model_calls("case_01")
        self.assertEqual(len(model_calls), 2)
        self.assertEqual(model_calls[0]["input_tokens"], 500)
        self.assertEqual(model_calls[0]["output_tokens"], 150)


if __name__ == "__main__":
    unittest.main(verbosity=2)
