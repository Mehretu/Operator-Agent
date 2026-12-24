"""Delivery channel adapters for registered products (Factory Contract v1 & async checklist)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .schemas import ProductRecord


@dataclass
class PilotOrderRecord:
    order_id: str
    idempotency_key: str
    prospect_id: str
    product_id: str
    channel_kind: str
    state: str  # queued | building | testing | live | completed
    spec_summary: str
    updates: list[str] = field(default_factory=list)


class SandboxDeliveryChannel:
    """In-process sandbox delivery channel honoring Factory Contract v1 semantics & idempotency."""

    def __init__(self) -> None:
        self.orders_by_key: dict[str, PilotOrderRecord] = {}
        self.orders_by_id: dict[str, PilotOrderRecord] = {}
        self.submit_calls: int = 0  # counts actual side-effect submissions (for exactly-once tests!)

    def submit_order(
        self,
        *,
        product: ProductRecord,
        prospect_id: str,
        spec_summary: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        if idempotency_key in self.orders_by_key:
            existing = self.orders_by_key[idempotency_key]
            return {
                "accepted": True,
                "duplicate": True,
                "order_id": existing.order_id,
                "product_id": existing.product_id,
                "channel_kind": existing.channel_kind,
                "state": existing.state,
            }
        self.submit_calls += 1
        order_id = f"ord_{product.id}_{self.submit_calls:03d}"
        rec = PilotOrderRecord(
            order_id=order_id,
            idempotency_key=idempotency_key,
            prospect_id=prospect_id,
            product_id=product.id,
            channel_kind=product.delivery_channel.kind,
            state="queued",
            spec_summary=spec_summary,
            updates=[f"Pilot order accepted via {product.delivery_channel.kind}"],
        )
        self.orders_by_key[idempotency_key] = rec
        self.orders_by_id[order_id] = rec
        return {
            "accepted": True,
            "duplicate": False,
            "order_id": rec.order_id,
            "product_id": rec.product_id,
            "channel_kind": rec.channel_kind,
            "state": rec.state,
        }

    def order_status(self, order_id: str) -> dict[str, Any]:
        rec = self.orders_by_id.get(order_id)
        if not rec:
            return {"order_id": order_id, "state": "unknown"}
        return {
            "order_id": rec.order_id,
            "product_id": rec.product_id,
            "channel_kind": rec.channel_kind,
            "state": rec.state,
            "updates": list(rec.updates),
        }

    def advance(self, order_id: str, new_state: str, note: str) -> dict[str, Any]:
        rec = self.orders_by_id[order_id]
        rec.state = new_state
        rec.updates.append(note)
        return self.order_status(order_id)

    def active_count_for(self, product_id: str) -> int:
        return sum(
            1
            for r in self.orders_by_id.values()
            if r.product_id == product_id and r.state not in ("live", "completed")
        )


class MailSandbox:
    """Sandbox mail inbox/outbox — nothing ever leaves the process."""

    def __init__(self) -> None:
        self.sent_by_key: dict[str, dict[str, Any]] = {}
        self.sent_messages: list[dict[str, Any]] = []

    def send(self, *, idempotency_key: str, prospect_id: str, subject: str, body: str, sim_day: int, tag: str) -> dict[str, Any]:
        if idempotency_key in self.sent_by_key:
            return {"sent": True, "duplicate": True, "message_id": self.sent_by_key[idempotency_key]["message_id"]}
        msg = {
            "message_id": f"mail_{len(self.sent_messages) + 1:04d}",
            "idempotency_key": idempotency_key,
            "prospect_id": prospect_id,
            "subject": subject,
            "body": body,
            "sim_day": sim_day,
            "tag": tag,
            "sandbox_only": True,
        }
        self.sent_by_key[idempotency_key] = msg
        self.sent_messages.append(msg)
        return {"sent": True, "duplicate": False, "message_id": msg["message_id"]}

    def count_for(self, prospect_id: str, tag: str | None = None) -> int:
        return sum(
            1
            for m in self.sent_messages
            if m["prospect_id"] == prospect_id and (tag is None or m["tag"] == tag)
        )
