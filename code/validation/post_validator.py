"""Deterministic Phase 4 post-validator and output.csv row builder."""

from __future__ import annotations

import logging
import math
import re
from typing import Any

from validation.metrics_engine import build_case_context, clean_number

logger = logging.getLogger(__name__)

_RESERVATION_PHRASE = "full-budget alternatives"
_ZERO_MISROUTE_RE = re.compile(r"zero\s+(?:live[- ]mode\s+)?misroutes", flags=re.IGNORECASE)


class ValidationError(ValueError):
    """Raised when Main Agent output violates deterministic allocation, cap, or schema rules."""

    def __init__(self, case_id: str, violations: list[str]) -> None:
        self.case_id = case_id
        self.violations = list(violations)
        super().__init__(f"[{case_id}] Validation failed: {'; '.join(self.violations)}")


def _is_reservation_case(context: dict[str, Any]) -> bool:
    return _RESERVATION_PHRASE in (context.get("question") or "").lower()


def _requires_zero_live_misroutes(context: dict[str, Any]) -> bool:
    return bool(_ZERO_MISROUTE_RE.search(context.get("question") or ""))


def _passes_cohort_gates(
    pair_info: dict[str, Any],
    context: dict[str, Any],
) -> tuple[bool, str | None]:
    metric_entry = pair_info["metric_entry"]
    primary = metric_entry["primary"]
    secondary = metric_entry["secondary"]

    if primary["status"] != "confirmed":
        return False, f"primary metric status is '{primary['status']}', expected 'confirmed'"
    if secondary["status"] != "confirmed" or secondary["meets_limit"] is not True:
        return (
            False,
            f"secondary guardrail failed/unconfirmed (status={secondary['status']}, meets_limit={secondary['meets_limit']})",
        )

    if _requires_zero_live_misroutes(context):
        audit = pair_info["sibling_audits"].get("live_mode_misrouting_rate")
        if audit is not None and (audit["status"] != "confirmed" or audit["numerator"] != 0):
            return False, f"live_mode_misrouting_rate check failed ({audit})"

    return True, None


def solve_baseline_allocations(context: dict[str, Any]) -> list[list[str | int | float]]:
    """Deterministic allocation solver used for repair fallback and validation testing."""
    budget = float(context["budget_usd"])
    if budget <= 0:
        return []

    objective = context["objective"]
    cohorts = context["cohorts_by_pair"]
    is_reservation = _is_reservation_case(context)

    if is_reservation and objective == "net_value":
        best_pair: tuple[str, str] | None = None
        best_nv = 0.0
        for (ad_id, scope_id), info in cohorts.items():
            ok, _ = _passes_cohort_gates(info, context)
            if not ok:
                continue
            scope_cap = info["scope"]["max_spend_usd"]
            if scope_cap is not None and float(scope_cap) < budget:
                continue
            lim = info["active_limit"]
            if lim is not None and float(lim["max_spend_usd"]) < budget:
                continue
            spend = float(info["metric_entry"]["spend_usd"])
            qo = info["metric_entry"]["qualifying_outcomes"]
            uval = info["unit_val"]
            if spend <= 0 or qo is None or uval is None:
                continue
            projected_outcomes = math.floor(budget * qo / spend)
            projected_nv = projected_outcomes * uval - budget
            if projected_nv > best_nv:
                best_nv = projected_nv
                best_pair = (ad_id, scope_id)
        if best_pair is None:
            return []
        return [[best_pair[0], best_pair[1], clean_number(budget)]]

    candidates: list[tuple[tuple[float, ...], str, str]] = []
    for (ad_id, scope_id), info in cohorts.items():
        ok, _ = _passes_cohort_gates(info, context)
        if not ok:
            continue
        pval = info["metric_entry"]["primary"]["value"]
        spend = float(info["metric_entry"]["spend_usd"])
        if objective == "net_value":
            if pval is None or float(pval) <= 0:
                continue
            rank_metric = -(float(pval) / spend if spend > 0 else float(pval))
            sort_key = (rank_metric, -float(pval), ad_id, scope_id)
        elif objective == "cost_per_outcome":
            sort_key = (float(pval), ad_id, scope_id)
        else:  # max_confirmed_outcomes
            sort_key = (-float(pval), spend, ad_id, scope_id)
        candidates.append((sort_key, ad_id, scope_id))

    candidates.sort(key=lambda item: item[0])

    remaining_budget = budget
    scope_used: dict[str, float] = {sid: 0.0 for sid in context["eligible_scopes"]}
    allocations: list[list[str | int | float]] = []

    for _, ad_id, scope_id in candidates:
        if remaining_budget <= 1e-9:
            break
        info = cohorts[(ad_id, scope_id)]
        scope_cap = info["scope"]["max_spend_usd"]
        rem_scope = remaining_budget if scope_cap is None else max(0.0, float(scope_cap) - scope_used[scope_id])
        lim = info["active_limit"]
        rem_ad = remaining_budget if lim is None else max(0.0, float(lim["max_spend_usd"]))
        alloc = min(remaining_budget, rem_scope, rem_ad)
        if alloc > 1e-9:
            cleaned = clean_number(alloc)
            allocations.append([ad_id, scope_id, cleaned])
            remaining_budget = round(remaining_budget - float(cleaned), 6)
            scope_used[scope_id] = round(scope_used[scope_id] + float(cleaned), 6)

    return allocations


def _normalize_creative_recommendations(
    raw_recs: Any,
    context: dict[str, Any],
    violations: list[str],
) -> list[dict[str, Any]]:
    if raw_recs is None:
        return []
    if not isinstance(raw_recs, list):
        violations.append("creative_recommendations must be a list")
        return []

    out: list[dict[str, Any]] = []
    valid_ads = context["valid_ad_ids"]
    valid_sources = context["valid_source_ids"]
    for idx, item in enumerate(raw_recs):
        if not isinstance(item, dict):
            violations.append(f"creative_recommendations[{idx}] must be an object")
            continue
        ad_var = item.get("ad_variant_id")
        if ad_var is not None and ad_var not in valid_ads:
            violations.append(
                f"creative_recommendations[{idx}] cites unknown ad_variant_id '{ad_var}' for {context['campaign_id']}"
            )
            continue
        element = str(item.get("element") or "").strip()
        proposed_change = str(item.get("proposed_change") or "").strip()
        if not element or not proposed_change:
            violations.append(
                f"creative_recommendations[{idx}] requires non-empty 'element' and 'proposed_change'"
            )
            continue
        rec: dict[str, Any] = {
            "ad_variant_id": ad_var,
            "element": element,
            "proposed_change": proposed_change,
        }
        if item.get("reference") is not None and str(item["reference"]).strip():
            rec["reference"] = str(item["reference"]).strip()
        src_id = item.get("source_id")
        if src_id is not None and str(src_id).strip():
            src_str = str(src_id).strip()
            if src_str in valid_sources:
                rec["source_id"] = src_str
        if item.get("reason") is not None and str(item["reason"]).strip():
            rec["reason"] = str(item["reason"]).strip()
        out.append(rec)
    return out


def _normalize_comparisons(
    raw_comps: Any,
    context: dict[str, Any],
    violations: list[str],
) -> list[dict[str, Any]]:
    if raw_comps is None:
        return []
    if not isinstance(raw_comps, list):
        violations.append("comparisons must be a list")
        return []

    out: list[dict[str, Any]] = []
    valid_ab = context["valid_ab_ids"]
    for idx, item in enumerate(raw_comps):
        if not isinstance(item, dict):
            violations.append(f"comparisons[{idx}] must be an object")
            continue
        status = item.get("status")
        if status not in ("analyzed", "proposed"):
            violations.append(f"comparisons[{idx}] invalid status '{status}'")
            continue
        for key in ("arms", "varied", "held_fixed"):
            val = item.get(key)
            if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
                violations.append(f"comparisons[{idx}].{key} must be a list of strings")

        comp: dict[str, Any] = {
            "status": status,
            "comparison_id": item.get("comparison_id") if status == "analyzed" else None,
            "arms": [str(x).strip() for x in (item.get("arms") or []) if str(x).strip()],
            "varied": [str(x).strip() for x in (item.get("varied") or []) if str(x).strip()],
            "held_fixed": [str(x).strip() for x in (item.get("held_fixed") or []) if str(x).strip()],
        }

        if status == "analyzed":
            comp_id = comp["comparison_id"]
            if not comp_id or comp_id not in valid_ab:
                violations.append(
                    f"comparisons[{idx}] analyzed comparison_id '{comp_id}' not found in as_of-filtered ab_tests"
                )
                continue
            finding = str(item.get("finding") or "").strip()
            if not finding:
                violations.append(f"comparisons[{idx}] analyzed test missing 'finding'")
                continue
            comp["finding"] = finding
        else:
            decision_rule = str(item.get("decision_rule") or "").strip()
            if not decision_rule:
                violations.append(f"comparisons[{idx}] proposed test missing 'decision_rule'")
                continue
            for opt_num in ("estimated_cost_usd", "available_for_test_usd"):
                if opt_num in item and item[opt_num] is not None:
                    comp[opt_num] = clean_number(float(item[opt_num]))
            for opt_bool in ("fits_budget", "fits_deadline"):
                if opt_bool in item and item[opt_bool] is not None:
                    comp[opt_bool] = bool(item[opt_bool])
            comp["decision_rule"] = decision_rule

        out.append(comp)
    return out


def _build_evidence_refs(raw_refs: Any, context: dict[str, Any]) -> tuple[list[dict[str, str]], list[str]]:
    """Filter agent evidence_refs against as_of-valid source IDs and inject missing core IDs."""
    valid_sources = context["valid_source_ids"]
    core_refs = context["core_refs"]

    accepted: dict[str, str] = {}
    rejected_ids: list[str] = []

    if isinstance(raw_refs, dict):
        for raw_id, raw_detail in raw_refs.items():
            sid = str(raw_id).strip()
            detail = " ".join(str(raw_detail or "").split())
            if sid in valid_sources and detail:
                accepted[sid] = detail
            elif sid:
                rejected_ids.append(sid)
    elif isinstance(raw_refs, list):
        for item in raw_refs:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("source_id") or "").strip()
            detail = " ".join(str(item.get("detail") or "").split())
            if sid in valid_sources and detail:
                accepted[sid] = detail
            elif sid:
                rejected_ids.append(sid)

    for core_id, default_detail in core_refs.items():
        if core_id not in accepted:
            accepted[core_id] = default_detail

    return [{"source_id": sid, "detail": detail} for sid, detail in accepted.items()], rejected_ids


def validate_and_convert_case(
    case_id: str,
    agent_output: dict[str, Any],
    *,
    auto_repair: bool = False,
) -> dict[str, Any]:
    """Validate 5-field Main Agent output against Data() rules and convert to output.csv row schema."""
    if not isinstance(agent_output, dict):
        raise ValidationError(case_id, ["agent_output must be a dict"])

    context = build_case_context(case_id)
    violations: list[str] = []
    cohorts = context["cohorts_by_pair"]
    budget = float(context["budget_usd"])

    raw_allocs = agent_output.get("allocations", [])
    if not isinstance(raw_allocs, list):
        violations.append("allocations must be a list")
        raw_allocs = []

    alloc_violations: list[str] = []
    parsed_allocs: list[tuple[str, str, float]] = []
    seen_pairs: set[tuple[str, str]] = set()
    scope_totals: dict[str, float] = {}
    total_allocated = 0.0

    for idx, entry in enumerate(raw_allocs):
        if not isinstance(entry, (list, tuple)) or len(entry) != 3:
            alloc_violations.append(f"allocations[{idx}] must be [ad_id, scope_id, allocation_usd]")
            continue
        ad_id, scope_id, raw_amt = entry[0], entry[1], entry[2]
        if not isinstance(ad_id, str) or not isinstance(scope_id, str):
            alloc_violations.append(f"allocations[{idx}] ad_id and scope_id must be strings")
            continue
        if isinstance(raw_amt, bool) or not isinstance(raw_amt, (int, float)):
            alloc_violations.append(f"allocations[{idx}] allocation_usd must be numeric")
            continue
        amount = float(raw_amt)
        if not math.isfinite(amount) or amount <= 0:
            alloc_violations.append(f"allocations[{idx}] allocation_usd must be > 0 (got {raw_amt})")
            continue

        pair = (ad_id, scope_id)
        if pair in seen_pairs:
            alloc_violations.append(f"Duplicate allocation for ({ad_id}, {scope_id})")
            continue
        seen_pairs.add(pair)

        if pair not in cohorts:
            alloc_violations.append(
                f"({ad_id}, {scope_id}) is not an eligible as_of-valid campaign cohort in decision_metrics_json"
            )
            continue

        pair_info = cohorts[pair]
        ok, gate_reason = _passes_cohort_gates(pair_info, context)
        if not ok:
            alloc_violations.append(f"({ad_id}, {scope_id}) disallowed: {gate_reason}")
            continue

        if context["objective"] == "net_value" and not _is_reservation_case(context):
            pval = pair_info["metric_entry"]["primary"]["value"]
            if pval is None or float(pval) <= 0:
                alloc_violations.append(f"({ad_id}, {scope_id}) has non-positive net_value ({pval})")
                continue

        active_lim = pair_info["active_limit"]
        if active_lim is not None:
            lim_cap = float(active_lim["max_spend_usd"])
            if amount > lim_cap + 1e-9:
                alloc_violations.append(
                    f"({ad_id}, {scope_id}) amount ${amount} exceeds active ad_limit {active_lim['limit_id']} (${lim_cap})"
                )

        scope_totals[scope_id] = round(scope_totals.get(scope_id, 0.0) + amount, 6)
        total_allocated = round(total_allocated + amount, 6)
        parsed_allocs.append((ad_id, scope_id, amount))

    for sid, stotal in scope_totals.items():
        scope_cap = context["eligible_scopes"][sid]["max_spend_usd"]
        if scope_cap is not None and stotal > float(scope_cap) + 1e-9:
            alloc_violations.append(
                f"Scope {sid} total allocation ${stotal} exceeds max_spend_usd ${scope_cap}"
            )

    if total_allocated > budget + 1e-9:
        alloc_violations.append(f"Total allocation ${total_allocated} exceeds budget_usd ${budget}")

    if _is_reservation_case(context):
        if len(parsed_allocs) > 1:
            alloc_violations.append("Full-budget reservation question allows at most 1 allocation")
        elif len(parsed_allocs) == 1:
            ad_id, scope_id, amount = parsed_allocs[0]
            info = cohorts.get((ad_id, scope_id))
            if info is not None and context["objective"] == "net_value":
                spend = float(info["metric_entry"]["spend_usd"])
                qo = info["metric_entry"]["qualifying_outcomes"]
                uval = info["unit_val"]
                if spend > 0 and qo is not None and uval is not None:
                    proj_nv = math.floor(amount * qo / spend) * uval - amount
                    if proj_nv <= 0:
                        alloc_violations.append(
                            f"Reservation ({ad_id}, {scope_id}) has non-positive projected net value ({round(proj_nv, 2)})"
                        )

    if alloc_violations:
        if auto_repair:
            logger.warning("[%s] Auto-repairing invalid allocations: %s", case_id, "; ".join(alloc_violations))
            repaired = solve_baseline_allocations(context)
            parsed_allocs = [(a, s, float(amt)) for a, s, amt in repaired]
            total_allocated = round(sum(amt for _, _, amt in parsed_allocs), 6)
        else:
            violations.extend(alloc_violations)

    creative_recs_json = _normalize_creative_recommendations(
        agent_output.get("creative_recommendations", []),
        context,
        violations,
    )
    comparisons_json = _normalize_comparisons(
        agent_output.get("comparisons", []),
        context,
        violations,
    )

    rationale_raw = str(agent_output.get("rationale") or "")
    rationale = " ".join(rationale_raw.split())
    if not rationale:
        violations.append("rationale must be non-empty")

    if violations:
        for v in violations:
            logger.warning("[%s] Validation violation: %s", case_id, v)
        raise ValidationError(case_id, violations)

    allocations_json = [
        {
            "ad_variant_id": ad_id,
            "scope": {"scope_id": scope_id},
            "allocation_usd": clean_number(amount),
        }
        for ad_id, scope_id, amount in parsed_allocs
    ]
    unallocated_budget_usd = clean_number(budget - total_allocated)

    evidence_refs_json, rejected_refs = _build_evidence_refs(agent_output.get("evidence_refs", {}), context)
    if rejected_refs:
        logger.warning("[%s] Rejected invalid/post-cutoff evidence_refs source_ids: %s", case_id, rejected_refs)

    return {
        "case_id": case_id,
        "allocations_json": allocations_json,
        "unallocated_budget_usd": unallocated_budget_usd,
        "decision_metrics_json": context["decision_metrics"],
        "creative_recommendations_json": creative_recs_json,
        "comparisons_json": comparisons_json,
        "evidence_refs_json": evidence_refs_json,
        "rationale": rationale,
    }
