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
from .pretty_log import log_block, log_sep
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
        self.done_ids: dict[str, dict[str, Any]] = {}

    def _call_relay(self, client: httpx.Client, tool: str, args: dict[str, Any], timeout_s: float = 35.0) -> dict[str, Any]:
        self._rpc_id += 1
        payload = {
            "jsonrpc": "2.0",
            "id": self._rpc_id,
            "method": "tools/call",
            "params": {"name": tool, "arguments": args},
        }
        timeout = httpx.Timeout(timeout_s, connect=min(10.0, timeout_s), read=timeout_s, write=min(10.0, timeout_s))
        resp = client.post(self.relay_url, json=payload, headers=self.headers, timeout=timeout)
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

    def _send_reply_with_retry(self, reply_client: httpx.Client, message_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """Retry transient network/TLS timeouts when posting endpoint_reply (safe: first answer wins)."""
        last_exc: Exception | None = None
        for attempt in range(1, 4):
            try:
                if attempt == 1:
                    return self._call_relay(reply_client, "endpoint_reply", {"message_id": message_id, **body}, timeout_s=15.0)
                # Retry on a brand-new connection in case the pooled socket went stale
                with httpx.Client(http2=False) as fresh:
                    return self._call_relay(fresh, "endpoint_reply", {"message_id": message_id, **body}, timeout_s=20.0)
            except Exception as exc:
                last_exc = exc
                log_block("ERR", f"endpoint_reply attempt {attempt}/3 failed for {message_id}: {type(exc).__name__}: {exc}")
                time.sleep(0.5 * attempt)
        assert last_exc is not None
        raise last_exc

    def handle_item(self, reply_client: httpx.Client, item: dict[str, Any]) -> None:
        message_id = item.get("message_id")
        if not message_id:
            return
        mid = str(message_id)
        if mid in self.done_ids:
            # Re-offered after we already answered: resend stored reply without re-executing!
            self._send_reply_with_retry(reply_client, mid, self.done_ids[mid])
            return
        kind = item.get("kind")
        t0 = time.monotonic()
        tool_label = item.get("tool") or item.get("name") or kind
        deadline_note = ""
        if item.get("deadline_ms"):
            try:
                left = float(item["deadline_ms"]) / 1000.0 - time.time()
                deadline_note = f"  left={left:.1f}s"
            except (TypeError, ValueError):
                pass
        log_sep()
        log_block("RELAY", f"← INCOMING  id={mid}  kind={kind}  tool={tool_label}{deadline_note}")

        # Step 0: Acknowledge receipt immediately so Sim Hours knows we claimed this message_id!
        # Keep ack timeout tight (4s) so a transient network stall never eats stop's 15s deadline.
        try:
            self._call_relay(reply_client, "endpoint_inbox_ack", {"message_id": mid}, timeout_s=4.0)
        except Exception as exc:
            log_block("ERR", f"endpoint_inbox_ack warning for {mid}: {type(exc).__name__}: {exc}")

        # Step 1: Run local handler (catch handler bugs separately from reply network timeouts!)
        try:
            if kind == "health":
                out = self.door.call_tool("describe", {})
            elif kind == "call":
                tool_name = item.get("tool") or item.get("name") or ""
                tool_args = item.get("arguments") or item.get("args") or {}
                if item.get("run_id") and isinstance(tool_args, dict):
                    tool_args = {**tool_args, "run_id": tool_args.get("run_id") or item["run_id"]}
                out = self.door.call_tool(tool_name, tool_args, webhook_id=mid)
            elif kind == "webhook":
                payload = item.get("payload") or item.get("body") or item.get("event") or item.get("data") or {}
                if isinstance(payload, str):
                    payload = json.loads(payload)
                out = self.door.call_tool("deliver", payload, webhook_id=mid)
            else:
                out = {"ok": True, "ignored_kind": kind}
            reply_body: dict[str, Any] = {"output": out}
        except Exception as exc:
            ms = int((time.monotonic() - t0) * 1000)
            log_block("ERR", f"!! HANDLER ERROR  id={mid}  tool={tool_label}  {ms}ms  {exc}")
            reply_body = {"error": {"code": "handler_error", "message": str(exc)[:500]}}

        self.done_ids[mid] = reply_body

        # Step 2: Send reply back over Relay with retries (never send handler_error for a network hiccup!)
        try:
            ack = self._send_reply_with_retry(reply_client, mid, reply_body)
            ms = int((time.monotonic() - t0) * 1000)
            log_block("OK", f"→ REPLIED   id={mid}  tool={tool_label}  {ms}ms  ack={ack.get('status', 'ok')}")
        except Exception as exc:
            ms = int((time.monotonic() - t0) * 1000)
            log_block("ERR", f"!! REPLY FAILED   id={mid}  tool={tool_label}  {ms}ms  {exc}")

    def run_forever(self) -> None:
        self._running = True

        def _stop(_sig, _frame):
            self._running = False

        signal.signal(signal.SIGINT, _stop)
        signal.signal(signal.SIGTERM, _stop)

        log_block("RELAY", f"STARTED -> {self.relay_url} (polling every 20s; Ctrl+C to stop)")
        polls = 0
        with httpx.Client(http2=False) as poll_client, httpx.Client(http2=False) as reply_client:
            # Pre-warm reply TCP/TLS socket with a read-only initialize ping (never pops inbox items!)
            try:
                reply_client.post(
                    self.relay_url,
                    json={"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "clientInfo": {"name": "mehretu-operator-agent", "version": "0.1.0"}, "capabilities": {}}},
                    headers=self.headers,
                    timeout=httpx.Timeout(10.0),
                )
                log_block("OK", "reply connection pre-warmed")
            except Exception as exc:
                log_block("RELAY", f"pre-warm skipped ({type(exc).__name__})", color="DIM")

            while self._running:
                try:
                    polls += 1
                    res = self._call_relay(poll_client, "endpoint_inbox_next", {"wait_s": 20}, timeout_s=30.0)
                    items = res.get("items") or ([res["item"]] if res.get("item") else [])
                    if not items and res.get("message_id"):
                        items = [res]
                    if not items and polls % 3 == 0:
                        log_block("RELAY", f"waiting... (polls={polls}, inbox empty)", color="DIM")
                    for item in items:
                        self.handle_item(reply_client, item)
                except KeyboardInterrupt:
                    break
                except Exception as exc:
                    log_block("ERR", f"transient relay error: {exc}")
                    time.sleep(1.5)
        log_block("RELAY", "STOPPED cleanly.")
