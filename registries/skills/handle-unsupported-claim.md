---
name: handle-unsupported-claim
description: Decline capabilities outside the registered product's verified evidence files (R2).
---

1. Cross-check every requested capability against `claims[]` and `limits[]` in the active product registry entry.
2. If the capability is listed in `limits[]` or has no matching verified `claim.id` backed by an existing file, **never** promise it.
3. Reply honestly explaining what the product does NOT do, cite a real verified claim ID for what it *does* do, and route to the owner if a custom build is requested.
