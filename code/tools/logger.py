"""Singleton evidence and tool-call logger for agent tool invocations."""

from __future__ import annotations

from typing import Any

LOG_BUCKETS = (
    "campaigns",
    "scopes",
    "deliveries",
    "ads",
    "ad_limits",
    "ab_tests",
    "outcome_reports",
    "secondary_reports",
    "video_segment_metrics",
)


class EvidenceLogger:
    """Singleton logger tracking structured tool events and per-case returned record IDs."""

    _instance: EvidenceLogger | None = None

    def __new__(cls) -> EvidenceLogger:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self) -> None:
        if self._initialized:
            return
        self.logs: dict[str, dict[str, list[str]]] = {}
        self.events: list[dict[str, Any]] = []
        self.active_case_id: str | None = None
        self._seq: int = 0
        self._initialized = True

    @classmethod
    def reset(cls) -> None:
        """Reset singleton state (intended for tests and fresh runs)."""
        cls._instance = None

    def set_active_case(self, case_id: str | None) -> None:
        """Bind subsequent non-case-parameterized tool calls (e.g. campaign_brief_tool) to case_id."""
        self.active_case_id = case_id

    def next_ids(self) -> tuple[str, str]:
        """Generate a unique (request_id, response_id) pair."""
        self._seq += 1
        return f"req_{self._seq:06d}", f"res_{self._seq:06d}"

    def _ensure_case_bucket(self, case_key: str) -> dict[str, list[str]]:
        if case_key not in self.logs:
            self.logs[case_key] = {bucket: [] for bucket in LOG_BUCKETS}
        return self.logs[case_key]

    @staticmethod
    def _append_unique(target: list[str], ids: list[str]) -> None:
        for item in ids:
            if item and item not in target:
                target.append(item)

    def record_tool_call(
        self,
        *,
        request_id: str,
        response_id: str,
        tool_name: str,
        args: dict[str, Any],
        case_id: str | None,
        returned_ids_by_table: dict[str, list[str]],
        latency_ms: float,
        error: str | None,
    ) -> dict[str, Any]:
        """Record one structured tool event and append returned IDs to per-case logs before returning."""
        flat_ids: list[str] = []
        for bucket in LOG_BUCKETS:
            for item in returned_ids_by_table.get(bucket, []):
                if item and item not in flat_ids:
                    flat_ids.append(item)

        if error is None and flat_ids:
            bucket_key = case_id or self.active_case_id or "_global"
            case_bucket = self._ensure_case_bucket(bucket_key)
            for bucket in LOG_BUCKETS:
                self._append_unique(case_bucket[bucket], returned_ids_by_table.get(bucket, []))

        event = {
            "request_id": request_id,
            "response_id": response_id,
            "tool_name": tool_name,
            "args": args,
            "returned_source_ids": flat_ids,
            "latency_ms": round(latency_ms, 3),
            "error": error,
        }
        self.events.append(event)
        return event

    def get_logs(self, case_id: str | None = None) -> dict[str, Any]:
        """Return per-case ID logs, or a single case's ID buckets when case_id is given."""
        if case_id is not None:
            return self.logs.get(case_id, {bucket: [] for bucket in LOG_BUCKETS})
        return self.logs

    def get_events(self, tool_name: str | None = None) -> list[dict[str, Any]]:
        """Return emitted structured tool-call events, optionally filtered by tool_name."""
        if tool_name is not None:
            return [event for event in self.events if event["tool_name"] == tool_name]
        return list(self.events)
