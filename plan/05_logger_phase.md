# Phase 5: Logger Phase

> **Goal:** Maintain **two distinct, clean logging systems** required by the challenge: (1) an automated **Runtime Execution & Token Logger** inside `code/` for evaluation and cost reporting, and (2) the **Development Transcript (`log.txt`) + Coding Traces** at repository root per [`AGENTS.md`](../AGENTS.md) and [`SUBMISSION.md`](../SUBMISSION.md).

---

## 1. Track A — Runtime Execution & Tool Logger (`code/logging_utils/`)

This logger records every action your **campaign agent** takes while processing the 37 sample or 500 scored requests.

### 1.1 Per-Case Trace File (`code/traces/run_<timestamp>.jsonl`)
Write one structured JSON record per event (thread-safe / async-safe file lock if processing cases concurrently):

```json
{
  "run_id": "run_20261213_140000",
  "case_id": "case_19",
  "event_type": "tool_call",
  "request_id": "req_case_19_002",
  "response_id": "res_case_19_002",
  "timestamp_utc": "2026-12-13T08:30:01Z",
  "tool_name": "extract_case_evidence",
  "tool_args": {"case_id": "case_19", "extra_data": [], "include_ineligible": true},
  "cache_hit": false,
  "source_ids_returned": ["scope_74", "scope_28", "delivery_302", "outcome-report_604", "secondary-report_337"],
  "latency_ms": 14.2,
  "error": null
}
```

### 1.2 LLM Call & Token Event Schema
Every LLM invocation (Main Agent, Media Processor Agent, or LLM-Judge Evaluator) emits a `model_call` event:

```json
{
  "run_id": "run_20261213_140000",
  "case_id": "case_19",
  "event_type": "model_call",
  "agent_role": "main_orchestrator",
  "provider": "<provider>",
  "model": "<model_name>",
  "request_id": "llm_case_19_001",
  "input_tokens": 1850,
  "cached_input_tokens": 900,
  "output_tokens": 410,
  "estimated_cost_usd": 0.0024,
  "latency_ms": 1620
}
```

### 1.3 Validation & Final Decision Event Schema
Emit a `case_complete` event per `case_id` recording:
* `validation_passed`: `true` / `false`
* `repairs_applied`: list of deterministic post-validation fixes (if any)
* `final_allocations`, `unallocated_budget_usd`, `cited_source_ids`
* Total per-case latency & tokens.

### 1.4 Usage Report Generator (`code/logging_utils/usage_aggregator.py`)
Reads the final full-dataset (`500` requests) JSONL trace and generates **`code/evaluation/usage_report.md`** satisfying every requirement in [`problem_statement.md`](../problem_statement.md#token-usage-and-cost-analysis):
* Model providers and exact model names used
* Number of model calls per model and overall
* Input token counts, output token counts, total tokens
* Average tokens per request (`total_tokens / 500`)
* Estimated total USD cost and average cost per request (`total_cost / 500`)
* Per-model breakdown table + cache hit savings summary (`media_cache` & brief cache)
* **Security check:** Strip any API keys, credentials, or auth headers before writing traces or reports.

*(Note: `code.zip` also requires the **scored agent traces** per `README.md` / `SUBMISSION.md`, so store the sanitized `traces/scored_run.jsonl` inside `code/traces/` so it is included in `code.zip`!)*

---

## 2. Track B — Development Transcript (`log.txt` & `chat_transcript.zip`)

Do **not** mix runtime campaign-agent logs with `log.txt`:
* **`log.txt`** sits at the repository root beside `AGENTS.md` (append-only, UTF-8, LF line endings).
* Every development turn follows the exact 4-label format (`User Prompt:`, `Agent Response Summary:`, `Actions:`, `Context:`) with `SESSION START` at the top and clear markers for any summaries, omissions, or redactions.
* At submission time, export coding-agent sessions per [`agent_trace_instructions.md`](../agent_trace_instructions.md) into `agent-trace.zip`, inspect for secrets, and package `log.txt` + `agent-trace.zip` at the root of `chat_transcript.zip`.
* Keep `log.txt`, `agent-trace/`, `agent-trace.zip`, `chat_transcript.zip`, and `output.csv` out of version control (`.gitignore` / staging hygiene).
