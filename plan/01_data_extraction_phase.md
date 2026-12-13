# Phase 1: Data Extraction Phase

> **Goal:** Deterministically extract all cutoff-safe evidence for a `case_id` into a clean, lossless, hierarchical `CaseBundle` so neither future data leaks nor database quirks can confuse downstream tools or agents.

---

## 1. In-Memory SQLite Engine (`code/db/loader.py`)

Instead of opening 8 separate database files per query, load all 8 databases into a single shared SQLite connection (or load into `:memory:` once at startup for maximum speed across 500 requests):

```sql
ATTACH 'dataset/case_scopes.sqlite'            AS cs;
ATTACH 'dataset/ads.sqlite'                    AS ads;
ATTACH 'dataset/delivery_report.sqlite'        AS dr;
ATTACH 'dataset/outcome_reports.sqlite'        AS out_r;
ATTACH 'dataset/secondary_reports.sqlite'      AS sec_r;
ATTACH 'dataset/ad_limits.sqlite'              AS al;
ATTACH 'dataset/ab_tests.sqlite'               AS ab;
ATTACH 'dataset/video_segment_metrics.sqlite'  AS vsm;
```

* **Optimization:** Copying/loading tables into `:memory:` once at process start eliminates disk I/O across 500 cases (~5,000+ queries run in milliseconds).
* **Immutability:** Never modify any file in `dataset/`.

---

## 2. Verified Dataset Rules & Mandatory Edge Cases

Diagnostics on all 500 scored requests in `dataset/marketing_requests.csv` confirmed the following mandatory constraints:

| Rule / Edge Case | Verified Scope in Dataset | Required Handling |
| :--- | :--- | :--- |
| **Strict `as_of` cutoff** | 53 cases have future `outcome_reports`; 74 have future `ad_limits`; multiple future `secondary_reports` | **ALL** queries must enforce `reported_on <= as_of` and `delivery_date <= as_of`. **Never** filter by `decision_deadline`. |
| **Multiple deliveries per `(scope_id, ad_id)`** | 10 `(scope_id, ad_id)` pairs have >1 delivery before `as_of` | Aggregate spend, impressions, clicks, outcomes, and secondary numerators/denominators across all deliveries in the `(scope_id, ad_id)` cohort (or expose individual deliveries + combined cohort totals). |
| **Null / Pending outcomes** | 62 rows in `outcome_reports` have `count IS NULL` | Never crash on `NULL` or zero division. Classify `primary.status` as `"pending"` (if `settles_on` present) or `"unavailable"` (if missing/zero outcomes when undefined). |
| **Peer deliveries (`ad_source = 'peer'`)** | 45 `case_scopes` rows have `case_id IS NULL` | Peer deliveries do **not** match `WHERE case_scopes.case_id = ?`. Fetch them via `ads.campaign_id = :campaign_id AND ads.ad_source = 'peer'`, joining `delivery_report -> case_scopes`. |
| **Multiple `ad_limits` rows** | Up to multiple rows per `(scope_id, ad_id)` (e.g., `ad-limit_737` vs future `ad-limit_738`) | Filter `reported_on <= as_of`. Keep full text of `reason` (some `net_value` cases store per-order contribution dollars in `reason`), `effective_on`, `max_spend_usd`, and `remaining_capacity`. |
| **Multiple `secondary_reports` versions** | A delivery can have both an open pending row (`reported_on = as_of, numerator = NULL, settles_on > as_of`) and a later settled row (`reported_on > as_of`) | After filtering `reported_on <= as_of`, pick the latest `reported_on` row matching `metric = request.secondary_metric` (if multiple exist, check `window_days` and aggregate numerator/denominator if split across deliveries). |
| **Ineligible scopes (`eligible = 0`)** | Present on many cases as distractor traps | Exclude from `decision_metrics_json` and `allocations_json`, **but retain in `ineligible_scopes` summary** because many `question`s ask *why* a tempting region/audience is blocked. |

---

## 3. SQL Extraction Pipeline per `case_id` (`code/db/queries.py`)

### Step 3.1: Scopes & Caps
1. Query `cs.case_scopes WHERE case_id = :case_id`.
2. Split into:
   - `eligible_scopes` (`eligible == 1`)
   - `ineligible_scopes` (`eligible == 0`)
3. Query `al.ad_limits WHERE scope_id IN (:all_case_scope_ids) AND reported_on <= :as_of`.
   - Store `max_spend_usd`, `remaining_capacity`, `effective_on`, `reported_on`, and `reason`.

### Step 3.2: Deliveries + Ads (Eligible & Ineligible)
1. Query `dr.delivery_report` joined with `ads.ads` for `scope_id IN (:all_case_scope_ids) AND dr.delivery_date <= :as_of`.
2. Separate `'campaign'` deliveries from any `'peer'` deliveries.
3. For `'peer'` benchmarks tied to the campaign (`case_scopes.case_id IS NULL`), run a dedicated query:
   ```sql
   SELECT a.ad_id, a.ad_copy, a.cta, a.media_path, a.brand,
          cs.scope_id, cs.country, cs.region, cs.audience, cs.platform, cs.channel,
          dr.delivery_id, dr.delivery_date, dr.spend_usd, dr.impressions, dr.clicks, dr.interactions, dr.video_starts
   FROM ads.ads a
   LEFT JOIN dr.delivery_report dr ON a.ad_id = dr.ad_id AND dr.delivery_date <= :as_of
   LEFT JOIN cs.case_scopes cs ON dr.scope_id = cs.scope_id
   WHERE a.campaign_id = :campaign_id AND a.ad_source = 'peer';
   ```
   *(And pull their `outcome_reports` / `secondary_reports` with `reported_on <= :as_of` when peer evidence is requested.)*

### Step 3.3: Outcomes (Both `outcome` and `funnel` Stages)
```sql
SELECT report_id, delivery_id, event, stage, count, reported_on, settles_on, measurement_definition
FROM out_r.outcome_reports
WHERE delivery_id IN (:delivery_ids) AND reported_on <= :as_of;
```
* **Important:** Do **not** discard `stage = 'funnel'`! Keep:
  - `matching_outcome`: where `event == request.success_event` (used for `qualifying_outcomes`).
  - `funnel_events`: all `stage = 'funnel'` rows (needed for questions comparing starts/installs/submissions vs final confirmed outcomes, e.g., `case_06`, `case_20`, `case_22`, `case_31`).

### Step 3.4: Secondary Reports (Guardrail)
```sql
SELECT report_id, delivery_id, metric, numerator, denominator, window_days, reported_on, settles_on
FROM sec_r.secondary_reports
WHERE delivery_id IN (:delivery_ids) AND reported_on <= :as_of;
```
* Keep **all** fields (`report_id`, `numerator`, `denominator`, **`window_days`**, `reported_on`, `settles_on`) for **both passing and failing** deliveries.
* Compute:
  - If `numerator is None`: `status = "pending"`, `value = None`, `meets_limit = None`, `settles_before_deadline = (settles_on <= decision_deadline if settles_on else None)`.
  - Else if `denominator is None or denominator == 0`: `status = "unavailable"`, `value = None`, `meets_limit = None`.
  - Else: `pct = round((numerator / denominator) * 100.0, 2)` (keep exact float internally, round to 2 decimals for display/JSON), evaluate `<=` or `>=` against `secondary_limit_pct` using exact float comparison (`numerator / denominator * 100 <= limit` or `>= limit`) to avoid boundary rounding bugs!

### Step 3.5: Optional / Extra Data (`ab_tests` & `video_segment_metrics`)
1. **`ab_tests`:**
   ```sql
   SELECT comparison_id, arm_id, delivery_id, assignment_method, changed_element, held_fixed, reported_on
   FROM ab.ab_tests
   WHERE delivery_id IN (:delivery_ids) AND reported_on <= :as_of;
   ```
   Also check if any `comparison_id` found includes **other arms/deliveries** in the same `ab_tests` table (`WHERE comparison_id IN (...) AND reported_on <= :as_of`) so both arms are always retrieved together!
2. **`video_segment_metrics`:**
   ```sql
   SELECT segment_report_id, delivery_id, segment_start_ms, segment_end_ms,
          playbacks_at_start, playbacks_at_end, cta_clicks, reported_on
   FROM vsm.video_segment_metrics
   WHERE delivery_id IN (:delivery_ids) AND reported_on <= :as_of
   ORDER BY delivery_id, segment_start_ms;
   ```
   Compute derived helper metrics for convenience: `cta_clicks_per_100_starts = round(cta_clicks / playbacks_at_start * 100, 2)` and `timestamp_range = "MM:SS–MM:SS"`.

---

## 4. Metric Computation Rules (`code/extraction/metrics.py`)

For each `(ad_id, scope_id)` in `eligible_scopes` (aggregating across multiple deliveries if `len(deliveries) > 1`):

* `spend_usd = sum(d.spend_usd)`
* `qualifying_outcomes`:
  - If any delivery's matching outcome has `count is None` → track `pending`/`unavailable`; otherwise `sum(count)`.
* **Primary Metric (`objective`):**
  1. `cost_per_outcome`:
     - If `qualifying_outcomes > 0`: `round(spend_usd / qualifying_outcomes, 2)` (`unit: "USD"`, `status: "confirmed"`).
     - If `qualifying_outcomes == 0`: `value = None`, `status = "unavailable"`.
  2. `max_confirmed_outcomes`:
     - `value = qualifying_outcomes` (`unit: "count"`, `status: "confirmed"`).
  3. `net_value`:
     - Determine per-outcome unit value:
       - If `request.outcome_value_usd` is present: `unit_val = float(request.outcome_value_usd)`.
       - Else if `ad_limits.reason` provides a signed per-order contribution: extract/pass to solver/LLM.
       - Subtract `float(request.incentive_cost_usd or 0.0)` per outcome.
     - Historical `net_value = round((qualifying_outcomes * net_unit_val) - spend_usd, 2)` (`unit: "USD"`).
     - Also compute `net_value_per_spend_dollar = net_value / spend_usd` (used when ranking scopes for marginal dollar allocation, e.g., `case_12`!).

---

## 5. Hierarchical `CaseBundle` Output Structure

The extraction layer builds one clean dictionary per case (with full details for passed, failed, and pending ads, plus compact summaries of `ineligible_scopes` and `peer_ads`):

```json
{
  "request": {
    "case_id": "case_19",
    "campaign_id": "campaign_18",
    "as_of": "2026-07-07",
    "decision_deadline": "2026-07-10",
    "budget_usd": 182.0,
    "objective": "cost_per_outcome",
    "success_event": "fulfilled_eligible_first_grocery_order",
    "outcome_value_usd": null,
    "incentive_cost_usd": null,
    "secondary_metric": "substitution_rate",
    "secondary_operator": "<=",
    "secondary_limit_pct": 7.0
  },
  "campaign_brief_path": "dataset/campaign_briefs/amazon.md",
  "eligible_scopes": {
    "scope_74": {
      "metadata": {"region": "Atlanta", "audience": "...", "platform": "Facebook", "max_spend_usd": 81.0},
      "ad_limits": [],
      "candidates": {
        "ad_82": {
          "ad_meta": {"ad_copy": "...", "cta": "Shop Now", "media_path": "..."},
          "deliveries": [
            {
              "delivery_id": "delivery_302",
              "delivery_date": "2026-06-25",
              "spend_usd": 69.0,
              "impressions": 3188,
              "clicks": 84,
              "outcome_report": {"report_id": "outcome-report_604", "count": 20, "reported_on": "2026-06-29"},
              "funnel_reports": [{"report_id": "outcome-report_603", "event": "first_grocery_cart_started", "count": 33}],
              "secondary_report": {"report_id": "secondary-report_337", "numerator": 1, "denominator": 21, "window_days": 3, "reported_on": "2026-07-03", "settles_on": null}
            }
          ],
          "computed_metrics": {
            "primary": {"name": "cost_per_outcome", "value": 3.45, "unit": "USD", "status": "confirmed"},
            "secondary": {"name": "substitution_rate", "value": 4.76, "unit": "percent", "status": "confirmed", "operator": "<=", "limit": 7.0, "meets_limit": true}
          }
        }
      }
    }
  },
  "ineligible_scopes": {},
  "ab_tests": [],
  "video_segments_by_delivery": {},
  "peer_benchmarks": []
}
```
