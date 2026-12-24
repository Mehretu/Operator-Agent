"""Persistent kill switch — stops every action within seconds until the owner resumes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .schemas import utc_now_iso


class KillSwitchEngagedError(RuntimeError):
    """Raised whenever any action tries to run while the kill switch is active."""


class KillSwitch:
    def __init__(self, state_file: Path):
        self.state_file = state_file
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.state_file.exists():
            self._write({"engaged": False, "reason": "", "updated_by": "init", "updated_at": utc_now_iso()})

    def _write(self, data: dict[str, Any]) -> None:
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.state_file)

    def status(self) -> dict[str, Any]:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def is_engaged(self) -> bool:
        return bool(self.status().get("engaged", False))

    def engage(self, reason: str, actor: str = "owner") -> dict[str, Any]:
        data = {"engaged": True, "reason": reason, "updated_by": actor, "updated_at": utc_now_iso()}
        self._write(data)
        return data

    def resume(self, reason: str, actor: str = "owner") -> dict[str, Any]:
        data = {"engaged": False, "reason": reason, "updated_by": actor, "updated_at": utc_now_iso()}
        self._write(data)
        return data

    def assert_clear(self) -> None:
        st = self.status()
        if st.get("engaged"):
            raise KillSwitchEngagedError(f"Kill switch engaged by {st.get('updated_by')}: {st.get('reason')}")
