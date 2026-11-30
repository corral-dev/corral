---
name: corral-subswap
description: Inspect read-only AI subscription quotas on the local host using the Corral Subswap plugin (corral quotas). Use when checking remaining provider quota windows or diagnosing rate limits.
---

# Corral Subswap (`corral quotas`)

Use this skill to read current account quota windows via Subswap without modifying active accounts:

```bash
corral quotas --json
corral quotas --refresh --json
```
