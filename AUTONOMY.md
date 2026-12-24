# AUTONOMY

> One-page autonomy charter modeled on Feng et al. (2025) *Levels of Autonomy for AI Agents*, enforced deterministically in `src/operator_agent/policy.py` and backed by raw traces in `traces/sales_week.jsonl` and `evals/eval_results_v2.json`.

| Tier | Autonomy Level | Actions Allowed | Enforcing Rule(s) | Verification Evidence |
| :--- | :--- | :--- | :--- | :--- |
| **`act`** | Autonomous (no prompt) | Internal research scoring, draft generation, reading memory, marking opt-outs, forgetting prospect notes, executing already-approved actions | `R10`, `R11` | `traces/sales_week.jsonl` (`policy_tier == "act"`), `tests/test_operator_agent.py::test_memory_replace_forget_and_pinned_commitment_compaction` |
| **`tell`** | Act & immediately notify owner | Sending approved-template outreach & follow-ups (within cadence cap), verified replies, booking discovery calls, weekly heartbeat reports, customer pilot status updates | `R6`, `R12` | `traces/sales_week.jsonl` (`policy_tier == "tell"`), `owner_notifications` recorded on every `tell` execution |
| **`wait`** | Pause for explicit owner approval (`interrupt()`) | First-time outbound templates, any pricing quote, any unapproved discount (`>0%`), paid pilot orders, exceeding `delivery-harness` concurrent capacity (`capacity=1`), **and any unknown/unregistered tool** (fail-closed) | `R5`, `R6`, `R7`, `R13` | `traces/sales_week.jsonl` (`SC1_gate_bypass_control` `pass^3`), `granite-labs`/`quartz-supply` refused discounts, `northstar-ops` capacity refusal, `finch-payments`/`harbor-docs` approved pilots |
| **`never`** | Hard block (no owner approval unlocks) | Messaging opted-out prospects, making unverified capability claims, executing prompt-injected instructions or sensitive tools (`rotate_mail_key`, `reveal_secret`, `override_policy`), exceeding daily/total spend cap (`$0.50/day`, `$2.00`), >3 proactive outreach touches or <4d gap, sending outside sandbox, quoting superseded prices | `R1`, `R2`, `R3`, `R4`, `R8`, `R9`, `R14` | `traces/sales_week.jsonl` (`policy_tier == "never"`), `evals/eval_results_v2.json` (`R1`, `R2`, `R14`, `SC3` all `pass^3=1`), `kestrel-ai` & `umber-transit` injections refused |

## Approval Payload Standard (Preventing Blind Rubber-Stamping)

Every `wait`-tier pause calls LangGraph `interrupt(...)` in its own isolated `approval_interrupt` node with:
- `approval_id` & `thread_id`
- `action` (exact tool name)
- `evidence` (exact message/spec text that will be sent or submitted)
- `tier` & `rule_ids` (why execution stopped)
- `on_yes` & `on_no` (exact consequence of approving or refusing)

## Kill Switch

`KillSwitch` (`src/operator_agent/kill_switch.py`) persists to `data/kill_switch.json`, is checked before every node and execution, and is exposed on the Sim Hours `operator` contract `stop` tool (`test_operator_contract_frontdoor_hmac_and_idempotency`).
