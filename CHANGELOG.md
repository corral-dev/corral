# Changelog

Release notes are bilingual: English first, then complete Simplified Chinese.
Development adds entries under `## Unreleased`; at release time they become the
next version's section. A `Release: minor` or `Release: major` line requests a
larger version step; `Release: hold <reason>` keeps the changes unreleased until
the named acceptance is done.

## 1.0.18

### English

- Synchronized version 1.0.18 with Corral Mac (previously 1.0.17); no standalone code changes.

### 简体中文

- 与 Corral Mac 同步发布 1.0.18 版本（上一版本为 1.0.17），本端无独立代码改动。

## 1.0.17

### English

- Isolate the local remote listener into a native Rust Tokio gateway process supervising the Python business worker over a Unix domain socket, keeping WebSocket keepalives, `/healthz`, and loopback channel admission responsive during memory pressure, GC pauses, or worker restarts.
- Add macOS memory-pressure cache trimming in the remote worker and coordinate explicit upgrade restarts to avoid concurrent self-restart races.

### 简体中文

- 将本机远程监听拆分为独立常驻的原生 Rust Tokio 网关进程与可独立重启的 Python 业务工作进程（经 Unix Domain Socket 桥接），在内存紧张、GC 停顿或工作进程重启时仍保持心跳、`/healthz` 探活与本机回环连接可用。
- 为远程服务增加 macOS 内存压力感知的缓存主动释放，并协调显式升级重启锁，消除升级时双重启竞态。

## 1.0.16

Not published. Its changes ship in 1.0.17.

## 1.0.15

### English

- Keep terminal input and other sessions responsive while a remote session starts or restarts. A stop or deletion sent during a restart takes effect after it.
- Confirm Claude Code and Pi model and effort changes in the running session without restarting or changing defaults.
- Include the running daemon version in `corral remote status --json` so Mac update checks do not restart an already up-to-date host service.
- Preserve message retries across the Corral ID upgrade and keep Git-ignored files out of `@` suggestions when Git returns no matches.

### 简体中文

- 远程会话启动或重启时，终端输入和其他会话照常响应。重启期间收到的停止或删除请求会在重启后执行。
- Claude Code 与 Pi 的模型和推理档位只在当前会话中切换，不重启进程、不改默认设置，确认生效后才显示成功。
- `corral remote status --json` 返回运行中守护进程的版本号，避免 Mac 端检查更新时误判版本过期而重启本地服务导致断联。
- 升级 Corral 会话编号后仍可重试原消息；Git 返回空列表时，`@` 建议不再列出已忽略的文件。

## 1.0.14

Not published. Its changes ship in 1.0.15.

## 1.0.13

### English

- Synchronized version 1.0.13 with Corral Mac (previously 1.0.12); no standalone code changes.

### 简体中文

- 与 Corral Mac 同步发布 1.0.13 版本（上一版本为 1.0.12），本端无独立代码改动。

## 1.0.12

### English

- Keep the newest prompt visible when the Your prompts outline opens or receives a new entry, while allowing older prompts to be reviewed.
- Improve recovery of remote streams, agent-to-agent deliveries and replies, and resumed workflows; strengthen plugin lifecycle and RPC isolation.

### 简体中文

- 打开 Your prompts 或收到新提示词时显示最新一条，同时仍可向上查看历史提示词。
- 改善远程数据流、助手间消息与回复、以及工作流恢复的可靠性；加强插件生命周期和远程调用隔离。

## 1.0.11

### English

- Fix a self-deadlock in the remote daemon's model catalog cache (`_get_catalog`) when a 6-hour cached catalog expires and triggers a background refresh while still holding `_catalog_lock`, which previously stalled `session.watch`, `session.get`, and `session.models` for remote clients.

### 简体中文

- 修复远程常驻服务模型目录缓存（`_get_catalog`）在 6 小时 TTL 过期触发后台刷新时未先释放 `_catalog_lock` 导致的自死锁，解决过期后远程客户端 `session.watch`、`session.get` 与 `session.models` 永久卡死不刷新的问题。

## 1.0.10

### English

- Terminal input now uses the shared verified implementation in `agent-session-control` `0.1.5`: paste, key send, injection-result classification, tri-state liveness and the per-pane cross-process input lock no longer have a second Corral implementation. Paste text travels on stdin (not in process argv), an authoritatively missing server reads as `dead`, timeouts stay `unknown`, and the existing pane lock file is kept so an in-place upgrade never splits the lock namespace with a still-running older build.

### 简体中文

- 终端输入改为消费 `agent-session-control` `0.1.5` 的共享已验证实现：粘贴、按键发送、注入结果分类、存活三态与每 pane 跨进程输入锁不再有第二套 Corral 实现。粘贴正文经 stdin 传递（不再出现在进程 argv），服务器权威不存在时判 `dead`，超时仍为 `unknown`；沿用既有 pane 锁文件，原地升级期间新旧进程仍排在同一把锁上。

## 1.0.9

### English

- Add read-only composer completion RPCs (`session.skills` and `session.files`) and forward native session model and reasoning effort from SessKit `0.3.18` on session snapshots and details.

### 简体中文

- 新增只读输入框补全接口（`session.skills` 与 `session.files`），并在会话快照与详情中透传 SessKit `0.3.18` 提取的原生模型名称与思维链强度。

## 1.0.8

### English

- Unify session references onto the compact `<runtime>:<8-char>` format across the CLI, TUI, and remote API, while accepting full native session IDs seamlessly.
- Refresh the capability guide and README showcases for live terminal handoff, prompt jumping, A2A coordination, and usage quotas.

### 简体中文

- 将 CLI、终端界面与远程接口的会话引用统一为简洁的 `<runtime>:<8位短码>` 格式，同时无缝兼容完整原生会话 ID。
- 更新能力总览与 README 演示截图，完整展示实时终端接力、历史提问跳转、多助手协作与用量限额。

## 1.0.7

### English

- Fix official workflow-plugin installation and command discovery on Python 3.10, and recover plugin dependencies reliably.
- Improve remote host self-healing under load and retire stalled remote sends when write-buffer progress stops.
- Show a clickable `×` clear button on collapsed `Agent:` / `Project:` quick-filter chips when selections are active.
- Point the CLI repository URLs to `corral-dev/corral-tui` (keeping the `corral` command and `x0c/tap/corral` formula intact) and refresh README captures.

### 简体中文

- 修复 Python 3.10 环境下官方工作流插件的安装与命令发现，并增强自动依赖恢复可靠性。
- 优化高负载下远程主机通道自愈能力，并在写缓冲停滞时及时回收卡死的远程发送连接。
- 会话列表 `Agent:` / `Project:` 快筛在存在已选项且下拉折叠收起时，右侧显示可直接点击清除的 `×` 按钮。
- 同步将 GitHub 仓库地址迁至 `corral-dev/corral-tui`（保留 `corral` 命令与 `x0c/tap/corral` 配方名不变），并更新 README 截图与文案。

## 1.0.6

### English

- Enable bundled plugins on setup and make plugin changes available to connected clients without a host restart.
- Let paused or interrupted workflows resume from a checkpoint, including a session already started by a workflow step.
- Install on macOS without Homebrew; the direct installer sets up its own tmux and Python environment.
- Preserve the working directory on Antigravity handoff, keep a hosted terminal attached to the correct session after `/new` or `/resume`, and leave Antigravity side questions out of the session list.

### 简体中文

- 初次配置时启用随附插件。更改插件状态后，已连接的客户端即可识别，无需重启主机。
- 暂停或中断的工作流可从检查点继续，也能恢复其中已启动的助手会话。
- macOS 可直接安装，无需 Homebrew；安装脚本会准备独立的 tmux 和 Python 环境。
- 接力到 Antigravity 时保留原工作目录；托管终端执行 `/new` 或 `/resume` 后会跟随正确的会话；会话列表不再混入 Antigravity 的旁支问答。

## 1.0.5

### English

- Add `corral workflow` Python orchestration with capability routing, circuit breaking, playbook library, resume/cancel checkpoint safety, and portable skill discovery, extracted into the new Wave 0 external plugin runtime (`corral plugin` / `corral-workflow`).
- Let connected clients read available agent usage limits, and improve direct connection discovery on overlay networks.
- Default session export and share to JSONL; use `--format` to select a different format.
- Simplify agent CLI flags and combine the bundled Corral skills. The TUI split pane footer now shows only the session title.
- Report Antigravity turn failures and improve delivery to sessions that are ready for input while background work continues. Ignore stale running records when updating session activity.

### 简体中文

- 新增 `corral workflow` Python 工作流编排（含能力路由、熔断降级、剧本库、可恢复/取消检查点保护与跨运行时技能发现），并基于 Wave 0 外部插件运行时（`corral plugin` / `corral-workflow`）完成解耦。
- 已连接的客户端现在可以查询助手用量和限额；改进通过组网发现可直连主机的方式。
- 导出和分享会话默认使用 JSONL，也可以用 `--format` 选择其他格式。
- 简化助手 CLI 参数并合并内置 Corral 技能。终端分屏底栏只显示会话标题。
- 显示 Antigravity 轮次失败原因；当后台任务尚在运行、会话已可以接收输入时，改进消息投递；更新会话活动状态时忽略过期的运行记录。

## 1.0.4

Not published. Its changes ship in 1.0.5.

## 1.0.3

### English

- Stream live reply output from running Codex, Pi, and OpenCode sessions to connected Apple clients as they work.
- Add stateless runtime-prefixed Corral IDs (`cl-`, `cx-`, `oc-`, `cu-`, `pi-`, `ag-`) across the CLI, TUI, and remote API for compact cross-surface session references and lookups.
- Keep active Antigravity turns marked as working during longer async pauses instead of raising a premature unread completion dot (upgraded to SessKit 0.3.15).
- Write remote session JSON exports to the local cache and return the saved file path; include the latest message's speaker role in session list and agent API payloads.

### 简体中文

- 支持将运行中的 Codex、Pi 和 OpenCode 会话实时回复输出流式推送至已连接的 Apple 客户端。
- 在 CLI、终端界面和远程接口中新增带运行时前缀的无状态 Corral ID（`cl-`、`cx-`、`oc-`、`cu-`、`pi-`、`ag-`），便于跨端简短引用与定位会话。
- 修复 Antigravity 会话在长耗时异步步骤停顿时过早出现未读完成红点的问题，保持运行中状态准确（升级至 SessKit 0.3.15）。
- 远程导出会话 JSON 时自动写入本地缓存并返回保存路径，同时在会话列表和代理只读接口中提供最新一条消息的发言方角色。

## 1.0.2

### English

- Preserve and heal the user's login-shell `PATH` and common Node/runtime tool directories (`~/.local/share/nodejs/current*/bin`, `nvm`, `fnm`, `volta`, `mise`, `bun`, Homebrew, etc.) across `corral remote` LaunchAgent/systemd units and tmux-hosted sessions, keeping assistants such as `pi` and `claude` discoverable across GUI upgrades and restarts.
- Report the exact missing command name in `PATH` when launching, resuming, restarting, or handing off a session whose assistant executable cannot be found, instead of exiting silently with `exit code 1`.
- Hide uninstalled runtimes that have no sessions from the TUI `Agent:` quick-filter picker unless currently selected.

### 简体中文

- 在 `corral remote` 的 LaunchAgent / systemd 自启单元与 tmux 托管会话中保留并自愈用户登录交互 shell 的 `PATH` 及常见 Node/工具目录（含 `~/.local/share/nodejs/current*/bin`、`nvm`、`fnm`、`volta`、`mise`、`bun`、Homebrew 等），确保经桌面端升级或重启后仍能正常识别并启动 `pi`、`claude` 等助手。
- 新建、恢复或接力会话时若找不到助手可执行文件，直接明确提示缺少的命令名与 `PATH`，不再只显示 `exit code 1`。
- 终端界面的 `Agent:` 快捷筛选弹窗仅展示已在本机安装、当前存在会话或正在被选中的运行时，隐藏未安装且无会话的助手项。

## 1.0.1

### English

- Share one release version with Corral for Mac and give immediate feedback when stopping a session.
- Reduce daemon startup and steady-state CPU and memory use. Native SessKit parsing, isolated scan workers, a persistent scan cache, and fewer unnecessary refreshes make history and attention queries cheaper.
- Paste files into remote sessions in chunks, navigate attachments through nested media links, and answer native Antigravity CLI questions remotely.
- Improve visibility, liveness and cancellation of queued agent requests; simplify agent CLI queries and bundled skill instructions.
- Restore 24-bit terminal color and apply the theme consistently at session launch.

### 简体中文

- 与 Corral Mac 版使用同一发布版本；停止会话时即时反馈。
- 降低后台服务启动和常驻时的 CPU 与内存占用。使用 SessKit 原生解析、隔离扫描进程、持久化扫描缓存，并减少不必要的刷新，让历史和关注状态查询更轻量。
- 远程会话支持分块粘贴文件、打开多层媒体链接中的附件，以及回答 Antigravity CLI 的原生提问。
- 改善代理请求排队时的可见性、推进和取消，简化代理 CLI 查询及内置技能指令。
- 恢复终端 24 位真彩，并在启动会话时一致地应用主题。

## 1.0.0

### English

- Version 1.0.0 opens the CLI's stable 1.x line. Behavior is unchanged from 0.24.369: this release carries only the version bump.

### 简体中文

- 1.0.0 开启 CLI 的 1.x 稳定版本线。行为与 0.24.369 完全一致，本次发布只包含版本号跃升。

## 0.24.369

### English

- TUI session list & session API (via SessKit 0.3.8): sessions now expose cross-runtime agent loop counts (`loop_count: int | None`), rendered on Row 2 of each TUI session card as `↻ <count>` (`1.2k` at 1,000+) using three neutral foreground contrast tiers (`1-3`, `4-30`, `>30`) and hidden when zero or unavailable.
- Remote host & lifecycle: added `media.file` RPC and Antigravity `M-m` steering, reused the session ID as the tmux ident on native resume, stopped automatic background relaunches after reboot or crash, skipped missing tmux sockets in `busycheck`, cached remote LAN hints and throttled unchanged status snapshot writes in `RemoteDaemon`, and isolated `_list_tmux_sessions` under `CORRAL_ISOLATE_MANAGED_HOSTS=1`.

### 简体中文

- 终端界面会话列表与会话接口（依赖 SessKit 0.3.8）：会话现已提供跨运行时统一的 agent loop 轮次（`loop_count: int | None`），在 TUI 会话卡片第二行左侧以 `↻ <数字>`（1,000 起简写为 `1.2k`）配合三档中性前景透明度（`1-3`、`4-30`、`>30`）展示，为 0 或无数据时隐藏。
- 远程主机与生命周期：新增 `media.file` RPC 与 Antigravity `M-m` 引导发送；原生恢复时复用会话 ID 作为 tmux 标识；取消重启或崩溃后的后台自动拉起，并在 `busycheck` 中跳过不存在的 tmux socket；`RemoteDaemon` 缓存局域网提示地址并节流未变化的状态快照写入；`CORRAL_ISOLATE_MANAGED_HOSTS=1` 下同步隔离 `_list_tmux_sessions`。

## 0.24.368

### English

- Silent idle-session reclaim now uses a 60-minute idle threshold (down from 120 minutes) with a 5-minute check interval, keeps up to the 8 newest parked sessions resident under normal memory conditions without a per-pass retirement cap, and under armed memory pressure retires every eligible session idle for 60 minutes or more without stepping down below 60 minutes.

### 简体中文

- 静默自动清理闲置托管会话改为 60 分钟闲置门槛（原 120 分钟）、每 5 分钟巡检一次；内存正常时最多保留最新 8 个闲置会话常驻并取消每轮清理个数上限；系统真缺内存时保留 60 分钟门槛不下探，直接清理全部超过 60 分钟闲置的符合条件会话。

## 0.24.367

### English

- The Mac sidebar's pinned section no longer goes blank: the host's first-page window now keeps every session the desktop can render as pinned — independent pins plus every member of a pinned split (including a split pinned through one member), so a pinned Pi session beyond the 80-row window is no longer dropped from the Mac list. The phone's pinned section still counts independent pins only.

### 简体中文

- Mac 侧栏置顶区不再空白：开发机的首屏窗口现在保留桌面上所有能画成置顶的会话——独立置顶键，以及被置顶分屏组的全部成员（含成员独立钉提升出的整组置顶），落在 80 行外的置顶 Pi 会话不再从 Mac 列表里消失。手机置顶区仍然只按独立置顶判定。

## 0.24.366

### English

- A hosted pane keeps one terminal stream per session: a provisional key and its canonical history now share the same raw stream, control callback and ordered fan-out, so a promoted or reconnected session no longer alternates between two widths (a real Antigravity pane flipped 77×61 and 85×61) or rebuilds its pane, and detaching one alias withdraws only that view.
- Remote terminals redraw immediately: an agent's 4–7 KB full-screen redraw no longer waits behind the 8 KiB coalescing window, taking publish p95 from 20.8 ms to 0.5 ms and raising renders per display frame to 0.81–0.86.
- More than eight warm terminal streams no longer drag the keepalive server down: streaming channels get their own 32-slot budget instead of evicting each other every second, reconnects back off from 2 s to 30 s, the launchd server keeps 16384/65536 file limits and a bounded log, and a lost tmux server restarts and re-queues its sessions by itself — no dialog, banner, badge or notification.
- Hosted-session lifecycles are now observable and self-healing: a seven-day journal records server start, exit and loss plus every hosted session that died, with a hosted inventory; a failing lifecycle probe counts as unknown instead of an error.
- Idle hosted sessions are retired on evidence and restored silently: a seven-signal state machine, a 30-minute absolute floor, 12/6 resident budgets on 16 GB, a durable retirement record, and a resume that Corral retries instead of handing the failure back.
- Session rows show the latest real reply instead of a superseded error: SessKit 0.3.6 stops an old Codex/Pi quota excerpt from owning the list preview. Antigravity sessions bounded to a hosted placeholder also recover their native history, because retained session IDs now augment discovery instead of replacing it — ending the persistent new-session title and the “no recorded history file path” handoff error.
- TUI remembers each session's Your prompts state: rebinding a pane and coming back restores it, the same session in another pane agrees, and Ctrl+G still clears every remembered choice.
- Peer messaging is bounded further: entries past their queue timeout no longer dispatch late, bypass paths are closed, and a double reply is suppressed.

### 简体中文

- 托管格每个会话只保留一条终端流：临时 key 与它对应的正式历史现在共用同一条原始流、同一个控制回调，事件按序分发到各个订阅通道，被提升或重连的会话不再在两个宽度间来回跳（实测 Antigravity 一格在 77×61 与 85×61 之间切换）或重建终端，摘掉一个别名也只撤掉那一个视图。
- 远端终端重绘即时下发：智能体 4–7 KB 的全屏重绘不再被 8 KiB 合并窗口挡住，发布延迟 p95 从 20.8 ms 降到 0.5 ms，每个显示帧能渲染 0.81–0.86 次。
- 超过 8 路暖流不再拖垮保活服务端：实时流通道改用自己的 32 个槽位预算，不再每秒互相驱逐；重连从 2 秒起指数退避、封顶 30 秒；launchd 服务端保持 16384/65536 文件句柄上限与有界日志；tmux 服务端丢失后自行重启并按清单重新排队会话，不弹对话框、横幅、角标或通知。
- 托管会话生命周期可观测且能自愈：七天事件日志记录服务端启动、退出、丢失以及每个死掉的托管会话，并维护托管清单；生命周期探针失败记为“未知”，不再当错误。
- 空闲托管会话按证据退休、静默恢复：七种状态的状态机、30 分钟硬底线、16 GB 下 12/6 常驻预算、必须落地退休记录，恢复失败由 Corral 重试，不甩给用户。
- 会话列表显示最新真实回复，不再被过期报错占据：SessKit 0.3.6 让被取代的 Codex/Pi 额度错误不再占用预览。被停在托管占位符上的 Antigravity 会话也能恢复原生历史：保留的会话 ID 改为补充而不是替代原生发现，新的会话标题一直不变、“The original session has no recorded history file path”接力报错随之消失。
- 终端界面按会话记住本会话提示词的开合：分屏换绑再换回能恢复，同一会话在另一格看到同样状态，Ctrl+G 仍然是全部清空。
- 助手互发消息进一步收紧：超过排队超时的消息不再延迟投递，绕过路径关闭，重复回执被抑制。

## 0.24.365

### English

- Added full Google Antigravity (`agy`) runtime support across the CLI, TUI, command shim, bundled skills, and mobile remote relay: session scanning, rich transcripts, live hosted panes, prompt navigation, `ask_question` status, and cross-assistant resume/handoff.
- Updated pinned dependencies (`sesskit 0.3.4` and `agent-session-control 0.1.2`) and Antigravity attention signals so background tasks, mid-turn tool errors, and native `ERROR_MESSAGE` stops emit accurate terminal-only completion notifications without false mid-turn or paused-session alerts.

### 简体中文

- 新增对 Google Antigravity（`agy`）运行时的完整支持，覆盖命令行、终端界面、命令拦截（shim）、内置技能与手机远程接力：包括会话扫描、结构化对话详情、内嵌托管终端、提示词跳转、`ask_question` 等待状态与跨助手接力恢复。
- 升级内置依赖（`sesskit 0.3.4` 与 `agent-session-control 0.1.2`）并完善 Antigravity 关注状态检测：后台任务、工具调用中间报错及原生 `ERROR_MESSAGE` 终止都能准确判定，仅在轮次真正结束时推送完成通知，消除中间误报。

## 0.24.364

### English

- Compact A2A envelopes preserve the correlation marker and historical attribution while removing the automatic-reply invitation. Replies now consume a parent grant once and stop at four hops (`chain_budget_exhausted`), including automatic report-back; use `--reply-to` or `--new-chain` for explicit control.
- Added chain/cost visibility: `run list` exposes parent/hop identity, `corral a2a status` shows active chains, and `corral a2a ledger` aggregates pair/hour queue time and token usage. The daemon can send a rate-limited encrypted Agent chatter alert when one pair becomes unusually active.

### 简体中文

- A2A 信封更精简，保留关联 marker 与历史消息归因，不再附带诱导自动回复的说明。每次回复只消费一次父消息授权，最多 4 跳（`chain_budget_exhausted`），自动回执也受同一约束；可用 `--reply-to` 或 `--new-chain` 显式控制。
- 新增链路与成本观测：`run list` 展示父消息和 hop，`corral a2a status` 展示活跃链，`corral a2a ledger` 按发送方/目标/小时汇总排队耗时与 token。单对助手消息异常密集时，开发机可通过现有加密推送通道发送带冷却的 Agent chatter 提醒。

## 0.24.363

### English

- Agent-to-agent messaging is bounded against loops and stale echoes: creation briefs stay owner input, explicit unattributed sends remain marked as peer messages, interrupted/unknown/empty outcomes no longer wake the sender, and queue expiry stays on the run. Each sender/target is limited to four live A2A runs, with one ordered queue owner per target and named occupancy on capacity errors.
- Added `corral a2a status`, `corral a2a pause` and `corral a2a resume` to inspect and stop peer traffic without failing accepted work or ordinary owner submissions. `corral send` now rejects a busy receiver by default; explicit queuing has a 120-second default budget.

### 简体中文

- 助手互发消息现在有明确边界，避免循环与陈旧回声：新建任务简报仍是机主输入，显式未署名发送也保留同伴消息标记；中断、未知、空答案和排队过期不再唤醒发送方。每个发送方/目标最多容纳 4 个未结束 A2A run，同一目标只有一个按序执行的队列 owner，容量错误会列出占用者。
- 新增 `corral a2a status`、`corral a2a pause`、`corral a2a resume`，可查看并暂停助手间流量，不会把已接受工作判失败，也不影响机主普通任务。`corral send` 默认在接收方忙时拒绝，显式排队默认最多等待 120 秒。

## 0.24.362

### English

- Agent-to-agent messaging: `corral peers` lists other running agents (same project first, with state and reachability), and `corral send <runtime:id> "msg"` delivers a one-step attributed message whose final answer is reported back to the sender; agent-sent messages are marked in show/export.
- TUI: Ctrl/Option-click a path in the right pane to reveal it in Finder (folders open, files selected); relative paths resolve against the hosted pane's directory.
- Focused terminal is more responsive: the focused pane renders at display cadence with faster input echo, and remote terminal output publishes immediately after idle and for large bursts.
- Pi waiting attention is reported correctly, and hosted sessions gain tmux extended-key (CSI-u) support on newer tmux.

### 简体中文

- 助手互发消息：`corral peers` 列出其他运行中的助手（同项目优先，带状态与可达性），`corral send <运行时:id> "消息"` 一步送达带署名消息，对方最终答复会自动回传给发送方；show/export 会标出助手发送的消息。
- TUI：右栏按住 Ctrl/Option 点路径可在 Finder 中定位（文件夹打开，文件选中）；相对路径按所在托管格目录解析。
- 聚焦终端更跟手：聚焦格按显示节奏渲染、输入回显更快，远端终端输出在空闲后首包与大包直接下发不再固定等待。
- Pi 等待回答的关注提示已修正；新版 tmux 下托管会话支持扩展按键（CSI-u）。

## 0.24.361

### English

- Adding a split pane is instant: the new pane appears immediately with its title bar and a `Starting…` hint, then tmux hosting, the control channel and the first frame arrive in the background. The pane converts in place when the session is ready and disappears if hosting fails, instead of nothing happening until the agent was ready.
- Pane chrome is now a single bottom strip: the session title moved below the terminal, and the hint row only appears when there is something to say (restart, input not receiving keystrokes), instead of always showing an empty bar.
- New Session can open any folder through More → Open Folder…

### 简体中文

- 加分屏不再等托管：新格子立刻出现，带标题栏与「正在启动…」提示，tmux 建窗、控制通道与首帧随后在后台完成；会话就绪时就地转正，启动失败则自动收起。以前要等助手起好才有任何反应。
- 分屏底栏合并成一条：会话标题移到终端下方，提示行只在有内容时出现（重启、输入不生效），不再常驻一条空白行。
- 新建会话可从「更多 → 打开文件夹…」选任意目录。

## 0.24.360

### English

- Session titles now start with a task emoji (🔧 fix, ✨ feature, 📝 docs, 🚀 release…), chosen for the task domain so sessions are easier to scan and remember. Existing titles stay unchanged.
- New `corral flex` command launches the shareable agentflex activity card (animated, with PNG export), replacing the retired Python `corral wrap`.
- Remote image-only turns now submit correctly, and freshly created OpenCode sessions report input readiness instead of timing out.

### 简体中文

- 会话标题现在以任务 emoji 开头（🔧修复、✨功能、📝文档、🚀发布……），按任务领域选择，扫列表时更好认、更好记；已有标题保持不变。
- 新增 `corral flex` 命令，打开可分享的 agentflex 动态卡片（带动画，支持 PNG 导出），替代已退役的 Python 版 `corral wrap`。
- 远程纯图片消息现在可正常发出，新建的 OpenCode 会话能正确上报输入就绪，不再超时。

## 0.24.359

### English

- Deleting an OpenCode session now removes both copies created by its storage migration, so the session no longer resurfaces on the next scan.
- Fixed Homebrew installs for this release line: the bottled formula now vendors the agent-session-control dependency, so `brew install` and `brew upgrade corral` verify cleanly again.

### 简体中文

- 删除 OpenCode 会话时会同时清除其存储迁移产生的两份拷贝，会话不会在下次扫描时重新冒出来。
- 修复本版本线的 Homebrew 安装：预编译配方现在内置 agent-session-control 依赖，`brew install` 与 `brew upgrade corral` 可正常通过校验。

## 0.24.358

### English

- Remote typing stays responsive while the session list loads: list and watch snapshots no longer block keystrokes on the encrypted channel, so Mac and iPhone terminal input is not stuck behind a slow list refresh.
- The TUI filter now cycles Focus, Active and All, matching the Apple clients.
- Retry on an ended or stopped session resumes it first, so the terminal shows a fresh snapshot instead of a blank page.
- OpenCode upgrades no longer break session forking: version-aware resume, plus more robust image pasting.
- Session titles prefer the agent-native title over the empty-history placeholder.

### 简体中文

- 远端打字不再被会话列表加载卡住：列表与订阅快照不再占用加密通道的串行处理，按键输入不会排在慢列表后面，Mac 与 iPhone 终端输入更跟手。
- TUI 筛选现在按"关注 → 活跃 → 全部"循环，与苹果客户端一致。
- 对已结束或已停止的会话点重试会先恢复会话，终端显示最新快照而不是空白页。
- OpenCode 升级不再破坏会话分叉：按版本自适应恢复，图片粘贴更稳。
- 会话标题优先采用助手原生标题，不再被空历史占位符盖掉。

## 0.24.357

### English

- Corrected Quick Start space usage: show more recent combinations across two rows as terminal width allows, instead of stretching buttons. Removed the five-combination cap; existing session history supplies additional choices, and dismissed choices stay hidden.

### 简体中文

- 纠正快速开始的空间利用：根据终端宽度在两行内显示更多最近组合，而不是拉长按钮。取消固定五个的限制，从已有会话历史补充选项，移除的组合不会重新冒出。

## 0.24.356

### English

- Fixed Your prompts → latest in native terminal mode: return the agent-owned viewport to live output without losing the draft or interrupting the running task. Guard stale navigation replies and require write permission for the host action.
- Quick Start choices now fill each wrapped row, including the last row, while adapting to narrow and wide terminals.

### 简体中文

- 修复原生终端模式下「提问 → 最新」：将助手自己的滚动位置带回实时输出，保留草稿且不打断正在执行的任务；过期导航响应不再覆盖新操作，宿主动作也会检查写入权限。
- 快速开始选项会填满每一行，包括换行后的最后一行，同时适配窄屏与宽屏终端。

## 0.24.355

### English

- The Your prompts card's last row now returns the terminal pane's agent-owned viewport to live output through a guarded `terminal.latest` host action, so fullscreen agents that are scrolled back actually show their newest output again; the draft, running work and Chat/Terminal mode are preserved. Older hosts keep the previous local-buffer fallback, and Chat mode keeps its existing latest behaviour.
- The quick-filter switch is now Focus (关注): it lists sessions that need you or are worth keeping in view — waiting, working or recently active sessions, unread results from the last 7 days, and sessions touched in the last 30 minutes.
- Full-text search now finds matches in history beyond the recently loaded window.
- The Your prompts card's last row returns the conversation to its newest message, including live sessions.
- Idle CPU and memory are lower: the host service skips redundant state work, list loads reuse the shared scan index, and inactive transcripts, readers and outbound frames are bounded.
- Handoffs write a verbatim package under the Corral cache with every user message, recent conversation and tool activity, the in-flight call and the source Git state, without calling a model.
- Updated the pinned SessKit reader, terminal classification and warm-scan caching.

### 简体中文

- 提问卡片的最后一行现在通过宿主侧受控的 `terminal.latest` 动作，把终端分屏里助手自己的滚动位置带回最新输出；此前只清 Corral 外层缓冲，全屏助手仍停在旧消息。草稿、进行中的工作和聊天/终端模式都保留；旧宿主继续使用本地缓冲回退，聊天模式维持原有回到底部行为。
- 快捷筛选开关改为「关注」：列出需要你处理或值得留在视野里的会话——等待、运行中或刚有活动的会话、最近 7 天的未读结果，以及 30 分钟内碰过的会话。
- 会话全文搜索现在能命中最近加载范围之外的历史。
- 提问卡片最后一行可让会话回到最新消息，运行中的会话也可用。
- 降低空闲 CPU 与内存：宿主服务跳过重复状态计算，列表加载复用共享扫描索引，并限制非活跃对话、读取器和外发帧的保留量。
- 交接会在 Corral 缓存下写出逐字交接包：全部用户消息、最近的对话与工具活动、进行中的调用和源仓库 Git 状态，不调用模型。
- 更新 SessKit 读取器、终端识别与热扫描缓存。
