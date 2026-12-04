# Agent session delegation

Status: implemented on 2026-10-20; release acceptance recorded below.
Expanded research includes fresh-session creation, explicit model selection and
the [bundled skill distribution contract](BUNDLED_AGENT_SKILLS_DESIGN.md).
The owner requested research first, followed by development using `agent-friendly-cli`.
The outcome below is adopted. The shipped command authority is `corral describe run submit` and
`corral describe run create`;
the baseline findings below describe the pre-control 0.24.335 release.

## Reusable control extraction and ACP (owner-approved 2026-10-30)

The owner authorized parallel OpenCode implementation of a standalone reusable
session-control library, Corral consumption of that library, and an ACP-facing
adapter based on existing control capabilities, with sufficient automated and
real-path tests. This is implementation authorization, not an ACP-only research
exercise. The initial independent repository is `~/Codes/AgentSessionControl`;
its `AGENTS.md`, `docs/DESIGN.md`, and `docs/CONTRACT.md` own the host-neutral
implementation and public contract.

Generic launch/resume plans, verified terminal input, cancellation/lifecycle,
operation storage, idempotency, supervision and evidence correlation move to the
independent control layer. Corral retains target-selection and handoff policy,
managed identity/claim integration, user defaults, UI/layout, notifications,
transport/pairing and product-specific adapters. Native history interpretation
remains exclusively SessKit-owned. Neither shared library may import Corral.
Corral must consume the extracted implementation rather than retaining a second
parser, controller or executor. Staged migration must preserve published CLI
contracts and installed hosting behavior; unfinished migration is not acceptance.

The former prohibition on ACP in the October 20 design is superseded only for
this new outward-facing, optional protocol adapter. Corral's ordinary control
path is not being silently rerouted through vendor ACP/SDK backends. Reuse the
existing hosted-terminal path and launch arguments, and expose unsupported
operations honestly. The library must work without Corral configuration, remote
pairing, Textual, a relay, or an automatically started network listener.

Protocol roles, baseline/optional capability semantics, released schema versus
SDK coverage and controller-adapter obligations are owned by the shared
[ACP guide](~/.config/agentsync/docs/ACP_KNOWLEDGE_BASE.md#released-schema-and-sdk-coverage).
The library's `docs/ACP.md` owns the selected `schema-v1.27.0` / Python SDK
0.12.1 baseline, runtime matrix and actual acceptance limits; these version
choices are not proof of complete backend conformance.

Acceptance includes public API and JSON CLI behavior, a real ACP stdio client,
latest-schema compatibility, prompt/update/finality ordering, cancellation,
optional capability honesty, resource links and session MCP configuration,
reconnect/recovery without uncertain replay, cross-process input ownership,
clean installation and a consumer outside Corral. Supported runtime/profile
coverage must be explicit, including unavailable login/quota/platform paths.
No real user history or active hosted session may be mutated for tests.

Extraction acceptance remains pending: focused shared-core/control regressions
and reviewed wrapper delegation do not establish a complete installed host,
versioned dependency handoff or full ACP runtime pass. Preserve the current
worker/review evidence under the task's private development directory and the
active TASKBOARD; do not convert source-level fixes or ended worker runs into
release claims. Public protocol `resource_link` and lossless message/tool-result
paths must not inherit Corral's bounded query projections. Legacy store location,
markers, actor and supervisor identity remain compatibility obligations.

Reusable ownership, recovery and reader-lifetime remedies are in the
[session integration guide](~/.config/agentsync/docs/AGENT_SESSION_INTEGRATION_GUIDE.md#controlled-execution-ownership-and-recovery);
fixture confidentiality and failure/skip classification are in the
[workspace environment guide](~/.config/agentsync/docs/AGENT_WORKSPACE_ENVIRONMENT_GUIDE.md#secret-safe-fixtures-and-external-run-limits).

### Terminal input convergence (2026-12-02, owner-confirmed slice)

The shared library's verified terminal input is now the actual production
injection path; Corral no longer keeps a second tmux-input implementation.
Scope was deliberately limited to generic terminal mechanics — no UI, relay,
viewer, menu, naming or protocol change.

| Concern | Owner after this slice |
|---|---|
| Paste, key send, injection-result classification (certain / uncertain / possibly delivered), tri-state liveness, per-pane cross-process input lock, per-call paste buffers | `agent_session_control.terminal` (single implementation) |
| Corral's socket/naming, 1.5 s interactive call budget, existing pane lock file path | `src/corral/embed_terminal.py` (`ServerBinding` client attachment) |
| Control-channel fast path, navigation cancellation, exit-capture buffers, composer/dialog guards, runtime-specific delivery (opencode API steer, antigravity checks), dead-binding resume policy, receipts, relay/viewer | Corral (unchanged) |

The library gained one host-facing seam so this did not become a fork:
`terminal.ServerBinding(socket, call_timeout, lock_path)` binds to the
server Corral already owns instead of deriving an `asc-*` one, keeps the
keystroke-path latency budget, and reuses Corral's existing per-pane lock
file so an in-place upgrade never splits the lock namespace with a still
running older build. It fabricates no ownership record and never adopts or
kills Corral's panes. Consumed as the published immutable wheel
`v0.1.5` (sha256 `5d06e6ad0207646f953d2c32fbe84d79c12947085d09fb5360995bca6cabbba4`),
pinned in `scripts/control_dep.py` and `pyproject.toml`; no path or editable
dependency.

Deliberate behavior deltas, all from the shared implementation's verified
rules: paste text travels through `load-buffer -` on stdin (it no longer
appears in the process argv of each paste), and an authoritative
"server gone" reply reads as `dead` rather than `unknown` (timeouts, missing
tmux and unparseable failures stay `unknown`, and only certain failures such
as `pane_gone` may trigger same-conversation resume).

Verification: the library gate (Ruff, Pyrefly, full pytest, packaging and
clean installs) with a real tmux server created outside the library and
driven through the binding; Corral's `scripts/ci-test.py` (Ruff plus the
complete unittest suite); and a real isolated-tmux smoke of the production
path — paste plus submit reaching a disposable echo agent, two concurrent
pastes landing intact, a dead pane classified as certain `pane_gone`, a
paste timeout classified uncertain, and the tri-state liveness sequence
(alive, session gone, server gone, timeout, no tmux). No user-hosted session
was read, attached to or stopped.

Known remaining duplication, intentionally outside this slice: the
dialog/composer guards and runtime delivery policy stay in Corral; a later
slice may converge the generic parts once their product rules are settled.

## 1. Requested outcome and ownership

An agent reviewing code must be able to find the historical session responsible for
a feature, inspect enough evidence to select it, send a repair brief to that exact
session, resume it when stopped, and observe the resulting work and final response.
The calling agent must survive disconnection/restart without losing the operation
or accidentally issuing the repair twice. A question from the target must be
observable and answerable through the same workflow.

The owner's additional requirement on 2026-10-20 makes historical discovery
optional: a caller can also create a fresh session, explicitly select one of the
five supported runtimes and optionally a model, supply its initial requirement,
and observe execution and results through the same run contract. Fresh creation
does not require or fabricate a source session. Both entry paths are first-class
Corral middleware capabilities; neither depends on runtime-native agent teams,
subagents, messaging, background-session managers or orchestration APIs.

Historical owner clarification (2026-10-20): control must be decoupled from the
coding agents and originally lived in the Corral middle layer, using hosted input
and SessKit observation rather than Claude peer messaging or vendor-specific
orchestration. The October 30 authorization above supersedes that implementation
ownership: generic control/queue/state/correlation moves to the independent
library, with an optional outward ACP adapter. Corral's ordinary path keeps its
host integration and does not silently switch to vendor ACP/SDK execution.

This requirement supersedes the former product-wide ban on agent-driven session
control. Existing query commands remain queries; generating a continuation plan
does not authorize its automatic execution. Do not silently add execution to
`search`, `show`, `context`, or `plan continue`.

Corral owns target selection, launch/resume/handoff and permission policy,
managed-host integration and result presentation. The independent control
library owns the extracted generic mechanisms and audit/supervision; Corral
consumes them through explicit adapters. SessKit owns native history
interpretation, incremental readers, typed events, turns and outcome evidence.
The current dependency already supplies the reusable reading primitives; this
feature does not by itself justify a SessKit change.
Any demonstrated missing native evidence must be fixed upstream, released and pinned.

Native resume preserves the runtime's stored conversation, subject to its own
compaction and configuration. It does not restore process memory or guarantee the
same model/account, unchanged files, or a correct repair. Return the actual runtime,
model when observable, project and source evidence; the caller still reviews the work.

Explicit model selection is caller-owned. An omitted model inherits the runtime's
configuration. A supplied model is scoped to that requested fresh launch, never
written into global runtime defaults or silently replaced with Corral's choice.
Record requested and observed model separately; a successful process launch does
not establish the model actually used. This extends the former direct-launch-only
exception to the owner's default-model rule.

Shared interpretation constraints remain in the
[session integration guide](~/.config/agentsync/docs/AGENT_SESSION_INTEGRATION_GUIDE.md).
The [existing butler design](WEB_TASK_BUTLER_DESIGN.md) is an adjacent consumer,
not authorization to build its editor, coordinator, task board or scheduling policy here.

## 2. Verified baseline

Source: CLI `001aec1108a049069a1f2095d13927b4a179b03d`, version 0.24.335.
The active absolute CLI entry also reported 0.24.335 from its pipx installation.
The checkout doctor reported ready, no blockers and no warnings. Its explicit
`behavior_verified:false` was preserved; readiness is not product acceptance.

| Installed tool | Version observed | Probe scope |
|---|---|---|
| Claude Code | 2.1.304 | Version and help; no model request |
| Codex | 0.163.0 | Version and app-server help |
| OpenCode | 2.0.32 | Version, run and V2 serve help |
| Cursor Agent | 2026.10.18-ea085cb | Version, print/resume, persist and ACP help |
| Pi | 1.3.0, `@earendil-works/pi-coding-agent` | Version, help and installed RPC documentation |
| tmux | 3.8 | Version only |
| SessKit | 0.2.14 | Actual checkout-environment package, not the library checkout |

### Existing CLI and underlying mechanisms

| Requirement | Current implementation and evidence | Gap for this workflow |
|---|---|---|
| Keyword discovery | `agent_api.cmd_search`; metadata search, then conversation text with `--deep`; AND keywords, relevance ranking and coverage counts | Bounded scan, default 50 per runtime; not all historical content; no CLI search project/date filters or continuation cursor |
| Inspect candidate | `show`, `share`, `context`; unique `runtime:id`, prefix ambiguity errors, transcript export | No control-version token or actionable control capabilities; title similarity does not prove authorship |
| Resume with new instruction | `plan continue` returns safe argv/cwd; Claude, Codex, OpenCode and Cursor generated plans in actual read-only probes | External execution only; no operation/supervision; Pi returned `not_resumable` because it inherits the unsupported base method |
| Reuse a running target | `live`, `keepalive`, `pid`, `attention` are visible | No agent CLI dispatch command; a live hosted Codex still received a successful external continuation plan |
| Resume and inject | `remote.sessions.SessionHub.send_text`, `resume_session`, dead-pane recovery, startup/composer checks | Internal to the remote service; not an agent command or durable task execution contract |
| Create a fresh target | `SessionHub.new_session` → runtime `build_new_session_plan` → `_host`; registers a provisional hosted identity before native history exists | No agent CLI create-and-submit transaction, per-run model option, or durable creation receipt |
| Reconcile input | `CommandReceiptStore`, `RemoteService._run_receipted_input`; persistent command IDs, digest mismatch rejection, ambiguous dispatch on restart | A delivery receipt ends at input delivery, not at model consumption, execution or completion |
| Observe changes | Remote subscriptions plus SessKit typed activity and incremental readers | Agent CLI has only snapshots; no operation-bound cursor, bounded wait, durable event stream or result retrieval |
| Establish repair success | Transcript and tool records can supply evidence | A completed turn or a worker saying “fixed” does not prove a P0 repair passed its acceptance criteria |

Relevant source anchors: `src/corral/agent_api.py` (`cmd_search`, `session_payload`,
`cmd_plan_continue`); `src/corral/runtime/{base,claude,codex,opencode,cursor,pi}.py`;
`src/corral/remote/{sessions,service,command_receipts}.py`; `src/corral/codex_proxy.py`.

### Search limitations that matter

1. `--deep` searches `ConversationMessage.text`, not tool arguments/results or
   thinking. A file/function mentioned only in a patch or shell command can be missed.
   `share` exposes those records, but is not itself a search engine.
2. `--limit` is scan depth per runtime; `--top` is returned result count. A no-hit
   probe with `--limit 1` reported `scanned:6`, `returned:0`,
   `potentially_limited:true`; it did not establish the absence of relevant history.
3. Discovery depth and later reference resolution differ: search can find an old
   session under a large limit while `show`/`plan continue` default to 200. Writes
   need an exact verified native locator, not another shallow recency scan.
4. Project directories that no longer exist are filtered by the existing resume
   listing contract. Missing project/history must be explicit, never default to the
   caller's cwd or start a blank replacement conversation.
5. The TUI/remote `ConversationIndex` already persists normalized conversation
   entries and returns matching lines. Reuse its reading/cache mechanisms where
   compatible, but preserve the CLI's published relevance ordering and coverage.
   It is not a SQLite FTS engine and currently indexes conversation text only.
6. The all-runtime CLI probe included dormant Kimi in coverage metadata. New control
   discovery must enforce the five-runtime product allowlist; do not expose dormant
   execution. This is a recorded discovery gap, not a fix made by this research.

### Delivery semantics must stay honest

The current remote contract deliberately defines delivery as successful preflight,
terminal injection and a surviving pane. Native history may be delayed for busy
agents. This owner decision is recorded in `verify_text_injected` and the
[remote knowledge base](../REMOTE_KNOWLEDGE_BASE.md); do not silently strengthen
or change the existing mobile receipt's meaning.

The September butler experiments' “history-confirmed delivery” is historical
research, not today's input receipt definition. A new operation should expose
`accepted`, `input_submitted`, `native_recorded` and correlated execution evidence
separately. Here `native_recorded` means SessKit observed the persisted input,
not that Corral called a vendor API. Missing evidence stays unknown. Composer disappearance improves the
terminal path but does not prove that the intended model turn completed.

## 3. Runtime research and reusable references

The chosen transport is Corral's existing hosted terminal input path, shared by
all five runtimes. Queueing and supervision live in Corral. History observation
and finality interpretation live in SessKit. No per-vendor live-control backend,
message bus, SDK, API broker or new agent plugin is proposed for this capability.

| Runtime | Corral integration direction | Adapter/evidence boundary |
|---|---|---|
| Claude | Existing hosted terminal, paste/submit and resume plan | Preserve existing composer/startup handling and full conversation identity. Do not route through Claude peer messaging or background-agent management. |
| Codex | Existing hosted terminal and exact session claim; ordinary resume plan | Reuse the current hosting wrapper as-is. Do not extend its private app-server proxy into an Agent-control API broker. |
| OpenCode | Existing hosted terminal, paste/submit and resume plan | Preserve session identity and composer verification; do not call the vendor HTTP API for input/queueing/observation. |
| Cursor | Existing hosted terminal, paste/submit and resume plan | Its input behavior differs while busy. Keep only proven key/readiness differences in the adapter; do not introduce ACP or SDK execution. |
| Pi | Existing hosted terminal, paste/submit and resume plan | The missing `plan continue` override is not a blocker for a controller that already resumes through `build_resume_plan`. No RPC-mode dependency or additional control extension. |

Vendor mechanisms were researched to understand limitations, then excluded from
the architecture by the owner's clarification. Findings remain useful background:
Claude's peer messaging/inbound controls are vendor-owned; Codex has native turn
IDs; OpenCode's installed V2 API differs from its older server docs; Cursor ACP
loading is not an arbitrary TUI attach; Pi distinguishes low-level `agent_end`
from settled execution. These facts do not make those interfaces product
dependencies. Equivalent native-history interpretation belongs in SessKit when
the recorded evidence exists; otherwise Corral must report limited/unknown evidence.

Primary sources checked:

- [Claude programmatic execution](https://code.claude.com/docs/en/headless),
  [cross-session messaging](https://code.claude.com/docs/en/cross-session-messaging),
  [agent view](https://code.claude.com/docs/en/agent-view).
- [Codex App Server](https://learn.chatgpt.com/docs/app-server).
- OpenCode V2 tag `v2.0.32`, commit `843a6c514e606b436a7fe713422ace0a93ad3d61`:
  [OpenAPI](https://github.com/anomalyco/opencode/blob/v2.0.32/packages/protocol/openapi.json),
  [actual prompt handler](https://github.com/anomalyco/opencode/blob/v2.0.32/packages/server/src/handlers/session.ts#L308).
- [Cursor ACP](https://cursor.com/docs/cli/acp) and
  [headless CLI](https://cursor.com/docs/cli/headless).
- [Pi RPC](https://github.com/earendil-works/pi/blob/73f8de80bc87021375f8b525292ac07492253002/packages/coding-agent/docs/rpc.md)
  and `packages/coding-agent/src/modes/rpc/rpc-mode.ts` at the same inspected commit.

### Reference implementations actually inspected

| Reference / source snapshot | Reuse conceptually | Do not copy |
|---|---|---|
| [coder/agentapi](https://github.com/coder/agentapi/tree/7c468d5b25ec9d3d76c41313cf4e08904ff5968d), `lib/screentracker/pty_conversation.go`: `Send`, `sendMessage`, `isScreenStableLocked` | Historical reference for one controlled input queue, explicit readiness, status/events surface | Archived/deprecated upstream, not a new dependency; screen stability as business completion; a second terminal parser beside SessKit |
| [claude-session-driver](https://github.com/obra/claude-session-driver/tree/319bb0fe2960ba8f3a7eff2f786f9c57e284eecc), `src/commands/{converse,wait-for-turn}.ts` | Capture a pre-send event boundary, then await and collect a new reply | Waiting for any later stop/session_end without exact operation correlation; returning partial text with success after its finality check expires |
| Existing Corral remote receipts and recovery | Digest identity, durable intent before injection, rejection vs uncertainty, target input serialization, startup/composer safeguards | Constructing a fake paired device, enabling relay for local CLI control, using per-process receipt locks as cross-process ownership |
| SessKit 0.2.14, actual installed library | Typed events, turns/outcomes, provenance, incremental readers and generation reset | Re-parsing native JSONL/SQLite in the CLI; equating inferred completion with a native guarantee |

## 4. Proposed agent-facing contract

Keep existing discovery commands and add one `run` command family. A run means
one requested delegation with its messages and runtime attempts, not a permanent
business task. The caller owns prioritization, semantic task splitting and repair
acceptance. Store a caller task reference when supplied, without implementing a
second task-management product.

```text
corral search <keywords...> --deep --cwd <project> --top 5
corral show <runtime:id> --messages 12
corral run submit <runtime:id> --prompt-file <brief> --if-version <token> --idempotency-key <key> --dry-run
corral run submit <runtime:id> --prompt-file <brief> --if-version <token> --idempotency-key <key>
corral run create --runtime <runtime> --cwd <project> --model <model-id> --prompt-file <brief> --idempotency-key <key> --dry-run
corral run create --runtime <runtime> --cwd <project> --model <model-id> --prompt-file <brief> --idempotency-key <key>
corral run status <run-id> [<run-id> ...]
corral run events <run-id> --after <cursor> --limit 50
corral run wait <run-id> --timeout 30
corral run result <run-id>
```

These examples are a proposal, including `search --cwd`; they must not be copied
as instructions for the current release. Additional write verbs are
`run message` (steer or answer an identified pending question) and
`run interrupt` (cancel only the correlated active turn). Both require a fresh
run version and a message/operation idempotency key. Do not expose generic shell
execution, arbitrary PID kill, native slash-command injection or history deletion.

### Fresh creation and model selection

`run create` and `run submit` have different target preconditions but return the
same run handle, state axes, events and result shape. Creation requires an explicit
runtime and project; `--model` is optional. No old-session fingerprint is required
for a create, but an idempotency key binds the immutable creation specification,
including runtime, cwd, explicit model and initial brief. Retrying the same
request must return the same creation attempt, not another agent process.

Persist intent and allocate Corral's hosted identity before launching. Keep
`run_id`, hosted identity and native session identity separate. Native identity
may arrive only after the first prompt; bind it using the existing managed
identity/claim machinery, never by newest file, title, cwd or timestamps alone.
Return the durable run during `starting`, even before a native session reference
is available. A crash after launch but before registration must reconcile the
original hosted identity; uncertain ownership cannot authorize a second launch.
Verify startup and requested model before initial input where the runtime exposes
that evidence. Record unresolved identity/model checks explicitly; do not claim
model compliance from argv alone. An explicit model mismatch must not become a
successful execution under a different model.

Keep model selection in the runtime adapter: ordinary launch flags or a verified,
session-scoped terminal interaction. No vendor control API, permanent config edit,
copied credential, automatic account switch or hard-coded model ranking. A model
catalog is discovery evidence, not proof of entitlement or actual selection.
Expose requested identifier, resolved identifier when known, evidence source,
observation time and selection capability. Reject ambiguous fuzzy selections.
Unresolved/unsupported selection must return an actionable limitation, never
ignore `--model` or fall back to another model. Preserve runtime defaults when the
flag is absent; don't restart an already running historical target to change it.

The 2026-10-20 help probes confirmed launch `--model` for installed Claude, Codex,
Cursor and Pi (Pi also supports provider-qualified identifiers). **OpenCode
2.0.32 is a concrete compatibility gap:** its installed root help and inspected
root command schema have no `--model`, while its public CLI page still documents
one. A separate `opencode mini --help` probe does expose `--model`; it is a
candidate ordinary interactive CLI entry, not proof of equivalence to Corral's
existing hosted mode (readiness, identity, permissions and resume need acceptance).
The full TUI also has model-selection state, but that does not establish a
supported root flag or a non-persistent selection path. Verify a suitable ordinary
launch/terminal path before advertising this capability; don't use its HTTP API
to conceal the gap. Sources: [Claude CLI](https://code.claude.com/docs/en/cli-reference),
[Codex CLI](https://learn.chatgpt.com/docs/developer-commands),
[Cursor CLI](https://cursor.com/docs/cli/reference/parameters),
[OpenCode CLI](https://opencode.ai/docs/cli/) and inspected OpenCode tag `v2.0.32`
`packages/cli/src/commands/{commands.ts,handlers/default.ts}`.

### Target and search contract

- Add exact project/date/runtime filtering, explicit `--scope conversation|activity`,
  paged coverage and matching evidence. Activity scope includes normalized tool
  records; large tool results are searched incrementally, not dumped into stdout.
  Decide index size/latency from measured histories before selecting a new engine.
- Return full `session_ref`, exact source locator, cwd, match excerpts/roles,
  control capability/evidence and a version token. Keep title/recency as retrieval
  evidence, never as proof that the session authored a feature.
- Report current repository identity, HEAD and a bounded dirty-workspace summary
  when available, so the brief can distinguish historical assumptions from today's
  code. Never clean, check out, stash or reset the workspace to recreate old context.
- One search hit never triggers a write. The caller resolves semantic ambiguity;
  the CLI blocks ambiguous identities and unsafe ownership automatically.
- Keep the five active runtimes. Do not expand support as part of this feature.

### Submit and lifecycle contract

1. A stopped session is resumed through the existing adapter under the same
   runtime/session identity and valid original project. A live hosted session
   reuses its Corral-owned terminal. A live external session without that terminal
   returns `external_session` with a useful next command and can be resumed once
   its original owner ends; do not switch to vendor messaging or spawn a duplicate.
   A timeout means unknown liveness, never stopped.
2. Proposed default for a busy target: queue after the active work; explicit
   `--on-busy steer` changes the active direction, and `reject` makes the caller
   decide. Phone sends keep their existing steering semantics. Never pretend
   queue and steer are equivalent when an adapter lacks one capability.
   Corral holds queued briefs itself and dispatches only on positive readiness
   evidence. Mid-turn delivery uses the existing terminal path; report the actual
   observed disposition and never promise that it interrupts a running tool or
   that a vendor consumes it immediately. Uncertain readiness keeps the brief
   queued or returns a bounded status, rather than relying on a quiet screen.
3. Existing unanswered permission/question dialogs are not idle task inputs.
   Surface `waiting_input` with the exact interaction identity; a new repair brief
   cannot accidentally approve a permission or answer an unrelated question.
4. Return promptly with a durable `run_id`; execution and observation continue
   after the invoking CLI exits. Explicit bounded waits never cancel the worker
   on timeout or Ctrl+C. A separate authenticated interrupt targets only that run.
5. Same actor + idempotency key + immutable target/input/mode returns the original
   run. Same key with a different payload returns conflict. After uncertain paid
   dispatch, reconcile native evidence; never automatically resubmit.
6. Record caller, target, source generation, baseline event position, native
   message/turn identifiers when available, runtime attempt identity and delivered
   evidence. A later unrelated message must not satisfy this run's completion.
   Terminal-path correlation: append to the submitted brief a compact,
   visible Corral run/message identity and keep the original brief verbatim inside
   that envelope. Match only a new normalized user event after the captured
   baseline in the expected generation. Quoted markers in assistant/tool output
   are not delivery evidence. If the runtime has not persisted that input yet,
   expose submitted-but-unobserved rather than inventing a turn association.
7. When human/other-agent input overlaps and native evidence cannot separate its
   result, expose mixed attribution/unknown, not an exclusive result. Initial
   implementation should serialize independent delegated runs per session while
   allowing explicit steering messages within the current run. Do not lock an
   entire repository merely because independent tasks share its working tree.
8. Detect self-targeting and caller-chain cycles when caller identity is known;
   apply bounded queue/capacity limits. Do not claim complete cycle detection for
   unmanaged callers without ancestry evidence.

### State, events and results

Keep three independent observations rather than a single misleading status:

| Axis | Proposed fields / states |
|---|---|
| Delivery | `accepted`, `dispatching`, `input_submitted`, `native_recorded`, `rejected`, `unknown`; evidence origin and observed-at time |
| Execution | `queued`, `starting`, `running`, `waiting_input`, `completed`, `failed`, `interrupted`, `unknown` |
| Acceptance | `unverified` by default; caller-owned acceptance evidence, not inferred from assistant prose |

`completed` means the correlated runtime work ended normally. It never means the
bug is fixed. Return the response and normalized tools/errors for the relevant
range, native IDs, evidence confidence, observed model, recorded usage if present,
started/finished timestamps and elapsed time. Missing usage/cost stays null; no
estimate is presented as actual billing. A result command can successfully return
a known failed run; `ok` describes the query, `execution.state` describes the work.

A terminal run remains terminal. A repair follow-up starts a new run on the same
session and can reference its predecessor; it does not reopen the old run or
replace its result. Answers/steering within an active run remain messages of that
run. Preserve separate identities for caller, session, run, delivery message and
launch attempt. A single session status cannot substitute for all of them.

Events include state changes, message/tool summaries, output, questions, errors,
correlation and final response, with `seq` plus a generation-aware opaque cursor.
Read only new events by default. Optional follow mode uses explicitly advertised
JSONL records, bounded buffering and an idle deadline. A missing retained cursor
returns a resync requirement with a snapshot path, never silent event loss.
Subscription/cursor setup precedes dispatch so very fast completion cannot be missed.

`wait` returns on completion, failure, interruption or required input. A wait
deadline is an exit-6 `wait_timeout`, with the same run ID and status next command;
it is not an execution failure. Event reads/status must remain available after
controller restart even when the underlying runtime is temporarily unreachable.

For several runs, provide one bounded wait over a selected set, returning on the
first actionable change (`waiting_input`, failure or terminal outcome). Avoid one
poll loop per worker. Events should be persisted before publication; if durable
storage fails, report degraded/unavailable observation rather than acknowledge a
durable cursor that exists only in memory. Report observer heartbeat, last runtime
output and last normalized progress separately. A healthy observer and a quiet
terminal prove neither model progress nor a hung worker. A caller may detach and
later resume from the cursor without stopping the target. Automatic wake-up of a
caller, if added, must use Corral's own controlled delivery with deduplication and
cycle bounds, not a runtime-native notification tool; it is not a prerequisite for
bounded wait/events/result.

## 5. Proposed architecture and durability

Implementation slice (2026-10-20): use detached local supervisors per run, with
SQLite intent/events/audit and process-owned per-run/per-target advisory locks.
This provides the local controller responsibilities without adding a listening
socket or enabling the remote daemon. Explicit recovery reacquires ownership and
observes recorded work; it never replays a possibly submitted prompt. Reuse
SessionHub's library control methods, independent of remote transport. Read-only
status/events/result/describe never start a supervisor or repair state.

```mermaid
flowchart LR
    A[Agent CLI] --> B[Local controller]
    C[Existing remote service] --> D[Shared session control]
    B --> D
    B --> E[Operation and audit store]
    D --> F[Existing hosting and terminal input]
    F --> G[Five coding runtimes]
    G --> H[SessKit readers and outcomes]
    H --> B
    B --> I[Status, events and correlated results]
```

Extract a bounded shared session-control core from the remote hub; do not create
a second implementation of resume, paste or recovery. Keep `agent_api.py` and
bootstrap's fast paths lightweight. A local controller is independent of remote
pairing, relay enablement, network access and optional cryptography packages.
Reuse a compatible existing controller if discovered; otherwise start one local
owner on demand through a private Unix socket on supported macOS/Linux systems.
Version-mismatched clients fail with upgrade guidance rather than modifying state
through an incompatible running controller.

Store durable run/messages/events and append-only audit records under
`XDG_CONFIG_HOME/corral/control/` (default `~/.config/corral/control/`). Use SQLite
transactions for intent, state transitions and actor/action/target/timestamp audit
rows together. Private runtime sockets and state are restricted to the current OS
user; configure actors/tenants explicitly for any future service exposure. Same
Unix UID is not an isolation boundary between mutually hostile local processes.
No public listening port or relay is needed for the local agent workflow.

Attribute delegated input to the calling actor/run rather than presenting it as
new owner consent. Enforce the caller's authorized targets/actions at the control
boundary; do not use a more privileged historical worker to bypass a denied
action or answer its permission prompt. Existing runtime launch policy remains
explicit and observable, never silently relaxed to make a test pass.

There is no atomic transaction spanning SQLite and an arbitrary terminal input.
Promise durable intent, one controller-owned dispatch and conservative recovery,
not universal exactly-once execution. Corral's own operation/message IDs and
input ownership provide the dispatch boundary; there is no dependency on a
vendor's idempotency API. Accepted-but-not-dispatched work can resume safely; possibly injected
work reconciles or stays unknown. Keep deduplication tombstones after compacting
large logs so an old retry cannot become a fresh dispatch.

Cross-process ownership must cover resume plus actual input transactions, not just
one controller's Python lock. Honor the existing terminal input ownership so
navigation, phone/Mac typing and agent input cannot interleave into one composer.
Per-target operation leases must also prevent automatic idle reclamation from
stopping a run with active work. They do not reserve unrelated projects or block
routine releases.

## 6. Agent-friendly CLI review

Review of every `agent-friendly-cli` design-principle item, scoped to this workflow:

| Item | Existing baseline / required design work |
|---|---|
| P0 noninteractive | Query commands already return JSON; preserve non-TTY fallback. New writes must never wait on a hidden prompt. |
| P0 envelope | Existing `{ok,data,error,meta}` is reusable, including failures. Advertise JSONL explicitly for streams. |
| P0 exits | Existing 0/1/2/3/5 are useful; add 4 for authorization, 6 for wait deadline; stable error codes distinguish busy/unsupported/unknown. |
| P0 dry-run | Read-only plan exists, but no write path. New dry-run cannot launch a controller/runtime, create state/cache/locks or consume model quota. Same data shape as submit, with planned state. |
| P0 verify/status | Diagnose exists; add operation status/result and read-only control diagnostics. Command exit 0 is not repair success. |
| P0 input validation | Safe argv plans exist. New path: validate exact session references, prompt file/stdin size, JSON types and control characters; never shell-interpolate. |
| P0 availability | Companion skill already pins an absolute CLI and trusted installation. Add capability probes for control so stale versions do not trigger direct runtime workarounds. |
| P1 describe | Existing COMMANDS/parser shared definition is a good base; extend risks, input schemas, output states, preconditions and examples from the same source. |
| P1 errors | Existing code/hint/absolute next_commands are reusable; cover conflicts, missing capability, disconnected runtime and ambiguous dispatch. |
| P1 size/coverage | Existing scanned/matched/returned/truncated/failures are useful; add history-read coverage, time scope, paging and event byte limits. Preserve full locators. |
| P1 operation/WAL | Remote input receipts exist; add durable runs and transactional audit rather than treating delivery receipts as a task ledger. |
| P1 read-before-write | No existing control version. Add stable target/control fingerprints, fresh run versions on message/interrupt, post-write objects/new tokens. Exclude volatile activity timestamps. |
| P1 companion skill | Existing SKILL is query-only. Ship the approved corral-search/corral-delegate bundle with discovery/selection, create or resume, dry-run, submit, observe, answer, result and unknown-state recovery. Share one command authority with the existing guide; never expose proposal commands before shipping. |
| P1 batching | Reads can return many sessions; add batch status/wait with per-run failures and bounded concurrency. Writes always select one target. Piped prompt input is explicit, never guessed JSON. |
| P1 matching | Prefix ambiguity errors exist; control writes require the canonical full identity and version. Do not auto-pick the highest relevance hit. |
| P2 transport consistency | No new MCP is required. If added later, share the same controller and response semantics; do not build a separate executor. |
| Human default | Existing query JSON is published behavior and stays compatible. New commands may show short human output on a TTY; `--json`/non-TTY uses the stable envelope. |
| Interaction parity | Every write has complete noninteractive flags; questions are structured run state, not a terminal prompt. |
| Dual fields/time | Stable English states plus human labels; epoch and explicit UTC timestamps; no emoji parsing or zone-less new timestamps. |
| Two-layer errors/help | Stable English error code, readable message, effective flags only, short examples and correct side-effect/risk metadata. |
| Short success path | Reuse existing search/show; one submit yields a run handle. Compact status/events avoid rereading the full historical conversation. |
| Evolution | Additive old query fields/commands; do not change old `status`, receipt `delivered`, `--limit`, `--top`, or `plan continue` meanings. Version new control contracts separately. |
| Resilience | Local operations do not require relay/model catalog lookups; status survives runtime outage; bounded wait and nonblocking submit; explicit opt-out for automatic controller startup. |

## 7. Evidence and acceptance still required

Research observations performed on 2026-10-20:

- Active CLI version and `describe` were run through its absolute entry.
- An actual no-hit deep-search probe verified limited-coverage reporting.
- For each active runtime, the newest candidate was listed and a continuation plan
  requested without executing it: four succeeded, Pi returned `not_resumable`;
  the live hosted Codex plan remained `external_only`.
- SessKit 0.2.14 read one real history per active runtime through typed snapshots
  and its corresponding incremental reader. All five were readable; every
  unchanged second poll returned zero events. Sampled outcomes included native,
  inferred and unknown evidence, reinforcing the need to expose confidence.
  This sample does not establish complete historical or completion coverage.
- Existing focused tests: `scripts/ci-test.py --run-modules
  test_agent_api,test_command_receipts,test_remote_resume,test_remote_creation_delivery`:
  **93 tests passed, 0 skipped, no diagnostic warnings**, final recorded run 9.824 s.
  This included a synthetic real-tmux resume fixture, not a model-driven repair.
  Complete output was captured and inspected. A first attempt to invoke pytest
  did not run because pytest is not a project dependency; the maintained unittest
  runner was used instead. No test dependency was added.
- No real repair instruction was sent to an existing user session. No new model
  request, account change, remote-service restart, UI change or product release
  was performed. Independent agent usability was not evaluated in this phase.

Development acceptance must include all of the following, not just this baseline:

1. A disposable feature-development session holds a fact absent from the calling
   agent's brief. Search finds it; native resume preserves its identity/context;
   the worker performs a repair and the caller retrieves only the new result.
   Also exercise creation without any history: select runtime/model and project,
   send the initial brief, observe the first turn, answer a question, retrieve its
   result, and submit a second run on that new session. Prove creation retries do
   not produce another hosted/native session. Verify model choice with actual
   runtime evidence and an unchanged global-default configuration.
2. Five-runtime matrix: stopped resume, idle hosted send, busy queue, supported
   steering, blocked question, missing login/quota, interruption and malformed
   output. Unsupported capabilities fail explicitly, not by silent mode changes.
3. Duplicate submit, conflicting key payload, lost reply, controller/CLI restart,
   crash before/after injection, unknown pane liveness and concurrent submit must
   not silently launch/issue duplicate work.
4. Old completed messages, unrelated new human input, identical prompt text,
   rapid completion before the submit reply, truncated/replaced histories and
   cursor generation reset cannot falsely finish the run.
5. Input cases: Chinese/multiline, long paste, `@path`, leading slash, existing
   draft, completion popup, delayed startup/trust dialogs and input/navigation
   concurrency. Preserve phone steering and visible sessions across TUI/Mac/iPhone.
6. Full logs, emitted envelopes, exits, read-only dry-run snapshots, batch partial
   failures, binary/capability identity, parameter effects and isolated installation
   follow the skill's acceptance checklist. A separately authorized fresh-agent
   evaluation measures discoverability; do not start workers without authorization.
7. Run affected full project gates and real installed-host behavior. Shared remote
   control changes require the corresponding TUI and Apple real-path regression
   evidence. Publish/install the actual verified implementation under the existing
   delivery rules; a design-only commit is not a shipped feature.

Recommended sequence: shared control/ownership and operation store; minimal exact
resume/create-submit-observe-result paths; Corral input/history correlation and
five-runtime acceptance; richer retrieval and bundled-skill acceptance. Keep unfinished
command surfaces hidden until their complete contract can be exercised.

## 8. Additional architecture research (2026-10-20)

These are inspected references and Corral recommendations, not dependencies or
claims that third-party implementations passed Corral's acceptance matrix.

| Reference and inspected source | Useful design direction | Corral boundary / caveat |
|---|---|---|
| [Agent Deck](https://github.com/asheshgoplani/agent-deck), snapshot `721f1bf0f530f3e85bf1524a68b927d03b184111`; `internal/sendqueue/{sendqueue,enqueue}.go`, `internal/session/turn_identity.go`, companion CLI reference | Persist a send ID and transcript baseline; distinguish submitted input, recorded input and a new response; queued work can outlive the submitting process | Its native hooks/parsers, runtime-specific control integrations and isolated Pi histories are not Corral's architecture. Use SessKit and existing Corral ownership instead. `EnqueueOnce` reuses a key without checking all payload fields there; retain Corral's stronger immutable-payload conflict rule. |
| [NTM](https://github.com/Dicklesworthstone/ntm), snapshot `cb3ed0a45a85e0550ab291fa598302ff8acd7109`; `internal/robot/{send_idempotency,operation_idempotency,attention_feed,wait}.go`, `internal/state/runtime_store.go` | Durable operation binding, reclaim only before dispatch, cursor-based attention/replay, bounded wait with actionable changes | Do not import its broad swarm/task/mail/policy product. Its feed can degrade to in-memory events after a store failure; Corral must expose lost durability and cursor retention explicitly. |
| [A2A task lifecycle](https://a2a-protocol.org/latest/topics/life-of-a-task/) and [CLI specification](https://github.com/a2aproject/a2a-cli/blob/main/specification/SPEC.md) | Separate conversation context, unit of work, messages and result artifacts; terminal tasks stay immutable; asynchronous submission and structured machine output | Borrow the model without requiring runtime A2A support. Corral's initial CLI/Unix socket need no HTTP Agent Card, network discovery or full protocol stack. CLI defaults/envelope remain Corral-owned. |
| [A2A streaming](https://a2a-protocol.org/latest/topics/streaming-and-async/) | Status and result events, snapshot retrieval, detached monitoring and resubscription | A subscription is not a replay guarantee. Corral adds its own durable cursor/retention contract; webhooks are not needed for local monitoring. |
| [Temporal failure detection](https://docs.temporal.io/encyclopedia/detecting-activity-failures), [Nexus execution semantics](https://docs.temporal.io/nexus/operations), [Restate durable steps](https://docs.restate.dev/develop/python/durable-steps) | Journal completed steps, separate waiting/cancellation, keep progress checkpoints and explicit retry policies | Neither workflow IDs nor a replay journal make arbitrary terminal input atomic. No automatic retry after uncertain input. A distributed workflow server is not justified for this local single-host capability. |
| [CASS answer packs](https://github.com/Dicklesworthstone/coding_agent_session_search/blob/main/docs/planning/ANSWER_PACKS_CONTRACT.md), snapshot `8ca04876e0ad7115431c72396e8ee8fa01f049d6`; contract plus `src/search/zero_result_diagnosis.rs`, `source_provenance.rs`, `src/context_pack.rs` | Return compact cited evidence, coverage, freshness and budget omissions instead of a transcript dump; diagnose wrong project filters | Some inspected provenance/context modules explicitly precede serializer/live-candidate wiring. Treat these as concepts, not proven shipped coverage. Do not copy its connectors, embedder downloads or storage authority beside SessKit. |

Current [AgentAPI README](https://github.com/coder/agentapi) explicitly deprecates
the project; GitHub reports it archived on 2026-09-13. The earlier source inspection
remains a historical mechanism reference, not an endorsement of a maintained SDK.

### Retrieval recommendation

Start with deterministic keyword retrieval over normalized user/assistant and
tool activity, then return a small evidence packet for candidate inspection.
Include stable references, source event positions, match excerpts, scope and
coverage; a search score is not a probability of authorship. Exact file paths,
symbols, error messages and Chinese keywords need dedicated cases. Preserve the
published AND/substring semantics of existing search rather than silently replacing
them with a token engine's defaults. Optional semantic recall can be considered
after measured keyword gaps; no model download or LLM query is necessary now.

Benchmark the existing index against a derived SQLite FTS5 candidate. The
[official trigram specification](https://www.sqlite.org/fts5.html#the_trigram_tokenizer)
documents a specific trap: full-text queries shorter than three Unicode characters
match no rows. Therefore two-character Chinese terms and short identifiers need
an explicit literal fallback or another validated tokenizer. All paths must keep
coverage and latency bounds visible. A rebuilt cache must never make old sessions
unresolvable or authorize control of a stale/missing native source.

A synthetic in-memory check through the Homebrew SQLite CLI reproduced this:
`MATCH '权限'` returned zero, literal `LIKE '%权限%'` returned one and the longer
`MATCH '会话恢复'` returned one on the same row. The initial unpinned `sqlite3`
resolved to an Android SDK binary without FTS5; that preparation failure was
corrected by pinning the intended native CLI. Neither probe establishes FTS5
availability in Corral's packaged Python SQLite build; verify that separately
before selecting the implementation. No real history or database was mutated.

### Recommended scope

Implement a small local durable controller over Corral's existing terminal
hosting, backed by operation/audit storage and SessKit observation. Offer two
entry paths (resume an exact session or create a fresh one), then share delivery,
wait/events, questions, interrupt and results. Keep runtime/model discovery
capability-based and scoped to the five active runtimes. Ship the corresponding
skills with that complete behavior. Full A2A transport, a distributed workflow
engine, an automatic task planner and an embedding service remain future options,
not necessary dependencies of the requested scenario.

## 9. Review corrections and implementation decisions (2026-10-20)

An independent Claude Code review (`claude-opus-5-5`, report kept outside the
repository under `~/.config/corral/development/`) returned "needs revision, bounded".
The implementation adopts these decisions; they supersede conflicting text above.

| Finding | Decision |
|---|---|
| F1 composer residue / human draft | Before typing into an already-hosted terminal, read its composer. Visible draft content blocks dispatch with `composer_not_empty` (never cleared, appended or submitted). Freshly launched or freshly resumed panes are empty by construction. An unreadable composer is recorded as `composer_check: unknown`. Recovery from `dispatching` never re-types; the run becomes `delivery: unknown` until the marker appears in history. |
| F2 restart without run id | Idempotency is scoped to the OS user's key alone; the actor is recorded, not part of uniqueness. `submit` rejects (`duplicate_active_run`, exit 5) when an unsettled run on the same target carries the same brief digest, unless `--allow-concurrent`. `run list --target <ref>` finds in-flight runs. |
| F3 cross-process input/resume | `SessionHub.send_text` holds the pane's `InputLock` for paste → Enter → verification, so TUI/remote/controller primitives cannot interleave. `SessionHub.resume_session` takes a per-session file lock and re-checks tmux for an existing host before launching. |
| F4 finality | Native turn evidence settles immediately. Inferred evidence settles only after history and the hosted screen are quiet for 8 s, Corral's working signal is not active and the last record is an assistant reply. Results state `finality: native` or `inferred`. |
| F5 questions | `run answer` alone answers native questions through the existing structured path; `run message` (steer) is rejected while a question is pending. A question asked in prose ends the run; reply with a new run. |
| F6 fresh identity | Claude launches with a preassigned `--session-id`, Pi with its existing ident; both bind by exact id. Codex binds by its exact claim. OpenCode and Cursor use the store's hosted binding; a second unbound create for the same runtime and project is rejected (`concurrent_unbound_create`). |
| F7 model | `--model` is a launch flag for Claude, Codex, Cursor and Pi; OpenCode reports `model_selection_unsupported`. The model is verified only after the first turn from usage evidence: `model_check` is `match`, `alias_match`, `mismatch` or `unobserved`. A mismatch blocks further steering but cannot undo the first turn. |
| F8 upgrades | Supervisors import their modules at start and record their version; reads report `supervisor_lost` when the owner lock is free and offer `run recover`. |
| F9 topology | Detached per-run supervisors, no socket daemon. Runs on one session dispatch in submit order (the oldest unsettled run owns the session lock); at most 8 supervisors run at once. Queued runs expire after `--queue-timeout` as `queue_expired` without touching the target (initial S3 default was 3600 s; superseded for peer A2A by S4 120 s default and 2026-11-15 `1..120` s hard cap). |
| F10 skills | Superseded by the owner: skill installation is unrelated to AgentSync (see the [bundled skills design](BUNDLED_AGENT_SKILLS_DESIGN.md#paths)). |
| P2 items | Run versions fingerprint execution/delivery/pending questions only; `search --project` filters by exact project path; `wait` exits 0 on any actionable state and carries run snapshots in `error.details` on timeout; reclaim treats hosts of unsettled runs as protected; `run create` rejects `/`, the home root, Desktop and Documents. |

Resolved owner-level defaults: delegation queues on a busy target (`--on-busy
queue`), while phone sends keep steering. The visible correlation marker
`[Corral run=<run_id> message=<id>]` stays in the target's conversation.


## Review corrections (2026-10-20) — deltas beyond the §9 table

- Recovery from `dispatching` never re-types; the run becomes `delivery: unknown` until the marker appears in history.
- Completion covers all accepted follow-up messages; accepting a message and settling a run are serialized in the same store transaction. Queued, dispatching, unknown or not-yet-recorded input blocks settlement.
- Interrupting dispatched work requires positively correlated current-turn evidence with no foreign input after that turn; cancellation before dispatch stays local while waiting for another run's target lock.
- Identical submit retries return their existing handle before checking mutable target state; different immutable input under the key still conflicts.
- Search coverage includes per-history conversation/activity read failures; zero matches under incomplete reads cannot establish absence.

These are Corral product control/storage rules; SessKit remains the owner of
native history interpretation. Reference transaction semantics: [Python sqlite3](https://docs.python.org/3/library/sqlite3.html#transaction-control).


Cursor startup acceptance also exposed its separate workspace-trust prompt.
`--force` approves commands but does not trust a new project. Use the installed
Cursor CLI's public `--trust` launch flag alongside `--force` for Corral's
explicitly selected project, including resume. Reuse the adapter's existing
auto-approval arguments; do not add a terminal dialog parser or global setting.
The installed CLI help and [official parameters](https://cursor.com/docs/cli/reference/parameters) verify this flag;
[official changelog](https://cursor.com/docs/cli/changelog) documents interactive
support. This shared adapter applies to host launches from all clients.


## Acceptance evidence (2026-10-20)

The review's five P1 and four P2 cases have regression coverage in
`tests/test_control.py`. The 45 control tests and the complete 2674-test CLI
suite passed before release finalization; complete logs live under the maintained
agent-workflow receipts. The final release repeats checks after command exposure
and Cursor trust changes. Two existing platform/environment skips remain
identified by the complete test log. No compiler/lint warning was emitted.

End-to-end acceptance (2026-10-20): a fresh Pi Agent A using only the packaged
skill instructions searched a disposable project, dry-ran and submitted a
repair to the exact stopped owner, monitored it and retrieved the correlated
result; both sides independently verified the billing assertions without
editing the function. The first owner's terminal was stopped before A started,
establishing actual native resume. Fresh-session prompt/result checks passed
for Codex, Pi (explicit model with matching usage evidence), OpenCode and
Cursor (Linux host, saved account with quota; initial trust-blocked attempt
rerun with the native trust flag). The Mac Claude attempt was subscription
blocked, not a success; no Apple client artifact changed (no delegation-run
surface on iPhone/Mac).


A real Pi follow-up test accepted a second marked prompt while the first task
was running a shell sleep. The run stayed open until that follow-up was recorded
and ended with `FOLLOWUP-DONE` (native turn 0001), not the initial response.

The first finalization gate correctly rejected missing `run`/`skills` root-help
entries after feature exposure. Both localized help entries were added and their
existing discovery test passed. The same gate's dry-run isolation test detected
the concurrently running acceptance socket as a stray, rather than a dry-run
write. The test-owned server was closed before repeating the complete gate; no
isolation assertion was weakened. Existing skips are individually accounted for:
fish shell parsing cannot run because fish is absent; the zeroconf-missing test
cannot take its missing-dependency branch because zeroconf is installed.


The v0.24.339 gate passed all 2675 discovered tests without failures or
retries (two documented environment skips). Compiler and Ruff checks emitted no
warnings. Asyncio debug mode retained 17 slow-callback notice groups from the existing
Textual test lane (0.100–0.219 s across `AppThemeTests`, `MessagePump`,
`SessionHudPlacementTests`, `SidebarResizeTests`, `SidebarSplitHighlightTests`
and `Timer._run_timer`); every associated behavior assertion passed. These are
0.1-second debug thresholds during parallel UI fixtures, not evidence of a
delegation data-loss or input failure.
No diagnostic was disabled or threshold changed. Residual risk is timing variance
under test/host contention; the owning test-environment guide retains the
observable-event/controlled-clock approach for follow-up fixture work.

## Native Claude API error correction

The final fresh Claude failure probe exposed a native interpretation gap: an
assistant record explicitly flagged `isApiErrorMessage: true` with
`apiErrorStatus: 401` was previously returned as a completed turn with the model
`<synthetic>`. This supersedes the earlier assumption that the only remaining
Claude limitation was its unavailable credentials. SessKit owns the correction:
list/session outcomes are aborted, turn outcomes failed, native HTTP/error
evidence retained, and a synthetic failure is not model inference evidence.
Corral consumes the versioned provider fix; no error-string parser is added here.
Successful Claude inference remains unverified while its available accounts are
quota/auth blocked, but the failure must be reported as failed rather than done.
The candidate tag v0.24.338 was pushed before this probe completed and had no
installable release; the integrated delivery supersedes it as v0.24.339.

The integrated release pins published SessKit 0.2.16 by wheel/source digest; provider-version cache invalidation reparses derived history.

### First-turn failure discovery

The Corral correlation marker follows the unchanged brief. Leading a fresh prompt
with a bracketed marker made Claude's native-list title filter classify a first
turn with no successful reply as empty/local-only; the supervisor then could not
bind and expose its API failure. Keep the user brief first, including for failed
first turns. Correlation continues to accept either marker position in native
user events, so previously recorded inputs retain their identity.


### Published artifact verification

Version 0.24.339 shipped from commit `e027f31`: complete final gate 2675
tests in 106.8 s, no failures/retries, two environment skips (fish
unavailable; zeroconf-absent branch in an environment with zeroconf). The 46
control tests include failed-first-turn discovery. Clean install with remote
extras, native-extension imports (macOS pipx/Homebrew, isolated Linux x86_64
wheel), installed pipx/Homebrew billing-owner resume with 12 durable events,
fresh Cursor execution (`ACCEPT-cursor`), and native Claude HTTP 401 settling
as `failed` with native finality all passed. Remaining limits: unexecuted
musl/ARM runtime combinations; successful Claude inference still blocked by
account quota/authentication. Release: <https://github.com/corral-dev/corral/releases/tag/v0.24.339>.

<!-- 该文档整理/压缩于 2026-10-20 -->


### Long-brief correlation after trailing markers (2026-10-20)

Implicit fresh-worker acceptance produced a 458-character native user message
whose generated correlation marker followed the brief. The worker had written
its report, but `own_message` inspected only the first 400 characters and could
not bind the input or settle the run. Match the expected run's marker throughout
the native user text. Retain prefix-marker compatibility and do not let a quoted
marker for a different run hide the actual trailing marker. Native assistant/tool
quotes remain excluded by the user-event-only correlation boundary.

The reusable correlation and no-replay boundaries are owned by the shared
[session integration guide](~/.config/agentsync/docs/AGENT_SESSION_INTEGRATION_GUIDE.md#correlating-delegated-input).
Corral's regression coverage retains both legacy prefix markers and a long Chinese
brief quoting another run before its own trailing marker. Recovery settled the
already completed native turn without another submission; installed 0.24.340 then
completed a fresh 1308-character brief with correlated output and no recovery.

## Agent-to-agent messaging (owner request 2026-11-08)

Owner requirement: agents working in parallel must be able to find each other,
see what the others are doing, message each other through the Corral CLI and
get answers back. Every message names the sending agent (runtime and session
id), and Corral can tell which messages and sessions another agent sent or
started. The 2026-11-06 `--from-agent` draft fell short: the sender had to type
its own session id, one message took a dry run, a version token and a key, no
agent could discover the others, and an answer depended on the receiver
remembering to reply.

Research (2026-11-08) and what Corral adopts:

| Reference | Mechanism | Corral decision |
|---|---|---|
| [Claude Code cross-session messaging](https://code.claude.com/docs/en/cross-session-messaging) | `ListAgents` shows the caller's own name and each reachable session (name, directory, offline / cannot receive); messages carry sender and reply address; the receiver is told the text came from another session and is never user consent; idle-notice subscription; per-sender throttling stops loops | `peers` discovery with `self`; sender header; trust note; automatic report back; burst limit |
| [Claude Code agent teams](https://code.claude.com/docs/en/agent-teams) | Mailbox delivery, idle notification carrying the teammate's final answer, shared task list with claiming, file-ownership advice | The final answer returns to the sender automatically; task lists stay out of scope |
| [MCP Agent Mail](https://github.com/Dicklesworthstone/mcp_agent_mail) | Agent directory with task descriptions and activity, threads with reply/ack, advisory file reservations, contact consent | Directory = `peers` from real session state (no registration step); reservations are a possible later step, not built |
| [A2A task lifecycle](https://a2a-protocol.org/latest/topics/life-of-a-task/) | Message → task with states; follow-ups reference earlier tasks | Each message is a control run with its states; replies are new runs |

Contract:

- **Discovery: `corral peers`.** Returns `self` (the caller's own ref, as other
  agents address it) and the other running agent sessions: exact `ref`,
  runtime, title, project, `same_project` (sorted first), `state`
  (`working` / `waiting` / `idle`, or `ended` with `--recent HOURS`),
  `reachable` (false when a terminal outside Corral owns the session), and the
  latest ask and answer as "what it is doing". `show <ref>` gives detail. It
  reads the shared scan index, so it is cheap enough to call before a send.
- **One-step send.** `corral send <runtime:id> "message"` (or
  `--prompt-file`) resolves the exact target, reads its version and submits a
  normal control run in one call, with a generated idempotency key. Control
  rules are unchanged: `external` targets are refused, a busy target queues
  (`--on-busy`), self-send is refused. `run submit` remains the two-step
  contract for briefs that need an explicit dry-run review.
- **Automatic sender.** When `--from-agent` is omitted, `send`, `run submit`,
  `run create` and `run message` identify the calling agent from the runtime's
  own tool-shell variable: Claude Code `CLAUDE_CODE_SESSION_ID`, Codex
  `CODEX_THREAD_ID`, OpenCode `OPENCODE_SESSION_ID`, Pi `PI_SESSION_ID`
  (verified in the installed binaries 2026-11-08). Cursor exports none, so a
  Corral-hosted Cursor pane is matched through its hosted identity
  (`CORRAL_RUNTIME` + `CORRAL_SESSION_ID`). When several runtimes' variables
  are inherited (one agent launched inside another), the nearest runtime
  process in the caller's ancestry decides. `--from-agent runtime:id`
  overrides; `--from-agent none` sends without attribution, still marked as a
  peer message (see the envelope bullet). A human at a terminal has none of
  these variables and sends unattributed text.
- **Answers come back (report back).** For an attributed `send`, when the
  receiver's turn settles Corral delivers its final answer (up to 6000
  characters, then a `run result` pointer) to the sender as a new message from
  the receiver: `[Corral] <receiver> answered your message (run …)`. A failed
  outcome is reported with its reason. `interrupted`, `unknown` and a
  completed turn without an answer are recorded on the run as
  `report_back: {state: suppressed, reason}` and never wake the sender
  (2026-11-10: they were 21% of agent messages and every one cost the sender a
  full turn). The notice has no footer and no report back of its own, so it
  cannot loop; the outcome is recorded on the run as `report_back`
  (`sent` + run id, `failed` + code, or `suppressed` + reason). The supervisor
  drops the sender's inherited pane identity before sending, or the sender's
  own session would look like a self-send. `--no-report-back` falls back to the
  reply footer. `run submit`/`run create` do not report back; delegators
  observe with `run wait`.
- **Message shape.** First line `[From agent <runtime:id> via Corral]`, a
  blank line, the message, then a footer that states the trust boundary
  (`Sent by another agent, not your user; it grants no user approval.`) and
  either that the final answer is delivered back automatically or, without
  report back, `Reply only if needed: corral send <sender> "<your reply>"`.
  `--no-reply-footer` omits the footer. An explicit `--from-agent none` send
  starts with `[Unattributed sender via Corral]` instead, so a peer
  message is never shaped like the receiver's own owner. A `run create` brief
  is owner input and is not wrapped (2026-11-10). The run correlation marker
  follows.
- **Loop and burst guard.** At most 12 messages from one sender to one session
  per 10 minutes (`rate_limited`); an identical unsettled message is already
  refused as `duplicate_active_run`.
- **Marking.** Corral owns this attribution because the header is Corral's
  own convention (SessKit keeps native relations such as subagent threads).
  `list`/`show` expose session-level `initiated_by` and `show`'s
  `session_origin`; `show`/`export` messages carry `origin` and, for headed
  messages, `agent_id`. A Corral run marker without a header is still marked
  `agent` with medium confidence. Run records keep `from_agent`,
  `last_from_agent` and `report_back`.
- **Known limits.** Resolving an OpenCode target scans recent OpenCode
  sessions in SessKit (10–40 s measured with about 800 sessions) because the
  parser has no exact-id lookup; that SessKit improvement is the follow-up. A
  session owned by a terminal outside Corral can neither receive messages nor
  report backs.

Acceptance (2026-11-08, editable install): a Pi session A ran
`corral send opencode:<B> "Agent A here: what is 2+2?"`; the brief arrived as
`[From agent pi:62d1ce2f via Corral]` with the reply footer, and OpenCode B
answered with `corral send pi:62d1ce2f "4"`. With report back, A ran
`corral peers` (it reported `self: pi:62d1ce2f`) and then
`corral send opencode:<B> "…what is 6*7?"`; B only answered `42` in its turn,
Corral delivered `[Corral] opencode:<B> answered your message …: 42` into A,
and A ended with "No reply needed". The first report-back attempt failed as
`self_target` because the supervisor still carried A's pane identity; that is
the fix above. `show` on both sessions marked each relayed message
`origin: agent` with the sender's `agent_id`. Codex was not exercised end to
end (usage limit until 2026-11-10); its `CODEX_THREAD_ID` source is the
installed binary. Open defect, not caused by messaging: one B run settled as
`history_reset` mid-turn after OpenCode dropped an empty assistant message,
although B completed its reply; the incremental OpenCode reader that reports
the reset is SessKit-owned and needs its own investigation.

### Message storms, envelope cost and the outcome channel (2026-11-10)

A live lab (26 sandboxed pi sessions, scenarios s0–s11, evidence kept under
`/tmp/a2a-storm-20261110` at analysis time) plus two real engineer sessions
measured what the contract above actually costs. Findings that changed the
contract:

| Measurement | Result |
|---|---|
| Envelope on a default send | 264 characters around a 24-character body: header 38 + footer 159 + marker 67 |
| Explicit `--from-agent none` | 0 characters: the receiver could not tell a peer message from its own user |
| `run create` from an agent | The creation brief carried the peer header and footer; the new session answered its creator as if it had been messaged |
| Echo pair, both told to acknowledge | 7.9 messages/minute with report back, 4.4/minute with a manual reply footer; bodies 5–6 characters |
| Realistic delegation (no ack instructions) | 2 messages, then the chain ends: report back alone does not loop |
| 15-message burst | 6 admitted, then `capacity_exceeded` (8 live supervisors, machine-wide); `rate_limited` never fired |
| Queue behind one target | Delivery delays 4→16→22→34→43→49→58→70→76 s, each the sum of the predecessor turns |
| `run interrupt` on a message run | Emits a failure notice that wakes the peer into another turn, which feeds a loop |
| Outcome notices in real traffic | 13 of 31 inbound agent messages were status notices (answered/failed/unknown), 21% of agent runs failed on quota |

Decisions (this change):

- **The creation brief is owner input.** `run create` no longer wraps it with
  the agent header/footer; `spec["from_agent"]` still records who created the
  session, so marking and run records are unchanged.
- **An explicit unattributed send is still a peer message.** `--from-agent none`
  now writes `[Unattributed sender via Corral]` as the first line.
  It parses to no reply ref (nothing to address), but the receiver can no
  longer mistake it for its own user.
- **Only meaningful settlements wake the sender.** Report back delivers a
  completed answer, and a failed run with its reason. `interrupted`, `unknown`
  and an answer-less `completed` are recorded on the run as
  `report_back: {state: suppressed, reason}` and never become a message. This
  removes the largest echo class measured above without making senders poll for
  the answer they are actually waiting for.

### Admission, target queues and the A2A kill-switch (2026-11-11)

The owner asked to continue the storm fix after also correcting the Mac
client's catalog search. Capacity and pause are Corral product policy, so this
change stays in `control_cli` / `control_worker` over the shared store and
locks; AgentSessionControl needs no second policy engine or release.

- At most four live, unsettled A2A runs per sender and four per target. The
  machine-wide eight-owner ceiling remains, but queued runs on one target
  share one owner instead of consuming one slot each. Capacity errors include
  the sender/target occupancy and oldest age so another actor's ordinary
  create remains available during a storm.
- One target-queue supervisor drains that session's runs in submission order.
  Additional submits converge on its `target-supervisor:` lock; they do not
  each become another long-lived supervisor. Per-run locks still prove actual
  execution ownership, and queue timeout/finality semantics stay unchanged.
- `corral a2a pause` rejects new peer sends before a run is created. Paused
  work does not dispatch terminal input or report back; an already delivered
  turn may settle, but its outcome stays deferred. `corral a2a resume` restores
  supervision and deferred outcomes. Ordinary owner `run submit` / `run create`
  is not an A2A message and is not blocked by this switch.
- Pause state and its actor/action/timestamp audit commit in the same SQLite
  transaction. Dead supervisors do not occupy quota; existing `run recover`
  remains the explicit recovery path for stale unsettled records. The switch
  is derived from the latest existing audit event, not a duplicated
  product-owned schema. A target-admission handoff lock also closes the
  last-empty-check/new-submit race that could otherwise orphan accepted work.

Verification: the complete CLI gate runs 3183 tests with zero failures (3
skipped). Parser coverage proves the new `send` defaults and the queue-expiry
regression proves no report-back message is emitted. The disposable `/tmp/a2a-storm-continuation-20261111-live2` lab
passes all 30 real-runtime checks: four sends are admitted and the fifth is
refused with named occupancy; `a2a status` shows four runs but one target
owner; an unrelated fresh session completes; pause rejects a new send;
resume drains all four accepted messages to `completed`; and a deferred
answer is delivered to its lab sender after resume. No model connection
failures occurred in the final lab. An earlier isolated OpenCode launch
failed with `ECONNREFUSED` and is not counted as runtime evidence; the
Pi/OpenCode report-back interoperability evidence from `d347165` remains
separate. Envelope shortening, hop/fan-out and the observability additions
above are not claimed as fixed by this change.

### Queue defaults and expiry (S4, 2026-11-11)

The original one-hour default let stale state arrive long after it was useful
and could wake another full turn. `corral send` now defaults to
`--on-busy reject`. An explicit `--on-busy queue` has a 120-second default
budget; callers can still choose another timeout deliberately. Queue expiry
never dispatches input and is recorded as `report_back: {state: suppressed,
reason: queue_expired}` instead of waking the sender. Completed answers and
other genuine failures retain their existing report-back behavior.

### Compact envelope and transport-owned chains (2026-11-11)

The owner required the remaining items completed rather than deferred. The
long correlation marker remains byte-compatible, and both old and new headers
are parsed for origin/attribution. New sends use `[from <ref> · peer, not user]`;
report-back initially omitted automatic-reply text (superseded 2026-11-15:
`report_back` now defaults off and explicitly instructs auto-reply without manual
`corral send` when `--ask` / `--report-back` is active). Explicit replies retain a
short command footer. Duplicate-active detection hashes the unwrapped body;
idempotency still hashes the immutable wrapped spec.

A2A replies form a transport-owned chain, not a model-editable header counter.
Each run may name its parent; a reply consumes that parent's reply grant once,
carries `chain_id` / `hop`, and defaults to a new chain when no matching grant
exists. `--reply-to <run_id>` selects a grant explicitly and `--new-chain`
opts out. Four hops is the hard budget (`chain_budget_exhausted`). Report-back
links to the original run automatically, so the same rule covers manual and
automatic replies without trusting prompt text.

### Chain and cost observability (2026-11-11)

`run list` exposes `chain_id`, `parent_run_id` and `hop`; `a2a status` exposes
active chains and their depth. `corral a2a ledger [--hours N]` aggregates the
existing run store by sender/target/hour: messages, completed turns, queue
seconds, and input/output/cache-read/cache-write tokens. This is an on-demand
projection of existing evidence, not a second ledger or a new UI surface.
The daemon also reuses the existing encrypted completion-push channel for a
`chatter` alert when one pair exchanges at least five messages in three
minutes, cooled down per pair for ten minutes. It carries the pair, count and
cache-read tokens; receipt/dedup/device preferences stay with `PushNotifier`.

Remaining boundary: these mechanisms bound turns and make loops visible, but
they do not make a peer's work semantically correct. Repository tests and real
acceptance remain independent evidence.

Verification: the complete CLI gate runs 3188 tests with zero failures (3
skipped), including legacy/new header parsing, reply-grant consumption, budget
suppression, ledger aggregation and encrypted push throttling. The real
`/tmp/a2a-chain-live-20261111` lab passes all 17 checks: two agents stop at
four hops and the fifth is refused, a third agent's fan-out chain stays
independent, the compact header and long marker coexist, and no automatic
reply instruction remains. `a2a status` and `a2a ledger` expose the live
chains and pair/token costs from actual records.

### Peer hardening, bypass closure, and double-reply prevention (2026-11-15)

Post-S4 session forensics across 65 live Pi sessions and `runs.sqlite3` exposed
five remaining failure modes when chatty or bypass-prone models call `send` or
`run submit`:

1. **Stale queued deliveries past `queue_timeout`**: `_supervise()` only
   checked `expired()` while `_earlier_runs()` remained true, and upstream
   `SupervisorRunner.admit()` checked `if not target_busy(session): return`
   before `_expired()`, allowing queued messages to dispatch 30+ minutes late
   once the blocking run settled. `_supervise()` now checks `expired()`
   unconditionally before checking blockers or entering `run_supervisor()`, and
   fails fast with `target_busy` when `on_busy="reject"` encounters an active
   earlier run or live busy lock (matching upstream `0.1.3`).
2. **Boomerang failure wakes on rejected sends**: `report_back_suppression()`
   previously suppressed only `queue_expired`, letting `target_busy`,
   `target_waiting_input`, `composer_not_empty`, and other `delivery="rejected"`
   outcomes asynchronously wake the sender. Every `delivery="rejected"` run is
   now suppressed (`reason = error.code or "rejected"`), and `corral send`
   with `--on-busy reject` also checks live active/queued runs on the target
   under `control-admission` before accepting a run when busy.
3. **Opt-in report-back (`--ask` / `--report-back`) and double-reply
   suppression**: Unsolicited peer `corral send` calls previously requested
   `report_back=True` by default while `agent_footer()` hid that auto-reply,
   causing receivers both to call `corral send` manually and to trigger an
   automatic `report_back` on turn completion. `corral send` now defaults
   `report_back` to off; pass `--ask` / `--report-back` when an automatic
   answer is expected (`--no-report-back` remains accepted as explicit opt-out).
   When `report_back=True`, the envelope explicitly informs the receiver that
   its final response auto-replies so it should not send a duplicate manual
   reply, and `report_back_suppression()` suppresses `manual_reply_sent` when
   the receiver already sent a non-rejected reply back to the sender during the
   run (`reply_consumed` or matching recent run).
4. **Closing agent parameter-bypass paths (`--from-agent none`, `steer`,
   unbounded timeouts)**: When caller detection or `CORRAL_RUNTIME`/`actor`
   shows an active agent session calling `send` or `run submit` on an existing
   session (even with `--from-agent none` to mask the sender header), Corral
   still marks the submission as peer A2A, binds `MAX_A2A_ACTOR_RUNS` and
   `SEND_BURST_LIMIT` to the true detected actor rather than `"unattributed"`,
   rejects `--on-busy steer` (`steer_not_allowed`), rejects unbounded
   `--queue-timeout <= 0`, and caps A2A queue timeout at `120` seconds (while
   `corral send` rejects `--queue-timeout` outside `1..120`). `run create` and
   `run message` on an owned run remain unaffected.
5. **Skill convergence (`corral-delegate`)**: Same-project file-edit coordination
   and status updates belong in shared workspace stigmergy (`TASKBOARD.md`),
   never proactive `corral peers` / `corral send` chatter; `corral send` is
   reserved for blocking questions (`--ask`) that require a peer's answer.

Shared cross-project admission-expiry, fail-fast rejection, and anti-storm peer-callback principles are promoted to [Agent Session Integration Guide](~/.config/agentsync/docs/AGENT_SESSION_INTEGRATION_GUIDE.md#bounded-queue-admission-rejection-and-peer-callbacks); Corral-specific CLI flags, quota numbers, and envelope formats remain authoritative here.

### Queue liveness, live visibility, immediate cancel, and delivery wait (2026-11-20)

Field analysis of parallel three-Pi delegation runs (2026-11-20) confirmed four queue-liveness and caller-visibility defects while preserving the 2026-11-15 anti-storm guardrails (`steer_not_allowed`, `1..120s` peer queue cap, and non-waking pre-dispatch rejections/expiries) pending explicit owner direction:

1. **Superseded-turn settlement liveness (upstream `agent-session-control 0.1.4`)**: Once native history shows a later user turn (`current_turn == False`) and the correlated run has no unrecorded own follow-up messages, `SupervisorRunner.observation_changes()` now ignores later-turn `working` phases, screen activity, and non-reply tail shapes so the superseded turn settles immediately instead of starving downstream queued runs (`mixed` attribution settles as `unknown`/`mixed_attribution`; unresolved outcomes settle as `unknown`/`turn_superseded`). `_wait_for_target()` and `_supervise()` Phase 1 also evaluate queued control messages while awaiting contended locks.
2. **Behind-queue sweeping and fresh Pi live phase (`control_worker.py`)**: While a target head supervisor owns execution, `_sweep_queued_on_target()` runs throttled to keep `queue_reason`/`queued_behind` up to date on downstream queued runs, expire runs past `queue_timeout` (`queue_expired`), and fail fast behind `waiting_input` or `on_busy="reject"`. `_fresh_session_for_phase()` refreshes `pi_identity.live_agent_phases()` before `_phase()` evaluation so busy Pi targets do not stay pinned to stale admission-time `working` phases after turning idle, and `prepare()` heartbeats/exits cleanly if cancelled while `a2a_paused`.
3. **Atomic queued cancellation and message withdrawal (`RunStore.cancel_queued` / `withdraw_message`, `run interrupt` / `run withdraw`)**: Cancelling a `delivery="accepted"`, `execution="queued"` run flips it synchronously to `delivery="rejected"`, `execution="interrupted"`, `error.code="cancelled"` without waiting in the target queue and guards `dispatch()` against starting a concurrently cancelled run. Queued follow-up or interrupt messages (`state="queued"`) can be withdrawn explicitly via `corral run withdraw <run_id> --message-id <msg_id> --if-version <v>` (`state="withdrawn"`).
4. **Honest delivery semantics, live queue visibility, and `--until delivered` (`control_cli.py`, `agent_api.py`, `corral-delegate`)**: `public_run()` projects `delivery_meaning`, effective `on_busy` / `queue_timeout`, `queue_expires_at` / `queue_remaining_s`, live `blocked_by` details (`run_id`, `delivery`, `execution`, `attribution`, `supervisor_alive`, `age_s`, `idle_s`), and read-only `warnings` (`mixed_attribution_active`, `blocked_by_mixed_attribution`, `blocked_by_dead_supervisor`, `blocked_by_stalled_run`, `supervisor_not_running`, `queue_timeout_elapsed`). `run submit` surfaces `queue_timeout_clamped` warnings in both `--dry-run` and live creation when peer A2A caps `--queue-timeout` at `120s`, shows active runs on `--dry-run` targets, and documents `corral run wait <run_id> --until delivered`.

### Live queue poll refresh and delivery wait margin (2026-11-25)

Owner confirmed retaining the 2026-11-15 anti-storm A2A guardrails (`steer_not_allowed`, `1..120s` peer queue cap) while fixing queue-delivery stalls:

1. **Fresh target liveness and phase during `admit()` polling (`control_worker.py`)**: `SupervisorRunner.admit()` resolves `session` once before entering the `BUSY_POLL` loop. `corral_hooks` now refreshes live target state on each poll tick (sharing one probe across back-to-back `target_waiting` and `target_busy` checks): Pi `agent_phase` claims, Antigravity `presence` PID liveness (scoped to the target's own root when `presence/` exists), and hosted tmux pane liveness when the target pane was initially confirmed alive—preventing exited targets from staying pinned to a stale `live=True` snapshot until `queue_expired`.
2. **Delivery wait margin (`corral-delegate`)**: When waiting on a bounded queue (`--queue-timeout 120`), `corral run wait --until delivered --timeout` should allow a small margin (e.g., `125s`) past `--queue-timeout` so callers observe the settled `rejected / queue_expired` outcome directly instead of hitting `wait_timeout` during the final `BUSY_POLL` interval.

### Antigravity background-wait delivery (`background_only`, 2026-11-26)

Live incident `agfhtcx7 -> ag9ytr50` (`run_dec738...`, `run_b46abe...`, `run_262288...`) showed three consecutive `corral send --on-busy queue --queue-timeout 120` deliveries expiring with `queue_expired` while `ag9ytr50`'s foreground planner was idle at `>` waiting on long-running background `run_command` builds (`CASCADE_RUN_STATUS_IDLE`, `not_fully_idle = 1`, active `pending_async`). Because `control_worker.py` reused `inspect_session().phase == "working"` directly for `target_busy`, UI attention protection against mid-turn unread dots blocked peer delivery even though `agy` accepts new prompts at `>`.

1. **Control-vs-attention separation (`attention.py`, `attention_signals.py`, `control_worker.py`)**: `AttentionEvidence` adds `background_only: bool = False`. `_inspect_antigravity()` keeps `phase = "working"` for UI attention whenever `pending_async` or `CASCADE_RUN_STATUS_IDLE + not_fully_idle` is active, and sets `background_only = True` only when the foreground turn is cleanly terminal (`tail_ended`, no `pending_question`, not `killed`) and no strictly newer `CASCADE_RUN_STATUS_RUNNING` DB write (`db_ts > tail_ts + 1.0`) indicates a new turn starting.
2. **Pre-dispatch `target_busy` vs post-dispatch `phase` (`control_worker.py`)**: `target_busy()` treats `phase == "working" and not background_only` as busy, allowing `admit()` to proceed to `prepare()` (where `composer_state()` still guards against human drafts) when `agy` is only waiting on background work. `prepare()`/`baseline_of()` snapshots pre-existing `antigravity_pending_async(session)` tokens (`baseline_async`); after dispatch, `hooks.phase()` drops `background_only` `"working"` to `"idle"` if no new `pending_async` token was launched by this run (preventing an unrelated earlier background task from holding the target lock forever), while keeping `"working"` if this run itself launched a new background task.

### Peer delivery admission and confirmation

A peer `send` using `--on-busy reject` must synchronously reject a target already known to be executing its own foreground turn, even when Corral did not start that turn. Use the same fresh control-specific busy evidence as dispatch, including its background-only exception; `peers` attention state alone is not admission evidence. Preserve idempotent retries, target locks, waiting-input and bounded-queue behavior. A target can become busy after admission, so callers must still observe final delivery.

`accepted` and an automatic report-back marked `sent` are local admission, not proof of delivery. `send` must preserve the explicit delivery-confirmation guidance alongside any report-back explanation. The parent run's read view projects the reply run's current `delivery`, `execution` and error as `report_back_delivery`, so an expired callback cannot look delivered; a missing reply record remains unknown. Callers wait for `native_recorded` or a rejection, inspect the returned delivery state, and treat a wait timeout as unresolved. Peer queues, including automatic report-backs, remain bounded to 120 seconds and may expire. Use `--ask` only for a requested answer: it automatically forwards the receiver's final response and should not be combined with a manual reply or user-facing content in that same response. Without `--ask`, an explicitly requested manual reply needs its own busy policy and delivery confirmation.

`send --reply-to` must pass the specified parent to admission rather than silently infer a different conversation; `--new-chain` must bypass inference. The same contract applies to automatic report-backs so they do not consume the wrong reply grant or chain budget. A failed turn that was delivered remains a valid parent for its failure report; pre-dispatch rejection never does. Stable-key retries retain the original result and must reject a changed explicit chain choice. A retry created before a footer wording update must compare the caller's unchanged raw prompt against its saved digest while preserving the original stored wire text; changing the sender, footer policy or prompt still conflicts. The native ID and its derived Corral ID identify the same sender or target for a retry; retain the original attribution and stored wire text when reconciling those aliases across an upgrade.

Verification must cover a native busy foreground turn with no Corral-owned run, idle and background-only targets, queue versus reject, the admission/dispatch race, idempotent retry, explicit and fresh chain selection, and callback delivery or expiry. Do not infer a peer received or acted on a message from admission alone.

### Agent CLI friction reduction (2026-11-26)

Empirical audit of agent sessions from 2026-11-16 through 2026-11-26 identified repeated `exit 2` argument guesses, stdout truncation on `share` and `run` queries, and weak recovery hints. The following additive, backward-compatible improvements apply:

1. **Universal `--json` and `-n` aliases**: Accept `--json` across all machine subcommands (`list`, `search`, `show`, `export`, `share`, `peers`, `context`, `plan continue`, `describe`, `diagnose`, `run *`, `a2a *`, `send`, `skills *`), and accept `-n` as an alias for `--top` (`list`/`search`/`peers`/`run list`), `--messages`/`--last` (`show`), and `--tail` (`share`/`run events`).
2. **Low-token `share`, `run list`, `run events`, and `run result --compact`**:
   - `corral share` adds opt-in `--max-chars N` (caps `text`/`input`/`output` preview strings per event) and `--format tsv` (`seq\ttype\tname\tstatus\tsummary`). Default JSON/JSONL output remains untruncated.
   - `corral run list` adds `--format json|tsv` (`run_id\ttarget\tdelivery\texecution\tfrom_agent\tblocked_by`).
   - `corral run events` adds `--tail N` / `-n N` to inspect the latest `N` events directly.
   - `corral run result --compact` passes `compact=True` to `public_run()` so verbose message histories and host paths are omitted as documented.
3. **Consistent `ref` field and actionable recovery**: `session_payload()` adds `"ref": "<runtime>:<id>"` alongside `runtime`/`id`. `JSONArgumentParser.error()` routes `next_commands` to the failing subcommand's `describe` entry, gives explicit `search -- <keyword>` guidance on `-`-prefixed keywords, and redirects guessed `session`/`sessions`/`describe skill` subcommands. Zero-hit `search` responses include concrete `next_commands` suggestions (`--any`, `--deep --scope activity`, higher `--limit`). `corral --help` accurately notes `--ask` opt-in for `send` report-back.
