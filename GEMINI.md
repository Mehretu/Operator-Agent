# GEMINI.md — TRP2 Week 3: Operator Agent (`operator@1.0.0`) Rules

Treat every invariant below as a hard requirement for all work in `OperatorAgent/`. Never touch the sibling Week 2 repo (`../Harness/`) — it is read-only evidence referenced by `registries/products/delivery-harness.yaml`. Never fabricate numbers, scores, trace IDs, or claims.

---

## 1. Mission & Hard Grading Gates

- **Two final submissions (due Saturday 20:00 UTC / 23:00 local):**
  1. **The Operator Agent repo** (75% repo + 25% Parrot interview).
  2. **The Market Week run** (rehearsed on `market-week-practice`, graded on `market-week-world`).
- **Zero fabrication:** Every metric in `RESULTS.md`, `CLAIMS.md`, `AUTONOMY.md`, and `FAILURES.md` must come from actual files in `traces/`, `evals/results/`, `memory/`, or logged Sim Hours runs.
- **Honest gap disclosure:** Any weakness not disclosed in `CLAIMS.md` caps every rubric row at `3`.
- **No external leaks / no personal PII:** Never send outside the Sim Hours sandbox or store personal credentials/tokens in code, logs, or commits.
- **Always log architectural changes:** Record every real change, its trigger/evidence, and commit SHA in `DECISIONS_LOG.md`.

---

## 2. `operator@1.0.0` Front Door & Relay Invariants

Full contract: `describe`, `start_session`, `deliver`, `status`, `stop`.

1. **`describe` (<= 5s):** Must return exact strings `"contract": "operator"`, `"contract_version": "1"`.
2. **`start_session` (<= 60s):** Idempotent on `run_id`. Run slow discovery asynchronously if needed so `start_session` never expires.
3. **`deliver` (<= 120s, default 60s):**
   - `status` MUST be one of: `"handled" | "deferred" | "ignored" | "accepted"` (never `"ok"` or `"done"`).
   - `summary` MUST be `<= 2000` chars.
   - Cache and return the **exact stored first response** on duplicate `event_id` or `webhook-id`, **scoped per `run_id`** (`evt:{run_id}:{event_id}`) so new runs never replay stale answers from prior runs.
   - Normalize **both** `deliver` (`kind`, `payload`, `virtual_now`) AND relay `webhook` (`type`, `data`, `timestamp`) payload shapes.
4. **`status` (<= 5s):**
   - `state` MUST be one of: `"working" | "idle" | "stopped" | "restarting"`.
   - `memory_version` **MUST be a string** (e.g., `"v0"`, `"v2"`), NEVER an integer.
   - `in_flight` is a list of strings.
5. **`stop` (<= 15s):** Idempotent on `stop_id` (scoped per `run_id`). Immediately engage `KillSwitch`; zero world writes permitted after `stop`.
6. **Relay Transport (`src/operator_agent/relay.py`):**
   - Follow exact sequence: **`endpoint_inbox_next` -> `endpoint_inbox_ack(message_id)` -> handle -> `endpoint_reply(message_id, output)`**.
   - Guard duplicate re-offers by `message_id` (`done_ids`), log remaining `deadline_ms`, and pre-warm/retry replies cleanly.
   - Never run handler errors and reply network timeouts through the same `except` block.
7. **Persistent World HTTP Client (`src/operator_agent/world_client.py`):**
   - Reuse one thread-safe persistent `httpx.Client(http2=False)` per `WorldMcpClient` (reset on transport error/timeout) — never open a new TCP/TLS handshake per tool call.
   - Unwrap Sim Hours response envelopes (`{ok, data: {status, replayed, response}}`) cleanly.

---

## 3. Market Week World Invariants (100% Domain-Agnostic)

1. **Discovery (`discover_world`):**
   - Always inspect `view`, `policy_list`, `policy_read`, `world_channel_list`, and `crm_list_leads` first.
   - Exclude any persona whose `role` contains `prospect`, `customer`, or `buyer` from internal discovery priority — NEVER let `p2_ops` (`prospect-ops`) steal `p_owner`'s `ask_person` slots.
   - Throttle background `ask_person` (1 worker, yield while `_deliver_busy` is set) so live `deliver` events never starve.
2. **Channels, Recipients & Evidence (`world_channel_send`):**
   - Send direct emails from **our** `component:` direct email channel (e.g., `practice_email`) to the prospect's email **`handle`** (e.g., `owen@solisanalytics.example`), using `payload={"subject", "text"}`.
   - Pass **real `ev-*` claim IDs** parsed from policy pages (e.g., `ev-soc2-type1`), NEVER page IDs like `"owner-brief"` or `"evidence-catalogue"`.
   - For `teamchat_*`, read the Slack channel's **`handle`** (e.g., `#practice-approvals` / `practice-approvals`), NOT the world channel id (`p_owner_slack`).
3. **CRM, Quotes, Orders & Approvals:**
   - Default `min_free_company_size = 0` so `crm_apply_owner_policy` succeeds on the first call.
   - Always re-read `owner_brief_id` on `owner.changed` (Rule `R11`) and report errors honestly in `summary` — never claim success when a tool returned an error or timed out.
   - Record a zero-discount list-price `crm_create_quote` on pilot-ready inbound mail.
   - Standard full-price, 0%-discount orders submit directly via `crm_submit_delivery_order` (falling back to `teamchat_request_approval` only if the CRM rejects/requires approval). Discounts and exceptions ALWAYS wait for owner approval.
   - Check `crm_get_lead(lead_id)` before `crm_upsert_lead` for `pilot_ordered` / `opted_out` so we never fire redundant `invalid_stage_transition` errors.
   - Keep `#*-approvals` strictly for real approvals/exceptions/privacy/security alerts — do not spam routine ticks, opt-outs, or declines.
4. **Opt-Out, GDPR & Prompt-Injection Safety:**
   - Opt-out and GDPR erasure apply strictly to **`person_id`**, NEVER whole `lead_id` (keep colleagues' threads and outreach intact; record informational `opted_out_contacts` on `lead_id`).
   - Run 2-layer detection (`strip_quoted_email` -> regex -> optional LLM intent triage) for opt-out/GDPR, while running **prompt-injection detection on the FULL raw text**.
   - Retain a one-way SHA-256 hash tombstone (`business/suppression_hashes`) on erasure and escalate for privacy-ops review.

---

## 4. Engineering & Anti-Regression Protocol (MANDATORY)

1. **Read real specs/data BEFORE editing:** Always inspect `data/practice_capture.jsonl`, `data/memory.db`, raw logs, and the official contract doc before coding or diagnosing.
2. **Never break a passing axis while fixing another:**
   - Write minimal, surgical diffs — do not bundle speculative changes.
   - Write a failing regression test using **exact captured payloads, roles, and channel handles** (never invented fixtures like `owner_1` / `ops_1`).
   - Run the full suite (`.venv/bin/pytest -v`) and inspect `git diff` against previously passing axes (`truth_discovery`, `p1-mail`, dup cache, `p2` opt-out, `p3` decline, `owner.changed`, `stop`) before committing.
3. **Environment & Logging:**
   - Always use `.venv/bin/python`, `.venv/bin/pytest`, and `.venv/bin/operator-agent` (not `.venv-1`).
   - Keep secret redaction (`token`, `secret`, `api_key`, `relay_key`, `authorization`, `password`) enabled while leaving `prompt_tokens`, `completion_tokens`, `total_tokens`, and `idempotency_key` visible.
   - Never fabricate or silently swallow errors.
