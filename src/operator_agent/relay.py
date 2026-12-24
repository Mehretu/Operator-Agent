"""Outbound Sim Hours Relay Transport for operator@1.0.0 (no public HTTPS URL required).

Matches the exact relay protocol confirmed in Sim Hours docs:
- Connects OUT to `RELAY_URL` (`/api/mcp/relay`) with `Authorization: Bearer <RELAY_KEY>`.
- Nothing is signed over the relay (authenticated MCP session is the authority).
- Uses separate poll and reply HTTP calls so replies never stall behind a long-poll.
- Exact tools: `endpoint_inbox_next` (wait_s <= 25), `endpoint_reply`, `endpoint_inbox_ack`.
"""

from __future__ import annotations

import json
import signal
import time
from typing import Any

import httpx

from .config import Settings
from .server import OperatorFrontDoor


class RelayPoller:
    def __init__(self, settings: Settings, door: OperatorFrontDoor):
        if not settings.relay_key:
            raise ValueError("RELAY_KEY is required for relay transport.")
        self.relay_url = settings.relay_url.rstrip("/")
        self.headers = {
            "Authorization": f"Bearer {settings.relay_key}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        self.door = door
        self._running = False
        self._rpc_id = 0

    def _call_relay(self, client: httpx.Client, tool: str, args: dict[str, Any], timeout_s: float = 35.0) -> dict[str, Any]:
        self._rpc_id += 1
        payload = {
            "jsonrpc": "2.0",
            "id": self._rpc_id,
            "method": "tools/call",
            "params": {"name": tool, "arguments": args},
        }
        resp = client.post(self.relay_url, json=payload, headers=self.headers, timeout=timeout_s)
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            raise RuntimeError(f"Relay tool '{tool}' error: {data['error']}")
        result = data.get("result") or {}
        if isinstance(result.get("structuredContent"), dict):
            return result["structuredContent"]
        content = result.get("content") or []
        if content and isinstance(content[0], dict) and content[0].get("type") == "text":
            return json.loads(content[0]["text"])
        return result

    def handle_item(self, reply_client: httpx.Client, item: dict[str, Any]) -> None:
        message_id = item.get("message_id")
        if not message_id:
            return
        kind = item.get("kind")
        try:
            if kind == "health":
                out = self.door.call_tool("describe", {})
            elif kind == "call":
                tool_name = item.get("tool") or item.get("name") or ""
                tool_args = item.get("arguments") or item.get("args") or {}
                out = self.door.call_tool(tool_name, tool_args, webhook_id=str(message_id))
            elif kind == "webhook":
                payload = item.get("payload") or item.get("body") or {}
                out = self.door.call_tool("deliver", payload, webhook_id=str(message_id))
            else:
                out = {"ok": True, "ignored_kind": kind}
            self._call_relay(reply_client, "endpoint_reply", {"message_id": message_id, "output": out}, timeout_s=15.0)
        except Exception as exc:
            self._call_relay(
                reply_client,
                "endpoint_reply",
                {"message_id": message_id, "error": {"code": "handler_error", "message": str(exc)[:500]}},
                timeout_s=15.0,
            )

    def run_forever(self) -> None:
        self._running = True

        def _stop(_sig, _frame):
            self._running = False

        signal.signal(signal.SIGINT, _stop)
        signal.signal(signal.SIGTERM, _stop)

        print(f"Relay poller started -> {self.relay_url} (Ctrl+C to stop)")
        with httpx.Client() as poll_client, httpx.Client() as reply_client:
            while self._running:
                try:
                    res = self._call_relay(poll_client, "endpoint_inbox_next", {"wait_s": 20}, timeout_s=30.0)
                    items = res.get("items") or ([res["item"]] if res.get("item") else [])
                    if not items and res.get("message_id"):
                        items = [res]
                    for item in items:
                        self.handle_item(reply_client, item)
                except KeyboardInterrupt:
                    break
                except Exception as exc:
                    print(f"[relay] transient error: {exc}")
                    time.sleep(1.5)
        print("Relay poller stopped cleanly.")
