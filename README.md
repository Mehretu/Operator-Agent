# Operator Agent (TRP2 Week 3)

A **persistent, multi-agent operator system** built with **Python 3.13 + LangGraph (`SqliteSaver`, `durability="sync"`)** that turns our Week 2 Verified Delivery Harness (and any additional product registered as YAML data) into an autonomous, policy-gated sales & pilot delivery engine.

## Quick Start

```bash
# Install dependencies (requires uv)
uv sync --python 3.13 --extra dev

# 1. Validate owner, product, and agent registries (+ verify Harness evidence files exist on disk)
.venv/bin/operator-agent validate-registries

# 2. Export machine-readable JSON Schemas under schemas/
.venv/bin/operator-agent export-schemas

# 3. Run the compressed 4-week sales cycle across 32 synthetic prospect teams
.venv/bin/operator-agent run-week

# 4. Run pass^3 eval suite (includes executed v1-naive BEFORE vs v2-hardened AFTER for SC1–SC4)
.venv/bin/operator-agent eval -k 3

# 5. Regenerate OFFER.md, RULES.md, RESULTS.md, and FAILURES.md strictly from raw artifacts
.venv/bin/operator-agent generate-docs

# 6. Run full pytest verification suite
.venv/bin/pytest -v

# 7. Start the Sim Hours Operator Contract v1 HTTP front door (port 8788)
.venv/bin/operator-agent serve --port 8788
```

## Framework, Checkpointer & Models

- **Orchestration framework:** **LangGraph** (`langgraph>=0.3`, `StateGraph`, `interrupt()`, `Command(resume=...)`).
- **Persistence backend:** **SQLite WAL** (`langgraph-checkpoint-sqlite` `SqliteSaver` with `durability="sync"` for local/single-container runs; designed to swap to `PostgresSaver` for horizontally scaled multi-worker deployments).
- **LLM routing (`.env.example`):** Defaults to `OPERATOR_LLM_MODE=offline` (zero-cost deterministic drafting for reproducible tests/evals). When `OPENROUTER_API_KEY` or `GEMINI_API_KEY(_1..10)` are set with `OPERATOR_LLM_MODE=auto|live`, routes through OpenRouter (`google/gemini-2.5-flash-lite` primary, `openai/gpt-4o-mini` fallback) with multi-key Gemini rotation and a hard `SIMHOURS_BUDGET_USD` guard.

## Repository Map

- `registries/` — Single source of truth YAML records (`owner.yaml`, `products/`, `agents/`, `skills/`).
- `schemas/` — Exported Pydantic JSON Schemas (`owner`, `product`, `agent`).
- `OFFER.md` & `RULES.md` — Auto-generated from `registries/` so docs never drift from runtime data.
- `ARCHITECTURE.md` — 2-page system design, split rationale, persistence, policy tiers, and registry extensibility.
- `CONTEXT.md` — Per-agent context recipes, token budgets, memory scopes, and commitment-preserving compaction.
- `AUTONOMY.md` — 1-page autonomy boundaries (Feng et al. 2025) backed by trace files.
- `market/` — 32 synthetic prospect teams (including bad/edge actors) and scripted owner behavior.
- `memory/` — End-of-week memory snapshots (`week_1.json`..`week_4.json`).
- `traces/` — Append-only JSONL traces (`sales_week.jsonl`).
- `evals/` — Raw 4-week summary & `pass^k` eval results (`eval_results_v2.json`).
- `FAILURES.md`, `RESULTS.md`, `CLAIMS.md` — Auto-calculated results, SC1–SC4 before/after table, and honest gap disclosures.

## Attribution & Original Work

- **Libraries & frameworks reused:** `langgraph`, `langgraph-checkpoint-sqlite` (orchestration, `SqliteSaver`, `interrupt`), `pydantic` (schema validation), `pyyaml`, `fastapi`, `uvicorn`, `httpx`, `pytest`.
- **Conceptual patterns referenced:** TRP2 Week 3 Session 1 tutorial (*Persistent Agents: Checkpoints, Approvals & Exactly-Once*), LangGraph persistence/interrupts docs, Agent Skills (2025), and Feng et al. (2025) levels of autonomy.
- **Our own code:** All files under `src/operator_agent/`, `registries/`, `market/`, and `tests/`, plus the Week 2 evidence artifacts cited in `registries/products/delivery-harness.yaml` (stored read-only in sibling `../Harness`).
