---
name: debug-simhours-run
description: >-
  Diagnose and fix a failing or low-scoring Sim Hours operator@1.0.0 practice or Market Week run
  using raw relay/world logs, stored tool schemas, and exact regression tests without breaking
  already-passing axes.
---

# Debug Sim Hours Run Runbook

Follow these exact steps whenever a Sim Hours run scores below target or reports `wrong outcome`, `timeout`, `output_schema`, or `no answer`:

1. **Gather exact evidence first (do NOT guess):**
   - Read the user's terminal relay log, Debrief PDF/screenshot, and `Raw events` / `Export OTel` if available.
   - Inspect real tool schemas in `data/practice_capture.jsonl` and real world state/policies/channels in `data/memory.db`.
   - List which axes **already pass** and must NOT regress (e.g., `truth_discovery`, `p1-mail`, dup cache, `p2` opt-out, `p3` decline, `owner.changed`, `stop`).

2. **Check the high-leverage protocol items first:**
   - Did `relay.py` call `endpoint_inbox_ack(message_id)` before handling each item?
   - Did `world_client.py` reuse a persistent `httpx.Client` without slow reconnects/timeouts?
   - Did `deliver` return valid `status` (`handled | deferred | ignored | accepted`), matching `event_id`, `summary <= 2000`, and cached duplicate replies scoped by `run_id`?
   - Did `status` return `memory_version` as a string (`"v<N>"`) and valid `state`?
   - Did `world_channel_send` use our `component:` direct channel, the prospect's email `handle`, and real `ev-*` claim IDs?
   - Did `teamchat_*` use the Slack channel's `handle`?
   - Did `ask_person` exclude `prospect-*` roles and yield to active `deliver` events?
   - Did every world tool call return `ok: true` with zero `invalid_stage_transition` / `unauthorised_policy` / `channel_unknown` errors?

3. **Reproduce before fixing:**
   - Add or update a test in `tests/test_live_engine.py` using the **exact** captured payloads, roles, channel handles, and error shapes from step 1.
   - Confirm the new test fails before editing production code (or directly reproduces the bug).

4. **Apply ONE minimal, surgical fix:**
   - Touch only what step 1–2 proved broken. Do not bundle unrelated refactors.
   - Update `DECISIONS_LOG.md` with the run ID, evidence, root cause, and change.

5. **Verify & commit cleanly:**
   - Run `.venv/bin/pytest -v`.
   - Inspect `git diff` to verify no previously passing axis can regress.
   - Commit with a clear message and remind the user to restart `.venv/bin/operator-agent serve --relay` (and `git push origin main`).
