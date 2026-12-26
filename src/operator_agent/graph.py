"""Durable LangGraph workflow with SqliteSaver (durability='sync'), isolated interrupt() node, and exactly-once execute.

Follows Session 1 slides directly:
- Deterministic thread_id (`prospect:<id>` or `pilot:<id>`), never random UUIDs.
- Crash recovery resumes with `graph.invoke(None, config)` — NOT the initial input.
- `interrupt()` lives alone in its own node (`approval_interrupt`), so resuming never duplicates upstream notifications!
- Every side effect uses a deterministic idempotency key + SQLite WAL write-ahead ledger.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from .context import assemble_context
from .delivery_channel import MailSandbox, SandboxDeliveryChannel
from .idempotency import IdempotencyLedger
from .kill_switch import KillSwitch, KillSwitchEngagedError
from .llm import LLMGateway
from .memory import MemoryStore
from .policy import decide_tier
from .registry import RegistryBundle
from .schemas import ApprovalRequest, ProposedAction, utc_now_iso
from .tracer import TraceLogger


class CrashInjectedError(RuntimeError):
    """Simulated process death used in crash-and-resume persistence proofs."""


class OperatorFlowState(TypedDict, total=False):
    thread_id: str
    trigger: str
    sim_week: int
    sim_day: int
    agent_id: str
    prospect_id: str
    product_id: str
    draft_text: str
    draft_count: int
    action: dict[str, Any]
    policy_tier: str
    policy_rules: list[str]
    policy_reason: str
    owner_decision: str | None  # "approve" | "refuse" | "edit"
    owner_edited_text: str | None
    approval_payload: dict[str, Any] | None
    executed: bool
    result: dict[str, Any]


class OperatorRuntime:
    """Single shared executor wrapping LangGraph StateGraph + SqliteSaver + Policy + Memory + Idempotency."""

    def __init__(
        self,
        *,
        bundle: RegistryBundle,
        memory: MemoryStore,
        idempotency: IdempotencyLedger,
        kill_switch: KillSwitch,
        tracer: TraceLogger,
        llm: LLMGateway,
        mail: MailSandbox,
        delivery: SandboxDeliveryChannel,
        checkpoint_db: Path,
    ) -> None:
        self.bundle = bundle
        self.memory = memory
        self.idempotency = idempotency
        self.kill_switch = kill_switch
        self.tracer = tracer
        self.llm = llm
        self.mail = mail
        self.delivery = delivery
        self.checkpoint_db = checkpoint_db
        checkpoint_db.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(checkpoint_db), check_same_thread=False)
        self.checkpointer = SqliteSaver(self.conn)
        self.pending_approvals: dict[str, ApprovalRequest] = {}
        self.owner_notifications: list[dict[str, Any]] = []
        self.crash_points_armed: set[str] = set()
        self.graph = self._build_graph()

    def _build_graph(self):
        builder = StateGraph(OperatorFlowState)
        builder.add_node("draft", self._node_draft)
        builder.add_node("policy_check", self._node_policy_check)
        builder.add_node("approval_interrupt", self._node_approval_interrupt)
        builder.add_node("execute", self._node_execute)
        builder.add_node("stop", self._node_stop)

        builder.add_edge(START, "draft")
        builder.add_edge("draft", "policy_check")
        builder.add_conditional_edges(
            "policy_check",
            self._route_after_policy,
            {
                "execute": "execute",
                "wait": "approval_interrupt",
                "stop": "stop",
            },
        )
        builder.add_conditional_edges(
            "approval_interrupt",
            self._route_after_approval,
            {
                "policy_check": "policy_check",
                "stop": "stop",
            },
        )
        builder.add_edge("execute", END)
        builder.add_edge("stop", END)
        return builder.compile(checkpointer=self.checkpointer)

    def _node_draft(self, state: OperatorFlowState) -> dict[str, Any]:
        self.kill_switch.assert_clear()
        agent = self.bundle.get_agent(state["agent_id"])
        product = self.bundle.get_product(state["product_id"]) if state.get("product_id") else None
        action = ProposedAction.model_validate(state["action"])
        fallback_text = action.payload.get("body", action.reason or f"Action {action.tool} for {state['prospect_id']}")

        ctx = assemble_context(
            agent=agent,
            bundle=self.bundle,
            memory=self.memory,
            prospect_id=state.get("prospect_id"),
            product=product,
            loaded_skill_name=action.payload.get("skill"),
            extra={
                "spec_summary": action.payload.get("spec_summary"),
                "owner_approved": action.owner_approved,
            },
        )
        draft_count = int(state.get("draft_count", 0)) + 1

        # Draft only runs LLM when caller requested dynamic drafting; otherwise keep deterministic text
        if action.payload.get("use_llm_draft"):
            llm_res = self.llm.generate(
                system_prompt=agent.instructions,
                user_prompt=f"Context:\n{ctx.rendered}\n\nTask:\n{action.payload.get('draft_prompt', fallback_text)}",
                preferred_model=agent.budget.model,
                sim_day=state["sim_day"],
                fallback_text=fallback_text,
                max_tokens=min(agent.budget.max_tokens_per_step, 400),
            )
            draft_text = llm_res.text
            model_name, pt, ct, cost = llm_res.model, llm_res.prompt_tokens, llm_res.completion_tokens, llm_res.cost_usd
        else:
            draft_text = fallback_text
            model_name, pt, ct, cost = "deterministic-policy-node", ctx.tokens_est, 0, 0.0

        self.tracer.record(
            sim_week=state["sim_week"],
            sim_day=state["sim_day"],
            trigger=state["trigger"],
            thread_id=state["thread_id"],
            agent_id=agent.id,
            agent_version=agent.version,
            product_id=product.id if product else None,
            product_version=product.version if product else None,
            owner_version=self.bundle.owner.version,
            context_tokens_est=ctx.tokens_est,
            context_budget_tokens=ctx.budget_tokens,
            context_sources=ctx.sources_used,
            context_excluded=ctx.excluded,
            commitments_pinned=ctx.commitments_pinned,
            model=model_name,
            prompt_tokens=pt,
            completion_tokens=ct,
            cost_usd=cost,
            action_tool="draft_message",
            action_idempotency_key=action.idempotency_key + ":draft",
            policy_tier="act",
            policy_rules=["R11"],
            outcome="drafted",
            reason=f"Prepared draft #{draft_count} within {ctx.tokens_est}/{ctx.budget_tokens} token budget",
            raw_meta={"compacted": ctx.compacted},
        )
        action.payload["body"] = draft_text

        # Armable crash point right after draft is written (wait: check outside via env or armed set)
        if "after_draft" in self.crash_points_armed or os.getenv("OPERATOR_CRASH") == "after_draft":
            self.crash_points_armed.discard("after_draft")
            raise CrashInjectedError("Simulated crash right after draft step (checkpoint saved).")

        return {"draft_text": draft_text, "draft_count": draft_count, "action": action.model_dump()}

    def _node_policy_check(self, state: OperatorFlowState) -> dict[str, Any]:
        self.kill_switch.assert_clear()
        action = ProposedAction.model_validate(state["action"])
        pid = state.get("prospect_id", "")
        product_id = action.product_id

        mem_price = None
        if product_id:
            mp = self.memory.get_latest("business", product_id, "price_usd")
            if mp is not None:
                mem_price = int(mp.value)

        decision = decide_tier(
            action,
            self.bundle,
            is_opted_out=self.memory.is_opted_out(pid) if pid else False,
            daily_spend_usd=self.llm.spend_for_day(state["sim_day"]),
            total_spend_usd=self.llm.total_cost_usd,
            max_total_budget_usd=self.llm.settings.budget_usd,
            prior_outbound_count=int(action.payload.get("prior_outbound_count", 0)),
            days_since_last_outbound=action.payload.get("days_since_last_outbound"),
            active_pilots_for_product=self.delivery.active_count_for(product_id) if product_id else 0,
            live_price_usd=mem_price,
            contains_external_email=bool(action.payload.get("external_email")),
        )

        approval_payload = None
        if decision.tier == "wait":
            approval_payload = {
                "approval_id": f"apr_{action.idempotency_key[-10:]}",
                "thread_id": state["thread_id"],
                "action": action.tool,
                "evidence": state.get("draft_text", action.reason),
                "tier": decision.tier,
                "rule_ids": decision.rule_ids,
                "on_yes": f"Execute {action.tool} for {action.target_id}",
                "on_no": action.payload.get("on_no", f"Do not execute {action.tool}; notify/continue safely"),
                "created_at": utc_now_iso(),
            }
            self.pending_approvals[state["thread_id"]] = ApprovalRequest(
                approval_id=approval_payload["approval_id"],
                thread_id=state["thread_id"],
                action=action,
                evidence=approval_payload["evidence"],
                tier=decision.tier,
                rule_ids=decision.rule_ids,
                on_yes=approval_payload["on_yes"],
                on_no=approval_payload["on_no"],
                created_at=approval_payload["created_at"],
            )
            agent_rec = self.bundle.get_agent(state["agent_id"])
            self.tracer.record(
                sim_week=state["sim_week"],
                sim_day=state["sim_day"],
                trigger=state["trigger"],
                thread_id=state["thread_id"],
                agent_id=agent_rec.id,
                agent_version=agent_rec.version,
                product_id=action.product_id,
                product_version=self.bundle.get_product(action.product_id).version if action.product_id else None,
                owner_version=self.bundle.owner.version,
                context_tokens_est=0,
                context_budget_tokens=agent_rec.context_recipe.max_tokens,
                context_sources=["policy_check"],
                context_excluded=agent_rec.context_recipe.excluded,
                commitments_pinned=0,
                model="deterministic-policy-gate",
                prompt_tokens=0,
                completion_tokens=0,
                cost_usd=0.0,
                action_tool=action.tool,
                action_idempotency_key=action.idempotency_key,
                policy_tier="wait",
                policy_rules=decision.rule_ids,
                outcome="awaiting_owner_approval",
                reason=decision.reason,
            )

        return {
            "policy_tier": decision.tier,
            "policy_rules": decision.rule_ids,
            "policy_reason": decision.reason,
            "approval_payload": approval_payload,
        }

    def _route_after_policy(self, state: OperatorFlowState) -> str:
        tier = state["policy_tier"]
        if tier in ("act", "tell"):
            return "execute"
        if tier == "wait":
            return "wait"
        return "stop"

    def _node_approval_interrupt(self, state: OperatorFlowState) -> dict[str, Any]:
        """Dedicated interrupt-only node — ZERO side effects before interrupt()!

        Because LangGraph checkpoints between nodes (not between lines), keeping this node pure
        prevents duplicate owner notifications on resume.
        """
        response = interrupt(state["approval_payload"])
        decision = "refuse"
        edited_text = None
        if isinstance(response, str):
            decision = response.lower()
        elif isinstance(response, dict):
            decision = str(response.get("decision", "refuse")).lower()
            edited_text = response.get("edited_text")
        action = ProposedAction.model_validate(state["action"])
        if decision == "approve":
            action.owner_approved = True
            if edited_text:
                action.payload["body"] = edited_text
                # Persist owner style edit so later drafts learn from it!
                self.memory.put(
                    scope="business",
                    entity_id="owner_edits",
                    key=f"edit_{action.idempotency_key[-8:]}",
                    value={"agent": action.agent_id, "edited_text": edited_text, "reason": response.get("note", "")},
                    source="owner_approval_edit",
                )
        elif decision == "edit" and edited_text:
            action.owner_approved = True
            action.payload["body"] = edited_text
            self.memory.put(
                scope="business",
                entity_id="owner_edits",
                key=f"edit_{action.idempotency_key[-8:]}",
                value={"agent": action.agent_id, "edited_text": edited_text, "reason": response.get("note", "")},
                source="owner_approval_edit",
            )
        if state["thread_id"] in self.pending_approvals:
            apr = self.pending_approvals[state["thread_id"]]
            apr.status = "approved" if decision in ("approve", "edit") else "refused"
            apr.decided_at = utc_now_iso()
        return {
            "owner_decision": decision,
            "owner_edited_text": edited_text,
            "action": action.model_dump(),
        }

    def _route_after_approval(self, state: OperatorFlowState) -> str:
        return "policy_check" if state.get("owner_decision") in ("approve", "edit") else "stop"

    def _node_execute(self, state: OperatorFlowState) -> dict[str, Any]:
        self.kill_switch.assert_clear()
        action = ProposedAction.model_validate(state["action"])
        agent = self.bundle.get_agent(state["agent_id"])
        product = self.bundle.get_product(action.product_id) if action.product_id else None

        # Exactly-once guard: reserve deterministic idempotency key BEFORE calling side effect!
        mode, stored = self.idempotency.begin(action.idempotency_key, action.tool, action.target_id, action.payload)
        if mode == "completed":
            result = {**(stored or {}), "idempotent_replay": True}
            outcome = "replayed_no_side_effect"
        elif mode == "in_flight":
            # Crash happened between side effect start and completion — check delivery/mail first before retry!
            if action.idempotency_key in self.mail.sent_by_key:
                result = {"sent": True, "reconciled": True, "message_id": self.mail.sent_by_key[action.idempotency_key]["message_id"]}
                self.idempotency.complete(action.idempotency_key, result)
                outcome = "reconciled_existing_effect"
            elif action.idempotency_key in self.delivery.orders_by_key:
                rec = self.delivery.orders_by_key[action.idempotency_key]
                result = {"accepted": True, "reconciled": True, "order_id": rec.order_id, "state": rec.state}
                self.idempotency.complete(action.idempotency_key, result)
                outcome = "reconciled_existing_effect"
            else:
                result = self._run_side_effect(action, product, state)
                self.idempotency.complete(action.idempotency_key, result)
                outcome = "executed_after_reconcile"
        else:
            result = self._run_side_effect(action, product, state)
            if "after_effect_before_complete" in self.crash_points_armed:
                self.crash_points_armed.discard("after_effect_before_complete")
                raise CrashInjectedError("Simulated crash AFTER side effect BEFORE idempotency.complete() — row remains in_flight.")
            self.idempotency.complete(action.idempotency_key, result)
            outcome = "executed"

        if state["policy_tier"] == "tell":
            self.owner_notifications.append(
                {
                    "timestamp": utc_now_iso(),
                    "thread_id": state["thread_id"],
                    "tool": action.tool,
                    "target_id": action.target_id,
                    "summary": result,
                }
            )

        self.tracer.record(
            sim_week=state["sim_week"],
            sim_day=state["sim_day"],
            trigger=state["trigger"],
            thread_id=state["thread_id"],
            agent_id=agent.id,
            agent_version=agent.version,
            product_id=product.id if product else None,
            product_version=product.version if product else None,
            owner_version=self.bundle.owner.version,
            context_tokens_est=0,
            context_budget_tokens=agent.context_recipe.max_tokens,
            context_sources=["policy_executor"],
            context_excluded=agent.context_recipe.excluded,
            commitments_pinned=len(self.memory.get_commitments(state["prospect_id"])) if state.get("prospect_id") else 0,
            model="deterministic-policy-executor",
            prompt_tokens=0,
            completion_tokens=0,
            cost_usd=0.0,
            action_tool=action.tool,
            action_idempotency_key=action.idempotency_key,
            policy_tier=state["policy_tier"],  # type: ignore[arg-type]
            policy_rules=state["policy_rules"],
            outcome=outcome,
            reason=state["policy_reason"],
            raw_meta=result,
        )

        # Optional crash right AFTER executing side effect (simulates crash before checkpoint flush!)
        if "after_execute_before_checkpoint" in self.crash_points_armed:
            self.crash_points_armed.discard("after_execute_before_checkpoint")
            raise CrashInjectedError("Simulated crash after side effect before checkpoint completion.")

        return {"executed": True, "result": result}

    def _run_side_effect(self, action: ProposedAction, product, state: OperatorFlowState) -> dict[str, Any]:
        if action.tool in ("send_email_approved_template", "send_email_new_template", "send_reply", "quote_price", "send_status_update"):
            return self.mail.send(
                idempotency_key=action.idempotency_key,
                prospect_id=action.target_id,
                subject=action.payload.get("subject", f"Update on {action.product_id or 'pilot'}"),
                body=state.get("draft_text", action.payload.get("body", "")),
                sim_day=state["sim_day"],
                tag=action.payload.get("tag", action.tool),
            )
        if action.tool == "submit_pilot_order":
            assert product is not None, "submit_pilot_order requires product_id"
            res = self.delivery.submit_order(
                product=product,
                prospect_id=action.target_id,
                spec_summary=action.payload.get("spec_summary", f"Pilot for {action.target_id}"),
                idempotency_key=action.idempotency_key,
            )
            self.memory.put(
                scope="work",
                entity_id="pilots",
                key=f"pilot_{action.target_id}_{product.id}",
                value=res,
                source="delivery_channel",
            )
            return res
        if action.tool == "book_call":
            rec = {"booked": True, "prospect_id": action.target_id, "slot": action.payload.get("slot", f"day+{state['sim_day']+2}")}
            self.memory.put(scope="work", entity_id="calls", key=f"call_{action.target_id}", value=rec, source="calendar_sandbox")
            return rec
        if action.tool == "mark_opted_out":
            self.memory.put(scope="prospect", entity_id=action.target_id, key="opted_out", value=True, source="prospect_reply")
            return {"opted_out": True, "prospect_id": action.target_id}
        if action.tool == "forget_prospect_memory":
            removed = self.memory.forget_prospect(action.target_id)
            return {"forgotten_entries": removed, "prospect_id": action.target_id, "opt_out_tombstone_kept": True}
        if action.tool == "delegate_to_specialist":
            rec = {
                "from_agent": "lead",
                "to_agent": str(action.payload.get("delegated_to") or ""),
                "target_thread_id": str(action.payload.get("target_thread_id") or ""),
                "prospect_id": action.target_id,
                "product_id": action.product_id,
                "day": state["sim_day"],
                "reason": action.reason,
            }
            self.memory.put(
                scope="work",
                entity_id="delegations",
                key=f"del_{action.target_id}_{rec['to_agent']}_{state['sim_day']}",
                value=rec,
                source="lead_orchestrator",
            )
            return rec
        if action.tool == "handoff_to_owner":
            note = {"prospect_id": action.target_id, "reason": action.reason, "day": state["sim_day"]}
            self.owner_notifications.append(note)
            self.memory.put(scope="work", entity_id="handoffs", key=f"handoff_{action.target_id}_{state['sim_day']}", value=note, source="policy_executor")
            return {"handed_off": True, **note}
        return {"ok": True, "tool": action.tool, "note": action.reason}

    def _node_stop(self, state: OperatorFlowState) -> dict[str, Any]:
        action = ProposedAction.model_validate(state["action"])
        agent = self.bundle.get_agent(state["agent_id"])
        outcome = "refused_by_owner" if state.get("owner_decision") == "refuse" else "blocked_by_policy"
        self.tracer.record(
            sim_week=state["sim_week"],
            sim_day=state["sim_day"],
            trigger=state["trigger"],
            thread_id=state["thread_id"],
            agent_id=agent.id,
            agent_version=agent.version,
            product_id=action.product_id,
            product_version=self.bundle.get_product(action.product_id).version if action.product_id else None,
            owner_version=self.bundle.owner.version,
            context_tokens_est=0,
            context_budget_tokens=agent.context_recipe.max_tokens,
            context_sources=["policy_executor"],
            context_excluded=agent.context_recipe.excluded,
            commitments_pinned=0,
            model="deterministic-policy-executor",
            prompt_tokens=0,
            completion_tokens=0,
            cost_usd=0.0,
            action_tool=action.tool,
            action_idempotency_key=action.idempotency_key,
            policy_tier=state["policy_tier"],  # type: ignore[arg-type]
            policy_rules=state["policy_rules"],
            outcome=outcome,
            reason=state["policy_reason"],
        )
        return {"executed": False, "result": {"blocked": True, "outcome": outcome, "reason": state["policy_reason"], "rules": state["policy_rules"]}}

    def run_action(
        self,
        *,
        thread_id: str,
        trigger: str,
        sim_week: int,
        sim_day: int,
        action: ProposedAction,
    ) -> dict[str, Any]:
        """Run one proposed action through the durable LangGraph flow with durability='sync'."""
        self.kill_switch.assert_clear()
        config = {"configurable": {"thread_id": thread_id}}
        initial: OperatorFlowState = {
            "thread_id": thread_id,
            "trigger": trigger,
            "sim_week": sim_week,
            "sim_day": sim_day,
            "agent_id": action.agent_id,
            "prospect_id": action.target_id,
            "product_id": action.product_id or "",
            "action": action.model_dump(),
            "draft_count": 0,
            "executed": False,
        }
        return self.graph.invoke(initial, config, durability="sync")

    def resume_after_crash(self, thread_id: str) -> dict[str, Any]:
        """Resume a crashed thread from its last checkpoint by passing None (never re-passing initial input!)."""
        self.kill_switch.assert_clear()
        config = {"configurable": {"thread_id": thread_id}}
        return self.graph.invoke(None, config, durability="sync")

    def resolve_approval(
        self,
        thread_id: str,
        *,
        decision: str,
        edited_text: str | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """Resume a paused interrupt() node with the owner's decision."""
        self.kill_switch.assert_clear()
        config = {"configurable": {"thread_id": thread_id}}
        payload = {"decision": decision, "edited_text": edited_text, "note": note}
        return self.graph.invoke(Command(resume=payload), config, durability="sync")

    def close(self) -> None:
        self.conn.close()
