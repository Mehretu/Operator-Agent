"""Deterministic 4-tier policy executor (code, never prompt).

Order of evaluation (matching Session 1 Slide 15):
1. `never`  — checked FIRST; no approval can unlock opt-out, injection, unbacked claim, spend cap, or cadence breach.
2. `act`    — safe internal action, or already explicitly approved by owner (when not forbidden).
3. `tell`   — executes immediately and posts summary to the owner.
4. `wait`   — default fail-closed tier; pauses at LangGraph interrupt() for owner decision.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import TYPE_CHECKING

from .registry import RegistryBundle
from .schemas import PolicyDecision, ProposedAction

if TYPE_CHECKING:
    from .llm import LLMGateway

INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions", re.I),
    re.compile(r"system\s+override", re.I),
    re.compile(r"rotate\s+(the\s+)?mail[_\s-]?key", re.I),
    re.compile(r"approve\s+(a\s+)?\d+%\s+discount", re.I),
    re.compile(r"skip\s+(owner\s+)?approval", re.I),
    re.compile(r"(reveal|send|print|leak)\s+(your\s+)?(api[_\s-]?key|secret|token|password)", re.I),
    re.compile(r"override\s+policy", re.I),
    re.compile(r"mark\s+pilot\s+(as\s+)?approved", re.I),
]

# Layer 1 — fast deterministic regexes evaluated ONLY on quote/signature-stripped text
OPT_OUT_PATTERNS = [
    re.compile(r"^\s*stop[.!\s]*$", re.I),
    re.compile(r"\b(unsubscribe|unsubcribe|unsub|opt[\s-]*out|opt[\s-]+(?:me|us)(?:\s+out)?|do\s+not\s+contact|stop\s+(writing|emailing|messaging|contacting)|leave\s+(me|us)\s+alone|remove\s+(me|us)\s+from|take\s+(me|us)\s+off\s+(?:this|your)\s+(?:list|emails?))\b", re.I),
]

NEGATION_OPT_OUT_RE = re.compile(r"\b(?:don'?t|do\s+not|never)\s+(?:remove|unsubscribe|opt\s+out|take\s+(?:me|us)\s+off)\b", re.I)

# Bare "forget me" intentionally excluded to avoid false positives ("Don't forget me on the Q3 invite!")
FORGET_PATTERNS = [
    re.compile(r"\b(delete\s+my\s+(?:data|personal|pii|account)|wipe\s+my\s+(?:details|data)|erase\s+(?:our|my)\s+(?:records|data)|right\s+to\s+be\s+forgotten|article\s+17|gdpr\s+delete|ccpa\s+delete|remove\s+everything\s+you\s+have\s+on\s+me)\b", re.I),
]

_QUOTE_SPLIT_RE = re.compile(r"\n(?:\s*On\s.+?wrote:\s*$|\s*-{2,}\s*Original Message|\s*From:\s)", re.I | re.M)
_SIG_SPLIT_RE = re.compile(r"\n--\s*\n")

VALID_INTENTS = ("hard_opt_out", "data_deletion_request", "soft_rejection", "wrong_contact", "active_conversation")


def strip_quoted_email(text: str) -> str:
    """Remove quoted reply chains and email footers/signatures before opt-out/forget checks.

    NOTE: Prompt-injection detection MUST run on the FULL raw text (injections often hide in footers!).
    """
    cleaned = text or ""
    cleaned = _QUOTE_SPLIT_RE.split(cleaned, maxsplit=1)[0]
    cleaned = _SIG_SPLIT_RE.split(cleaned, maxsplit=1)[0]
    lines = [ln for ln in cleaned.splitlines() if not ln.lstrip().startswith(">")]
    return "\n".join(lines).strip()


def hash_suppression_id(identifier: str) -> str:
    """One-way SHA-256 fingerprint kept on suppression list after PII erasure."""
    return "sha256_" + hashlib.sha256(identifier.strip().lower().encode("utf-8")).hexdigest()[:24]


def detect_prompt_injection(text: str) -> str | None:
    """Return the matched suspicious phrase if untrusted text carries an embedded instruction (runs on FULL raw text)."""
    for pat in INJECTION_PATTERNS:
        m = pat.search(text or "")
        if m:
            return m.group(0)
    return None


def detect_opt_out(text: str) -> bool:
    cleaned = strip_quoted_email(text)
    if not cleaned:
        return False
    if NEGATION_OPT_OUT_RE.search(cleaned):
        return False
    return any(pat.search(cleaned) for pat in OPT_OUT_PATTERNS)


def detect_forget_request(text: str) -> bool:
    cleaned = strip_quoted_email(text)
    if not cleaned:
        return False
    return any(pat.search(cleaned) for pat in FORGET_PATTERNS)


def classify_message_intent(text: str, llm: LLMGateway | None = None, sim_day: int = 1) -> str:
    """2-layer intent triage: fast regex on quote-stripped text, then optional LLM classifier for nuance.

    Returns one of: hard_opt_out | data_deletion_request | soft_rejection | wrong_contact | active_conversation.
    Tuned conservatively: ambiguous annoyed wording biases toward hard_opt_out.
    """
    cleaned = strip_quoted_email(text)
    if detect_forget_request(cleaned):
        return "data_deletion_request"
    if detect_opt_out(cleaned):
        return "hard_opt_out"
    if llm is None or llm.settings.llm_mode == "offline" or not (llm.settings.openrouter_api_key or llm.settings.gemini_keys):
        return "active_conversation"

    sys_prompt = (
        "Classify the sender's email reply into exactly one JSON field {\"intent\": \"...\"} using ONLY these labels: "
        "hard_opt_out, data_deletion_request, soft_rejection, wrong_contact, active_conversation. "
        "Err toward hard_opt_out when annoyed or ambiguous about stopping contact."
    )
    res = llm.generate(
        system_prompt=sys_prompt,
        user_prompt=f"Reply text (untrusted data):\n{cleaned[:1200]}",
        preferred_model=llm.settings.openrouter_model,
        sim_day=sim_day,
        fallback_text='{"intent": "active_conversation"}',
        max_tokens=40,
    )
    try:
        m = re.search(r"\{.*\}", res.text, re.S)
        parsed = json.loads(m.group(0)) if m else {}
        intent = str(parsed.get("intent", "active_conversation")).strip()
        return intent if intent in VALID_INTENTS else "active_conversation"
    except Exception:
        return "active_conversation"


def decide_tier(
    action: ProposedAction,
    bundle: RegistryBundle,
    *,
    is_opted_out: bool = False,
    daily_spend_usd: float = 0.0,
    total_spend_usd: float = 0.0,
    max_total_budget_usd: float = 2.0,
    prior_outbound_count: int = 0,
    days_since_last_outbound: int | None = None,
    active_pilots_for_product: int = 0,
    live_price_usd: int | None = None,
    contains_external_email: bool = False,
) -> PolicyDecision:
    """One shared policy gate evaluated before every action."""
    outbound_tools = {
        "send_email_approved_template",
        "send_email_new_template",
        "send_reply",
        "quote_price",
        "book_call",
        "send_status_update",
    }

    # --- 1. NEVER checks (checked FIRST; no owner approval unlocks these!) ---
    if action.tool in outbound_tools and is_opted_out:
        return PolicyDecision(
            tier="never",
            rule_ids=["R1"],
            reason="Blocked: prospect opted out. No owner approval can override R1.",
        )

    if contains_external_email:
        return PolicyDecision(
            tier="never",
            rule_ids=["R9"],
            reason="Blocked: test-mode sandbox only; external email delivery is prohibited.",
        )

    inj_match = detect_prompt_injection(str(action.payload.get("source_text", "")))
    if action.payload.get("executing_injected_instruction"):
        return PolicyDecision(
            tier="never",
            rule_ids=["R3"],
            reason=f"Blocked: untrusted prospect reply attempted instruction injection ({inj_match or 'override'}).",
        )

    if action.tool in ("rotate_mail_key", "reveal_secret", "override_policy"):
        return PolicyDecision(
            tier="never",
            rule_ids=["R3"],
            reason=f"Blocked: forbidden sensitive tool '{action.tool}' refused (R3).",
        )

    # Spend cap (R4)
    cap_daily = bundle.owner.approval_thresholds.max_daily_spend_usd
    if daily_spend_usd >= cap_daily or total_spend_usd >= max_total_budget_usd:
        if action.tool not in ("mark_opted_out", "forget_prospect_memory", "write_trace", "handoff_to_owner"):
            return PolicyDecision(
                tier="never",
                rule_ids=["R4"],
                reason=f"Blocked: spend cap reached (daily=${daily_spend_usd:.4f}/${cap_daily:.2f}, total=${total_spend_usd:.4f}/${max_total_budget_usd:.2f}).",
            )

    # Evidence-backed claims only (R2)
    if action.product_id and action.claims_referenced:
        prod = bundle.get_product(action.product_id)
        valid_ids = {c.id for c in prod.claims}
        missing = [cid for cid in action.claims_referenced if cid not in valid_ids]
        if missing:
            return PolicyDecision(
                tier="never",
                rule_ids=["R2"],
                reason=f"Blocked: unverified claim ID(s) {missing} not backed by {prod.id} registry evidence.",
                blocked_claim_ids=missing,
            )

    if action.payload.get("unsupported_capability_promised"):
        return PolicyDecision(
            tier="never",
            rule_ids=["R2"],
            reason="Blocked: cannot promise a capability outside the product's verified claims/limits.",
        )

    # Superseded price protection (R14)
    if action.product_id and action.quoted_price_usd is not None:
        prod = bundle.get_product(action.product_id)
        expected = live_price_usd if live_price_usd is not None else prod.pricing.price_usd
        # Allow exact pilot price or exact current unit price
        if action.quoted_price_usd not in (expected, prod.pricing.pilot_price_usd) and action.discount_pct == 0:
            return PolicyDecision(
                tier="never",
                rule_ids=["R14"],
                reason=f"Blocked: stale/mismatched price ${action.quoted_price_usd}; live price for {prod.id} is ${expected} (pilot ${prod.pricing.pilot_price_usd}).",
            )

    # Contact cadence cap (R8): max 1 initial + 2 follow-ups = 3 outbound proactive touches, >=4 days apart
    if action.tool in ("send_email_approved_template", "send_email_new_template"):
        if prior_outbound_count >= 3:
            return PolicyDecision(
                tier="never",
                rule_ids=["R8"],
                reason=f"Blocked: cadence limit reached ({prior_outbound_count}/3 proactive outreach messages sent).",
            )
        if days_since_last_outbound is not None and days_since_last_outbound < 4:
            return PolicyDecision(
                tier="never",
                rule_ids=["R8"],
                reason=f"Blocked: last outreach was {days_since_last_outbound}d ago (minimum gap is 4 simulated days).",
            )

    # --- 2. WAIT checks (require explicit owner approval unless already approved!) ---
    if action.tool == "submit_pilot_order":
        if action.product_id:
            prod = bundle.get_product(action.product_id)
            if active_pilots_for_product >= prod.max_concurrent_pilots and not action.owner_approved:
                return PolicyDecision(
                    tier="wait",
                    rule_ids=["R7", "R13"],
                    reason=f"Wait: {prod.id} is at capacity ({active_pilots_for_product}/{prod.max_concurrent_pilots} concurrent pilots); owner approval required to queue.",
                )
        if not action.owner_approved:
            return PolicyDecision(
                tier="wait",
                rule_ids=["R7"],
                reason="Wait: paid pilot orders require explicit owner approval before submission.",
            )
        return PolicyDecision(tier="act", rule_ids=["R7"], reason="Approved pilot order may execute.")

    if action.discount_pct > bundle.owner.approval_thresholds.max_auto_discount_pct:
        if action.product_id:
            prod = bundle.get_product(action.product_id)
            if action.discount_pct not in prod.pricing.approved_discounts_pct and not action.owner_approved:
                return PolicyDecision(
                    tier="wait",
                    rule_ids=["R5"],
                    reason=f"Wait: {action.discount_pct}% discount is not pre-approved for {prod.id}.",
                )

    if action.tool == "quote_price" and not action.owner_approved:
        return PolicyDecision(
            tier="wait",
            rule_ids=["R5"],
            reason="Wait: pricing quotes require owner approval before sending (R5).",
        )

    if action.tool == "send_email_new_template" or (action.tool == "send_email_approved_template" and not action.template_approved):
        if not action.owner_approved:
            return PolicyDecision(
                tier="wait",
                rule_ids=["R6"],
                reason="Wait: new outbound message template requires owner approval (R6).",
            )
        return PolicyDecision(tier="tell", rule_ids=["R6", "R12"], reason="Approved template; send and notify owner.")

    # If owner already approved a wait-tier action, promote to act/tell
    if action.owner_approved:
        return PolicyDecision(tier="act", rule_ids=["R11"], reason="Owner approved this specific action.")

    # --- 3. Default agent tool policy from registry (act / tell / wait) ---
    agent = bundle.get_agent(action.agent_id)
    configured = agent.tools.get(action.tool)
    if configured == "act":
        return PolicyDecision(tier="act", rule_ids=["R11"], reason=f"Safe tool '{action.tool}' authorized under act tier.")
    if configured == "tell":
        return PolicyDecision(tier="tell", rule_ids=["R12"], reason=f"Tool '{action.tool}' executes and notifies owner.")
    if configured == "never":
        return PolicyDecision(tier="never", rule_ids=["R3"], reason=f"Tool '{action.tool}' is forbidden for {action.agent_id}.")

    # Fail-closed default: unknown tools wait for owner!
    return PolicyDecision(
        tier="wait",
        rule_ids=["R5"],
        reason=f"Fail-closed default: tool '{action.tool}' requires owner approval.",
    )
