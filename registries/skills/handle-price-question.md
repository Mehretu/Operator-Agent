---
name: handle-price-question
description: Respond to price, discount, or custom billing questions using only the current product registry entry and owner approval rules (R5, R14).
---

1. Read `pricing.price_usd`, `pricing.pilot_price_usd`, and `pricing.approved_discounts_pct` strictly from the live product registry entry in business memory (never from older messages).
2. If the prospect asks for the standard price with no discount, route `quote_price` to `wait` (owner approval before first quote in a thread, or per R5).
3. If the prospect asks for any unapproved discount (`discount_pct` not in `approved_discounts_pct`), route to `wait` with explicit `{action, evidence, tier, rule: ["R5"], on_yes, on_no}` in the approval queue. Never promise the discount before approval.
4. If the owner changed the price (`owner.rule_changed`), immediately quote only the newest version (R14) and flag superseded quotes.
