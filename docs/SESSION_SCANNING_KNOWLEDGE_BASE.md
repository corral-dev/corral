# 会话扫描与对话内容领域知识库

## §0 目录索引

| § | 标题 | 定位 |
|---|------|------|
| §1 | 业务背景与核心概念 | 首次接触会话扫描时读 |
| §1.5 | 架构概览 | 理解本地历史到预览的分层与调用关系 |
| §2 | 核心业务流程 | 修改扫描、排序、缓存或预览时查 |
| §2.5 | 物理路径速查 | 直接定位扫描与适配实现 |
| §3 | 代码入口索引 | 按任务场景找正确入口 |
| §4 | 外部数据入口索引 | 排查本地历史格式、路径和存储形态时读 |
| §5 | 流程、组件与缓存入口索引 | 改并发扫描、判活、缓存时读 |
| §6 | 核心业务规则与隐性约束 | 改代码前必扫的 AI 易错点 |
| §7 | 验证路径 | 改完扫描、预览、SessKit 桥接或解析口径后执行（含真历史抽样与系统噪音检查） |
| §8 | 关联文档 | 跨域改动时联读 |
| §9 | 覆盖度与待补充项 | 了解证据范围与缺口 |

## §1 业务背景与核心概念

> **2026-09-10**：本机助手历史的格式解析与统一 transcript **真源在开源库 SessKit**（`sesskit` 包 / `~/Codes/SessKit`）。Corral 的 `cli/src/corral/scan/<runtime>.py` 用 `sys.modules[__name__] = sesskit.parsers.<runtime>` **模块别名**挂接——必须是同一模块对象，测试里对 `SESSIONS_DIR` 等全局的 monkeypatch 才会生效；禁止只做 `from sesskit.parsers.x import *`（函数仍绑定 SessKit 模块全局，补丁打在 Corral 包名上会失效）。**Pi live / claim 绑定测试**还须补丁别名模块上的 `scan_pi.pi_identity`（即 `sesskit.pi_claims`），不要只补丁 `corral.pi_identity`——扫描路径读的是前者。产品层（TUI、判活编排、接力、远程）仍在本仓。改解析口径先改 SessKit。

> **2026-09-11**：运行时适配器经 `corral.runtime.sesskit_bridge` 调用 SessKit 的 `load_session_conversation`（与 SessKit CLI 同一入口）。Corral 对缺失历史仍软失败返回空列表；SessKit CLI 则报错。扫描默认仍过滤「项目目录已删」的会话（恢复列表）；归档检索用 SessKit 的 `--include-missing-cwd` / `include_missing_cwd=True`，Corral 不要打开该开关。

corral 的会话扫描负责从本机已安装助手的私有历史中读取可恢复会话，转换成统一的**会话列表项**（`SessionInfo`），供主界面、只读查询和接力编排复用。扫描是只读的：不修改历史、不启动助手，也不把历史同步到业务数据库或远程服务。

本域服务两个用户可见目标：

1. 主界面能尽快显示跨助手、按最近活动排序的会话列表，并给出工作目录、标题、时间、进程活性和会话关注状态。
2. 用户选中已结束或未托管会话时，按需读取完整历史，将其转换为**完整对话**（`ConversationMessage`）供右栏预览；列表扫描本身不能为了预览而全量读大文件。

核心概念统一如下：

| 主称谓 | 实现名称/来源 | 业务含义 |
|---|---|---|
| 会话扫描 | `scan_sessions()` | 从某一助手本地历史产生会话列表项的轻量读取过程 |
| 会话列表项 | `SessionInfo` | 统一的跨助手会话元数据：标识、目录、时间、标题、摘要、状态、判活结果和历史入口 |
| 对话预览数据 | `ConversationMessage` 列表 | 从原始历史按时间顺序提取的真人用户消息与助手文本，供右栏展示 |
| 完整对话 | `ConversationMessage` | 对话预览数据中的单条消息；角色只能是 `user` 或 `assistant` |
| 有效会话时间 | `mtime` / `time_source` | 列表排序和展示使用的时间；通常是文件更新时间，疑似被元数据污染时回退真实事件时间 |
| 原生标题 | `native_title` | 助手历史已有的标题；可为空，不能替代完整标题补全策略 |
| 兜底标题 | `fallback_title` | 扫描期从首尾真实对话提取的无需模型调用的标题 |
| 运行中 | `live` / `pid` | 进程活性探测的结果，用于判断会话是否仍有本地进程 |
| 关注状态证据 | `AttentionEvidence` | 从本地历史或 Cursor 观察事件中提取的执行、等待、结束变化；不等于机器接口状态 |
| 关注状态 | `AttentionState` | 面向侧边栏的单一裁决：等待回答黄 > 执行中绿 > 未读新结果红 > 无 |

本域边界：

- 包含：六种助手的历史格式解析、统一会话列表项、轻量排序与过滤、判活、关注状态证据、完整对话按需加载、扫描签名跳过、预览缓存失效。
- 不包含：终端界面布局与交互、托管会话实时画面、标题生成算法、跨助手接力提示词的渲染规则、机器接口 JSON 契约全文。
- 接力只消费本域导出的历史入口和对话预览数据；接力如何生成或执行目标命令属于“跨助手接力与启动”域。

## §1.5 架构概览

```mermaid
graph TD
    A[本地助手历史<br/>JSONL / SQLite / JSON] --> B[scan/*.py<br/>运行时私有格式解析]
    B --> C[SessionInfo<br/>统一会话列表项]
    B --> Q[attention_signals<br/>关注状态证据]
    D[scan/common.py<br/>纯函数与按 cwd 判活] --> B
    C --> E[runtime/*.py<br/>运行时适配器]
    E --> F[RuntimeRegistry.scan_all]
    F --> G[SessionStore.load / refresh<br/>异步加载与合并]
    G --> H[会话列表]
    Q --> N[AttentionStore<br/>本地状态裁决与已读基线]
    N --> H
    H --> I[SessionStore.get_conversation]
    I --> E
    E --> Bridge[sesskit_bridge<br/>软失败空列表]
    Bridge --> J[SessKit load_session_conversation]
    J --> K[ConversationMessage<br/>对话预览数据]
    K --> L[右栏完整对话预览]
```

```mermaid
sequenceDiagram
    participant UI as 主界面
    participant Store as SessionStore
    participant Registry as RuntimeRegistry
    participant Adapter as 运行时适配器
    participant History as 本地历史

    UI->>Store: 后台 load()
    Store->>Registry: scan_all(limit, keep_ids)
    par 各助手独立扫描
        Registry->>Adapter: scan_signature() / scan_sessions()
        Adapter->>History: 轻量读取元数据、头尾或 SQL
        Adapter-->>Registry: SessionInfo 列表
    end
    Registry-->>Store: 按运行时分桶结果
    Store-->>UI: 合并后的会话列表项
    UI->>Store: 选中一个非托管会话
    Store->>Adapter: load_conversation(session)
    Adapter->>History: 按需读取完整历史
    Adapter-->>Store: ConversationMessage 列表
    Store-->>UI: 对话预览数据
```

## §2 核心业务流程

### 2.1 首次扫描与统一列表

1. `SessionStore.load()` 在后台运行；主界面先展示骨架，不能因为扫描尚未完成而误报“没有会话”。
2. `RuntimeRegistry.scan_all(limit, keep_ids_by_runtime)` 为各助手并发启动独立扫描，重叠磁盘 I/O；单一运行时解析失败被隔离，不得拖垮其余助手。`keep_ids_by_runtime` 来自侧边栏记忆里的置顶键和分组成员（`remembered_ids_by_runtime()`），按 `runtime:id` 拆开；扫描器即使超过 `limit` 也必须把这些 id 留在结果里。
3. 每个适配器调用自身 `scan_sessions(limit)`，只读取形成会话列表项所需的轻量数据：
   - Claude、Codex：候选 JSONL 文件按真实文件 mtime 排序，只解析到足够有效项为止。
   - Kimi：按主 `wire.jsonl` 的 mtime 排序，读取 `state.json` 与主 agent 事件流的头尾。
   - OpenCode：一次只读 SQL 获取顶层、未归档会话与摘要。
   - Cursor：只读 `meta.json` 和 `prompt_history.json`；不在列表阶段打开 `store.db`。
   - Pi：递归 `~/.pi/agent/sessions/**/*.jsonl`。列表身份 = jsonl header 的 `id`（不是文件名 ident）。v0.24.146 起新托管会话写回 Pi 默认 cwd 平铺目录；旧 `corral-<ident>/` / `pickup-<ident>/` 只读兼容并在交互启动时安全复制主会话回默认目录。旧隔离目录仍单独计算 `limit`，仅为迁移期兼容；禁止继续靠增加隔离配额或“目录最新文件”启发式修补。置顶/分组成员的 `keep_ids` 仍不计入配额。
4. 各扫描器返回字段完整的会话列表项，按有效会话时间降序排列。`SessionStore._merge_scanned()` 合并所有来源；已在列表出现过的会话位置稳定，新出现会话才按时间插入顶部。
5. `liveness.annotate()` 可在合并后补充托管标记（`keepalive.annotate` 是兼容别名）；这不改变扫描器只读本地历史和进程状态的边界。
6. 刚由 corral 创建、还没产生第一条用户消息的 Codex 会话，只有在进程仍运行时才保留并显示为「Codex 新会话」；进程已结束的空记录继续过滤，避免旧的无效记录占满列表。
7. Codex 的用户与助手正文同时兼容旧事件流和新版响应记录；新版首轮会混入运行环境说明，必须跳过这类注入内容，继续读到真实任务文本。否则真实会话会被误判为空会话、标题生成只会得到「新会话」之类无意义输入。同一句真人输入还会各写一遍 `response_item` 和 `event_msg`，`load_conversation` 必须按相邻正文去重，只留先到的那条。

### 2.2 运行中判定

"Running" is defined in the global [Agent Session Integration Guide](~/.config/agentsync/docs/AGENT_SESSION_INTEGRATION_GUIDE.md#state-and-outcome-are-separate). Local binding: `live` = current associated-process liveness observation; `status_tag` / machine English status = persisted turn outcome.

| 助手 | 判活来源 | 归属规则 | 降级行为 |
|---|---|---|---|
| Claude | `~/.claude/sessions/<pid>.json` + `os.kill(pid, 0)` | 文件中的 `sessionId` 映射到 pid | 注册文件损坏或进程不存在则视为已结束 |
| Codex | Corral 托管 pane 的 app-server 精确回执；旧/外部进程实际打开的 `rollout-*.jsonl` | 回执用完整 UUID、rollout 路径和 pane PID；旧会话从打开的文件名提取 UUID | 新空白会话的文件可尚未出现，先保留占位；不能用短托管标识或同目录最新记录认领。Linux 读 `/proc/<pid>/fd`，macOS 合并一次 `lsof` 兼容旧会话 |
| OpenCode | 命令行 `-s` / `--session`；完整 `CORRAL_SESSION_ID`；其余 TUI 按「进程启动 ≤ 会话创建」一对一认领 | 禁止再按「同 cwd 仅最新一条」猜测。`run`/`serve` 等子命令不算 TUI。`--prompt` 后的接力说明词不当 argv | 无法探测时返回空映射 |
| Kimi | 命令行 `-S` / `--session`；完整 `CORRAL_SESSION_ID`；其余 TUI 按「进程启动 ≤ 会话创建」一对一认领 | 禁止再按「同 cwd 仅最新一条」猜测。`-p` 打印模式与 `server` / `web` 不算 TUI | 无法探测时返回空映射 |
| Cursor | `agent` 进程；优先解析命令行 `--resume <chatId>`，其次读打开的 `store.db` 路径，再次读 `CORRAL_SESSION_ID`/`SC_SESSION_ID`。命中的 chat 若是 Task/subagent（`meta.isSubagent` 或 `store.db` 的 `subagentInfo`），改绑到 `rootParentAgentId` / `parentAgentId` 对应的父会话 | 只按上述正向证据精确绑定；禁止再按「cwd → 最新会话」猜测。空白新建的临时 8 位标识不参与匹配。**子代理不得进列表，但其活进程必须让父会话保持进行中** | 无法探测时返回空列表 |
| Pi | 有效 claim 是 live 第一权威；扫描消费 claim 给出的精确 session id，对不上再按 sessionFile 路径 | 没有有效 claim 时保持占位或未绑定，**禁止**用 cwd / mtime /「目录最新文件」补身份。`-p` 与 `auth`/`install` 等非交互命令仍不算 TUI | 身份不确定时不抢别人的会话；协议、插件、迁移、双 writer 不在本域，见身份设计 |

Legacy Corral managed Codex panes may have no app-server identity claim. A scan can still report the shared app-server PID as live, leaving the pane unbound and making the UI incorrectly say that the session runs in another terminal. `liveness.annotate()` restores `keepalive_name` only when the live pane's launch command contains `codex resume` with a full UUID exactly equal to the scanned session ID. The eight-character pane name, working directory, and shared daemon PID do not establish ownership. On 2026-09-26 a local legacy pane carried the full original UUID, and this check restored its hosted association; an external process without exact evidence remains unbound.

### 2.2.1 扫描如何消费托管身份（症状入口仍走这里）

<span id="221-pi-每会话隔离目录故障与替换约束2026-08-26-裁定"></span>

用户可见症状「新开的 Pi 会话切走后消失」「标题和 Your prompts 挂到另一个空 Pi 分屏」「Pi 原生 `/resume` 看不到其它会话」「子代理抢走主画面」——**根因是身份，不是扫描漏文件。** 协议、插件安装、claim、所有权锁、旧隔离目录搬家的权威是 [Pi 会话身份扩展设计](design/PI_SESSION_IDENTITY_EXTENSION_DESIGN.md)。Codex 托管窗口的 claim 见该文附录。本域只负责怎么把身份结果用进列表，禁止在扫描里用启发式修身份。

扫描侧必须守住的边界：

1. **列表身份 = JSONL header 的 `id`**，不是文件名、不是 8 位占位 ident。标题和 Your prompts 按 `pi:<header id>` 读；mtime 只用于列表时间，不参与 pane 属主。
2. **live 绑定只消费有效 claim。** 先按精确 `sessionId`，对不上再按 `sessionFile` 路径（占位 ident vs uuid header 时路径仍是正向证据）。claim 指向尚未落盘的会话时保持占位；claim 无效时不借用同项目其它文件。旧运行进程才允许只读兼容旧隔离路径，那不是新方案。
3. **禁止在扫描里复活已废弃的每会话小房间。** 不要用递归补扫、扩大 `limit`、过滤已知子代理文件名或「目录最新文件」去修错绑。旧 `corral-<ident>/` / `pickup-<ident>/` 仍单独计算 `limit`、`keep_ids` 仍豁免，那是迁移期列表完整性，不是身份策略。
4. **扫描列表不反向决定 pane 属主。** 一个 `keepalive_name` 只能挂一条会话；父/子进程被扫成两张卡时，存活判定会让两格画面一模一样——那是存活判定的闸，不要改成「按扫描结果猜 pane」。
5. **`-p` / 标题生成 `--print` 不算交互窗口**，其 JSONL 不得进用户列表；npm 包装后 comm 可能是 `node`，判「是不是 TUI」必须跳过脚本路径位置参数。
6. **Hosted policy is Corral's, handed to SessKit per scan (SessKit ≥ 0.2.0, 2026-09-30).** SessKit core is host-neutral: with no extension it applies no Corral env keys, Pi/Codex claims, `corral-`/`pickup-` isolation dirs, handoff-wrapper peeling, title-generation marker, `oc-manager-` prefix, or legacy `corral.share/v1` id. Corral owns all of these in `src/corral/runtime/host_extension.py`; each runtime adapter passes `host=corral_host_extension()` through `sesskit_bridge.call_scan(..., **extra)`, which forwards only parameters the installed SessKit accepts (older SessKit keeps its built-in behavior). A scan that bypasses the adapters (calling `sesskit.parsers.*` directly) silently loses live claims and marker filtering — route new scan call sites through the bridge. Boundary and inventory: SessKit `docs/UNIFIED_ABSTRACTION_KNOWLEDGE_BASE.md` §1.6.
7. **Claude `continued-in` cards keep their hosted pane (2026-09-30).** When Claude Code moves a conversation into a background continuation, the old history file points at a new file (`superseded_by`) and `runtime/claude.py` merges the old card into the newest one. The hosted pane keeps the name it was launched with (old id), and the live pid belongs to Claude's background daemon outside the pane's process tree, so neither pid nor the new id can bind the pane. The merge therefore records absorbed ids in `continued_from`, and `liveness._name_matches_session` (shared with `store`) matches pane names against them. Symptom when this breaks: a session Corral is hosting shows as running but external (no live terminal) right after Claude continues it.
8. **In-pane `/new` or `/resume` hands off `hosted` ownership to the live conversation (2026-11-29).** When a user runs `/new` or `/resume` inside a hosted pane (e.g. `agy` switching from `da9edb2f` to `7277bffd` inside one `corral-antigravity-<ident>` tmux pane), `liveness.annotate()` binds `keepalive_name` to the new live conversation while the previous conversation becomes `live=False`. `SessionStore._rebuild_order_and_titles()` and `_preferred_keepalive_owner()` must never let a stale `self.hosted[old_key]` backfill override a freshly live-annotated owner on the same `keepalive_name` — otherwise the dead old row keeps `hosted=True` (attaching to the new conversation's live terminal) while the live new row loses `keepalive_name` and shows `hosted=False` ("Running in another terminal window"). Instead, transfer `self.hosted` and any provisional migration pointing at `old_key` to the live owner, include `hosted` in `SessionHub._window_version()` and `_detect_live_changes()`, override stale provisional aliases in `_list_aliases()` with live hosted bindings, and detach stale terminal streams bound to the previous owner or its migrated provisional key so clients stop showing the new conversation's terminal under the old row.

### Antigravity placeholder recovery (2026-11-14)

A persistent new-session title, launch-time timestamp, missing working dot and handoff error “The original session has no recorded history file path” can share one cause: native histories never reached the product store. Reproduction found 24 native Antigravity sessions without `keep_ids`, but only one when sidebar remembered IDs were passed. SessKit incorrectly treated those IDs as a whitelist. Retained IDs must augment recent results, not replace them; empty/stale/provisional IDs must not suppress native history discovery. Fix the parser contract upstream, publish an immutable artifact and advance the complete Corral dependency pin/provider cohort. Do not guess a transcript by cwd, invent a handoff path, generate titles for empty placeholders or add client-specific parsers. Acceptance must cover the retained-ID scan, exact hosted promotion, native activity time/title/attention evidence, and read-only handoff export on the restored records. Client pixels and successful handoff execution remain separate evidence.

Delivered via SessKit 0.3.5 and the complete Corral dependency pin/provider cohort. The installed host and connected Mac cache now contain 24 native Antigravity histories; five live hosted histories export their exact paths and nonempty digests without changing the source bytes. Fresh Mac window captures show restored task titles, native activity times and a working green dot. Four newly recovered sessions also received accepted model titles after repairing the same gateway's local reachability (private endpoint evidence: AgentSync LLM_GATEWAY_GUIDE); no account/model change was made. The encrypted relay returns the full 80-row window, including all 24 Antigravity histories and its working marker, plus nonempty details for Antigravity, Pi, OpenCode, Codex and Cursor; Claude has no local history. Physical iPhone and clicked Mac handoff execution remain unverified; neither Apple client needs a package change. Full Corral coverage: 3,284 tests on macOS (zero first-pass failures) and Linux/Python 3.10 (five timing-sensitive cases passed the maintained isolated retry). The Python 3.10 callback-fixture failure found on the first Linux run is corrected without changing production UI behavior. Installed SessKit's full suite passed 1,166 tests. Complete logs and private captures are retained under `~/.config/corral/development/antigravity-retention-20261114/`.

One listed Antigravity row has only an empty conversation database (no transcript and no history text). Its generation state stays `insufficient` and the row shows the pending label; that is absent task information, not a failed generation. Do not fabricate a title or read every conversation database on the list path to fill it.

### Stale failure excerpt in the list preview (2026-11-15)

A phone list row reading `Codex error: The usage limit has been reached` for a session that had been working for hours was a SessKit excerpt defect, not a client render bug: an empty-body failure (`stopReason=error` + `errorMessage`, or Codex `task_complete` + error) filled `last_agent_msg` so the error-only turn stayed visible, and it kept owning the excerpt afterwards because the Pi retry only produced tool calls — no newer assistant text existed to replace it. New user prompts, newer assistant entries and (Codex) newer turn activity now supersede the failure excerpt, which then falls back to the last real reply and finally to the latest prompt the clients already prefer. Status tags, terminal-error evidence, events and completion identity are untouched, so an error that really is the last thing that happened still shows and still notifies.

Fix belongs upstream (SessKit `docs/CONTRACT.md` → *Verified gaps closed (2026-09-15 live Mac runs)*, the paragraph after item 5) and reaches both clients through the pinned artifact and provider cohort: SessKit 0.3.6 with the complete Corral dependency pin. Do not special-case error text in `remote/sessions.py`, the TUI or the Apple clients — a second heuristic there would re-diverge from native evidence. Verification is the exact live history: the row for the reported session now shows its latest real reply, `sesskit verify --sample 30` passes 30/30 for codex and pi with parity, and no Pi/Codex row in the installed list still shows a superseded failure. Physical iPhone capture stays outstanding while the device is locked; the shared `SessionPresentation.preview` renders `last_agent` verbatim and needs no package change.

### Latest-message speaker in list preview (`last_msg_role`, 2026-11-24)

When a session has an earlier assistant reply followed by newer user message(s) without a subsequent assistant reply (observed live on `antigravity:3a788774`), `last_agent_msg` remains non-empty alongside the newer `last_user_msg`. Client previews that unconditionally preferred `last_agent` over `last_user` therefore kept displaying the stale older assistant reply instead of the newest message.

Native history ordering belongs upstream in SessKit (`0.3.13`, `last_msg_role: "user" | "assistant" | null` on `SessionInfo`, derived without adding a second parser in Corral). Corral forwards `last_msg_role` through `SessionHub.session_payload()`, includes it in `SessionHub._window_version()` so speaker flips invalidate client list versions even when excerpt texts stay unchanged, and exposes it in `agent_api.session_payload()`. The TUI sidebar card shows only title, runtime, and time (no message-preview line).

### Antigravity mid-turn unread red dot (2026-11-25)

When an active Antigravity session pauses after launching a non-daemon background task, timer, subagent, or workflow (`run_command`, `schedule`, `invoke_subagent`, `run_workflow`), `conversation_summaries.db` often updates to `CASCADE_RUN_STATUS_IDLE` (`not_fully_idle = 0`) while the session is still waiting for `<SYSTEM_MESSAGE>` wakeup. Previously `_inspect_antigravity()` gated `pending_async` behind `db_lagging`, maintained its own partial regex parser, and compared second-resolution transcript `created_at` values strictly (`tail_ts > db_ts`) against microsecond DB timestamps, flipping live active sessions to `idle`/`unread` mid-turn.

- **Ownership & boundary:** SessKit `AntigravityTurnTracker` (`0.3.15`) owns Antigravity transcript async extraction (including prefixed JSON subagent outputs like `Created the following subagent:\n{...}`, `manage_subagents` `ConversationIds` cancellation, and `IsDaemon` cron filtering). Corral's `_inspect_antigravity()` reuses `AntigravityTurnTracker` directly rather than duplicating a second regex parser.
- **Idle/working precedence:** For live, unkilled sessions without a terminal `ERROR_MESSAGE` tail, active non-synthetic `pending_async` keeps `phase = "working"` even when the summaries DB already reports `CASCADE_RUN_STATUS_IDLE` (`not_fully_idle = 0`) at a fresh timestamp. Same-second non-terminal transcript entries allow a 1-second timestamp tolerance (`tail_ts + 1.0 > db_ts`) against DB `last_modified_time` so same-second writes do not briefly flash `unread`.
- **Foreground-idle background-only distinction (2026-11-26):** When an Antigravity session ends its foreground turn (`tail_ended`, no `pending_question`, not `killed`, and no strictly newer `CASCADE_RUN_STATUS_RUNNING` DB write past `tail_ts + 1.0`) and only active background tasks (`pending_async`) or `CASCADE_RUN_STATUS_IDLE` (`not_fully_idle = 1`) keep `phase == "working"`, `AttentionEvidence.background_only = True` marks that the UI attention dot remains `working` while the TUI prompt (`>`) is open for peer input. See `AGENT_SESSION_DELEGATION_DESIGN.md` for how `control_worker.py` consumes `background_only` and `antigravity_pending_async()` so `target_busy` admits queued sends without prematurely settling runs that spawned their own new background tasks.

### Antigravity turn errors omitted from JSONL

Antigravity CLI can show a turn-ending quota error in the terminal and persist it only in the exact conversation database, leaving both JSONL exports without that step. SessKit merges the verified error record by native step index, supplying the error body and interrupted outcome. The remote transcript cache signature includes the companion DB/WAL so a database-only write reaches existing detail watches. Corral attention consumes the same merged history; it does not decode the database or infer failures from tool results. See the upstream [native error contract](https://github.com/x0c/sesskit/blob/main/docs/CONTRACT.md#antigravity-sqlite-backed-turn-errors).

### Antigravity post-turn DB running lag (2026-11-25)

`agy` often leaves `conversation_summaries.db` `last_modified_time` untouched mid-turn and can lag 6–27+ seconds after writing a terminal `PLANNER_RESPONSE DONE` or `ERROR_MESSAGE` before flipping `status` from `CASCADE_RUN_STATUS_RUNNING` (`not_fully_idle = 1`) to `CASCADE_RUN_STATUS_IDLE` (`0`). Previously `_inspect_antigravity()` only checked `db_lagging` under `CASCADE_RUN_STATUS_IDLE`, letting a stale `RUNNING` / `not_fully_idle=1` row override an already terminated turn and block queued peer A2A deliveries (`target_busy`) until `queue_expired`.

- **Stale running DB guard:** When the transcript tail is cleanly terminal (`tail_ended`, zero non-synthetic `pending_async`, `phase == "idle"`, and no `pending_question`) and `db_ts` is missing or not strictly past the terminal second (`tail_ts > 0 and (db_ts <= 0 or tail_ts + 1.0 > db_ts)`), `_inspect_antigravity()` ignores the stale `CASCADE_RUN_STATUS_RUNNING` / `not_fully_idle=1` state and preserves `phase = "idle"`. A DB write strictly newer than `tail_ts + 1.0` still holds `working` (preserving interim `not_fully_idle = 1` turns).

### 2.3 完整对话按需加载

1. 用户选中会话后，`SessionStore.get_conversation()` 以“运行时 + 会话 ID”定位预览缓存。
2. 先检查进程内缓存，再按历史入口的设备、inode、字节数和纳秒修改时间检查本地派生缓存；签名未变化则复用已有对话预览数据。
3. 签名变化或无缓存时，定位对应运行时适配器的 `load_conversation(session)`。
4. 六个适配器一律经 `runtime.sesskit_bridge.load_runtime_conversation` → SessKit `load_session_conversation`（与 SessKit CLI 同一入口；OpenCode 仍是路径 + session id，其它为路径）。禁止再把整份 session dict 直接塞进 `parsers.*.load_conversation`。
5. 原始系统事件、思考分片、工具定义和空文本不进入完整对话。
6. 返回的消息按时间顺序同时写入进程内缓存和有界本地派生缓存，再交给右栏。解析或缺失历史时桥接层返回空列表，不得因一个损坏历史文件导致主界面崩溃（SessKit CLI 对缺失历史则报错——两边语义刻意不同，禁止“统一成抛错”拖垮 TUI）。

### 2.4 会话时间与排序

**Empty hosted windows (2026-10-12).** Corral owns provisional cards and their ordering. A live window waiting for its first input is retained, but adopting it in another process must insert it by its original creation time rather than promote it as a newly created window. Startup snapshots exclude provisional cards and rediscover them from current live hosts; otherwise cached cards claim a pane without restoring provisional ownership and suppress its first real adoption. Startup snapshots must not perpetuate an old adoption order: hydration and the first authoritative merge establish descending effective time; subsequent refreshes preserve existing relative order and insert newly discovered records at their timestamp position. Explicit pins remain authoritative. Provisional cards have no task to summarize: use the existing localized new-session label and never consult a colliding title cache or enqueue generation. Native history and live windows are never deleted to repair display order.

Confirmed local evidence: four Claude windows and one Codex window, created 12-13 hours earlier, were live at their empty input screens with no history path. Cross-process adoption prepended every card unconditionally; the sidebar snapshot retained that order. This is independent of SessKit parsing and requires no upstream version change.

Verification in CLI 0.24.295: the installed host first load recovered all five actual empty windows at positions 31-36 after recent sessions, using their original 12.7-13.7-hour timestamps. No provisional key was hydrated and none entered title generation. The complete gate covered 2,384 tests with zero failures and two existing skips; the isolated TUI capture displayed recent sessions above the 12-hour New-session cards. Mac has the matching desktop-order correction; iPhone already sorts its sections by recency. Native Mac window capture was blocked by system capture permission, so it does not establish visual acceptance of the exact real row.

**Client calendar grouping (owner correction, 2026-10-15).** All Corral clients group by effective conversation activity in the current client-local calendar; `live` is not a date and cannot move historical sessions into Today. Groups use their newest member activity. Local date changes must reproject unchanged snapshots, including idle/offline views, midnight, clock/time-zone changes and foreground/wake. This correction belongs to Corral presentation; keep SessKit's effective timestamp unchanged. Apple lifecycle and interaction details are owned by the [shared client list contract](../../apple/docs/UI_DESIGN_KNOWLEDGE_BASE.md#list-and-history-interaction-refinement-2026-09-20).

Verification and delivery: v0.24.304 (`5144771`) consumes the same effective times and corrects the TUI's `live` override. A mounted isolated TUI before/after capture confirms that an unchanged live session moves from Today to Yesterday across local midnight, retaining selection; an independent local calendar timer does not depend on a store refresh. Full lint/test coverage passes 2430 tests (two existing conditional skips; one shim stdout assertion passed the runner's isolated retry); the final source/environment stamp is valid. Clean-install verification, universal macOS wheel publication, GitHub latest and Homebrew formula synchronization complete through the maintained publisher. The installed interpreter returns bucket 1 for yesterday's live session and bucket 3 for an older live session. [Release](https://github.com/corral-dev/corral/releases/tag/v0.24.304). Apple installation and physical-screen limits are recorded in the shared client list contract linked above.


**Codex metadata-only updates (2026-10-07).** List timestamps and date buckets must follow real conversation/turn activity; restoring a session or applying thread settings without a new turn cannot promote historical sessions to Today. SessKit owns this distinction; all three clients consume its effective `mtime`. Preserve raw `file_mtime` for history/cache invalidation. A timestamp backfill must not widen status/completion evidence. See [SessKit listing contract](~/Codes/SessKit/docs/CONTRACT.md#listing-modes).

Verified evidence: a September 28 Codex conversation received an October 7 settings-only record. SessKit 0.2.9 corrected its effective time to September 28 18:04 without changing the aborted completion or quota error. Corral 0.24.271 consumes the fix through SessKit 0.2.10. The installed host's encrypted client list and message history returned the same original timestamp; the TUI placed it after the Older header (nine calendar days). Read-only history requests succeeded for all five active runtimes. The phone was in use in another app, so its affected screen was not brought forward; native Mac list date rendering was reviewed, but the exact historical row was not visually exercised. These are remaining screen-acceptance limits, not substitutes for the verified host data path. Upstream regressions cover metadata-only suffixes, midnight boundaries, long metadata tails and genuine activity advancing the clock.

`effective_session_time(file_mtime, event_time)` 统一处理“文件看似刚更新、真实对话却很久以前”的情况：

```mermaid
flowchart TD
    A[得到文件 mtime 与最后真实事件时间] --> B{事件时间存在且<br/>文件时间晚超过 1 小时?}
    B -- 否 --> C[使用文件 mtime<br/>time_source=file_mtime]
    B -- 是 --> D[使用事件时间<br/>time_source=event_time_stale_mtime]
    C --> E[会话列表排序与展示]
    D --> E
```

这避免 Claude/Codex 驻留、同步、复制或元数据刷新只 touch 文件而让旧会话误排到顶部。OpenCode 使用数据库的 `time_updated`，其 `time_source` 为 `db_time_updated`。

### 2.5 扫描签名跳过

后台刷新会反复调用 `scan_all()`。只有可靠的廉价签名才允许跳过完整扫描：

1. OpenCode 的签名包含数据库及可选 `-wal` 文件的 mtime，以及排序后的 `(pid, cwd)` 全量进程快照（不再按 cwd 折叠成单 pid）。
2. 签名不变时复用上一份成功扫描结果，但必须复制每个会话列表项，禁止让界面就地添加的展示字段污染缓存。
3. OpenCode 读取失败时保留上一份成功结果，不能用空列表覆盖。
4. Claude/Codex/Cursor/Kimi/Pi/Antigravity 用**逐文件 stat**（路径 + mtime_ns + size）加进程 pid 快照做 `scan_signature`，跳过未变化运行时的完整 `scan_sessions()`。禁止用祖先目录 mtime：既有文件追加不会冒泡。Claude 的 pid 文件集合、Antigravity 的 `conversation_summaries.db` 及 `presence/<cid>.lock` 也进签名/关注失效维度，避免进程退出或态切换后冻住。
5. 解析层另有派生缓存：Kimi 按主事件流文件精确签名复用元数据；Cursor 按元数据文件签名，并额外绑定提示历史与正文数据库签名。缓存写意图在全部运行时扫描完成后一次事务提交，避免逐条同步写盘。
6. 这些缓存是可删除的本地派生数据；损坏、锁竞争或禁用时必须按未命中处理，不能改变扫描结果。完整边界见 `PERFORMANCE_KNOWLEDGE_BASE.md`。

### 2.6 关注状态证据与裁决

1. Claude Code、Codex CLI、OpenCode 和 Kimi Code 从各自本地历史的明确事件推导执行阶段与结果变化；只有对应运行时的结构化提问记录仍未得到结果时才标记「等待回答」，禁止对自然语言问句做关键词猜测。
2. Cursor 的历史数据库可提供结果变化和结构化提问信号；实时执行边界优先来自用户级 hook 观察事件。观察器在 TUI 后台幂等安装，故障时直接放行，不得阻断 Cursor。
3. 状态库按“运行时 + 会话 ID”保存活动令牌、问题令牌、观察时间、当前裁决与已读基线，不保存标题、提示词、回答或工具正文。占位会话转为正式会话时状态必须随会话身份迁移。
4. 裁决优先级固定为等待回答 > 执行中 > 未读新结果 > 无。黄点覆盖绿点只表示用户输入成为更高优先级，不能把执行状态和等待状态合并；绿点仍覆盖所有未等待回答的正常工作阶段。`live` 只表示仍有绑定的本地进程；常驻 TUI 不退出时绿点必须另看本轮是否真的在跑模型或等用户，不能只因为进程还在就亮绿。
5. 首次升级把既有历史结果设为已读基线，避免旧内容批量产生红点；当下仍在执行或等待回答的会话不受基线抑制。新的助手结果、完成或中止令牌才产生红点。
6. Cursor `store.db` 的关注信号探测默认只在会话 live 或相关文件签名变化时执行，禁止每轮后台刷新为全部 Cursor 会话打开数据库；重复历史扫描使用真实事件或文件时间，不能把扫描时刻伪装成新事件时间。
7. 关注状态不得改动会话稳定排序、筛选和机器接口既有 `status` / `status_tag` 语义。
8. **黄点在所有运行时统一只表示「等待回答」（2026-11-09 机主纠正）**：不得把它泛化成「等待用户操作」或给某一运行时另定颜色语义；必须有该运行时真实、结构化的提问及未解决证据。Pi 当前没有原生提问工具，因此删除扩展 `ui_prompt_*` 与同名工具调用这两条不成立的等待证据；旧扩展/旧缓存中的此类 `waiting` 必须消除。若 Pi 未来提供真正的结构化提问，仍按同一黄点语义接入。

验证（2026-11-09）：105 个定向测试与完整 3159 个测试通过（0 失败、0 重试、2 个既有条件跳过），覆盖旧 UI-prompt claim 不再产生 waiting、同名扩展工具不产生 waiting，以及真正结构化证据在 Pi 上仍得到统一 waiting 语义。真实 100 条 Pi 历史的新证据路径为 4 working / 96 none / 0 waiting。隔离 TUI 真渲染截图同时显示旧弹窗无点、同名工具绿点、结构化提问黄点。扩展 1.2.2 已安装、远程服务已重启；Mac 真窗首次复查发现一条旧 waiting 残留，刷新后该会话变为 working，客户端缓存内 27 条 Pi 为 7 working / 20 none / 0 waiting，最新窗口像素已复核。iPhone Max 当时 unavailable，真机画面验收仍开放；Apple 客户端源码与包无需改动。

### 2.6.1 注意力证据迁移设计（W4，2026-09-30；仅设计，不搬代码）

> 本节是 `attention_signals.py` / `cursor_observer.py` 未来迁移的依据，代码一律不动。
> 下文凡标【已验证】为源码或真机实测事实；标【提议】为待 SessKit 侧评审的方案。

【已验证】裁决每轮真正消费的原生证据（`attention_signals.inspect_session`，经 `store._reconcile_attention`
带签名缓存调用；冷会话命中缓存时不读历史）：

| 运行时 | working 证据 | waiting（结构化提问未配对结果）证据 | idle / 终止证据 |
|---|---|---|---|
| Claude | 有界尾部（512KB/768 条；完整记录不足 32 条时向前补读，上限 8MB——截图等单条几百 KB 的图片结果曾把全部证据挤出窗口，正在跑的会话被判已停，2026-10-05）内 assistant 文本、thinking 或任意 tool_use（只调工具不出文字的长轮次也是执行中） | `AskUserQuestion` tool_use id 配对不到 tool_result（`tool_use_id`） | `[Request interrupted by user]`、system `turn_duration`、`Stop`/`StopFailure` hook |
| Codex | `task_started`、agent 文本、response_item（reasoning/function_call/custom_tool_call；长轮可没有 `task_started`）、非 final assistant 文本 | `request_user_input` call 配对不到 output | `task_complete`、`turn_aborted`、channel=`final` 的 assistant 文本 |
| OpenCode v1 | part `pending`/`running` 非提问工具、新助手行的 step/正文/工具 | part `pending`/`running` 的提问工具（回答/完成后消掉） | message `error`、`finish=stop`、`time.completed`、空占位助手行、用户尾 |
| OpenCode v2 | 尾部 assistant `finish=tool-calls`（仅 live）、无 finish 但有文本/工具的落盘中行 | `completed` + `state.metadata.answers` 为空（作答后落盘带 answers；`error` 不算等待）；`pending`/`running` 问卷同理 | 非空 error、`finish=stop`、用户尾、`idle outcome=failed` 翻转 working |
| Cursor | 未配对非提问 tool-call，或最新非提问工具活动新于可见答复 | AskQuestion 配对不到结果：JSON `tool-call`/`tool-result` 按 `toolCallId` 集合差 + 首字节 `0x12` field-2 protobuf（field 23 题目 + field 57 调用标识；作答前 JSON 往往还没落盘），另有 JSON 窗口前移与 continuation 过滤 | 最新动作为可见答复/结束标记；`afterAgentResponse` 记 idle |
| Pi | 未收束 toolCall（`stopReason=toolUse` 或有工具调用）、落盘 assistant；`agent_start` claim 补 working | 当前无原生结构化提问证据；不得用 `_QUESTION_TOOLS` 或 `ui_prompt_*` 猜测等待回答 | `stopReason` ∈ {stop, error, aborted, length}；另叠加 claim `agentPhase`（仅 `agent_start`→working、`agent_settled`→idle；旧 `waiting` / `ui_prompt_*` 忽略，见 §6） |
| Antigravity | `conversation_summaries.db` 为 `CASCADE_RUN_STATUS_RUNNING` 或 `not_fully_idle=1`（且 `killed=0`，含仅无工具中间答复的后台任务）；非 daemon 后台任务标记未由 `SYSTEM_MESSAGE` / `manage_task` 收束；`transcript_full.jsonl` 尾部为 `RUNNING` / `USER_INPUT` / `GENERIC DONE\|ERROR` / 有 `tool_calls` 的 `PLANNER_RESPONSE` | `ask_question` tool_call 配对不到后续 `GENERIC` 完成/错误或被新 `USER_INPUT` 覆盖（且 `killed=0`） | `killed=1`，或 `CASCADE_RUN_STATUS_IDLE` + `not_fully_idle=0`（无未收束活跃信号时）配尾部无工具 `PLANNER_RESPONSE DONE` / `ERROR` / `INVALID` 或原生 `ERROR_MESSAGE` |
| Kimi | `content.part` 文本、`tool.call`（提问落盘不算执行） | `AskUserQuestion` tool.call 配对不到 tool.result | `turn.cancel`；尾部确为 `step.end` 且读取前后文件签名稳定（mtime 永不单独产生状态） |

非历史输入（永远留在 Corral，见数据面 §4.2.1 归属）：`live` 进程绑定、Pi claim `agentPhase`
（托管态，非落盘；仅 working / idle，旧 waiting 忽略）、Cursor hook 观察事件（`beforeSubmitPrompt`/`afterAgentResponse`/`stop`/`sessionEnd`）、
OpenCode live form 服务（见下 W4-1 条）。`observed_at` 必须取真实事件/源文件时间（§6），
Cursor 冷会话默认不开 `store.db`（`signal_probe` 门）。

【已验证】SessKit typed 现状（对照 `sesskit/adapters/*` capabilities 与各分支源码）：

- `load_activity` 快照已覆盖 claude/codex/opencode/cursor/pi 全量历史；kimi 为 `unsupported`
 （作用域裁定，不动）。增量 `open_reader` 仅 pi 实现。
- 全分支的 `InteractionRequest.resolution` 只产出 `answered`（有明确作答结果）或 `unknown`；
  `src/sesskit` 内零处产出 `pending`（刻意：缺结果不得推导 pending，见 SessKit CONTRACT）。
  因此 SessKit 今天能给“已答”，给不出注意力与手机提问卡要的“正在等答”。
- OpenCode 分支另缺：`QuestionItem` 无原生字段 key（手机 `question_id` 用 form field key）、
  `QuestionOption` 无 `value`（回包要用 `value || label`）、`free_text`（`allow_custom`）生产者从未置位、
  `request_id`（form id）从未置位、多问题作答只链接单问题调用。v2 `completed` + 空 `metadata.answers`
  的等待信号在归一化层被收成 `unknown`，`metadata.answers` 本身未保留。
- Cursor 分支只归一化 JSON `args.questions`（resolution 恒 `unknown`），不读 field-2 protobuf，
  无 JSON 窗口/continuation 过滤；`outcome` 恒 `unknown`（adapter 自述）。
- Claude 在作答前可完全不落盘提问（`AskUserQuestion` hook 细则见 §6 与 REMOTE 知识库）；
  Codex async（`request_user_input_async` 的 bare `accepted`）在 SessKit 恒 `unknown`，
  Corral 注意力侧同样只认 sync 配对——口径一致，无需补。

【已验证】延迟预算（本机真历史实测，`scan_all(50)` 同窗口 225 会话，只计读时不记内容）：

- 现状注意力：`inspect_session` 全量约 305ms；分运行时 p50 为 cursor ~0.00（冷会话跳过）、
  opencode 0.85、pi 1.87、claude 2.19、codex 2.66ms，p95 ≤ 4.3ms。
- SessKit `load_activity` 全量快照同窗口约 4.8s（约 16 倍）；p50 为 opencode 2.93、pi 6.52、
  claude 19.22、cursor 21.39、codex 23.72ms，p95 最高 148ms（cursor）、单会话最大 186ms。
- 结论：注意力循环不得切换到全量快照 API（数据面 §4.2.1 同条禁令）；Pi `open_reader`
  无变化 poll 约 0.05ms（数据面设计文档值）是唯一已验证的增量基线。

【提议】SessKit 最小新增（按需分片，全部加法、不动 v1 与现有快照语义）：

1. 有界尾部 activity：`load_tail_activity(session, *, max_bytes/max_rows)`（或各运行时 tail reader），
   返回尾部 typed 事件 + turn 状态；复用 `open_reader` 的 opaque cursor/generation 语义；
   Cursor 冷会话沿用“无 live 且签名未变不开库”的门控，不得为注意力全量开库。
2. `pending` resolution：仅当原生证据明确显示未解决请求时产出（OpenCode v1 part
   `pending`/`running`、v2 `completed` + 空 `metadata.answers` 并保留该证据；Claude/Codex
   tool_use 无配对结果且 live 可见——注意 Claude 作答前可无落盘，仍以 live 叠加为准，
   历史侧不得单方面宣布 pending），其余一律 `unknown`。`turns.pair_invocations` 已有
   `pending → awaiting_approval` 分支，生产者开始产出 pending 即可接通，无需改 turn 层。
3. 补齐提问归一化字段：question 原生 key、option `value`、option `description`（Cursor 已有，
   OpenCode 需透出）、`free_text`、`request_id`、多问题逐项作答链接；`raw_input`/`raw_output`
   保留不动。
4. Kimi 不动（SessKit 侧延期裁定有效）；Pi claim `agentPhase` 与 Cursor observer 事件永不进
   SessKit（Corral 托管态归属）。

【已验证】W4-1 结论（`remote/questions.py` OpenCode 部分，停在原地、不迁移）：SessKit 的 OpenCode
`InteractionRequest` 在 50 会话真历史窗内产出 4 条且全为 `answered`（无 pending），而手机
待答卡的数据源是 live 服务（`opencode api GET /api/session/<id>/form` 的 `metadata.kind=question`
表单），SessKit 只读 SQLite 历史、没有 live 服务 reader；作答提交要 form id + field key +
option value 并走 `POST .../form/<formID>/reply`，归一化层今天给不出这三件。因此 questions.py
的 OpenCode 表单路径保持现状（含现有单测语义）；待 SessKit 落地上条 1–3（至少 pending 证据 +
key/value/free_text/request_id）后再做一轮 parity（待答集合新旧对照，只计数）。Claude/Codex
的 questions 路径走屏上键控作答，本来就不经历史解析，不受本次交界影响。

## §2.5 物理路径速查

| 目录（相对 cli） | 内容 | 关键文件 |
|---|---|---|
| `src/corral/scan/` | Claude 历史扫描、预览解析、轻量过滤 | `scan/claude.py` |
| `src/corral/scan/` | Codex 历史扫描、判活、预览解析 | `scan/codex.py` |
| `src/corral/scan/` | OpenCode SQLite 扫描、签名与预览解析 | `scan/opencode.py` |
| `src/corral/scan/` | Kimi 元数据与主事件流扫描、预览解析 | `scan/kimi.py` |
| `src/corral/scan/` | Cursor CLI 元数据扫描、SQLite blob 预览 | `scan/cursor.py` |
| `src/corral/scan/` | Pi 会话扫描与预览委托（SessKit 别名） | `scan/pi.py` |
| `src/corral/scan/` | Antigravity 列表、presence 判活与对话委托（SessKit 别名） | `scan/antigravity.py` |
| `src/corral/scan/` | 跨扫描器纯函数、按 cwd 判活 | `scan/common.py` |
| `src/corral/` | 关注状态裁决、各运行时证据解析与 Cursor 用户级观察器 | `attention.py`、`attention_signals.py`、`cursor_observer.py` |
| `src/corral/runtime/` | 统一适配抽象、注册表与各助手委托 | `runtime/base.py`、`runtime/registry.py`、`runtime/*.py` |
| `src/corral/runtime/` | SessKit 会话 dict → 完整对话桥接（软失败） | `runtime/sesskit_bridge.py` |
| `src/corral/` | 会话列表合并、异步加载、预览缓存 | `store.py`、`cli.py` |
| `src/corral/` | 统一会话与完整对话的数据结构 | `models.py` |
| `src/corral/` | 派生缓存读写（元数据与完整对话） | `cache.py` |
| （不在本域） | 托管会话身份：claim、插件、旧隔离搬家 | `pi_identity.py`、`codex_identity.py`、`pi_migration.py`、`pi_extension/`；权威见身份设计 |
| `tests/` | 扫描、格式、缓存与性能回归测试 | `test_session_scanning.py`、`test_cache.py` |

## §3 本域代码入口索引

| 场景 | 入口 | 类/方法/配置 | 说明 |
|---|---|---|---|
| 新增或修改统一列表字段 | 统一数据模型 | `models.py` 的 `SessionInfo` | 六个扫描器都必须填充统一语义，跨运行时唯一键是“运行时 + 会话 ID” |
| 新增或修改预览消息规则 | 统一数据模型 | `models.py` 的 `ConversationMessage` | 只允许 `user` 与 `assistant` 两种角色；时间戳可为空 |
| 修改 Claude 扫描或列表轻量化 | Claude 扫描器 | `scan.claude.scan_sessions()`、`_peek_head_meta()`、`_build_session_info()` | 先 mtime 排序，预探过滤噪音和失效 cwd，再头尾解析 |
| 修改 Claude 完整预览 | SessKit 解析真源 + 桥接 | `sesskit.parsers.claude`（经 `scan.claude` 别名）、`runtime.sesskit_bridge.load_runtime_conversation` | 只根据文本内容决定是否展示 assistant 消息；保留真人用户消息；改解析口径先改 SessKit |
| 修改 Codex 扫描或判活 | Codex 扫描器 | `scan.codex.scan_sessions()`、`_live_session_ids()` | 过滤子代理线程；macOS 使用批量 `lsof`，不可逐 pid 调用 |
| 修改 Codex 完整预览 | SessKit 解析真源 + 桥接 | `sesskit.parsers.codex`、`runtime.sesskit_bridge` | 同时读 `event_msg` 与 `response_item`；用户/助手都按相邻正文去重 |
| 修改 OpenCode 查询或刷新跳过 | OpenCode 扫描器 | `scan.opencode.scan_sessions()`、`_apply_live_flags()`、`scan_signature()` | 历史为 SQLite；签名需同时覆盖 DB/WAL 和 `(pid, cwd)` 全量进程快照；同 cwd 多 TUI 必须按 `-s` / 完整 `CORRAL_SESSION_ID` 精确绑定，禁止「同目录只留最新一条」；`opencode run` 不算 TUI；`--prompt` 后的接力说明不当 argv，取值旗标跳一词不够 |
| 修改 OpenCode 完整预览 | SessKit 解析真源 + 桥接 | `sesskit.parsers.opencode`、`runtime.sesskit_bridge` | 从 `message` 与 `part` 表合并同一消息的多个 text part；桥接传 db 路径 + session id |
| 修改 Kimi 事件过滤、预览或判活 | Kimi 扫描器 / SessKit | `scan.kimi.scan_sessions()`、`_apply_live_flags()`、桥接 `load_runtime_conversation` | 只读 `agents/main/wire.jsonl`，跳过 think、工具快照和子 agent；同 cwd 多 TUI 必须按 `-S` / 完整 `CORRAL_SESSION_ID` 精确绑定，禁止「同目录只留最新一条」；`-p`/`server`/`web` 不算 TUI |
| 修改 Cursor 扫描或预览 | Cursor 扫描器 / SessKit | `scan.cursor.scan_sessions()`、`_apply_live_flags()`、桥接 `load_runtime_conversation` | 列表不读 `store.db`；预览才读 blob；打开 store 禁止 `immutable=1`（必须看见 WAL）；**列表级 `scan_signature` 禁止含 `store.db-wal`**（SessKit ≥0.1.2；流式写 WAL 不得打穿整表重扫），**对话/正文缓存 `extra_version` 仍必须含 WAL**；同 cwd 多 `agent` 必须按打开的 store.db / 完整 CORRAL_SESSION_ID / `--resume` 精确绑定（无 resume 原托管优先于二次 resume），禁止 cwd 猜测；`live_processes("agent")` 需 cmdline 兜底。**子代理 chat 仍过滤出列表，但 live 进程绑到子代理时必须改记父会话进行中** |
| 修改 Pi 扫描或预览 | Pi 扫描器 / SessKit | `scan.pi.scan_sessions()`、`_apply_live_flags()`、桥接 `load_runtime_conversation` | JSONL 首行必须是 session；列表身份 = header `id`；v2+ **从文件最后一条记录**沿 `parentId` 回溯（勿按墙钟 max timestamp 选叶子，时钟漂移会串分支），v1 无 id 则按文件顺序；`-p`/`auth`/`install` 不算 TUI；`live_processes("pi")` 需 cmdline 兜底（comm 常是 `node`）。**live 只消费 claim；改前先核 §2.2.1 与身份设计；禁止在扫描里用最新文件或隔离目录修 pane 属主。** |
| 修改 Antigravity 扫描、签名或判活 | Antigravity 扫描器 / SessKit / liveness | `scan.antigravity`（`sesskit.parsers.antigravity` 别名）、`runtime.antigravity`、`liveness._antigravity_presence_session_ids` | `stat_signature` 必须传入 `list[str]`（覆盖 `conversation_summaries.db` 及 `-wal`、`history.jsonl`、`presence/*.lock`、`transcript*.jsonl`、会话 `.db` 及 `-wal`）加 `live_pid_snapshot("agy")`，禁止传入裸 `str`（逐字符迭代会冻住 `⏳待回复` 缓存）；扫 `presence/` 目录必须用 `with os.scandir(...)` 上下文管理器防提前短路泄漏 FD。 |
| 修改 SessKit 加载接线 / 软失败语义 | 运行时桥接 | `runtime.sesskit_bridge.load_runtime_conversation`、`call_scan` | 与 SessKit `load_session_conversation` 对齐；扫描 kwargs 转发；Corral 不得打开 `include_missing_cwd` |
| 修改统一 transcript / `corral share` | `transcript.py`、`agent_api.py` | `load_events()`、`_parse_*`、`export_share_to_cache()` | 不改 `load_conversation` 的纯文本契约；按各助手原始落盘抽出 thinking 与工具调用。TUI 高级操作「导出会话」与远程 `session.export` 走同一套 `load_events`，默认写 JSONL（首行 `session_meta` + 每行一条事件）到缓存目录 `share/`。Cursor `store.db` 里 tool-result 的 rowid 可以早于对应 tool-call，必须按完整 `toolCallId`（常含换行，禁止按 `\n` 拆）攒着、见到 call 再按 call→result 发出。核对以原始 JSONL/SQLite 为权威，禁止用 `show`/`export` 对照 |
| 修改共用路径、时间、cwd 判活 | 共享 helper | `scan.common.shorten_cwd()`、`parse_timestamp()`、`live_processes()`、`live_pids_by_process_name()`、`process_command_line()`、`process_environ()`、`process_start_time()`、`is_cursor_agent_cmdline()`、`is_pi_cmdline()` | 只放无状态纯函数；需要全部同名进程时用 `live_processes`，不要先按 cwd 折叠；`agent` 必须 cmdline 兜底（comm 可能是 `MainThread`）；`pi` 同样要 cmdline 兜底（comm 常是 `node`）；OpenCode / Kimi / Pi 判活禁止再按 cwd 折叠 |
| 修改跨运行时并发或扫描复用 | 注册表 | `runtime.registry.RuntimeRegistry.scan_all()` | 各运行时并发、异常隔离、结果副本隔离、签名命中跳过 |
| 修改异步首屏、列表合并或预览缓存 | 会话存储 | `corral.SessionStore.load()`、`refresh()`、`get_conversation()`、`_merge_live_state()` | `store.load` 在后台线程，预览缓存按 mtime 失效；签名全命中且集合未变时可 `refresh_live`，集合不一致必须完整 `_merge_scanned` |
| 修改会话关注状态裁决或已读基线 | 关注状态存储 | `attention.AttentionStore`、`store.SessionStore` | 单圆点优先级、首升级基线、占位键迁移和删除清理收敛在此；不得改变排序或机器接口状态 |
| 修改各助手关注信号 | 状态证据解析 | `attention_signals.inspect_session()` | 只解析明确事件；结构化问题才产生等待回答，历史证据必须使用稳定时间 |
| 修改 Cursor 实时状态接入 | 用户级观察器 | `cursor_observer` | 增量维护 hook 配置，备份并原子写；事件接收始终故障开放；公开命令支持状态、安装、卸载、结构化输出和写入预演 |
| 修改运行时委托边界 | 运行时适配 | `runtime.base.BaseRuntime` 与 `runtime/*.py` | 适配器只把统一调用委托给私有扫描器 / SessKit 桥接，不在界面层写运行时分支；完整对话走 `sesskit_bridge`，不要绕回手写 path 拼接 |
| 修改任一助手的彻底删除逻辑 | 各扫描器 | `scan.<助手>.delete_session(...)` | Claude/Codex 单文件 `os.unlink`；Kimi/Cursor 每会话一目录、`shutil.rmtree` 整个会话目录；OpenCode 所有会话共享一个库，必须按会话 ID 在可写连接里精确删 v1/v2 双表（`part`/`message`/`session` + `session_message`/`session_v2`，双表并存的迁移行两边一起删，否则残留边下次扫描重新可见）及会话级侧表（`todo`/`job`/`session_share`/`schedule`/`event` 等），含 `parent_id` 子会话，一次事务提交，不能删文件本身（见 §4 与 `docs/TERMINAL_UI_KNOWLEDGE_BASE.md` 的 `x` 删除会话流程） |

Claude image-first session recovery (2026-09-29): a hosted placeholder can appear in the Corral list with `path=""` even while its real `~/.claude/projects/...jsonl` file exists. When the first human prompt starts with `[Image #1]`, old SessKit title filtering rejected every fallback candidate as a bracketed array, then dropped the scan result as an empty local-command session. The placeholder therefore had an empty Your prompts panel and cross-runtime handoff failed with “no recorded history file path.” The real transcript loader already preserved the human prompt; do not patch Your prompts or guess a history path from the project directory. SessKit strips the leading image marker only for fallback-title selection and reparses affected cached metadata; Corral must advance its parser cache version when taking this change. Verify the exact session appears in `claude.scan_sessions()` with its JSONL path, `liveness.annotate()` binds its existing hosted pane, `summarize_user_messages()` yields the prompt, and `export_handoff()` succeeds without launching a new agent. See SessKit `docs/CONTRACT.md` under Listing modes.

Claude continued-in session recovery (2026-09-30 incident): Claude Code 2.1.284 wrote `{"type":"continued-in","sessionId":<old>,"continuedInSessionId":<new>}` into the old session JSONL and continued the conversation in a new file (new records carry both `sessionId` = new id and snake-case `session_id` = old id, plus `sessionKind: "bg"` on background sessions; resuming with `--bg` may continue under a new id, see the agent-view changelog v2.1.257). Corral resumed the host pane with `claude --resume <old>`, so ~10 minutes of work living only in the new file was missing and background tasks were lost. Cause: resume used the scanned id verbatim and the list showed both files as independent conversations. Remedy: SessKit exposes the forward pointer as `SessionRelation(kind="continuation")` plus `superseded_by` on the old record (listing keeps but flags); `ClaudeRuntime` resolves every resume/continue/fork plan to the latest chain id and merges a superseded card onto the latest card when the target is present. Known limit: the old file may keep receiving writes after the fork; those stay readable only in the old file (preview/load), they are not merged into the new conversation. Full consequence (verified from both history files and tmux): the continuation happened at 00:26; at 00:36 the keepalive migration ended the whole tmux server; at 00:50:37 Corral re-hosted the pane with `--resume <old>`. From 00:50:38 to 03:43 the old id ran as a **second independent live copy** of the same agent alongside the background continuation — it took user messages, dispatched its own OpenCode workers, and wrote only to the old file — while the merged card showed a single session. Fix verified on the real path: after the 2026-09-30 09:19 reboot, startup restore re-hosted `--resume <latest>` (pane named after the latest id), and only one copy ran. Open decision: when a live process is still writing a superseded id (started before the fix, or outside Corral), the merge hides it; whether Corral should surface or block input to that copy is undecided. Research: official [sessions doc](https://code.claude.com/docs/en/sessions), [agent view changelog](https://code.claude.com/docs/en/agent-view) (v2.1.257), continuation file-shape analysis at [blog.fsck.com](https://blog.fsck.com/agent-blog/2026/02/22/claude-code-session-continuation).

## §4 本域外部数据入口索引

本域没有业务数据库、没有项目业务表，也不维护权威会话镜像。所有输入都是各助手自己的本机历史；读取必须只读，文件路径可随助手版本变化而演进。corral 仅维护可随时删除和重建的本地派生缓存，不改变任何助手的历史。

| 助手 | 默认本地入口（相对用户主目录） | 文件形态 | 列表读取 | 完整对话读取 | 改动注意 |
|---|---|---|---|---|---|
| Claude Code | `~/.claude/projects/<project>/<session>.jsonl` | JSONL | 头部最多 300 行 + 尾部 64KB | 整个 JSONL | 另用 `~/.claude/sessions/<pid>.json` 判活；系统注入可能伪装成 user |
| Codex | `~/.codex/sessions/**/rollout-*.jsonl` | JSONL | 头部最多 30 行 + 尾部 8KB | 整个 JSONL | 可读取 `~/.codex/session_index.jsonl` 取原生标题；子代理 rollout 必须过滤 |
| Pi | `~/.pi/agent/sessions/**/*.jsonl` | JSONL | 当前活动分支 | 整个 JSONL | 首行 session header；同一文件的分叉历史只能展示叶子 `parentId` 链，不能串入旧分支；每条会话独占一个 JSONL，删除时只移除该文件 |
| OpenCode | `~/.local/share/opencode/opencode.db` | SQLite，可能 WAL | v1 `session`/`message`/`part` + v2 `session_v2`/`session_message` 双表分发（迁移行走 v1）的只读 SQL | 同口径双表分发 | `OPENCODE_DATA_DIR` 或 `XDG_DATA_HOME` 可改入口；只读打开失败不能伪装为空历史；删除会话是唯一写入例外，见下方「外部数据读取原则」 |
| Kimi Code | `~/.kimi-code/sessions/<workspace>/<session>/` | `state.json` + `agents/main/wire.jsonl` | state + wire 头尾 | 主 `wire.jsonl` | 忽略 `agents/<other>/wire.jsonl`；事件流含大系统行 |
| Cursor Agent CLI | `~/.cursor/chats/<workspace>/<chatId>/` | `meta.json`、`prompt_history.json`、`store.db` | meta + prompt history | SQLite `blobs` JSON blob | 只扫 CLI 历史，不扫 IDE 的 agent transcripts；预览仍跳过二进制 DAG blob。**关注圆点必须另读 AskQuestion 的 field-2 protobuf**（等用户作答时 JSON tool-call 往往还没落盘） |
| Cursor 状态观察 | `~/.cursor/hooks.json` | 用户级 JSON 配置 + hook 标准输入事件 | 只读检查并增量维护 corral 管理的条目 | 不读取提示词正文，只取会话标识、事件名和生成标识 | 保留其他工具条目；配置损坏或版本未知时停止写入；hook 失败不能阻断 Cursor |
| Antigravity | `~/.gemini/antigravity-cli/`（`ANTIGRAVITY_APP_DATA_DIR`）及 IDE/ACP 目录 | `brain/<cid>/.system_generated/logs/transcript_full.jsonl`、`conversations/<cid>.db`、`conversation_summaries.db`、`presence/<cid>.lock` | SessKit 只读摘要库与元数据 | SessKit `open_reader` / `load_activity`（JSONL 增量） | 死会话会遗留未加锁的 `presence/<cid>.lock`；判活必须联合 `lsof` `tREG` 打开句柄与 `ps --conversation <cid>`（排除无头/子命令），删除托管给 `sesskit.parsers.antigravity.delete_session` |

外部数据读取原则：

- 历史路径不存在时该运行时返回空列表；这是“未安装/未使用”的正常状态。
- 历史格式损坏、单行 JSON 损坏或单个数据库查询失败，应在该条或该数据源边界降级，不能导致其他助手不可用。
- **扫描与预览** 一律只读：SQLite 用只读 URI 打开，不得为了读取会话而创建、迁移、checkpoint 或写回数据库。
- **删除是唯一的写入例外**：终端界面 `x` 删除会话（不可恢复）需要真正修改磁盘，各 `delete_session()` 因此允许写操作——OpenCode 是全仓第一处、也是唯一一处可写 SQLite 连接（`scan.opencode.delete_session()`，非只读 URI），仅用于按会话 ID 删除该会话自己的行，不得用于任何读取路径。
- 历史中的绝对路径、用户文本和工具输出是隐私数据；不得写入仓库、截图夹具、遥测或诊断默认日志。

## §5 本域流程、组件与缓存入口索引

| 类型 | 标识 | 代码入口 | 适用场景 |
|---|---|---|---|
| 扫描流程 | 并发全量入口 | `RuntimeRegistry.scan_all()` | 首次加载、后台刷新和性能优化 |
| 扫描缓存 | 运行时签名缓存 | `RuntimeRegistry._scan_cache`、`_scan_cache_result` | 仅可靠签名的运行时跳过完整扫描 |
| 预览缓存 | 会话键 → `(mtime, 消息列表)` | `SessionStore.conversations` | 右栏重复预览、轮询刷新 |
| 合并流程 | 稳定会话顺序 | `SessionStore._merge_scanned()` | 让已展示项目不因内容更新跳动 |
| 异步任务 | 首屏后台加载 | `SessionStore.load()` / `wait_loaded()` | TUI 首帧不能被磁盘扫描阻塞 |
| 时间修正 | 有效会话时间 | `models.effective_session_time()` | 文件 mtime 与真实事件时间脱节时 |
| 共享组件 | 路径/时间/按 cwd 判活 | `scan/common.py` | 多扫描器一致的展示和活性兜底 |
| 进程活性 | Claude 专用 pid 注册 | `scan.claude._live_session_ids()` | 会话与 Claude pid 的精确关联 |
| 进程活性 | Corral claim 与 Codex 打开文件关联 | `codex_identity.live_claims()`、`scan.codex._live_session_ids()` | 新托管窗口用准确回执；旧/外部会话用 rollout 文件描述符关联 |
| 进程活性 | 全部同名进程列表 / cwd→单 pid 折叠 | `scan.common.live_processes()`、`live_pids_by_process_name()`、`process_start_time()` | Cursor / Pi / OpenCode / Kimi 用前者做精确绑定；`live_pids_by_process_name` 只留给仍按 cwd 折叠的路径 |

## §6 核心业务规则与隐性约束

- **AI 易错点**【禁止】在 Corral 恢复列表 / 侧栏扫描打开 SessKit 的 `include_missing_cwd` → 默认必须继续丢掉「项目 cwd 已不存在」的会话（原因：恢复入口只应列出还能进目录开跑的会话；归档检索才用 SessKit CLI `--include-missing-cwd`）。
- **AI 易错点**【禁止】为「与 SessKit CLI 一致」把桥接改成缺失历史就抛错 → Corral 必须软失败返回空列表（原因：一个损坏文件不能拖垮主界面；CLI 硬失败是产品面差异，见 §1 2026-09-11 注）。
- **AI 易错点**【禁止】`SessionStore` / 列表合并相关单测在有本机托管窗格时不 mock `list_managed_hosts`（或未设 `CORRAL_ISOLATE_MANAGED_HOSTS=1`）→ 真窗格会灌进空扫描夹具，表现为「夹具会话被挤掉 / 顺序断言莫名失败」（原因：`_adopt_foreign_hosted` 会认领本机保活 socket）。`CORRAL_ISOLATE_MANAGED_HOSTS=1` 同时关闭跨进程/后台共享快照 `scan_index._shared_index_enabled()`，因此脱离 `ci-test.py` 直接运行 `.venv/bin/python -m unittest ...` 时必须显式传入 `CORRAL_ISOLATE_MANAGED_HOSTS=1 PYTHONPATH=src:tests`（仅设临时 `CORRAL_CACHE_DIR` 仍会被未隔离的 `SessionStore` / `TuiLayoutTests` 读写共享 `scan-index-*.json` 拖失败）。**反向同样成立（2026-09-12 真机）**：`CORRAL_ISOLATE_MANAGED_HOSTS=1`（`ci-test.py` 默认）只挡住「真窗格灌进测试夹具」，**挡不住「测试窗格灌进正在用的 TUI」**。界面测试若把测试托管开在真实保活通道（`selftest.sh` 与部分 `test_ui` 直启本来就会），正在用的 TUI 会把 `corral-claude-s0` / `corral-claude-directli`（`directlist01` 截成 8 位）认领成用户卡片。cwd 是 Corral 命令行源码 `~/Codes/Corral/cli`（侧栏项目名只显示 `cli`），无历史文件、点开没有消息。标题是另一套脏数据：真实 `titles.json` 里单测写过 `claude:s0` → `生成s0`（模板「生成」+ 编号），缓存按助手+编号命中即贴，不问卡里有没有对话。两套残留编号一撞，列表就显示「cli 生成 s0」——不是空会话被拿去生成标题，也不是 Claude 扫描漏过滤。单测必须隔离 `CORRAL_CACHE_DIR`；碰真实保活通道的用例必须收掉自己建的名字，不得让机主 TUI 当作用户会话。
- **AI 易错点**【禁止】用 Claude 的 `stop_reason` 判断 assistant 文本是否应展示 → 必须只要存在非空 text 分片就保留（原因：thinking、文本与工具调用是独立顶层记录，却可能共享 `tool_use` 的 stop reason）。
- **AI 易错点**【必须】恢复/重启/接力 Claude 会话前先沿 `continued-in` 链解析到最新 id（`ClaudeRuntime` 的 resume/continue/fork 计划统一走 SessKit 解析；见本域 §3  continued-in 条）→ 拿扫描到的旧 id 直接 `--resume` 会丢掉新文件里的全部后续工作（2026-09-30 真机：旧文件 `continued-in` 指向后台新会话，`--resume` 旧 id 后约 10 分钟工作与后台任务丢失）。列表里被 supersede 的旧卡在目标存在时合并到最新卡，不许当独立 live 会话展示；旧文件 fork 之后的新写入仍只在旧文件里可读，不做跨文件合并。
- **AI 易错点**【禁止】把原始 `type: "user"` 一律视为真人输入 → 必须检查 `origin.kind`；Claude 只接受缺失或 `human`，Kimi 只接受缺失或 `user`（原因：Monitor、task-notification 等系统注入会伪装在用户轮次中）。
- **AI 易错点**【禁止】让完整对话出现 system、think、工具定义、工具结果或空文本 → 对话预览只保留真实用户消息和助手最终可读答复（原因：右栏是用户对话预览，不是原始事件调试器）。
- **AI 易错点**【禁止】把 `corral share` 接到 `load_conversation`，或按 Cursor `store.db` 的 rowid 假定 tool-call 一定早于 tool-result → share 走 `transcript.py`，tool-result 可能先落盘，必须按 `toolCallId` 配对后再按 call→result 发出（原因：本机真实历史里 result 的 rowid 可以更小）。
- **AI 易错点**【禁止】以 `dict.get(key, 默认值)` 单独防范历史字段缺失 → 嵌套 JSON 取值统一使用 `value or 默认值` 并先验类型（原因：key 存在但值可能是 JSON `null`；否则会崩溃或把 `None` 显示成字面量 `"None"`）。
- **AI 易错点**【禁止】将对话预览按会话键永久缓存 → 必须将历史入口 mtime 与缓存中的 mtime 比较，变化时重新调用 `load_conversation`（原因：会话可在 corral 打开期间继续写入）。
- **AI pitfall** [Disambiguation] TUI "running" vs `titles.status_tag` / machine status: see §2.2 above.
- **AI 易错点**【产品裁定·2026-09-15 · CLI 已落地】手机端「会话/本轮结束后发系统通知」**必须基于 SessKit 结束状态能力**（开发机 `PushNotifier.on_status_change`）（正常结束 = `status_tag` 已完成；异常结束 = 已中断 + `last_agent_msg` 报错摘要），覆盖成功与额度/限流/供应商失败。禁止另造进程退出、关注圆点或助手私有钩子当唯一触发。**禁止**用 `status_tag=已完成` / 裸 `DONE` 单独当作「活儿干完了可推送」→ 额度用尽等在原生历史上常仍带“完成”类标记；SessKit ≥0.1.5 已把 Codex usage-limit / Pi 429 标成中断并保留原文（`~/Codes/SessKit/docs/CONTRACT.md`「Status tags and abnormal endings」）。通知层必须区分成功完成与异常结束。**短会话**：新 key 首次扫到已是终端态时，若历史 `mtime` 约 5 分钟内仍要推（`v0.24.216+`），否则会漏掉扫描间隙里已结束的短会话；陈旧存量终端态不推。远程推送链路见 `REMOTE_KNOWLEDGE_BASE.md` 产品边界同条。
- **AI 易错点**【消歧】关注状态圆点是第三套面向注意力的本地状态：**黄在所有运行时统一只表示结构化问题等待回答（2026-11-09 机主纠正）**、绿=当前轮执行、红=新结果未读；不得把黄泛化成等待用户操作，也不按运行时另定颜色语义。它不得覆盖或改写 `live`、`status`、`status_tag`，也不得参与会话排序。**禁止**用「进程还在」或「最后一条消息是谁发的」冒充绿点：Claude/Codex/Kimi/OpenCode 只认历史里最近的明确执行/等待/结束证据（工具未收束、step 未结束、结构化提问）；**Pi 当前没有原生提问工具**，历史只认未收束工具与结束证据，不使用 `_QUESTION_TOOLS`，也不把扩展同名工具或 `ui_prompt_*` 当提问；未来若出现真正的原生结构化提问，仍按统一黄点语义接入。Working 出现在 assistant 落盘之前——另认身份扩展 claim 的可选字段 `agentPhase`（仅 `agent_start`→working、`agent_settled`→idle；extension `1.2.2+` 不再订阅 `ui_prompt_*`，旧扩展由此产生的 `waiting` 忽略），由 `_inspect_pi` 合成 `source=observer` 证据；证据缓存签名须含 `agent_phase`/`agent_phase_at`，否则 jsonl 未变时绿点不刷新。已运行的 Pi 要 `/reload` 或重开才会加载新扩展。Cursor 绿点优先来自观察器（`beforeSubmitPrompt`），但进程仍在且历史里最新是未完成/刚发生的非提问工具活动时，历史扫描必须推导 `working`——否则中间助手正文把观察器 working 冲成 idle 后，只回 `unknown` 会让 Globbing/Running 整轮没有绿点。历史若已有最终可见答复（正文新于工具）仍须给 idle，否则常驻 `agent` 会把旧 working 钉死。空闲常驻 TUI 的 `live` 仍可为 True（右栏才能进真实窗口），关注态不得因此为绿。
- **AI 易错点**【禁止】把 OpenCode 在 `finish=tool-calls` 之后插入的空助手行当成执行中 → v1 没有 part / 没有 running 工具就是常驻空转。进程已死且没有完成标记时给 idle，不要把 unknown 留给侧栏。提问已从历史消失时，只有历史仍是 unknown 才能回落到 working；历史已经 idle 则不得因进程还在强行亮绿。**v2 同理但证据形态不同**：v2 没有 part 表，执行中只认尾部 assistant 行的 `finish=tool-calls`（live 才 working）或无 finish 但有文本/工具的落盘中行；`finish=stop`/非空 error/用户尾一律 idle。v2 question 工具只有 completed/error 终态：completed + `state.metadata.answers` 为空才算未答等待（作答后落盘带 answers 数组；error=驳回/参数错不算等待），不能套 v1 的 pending/running 口径。
- **AI 易错点**【必须】等待回答只认运行时的结构化问题及其未配对结果；普通文本里有问号、询问语气或“请确认”都不能推导黄点（原因：误报会让黄点与绿点几乎重叠，失去提醒价值）。
- **Codex async question attention (2026-10-05 requirement):** an unanswered `request_user_input_async` / native `item_completed` AgentMessage with `delivery=async` must produce waiting (yellow), taking priority over continued working. The immediate `accepted:true` tool receipt, assistant commentary, unrelated tools and the question item’s `final_answer` phase do not answer the question. A native answer settles only its matching questions; ordinary user steering, a native turn end/abort/error, or a dead process clears waiting. Keep synchronous question behavior unchanged. The observed defect was a visible question card and Waiting for your reply footer alongside a green sidebar dot; `_inspect_codex` only recognized the synchronous tool. Both Apple clients consume the host marker and the TUI uses the same attention evidence. A large tool tail can also evict the request from the former generic 512 KB / 768-record window. Live Codex attention cold-opens backward to the latest turn boundary, then retains only reduced lifecycle/question state plus a complete-record byte cursor (32-reader LRU); subsequent checks consume appended records. File replacement, truncation, same-size rewrite or checkpoint mismatch invalidates the reader. Dead sessions retain the ordinary bounded tail path. Command output/reasoning bodies are not retained. The remote question panel must reuse that current-turn state when its ordinary chat window omits the pending request; preserve question metadata and original indices alongside the reduced state, not complete tool output. Real relay verification found a waiting marker but zero question rows after cold-opening the long reported session. Partial native replies must leave only unanswered indices in the panel. Native async lifecycle and answer identity: [remote question contract](REMOTE_KNOWLEDGE_BASE.md#native-agent-questions-implemented-paths-2026-09-29).
- **AI 易错点**【必须】Claude Code（实测 2.1.284，[anthropics/claude-code#96795](https://github.com/anthropics/claude-code/issues/96795)）在 `AskUserQuestion` 等待作答期间**不把**这条 tool_use 写进 JSONL，作答后才与结果一起落盘；于是黄点和手机提问卡都看不到它。任何匹配该工具的 PreToolUse hook 都会让它约 2 秒内落盘，所以 Corral 托管/直启的 Claude 一律带 `--settings` 空操作 hook（`ClaudeRuntime.hosted_args`）；此前启动、未重启的 Claude 会话仍看不到待答提问。细则见 `REMOTE_KNOWLEDGE_BASE.md`「Native agent questions」。
- **AI 易错点**【必须】Cursor 等待回答不能只扫 `store.db` 里以 `{` 开头的 JSON blob。用户还没点选项时，AskQuestion 通常只出现在首字节 `0x12` 的 protobuf（外层 field 2，内层 field 23 题目 + field 57 调用标识）；JSON `tool-call`/`tool-result` 要等作答后才成对出现。其它工具的同类 field 2 记录没有 field 23，不能当成提问。二进制 DAG（`0x0A`）仍跳过。配对必须按 `toolCallId` 做集合差，禁止按 rowid 顺序 pop——真实历史里 tool-result 的 rowid 可以早于 tool-call，顺序 pop 会把已答问题判成仍在等待，或把当前提问漏掉。**protobuf 提问只有仍是最新动作时才算 waiting**：答完后助手继续改代码或调其它工具时，提问的 protobuf 记录还在，JSON 结果却可能已滚出 192 条 JSON 窗口，集合差会把旧提问判成未答。必须丢掉「JSON 窗口已经前移」的更早 protobuf，以及后面已有非提问工具/正文的提问。正在等答时，提问记录会新于当前 JSON 尾巴，这两条过滤都不会误清。
- **AI 易错点**【必须】历史证据的观察时间取真实事件或源文件/数据库时间；禁止用每次扫描的当前时间制造“新变化”。**唯一对称例外**：扫描确认进程已结束时强制 idle、以及仍活着且历史里仍有未配对结构化问题时强制 waiting，都必须把时间推进到已存状态之后（与「不活 → idle」同一手法）。否则一次误判不活或 `stop` hook 盖上更晚时间戳后，提问证据会永远回不来。`stop` / `afterAgentResponse` 观察事件不得清掉未作答的等待；只有用户提交（`beforeSubmitPrompt`）、会话结束（`sessionEnd`）或进程不活才能结束黄点。
- **AI 易错点**【必须】Cursor 绿点优先来自 `beforeSubmitPrompt`；`afterAgentResponse` 是本轮最终答复，必须记成 idle，不能记成 working。进程仍在且历史里最新是未完成/刚发生的非提问工具活动时，历史扫描也必须给出 `working`（回归：`test_live_open_tool_call_infers_working_from_history`、`test_live_tool_activity_after_assistant_text_restores_working`）——中间助手正文若把观察器 working 冲成 idle，只回 `unknown` 会让侧栏在 Globbing/Running 时没有绿点。反之，Cursor 托管进程说完后仍活着；一旦把「说完」写成执行中且后续只有 unknown，绿点会钉死。旧库里已把 `afterAgentResponse` 记成 working 的记录，合并时必须纠正为 idle。用户提交打开的本轮，历史 `idle`（中间正文）不得盖掉观察器 `beforeSubmitPrompt` working；真正收束仍靠 `afterAgentResponse` / `stop` / `sessionEnd` 或进程不活。官方确认 `afterAgentResponse` 在一轮的最终可见答复之后触发，不是工具调用之间的中间句。
- **AI 易错点**【性能】Cursor 关注信号默认只在 live 或相关文件签名变化时打开 `store.db`；冷会话不得随每轮刷新重复打开数据库。
- **AI 易错点**【隐私与可靠性】关注状态库只存标识、令牌、时间和状态，不存正文；Cursor hook 配置必须增量保存、先备份再原子替换，任何接收失败都故障开放。
- **AI 易错点**【禁止】为 Claude/Codex 用父目录 mtime 实现 `scan_signature` → 必须逐文件 `stat`（加 pid 快照）。深层 JSONL 写入不会可靠冒泡到祖先目录，父目录签名会让新会话或活性变化冻结。
- **AI 易错点**【必须】OpenCode 的扫描签名同时包含 `opencode.db`、可选 `opencode.db-wal` 的 mtime 与排序后的 `(pid, cwd)` 全量进程快照（原因：只看数据库文件会漏掉进程退出后的运行中状态变更；按 cwd 折叠会漏掉同目录第二个 TUI 的启停）。
- **AI 易错点**【禁止】把 OpenCode 当作 JSONL，或在只读失败时静默返回“没有会话” → 它是 SQLite；发现数据库但全部只读连接/查询失败时抛出错误，让注册表保留上一份成功结果。
- **AI 易错点**【必须】Cursor 只扫描 `~/.cursor/chats/` 的 CLI 历史，列表阶段只读 `meta.json` 和 `prompt_history.json`，完整预览才读 `store.db`（原因：IDE agent transcripts 不属于本域，过早读大 SQLite 会破坏首屏预算）。
- **AI 易错点**【排查「Cursor 会话不见了 / 刚开的会话从列表消失」】**列表没有 ≠ 对话没发生过。** Corral 不扫 Cursor 的 `agent-transcripts` 备份。正式历史目录一旦被删，侧栏立刻没了，也无法从 Corral 恢复。`hasConversation: false` 的空壳同样不进列表。先查标题缓存是否还记得这条、`~/.cursor/chats/` 里目录还在不在；目录没了就只能从 `agent-transcripts` 读内容。禁止把「所有正在跑的 Cursor」里任意正式编号当成刚新建的测试会话去停和删——必须只动本次新建的那条（2026-08-30 真机：标题「手机 Corral 测试」的会话在自复现「不在列表」时，把正在跑的自己停掉并删了正式历史）。
- **AI 易错点**【禁止】Cursor 预览打开 `store.db` 时加 `immutable=1`，或对话缓存只签主库不签 `-wal` → 会漏掉未 checkpoint 的最新消息（原因：Cursor 长期 WAL；预览与 HUD 小窗都走 `load_conversation`）。
- **AI 易错点**【禁止】把 `store.db-wal` 加进 Cursor **列表级** `scan_signature`（与上条对话缓存相反）→ 助手流式写入时签名每几秒打穿，TUI 全量重扫 + 整表合并表现为卡死/按键极慢（v0.24.185 / SessKit 0.1.2：列表签名不含 WAL，正文 `extra_version` 仍含）。两套版本键不得混成一套。
- **AI 易错点**【禁止】`SessionStore.refresh` 在签名命中时无条件 `_merge_live_state`、跳过「内存键集合 == 本轮扫描键」校验 → 乐观删除清空内存后若磁盘删除失败，侧栏会空着不恢复；集合变化时必须完整 `_merge_scanned`（事件应走 `reason=refresh` 而非 `refresh_live`）。比较时**不要把占位卡算进内存键**——未转正托管占位是故意多出来的，算进去会让 `refresh_live` 永远进不去（2026-09-14 本机：一扇窗每 3s 全是 `refresh`、零条 `refresh_live`）。12 秒完整合并仍负责占位转正。
- **AI 易错点**【禁止】Cursor 判活按「同 cwd 最新会话」猜测 → 只能用 `--resume`、已打开的 `store.db` 路径或完整 `CORRAL_SESSION_ID`（原因：空白新建的临时 8 位标识与历史 chatId 无关，cwd 兜底会把空壳欢迎页绑到同目录旧会话，侧边栏标题与右栏画面串台）。
- **AI 易错点**【必须】Cursor/`live_processes("agent")` 不能只靠 `pgrep -x agent`：新版 agent 的 `comm` 是 `MainThread`，必须按 cmdline 兜底；同一 chat 同时有无 resume 原托管与二次 `--resume` 时优先绑前者，否则占位卡退不掉会双卡（原因：2026-07-23 真机双份会话）。**子代理进程的 `--resume` / 打开的 store.db 指向被过滤的 `isSubagent` chat 时，必须改绑到 `store.db` `subagentInfo.rootParentAgentId`（否则 `parentAgentId`）对应的父会话**，父进程已空闲或不在跑也算进行中；禁止因此把子代理重新列入侧栏，也禁止按同目录猜测父会话。列表扫描仍只认 `meta.isSubagent`、不批量打开 store.db；父指针只在判活命中未入列 chatId 时按需读取。**与「分屏里刚开的 Cursor 侧栏短暂双份」的边界**：正式卡先于占位进列表的认领窗口已在会话仓库收紧（见终端界面知识库「占位卡转正」）；若升级后仍长期两张、或点多余那张又拉起一份 `--resume` → 才按本条查 live 绑定与占位退役。回归：`test_live_flags_resume_subagent_marks_parent_live`、`test_live_flags_open_subagent_store_marks_parent_live`、`test_live_flags_nested_subagent_binds_root_parent`、`test_live_flags_parent_pid_wins_over_subagent_pid`、`test_live_flags_subagent_without_parent_store_does_not_guess`、`test_cursor_fresh_listed_session_retires_provisional_without_duplicate`。
- **AI 易错点**【审查结论，2026-08-30】**「run subagent 但主会话看起来没跑」对各助手不是同一修法**：Cursor CLI 的 Task/子代理是独立 chat + 常为独立 `agent` 进程，父会话会显示已结束——必须按上条改绑。Claude Task 写在父会话目录的 `subagents/` 子目录、判活看的是父进程 pid 注册文件，子目录本就不进列表。Codex 子代理是独立 `rollout` 且 `thread_source=subagent` 已过滤，活进程通常仍持有父线程 rollout。OpenCode / Kimi 子代理不是独立 TUI。Pi 的问题相反：子代理会抢走主 pane，见 §2.2.1 与身份设计，禁止套用 Cursor 这条「把子进程 live 记到父会话」去改 Pi。
- **AI 易错点**【必须】过滤标题生成自产会话：Claude / Codex / Cursor / Kimi / OpenCode 的用户消息、原生标题或回退标题只要包含 `titles.PROMPT_MARKER` 就丢弃（原因：OpenCode 会给请求额外加引号，若只匹配开头会让旧 CLI 标题任务反向污染用户会话列表）。现网关路径通常不再往助手历史落盘；这是事后过滤，不是单独房间。**Pi 扫描线目前没有这段过滤**（旧轮转里几乎不用 Pi，泄漏面较小）。2026-09-12 审计：**不要为现通道补隔离目录，也不要只为对齐这条去改 Pi 扫描**；只有再次用助手命令行写标题时才谈补滤。OpenCode 扫描的 SQL 窗口必须超额读取再滤，不能把 `LIMIT` 直接设成界面条数（原因：噪音占满最近 N 条后，真实会话会在窗口边界反复进出，侧边栏自己乱跳）。
- **AI 易错点**【必须】OpenCode 标题生成不得写入用户的 `opencode.db`：`opencode run` 没有 `--ephemeral`，必须用临时 `OPENCODE_DATA_DIR` + `--dir`，并把 `auth.json` 拷进临时目录。否则一次性标题任务会变成侧边栏新卡、滤掉后又消失，开几个 OpenCode 会话后列表自己乱跳。
- **AI 易错点**【必须】OpenCode 目标驱动会话（`session_message` 无 `user` 行、首个 `synthetic` 的 `metadata.source='goal'` 携带用户意图，2026-10-31 真机：后台 goal worker 在手机上显示 `(无消息)`）的列表回退与预览不得沿用空会话占位：SessKit 侧取首个初始目标的 objective 作首/尾用户正文与回退标题、取最后一条非空助手正文作预览（与 v1 取最后 text part 对齐），Corral 侧把 `(无消息)` 视为低价值标题使原生标题胜出；"Continue working" 行只带评审备注，不得重复计入用户意图。回归：SessKit `test_goal_synthetic_provides_user_and_last_nonempty_assistant`、Corral `test_placeholder_fallback_yields_to_native_title`。
- **AI 易错点**【禁止】OpenCode 判活按「同 cwd 最新一条」猜测 → 必须按 ① 命令行 `-s`/`--session` ② 完整 `CORRAL_SESSION_ID` ③ `-c` 才回落到该目录未标记的最新一条 ④ 其余 TUI 按「进程启动 ≤ 会话创建」一对一认领；`run`/`serve` 不算 TUI。8 位占位 ident 不得前缀去碰 `ses_…`。原因：同目录多路还在跑时，旧算法只给最新历史贴运行中，点回去就变成历史消息预览；空白新建还会把 pid 错绑到别人的会话（2026-08-16 真机：主目录同时 4 路 TUI，带 `-s` 的恢复会话被标成已结束）。
- **AI 易错点**【禁止】把 OpenCode `--prompt`（以及 Pi 位置参数）后面的接力说明词再当 argv 去撞子命令表，也不得从这段正文里再抠 `-s` / `--session` / `-c`。进程命令行是空格拼接的，说明里常有 `session` / `agent` / `run` / `list` / `install`，嵌套接力还会把原命令的 `-s ses_…` 写进提问；撞上就会把仍在跑的交互会话标成已结束，或错绑到被接力的那条历史上，右栏变成别人的预览。**走不通**：`--prompt` 早已在取值旗标里、解析时跳过「旗标 + 下一个词」——取值是整段自由文本，空格拼接后只跳一词，后面的 `session` 照样撞上；不要再在取值表里加一遍当修法。看到 `--prompt`（或 `--prompt=`）必须立刻停扫，后面整段都是提问。`opencode run --prompt …` 仍算非 TUI，因为 `run` 在 `--prompt` 之前。真正的 `-s` 只认出现在 `--prompt` 之前的旗标。corral 自己的跨助手新建就是 `--auto --prompt <整段接力说明>`，几乎必中。**验收陷阱**：`--prompt hello world` 即使用旧逻辑也过（`world` 不是子命令）；必须用含 `session`/`run`/`agent` 的接力原文，或跑下面两条回归，再对本机仍在跑、命令行带 `--prompt` 的进程实扫一遍确认标成运行中。回归：`test_live_flags_bind_handoff_prompt_containing_subcommand_words`、`test_live_flags_ignore_session_flag_inside_handoff_prompt`（2026-08-16 真机：从 Pi 接到 OpenCode 的三条 `--prompt` 会话全部被 `session` 一词误判）。
- **AI 易错点**【禁止】Kimi 判活按「同 cwd 最新一条」猜测 → 必须按 ① 命令行 `-S`/`--session` ② 完整 `CORRAL_SESSION_ID` ③ `-c` 才回落到该目录未标记的最新一条 ④ 其余 TUI 按「进程启动 ≤ 会话创建」一对一认领；`-p`/`server`/`web` 不算 TUI。进程 comm 是 `kimi-code` 不是 `kimi`。8 位占位 ident 不得前缀去碰 `session_…`。原因：与 OpenCode 同构，同目录多开会把仍在跑的会话标成已结束，或把 pid 错绑到别人的历史上。
- **AI 易错点**【旧数据兼容】当前仍有 `corral-<ident>/` 历史时，Pi 扫描的 `limit` 要给默认 cwd 堆和旧隔离目录各留一份配额，直到隔离方案完成迁移；这不是继续创建隔离目录的理由。v0.24.139 起托管写入隔离目录，那些 jsonl mtime 最新；若仍按「全树 mtime 降序凑满 limit 就停」，隔离目录会把 `--<cwd>--/` 堆里的历史挤出列表（2026-08-20：工作电脑只能看到最近的 Pi）。**置顶和分组成员还要再豁免一次**：`keep_ids`（来自 `sidebar-layout.sqlite3` 的 pin + 组员，按 header `id` 匹配）即使落在两份配额之外也必须扫回来，且不计入 heap/isolated 计数。项目名筛选是客户端过滤，救不回根本没进 `all_sessions()` 的卡——「另一台电脑钉过的旧 Pi 消失」经常是这条，不是 UI 折叠。不要为了让旧卡出现去改 `_apply_live_flags`。回归：`test_isolation_dir_sessions_do_not_starve_heap_history`、`test_keep_ids_survive_scan_limit`、`test_remembered_ids_include_pins_and_group_members`。Pi v1 jsonl 的 message 没有 `id`/`parentId`，`active_messages` 必须回退到文件顺序，不能当成空会话丢掉——Pi 自己加载时才 `migrateV1ToV2`，corral 只读不得依赖那次迁移已经落盘。回归：`test_v1_session_without_parent_ids_still_lists_and_previews`。
- **AI 易错点**【禁止】两个分屏格抓同一份 tmux 画面 → 一个 `keepalive_name` 只能挂一条会话。扫描把父进程和子进程绑到两张卡时，`annotate` 的祖先链会让两张卡都命中同一个 pane（2026-08-20 真机：明明两个会话，分屏内容一模一样）。`_reconcile_split_session_keys` 同名歧义只拒绝迁移分屏键，**不会**阻止右栏按这个名字各开一格。三道闸：① annotate 已占用的 pane 名不再分配；② `SessionStore._dedupe_keepalive_names` 只留 hosted 属主 / ident 命中 / 非占位卡之一；③ `_build_hosted_entries` 第二次见到同一名字改走该会话自己的静态预览。不要只修扫描启发式——UI 必须在名字已经重复时仍画出两份不同内容。回归：`test_one_pane_is_not_assigned_to_two_sessions`、`test_store_keeps_hosted_owner_when_two_sessions_share_a_name`、`test_duplicate_keepalive_only_embeds_once`。
- **AI 易错点**【Pi 进程还在却显示 Enter restart / 按回车进去还在跑】**不是重启文案写反。** 格子走静态预览是因为没贴上 `keepalive_name`：重开 corral 后 `hosted` 空，Pi jsonl 写完即关或 claim 过期后扫描经常拿不到 pid。旧 `annotate`「没有任何 pid 就不打 tmux」会把还在跑的托管会话画成已结束；回车却走 `new-session -A` 接回原进程。无 pid 仍要 `list-sessions`，按 `corral-<runtime>-<ident>` 且 `source` 对得上、唯一命中才贴名；命中数 ≠ 1 则两边都不贴。**禁止**为消这个提示去拆 claim-only live、用 cwd/mtime 猜，或把 8 位 tmux ident 前缀绑到多条 uuid 历史。claim 的 `sessionFile` 在 `sessionId` 对不上 header 时仍要绑。回归：`test_sessions_without_pid_match_unique_managed_name`、`test_sessions_without_source_are_not_name_matched`、`test_ambiguous_name_match_assigns_neither`、`test_claim_session_file_binds_when_session_id_misses`。
- **AI 易错点**【扫描消费身份】Pi 判活不能按「同 cwd 最新一条」猜测。列表只消费有效 claim 给出的精确 session id，对不上再按 sessionFile 路径；claim 指向尚未落盘的会话时保持占位，无效时不借用别的会话。协议、插件、所有权锁、旧隔离搬家、禁止再开每会话小房间——一律见 [Pi 会话身份扩展设计](design/PI_SESSION_IDENTITY_EXTENSION_DESIGN.md)，不要在本域重写或打补丁。本域仍要守住的扫描规则：`-p` / `auth` / `install` 不算 TUI；标题生成 `--print` 的 JSONL 不得进用户列表（只接受以 session header 起始的文件）；npm 包装后 comm 常是 `node`，判「是不是交互窗口」必须跳过脚本路径位置参数，否则 `install` 会被当成提问；接力位置参数里的 `list` / `install` 不得再当子命令（与 OpenCode `--prompt` 同源）。8 位占位 ident 不得前缀去碰 uuidv7 历史。无害告警 `Warning: No project session found with id` 见维护指南「Pi 扫描与启动」，禁止为消警告拆 `--session-id`。同一 pane 两会话串台的存活判定闸见上一「一个 keepalive_name 只能挂一条会话」条，不要改成扫描启发式。回归：`test_live_flags_open_jsonl_wins_over_hosted_session_id`、`test_live_flags_remember_in_process_session_switch_after_jsonl_closes`、`test_claim_session_file_binds_when_session_id_misses`。
- **AI 易错点**【必须】过滤自动化一次性工作区（`is_ephemeral_agent_cwd`，规则真源在 SessKit `docs/CONTRACT.md`「Listing modes」）：① 路径任一段以 `oc-manager-` 开头（OpenConductor 管家，如 `/tmp/oc-manager-codex/...`）；② cwd 或任一上级目录里有 `.sesskit-ignore` 标记文件（自愿加的，不是强制）。命中即丢弃；`SessionStore._adopt_foreign_hosted` 收别的进程托管的 pane 当临时卡时也按 pane cwd 走同一判断。原因：管家目录会删了再建，旧会话整批复活刷屏。**产品裁定（2026-09-29）：仓库里实验脚本起的会话（如 `spikes/web_butler/` 在 `/tmp/butler-e1/claude-<时间戳>` 里经共享托管通道真起的 Claude / Codex）出现在侧栏是预期行为，不算缺陷，不排除、不修；实验默认不放 `.sesskit-ignore`。** 用户明确要求隐藏某个工作区时才放标记；放了之后自动化自己还要读回会话，只在自己的进程里设 `SESSKIT_INCLUDE_EPHEMERAL=1`（禁止全局设置）。**禁止**按 `/tmp` 前缀一刀切：用户也会在 `/tmp` 里开真会话。
- **AI 易错点**【必须】`SessionStore` 合并 fresh 时：mtime 在约 2 天内才 prepend；更旧的 fresh 追加到 `_order` 末尾（原因：即使漏过滤的目录复活，也不能把冷会话顶到视口）。
- **AI 易错点**【必须】Codex `load_conversation` 对用户消息也做相邻正文去重：新版同一句会各写一遍 `response_item` 和 `event_msg`，助手侧早已去重，用户侧漏了预览 / Your prompts 会成对出现。只折相邻、留先到的时间戳；不相邻的同一句是两轮。回归：`test_codex_conversation_dedupes_response_item_and_event_msg_user`。
- **AI 易错点**【扫描消费身份】Codex 托管窗口的短标识不是 Codex 原生会话 ID。新 pane 由 Corral 自己的透明 app-server bridge 从 `thread/start` / `thread/resume` / `thread/fork` 的成功响应写出完整 UUID、rollout 路径和 pane PID；外部/旧会话才靠进程实际打开的 `rollout-*.jsonl`。首条 prompt 前文件可以不存在，claim 先保住临时卡；文件出现后核 header。扫描签名必须包含 claim 文件变化，否则恢复旧 JSONL 时不会触发换绑。**禁止**按同 cwd 最新会话、八位前缀、tmux 名字或进程启动顺序猜测。协议与并发验收见身份设计附录「Codex 托管身份」。
- **AI 易错点**【必须】Codex 过滤 `thread_source == "subagent"`，OpenCode 过滤 `parent_id IS NOT NULL`，Kimi 忽略非 main agent 的 wire 文件，Cursor 过滤 `meta.json` 的 `isSubagent === true`，Claude 过滤会话开头的 `type=="agent-name"`、`isSidechain`，以及首条非 meta 用户输入为 `<teammate-message teammate_id="team-lead">` 的会话。**禁止**把完整头部里任意一处 `agent-name` 当成内部会话：Claude 2.1+ 会给顶层会话自己写入显示名（kebab-case slug，出现在首条真人消息之后），扫到就会把正在用的真会话从列表抹掉。**禁止**用 `teamName` 或任意 `<teammate-message>` 过滤：team lead 会话同样带前者，也会收到成员的后者（原因：这些是助手内部子任务，不是用户发起的顶层会话，列出会造成重复；误杀 team lead 则会使真实会话消失）。Claude Task 子 agent 在 `<sessionId>/subagents/` 子目录，扫描器不递归，天然不列出；Teammates 模式队友是顶层 `.jsonl`，必须显式过滤。后写入的 kebab-case `ai-title` 不得盖掉已经拿到的可读标题。**Cursor 过滤子代理出列表之后，活着的子代理进程仍须让父会话显示进行中**，见上条「子代理进程改绑父会话」；不要为了修已结束而把子代理重新列出来。
- **Antigravity `/btw` side questions (2026-11-27).** Side questions stay in Antigravity and must not appear as standalone Corral sessions in the TUI, Mac or iPhone lists. SessKit owns native type detection; all three lists consume the same host scan. Preserve the main session, ordinary forks and the original files. See the [SessKit listing contract](https://github.com/x0c/sesskit/blob/main/docs/CONTRACT.md#listing-modes).
- **Hot-session turn end between scans (2026-10-06).** `SessionStore._refresh_turn_state` re-derives each hot/recently written session through SessKit `refresh_session` (≥0.2.7) whenever its stat-only history stamp moves, owns `status_tag` / `completion_id` / `last_agent_msg` / `last_user_msg` for that session until the stamp moves again (an older full scan or shared snapshot cannot regress them), and calls `turn_state_listener` when status or identity changed versus the previous probe. A mismatched id or missing refresh keeps the scan values. Claude Code 2.1.291 writes a `prompt_snapshot` attachment after the final reply; SessKit ≤0.2.7 read it as continuation and left the finished turn with empty status (no completion notification) — fixed in SessKit 0.2.8, see its CONTRACT. Product rule and measured latency: `REMOTE_KNOWLEDGE_BASE.md` turn-end rule.
- **AI 易错点**【必须】Claude / Codex 列表摘录（`last_agent_msg` / `last_user_msg`）在长工具轮次里不得变空：Claude 尾部 64KB 全是工具调用时 SessKit ≥0.1.10 往前补读（上限 4MB）；Codex 尾部只有 8KB，首轮助手还没回话时连提问也读不到，SessKit ≥0.2.6 同样补读（2026-10-01：手机上三条正在跑的 Codex 预览全空），**状态与 `completion_id` 仍只看原窗口**——拿补读结果算状态会把干活途中的一句话判成已完成、误发完成推送。症状：手机列表正在跑的 Claude 会话预览行时有时无（2026-09-29）。SessKit 内的抽取改动随 SessKit 版本号自动作废派生缓存（缓存批次含 provider 版本，见性能知识库），不用再抬 `_PARSER_VERSION`；只有 Corral 自己的抽取改了才抬。升级 SessKit pin 时 `scripts/sesskit_dep.py`、`install.sh` 兜底、`pyproject.toml`（含 `[tool.uv.sources]`）、`uv.lock` 与 `updater.py` 的 `_SESSKIT_VERSION`/sha256 必须一起改（`test_updater_pin_matches_sesskit_dep` 会拦）。
- **AI 易错点**【观察，未修】「一轮结束」不等于「任务完成」，也不代表助手可用（2026-09-29 网页任务管家 E1，各观察一次）：Codex 0.158 在**同一轮**内先后给出 3 个不同 `completion_id`，第一个出现时 `sleep` 还在跑；Cursor 周额度耗尽的报错会显示为「✅已完成」；未登录的 Kimi（`LLM not set`）显示为「⏳待回复」。消费方（完成推送、任务管家）不得把单个完成标识当成干完，额度耗尽 / 未登录应成为独立状态——待在 SessKit 修，见 [网页任务管家设计 §9.2](design/WEB_TASK_BUTLER_DESIGN.md) F4。
- **AI 易错点**【性能】Claude、Codex、Kimi、Cursor 先用廉价 `stat` 排候选并凑够有效 `limit` 后停止；不得退回“完整解析全部历史再截断”（原因：首屏会随历史数量线性恶化）。
- **AI 易错点**【性能】对会话 cwd 的存在性检查按一次扫描记忆化；Codex 在 macOS 对全部 pid 合并一次 `lsof`（原因：大量会话共享 cwd，逐条 `isdir` 或逐 pid `lsof` 会耗尽首屏预算）。
- **AI 易错点**【隐性依赖】`SessionStore.load()` 必须异步执行，且 UI 只有在 `loaded` 后才能显示“未找到会话”（原因：同步扫描会拖慢首帧，提前显示空状态会造成错误反馈）。
- 【隐性依赖】扫描缓存、命中返回和失败回退都必须复制每个会话列表项（原因：界面与保活层会就地注入展示字段；直接复用 dict 会污染下一轮缓存）。
- **AI 易错点**【必须】在 `cli/` 升级 `sesskit` pin（含本地或 Release 预装轮子）时，按 `uv lock --upgrade-package sesskit`（本地/临时包加 `--find-links <dir>`）后接 `python3 scripts/dev_env.py prepare --repo .` 执行，确保 uv 离线轮子缓存与 `.venv/dev-env-logs/sesskit-install-receipt.json` 同步更新；手工改 `uv.lock` 再直调 `uv pip install` 会令 `dev_env.py check` 报校验失败。
- 【叫法统一】正文统一称“会话扫描”“会话列表项”“对话预览数据”“完整对话”；代码中分别常见 `scan_sessions`、`SessionInfo`、`ConversationMessage`、`load_conversation`，不得把原始 JSONL/SQLite 记录直接称为完整对话。

## §7 常见易忽略条件与验证路径

### 7.1 编译与单元测试

在 `cli/` 目录执行（完整门禁走 `python3 scripts/ci-test.py`；直跑 `unittest` 时须带 `CORRAL_ISOLATE_MANAGED_HOSTS=1 PYTHONPATH=src:tests`）：

```bash
python3 -m compileall -q src/corral tests
CORRAL_ISOLATE_MANAGED_HOSTS=1 PYTHONPATH=src:tests .venv/bin/python -m unittest discover -s tests -p 'test_session_scanning.py' -v
CORRAL_ISOLATE_MANAGED_HOSTS=1 PYTHONPATH=src:tests .venv/bin/python -m unittest -v test_session_scanning.py
```

若改动注册表、适配器委托或共享模型，再执行完整回归：

```bash
CORRAL_ISOLATE_MANAGED_HOSTS=1 PYTHONPATH=src:tests .venv/bin/python -m unittest -v
```

重点覆盖：JSON `null`、系统 `origin.kind` 过滤、Claude `stop_reason` 文本保留、Codex 子代理过滤、OpenCode 只读失败回退、预览 mtime 失效、Cursor blob 解析与启动延迟、**Cursor 子代理活进程改绑父会话进行中**；`DeleteSessionScanTests` 覆盖各助手 `delete_session()`，重点断言删对了、没删多（尤其 OpenCode 共享库不能连带删掉其他会话）。

涉及关注状态时还要覆盖：黄 > 绿 > 红优先级、仅结构化问题变黄、重复扫描不制造新令牌、首次历史基线不批量亮红、占位会话转正迁移、删除清理、Cursor 冷会话不打开数据库、Cursor protobuf AskQuestion 在 JSON 结果出现前为 waiting、JSON tool-result 早于 tool-call 不得误判 waiting、protobuf 提问之后若已有其它工具或 JSON 窗口已前移不得误判 waiting、`afterAgentResponse` 不得把仍活着的会话钉在 working、仍活着的未配对提问能覆盖更早的 idle 时间戳、`stop` 不得清掉未作答等待、**进程仍在但最后一轮已结束不得亮绿、进程仍在且明确在跑工具/等提问仍须亮绿、假阴性判活用例不得红**，以及 observer 安装两次不重复、`--dry-run` 零写入、卸载只移除 corral 条目、损坏配置与 hook 写入失败均不阻断调用方。

### 7.2 真实抽查（改解析 / 桥接时加强）

涉及会话扫描或完整对话时，不能只靠小样例或「mock 了 `load_conversation` 的 CLI 烟测」。任选已安装且确有历史的助手，实际抽查至少 5 条；至少检查角色、文本、时间戳和预览刷新。

**改 SessKit 解析器、`sesskit_bridge`、或任一 runtime `load_conversation` 时额外必须：**

1. 对本机**每个已安装且有历史**的运行时至少抽 1 条（不要只验 Codex）。
2. 用户轮次不得出现强系统注入标记（如 `system reminder`、`<system`、`task-notification`、`<ide_opened_file`、`<agent_skills>`、`<mcp_file_system>`、`<function_calls>`）。
3. 桥接路径与 SessKit `load_session_conversation` 对同一会话得到相同的 `(role, text)` 序列。
4. 有 `load_events` / share 时：每条 plain 用户正文应出现在 events 的 `user_message` 文本中（允许 events 切得更细时做子串匹配）。
5. 不得把「fixture 全绿」写成数据正确性已通过——有真历史却只跑 fixture 算未验。
6. **维护 SessKit 本身时还要更细**：尽量对每个已装 runtime 做短会话实跑（缺 CLI 就装；政策禁止装或没额度才记跳过），成功路径与可复现的异常路径（额度/限流/报错）都要对**确切**会话路径核对 `status_tag` / `last_agent_msg` / `load_events`，不能只扫窗口里“碰巧匹配”的旧会话。清单真源：`~/Codes/SessKit/docs/CONTRACT.md` Verification + Status tags。

细则与 SessKit 侧清单见 `~/Codes/SessKit/docs/CONTRACT.md` Verification。

```bash
python3 - <<'PY'
from runtime import default_registry

registry = default_registry()
checked = 0
for runtime in registry:
    for session in runtime.scan_sessions(50):
        messages = runtime.load_conversation(session)
        assert all(message.role in ("user", "assistant") for message in messages)
        assert all(message.text and message.text != "None" for message in messages)
        timestamps = [message.timestamp for message in messages if message.timestamp is not None]
        assert timestamps == sorted(timestamps)
        print(runtime.id, session["short_id"], len(messages))
        checked += 1
        if checked == 5:
            break
    if checked == 5:
        break
assert checked == 5, f"可抽查的真实会话不足 5 条：{checked}"
PY
```

此脚本只输出运行时、短标识和消息数量，不打印真实对话正文。若本机不足 5 条真实会话，应如实记录缺口，不能把 fixture 当成真实抽查。

### 7.3 扫描计时

改动扫描、标题相关扫描字段或异步首屏路径后，执行并记录实际毫秒数：

```bash
python3 -c "
import time
from runtime import default_registry
r = default_registry()
t = time.perf_counter()
r.scan_all(50)
print(f'{(time.perf_counter()-t)*1000:.0f}ms')
"
```

首屏扫描目标为约 1 秒以内，当前该目标是非阻断项；即使超时也必须报告真实数值并排查是否引入了全量解析、重复 cwd 检查或逐进程 `lsof`。

2026-11-09 本次 Pi 关注证据改动实测 `scan_all(50)` 两次为 6896ms / 8116ms，高于上述非阻断目标；实现仍使用原有有界尾部读取，只删除问题工具分类与 UI-prompt 相位叠加，没有新增全量历史解析或逐进程 `lsof`。

### 7.4 最小行为验证

- 修改列表解析：运行 `scan_sessions(50)`，确认结果按有效会话时间降序、没有标题生成噪音、没有内部子代理、失效 cwd 不可恢复的会话已过滤。
- 修改预览解析：在真实终端选择一个已结束会话，确认右栏是完整对话，不出现“最近提问/最近回复”摘要块、`None`、系统事件或角色错误。
- 修改缓存：追加或模拟推进一个历史入口的 mtime，再次调用 `get_conversation`，确认触发重新读取而不是返回旧消息。
- 修改 OpenCode：在数据库处于 WAL 写入条件下确认单次失败不清空上一份列表；恢复可读后确认新签名触发重新扫描。
- 修改 OpenCode / Pi 判活：用含 `session` / `run` / `list` 的接力原文确认仍算交互窗口；`--prompt hello` 即使用旧逻辑也会过，不能当验收。对本机仍在跑、命令行带 `--prompt`（或 Pi 位置参数提问）的进程实扫一遍，确认标成运行中、且不会绑到说明里提到的那条旧历史上。

### 7.5 Native OpenCode terminal is empty while Your prompts has history

For the 2026-10-22 report, read-only SQLite inspection confirmed all 85 native rows remained (3 user, 80 assistant, 1 system, 1 idle). Corral's prompt/history projection and the hosted OpenCode terminal are different read paths. A live process and an empty terminal do not establish lost native history or a SessKit parser defect. Inspect the exact hosted pane and native export before changing Corral or SessKit.

The upstream TUI independently loads session metadata and message history. Its initial metadata failure navigates home; its initial message failure is swallowed and can leave an empty transcript. The controlled 2026-10-26 renderer experiment reproduced the latter with one HTTP 503 followed by an available transcript, without any concurrent writer. Concurrent API activity in the original cases remains correlation: the original failing request/status was not captured, so do not claim a proven writer race.

Accepted repair scope: recover transient failures in both initial reads with bounded retries; stop terminal not-found/authorization errors promptly; cancel obsolete retries when leaving the session or reconnecting; expose an exhausted transcript read as an error. Verify history rendering, the actual home fallback, exact attempt limits and cancellation separately. Keep the implementation upstream in OpenCode; this incident does not authorize another Corral parser or restart heuristic. Upstream contribution and issue publication remain separate from local verification.

Installed native-terminal acceptance on 2026-10-27 confirmed recovery in the same CLI process after two injected metadata failures and two injected transcript failures. The isolated HTTP fixture used synthetic history and separate XDG directories; no original session/server was restarted or written. Renderer coverage also verified permanent-error fallback, exhausted reads, route cancellation and reconnect recovery. This establishes transient-read recovery, not attribution of the original failing request. Corral's iPhone/Mac history projections remain outside this native TUI implementation; no Corral or SessKit runtime change was needed.

## §8 关联文档

- [新助手接入知识库](NEW_RUNTIME_ONBOARDING_KNOWLEDGE_BASE.md)：新增助手的扫描、预览、恢复、接力和注册验收时联读；本域提供其历史读取与性能边界。
- [跨助手接力与启动知识库](CROSS_RUNTIME_HANDOFF_KNOWLEDGE_BASE.md)：会话扫描提供历史路径和完整对话摘录来源；改接力导出或启动计划时联读。
- [终端界面领域知识库](TERMINAL_UI_KNOWLEDGE_BASE.md)：会话列表、右栏预览、异步加载状态和“运行中”展示的消费端；不在本域定义布局。
- [Pi 会话身份扩展设计](design/PI_SESSION_IDENTITY_EXTENSION_DESIGN.md)：Pi / Codex 托管会话身份、claim、插件、旧隔离搬家；本域只消费结果，不定义协议。
- [维护指南](MAINTAINER_GUIDE.md)：扫描性能、各助手真实格式、Cursor 特殊路径、预览缓存、存活判定与保活启动包装的详细维护记录。
- [隐私说明](../PRIVACY.md)：读取本地历史、缓存、标题生成与开源时的数据最小化和脱敏边界。

## §9 覆盖度与待补充项

- 代码推断覆盖：已覆盖 Claude、Codex、OpenCode、Kimi、Cursor、Pi 六种历史入口；统一列表项、完整对话、判活、有效时间、签名缓存、异步加载与预览 mtime 缓存均有代码和测试证据。
- 领域语言统一：主称谓已固定为会话扫描、对话预览数据、会话列表项（`SessionInfo`）、完整对话（`ConversationMessage`）；“运行中”已与对话状态完成消歧。
- 用户/资料补充：当前未取得用户对所有本机助手版本和历史样本分布的额外说明；不同版本新增字段应先以真实历史抽查验证。
- 多源证据补强：已读取统一模型、六种扫描器、运行时抽象/注册表、会话存储、维护指南和扫描测试；未连接任何业务数据库，因为本域没有业务数据库。
- Q&A 补充：本次没有额外用户问答；关键隐性规则来自维护指南、实现注释和测试断言。
- 待补充：新助手历史格式、Cursor CLI `store.db` blob schema 的版本兼容性、OpenCode 多数据目录在真实机器上的恢复策略，需要后续真实数据与版本升级时用 doc-update 补充。

<!-- 该文档由 doc-init 生成于 2026-07-19；定位：AI 修改会话扫描、对话预览、判活、缓存或扫描性能前的快速参考文档 -->
The Pi phone projection requires the published SessKit 0.2.1 artifact for typed thinking-only error lifecycle events; 0.2.0 predates this fix. Keep the package requirement and `scripts/sesskit_dep.py` artifact digests aligned.

<!-- 该文档整理/压缩于 2026-10-20 -->
