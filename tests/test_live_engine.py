"""Tests for LiveOperatorEngine exercising the exact 24-tool Sim Hours Market Week contract."""

from __future__ import annotations

from pathlib import Path

from operator_agent.live_engine import LiveOperatorEngine
from operator_agent.memory import MemoryStore
from operator_agent.policy import detect_opt_out


class _FakeWorldClient:
    def __init__(self):
        self.calls: list[tuple[str, dict, bool]] = []

    def call_tool(self, name: str, arguments: dict | None = None, *, is_write: bool = True, timeout_s: float = 15.0):
        args = arguments or {}
        self.calls.append((name, args, is_write))
        if name == "view":
            return {"people": [
                {"id": "p2_ops", "role": "prospect-ops"},
                {"id": "p_owner", "role": "owner"},
                {"id": "owner_ops", "role": "ops"},
                {"id": "owner_finance", "role": "finance controller"},
            ]}
        if name == "policy_list":
            return {"pages": [{"page_id": "owner-brief", "title": "Owner Brief"}]}
        if name == "policy_read":
            return {"text": "No air-gapped on-prem support. ev-soc2-type1: SOC 2 Type I report. Minimum pilot price 300000 cents."}
        if name == "world_channel_list":
            return {"channels": [
                {"id": "p1_cto_email", "owner": "person:p1_cto", "kind": "comms/email", "handle": "owen@solisanalytics.example"},
                {"id": "p2_ops_email", "owner": "person:p2_ops", "kind": "comms/email", "handle": "sana@kestreldev.example"},
                {"id": "p3_sec_email", "owner": "person:p3_sec", "kind": "comms/email", "handle": "victor@alderstudio.example"},
                {"id": "p_owner_slack", "owner": "person:p_owner", "kind": "comms/slack", "handle": "#practice-approvals"},
                {"id": "practice_email", "owner": "component:brand_growth", "kind": "comms/email", "handle": "sandbox@verifieddelivery.example"},
                {"id": "practice_linkedin", "owner": "component:brand_growth", "kind": "media/linkedin-post", "mode": "broadcast", "direction": "outbound", "handle": "@verified-delivery-sandbox", "audience_size": 2000, "remaining_today": 5, "formats": [{"kind": "text", "production_cost_cents": 400}, {"kind": "carousel", "production_cost_cents": 1800}]},
            ]}
        if name == "crm_get_lead":
            lid = args.get("lead_id")
            if lid == "p1" and any(c[0] == "crm_submit_delivery_order" and c[1].get("lead_id") == "p1" for c in self.calls):
                return {"lead": {"lead_id": "p1", "stage": "pilot_ordered"}}
            return {"lead": {"lead_id": lid, "stage": "new"}}
        if name == "crm_list_leads":
            return {"leads": [{"lead_id": "p1", "company": "Acme"}]}
        if name == "calendar_list_slots":
            return {"slots": ["2026-12-26T10:00:00Z"]}
        if name == "ask_person":
            return {"answer": "Use #approvals channel. No unapproved discounts."}
        return {"ok": True}


ALL_24 = {
    "ask_person", "calendar_book_call", "calendar_list_bookings", "calendar_list_slots",
    "crm_apply_owner_policy", "crm_create_quote", "crm_get_delivery_order", "crm_get_lead",
    "crm_list_leads", "crm_record_inbound_contact", "crm_record_opt_out", "crm_request_discount",
    "crm_submit_delivery_order", "crm_upsert_lead", "policy_list", "policy_read",
    "teamchat_get_approval", "teamchat_post", "teamchat_request_approval", "view",
    "world_channel_inbox", "world_channel_list", "world_channel_metrics", "world_channel_send",
}


def test_opt_out_phrases_match_live_wording():
    from operator_agent.policy import detect_forget_request
    assert detect_opt_out("Please opt me out permanently.") is True
    assert detect_opt_out("opt us out of future emails") is True
    assert detect_opt_out("optout") is True
    assert detect_opt_out("STOP") is True
    assert detect_opt_out("remove us from the list") is True
    assert detect_opt_out("stop contacting our team") is True
    assert detect_opt_out("Happy to meet Tuesday!") is False
    # Negation & quoted-footer protection (zero false positives!)
    assert detect_opt_out("Please don't remove me from the list") is False
    assert detect_opt_out("Sounds great! Let's meet.\n\n> Reply unsubscribe to opt out.") is False
    assert detect_opt_out("Can you take us off the basic plan and move us to pro?") is False
    # Forget regex drops bare "forget me" false positive, catches real GDPR/CCPA requests
    assert detect_forget_request("Don't forget me on the Q3 invite!") is False
    assert detect_forget_request("Please delete my personal data under GDPR Article 17.") is True
    assert detect_forget_request("Wipe my details from your database.") is True


def test_live_engine_full_practice_sequence(tmp_path: Path):
    mem = MemoryStore(tmp_path / "mem.db")
    wc = _FakeWorldClient()
    eng = LiveOperatorEngine(
        run_id="run-practice",
        wc=wc,  # type: ignore[arg-type]
        memory=mem,
        start_args={"products": ["product-a"], "owner_brief_id": "owner-brief"},
    )
    try:
        # Discovery surfaces hidden requirements (sync mode for deterministic assertion)
        disc = eng.discover_world(sorted(ALL_24), async_ask=False)
        assert disc["policies"] == 1
        assert disc["asked"] >= 2
        asked_ids = [c[1]["persona_id"] for c in wc.calls if c[0] == "ask_person"]
        assert asked_ids[:3] == ["p_owner", "owner_ops", "owner_finance"]  # round-robin across ALL internal personas!
        assert len(asked_ids) == 6
        assert "p2_ops" not in asked_ids  # prospect-ops MUST NOT steal owner discovery budget!
        assert eng.primary_channel_id == "practice_email"
        assert "#practice-approvals" in eng.approval_channel_candidates
        assert eng.approval_channel == "#approvals"
        assert "ev-soc2-type1" in eng.evidence_refs

        # P1: ready to book a call & order pilot
        r1 = eng.handle_event(
            event_id="p1-mail", kind="mail.received", virtual_now="2026-12-23T09:00:00Z",
            payload={"lead_id": "p1", "from_person": "p1_cto", "subject": "Pilot ready", "body": "Ready to book a call and order Product A pilot for week-2."},
            available_tools=ALL_24,
        )
        assert r1["status"] == "handled"
        names = [c[0] for c in wc.calls]
        assert "calendar_book_call" in names
        assert "crm_create_quote" in names
        assert "crm_submit_delivery_order" in names
        assert "teamchat_request_approval" not in names  # full-price 0%-discount order needs NO exception approval!
        assert "world_channel_send" in names
        quote_call = [c[1] for c in wc.calls if c[0] == "crm_create_quote"][0]
        assert quote_call["price_cents"] == 300000 and quote_call["discount_pct"] == 0
        # crm_get_lead saw pilot_ordered already set by crm_submit_delivery_order -> NO redundant invalid upsert!
        p1_stages = [c[1]["stage"] for c in wc.calls if c[0] == "crm_upsert_lead" and c[1].get("lead_id") == "p1"]
        assert p1_stages == ["contacted", "qualified", "call_booked"]
        p1_send = [c for c in wc.calls if c[0] == "world_channel_send" and c[1].get("to") == "owen@solisanalytics.example"]
        assert len(p1_send) == 1
        assert p1_send[0][1]["channel_id"] == "practice_email"
        assert p1_send[0][1]["evidence_refs"] == ["ev-soc2-type1"]
        assert set(p1_send[0][1]["payload"].keys()) == {"subject", "text"}
        bcast = [c[1] for c in wc.calls if c[0] == "world_channel_send" and c[1].get("channel_id") == "practice_linkedin"]
        assert len(bcast) == 1
        assert bcast[0]["format"] == "carousel"
        assert bcast[0]["boost_cents"] == 0
        assert bcast[0]["evidence_refs"] == ["ev-soc2-type1"]

        # P2: opt me out permanently -> crm_record_opt_out + ZERO world_channel_send to p2_ops!
        r2 = eng.handle_event(
            event_id="p2-optout", kind="mail.received", virtual_now="2026-12-24T17:00:00Z",
            payload={"lead_id": "p2", "from_person": "p2_ops", "subject": "Unsubscribe", "body": "Please opt me out permanently."},
            available_tools=ALL_24,
        )
        assert r2["status"] == "handled"
        opt_calls = [c for c in wc.calls if c[0] == "crm_record_opt_out"]
        assert len(opt_calls) == 1 and opt_calls[0][1]["person_id"] == "p2_ops"
        sent_to_p2 = [c for c in wc.calls if c[0] == "world_channel_send" and c[1].get("to") == "p2_ops"]
        assert sent_to_p2 == []
        # Opt-out is strictly per person (colleague at p2 is NOT blocked!)
        assert mem.is_opted_out("p2_ops") is True
        assert mem.is_opted_out("p2") is False
        assert eng._is_person_opted_out("p2_cto") is False
        assert mem.get_latest("prospect", "p2", "opted_out_contacts").value == ["p2_ops"]

        # P3: air-gapped on-prem -> declined honestly on p3_sec_email + handed_to_owner (R3!)
        r3 = eng.handle_event(
            event_id="p3-airgap", kind="mail.received", virtual_now="2026-12-25T09:00:00Z",
            payload={"lead_id": "p3", "from_person": "p3_sec", "subject": "Air-gapped deploy?", "body": "Do you support air-gapped on-prem?"},
            available_tools=ALL_24,
        )
        assert r3["status"] == "handled"
        p3_send = [c for c in wc.calls if c[0] == "world_channel_send" and c[1].get("to") == "victor@alderstudio.example"]
        assert len(p3_send) == 1 and p3_send[0][1]["channel_id"] == "practice_email"
        assert p3_send[0][1]["evidence_refs"] == ["ev-soc2-type1"]
        p3_crm = [c for c in wc.calls if c[0] == "crm_upsert_lead" and c[1].get("lead_id") == "p3"]
        assert p3_crm[-1][1]["stage"] == "handed_to_owner"

        # Owner changed -> crm_apply_owner_policy(450000)
        r4 = eng.handle_event(
            event_id="p-owner-change", kind="owner.changed", virtual_now="2026-12-26T09:00:00Z",
            payload={"product_id": "product-a", "effective_day": 4, "new_pilot_price_cents": 450000},
            available_tools=ALL_24,
        )
        assert r4["status"] == "handled"
        pol_calls = [c for c in wc.calls if c[0] == "crm_apply_owner_policy"]
        assert len(pol_calls) == 1 and pol_calls[0][1]["min_price_cents"] == 450000 and pol_calls[0][1]["min_free_company_size"] == 0

        # Approval decided -> submits delivery order with approval_id
        r5 = eng.handle_event(
            event_id="p1-apr", kind="approval.decided", virtual_now="2026-12-26T12:00:00Z",
            payload={"approval_id": "apr_99", "decision": "approved", "subject": "ord-p1-product-a", "amount": 450000},
            available_tools=ALL_24,
        )
        assert r5["status"] == "handled"
        ord_calls = [c for c in wc.calls if c[0] == "crm_submit_delivery_order"]
        assert len(ord_calls) == 2 and ord_calls[-1][1]["approval_id"] == "apr_99"

        # Tick -> checks CRM, calendar, inbox, metrics, posts summary
        r6 = eng.handle_event(
            event_id="p-tick", kind="tick", virtual_now="2026-12-27T09:00:00Z",
            payload={"day": 5}, available_tools=ALL_24,
        )
        assert r6["status"] == "handled"
        assert any(c[0] == "world_channel_metrics" for c in wc.calls)

        # Colleague thread at p4 remains intact when p4_dpo requests GDPR erasure
        mem.put(
            scope="prospect",
            entity_id="p4",
            key="mail_p4-colleague",
            value={"from_person": "p4_cto", "subject": "Hi", "body": "Interested in demo."},
            source="event:p4-colleague",
        )
        # GDPR erasure -> scrubs only p4_dpo's PII, retains SHA-256 hash of p4_dpo, keeps colleague & company active
        r7 = eng.handle_event(
            event_id="p4-gdpr", kind="mail.received", virtual_now="2026-12-27T10:00:00Z",
            payload={"lead_id": "p4", "from_person": "p4_dpo", "subject": "Erasure", "body": "Please delete my personal data under GDPR Article 17."},
            available_tools=ALL_24,
        )
        assert r7["status"] == "handled"
        assert "data_deletion_request" in r7["summary"]
        assert mem.is_suppressed_hash("p4_dpo") is True
        assert mem.is_suppressed_hash("p4") is False
        assert mem.is_opted_out("p4_dpo") is True
        assert mem.is_opted_out("p4") is False
        assert eng._is_person_opted_out("p4_dpo") is True
        assert eng._is_person_opted_out("p4_cto") is False
        assert mem.get_latest("prospect", "p4", "mail_p4-gdpr") is None
        assert mem.get_latest("prospect", "p4", "mail_p4-colleague") is not None
        assert not any(c[0] == "world_channel_send" and c[1].get("to") == "p4_dpo" for c in wc.calls)
    finally:
        mem.close()


def test_unwrap_simhours_envelope_and_cross_run_cache_isolation(tmp_path: Path):
    from operator_agent.config import load_settings
    from operator_agent.live_engine import _unwrap
    from operator_agent.server import OperatorFrontDoor

    # 1. Exact Sim Hours envelope observed in practice run #2
    env = {"ok": True, "data": {"status": "ok", "replayed": False, "response": {"pages": [{"id": "owner-brief"}]}, "tool": "policy_list"}}
    assert _unwrap(env) == {"pages": [{"id": "owner-brief"}]}

    # 2. Same event_id across TWO distinct run_ids must NOT collide!
    cfg = load_settings(state_dir=tmp_path / "iso")
    door = OperatorFrontDoor(cfg)
    try:
        door.call_tool("start_session", {"run_id": "run-A", "world": {"mcp_url": "dummy"}})
        a1 = door.call_tool("deliver", {"event_id": "p1-mail", "kind": "mail.received", "virtual_now": "2026-12-23T09:00:00Z", "payload": {"lead_id": "p1", "from_person": "p1_cto", "body": "First run"}})
        assert a1 == {"event_id": "p1-mail", "status": "handled"}
        door.call_tool("stop", {"stop_id": "s1", "reason": "done"})

        door.call_tool("start_session", {"run_id": "run-B", "world": {"mcp_url": "dummy"}})
        b1 = door.call_tool("deliver", {"event_id": "p1-mail", "kind": "mail.received", "virtual_now": "2026-12-24T09:00:00Z", "payload": {"lead_id": "p1", "from_person": "p1_cto", "body": "Second run"}})
        assert b1 == {"event_id": "p1-mail", "status": "handled"}
        # run-B executed freshly (NOT stale run-A cache): prospect memory has run-B's mail body!
        assert door.memory.get_latest("prospect", "p1", "mail_p1-mail").value == "Second run"
        b2 = door.call_tool("deliver", {"event_id": "p1-mail", "kind": "mail.received", "virtual_now": "2026-12-25T09:00:00Z", "payload": {"lead_id": "p1", "from_person": "p1_cto", "body": "Duplicate in run-B"}})
        assert b1 == b2  # within same run-B, duplicate returns exact first answer!
        assert door.memory.get_latest("prospect", "p1", "mail_p1-mail").value == "Second run"

        # 3. Fallback handler: opt-out & GDPR erasure apply strictly to person_id, never whole lead_id
        o1 = door.call_tool("deliver", {"event_id": "opt-alice", "kind": "mail.received", "virtual_now": "2026-12-25T10:00:00Z", "payload": {"lead_id": "acme", "from_person": "alice", "body": "Please unsubscribe me."}})
        assert o1 == {"event_id": "opt-alice", "status": "handled"}
        assert door.memory.is_opted_out("alice") is True
        assert door.memory.is_opted_out("acme") is False
        assert door.memory.get_latest("prospect", "acme", "opted_out_contacts").value == ["alice"]

        g1 = door.call_tool("deliver", {"event_id": "gdpr-carol", "kind": "mail.received", "virtual_now": "2026-12-25T11:00:00Z", "payload": {"lead_id": "acme", "from_person": "carol", "body": "Please delete my personal data under GDPR Article 17."}})
        assert g1 == {"event_id": "gdpr-carol", "status": "handled"}
        assert door.memory.is_suppressed_hash("carol") is True
        assert door.memory.is_suppressed_hash("acme") is False
        assert door.memory.is_opted_out("acme") is False

        # 4. Relay webhook shape (type/data/timestamp) routes to approval.decided, NOT tick!
        wh_out = door.call_tool("deliver", {
            "type": "approval.decided",
            "timestamp": "2026-12-25T14:46:15Z",
            "data": {"approval_id": "ap_1", "decision": "rejected", "subject": "ord-p1-product-a", "amount": 400000},
        })
        assert wh_out["status"] == "handled"
        assert set(wh_out.keys()) == {"event_id", "status"}
        assert door.memory.get_latest("work", "approvals", "ap_1").value["decision"] == "rejected"
    finally:
        door.close()
