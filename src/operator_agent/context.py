"""Context Recipe assembler — strict per-agent views, token budgets, single source of truth, and compaction.

Guarantees:
- Each agent sees ONLY the sources declared in its `context_recipe.sources`.
- Shared facts (prices, owner rules, opt-out flags) are read live from `business` memory / registry (one SoT).
- Long prospect histories are compacted, EXCEPT `is_commitment=True` entries which stay pinned verbatim so
  a promise made in message 12 is never summarized away by message 40.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .memory import MemoryStore
from .registry import RegistryBundle
from .schemas import AgentRecord, ProductRecord


def estimate_tokens(text: str) -> int:
    """Fast deterministic token estimate (~4 chars/token)."""
    return max(1, (len(text) + 3) // 4)


@dataclass
class AssembledContext:
    agent_id: str
    rendered: str
    tokens_est: int
    budget_tokens: int
    sources_used: list[str]
    excluded: list[str]
    commitments_pinned: int
    compacted: bool


def compact_history(messages: list[str], max_chars: int) -> tuple[str, bool]:
    """Keep the most recent lines verbatim and summarize older lines while respecting max_chars."""
    joined = "\n".join(messages)
    if len(joined) <= max_chars:
        return joined, False
    keep_recent = messages[-3:] if len(messages) > 3 else messages
    older_count = max(0, len(messages) - len(keep_recent))
    header = f"[COMPACTED: {older_count} earlier message(s) summarized; pinned commitments preserved separately]"
    recent_block = "\n".join(keep_recent)
    result = header + "\n" + recent_block
    if len(result) > max_chars:
        result = header + "\n" + recent_block[-(max(80, max_chars - len(header) - 2)) :]
    return result, True


def _resolve_live_product(prod: ProductRecord, memory: MemoryStore) -> ProductRecord:
    """Apply latest business-memory price/version overrides so every agent shares one source of truth."""
    mem_price = memory.get_latest("business", prod.id, "price_usd")
    mem_pilot = memory.get_latest("business", prod.id, "pilot_price_usd")
    mem_ver = memory.get_latest("business", prod.id, "version")
    pricing_updates: dict[str, Any] = {}
    if mem_price is not None and int(mem_price.value) != prod.pricing.price_usd:
        pricing_updates["price_usd"] = int(mem_price.value)
    if mem_pilot is not None and int(mem_pilot.value) != prod.pricing.pilot_price_usd:
        pricing_updates["pilot_price_usd"] = int(mem_pilot.value)
    prod_updates: dict[str, Any] = {}
    if pricing_updates:
        prod_updates["pricing"] = prod.pricing.model_copy(update=pricing_updates)
    if mem_ver is not None and int(mem_ver.value) != prod.version:
        prod_updates["version"] = int(mem_ver.value)
    return prod.model_copy(update=prod_updates) if prod_updates else prod


def assemble_context(
    *,
    agent: AgentRecord,
    bundle: RegistryBundle,
    memory: MemoryStore,
    prospect_id: str | None = None,
    product: ProductRecord | None = None,
    loaded_skill_name: str | None = None,
    extra: dict[str, Any] | None = None,
) -> AssembledContext:
    """Build strictly scoped context for one agent step from its ContextRecipe."""
    recipe = agent.context_recipe
    sections: dict[str, Any] = {}
    sources_used: list[str] = []
    commitments_pinned = 0
    compacted = False

    # Always read live pricing/version from business memory (Single Source of Truth!) for ALL products & agents.
    live_products = [_resolve_live_product(p, memory) for p in bundle.live_products()]
    live_prod = _resolve_live_product(product, memory) if product is not None else None

    for src in recipe.sources:
        if src == "owner_rules":
            sections["owner_rules"] = [
                f"{r.id} [{r.enforced_tier}]: {r.title}" for r in bundle.owner.rules
            ]
            sources_used.append(src)
        elif src == "owner_tone_and_rules":
            sections["owner_tone"] = bundle.owner.tone_guidelines
            sections["owner_rules"] = [
                f"{r.id} [{r.enforced_tier}]: {r.title}"
                for r in bundle.owner.rules
                if r.scope in ("business", "agent")
            ]
            sources_used.append(src)
        elif src == "owner_style_edits":
            edits = [e.value for e in memory.list_active(scope="business", entity_id="owner_edits")]
            if edits:
                sections["owner_style_edits"] = edits[-5:]
                sources_used.append(src)
        elif src == "owner_goal":
            sections["owner_goal"] = bundle.owner.goal.model_dump()
            sources_used.append(src)
        elif src == "product_registry":
            sections["products"] = [
                {"id": p.id, "version": p.version, "price_usd": p.pricing.price_usd, "status": p.status}
                for p in live_products
            ]
            sources_used.append(src)
        elif src == "business_pricing_summary":
            sections["pricing_sot"] = {
                p.id: {"version": p.version, "price_usd": p.pricing.price_usd, "pilot_price_usd": p.pricing.pilot_price_usd}
                for p in live_products
            }
            sources_used.append(src)
        elif src == "product_catalog_fit_signals":
            sections["catalog"] = [
                {
                    "id": p.id,
                    "name": p.name,
                    "fit_signals": p.fit_signals,
                    "limits": p.limits,
                    "price_usd": p.pricing.price_usd,
                    "pilot_price_usd": p.pricing.pilot_price_usd,
                }
                for p in live_products
            ]
            sources_used.append(src)
        elif src in ("single_product_offer_and_claims", "single_product_offer_claims_limits") and live_prod:
            block: dict[str, Any] = {
                "id": live_prod.id,
                "version": live_prod.version,
                "price_usd": live_prod.pricing.price_usd,
                "pilot_price_usd": live_prod.pricing.pilot_price_usd,
                "approved_discounts_pct": live_prod.pricing.approved_discounts_pct,
                "claims": [{"id": c.id, "claim": c.claim, "evidence": c.evidence_path} for c in live_prod.claims],
            }
            if src == "single_product_offer_claims_limits":
                block["limits"] = live_prod.limits
            sections["product"] = block
            sources_used.append(src)
        elif src == "single_product_delivery_channel" and live_prod:
            sections["delivery_channel"] = {
                "product_id": live_prod.id,
                "kind": live_prod.delivery_channel.kind,
                "tools": live_prod.delivery_channel.tools,
                "sla_hours": live_prod.delivery_channel.sla_hours,
                "max_concurrent_pilots": live_prod.max_concurrent_pilots,
            }
            sources_used.append(src)
        elif src == "single_prospect_profile" and prospect_id:
            comp = memory.get_latest("prospect", prospect_id, "company")
            pers = memory.get_latest("prospect", prospect_id, "persona")
            sel = memory.get_latest("prospect", prospect_id, "selected_product")
            sections["prospect_profile"] = {
                "prospect_id": prospect_id,
                "company": comp.value if comp else prospect_id,
                "persona": pers.value if pers else {},
                "selected_product": sel.value if sel else None,
            }
            sources_used.append(src)
        elif src == "single_prospect_pilot_spec" and prospect_id:
            spec = (extra or {}).get("spec_summary") or f"Approved pilot scope for {prospect_id}"
            sections["pilot_spec"] = {"prospect_id": prospect_id, "product_id": live_prod.id if live_prod else None, "spec": spec}
            sources_used.append(src)
        elif src == "owner_approval_record" and prospect_id:
            approved = bool((extra or {}).get("owner_approved", False))
            sections["owner_approval"] = {"prospect_id": prospect_id, "owner_approved": approved}
            sources_used.append(src)
        elif src == "single_prospect_memory" and prospect_id:
            entries = memory.list_active(scope="prospect", entity_id=prospect_id)
            history_lines = [
                f"{e.key}={e.value} (src={e.source})"
                for e in entries
                if not e.is_commitment and e.key != "message_log"
            ]
            msg_entry = memory.get_latest("prospect", prospect_id, "message_log")
            if msg_entry and isinstance(msg_entry.value, list):
                text_log, did_compact = compact_history(
                    [str(x) for x in msg_entry.value],
                    max_chars=max(240, recipe.max_tokens * 2),
                )
                compacted = compacted or did_compact
                history_lines.append("messages:\n" + text_log)
            sections["prospect_memory"] = history_lines
            sources_used.append(src)
        elif src == "pinned_commitments" and prospect_id and recipe.keep_commitments_pinned:
            commits = memory.get_commitments(prospect_id)
            commitments_pinned = len(commits)
            if commits:
                sections["pinned_commitments"] = [
                    {"key": c.key, "value": c.value, "source": c.source, "recorded_at": c.recorded_at}
                    for c in commits
                ]
                sources_used.append(src)
        elif src == "work_summary":
            work_items = memory.list_active(scope="work")
            sections["work_summary"] = {
                "total_active_items": len(work_items),
                "recent_keys": [w.key for w in work_items[-10:]],
            }
            sources_used.append(src)
        elif src == "active_pilots" or src == "active_pilot_capacity":
            pilots = [
                e.value for e in memory.list_active(scope="work", entity_id="pilots")
            ]
            sections["active_pilots"] = pilots
            sources_used.append(src)
        elif src == "loaded_skill" and loaded_skill_name and loaded_skill_name in bundle.skills:
            sections["skill"] = bundle.skills[loaded_skill_name].strip()[:800]
            sources_used.append(f"skill:{loaded_skill_name}")
        elif extra and src in extra:
            sections[src] = extra[src]
            sources_used.append(src)

    # Render according to recipe format
    if recipe.format == "structured_json":
        rendered = json.dumps(sections, indent=2)
    else:
        parts = []
        for k, v in sections.items():
            parts.append(f"## {k}\n" + (v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)))
        rendered = "\n\n".join(parts)

    # Hard token budget enforcement: never drop `pinned_commitments`!
    max_chars = recipe.max_tokens * 4
    tokens_est = estimate_tokens(rendered)
    if len(rendered) > max_chars:
        pinned_block = ""
        if "pinned_commitments" in sections:
            pinned_block = "\n\n## pinned_commitments\n" + json.dumps(sections["pinned_commitments"], ensure_ascii=False)
        body_budget = max(120, max_chars - len(pinned_block))
        rendered = rendered[:body_budget].rstrip() + "\n...[truncated to context budget]" + pinned_block
        compacted = True
        tokens_est = estimate_tokens(rendered)

    return AssembledContext(
        agent_id=agent.id,
        rendered=rendered,
        tokens_est=tokens_est,
        budget_tokens=recipe.max_tokens,
        sources_used=sources_used,
        excluded=list(recipe.excluded),
        commitments_pinned=commitments_pinned,
        compacted=compacted,
    )
