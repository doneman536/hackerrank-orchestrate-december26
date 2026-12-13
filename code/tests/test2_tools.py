"""Comprehensive tests for Tool 1 (campaign_brief_tool), Tool 2 (inspect_performance_metrics), and EvidenceLogger."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
import sys

CODE_DIR = Path(__file__).resolve().parents[1]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from data import Data, SAMPLE_REQUESTS_PATH
from tools import EvidenceLogger, campaign_brief_tool, inspect_performance_metrics


def test_adk_signatures_and_singletons() -> None:
    logger1 = EvidenceLogger()
    logger2 = EvidenceLogger()
    assert logger1 is logger2, "EvidenceLogger must be a singleton"

    sig1 = inspect.signature(campaign_brief_tool)
    assert list(sig1.parameters) == ["campaign_id", "case_id"]
    assert sig1.parameters["campaign_id"].annotation is str
    assert sig1.parameters["case_id"].default is None

    sig2 = inspect.signature(inspect_performance_metrics)
    assert list(sig2.parameters) == [
        "case_id",
        "include_video_segments",
        "include_funnel",
        "include_ineligible",
        "include_peer",
        "include_ad_copy",
    ]
    for flag in (
        "include_video_segments",
        "include_funnel",
        "include_ineligible",
        "include_peer",
        "include_ad_copy",
    ):
        assert sig2.parameters[flag].default is False


def test_campaign_brief_tool() -> None:
    EvidenceLogger.reset()
    logger = EvidenceLogger()

    # Pass case_id directly without set_active_case: logs under case_19 on success only
    ok = campaign_brief_tool("campaign_18", case_id="case_19")
    assert "error" not in ok
    assert ok["campaign_id"] == "campaign_18"
    assert ok["name"] == "Amazon"
    assert "title" in ok
    assert "What the campaign is about" in ok
    assert set(ok["Success criteria"]) == {"Primary metric", "Qualifying outcome"}
    assert set(ok["Budget"]) == {"Total budget", "Testing allowance", "Decision deadline"}

    # Failed call with case_id must NOT log campaign_99 into case_19["campaigns"]
    bad = campaign_brief_tool("campaign_99", case_id="case_19")
    assert "error" in bad
    assert bad["valid_range"] == "campaign_01..campaign_30"

    # Case where agent only inspected metrics without calling campaign_brief_tool -> campaigns remains []
    Data.reset()
    Data()
    inspect_performance_metrics("case_50")
    assert logger.get_logs("case_50")["campaigns"] == []

    events = logger.get_events("campaign_brief_tool")
    assert len(events) == 2
    assert events[0]["args"] == {"campaign_id": "campaign_18", "case_id": "case_19"}
    assert events[0]["returned_source_ids"] == ["campaign_18"]
    assert events[0]["error"] is None
    assert events[1]["args"] == {"campaign_id": "campaign_99", "case_id": "case_19"}
    assert events[1]["returned_source_ids"] == []
    assert events[1]["error"] is not None
    assert logger.get_logs("case_19")["campaigns"] == ["campaign_18"]


def test_inspect_performance_metrics_edge_cases() -> None:
    EvidenceLogger.reset()
    Data.reset()
    Data(SAMPLE_REQUESTS_PATH)
    logger = EvidenceLogger()

    # Unknown case_id returns structured error and logs zero IDs
    err = inspect_performance_metrics("case_does_not_exist")
    assert "error" in err
    assert logger.get_events()[-1]["returned_source_ids"] == []
    assert "case_does_not_exist" not in logger.get_logs()

    # case_19 (Amazon, sample set): eligible vs ineligible, future secondary_report_339 excluded
    res19 = inspect_performance_metrics("case_19")
    assert res19["case_id"] == "case_19"
    assert res19["as_of"] == "2026-07-07"
    assert res19["decision_deadline"] == "2026-07-10"
    assert "ineligible_scopes_summary" in res19
    assert "peer_benchmarks" not in res19
    assert all("eligible" not in s for s in res19["scopes"].values())
    assert "secondary-report_339" not in json.dumps(res19)

    res19_inelig = inspect_performance_metrics("case_19", include_ineligible=True, include_ad_copy=True)
    assert "ineligible_scopes_summary" not in res19_inelig
    assert any(s["eligible"] == 0 for s in res19_inelig["scopes"].values())
    assert all("eligible" in s for s in res19_inelig["scopes"].values())
    first_deliv = next(iter(next(iter(res19_inelig["scopes"].values()))["deliveries"].values()))
    assert set(first_deliv["ad"]) == {"copy", "cta", "media_paths"}

    # Switch back to full 500-case dataset for scored edge cases
    Data.reset()
    Data()

    # case_50: active vs future-effective ad_limits (reported_on <= as_of)
    res50 = inspect_performance_metrics("case_50")
    all_limits_50 = [
        lim
        for s in res50["scopes"].values()
        for d in s["deliveries"].values()
        for lim in d.get("limits", [])
    ]
    assert all(lim["reported_on"] <= "2026-01-27" for lim in all_limits_50)
    assert all(lim["is_active_on_as_of"] is True for lim in all_limits_50)

    # case_62: includes future-effective limit with is_active_on_as_of=False
    res62 = inspect_performance_metrics("case_62")
    all_limits_62 = [
        lim
        for s in res62["scopes"].values()
        for d in s["deliveries"].values()
        for lim in d.get("limits", [])
    ]
    assert any(lim["is_active_on_as_of"] is False for lim in all_limits_62)
    assert any(lim["is_active_on_as_of"] is True for lim in all_limits_62)

    # case_164: multiple outcome snapshots -> latest reported_on <= as_of kept
    res164 = inspect_performance_metrics("case_164")
    out_reports_164 = [
        (rid, o)
        for s in res164["scopes"].values()
        for d in s["deliveries"].values()
        for rid, o in d["outcomes"].items()
    ]
    assert len(out_reports_164) >= 1

    # case_236: video_segments only when include_video_segments=True
    res236_no_vsm = inspect_performance_metrics("case_236")
    assert all(
        "video_segments" not in d
        for s in res236_no_vsm["scopes"].values()
        for d in s["deliveries"].values()
    )
    res236_vsm = inspect_performance_metrics("case_236", include_video_segments=True)
    vsm_lists = [
        d["video_segments"]
        for s in res236_vsm["scopes"].values()
        for d in s["deliveries"].values()
        if "video_segments" in d
    ]
    assert len(vsm_lists) == 1
    assert vsm_lists[0][0]["timestamp_range"] == "00:00–00:03"
    assert vsm_lists[0][2]["timestamp_range"] == "00:04–00:07.8"
    assert isinstance(vsm_lists[0][2]["cta_clicks_per_100_starts"], float)

    # case_190: peer_benchmarks isolated from scopes and case_id IS NULL handled
    res190 = inspect_performance_metrics("case_190", include_peer=True, include_funnel=True)
    assert "peer_benchmarks" in res190
    assert len(res190["peer_benchmarks"]) >= 1
    peer_brands = {p["brand"] for p in res190["peer_benchmarks"]}
    assert "Gong cha Vietnam" in peer_brands
    assert all(p["ad_id"] not in res190["scopes"] for p in res190["peer_benchmarks"])
    for field in ("delivery_date", "impressions", "clicks", "interactions"):
        assert field in res190["peer_benchmarks"][0]

    # case_382 & case_429: dual secondary metrics (primary guardrail + separate audit metric) preserved
    res382 = inspect_performance_metrics("case_382")
    d1113_sec = res382["scopes"]["scope_525"]["deliveries"]["delivery_1113"]["secondary"]
    assert list(d1113_sec.keys()) == ["secondary-report_2522", "secondary-report_1182"]
    assert d1113_sec["secondary-report_2522"]["status"] == "success"
    assert d1113_sec["secondary-report_1182"]["metric"] == "live_mode_misrouting_rate"
    assert d1113_sec["secondary-report_1182"]["status"] == "confirmed"

    res429 = inspect_performance_metrics("case_429")
    d1148_sec = res429["scopes"]["scope_548"]["deliveries"]["delivery_1148"]["secondary"]
    assert d1148_sec["secondary-report_2524"]["status"] == "failed"
    assert d1148_sec["secondary-report_1217"]["metric"] == "live_mode_misrouting_rate"
    assert d1148_sec["secondary-report_1217"]["status"] == "confirmed"

    # case_189: latest pending snapshot per metric kept without losing sibling audit metric or leaking future snapshot
    res189 = inspect_performance_metrics("case_189")
    d947_sec = res189["scopes"]["scope_415"]["deliveries"]["delivery_947"]["secondary"]
    assert "secondary-report_2519" not in d947_sec
    assert d947_sec["secondary-report_2517"]["status"] == "pending"
    assert d947_sec["secondary-report_1016"]["metric"] == "workflow_verification_failure_rate"
    assert d947_sec["secondary-report_1016"]["status"] == "confirmed"

    # Verify logger recorded returned IDs for case_190 without leaking omitted IDs on default call
    EvidenceLogger.reset()
    logger = EvidenceLogger()
    res236_plain = inspect_performance_metrics("case_236")
    assert logger.get_logs("case_236")["video_segment_metrics"] == []
    assert logger.get_logs("case_236")["scopes"] == list(res236_plain["scopes"].keys()) + [
        s["scope_id"] for s in res236_plain["ineligible_scopes_summary"]
    ]


def test_all_500_cases_cutoff_and_json_safety() -> None:
    EvidenceLogger.reset()
    data = Data()
    logger = EvidenceLogger()
    requests_df = data.get_requests()

    for case_id in requests_df["case_id"]:
        row = requests_df[requests_df["case_id"] == case_id].iloc[0]
        brief = campaign_brief_tool(row["campaign_id"], case_id=case_id)
        assert "error" not in brief

        res = inspect_performance_metrics(
            case_id,
            include_video_segments=True,
            include_funnel=True,
            include_ineligible=True,
            include_peer=True,
            include_ad_copy=True,
        )
        assert "error" not in res
        # Ensure strict JSON serialization (no NaN, no numpy scalars)
        dumped = json.dumps(res, allow_nan=False)
        assert dumped

        as_of = str(row["as_of"])
        for scope_data in res["scopes"].values():
            for deliv in scope_data["deliveries"].values():
                assert deliv["delivery_date"] <= as_of
                for lim in deliv.get("limits", []):
                    assert lim["reported_on"] <= as_of
                for seg in deliv.get("video_segments", []):
                    assert seg["reported_on"] <= as_of

    events = logger.get_events()
    assert len(events) == 1000
    assert all(e["error"] is None for e in events)
    assert len(logger.get_logs()) == 500
    print(f"Verified 500 cases: {len(events)} logged tool calls, 0 errors.")


if __name__ == "__main__":
    test_adk_signatures_and_singletons()
    test_campaign_brief_tool()
    test_inspect_performance_metrics_edge_cases()
    test_all_500_cases_cutoff_and_json_safety()
    print("ALL TOOL TESTS PASSED!")
