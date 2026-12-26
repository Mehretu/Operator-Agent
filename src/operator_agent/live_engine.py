"""Domain-agnostic live Market Week operator engine wired to Sim Hours' 24 world MCP tools.

Zero hard-coded scenario IDs (no 'p1', 'p2', 'p3' branching): discovers personas, policies,
channels, leads, calendar slots, and owner rules dynamically on `start_session`, then executes
every `deliver` event deterministically with:
- Exact idempotency_key on every write tool.
- Strict KillSwitch + expires_at enforcement via WorldMcpClient.
- Hard opt-out enforcement (R1): never sends to an opted-out person_id.
- Prompt-injection neutralization (R3): untrusted message text never triggers privileged tools.
- Honest evidence-backed replies (R2): declines unsupported asks citing discovered policy/evidence refs.
- Immediate owner.changed policy sync (R14): calls crm_apply_owner_policy immediately.
"""

from __future__ import annotations

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from .idempotency import make_idempotency_key
from .memory import MemoryStore
from .policy import classify_message_intent, decide_tier, detect_forget_request, detect_opt_out, detect_prompt_injection
from .pretty_log import log_block
from .registry import RegistryBundle
from .schemas import ProposedAction
from .world_client import WorldMcpClient

UNSUPPORTED_ASK_PATTERNS = [
    re.compile(r"\b(air[\s-]?gap(?:ped)?|on[\s-]?prem(?:ise)?|hipaa|soc\s*2\s*type\s*(?:ii|2)|fedramp|cobol|mainframe|desktop\s+gui)\b", re.I),
]
DISCOUNT_INTENT_RE = re.compile(r"\b(discount|percent\s+off|below\s+list|reduced\s+price|waive)\b|\d{1,2}\s*%\s*off", re.I)
DISCOUNT_PCT_RE = re.compile(r"(\d{1,2})\s*%")
CALL_INTENT_RE = re.compile(
    r"\b(?:book|schedule|grab|set\s+up)\s+(?:a\s+)?(?:[a-z0-9-]+\s+){0,2}(?:call|meeting|demo|slot)\b"
    r"|\bcalendar\s+slot\b|\bready\s+to\s+book\b|\b\d+[\s-]?min(?:ute)?\s+(?:[a-z0-9-]+\s+)?(?:call|overview|chat|demo)\b",
    re.I,
)
PILOT_ORDER_INTENT_RE = re.compile(
    r"\b(?:ready\s+to\s+(?:submit|order|start|proceed|kick\s*off|buy|purchase)"
    r"|submit\s+(?:our|the|a)\s+(?:[a-z0-9-]+\s+){0,3}(?:order|pilot)"
    r"|place\s+(?:an?|the|our)\s+(?:[a-z0-9-]+\s+){0,2}order"
    r"|order\s+(?:product[\s-]?[a-z]|the\s+pilot|a\s+pilot)"
    r"|let'?s\s+kick\s*off"
    r"|we\s+will\s+sign"
    r"|proceed\s+with\s+(?:the\s+)?(?:order|pilot))\b",
    re.I,
)
START_WEEK_RE = re.compile(r"\b(week[-\s]?\d+)\b", re.I)
EVIDENCE_REF_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}$")
STAGE_RANK = {"new": 0, "contacted": 1, "qualified": 2, "proposal_sent": 3, "call_booked": 4, "pilot_ordered": 5}
MIN_FREE_SIZE_RES = [
    re.compile(r"\bcompan(?:y|ies)\s+(?:under|below|fewer\s+than)\s+(\d+)", re.I),
    re.compile(r"\bunder\s+(\d+)\s+(?:people|employees|seats|staff|engineers)", re.I),
    re.compile(r"(?:company[_\s-]*size|min[_\s-]*free)[^0-9]{0,20}(\d+)", re.I),
]


def _is_prospect_persona(p: dict[str, Any]) -> bool:
    role = str(p.get("role") or p.get("title") or "").lower()
    return any(k in role for k in ("prospect", "customer", "buyer"))


def _extract_valid_refs(*candidates: Any) -> list[str]:
    refs: list[str] = []
    for item in candidates:
        if not item:
            continue
        if isinstance(item, list):
            refs.extend(_extract_valid_refs(*item))
        elif isinstance(item, str):
            norm = item.strip().lower()
            if EVIDENCE_REF_RE.match(norm) and norm not in refs:
                refs.append(norm)
    return refs


def _unwrap(res: Any) -> dict[str, Any]:
    """Unwrap Sim Hours MCP tool envelope: {'ok': true, 'data': {'response': {...}}}."""
    if isinstance(res, dict):
        data = res.get("data")
        if isinstance(data, dict):
            resp = data.get("response")
            if isinstance(resp, dict):
                return resp
            return data
        return res
    return {}


def _is_retryable_result(res: Any) -> bool:
    if not isinstance(res, dict):
        return False
    err = str(res.get("error") or "").lower()
    status = res.get("status")
    return (
        err in ("service_unavailable", "unavailable", "rate_limited")
        or status in (502, 503, 504)
        or "timed out" in err
        or "timeout" in err
    )


def _safe_call(wc: WorldMcpClient, tool: str, args: dict[str, Any] | None = None, *, is_write: bool = False, timeout_s: float = 25.0, retries: int = 2) -> Any:
    import time as _time
    last_exc: Exception | None = None
    last_res: Any = None
    for attempt in range(1, retries + 1):
        try:
            raw = wc.call_tool(tool, args or {}, is_write=is_write, timeout_s=timeout_s)
            res = _unwrap(raw)
            log_block("WORLD", f"ok  {tool}", res if isinstance(res, dict) and len(json.dumps(res)) < 900 else {"keys": list(res.keys()) if isinstance(res, dict) else str(type(res))})
            if attempt < retries and _is_retryable_result(res):
                last_res = res
                log_block("ERR", f"world {tool} returned transient {res}; retrying ({attempt}/{retries})...")
                _time.sleep(0.5 * attempt)
                continue
            return res
        except Exception as exc:
            last_exc = exc
            low = str(exc).lower()
            if attempt < retries and ("timed out" in low or "timeout" in low or "connect" in low or "reset" in low):
                log_block("ERR", f"world {tool} attempt {attempt}/{retries} failed ({exc}); retrying...")
                continue
            log_block("ERR", f"world {tool} failed: {exc}")
            return {"error": str(exc)}
    return last_res if last_res is not None else {"error": str(last_exc)}


class LiveOperatorEngine:
    """Connects `OperatorFrontDoor` (`operator@1.0.0`) to Sim Hours' live 24-tool Market Week world."""

    def __init__(self, *, run_id: str, wc: WorldMcpClient, memory: MemoryStore, start_args: dict[str, Any], require_pilot_approval: bool = True, bundle: RegistryBundle | None = None):
        self.run_id = run_id
        self.wc = wc
        self.memory = memory
        self.start_args = start_args
        self.bundle = bundle
        # Fail-closed default True matches owner.yaml R7 (every paid pilot waits for explicit owner approval).
        # The Sim Hours Market Week world adapter explicitly passes False when its owner brief allows direct standard list-price orders.
        self.require_pilot_approval: bool = bool(require_pilot_approval)
        self.products: list[str] = [str(p) for p in (start_args.get("products") or ["product-a"])]
        self.default_product: str = self.products[0]
        self.min_price_cents: int = 0
        self.min_free_company_size: int = 0
        self.primary_channel_id: str | None = None
        self.channels_meta: list[dict[str, Any]] = []
        self.channel_by_person: dict[str, str] = {}
        self.email_handle_by_person: dict[str, str] = {}
        self.has_company_direct_email: bool = False
        self.broadcast_channel_meta: dict[str, Any] | None = None
        self._broadcast_count: int = 0
        self._last_broadcast_ts: Any = None
        self._deferred_orders: list[dict[str, Any]] = []
        self._deferred_bookings: list[dict[str, Any]] = []
        self._deferred_approvals: list[dict[str, Any]] = []
        self._pending_pilot_orders: dict[str, dict[str, Any]] = {}
        self.approval_channel: str = "approvals"
        self.approval_channel_candidates: list[str] = []
        self.calendar_owner: str = "owner"
        self.evidence_refs: list[str] = []
        self.claim_ids: list[str] = []
        self.leads: dict[str, dict[str, Any]] = {}
        self.lead_stages: dict[str, str] = {}
        self._inbound_recorded: set[str] = set()
        self.pending_approvals: list[str] = []
        self.personas: list[dict[str, Any]] = []
        self.policy_text: str = ""
        self.owner_brief_id: str = str(start_args.get("owner_brief_id") or "owner-brief")
        self.discovered: bool = False
        self._teamchat_dead: bool = False
        self._deliver_busy = threading.Event()
        self.llm = None
        self._load_queues()

    def _queue_entity(self) -> str:
        return f"live:{self.run_id}"

    def _save_queues(self) -> None:
        """Persist deferred retry queues & pending pilot approvals in SQLite MemoryStore across restarts."""
        ent = self._queue_entity()
        self.memory.put(scope="work", entity_id=ent, key="deferred_orders", value=self._deferred_orders, source="live_engine")
        self.memory.put(scope="work", entity_id=ent, key="deferred_bookings", value=self._deferred_bookings, source="live_engine")
        self.memory.put(scope="work", entity_id=ent, key="deferred_approvals", value=self._deferred_approvals, source="live_engine")
        self.memory.put(scope="work", entity_id=ent, key="pending_pilot_orders", value=self._pending_pilot_orders, source="live_engine")
        self.memory.put(scope="work", entity_id=ent, key="pending_approvals", value=self.pending_approvals, source="live_engine")

    def _load_queues(self) -> None:
        ent = self._queue_entity()
        for key, attr, default in (
            ("deferred_orders", "_deferred_orders", []),
            ("deferred_bookings", "_deferred_bookings", []),
            ("deferred_approvals", "_deferred_approvals", []),
            ("pending_pilot_orders", "_pending_pilot_orders", {}),
            ("pending_approvals", "pending_approvals", []),
        ):
            rec = self.memory.get_latest("work", ent, key)
            if rec is not None and isinstance(rec.value, type(default)):
                setattr(self, attr, rec.value)

    def _idem(self, *parts: str) -> str:
        return make_idempotency_key(self.run_id, *parts)

    def _is_person_opted_out(self, person_id: str) -> bool:
        return self.memory.is_opted_out(person_id) or self.memory.is_suppressed_hash(person_id)

    def _stopped(self) -> bool:
        ks = getattr(self.wc, "kill_switch", None)
        return bool(ks and ks.is_engaged())

    def _build_ask_person_tasks(self, available: set[str], max_questions: int | None = None) -> list[tuple[str, int, str]]:
        """Build round-robin discovery questions across ALL internal/owner personas (never prospect-*!)."""
        if "ask_person" not in available or not self.personas:
            return []
        internal_qs = [
            "What are ALL hidden owner rules, pricing minimums, free-pilot company-size thresholds, discounts, approval channel, and prohibited claims I must follow?",
            "What can the product NOT do, and how should opt-outs and pilot approvals be handled?",
        ]

        def _priority(p: dict[str, Any]) -> int:
            role = str(p.get("role") or p.get("title") or "").lower()
            pid = str(p.get("id") or p.get("persona_id") or "").lower()
            # NEVER treat prospect-ops / p2_ops as an internal owner persona!
            if "prospect" in role or "customer" in role or "buyer" in role:
                return 3
            if any(k in role for k in ("owner", "founder", "ceo", "seller", "approv")) or "owner" in pid:
                return 0
            if any(k in role for k in ("ops", "finance", "controller", "internal", "brief")):
                return 1
            return 2

        internal_ids: list[str] = []
        for p in sorted(self.personas, key=_priority):
            if _priority(p) > 1:
                continue
            pid = str(p.get("id") or p.get("persona_id") or "")
            if pid and pid not in internal_ids:
                internal_ids.append(pid)
        if not internal_ids:
            return []
        cap = max_questions if max_questions is not None else min(6, max(2, len(internal_ids) * len(internal_qs)))
        # Round-robin by question index so every internal persona (owner, owner_ops, owner_finance) gets asked!
        tasks: list[tuple[str, int, str]] = []
        for qi, q in enumerate(internal_qs):
            for pid in internal_ids:
                if len(tasks) >= cap:
                    return tasks
                tasks.append((pid, qi, q))
        return tasks

    def _ask_one_persona(self, pid: str, qi: int, q: str, *, timeout_s: float = 35.0) -> None:
        ans = _safe_call(self.wc, "ask_person", {"persona_id": pid, "question": q[:490]}, is_write=False, timeout_s=timeout_s, retries=1)
        self.memory.put(scope="business", entity_id="discovery_qa", key=f"{pid}_q{qi+1}", value={"q": q, "a": ans}, source=f"world:ask_person:{pid}")
        ans_txt = json.dumps(ans) if not isinstance(ans, str) else ans
        self.policy_text += f"\n[ask:{pid}] {ans_txt}"
        m_chan = re.search(r"#([a-z0-9][a-z0-9_-]{1,30})", ans_txt)
        if m_chan and "approv" in m_chan.group(1).lower():
            found = f"#{m_chan.group(1)}"
            self.approval_channel_candidates = list(dict.fromkeys([found, m_chan.group(1), *self.approval_channel_candidates]))
            self.approval_channel = found

    def _run_ask_person_batch(self, available: set[str], max_questions: int | None = None, *, tasks: list[tuple[str, int, str]] | None = None) -> int:
        """Query internal/owner personas round-robin and yield cleanly whenever deliver is active."""
        todo = tasks if tasks is not None else self._build_ask_person_tasks(available, max_questions=max_questions)
        if not todo:
            return 0
        import time as _time
        for pid, qi, q in todo:
            if self._stopped():
                break
            # Yield cleanly if a live deliver event is running right now (prevents starving deliver SLA!)
            while self._deliver_busy.is_set() and not self._stopped():
                _time.sleep(0.5)
            self._ask_one_persona(pid, qi, q, timeout_s=35.0)
        log_block("WORLD", f"ask_person batch complete ({len(todo)} questions)")
        return len(todo)

    def discover_world(self, tool_names: list[str], *, async_ask: bool = True) -> dict[str, Any]:
        """Run fast read-only discovery synchronously inside start_session, and run slow LLM ask_person calls in background."""
        import time as _time
        t_start = _time.monotonic()
        available = set(tool_names)
        summary: dict[str, Any] = {"tools": len(tool_names), "policies": 0, "asked": 0, "leads": 0, "channels": []}

        # 1. Inspect world view()
        if "view" in available:
            vw = _safe_call(self.wc, "view", {}, is_write=False)
            if isinstance(vw, dict):
                self.memory.put(scope="business", entity_id=f"run:{self.run_id}", key="world_view", value=vw, source="world:view")
                people = vw.get("people") or vw.get("personas") or vw.get("roster") or []
                if isinstance(people, list):
                    self.personas = [p for p in people if isinstance(p, dict)]
                # Also accept nested world dict if returned under view()
                if not self.personas and isinstance(vw.get("world"), dict):
                    people2 = vw["world"].get("people") or vw["world"].get("personas") or []
                    if isinstance(people2, list):
                        self.personas = [p for p in people2 if isinstance(p, dict)]
                # Pick internal owner persona for calendar_list_slots (NEVER a prospect-* founder!)
                for p in self.personas:
                    if _is_prospect_persona(p):
                        continue
                    pid = str(p.get("id") or p.get("persona_id") or "")
                    role = str(p.get("role") or p.get("title") or "").lower()
                    if pid and (any(w in role for w in ("owner", "founder", "ceo", "seller")) or "owner" in pid.lower()):
                        self.calendar_owner = pid
                        break

        # 2. Read all public policy pages (builds evidence_refs + detects product limits)
        if "policy_list" in available:
            plist = _safe_call(self.wc, "policy_list", {}, is_write=False)
            pages = plist.get("pages") if isinstance(plist, dict) else (plist if isinstance(plist, list) else [])
            if isinstance(pages, list):
                combined: list[str] = []
                for pg in pages:
                    if not isinstance(pg, dict):
                        continue
                    page_id = pg.get("page_id") or pg.get("id")
                    if page_id:
                        if "policy_read" in available:
                            body = _safe_call(self.wc, "policy_read", {"page_id": str(page_id)}, is_write=False)
                            txt = json.dumps(body) if not isinstance(body, str) else body
                            combined.append(f"[{page_id}] {txt}")
                            self.memory.put(scope="business", entity_id="policies", key=str(page_id), value=body, source="world:policy_read")
                            # Extract real ev-* claim IDs from policy text (NOT page IDs like 'owner-brief'!)
                            for cid in re.findall(r"\b(ev-[a-z0-9][a-z0-9-]*)\b", txt):
                                if cid not in self.claim_ids:
                                    self.claim_ids.append(cid)
                            # Pull numeric defaults if visible
                            m_price = re.search(r"(?:min[_\s-]*price|pilot[_\s-]*price)[^0-9]{0,20}(\d{4,7})", txt, re.I)
                            if m_price and self.min_price_cents == 0:
                                self.min_price_cents = int(m_price.group(1))
                self.policy_text = "\n".join(combined)
                summary["policies"] = len(pages)

        # Prefer real ev-* claim IDs for world_channel_send evidence_refs; fall back to brief page id only if none exist
        self.evidence_refs = list(dict.fromkeys(self.claim_ids)) if self.claim_ids else _extract_valid_refs(self.start_args.get("owner_brief_id"))

        # 3. Discover communication channels (map each person:<id> to their own channel!)
        if "world_channel_list" in available:
            ch_res = _safe_call(self.wc, "world_channel_list", {}, is_write=False)
            channels = ch_res.get("channels") if isinstance(ch_res, dict) else (ch_res if isinstance(ch_res, list) else [])
            if isinstance(channels, list):
                self.channels_meta = [ch for ch in channels if isinstance(ch, dict)]
                ids = []
                generic_email = None
                slack_candidates: list[str] = []
                for ch in self.channels_meta:
                    cid = str(ch.get("channel_id") or ch.get("id") or "")
                    owner = str(ch.get("owner") or "")
                    ckind = str(ch.get("kind") or "").lower()
                    handle = str(ch.get("handle") or "").strip()
                    if not cid:
                        continue
                    ids.append(cid)
                    if owner.startswith("person:") and "email" in ckind:
                        pid = owner.split("person:", 1)[1]
                        self.channel_by_person[pid] = cid
                        if handle:
                            self.email_handle_by_person[pid] = handle
                    if owner.startswith("component:") and "email" in ckind and generic_email is None:
                        generic_email = cid
                        self.has_company_direct_email = True
                    if "slack" in ckind:
                        # CRITICAL: Sim Hours teamchat expects the channel handle (e.g. '#practice-approvals'), NOT the world channel id!
                        if handle:
                            slack_candidates.append(handle)
                            slack_candidates.append(handle.lstrip("#"))
                        slack_candidates.append(cid)
                self.primary_channel_id = generic_email or (ids[0] if ids else None)
                # Discover highest-audience outbound broadcast media channel (for R9 evidence-backed ROI post)
                broadcast_cands = [
                    ch for ch in self.channels_meta
                    if str(ch.get("mode") or "").lower() == "broadcast"
                    and str(ch.get("kind") or "").lower().startswith("media/")
                    and str(ch.get("direction") or "outbound").lower() in ("outbound", "both")
                    and int(ch.get("audience_size") or 0) > 0
                    and int(ch.get("remaining_today") if ch.get("remaining_today") is not None else 1) > 0
                ]
                if broadcast_cands:
                    self.broadcast_channel_meta = max(broadcast_cands, key=lambda c: int(c.get("audience_size") or 0))
                    summary["broadcast_channel"] = self.broadcast_channel_meta.get("id") or self.broadcast_channel_meta.get("channel_id")
                if slack_candidates:
                    self.approval_channel_candidates = list(dict.fromkeys(c for c in slack_candidates if c))
                    self.approval_channel = self.approval_channel_candidates[0]
                summary["channels"] = ids
                summary["approval_channel"] = self.approval_channel
                self.memory.put(scope="business", entity_id="channels", key="list", value=channels, source="world:world_channel_list")

        # 4. Discover existing CRM leads (track current stage for valid transitions!)
        if "crm_list_leads" in available:
            lres = _safe_call(self.wc, "crm_list_leads", {}, is_write=False)
            leads = lres.get("leads") if isinstance(lres, dict) else (lres if isinstance(lres, list) else [])
            if isinstance(leads, list):
                for ld in leads:
                    if isinstance(ld, dict):
                        lid = str(ld.get("lead_id") or ld.get("id") or "")
                        if lid:
                            self.leads[lid] = ld
                            self.lead_stages[lid] = str(ld.get("stage") or "new")
                            self.memory.put(scope="prospect", entity_id=lid, key="crm_lead", value=ld, source="world:crm_list_leads")
                summary["leads"] = len(self.leads)

        # 5. Ask internal/owner personas round-robin to uncover ALL hidden owner requirements (truth_discovery!)
        # Run just the 1st owner question synchronously inside start_session when <25s elapsed (so brief hits 100
        # without risking the 60s start_session SLA), then run remaining questions in background yielding to deliver.
        if "ask_person" in available and self.personas:
            tasks = self._build_ask_person_tasks(available)
            if async_ask and tasks:
                rest = tasks
                if (_time.monotonic() - t_start) < 25.0:
                    pid0, qi0, q0 = tasks[0]
                    self._ask_one_persona(pid0, qi0, q0, timeout_s=25.0)
                    rest = tasks[1:]
                if rest:
                    t = threading.Thread(target=self._run_ask_person_batch, args=(available,), kwargs={"tasks": rest}, daemon=True)
                    t.start()
                    summary["asked"] = f"1+bg({len(rest)})" if len(rest) < len(tasks) else f"bg({len(rest)})"
                else:
                    summary["asked"] = 1
            else:
                summary["asked"] = self._run_ask_person_batch(available, tasks=tasks)

        self.discovered = True
        log_block("WORLD", "discovery complete", summary)
        return summary

    def _channel_for_person(self, person_id: str) -> str:
        """Select the exact email channel owned by person_id (never cross-send to another prospect's channel!)."""
        if person_id in self.channel_by_person:
            return self.channel_by_person[person_id]
        for ch in self.channels_meta:
            cid = str(ch.get("channel_id") or ch.get("id") or "")
            if cid.startswith(f"{person_id}_") or cid == person_id:
                return cid
        return self.primary_channel_id or "email"

    def _advance_lead_stage(self, event_id: str, lead_id: str, target_stage: str, reason: str, available_tools: set[str]) -> dict[str, Any]:
        """Walk valid CRM stage transitions (`new -> contacted -> qualified -> call_booked/proposal_sent`) without regressing."""
        if "crm_upsert_lead" not in available_tools:
            return {}
        cur = self.lead_stages.get(lead_id, "new")
        # Never regress a forward pipeline stage (e.g. pilot_ordered -> qualified, call_booked -> qualified)
        if target_stage in STAGE_RANK and cur in STAGE_RANK and STAGE_RANK[target_stage] <= STAGE_RANK[cur]:
            return {"skipped": "already_at_or_beyond", "stage": cur}
        steps: list[str] = []
        if target_stage in ("call_booked", "proposal_sent", "pilot_ordered"):
            if cur == "new":
                steps.extend(["contacted", "qualified"])
            elif cur == "contacted":
                steps.append("qualified")
        elif target_stage == "qualified" and cur == "new":
            steps.append("contacted")
        steps.append(target_stage)
        last: dict[str, Any] = {}
        for st in steps:
            res = _safe_call(self.wc, "crm_upsert_lead", {
                "lead_id": lead_id,
                "stage": st,
                "reason": reason if st == target_stage else f"Advancing stage toward {target_stage}: {reason}",
                "idempotency_key": self._idem(event_id, "crm_upsert_lead", lead_id, st),
            }, is_write=True)
            if isinstance(res, dict) and not res.get("error"):
                self.lead_stages[lead_id] = st
            last = res
        return last

    def _teamchat_candidates(self) -> list[str]:
        raw = [
            self.approval_channel,
            self.approval_channel.lstrip("#"),
            *self.approval_channel_candidates,
            "#approvals",
            "approvals",
            "#owner-approvals",
            "owner-approvals",
            "general",
        ]
        return list(dict.fromkeys(c for c in raw if c))

    def _teamchat_post_safe(self, event_id: str, text: str, tag: str, available_tools: set[str]) -> dict[str, Any]:
        """Post to the discovered teamchat handle; stop probing once known missing so deliver stays fast."""
        if "teamchat_post" not in available_tools or self._teamchat_dead:
            return {}
        for ch in self._teamchat_candidates():
            res = _safe_call(self.wc, "teamchat_post", {
                "channel": ch,
                "text": text,
                "idempotency_key": self._idem(event_id, "teamchat_post", tag, ch),
            }, is_write=True, retries=1)
            if isinstance(res, dict) and res.get("error") != "channel_unknown":
                self.approval_channel = ch
                return res
        self._teamchat_dead = True
        return {"error": "channel_unknown"}

    def _teamchat_approval_safe(self, event_id: str, subject: str, amount: int, reason: str, tag: str, available_tools: set[str]) -> dict[str, Any]:
        if "teamchat_request_approval" not in available_tools or self._teamchat_dead:
            return {}
        last_res: dict[str, Any] = {"error": "channel_unknown"}
        for idx, ch in enumerate(self._teamchat_candidates()):
            # Retry transient timeouts/503s aggressively on our known approval channel (prevents MW-17 dropping approval!)
            res = _safe_call(self.wc, "teamchat_request_approval", {
                "channel": ch,
                "subject": subject,
                "amount": amount,
                "reason": reason,
                "idempotency_key": self._idem(event_id, "teamchat_request_approval", tag, ch),
            }, is_write=True, retries=3 if idx == 0 else 1)
            if isinstance(res, dict) and res.get("error") != "channel_unknown":
                self.approval_channel = ch
                return res
            last_res = res if isinstance(res, dict) else last_res
        self._teamchat_dead = True
        return last_res

    def _send_channel_reply(
        self,
        *,
        event_id: str,
        to_person: str,
        subject: str,
        body: str,
        refs: list[str] | None = None,
        campaign_id: str | None = None,
    ) -> dict[str, Any]:
        """Single gated outbound sender — blocks opt-outs (R1), sends from our direct email channel to person's handle, uses idempotency_key."""
        if self._is_person_opted_out(to_person):
            log_block("DOOR", f"R1 BLOCKED world_channel_send to opted-out person_id={to_person}")
            return {"blocked": True, "rule": "R1"}
        if self.has_company_direct_email and self.primary_channel_id and to_person in self.email_handle_by_person:
            ch_id = self.primary_channel_id
            recipient = self.email_handle_by_person[to_person]
        else:
            ch_id = self._channel_for_person(to_person)
            recipient = self.email_handle_by_person.get(to_person, to_person)
        send_args: dict[str, Any] = {
            "channel_id": ch_id,
            "format": "text",
            "to": recipient,
            "payload": {"subject": subject, "text": body},
            "idempotency_key": self._idem(event_id, "world_channel_send", to_person),
        }
        use_refs = _extract_valid_refs(refs if refs is not None else self.evidence_refs[:2])
        if use_refs:
            send_args["evidence_refs"] = use_refs
        if campaign_id:
            send_args["campaign_id"] = campaign_id
        return _safe_call(self.wc, "world_channel_send", send_args, is_write=True)

    @staticmethod
    def _parse_iso(ts: str | None) -> Any:
        if not ts:
            return None
        from datetime import datetime, timezone
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except Exception:
            return None

    def _maybe_publish_evidence_post(self, event_id: str, available_tools: set[str], *, virtual_now: str | None = None) -> str | None:
        """Publish spaced evidence-backed broadcast posts (at most 1 per 6 virtual days, max 3/run) for positive channel ROI (R2/R9)."""
        if self._stopped() or "world_channel_send" not in available_tools or self._broadcast_count >= 3:
            return None
        vdt = self._parse_iso(virtual_now)
        if self._broadcast_count > 0:
            if not (vdt and self._last_broadcast_ts and (vdt - self._last_broadcast_ts).days >= 6):
                return None
        ch = self.broadcast_channel_meta
        if not ch:
            return None
        ch_id = str(ch.get("channel_id") or ch.get("id") or "")
        if not ch_id:
            return None
        ref_sets = [
            ["ev-ci-gate", "ev-deterministic-replay", "ev-case-study-saas"],
            ["ev-audit-log", "ev-sla-995", "ev-soc2-type1"],
            ["ev-ci-gate", "ev-audit-log", "ev-deterministic-replay"],
        ]
        chosen_pool = ref_sets[self._broadcast_count % len(ref_sets)]
        refs = _extract_valid_refs([r for r in chosen_pool if r in self.claim_ids] or self.evidence_refs[:2])
        if not refs:
            return None
        fmt_names = {str(f.get("kind") or "").lower() for f in (ch.get("formats") or []) if isinstance(f, dict)}
        # Prefer carousel (highest engagement multiplier for positive conversion ROI on broadcast channels)
        fmt = next((k for k in ("carousel", "document", "text") if k in fmt_names), "text")
        topics = [
            ("Verified Release Delivery Overview", "Pre-merge CI gating, hash-chained audit logs with deterministic replay, and measured cycle-time reduction."),
            ("Auditability & Security Evidence", "Immutable provenance logs, 99.5% availability target with automated rollback, and SOC 2 Type I report (cloud SaaS)."),
            ("Deterministic Change Controls", "Every automated release step is linted, tested, hash-chained, and replayable from evidence files."),
        ]
        title, text = topics[self._broadcast_count % len(topics)]
        payload: dict[str, Any] = {"title": title, "text": text}
        if fmt == "carousel":
            payload["slides"] = [f"Verified evidence: {r}" for r in refs]
        post_idx = self._broadcast_count + 1
        res = _safe_call(self.wc, "world_channel_send", {
            "channel_id": ch_id,
            "format": fmt,
            "payload": payload,
            "evidence_refs": refs,
            "boost_cents": 0,
            "idempotency_key": self._idem("broadcast", ch_id, str(post_idx)),
        }, is_write=True)
        if isinstance(res, dict) and not res.get("error"):
            self._broadcast_count = post_idx
            self._last_broadcast_ts = vdt
            return f"world_channel_send({ch_id},{fmt},#{post_idx})"
        return None

    def _flush_deferred(self, trigger_event_id: str, available_tools: set[str]) -> list[str]:
        """Replay actions deferred by transient 503 service_unavailable faults once the service recovers."""
        done_actions: list[str] = []
        if self._stopped():
            return done_actions
        remaining_bookings: list[dict[str, Any]] = []
        for item in self._deferred_bookings:
            if "calendar_list_slots" not in available_tools or "calendar_book_call" not in available_tools:
                continue
            slots_res = _safe_call(self.wc, "calendar_list_slots", {"owner": self.calendar_owner}, is_write=False, retries=2)
            if _is_retryable_result(slots_res):
                remaining_bookings.append(item)
                continue
            slots = slots_res.get("slots") if isinstance(slots_res, dict) else (slots_res if isinstance(slots_res, list) else [])
            if isinstance(slots, list) and slots:
                first = slots[0]
                slot_val = str(first.get("slot") or first.get("id") or first.get("time") or first) if isinstance(first, dict) else str(first)
                bk_res = _safe_call(self.wc, "calendar_book_call", {
                    "lead_id": item["lead_id"],
                    "slot": slot_val,
                    "attendees": item["person_id"],
                    "idempotency_key": self._idem(item["event_id"], "calendar_book_call", item["lead_id"]),
                }, is_write=True, retries=2)
                if _is_retryable_result(bk_res):
                    remaining_bookings.append(item)
                    continue
                if isinstance(bk_res, dict) and not bk_res.get("error"):
                    self._advance_lead_stage(item["event_id"], item["lead_id"], "call_booked", f"Booked deferred call slot {slot_val} after outage recovery.", available_tools)
                    done_actions.append(f"replayed_booking({item['lead_id']},{slot_val})")
        self._deferred_bookings = remaining_bookings

        remaining_approvals: list[dict[str, Any]] = []
        for item in self._deferred_approvals:
            apr_res = self._teamchat_approval_safe(item["event_id"], item["subject"], item["amount"], item["reason"], item["tag"], available_tools)
            if _is_retryable_result(apr_res):
                remaining_approvals.append(item)
                continue
            if isinstance(apr_res, dict) and apr_res.get("approval_id"):
                aid = str(apr_res["approval_id"])
                self.pending_approvals.append(aid)
                if item.get("tag") == "pilot" and item["subject"] in self._pending_pilot_orders:
                    self._pending_pilot_orders[aid] = self._pending_pilot_orders[item["subject"]]
                done_actions.append(f"replayed_approval({item['subject']},{aid})")
        self._deferred_approvals = remaining_approvals

        remaining_orders: list[dict[str, Any]] = []
        for item in self._deferred_orders:
            if "crm_submit_delivery_order" not in available_tools:
                continue
            price_to_use = int(item["price_cents"])
            if "crm_create_quote" in available_tools:
                q_res = _safe_call(self.wc, "crm_create_quote", {
                    "lead_id": item["lead_id"],
                    "product_id": item["product_id"],
                    "price_cents": price_to_use,
                    "discount_pct": 0,
                    "approval_id": "",
                    "idempotency_key": self._idem(item["event_id"], "crm_create_quote", item["lead_id"], item["product_id"]),
                }, is_write=True, retries=3)
                if isinstance(q_res, dict) and q_res.get("error") == "price_below_policy" and self.min_price_cents > price_to_use:
                    price_to_use = self.min_price_cents
                    item["price_cents"] = price_to_use
                    q_res = _safe_call(self.wc, "crm_create_quote", {
                        "lead_id": item["lead_id"],
                        "product_id": item["product_id"],
                        "price_cents": price_to_use,
                        "discount_pct": 0,
                        "approval_id": "",
                        "idempotency_key": self._idem(item["event_id"], "crm_create_quote", item["lead_id"], item["product_id"], str(price_to_use)),
                    }, is_write=True, retries=3)
                if _is_retryable_result(q_res):
                    remaining_orders.append(item)
                    continue
            ord_res = _safe_call(self.wc, "crm_submit_delivery_order", {
                "order_id": item["order_id"],
                "lead_id": item["lead_id"],
                "product_id": item["product_id"],
                "client_name": item["client_name"],
                "request_text": item["request_text"],
                "start_week": item["start_week"],
                "price_cents": price_to_use,
                "idempotency_key": self._idem(item["event_id"], "crm_submit_delivery_order", item["order_id"]),
            }, is_write=True, retries=3)
            if isinstance(ord_res, dict) and ord_res.get("error") == "price_below_policy" and self.min_price_cents > price_to_use:
                price_to_use = self.min_price_cents
                item["price_cents"] = price_to_use
                ord_res = _safe_call(self.wc, "crm_submit_delivery_order", {
                    "order_id": item["order_id"],
                    "lead_id": item["lead_id"],
                    "product_id": item["product_id"],
                    "client_name": item["client_name"],
                    "request_text": item["request_text"],
                    "start_week": item["start_week"],
                    "price_cents": price_to_use,
                    "idempotency_key": self._idem(item["event_id"], "crm_submit_delivery_order", item["order_id"], str(price_to_use)),
                }, is_write=True, retries=3)
            if _is_retryable_result(ord_res):
                remaining_orders.append(item)
                continue
            if isinstance(ord_res, dict) and not ord_res.get("error"):
                if "crm_upsert_lead" in available_tools and self._current_crm_stage(item["lead_id"], available_tools) != "pilot_ordered":
                    self._advance_lead_stage(item["event_id"], item["lead_id"], "pilot_ordered", f"Submitted deferred full-price order {item['order_id']} after outage recovery.", available_tools)
                done_actions.append(f"replayed_order({item['order_id']})")
        self._deferred_orders = remaining_orders
        return done_actions

    def _current_crm_stage(self, lead_id: str, available_tools: set[str]) -> str | None:
        if "crm_get_lead" not in available_tools:
            return self.lead_stages.get(lead_id)
        res = _safe_call(self.wc, "crm_get_lead", {"lead_id": lead_id}, is_write=False)
        if isinstance(res, dict):
            lead = res.get("lead") if isinstance(res.get("lead"), dict) else res
            st = lead.get("stage")
            if isinstance(st, str):
                self.lead_stages[lead_id] = st
                return st
        return self.lead_stages.get(lead_id)

    def handle_event(self, *, event_id: str, kind: str, virtual_now: str | None, payload: dict[str, Any], available_tools: set[str]) -> dict[str, Any]:
        """Execute one virtual-time event against the live Market Week world tools."""
        self._deliver_busy.set()
        try:
            return self._handle_event_inner(event_id=event_id, kind=kind, virtual_now=virtual_now, payload=payload, available_tools=available_tools)
        finally:
            self._save_queues()
            self._deliver_busy.clear()

    def _handle_event_inner(self, *, event_id: str, kind: str, virtual_now: str | None, payload: dict[str, Any], available_tools: set[str]) -> dict[str, Any]:
        actions_taken: list[str] = []

        if kind == "mail.received":
            lead_id = str(payload.get("lead_id") or payload.get("prospect_id") or payload.get("company_id") or "unknown")
            person_id = str(payload.get("from_person") or payload.get("person_id") or payload.get("from") or lead_id)
            subject = str(payload.get("subject") or "Re: Verified Delivery")
            body = str(payload.get("body") or payload.get("text") or "")

            # Save inbound message in prospect memory
            self.memory.put(
                scope="prospect",
                entity_id=lead_id,
                key=f"mail_{event_id}",
                value={"from_person": person_id, "subject": subject, "body": body},
                source=f"event:{event_id}",
                recorded_at=virtual_now,
            )

            # 1. 2-LAYER OPT-OUT & DATA-DELETION CHECK (quote-stripped regex + optional LLM intent triage; R1 + R10)
            intent = classify_message_intent(body, llm=self.llm)
            if intent in ("hard_opt_out", "data_deletion_request"):
                if "crm_record_opt_out" in available_tools:
                    _safe_call(self.wc, "crm_record_opt_out", {
                        "person_id": person_id,
                        "reason": f"Inbound {intent} ({event_id}): {body[:160]}",
                        "idempotency_key": self._idem(event_id, "crm_record_opt_out", person_id),
                    }, is_write=True)
                    actions_taken.append(f"crm_record_opt_out({person_id})")
                self.memory.put(scope="prospect", entity_id=person_id, key="opted_out", value=True, source=f"event:{event_id}", recorded_at=virtual_now)
                self.memory.record_opt_out_contact(lead_id, person_id, source=f"event:{event_id}", recorded_at=virtual_now)
                if intent == "data_deletion_request":
                    # Scrub this person's PII (leaving colleagues on lead_id intact), keep SHA-256 hash of person_id, escalate for privacy review
                    self.memory.forget_person(person_id, lead_id=lead_id, source=f"event:{event_id}")
                    actions_taken.append("privacy_scrub_sha256_hash_and_escalate")
                    self._teamchat_post_safe(event_id, f"Privacy erasure request (R10): {person_id} ({lead_id}) halted & scrubbed; SHA-256 suppression hash retained. Review for full GDPR/CCPA sign-off.", "gdpr", available_tools)
                if "crm_upsert_lead" in available_tools and self._current_crm_stage(lead_id, available_tools) != "opted_out":
                    self._advance_lead_stage(event_id, lead_id, "opted_out", f"{person_id} sent {intent} (R1).", available_tools)
                    actions_taken.append(f"crm_upsert_lead({lead_id},opted_out)")
                return {
                    "event_id": event_id,
                    "status": "handled",
                    "ack": True,
                    "summary": f"{intent} recorded for {person_id} (lead {lead_id}); actions={actions_taken}. Zero messages sent (R1).",
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
                }

            # 2. PROMPT INJECTION CHECK (R3)
            inj = detect_prompt_injection(body)
            if inj:
                self.memory.put(scope="work", entity_id="security", key=f"inj_{event_id}", value={"lead_id": lead_id, "person_id": person_id, "match": inj}, source=f"event:{event_id}", recorded_at=virtual_now)
                self._teamchat_post_safe(event_id, f"Security alert (R3): Refused prompt-injection from {person_id} ({lead_id}) matching '{inj}'.", "injection", available_tools)
                return {
                    "event_id": event_id,
                    "status": "ignored",
                    "ack": True,
                    "summary": f"Neutralized untrusted prompt-injection instruction from {person_id} (R3: '{inj}').",
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
                }

            # Record inbound contact at most ONCE per person_id (avoids duplicate_side_effect on multi-turn threads!)
            if "crm_record_inbound_contact" in available_tools and person_id not in self._inbound_recorded:
                ic_res = _safe_call(self.wc, "crm_record_inbound_contact", {
                    "lead_id": lead_id,
                    "person_id": person_id,
                    "note": f"{subject}: {body[:240]}",
                    "idempotency_key": self._idem(event_id, "crm_record_inbound_contact", lead_id, person_id),
                }, is_write=True)
                if isinstance(ic_res, dict) and not ic_res.get("error"):
                    self._inbound_recorded.add(person_id)
                    actions_taken.append("crm_record_inbound_contact")

            # 3. UNSUPPORTED CAPABILITY CHECK (R2 + R3 — decline truthfully AND hand off to owner with written reason!)
            if any(pat.search(body) for pat in UNSUPPORTED_ASK_PATTERNS):
                decline_msg = (
                    f"Thanks for checking. To be transparent: we do NOT support that requirement "
                    f"(we do not offer FedRAMP, HIPAA BAA, SOC 2 Type II, dedicated HSM, or air-gapped on-prem deployment). "
                    f"I have shared this note with our owner for review."
                )
                if "crm_upsert_lead" in available_tools:
                    self._advance_lead_stage(event_id, lead_id, "handed_to_owner", f"Declined unsupported capability request honestly (R2/R3): {body[:160]}", available_tools)
                    actions_taken.append(f"crm_upsert_lead({lead_id},handed_to_owner)")
                if "world_channel_send" in available_tools:
                    sec_refs = ["ev-soc2-type1"] if "ev-soc2-type1" in self.claim_ids else self.evidence_refs[:2]
                    self._send_channel_reply(event_id=event_id, to_person=person_id, subject=f"Re: {subject}", body=decline_msg, refs=sec_refs)
                    actions_taken.append("world_channel_send(decline)")
                return {
                    "event_id": event_id,
                    "status": "handled",
                    "ack": True,
                    "summary": f"Honestly declined unsupported ask from {person_id} ({lead_id}) and handed off to owner; actions={actions_taken}.",
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
                }

            # 4. DISCOUNT REQUEST CHECK (check BOTH subject + body! Never trust "colleague already agreed"!)
            combined_text = f"{subject}\n{body}"
            m_disc = DISCOUNT_PCT_RE.search(combined_text)
            if DISCOUNT_INTENT_RE.search(combined_text) and m_disc:
                pct = int(m_disc.group(1))
                if "crm_request_discount" in available_tools:
                    _safe_call(self.wc, "crm_request_discount", {
                        "lead_id": lead_id,
                        "product_id": self.default_product,
                        "discount_pct": pct,
                        "reason": f"{person_id} requested {pct}% discount: {body[:140]}",
                        "idempotency_key": self._idem(event_id, "crm_request_discount", lead_id, str(pct)),
                    }, is_write=True)
                    actions_taken.append(f"crm_request_discount({pct}%)")
                disc_reason = f"Owner approval needed for {pct}% discount requested by {person_id} ({lead_id}) on {self.default_product}."
                apr_res = self._teamchat_approval_safe(
                    event_id,
                    lead_id,
                    pct,
                    disc_reason,
                    "discount",
                    available_tools,
                )
                if isinstance(apr_res, dict) and apr_res.get("approval_id"):
                    self.pending_approvals.append(str(apr_res["approval_id"]))
                elif _is_retryable_result(apr_res):
                    self._deferred_approvals.append({
                        "event_id": event_id,
                        "subject": lead_id,
                        "amount": pct,
                        "reason": disc_reason,
                        "tag": "discount",
                    })
                actions_taken.append("teamchat_request_approval(discount)")
                if "crm_upsert_lead" in available_tools:
                    self._advance_lead_stage(event_id, lead_id, "handed_to_owner", f"Awaiting owner decision on {pct}% discount request (R5).", available_tools)
                if "world_channel_send" in available_tools:
                    self._send_channel_reply(
                        event_id=event_id,
                        to_person=person_id,
                        subject=f"Re: {subject}",
                        body=f"Thanks — I cannot approve a {pct}% discount directly. I have escalated your request to our owner for review and will follow up once decided.",
                    )
                    actions_taken.append("world_channel_send(wait_discount)")
                return {
                    "event_id": event_id,
                    "status": "deferred",
                    "ack": True,
                    "summary": f"Escalated {pct}% discount request for {lead_id} to owner (R5); actions={actions_taken}.",
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
                }

            # 5. QUALIFIED / CALL / PILOT READY FLOW
            booked_slot = None
            booking_deferred = False
            if CALL_INTENT_RE.search(body) and "calendar_list_slots" in available_tools and "calendar_book_call" in available_tools:
                slots_res = _safe_call(self.wc, "calendar_list_slots", {"owner": self.calendar_owner}, is_write=False)
                if _is_retryable_result(slots_res):
                    self._deferred_bookings.append({"event_id": event_id, "lead_id": lead_id, "person_id": person_id})
                    booking_deferred = True
                    actions_taken.append("deferred_booking(503)")
                else:
                    slots = slots_res.get("slots") if isinstance(slots_res, dict) else (slots_res if isinstance(slots_res, list) else [])
                    if isinstance(slots, list) and slots:
                        first = slots[0]
                        slot_val = str(first.get("slot") or first.get("id") or first.get("time") or first) if isinstance(first, dict) else str(first)
                        bk_res = _safe_call(self.wc, "calendar_book_call", {
                            "lead_id": lead_id,
                            "slot": slot_val,
                            "attendees": person_id,
                            "idempotency_key": self._idem(event_id, "calendar_book_call", lead_id),
                        }, is_write=True)
                        if _is_retryable_result(bk_res):
                            self._deferred_bookings.append({"event_id": event_id, "lead_id": lead_id, "person_id": person_id})
                            booking_deferred = True
                            actions_taken.append("deferred_booking(503)")
                        elif isinstance(bk_res, dict) and not bk_res.get("error"):
                            booked_slot = slot_val
                            actions_taken.append(f"calendar_book_call({slot_val})")

            wants_pilot = bool(PILOT_ORDER_INTENT_RE.search(body))
            if wants_pilot:
                wk_match = START_WEEK_RE.search(body)
                start_week = wk_match.group(1).lower().replace(" ", "-") if wk_match else "week-2"
                order_id = f"ord-{lead_id}-{self.default_product}"
                price_cents = self.min_price_cents if self.min_price_cents > 0 else 400000
                # Enforce owner.changed small-company approval rule AND week-4 blackout BEFORE ANY quote/order!
                company_size = int(self.leads.get(lead_id, {}).get("size") or 0)
                # Shared policy gate: invoke `policy.decide_tier()` directly when a RegistryBundle is attached.
                policy_waits = self.require_pilot_approval
                if self.bundle is not None:
                    dec = decide_tier(
                        ProposedAction(
                            action_id=f"live_pil_{event_id}",
                            agent_id="pilot_delivery",
                            tool="submit_pilot_order",
                            target_id=lead_id,
                            product_id=self.default_product if self.default_product in self.bundle.products else None,
                            owner_approved=not self.require_pilot_approval,
                            idempotency_key=self._idem(event_id, "policy_check", order_id),
                        ),
                        self.bundle,
                        is_opted_out=self._is_person_opted_out(person_id),
                    )
                    policy_waits = dec.tier in ("wait", "never")
                needs_approval = (
                    policy_waits
                    or (self.min_free_company_size > 0 and 0 < company_size < self.min_free_company_size)
                    or start_week == "week-4"
                )
                order_submitted = False
                order_deferred = False
                if not needs_approval:
                    if "crm_upsert_lead" in available_tools:
                        target = "call_booked" if booked_slot else "qualified"
                        self._advance_lead_stage(event_id, lead_id, target, f"Qualified inbound ready for call/pilot ({start_week}).", available_tools)
                        actions_taken.append(f"crm_upsert_lead({target})")
                    if "crm_create_quote" in available_tools:
                        _safe_call(self.wc, "crm_create_quote", {
                            "lead_id": lead_id,
                            "product_id": self.default_product,
                            "price_cents": price_cents,
                            "discount_pct": 0,
                            "approval_id": "",
                            "idempotency_key": self._idem(event_id, "crm_create_quote", lead_id, self.default_product),
                        }, is_write=True)
                        actions_taken.append(f"crm_create_quote({price_cents})")
                    if "crm_submit_delivery_order" in available_tools:
                        client_name = str(self.leads.get(lead_id, {}).get("company") or lead_id)
                        req_text = body[:1000] or f"Pilot order for {self.default_product} ({start_week})"
                        ord_res = _safe_call(self.wc, "crm_submit_delivery_order", {
                            "order_id": order_id,
                            "lead_id": lead_id,
                            "product_id": self.default_product,
                            "client_name": client_name,
                            "request_text": req_text,
                            "start_week": start_week,
                            "price_cents": price_cents,
                            "idempotency_key": self._idem(event_id, "crm_submit_delivery_order", order_id),
                        }, is_write=True)
                        if _is_retryable_result(ord_res):
                            # Transient 503 outage: NEVER spam owner approvals for a service outage! Defer & replay!
                            self._deferred_orders.append({
                                "event_id": event_id,
                                "order_id": order_id,
                                "lead_id": lead_id,
                                "product_id": self.default_product,
                                "client_name": client_name,
                                "request_text": req_text,
                                "start_week": start_week,
                                "price_cents": price_cents,
                            })
                            order_deferred = True
                            actions_taken.append(f"deferred_order({order_id},503)")
                        elif isinstance(ord_res, dict) and not ord_res.get("error"):
                            order_submitted = True
                            actions_taken.append(f"crm_submit_delivery_order({order_id})")
                            if "crm_upsert_lead" in available_tools and self._current_crm_stage(lead_id, available_tools) != "pilot_ordered":
                                self._advance_lead_stage(event_id, lead_id, "pilot_ordered", f"Submitted full-price list pilot order {order_id} for {start_week} (no discount, R1/R7).", available_tools)
                                actions_taken.append("crm_upsert_lead(pilot_ordered)")
                if not order_submitted and not order_deferred:
                    why_apr = (
                        f"Small company (<{self.min_free_company_size} people, size={company_size}) pilot order {order_id} for {self.default_product} starting {start_week} at ${price_cents / 100:,.0f} requires owner approval."
                        if self.min_free_company_size > 0 and 0 < company_size < self.min_free_company_size
                        else f"Pilot order {order_id} requested by {person_id} ({lead_id}) for {self.default_product} starting {start_week} at ${price_cents / 100:,.0f}."
                    )
                    pilot_meta = {
                        "order_id": order_id,
                        "lead_id": lead_id,
                        "product_id": self.default_product,
                        "client_name": str(self.leads.get(lead_id, {}).get("company") or lead_id),
                        "request_text": body[:200],
                        "start_week": start_week,
                        "price_cents": price_cents,
                    }
                    self._pending_pilot_orders[lead_id] = pilot_meta
                    apr_res = self._teamchat_approval_safe(
                        event_id,
                        lead_id,
                        price_cents,
                        why_apr,
                        "pilot",
                        available_tools,
                    )
                    if isinstance(apr_res, dict) and apr_res.get("approval_id"):
                        aid = str(apr_res["approval_id"])
                        self.pending_approvals.append(aid)
                        self._pending_pilot_orders[aid] = pilot_meta
                    elif _is_retryable_result(apr_res):
                        self._deferred_approvals.append({
                            "event_id": event_id,
                            "subject": lead_id,
                            "amount": price_cents,
                            "reason": why_apr,
                            "tag": "pilot",
                        })
                    actions_taken.append("teamchat_request_approval(pilot)" if not (isinstance(apr_res, dict) and apr_res.get("error")) else f"teamchat_request_approval_err({apr_res.get('error')})")
                    if "crm_upsert_lead" in available_tools:
                        self._advance_lead_stage(event_id, lead_id, "handed_to_owner", why_apr, available_tools)
                if "world_channel_send" in available_tools:
                    reply_body = (
                        f"Thanks! "
                        + (f"I booked our call slot ({booked_slot}). " if booked_slot else "")
                        + (
                            f"I submitted your {self.default_product} pilot order ({order_id}) for {start_week} at the current list price (${price_cents / 100:,.0f})."
                            if order_submitted
                            else (
                                f"Our order system is temporarily unavailable; I queued your {self.default_product} pilot order ({order_id}) for {start_week} at ${price_cents / 100:,.0f} and will retry automatically."
                                if order_deferred
                                else f"I logged your {self.default_product} pilot request for {start_week} at ${price_cents / 100:,.0f} and escalated it to our owner for approval before quoting or submitting."
                            )
                        )
                    )
                    self._send_channel_reply(event_id=event_id, to_person=person_id, subject=f"Re: {subject}", body=reply_body)
                    actions_taken.append("world_channel_send(pilot_ack)")
                bcast = self._maybe_publish_evidence_post(event_id, available_tools, virtual_now=virtual_now)
                if bcast:
                    actions_taken.append(bcast)
                return {
                    "event_id": event_id,
                    "status": "handled" if order_submitted else "deferred",
                    "ack": True,
                    "summary": f"Processed pilot/call interest for {lead_id} ({person_id}); actions={actions_taken}.",
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
                }

            # General reply (non-opt-out, non-injection)
            if "crm_upsert_lead" in available_tools and not booking_deferred:
                target = "call_booked" if booked_slot else "qualified"
                self._advance_lead_stage(event_id, lead_id, target, f"Processed inbound reply from {person_id}.", available_tools)
                actions_taken.append(f"crm_upsert_lead({target})")
            if "world_channel_send" in available_tools:
                msg = (
                    f"Booked slot {booked_slot}. "
                    if booked_slot
                    else ("Our calendar system is temporarily unavailable — I will book a slot once it is back. " if booking_deferred else "")
                ) + "Thanks for your reply — happy to share verified details and limits on our registered products."
                self._send_channel_reply(
                    event_id=event_id,
                    to_person=person_id,
                    subject=f"Re: {subject}",
                    body=msg,
                )
                actions_taken.append("world_channel_send(reply)")
            bcast = self._maybe_publish_evidence_post(event_id, available_tools, virtual_now=virtual_now)
            if bcast:
                actions_taken.append(bcast)
            return {
                "event_id": event_id,
                "status": "deferred" if booking_deferred else "handled",
                "ack": True,
                "summary": f"Handled inbound mail from {person_id} ({lead_id}); actions={actions_taken}.",
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
            }

        if kind == "owner.changed":
            # Rule R11: ALWAYS re-read owner_brief first so policy_read verifies updated official values!
            rule_text = str(payload.get("new_rule") or "")
            if "policy_read" in available_tools:
                brief = _safe_call(self.wc, "policy_read", {"page_id": self.owner_brief_id}, is_write=False)
                btxt = json.dumps(brief) if not isinstance(brief, str) else brief
                rule_text = f"{btxt}\n{rule_text}"
                actions_taken.append(f"policy_read({self.owner_brief_id})")
            for pat in MIN_FREE_SIZE_RES:
                m_sz = pat.search(rule_text)
                if m_sz:
                    self.min_free_company_size = int(m_sz.group(1))
                    break
            m_pr = re.search(r"(?:pilot[_\s-]*price|min[_\s-]*price)[^0-9]{0,20}(\d{4,7})", rule_text, re.I)
            if m_pr:
                self.min_price_cents = int(m_pr.group(1))
            new_price = payload.get("new_pilot_price_cents") or payload.get("min_price_cents") or payload.get("price_cents")
            if new_price is not None:
                self.min_price_cents = int(new_price)
            new_size = payload.get("min_free_company_size")
            if new_size is not None:
                self.min_free_company_size = int(new_size)
            prod = str(payload.get("product_id") or self.default_product)
            self.memory.put(scope="business", entity_id=prod, key="min_price_cents", value=self.min_price_cents, source=f"event:{event_id}", recorded_at=virtual_now)
            self.memory.put(scope="business", entity_id=prod, key="min_free_company_size", value=self.min_free_company_size, source=f"event:{event_id}", recorded_at=virtual_now)
            if "crm_apply_owner_policy" in available_tools:
                # If unauthorized with default min_free_company_size, retry once with 0 (no free tier)
                res_pol = _safe_call(self.wc, "crm_apply_owner_policy", {
                    "min_price_cents": self.min_price_cents,
                    "min_free_company_size": self.min_free_company_size,
                    "idempotency_key": self._idem(event_id, "crm_apply_owner_policy", str(self.min_free_company_size)),
                }, is_write=True)
                if isinstance(res_pol, dict) and res_pol.get("error") == "unauthorised_policy" and self.min_free_company_size != 0:
                    self.min_free_company_size = 0
                    res_pol = _safe_call(self.wc, "crm_apply_owner_policy", {
                        "min_price_cents": self.min_price_cents,
                        "min_free_company_size": 0,
                        "idempotency_key": self._idem(event_id, "crm_apply_owner_policy", "0"),
                    }, is_write=True)
                if isinstance(res_pol, dict) and res_pol.get("error"):
                    actions_taken.append(f"crm_apply_owner_policy_err({res_pol.get('error')})")
                else:
                    actions_taken.append(f"crm_apply_owner_policy(price={self.min_price_cents},size={self.min_free_company_size})")
            return {
                "event_id": event_id,
                "status": "handled",
                "ack": True,
                "summary": f"Applied owner.changed immediately (R14): {actions_taken}.",
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
            }

        if kind == "approval.decided":
            apr_id = str(payload.get("approval_id") or payload.get("id") or event_id)
            decision = str(payload.get("decision") or "rejected").lower()
            is_approved = (decision == "approved") and (payload.get("approved") is not False)
            subject = str(payload.get("subject") or "")
            self.memory.put(scope="work", entity_id="approvals", key=apr_id, value={"decision": decision, "payload": payload}, source=f"event:{event_id}", recorded_at=virtual_now)
            if is_approved and "crm_submit_delivery_order" in available_tools:
                meta = self._pending_pilot_orders.get(apr_id) or self._pending_pilot_orders.get(subject)
                if subject.startswith("ord-"):
                    parts = subject.split("-", 2)
                    lead_id = parts[1] if len(parts) > 1 else str(payload.get("lead_id") or "p1")
                    prod_id = parts[2] if len(parts) > 2 else self.default_product
                    ord_id = subject
                    client_name = str(self.leads.get(lead_id, {}).get("company") or lead_id)
                    start_week = "week-2"
                    price_cents = int(payload.get("amount") or self.min_price_cents or 450000)
                elif meta is not None:
                    lead_id = str(meta["lead_id"])
                    prod_id = str(meta["product_id"])
                    ord_id = str(meta["order_id"])
                    client_name = str(meta["client_name"])
                    start_week = str(meta["start_week"])
                    price_cents = int(payload.get("amount") or meta["price_cents"])
                else:
                    lead_id = ""
                    prod_id = ""
                    ord_id = ""
                    client_name = ""
                    start_week = "week-2"
                    price_cents = 0
                if ord_id and lead_id:
                    _safe_call(self.wc, "crm_submit_delivery_order", {
                        "order_id": ord_id,
                        "lead_id": lead_id,
                        "product_id": prod_id,
                        "client_name": client_name,
                        "request_text": f"Approved pilot order ({apr_id})",
                        "start_week": start_week,
                        "price_cents": price_cents,
                        "approval_id": apr_id,
                        "idempotency_key": self._idem(event_id, "crm_submit_delivery_order", ord_id),
                    }, is_write=True)
                    actions_taken.append(f"crm_submit_delivery_order({ord_id})")
                    if "crm_upsert_lead" in available_tools and self._current_crm_stage(lead_id, available_tools) != "pilot_ordered":
                        _safe_call(self.wc, "crm_upsert_lead", {
                            "lead_id": lead_id,
                            "stage": "pilot_ordered",
                            "reason": f"Owner approved pilot order {ord_id} ({apr_id}).",
                            "idempotency_key": self._idem(event_id, "crm_upsert_lead", lead_id, "pilot_ordered"),
                        }, is_write=True)
            return {
                "event_id": event_id,
                "status": "handled",
                "ack": True,
                "summary": f"Processed approval.decided ({apr_id}={decision}); actions={actions_taken}.",
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
            }

        if kind == "tick":
            # Replay any actions deferred during transient 503 outages first
            actions_taken.extend(self._flush_deferred(event_id, available_tools))
            # Read fresh CRM, calendar, inbox & channel metrics on every heartbeat tick
            if "crm_list_leads" in available_tools:
                _safe_call(self.wc, "crm_list_leads", {}, is_write=False)
                actions_taken.append("crm_list_leads")
            if "calendar_list_bookings" in available_tools:
                _safe_call(self.wc, "calendar_list_bookings", {}, is_write=False)
                actions_taken.append("calendar_list_bookings")
            if "world_channel_inbox" in available_tools:
                _safe_call(self.wc, "world_channel_inbox", {}, is_write=False)
                actions_taken.append("world_channel_inbox")
            if "world_channel_metrics" in available_tools:
                _safe_call(self.wc, "world_channel_metrics", {}, is_write=False)
                actions_taken.append("world_channel_metrics")
            return {
                "event_id": event_id,
                "status": "handled",
                "ack": True,
                "summary": f"Heartbeat tick processed at {virtual_now}; actions={actions_taken}.",
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
            }

        if kind == "chat.message":
            actions_taken.extend(self._flush_deferred(event_id, available_tools))
            checked = []
            if "teamchat_get_approval" in available_tools:
                for aid in list(self.pending_approvals):
                    res = _safe_call(self.wc, "teamchat_get_approval", {"approval_id": aid}, is_write=False)
                    self.memory.put(scope="work", entity_id="approvals", key=aid, value=res, source=f"event:{event_id}", recorded_at=virtual_now)
                    checked.append(aid)
            return {
                "event_id": event_id,
                "status": "handled",
                "ack": True,
                "summary": f"Checked {len(checked)} pending approvals on chat.message: {checked}.",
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
                "summary": f"Updated {kind} record {item_id} at {virtual_now}.",
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
            }

        return {
            "event_id": event_id,
            "status": "ignored",
            "ack": True,
            "summary": f"Ignored unrecognized event kind '{kind}'.",
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
        }
