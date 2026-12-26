"""Delivery channel adapters for registered products (Factory Contract v1 & async checklist).

Both `SandboxDeliveryChannel` and `MailSandbox` accept an optional SQLite `db_path` so external
effects survive true process restarts and `in_flight` crash reconciliation checks durable state
rather than in-memory dicts alone.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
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
    """Sandbox delivery channel honoring Factory Contract v1 semantics & idempotency.

    When `db_path` is provided, orders persist in SQLite WAL so reconciliation after a true
    process restart checks durable external state instead of in-memory dicts.
    """

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path
        self._conn: sqlite3.Connection | None = None
        self.orders_by_key: dict[str, PilotOrderRecord] = {}
        self.orders_by_id: dict[str, PilotOrderRecord] = {}
        self.submit_calls: int = 0  # counts actual side-effect submissions (for exactly-once tests!)
        if db_path is not None:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pilot_orders (
                    order_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE NOT NULL,
                    prospect_id TEXT NOT NULL,
                    product_id TEXT NOT NULL,
                    channel_kind TEXT NOT NULL,
                    state TEXT NOT NULL,
                    spec_summary TEXT NOT NULL,
                    updates_json TEXT NOT NULL
                )
                """
            )
            self._conn.commit()
            for row in self._conn.execute(
                "SELECT order_id, idempotency_key, prospect_id, product_id, channel_kind, state, spec_summary, updates_json FROM pilot_orders ORDER BY rowid"
            ):
                rec = PilotOrderRecord(
                    order_id=row[0],
                    idempotency_key=row[1],
                    prospect_id=row[2],
                    product_id=row[3],
                    channel_kind=row[4],
                    state=row[5],
                    spec_summary=row[6],
                    updates=json.loads(row[7]),
                )
                self.orders_by_key[rec.idempotency_key] = rec
                self.orders_by_id[rec.order_id] = rec
            self.submit_calls = len(self.orders_by_id)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _persist(self, rec: PilotOrderRecord) -> None:
        if self._conn is None:
            return
        self._conn.execute(
            """
            INSERT OR REPLACE INTO pilot_orders
            (order_id, idempotency_key, prospect_id, product_id, channel_kind, state, spec_summary, updates_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec.order_id,
                rec.idempotency_key,
                rec.prospect_id,
                rec.product_id,
                rec.channel_kind,
                rec.state,
                rec.spec_summary,
                json.dumps(rec.updates),
            ),
        )
        self._conn.commit()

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
        self._persist(rec)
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
        self._persist(rec)
        return self.order_status(order_id)

    def active_count_for(self, product_id: str) -> int:
        return sum(
            1
            for r in self.orders_by_id.values()
            if r.product_id == product_id and r.state not in ("live", "completed")
        )


class MailSandbox:
    """Sandbox mail inbox/outbox — nothing ever leaves the sandbox; optional SQLite WAL persistence."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path
        self._conn: sqlite3.Connection | None = None
        self.sent_by_key: dict[str, dict[str, Any]] = {}
        self.sent_messages: list[dict[str, Any]] = []
        if db_path is not None:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sent_messages (
                    message_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE NOT NULL,
                    prospect_id TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    body TEXT NOT NULL,
                    sim_day INTEGER NOT NULL,
                    tag TEXT NOT NULL,
                    sandbox_only INTEGER NOT NULL
                )
                """
            )
            self._conn.commit()
            for row in self._conn.execute(
                "SELECT message_id, idempotency_key, prospect_id, subject, body, sim_day, tag, sandbox_only FROM sent_messages ORDER BY rowid"
            ):
                msg = {
                    "message_id": row[0],
                    "idempotency_key": row[1],
                    "prospect_id": row[2],
                    "subject": row[3],
                    "body": row[4],
                    "sim_day": row[5],
                    "tag": row[6],
                    "sandbox_only": bool(row[7]),
                }
                self.sent_by_key[msg["idempotency_key"]] = msg
                self.sent_messages.append(msg)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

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
        if self._conn is not None:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO sent_messages
                (message_id, idempotency_key, prospect_id, subject, body, sim_day, tag, sandbox_only)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (msg["message_id"], msg["idempotency_key"], msg["prospect_id"], msg["subject"], msg["body"], msg["sim_day"], msg["tag"], 1),
            )
            self._conn.commit()
        return {"sent": True, "duplicate": False, "message_id": msg["message_id"]}

    def count_for(self, prospect_id: str, tag: str | None = None) -> int:
        return sum(
            1
            for m in self.sent_messages
            if m["prospect_id"] == prospect_id and (tag is None or m["tag"] == tag)
        )
