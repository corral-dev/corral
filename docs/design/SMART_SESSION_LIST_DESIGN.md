# Corral Smart Session List Plugin Design

Status: **Proposed Backend Architecture (2026-12-04); frontend presentation deferred.**

This document specifies the backend architecture, pluginization boundaries, dynamic domain grouping algorithm ("Dynamic Domain Area"), LLM invocation pipeline, and remote RPC contract for Corral's **Smart Session List** (`smartlist`) official plugin.

Related authorities:
- [Plugin architecture & core decoupling](PLUGIN_ARCHITECTURE_DESIGN.md)
- [Shared session titles](SESSION_TITLE_DESIGN.md)
- [Session scanning knowledge base](../SESSION_SCANNING_KNOWLEDGE_BASE.md)
- [Remote protocol](../REMOTE_KNOWLEDGE_BASE.md)

---

## 1. Problem Statement, Ownership & Plugin Boundary

Developers frequently work across several parallel domains simultaneously, opening multiple sessions per domain across runtimes and repositories. A chronological session list or raw directory grouping fails in two ways:
1. Related sessions spanning multiple repositories (for example `Corral/cli`, `Corral/apple`, and `SessKit`) scatter across the list.
2. Stale sessions from days ago and dormant workstreams clutter the active workspace, while an intense sprint in one domain dumps 10+ sessions into a single undifferentiated bucket.

### 1.1 Ownership & Strict Acyclic Dependencies

Smart Session List is an **official external executable plugin** (`name: "smartlist"`, source under `cli/plugins/smartlist/`, package `corral-plugin-smartlist`) following the `gh`-style plugin model in [PLUGIN_ARCHITECTURE_DESIGN.md](PLUGIN_ARCHITECTURE_DESIGN.md):

| Layer | Responsibility |
|---|---|
| **SessKit** | Native history parsing, real activity timestamps (`effective_session_time` → `mtime`), normalized excerpts, `cwd`/`project`, and runtime continuation metadata (`superseded_by`). |
| **Corral Core** | Session discovery (`scan_index`), liveness (`liveness.annotate`), `AttentionStore`, `TitleState` resolved titles, `infer_session_origin()`, plugin visibility (`is_hidden_session`), plugin lifecycle (`corral plugin`), and on-demand remote RPC bridge (`PluginRpcManager`). |
| **`smartlist` Plugin** | Recent-session filtering, dynamic domain taxonomy induction, adaptive split/collapse state machine, LLM classification pipeline, durable state (`groups.json`), CLI commands, and `smartlist.*` stdio JSON-RPC server. |
| **Clients (TUI / Mac / iOS)** | Read-only consumers of `smartlist.*` projection snapshots (gated on `hello.capabilities.plugins.smartlist`; UI design deferred to a follow-up phase). |

**Zero reverse imports:** Corral Core never imports `corral_smartlist`, and the plugin's isolated `.venv` never installs `corral`, `textual`, or the Rust `_native` wheel. Disabling or removing `smartlist` leaves Core cold-start latency, memory footprint, and `list_snapshot` payloads completely unchanged.

---

## 2. Plugin Packaging, Manifest & Core Contracts

### 2.1 Storage Layout

```text
~/.config/corral/
├── plugins/smartlist/
│   ├── plugin.json                # Authoritative manifest (schema_version: 1)
│   ├── describe.json              # Pre-generated CLI contract for `corral describe`
│   ├── bin/corral-smartlist       # Executable entrypoint (+x)
│   ├── .venv/                     # Minimal isolated Python venv (stdlib + optional helpers)
│   └── skills/corral-smartlist/
│       └── SKILL.md               # Delegated plugin skill (synced via corral plugin enable/disable)
└── smartlist/                     # Durable plugin state (mode 0700; preserved across upgrades)
    ├── groups.json                # Atomic taxonomy + assignment state (mode 0600)
    ├── groups.lock                # Single-writer / single-worker advisory lock
    └── audit.jsonl                # Bounded privacy-safe decision ring buffer
```

Test isolation honors `CORRAL_SMARTLIST_STATE_DIR` (defaulting to `$CORRAL_CONFIG_DIR/smartlist`) and `CORRAL_CACHE_DIR` so automated tests never touch a user's live state.

### 2.2 Manifest (`plugin.json`)

```json
{
  "schema_version": 1,
  "name": "smartlist",
  "version": "0.1.0",
  "description": "LLM-powered active work-domain grouping and recent smart session list.",
  "core_api": ">=1.1,<2.0",
  "runtime": "python-venv",
  "commands": ["smartlist", "sl"],
  "entrypoint": "bin/corral-smartlist",
  "rpc_args": ["--rpc-stdio"],
  "describe_file": "describe.json",
  "skills_dir": "skills",
  "session_hide_prefixes": ["[corral-smartlist:"],
  "remote_namespaces": ["smartlist."]
}
```

### 2.3 Zero-Coupling Data Ingestion from Core

Instead of duplicating Core's scanner, liveness annotator, or `AttentionStore` inside the plugin (which causes detached-worker blindness), `smartlist` reads live session metadata through Core's existing stable CLI contract using the injected `CORRAL_BIN` environment variable:

1. **Fast-path change probe (stat-only, < 1 ms):** Before invoking `$CORRAL_BIN`, the plugin checks `(st_mtime_ns, st_size, st_ino)` on `$CORRAL_CACHE_DIR/titles.json` and the shared scan index, plus wall-clock TTL boundaries.
2. **Authoritative snapshot pull:** When changes or a refresh trigger occur, the plugin runs `$CORRAL_BIN list --json --limit 200` (fixed depth `>= 200` to avoid TUI `limit=50` vs Remote `limit=200` oscillation). This single call inherits:
   - Core's active 6-runtime allowlist and `scan_index` cache;
   - `liveness.annotate()` (`live`, `keepalive_name`);
   - `AttentionStore` (`attention_kind`);
   - `TitleState` resolved titles (`title`, `title_state`);
   - `is_hidden_session` and `is_shell_session` filtering;
   - `infer_session_origin()` attribution (`initiated_by`, `evidence`).
3. **Self-pollution protection:** Declaring `"session_hide_prefixes": ["[corral-smartlist:"]` in `plugin.json` automatically registers the prompt marker in Core's `index.json` / `state_contracts.py` with zero Core code changes. Local CLI fallback jobs also run inside a private `.sesskit-ignore` workspace.

### 2.4 On-Demand Remote RPC Bridge & Lifecycle

`smartlist` reuses `PluginRpcManager` (`cli/src/corral/remote/plugin_rpc.py`) with zero permanent background daemon:

- **Capability advertisement:** `corral remote` automatically advertises `hello.capabilities.plugins.smartlist` (`namespaces: ["smartlist."]`) and emits `capabilities.changed` on `plugin.set_enabled` / `install` / `remove`.
- **Lazy execution & memory budget:** `corral-smartlist --rpc-stdio` spawns on the first `smartlist.*` RPC from a paired client, runs a lightweight internal poll timer (every 15–30 s) while at least one `smartlist.watch` subscriber is active, and exits automatically after 120 s of idle time.
- **RPC methods:**
  - Readonly (allowed for read-only paired devices): `smartlist.snapshot`, `smartlist.watch`, `smartlist.unwatch`, `smartlist.status`.
  - Mutating (requires full access): `smartlist.refresh` (trigger immediate incremental/consolidation pass), and reserved v2 user-override actions (`smartlist.pin`, `smartlist.rename`, `smartlist.move`).
- **Avoiding Core's 80-row phone window truncation:** Because `SessionHub.list_snapshot()` truncates to `_PHONE_LIST_LIMIT = 80`, `smartlist.snapshot` embeds compact member summaries (`key`, `title`, `runtime`, `mtime`, `live`, `attention_kind`, `project`) for every active smart-group member. Clients can render complete groups even for sessions outside the 80-row window and reconcile provisional/canonical keys via `list_snapshot.aliases` and `retained_keys`.

### 2.5 CLI Surface (`agent-friendly-cli`)

- `corral smartlist list [--json | --format tsv]` — Render current active domains and recent sessions (applies real-time local TTL projection; never blocks on LLM).
- `corral smartlist refresh [--consolidate] [--force] [--json]` — Trigger incremental assignment (or explicit consolidation) under the single-worker lock.
- `corral smartlist status [--json]` — Report revision, active/dormant group counts, unassigned buffer size, last LLM status/cooldown, and recent audit entries.
- `corral smartlist reset [--yes] [--json]` — Clear derived taxonomy state (preserving locked user overrides unless `--purge-locks`).

---

## 3. Core Backend Use Cases

| Use Case | Trigger | Behavior | LLM Call |
|---|---|---|---|
| **UC1 Cold-Start Bootstrap** | Empty `groups.json` or schema bump with `> 12` active sessions | Two-phase bootstrap: chunked coarse domain seeding → cross-chunk merge → post-bootstrap localized split evaluation. | Yes (bounded batches) |
| **UC2 Fast-Track Incremental Assignment** | New/eligible sessions detected (on watch poll or `refresh`) | Classify 3–5 pending sessions strictly into `{assign_active, unassigned}` against active groups only. | Yes (lightweight) |
| **UC3 Unassigned Buffer Flush** | `unassigned >= 2` or buffer age `>= 5–10 min` | Match buffered sessions against 14-day dormant groups (`reactivate`) first, then propose new domains (`create`) only for coherent workstreams. | Yes (lightweight) |
| **UC4 Real-Time Recency Decay** | Every `snapshot` / `list` read | Local projection removes sessions older than `session_ttl` (72 h) and hides domains with 0 active members (`dormant`), keeping 14 d memory for reactivation. | No (local) |
| **UC5 Dynamic Domain Area (Split / Collapse)** | Group hits `>= 9` active human sessions, or sibling sub-groups shrink to `<= 4` | Localized split of the overflowing group into 2–4 sub-groups (or `keep_unified`), or atomic collapse back to parent domain with tombstone redirects. | Split: Yes; Collapse: Local or Slow Track |
| **UC6 Periodic Consolidation** | Every 6–12 h or fragmentation threshold | Merge semantically overlapping root groups, refine descriptions under high name inertia, GC expired (> 14 d) dormant groups. | Yes (low-frequency) |
| **UC7 Title Upgrade & Resurrected Session** | `TitleState` upgrades fallback → stable title, or a > 72 h session becomes active again | Allow one automatic re-classification on fallback→stable title upgrade; resolve resurrected session `group_id` via `group_redirects` (re-classifying into active children if parent split). | Conditional |
| **UC8 Offline / Channel Failure** | Gateway unreachable, quota exhausted, or local CLI failure | Keep last valid `groups.json` snapshot, continue local 72 h TTL trimming, place new sessions into a local fallback bucket (`Recent / Uncategorized`), record structured failure + cooldown. | No |

---

## 4. Candidate Filtering, Recency & Activity Rules

### 4.1 Candidate Eligibility (Layer 1)

From the `$CORRAL_BIN list --json --limit 200` snapshot, exclude:
1. **System & automation noise:** Drop `origin.initiated_by == "system"` and non-handoff automation evidenced by `codex.thread_source=subagent`, `sesskit.relation=subagent`, `corral.agent_header`, or `corral.run_marker`. **Keep** human-initiated Corral handoffs (`corral.handoff_wrapper*`).
2. **Superseded continuations & provisional cards:** Drop Claude sessions with `superseded_by` set (prevents double-counting across continuation chains) and `provisional == true` hosted cards (never persisted into `groups.json`).
3. **Empty / low-intent sessions:** Exclude shell sessions and sessions whose title/excerpt indicates no actionable intent (`insufficient`, bare commands, empty sessions).

### 4.2 Recency Timestamp & TTL Windows

- **Effective activity timestamp:** `effective_active_at = max(float(mtime or 0), float(file_mtime or 0) if live else 0)` (requiring `mtime > 0`), handling hot sessions updated via `_freshen_from_disk`.
- **Session recency window (`session_ttl`):** Default **72 hours (3 days)**, configurable. Computed dynamically at read/projection time so expired sessions disappear immediately on wall-clock drift without waiting for a worker rewrite.
- **Domain recency:** `group.last_active_at = max(effective_active_at of active members)`. When active member count drops to `0`, the group projects as `dormant` (hidden from the active list) while retaining metadata for **`dormant_memory_ttl = 14 days`** so returning work can reactivate the same group ID and name.
- **Stale `live` / `attention_kind` isolation:** A forgotten tmux session (`live`) or unresolved `attention_kind` older than 72 h is surfaced in a separate `pinned_active` projection section rather than kept inside the LLM active taxonomy. This ensures stale live panes stay visible without keeping dead domains alive or inflating split counts.
- **Canonical ordering:** Active domains sort by `last_active_at` descending; sessions within each domain sort by `effective_active_at` descending.

---

## 5. Dynamic Domain Area ("动态领域面积") State Machine

A domain group is useful when a user can scan it at a glance (**target density: 2–7 active sessions**). Grouping granularity therefore expands and contracts with work density under **deterministic Python state-machine guards** (never left purely to LLM judgment).

### 5.1 Structural Invariants

1. **Flat output + lineage metadata:** Projected output is always a single-level list of active groups. Sub-groups carry `parent_domain_id` and `parent_domain_name` (named `<Parent> · <Subtopic>`, e.g. `Corral · Remote Push`).
2. **Hard depth cap = 2:** Only root domains (`parent_domain_id == null`) may split. Sub-groups never split further; a busy sub-group simply orders members by recency.
3. **Parent/child mutual exclusion:** A root domain `P` and its child sub-groups `P · *` are never active simultaneously.
4. **Tombstone & redirect table (`group_redirects: old_id -> current_id`):**
   - When `P` splits into children `{C1..Ck}`, `P` transitions to `status = "split"` (not `dormant`), recording `split_children: [C1..Ck]`.
   - When sibling children collapse back into `P`, every child is marked `status = "collapsed"` with `group_redirects[Ci] = P` and **removed from the dormant reactivation pool** so a later flush can never reactivate a dead child alongside active `P`.
   - Any resurrected > 72 h session resolves its stored `group_id` transitively through `group_redirects`; if it resolves to a `split` parent `P`, the session is queued for localized assignment strictly among `P`'s active children.

### 5.2 Hysteresis & Cooldown Gates (Anti-Oscillation)

| Transition | Deterministic Python Gate | LLM / State Action |
|---|---|---|
| **Localized Split (`P` → `C1..Ck`)** | `active_human_sessions(P) >= 9` **AND** persisted for `>= 2` consecutive checks (or `>= 30 min`) **AND** `now - P.last_collapse_at >= 24h` **AND** (`now >= P.split_cooldown_until` OR `count >= P.split_checked_count + 4`) | Send **only `P`'s active sessions** to LLM. Return 2–4 sub-groups (`>= 2` sessions each; optional residual `P · Other` if `>= 2` miscellaneous items) OR `keep_unified`. On `keep_unified`, set `split_checked_count = count` and `split_cooldown_until = now + 24h`. |
| **Collapse-Back (`{C1..Ck}` → `P`)** | Total active human sessions across **all** children of `P` `<= 4` **AND** `now - P.last_split_at >= 24h` | Atomically reactivate `P`, reassign remaining active sessions to `P`, write `group_redirects[Ci] = P`, retire children from dormant pool, record `P.last_collapse_at = now`. No LLM call required. |

---

## 6. LLM Invocation Pipeline & Reliability Design

### 6.1 Shared Channel Configuration (Same Channel as Title Generation)

`smartlist` reads the same user gateway configuration as `titlegen.py` without importing Core:
- Config file: `$CORRAL_CONFIG_DIR/llm-gateway.json` (`base_url`, `api_key`, optional `smartlist_model` falling back to `model` or live `/v1/models` preferring `budget-chat`).
- Environment overrides: `CORRAL_LLM_GATEWAY_URL`, `CORRAL_LLM_GATEWAY_KEY`, `CORRAL_SMARTLIST_MODEL`, `CORRAL_TITLE_MODEL`, `CORRAL_LLM_GATEWAY_CONFIG`.
- **Gateway parameters:** `temperature = 0`, `max_tokens = 4096` (higher than titlegen's 2048 so routed reasoning models do not exhaust output budget on structured JSON), explicit inspection of `finish_reason` and HTTP status.
- **Local CLI fallback:** When gateway URL/key is absent, reuses the same isolated one-shot ephemeral CLI subprocess pattern (private `.sesskit-ignore` workspace, `[corral-smartlist:` prompt marker, process-group kill on timeout, serial execution). Local CLI fallback ignores `max_tokens` and `smartlist_model`.

### 6.2 Three-Tier Task Decomposition

To stay reliable on `budget-chat` / routed reasoning models and serial local CLIs, taxonomy work is split into three small, bounded prompts:

1. **Fast Track (Incremental Assignment)**
   - **Input:** Active groups only (`gid`, `name`, 1-line `desc`; omit samples when `K > 10`) + micro-batch of **3–5 pending sessions** (`sid`, `title`, peeled `user_intent` placed *before* `project/cwd`, `age`). Short IDs (`s1..s5`, `g1..gK`) prevent UUID hallucination.
   - **Prompt framing:** Explicitly group by work goal/intent rather than directory; generic/empty intents must return `unassigned`.
   - **Output:** Strict JSON mapping each `sid` to `{action: "assign_active" | "unassigned", gid?, fit: "fit" | "no_fit"}`. Only `"fit"` assigns; omitted `sid`s remain pending for retry rather than silently becoming `unassigned`.
2. **Unassigned Buffer Flush** (triggered when `len(unassigned) >= 2` or oldest unassigned `>= 5–10 min`)
   - **Input:** Buffered `unassigned` sessions + 14-day `dormant` root groups (excluding `collapsed`/`split` tombstones) + active root group names (to avoid duplicates).
   - **Output:** `{reactivate(dormant_gid, sids[]) | create(name, desc, sids[]) | keep_unassigned(sids[])}`. Requires `>= 2` related sessions or a strong distinct project/workstream signal to `create`.
3. **Slow Track (Periodic Consolidation, every 6–12 h)**
   - **Input:** Active groups (`gid`, `parent_domain_id`, `name`, `desc`, `locked_name`, member titles).
   - **Output:** `merges` (only compatible root-with-root or explicit detachment), `desc_updates` (high name inertia; `locked_name == true` immutable).

### 6.3 Cold-Start Bootstrap & Stateless Title Readiness

- **Two-phase cold start:** When `groups.json` is empty and active sessions `> 12`, skip incremental fast track and splits:
  1. Chunk recent sessions into batches of 8–10 (capped at the most recent 20–25 under local CLI fallback to keep wall-clock under ~30 s) to seed coarse root domains.
  2. Run one consolidation merge pass across chunks.
  3. Only after bootstrap settles, evaluate localized splits for any domain with `>= 9` active human sessions.
- **Stateless title readiness (zero sleep under lock):** A session becomes eligible for Fast Track immediately when any of the following holds:
  - `title_state == "stable"`, OR
  - title generation is in failed/insufficient state, OR
  - `now - effective_active_at >= 45s`.
- **Single re-evaluation on title upgrade:** Each assignment records `classified_with_title_state: "stable" | "fallback"`. If a session was classified on `"fallback"` (or left `unassigned`) and later gains a `"stable"` title, allow **one** re-classification pass (unless user-pinned).
- **Language rule:** Domain names and descriptions follow the dominant language of the user's recent conversations, never the client UI locale.

### 6.4 Structured Failure Handling & Deterministic Validation

Every LLM response is parsed and validated deterministically before touching `groups.json`:
- Strip markdown fences; classify failures into `missing_config | unreachable | auth | rate_limited | truncated | invalid_json | schema_rejected`.
- Reject unknown `sid`/`gid`, parent/child coexistence violations, unauthorized edits to `locked_name` / `pinned` entries, or destructive deletions of groups with active members. Failed validation discards the batch and preserves the previous valid snapshot without UI flicker.
- Graded cooldowns mirror `titles.py`: `missing_config` retries as soon as gateway config or a compatible local CLI appears; `transport` / `truncated` apply bounded exponential/fixed cooldowns.

---

## 7. Persistence Schema, Concurrency & Observability

### 7.1 `groups.json` Schema (v1)

```json
{
  "schema_version": 1,
  "revision": 42,
  "updated_at": 1764820000.0,
  "last_consolidation_at": 1764800000.0,
  "groups": {
    "grp_01": {
      "name": "Corral · Remote Push",
      "desc": "Relay protocol, reconnect stability, and APNs push delivery.",
      "status": "active",
      "parent_domain_id": "grp_root_corral",
      "parent_domain_name": "Corral",
      "locked_name": false,
      "created_at": 1764700000.0,
      "last_active_at": 1764819500.0,
      "split_checked_count": 0,
      "split_cooldown_until": 0.0,
      "last_split_at": 1764750000.0,
      "last_collapse_at": 0.0
    }
  },
  "group_redirects": {
    "grp_old_child": "grp_root_corral"
  },
  "assignments": {
    "claude:abc123": {
      "group_id": "grp_01",
      "input_fp": "v1:9f2c...",
      "title_state": "stable",
      "source": "llm",
      "pinned": false,
      "assigned_at": 1764819000.0
    }
  },
  "failure_state": {
    "reason": null,
    "failed_at": 0.0,
    "cooldown_until": 0.0
  }
}
```

### 7.2 Locking & Concurrency

- Advisory lock at `$CORRAL_SMARTLIST_STATE_DIR/groups.lock`: non-forking `LOCK_SH | LOCK_NB` pre-check before spawning work; always close the lock descriptor on contention.
- **No lost updates during long LLM calls:** Hold no exclusive lock across network/CLI LLM calls. Upon LLM completion, acquire `LOCK_EX`, re-read `groups.json`, merge only non-conflicting updates (preserving concurrent user pins/renames), increment `revision`, and atomically `os.replace`.

### 7.3 Privacy-Safe Decision Audit (`audit.jsonl`)

Append a bounded ring-buffer record (capped at e.g. 200 entries) per LLM job containing only operational metadata: `ts`, `track` (`fast | flush | split | consolidate | bootstrap`), `model`, `channel` (`gateway | local_cli`), `latency_ms`, `parse_status`, `finish_reason`, `input_sessions`, `active_groups`, `actions_summary`. Never write raw user prompts or conversation text to `audit.jsonl`.

---

## 8. Implementation Phases & Verification Plan

### 8.1 Phased Delivery

1. **Phase 1 — Plugin Skeleton & Local State Machine (`cli/plugins/smartlist/`):**
   - Manifest (`plugin.json`), `describe.json`, `SKILL.md`, `OFFICIAL_PLUGINS` registration in `src/corral/plugins.py`, CLI commands (`list`, `status`, `refresh`, `reset`), `$CORRAL_BIN list --json` ingestion, Layer 1 filtering, real-time 72 h projection, and Dynamic Domain Area state machine (split/collapse/redirects/hysteresis) with deterministic fake-LLM unit tests.
2. **Phase 2 — LLM Pipeline & Resilience:**
   - Gateway + local CLI fallback transport with `finish_reason` / truncation detection, three-tier prompts (Fast Track, Unassigned Flush, Slow Track Consolidation), two-phase cold-start bootstrap, title-upgrade re-evaluation, and `audit.jsonl` diagnostics.
3. **Phase 3 — Remote Stdio RPC Bridge (`--rpc-stdio`):**
   - `smartlist.snapshot`, `smartlist.watch`, `smartlist.unwatch`, `smartlist.refresh`, `smartlist.status` integrated with `PluginRpcManager` and `hello.capabilities.plugins.smartlist`.
4. **Phase 4 — Client Surfaces (Separate UI Design):**
   - TUI, native macOS, and iOS smart-list views consuming `smartlist.*` when the plugin capability is advertised.

### 8.2 Acceptance Checklist

- **Core isolation:** Core test suite passes with `smartlist` uninstalled or disabled; Core cold-start latency and `list_snapshot` payloads are unchanged.
- **State machine invariants:** Deterministic tests verify depth `<= 2`, 24 h split/collapse hysteresis, `keep_unified` cooldown, atomic collapse redirects preventing parent/child coexistence, resurrected > 72 h session redirection, and subagent/stale-live exclusion from split counts.
- **Transport & self-pollution:** Real-gateway smoke test on recent sessions (verifying JSON parsing and no truncation); isolated local-CLI fallback test confirming `[corral-smartlist:` sessions are hidden from `corral list` and user history is untouched.
- **Plugin lifecycle & RPC:** `corral plugin install/enable/disable/remove/doctor` pass with isolated `XDG_CONFIG_HOME`; `PluginRpcManager` lazily spawns `smartlist --rpc-stdio`, serves `smartlist.snapshot`/`watch`, and tears down after idle timeout.
