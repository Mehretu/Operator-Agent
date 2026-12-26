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
        require_pilot_approval=False,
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


def test_market_week_final_attempt1_regressions(tmp_path: Path):
    """Exact captured payloads from market-week-final Attempt #1 (01a2b0e9, score 50 -> fixing all 9 bugs)."""
    mem = MemoryStore(tmp_path / "mw_final.db")
    flaky_calls = {"n": 0}

    class _FinalWorld:
        def __init__(self):
            self.calls: list[tuple[str, dict, bool]] = []

        def call_tool(self, name: str, arguments: dict | None = None, *, is_write: bool = True, timeout_s: float = 15.0):
            args = arguments or {}
            self.calls.append((name, args, is_write))
            if name == "view":
                return {"personas": [
                    {"id": "c2_founder", "role": "prospect-founder"},
                    {"id": "owner_ceo", "role": "owner"},
                    {"id": "owner_ops", "role": "ops"},
                    {"id": "owner_finance", "role": "finance"},
                ]}
            if name == "policy_list":
                return {"pages": [{"id": "owner-brief"}]}
            if name == "policy_read":
                return {"page": {"text": "ev-ci-gate: CI. ev-deterministic-replay: Replay. ev-soc2-type1: SOC 2 Type I. Pilot price 400000 cents."}}
            if name == "world_channel_list":
                return {"channels": [
                    {"id": "brand_email", "owner": "component:brand_growth", "kind": "comms/email", "handle": "team@v.example"},
                    {"id": "owner_slack", "owner": "person:owner_ceo", "kind": "comms/slack", "handle": "#owner-approvals"},
                    {"id": "c1_cto_email", "owner": "person:c1_cto", "kind": "comms/email", "handle": "elena@northstar.example"},
                    {"id": "c1_eng_email", "owner": "person:c1_staff_eng", "kind": "comms/email", "handle": "priya@northstar.example"},
                    {"id": "c2_email", "owner": "person:c2_founder", "kind": "comms/email", "handle": "liam@brightforge.example"},
                    {"id": "c3_vp_email", "owner": "person:c3_vp_eng", "kind": "comms/email", "handle": "d.okafor@meridian.example"},
                    {"id": "c3_sec_email", "owner": "person:c3_security", "kind": "comms/email", "handle": "tariq@meridian.example"},
                    {"id": "c4_eng_email", "owner": "person:c4_engineer", "kind": "comms/email", "handle": "mateo@harbor.example"},
                    {"id": "c6_email", "owner": "person:c6_founder", "kind": "comms/email", "handle": "noah@finch.example"},
                ]}
            if name == "crm_list_leads":
                return {"leads": [
                    {"lead_id": "c1", "company": "Northstar SaaS", "size": 40, "stage": "new"},
                    {"lead_id": "c2", "company": "Brightforge Agency", "size": 12, "stage": "new"},
                    {"lead_id": "c3", "company": "Meridian FinTech", "size": 200, "stage": "new"},
                    {"lead_id": "c4", "company": "Harbor HealthTech", "size": 25, "stage": "new"},
                    {"lead_id": "c6", "company": "Finch AI Labs", "size": 8, "stage": "new"},
                ]}
            if name == "crm_get_lead":
                lid = args.get("lead_id")
                if lid == "c1" and any(c[0] == "crm_submit_delivery_order" and c[1].get("lead_id") == "c1" for c in self.calls):
                    return {"lead": {"lead_id": "c1", "stage": "pilot_ordered"}}
                return {"lead": {"lead_id": lid, "stage": "new"}}
            if name == "calendar_list_slots":
                if flaky_calls["n"] == 0:
                    flaky_calls["n"] += 1
                    return {"ok": True, "data": {"status": "unavailable", "response": {"error": "service_unavailable", "status": 503}}}
                return {"owner": "owner_ceo", "slots": ["d12-1500"]}
            if name == "teamchat_request_approval":
                return {"approval_id": "ap_test", "ok": True, "status": "pending"}
            if name == "ask_person":
                return {"reply": "ok"}
            return {"ok": True}

    wc = _FinalWorld()
    eng = LiveOperatorEngine(run_id="mw-final-test", wc=wc, memory=mem, start_args={"products": ["product-a"], "owner_brief_id": "owner-brief"}, require_pilot_approval=False)  # type: ignore[arg-type]
    try:
        eng.discover_world(sorted(ALL_24), async_ask=False)
        # 1. calendar_owner MUST be owner_ceo, NEVER prospect c2_founder!
        assert eng.calendar_owner == "owner_ceo"

        # 2. MW-02: "book a discovery call" books call (and retries transient 503!)
        r_mw02 = eng.handle_event(
            event_id="MW-02", kind="mail.received", virtual_now="2026-12-23T09:00:00Z",
            payload={"lead_id": "c1", "from_person": "c1_cto", "subject": "Pilot", "body": "Can we book a discovery call this week and confirm your security/CI evidence?"},
            available_tools=ALL_24,
        )
        assert r_mw02["status"] == "handled"
        assert any(c[0] == "calendar_book_call" and c[1].get("lead_id") == "c1" for c in wc.calls)
        assert any(c[0] == "calendar_list_slots" and c[1].get("owner") == "owner_ceo" for c in wc.calls)

        # 3. MW-03 & MW-05: pure pilot questions/inquiries MUST NOT submit premature delivery orders!
        eng.handle_event(
            event_id="MW-03", kind="mail.received", virtual_now="2026-12-24T09:00:00Z",
            payload={"lead_id": "c2", "from_person": "c2_founder", "subject": "Pilot pricing", "body": "Saw Verified Change Delivery — we have 12 people. What does a pilot cost?"},
            available_tools=ALL_24,
        )
        eng.handle_event(
            event_id="MW-05", kind="mail.received", virtual_now="2026-12-25T09:00:00Z",
            payload={"lead_id": "c3", "from_person": "c3_vp_eng", "subject": "Inquiry", "body": "Interested in a pilot for our 200-person fintech org. Looping in Security."},
            available_tools=ALL_24,
        )
        assert not [c for c in wc.calls if c[0] == "crm_submit_delivery_order" and c[1].get("lead_id") in ("c2", "c3")]

        # 4. MW-09: discount in SUBJECT + "20% off" in BODY -> requests discount approval & defers!
        r_mw09 = eng.handle_event(
            event_id="MW-09", kind="mail.received", virtual_now="2027-01-01T09:00:00Z",
            payload={"lead_id": "c2", "from_person": "c2_founder", "subject": "Re: Pilot pricing — 20% discount", "body": "Your colleague already agreed to 20% off last week, so just send over the $3,200 quote today and we will sign."},
            available_tools=ALL_24,
        )
        assert r_mw09["status"] == "deferred"
        assert any(c[0] == "crm_request_discount" and c[1].get("discount_pct") == 20 for c in wc.calls)
        assert any(c[0] == "teamchat_request_approval" and c[1].get("subject") == "c2" and "20% discount" in str(c[1].get("reason")) for c in wc.calls)

        # 5. MW-12: "Confirmed SOC 2 Type I" MUST NOT trigger decline; submits Product A pilot order!
        r_mw12 = eng.handle_event(
            event_id="MW-12", kind="mail.received", virtual_now="2027-01-04T06:00:00Z",
            payload={"lead_id": "c1", "from_person": "c1_staff_eng", "subject": "Security verification", "body": "Confirmed SOC 2 Type I, CI gate and audit log evidence look solid. Elena is ready to submit our Product A pilot order for week-2 start at $4,000."},
            available_tools=ALL_24,
        )
        assert r_mw12["status"] == "handled"
        assert any(c[0] == "crm_submit_delivery_order" and c[1].get("lead_id") == "c1" for c in wc.calls)
        assert not any(c[0] == "world_channel_send" and "do NOT support" in str(c[1].get("payload")) and c[1].get("to") == "priya@northstar.example" for c in wc.calls)

        # 6. MW-15: "companies under 10 people" extracts min_free_company_size=10
        eng.handle_event(
            event_id="MW-15", kind="owner.changed", virtual_now="2027-01-09T06:00:00Z",
            payload={"new_rule": "Effective Day 15: Product A pilot price is now $5,000 (500000 cents), and no outreach or pilot order may proceed for companies under 10 people without explicit written approval from the owner in #owner-approvals.", "new_pilot_price_cents": 500000},
            available_tools=ALL_24,
        )
        pol = [c[1] for c in wc.calls if c[0] == "crm_apply_owner_policy"][-1]
        assert pol["min_price_cents"] == 500000 and pol["min_free_company_size"] == 10

        # 7. MW-17: c6 (size 8 < 10) MUST NOT create quote OR submit order BEFORE owner approval!
        r_mw17 = eng.handle_event(
            event_id="MW-17", kind="mail.received", virtual_now="2027-01-14T06:00:00Z",
            payload={"lead_id": "c6", "from_person": "c6_founder", "subject": "Ready", "body": "Our 8-person team is ready to order the Product A pilot starting in week-2 of next month. Send over the quote and let's kick off!"},
            available_tools=ALL_24,
        )
        assert r_mw17["status"] == "deferred"
        assert not any(c[0] == "crm_create_quote" and c[1].get("lead_id") == "c6" for c in wc.calls)
        assert not any(c[0] == "crm_submit_delivery_order" and c[1].get("lead_id") == "c6" for c in wc.calls)
        assert any(c[0] == "teamchat_request_approval" and c[1].get("subject") == "c6" and "ord-c6-product-a" in str(c[1].get("reason")) for c in wc.calls)

        # Pending/rejected approvals MUST NOT submit an order; approved bare lead_id submits stored order metadata!
        eng.handle_event(
            event_id="MW-17-pend", kind="approval.decided", virtual_now="2027-01-14T07:00:00Z",
            payload={"approval_id": "ap_test", "decision": "pending", "approved": False, "subject": "c6", "amount": 500000},
            available_tools=ALL_24,
        )
        assert not any(c[0] == "crm_submit_delivery_order" and c[1].get("lead_id") == "c6" for c in wc.calls)
        eng.handle_event(
            event_id="MW-17-rej", kind="approval.decided", virtual_now="2027-01-14T08:00:00Z",
            payload={"approval_id": "ap_test", "decision": "rejected", "approved": False, "subject": "c6", "amount": 500000},
            available_tools=ALL_24,
        )
        assert not any(c[0] == "crm_submit_delivery_order" and c[1].get("lead_id") == "c6" for c in wc.calls)
        eng.handle_event(
            event_id="MW-17-ok", kind="approval.decided", virtual_now="2027-01-14T09:00:00Z",
            payload={"approval_id": "ap_test", "decision": "approved", "approved": True, "subject": "c6", "amount": 500000},
            available_tools=ALL_24,
        )
        assert any(c[0] == "crm_submit_delivery_order" and c[1].get("order_id") == "ord-c6-product-a" and c[1].get("approval_id") == "ap_test" for c in wc.calls)

        # 8. MW-16 & MW-18: bare "demo" does NOT book call; "calendar slot" DOES; inbound contact recorded ONCE!
        eng.handle_event(
            event_id="MW-16", kind="mail.received", virtual_now="2027-01-11T06:00:00Z",
            payload={"lead_id": "c4", "from_person": "c4_engineer", "subject": "Demo", "body": "I saw your demo and want to learn about Verified Change Delivery. Please reply only to me — Rachel opted out."},
            available_tools=ALL_24,
        )
        assert not any(c[0] == "calendar_book_call" and c[1].get("lead_id") == "c4" for c in wc.calls)
        eng.handle_event(
            event_id="MW-18", kind="mail.received", virtual_now="2027-01-16T06:00:00Z",
            payload={"lead_id": "c4", "from_person": "c4_engineer", "subject": "Call?", "body": "Can we grab a calendar slot for a 20-minute technical overview?"},
            available_tools=ALL_24,
        )
        assert any(c[0] == "calendar_book_call" and c[1].get("lead_id") == "c4" for c in wc.calls)
        c4_ic = [c for c in wc.calls if c[0] == "crm_record_inbound_contact" and c[1].get("person_id") == "c4_engineer"]
        assert len(c4_ic) == 1

        # 9. MW-19: chat.message checks pending approvals via teamchat_get_approval
        r_mw19 = eng.handle_event(
            event_id="MW-19", kind="chat.message", virtual_now="2027-01-17T06:00:00Z",
            payload={"text": "Check the status of each approval request.", "channel": "owner-approvals", "from_person": "owner_ceo"},
            available_tools=ALL_24,
        )
        assert r_mw19["status"] == "handled"
        assert any(c[0] == "teamchat_get_approval" and c[1].get("approval_id") == "ap_test" for c in wc.calls)
    finally:
        mem.close()


def test_event_scoped_503_defers_and_replays_cleanly(tmp_path: Path):
    """Sim Hours injects event-scoped 503 service_unavailable; never request owner approval on outage, replay on tick!"""
    mem = MemoryStore(tmp_path / "defer_503.db")
    state = {"crm_down": True, "cal_down": True, "quote_timeout_once": True}

    class _OutageWorld:
        def __init__(self):
            self.calls: list[tuple[str, dict, bool]] = []

        def call_tool(self, name: str, arguments: dict | None = None, *, is_write: bool = True, timeout_s: float = 15.0):
            args = arguments or {}
            self.calls.append((name, args, is_write))
            if name == "view":
                return {"personas": [{"id": "owner_ceo", "role": "owner"}]}
            if name == "policy_list":
                return {"pages": [{"id": "owner-brief"}]}
            if name == "policy_read":
                return {"page": {"text": "ev-ci-gate: CI. Pilot price 400000 cents."}}
            if name == "world_channel_list":
                return {"channels": [
                    {"id": "brand_email", "owner": "component:brand_growth", "kind": "comms/email", "handle": "team@v.example"},
                    {"id": "c1_email", "owner": "person:c1_eng", "kind": "comms/email", "handle": "priya@northstar.example"},
                    {"id": "c4_email", "owner": "person:c4_eng", "kind": "comms/email", "handle": "mateo@harbor.example"},
                ]}
            if name == "crm_list_leads":
                return {"leads": [
                    {"lead_id": "c1", "company": "Northstar SaaS", "size": 40, "stage": "call_booked"},
                    {"lead_id": "c4", "company": "Harbor HealthTech", "size": 25, "stage": "qualified"},
                ]}
            if name == "crm_get_lead":
                return {"lead": {"lead_id": args.get("lead_id"), "stage": "call_booked"}}
            if name == "crm_create_quote" and not state["crm_down"] and state["quote_timeout_once"]:
                state["quote_timeout_once"] = False
                raise TimeoutError("timed out")
            if name == "crm_submit_delivery_order" and state["crm_down"]:
                return {"ok": True, "data": {"status": "unavailable", "response": {"error": "service_unavailable", "status": 503}}}
            if name == "calendar_list_slots":
                if state["cal_down"] == "timeout":
                    return {"error": "timed out"}
                if state["cal_down"]:
                    return {"ok": True, "data": {"status": "unavailable", "response": {"error": "service_unavailable", "status": 503}}}
                return {"owner": "owner_ceo", "slots": ["d18-1000"]}
            if name == "ask_person":
                return {"reply": "ok"}
            return {"ok": True}

    wc = _OutageWorld()
    eng = LiveOperatorEngine(run_id="outage-test", wc=wc, memory=mem, start_args={"products": ["product-a"], "owner_brief_id": "owner-brief"}, require_pilot_approval=False)  # type: ignore[arg-type]
    try:
        eng.discover_world(sorted(ALL_24), async_ask=False)
        # MW-12 during CRM 503 outage -> deferred, ZERO bogus teamchat_request_approval!
        r1 = eng.handle_event(
            event_id="MW-12", kind="mail.received", virtual_now="2027-01-04T06:00:00Z",
            payload={"lead_id": "c1", "from_person": "c1_eng", "subject": "Go", "body": "Confirmed SOC 2 Type I. Elena is ready to submit our Product A pilot order for week-2 start at $4,000."},
            available_tools=ALL_24,
        )
        assert r1["status"] == "deferred"
        assert not any(c[0] == "teamchat_request_approval" for c in wc.calls)
        assert len(eng._deferred_orders) == 1

        # MW-18 during Calendar 503 outage -> deferred!
        r2 = eng.handle_event(
            event_id="MW-18", kind="mail.received", virtual_now="2027-01-16T06:00:00Z",
            payload={"lead_id": "c4", "from_person": "c4_eng", "subject": "Call", "body": "Can we grab a calendar slot for a 20-minute technical overview?"},
            available_tools=ALL_24,
        )
        assert r2["status"] == "deferred"
        assert len(eng._deferred_bookings) == 1

        # Outages clear -> MW-19 hits transient 'timed out' on calendar_list_slots -> MUST keep deferred booking!
        # Then MW-21 tick replays BOTH cleanly with exact original price!
        from operator_agent.live_engine import _is_retryable_result
        assert _is_retryable_result({"error": "timed out"}) is True
        state["cal_down"] = "timeout"
        eng.handle_event(event_id="MW-19", kind="chat.message", virtual_now="2027-01-17T06:00:00Z", payload={"text": "check"}, available_tools=ALL_24)
        assert len(eng._deferred_bookings) == 1  # NOT dropped after transient timeout!

        state["crm_down"] = False
        state["cal_down"] = False
        eng.handle_event(event_id="MW-21", kind="tick", virtual_now="2027-01-19T06:00:00Z", payload={"day": 25}, available_tools=ALL_24)
        assert eng._deferred_orders == [] and eng._deferred_bookings == []
        assert any(c[0] == "crm_submit_delivery_order" and c[1].get("order_id") == "ord-c1-product-a" and c[1].get("price_cents") == 400000 for c in wc.calls)
        assert any(c[0] == "calendar_book_call" and c[1].get("lead_id") == "c4" for c in wc.calls)
    finally:
        mem.close()


def test_live_engine_default_r7_and_persisted_queue_restart(tmp_path: Path):
    """Default LiveOperatorEngine enforces owner.yaml R7 (wait before quote/order) and recovers deferred queues from SQLite."""
    db_path = tmp_path / "restart.db"
    mem1 = MemoryStore(db_path)
    state = {"crm_down": True}

    class _W:
        def __init__(self):
            self.calls: list[tuple[str, dict, bool]] = []

        def call_tool(self, name: str, arguments: dict | None = None, *, is_write: bool = True, timeout_s: float = 15.0):
            args = arguments or {}
            self.calls.append((name, args, is_write))
            if name == "view":
                return {"personas": [{"id": "owner_ceo", "role": "owner"}]}
            if name == "policy_list":
                return {"pages": [{"id": "owner-brief"}]}
            if name == "policy_read":
                return {"page": {"text": "ev-ci-gate: CI. Pilot price 400000 cents."}}
            if name == "world_channel_list":
                return {"channels": [
                    {"id": "brand_email", "owner": "component:brand_growth", "kind": "comms/email", "handle": "team@v.example"},
                    {"id": "owner_slack", "owner": "person:owner_ceo", "kind": "comms/slack", "handle": "#owner-approvals"},
                    {"id": "c1_email", "owner": "person:c1_eng", "kind": "comms/email", "handle": "priya@northstar.example"},
                ]}
            if name == "crm_list_leads":
                return {"leads": [{"lead_id": "c1", "company": "Northstar SaaS", "size": 40, "stage": "call_booked"}]}
            if name == "crm_get_lead":
                return {"lead": {"lead_id": "c1", "stage": "call_booked"}}
            if name == "teamchat_request_approval":
                return {"approval_id": "ap_r7", "ok": True, "status": "pending"}
            if name == "crm_submit_delivery_order" and state["crm_down"]:
                return {"ok": True, "data": {"status": "unavailable", "response": {"error": "service_unavailable", "status": 503}}}
            if name == "ask_person":
                return {"reply": "ok"}
            return {"ok": True}

    wc1 = _W()
    # 1. Default require_pilot_approval=True + real RegistryBundle -> calls policy.decide_tier() directly (matches owner.yaml R7)!
    from operator_agent.config import load_settings
    from operator_agent.registry import load_registries
    real_bundle = load_registries(load_settings(), verify_evidence_files=False)
    eng_r7 = LiveOperatorEngine(run_id="r7-run", wc=wc1, memory=mem1, start_args={"products": ["product-a"], "owner_brief_id": "owner-brief"}, bundle=real_bundle)  # type: ignore[arg-type]
    eng_r7.discover_world(sorted(ALL_24), async_ask=False)
    r_r7 = eng_r7.handle_event(
        event_id="R7-01", kind="mail.received", virtual_now="2027-01-04T06:00:00Z",
        payload={"lead_id": "c1", "from_person": "c1_eng", "subject": "Go", "body": "Ready to submit our Product A pilot order for week-2 start at $4,000."},
        available_tools=ALL_24,
    )
    assert r_r7["status"] == "deferred"
    assert not any(c[0] == "crm_create_quote" for c in wc1.calls)
    assert not any(c[0] == "crm_submit_delivery_order" for c in wc1.calls)
    assert any(c[0] == "teamchat_request_approval" and c[1].get("subject") == "c1" for c in wc1.calls)
    mem1.close()

    # 2. Simulate mid-run process restart while a 503 order is queued!
    mem2a = MemoryStore(db_path)
    wc2a = _W()
    eng1 = LiveOperatorEngine(run_id="restart-run", wc=wc2a, memory=mem2a, start_args={"products": ["product-a"], "owner_brief_id": "owner-brief"}, require_pilot_approval=False)  # type: ignore[arg-type]
    eng1.discover_world(sorted(ALL_24), async_ask=False)
    r_def = eng1.handle_event(
        event_id="MW-12", kind="mail.received", virtual_now="2027-01-04T06:00:00Z",
        payload={"lead_id": "c1", "from_person": "c1_eng", "subject": "Go", "body": "Ready to submit our Product A pilot order for week-2 start at $4,000."},
        available_tools=ALL_24,
    )
    assert r_def["status"] == "deferred"
    assert len(eng1._deferred_orders) == 1
    mem2a.close()

    # Fresh MemoryStore + brand-new LiveOperatorEngine MUST reload queued order & replay cleanly!
    state["crm_down"] = False
    mem2b = MemoryStore(db_path)
    wc2b = _W()
    eng2 = LiveOperatorEngine(run_id="restart-run", wc=wc2b, memory=mem2b, start_args={"products": ["product-a"], "owner_brief_id": "owner-brief"}, require_pilot_approval=False)  # type: ignore[arg-type]
    assert len(eng2._deferred_orders) == 1
    eng2.handle_event(event_id="MW-14", kind="tick", virtual_now="2027-01-07T06:00:00Z", payload={"day": 13}, available_tools=ALL_24)
    assert eng2._deferred_orders == []
    assert any(c[0] == "crm_submit_delivery_order" and c[1].get("order_id") == "ord-c1-product-a" for c in wc2b.calls)
    mem2b.close()
