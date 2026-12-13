# Phase 4: Output & Post-Validation Phase

> **Goal:** Guarantee that every single row written to `output.csv` at the repository root satisfies the schema in [`dataset/output_json.md`](../dataset/output_json.md), the formatting rules in [`SUBMISSION.md`](../SUBMISSION.md), and every deterministic constraint—with zero hand-patching.

---

## 1. Exact Output Schema (`output.csv`)

Header (exact column order):
```text
case_id,allocations_json,unallocated_budget_usd,decision_metrics_json,creative_recommendations_json,comparisons_json,evidence_refs_json,rationale
```

Formatting invariants (`SUBMISSION.md` + `output_json.md`):
* Exactly **500 data rows** matching all `case_id`s in `dataset/marketing_requests.csv` in order (or 37 rows during sample runs).
* Encoding: **UTF-8**, **LF (`\n`)** line endings.
* Every `_json` cell is a **compact, single-line JSON array of objects** (`json.dumps(obj, ensure_ascii=False, separators=(",", ":"))`).
* Empty lists are `[]` (never `""` or `null`).
* Pending values use JSON `null`; measured zero values use numeric `0` (never `null`).

---

## 2. Deterministic Post-Validator (`code/validation/post_validator.py`)

Before serializing any case to CSV, run strict deterministic checks on the Main Agent's draft output:

### 2.1 `decision_metrics_json` (100% Deterministic Override)
* Always construct (or overwrite) `decision_metrics_json` directly from the Python `CaseMetrics` engine:
  - Contains **all** `(ad_variant_id, scope_id)` pairs with `'campaign'` deliveries on `delivery_date <= as_of` inside **`eligible == 1`** scopes—**including** the funded winners!
  - Zero ineligible (`eligible == 0`) scopes and zero `'peer'` ads.
  - Exact `primary` (`name`, `value`, `unit`, `status`) and `secondary` (`name`, `value`, `unit`, `status`, `operator`, `limit`, `meets_limit`).

### 2.2 `allocations_json` & `unallocated_budget_usd` Checks
Validate every entry `item` in `allocations_json`:
1. **Valid target:** `(item["ad_variant_id"], item["scope"]["scope_id"])` exists in `decision_metrics_json`.
2. **Eligible & campaign ad:** `scope.eligible == 1` and `ad.ad_source == "campaign"`.
3. **Guardrail passed:** `secondary.status == "confirmed"` AND `secondary.meets_limit is True` (never fund `false`, `pending`, or `unavailable`!).
4. **Primary settled:** `primary.status == "confirmed"`.
5. **Scope cap check:** Sum of `allocation_usd` per `scope_id` `<= scope.max_spend_usd`.
6. **Ad-limit cap check:** For each `(scope_id, ad_id)` with an active `ad_limits` row (`reported_on <= as_of`), `allocation_usd <= ad_limit.max_spend_usd`.
7. **Budget conservation:**
   - `total_allocated = sum(item["allocation_usd"] for item in allocations)`
   - Assert `0 <= total_allocated <= budget_usd`.
   - Deterministically set `unallocated_budget_usd = budget_usd - total_allocated` (rounded cleanly to int/float matching input precision).
8. **Auto-Repair / Retry Policy:**
   - If any check above fails (e.g., LLM hallucinated a `$5` over-cap or cited a `pending` ad), either feed the exact deterministic violation back to the Main Agent for 1 repair turn **or** fall back to the deterministic `solve_allocation` baseline and flag the warning in the runtime trace log!

### 2.3 `creative_recommendations_json` Checks
* Must be a list of objects; if populated, verify:
  - `ad_variant_id` is either `None` (`null`) or a valid `ad_id` in `ads.sqlite` for the campaign (or cited peer).
  - Required keys present (`ad_variant_id`, `element`, `proposed_change`; plus `reference` and `source_id` when citing a video timestamp, image detail, or line of copy).

### 2.4 `comparisons_json` Checks
* Must be a list of objects; for each object:
  - `status` must be `"analyzed"` or `"proposed"`.
  - `arms`, `varied`, `held_fixed` must all be `list[str]`.
  - If `status == "analyzed"`: `comparison_id` must exist in `ab_tests.sqlite` with `reported_on <= as_of`, and `finding` must be non-empty.
  - If `status == "proposed"`: `comparison_id` must be `None` (`null`), and `decision_rule` must be non-empty.
  - If the `question` states test prices/budgets: check presence and arithmetic of `estimated_cost_usd`, `available_for_test_usd`, and `fits_budget` (`available_for_test_usd == unallocated_budget_usd` or remaining rollout balance per `output_json.md`).
  - If the `question` states a test result deadline: check presence of `fits_deadline`.

### 2.5 `evidence_refs_json` Integrity Check (Zero Hallucinated IDs)
* Verify every `{"source_id": ..., "detail": ...}` entry has a `source_id` that **actually exists** in the `as_of`-filtered `CaseBundle` (`case_id`, `scope_*`, `delivery_*`, `outcome-report_*`, `secondary-report_*`, `ad-limit_*`, `ab-test_*`, `video-segment_*`, `ad_*`, or campaign brief).
* Automatically inject missing core IDs (`case_id`, evaluated `scope_id`s, `outcome-report_*`, `secondary-report_*`, applied `ad-limit_*`, `ab-test_*`) deterministically if the LLM omitted any required citation!

---

## 3. CSV Writer & Verification (`code/validation/csv_writer.py`)

* Writes to a temp file and atomically replaces `output.csv` at repository root only after all rows pass schema validation (`csv.DictReader` round-trip check verifying exact header, row count `== 500` or `37`, valid `json.loads()` on all 5 `_json` columns, no `NaN`/`Infinity`).
* **Submission rule (`SUBMISSION.md`):** Never edit `output.csv` manually; if any row needs improvement, update the code/prompt and rerun `python3 code/main.py`.
