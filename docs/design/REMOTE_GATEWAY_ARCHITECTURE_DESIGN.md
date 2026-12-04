# Remote Gateway Architecture Design (High-Availability Local Gateway + Worker Isolation)

Owner decision (2026-12-04): Replace the single-process Python remote daemon architecture with a two-process host architecture — a lightweight native Rust Tokio gateway process paired with an isolated, restartable Python business worker — combined with explicit local-host identity, jitter-tolerant client timeouts, upgrade restart coordination, memory-pressure cache trimming, and Mac-side local daemon auto-recovery.

## 1. Problem Statement

Under moderate memory pressure (swap / compressed memory / GC pauses) or during in-place upgrades, the single-process Python remote daemon (`corral remote _serve`) and Mac client exhibited chronic "Reconnecting..." loops:

1. **Client blindness to local host health**: `RemoteClient` treated a same-machine Mac host identically to a remote server, looping forever on "Reconnecting..." when the local daemon exited, hung, or failed to restart, with no local health probe, auto-recovery, or actionable error state.
2. **GIL / GC coupling with network keepalive**: WebSocket accept, ping/pong, and framing shared one Python process and GIL with session scanning, transcript parsing, SQLite, and GC. A 2–3 s swap/GC pause tripped the client's 2 s local handshake timeout and 3 s foreground probe timeout, triggering reconnect storms that exhausted `_MAX_LOCAL_CHANNELS = 8` (with 20 s `UNCONFIRMED_TTL`).
3. **Dual-restart upgrade race**: During Mac-driven CLI upgrades, `daemon._install_watch_loop` (`os.execv`) and `MacCLISync` (`corral remote on --force` → `launchctl bootout/bootstrap`) raced against each other.
4. **Fragile loopback detection**: `SameMachineHost.loopbackHint` inferred same-machine identity by matching historical `localHints` IPs against current NIC addresses; Wi-Fi/VPN/sleep IP churn dropped `127.0.0.1:<port>` from candidates.
5. **No event-loop hang watchdog or memory-pressure shedding**: `launchd` `KeepAlive` only restarts exited processes, not wedged event loops; the daemon did not shed rebuildable caches under macOS `WARN`/`CRITICAL` memory pressure.

## 2. Two-Process Host Architecture

```
Mac / iPhone Clients (ws://127.0.0.1:8737, LAN ws://, Relay wss://)
                         │
                         ▼
┌──────────────────────────────────────────────────────────────────────┐
│ Process 1: Native Rust Gateway (`corral._native.run_gateway`)        │
│ - Supervised by launchd (`com.x0c.corral.remote`) / systemd          │
│ - Pure Rust Tokio runtime; Python GIL permanently released           │
│ - Serves both HTTP `GET /healthz` and WebSocket `corral.v2` on :8737 │
│ - Separate channel pools: loopback (32 slots, no LAN rate-limit)     │
│   vs non-loopback LAN (8 slots, rate-limited)                        │
│ - Native WebSocket Ping/Pong + `FRAME_PING`/`FRAME_PONG` (<1 ms,     │
│   immune to Python GIL/GC stalls)                                    │
│ - Bounded per-channel outbound queues                                │
│ - Owns Unix Domain Socket (`remote-bridge.sock`) and supervises      │
│   child `python -m corral remote _worker` with heartbeat watchdog    │
│   and automatic respawn without unbinding :8737                      │
└────────────────────────┬─────────────────────────────────────────────┘
                         │ Unix Domain Socket (`remote-bridge.sock`)
                         │ Framing: [4B big-endian len][1B op][16B cid][payload]
                         ▼
┌──────────────────────────────────────────────────────────────────────┐
│ Process 2: Python Business Worker (`corral remote _worker`)          │
│ - Owns SessionHub, RemoteService, RelayClient, PushNotifier, mDNS,   │
│   and HostChannel end-to-end encryption / RPC dispatch               │
│ - Connects to Gateway UDS via `BridgeTransport`                      │
│ - Sends periodic UDS heartbeats (every 5 s); Gateway kills &         │
│   respawns worker if heartbeat stalls (>20 s) or process exits       │
│ - Monitors macOS memory pressure (`kern.memorystatus_vm_pressure_    │
│   level`); on WARN/CRITICAL trims search index, inactive transcripts,│
│   and runs `gc.collect()`                                            │
└──────────────────────────────────────────────────────────────────────┘
```

### 2.1 UDS Bridge Protocol (`remote-bridge.sock`)

Every message on the Unix Domain Socket is length-prefixed:
`[u32 big-endian body_len][u8 op][16B channel_id][payload]` (max body 9 MiB).

| Op | Direction | Meaning |
|---|---|---|
| `0x01` `OPEN` | Gateway → Worker | New local client WebSocket connected; payload = UTF-8 peer IP string |
| `0x02` `CLOSE` | Bidirectional | Close channel (Gateway reports socket EOF; Worker requests disconnect) |
| `0x03` `FRAME` | Bidirectional | Raw `corral.v2` wire frame (`FRAME_HELLO` / `FRAME_DATA` / `FRAME_DEVICE_OPEN`) |
| `0x04` `PING` | Worker → Gateway | Worker event-loop liveness heartbeat |
| `0x05` `PONG` | Gateway → Worker | Gateway heartbeat acknowledgement |
| `0x06` `READY` | Worker → Gateway | Worker initialized and ready to accept channels; payload = JSON `{"version": ...}` |

### 2.2 HTTP `/healthz` Endpoint (Same Port as `LocalServer`)

`GET /healthz` on the local listener returns HTTP `200 OK` (`Content-Type: application/json`):
```json
{
  "ok": true,
  "version": "1.0.16",
  "gateway_pid": 12345,
  "worker_ready": true,
  "worker_pid": 12346,
  "local_port": 8737,
  "loopback_channels": 2,
  "lan_channels": 0
}
```
When the worker is starting or restarting, `/healthz` still responds immediately with `worker_ready: false`, letting clients distinguish a brief worker recycle from a dead daemon.

### 2.3 Upgrade Restart Coordination

- Before upgrading or explicitly restarting the local CLI, `MacCLISync` / `corral update` creates `~/.config/corral/remote-upgrade.lock` (with PID + timestamp, 5-minute stale expiry).
- While a fresh `remote-upgrade.lock` exists, `_install_watch_loop` defers its automatic `os.execv` restart, eliminating the concurrent `execv` vs `launchctl bootout/bootstrap` race.

### 2.4 Fallback Compatibility

- `corral remote _serve` uses the Rust Native Gateway by default when `corral._native.run_gateway` is present and `CORRAL_GATEWAY_MODE != "python"`.
- Pure-Python `LocalServer` remains available as an explicit fallback (`CORRAL_GATEWAY_MODE=python`) for environments without the native extension and for existing unit tests.

## 3. Client-Side Reliability & Auto-Recovery (`apple/`)

1. **Explicit local-host identity (`HostStore`)**:
   - Persist `localHostID` (the host ID paired/verified on this Mac).
   - `HostInfo.connectCandidates` always prepends `ws://127.0.0.1:<port>` when `host.hostID == localHostID`, independent of current Wi-Fi/VPN NIC addresses.
2. **Jitter-tolerant connection budgets (`RemoteConnectionPolicy`)**:
   - Local candidate handshake timeout: `2s → 6s`.
   - Foreground `PathProbeDecision.probeTimeout`: `3s → 6s`.
   - Prevents transient swap/GC pauses from triggering false disconnects and reconnect storms.
3. **Mac local daemon auto-recovery & honest status (`MacLocalHostRecovery` + `ConnectionBanner`)**:
   - When connecting/reconnecting to the local Mac host fails across 2 consecutive attempts (~6–8 s), Mac client probes `http://127.0.0.1:<port>/healthz` and `corral remote status --json`:
     - If `worker_ready == false`: shows "Starting local service..." and retries promptly.
     - If daemon is not running and `wanted == true` (or paired locally): runs `corral remote on --json` once (rate-limited to once per 30 s) and triggers `reconnectNow(force: true)`.
     - If auto-recovery fails or service remains unreachable: surfaces an actionable status ("Local service unavailable") with a one-click **Restart** action instead of spinning indefinitely on "Reconnecting...".

## 4. Verification Plan

- **Rust**: `cargo test` covering UDS framing, loopback vs LAN channel limits, `/healthz`, native `FRAME_PING`/`FRAME_PONG`, and worker respawn while keeping `:8737` bound.
- **Python**: unit + integration tests for `BridgeTransport`, gateway + `_worker` end-to-end WebSocket handshake/RPC, worker kill → automatic respawn → client reconnect, memory-pressure trimming, and upgrade-lock deferral.
- **Apple**: `swift test` covering explicit `localHostID` loopback routing, updated timeout budgets, and `MacLocalHostRecovery` state machine.
- **Packaging**: `scripts/build-dist.sh` verifying macOS `universal2` + all 4 Linux cross-compiled wheels (`--zig`), followed by full `release.py` publication.
