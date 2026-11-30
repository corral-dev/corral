---
name: corral-a2a
description: Coordinate with peer coding-agent sessions using the Corral A2A plugin (corral send, corral a2a status/ledger/pause/resume). Use when messaging another active agent session or checking A2A capacity and kill-switch state.
---

# Corral A2A (`corral send` & `corral a2a`)

Use this skill when coordinating with peer coding-agent sessions managed by Corral.

## Discover Peers First

Always check active peers before sending messages or editing shared files:

```bash
corral peers --active --format tsv
```

Only send to peers with `reachable=true` (Corral-hosted or resumable sessions).

## Send a Message to a Peer

```bash
# Fire-and-forget notification or request
corral send <runtime:id> "Please avoid editing src/api.py while I finish the refactor."

# Request an automatic report-back when the peer finishes its turn
corral send <runtime:id> "Can you confirm whether migration 014 passed?" --ask
```

- Default busy policy is `--on-busy reject`; pass `--on-busy queue` explicitly if you want to wait up to 120s.
- Use `--prompt-file -` to pipe multiline messages safely.
- When replying to an incoming peer message, pass `--reply-to <parent_run_id>` if continuing the chain.

## Inspect & Control A2A Guardrails

```bash
corral a2a status --compact      # Kill-switch, live occupancy, and active reply chains
corral a2a ledger --hours 24     # Recent peer traffic & token usage summary
corral a2a pause                 # Emergency stop for new peer sends and deferred deliveries
corral a2a resume                # Resume A2A delivery and recover queued runs
```
