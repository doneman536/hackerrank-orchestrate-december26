"""Deterministic Google ADK-compatible tools backed by Data() and EvidenceLogger()."""

from decimal import Decimal
import functools
import inspect
from pathlib import Path
import sys
from time import perf_counter
from typing import Any, Callable

import pandas as pd

CODE_DIR = Path(__file__).resolve().parents[1]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from data import Data
from tools.logger import EvidenceLogger, LOG_BUCKETS
from tools.media_processor import MediaAnalysisError, get_media_processor


def _empty_id_buckets() -> dict[str, list[str]]:
    return {bucket: [] for bucket in LOG_BUCKETS}


def _collect_ids_from_response(tool_name: str, response: dict[str, Any]) -> dict[str, list[str]]:
    """Extract only the record IDs actually returned to the caller/agent."""
    ids = _empty_id_buckets()
    if not isinstance(response, dict) or "error" in response:
        return ids

    if tool_name == "campaign_brief_tool":
        cid = response.get("campaign_id")
        if cid:
            ids["campaigns"].append(cid)
        return ids

    if tool_name == "inspect_media_tool":
        for media_path in response.get("assets", {}):
            ids["media_paths"].append(media_path)
        return ids

    for scope_id, scope_data in response.get("scopes", {}).items():
        ids["scopes"].append(scope_id)
        for delivery_id, delivery in scope_data.get("deliveries", {}).items():
            ids["deliveries"].append(delivery_id)
            if ad_id := delivery.get("ad_id"):
                ids["ads"].append(ad_id)
            for lim in delivery.get("limits", []):
                if lid := lim.get("limit_id"):
                    ids["ad_limits"].append(lid)
            for report_id in delivery.get("outcomes", {}):
                ids["outcome_reports"].append(report_id)
            for report_id in delivery.get("secondary", {}):
                ids["secondary_reports"].append(report_id)
            for comp_id in delivery.get("tests", {}):
                ids["ab_tests"].append(comp_id)
            for seg in delivery.get("video_segments", []):
                if seg_id := seg.get("segment_report_id"):
                    ids["video_segment_metrics"].append(seg_id)

    for item in response.get("ineligible_scopes_summary", []):
        if sid := item.get("scope_id"):
            ids["scopes"].append(sid)

    for peer in response.get("peer_benchmarks", []):
        if sid := peer.get("scope_id"):
            ids["scopes"].append(sid)
        if did := peer.get("delivery_id"):
            ids["deliveries"].append(did)
        if aid := peer.get("ad_id"):
            ids["ads"].append(aid)
        for report_id in peer.get("outcomes", {}):
            ids["outcome_reports"].append(report_id)
        for report_id in peer.get("secondary", {}):
            ids["secondary_reports"].append(report_id)

    return ids


def logged_tool(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Wrap a tool function to assign request/response IDs and emit one log event per call."""
    sig = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        logger = EvidenceLogger()
        request_id, response_id = logger.next_ids()
        bound = sig.bind(*args, **kwargs)
        bound.apply_defaults()
        call_args = dict(bound.arguments)
        raw_case_id = call_args.get("case_id")
        case_id = raw_case_id.strip() if isinstance(raw_case_id, str) and raw_case_id.strip() else None

        started = perf_counter()
        error: str | None = None
        response: dict[str, Any] = {}
        try:
            response = fn(*args, **kwargs)
            if isinstance(response, dict) and "error" in response:
                error = str(response["error"])
            return response
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            latency_ms = (perf_counter() - started) * 1000.0
            ids_by_table = _collect_ids_from_response(fn.__name__, response) if error is None else _empty_id_buckets()
            extra: dict[str, Any] | None = None
            if fn.__name__ == "inspect_media_tool":
                item_errors = response.get("errors", {}) if isinstance(response, dict) else {}
                if error is None and not response.get("assets") and item_errors:
                    error = "; ".join(f"{k}: {v}" for k, v in item_errors.items())
                extra = {
                    "case_id": case_id,
                    "media_paths": list(response.get("assets", {}).keys()) if isinstance(response, dict) else [],
                    "part_count": len(response.get("part_manifest", [])) if isinstance(response, dict) else 0,
                }
                if item_errors:
                    extra["item_errors"] = item_errors

            logger.record_tool_call(
                request_id=request_id,
                response_id=response_id,
                tool_name=fn.__name__,
                args=call_args,
                case_id=case_id,
                returned_ids_by_table=ids_by_table,
                latency_ms=latency_ms,
                error=error,
                extra=extra,
            )

    return wrapper


def _format_ms(ms: int) -> str:
    seconds, millis = divmod(int(ms), 1000)
    minutes, seconds = divmod(seconds, 60)
    base = f"{minutes:02d}:{seconds:02d}"
    return f"{base}.{millis:03d}".rstrip("0") if millis else base


def _split_media_paths(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [line.strip() for line in raw.splitlines() if line.strip()]


def _to_python(value: Any) -> Any:
    if pd.isna(value):
        return None
    if hasattr(value, "item"):
        return value.item()
    return value


def _classify_secondary(
    row: dict[str, Any],
    as_of: str,
    operator: str | None = None,
    limit_pct: float | int | None = None,
) -> tuple[float | None, str]:
    numerator = row["numerator"]
    denominator = row["denominator"]
    settles_on = row["settles_on"]

    if numerator is None or (settles_on is not None and settles_on > as_of):
        return None, "pending"
    if denominator in (None, 0):
        return None, "unavailable"

    rate_exact = (Decimal(numerator) * Decimal(100)) / Decimal(denominator)
    rate_pct = round(numerator / denominator * 100.0, 2)

    if operator is None or limit_pct is None:
        return rate_pct, "confirmed"

    limit_dec = Decimal(str(limit_pct))
    passed = rate_exact <= limit_dec if operator == "<=" else rate_exact >= limit_dec
    return rate_pct, ("success" if passed else "failed")


def _build_secondary_map(
    rows: list[dict[str, Any]],
    as_of: str,
    *,
    primary_metric: str | None = None,
    operator: str | None = None,
    limit_pct: float | int | None = None,
) -> dict[str, dict[str, Any]]:
    """Keep the latest reported_on <= as_of snapshot per metric and build secondary report map."""
    latest_by_metric: dict[str, dict[str, Any]] = {}
    for row in rows:
        metric = row["metric"]
        if metric not in latest_by_metric:
            latest_by_metric[metric] = row

    ordered_rows = sorted(
        latest_by_metric.values(),
        key=lambda r: (0 if primary_metric and r["metric"] == primary_metric else 1, r["metric"]),
    )

    sec_map: dict[str, dict[str, Any]] = {}
    for row in ordered_rows:
        is_primary = primary_metric is not None and row["metric"] == primary_metric
        rate_pct, sec_status = _classify_secondary(
            row,
            as_of,
            operator if is_primary else None,
            limit_pct if is_primary else None,
        )
        sec_map[row["report_id"]] = {
            "metric": row["metric"],
            "numerator": row["numerator"],
            "denominator": row["denominator"],
            "window_days": row["window_days"],
            "rate_pct": rate_pct,
            "status": sec_status,
            "settles_on": row["settles_on"],
        }
    return sec_map


def _build_outcome_map(
    rows: list[dict[str, Any]],
    as_of: str,
    *,
    include_stage: bool,
) -> dict[str, dict[str, Any]]:
    """Keep the latest reported_on <= as_of snapshot per (delivery_id, event) and build report map."""
    latest_by_event: dict[str, dict[str, Any]] = {}
    for row in rows:
        event = row["event"]
        if event not in latest_by_event:
            latest_by_event[event] = row

    outcomes: dict[str, dict[str, Any]] = {}
    for row in latest_by_event.values():
        count = row["count"]
        settles_on = row["settles_on"]
        status = "pending" if count is None or (settles_on is not None and settles_on > as_of) else "confirmed"
        entry: dict[str, Any] = {
            "event": row["event"],
            "count": count,
            "status": status,
        }
        if settles_on is not None:
            entry["settles_on"] = settles_on
        if include_stage:
            entry["stage"] = row["stage"]
        if row["measurement_definition"] is not None:
            entry["measurement_definition"] = row["measurement_definition"]
        outcomes[row["report_id"]] = entry
    return outcomes


@logged_tool
def campaign_brief_tool(campaign_id: str, case_id: str | None = None) -> dict[str, Any]:
    """Retrieve the structured campaign brief for a campaign_id (e.g., campaign_03).

    Pass case_id (e.g., case_19) so EvidenceLogger records whether the brief was requested for that case.
    """
    campaigns = Data().get_campaigns()
    if campaign_id not in campaigns:
        return {
            "error": f"Invalid campaign_id '{campaign_id}'. Expected campaign_01 through campaign_30.",
            "valid_range": "campaign_01..campaign_30",
        }
    return {"campaign_id": campaign_id, **campaigns[campaign_id]}


@logged_tool
def inspect_performance_metrics(
    case_id: str,
    include_video_segments: bool = False,
    include_funnel: bool = False,
    include_ineligible: bool = False,
    include_peer: bool = False,
    include_ad_copy: bool = False,
) -> dict[str, Any]:
    """Extract cutoff-safe scopes, deliveries, limits, outcomes, secondary guardrails, A/B tests, and optional slices for case_id."""
    data = Data()
    requests_df = data.get_requests()

    matched = requests_df[requests_df["case_id"] == case_id]
    if matched.empty:
        return {"error": f"Unknown case_id '{case_id}'."}

    req_row = {k: _to_python(v) for k, v in matched.iloc[0].to_dict().items()}
    campaign_id = str(req_row["campaign_id"])
    as_of = str(req_row["as_of"])
    decision_deadline = str(req_row["decision_deadline"])
    success_event = str(req_row["success_event"])
    secondary_metric = str(req_row["secondary_metric"])
    secondary_operator = str(req_row["secondary_operator"])
    secondary_limit_pct = req_row["secondary_limit_pct"]

    # Rule 4: Scopes for case_id
    all_scopes = data.query_db(
        "SELECT * FROM case_scopes WHERE case_id = ? ORDER BY scope_id",
        (case_id,),
    )

    scopes_out: dict[str, dict[str, Any]] = {}
    ineligible_summary: list[dict[str, Any]] = []
    included_scope_ids: list[str] = []

    for scope in all_scopes:
        sid = scope["scope_id"]
        elig = scope["eligible"]
        if not include_ineligible and elig == 0:
            ineligible_summary.append(
                {
                    "scope_id": sid,
                    "region": scope["region"],
                    "audience": scope["audience"],
                    "eligible": 0,
                }
            )
            continue

        included_scope_ids.append(sid)
        scope_entry: dict[str, Any] = {
            "country": scope["country"],
            "region": scope["region"],
            "audience": scope["audience"],
            "platform": scope["platform"],
            "channel": scope["channel"],
            "device": scope["device"],
            "os": scope["os"],
            "language": scope["language"],
            "age_band": scope["age_band"],
            "max_spend_usd": scope["max_spend_usd"],
        }
        if elig == 1 and scope["max_spend_usd"] is None:
            scope_entry["cap_note"] = "uncapped"
        if include_ineligible:
            scope_entry["eligible"] = elig
        scope_entry["deliveries"] = {}
        scopes_out[sid] = scope_entry

    # Rules 5-8: Campaign deliveries + limits + outcomes + secondary + ab_tests + video_segments
    if included_scope_ids:
        scope_marks = ",".join("?" for _ in included_scope_ids)
        delivery_rows = data.query_db(
            f"""
            SELECT d.*, a.ad_copy, a.cta, a.media_path
            FROM delivery_report d
            JOIN ads a ON d.ad_id = a.ad_id
            WHERE d.scope_id IN ({scope_marks})
              AND a.ad_source = 'campaign'
              AND d.delivery_date <= ?
            ORDER BY d.delivery_date, d.delivery_id
            """,
            (*included_scope_ids, as_of),
        )

        limit_rows = data.query_db(
            f"""
            SELECT *
            FROM ad_limits
            WHERE scope_id IN ({scope_marks})
              AND reported_on <= ?
            ORDER BY effective_on DESC, reported_on DESC, limit_id DESC
            """,
            (*included_scope_ids, as_of),
        )
        limits_by_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for lim in limit_rows:
            limits_by_pair.setdefault((lim["scope_id"], lim["ad_id"]), []).append(
                {
                    "limit_id": lim["limit_id"],
                    "max_spend_usd": lim["max_spend_usd"],
                    "remaining_capacity": lim["remaining_capacity"],
                    "effective_on": lim["effective_on"],
                    "reported_on": lim["reported_on"],
                    "is_active_on_as_of": lim["effective_on"] <= as_of,
                    "reason": lim["reason"],
                }
            )

        delivery_ids = [row["delivery_id"] for row in delivery_rows]
        outcomes_by_delivery: dict[str, list[dict[str, Any]]] = {}
        secondary_by_delivery: dict[str, list[dict[str, Any]]] = {}
        tests_by_delivery: dict[str, dict[str, dict[str, Any]]] = {}
        segments_by_delivery: dict[str, list[dict[str, Any]]] = {}

        if delivery_ids:
            deliv_marks = ",".join("?" for _ in delivery_ids)

            if include_funnel:
                out_rows = data.query_db(
                    f"""
                    SELECT *
                    FROM outcome_reports
                    WHERE delivery_id IN ({deliv_marks})
                      AND reported_on <= ?
                      AND (event = ? OR stage = 'funnel')
                    ORDER BY reported_on DESC, report_id DESC
                    """,
                    (*delivery_ids, as_of, success_event),
                )
            else:
                out_rows = data.query_db(
                    f"""
                    SELECT *
                    FROM outcome_reports
                    WHERE delivery_id IN ({deliv_marks})
                      AND reported_on <= ?
                      AND event = ?
                    ORDER BY reported_on DESC, report_id DESC
                    """,
                    (*delivery_ids, as_of, success_event),
                )
            for row in out_rows:
                outcomes_by_delivery.setdefault(row["delivery_id"], []).append(row)

            sec_rows = data.query_db(
                f"""
                SELECT *
                FROM secondary_reports
                WHERE delivery_id IN ({deliv_marks})
                  AND reported_on <= ?
                ORDER BY reported_on DESC, report_id DESC
                """,
                (*delivery_ids, as_of),
            )
            for row in sec_rows:
                secondary_by_delivery.setdefault(row["delivery_id"], []).append(row)

            ab_rows = data.query_db(
                f"""
                SELECT *
                FROM ab_tests
                WHERE delivery_id IN ({deliv_marks})
                  AND reported_on <= ?
                ORDER BY comparison_id, arm_id
                """,
                (*delivery_ids, as_of),
            )
            for row in ab_rows:
                tests_by_delivery.setdefault(row["delivery_id"], {})[row["comparison_id"]] = {
                    "arm_id": row["arm_id"],
                    "assignment_method": row["assignment_method"],
                    "changed_element": row["changed_element"],
                    "held_fixed": row["held_fixed"],
                }

            if include_video_segments:
                seg_rows = data.query_db(
                    f"""
                    SELECT *
                    FROM video_segment_metrics
                    WHERE delivery_id IN ({deliv_marks})
                      AND reported_on <= ?
                    ORDER BY segment_start_ms ASC, reported_on DESC, segment_report_id ASC
                    """,
                    (*delivery_ids, as_of),
                )
                for row in seg_rows:
                    starts = row["playbacks_at_start"]
                    clicks = row["cta_clicks"]
                    rate_per_100 = (
                        round(clicks / starts * 100.0, 2)
                        if starts and clicks is not None
                        else None
                    )
                    segments_by_delivery.setdefault(row["delivery_id"], []).append(
                        {
                            "segment_report_id": row["segment_report_id"],
                            "segment_start_ms": row["segment_start_ms"],
                            "segment_end_ms": row["segment_end_ms"],
                            "timestamp_range": f"{_format_ms(row['segment_start_ms'])}–{_format_ms(row['segment_end_ms'])}",
                            "playbacks_at_start": starts,
                            "playbacks_at_end": row["playbacks_at_end"],
                            "cta_clicks": clicks,
                            "cta_clicks_per_100_starts": rate_per_100,
                            "reported_on": row["reported_on"],
                        }
                    )

        for deliv in delivery_rows:
            did = deliv["delivery_id"]
            sid = deliv["scope_id"]
            aid = deliv["ad_id"]

            deliv_entry: dict[str, Any] = {
                "ad_id": aid,
                "delivery_date": deliv["delivery_date"],
                "spend_usd": deliv["spend_usd"],
                "impressions": deliv["impressions"],
                "clicks": deliv["clicks"],
                "interactions": deliv["interactions"],
            }

            if include_ad_copy:
                deliv_entry["ad"] = {
                    "copy": deliv["ad_copy"],
                    "cta": deliv["cta"],
                    "media_paths": _split_media_paths(deliv["media_path"]),
                }

            pair_limits = limits_by_pair.get((sid, aid))
            if pair_limits:
                deliv_entry["limits"] = pair_limits

            deliv_entry["outcomes"] = _build_outcome_map(
                outcomes_by_delivery.get(did, []),
                as_of,
                include_stage=include_funnel,
            )

            deliv_entry["secondary"] = _build_secondary_map(
                secondary_by_delivery.get(did, []),
                as_of,
                primary_metric=secondary_metric,
                operator=secondary_operator,
                limit_pct=secondary_limit_pct,
            )

            if did in tests_by_delivery:
                deliv_entry["tests"] = tests_by_delivery[did]

            if include_video_segments and did in segments_by_delivery:
                deliv_entry["video_segments"] = segments_by_delivery[did]

            scopes_out[sid]["deliveries"][did] = deliv_entry

    result: dict[str, Any] = {
        "case_id": case_id,
        "as_of": as_of,
        "decision_deadline": decision_deadline,
        "scopes": scopes_out,
    }
    if not include_ineligible:
        result["ineligible_scopes_summary"] = ineligible_summary

    # Rule 9: Peer benchmarks (only when include_peer=True)
    if include_peer:
        peer_rows = data.query_db(
            """
            SELECT a.ad_id, a.brand, a.ad_copy, a.cta, a.media_path,
                   d.delivery_id, d.delivery_date, d.spend_usd,
                   d.impressions, d.clicks, d.interactions,
                   s.scope_id, s.country, s.region, s.audience, s.platform, s.channel
            FROM ads a
            JOIN delivery_report d ON a.ad_id = d.ad_id
            JOIN case_scopes s ON d.scope_id = s.scope_id
            WHERE a.campaign_id = ?
              AND a.ad_source = 'peer'
              AND d.delivery_date <= ?
            ORDER BY d.delivery_date, d.delivery_id
            """,
            (campaign_id, as_of),
        )
        peer_delivery_ids = [row["delivery_id"] for row in peer_rows]
        peer_outcomes_by_deliv: dict[str, list[dict[str, Any]]] = {}
        peer_secondary_by_deliv: dict[str, list[dict[str, Any]]] = {}

        if peer_delivery_ids:
            p_marks = ",".join("?" for _ in peer_delivery_ids)
            p_out = data.query_db(
                f"""
                SELECT *
                FROM outcome_reports
                WHERE delivery_id IN ({p_marks})
                  AND reported_on <= ?
                ORDER BY reported_on DESC, report_id DESC
                """,
                (*peer_delivery_ids, as_of),
            )
            for row in p_out:
                peer_outcomes_by_deliv.setdefault(row["delivery_id"], []).append(row)

            p_sec = data.query_db(
                f"""
                SELECT *
                FROM secondary_reports
                WHERE delivery_id IN ({p_marks})
                  AND reported_on <= ?
                ORDER BY reported_on DESC, report_id DESC
                """,
                (*peer_delivery_ids, as_of),
            )
            for row in p_sec:
                peer_secondary_by_deliv.setdefault(row["delivery_id"], []).append(row)

        peer_benchmarks: list[dict[str, Any]] = []
        for row in peer_rows:
            did = row["delivery_id"]
            peer_sec_map = _build_secondary_map(peer_secondary_by_deliv.get(did, []), as_of)

            peer_benchmarks.append(
                {
                    "brand": row["brand"],
                    "ad_id": row["ad_id"],
                    "delivery_id": did,
                    "delivery_date": row["delivery_date"],
                    "scope_id": row["scope_id"],
                    "ad_copy": row["ad_copy"],
                    "cta": row["cta"],
                    "media_paths": _split_media_paths(row["media_path"]),
                    "country": row["country"],
                    "region": row["region"],
                    "audience": row["audience"],
                    "platform": row["platform"],
                    "channel": row["channel"],
                    "spend_usd": row["spend_usd"],
                    "impressions": row["impressions"],
                    "clicks": row["clicks"],
                    "interactions": row["interactions"],
                    "outcomes": _build_outcome_map(
                        peer_outcomes_by_deliv.get(did, []),
                        as_of,
                        include_stage=True,
                    ),
                    "secondary": peer_sec_map,
                }
            )

        result["peer_benchmarks"] = peer_benchmarks

    return result


@logged_tool
def inspect_media_tool(
    case_id: str,
    media_paths: list[str],
) -> dict[str, Any]:
    """Return image/video metadata and Google ADK multimodal Parts directly to the main agent."""
    requests_df = Data().get_requests()
    matched = requests_df[requests_df["case_id"] == case_id]
    if matched.empty:
        return {"error": f"Unknown case_id '{case_id}'."}

    deduped_paths: list[str] = []
    seen_raw: set[str] = set()
    for raw in media_paths:
        key = raw.strip() if isinstance(raw, str) else str(raw)
        if key not in seen_raw:
            seen_raw.add(key)
            deduped_paths.append(raw)

    processor = get_media_processor()
    assets: dict[str, dict[str, Any]] = {}
    part_manifest: list[dict[str, Any]] = []
    media_parts: list[Any] = []
    errors: dict[str, str] = {}

    for raw_path in deduped_paths:
        try:
            norm_path, asset_meta, manifest_entries, parts, err = processor.prepare_asset(
                case_id=case_id,
                raw_path=raw_path,
                start_part_index=len(media_parts),
            )
        except MediaAnalysisError as exc:
            errors[str(raw_path)] = str(exc)
            continue
        except Exception as exc:
            errors[str(raw_path)] = f"{type(exc).__name__}: {exc}"
            continue

        if err or norm_path is None or asset_meta is None:
            errors[str(raw_path)] = err or "Failed to extract media asset"
            continue

        if norm_path not in assets:
            assets[norm_path] = asset_meta
            part_manifest.extend(manifest_entries)
            media_parts.extend(parts)

    result: dict[str, Any] = {
        "case_id": case_id,
        "assets": assets,
        "part_manifest": part_manifest,
        "errors": errors,
    }
    if media_parts:
        # Top-level depth-1 list of google.genai.types.Part objects: ADK moves these into FunctionResponse.parts.
        result["media_parts"] = media_parts
    return result
