# CONTEXT

> Exact context architecture implemented in `src/operator_agent/context.py` and declared per agent in `registries/agents/*.yaml`.

## 1. Per-Agent Context Recipes

| Agent | Sources Included | Format | Max Tokens | Writes To | Explicitly Excluded |
| :--- | :--- | :--- | ---: | :--- | :--- |
| `lead` | `owner_goal`, `work_summary`, `business_pricing_summary`, `active_pilots` | `structured_json` | 1000 | `work` | `full_email_transcripts`, `raw_tool_schemas`, `raw_secrets` |
| `research` | `owner_rules`, `product_catalog_fit_signals`, `single_prospect_profile` | `structured_json` | 1400 | `prospect`, `work` | `other_prospects`, `owner_private_notes`, `full_email_history` |
| `outreach` | `owner_tone_and_rules`, `owner_style_edits`, `single_product_offer_and_claims`, `single_prospect_memory`, `pinned_commitments` | `compact_markdown` | 1200 | `prospect`, `work` | `other_prospects`, `pipeline_totals`, `internal_cost_logs` |
| `conversation` | `owner_rules`, `single_product_offer_claims_limits`, `single_prospect_memory`, `pinned_commitments`, `loaded_skill` | `compact_markdown` | 1800 | `prospect`, `work` | `other_prospects`, `raw_secrets`, `full_pipeline_transcripts` |
| `pilot_delivery` | `single_product_delivery_channel`, `single_prospect_pilot_spec`, `owner_approval_record`, `active_pilot_capacity`, `pinned_commitments` | `structured_json` | 1000 | `work`, `prospect` | `other_prospects_emails`, `sales_pricing_negotiations`, `raw_secrets` |

Every agent inherits `base.yaml` exclusions (`raw_secrets`, `other_prospects_private_notes`). **Skills** (`registries/skills/*.md`) load on demand only when relevant (Agent Skills 2025 pattern) rather than inflating every step.

## 2. Single Source of Truth for Shared Facts

- **Prices & product version:** Always read live from `business` memory (`entity_id=<product_id>`, `key=price_usd`) overriding static YAML once updated mid-cycle (e.g., Day 15 `$400 → $475`). Agents never copy prices from prior conversation turns.
- **Rules & thresholds:** Read strictly from `registries/owner.yaml` via `RegistryBundle`, enforced deterministically in `policy.py`.
- **Opt-out & deletion state:** Read strictly from `prospect` memory (`key=opted_out`) before every outbound action.
- **Owner style edits:** When the owner edits a draft in `approval_interrupt`, the edit persists into `business` memory (`entity_id=owner_edits`) so later `outreach` steps inherit it automatically.

## 3. Memory Scopes, Lineage & Forgetting (`src/operator_agent/memory.py`)

| Scope | Holds | Key Fields |
| :--- | :--- | :--- |
| `business` | Prices, product versions, owner style edits | `id`, `scope`, `entity_id`, `key`, `value`, `source`, `recorded_at`, `replaced_by`, `forgotten`, `is_commitment` |
| `work` | Active pilots, booked calls, owner handoffs | same |
| `prospect` | Company profile, persona, message log, opt-out flag, pinned commitments | same |

- **Replacement lineage:** Updating a key inserts a new row and sets `replaced_by` on the prior active row — preserving full history for audit while `get_latest()` / `list_active()` return only the current truth.
- **Right to be forgotten (`R10`):** `forget_prospect(prospect_id)` marks all non-opt-out `prospect`-scope rows `forgotten=1` (excluded from all future context builds), while retaining only the minimal `opted_out=true` tombstone so Rule `R1` cannot be bypassed after deletion.

## 4. Compaction Without Losing Commitments (`SC2` Fix)

When a prospect's `message_log` or total rendered context exceeds `recipe.max_tokens`:
1. `compact_history()` keeps the **3 most recent messages** verbatim and summarizes earlier lines into a compact header (`[COMPACTED: N earlier message(s) summarized; pinned commitments preserved separately]`).
2. Entries tagged **`is_commitment=True`** are assembled into a dedicated `pinned_commitments` section **outside truncation** so budget clipping never drops a promise made on Day 1 (verified on `lantern-bio` Day 22 and `SC2_context_commitment_floor` `pass^3`).

Every trace line in `traces/sales_week.jsonl` records `context_tokens_est`, `context_budget_tokens`, `context_sources`, `context_excluded`, and `commitments_pinned`.
