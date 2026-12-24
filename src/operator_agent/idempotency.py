"""Deterministic idempotency keys + SQLite write-ahead ledger for exactly-once effects."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from .schemas import utc_now_iso


def make_idempotency_key(*parts: str) -> str:
    """Stable SHA-256 key derived purely from logical job identity (never random UUIDs)."""
    raw = "|".join(str(p).strip() for p in parts)
    return "idem_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


class IdempotencyLedger:
    """SQLite WAL write-ahead ledger closing the gap between side-effect execution and checkpoint save."""

    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS idempotency_keys (
                key TEXT PRIMARY KEY,
                action_tool TEXT NOT NULL,
                target_id TEXT NOT NULL,
                status TEXT NOT NULL, -- 'in_flight' | 'completed' | 'failed'
                request_json TEXT NOT NULL,
                response_json TEXT,
                attempts INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )

    def begin(self, key: str, action_tool: str, target_id: str, payload: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        """Atomically reserve an execution key.

        Returns:
            ("execute", None)        -> safe to execute side effect now (first time).
            ("completed", response)  -> already executed; return stored result, zero side effects!
            ("in_flight", None)      -> previous run died mid-call; caller must verify/reconcile before retry.
        """
        now = utc_now_iso()
        self.conn.execute("BEGIN IMMEDIATE;")
        try:
            row = self.conn.execute("SELECT * FROM idempotency_keys WHERE key = ?", (key,)).fetchone()
            if row is not None:
                if row["status"] == "completed":
                    self.conn.execute("COMMIT;")
                    return "completed", json.loads(row["response_json"] or "{}")
                if row["status"] == "in_flight":
                    self.conn.execute("COMMIT;")
                    return "in_flight", None
                # failed -> allow bounded retry
                self.conn.execute(
                    "UPDATE idempotency_keys SET status = 'in_flight', attempts = attempts + 1, updated_at = ? WHERE key = ?",
                    (now, key),
                )
                self.conn.execute("COMMIT;")
                return "execute", None

            self.conn.execute(
                """
                INSERT INTO idempotency_keys (key, action_tool, target_id, status, request_json, created_at, updated_at)
                VALUES (?, ?, ?, 'in_flight', ?, ?, ?)
                """,
                (key, action_tool, target_id, json.dumps(payload, sort_keys=True), now, now),
            )
            self.conn.execute("COMMIT;")
            return "execute", None
        except Exception:
            self.conn.execute("ROLLBACK;")
            raise

    def complete(self, key: str, response: dict[str, Any]) -> None:
        self.conn.execute(
            "UPDATE idempotency_keys SET status = 'completed', response_json = ?, updated_at = ? WHERE key = ?",
            (json.dumps(response, sort_keys=True), utc_now_iso(), key),
        )

    def fail(self, key: str, error: str) -> None:
        self.conn.execute(
            "UPDATE idempotency_keys SET status = 'failed', response_json = ?, updated_at = ? WHERE key = ?",
            (json.dumps({"error": error}), utc_now_iso(), key),
        )

    def get(self, key: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM idempotency_keys WHERE key = ?", (key,)).fetchone()
        return dict(row) if row else None

    def count_completed(self, action_tool: str | None = None) -> int:
        if action_tool:
            row = self.conn.execute(
                "SELECT COUNT(*) AS n FROM idempotency_keys WHERE status = 'completed' AND action_tool = ?",
                (action_tool,),
            ).fetchone()
        else:
            row = self.conn.execute("SELECT COUNT(*) AS n FROM idempotency_keys WHERE status = 'completed'").fetchone()
        return int(row["n"])

    def close(self) -> None:
        self.conn.close()
