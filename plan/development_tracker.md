# Development Tracker — HackerRank Orchestrate (Dec 2026)

> **Status Legend:** `[ ]` Pending · `[~]` In Progress · `[x]` Done · `[!]` Blocked

---

## Milestone 0: Discovery, Rules & Architecture Design
- [x] Read `README.md`, `problem_statement.md`, `output_json.md`, `SUBMISSION.md`, `AGENTS.md`, `agent_trace_instructions.md`
- [x] Inspect `sample_marketing_requests.csv` (37 cases), `sample_output.csv` (37 plans), `marketing_requests.csv` (500 cases)
- [x] Audit all 8 SQLite schemas & edge cases (`reported_on > as_of`, `case_id IS NULL` peers, multi-delivery `(scope_id, ad_id)`, `NULL` outcomes, future `ad_limits`)
- [x] Initialize `log.txt` at repo root and backfill session history per `AGENTS.md`
- [x] Author modular plan documents (`plan/00`–`plan/06`) and development tracker (`plan/development_tracker.md`)

---

## Milestone 1: Environment & Project Scaffolding (`code/`)
- [ ] Create `code/requirements.txt` and `code/.env.example` (no real keys)
- [ ] Create `code/config.py` (dataset paths, cache dir, model config, token pricing table)
- [ ] Create package structure: `code/db/`, `code/extraction/`, `code/tools/`, `code/agents/`, `code/validation/`, `code/logging_utils/`, `code/evaluation/`

---

## Milestone 2: Data Extraction & Deterministic Math Core
- [ ] Implement `code/db/loader.py`: load all 8 SQLite DBs into shared in-memory SQLite engine
- [ ] Implement `code/db/queries.py`:
  - [ ] `case_scopes` split (`eligible == 1` vs `eligible == 0`)
  - [ ] `ad_limits` filtered by `reported_on <= as_of` (keeping `reason`, `effective_on`)
  - [ ] `delivery_report` + `ads` filtered by `delivery_date <= as_of`
  - [ ] Peer query via `ads.campaign_id` (`ad_source = 'peer'`, handling `case_scopes.case_id IS NULL`)
  - [ ] `outcome_reports` (`stage = 'outcome'` & `'funnel'`) filtered by `reported_on <= as_of`
  - [ ] `secondary_reports` filtered by `reported_on <= as_of`, retaining `numerator`, `denominator`, `window_days`, `settles_on`
  - [ ] `ab_tests` and `video_segment_metrics` filtered by `reported_on <= as_of`
  - [ ] Pre-indexed `campaign_briefs/` path-keyed cache loader
- [ ] Implement `code/extraction/metrics.py`:
  - [ ] Multi-delivery cohort aggregation per `(scope_id, ad_id)`
  - [ ] All 3 `objective` modes (`cost_per_outcome`, `max_confirmed_outcomes`, `net_value` with `outcome_value_usd`, `incentive_cost_usd`, and `ad_limits.reason` terms)
  - [ ] Secondary guardrail rate & exact operator check (`<=`, `>=`) + `pending`/`unavailable` states + `settles_before_deadline`
- [ ] Implement `code/extraction/allocator.py`:
  - [ ] `greedy` allocator (cross-scope + intra-scope `ad_limits` spillover)
  - [ ] `exclusive_full_budget` allocator (reservation block cases)
  - [ ] `ordered_priority` allocator (explicit ordering / test budget constraints)
- [ ] **Unit Verification:** Verify `decision_metrics_json` and baseline allocations match **37 / 37** cases in `dataset/sample_output.csv`!

---

## Milestone 3: Tool Phase, Caching & Runtime Logger
- [ ] Implement `code/logging_utils/trace_logger.py` (`request_id`, `response_id`, `model_call`, `case_complete` JSONL writer)
- [ ] Implement `code/tools/registry.py` (unified logged tool wrapper + schema definitions)
- [ ] Implement `code/tools/media_cache.py` (persistent JSON cache keyed by `media_path`)
- [ ] Implement `code/tools/media_inspector.py` & `code/agents/media_agent.py` (image + video inspection, timestamped scene log, optional `ffmpeg` frame extraction fallback)

---

## Milestone 4: Main Agent, Prompts & Post-Validation
- [ ] Implement `code/agents/prompts.py` (`<client_request>` prompt-injection boundary, output JSON instructions, test-feasibility instructions)
- [ ] Implement `code/agents/main_agent.py` (tool-calling loop, question constraint detection, allocation solver invocation, final JSON synthesis)
- [ ] Implement `code/validation/post_validator.py`:
  - [ ] Deterministic `decision_metrics_json` & `unallocated_budget_usd` enforcement
  - [ ] Eligibility, guardrail (`meets_limit == true`), scope cap, ad cap, and budget checks
  - [ ] Citation ID existence check (`evidence_refs_json`) + auto-injection/repair fallback
- [ ] Implement `code/validation/csv_writer.py` (UTF-8, LF line endings, compact single-line JSON, atomic write)
- [ ] Implement `code/main.py` CLI (`--sample` and `--full` modes, configurable concurrency, progress tracking)

---

## Milestone 5: Sample Set Validation (37 Cases)
- [ ] Run `python3 code/main.py --sample` on `dataset/sample_marketing_requests.csv`
- [ ] Inspect mismatches against `dataset/sample_output.csv` (allocations, metrics, creative recommendations, comparisons, citations, rationales)
- [ ] Verify media cache hit behavior and token usage per sample request
- [ ] Achieve target accuracy across all 37 sample cases before running the 500-case dataset

---

## Milestone 6: Evaluator & Usage Report (`code/evaluation/`)
- [ ] Implement `code/evaluation/deterministic_checks.py` (`EV-01` through `EV-07` + `SAMPLE-DIFF`)
- [ ] Implement `code/evaluation/llm_judge.py` (semantic audit of `rationale`, creative references, and test designs)
- [ ] Implement `code/logging_utils/usage_aggregator.py` -> generates `code/evaluation/usage_report.md`
- [ ] Implement `code/evaluation/main.py` -> generates `code/evaluation/evaluation.md` (1 verdict per scored `case_id`)

---

## Milestone 7: Full 500-Case Production Run & Packaging
- [ ] Run `python3 code/main.py` on `dataset/marketing_requests.csv` -> generates `output.csv` at repository root
- [ ] Run `python3 code/evaluation/main.py` -> generates `code/evaluation/evaluation.md` (500 verdicts) and `code/evaluation/usage_report.md`
- [ ] Write `code/README.md` (setup, single reproduction command, comparison & evaluation explanations, token costs & nondeterminism notes)
- [ ] Audit `output.csv` (`500` data rows, exact header, compact JSON, UTF-8 LF, no `dataset/` modifications, no secrets)
- [ ] Stage `code/` cleanly (excluding `.venv`, `__pycache__`, `.env`, caches, `dataset/`) and build + extract-test `code.zip`
- [ ] Export coding-agent sessions per `agent_trace_instructions.md` -> `agent-trace.zip`, inspect for secrets, verify `log.txt`, and build `chat_transcript.zip`
- [ ] Upload `code.zip`, `output.csv`, and `chat_transcript.zip` via browser or Orchestrate MCP and complete AI interview
