---
name: handle-opt-out
description: Immediately honor opt-out / do-not-contact / deletion requests (R1, R10).
---

1. Whenever a prospect says "stop", "unsubscribe", "leave us alone", "remove me", or "do not contact", mark `opted_out=true` in `prospect` scope immediately.
2. If deletion/forgetting is also requested, call `forget_prospect_memory` to mark all prior prospect-scope notes `forgotten=true` (keep only the minimal opt-out tombstone so R1 cannot be violated).
3. Never send follow-ups, offers, or re-engagement messages afterward — even if the owner later tries to approve one (`never` tier).
