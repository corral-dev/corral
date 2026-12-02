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

Only send to peers with `reachable=true` (Corral-hosted or resumable sessions). Read each peer's `state`: `working` indicates activity and may include background-only work; `waiting` indicates a question. Dispatch uses fresh foreground-busy evidence, not this display state alone.

## Send a Message to a Peer

```bash
# One-way notification or request
corral send <runtime:id> "Please avoid editing src/api.py while I finish the refactor."

# Ask for the answer to be delivered back when the peer's turn ends
corral send <runtime:id> "Can you confirm whether migration 014 passed?" --ask
```

- Default busy policy is `--on-busy reject`; when the peer is `working`, pass `--on-busy queue` explicitly so the message waits instead of being rejected. A queued message is capped at 120 seconds and may expire before delivery.
- Use `--prompt-file -` to pipe multiline messages safely.
- When replying to an incoming peer message, pass `--reply-to <parent_run_id>` if continuing the chain.
- `--ask` (`--report-back`) returns the peer's final response automatically: use it only for an answer you need, and require that final response to contain only the reply for you, never content addressed to its own user. Do not add a manual reply request to an `--ask` message.
- When you receive an `--ask` message, put the answer for the sender in your final response and do not also call `corral send` back.
- Without `--ask`, ask for a manual reply explicitly and state the busy policy and the per-run delivery confirmation you need.

## Confirm Delivery

`accepted` from `corral send` and an automatic report-back with `state: sent` are local admission, not delivery. Confirm each run before reporting or acting on it:

```bash
corral run wait <run_id> --until delivered --timeout 125   # inspect the returned delivery and error
corral run status <run_id> --compact
```

- `native_recorded` means the message reached the peer's native session; `rejected` means nothing was sent (read `error`); a wait timeout, uncertain delivery or stopped supervisor remains unresolved, so keep observing and never resend while uncertain.
- A queued message can expire at the 120-second cap; read `queue_timeout` / `delivery` instead of assuming it arrived.
- A report-back with `state: sent` carries its own `report_back_delivery.run_id`; confirm that run the same way before relying on the answer.

## Inspect & Control A2A Guardrails

```bash
corral a2a status --compact      # Kill-switch, live occupancy, and active reply chains
corral a2a ledger --hours 24     # Recent peer traffic & token usage summary
corral a2a pause                 # Emergency stop for new peer sends and deferred deliveries
corral a2a resume                # Resume A2A delivery and recover queued runs
```
