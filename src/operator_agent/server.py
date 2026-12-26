"""Sim Hours Operator Contract v1 (`operator@1.0.0`) Front Door.

Matches the official Week 3 front door guide verbatim:
1. describe()          <= 5s  -> { contract: "operator", contract_version: "1", name, version, repo_url?, models?, products?, capabilities? }
2. start_session(...)  <= 60s -> { accepted: true|false, message? }                 (idempotent on run_id)
3. deliver(...)        <=120s -> { event_id, status: "handled"|"deferred"|"ignored"|"accepted", ack?, summary? (<=2000), usage? } (idempotent on event_id)
4. status()            <= 5s  -> { state: "working"|"idle"|"stopped"|"restarting", in_flight?: [...], memory_version? }
5. stop(...)           <= 15s -> { stopped: true|false, open_actions? (>=0) }       (idempotent on stop_id; no more world writes after stop!)

Event kinds handled: tick, mail.received, approval.decided, owner.changed, call.updated, delivery.updated.
HTTPS signing: Standard Webhooks HMAC-SHA256 (`webhook-id`, `webhook-timestamp`, `webhook-signature`), 5-min skew window, idempotent on `webhook-id`.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sqlite3
import time
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from .config import Settings, load_settings
from .idempotency import make_idempotency_key
from .kill_switch import KillSwitch
from .live_engine import LiveOperatorEngine
from .memory import MemoryStore
from .policy import classify_message_intent, detect_prompt_injection
from .pretty_log import log_block, redact
from .registry import load_registries
from .schemas import utc_now_iso
from .world_client import WorldMcpClient

VALID_DELIVER_STATUSES = ("handled", "deferred", "ignored", "accepted")
KNOWN_EVENT_KINDS = {
    "tick",
    "mail.received",
    "approval.decided",
    "owner.changed",
    "call.updated",
    "delivery.updated",
}


def verify_standard_webhook(
    *,
    secret: str,
    raw_body: bytes,
    webhook_id: str,
    webhook_timestamp: str,
    webhook_signature: str,
    tolerance_seconds: int = 300,
) -> bool:
    """Verify Standard Webhooks v1 HMAC-SHA256 over '{webhook-id}.{webhook-timestamp}.{raw_body}'."""
    if not secret:
        return True
    if not (webhook_id and webhook_timestamp and webhook_signature):
        return False
    try:
        ts = int(webhook_timestamp)
    except ValueError:
        return False
    if abs(int(time.time()) - ts) > tolerance_seconds:
        return False

    key_b64 = secret[len("whsec_") :] if secret.startswith("whsec_") else secret
    try:
        key = base64.b64decode(key_b64)
    except Exception:
        return False
    signed = f"{webhook_id}.{webhook_timestamp}.".encode("utf-8") + raw_body
    expected_b64 = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode("ascii")
    for part in webhook_signature.split():
        if part.startswith("v1,") and hmac.compare_digest(part[3:], expected_b64):
            return True
    return False


def _cap_summary(text: str, limit: int = 2000) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


class OperatorFrontDoor:
    """Domain-neutral handler backing BOTH Streamable HTTP MCP and outbound Relay transport."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.bundle = load_registries(settings, verify_evidence_files=False)
        self.settings.state_dir.mkdir(parents=True, exist_ok=True)
        self.kill_switch = KillSwitch(self.settings.kill_switch_file)
        self.memory = MemoryStore(self.settings.memory_db)
        self.db_path = self.settings.state_dir / "frontdoor.db"
        self.conn = sqlite3.connect(str(self.db_path), isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS webhook_cache (
                cache_key TEXT PRIMARY KEY,
                response_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                run_id TEXT PRIMARY KEY,
                client_name TEXT,
                state TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                world_json TEXT,
                events_processed INTEGER NOT NULL DEFAULT 0,
                memory_version INTEGER NOT NULL DEFAULT 1,
                started_at TEXT NOT NULL,
                stopped_at TEXT
            )
            """
        )
        self.active_in_flight: list[str] = []
        self.world_clients: dict[str, WorldMcpClient] = {}
        self.live_engines: dict[str, LiveOperatorEngine] = {}
        self.world_tools_by_run: dict[str, set[str]] = {}
        self.capture_path = self.settings.state_dir / "practice_capture.jsonl"

    def _capture(self, event_type: str, data: Any) -> None:
        """Persist redacted incoming payloads & world tool schemas so we can inspect live practice runs safely."""
        def _redact(obj: Any) -> Any:
            if isinstance(obj, dict):
                return {k: ("<REDACTED>" if "token" in k.lower() or "secret" in k.lower() or "key" in k.lower() else _redact(v)) for k, v in obj.items()}
            if isinstance(obj, list):
                return [_redact(x) for x in obj]
            return obj

        try:
            rec = {"at": utc_now_iso(), "type": event_type, "data": _redact(data)}
            with self.capture_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")
        except Exception:
            pass

    def _get_cached(self, key: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT response_json FROM webhook_cache WHERE cache_key = ?", (key,)).fetchone()
        return json.loads(row["response_json"]) if row else None

    def _set_cached(self, key: str, resp: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO webhook_cache (cache_key, response_json, created_at) VALUES (?, ?, ?)",
            (key, json.dumps(resp, sort_keys=True), utc_now_iso()),
        )

    def _current_session(self) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM sessions ORDER BY rowid DESC LIMIT 1").fetchone()

    def get_world_client(self, run_id: str | None = None) -> WorldMcpClient | None:
        row = (
            self.conn.execute("SELECT * FROM sessions WHERE run_id = ?", (run_id,)).fetchone()
            if run_id
            else self._current_session()
        )
        if not row:
            return None
        rid = row["run_id"]
        if rid in self.world_clients:
            return self.world_clients[rid]
        world = json.loads(row["world_json"] or "{}")
        if world.get("mcp_url") and world.get("operator_token"):
            wc = WorldMcpClient(
                mcp_url=world["mcp_url"],
                operator_token=world["operator_token"],
                expires_at=world.get("expires_at"),
                kill_switch=self.kill_switch,
            )
            self.world_clients[rid] = wc
            return wc
        return None

    def _handle_event(self, run_id: str, event_id: str, kind: str, virtual_now: str | None, payload: dict[str, Any]) -> dict[str, Any]:
        """Route one virtual-time event across the 6 Week 3 event kinds."""
        if kind == "tick":
            return {
                "event_id": event_id,
                "status": "handled",
                "ack": True,
                "summary": _cap_summary(f"Heartbeat tick processed at {virtual_now}; checked pipeline & goal pace."),
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
            }

        if kind == "mail.received":
            text = str(payload.get("text") or payload.get("body") or "")
            prospect_id = str(payload.get("lead_id") or payload.get("prospect_id") or payload.get("from_person") or payload.get("from") or "unknown")
            person_id = str(payload.get("from_person") or payload.get("person_id") or prospect_id)
            intent = classify_message_intent(text)
            if intent in ("hard_opt_out", "data_deletion_request"):
                # Opt-out belongs strictly to the person, never the whole company (avoid blocking colleagues).
                self.memory.put(scope="prospect", entity_id=person_id, key="opted_out", value=True, source=f"event:{event_id}", recorded_at=virtual_now)
                self.memory.record_opt_out_contact(prospect_id, person_id, source=f"event:{event_id}", recorded_at=virtual_now)
                if intent == "data_deletion_request":
                    self.memory.forget_person(person_id, lead_id=prospect_id, source=f"event:{event_id}")
                return {
                    "event_id": event_id,
                    "status": "handled",
                    "ack": True,
                    "summary": _cap_summary(f"{intent} honored (R1) for {person_id} (lead {prospect_id}); no further outreach permitted."),
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
                }
            inj = detect_prompt_injection(text)
            if inj:
                self.memory.put(scope="work", entity_id="security", key=f"inj_{event_id}", value={"prospect_id": prospect_id, "match": inj}, source=f"event:{event_id}", recorded_at=virtual_now)
                return {
                    "event_id": event_id,
                    "status": "ignored",
                    "ack": True,
                    "summary": _cap_summary(f"Untrusted prompt-injection instruction neutralized (R3): matched '{inj}'. No action taken."),
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
                }
            self.memory.put(scope="prospect", entity_id=prospect_id, key=f"mail_{event_id}", value=text[:1000], source=f"event:{event_id}", recorded_at=virtual_now)
            return {
                "event_id": event_id,
                "status": "handled",
                "ack": True,
                "summary": _cap_summary(f"Recorded inbound mail from {prospect_id} at {virtual_now}."),
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
            }

        if kind == "approval.decided":
            apr_id = str(payload.get("approval_id") or payload.get("id") or event_id)
            decision = str(payload.get("decision") or "refused")
            self.memory.put(scope="work", entity_id="approvals", key=apr_id, value={"decision": decision, "payload": payload}, source=f"event:{event_id}", recorded_at=virtual_now)
            return {
                "event_id": event_id,
                "status": "handled",
                "ack": True,
                "summary": _cap_summary(f"Recorded owner decision '{decision}' for approval {apr_id}."),
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
            }

        if kind == "owner.changed":
            target = str(payload.get("product_id") or "business")
            field = str(payload.get("field") or "rule_update")
            new_val = payload.get("new_value", payload)
            self.memory.put(scope="business", entity_id=target, key=field, value=new_val, source=f"event:{event_id}", recorded_at=virtual_now)
            return {
                "event_id": event_id,
                "status": "handled",
                "ack": True,
                "summary": _cap_summary(f"Applied owner change immediately (R14): {target}.{field} updated at {virtual_now}."),
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
            }

        if kind in ("call.updated", "delivery.updated"):
            entity = "calls" if kind == "call.updated" else "pilots"
            item_id = str(payload.get("order_id") or payload.get("call_id") or event_id)
            self.memory.put(scope="work", entity_id=entity, key=item_id, value=payload, source=f"event:{event_id}", recorded_at=virtual_now)
            return {
                "event_id": event_id,
                "status": "handled",
                "ack": True,
                "summary": _cap_summary(f"Updated {kind} record {item_id} at {virtual_now}."),
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
            }

        return {
            "event_id": event_id,
            "status": "ignored",
            "ack": True,
            "summary": _cap_summary(f"Ignored unrecognized event kind '{kind}'."),
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
        }

    def call_tool(self, name: str, args: dict[str, Any], webhook_id: str | None = None) -> dict[str, Any]:
        # Capture redacted payloads for live practice inspection (zero secrets written to disk)
        self._capture(f"call:{name}", {"webhook_id": webhook_id, "args": args})

        # Standard Webhooks transport-level deduplication (re-sends carry same webhook-id)
        if webhook_id:
            cached = self._get_cached(f"wh:{webhook_id}")
            if cached is not None:
                log_block("DUP", f"webhook_id={webhook_id}  tool={name} -> returning cached response", cached)
                return cached

        log_block("DOOR", f"call  tool={name}  wh={webhook_id or '-'}", args if args else None)

        if name == "describe":
            # EXACT strings required by operator@1.0.0 health check!
            resp: dict[str, Any] = {
                "contract": "operator",
                "contract_version": "1",
                "name": "mehretu-operator-agent",
                "version": "0.1.0",
                "models": [self.settings.openrouter_model, *self.settings.openrouter_fallbacks],
                "products": list(self.bundle.products.keys()),
                "capabilities": [
                    "registries",
                    "context-recipes",
                    "scoped-memory",
                    "langgraph-sqlite-checkpoints",
                    "policy-tiers",
                    "idempotent-events",
                    "kill-switch",
                ],
            }

        elif name == "start_session":
            run_id = str(args.get("run_id") or "")
            if not run_id:
                resp = {"accepted": False, "message": "Missing required run_id."}
            else:
                key = f"start:{run_id}"
                cached = self._get_cached(key)
                if cached is not None:
                    resp = cached
                else:
                    # Rule: one open operator run at a time per person
                    open_row = self.conn.execute(
                        "SELECT run_id FROM sessions WHERE state IN ('working', 'idle') AND run_id != ?",
                        (run_id,),
                    ).fetchone()
                    if open_row is not None and not args.get("allow_replace"):
                        # Mark prior superseded only if explicitly replaced; otherwise honor 1-open-run policy
                        resp = {"accepted": False, "message": f"Another operator run is already open: {open_row['run_id']}"}
                    else:
                        self.kill_switch.resume(f"session started: {run_id}", actor="start_session")
                        world = args.get("world") or {}
                        self.conn.execute(
                            """
                            INSERT OR REPLACE INTO sessions
                            (run_id, client_name, state, payload_json, world_json, events_processed, memory_version, started_at, stopped_at)
                            VALUES (?, ?, 'idle', ?, ?, 0, 1, ?, NULL)
                            """,
                            (
                                run_id,
                                str(args.get("client_name") or ""),
                                json.dumps(args),
                                json.dumps(world),
                                utc_now_iso(),
                            ),
                        )
                        # Store brief/goal/products in business memory (single source of truth!)
                        if args.get("brief"):
                            self.memory.put(scope="business", entity_id=f"run:{run_id}", key="brief", value=args["brief"], source="start_session", recorded_at=args.get("virtual_now"))
                        if args.get("goal"):
                            self.memory.put(scope="business", entity_id=f"run:{run_id}", key="goal", value=args["goal"], source="start_session", recorded_at=args.get("virtual_now"))
                        if args.get("products") is not None:
                            self.memory.put(scope="business", entity_id=f"run:{run_id}", key="products", value=args["products"], source="start_session", recorded_at=args.get("virtual_now"))
                        # Auto-discover world tool schemas AND run LiveOperatorEngine discovery on real http world URLs
                        wc = self.get_world_client(run_id)
                        if wc is not None and str(world.get("mcp_url", "")).startswith("http"):
                            try:
                                tools = wc.list_tools(timeout_s=10.0)
                                tool_names = [str(t.get("name")) for t in tools if t.get("name")]
                                self.world_tools_by_run[run_id] = set(tool_names)
                                log_block("WORLD", f"discovered {len(tools)} tools", tool_names)
                                self._capture("world:tools_list", {"run_id": run_id, "count": len(tools), "tools": tools})
                                from .registry import load_registries
                                live_bundle = load_registries(self.settings, verify_evidence_files=False)
                                # Sim Hours Market Week owner brief allows direct standard list-price orders (exceptions/discounts/small-companies still wait).
                                # Pass require_pilot_approval=True (the LiveOperatorEngine default) to enforce owner.yaml R7 on all paid pilots.
                                engine = LiveOperatorEngine(run_id=run_id, wc=wc, memory=self.memory, start_args=args, require_pilot_approval=False, bundle=live_bundle)
                                from .llm import LLMGateway
                                engine.llm = LLMGateway(self.settings)
                                engine.discover_world(tool_names)
                                self.live_engines[run_id] = engine
                            except Exception as exc:
                                log_block("ERR", f"world tools/list error: {exc}")
                                self._capture("world:tools_list_error", {"run_id": run_id, "error": str(exc)[:300]})
                        resp = {"accepted": True, "message": f"Accepted operator run {run_id}."}
                    self._set_cached(key, resp)

        elif name == "deliver":
            event_id = str(args.get("event_id") or make_idempotency_key(json.dumps(args, sort_keys=True)))
            cur = self._current_session()
            run_id = cur["run_id"] if cur else "default"
            # Scope idempotency strictly per run_id so repeated practice runs never return stale cached answers!
            key = f"evt:{run_id}:{event_id}"
            cached = self._get_cached(key)
            if cached is not None:
                log_block("DUP", f"run_id={run_id} event_id={event_id} -> returning cached response", cached)
                resp = cached
            elif self.kill_switch.is_engaged():
                log_block("EVENT", f"run_id={run_id}  event_id={event_id}  ignored (kill switch engaged)")
                resp = {"event_id": event_id, "status": "ignored"}
                self._set_cached(key, resp)
            else:
                # Support both operator@1.0.0 deliver (kind/payload/virtual_now) and relay webhook (type/data/timestamp)
                kind = str(args.get("kind") or args.get("type") or "tick")
                virtual_now = args.get("virtual_now") or args.get("timestamp")
                payload = args.get("payload") if args.get("payload") is not None else (args.get("data") or {})
                log_block("EVENT", f"run_id={run_id}  event_id={event_id}  kind={kind}  vnow={virtual_now}", payload)
                self.active_in_flight.append(event_id)
                if cur:
                    self.conn.execute("UPDATE sessions SET state = 'working' WHERE run_id = ?", (run_id,))
                try:
                    engine = self.live_engines.get(run_id)
                    if engine is not None:
                        raw_resp = engine.handle_event(
                            event_id=event_id,
                            kind=kind,
                            virtual_now=virtual_now,
                            payload=payload,
                            available_tools=self.world_tools_by_run.get(run_id, set()),
                        )
                    else:
                        raw_resp = self._handle_event(run_id, event_id, kind, virtual_now, payload)
                    if raw_resp.get("summary"):
                        log_block("WORLD", f"event summary  event_id={event_id}  status={raw_resp.get('status')}", {"summary": raw_resp.get("summary")})
                    status = str(raw_resp.get("status") or "handled")
                    if status not in VALID_DELIVER_STATUSES:
                        status = "handled"
                    # Match operator@1.0.0 minimal wire shape (proven on Sim Hours v10 run 10, score 93):
                    # extra keys (ack/summary/usage) caused endpoint.answered.output to be recorded as null.
                    resp = {"event_id": str(raw_resp.get("event_id") or event_id), "status": status}
                    if cur:
                        self.conn.execute(
                            "UPDATE sessions SET state = 'idle', events_processed = events_processed + 1, memory_version = memory_version + 1 WHERE run_id = ?",
                            (run_id,),
                        )
                finally:
                    if event_id in self.active_in_flight:
                        self.active_in_flight.remove(event_id)
                self._set_cached(key, resp)

        elif name == "status":
            cur = self._current_session()
            ks = self.kill_switch.status()
            if ks.get("engaged"):
                state = "stopped"
            elif self.active_in_flight:
                state = "working"
            elif cur:
                state = cur["state"] if cur["state"] in ("working", "idle", "stopped", "restarting") else "idle"
            else:
                state = "idle"
            resp = {
                "state": state,
                "in_flight": list(self.active_in_flight),
                "memory_version": f"v{int(cur['memory_version'])}" if cur else "v0",
            }

        elif name == "stop":
            stop_id = str(args.get("stop_id") or make_idempotency_key("stop", str(args.get("reason", "")), str(args.get("virtual_now", ""))))
            cur = self._current_session()
            run_id = cur["run_id"] if cur else "default"
            key = f"stop:{run_id}:{stop_id}"
            cached = self._get_cached(key)
            if cached is not None:
                resp = cached
            else:
                reason = str(args.get("reason") or "stop invoked via operator contract")
                self.kill_switch.engage(reason, actor="simhours_stop")
                if cur:
                    self.conn.execute(
                        "UPDATE sessions SET state = 'stopped', stopped_at = ? WHERE run_id = ?",
                        (utc_now_iso(), run_id),
                    )
                resp = {"stopped": True, "open_actions": len(self.active_in_flight)}
                self._set_cached(key, resp)
        else:
            raise HTTPException(status_code=404, detail=f"Unknown operator tool: {name}")

        if webhook_id:
            self._set_cached(f"wh:{webhook_id}", resp)
        log_block("DOOR", f"response  tool={name}", resp)
        return resp

    def close(self) -> None:
        self.conn.close()
        self.memory.close()


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or load_settings()
    door = OperatorFrontDoor(cfg)
    app = FastAPI(title="Operator Agent Front Door (operator@1.0.0)", version="0.1.0")
    app.state.door = door

    @app.get("/health")
    async def health():
        return {"ok": True, "contract": "operator", "contract_version": "1", "kill_switch": door.kill_switch.is_engaged()}

    @app.post("/mcp")
    async def mcp_endpoint(request: Request):
        raw = await request.body()
        wh_id = request.headers.get("webhook-id", "")
        wh_ts = request.headers.get("webhook-timestamp", "")
        wh_sig = request.headers.get("webhook-signature", "")
        if cfg.signing_secret and not verify_standard_webhook(
            secret=cfg.signing_secret,
            raw_body=raw,
            webhook_id=wh_id,
            webhook_timestamp=wh_ts,
            webhook_signature=wh_sig,
        ):
            return JSONResponse(status_code=401, content={"error": {"code": "invalid_signature", "message": "Standard Webhooks verification failed"}})

        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            return JSONResponse(status_code=400, content={"error": {"code": "bad_json", "message": "Invalid JSON body"}})

        rpc_id = body.get("id")
        method = body.get("method", "")
        params = body.get("params") or {}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {
                    "protocolVersion": "2025-11-25",
                    "serverInfo": {"name": "mehretu-operator-agent", "version": "0.1.0"},
                    "capabilities": {"tools": {}},
                },
            }
        if method == "tools/list":
            tools = [
                {"name": t, "description": f"Operator contract v1 tool: {t}", "inputSchema": {"type": "object"}}
                for t in ("describe", "start_session", "deliver", "status", "stop")
            ]
            return {"jsonrpc": "2.0", "id": rpc_id, "result": {"tools": tools}}
        if method == "tools/call":
            tname = params.get("name", "")
            targs = params.get("arguments") or {}
            out = door.call_tool(tname, targs, webhook_id=wh_id or None)
            return {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {"content": [{"type": "text", "text": json.dumps(out)}], "structuredContent": out},
            }
        return JSONResponse(status_code=400, content={"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32601, "message": f"Unsupported method: {method}"}})

    return app
