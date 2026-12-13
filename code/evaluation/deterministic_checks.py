"""Step 1 Deterministic Evidence, Citation, Retrieval, and Hard-Rule Evaluator (Zero AI)."""

from __future__ import annotations

import math
from pathlib import Path
import re
import sys
from typing import Any

CODE_DIR = Path(__file__).resolve().parents[1]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from data import Data
from tools import EvidenceLogger
from validation.metrics_engine import build_case_context, clean_number
from validation.post_validator import (
    _is_reservation_case,
    _passes_cohort_gates,
)

# Exact prefix matching order required by Step 1 (`ad-limit_` MUST precede `ad_`).
ORDERED_EVIDENCE_PREFIXES: tuple[tuple[str, str], ...] = (
    ("case_", "cases"),
    ("campaign_", "campaigns"),
    ("scope_", "scopes"),
    ("delivery_", "deliveries"),
    ("ad-limit_", "ad_limits"),
    ("ad_", "ads"),
    ("ab-test_", "ab_tests"),
    ("outcome-report_", "outcome_reports"),
    ("secondary-report_", "secondary_reports"),
    ("video-segment_", "video_segment_metrics"),
    ("media/", "media_paths"),
)

_VIDEO_TRIGGER_RE = re.compile(
    r"\b(?:video|opening\s+shot|opening\s+scene|timestamp|playback|clip|cut|segment\s+clicks)\b",
    flags=re.IGNORECASE,
)


def parse_evidence_prefix(source_id: str) -> tuple[str | None, str | None]:
    """Return (prefix, bucket) matching source_id in strict ORDERED_EVIDENCE_PREFIXES order."""
    if not isinstance(source_id, str) or not source_id:
        return None, None
    for prefix, bucket in ORDERED_EVIDENCE_PREFIXES:
        if source_id.startswith(prefix):
            return prefix, bucket
    return None, None


def _ground_truth_sets_for_case(case_id: str, context: dict[str, Any]) -> dict[str, set[str]]:
    """Build as_of-valid ground-truth ID sets bucketed identically to ORDERED_EVIDENCE_PREFIXES."""
    data = Data()
    campaign_id = context["campaign_id"]
    as_of = context["as_of"]

    all_scopes = data.query_db("SELECT scope_id FROM case_scopes WHERE case_id = ?", (case_id,))
    scope_ids = [r["scope_id"] for r in all_scopes]
    valid_scopes = set(scope_ids)

    campaign_ads = data.query_db(
        "SELECT ad_id, media_path FROM ads WHERE campaign_id = ?",
        (campaign_id,),
    )
    valid_ads = {r["ad_id"] for r in campaign_ads}
    valid_media: set[str] = set()
    for row in campaign_ads:
        for line in (row["media_path"] or "").splitlines():
            cleaned = line.strip()
            if cleaned:
                valid_media.add(cleaned)

    valid_deliveries: set[str] = set()
    valid_limits: set[str] = set()
    valid_outcomes: set[str] = set()
    valid_secondary: set[str] = set()
    valid_ab: set[str] = set()
    valid_segments: set[str] = set()

    if scope_ids:
        s_marks = ",".join("?" for _ in scope_ids)
        for row in data.query_db(
            f"SELECT limit_id FROM ad_limits WHERE scope_id IN ({s_marks}) AND reported_on <= ?",
            (*scope_ids, as_of),
        ):
            valid_limits.add(row["limit_id"])

        deliv_rows = data.query_db(
            f"""
            SELECT d.delivery_id
            FROM delivery_report d
            JOIN ads a ON d.ad_id = a.ad_id
            WHERE d.scope_id IN ({s_marks})
              AND a.ad_source = 'campaign'
              AND d.delivery_date <= ?
            """,
            (*scope_ids, as_of),
        )
        deliv_ids = [r["delivery_id"] for r in deliv_rows]
        valid_deliveries.update(deliv_ids)

        if deliv_ids:
            d_marks = ",".join("?" for _ in deliv_ids)
            for row in data.query_db(
                f"SELECT report_id FROM outcome_reports WHERE delivery_id IN ({d_marks}) AND reported_on <= ?",
                (*deliv_ids, as_of),
            ):
                valid_outcomes.add(row["report_id"])
            for row in data.query_db(
                f"SELECT report_id FROM secondary_reports WHERE delivery_id IN ({d_marks}) AND reported_on <= ?",
                (*deliv_ids, as_of),
            ):
                valid_secondary.add(row["report_id"])
            for row in data.query_db(
                f"SELECT comparison_id FROM ab_tests WHERE delivery_id IN ({d_marks}) AND reported_on <= ?",
                (*deliv_ids, as_of),
            ):
                valid_ab.add(row["comparison_id"])
            for row in data.query_db(
                f"SELECT segment_report_id FROM video_segment_metrics WHERE delivery_id IN ({d_marks}) AND reported_on <= ?",
                (*deliv_ids, as_of),
            ):
                valid_segments.add(row["segment_report_id"])

    peer_delivs = data.query_db(
        """
        SELECT d.delivery_id, d.scope_id
        FROM delivery_report d
        JOIN ads a ON d.ad_id = a.ad_id
        WHERE a.campaign_id = ? AND a.ad_source = 'peer' AND d.delivery_date <= ?
        """,
        (campaign_id, as_of),
    )
    peer_dids = [r["delivery_id"] for r in peer_delivs]
    valid_deliveries.update(peer_dids)
    for row in peer_delivs:
        valid_scopes.add(row["scope_id"])
    if peer_dids:
        p_marks = ",".join("?" for _ in peer_dids)
        for row in data.query_db(
            f"SELECT report_id FROM outcome_reports WHERE delivery_id IN ({p_marks}) AND reported_on <= ?",
            (*peer_dids, as_of),
        ):
            valid_outcomes.add(row["report_id"])
        for row in data.query_db(
            f"SELECT report_id FROM secondary_reports WHERE delivery_id IN ({p_marks}) AND reported_on <= ?",
            (*peer_dids, as_of),
        ):
            valid_secondary.add(row["report_id"])

    return {
        "cases": {case_id},
        "campaigns": {campaign_id},
        "scopes": valid_scopes,
        "deliveries": valid_deliveries,
        "ad_limits": valid_limits,
        "ads": valid_ads,
        "ab_tests": valid_ab,
        "outcome_reports": valid_outcomes,
        "secondary_reports": valid_secondary,
        "video_segment_metrics": valid_segments,
        "media_paths": valid_media,
    }


def run_deterministic_checks(
    case_id: str,
    agent_output: dict[str, Any],
    *,
    logger_logs: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Run Step 1 zero-AI citation, allocation/cap, and required-retrieval checks."""
    context = build_case_context(case_id)
    logger = EvidenceLogger()
    logs = logger_logs if logger_logs is not None else logger.get_logs(case_id)
    gt_sets = _ground_truth_sets_for_case(case_id, context)

    perf_events = [
        ev
        for ev in logger.get_events("inspect_performance_metrics")
        if ev.get("error") is None and ev.get("args", {}).get("case_id") == case_id
    ]
    perf_retrieved_for_case = bool(perf_events) or any(
        bool(logs.get(b)) for b in ("scopes", "deliveries", "outcome_reports", "secondary_reports")
    )

    request_ids = [
        ev["request_id"]
        for ev in logger.get_events()
        if (ev.get("args", {}).get("case_id") == case_id or ev.get("case_id") == case_id)
    ]

    agent_mistakes: list[str] = []

    # 1. Prefix-Parse & Verify agent_output["evidence_refs"]
    raw_refs = agent_output.get("evidence_refs", {})
    foreign_id_count = 0
    valid_cited_ids: list[str] = []

    if not isinstance(raw_refs, dict):
        foreign_id_count += 1
    else:
        for raw_key in raw_refs:
            _, bucket = parse_evidence_prefix(raw_key)
            if bucket is None:
                foreign_id_count += 1
                continue
            if raw_key not in gt_sets[bucket]:
                foreign_id_count += 1
                continue
            if bucket == "cases":
                if not perf_retrieved_for_case:
                    foreign_id_count += 1
                    continue
            else:
                if raw_key not in logs.get(bucket, []):
                    foreign_id_count += 1
                    continue
            valid_cited_ids.append(raw_key)

    if foreign_id_count > 0:
        agent_mistakes.append(
            f"{foreign_id_count} mistakes have been made in citing IDs that do not belong to this case or were not retrieved from tools."
        )

    # 2. Deterministic Allocation & Cap Sanity Checks
    budget = float(context["budget_usd"])
    cohorts = context["cohorts_by_pair"]
    raw_allocs = agent_output.get("allocations", [])
    allocated_rows: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    scope_totals: dict[str, float] = {}
    total_allocated = 0.0

    bad_format = False
    duplicate_pair = False
    foreign_or_ineligible = False
    pending_or_unavail_outcome = False
    failed_or_pending_guardrail = False
    audit_failed = False
    non_positive_nv = False
    exceeds_ad_cap = False
    exceeds_scope_cap = False

    if not isinstance(raw_allocs, list):
        bad_format = True
    else:
        for entry in raw_allocs:
            if not isinstance(entry, (list, tuple)) or len(entry) != 3:
                bad_format = True
                continue
            ad_id, scope_id, raw_amt = entry[0], entry[1], entry[2]
            if not isinstance(ad_id, str) or not isinstance(scope_id, str):
                bad_format = True
                continue
            if isinstance(raw_amt, bool) or not isinstance(raw_amt, (int, float)):
                bad_format = True
                continue
            amount = float(raw_amt)
            if not math.isfinite(amount) or amount <= 0:
                bad_format = True
                continue

            pair = (ad_id, scope_id)
            if pair in seen_pairs:
                duplicate_pair = True
                continue
            seen_pairs.add(pair)

            allocated_rows.append({"ad_id": ad_id, "scope_id": scope_id, "allocation_usd": clean_number(amount)})
            total_allocated = round(total_allocated + amount, 6)

            if pair not in cohorts:
                foreign_or_ineligible = True
                continue

            pair_info = cohorts[pair]
            metric_entry = pair_info["metric_entry"]
            if metric_entry["primary"]["status"] != "confirmed":
                pending_or_unavail_outcome = True
            if (
                metric_entry["secondary"]["status"] != "confirmed"
                or metric_entry["secondary"]["meets_limit"] is not True
            ):
                failed_or_pending_guardrail = True

            ok, reason = _passes_cohort_gates(pair_info, context)
            if not ok and reason and "live_mode_misrouting_rate" in reason:
                audit_failed = True

            if context["objective"] == "net_value" and not _is_reservation_case(context):
                pval = metric_entry["primary"]["value"]
                if pval is None or float(pval) <= 0:
                    non_positive_nv = True

            lim = pair_info["active_limit"]
            if lim is not None and amount > float(lim["max_spend_usd"]) + 1e-9:
                exceeds_ad_cap = True

            scope_totals[scope_id] = round(scope_totals.get(scope_id, 0.0) + amount, 6)

    for sid, stotal in scope_totals.items():
        sc = context["eligible_scopes"][sid]["max_spend_usd"]
        if sc is not None and stotal > float(sc) + 1e-9:
            exceeds_scope_cap = True

    if bad_format:
        agent_mistakes.append("All allocations must be [ad_id, scope_id, allocation_usd] items with positive numeric USD.")
    if duplicate_pair:
        agent_mistakes.append("Duplicate (ad_id, scope_id) entries are not permitted in allocations.")
    if total_allocated > budget + 1e-9:
        agent_mistakes.append(
            f"Total allocated USD (${clean_number(total_allocated)}) exceeds budget_usd (${clean_number(budget)})."
        )
    if foreign_or_ineligible:
        agent_mistakes.append(
            "One or more allocations target an ineligible scope, peer ad, missing placement, or post-cutoff delivery."
        )
    if pending_or_unavail_outcome:
        agent_mistakes.append("Cannot allocate budget to placements whose primary outcomes are pending or unavailable.")
    if failed_or_pending_guardrail:
        agent_mistakes.append("Cannot allocate budget to placements whose secondary metric is pending, unavailable, or fails the limit.")
    if audit_failed:
        agent_mistakes.append("Allocated placement failed the required sibling audit check.")
    if non_positive_nv:
        agent_mistakes.append("Cannot allocate budget to placements with non-positive net value.")
    if exceeds_scope_cap:
        agent_mistakes.append("Scope allocation sum exceeds eligible scope max_spend_usd.")
    if exceeds_ad_cap:
        agent_mistakes.append("Placement allocation exceeds its active ad_limits cap.")

    if _is_reservation_case(context) and len(allocated_rows) > 1:
        agent_mistakes.append("Full-budget reservation alternatives allow at most one funded placement.")

    # Missing required ab-test_* or video-segment_* retrieval
    if gt_sets["ab_tests"] and not logs.get("ab_tests"):
        agent_mistakes.append("Available A/B test comparison records were not retrieved from tools.")
    if (
        gt_sets["video_segment_metrics"]
        and _VIDEO_TRIGGER_RE.search(context["question"])
        and not logs.get("video_segment_metrics")
    ):
        agent_mistakes.append("Video segment metrics are relevant to the request but were not retrieved via include_video_segments=True.")

    eligible_scope_caps = {
        sid: ("uncapped" if sc["max_spend_usd"] is None else clean_number(sc["max_spend_usd"]))
        for sid, sc in context["eligible_scopes"].items()
    }
    active_ad_limits = {
        f"{aid}@{sid}": {
            "limit_id": info["active_limit"]["limit_id"],
            "max_spend_usd": clean_number(info["active_limit"]["max_spend_usd"]),
            "reason": info["active_limit"]["reason"],
        }
        for (aid, sid), info in cohorts.items()
        if info["active_limit"] is not None
    }

    usd_allocations = {
        "case_id": case_id,
        "budget_usd": clean_number(budget),
        "allocated_usd": clean_number(total_allocated),
        "remaining_usd": clean_number(budget - total_allocated),
        "proposed_allocations": allocated_rows,
        "eligible_scope_caps": eligible_scope_caps,
        "active_ad_limits": active_ad_limits,
        "decision_metrics": context["decision_metrics"],
    }

    return {
        "case_id": case_id,
        "context": context,
        "foreign_id_count": foreign_id_count,
        "valid_cited_ids": valid_cited_ids,
        "agent_mistakes": agent_mistakes,
        "usd_allocations": usd_allocations,
        "logger_logs": logs,
        "request_ids": request_ids,
    }
