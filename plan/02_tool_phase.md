# Phase 2: Tool Phase

> **Goal:** Give the Main Agent and Media Processor Agent clean, minimal-token, strictly logged tools backed by deterministic SQLite/Python code and file-path caching. Every tool invocation logs a `request_id` and `response_id` for full evaluator auditability.

---

## 1. Unified Tool Wrapper & ID Logging (`code/tools/registry.py`)

Every tool call passes through a single decorator/dispatcher (`logged_tool`) that:
1. Assigns a monotonic `request_id` (e.g., `req_case_19_001`) and captures `(tool_name, sanitized_args, timestamp)`.
2. Executes the deterministic Python tool or cache lookup.
3. Assigns a `response_id` (e.g., `res_case_19_001`) and captures returned record IDs (`source_ids_returned`, `cache_hit`, `latency_ms`, `error`).
4. Appends an event to the runtime trace logger (`code/logging_utils/trace_logger.py`).

---

## 2. Core Tool Specifications

### Tool 1: `get_campaign_brief(campaign_id: str)`
* **Purpose:** Retrieves the client brief text for `campaign_id` without spawning a sub-agent.
* **Implementation:**
  - Maps `campaign_id` → file path inside `dataset/campaign_briefs/` (pre-indexed once at startup by reading the `Campaign ID` line in all 30 `.md` files).
  - **Path-Keyed Cache:** Parsed brief sections (`title`, `about`, `primary_metric_def`, `qualifying_outcome_def`, `budget_notes`, `deadline_notes`, `raw_markdown`) are cached in memory by file path (`dataset/campaign_briefs/amazon.md`). Zero repeat disk reads and zero extra LLM calls.
* **Returns:** `{ "source_path": "...", "campaign_id": "...", "sections": {...} }`.

---

### Tool 2: `extract_case_evidence(case_id: str, extra_data: list[str], include_ineligible: bool, include_peer: bool, include_ad_copy: bool)`
* **Purpose:** Returns the filtered, `as_of`-compliant hierarchical performance bundle for `case_id`, keeping payloads compact by default while letting the agent request optional slices on demand.
* **Arguments:**
  - `case_id` (`str`): Required request ID.
  - `extra_data` (`list[str]`): Optional list from `["video_segments", "ab_tests", "funnel_details"]`.
    - Note: Can default-include `ab_tests` automatically whenever `ab_tests` exist for the case so the agent never misses a completed experiment!
    - `"video_segments"` attaches `video_segment_metrics` (with pre-computed `MM:SS–MM:SS` ranges and `cta_clicks_per_100_starts`) for video deliveries.
    - `"funnel_details"` attaches `stage = 'funnel'` counts.
  - `include_ineligible` (`bool`): If `True`, includes `ineligible_scopes` (`eligible == 0`) with their deliveries/outcomes/secondary summaries (used when `question` asks why an audience/market is blocked).
  - `include_peer` (`bool`): If `True`, attaches `peer_benchmarks` (`ad_source == 'peer'`) linked via `ads.campaign_id` (handling `case_scopes.case_id IS NULL`), including their `ad_copy`, `cta`, `media_path`, and `as_of`-filtered outcomes/secondary rates.
  - `include_ad_copy` (`bool`): If `True`, includes `ad_copy`, `cta`, and `media_path` for all campaign ads in the case (used when `question` mentions wording, copy, CTA, image, or video).
* **Important Safeguards:**
  - **Never** drop `numerator`, `denominator`, `window_days`, or `settles_on` from failed or pending candidates.
  - **Always** flag `settles_before_deadline` (`true` / `false`) on pending secondary reports by comparing `settles_on <= decision_deadline`.
  - **Always** attach `ad_limits` (`reported_on <= as_of`) with full `reason` text.
* **Returns:** Compact JSON `CaseBundle` + list of `available_source_ids`.

---

### Tool 3: `inspect_media_asset(media_path: str, inspection_question: str | None = None, focus_window_ms: tuple[int, int] | None = None)`
* **Purpose:** Inspects an image (`.png`/`.jpg`/`.webp`) or video (`.mp4`) from `dataset/media/` using the dedicated **Media / Image & Video Processor Sub-Agent**, with **persistent path-keyed caching**.
* **Cache Strategy (`code/tools/media_cache.py`):**
  - Cache file on disk (e.g., `code/.cache/media_cache.json`, excluded from `code.zip` staging or pre-populated cleanly) keyed by normalized `media_path` (e.g., `"media/starbucks/scheduled-pickup-1094349916323568.mp4"`).
  - **On Cache Miss (First inspection of `media_path`):**
    - Triggers the Media Processor Agent to produce a **universal, detailed visual inventory** (not tailored to just one question!), including:
      - For images: exact objects, cup/product counts, colors, background, people, on-screen text/prices/offers, layout/framing.
      - For videos: duration + timestamped scene breakdown (`00:00–00:03`, `00:03–00:04`, etc.), on-screen captions/overlays, UI shots, product demo start timestamp, and CTA screens.
    - Stores that rich JSON object under `cache[media_path]`.
  - **On Cache Hit:**
    - Returns the cached structured visual log in **0 LLM tokens** (unless `inspection_question` explicitly asks about a micro-detail not covered in the cached description, in which case an optional targeted re-check can run).

---

### Tool 4: `solve_allocation(case_id: str, mode: str = "greedy", custom_constraints: dict | None = None)`
* **Purpose:** Runs deterministic allocation math so the LLM never guesses sums or caps.
* **Supported `mode` values:**
  1. `"greedy"` (default): Ranks all `(ad_id, scope_id)` pairs where `eligible == 1`, `primary.status == "confirmed"`, and `secondary.meets_limit == True`:
     - `cost_per_outcome`: ascending by `primary.value`
     - `max_confirmed_outcomes`: descending by `primary.value`
     - `net_value`: descending by `net_value_per_spend_dollar` (or `net_value` as requested)
     Fills `min(remaining_budget, remaining_scope_cap, remaining_ad_cap)`.
  2. `"exclusive_full_budget"`: For reservation-block questions (e.g., `case_59`: *"reservations are full-budget alternatives, use at most one, leave unallocated if neither offers positive net value"*). Projects whole outcomes (`floor(reservation_price * hist_outcomes / hist_spend)`), computes `(contribution - incentive_cost) * projected_outcomes - reservation_price`, picks the single best positive option or `[]`.
  3. `"ordered_priority"`: Accepts an explicit ordering or fixed caps specified by `custom_constraints` (e.g., *"use Florida ad cap once, fill best California slot, then remaining Florida delivery"*, or *"reserve X for test budget first"*), then deterministically computes exact dollar splits and `unallocated_budget_usd`.
* **Returns:** `{ "allocations": [...], "unallocated_budget_usd": ..., "binding_caps": [...], "notes": [...] }`.

---

### Tool 5: `record_case_finding(case_id: str, category: str, finding: dict)` *(Optional Scratchpad / Logger Tool)*
* **Purpose:** Lets the Main Agent explicitly bookmark verified calculations, sensitivity tests (e.g., *"+1 return stress test"*), or key evidence IDs before producing final JSON.
* **Implementation:** Writes directly to the per-case runtime trace log (`trace_logger`) and returns `{ "ack": true, "note_id": "..." }`.

---

## 3. Token & Latency Design Notes

* **Pre-attach vs Tool-call:** `get_campaign_brief` and baseline `extract_case_evidence(extra_data=[])` can be invoked either by the agent or pre-loaded into turn 1 context to save 1 round-trip per case across 500 cases (~500 fewer LLM turns!), while still logging exact `request_id`/`response_id` events in the trace!
* Keep `extra_data`, `include_peer`, `include_ineligible`, and `inspect_media_asset` strictly on-demand so simple cases finish in **1–2 LLM calls total**.
