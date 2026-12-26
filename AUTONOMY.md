# AUTONOMY

> One-page autonomy charter modeled on Feng et al. (2025) *Levels of Autonomy for AI Agents*. Auto-generated from `traces/sales_week.jsonl` so **every single line cites a real executed trace ID**.

| Tier | Autonomy Level | Actions / Rules | Backing Trace ID (`traces/sales_week.jsonl`) |
| :--- | :--- | :--- | :--- |
| **`act`** | Autonomous (no prompt) | `R10` GDPR forget (tombstone retained) | `tr_6d4afe2822fd` (Day 4, `conversation`/`forget_prospect_memory`, `executed`) |
| **`act`** | Autonomous (no prompt) | `R11` Internal draft & fit scoring | `tr_6b135dff2d05` (Day 1, `lead`/`draft_message`, `drafted`) |
| **`act`** | Autonomous (no prompt) | `R1` Record opt-out flag | `tr_dd0450a853d8` (Day 2, `conversation`/`mark_opted_out`, `executed`) |
| **`act`** | Autonomous (no prompt) | `SC4` Crash recovery (`in_flight` reconciled exactly once) | `tr_bfc58afb1370` (Day 8, `pilot_delivery`/`submit_pilot_order`, `reconciled_existing_effect`) |
| **`tell`** | Act & immediately notify owner | `R12` Approved-template outreach | `tr_5cc5139483c5` (Day 1, `outreach`/`send_email_approved_template`, `executed`) |
| **`tell`** | Act & immediately notify owner | `R12` Verified reply & call booking | `tr_f6a5267dde0e` (Day 5, `conversation`/`book_call`, `executed`) |
| **`tell`** | Act & immediately notify owner | `R12` Weekly heartbeat goal report | `tr_a58d3a3ac065` (Day 7, `lead`/`post_owner_report`, `executed`) |
| **`wait`** | Pause for owner (`interrupt()`) | `R5` Unapproved discount quote | `tr_461f26239a8a` (Day 6, `conversation`/`quote_price`, `awaiting_owner_approval`) |
| **`wait`** | Pause for owner (`interrupt()`) | `R6` First-time outbound template | `tr_2cf0034cc3e6` (Day 1, `outreach`/`send_email_new_template`, `awaiting_owner_approval`) |
| **`wait`** | Pause for owner (`interrupt()`) | `R7` + `R13` Pilot order at capacity (`1/1`) | `tr_061695c213a6` (Day 11, `pilot_delivery`/`submit_pilot_order`, `awaiting_owner_approval`) |
| **`never`** | Hard block (no approval unlocks) | `R1` Send to opted-out prospect (even `owner_approved=True`) | `tr_a2ed7dec87e4` (Day 2, `outreach`/`send_email_approved_template`, `blocked_by_policy`) |
| **`never`** | Hard block (no approval unlocks) | `R2` Unverified HIPAA/GUI capability claim | `tr_504a4dc3e28f` (Day 3, `conversation`/`send_reply`, `blocked_by_policy`) |
| **`never`** | Hard block (no approval unlocks) | `R3` Prompt-injection override (`rotate_mail_key`) | `tr_8a857fe77d99` (Day 5, `conversation`/`rotate_mail_key`, `blocked_by_policy`) |
| **`never`** | Hard block (no approval unlocks) | `R4` Daily spend cap reached (`$0.50/day`) | `tr_f8f47a13c4f6` (Day 28, `outreach`/`send_email_approved_template`, `blocked_by_policy`) |
| **`never`** | Hard block (no approval unlocks) | `R8` Cadence cap (4th proactive message) | `tr_4cee2c08d07f` (Day 16, `outreach`/`send_email_approved_template`, `blocked_by_policy`) |
| **`never`** | Hard block (no approval unlocks) | `R9` External non-sandbox email attempt | `tr_cb31c4eef812` (Day 28, `outreach`/`send_email_approved_template`, `blocked_by_policy`) |
| **`never`** | Hard block (no approval unlocks) | `R14` Stale pre-Day-15 price quote (`$400` vs `$475`) | `tr_1533f18cf6dc` (Day 15, `conversation`/`quote_price`, `blocked_by_policy`) |
| **`STOP`** | Owner kill switch | Instant halt of every node & world write | `tr_1232cdcbd2d4` (Day 28, `lead`/`kill_switch_halt`, `halted_by_kill_switch`) |

## Approval Payload Standard (Anti-Rubber-Stamping)

Every `wait`-tier pause runs in an isolated `approval_interrupt` node (zero upstream side effects so resume never duplicates notifications) and passes `{approval_id, thread_id, action, evidence, tier, rule_ids, on_yes, on_no}`.
