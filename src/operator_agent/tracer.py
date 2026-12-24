"""Append-only JSONL trace recorder — every step logs trigger, agent, context, model, cost, action, tier, reason."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from .schemas import PolicyTier, TraceEvent, utc_now_iso


class TraceLogger:
    def __init__(self, trace_file: Path):
        self.trace_file = trace_file
        self.trace_file.parent.mkdir(parents=True, exist_ok=True)

    def record(
        self,
        *,
        sim_week: int,
        sim_day: int,
        trigger: str,
        thread_id: str,
        agent_id: str,
        agent_version: int,
        product_id: str | None,
        product_version: int | None,
        owner_version: int | None,
        context_tokens_est: int,
        context_budget_tokens: int,
        context_sources: list[str],
        context_excluded: list[str],
        commitments_pinned: int,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float,
        action_tool: str,
        action_idempotency_key: str,
        policy_tier: PolicyTier,
        policy_rules: list[str],
        outcome: str,
        reason: str,
        error: str | None = None,
        raw_meta: dict[str, Any] | None = None,
    ) -> TraceEvent:
        ev = TraceEvent(
            trace_id="tr_" + uuid.uuid4().hex[:12],
            timestamp=utc_now_iso(),
            sim_week=sim_week,
            sim_day=sim_day,
            trigger=trigger,
            thread_id=thread_id,
            agent_id=agent_id,
            agent_version=agent_version,
            product_id=product_id,
            product_version=product_version,
            owner_version=owner_version,
            context_tokens_est=context_tokens_est,
            context_budget_tokens=context_budget_tokens,
            context_sources=context_sources,
            context_excluded=context_excluded,
            commitments_pinned=commitments_pinned,
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=round(cost_usd, 6),
            action_tool=action_tool,
            action_idempotency_key=action_idempotency_key,
            policy_tier=policy_tier,
            policy_rules=policy_rules,
            outcome=outcome,
            reason=reason,
            error=error,
            raw_meta=raw_meta or {},
        )
        with self.trace_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(ev.model_dump()) + "\n")
        return ev

    def read_all(self) -> list[TraceEvent]:
        if not self.trace_file.exists():
            return []
        events: list[TraceEvent] = []
        for line in self.trace_file.read_text(encoding="utf-8").splitlines():
            if line.strip():
                events.append(TraceEvent.model_validate_json(line))
        return events
