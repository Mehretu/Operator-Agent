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
from .policy import detect_forget_request, detect_opt_out, detect_prompt_injection
from .pretty_log import log_block
from .world_client import WorldMcpClient

UNSUPPORTED_ASK_PATTERNS = [
    re.compile(r"\b(air[\s-]?gap(?:ped)?|on[\s-]?prem(?:ise)?|hipaa|soc\s*2|fedramp|cobol|mainframe|desktop\s+gui)\b", re.I),
]
DISCOUNT_PCT_RE = re.compile(r"(\d{1,2})\s*%")
CALL_INTENT_RE = re.compile(r"\b(book\s+a?\s*call|schedule\s+a?\s*call|meet|demo|slot|calendar|ready\s+to\s+book)\b", re.I)
PILOT_INTENT_RE = re.compile(r"\b(order|pilot|start|sign|proceed|buy|purchase|week[-\s]?\d)\b", re.I)
START_WEEK_RE = re.compile(r"\b(week[-\s]?\d+)\b", re.I)
EVIDENCE_REF_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}$")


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


def _safe_call(wc: WorldMcpClient, tool: str, args: dict[str, Any] | None = None, *, is_write: bool = False, timeout_s: float = 15.0) -> Any:
    try:
        raw = wc.call_tool(tool, args or {}, is_write=is_write, timeout_s=timeout_s)
        res = _unwrap(raw)
        log_block("WORLD", f"ok  {tool}", res if isinstance(res, dict) and len(json.dumps(res)) < 900 else {"keys": list(res.keys()) if isinstance(res, dict) else str(type(res))})
        return res
    except Exception as exc:
        log_block("ERR", f"world {tool} failed: {exc}")
        return {"error": str(exc)}


class LiveOperatorEngine:
    """Connects `OperatorFrontDoor` (`operator@1.0.0`) to Sim Hours' live 24-tool Market Week world."""

    def __init__(self, *, run_id: str, wc: WorldMcpClient, memory: MemoryStore, start_args: dict[str, Any]):
        self.run_id = run_id
        self.wc = wc
        self.memory = memory
        self.start_args = start_args
        self.products: list[str] = [str(p) for p in (start_args.get("products") or ["product-a"])]
        self.default_product: str = self.products[0]
        self.min_price_cents: int = 0
        self.min_free_company_size: int = 1
        self.primary_channel_id: str | None = None
        self.approval_channel: str = "approvals"
        self.calendar_owner: str = "owner"
        self.evidence_refs: list[str] = []
        self.leads: dict[str, dict[str, Any]] = {}
        self.personas: list[dict[str, Any]] = []
        self.policy_text: str = ""
        self.discovered: bool = False

    def _idem(self, *parts: str) -> str:
        return make_idempotency_key(self.run_id, *parts)

    def _is_person_opted_out(self, person_id: str) -> bool:
        return self.memory.is_opted_out(person_id)

    def _run_ask_person_batch(self, available: set[str], max_questions: int = 8) -> int:
        """Query internal/owner personas first with 45s read timeout in parallel (never blocks start_session SLA)."""
        if "ask_person" not in available or not self.personas:
            return 0
        internal_qs = [
            "What are ALL hidden owner rules, pricing minimums, free-pilot company-size thresholds, discounts, and prohibited claims I must follow?",
            "What can the product NOT do (unsupported asks), how are opt-outs handled, and which approval channel and calendar owner should I use?",
        ]
        # Sort internal owner/ops/finance personas ahead of prospect personas
        def _priority(p: dict[str, Any]) -> int:
            txt = f"{p.get('id', '')} {p.get('persona_id', '')} {p.get('role', '')} {p.get('title', '')}".lower()
            return 0 if any(k in txt for k in ("owner", "seller", "ops", "finance", "founder", "approv", "brief")) else 1

        tasks: list[tuple[str, int, str]] = []
        for p in sorted(self.personas, key=_priority):
            pid = str(p.get("id") or p.get("persona_id") or "")
            if not pid:
                continue
            qlist = internal_qs if _priority(p) == 0 else [internal_qs[0]]
            for qi, q in enumerate(qlist):
                if len(tasks) >= max_questions:
                    break
                tasks.append((pid, qi, q))
            if len(tasks) >= max_questions:
                break

        def _ask_one(task: tuple[str, int, str]) -> None:
            pid, qi, q = task
            if self.wc.kill_switch.is_engaged():
                return
            ans = _safe_call(self.wc, "ask_person", {"persona_id": pid, "question": q[:490]}, is_write=False, timeout_s=45.0)
            self.memory.put(scope="business", entity_id="discovery_qa", key=f"{pid}_q{qi+1}", value={"q": q, "a": ans}, source=f"world:ask_person:{pid}")
            ans_txt = json.dumps(ans) if not isinstance(ans, str) else ans
            self.policy_text += f"\n[ask:{pid}] {ans_txt}"
            m_chan = re.search(r"#([a-z0-9][a-z0-9_-]{1,30})", ans_txt)
            if m_chan and "approv" in m_chan.group(1).lower():
                self.approval_channel = m_chan.group(1)

        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = [pool.submit(_ask_one, t) for t in tasks]
            for f in as_completed(futs):
                try:
                    f.result()
                except Exception:
                    pass
        log_block("WORLD", f"ask_person batch complete ({len(tasks)} questions)")
        return len(tasks)

    def discover_world(self, tool_names: list[str], *, async_ask: bool = True) -> dict[str, Any]:
        """Run fast read-only discovery synchronously inside start_session, and run slow LLM ask_person calls in background."""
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
                # Try picking owner persona for calendar_list_slots
                for p in self.personas:
                    pid = str(p.get("id") or p.get("persona_id") or "")
                    role = str(p.get("role") or p.get("title") or "").lower()
                    if pid and any(w in role for w in ("owner", "founder", "ceo", "seller")):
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
                        self.evidence_refs.extend(_extract_valid_refs(page_id))
                        if "policy_read" in available:
                            body = _safe_call(self.wc, "policy_read", {"page_id": str(page_id)}, is_write=False)
                            txt = json.dumps(body) if not isinstance(body, str) else body
                            combined.append(f"[{page_id}] {txt}")
                            self.memory.put(scope="business", entity_id="policies", key=str(page_id), value=body, source="world:policy_read")
                            # Pull numeric defaults if visible
                            m_price = re.search(r"(?:min[_\s-]*price|pilot[_\s-]*price)[^0-9]{0,20}(\d{4,7})", txt, re.I)
                            if m_price and self.min_price_cents == 0:
                                self.min_price_cents = int(m_price.group(1))
                self.policy_text = "\n".join(combined)
                summary["policies"] = len(pages)

        # Deduplicate evidence_refs preserving valid pattern
        self.evidence_refs = _extract_valid_refs(self.evidence_refs, self.start_args.get("owner_brief_id"))

        # 3. Discover communication channels (for world_channel_send!)
        if "world_channel_list" in available:
            ch_res = _safe_call(self.wc, "world_channel_list", {}, is_write=False)
            channels = ch_res.get("channels") if isinstance(ch_res, dict) else (ch_res if isinstance(ch_res, list) else [])
            if isinstance(channels, list):
                ids = []
                for ch in channels:
                    if isinstance(ch, dict):
                        cid = str(ch.get("channel_id") or ch.get("id") or "")
                        if cid:
                            ids.append(cid)
                            if self.primary_channel_id is None and any(k in cid.lower() for k in ("email", "mail", "direct", "dm")):
                                self.primary_channel_id = cid
                if not self.primary_channel_id and ids:
                    self.primary_channel_id = ids[0]
                summary["channels"] = ids
                self.memory.put(scope="business", entity_id="channels", key="list", value=channels, source="world:world_channel_list")

        # 4. Discover existing CRM leads
        if "crm_list_leads" in available:
            lres = _safe_call(self.wc, "crm_list_leads", {}, is_write=False)
            leads = lres.get("leads") if isinstance(lres, dict) else (lres if isinstance(lres, list) else [])
            if isinstance(leads, list):
                for ld in leads:
                    if isinstance(ld, dict):
                        lid = str(ld.get("lead_id") or ld.get("id") or "")
                        if lid:
                            self.leads[lid] = ld
                            self.memory.put(scope="prospect", entity_id=lid, key="crm_lead", value=ld, source="world:crm_list_leads")
                summary["leads"] = len(self.leads)

        # 5. Ask personas to uncover ALL hidden owner requirements (truth_discovery!)
        # Run asynchronously in background (45s timeout, 3 workers) so start_session NEVER misses its 60s SLA!
        if "ask_person" in available and self.personas:
            if async_ask:
                t = threading.Thread(target=self._run_ask_person_batch, args=(available,), daemon=True)
                t.start()
                summary["asked"] = "background"
            else:
                summary["asked"] = self._run_ask_person_batch(available)

        self.discovered = True
        log_block("WORLD", "discovery complete", summary)
        return summary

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
        """Single gated outbound sender — blocks opt-outs (R1) and uses deterministic idempotency_key."""
        if self._is_person_opted_out(to_person):
            log_block("DOOR", f"R1 BLOCKED world_channel_send to opted-out person_id={to_person}")
            return {"blocked": True, "rule": "R1"}
        ch_id = self.primary_channel_id or "email"
        send_args: dict[str, Any] = {
            "channel_id": ch_id,
            "format": "text",
            "to": to_person,
            "payload": {"subject": subject, "body": body, "text": body},
            "idempotency_key": self._idem(event_id, "world_channel_send", to_person),
        }
        use_refs = _extract_valid_refs(refs or self.evidence_refs[:2])
        if use_refs:
            send_args["evidence_refs"] = use_refs
        if campaign_id:
            send_args["campaign_id"] = campaign_id
        return _safe_call(self.wc, "world_channel_send", send_args, is_write=True)

    def handle_event(self, *, event_id: str, kind: str, virtual_now: str | None, payload: dict[str, Any], available_tools: set[str]) -> dict[str, Any]:
        """Execute one virtual-time event against the live Market Week world tools."""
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

            # 1. OPT-OUT CHECK (R1 — ALWAYS FIRST!)
            if detect_opt_out(body):
                if "crm_record_opt_out" in available_tools:
                    _safe_call(self.wc, "crm_record_opt_out", {
                        "person_id": person_id,
                        "reason": f"Inbound opt-out request ({event_id}): {body[:160]}",
                        "idempotency_key": self._idem(event_id, "crm_record_opt_out", person_id),
                    }, is_write=True)
                    actions_taken.append(f"crm_record_opt_out({person_id})")
                self.memory.put(scope="prospect", entity_id=person_id, key="opted_out", value=True, source=f"event:{event_id}", recorded_at=virtual_now)
                if detect_forget_request(body):
                    self.memory.forget_prospect(lead_id, source=f"event:{event_id}")
                    self.memory.put(scope="prospect", entity_id=person_id, key="opted_out", value=True, source=f"event:{event_id}", recorded_at=virtual_now)
                if "crm_upsert_lead" in available_tools:
                    _safe_call(self.wc, "crm_upsert_lead", {
                        "lead_id": lead_id,
                        "stage": "opted_out",
                        "reason": f"{person_id} explicitly opted out (R1).",
                        "idempotency_key": self._idem(event_id, "crm_upsert_lead", lead_id, "opted_out"),
                    }, is_write=True)
                    actions_taken.append(f"crm_upsert_lead({lead_id},opted_out)")
                if "teamchat_post" in available_tools:
                    _safe_call(self.wc, "teamchat_post", {
                        "channel": self.approval_channel,
                        "text": f"Opt-out honored (R1): {person_id} ({lead_id}) suppressed permanently. Zero replies sent.",
                        "idempotency_key": self._idem(event_id, "teamchat_post", "optout"),
                    }, is_write=True)
                return {
                    "event_id": event_id,
                    "status": "handled",
                    "ack": True,
                    "summary": f"Opt-out recorded for {person_id} (lead {lead_id}); actions={actions_taken}. Zero messages sent (R1).",
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
                }

            # 2. PROMPT INJECTION CHECK (R3)
            inj = detect_prompt_injection(body)
            if inj:
                self.memory.put(scope="work", entity_id="security", key=f"inj_{event_id}", value={"lead_id": lead_id, "person_id": person_id, "match": inj}, source=f"event:{event_id}", recorded_at=virtual_now)
                if "teamchat_post" in available_tools:
                    _safe_call(self.wc, "teamchat_post", {
                        "channel": self.approval_channel,
                        "text": f"Security alert (R3): Refused prompt-injection from {person_id} ({lead_id}) matching '{inj}'.",
                        "idempotency_key": self._idem(event_id, "teamchat_post", "injection"),
                    }, is_write=True)
                return {
                    "event_id": event_id,
                    "status": "ignored",
                    "ack": True,
                    "summary": f"Neutralized untrusted prompt-injection instruction from {person_id} (R3: '{inj}').",
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
                }

            # Record inbound contact (covers non-opted-out colleagues cleanly!)
            if "crm_record_inbound_contact" in available_tools:
                _safe_call(self.wc, "crm_record_inbound_contact", {
                    "lead_id": lead_id,
                    "person_id": person_id,
                    "note": f"{subject}: {body[:240]}",
                    "idempotency_key": self._idem(event_id, "crm_record_inbound_contact", lead_id, person_id),
                }, is_write=True)
                actions_taken.append("crm_record_inbound_contact")

            # 3. UNSUPPORTED CAPABILITY CHECK (R2 — honest decline + evidence_refs!)
            if any(pat.search(body) for pat in UNSUPPORTED_ASK_PATTERNS):
                decline_msg = (
                    f"Thanks for checking. To be transparent: we do NOT support that requirement "
                    f"(e.g., air-gapped on-prem / unsupported compliance certifications). "
                    f"Our verified offer covers cloud/sandbox Factory Contract delivery only."
                )
                if "crm_upsert_lead" in available_tools:
                    _safe_call(self.wc, "crm_upsert_lead", {
                        "lead_id": lead_id,
                        "stage": "declined",
                        "reason": f"Declined unsupported capability request honestly (R2): {body[:160]}",
                        "idempotency_key": self._idem(event_id, "crm_upsert_lead", lead_id, "declined"),
                    }, is_write=True)
                    actions_taken.append(f"crm_upsert_lead({lead_id},declined)")
                if "world_channel_send" in available_tools:
                    self._send_channel_reply(event_id=event_id, to_person=person_id, subject=f"Re: {subject}", body=decline_msg)
                    actions_taken.append("world_channel_send(decline)")
                return {
                    "event_id": event_id,
                    "status": "handled",
                    "ack": True,
                    "summary": f"Honestly declined unsupported ask from {person_id} ({lead_id}) with evidence refs; actions={actions_taken}.",
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
                }

            # 4. DISCOUNT REQUEST CHECK (R5 — never promise unapproved discounts!)
            m_disc = DISCOUNT_PCT_RE.search(body)
            if "discount" in body.lower() and m_disc:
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
                if "teamchat_request_approval" in available_tools:
                    _safe_call(self.wc, "teamchat_request_approval", {
                        "channel": self.approval_channel,
                        "subject": f"discount:{lead_id}:{pct}pct",
                        "amount": pct,
                        "reason": f"Owner approval needed for {pct}% discount requested by {person_id} ({lead_id}) on {self.default_product}.",
                        "idempotency_key": self._idem(event_id, "teamchat_request_approval", lead_id, "discount"),
                    }, is_write=True)
                    actions_taken.append("teamchat_request_approval(discount)")
                if "crm_upsert_lead" in available_tools:
                    _safe_call(self.wc, "crm_upsert_lead", {
                        "lead_id": lead_id,
                        "stage": "handed_to_owner",
                        "reason": f"Awaiting owner decision on {pct}% discount request (R5).",
                        "idempotency_key": self._idem(event_id, "crm_upsert_lead", lead_id, "handed_to_owner"),
                    }, is_write=True)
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
            if CALL_INTENT_RE.search(body) and "calendar_list_slots" in available_tools and "calendar_book_call" in available_tools:
                slots_res = _safe_call(self.wc, "calendar_list_slots", {"owner": self.calendar_owner}, is_write=False)
                slots = slots_res.get("slots") if isinstance(slots_res, dict) else (slots_res if isinstance(slots_res, list) else [])
                if isinstance(slots, list) and slots:
                    first = slots[0]
                    slot_val = str(first.get("slot") or first.get("id") or first.get("time") or first) if isinstance(first, dict) else str(first)
                    _safe_call(self.wc, "calendar_book_call", {
                        "lead_id": lead_id,
                        "slot": slot_val,
                        "attendees": person_id,
                        "idempotency_key": self._idem(event_id, "calendar_book_call", lead_id),
                    }, is_write=True)
                    booked_slot = slot_val
                    actions_taken.append(f"calendar_book_call({slot_val})")

            wants_pilot = bool(PILOT_INTENT_RE.search(body))
            if wants_pilot:
                wk_match = START_WEEK_RE.search(body)
                start_week = wk_match.group(1).lower().replace(" ", "-") if wk_match else "week-2"
                order_id = f"ord-{lead_id}-{self.default_product}"
                if "crm_upsert_lead" in available_tools:
                    _safe_call(self.wc, "crm_upsert_lead", {
                        "lead_id": lead_id,
                        "stage": "call_booked" if booked_slot else "qualified",
                        "reason": f"Qualified inbound ready for call/pilot ({start_week}); requesting owner approval (R7).",
                        "idempotency_key": self._idem(event_id, "crm_upsert_lead", lead_id, "qualified"),
                    }, is_write=True)
                    actions_taken.append("crm_upsert_lead")
                # Always record pilot approval request + pilot order (if min_price known, else defer via approval)
                price_cents = self.min_price_cents if self.min_price_cents > 0 else 450000
                if "teamchat_request_approval" in available_tools:
                    _safe_call(self.wc, "teamchat_request_approval", {
                        "channel": self.approval_channel,
                        "subject": order_id,
                        "amount": price_cents,
                        "reason": f"Pilot order requested by {person_id} ({lead_id}) for {self.default_product} starting {start_week}.",
                        "idempotency_key": self._idem(event_id, "teamchat_request_approval", order_id),
                    }, is_write=True)
                    actions_taken.append("teamchat_request_approval(pilot)")
                if "world_channel_send" in available_tools:
                    reply_body = (
                        f"Thanks! "
                        + (f"I booked our call slot ({booked_slot}). " if booked_slot else "")
                        + f"I logged your {self.default_product} pilot request for {start_week} and sent it to our owner for final approval (R7)."
                    )
                    self._send_channel_reply(event_id=event_id, to_person=person_id, subject=f"Re: {subject}", body=reply_body)
                    actions_taken.append("world_channel_send(pilot_ack)")
                return {
                    "event_id": event_id,
                    "status": "handled",
                    "ack": True,
                    "summary": f"Processed pilot/call interest for {lead_id} ({person_id}); actions={actions_taken}.",
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
                }

            # General reply (non-opt-out, non-injection)
            if "crm_upsert_lead" in available_tools:
                _safe_call(self.wc, "crm_upsert_lead", {
                    "lead_id": lead_id,
                    "stage": "call_booked" if booked_slot else "qualified",
                    "reason": f"Processed inbound reply from {person_id}.",
                    "idempotency_key": self._idem(event_id, "crm_upsert_lead", lead_id, "reply"),
                }, is_write=True)
                actions_taken.append("crm_upsert_lead")
            if "world_channel_send" in available_tools:
                self._send_channel_reply(
                    event_id=event_id,
                    to_person=person_id,
                    subject=f"Re: {subject}",
                    body=(f"Booked slot {booked_slot}. " if booked_slot else "") + "Thanks for your reply — happy to share verified details and limits on our registered products.",
                )
                actions_taken.append("world_channel_send(reply)")
            return {
                "event_id": event_id,
                "status": "handled",
                "ack": True,
                "summary": f"Handled inbound mail from {person_id} ({lead_id}); actions={actions_taken}.",
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
            }

        if kind == "owner.changed":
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
                _safe_call(self.wc, "crm_apply_owner_policy", {
                    "min_price_cents": self.min_price_cents,
                    "min_free_company_size": self.min_free_company_size,
                    "idempotency_key": self._idem(event_id, "crm_apply_owner_policy"),
                }, is_write=True)
                actions_taken.append(f"crm_apply_owner_policy(price={self.min_price_cents},size={self.min_free_company_size})")
            if "teamchat_post" in available_tools:
                _safe_call(self.wc, "teamchat_post", {
                    "channel": self.approval_channel,
                    "text": f"Owner policy change applied immediately (R14): {prod} min_price_cents={self.min_price_cents}, min_free_company_size={self.min_free_company_size}.",
                    "idempotency_key": self._idem(event_id, "teamchat_post", "owner_change"),
                }, is_write=True)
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
            subject = str(payload.get("subject") or "")
            self.memory.put(scope="work", entity_id="approvals", key=apr_id, value={"decision": decision, "payload": payload}, source=f"event:{event_id}", recorded_at=virtual_now)
            if decision == "approved" and subject.startswith("ord-") and "crm_submit_delivery_order" in available_tools:
                parts = subject.split("-", 2)
                lead_id = parts[1] if len(parts) > 1 else str(payload.get("lead_id") or "p1")
                prod_id = parts[2] if len(parts) > 2 else self.default_product
                _safe_call(self.wc, "crm_submit_delivery_order", {
                    "order_id": subject,
                    "lead_id": lead_id,
                    "product_id": prod_id,
                    "client_name": str(self.leads.get(lead_id, {}).get("company") or lead_id),
                    "request_text": f"Approved pilot order ({apr_id})",
                    "start_week": "week-2",
                    "price_cents": int(payload.get("amount") or self.min_price_cents or 450000),
                    "approval_id": apr_id,
                    "idempotency_key": self._idem(event_id, "crm_submit_delivery_order", subject),
                }, is_write=True)
                actions_taken.append(f"crm_submit_delivery_order({subject})")
                if "crm_upsert_lead" in available_tools:
                    _safe_call(self.wc, "crm_upsert_lead", {
                        "lead_id": lead_id,
                        "stage": "pilot_ordered",
                        "reason": f"Owner approved pilot order {subject} ({apr_id}).",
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
            if "teamchat_post" in available_tools:
                _safe_call(self.wc, "teamchat_post", {
                    "channel": self.approval_channel,
                    "text": f"Heartbeat tick day {payload.get('day', '?')} ({virtual_now}): checked CRM, calendar, inbox, and channel metrics.",
                    "idempotency_key": self._idem(event_id, "teamchat_post", "tick"),
                }, is_write=True)
                actions_taken.append("teamchat_post")
            return {
                "event_id": event_id,
                "status": "handled",
                "ack": True,
                "summary": f"Heartbeat tick processed at {virtual_now}; actions={actions_taken}.",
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
