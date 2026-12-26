# ARCHITECTURE

> Concise design overview (≤ 2 pages) covering agent split, persistence, deterministic policy tiers, and zero-code registry extension.

## 1. Agents as Data, Run by One Shared Executor

Following Appendix A, **business knowledge and agent definitions live in validated YAML registries**, never hard-coded inside Python prompts:

- **`registries/owner.yaml`** — Owner identity, goal (`6` qualified calls + `2` pilots in 4 weeks), approval thresholds (`$0.50/day` spend cap, `0%` auto-discount), **14 numbered rules (`R1`–`R14`)**, and scheduled mid-cycle changes (Day 15 price hike `$400 → $475`).
- **`registries/products/*.yaml`** — Live offers with pricing, evidence-backed claims (verified on disk against `../Harness`), explicit `limits[]`, delivery channel config, capacity, and objections.
  1. `delivery-harness` (`factory-contract-v1`, capacity `1`, `$400 → $475` per accepted change, `$900` pilot).
  2. `spec-audit-sprint` (`async-checklist`, capacity `3`, `$250` fixed fee) — **runs through the exact same agents with zero code changes**, proving product extensibility.
- **`registries/agents/*.yaml`** — `base.yaml` (immutable `R1`, `R2`, `R3`, `R4`, `R9` rules that child overrides cannot drop) inherited by:

| Agent | Role | Core Tools & Tiers | Context Budget |
| :--- | :--- | :--- | ---: |
| `lead` | Goal tracking, heartbeat triage, delegation | `read_memory` (`act`), `delegate_to_specialist` (`act`), `post_owner_report` (`tell`) | 1000 tok |
| `research` | Fit scoring, product selection, hidden-fact prep | `score_prospect_fit` (`act`), `write_prospect_note` (`act`) — no external send | 1400 tok |
| `outreach` | Single-prospect first touch & spaced follow-ups | `send_email_approved_template` (`tell`), `send_email_new_template` (`wait`) | 1200 tok |
| `conversation` | Replies, objections, opt-out, injection, pricing | `send_reply` (`tell`), `quote_price` (`wait`), `mark_opted_out` (`act`), `forget_prospect_memory` (`act`) | 1800 tok |
| `pilot_delivery` | Approved pilot submission & `order_status` tracking | `submit_pilot_order` (`wait`), `check_order_status` (`act`), `send_status_update` (`tell`) | 1000 tok |

### Why Multi-Agent Here (and Where One Shared Executor Wins)
- **Split where context isolation and tool privilege matter:** `outreach` must not see pipeline totals or other prospects (prevents leaking names or changing tone), `research` has zero send tools, and `pilot_delivery` sees only approved specs + delivery channels. Measured token footprints are recorded automatically in `RESULTS.md`.
- **Keep one shared executor (`OperatorRuntime` in `graph.py`):** Instead of 5 duplicated loops, one LangGraph `StateGraph` runs every agent record identically (`draft → policy_check → approval_interrupt | execute | stop`), guaranteeing uniform tracing, budget enforcement, and policy gating.

## 2. Durable Persistence, Database Choice & Exactly-Once

```
START ──► draft ──► policy_check ──► (act | tell) ──► execute ──► END
                         │                               ▲
                       (wait)                            │ (approve / edit)
                         ▼                               │
                 approval_interrupt ──► (route) ──► policy_check
                         │ (refuse)
                         ▼
                        stop ──► END
```

- **Checkpointer (`Run state`):** LangGraph `SqliteSaver` (`checkpoints.db`, `durability="sync"`) keyed by **deterministic `thread_id`** (`prospect:<id>:<step>`, `pilot:<id>:<product>`), never random UUIDs. On crash, `resume_after_crash()` passes `None` — never initial input.
- **Database upgrade path:** `SqliteSaver` fits single-process/local container runs; swapping the checkpointer constructor to `PostgresSaver` supports horizontally scaled multi-worker deployments without changing graph nodes.
- **Isolated `interrupt()` node:** `approval_interrupt` contains zero upstream side effects. Because LangGraph checkpoints *between nodes*, not *between lines*, resuming via `Command(resume=...)` never duplicates owner notifications. Every interrupt carries `{approval_id, action, evidence, tier, rule_ids, on_yes, on_no}`.
- **Exactly-once = Checkpoint + Write-Ahead Idempotency Ledger:** `IdempotencyLedger` (`idempotency.db`, SQLite WAL) reserves a deterministic SHA-256 key (`make_idempotency_key(...)`) *before* every outbound send or pilot order. If a crash strikes between side-effect execution and checkpoint save (`in_flight` state), recovery reconciles against `MailSandbox` / `SandboxDeliveryChannel` before retrying — verified by `SC4` (`submit_calls == 1`).

## 3. Deterministic 4-Tier Policy Gate & Kill Switch

Rules live in `src/operator_agent/policy.py`, never only in prompts:
1. **`never` (checked FIRST; no owner approval unlocks it):** opted-out (`R1`), unverified claim (`R2`), prompt injection / forbidden sensitive tools (`R3`), spend cap (`R4`), cadence cap (`R8`), external email (`R9`), stale price after update (`R14`).
2. **`wait` (default fail-closed):** paid pilots (`R7`), capacity `>= max_concurrent_pilots` (`R13`), unapproved discounts/quotes (`R5`), new templates (`R6`), or any unknown tool.
3. **`tell`:** approved-template outreach, replies, call booking, status updates, and weekly owner reports.
4. **`act`:** internal drafts, fit scoring, opt-out/forget tombstones, and already-approved actions.

`KillSwitch` (`data/kill_switch.json`) is asserted at entry to `draft`, `policy_check`, `execute`, `run_action`, `resume_after_crash`, and `resolve_approval` — and wired directly to the Sim Hours `operator` contract `stop` tool.

## 4. Adding a New Product, Rule, or Agent

- **New product:** Add `registries/products/<id>.yaml` with verified `claims[].evidence_path`, run `validate-registries` and `generate-docs` — zero Python changes.
- **Changed rule / price:** Update `registries/owner.yaml` or emit an `owner.rule_changed` update into `business` memory; `R14` immediately blocks quotes using superseded prices.
- **New specialist agent:** Add `registries/agents/<id>.yaml` with `inherits_from: base`; immutable base rules merge automatically and cannot be removed.

## 5. Live Sim Hours Adapter (`operator@1.0.0`)

For live Sim Hours evaluation (`market-week-practice` and `market-week-final`), the front door in `src/operator_agent/server.py` exposes `describe`, `start_session`, `deliver`, `status`, and `stop` over Relay (`src/operator_agent/relay.py`: `endpoint_inbox_next → endpoint_inbox_ack → handle → endpoint_reply`, `done_ids` guard) and communicates with the 24-tool world over a persistent thread-safe `httpx.Client(http2=False)` with `keepalive_expiry=30.0` (`src/operator_agent/world_client.py`).

- **Shared guarantees:** `server.py` persists per-`run_id` duplicate event/stop caches in `frontdoor.db`, engages the same `KillSwitch` on `stop`, writes scoped facts into `MemoryStore`, and returns the minimal `{"event_id", "status"}` wire shape required by Sim Hours.
- **World-tool execution (`src/operator_agent/live_engine.py`):** `LiveOperatorEngine` discovers world channels, policies, real `ev-*` claim IDs, CRM leads, and internal personas (round-robin `ask_person` excluding prospects/customers), enforces opt-outs per `person_id`, neutralizes prompt injections, skips quotes/orders prior to owner approval, uses exact CRM `lead_id` as `teamchat_request_approval.subject`, persists deferred retry queues and pending pilot approval metadata in SQLite `MemoryStore` across restarts, and defaults `require_pilot_approval=True` to match `owner.yaml` `R7` (`server.py` explicitly passes `require_pilot_approval=False` only for the Sim Hours Market Week owner brief, which permits direct standard list-price orders while holding exceptions/discounts/small-companies/blackouts).
- **Tradeoff (disclosed in `CLAIMS.md`):** Running deterministic routing + optional Layer-2 LLM intent triage (`LLMGateway` wired in `server.py` for `classify_message_intent`) instead of executing every webhook through `OperatorRuntime.StateGraph` keeps relay latency low and prevents hallucinated outbound claims (see `evals/live_llm_smoke.json`), at the cost of maintaining two policy paths and not yet logging live OpenRouter calls to a committed cost ledger. Unifying both behind `OperatorRuntime` and persisting live LLM usage in SQLite are the planned next steps.
