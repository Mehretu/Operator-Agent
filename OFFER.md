# OFFER

> Auto-generated strictly from `registries/products/*.yaml` and `registries/owner.yaml`. Never manually edited.

**Owner:** Alex Mekonnen (Founder & Owner) — Registry v1

---

## Verified Delivery Harness (`delivery-harness` v1 · status: `live`)

- **One-liner:** Turns a written spec into a gated, bot-committed, Blue-Green deployed change over Factory Contract v1.
- **Delivers:** Spec-to-release software changes with independent holdout checks, mutation proof, and zero-downtime Blue-Green cutover.
- **For whom:** Small software teams (5-40 engineers) with a backlog of well-scoped backend/workflow changes and strict auditability needs.
- **Price:** **$400 per accepted change** | **Pilot:** $900 (Paid 2-change sandbox pilot delivered via Factory Contract v1 within 5 business days.)
- **Approved discounts:** None (owner approval required per R5)
- **Capacity & lead time:** 1 concurrent pilot(s), 5-day lead time
- **Delivery channel:** `factory-contract-v1` (tools: `describe, submit_order, order_status, deliver`, SLA: 120h)

### Verified Capability Claims

| Claim ID | Claim | Evidence File | Measured | Metric |
| :--- | :--- | :--- | :--- | :--- |
| `dh-c1` | Implements Factory Contract v1 front door with Standard Webhooks HMAC-SHA256 verification, 5-minute replay window, and webhook-id/order_id/request_id idempotency. | `Harness/src/middlewares/webhook-signature.ts` | 2026-12-20 | Verified by tests/frontdoor.test.ts |
| `dh-c2` | Isolates holdout checks outside the product repo and runs pass^2 idempotency and 2-mutant checks (prompt injection and non-idempotent payout) before deployment. | `Harness/src/services/examiner.service.ts` | 2026-12-20 | 2/2 mutants caught in ledger/gates/ |
| `dh-c3` | Handled 309/309 deliveries with 0 rejections in live Run 01a29017 (score 81) across Blue-Green versions 1.0.0 and 1.1.0 at $0.021655 total delivery LLM cost ($0.000070/delivery). | `Harness/RESULTS.md` | 2026-12-20 | 309 deliveries, 0 rejected, $0.000070/delivery |
| `dh-c4` | Blocked a faulty v1.1.0 upgrade in Run 01a2916f while keeping v1.0.0 live for all 309 handled deliveries (score 80). | `Harness/ledger/gates/larkspur-pantry-01a2916f_1.1.0.json` | 2026-12-20 | v1.1.0 blocked; 309/309 served on 1.0.0 |
| `dh-c5` | Commits every product release under dedicated bot identity with [issue:ID] [run:ID] [stage:STAGE] tags and auto-generates RELEASES.md from raw ledgers. | `Harness/RELEASES.md` | 2026-12-20 | 8 verified releases recorded in ledger/releases.jsonl |
| `dh-c6` | Discloses historical failures candidly, including Run 01a28f56 (129/136 rejected prior to pre-gate fixes) and isolated mock-simulator testing vs live practice DB. | `Harness/CLAIMS.md` | 2026-12-20 | Documented in CLAIMS.md gaps 1-9 |

### What It Does NOT Do (Explicit Limits)

- Does not provide formal SMT/Z3 mathematical proof (uses Vitest, pass^2 checks, and 2 planted mutants).
- Does not auto-respawn spawned worker-host child processes across mid-shift main-process restarts.
- Examiner currently executes holdout suites against an isolated mock simulator rather than seeding live practice tickets.
- Capacity is 1 concurrent paid pilot at a time.
- Does not support desktop GUI automation, legacy COBOL/mainframe migrations, or HIPAA/SOC2 Type II production certification.

### Evidence-Backed Objection Answers

- **Who checks that the generated code didn't cheat its own tests?** — An independent Examiner generates holdout checks outside the product repo and blocks bad upgrades — in Run 01a2916f it blocked a failing v1.1.0 while keeping v1.0.0 serving all 309 deliveries. (claims: `dh-c2`, `dh-c4`)
- **Has this ever failed in real runs?** — Yes — Run 01a28f56 rejected 129/136 deliveries before we added pre-gate structural checks. After those fixes, Runs 01a29017 and 01a2916f served 309/309 with 0 rejections, and every historical miss is disclosed in CLAIMS.md. (claims: `dh-c3`, `dh-c6`)
- **Are runtime LLM costs unpredictable?** — Measured delivery LLM cost in Runs 01a29017 and 01a2916f was $0.000070 per delivery ($0.021655 for 309 deliveries), logged automatically in RESULTS.md. (claims: `dh-c3`)

## Spec Readiness Audit Sprint (`spec-audit-sprint` v1 · status: `live`)

- **One-liner:** A 48-hour fixed-fee audit that turns messy backlog specs into unambiguous, testable rules with [DEFAULT] gaps flagged.
- **Delivers:** Written rule-by-rule audit report (mold-style spec, edge-case matrix, ambiguity checklist) ready for any engineering team or delivery harness.
- **For whom:** Small product/engineering teams not yet ready for an automated delivery pilot who want clearer specs before building.
- **Price:** **$250 per audit sprint** | **Pilot:** $250 (Fixed-fee 48-hour spec audit covering up to 12 rules delivered as a versioned checklist report.)
- **Approved discounts:** None (owner approval required per R5)
- **Capacity & lead time:** 3 concurrent pilot(s), 2-day lead time
- **Delivery channel:** `async-checklist` (tools: `submit_audit, audit_status`, SLA: 48h)

### Verified Capability Claims

| Claim ID | Claim | Evidence File | Measured | Metric |
| :--- | :--- | :--- | :--- | :--- |
| `sa-c1` | Produces structured rule specifications separating verified persona citations (is_default=false) from explicit gap assumptions ([DEFAULT], is_default=true). | `Harness/src/services/mold.service.ts` | 2026-12-20 | MoldService verified in Week 2 molds/ snapshots |
| `sa-c2` | Captures complete verbatim Q&A transcripts per audit run so every rule decision traces back to its exact stakeholder answer. | `Harness/src/services/discovery.service.ts` | 2026-12-20 | Conversations stored under conversations/ |

### What It Does NOT Do (Explicit Limits)

- Audit report only — does not write, deploy, or maintain production application code.
- Scoped to 12 rules per 48-hour sprint; larger systems require separate follow-up entries.
- Does not include legal compliance certification or security penetration testing.

### Evidence-Backed Objection Answers

- **Why pay for a spec audit instead of jumping straight into a code pilot?** — It surfaces ambiguous rules and explicit [DEFAULT] assumptions before code is written, using the same MoldService citation format verified across our Week 2 runs. (claims: `sa-c1`, `sa-c2`)
