"""World MCP client for Sim Hours market week (`world.mcp_url` + `operator_token`).

Enforces two hard invariants before every tool call:
1. Never writes to the world after `stop` engages the KillSwitch.
2. Never calls with an expired `operator_token` (`expires_at`).
"""

from __future__ import annotations

from datetime import datetime, timezone
import threading
from typing import Any

import httpx

from .kill_switch import KillSwitch


class WorldClientError(RuntimeError):
    """Raised when a world MCP call is blocked (stopped/expired) or fails."""


def _is_expired(expires_at: str | None) -> bool:
    if not expires_at:
        return False
    try:
        raw = expires_at.replace("Z", "+00:00")
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) >= dt
    except Exception:
        return False


class WorldMcpClient:
    def __init__(self, mcp_url: str, operator_token: str, expires_at: str | None, kill_switch: KillSwitch):
        self.mcp_url = mcp_url.rstrip("/")
        self.operator_token = operator_token
        self.expires_at = expires_at
        self.kill_switch = kill_switch
        self._rpc_id = 0
        self._lock = threading.Lock()
        self._client: httpx.Client | None = None

    def _get_client(self, timeout_s: float) -> httpx.Client:
        if self._client is None or self._client.is_closed:
            # Close idle keep-alive sockets after 30s so 6-10 min gaps between events never hit stale ConnectTimeouts.
            self._client = httpx.Client(
                http2=False,
                limits=httpx.Limits(keepalive_expiry=30.0),
                timeout=httpx.Timeout(timeout_s, connect=10.0, read=timeout_s, write=10.0),
            )
        return self._client

    def _reset_client(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None

    def _post(self, payload: dict[str, Any], timeout_s: float) -> httpx.Response:
        headers = {
            "Authorization": f"Bearer {self.operator_token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        timeout = httpx.Timeout(timeout_s, connect=10.0, read=timeout_s, write=10.0)
        with self._lock:
            try:
                resp = self._get_client(timeout_s).post(self.mcp_url, json=payload, headers=headers, timeout=timeout)
                resp.raise_for_status()
                return resp
            except Exception:
                self._reset_client()
                raise

    def list_tools(self, timeout_s: float = 15.0) -> list[dict[str, Any]]:
        """Inspect all available tool names & JSON Schemas on world.mcp_url (read-only discovery)."""
        if _is_expired(self.expires_at):
            raise WorldClientError(f"Blocked tools/list: operator_token expired at {self.expires_at}.")
        with self._lock:
            self._rpc_id += 1
            rpc_id = self._rpc_id
        payload = {"jsonrpc": "2.0", "id": rpc_id, "method": "tools/list", "params": {}}
        print("[world <-] tools/list (read-only discovery)", flush=True)
        resp = self._post(payload, timeout_s)
        data = resp.json()
        print(f"[world ->] tools/list status={resp.status_code}", flush=True)
        return list((data.get("result") or {}).get("tools") or [])

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None, *, is_write: bool = True, timeout_s: float = 15.0) -> dict[str, Any]:
        if is_write and self.kill_switch.is_engaged():
            raise WorldClientError(f"Blocked world write '{name}': kill switch is engaged after stop.")
        if _is_expired(self.expires_at):
            raise WorldClientError(f"Blocked world call '{name}': operator_token expired at {self.expires_at}.")

        with self._lock:
            self._rpc_id += 1
            rpc_id = self._rpc_id
        payload = {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        }
        print(f"[world <-] tool={name} write={is_write}", flush=True)
        resp = self._post(payload, timeout_s)
        data = resp.json()
        print(f"[world ->] tool={name} status={resp.status_code}", flush=True)
        if "error" in data:
            raise WorldClientError(f"World tool '{name}' failed: {data['error']}")
        result = data.get("result") or {}
        if "structuredContent" in result and isinstance(result["structuredContent"], dict):
            return result["structuredContent"]
        content = result.get("content") or []
        if content and isinstance(content[0], dict) and content[0].get("type") == "text":
            import json
            try:
                return json.loads(content[0]["text"])
            except Exception:
                return {"text": content[0]["text"]}
        return result
