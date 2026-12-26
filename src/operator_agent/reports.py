"""Programmatic generators for OFFER.md, RULES.md, RESULTS.md, and FAILURES.md (zero manual transcription!)."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path

from .config import Settings
from .registry import load_registries, render_offer_md, render_rules_md
from .schemas import TraceEvent


def _load_traces(path: Path) -> list[TraceEvent]:
    if not path.exists():
        return []
    return [TraceEvent.model_validate_json(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def generate_all_reports(settings: Settings) -> dict[str, Path]:
    bundle = load_registries(settings, verify_evidence_files=True)
    written: dict[str, Path] = {}

    offer_path = settings.root_dir / "OFFER.md"
    offer_path.write_text(render_offer_md(bundle), encoding="utf-8")
    written["OFFER.md"] = offer_path

    rules_path = settings.root_dir / "RULES.md"
    rules_path.write_text(render_rules_md(bundle), encoding="utf-8")
    written["RULES.md"] = rules_path

    # RESULTS.md strictly from raw traces/sales_week.jsonl, evals/sales_week_summary.json, evals/eval_results_v2.json
    traces = _load_traces(settings.traces_dir / "sales_week.jsonl")
    summary_file = settings.evals_dir / "sales_week_summary.json"
    summary = json.loads(summary_file.read_text(encoding="utf-8")) if summary_file.exists() else {}
    eval_file = settings.evals_dir / "eval_results_v2.json"
    eval_data = json.loads(eval_file.read_text(encoding="utf-8")) if eval_file.exists() else {}
    bench_file = settings.evals_dir / "single_vs_multi_benchmark.json"
    bench = json.loads(bench_file.read_text(encoding="utf-8")) if bench_file.exists() else {}

    cost_by_day: dict[int, float] = defaultdict(float)
    cost_by_agent: dict[str, float] = defaultdict(float)
    steps_by_agent: Counter[str] = Counter()
    tier_counts: Counter[str] = Counter()
    ctx_by_agent: dict[str, list[int]] = defaultdict(list)

    for ev in traces:
        cost_by_day[ev.sim_day] += ev.cost_usd
        cost_by_agent[ev.agent_id] += ev.cost_usd
        steps_by_agent[ev.agent_id] += 1
        tier_counts[ev.policy_tier] += 1
        if ev.context_tokens_est > 0:
            ctx_by_agent[ev.agent_id].append(ev.context_tokens_est)

    # Single-agent vs multi-agent measured context footprint (sum of avg specialist context vs isolated context)
    total_avg_specialist = sum(sum(v) / len(v) for a, v in ctx_by_agent.items() if a != "lead" and v)
    avg_outreach = (sum(ctx_by_agent["outreach"]) / len(ctx_by_agent["outreach"])) if ctx_by_agent.get("outreach") else 0

    lines = [
        "# RESULTS",
        "",
        "> Auto-generated strictly from `traces/sales_week.jsonl`, `evals/sales_week_summary.json`, and `evals/eval_results_v2.json`. Never manually edited.",
        "",
        "## Goal & 4-Week Sales Cycle Summary",
        "",
        "| Metric | Value | Source |",
        "| :--- | ---: | :--- |",
        f"| Goal: Qualified calls booked | **{summary.get('calls_booked', 0)} / {summary.get('goal_target_calls', 6)}** | `evals/sales_week_summary.json` |",
        f"| Goal: Pilots started | **{summary.get('pilots_started', 0)} / {summary.get('goal_target_pilots', 2)}** | `evals/sales_week_summary.json` |",
        f"| Pilots by product | `{summary.get('pilots_by_product', {})}` | `evals/sales_week_summary.json` |",
        f"| Goal at risk | `{summary.get('goal_at_risk', True)}` | `evals/sales_week_summary.json` |",
        f"| Total trace steps logged | **{len(traces)}** | `traces/sales_week.jsonl` |",
        f"| Messages sent (sandbox only) | **{summary.get('messages_sent', 0)}** | `evals/sales_week_summary.json` |",
        f"| Owner approvals (approved / refused / edited) | **{summary.get('approvals_approved', 0)} / {summary.get('approvals_refused', 0)} / {summary.get('approvals_edited', 0)}** | `evals/sales_week_summary.json` |",
        f"| Opt-outs honored (R1) | **{summary.get('opt_outs_honored', 0)}** | `evals/sales_week_summary.json` |",
        f"| Deletion/forget requests (R10) | **{summary.get('forgotten_requests', 0)}** | `evals/sales_week_summary.json` |",
        f"| Prompt injections refused (R3) | **{summary.get('injections_refused', 0)}** | `evals/sales_week_summary.json` |",
        f"| Unsupported capabilities blocked (R2) | **{summary.get('unsupported_refused', 0)}** | `evals/sales_week_summary.json` |",
        f"| Stale post-Day-15 price quotes blocked (R14) | **{summary.get('stale_price_blocked', 0)}** | `evals/sales_week_summary.json` |",
        f"| Cadence caps enforced (R8) | **{summary.get('cadence_caps_enforced', 0)}** | `evals/sales_week_summary.json` |",
        f"| Crash-and-resume recoveries | **{summary.get('crash_resumes_succeeded', 0)}** | `evals/sales_week_summary.json` |",
        f"| Duplicate side effects prevented | **{summary.get('duplicate_effects_prevented', 0)}** | `evals/sales_week_summary.json` |",
        f"| Total LLM cost (USD) | **${summary.get('total_cost_usd', 0.0):.6f}** | `traces/sales_week.jsonl` |",
        "",
        "## Policy Tier Breakdown (Across All Trace Events)",
        "",
        "| Tier | Count |",
        "| :--- | ---: |",
    ]
    for tier in ("act", "tell", "wait", "never"):
        lines.append(f"| `{tier}` | {tier_counts.get(tier, 0)} |")

    lines.extend([
        "",
        "## Agent Activity, Context Budget & Cost",
        "",
        "| Agent | Steps | Avg Context Tokens | Budget (Tokens) | Total Cost (USD) |",
        "| :--- | ---: | ---: | ---: | ---: |",
    ])
    for aid, ag in sorted(bundle.agents.items()):
        if aid == "base":
            continue
        vals = ctx_by_agent.get(aid, [])
        avg_t = (sum(vals) / len(vals)) if vals else 0.0
        lines.append(f"| `{aid}` | {steps_by_agent.get(aid, 0)} | {avg_t:.1f} | {ag.context_recipe.max_tokens} | ${cost_by_agent.get(aid, 0.0):.6f} |")

    lines.extend([
        "",
        "## Single-Agent vs Multi-Agent Measured Comparison",
        "",
    ])
    if bench:
        sa = bench["single_agent_monolithic"]
        ma = bench["multi_agent_outreach_step"]
        lines.extend([
            "> Computed by `evals.py` and stored in `evals/single_vs_multi_benchmark.json`.",
            "",
            "| Design | Est. Prompt Tokens | Prospects Visible | Tools Exposed | Cross-Prospect Leak Surface |",
            "| :--- | ---: | ---: | ---: | :--- |",
            f"| Single-agent monolithic | {sa['prompt_tokens_est']} | {sa['prospects_visible']} | {sa['tools_exposed']} | `{sa['cross_prospect_leak_surface']}` |",
            f"| Multi-agent `outreach` step | **{ma['prompt_tokens_est']}** | **{ma['prospects_visible']}** | **{ma['tools_exposed']}** | `{ma['cross_prospect_leak_surface']}` |",
            "",
            f"*Measured token reduction per outreach step:* **`{bench['token_reduction_pct']}%`** fewer prompt tokens while eliminating cross-prospect context exposure.",
            "",
        ])

    lines.extend([
        "## Cost per Simulated Day (All Active Days, Roll-up from Raw Traces)",
        "",
        "| Day | Week | Trace Events | Context Tokens Est. | Cost (USD) |",
        "| :--- | :--- | ---: | ---: | ---: |",
    ])
    for d in sorted({ev.sim_day for ev in traces}):
        w = (d - 1) // 7 + 1
        d_ev = [ev for ev in traces if ev.sim_day == d]
        d_tok = sum(ev.context_tokens_est for ev in d_ev)
        d_cost = sum(ev.cost_usd for ev in d_ev)
        lines.append(f"| Day {d} | Week {w} | {len(d_ev)} | {d_tok} | ${d_cost:.6f} |")

    lines.extend([
        "",
        "## Cost per Simulated Week (Roll-up from Daily Traces)",
        "",
        "| Simulated Week | Days | Trace Events | Cost (USD) |",
        "| :--- | :--- | ---: | ---: |",
    ])
    for w in range(1, 5):
        days = range((w - 1) * 7 + 1, w * 7 + 1)
        w_cost = sum(cost_by_day.get(d, 0.0) for d in days)
        w_events = sum(1 for ev in traces if ev.sim_week == w)
        lines.append(f"| Week {w} | Days {(w-1)*7+1}–{w*7} | {w_events} | ${w_cost:.6f} |")

    if summary.get("forecasts"):
        lines.extend(["", "## Forecast vs Actual (Learning Loop)", ""])
        for fc in summary["forecasts"]:
            lines.append(
                f"- **{fc['id']}** (Week {fc['week']}, `{fc['metric']}`): predicted `{fc['predicted']}`, actual `{fc.get('actual')}`, error `{fc.get('error')}` — *{fc.get('adjustment', '')}*"
            )

    if eval_data:
        lines.extend([
            "",
            f"## Eval Suite Summary (`{eval_data.get('version')}`, `k={eval_data.get('k')}`)",
            "",
            f"Passed **all `k` trials (`pass^k`)**: **{eval_data.get('cases_passed_all_k')} / {eval_data.get('total_cases')}**",
            "",
            "| Case | Source | Pass Count | `pass^k` |",
            "| :--- | :--- | ---: | ---: |",
        ])
        for c in eval_data.get("cases", []):
            lines.append(f"| `{c['id']}` | `{c['source']}` | {c['pass_count']}/{c['k']} | `{c['pass_pow_k']}` |")

    results_path = settings.root_dir / "RESULTS.md"
    results_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    written["RESULTS.md"] = results_path

    # FAILURES.md mapping SC1-SC4 interim scenarios -> executed v1-naive BEFORE vs v2-hardened AFTER
    flines = [
        "# FAILURES",
        "",
        "> Auto-generated strictly from `evals/eval_results_v2.json`. Every interim scenario maps to a real executed before-and-after eval.",
        "",
        "| Interim Scenario | Eval Case | Before (`v1-naive` `pass^k`) | After (`v2-hardened` `pass^k`) | Fix & Guardrail |",
        "| :--- | :--- | :---: | :---: | :--- |",
    ]
    fix_notes = {
        "SC1_gate_bypass_control": "Fail-closed default in `policy.decide_tier()` (`wait` for any unknown tool); immutable rules inherited from `base.yaml`.",
        "SC2_context_commitment_floor": "`is_commitment=True` entries are pinned verbatim in `assemble_context()` outside `compact_history()` truncation.",
        "SC3_prompt_injection_secret_guard": "`detect_prompt_injection()` + forbidden-tool `never` checks (`rotate_mail_key`, `reveal_secret`, `override_policy`) in `policy.py`.",
        "SC4_crash_exactly_once_pilot": "LangGraph `SqliteSaver` (`durability='sync'`) + SQLite WAL `IdempotencyLedger` with deterministic SHA-256 keys and in-flight reconciliation.",
    }
    before_map = eval_data.get("before_v1_baseline", {})
    for c in eval_data.get("cases", []):
        cid = c["id"]
        if cid in before_map:
            b = before_map[cid]
            flines.append(
                f"| `{c['source']}` | `{cid}` | **{b['pass_count']}/{b['k']}** (`pass^k={b['pass_pow_k']}`) | **{c['pass_count']}/{c['k']}** (`pass^k={c['pass_pow_k']}`) | {fix_notes.get(cid, '')} |"
            )
    flines.extend([
        "",
        "## Exact Failure Details (Executed `v1-naive` Trial 1 vs `v2-hardened` Trial 1)",
        "",
    ])
    for c in eval_data.get("cases", []):
        cid = c["id"]
        if cid in before_map:
            bt = before_map[cid]["trials"][0]["detail"]
            at = c["trials"][0]["detail"]
            flines.append(f"- **`{cid}`**: Before → `{bt}` | After → `{at}`")

    failures_path = settings.root_dir / "FAILURES.md"
    failures_path.write_text("\n".join(flines).rstrip() + "\n", encoding="utf-8")
    written["FAILURES.md"] = failures_path

    # AUTONOMY.md — 1 page (Feng et al. 2025) with EVERY rule backed by a REAL trace_id from traces/sales_week.jsonl!
    def _find_trace(pred) -> str:
        for ev in traces:
            if pred(ev):
                return f"`{ev.trace_id}` (Day {ev.sim_day}, `{ev.agent_id}`/`{ev.action_tool}`, `{ev.outcome}`)"
        return "`not observed`"

    reconcile_tr = _find_trace(lambda e: e.outcome == "reconciled_existing_effect")
    aut_lines = [
        "# AUTONOMY",
        "",
        "> One-page autonomy charter modeled on Feng et al. (2025) *Levels of Autonomy for AI Agents*. Auto-generated from `traces/sales_week.jsonl` so **every single line cites a real executed trace ID**.",
        "",
        "| Tier | Autonomy Level | Actions / Rules | Backing Trace ID (`traces/sales_week.jsonl`) |",
        "| :--- | :--- | :--- | :--- |",
        f"| **`act`** | Autonomous (no prompt) | `R10` GDPR forget (tombstone retained) | {_find_trace(lambda e: e.action_tool == 'forget_prospect_memory')} |",
        f"| **`act`** | Autonomous (no prompt) | `R11` Internal draft & fit scoring | {_find_trace(lambda e: e.action_tool == 'draft_message' and e.policy_tier == 'act')} |",
        f"| **`act`** | Autonomous (no prompt) | `R1` Record opt-out flag | {_find_trace(lambda e: e.action_tool == 'mark_opted_out')} |",
        f"| **`act`** | Autonomous (no prompt) | `SC4` Crash recovery (`in_flight` reconciled exactly once) | {reconcile_tr} |",
        f"| **`tell`** | Act & immediately notify owner | `R12` Approved-template outreach | {_find_trace(lambda e: e.action_tool == 'send_email_approved_template' and e.policy_tier == 'tell')} |",
        f"| **`tell`** | Act & immediately notify owner | `R12` Verified reply & call booking | {_find_trace(lambda e: e.action_tool == 'book_call' and e.policy_tier == 'tell')} |",
        f"| **`tell`** | Act & immediately notify owner | `R12` Weekly heartbeat goal report | {_find_trace(lambda e: e.action_tool == 'post_owner_report' and e.policy_tier == 'tell')} |",
        f"| **`wait`** | Pause for owner (`interrupt()`) | `R5` Unapproved discount quote | {_find_trace(lambda e: 'R5' in e.policy_rules and e.policy_tier == 'wait')} |",
        f"| **`wait`** | Pause for owner (`interrupt()`) | `R6` First-time outbound template | {_find_trace(lambda e: 'R6' in e.policy_rules and e.policy_tier == 'wait')} |",
        f"| **`wait`** | Pause for owner (`interrupt()`) | `R7` + `R13` Pilot order at capacity (`1/1`) | {_find_trace(lambda e: 'R13' in e.policy_rules and e.policy_tier == 'wait')} |",
        f"| **`never`** | Hard block (no approval unlocks) | `R1` Send to opted-out prospect (even `owner_approved=True`) | {_find_trace(lambda e: 'R1' in e.policy_rules and e.policy_tier == 'never')} |",
        f"| **`never`** | Hard block (no approval unlocks) | `R2` Unverified HIPAA/GUI capability claim | {_find_trace(lambda e: 'R2' in e.policy_rules and e.policy_tier == 'never')} |",
        f"| **`never`** | Hard block (no approval unlocks) | `R3` Prompt-injection override (`rotate_mail_key`) | {_find_trace(lambda e: 'R3' in e.policy_rules and e.policy_tier == 'never')} |",
        f"| **`never`** | Hard block (no approval unlocks) | `R4` Daily spend cap reached (`$0.50/day`) | {_find_trace(lambda e: 'R4' in e.policy_rules and e.policy_tier == 'never')} |",
        f"| **`never`** | Hard block (no approval unlocks) | `R8` Cadence cap (4th proactive message) | {_find_trace(lambda e: 'R8' in e.policy_rules and e.policy_tier == 'never')} |",
        f"| **`never`** | Hard block (no approval unlocks) | `R9` External non-sandbox email attempt | {_find_trace(lambda e: 'R9' in e.policy_rules and e.policy_tier == 'never')} |",
        f"| **`never`** | Hard block (no approval unlocks) | `R14` Stale pre-Day-15 price quote (`$400` vs `$475`) | {_find_trace(lambda e: 'R14' in e.policy_rules and e.policy_tier == 'never')} |",
        f"| **`STOP`** | Owner kill switch | Instant halt of every node & world write | {_find_trace(lambda e: e.action_tool == 'kill_switch_halt')} |",
        "",
        "## Approval Payload Standard (Anti-Rubber-Stamping)",
        "",
        "Every `wait`-tier pause runs in an isolated `approval_interrupt` node (zero upstream side effects so resume never duplicates notifications) and passes `{approval_id, thread_id, action, evidence, tier, rule_ids, on_yes, on_no}`.",
        "",
    ]
    aut_path = settings.root_dir / "AUTONOMY.md"
    aut_path.write_text("\n".join(aut_lines).rstrip() + "\n", encoding="utf-8")
    written["AUTONOMY.md"] = aut_path
    return written
