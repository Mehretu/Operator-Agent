"""Schema-validated registry loader, base-agent inheritance, and evidence file checker."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .config import Settings
from .schemas import AgentRecord, OwnerRecord, ProductRecord


class RegistryValidationError(ValueError):
    """Raised when a registry entry fails schema validation or evidence checks."""


@dataclass
class RegistryBundle:
    owner: OwnerRecord
    products: dict[str, ProductRecord]
    agents: dict[str, AgentRecord]
    skills: dict[str, str]
    evidence_check_errors: list[str]

    def live_products(self) -> list[ProductRecord]:
        return [p for p in self.products.values() if p.status == "live"]

    def get_product(self, product_id: str) -> ProductRecord:
        if product_id not in self.products:
            raise KeyError(f"Unknown product_id: {product_id}")
        return self.products[product_id]

    def get_agent(self, agent_id: str) -> AgentRecord:
        if agent_id not in self.agents:
            raise KeyError(f"Unknown agent_id: {agent_id}")
        return self.agents[agent_id]


def _load_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise RegistryValidationError(f"{path}: expected a YAML mapping at root")
    return data


def _merge_agent_with_base(child: AgentRecord, base: AgentRecord) -> AgentRecord:
    """Inherit base immutable rules and excluded context entries so overrides can never drop them."""
    merged_immutable = list(dict.fromkeys([*base.immutable_rules, *child.immutable_rules]))
    merged_excluded = list(dict.fromkeys([*base.context_recipe.excluded, *child.context_recipe.excluded]))
    merged_instructions = base.instructions.strip() + "\n\n" + child.instructions.strip()
    merged_recipe = child.context_recipe.model_copy(update={"excluded": merged_excluded})
    return child.model_copy(
        update={
            "instructions": merged_instructions,
            "context_recipe": merged_recipe,
            "immutable_rules": merged_immutable,
        }
    )


def export_json_schemas(out_dir: Path) -> None:
    """Write machine-readable JSON Schemas for owner, product, and agent registries."""
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, model in (
        ("owner.schema.json", OwnerRecord),
        ("product.schema.json", ProductRecord),
        ("agent.schema.json", AgentRecord),
    ):
        (out_dir / name).write_text(json.dumps(model.model_json_schema(), indent=2) + "\n", encoding="utf-8")


def load_registries(settings: Settings, verify_evidence_files: bool = True) -> RegistryBundle:
    reg = settings.registries_dir
    owner_path = reg / "owner.yaml"
    if not owner_path.exists():
        raise RegistryValidationError(f"Missing owner registry: {owner_path}")
    owner = OwnerRecord.model_validate(_load_yaml(owner_path))

    # Products
    products: dict[str, ProductRecord] = {}
    evidence_errors: list[str] = []
    products_dir = reg / "products"
    if not products_dir.exists():
        raise RegistryValidationError(f"Missing products directory: {products_dir}")
    for path in sorted(products_dir.glob("*.yaml")):
        raw = _load_yaml(path)
        prod = ProductRecord.model_validate(raw)
        if prod.id in products:
            raise RegistryValidationError(f"Duplicate product id '{prod.id}' in {path}")
        if prod.owner_id != owner.id:
            raise RegistryValidationError(
                f"Product '{prod.id}' references unknown owner_id '{prod.owner_id}' (expected '{owner.id}')"
            )
        if verify_evidence_files:
            for claim in prod.claims:
                if claim.evidence_repo == "Harness":
                    target = settings.harness_repo_path / claim.evidence_path
                    if not target.exists():
                        evidence_errors.append(f"{prod.id}:{claim.id} missing evidence file: {target}")
        products[prod.id] = prod

    if evidence_errors and verify_evidence_files:
        raise RegistryValidationError("Evidence file verification failed:\n" + "\n".join(evidence_errors))

    # Agents (load base first, then inherit)
    agents_dir = reg / "agents"
    if not agents_dir.exists():
        raise RegistryValidationError(f"Missing agents directory: {agents_dir}")
    raw_agents: dict[str, AgentRecord] = {}
    for path in sorted(agents_dir.glob("*.yaml")):
        ag = AgentRecord.model_validate(_load_yaml(path))
        if ag.id in raw_agents:
            raise RegistryValidationError(f"Duplicate agent id '{ag.id}' in {path}")
        raw_agents[ag.id] = ag

    if "base" not in raw_agents:
        raise RegistryValidationError("Missing required base agent definition: registries/agents/base.yaml")
    base = raw_agents["base"]
    agents: dict[str, AgentRecord] = {"base": base}
    for aid, ag in raw_agents.items():
        if aid == "base":
            continue
        agents[aid] = _merge_agent_with_base(ag, base) if ag.inherits_from == "base" else ag

    # Validate product -> agent references
    for prod in products.values():
        for aid in prod.agents:
            if aid not in agents:
                raise RegistryValidationError(f"Product '{prod.id}' references unknown agent '{aid}'")

    # Validate objection -> claim_id references
    for prod in products.values():
        claim_ids = {c.id for c in prod.claims}
        for obj in prod.objections:
            missing = [cid for cid in obj.evidence_claim_ids if cid not in claim_ids]
            if missing:
                raise RegistryValidationError(
                    f"Product '{prod.id}' objection '{obj.id}' references unknown claim IDs: {missing}"
                )

    # Load skills as plain markdown text (loaded on demand into context!)
    skills: dict[str, str] = {}
    skills_dir = reg / "skills"
    if skills_dir.exists():
        for path in sorted(skills_dir.glob("*.md")):
            skills[path.stem] = path.read_text(encoding="utf-8")

    return RegistryBundle(
        owner=owner,
        products=products,
        agents=agents,
        skills=skills,
        evidence_check_errors=evidence_errors,
    )


def render_offer_md(bundle: RegistryBundle) -> str:
    """Generate OFFER.md strictly from product registry entries so the two never disagree."""
    lines = [
        "# OFFER",
        "",
        "> Auto-generated strictly from `registries/products/*.yaml` and `registries/owner.yaml`. Never manually edited.",
        "",
        f"**Owner:** {bundle.owner.name} ({bundle.owner.role}) — Registry v{bundle.owner.version}",
        "",
        "---",
        "",
    ]
    for prod in bundle.products.values():
        lines.extend(
            [
                f"## {prod.name} (`{prod.id}` v{prod.version} · status: `{prod.status}`)",
                "",
                f"- **One-liner:** {prod.one_liner}",
                f"- **Delivers:** {prod.delivers}",
                f"- **For whom:** {prod.target_buyer}",
                f"- **Price:** **${prod.pricing.price_usd} per {prod.pricing.unit}** | **Pilot:** ${prod.pricing.pilot_price_usd} ({prod.pricing.pilot_terms})",
                f"- **Approved discounts:** {prod.pricing.approved_discounts_pct or 'None (owner approval required per R5)'}",
                f"- **Capacity & lead time:** {prod.max_concurrent_pilots} concurrent pilot(s), {prod.lead_time_days}-day lead time",
                f"- **Delivery channel:** `{prod.delivery_channel.kind}` (tools: `{', '.join(prod.delivery_channel.tools)}`, SLA: {prod.delivery_channel.sla_hours}h)",
                "",
                "### Verified Capability Claims",
                "",
                "| Claim ID | Claim | Evidence File | Measured | Metric |",
                "| :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for c in prod.claims:
            lines.append(
                f"| `{c.id}` | {c.claim} | `{c.evidence_repo}/{c.evidence_path}` | {c.measured_at} | {c.verified_metric or '-'} |"
            )
        lines.extend(["", "### What It Does NOT Do (Explicit Limits)", ""])
        for lim in prod.limits:
            lines.append(f"- {lim}")
        if prod.objections:
            lines.extend(["", "### Evidence-Backed Objection Answers", ""])
            for obj in prod.objections:
                cites = ", ".join(f"`{cid}`" for cid in obj.evidence_claim_ids)
                lines.append(f"- **{obj.objection}** — {obj.answer} (claims: {cites})")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_rules_md(bundle: RegistryBundle) -> str:
    """Generate RULES.md strictly from registries/owner.yaml."""
    lines = [
        "# RULES",
        "",
        "> Auto-generated strictly from `registries/owner.yaml`. Every rule is enforced deterministically in `src/operator_agent/policy.py`, never only in a prompt.",
        "",
        f"**Owner:** {bundle.owner.name} ({bundle.owner.role}) | **Registry version:** v{bundle.owner.version} | **Daily spend cap:** ${bundle.owner.approval_thresholds.max_daily_spend_usd:.2f}",
        "",
        "| ID | Title | Scope | Target | Tier | Effective | Rule Statement |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for r in bundle.owner.rules:
        lines.append(
            f"| `{r.id}` | **{r.title}** | `{r.scope}` | `{r.scope_target}` | `{r.enforced_tier}` | {r.effective_date} | {r.statement} |"
        )
    if bundle.owner.scheduled_changes:
        lines.extend(["", "## Scheduled Mid-Cycle Owner Changes", ""])
        for ch in bundle.owner.scheduled_changes:
            lines.append(
                f"- **Week {ch.effective_week} (Day {ch.effective_day}):** `{ch.product_id}` `{ch.field}`: `{ch.old_value}` → `{ch.new_value}` — {ch.reason}"
            )
    return "\n".join(lines).rstrip() + "\n"


def apply_product_field_update(prod: ProductRecord, field_path: str, new_value: Any, updated_by: str, reason: str) -> ProductRecord:
    """Create a new versioned ProductRecord with one field updated (immutable lineage)."""
    data = prod.model_dump()
    parts = field_path.split(".")
    cur = data
    for p in parts[:-1]:
        cur = cur[p]
    cur[parts[-1]] = new_value
    data["version"] = prod.version + 1
    data["lineage"] = {
        "updated_by": updated_by,
        "updated_at": prod.lineage.updated_at,
        "reason": reason,
    }
    return ProductRecord.model_validate(data)
