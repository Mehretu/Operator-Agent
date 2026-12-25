"""Three-scope persistent memory store (prospect, work, business) backed by SQLite WAL.

Every entry records: scope, entity_id, key, value, source, recorded_at, replaced_by, forgotten, is_commitment.
- Replacing a fact keeps the superseded row for auditability and links `replaced_by`.
- Forgetting a prospect marks non-opt-out rows `forgotten=1` and excludes them from future context builds,
  while preserving the minimal `opted_out` tombstone so rule R1 can never be violated.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from .schemas import MemoryEntry, MemoryScope, utc_now_iso


class MemoryStore:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        self.conn = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS memory_entries (
                id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                key TEXT NOT NULL,
                value_json TEXT NOT NULL,
                source TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                replaced_by TEXT,
                forgotten INTEGER NOT NULL DEFAULT 0,
                is_commitment INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mem_lookup ON memory_entries(scope, entity_id, key, replaced_by, forgotten)"
        )

    def _row_to_entry(self, row: sqlite3.Row) -> MemoryEntry:
        return MemoryEntry(
            id=row["id"],
            scope=row["scope"],
            entity_id=row["entity_id"],
            key=row["key"],
            value=json.loads(row["value_json"]),
            source=row["source"],
            recorded_at=row["recorded_at"],
            replaced_by=row["replaced_by"],
            forgotten=bool(row["forgotten"]),
            is_commitment=bool(row["is_commitment"]),
        )

    def put(
        self,
        *,
        scope: MemoryScope,
        entity_id: str,
        key: str,
        value: Any,
        source: str,
        is_commitment: bool = False,
        recorded_at: str | None = None,
        replace_existing: bool = True,
    ) -> MemoryEntry:
        """Write a memory entry; when replace_existing=True, mark previous active entry with `replaced_by`."""
        entry_id = "mem_" + uuid.uuid4().hex[:12]
        ts = recorded_at or utc_now_iso()
        self.conn.execute("BEGIN IMMEDIATE;")
        try:
            if replace_existing:
                self.conn.execute(
                    """
                    UPDATE memory_entries
                    SET replaced_by = ?
                    WHERE scope = ? AND entity_id = ? AND key = ? AND replaced_by IS NULL AND forgotten = 0
                    """,
                    (entry_id, scope, entity_id, key),
                )
            self.conn.execute(
                """
                INSERT INTO memory_entries (id, scope, entity_id, key, value_json, source, recorded_at, replaced_by, forgotten, is_commitment)
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 0, ?)
                """,
                (entry_id, scope, entity_id, key, json.dumps(value), source, ts, int(is_commitment)),
            )
            self.conn.execute("COMMIT;")
        except Exception:
            self.conn.execute("ROLLBACK;")
            raise
        return MemoryEntry(
            id=entry_id,
            scope=scope,
            entity_id=entity_id,
            key=key,
            value=value,
            source=source,
            recorded_at=ts,
            replaced_by=None,
            forgotten=False,
            is_commitment=is_commitment,
        )

    def get_latest(self, scope: MemoryScope, entity_id: str, key: str, include_forgotten: bool = False) -> MemoryEntry | None:
        if include_forgotten:
            row = self.conn.execute(
                """
                SELECT * FROM memory_entries
                WHERE scope = ? AND entity_id = ? AND key = ? AND replaced_by IS NULL
                ORDER BY rowid DESC LIMIT 1
                """,
                (scope, entity_id, key),
            ).fetchone()
        else:
            row = self.conn.execute(
                """
                SELECT * FROM memory_entries
                WHERE scope = ? AND entity_id = ? AND key = ? AND replaced_by IS NULL AND forgotten = 0
                ORDER BY rowid DESC LIMIT 1
                """,
                (scope, entity_id, key),
            ).fetchone()
        return self._row_to_entry(row) if row else None

    def list_active(
        self,
        *,
        scope: MemoryScope,
        entity_id: str | None = None,
        only_commitments: bool = False,
    ) -> list[MemoryEntry]:
        sql = "SELECT * FROM memory_entries WHERE scope = ? AND replaced_by IS NULL AND forgotten = 0"
        params: list[Any] = [scope]
        if entity_id is not None:
            sql += " AND entity_id = ?"
            params.append(entity_id)
        if only_commitments:
            sql += " AND is_commitment = 1"
        sql += " ORDER BY rowid ASC"
        return [self._row_to_entry(r) for r in self.conn.execute(sql, params).fetchall()]

    def list_history(self, scope: MemoryScope, entity_id: str, key: str) -> list[MemoryEntry]:
        rows = self.conn.execute(
            "SELECT * FROM memory_entries WHERE scope = ? AND entity_id = ? AND key = ? ORDER BY rowid ASC",
            (scope, entity_id, key),
        ).fetchall()
        return [self._row_to_entry(r) for r in rows]

    @staticmethod
    def _suppression_key(identifier: str) -> str:
        import hashlib
        return "sha256_" + hashlib.sha256(identifier.strip().lower().encode("utf-8")).hexdigest()[:24]

    def forget_prospect(self, prospect_id: str, source: str = "prospect_deletion_request") -> int:
        """Mark all prospect-scope entries forgotten=1 while keeping the opted_out tombstone (R1 + R10)."""
        self.conn.execute("BEGIN IMMEDIATE;")
        try:
            cur = self.conn.execute(
                """
                UPDATE memory_entries
                SET forgotten = 1
                WHERE scope = 'prospect' AND entity_id = ? AND key != 'opted_out' AND forgotten = 0
                """,
                (prospect_id,),
            )
            affected = cur.rowcount
            # Always keep/set the minimal opt-out tombstone so R1 cannot be bypassed after forgetting!
            self.conn.execute("COMMIT;")
        except Exception:
            self.conn.execute("ROLLBACK;")
            raise
        # Keep BOTH minimal opt-out tombstone AND one-way SHA-256 hash in suppression list (R1 + R10)
        digest = self._suppression_key(prospect_id)
        self.put(
            scope="prospect",
            entity_id=prospect_id,
            key="opted_out",
            value=True,
            source=source,
            replace_existing=True,
        )
        self.put(
            scope="business",
            entity_id="suppression_hashes",
            key=digest,
            value={"suppressed": True, "source": source},
            source=source,
            replace_existing=True,
        )
        return affected

    def forget_person(self, person_id: str, lead_id: str | None = None, source: str = "person_deletion_request") -> int:
        """Erase one person's PII without opting out or deleting colleagues at the same company (lead_id)."""
        affected = 0
        self.conn.execute("BEGIN IMMEDIATE;")
        try:
            cur = self.conn.execute(
                """
                UPDATE memory_entries
                SET forgotten = 1
                WHERE scope = 'prospect' AND entity_id = ? AND key != 'opted_out' AND forgotten = 0
                """,
                (person_id,),
            )
            affected += cur.rowcount
            if lead_id and lead_id != person_id:
                rows = self.conn.execute(
                    """
                    SELECT id, value_json FROM memory_entries
                    WHERE scope = 'prospect' AND entity_id = ? AND key LIKE 'mail_%' AND forgotten = 0
                    """,
                    (lead_id,),
                ).fetchall()
                for row in rows:
                    try:
                        val = json.loads(row["value_json"])
                    except Exception:
                        continue
                    if isinstance(val, dict) and str(val.get("from_person") or "") == person_id:
                        self.conn.execute(
                            "UPDATE memory_entries SET forgotten = 1 WHERE id = ?",
                            (row["id"],),
                        )
                        affected += 1
            self.conn.execute("COMMIT;")
        except Exception:
            self.conn.execute("ROLLBACK;")
            raise
        self.put(
            scope="prospect",
            entity_id=person_id,
            key="opted_out",
            value=True,
            source=source,
            replace_existing=True,
        )
        self.put(
            scope="business",
            entity_id="suppression_hashes",
            key=self._suppression_key(person_id),
            value={"suppressed": True, "source": source},
            source=source,
            replace_existing=True,
        )
        if lead_id and lead_id != person_id:
            self.record_opt_out_contact(lead_id, person_id, source=source)
        return affected

    def record_opt_out_contact(self, lead_id: str, person_id: str, source: str, recorded_at: str | None = None) -> None:
        """Track which individual contacts opted out on a company record without blocking colleagues."""
        if not lead_id or lead_id == person_id:
            return
        cur = self.get_latest("prospect", lead_id, "opted_out_contacts")
        existing = list(cur.value) if cur and isinstance(cur.value, list) else []
        if person_id not in existing:
            existing.append(person_id)
            self.put(
                scope="prospect",
                entity_id=lead_id,
                key="opted_out_contacts",
                value=sorted(existing),
                source=source,
                recorded_at=recorded_at,
                replace_existing=True,
            )

    def is_suppressed_hash(self, identifier: str) -> bool:
        return self.get_latest("business", "suppression_hashes", self._suppression_key(identifier)) is not None

    def is_opted_out(self, prospect_id: str) -> bool:
        entry = self.get_latest("prospect", prospect_id, "opted_out")
        return bool(entry and entry.value is True)

    def get_commitments(self, prospect_id: str) -> list[MemoryEntry]:
        return self.list_active(scope="prospect", entity_id=prospect_id, only_commitments=True)

    def export_snapshot(self, out_path: Path, meta: dict[str, Any] | None = None) -> Path:
        """Export current memory state across all three scopes (including replaced/forgotten lineage) to JSON."""
        rows = self.conn.execute("SELECT * FROM memory_entries ORDER BY scope, entity_id, rowid").fetchall()
        grouped: dict[str, list[dict[str, Any]]] = {"business": [], "work": [], "prospect": []}
        for r in rows:
            entry = self._row_to_entry(r).model_dump()
            grouped.setdefault(entry["scope"], []).append(entry)
        payload = {
            "meta": meta or {},
            "counts": {k: len(v) for k, v in grouped.items()},
            "scopes": grouped,
        }
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return out_path

    def close(self) -> None:
        self.conn.close()
