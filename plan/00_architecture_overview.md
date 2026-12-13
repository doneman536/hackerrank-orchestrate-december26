# Architecture Overview — HackerRank Orchestrate (Dec 2026)

> **Purpose:** Detailed engineering blueprint for building, evaluating, and packaging the campaign-budget allocation agent in `code/`, aligned with [`problem_statement.md`](../problem_statement.md), [`dataset/output_json.md`](../dataset/output_json.md), [`SUBMISSION.md`](../SUBMISSION.md), and [`AGENTS.md`](../AGENTS.md).

---

## 1. Core Architectural Principle: Deterministic Core + Targeted Agent Reasoning

Across 500 scored requests in `dataset/marketing_requests.csv`, failures typically come from **math errors, cutoff leaks (`reported_on > as_of`), missed caps, or skipped edge rules in `question`**—not lack of intelligence. Therefore, the system strictly divides responsibilities:

1. **Deterministic Python / SQLite Layer** owns:
   - Loading all 8 SQLite databases into an in-memory read-only SQLite engine (`ATTACH DATABASE`).
   - Enforcing the `as_of` cutoff (`reported_on <= as_of`, `delivery_date <= as_of`).
   - Handling multi-delivery aggregation per `(scope_id, ad_id)`, `NULL` outcomes, `pending` vs `unavailable` states, `ad_limits` caps/terms, and `case_id IS NULL` peer scopes.
   - Computing exact primary metrics (`cost_per_outcome`, `max_confirmed_outcomes`, `net_value`), secondary guardrail percentages & `meets_limit` flags, baseline greedy allocations, and `unallocated_budget_usd`.
   - Post-validating every JSON field before writing `output.csv`.

2. **LLM Agent Layer (Main Orchestrator + On-Demand Media Processor)** owns:
   - Interpreting the `<client_request>` (`question` + `campaign_brief`) to detect custom rules (e.g., *full-budget mutually exclusive reservations*, *rank by net contribution per spend dollar*, *stress-test +1 return*, *use cap once*, *test feasibility / `fits_budget` / `fits_deadline`*).
   - Deciding when visual inspection of `media/` (images/videos) is required and requesting it via `inspect_media_asset`.
   - Synthesizing `creative_recommendations_json`, `comparisons_json` (`analyzed` and `proposed`), `evidence_refs_json` details, and concise, accurate `rationale`.

---

## 2. End-to-End Pipeline Flow

```text
marketing_requests.csv (500 rows) / sample_marketing_requests.csv (37 rows)
  │
  ▼
[1. Data Extraction Phase] (in-memory SQLite + file caches)
  ├── Filter reported_on <= as_of across ALL tables
  ├── Load eligible + ineligible scopes, ad_limits, deliveries, outcomes, secondary, ab_tests, video_segments
  ├── Load peer deliveries via ads.campaign_id (where case_scopes.case_id IS NULL)
  └── Build deterministic CaseMetrics & BaselineAllocation + compact CaseBundle JSON
  │
  ▼
[2. Tool & Caching Layer] (request_id / response_id logged per call)
  ├── get_campaign_brief(campaign_id)        [cached by file path]
  ├── extract_case_evidence(case_id, args)   [hierarchical scope->delivery->outcome/secondary JSON]
  ├── inspect_media_asset(media_path, goal)  [cached by media_path -> triggers Media Sub-Agent on cache miss]
  └── solve_allocation(case_id, policy)      [deterministic greedy / exclusive-block solver]
  │
  ▼
[3. Agent Phase]
  ├── Main Orchestrator Agent (reads <client_request>, calls tools, resolves question constraints, drafts plan)
  └── Media / Image & Video Processor Agent (on-demand vision/video analysis, timestamped visual log)
  │
  ▼
[4. Output & Post-Validation Phase]
  ├── Deterministic schema & math enforcement (caps, eligibility, meets_limit, budget reconciliation, citation check)
  └── Write UTF-8 LF compact JSON rows to repo-root output.csv
  │
  ▼
[5. Logger & Evaluator Phase]
  ├── Runtime JSONL Logger -> traces/*.jsonl -> token/cost aggregation -> code/evaluation/usage_report.md
  ├── Dual-layer Evaluator (deterministic SQLite checks + LLM reasoning audit) -> code/evaluation/evaluation.md
  └── Submission transcript: repo-root log.txt + agent-trace.zip -> chat_transcript.zip
```

---

## 3. Target Repository & `code/` Layout

Keep `dataset/` untouched and stage all runnable code inside `code/`:

```text
hackerrank-orchestrate-december26/
├── plan/                              # Local design docs & development tracker (excluded from code.zip)
├── log.txt                            # Append-only coding transcript per AGENTS.md (excluded from code.zip/git)
├── output.csv                         # Generated 500-row submission CSV at repository root
└── code/
    ├── README.md                      # Setup, single command to reproduce output.csv, comparison/eval/cost docs
    ├── requirements.txt               # Exact pinned Python dependencies
    ├── .env.example                   # Template ONLY (no real API keys)
    ├── main.py                        # CLI entry point: python3 code/main.py [--sample | --full]
    ├── config.py                      # Paths, model names, pricing table, cache paths, concurrency settings
    ├── db/
    │   ├── loader.py                  # In-memory SQLite connection + ATTACH all 8 dataset/*.sqlite DBs
    │   └── queries.py                 # Parameterized as_of-safe queries + peer queries + brief loader
    ├── extraction/
    │   ├── case_extractor.py          # Hierarchical CaseBundle builder + multi-delivery aggregator
    │   ├── metrics.py                 # Deterministic primary & secondary metric calculators (all 3 objectives)
    │   └── allocator.py               # Deterministic greedy & exclusive-block allocation solvers
    ├── tools/
    │   ├── registry.py                # Tool schemas, request_id/response_id wrapper, dispatch + logger hook
    │   ├── media_cache.py             # Persistent path-keyed JSON cache for media/ & campaign_briefs/
    │   └── media_inspector.py         # Sub-agent / multimodal caller for images and .mp4 videos
    ├── agents/
    │   ├── prompts.py                 # Prompt templates (<client_request> boundary, output contract, media prompt)
    │   ├── main_agent.py              # Orchestrator loop (tool execution + structured JSON synthesis)
    │   └── media_agent.py             # Dedicated Image/Video Processor agent
    ├── validation/
    │   ├── post_validator.py          # Deterministic guardrail, cap, budget, and citation verifier/repair
    │   └── csv_writer.py              # Strict UTF-8 LF compact-JSON CSV serializer matching output.csv header
    ├── logging_utils/
    │   ├── trace_logger.py            # Per-case JSONL runtime trace logger (request_id, response_id, tokens)
    │   └── usage_aggregator.py        # Computes model calls, input/output tokens, USD cost -> usage_report.md
    └── evaluation/
        ├── main.py                    # Evaluator CLI over scored/sample traces + outputs
        ├── deterministic_checks.py    # Ground-truth SQL checks (Evidence, Caps, Math, Cutoff, Schema)
        ├── llm_judge.py               # Reasoning & creative/comparison alignment checks
        ├── evaluation.md              # Generated 500-case verdicts (Evidence, Reasoning, Decision)
        └── usage_report.md            # Generated token & cost report from the final scored run
```

---

## 4. Section Index

1. [01_data_extraction_phase.md](./01_data_extraction_phase.md) — SQLite schema joins, `as_of` cutoff rules, peer data, multi-delivery aggregation, `ad_limits`, and `CaseBundle` JSON design.
2. [02_tool_phase.md](./02_tool_phase.md) — Tool specifications, argument contracts, path-keyed caching, and request/response ID wrapping.
3. [03_agent_phase.md](./03_agent_phase.md) — Main Orchestrator Agent & Image/Video Processor Sub-Agent workflows, prompts, and decision logic.
4. [04_output_and_validation_phase.md](./04_output_and_validation_phase.md) — Deterministic allocation solver, `output.csv` JSON contract, and post-validation rules.
5. [05_logger_phase.md](./05_logger_phase.md) — Runtime execution/trace logger vs `AGENTS.md` development transcript (`log.txt`).
6. [06_evaluator_phase.md](./06_evaluator_phase.md) — Deterministic + LLM-as-judge evaluator, sample regression suite (37/37), `evaluation.md`, and `usage_report.md`.
7. [development_tracker.md](./development_tracker.md) — Phase-by-phase task & milestone tracker.
