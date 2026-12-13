# Phase 6: Evaluator Phase

> **Goal:** Build a rigorous, reproducible two-layer evaluator (`code/evaluation/main.py`) that verifies **Evidence Retrieval**, **Reasoning**, and **Final Decision** across all 37 sample requests (benchmarking against `sample_output.csv`) and all 500 scored requests, producing `code/evaluation/evaluation.md`.

---

## 1. Required Evaluation Dimensions ([`problem_statement.md`](../problem_statement.md))

Every case verdict in `code/evaluation/evaluation.md` must evaluate 3 pillars:
1. **Evidence:** Did the agent retrieve the relevant brief and records from the correct scopes, respect `reported_on <= as_of`, and avoid leaking post-cutoff rows or peer/ineligible data into allocations?
2. **Reasoning:** Are all primary & secondary metrics computed accurately from the right records? Do creative claims cite real visual/video/copy evidence? Do proposed tests answer the client's question and correctly check cost/deadline feasibility when specified?
3. **Decision:** Does the final allocation obey `objective`, eligibility, scope caps, `ad_limits`, `budget_usd`, and `secondary_limit_pct` (`meets_limit == true`)?

---

## 2. Layer 1 — Deterministic Evaluator (`code/evaluation/deterministic_checks.py`)

Runs with **0 LLM cost** in milliseconds across all 37 sample cases or 500 scored cases using the SQLite databases + runtime trace JSONL:

| Check ID | What It Verifies | Failure Condition |
| :--- | :--- | :--- |
| `EV-01` **Cutoff Hygiene** | Inspects trace `source_ids_returned` and `evidence_refs_json` against `reported_on` / `delivery_date` | Any record with `reported_on > as_of` or `delivery_date > as_of` was retrieved or cited. |
| `EV-02` **Scope & Ad Eligibility** | Checks `decision_metrics_json` and `allocations_json` against `case_scopes` & `ads` | Any `eligible == 0` scope or `ad_source == 'peer'` ad appears in `allocations_json` or `decision_metrics_json`. |
| `EV-03` **Guardrail Compliance** | Verifies every funded `(ad, scope)` has `secondary.status == "confirmed"` and `meets_limit == true` | Any allocation funds a `false`, `pending`, or `unavailable` ad. |
| `EV-04` **Cap & Budget Reconciliation** | Checks `sum(allocations) + unallocated_budget_usd == budget_usd`, `scope.max_spend_usd`, `ad_limits.max_spend_usd` | Any cap exceeded, negative unallocated budget, or budget mismatch. |
| `EV-05` **Metrics Exact Match** | Recomputes `decision_metrics_json` from SQLite and compares `spend_usd`, `qualifying_outcomes`, `primary.value`, `secondary.value`, `status`, `meets_limit` | Any numerical mismatch > `0.02` or wrong `status`/`meets_limit`. |
| `EV-06` **Citation Integrity** | Checks that every `source_id` in `evidence_refs_json` exists in the DB for that case by `as_of` | Any fabricated/hallucinated `source_id` or missing key `outcome-report_*`/`secondary-report_*`. |
| `EV-07` **JSON & CSV Schema** | Validates valid JSON arrays, required keys in `comparisons_json` (`analyzed` vs `proposed`), `creative_recommendations_json`, and CSV encoding | Parse failure, wrong key types, or `null` instead of `[]`. |
| `SAMPLE-DIFF` *(37 sample mode)* | Compares generated `allocations_json`, `unallocated_budget_usd`, and `decision_metrics_json` directly against `dataset/sample_output.csv` | Reports exact match rate (target: **100% / 37 of 37** on metrics & allocations!). |

---

## 3. Layer 2 — LLM-as-Judge / Semantic Auditor (`code/evaluation/llm_judge.py`)

Checks what deterministic SQL rules cannot verify alone:
* **Sub-question completeness:** Did `rationale` / `comparisons_json` / `creative_recommendations_json` answer *every* ask in `question` (e.g., `+1` sensitivity checks, per-`$100` claims, `decision_deadline` notes, why an archive/ineligible scope was skipped)?
* **Creative claim grounding:** If `creative_recommendations_json` cites a timestamp, image detail, or line of copy, does it match the trace's `inspect_media_asset` output or `video_segment_metrics` / `ads.ad_copy`?
* **Test design validity:** If `comparisons_json` has a `proposed` test, does `varied` isolate the right change, does `held_fixed` hold audience/placement/offer constant, and do `estimated_cost_usd` / `fits_budget` / `fits_deadline` match the request?
* **Note on cost:** Run the LLM judge cleanly with structured rubric prompts (and record its separate token cost clearly if desired, while ensuring `usage_report.md` reflects the full scored run that produced `output.csv` per `problem_statement.md`).

---

## 4. Generating `code/evaluation/evaluation.md`

Writes a clear, human- and grader-readable report containing:
1. **Executive Summary:** Pass/Warn/Fail counts across all 500 scored requests, breakdown by check (`EV-01`–`EV-07` + Reasoning), and sample-set regression score (`37/37`).
2. **Per-Case Verdicts Table / Sections (all 500 scored `case_id`s):**
   Each `case_id` includes:
   - `verdict`: `PASS` / `PASS_WITH_NOTES` / `FAIL`
   - `evidence_status`: brief check note (e.g., `Cutoff as_of=2026-07-07 enforced; 2 eligible scopes + 8 outcomes/secondary cited`)
   - `reasoning_status`: brief check note (e.g., `Ranked CPO, flagged pending ad_84 settling Jul 8 <= Jul 10 deadline`)
   - `decision_status`: brief check note (e.g., `Allocated $81 to ad_82 in scope_74; $101 unallocated; 0 cap/guardrail violations`)
   - Trace `request_id`s / tool steps inspected.

---

## 5. Self-Improvement Loop (During Development on 37 Samples)

```text
Run on sample_marketing_requests.csv (37 cases)
   │
   ▼
Run Evaluator + Compare vs sample_output.csv
   │
   ├── Any mismatch in metrics/allocations? ──▶ Fix Python extractor/allocator bug
   └── Any missed sub-question/test/creative? ──▶ Refine Main/Media Agent prompt or tool payload
   │
   ▼
Repeat until 37/37 pass deterministically & semantically ──▶ Run on all 500 scored cases!
```
