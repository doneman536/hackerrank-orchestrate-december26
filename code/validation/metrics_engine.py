"""Deterministic SQLite metrics & source-ID engine for Phase 4 validation and output.csv building."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import re
import sys
from typing import Any

import pandas as pd

CODE_DIR = Path(__file__).resolve().parents[1]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from data import Data

_AD_LIMIT_CONTRIB_RE = re.compile(
    r"[Cc]ontribution\s+(?:is|of)\s+\$(\d+(?:\.\d+)?)\s+per\s+qualifying",
)
_EFFECTIVE_CLAUSE_RE = re.compile(
    r"effective\s+on\s+(\d{4}-\d{2}-\d{2})((?:[^.?!]|\.(?=\d))*)(?:[.?!]|$)",
    flags=re.IGNORECASE,
)
_QUESTION_AD_CONTRIB_RE = re.compile(
    r"\$(\d+(?:\.\d+)?)\s*(?:per\s+qualifying\s+(?:unit|order)\s*)?for\s+(ad_\d+)",
    flags=re.IGNORECASE,
)


def clean_number(value: float | int) -> int | float:
    """Return int when whole number, otherwise float rounded to 2 decimal places."""
    fval = float(value)
    if abs(fval - round(fval)) < 1e-9:
        return int(round(fval))
    return round(fval, 2)


def _to_python(value: Any) -> Any:
    if value is None or pd.isna(value):
        return None
    if hasattr(value, "item"):
        return value.item()
    return value


def _extract_question_contribs(question: str, as_of: str) -> dict[str, float]:
    """Parse effective-dated signed per-ad contribution amounts from question text (effective_on <= as_of)."""
    out: dict[str, float] = {}
    for match in _EFFECTIVE_CLAUSE_RE.finditer(question or ""):
        eff_date, clause = match.group(1), match.group(2)
        if eff_date > as_of:
            continue
        for val_str, ad_id in _QUESTION_AD_CONTRIB_RE.findall(clause):
            out[ad_id] = float(val_str)
    if out:
        return out
    # Fallback only if question has un-dated explicit per-ad signed contribution phrasing.
    if not _EFFECTIVE_CLAUSE_RE.search(question or ""):
        for val_str, ad_id in _QUESTION_AD_CONTRIB_RE.findall(question or ""):
            out[ad_id] = float(val_str)
    return out


def _resolve_ad_contrib(
    *,
    outcome_value_usd: float | None,
    incentive_cost_usd: float,
    active_limit_row: dict[str, Any] | None,
    question_contribs: dict[str, float],
    ad_id: str,
) -> float | None:
    """Resolve signed net unit value (after subtracting incentive_cost_usd) for net_value objective."""
    if outcome_value_usd is not None:
        return float(outcome_value_usd) - incentive_cost_usd
    if active_limit_row is not None:
        m = _AD_LIMIT_CONTRIB_RE.search(active_limit_row.get("reason") or "")
        if m:
            return float(m.group(1)) - incentive_cost_usd
    if ad_id in question_contribs:
        return question_contribs[ad_id] - incentive_cost_usd
    return None


def build_case_context(case_id: str) -> dict[str, Any]:
    """Deterministically re-query Data() for case_id (cutoff-safe, eligible scopes, active caps, and metrics)."""
    data = Data()
    req_df = data.get_requests()
    matched = req_df[req_df["case_id"] == case_id]
    if matched.empty:
        raise KeyError(f"Unknown case_id '{case_id}'")

    req_row = {k: _to_python(v) for k, v in matched.iloc[0].to_dict().items()}
    campaign_id = str(req_row["campaign_id"])
    as_of = str(req_row["as_of"])
    decision_deadline = str(req_row["decision_deadline"])
    budget_usd = float(req_row["budget_usd"])
    objective = str(req_row["objective"])
    success_event = str(req_row["success_event"])
    outcome_value_usd = None if req_row["outcome_value_usd"] is None else float(req_row["outcome_value_usd"])
    incentive_cost_usd = 0.0 if req_row["incentive_cost_usd"] is None else float(req_row["incentive_cost_usd"])
    secondary_metric = str(req_row["secondary_metric"])
    secondary_operator = str(req_row["secondary_operator"])
    secondary_limit_pct = float(req_row["secondary_limit_pct"])
    question = str(req_row.get("question") or "")

    question_contribs = _extract_question_contribs(question, as_of)

    all_scopes = data.query_db(
        "SELECT * FROM case_scopes WHERE case_id = ? ORDER BY scope_id",
        (case_id,),
    )
    all_scope_ids = [s["scope_id"] for s in all_scopes]
    eligible_scopes = {s["scope_id"]: s for s in all_scopes if s["eligible"] == 1}
    eligible_scope_ids = list(eligible_scopes.keys())

    # Valid campaign & peer ads for campaign_id (for creative_recommendations & evidence validation)
    campaign_ads = data.query_db(
        "SELECT ad_id, ad_source FROM ads WHERE campaign_id = ?",
        (campaign_id,),
    )
    valid_ad_ids = {row["ad_id"] for row in campaign_ads}

    valid_source_ids: set[str] = {case_id, campaign_id}
    valid_source_ids.update(all_scope_ids)
    valid_source_ids.update(valid_ad_ids)

    # Include peer deliveries & reports <= as_of in valid_source_ids so peer citations pass validation
    peer_deliveries = data.query_db(
        """
        SELECT d.delivery_id, d.scope_id
        FROM delivery_report d
        JOIN ads a ON d.ad_id = a.ad_id
        WHERE a.campaign_id = ? AND a.ad_source = 'peer' AND d.delivery_date <= ?
        """,
        (campaign_id, as_of),
    )
    peer_delivery_ids = [r["delivery_id"] for r in peer_deliveries]
    valid_source_ids.update(peer_delivery_ids)
    for r in peer_deliveries:
        valid_source_ids.add(r["scope_id"])
    if peer_delivery_ids:
        p_marks = ",".join("?" for _ in peer_delivery_ids)
        for tbl in ("outcome_reports", "secondary_reports"):
            for row in data.query_db(
                f"SELECT report_id FROM {tbl} WHERE delivery_id IN ({p_marks}) AND reported_on <= ?",
                (*peer_delivery_ids, as_of),
            ):
                valid_source_ids.add(row["report_id"])

    # Active and reported ad_limits across all case scopes
    active_limit_by_pair: dict[tuple[str, str], dict[str, Any]] = {}
    if all_scope_ids:
        s_marks = ",".join("?" for _ in all_scope_ids)
        all_limit_rows = data.query_db(
            f"""
            SELECT *
            FROM ad_limits
            WHERE scope_id IN ({s_marks})
              AND reported_on <= ?
            ORDER BY effective_on DESC, reported_on DESC, limit_id DESC
            """,
            (*all_scope_ids, as_of),
        )
        for lim in all_limit_rows:
            valid_source_ids.add(lim["limit_id"])
            if lim["scope_id"] in eligible_scopes and lim["effective_on"] <= as_of:
                key = (lim["scope_id"], lim["ad_id"])
                if key not in active_limit_by_pair:
                    active_limit_by_pair[key] = lim

    # Campaign deliveries across ALL case scopes (for valid_source_ids) and eligible scopes (for decision_metrics)
    all_case_deliveries: list[dict[str, Any]] = []
    if all_scope_ids:
        s_marks = ",".join("?" for _ in all_scope_ids)
        all_case_deliveries = data.query_db(
            f"""
            SELECT d.*, a.ad_source
            FROM delivery_report d
            JOIN ads a ON d.ad_id = a.ad_id
            WHERE d.scope_id IN ({s_marks})
              AND a.ad_source = 'campaign'
              AND d.delivery_date <= ?
            ORDER BY d.delivery_date, d.delivery_id
            """,
            (*all_scope_ids, as_of),
        )

    all_case_deliv_ids = [d["delivery_id"] for d in all_case_deliveries]
    valid_source_ids.update(all_case_deliv_ids)

    ab_test_rows: list[dict[str, Any]] = []
    outcomes_by_deliv_event: dict[tuple[str, str], dict[str, Any]] = {}
    secondary_by_deliv_metric: dict[tuple[str, str], dict[str, Any]] = {}

    if all_case_deliv_ids:
        d_marks = ",".join("?" for _ in all_case_deliv_ids)
        for row in data.query_db(
            f"""
            SELECT * FROM outcome_reports
            WHERE delivery_id IN ({d_marks}) AND reported_on <= ?
            ORDER BY reported_on DESC, report_id DESC
            """,
            (*all_case_deliv_ids, as_of),
        ):
            valid_source_ids.add(row["report_id"])
            key = (row["delivery_id"], row["event"])
            if key not in outcomes_by_deliv_event:
                outcomes_by_deliv_event[key] = row

        for row in data.query_db(
            f"""
            SELECT * FROM secondary_reports
            WHERE delivery_id IN ({d_marks}) AND reported_on <= ?
            ORDER BY reported_on DESC, report_id DESC
            """,
            (*all_case_deliv_ids, as_of),
        ):
            valid_source_ids.add(row["report_id"])
            key = (row["delivery_id"], row["metric"])
            if key not in secondary_by_deliv_metric:
                secondary_by_deliv_metric[key] = row

        ab_test_rows = data.query_db(
            f"""
            SELECT * FROM ab_tests
            WHERE delivery_id IN ({d_marks}) AND reported_on <= ?
            ORDER BY comparison_id, arm_id
            """,
            (*all_case_deliv_ids, as_of),
        )
        for row in ab_test_rows:
            valid_source_ids.add(row["comparison_id"])

        for row in data.query_db(
            f"""
            SELECT segment_report_id FROM video_segment_metrics
            WHERE delivery_id IN ({d_marks}) AND reported_on <= ?
            """,
            (*all_case_deliv_ids, as_of),
        ):
            valid_source_ids.add(row["segment_report_id"])

    valid_ab_ids = {r["comparison_id"] for r in ab_test_rows}

    # Group eligible campaign deliveries by (ad_id, scope_id)
    cohort_deliveries: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for deliv in all_case_deliveries:
        if deliv["scope_id"] in eligible_scopes:
            cohort_deliveries.setdefault((deliv["ad_id"], deliv["scope_id"]), []).append(deliv)

    decision_metrics: list[dict[str, Any]] = []
    cohorts_by_pair: dict[tuple[str, str], dict[str, Any]] = {}
    core_refs: dict[str, str] = {}

    core_refs[case_id] = (
        f"budget_usd={clean_number(budget_usd)}, objective={objective}, "
        f"guardrail={secondary_metric} {secondary_operator} {clean_number(secondary_limit_pct)}%, as_of={as_of}"
    )
    for sid, scope in eligible_scopes.items():
        cap = scope["max_spend_usd"]
        cap_txt = f"max_spend_usd=${clean_number(cap)}" if cap is not None else "uncapped eligible scope"
        core_refs[sid] = f"{scope['region']} ({scope['audience']}): {cap_txt}"

    for lim in active_limit_by_pair.values():
        core_refs[lim["limit_id"]] = (
            f"Active limit on ({lim['ad_id']}, {lim['scope_id']}): max_spend_usd=${clean_number(lim['max_spend_usd'])} "
            f"(effective {lim['effective_on']})"
        )

    for ab in ab_test_rows:
        cid_ab = ab["comparison_id"]
        if cid_ab not in core_refs:
            core_refs[cid_ab] = f"A/B comparison {cid_ab} ({ab['changed_element']}; held fixed: {ab['held_fixed']})"

    for (ad_id, scope_id), gdelivs in cohort_deliveries.items():
        spend_usd = round(sum(float(d["spend_usd"]) for d in gdelivs), 2)
        dids = [d["delivery_id"] for d in gdelivs]

        # Qualifying outcomes across deliveries
        out_rows = [outcomes_by_deliv_event.get((did, success_event)) for did in dids]
        for o in out_rows:
            if o is not None:
                st = (
                    "pending"
                    if o["count"] is None or (o["settles_on"] is not None and o["settles_on"] > as_of)
                    else str(o["count"])
                )
                core_refs[o["report_id"]] = f"({ad_id}, {scope_id}) {success_event}={st}"

        if any(
            o is None or o["count"] is None or (o["settles_on"] is not None and o["settles_on"] > as_of)
            for o in out_rows
        ):
            qualifying_outcomes: int | None = None
        else:
            qualifying_outcomes = sum(int(o["count"]) for o in out_rows if o is not None)

        active_lim = active_limit_by_pair.get((scope_id, ad_id))
        unit_val = _resolve_ad_contrib(
            outcome_value_usd=outcome_value_usd,
            incentive_cost_usd=incentive_cost_usd,
            active_limit_row=active_lim,
            question_contribs=question_contribs,
            ad_id=ad_id,
        )

        # Primary metric
        if objective == "cost_per_outcome":
            unit = "USD"
            if qualifying_outcomes is None:
                pval, pstatus = None, "pending"
            elif qualifying_outcomes == 0:
                pval, pstatus = None, "unavailable"
            else:
                pval, pstatus = round(spend_usd / qualifying_outcomes, 2), "confirmed"
        elif objective == "max_confirmed_outcomes":
            unit = "count"
            if qualifying_outcomes is None:
                pval, pstatus = None, "pending"
            else:
                pval, pstatus = qualifying_outcomes, "confirmed"
        elif objective == "net_value":
            unit = "USD"
            if qualifying_outcomes is None:
                pval, pstatus = None, "pending"
            elif unit_val is None:
                pval, pstatus = None, "unavailable"
            else:
                pval, pstatus = round(qualifying_outcomes * unit_val - spend_usd, 2), "confirmed"
        else:
            raise ValueError(f"Unsupported objective '{objective}' for {case_id}")

        # Secondary guardrail metric
        sec_rows = [secondary_by_deliv_metric.get((did, secondary_metric)) for did in dids]
        for s in sec_rows:
            if s is not None:
                val_txt = (
                    "pending"
                    if s["numerator"] is None or (s["settles_on"] is not None and s["settles_on"] > as_of)
                    else f"{s['numerator']}/{s['denominator']}"
                )
                core_refs[s["report_id"]] = f"({ad_id}, {scope_id}) {secondary_metric}={val_txt}"

        if any(
            s is None or s["numerator"] is None or (s["settles_on"] is not None and s["settles_on"] > as_of)
            for s in sec_rows
        ):
            sval, sstatus, smeets = None, "pending", None
        else:
            num = sum(int(s["numerator"]) for s in sec_rows if s is not None)
            den = sum(int(s["denominator"]) for s in sec_rows if s is not None)
            if den in (None, 0):
                sval, sstatus, smeets = None, "unavailable", None
            else:
                rate_exact = (Decimal(num) * Decimal(100)) / Decimal(den)
                sval = round(num / den * 100.0, 2)
                limit_dec = Decimal(str(secondary_limit_pct))
                smeets = (rate_exact <= limit_dec) if secondary_operator == "<=" else (rate_exact >= limit_dec)
                sstatus = "confirmed"

        # Sibling audit metrics on this cohort's deliveries
        sibling_audits: dict[str, dict[str, Any]] = {}
        sibling_metric_names = {
            m
            for (did, m) in secondary_by_deliv_metric
            if did in dids and m != secondary_metric
        }
        for sib_name in sorted(sibling_metric_names):
            sib_rows = [secondary_by_deliv_metric.get((did, sib_name)) for did in dids]
            for s in sib_rows:
                if s is not None:
                    val_txt = (
                        "pending"
                        if s["numerator"] is None or (s["settles_on"] is not None and s["settles_on"] > as_of)
                        else f"{s['numerator']}/{s['denominator']}"
                    )
                    core_refs[s["report_id"]] = f"({ad_id}, {scope_id}) {sib_name}={val_txt}"
            if any(
                s is None or s["numerator"] is None or (s["settles_on"] is not None and s["settles_on"] > as_of)
                for s in sib_rows
            ):
                sibling_audits[sib_name] = {"status": "pending", "numerator": None, "denominator": None}
            else:
                snum = sum(int(s["numerator"]) for s in sib_rows if s is not None)
                sden = sum(int(s["denominator"]) for s in sib_rows if s is not None)
                sibling_audits[sib_name] = {
                    "status": "unavailable" if sden in (None, 0) else "confirmed",
                    "numerator": snum,
                    "denominator": sden,
                }

        metric_entry = {
            "ad_variant_id": ad_id,
            "scope": {"scope_id": scope_id},
            "spend_usd": spend_usd,
            "qualifying_outcomes": qualifying_outcomes,
            "primary": {
                "name": objective,
                "unit": unit,
                "value": pval,
                "status": pstatus,
            },
            "secondary": {
                "name": secondary_metric,
                "unit": "percent",
                "value": sval,
                "status": sstatus,
                "limit": clean_number(secondary_limit_pct),
                "operator": secondary_operator,
                "meets_limit": smeets,
            },
        }
        decision_metrics.append(metric_entry)
        cohorts_by_pair[(ad_id, scope_id)] = {
            "metric_entry": metric_entry,
            "scope": eligible_scopes[scope_id],
            "active_limit": active_lim,
            "unit_val": unit_val,
            "sibling_audits": sibling_audits,
        }

    return {
        "case_id": case_id,
        "campaign_id": campaign_id,
        "as_of": as_of,
        "decision_deadline": decision_deadline,
        "budget_usd": budget_usd,
        "objective": objective,
        "question": question,
        "eligible_scopes": eligible_scopes,
        "valid_ad_ids": valid_ad_ids,
        "valid_ab_ids": valid_ab_ids,
        "valid_source_ids": valid_source_ids,
        "core_refs": core_refs,
        "decision_metrics": decision_metrics,
        "cohorts_by_pair": cohorts_by_pair,
    }
