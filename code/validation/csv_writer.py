"""Atomic UTF-8 LF output.csv writer with strict schema and JSON round-trip verification."""

from __future__ import annotations

import csv
import json
import os
from pathlib import Path
import tempfile
from typing import Any

from data import Data

OUTPUT_HEADER = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]

JSON_COLUMNS = (
    "allocations_json",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
)


def _compact_json(value: Any) -> str:
    if not isinstance(value, list):
        raise ValueError(f"Expected JSON array for output.csv JSON cell, got {type(value).__name__}")
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def write_output_csv(
    rows: list[dict[str, Any]],
    output_path: Path | None = None,
    *,
    expected_case_ids: list[str] | None = None,
) -> Path:
    """Serialize validated case rows to output.csv atomically and verify round-trip parsing."""
    target = Path(output_path) if output_path is not None else (Data().root_path / "output.csv")
    target.parent.mkdir(parents=True, exist_ok=True)

    if expected_case_ids is None:
        expected_case_ids = [str(cid) for cid in Data().get_requests()["case_id"].tolist()]

    row_by_case = {str(r["case_id"]): r for r in rows}
    if len(row_by_case) != len(rows):
        raise ValueError("Duplicate case_id detected in output rows")
    if [str(r["case_id"]) for r in rows] != expected_case_ids:
        # Preserve expected request order if all expected IDs are present; otherwise raise explicitly.
        if set(row_by_case.keys()) != set(expected_case_ids):
            missing = [cid for cid in expected_case_ids if cid not in row_by_case]
            extra = [cid for cid in row_by_case if cid not in set(expected_case_ids)]
            raise ValueError(f"Case ID mismatch writing output.csv: missing={missing[:5]}, extra={extra[:5]}")
        ordered_rows = [row_by_case[cid] for cid in expected_case_ids]
    else:
        ordered_rows = rows

    serialized_rows: list[dict[str, Any]] = []
    for r in ordered_rows:
        unalloc = r["unallocated_budget_usd"]
        if isinstance(unalloc, float) and unalloc.is_integer():
            unalloc = int(unalloc)
        serialized_rows.append(
            {
                "case_id": str(r["case_id"]),
                "allocations_json": _compact_json(r["allocations_json"]),
                "unallocated_budget_usd": unalloc,
                "decision_metrics_json": _compact_json(r["decision_metrics_json"]),
                "creative_recommendations_json": _compact_json(r["creative_recommendations_json"]),
                "comparisons_json": _compact_json(r["comparisons_json"]),
                "evidence_refs_json": _compact_json(r["evidence_refs_json"]),
                "rationale": " ".join(str(r["rationale"] or "").split()),
            }
        )

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=target.parent,
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            writer = csv.DictWriter(handle, fieldnames=OUTPUT_HEADER, lineterminator="\n")
            writer.writeheader()
            for item in serialized_rows:
                writer.writerow(item)

        _verify_csv_roundtrip(tmp_path, expected_case_ids)
        os.replace(tmp_path, target)
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)

    return target


def _verify_csv_roundtrip(csv_path: Path, expected_case_ids: list[str]) -> None:
    raw = csv_path.read_bytes()
    if b"\r\n" in raw:
        raise ValueError(f"{csv_path} must use LF line endings, found CRLF")

    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames != OUTPUT_HEADER:
            raise ValueError(f"Header mismatch: {reader.fieldnames} != {OUTPUT_HEADER}")
        parsed_rows = list(reader)

    if [r["case_id"] for r in parsed_rows] != expected_case_ids:
        raise ValueError(f"Round-trip case_id order/count mismatch ({len(parsed_rows)} vs {len(expected_case_ids)})")

    for r in parsed_rows:
        for col in JSON_COLUMNS:
            val = json.loads(r[col])
            if not isinstance(val, list):
                raise ValueError(f"{r['case_id']}.{col} did not parse to list")
            # Re-check strict no-NaN serialization
            json.dumps(val, ensure_ascii=False, allow_nan=False)
