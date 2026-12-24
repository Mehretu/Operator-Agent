"""Strict Pydantic schemas for registries, memory, policy, approvals, and traces."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field

PolicyTier = Literal["act", "tell", "wait", "never"]
MemoryScope = Literal["prospect", "work", "business"]
RuleScope = Literal["business", "product", "agent"]


# ---------------------------------------------------------------------------
# Owner Registry Schema
# ---------------------------------------------------------------------------
class OwnerGoal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    title: str
    measure: str
    target_calls_booked: int = Field(ge=1)
    target_pilots_started: int = Field(ge=1)
    horizon_weeks: int = Field(ge=1)
    risk_note_threshold: float = Field(ge=0.0, le=1.0, default=0.5)


class OwnerRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^R\d+$")
    title: str
    statement: str
    owner: str
    scope: RuleScope
    scope_target: str
    enforced_tier: PolicyTier
    effective_date: str


class ApprovalThreshold(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_auto_discount_pct: int = Field(ge=0, le=100, default=0)
    max_daily_spend_usd: float = Field(gt=0.0)
    require_approval_for_templates: bool = True
    require_approval_for_pricing: bool = True
    require_approval_for_pilots: bool = True


class ScheduledChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    effective_week: int = Field(ge=1, le=4)
    effective_day: int = Field(ge=1, le=28)
    product_id: str
    field: str
    old_value: Any
    new_value: Any
    reason: str


class OwnerRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    version: int = Field(ge=1)
    name: str
    role: str
    contact_channel: str
    stand_in: str
    tone_guidelines: list[str]
    goal: OwnerGoal
    approval_thresholds: ApprovalThreshold
    rules: list[OwnerRule] = Field(min_length=10)
    scheduled_changes: list[ScheduledChange] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Product Registry Schema
# ---------------------------------------------------------------------------
class CapabilityClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    claim: str
    evidence_path: str
    evidence_repo: str = "Harness"
    measured_at: str
    verified_metric: str | None = None


class OfferPricing(BaseModel):
    model_config = ConfigDict(extra="forbid")
    unit: str
    price_usd: int = Field(ge=0)
    pilot_price_usd: int = Field(ge=0)
    pilot_terms: str
    approved_discounts_pct: list[int] = Field(default_factory=list)


class DeliveryChannelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["factory-contract-v1", "async-checklist"]
    tools: list[str]
    endpoint_env: str | None = None
    sla_hours: int = Field(ge=1)


class ObjectionAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    objection: str
    answer: str
    evidence_claim_ids: list[str] = Field(min_length=1)


class ProductLineage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    updated_by: str
    updated_at: str
    reason: str


class ProductRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    version: int = Field(ge=1)
    status: Literal["draft", "live", "paused", "retired"]
    owner_id: str
    name: str
    one_liner: str
    delivers: str
    target_buyer: str
    fit_signals: list[str] = Field(min_length=1)
    pricing: OfferPricing
    claims: list[CapabilityClaim] = Field(min_length=1)
    limits: list[str] = Field(min_length=1)
    delivery_channel: DeliveryChannelConfig
    max_concurrent_pilots: int = Field(ge=1)
    lead_time_days: int = Field(ge=1)
    objections: list[ObjectionAnswer] = Field(default_factory=list)
    agents: list[str] = Field(min_length=1)
    lineage: ProductLineage


# ---------------------------------------------------------------------------
# Agent Registry Schema (Appendix A: agents as data, run by one executor)
# ---------------------------------------------------------------------------
class ContextRecipe(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sources: list[str]
    format: Literal["structured_json", "compact_markdown"]
    max_tokens: int = Field(ge=200, le=16000)
    writes_to: list[str]
    excluded: list[str]
    keep_commitments_pinned: bool = True


class AgentBudget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str
    max_tokens_per_step: int = Field(ge=100, le=8192)
    max_cost_per_day_usd: float = Field(gt=0.0)
    max_turns: int = Field(ge=1, le=20)


class AgentRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    version: int = Field(ge=1)
    inherits_from: str | None = None
    role: str
    goal_measure: str
    instructions: str
    budget: AgentBudget
    tools: dict[str, PolicyTier]
    context_recipe: ContextRecipe
    memory_read_scopes: list[MemoryScope]
    memory_write_scopes: list[MemoryScope]
    triggers: list[str]
    skills: list[str] = Field(default_factory=list)
    evals: list[str] = Field(default_factory=list)
    immutable_rules: list[str] = Field(default_factory=list)
    lineage: ProductLineage


# ---------------------------------------------------------------------------
# Runtime Records: Memory, Approvals, Traces, Forecasts
# ---------------------------------------------------------------------------
class MemoryEntry(BaseModel):
    id: str
    scope: MemoryScope
    entity_id: str  # prospect_id, work_id, or "business"
    key: str
    value: Any
    source: str
    recorded_at: str
    replaced_by: str | None = None
    forgotten: bool = False
    is_commitment: bool = False


class ProposedAction(BaseModel):
    action_id: str
    agent_id: str
    tool: str
    target_id: str
    product_id: str | None = None
    idempotency_key: str
    payload: dict[str, Any] = Field(default_factory=dict)
    claims_referenced: list[str] = Field(default_factory=list)
    quoted_price_usd: int | None = None
    discount_pct: int = 0
    template_approved: bool = True
    owner_approved: bool = False
    reason: str = ""


class PolicyDecision(BaseModel):
    tier: PolicyTier
    rule_ids: list[str]
    reason: str
    blocked_claim_ids: list[str] = Field(default_factory=list)


class ApprovalRequest(BaseModel):
    approval_id: str
    thread_id: str
    action: ProposedAction
    evidence: str
    tier: PolicyTier
    rule_ids: list[str]
    on_yes: str
    on_no: str
    status: Literal["pending", "approved", "refused", "edited"] = "pending"
    owner_note: str | None = None
    created_at: str
    decided_at: str | None = None


class TraceEvent(BaseModel):
    trace_id: str
    timestamp: str
    sim_week: int
    sim_day: int
    trigger: str
    thread_id: str
    agent_id: str
    agent_version: int
    product_id: str | None = None
    product_version: int | None = None
    owner_version: int | None = None
    context_tokens_est: int
    context_budget_tokens: int
    context_sources: list[str]
    context_excluded: list[str]
    commitments_pinned: int = 0
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    action_tool: str
    action_idempotency_key: str
    policy_tier: PolicyTier
    policy_rules: list[str]
    outcome: str
    reason: str
    error: str | None = None
    raw_meta: dict[str, Any] = Field(default_factory=dict)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0, tzinfo=None).isoformat() + "Z"
