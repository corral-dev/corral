# Corral Workflow Orchestration Design

Status: **Phase 1 implemented and verified on `main` (`d084661`, `7765508`); Phase 2A/2B/3 pending; live dual-runtime playbook acceptance pending owner authorization.**
Items under §1 record adopted owner decisions; §§2–7 describe the implemented Phase 1 host engine, capability catalog, circuit-breaker, pure-CLI and session-hiding contracts; §8 specifies the upcoming Mac-first visual flowchart and remote protocol; §9 tracks delivery and verification status.

For single-session delegation primitives and host-neutral control boundaries, see [Agent session delegation](AGENT_SESSION_DELEGATION_DESIGN.md) and `~/Codes/AgentSessionControl/docs/CONTRACT.md`. For the adjacent human-driven idea canvas, see [Web Task Butler](WEB_TASK_BUTLER_DESIGN.md).

---

## 1. Adopted owner decisions (2026-11-27)

1. **Product entry and layering:** Ship as `corral workflow` (with short alias `corral wf`) inside Corral. Keep the orchestration engine decoupled from TUI/Apple presentation and consume `AgentSessionControl`'s `SessionController` contract rather than embedding orchestration policy into `AgentSessionControl` or duplicating session control.
2. **Python first-class orchestration language:** Workflow scripts are written in Python (top-level `await` supported) so execution requires no extra Node/Deno/Bun runtime beyond Corral's existing Python environment.
3. **Pure CLI over MCP:** Do not introduce MCP servers or per-step stdio MCP tools for workflow execution or structured output submission. All workflow authoring queries, worker structured-output submission, schema inspection, and status logging use lightweight Corral CLI commands following the `agent-friendly-cli` contract.
4. **High local concurrency:** Local execution must sustain high concurrency cleanly (real host capacity reaches roughly 30 concurrent local agents before saturating). Architecture must avoid artificial low single-digit hard caps while preventing keepalive-pool contention, supervisor process bloat, and remote-cache spikes.
5. **Main session list isolation + dedicated visual flowchart UI:** Child sessions spawned by a workflow must never appear in the main session list (TUI sidebar, Mac sidebar, iPhone list, or default `corral list`). Clients expose a dedicated **Workflows** entry with a visual flowchart view for inspecting progress, structured outputs, and intervening on blocked nodes.
6. **Mac-first visual rollout:** After the host engine and CLI loop are verified, build and polish the visual flowchart experience on the native Mac client (`CorralMac`) first, then propagate the shared data model and adapted views to iPhone/iPad and TUI.
7. **Capability-first workflow subjects with explicit target escape hatch:** Workflow scripts normally address **capability abstractions** (e.g., `ui-design`, `code-review`, `report-writing`, `cheap-fanout`, `deep-impl`) rather than hard-coding vendor runtime/model names, preserving Corral's runtime-agnostic portability. Explicit concrete `target` or `(runtime, model)` pinning remains supported as a transparent escape hatch for user-pinned steps or A/B benchmarks.
8. **Zero-config onboarding via Local Scan ∩ Cloud Capability Registry + Local CLI Overrides:** On a new machine, Corral automatically scans installed runtimes and locally available models (with automatic background refresh) and intersects that inventory with a cloud-maintained capability-to-runtime/model ranking and fallback map (with a bundled offline snapshot), overlaid by user-configured global metadata via an `agent-friendly-cli` surface.
9. **Unavailability detection, backoff, and safe degradation:** Explicitly design how unavailable runtimes or models are detected, circuit-broken, backed off, and degraded across fallback chains without silent policy violations or unsafe side-effect replay.

---

## 2. Layer ownership and boundaries

Keep dependency direction strictly acyclic:

| Layer | Owns | Does not own |
|---|---|---|
| `SessKit` | Native history parsing, incremental event readers, typed turn outcomes and native error evidence across runtimes. | Workflow state, session-list hiding, routing profiles. |
| `AgentSessionControl` | Host-neutral launch/resume plans, durable single-session `LocalController`, input ownership, best-effort single-create probing (`besteffort.py`). | Multi-step DAG scheduling, global capability catalog, shared circuit breaker, UI. |
| `corral workflow` (new module in `cli/`) | Python workflow runner, SQLite DAG/checkpoint/audit store, worker CLI (`finish`/`schema`/`log`), local runtime/model inventory scanner, cloud capability registry sync/cache, user metadata override CLI, shared circuit breaker & fallback router, isolated workflow keepalive lifecycle, worktree manager. | Re-parsing native JSONL/SQLite history; overriding human interactive session defaults (`resume`, `handoff`, blank creation, direct launch, `shim`, `titlegen`). |
| `corral remote` | Encrypted `workflow.*` snapshot/delta/control RPCs and Workflow-level aggregated notifications (Mac local + iPhone APNs). | Executing workflow scripts or pushing full child transcripts eagerly on list/graph open. |
| `CorralMac` / iOS / TUI | Dedicated Workflows entry, visual DAG flowchart (Mac first), collapsible fan-out clusters, lazy node inspector reusing existing chat/question/`SwiftTerm`/embedded terminal views. | Local agent hosting (Apple clients remain remote clients of the host). |

Relation to existing Corral surfaces:
- `corral run` remains the atomic single-session delegation surface.
- `corral peers` / `corral send` remains ad-hoc peer A2A Q&A between already-running sessions.
- `corral workflow` is the deterministic, checkpointed, repeatable multi-step and high-fan-out orchestration layer.
- `WEB_TASK_BUTLER` remains an independent human-facing free-form idea canvas; it may optionally consume workflow checkpoints later.

Scope reconciliation with Corral's model-selection policy:
- Existing human interactive paths (`resume`, `handoff`, blank creation, direct launch, `shim`, `titlegen`) remain untouched and continue inheriting each runtime's user defaults without any cloud or hard-coded ranking.
- The cloud capability ranking applies **exclusively** inside `corral workflow` capability resolution, is always intersected with the user's locally available runtimes/models, is always previewable before execution (`--dry-run`), and is always outranked by explicit user CLI overrides or explicit step pins.

---

## 3. Capability abstraction, local discovery, cloud registry, and routing metadata (`agent-friendly-cli`)

### 3.1 Capability abstraction vs concrete runtime/model

Workflow scripts declare **what capability a step requires** as the first-class subject, decoupling reusable workflows from any single machine's subscriptions or vendor lock-in:

1. **Primary (recommended default) — Capability / Role Profile (`capability="ui-design"` or `profile="code-review"`):**
   - Portable across machines and users (a workflow authored on a Claude + Codex machine runs cleanly on an OpenCode + Cursor + Antigravity machine).
   - Survives model version churn and subscription changes without editing scripts.
   - Enables deterministic fallback chains and cross-model adversarial review (`exclude_runtimes=[impl.observed_runtime]`).
2. **Secondary (optional ad-hoc query) — Attribute Constraints (`require=["code-review"], prefer_cost="low"`):**
   - Useful when a workflow-authoring agent needs a one-off combination without creating a named profile.
3. **Escape hatch (explicit pin) — Concrete Target or `(runtime, model)` (`target="codex-default"` or `runtime="claude", model="opus"`):**
   - Supported for explicit user requests ("run this step on Codex"), A/B model comparison benchmarks, or runtime-specific workflows.
   - Still passes through circuit-breaker awareness and honest `requested` / `resolved` / `observed` provenance tracking.

### 3.2 Three-source resolution pipeline (zero-config on day 1)

On a fresh machine with zero manual setup, `corral workflow` computes the effective candidate chain for every capability through a deterministic four-stage pipeline:

```text
[1. Local Scanned Inventory]     ∩     [2. Cloud Capability Registry]
 (installed runtimes + locally          (capability -> ranked model families,
  available models + capabilities)       cost/speed tiers & fallback order)
                     \                 /
                      ▼  Intersection ▼
           [Effective Auto-Computed Candidate Chain]
                              │
                              ▼  Overlay (always wins)
           [3. Local User CLI Overrides (~/.config/corral/)]
            (custom rankings, custom capabilities, pins, disables,
             private/local models, per-target concurrency caps)
                              │
                              ▼  Live Health Filter
           [4. Shared Circuit Breaker & Concurrency Caps]
                              │
                              ▼
             [Selected Executable Target + Fallback Chain]
```

Exact precedence order (highest wins):
1. Explicit step/CLI pin (`runtime`/`model`/`target` or `resume --override-target`).
2. User-configured local `profile` / `target` overrides (via `corral workflow profile/target set`).
3. Intersection of Cloud Capability Registry rankings with Local Scanned Inventory.
4. Live circuit breaker (`closed` / `half_open` probe; skip `open`) and per-target `max_concurrency`.

### 3.3 Local runtime and model inventory scanner

Corral maintains an automatically refreshed local inventory inside the unified workflow SQLite store (`~/.config/corral/workflows/workflows.sqlite3`, schema v2, WAL + `IMMEDIATE`, `busy_timeout=30000`, `0o600`) describing what is actually installed and runnable on this machine:

- **Zero-quota local discovery only:** Background and automatic scans inspect executables in resolved `PATH`, cached CLI versions, runtime config/catalog files, and zero-cost local listing commands. **Scanners never issue paid model calls** to test quota or login; live billing/quota exhaustion is detected honestly during execution and fed into the circuit breaker (§4).
- **Per-runtime discovery boundary (active 6-runtime allowlist + optional LLM Gateway):**
  - `claude`: binary + version, `~/.claude/settings.json` default model, local auth presence hint, supported model override flags.
  - `codex`: binary + version, `~/.codex/config.toml` configured model/profile/provider, auth presence hint.
  - `opencode`: binary + version, local OpenCode provider/model config (or zero-cost `opencode models` where available); honestly records `supports_model_override` per installed version (for example, recording `false` on versions whose root interactive CLI rejects `--model` so only its active default model participates in intersection).
  - `cursor`: binary + version, local Cursor CLI config / default model, `supports_model_override`.
  - `pi`: binary + version, `~/.pi/agent/models.json` and `settings.json` full provider/model catalog.
  - `antigravity`: binary + version, `~/.gemini/antigravity-cli/settings.json` and local model metadata.
  - `gateway` (for lightweight `llm()` steps): if `~/.config/corral/llm-gateway.json` is configured, reads live `GET /v1/models` with short timeout and local cache, prioritizing curated gateway aliases (without provider `/` prefixes) so passthrough catalogs do not flood `workflow catalog`.
- **Automatic refresh policy (offline-first, non-blocking):**
  - First `corral workflow` run with an empty cache executes a fast initial scan.
  - Subsequent reads serve cached inventory immediately (frame-0 responsiveness) and trigger a background refresh when TTL expires (default 6 h) or when watched config files / binary `mtime` change.
  - Manual refresh via `corral workflow scan --refresh` (or `--dry-run` to preview detected changes).

### 3.4 Cloud-maintained capability registry

To give every new user high-quality routing out of the box, Corral maintains a public, versioned, static JSON registry mapping capabilities to canonical model families and runtime/model preferences:

- **Registry contents:**
  - `schema_version`, `registry_version`, `published_at`, `sha256`.
  - **Canonical capabilities (`capabilities`):** e.g., `ui-design` (visual aesthetics & UI implementation), `code-review` (adversarial defect detection), `report-writing` (clear structured prose & executive summaries), `deep-impl` (complex multi-file engineering), `debugging` (root-cause diagnosis), `cheap-fanout` (high-volume parallel audits/extraction), `fast-router` (low-latency planning/classification).
  - **Model normalization & baseline metadata (`models`):** Maps vendor/runtime-specific model identifiers and specific family substrings (e.g., `claude-opus-*`, `gpt-*-codex`, `gpt-6`, `deepseek-v4.1-flash`, `gemini-*-pro`) to canonical family IDs with baseline `cost_tier`, `speed_tier`, `strengths`, and `avoid_for`. Avoid overly broad bare substrings (`mini`, `pro`, `flash`) that falsely match unrelated model names (for example, `Gemini 4 Neon` matching `mini`).
  - **Ranked capability chains (`rankings`):** Ordered preference lists per capability plus deterministic tie-breakers when multiple local runtimes expose the same model family (e.g., first-party CLI preferred over generic wrapper unless user overrides).
- **Zero-telemetry, offline-first distribution:**
  - Strictly static read-only HTTP `GET` with `ETag` / `If-None-Match` conditional caching under `~/.cache/corral/workflow-registry.json` (default refresh TTL 24 h, short network timeout 3 s, background-only so execution never stalls on network issues). Close `urllib.error.HTTPError` responses (such as HTTP 304) in `finally` to prevent socket leaks.
  - **Never uploads local inventory, session data, or machine identifiers.**
  - **Bundled snapshot fallback:** Corral packages `src/corral/workflow/bundled_registry.json` inside the CLI distribution (explicitly included via `[tool.maturin] include = ["corral/workflow/*.json"]` in `pyproject.toml`) so air-gapped or offline installations still work out of the box.
  - **Self-hosting and opt-out:** `CORRAL_WORKFLOW_REGISTRY_URL` (or `corral workflow registry set-url <url>`) allows teams to point to an internal registry; `CORRAL_WORKFLOW_REGISTRY_OFFLINE=1` disables remote fetches completely.

### 3.5 Local user override model (`targets` and `profiles`)

Users can inspect, customize, or completely replace cloud rankings via two clean local override layers (persisted in SQLite with same-transaction append-only audit rows):

#### Targets (`target`) — concrete runtime/model entries

Each target has a semantic ID (preferred over UUIDs per `agent-friendly-cli`), e.g., `claude-opus`, `codex-default`, `opencode-default`, `pi-deepseek`, `antigravity-pro`, `gw-flash`. Auto-scanned targets are materialized automatically with `origin="scanned"`; user edits overlay fields with `origin="user_override"` so future scans update discovered facts without clobbering user preferences.

| Field | Type / Values | Purpose |
|---|---|---|
| `id` | `string` (slug, unique) | Semantic handle referenced by profiles and scripts. |
| `origin` | `scanned \| user_override \| user_custom` | Separates auto-discovered entries from user overrides/custom targets. |
| `kind` | `runtime \| gateway` | `runtime` executes full coding sessions via `AgentSessionControl`; `gateway` executes lightweight `llm()` calls. |
| `runtime` | `claude \| codex \| opencode \| cursor \| pi \| antigravity \| null` | Active Corral allowlist only (never exposes dormant runtimes). |
| `model` | `string \| null` | Explicit per-launch model override; `null` inherits the runtime's user default. Validated against `supports_model_override`. |
| `cost_tier` | `free \| low \| medium \| high` | Stable English enum for cost-aware fan-out decisions. |
| `speed_tier` | `fast \| medium \| slow` | Latency tier for routing interactive vs batch steps. |
| `strengths` | `list[string]` | User-extensible capability tags merged over cloud baseline tags. |
| `avoid_for` | `list[string]` | Optional negative guidance (e.g., `["cheap-fanout"]` for expensive flagship quotas). |
| `max_concurrency` | `int \| null` | Optional per-target concurrency cap (e.g., cap `claude-opus` at 4 while allowing `pi-deepseek` at 24 within a 30-agent workflow). |
| `enabled` | `bool` | User toggle to take a target offline without deleting its metadata. |
| `notes` | `string` | Concise human/agent guidance explaining taste, quirks, or subscription boundaries. |
| `version` | `string` (12-char SHA-256) | Deterministic optimistic-lock fingerprint over canonical JSON of mutable user fields (excludes volatile scan timestamps and runtime health metrics). |

#### Role profiles (`profile`) — semantic capability bindings

Every built-in cloud capability automatically appears as a resolved profile (`origin="cloud_derived"`), intersected with this machine's scanned inventory. Users may override any built-in profile's candidate order or define custom profiles (`origin="user_override"` / `"user_custom"`).

| Field | Type / Values | Purpose |
|---|---|---|
| `id` | `string` (slug, unique) | Capability / role name (e.g., `ui-design`, `code-review`, `report-writing`, `cheap-fanout`, `deep-impl`). |
| `origin` | `cloud_derived \| user_override \| user_custom` | Makes it explicit whether the chain came from cloud intersection or local customization. |
| `description` | `string` | When a workflow-authoring agent should pick this capability/profile. |
| `candidates` | `list[string]` (ordered target IDs) | Effective ordered primary → fallback target chain on this machine. |
| `degradation_policy` | `strict \| pause_on_exhaust \| best_effort` | `strict`: fail step when all candidates are unavailable; `pause_on_exhaust` (default): checkpoint and pause step as `blocked_no_healthy_target`; `best_effort`: allow falling back to another enabled target matching required strengths. |
| `version` | `string` (12-char SHA-256) | Optimistic-lock fingerprint over canonical mutable fields. |

### 3.6 `agent-friendly-cli` command surface and contract

Every command under `corral workflow` adheres to the P0/P1/Dual-Audience contract:

| Command | Risk | Audience & Behavior |
|---|---|---|
| `corral workflow catalog [--for <capability\|tag>] [--available-only] [--explain] [--format json\|tsv] [--compact] [--fields ...]` | `read` | Single-call progressive-disclosure read for workflow-authoring agents: returns effective capabilities/profiles on this machine, resolved candidate chains, strengths, cost/speed tiers, `origin` (`cloud_derived`/`user_override`), and live circuit health in ~150–300 tokens. `--explain` shows why each target ranked where it did (scan + cloud + override). |
| `corral workflow scan [--refresh] [--runtime R] [--dry-run] [--format json\|tsv]` | `read` / `write_local` | Inspects or refreshes the local runtime & available-model inventory (zero paid quota). Returns `scanned_runtimes`, discovered models, `supports_model_override`, and per-runtime read failures explicitly. |
| `corral workflow registry status \| sync [--force] \| set-url <url> --version <v> [--dry-run]` | `read` / `write_local` | Shows active registry version/source (`cloud_cached` vs `bundled`), triggers conditional ETag refresh, or configures a custom self-hosted registry URL. |
| `corral workflow target list [--runtime R] [--tag T] [--enabled-only] [--format json\|tsv]` | `read` | Lists scanned and user-configured targets with `origin`, `version` fingerprints, coverage metadata, and health summary. |
| `corral workflow target get <id>` | `read` | Full target definition plus `version` token, scan evidence, and current circuit state. |
| `corral workflow target set <id> --runtime <r> [--model M] [--cost ...] [--speed ...] [--strengths a,b] [--avoid c] [--max-concurrency N] [--notes ...] [--enabled\|--disabled] [--version <v>] [--dry-run]` | `write_local` | Declarative upsert. Creating a new custom ID requires no `--version`; modifying an existing target requires `--version <v>` (read-before-write optimistic lock). Echoes updated object + new `version`. |
| `corral workflow target delete <id> --version <v> [--dry-run]` | `write_local` | Deletes a user custom target or clears user overrides back to scanned defaults; fails with `conflict` (exit 5) if still referenced by a user profile unless `--force` is explicit, listing referencing profiles in `error.context`. |
| `corral workflow profile list \| get <id> \| set <id> --candidates t1,t2,... [--description ...] [--degradation ...] [--version <v>] [--dry-run] \| reset <id> --version <v> \| delete <id> --version <v>` | `read` / `write_local` | Same declarative upsert, `--version` guard, `--dry-run` parity, and audit logging. `reset` reverts a customized built-in capability back to the cloud-derived intersection. Validates all candidate target IDs exist before committing. |
| `corral workflow meta export --out <path>` / `import --file <path> [--dry-run]` | `read` / `write_local` | Exports/imports only user overrides and custom profiles/targets (never volatile scan caches); `--dry-run` reports exact create/update/unchanged diff without writing. |
| `corral workflow health [--target <id>] [--probe] [--reset <id> --version <v>]` | `read` / `write_local` | Shows binary presence, recent failure reasons, circuit state, and cooldown expiry. Default is strictly read-only and never spends model quota. |

Mandatory `agent-friendly-cli` invariants:
- **Envelope & exit codes:** Uniform `{"ok", "data", "error", "meta"}` on stdout for `--json` or non-TTY (including failures); progress/logs to stderr only. Exit codes match Corral's published contract (`0` ok, `1` generic error, `2` usage/schema/missing-version error, `3` not found, `4` auth/permission, `5` conflict/ambiguous/state, `6` timeout).
- **Human default:** Readable tables on TTY honoring `NO_COLOR`, `TERM=dumb`, and `--no-color`; non-TTY automatically emits JSON without requiring `--non-interactive`.
- **Self-healing errors:** Every error provides stable `error.code`, human `error.message`, `error.hint`, `error.retryable`, `error.context` (e.g., `available_targets`, `similar_ids`, `referencing_profiles`, `missing_runtimes`), and concrete copy-runnable `error.next_commands` preserving the active executable path.
- **Single-source `describe`:** `corral describe workflow ...` shares definitions directly with the parser, exposing exact flags, allowed enums, `risk`, preconditions, and 1–2 runnable examples.
- **Same-transaction audit:** Every metadata write records `(actor, action, target_id, before_version, after_version, timestamp_utc)` in an append-only SQLite audit table in the same transaction.
- **Zero secrets in catalog:** Neither the local inventory nor the cloud registry nor user overrides ever store API keys, tokens, or credentials.

---

## 4. Unavailability detection, circuit breaking, and safe degradation

At 20–30 concurrent steps, naive per-step retry loops cause cascading rate-limit storms and wasted startup overhead. Corral Workflow builds on `AgentSessionControl`'s `besteffort.py` failure-classification philosophy and adds a **shared cross-step circuit breaker** plus **side-effect-aware degradation rules**.

### 4.1 Four-layer failure classification

Every failure observed during preflight, launch, input submission, or turn execution is classified before deciding retry vs backoff vs fallback vs pause:

| Class | Signals & Evidence | Action |
|---|---|---|
| **1. Caller / Config Error** | `usage_error`, invalid JSON Schema, missing `cwd`, `not_authorized`, `idempotency_conflict`. | **Abort step immediately.** Retrying or switching targets cannot fix caller bugs. |
| **2. Deterministic Target Unavailable** | Binary missing from `PATH`, `unsupported`, `model_selection_unsupported` (e.g., OpenCode `--model`), `enabled=false`, missing login / expired auth detected via native startup/turn error. | **0 retries on this target.** Trip target circuit to `open` (long cooldown / until `health reset`), immediately advance to next fallback candidate. |
| **3. Hard Quota / Billing / Rolling Cap** | `429 AccountQuotaExceeded`, billing depleted, 5-hour/weekly rolling window cap surfaced by SessKit normalized error or `llm()` gateway status. | **0 retries on this target.** Close failed pane cleanly, immediately trip shared target circuit to `open` (e.g., 15 min default or parsed `Reset-At` / `Retry-After` timestamp) so sibling parallel workers stop slamming the exhausted provider, and advance to next fallback candidate. |
| **4. Transient Overload / Glitch** | HTTP `5xx`, provider `overloaded_error`, short-window transient rate limit with small `Retry-After`, transient tmux/startup race. | **Bounded jittered exponential backoff** on the same target (default max 2 attempts, base 1 s, cap 15 s, respecting `Retry-After` when bounded). If still failing or consecutive failures across sibling workers hit threshold (default 3), trip shared circuit to short `open` (60 s) and fall back. |
| **5. Uncertain / Mixed / Stalled Execution** | `delivery=unknown`, `execution=unknown`, unbound history timeout (150 s), `mixed_attribution`, `waiting_input`. | **Never blindly replay or auto-fallback.** `waiting_input` pauses the node and triggers a Workflow-level notification; uncertain outcomes preserve state honestly and require explicit recovery (`resume` or script-defined read-only retry opt-in). |

### 4.2 Shared cross-step circuit breaker (`target_health` table)

Persisted in `workflows.sqlite3` so all concurrent steps in one workflow — and concurrent workflows on the same host — share immediate health awareness:

- **`closed`**: Healthy; requests admitted up to the target's `max_concurrency` semaphore.
- **`open(opened_at, cooldown_until, reason, failure_class)`**: Incoming steps bypass this target with zero launch cost and resolve directly to the next healthy candidate in the profile chain.
- **`half_open`**: Once `now >= cooldown_until`, admit **exactly one** probe step (guarded by a single-flight lock in SQLite via `try_claim_half_open_probe`). Read-only preview resolution (`resolve_step_candidates(..., claim_probes=False)`, including `corral workflow run --dry-run`) **never** claims a `half_open` slot or mutates `target_health`. Execution claims the probe slot just-in-time right before attempting that candidate and releases it (`release_half_open_probe`) if cancelled before settling. If the probe succeeds, close the circuit and reset failure counters; if it fails with class 2–4, re-open with exponential cooldown backoff (e.g., 60 s → 5 min → 15 min → 60 min cap).
- **Manual recovery**: `corral workflow health --reset <target_id> --version <v>` resets a circuit immediately after the user re-authenticates or tops up quota.

### 4.3 Side-effect-safe degradation (coding vs read-only steps)

Falling back mid-step is fundamentally different for stateless queries versus repository-mutating coding agents:

1. **Read-only / pure steps** (`llm()`, read-only `agent(..., read_only=True)` reviews/audits, or pre-delivery launch failures where zero edits occurred): Safe to fail over immediately to the next candidate in the profile chain.
2. **Mutating step inside `workspace="worktree"`**: When a worker fails mid-turn (for example, hits quota halfway through editing files), the engine captures `git status` / `git diff` in that isolated worktree and applies the step's explicit `on_partial_fallback` mode:
   - `"clean_retry"` (default): Reset the disposable worktree to its base `HEAD` and run the fallback target from a clean slate — zero half-baked edits carried over.
   - `"handoff"`: Preserve the partial worktree diff and pass a compact handoff summary + failure reason to the fallback target to finish the remaining work.
3. **Mutating step inside `workspace="inherit"` (shared working tree)**: If the first turn already ran tools before failing, the engine **refuses silent replay** and pauses the step as `degradation_blocked_dirty_workspace` so the user or orchestrator inspects the workspace first.

### 4.4 Honest provenance and anti-quality-cliff guarantee

- Every step persists three separate fields (preserving Corral's existing honest-model rule):
  - `requested`: `{profile, target, runtime, model, exclude_runtimes}`
  - `resolved`: `{target, runtime, model, fallback_rank, fallback_reason, attempts[]}`
  - `observed`: `{runtime, model_observed, evidence_source}` (from SessKit / gateway response)
- **No silent downgrade outside user policy:** If every candidate in a profile's `candidates` list is open/unavailable and `degradation_policy` is `pause_on_exhaust` (default), the engine checkpoints the workflow and pauses that branch (`blocked_no_healthy_target`) instead of silently substituting an unsuitable low-quality model. The user can wait for recovery and run `corral workflow resume <wf_id>`, or explicitly override with `corral workflow resume <wf_id> --override-target <step_id>=<target_id>`.

---

## 5. Pure-CLI structured output contract (no MCP)

Every active runtime in Corral natively executes shell commands. Replacing MCP with lightweight CLI subcommands removes all per-worker stdio server processes (crucial at 30 concurrency) and eliminates per-runtime MCP compatibility gaps.

### 5.1 Worker-facing CLI commands

When launching an `agent()` step, the engine injects minimal non-secret environment variables (`CORRAL_WF_ID`, `CORRAL_WF_STEP_ID`, `CORRAL_WF_OUT_DIR`) and appends a compact submission contract to the step brief.

| Command | Behavior |
|---|---|
| `corral workflow finish [--wf ID] [--step ID] (--json-file <path> \| --json '<str>' \| --stdin)` | Reads the step's registered JSON Schema from SQLite and validates synchronously. **Valid (exit 0):** atomically persists payload + audit row, marks output committed. **Invalid (exit 2):** prints structured `error.code="schema_validation_failed"` with exact JSON-path errors (`$.blockers[0]: expected string, got int`) so the worker fixes and resubmits **in the same turn**. |
| `corral workflow schema [--wf ID] [--step ID]` | Prints the exact JSON Schema for the current step on demand, avoiding prompt bloat for large schemas. |
| `corral workflow log [--wf ID] [--step ID] "<message>"` | Records a concise live progress line shown on the flowchart node card (`"Audited 18/24 routes"`). |

### 5.2 Missing-submission guard

If a worker's turn settles (`execution=completed`) without calling `corral workflow finish`:
- When `schema` is required: the engine sends up to `max_finish_nudges` (default 2) bounded follow-up messages via `run message` stating the exact missing submission command and output path. If still absent, the step settles as `failed (missing_structured_output)`.
- When `schema` is `{"type": "string"}` and `allow_text_fallback=True`: the engine may explicitly accept the correlated final assistant response.

---

## 6. Python orchestration engine and 30-concurrency governance

### 6.1 Python primitives (minimal 6-primitive surface)

Workflow scripts run in a dedicated Python subprocess with top-level `await`, `args` dict (validated against optional script metadata), and six primitives:

```python
phase("1. Plan")
plan = await llm(
    f"Split work for: {args['goal']}",
    capability="fast-router",
    schema=PLAN_SCHEMA,
    step_key="plan",
)

phase("2. Parallel Implementation")
impls = await parallel(
    plan["tasks"],
    lambda t: agent(
        t["brief"],
        capability="deep-impl",
        workspace="worktree",
        role=f"Impl {t['id']}",
        step_key=f"impl:{t['id']}",
        schema=IMPL_SCHEMA,
    ),
    max_concurrency=16,
    on_error="collect",
    label="Implement Modules",
)

phase("3. Deterministic Gate + Cross-Model Review")
async def check_and_review(impl):
    if impl.error:
        return impl
    test = await shell("pytest -q", cwd=impl.worktree, role=f"Test {impl.step_key}")
    review = await agent(
        f"Review raw diff and test output only:\n{test.output}",
        capability="code-review",
        exclude_runtimes=[impl.observed_runtime],  # enforce cross-model review
        cwd=impl.worktree,
        read_only=True,
        role=f"Review {impl.step_key}",
        step_key=f"review:{impl.step_key}",
        schema=REVIEW_SCHEMA,
    )
    return {"impl": impl.value, "test_ok": test.ok, "review": review.value}

final = await parallel(impls, check_and_review, max_concurrency=12, on_error="collect")
return final
```

Key primitive capabilities:
- **`agent(...)`**: Selects its subject via `capability=` (alias `profile=`) by default, or explicit `target=` / `(runtime=, model=)` escape hatch. Supports both single-shot `await agent(...)` (auto-closes its tmux pane immediately after output commit to recycle host slots) and stateful multi-turn handles (`r = agent(...); await r("turn 1"); await r("turn 2"); await r.close()`).
- **`llm(...)`**: Direct OpenAI-compatible gateway call with schema enforcement (zero CLI startup cost, ideal for classification, planning, deduplication, and summarization).
- **`shell(...)`**: Deterministic command step (build, lint, tests, git diff), rendered as a first-class node in the flowchart.
- **`parallel(items, fn, *, max_concurrency, on_error="fail_fast"|"collect", label)`**: Synchronization barrier rendered as a collapsible fan-out cluster; `on_error="collect"` prevents one failed item from cancelling 29 healthy sibling steps.
- **`pipeline(items, *stages, max_concurrency, label)`**: Streams each item independently through multi-stage chains without a global stage barrier.
- **`phase(name)`**: Groups downstream nodes and fan-out clusters into named visual stages.

### 6.2 30-concurrency resource architecture

Informed by the local measurements in [MEMORY_OPTIMIZATION_DESIGN.md](MEMORY_OPTIMIZATION_DESIGN.md):

1. **Single-process `asyncio` scheduler:** One `WorkflowEngine` process drives `AgentSessionControl.LocalController` across all active steps instead of spawning 30 heavyweight per-run supervisor Python processes.
2. **Isolated workflow keepalive lifecycle:** Workflow child sessions carry an explicit `workflow_managed` lease and do not count against or trigger human `CORRAL_KEEPALIVE_MAX_SESSIONS` pressure reclamation. One-shot `agent()` panes close immediately on step completion while leaving native history permanently readable via SessKit, so live tmux pane count equals *active* concurrency rather than cumulative step count.
3. **Configurable concurrency + per-target caps:** Global workflow default `max_concurrency=12` (CLI `--max-concurrency` and per-call `parallel(..., max_concurrency=...)` configurable up to 30+ according to host capacity), intersected with per-target `max_concurrency` caps from the metadata catalog.
4. **Loop-of-Loops guardrails:** Default `max_retries_per_step=2`, `max_total_steps=200` (configurable), and explicit `step_timeout` stop runaway bugs without throttling legitimate wide fan-outs.
5. **SQLite WAL checkpoints, input binding, and `resume` safety:** `workflow_runs` persists original `cwd`, `script_source` snapshot, `script_sha256`, `owner_pid`, and `cancel_requested_at`. Every completed `shell` / `llm` / `agent` `step_key` persists a deterministic 16-char `input_hash` (binding command/prompt, `cwd`, capability/target/runtime/model, override target, schema, workspace, and `exclude_runtimes`), validated output, provenance, and `session_ref` in `~/.config/corral/workflows/workflows.sqlite3`.
   - `corral workflow resume <wf_id>` restores original `cwd`, detects disk-script drift against `script_sha256`, and fails with `EXIT_CONFLICT` (`script_changed`) unless `--use-saved-script` (replay saved snapshot) or `--allow-script-change` (execute modified script and automatically cascade-invalidate changed + downstream checkpoints) is explicitly passed.
   - Checkpoints are reused only when `input_hash` matches and no upstream step was invalidated; `--from-step <step_key>` or `--override-target` invalidates the affected step and downstream nodes.
6. **Real cancellation propagation and late-overwrite protection:** `corral workflow cancel <wf_id> [--wait S] [--force]` transitions live runs to `cancelling`, sends `SIGTERM` to `owner_pid`, and waits up to `--wait` (default 5 s) for `status == "cancelled"` (`cancel_confirmed`). The engine listens on both `SIGTERM` and a 100 ms SQLite cancel watcher, runs `shell()` in its own session (`start_new_session=True`) with process-group teardown (`os.killpg` `SIGTERM -> SIGKILL`), closes active agent sessions, cancels parallel child tasks, and guards both `update_workflow_run` and `upsert_node` inside SQLite transactions so late `completed` writes can never overwrite a cancelled run.

### 6.3 Orchestrator CLI commands

```bash
corral workflow run <script.py | playbook> [--cwd <dir>] [--arg k=v ...] [--max-concurrency N] [--dry-run] [--detach]
corral workflow list [--status running|cancelling|waiting|blocked|failed|completed|cancelled] [--format json|tsv]
corral workflow status <wf_id> [--compact]
corral workflow graph <wf_id> [--format json|ascii]
corral workflow events <wf_id> [--after <cursor>] [--follow]
corral workflow script <wf_id> [--out <path>]
corral workflow resume <wf_id> [--from-step <step_key>] [--override-target <step>=<target>] [--use-saved-script | --allow-script-change] [--dry-run]
corral workflow cancel <wf_id> [--wait <sec>] [--force] [--dry-run]
corral workflow playbook list [--scope all|project|global] [--tag <tag>] [--cwd <dir>] [--format json|tsv]
corral workflow playbook show <name> [--scope project|global] [--cwd <dir>] [--no-source]
corral workflow playbook save <name> (--file <path> | --from-run <wf_id>) [--scope project|global] [--cwd <dir>] [--version <v>] [--dry-run]
corral workflow playbook delete <name> [--scope project|global] [--cwd <dir>] --version <v> [--dry-run]
corral workflow playbook export-skill <name> [--scope project|global] [--dest <dir>] [--cwd <dir>] [--skill-name <slug>] [--dry-run]
corral workflow playbook unexport-skill <name> [--scope project|global] [--dest <dir>] [--cwd <dir>] [--skill-name <slug>] [--dry-run]
```

- `--dry-run` on `run` parses the script, validates `args` schema, checks referenced profiles/targets against the catalog and current circuit health, and reports a static plan/warnings without launching any runtime or mutating SQLite (including expired `open` circuit-breaker states).
- `--detach` spawns `sys.executable -m corral_workflow workflow --root <root> run ...` in a new session (`start_new_session=True`, logs under `<root>/logs/<wf_id>.log`). The child uses the same plugin package root as the running launcher; an editable launcher adds that root to its own `sys.path`, which a fresh interpreter does not inherit. Keep the installed-CLI smoke free of preconfigured `PYTHONPATH`.

### 6.4 Playbook library, iteration loop, and opt-in thin skill export (owner approved 2026-11-27)

To make existing workflows discoverable, reusable, and continuously optimizable across all 6 runtimes without causing always-on context bloat:

1. **Default tier — Playbook library (zero always-on skill pollution):**
   - Playbooks live in two scopes: project (`<cwd>/.corral/workflows/<name>.py`, higher precedence) and global (`~/.config/corral/workflows/playbooks/<name>.py`). Empty libraries report `count: 0` honestly; never assume built-in playbooks exist unless explicitly installed.
   - Each `.py` playbook may declare a module docstring and/or literal `WORKFLOW_META = {"description": "...", "tags": [...], "args": {...}}`, parsed purely via Python `ast` without executing code.
   - `playbook save` validates syntax and slug rules, enforces read-before-write `--version` (12-char SHA-256 of bytes) when overwriting an existing playbook, writes atomically, and records an audit row.
   - `playbook show <name>` returns metadata, source, `version`, and **Optimization Signals** aggregated from `workflows.sqlite3` (`workflow_runs` + `workflow_nodes`): historical run count, success rate, average elapsed time, slowest steps, degraded/fallback steps, and retry/failure hotspots so agents optimize from measured execution evidence.
   - `corral workflow script <wf_id>` exports the saved `script_source` snapshot from any historical run for inspection, diffing, or promotion via `playbook save --from-run <wf_id>`.
2. **Opt-in promoted tier — Thin pointer Skills (`playbook export-skill` / `unexport-skill`):**
   - Do **not** auto-generate a separate Skill for every workflow (prevents prompt bloat and cross-routing interference).
   - For the small set of mature, high-frequency workflows worth direct natural-language recall across runtimes, users explicitly run `playbook export-skill <name> [--scope project|global]`.
   - Default `--scope project` writes `<cwd>/.agents/skills/corral-wf-<name>/SKILL.md` so project-specific workflows stay scoped to that repository. `--scope global` writes to the shared user skills root (or explicit `--dest`).
   - Generated thin skills (~15–20 lines) contain only routing metadata and pointers to `corral workflow playbook show <name>` and `corral workflow run <name> --dry-run` (requiring explicit user authorization before executing workers) — never duplicating script logic so subsequent script iterations stay fresh. Ownership hashes are recorded in SQLite so `export-skill` / `unexport-skill` refuse to overwrite or delete user-modified files (`EXIT_CONFLICT`).

### Opt-in dual-runtime change review

The [review playbook](../../plugins/workflow/examples/dual-runtime-review.py) adapts the live `dual-runtime-accept` run from §9. It resolves `base` and `head` to immutable commits, supplies only their bounded textual patch to two reviewers on distinct runtimes, and independently checks each proposed finding against that same patch. An empty snapshot needs no workers. A failed or non-distinct review, or a verifier that omits a candidate, cannot produce a completed review. An unconfirmed candidate remains a lead; this patch-only workflow does not establish behavior beyond the supplied diff or replace tests.

Install from a Corral checkout with `corral workflow playbook save dual-runtime-review --file plugins/workflow/examples/dual-runtime-review.py --scope global`. Preview in the target Git repository using `corral workflow run dual-runtime-review --arg base=HEAD^ --dry-run`; omit `--dry-run` only for an authorized review. Set `--arg head=<revision>` to review a specific head. The working tree, untracked files and repository history outside that commit range are not included in the prompt. Review the confidentiality of the selected patch before sending it to model providers. No new Skill or default review hook is installed.

Installed-path acceptance used a synthetic commit and completed a Pi + Codex review followed by the verifier, with one confirmed and one refuted candidate. The capability-selected Codex model could not bind its native session; after the run ended, `corral workflow resume <id> --override-target review-other=codex-default --override-target verify=pi-default --use-saved-script` resumed the saved patch and reused the successful Pi review. A missing native binding still does not establish that input went undelivered; inspect the original run and use an explicit resume override rather than automatically resending the brief.

### Recovery identity, deterministic waits and single-owner claims (2026-12-02)

Durable replay must reproduce the same logical node instead of reusing or overwriting positional IDs, and it must never let two engines own one run. These are correctness contracts, not presentation preferences.

1. **Stable replay identity and step budget:** A node ID is allocated monotonically above every numeric node suffix already persisted for the run, so replay never allocates an ID owned by a different node. A `step_key` identifies one node for the life of the run: a valid checkpoint returns its persisted node, and a failed or invalidated keyed step re-executes into that same node. `phase()` and `parallel()`/`pipeline()` group nodes reuse their persisted structural node (matched by node type and role) before allocating a new ID. `max_total_steps` charges each genuinely executed or re-executed step exactly once, including a re-execution that reuses its persisted keyed node, so a loop that keeps changing one keyed step's input still trips `step_budget_exceeded` after the configured number of executions. Checkpoint-only hits and reused structural nodes charge nothing, so replaying a completed step does not consume execution budget; a keyed step re-invoked after its checkpoint was invalidated charges one unit per execution.
2. **Deterministic wait identities and unknown legacy origins:** `wait_for_approval()` and `sleep_until()` use per-gate occurrence keys (`approval:auto:<n>`, `sleep:auto:<n>`), not the volatile step counter; every invocation advances its occurrence count, including checkpoint hits. New gates record whether the key was explicit or automatic. Older `approval:<step-seq>` / `sleep:<step-seq>` keys have no such origin and can have been explicitly chosen. Neither key shape, source literals, matching content nor a prior key-migration event proves which occurrence created the node. The engine preserves and refuses to adopt or reuse an origin-less ambiguous gate with `gate_identity_ambiguous` (`legacy_gate_origin_unprovable`); this may require review or a separate run, not silent approval. An explicit key outside the implicit-key shapes can still bind its matching recorded node when its complete identity and other pending-gate checks pass.
3. **Atomic single-owner claim:** `set_workflow_owner(clear_cancel=True)` is the only resume acquisition path. It re-reads the run and applies a conditional SQLite write transaction guarded by the observed `run_epoch` and `owner_pid` (retrying once if another claim changed them); while `owner_pid` is alive it refuses with `EXIT_CONFLICT` (`already_running`) before any epoch bump, cancel clearing, approval completion, checkpoint invalidation, event or audit write. Only the winning claim increments `run_epoch`, clears cancel/pause state and records the verified pending gate identities. A dead owner remains recoverable; terminal runs with no owner remain intentionally replayable. `resume --from-step` clears checkpoints inside the same transaction as the winning claim. RPC resume refuses a live owner before spawning the detached CLI, while the child's atomic claim remains authoritative. Concurrent resumers execute exactly once; losers keep existing state untouched.
4. **Pending-gate identity preserved to the reach point:** A resume approves nothing up front. `set_workflow_owner` opens one immediate SQLite write transaction (`BEGIN IMMEDIATE`), reads the run row together with every `approval`/`timer` node in `paused`/`waiting_input`, compares the resumed source with the saved `script_source` (falling back to `script_sha256` for runs stored without a snapshot) and returns those gate identities in the claimed run; it never completes an approval node. A mismatch — a deleted, rewritten or retargeted gate, or any other edited script — refuses with `pending_gate_script_changed` (`EXIT_CONFLICT`) naming `--use-saved-script`; `--allow-script-change` cannot override it because a changed source cannot prove gate identity. Refusal rolls the claim back: `run_epoch`, status, saved source snapshot, node states, events and audit rows stay unchanged. The engine keeps the verified identities (node ID, kind, `step_key`, role, progress note) and resolves a gate only when replay reaches it and its recorded origin, kind, key and complete prompt/reason can be proven. Origin-less legacy gates whose explicit/implicit ownership is ambiguous are preserved and refused rather than adopted. Reaching a different gate while a verified pending gate is unresolved, or matching one whose content changed, fails closed with `gate_identity_ambiguous` (`EXIT_CONFLICT`) and approves nothing. While any verified pending gate is unresolved, Corral's `shell`, `llm` and `agent` primitives refuse to execute new work (including a re-executed step whose checkpoint was invalidated) with `pending_gate_unreached` (`EXIT_CONFLICT`), so a branch that skips the gate cannot run downstream effects, and the run is never marked `completed`; checkpoint hits, `phase()` and gate resolution themselves stay allowed. Reaching an unexpired timer keeps the run paused. This contract covers only effects the engine executes. A workflow script is trusted Python: statements it executes directly, including file, process or network side effects outside the Corral primitives, cannot be prevented by this guard and are not sandboxed.

Recorded regressions for this contract (deterministic, isolated stores):

- Phase plus shell `A` (marker append), then `check=True` shells `B` and `C` gated by files: after two fail/recover resumes, `A` has executed once, every keyed step keeps one node, and no completed node is overwritten.
- A parallel/pipeline batch (including the existing 25-way fan-out) replays from checkpoints with unchanged item node IDs and no duplicate structural nodes; resuming the completed batch with `max_total_steps=1` still succeeds because replay charges no budget, while a genuinely new step still charges exactly one.
- A phase, a checkpointed shell and a no-key approval resume once without an extra pause; two sequential no-key gates and a no-key timer after checkpointed work resolve under stable `approval:auto:<n>` / `sleep:auto:<n>` keys.
- Six `shell(f"echo {i} >> counter", step_key="repeat")` invocations under `max_total_steps=2` fail with `step_budget_exceeded` after exactly two executions in one reused keyed node; the same script completed all six executions before this change because reusing a persisted node charged nothing.
- Origin-less old-shaped approval and timer gates, including identical repeated gates and previously migrated nodes, fail closed without migration, approval or new controlled side effects. Existing records and pending states remain inspectable.
- A same-content gate before an unbound legacy gate and a previously migrated gate with unknown origin fail closed with `gate_identity_ambiguous`; the recorded approval cannot be consumed by a different occurrence.
- Changing or deleting a gate in the resumed source while a gate is pending conflicts with `pending_gate_script_changed` and rolls the claim back: the gate stays `waiting_input` (a timer stays `paused`), run status, `run_epoch`, saved source, node states, events and audit rows are unchanged, and no downstream step runs. This covers a pre-change implicit gate, a new implicit `approval:auto:<n>` gate, an explicit `step_key` gate and a pending timer, including a resume that passes `--allow-script-change`; the saved snapshot can recover only when the gate's identity is independently provable.
- An identical source that takes a different branch because an external condition changed does not release a pending gate: with the gate skipped, the next `shell`/`llm`/`agent` call refuses with `pending_gate_unreached`, no downstream effect runs, the run is not marked `completed`, and the gate stays `waiting_input`; earlier checkpointed steps still replay without re-execution, and restoring the condition then resumes, approves once at the reach point and completes. A skipped unexpired timer likewise fails closed instead of completing, and remains `paused`.
- Reaching a different gate, or a gate whose role/prompt no longer matches, while a verified pending gate is unresolved fails closed with `gate_identity_ambiguous` without approving either gate or running a shell. A pending gate that no invocation reaches blocks completion even when every other step is checkpointed.
- An origin-less legacy `approval:1` or `sleep:1` is refused even at a literal explicit call, because a previous implicit occurrence may have created the same key. Computed keys, aliases and `**kwargs` are also covered.
- A pending gate inserted by another process after the resume's first state read (reproduced by pausing a gate between `load_gate_identity` and the claim) is not approved by that claim: resume fails closed with `pending_gate_script_changed`, the injected gate stays `waiting_input`, and no run, node, source, event or audit row is written.
- A live owner (real PID) rejects CLI and RPC resume with `already_running` and leaves cancel state, approval nodes and checkpoints unchanged; two concurrent resume processes produce exactly one execution and one conflict; a dead-owner run and an intentionally replayed completed run still resume.

Historical verification before the 2026-12-03 origin correction (isolated temporary workflow roots and XDG config/cache/state): all four workflow test modules (`test_workflow`, `test_durability`, `test_dual_runtime_review`, `test_recovery_identity`) passed 61/61 with `-W default -W error::ResourceWarning`; the recovery module also passed under `python -O`, so the runtime state checks stay active without `assert`; `test_remote_workflow_rpc` passed 6/6; `ruff check plugins/workflow/src plugins/workflow/tests` and `compileall` passed. Failing-before and mutation evidence: restoring the previous occurrence-indexed selection makes the three identical pre-change approvals pause again and the three identical timers allocate a fourth node; removing the new-gate-before-unbound-gate guard silently consumes the leftover approval. Against the pre-fix sources the reported defect reproduces: a new implicit `approval:auto:1` gate paused under the original script, then resumed with that gate deleted from the resumed source and `update_script_snapshot=True`, completed, approved the gate and wrote the downstream marker; the four new pending-gate tests fail there with `WorkflowError not raised` for that silent approval. With the fix the same resume refuses with `pending_gate_script_changed`, the gate stays `waiting_input`, the run stays `paused` at the same `run_epoch`, source, events and audit rows are unchanged, the marker is never created, and resuming the saved snapshot completes. An earlier version migrated and resumed pre-change implicit gates; the later follow-up showed that the stored origin was not provable, so this historical result is not a current recovery guarantee. On the CLI path, a paused new implicit gate resumed after deleting it from the on-disk script with `--allow-script-change` returned exit 5 `pending_gate_script_changed` with its hint and `--use-saved-script` command, left the gate `waiting_input`, the run `paused` at the same `run_epoch` and created no marker; `--use-saved-script` then completed the run. Gate-at-reach and the explicit-key identity rule were also replays-checked on the CLI: with an identical source whose branch skipped a pending gate, `corral workflow resume` returned exit 5 `pending_gate_unreached`, left `prep` as the only marker line, kept the gate `waiting_input` and the run not `completed`; restoring the branch condition resumed to `completed` and appended `post` once. Mutation evidence for this step: restoring claim-time approval and dropping the verified identities makes the branch-skip, explicit-branch, timer-skip, different-gate, reordering and stranded-gate tests fail (the skipped-gate resume completes and writes the downstream marker); removing the `node.gate_key` origin exclusion lets an implicit gate adopt an explicit `approval:1`/`sleep:1` node and inherit its decision. No install or release was performed. Remaining risks and boundaries: a workflow script is trusted Python, so side effects it performs directly (file writes, subprocesses, network calls outside `shell`/`llm`/`agent`) are outside this guard and are not sandboxed; the guard covers only engine-executed primitives and completion. A pre-change run stores no key origin, so an explicit `approval:<n>` key is indistinguishable from a legacy implicit key by row content alone; new runs record the origin, while ambiguous old records now fail closed. A same-source replay that neither reaches nor resolves a verified pending gate ends `failed` with `pending_gate_unreached` (never `completed`) and can only proceed by restoring the branch condition, resuming the saved snapshot, or cancelling; a stranded pre-change gate that a newer deterministic node superseded without a recorded migration origin now fails closed instead of completing under an approval that was never granted.

### Gate reach and checkpoint integrity after review (2026-12-02)

Review of the contract above found four same-root defects: a verified pending gate could be invalidated between the claim and its reach point, gate content and timer schedule identity were inferred from truncated records, and a pre-change explicit key could still be adopted by an implicit gate when no key origin existed. The fixes extend the reach-time rule instead of replacing it.

1. **Pending gates are immune to checkpoint invalidation:** `--from-step` clearing and the cascade clear triggered when a replayed step's input hash changes run in one immediate write transaction and refuse to touch any node ID of a verified pending gate or of any `paused`/`waiting_input` approval or timer. The refusal (`pending_gate_protected`, `EXIT_CONFLICT`) happens before the first node update, so the gate, every earlier checkpoint and every later node keep their recorded state. `--from-step` is applied inside the ownership claim, so a refused clear also rolls back the epoch bump, cancel clearing, source snapshot and audit rows, and the run stays paused.
2. **Approval is proven at the write, not by the claim snapshot:** `approve_pending_gate` reads the run epoch and node in one transaction, rejects a stale epoch, approves only a node that is still `paused`/`waiting_input` (conditional update plus rowcount check) and returns an already `completed` node only when its committed output is the recorded approval. Any other state (`queued`, `running`, `interrupted`, `cancelled`, or completed without a committed approval) fails closed with `gate_not_approvable`, writing no approval, event or audit row. The engine verifies the returned node is a committed approval before reporting success.
3. **Full-prompt digests:** a new approval gate persists `gate_detail_hash`, a domain-separated SHA-256 of the complete prompt, while `progress_note` keeps the 200-character audit prefix. Reaching a pending gate compares the digest. A matching 200-character legacy prefix followed by a longer current prompt is `gate_identity_ambiguous` (`gate_prompt_unprovable`) instead of an approval. A short legacy prompt can be matched only when the gate's origin is otherwise provable. The completed-checkpoint and exactly-200-character cases have the additional safeguards in the regression record below; prompt equality is not established merely because a recorded prefix equals the current text.
4. **First recorded timer deadline is authoritative:** a new timer node persists `gate_deadline_at`, the absolute deadline it paused on. A resume that recomputes a later or earlier timestamp neither defers nor advances that plan: before the recorded deadline the run stays paused with `resume_at` equal to it, and at or after it the timer completes with that deadline in its output. A completed committed timer replays as already woken instead of being re-paused by a recomputed future time. A pre-change pending timer has no recorded deadline and may only use the run's single `resume_at` when it is the only pending timer in the run; zero or multiple pending timers, or a missing `resume_at`, fail closed with `gate_identity_ambiguous` (`timer_deadline_unprovable`).
5. **Explicit keys and legacy ambiguity:** a new gate records whether its key is explicit or automatic. Literal explicit keys can be excluded from implicit candidates, but source scanning does not establish the origin of an old record: a computed key, alias, `**kwargs` or earlier implicit occurrence can produce the same old-shaped key. Unknown-origin legacy and previously migrated nodes fail closed before reuse or controlled side effects. A non-colliding explicitly named old key may bind only when the remaining identity checks succeed.

Recorded regressions: `--from-step` naming a pending gate or its upstream neighbour refuses with `pending_gate_protected`, leaving the gate `waiting_input`, every checkpoint `completed`, the epoch, status, source and audit rows unchanged, no downstream marker, and a later resume without `--from-step` approving once and completing; the same refusal protects the gate from a cascade clear triggered by a changed replay input. Direct store calls prove a `queued` gate is not approvable and gains no approval, event or audit row, a stale epoch is rejected, and an already completed committed approval is returned unchanged. A 200-character prompt prefix with a changed dynamic suffix fails closed at the reach point with no marker and the gate pending, and approves once after the condition is restored. A legacy gate whose recorded note reaches the 200-character limit fails closed when full content cannot be proven, including exact equality; short legacy prompts can resume only if their origin is independently provable. A pending timer whose script recomputes a past timestamp, and one that recomputes a later timestamp, both stay paused at the originally recorded deadline with no downstream effect; the same run completes only after the recorded deadline, and a completed timer does not pause again on replay. Legacy single-timer runs use the recorded `resume_at`; a legacy run with no deadline or with two pending timers fails closed. An old-shaped `approval:1` or `sleep:1` without an origin is preserved and refused rather than reused or adopted, including when reached by a literal explicit invocation.

Historical verification before the 2026-12-03 origin correction (isolated temporary workflow roots and HOME/XDG dirs): all four workflow test modules passed 74/74 with `-W default -W error::ResourceWarning`; the recovery module (45 tests) also passed under `python -O`; `test_remote_workflow_rpc` passed 6/6; `ruff check plugins/workflow/src plugins/workflow/tests` and `compileall` passed. Failing-before evidence: the ten regressions written before the fix failed against the pre-fix sources (7 failures, 3 errors), including `WorkflowError not raised` for the `--from-step` resume that silently completed and approved the invalidated gate. Mutation evidence per protection (restored old behavior at runtime): ignoring protected gate IDs makes both checkpoint-invalidation tests fail; returning any non-pending node from `approve_pending_gate` makes the state/epoch test fail; comparing only the 200-character prefix makes the new digest test fail; restoring the pre-change prefix match makes the truncated legacy prompt test fail; ignoring the recorded deadline makes all three timer tests fail; removing the explicit-key claims makes the legacy explicit-approval and explicit-timer tests fail, and disabling only the static source scan makes the implicit gate adopt the origin-less `approval:1` and the explicit reach fail closed. Independent integration verification repeated the 74 workflow tests and 6 RPC tests, passed the four-scenario gate probe (checkpoint-clear rejection, full-prompt mismatch, recorded timer deadline and legacy explicit key), and confirmed ruff/compileall; no install or release was performed. Remaining boundary: a workflow script is trusted Python and its direct side effects stay outside this guard. The origin-correction follow-up below supersedes the earlier dynamic-key behavior.

#### Approval-identity follow-up (2026-12-03)

Independent follow-up against the earlier committed engine disproved the broader safety conclusion above. The corrected engine now refuses the following observed cases before consuming the affected decision or running a controlled downstream side effect:

- The earlier engine reused an already completed approval checkpoint without rechecking its complete prompt or committed output: a changed file-supplied prompt ran a downstream shell under the old approval. Reuse now requires the same gate kind, full recorded identity and a committed positive approval; restoring the original prompt permits the valid replay.
- A legacy approval stores at most 200 characters. A 200-character recorded note may be either complete or a truncation, even when it equals the entire current prompt. The earlier engine approved after a longer prompt was shortened to exactly 200 characters; that boundary now fails closed without independent proof of the original content.
- The earlier engine could adopt a dynamically computed explicit legacy key at an earlier implicit gate. In the probe an already-approved explicit `approval:1` was migrated to the implicit occurrence, a shell between the occurrences ran, and only then did the later explicit reach fail. The later error does not undo that side effect. An origin-less legacy key can denote either an implicit or an explicit occurrence, and Python aliases and `**kwargs` defeat static absence checks: fail before adoption, direct reuse or side effects unless ownership can be proven; apply the same principle to timers. A literal explicit reference to an old-shaped key does not prove which earlier occurrence created it. Previously migrated origin-less nodes remain ambiguous and must not inherit decisions merely because a migration event exists. Preserve their records for inspection instead of silently approving or deleting them.
- Reusing an existing shell or timer key for an approval previously changed the node instead of rejecting the kind collision. The engine now checks kind before checkpoint invalidation or node mutation.

An isolated before/after probe confirmed that changed completed prompts, the exact 200-character boundary and computed explicit-key collisions no longer execute the downstream shell, and kind collisions preserve the original completed node. The same-source dynamic-key test uses a separately identifiable timer so rejection occurs at the ambiguous approval itself. Provenance is reread after the winning ownership claim, covering a gate inserted between the initial identity read and claim. Workflow scripts remain trusted Python: guards on Corral primitives do not sandbox arbitrary Python side effects. These product regressions are separate from the excluded legacy Corral session-ID compatibility.

### 6.5 Cross-runtime agent discovery (owner correction 2026-11-27)

Workflow discovery and guidance use the same portable Corral skill and CLI across runtimes. Do not add runtime-specific extensions, hooks, or system-prompt injection for this purpose. The existing Pi session-identity extension remains responsible for identity and session integration only; its normal installer upgrades the extension without the Workflow prompt section. Registering the shared skill does not install or update runtime extensions.

The `description` in `src/corral/skills/corral/SKILL.md` advertises Workflow and playbook reuse in runtimes that expose skill metadata. The skill body owns when to use Corral, how to find and preview a workflow, and when to require explicit authorization before launching workers. Keep this behavior in the shared skill rather than per-runtime copies. A normal review or a plain parallel request must not launch a workflow.

Verify an upgrade from the installed Pi extension and inspect a fresh default session: the shared skill remains discoverable, the extension adds no Workflow prompt section, and the CLI still supports read-only discovery and preview. Verify actual tool selection separately for each runtime claimed to support the shared path.

---

## 7. Main session list isolation and aggregated notifications

A workflow launching 20–100 child sessions must never pollute the user's daily session list or flood their devices with 30 separate completion notifications.

1. **Dual provenance binding:**
   - Primary source of truth: `workflows.sqlite3` maps every workflow-owned `keepalive_name` and canonical `runtime:native_id` to `(workflow_id, step_id, phase)`.
   - Redundant cold-scan fallback: the initial step prompt envelope embeds a compact `wf:<wf_id>:<step_id>` marker so cold scans without cache still classify workflow-owned sessions accurately.
2. **Presentation filtering:**
   - **TUI sidebar, Mac sidebar, iPhone/iPad session list:** Hide all workflow-owned sessions by default. Child sessions are opened by clicking their node inside the **Workflows** visual flowchart view.
   - **`corral list` / `corral search`:** Exclude workflow-owned sessions by default (reporting `hidden_workflow_sessions` in coverage metadata); `--include-workflow` opts in explicitly.
   - **`corral show` / `corral share`:** Continue resolving any exact `runtime:id` directly for inspection and auditing.
3. **Aggregated Workflow notifications:**
   - Suppress per-child-session Mac local notifications and iPhone APNs completion pushes for workflow-owned sessions.
   - Emit **Workflow-level** notifications only on actionable transitions:
     - `workflow.waiting_input` (names the workflow, phase, step role, and question summary; tapping opens that node directly)
     - `workflow.blocked` (e.g., all fallback targets exhausted or dirty-workspace degradation guard hit)
     - `workflow.failed` (terminal failure with failing step summary)
     - `workflow.completed` (overall summary, e.g., `24/25 succeeded, 1 collected error`, elapsed time)

---

## 8. Visual flowchart architecture (Mac-first) and remote protocol

### 8.1 Remote wire protocol (`workflow.*`)

Extend `corral remote` over the existing encrypted long-lived transport, preserving [REMOTE_KNOWLEDGE_BASE.md](../REMOTE_KNOWLEDGE_BASE.md) invariants (snapshot + cursor deltas, bounded payload size, ~2 s state freshness, lazy detail loading):

- `workflow.list` → compact list of workflow runs (`wf_id`, `name`, `status`, `active_phase`, `counts{total,queued,running,waiting,blocked,done,failed}`, `started_at`, `elapsed_ms`).
- `workflow.subscribe(wf_id, after_seq?)` → `workflow.graph.snapshot` followed by `workflow.graph.delta` events (`node.upsert`, `group.update`, `edge.add`, `workflow.status`).
  - Graph payloads carry **topology and live status metadata only** (no full transcripts, no large JSON outputs, no terminal buffers).
  - Each leaf node includes `step_id`, `kind`, `role`, `phase_id`, `group_id`, `status`, `requested_profile`, `resolved_target`, `observed_runtime`, `degraded` (bool + reason), `attempt`, `duration_ms`, `progress_note`, `session_ref`.
- `workflow.step.detail(wf_id, step_id)` → lazy fetch on node click: prompt brief, validated JSON output (with bounded preview + spill/full fetch), attempt/fallback log, worktree diff stat, error envelope.
- **Reuse existing live session streams on demand:** When the user opens a node's **Conversation** or **Live Terminal** tab, the client subscribes to `session_ref` through the existing `session.subscribe` / `input.question` / `terminal.*` (Mac `SwiftTerm`) / `screen.*` channels — zero duplicated chat or terminal plumbing.
- `workflow.control(wf_id, action, params)` → `cancel`, `resume`, `resume_from_step`, `override_target`.

### 8.2 Phase-2A (Mac first): `CorralMac` visual flowchart

Target platform: macOS 26, Swift 6, `@Observable` (per `apple/AGENTS.md`).

- **Session-anchored integration (Owner decision 2026-11-27, Option B — supersedes the top-level `Sessions | Workflows` tab and sidebar workflow section):**
  - Remove the top-level **Sessions | Workflows** toolbar segmented switcher and standalone `MacWorkflowSidebar`; keep **Sessions** as the single primary workspace axis and never inject standalone workflow rows or a `Workflows` section into `MacSidebar`.
  - `workflow_runs` persists `initiator_session_ref` (auto-captured from `CORRAL_INITIATOR_SESSION_REF` or `CORRAL_RUNTIME` + `CORRAL_SESSION_ID`; `NULL` when launched directly from terminal / cron / playbook) and exposes it in `workflow.list` / `workflow.get` payloads.
  - **Session-attached workflows only in Mac UI:** Any session that initiated 1+ workflow runs displays a compact equal-height workflow indicator in `MacSessionRow` and a quiet native **Workflow** toggle button in `MacPaneHeader`. Clicking switches that pane in-place between its conversation (Chat/Terminal) and `MacWorkflowsDetailView` (with a run picker when the session has >1 runs, and one-click return to conversation). Terminal-started runs without an `initiator_session_ref` remain accessible via `corral workflow list/status` in CLI without cluttering the Sessions sidebar.
- **DAG canvas & Inspector (unchanged core):**
  - **Center canvas (zoomable/pannable DAG):**
    - Deterministic layered layout (top-to-bottom or left-to-right Phases → step cards / fan-out clusters → barrier edges).
    - **Hybrid rendering for 120 Hz performance:** All directed edges (orthogonal/Bézier curves + subtle active-edge flow indicator) rendered in a single immediate-mode `SwiftUI.Canvas`; visible node cards rendered as lightweight native SwiftUI views inside a transformed `ZStack` with viewport culling and native macOS trackpad pan/zoom handling (`NSEvent` scroll-wheel / magnify bridge without coordinate-space drift).
    - **Collapsible Fan-Out Clusters (essential for 20–30 concurrent steps):** A `parallel()` or `pipeline()` batch renders by default as a clean compound cluster card showing aggregate counts (`18 done · 9 running · 1 waiting · 2 queued`) plus a compact color-coded status matrix sorted with `waiting_input` and `failed` items first. Clicking expands the cluster inline or drills into its nodes, keeping the macro flowchart legible at 30+ workers.
    - **Node visual anatomy:** Role title, runtime brand mark + resolved target/model badge (plus subtle fallback pill `↪ codex` if degraded), live status dot (reusing Corral attention semantics: amber waiting, green running, red failed, neutral done), elapsed time, and 1-line live `progress_note`.
  - **Right Inspector Drawer (lazy, opens on node selection):**
    - **Summary & Output tab:** Formatted structured JSON result, fallback/attempt timeline (showing requested vs resolved vs observed target), worktree diff summary, and node actions (`Resume from here`, `Retry with target...`).
    - **Conversation / Terminal tab:** Embeds `CorralMac`'s existing chat view, native question answer form, and `SwiftTerm` live terminal toggle for that node's `session_ref`.
- **Global metadata quick view (optional follow-up):** Read-only health/catalog popover showing active targets and open circuit breakers (mutations remain CLI-first until UI editing is explicitly requested).

### 8.3 Phase-2B (follow-up): iPhone / iPad and TUI

- **iPad (`apple/Shared/`):** Reuses the Mac zoomable DAG canvas + slide-over Inspector.
- **iPhone (portrait-only per owner rule):** Renders a **Vertical Flow Timeline** with collapsible fan-out cluster cards and a top **"Needs Attention"** strip surfacing `waiting_input` / `blocked` / `failed` nodes so the user can answer a blocking question in one tap using the existing iPhone chat/question screen, plus an optional pinch-zoomable overview map.
- **TUI:** Dedicated `Workflows` view (hotkey toggle) with a collapsible Unicode tree/stage rail on the left and the existing `EmbedPane` / JSON output inspector on the right.

---

## 9. Phased delivery and verification gates

| Phase | Scope | Verification Gate |
|---|---|---|
| **Phase 1: Inventory + Registry + Engine + Pure CLI (now extracted to `corral-workflow` plugin)** | **Implemented (`d084661`, `7765508`, `e414489`, extracted in `040be7d`):** Local runtime/model inventory scanner (`workflow scan`), cloud capability registry sync + bundled snapshot (`workflow registry`), user override & catalog CLI (`workflow target/profile/catalog/health/meta`, `agent-friendly-cli` compliant), shared SQLite circuit breaker & read-only dry-run router, `WorkflowEngine` (single-process `asyncio`, Python 6 primitives, SQLite WAL v2 input-bound checkpoints, `cwd`/script-snapshot `resume`, process-group `cancel` propagation & late-overwrite guard, plugin-isolated `--detach` via `-m corral_workflow`), `workflow finish/schema/log` Worker CLI, git `worktree` isolation, Playbook library & opt-in thin skill export (`playbook *` + `script`), `hidden-sessions.sqlite3` + marker main-session-list hiding, shared `corral` Skill discovery. | 1. **Passed:** `compileall`, `ruff check plugins/workflow/src plugins/workflow/tests`, `plugins/workflow/tests/test_workflow.py` (19/19 with `-W default -W error::ResourceWarning`), including `--detach` `-m corral_workflow` + `cancel` regression and `state_bridge.fetch_model_aliases()` `HTTPError` cleanup.<br>2. **Passed (plugin-split default path & zero-hint blind routing):** Uninstalled (`XDG_CONFIG_HOME` empty → exit `3` `plugin_not_installed` / `not_found`, zero DB/worker side effects); installed (`corral plugin list`, `describe workflow`, `workflow playbook list`, `catalog --compact`, `run --dry-run` with circuit-breaker invariance); zero-hint blind routing (prompts omitting `Corral`/`workflow`/`playbook`/`dry-run`) passed 9/9 across fresh default **Pi**, **Codex**, and **OpenCode** sessions (Case A multi-stage pipeline planning & reuse inventory, Case B historical run inspection, Case C negative plain parallel bug check without triggering workflow; local Claude Code CLI unauthenticated `Not logged in`, Cursor/Antigravity not yet separately tested).<br>3. **Passed (live dual-runtime execution `wf_94a6dcb289a3`):** `shell` + `parallel` across `pi` (`pin:pi:default`) and `codex` (`codex-gpt-6.2-sol` via `capability="code-review", exclude_runtimes=["pi"]`), both submitting schema-valid JSON via `corral workflow finish` in 50.5 s; `corral list` hid both child sessions (`hidden_sessions=2`, visible via `--include-hidden`); zero leaked tmux panes; `corral workflow resume --use-saved-script` replayed checkpoints in 0.183 s. |
| **Phase 2A: Remote protocol + `CorralMac` visual flowchart (Implemented 2026-11-27)** | Generic `PluginRpcManager` stdio bridge (`corral-workflow --rpc-stdio`) + `corral remote` `workflow.*` RPCs & aggregated `workflows`/`workflow:<id>` delta notifications; `HostWorkflowCache`, `WorkflowGraphLayout` (topological phase ordering + collapsible >=4 fan-out clusters), `CorralMac` **Sessions \| Workflows** switch, hybrid `Canvas`+`ZStack` DAG canvas, and lazy Inspector (metadata, bounded output, session handoff, resume-from-step). | 1. **Verified**: `plugins/workflow` (`19/19`) & `test_remote_workflow_rpc` + `test_remote_service` (`77/77`, `-W error::ResourceWarning`), `ruff check` (`0` errors).<br>2. **Verified**: `apple/` `swift test` (`578` XCTest + `22` Swift Testing incl. `4/4` `WorkflowGraphLayoutTests`), `check_localizations.py` (`873/873` `en + zh-Hans`), Release `CorralMac` + Debug `Corral` iOS Simulator builds (`BUILD SUCCEEDED`, zero warnings in Phase 2A files).<br>3. **Verified**: `winshot.py capture --wake` pixel inspection on live `-CorralInspectWorkflows` (`wf_94a6dcb289a3`, `1156×746`) & `-CorralInspectWorkflowsDemo` (`1180×760`, 24-node prioritized matrix, `waiting_input`, `failed`, Inspector drawer), zero child sessions in `corral list --limit 200`, and Developer ID Release (`1.0.5 (199)`) installed to `/Applications/Corral.app` with `client_diag.py verify` reporting `connection: ready`, `dataAttached: true`, `confirmsDataHello: true`. |
| **Phase 2.5: Lightweight Multi-Day Durability & In-Node Session Resume (Owner approved 2026-11-28)** | Single-machine lightweight durability without external daemons or deterministic replay frameworks:<br>1. **6-state run model + `run_epoch` fencing:** `running`, `paused`, `interrupted`, `completed`, `failed`, `cancelled`; monotonic `run_epoch` incremented on start/resume and fenced on run/node updates (`WHERE wf_id = ? AND run_epoch = ?`) to block stale writers.<br>2. **`heartbeat_at` + lazy interrupt reconciliation:** Engine updates `heartbeat_at` every 30 s; read/RPC paths mark dead-owner `running` runs as `interrupted` (human clicks Resume by default, avoiding blind side-effect restarts).<br>3. **Zero-process `paused` waits & `deadline_at` guardrail:** `wait_for_approval(prompt, step_key=...)` and `sleep_until(ts, step_key=...)` persist `paused` (`pause_reason`, `resume_at`) and exit with 0 MB idle RAM; optional `deadline_at` pauses long runs before runaway quota burn.<br>4. **In-node agent session resume & cross-runtime handoff:** On resume of an uncommitted `running`/`interrupted`/`waiting_input` agent node with an existing `session_ref`, healthy same-runtime targets resume the native session in-place (preserving context & `worktree_path`) with a continuation prompt; degraded/switched runtimes generate a `corral context` handoff package into the same worktree; failed retries or `--fresh` start a clean session. | Unit + integration tests covering schema v4 migration, `run_epoch` stale-write rejection, dead-PID `interrupted` reconciliation, `wait_for_approval` / `sleep_until` zero-process pause + resume, `deadline_at` pause, same-runtime in-node session resume, cross-runtime handoff fallback, and `--fresh` clean retry (`-W error::ResourceWarning`, `ruff check`, Apple `swift test` + `check_localizations.py`). |
| **Phase 2B: iPhone / iPad + TUI views** | Shared `apple/Shared/` workflow store extended to iPhone portrait vertical flow timeline + APNs workflow notifications; TUI `Workflows` view. | Real-device iPhone install (`ios-deliver`) + real TUI visual inspection; zero workflow sessions leaking into main lists across all three clients. |
| **Phase 3: First-class Worktree automation & Built-in Playbooks** | Automated `workspace="worktree"` creation, dirty-tree protection, diff/merge helpers, and 3–4 curated cross-runtime playbooks (cross-model PR review, bulk audit + disprove, TDD repair loop, multi-angle RCA). | Parallel mutating worktree workflow leaves main working tree untouched; fresh independent agent discovers catalog + runs workflow using only CLI `--help` / Skill. |

---

## 10. References

### Local authorities
- [Agent session delegation](AGENT_SESSION_DELEGATION_DESIGN.md)
- [Memory budgets](MEMORY_OPTIMIZATION_DESIGN.md)
- [Remote protocol](../REMOTE_KNOWLEDGE_BASE.md)
- [Agent CLI skill](../SKILL.md)
- [Web Task Butler](WEB_TASK_BUTLER_DESIGN.md)
- `~/Codes/AgentSessionControl/docs/DESIGN.md`, `~/Codes/AgentSessionControl/docs/CONTRACT.md`, `~/Codes/AgentSessionControl/src/agent_session_control/besteffort.py`

### External research consulted (2026-11-27)
- Claude Code Dynamic Workflows (`agent`/`parallel`/`pipeline`/`schema`, `ultracode`) and programmatic tool calling: [Claude Code headless docs](https://code.claude.com/docs/en/headless), [Anthropic engineering](https://www.anthropic.com/engineering/writing-tools-for-agents)
- Capability-based routing, circuit breakers, and 429/quota fallback chains: [LiteLLM](https://docs.litellm.ai/), [Bifrost / Maxim AI](https://www.getmaxim.ai/), [Cloudflare Agents / Code Mode](https://developers.cloudflare.com/agents/)
- Durable local/SQLite execution and dynamic execution-graph visualization (LangGraph Studio, Mastra, DBOS, Temporal): [LangGraph](https://www.langchain.com/langgraph), [Mastra](https://mastra.ai/), [DBOS](https://www.dbos.dev/), [Temporal](https://temporal.io/)
- Agent-friendly CLI standards: [clig.dev](https://clig.dev/), [Writing effective tools for AI agents (Anthropic)](https://www.anthropic.com/engineering/writing-tools-for-agents)
