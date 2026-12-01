**语言：** [English](README.md) | 简体中文

<p align="center">
  <img src="docs/screenshots/corral-icon.png" alt="Corral" width="112" height="112">
</p>
<h1 align="center">Corral</h1>
<p align="center"><strong>在一个终端里直接驾驭所有实时 Agent TUI，并在 Mac 与 iPhone 上无缝接手。</strong></p>
<p align="center">
  Claude Code、Codex、OpenCode、Cursor、Pi 与 Antigravity 同屏协作。<br>
  内嵌实时助手终端、提问大纲秒跳、跨助手接力、A2A 多助手通信、配额余量查询与原生 Apple 远程联动一应俱全。
</p>

<p align="center">
  <a href="https://github.com/corral-dev/corral-tui/releases/latest"><img src="https://img.shields.io/github/v/release/corral-dev/corral-tui?color=256B4C&label=release" alt="最新发布"></a>
  <a href="https://github.com/corral-dev/corral-tui/actions/workflows/test.yml"><img src="https://img.shields.io/github/actions/workflow/status/corral-dev/corral-tui/test.yml?label=tests" alt="测试状态"></a>
  <a href="https://github.com/x0c/homebrew-tap"><img src="https://img.shields.io/badge/homebrew-x0c%2Ftap%2Fcorral-256B4C" alt="Homebrew"></a>
  <img src="https://img.shields.io/badge/platform-macOS%20%7C%20Linux-256B4C" alt="支持平台：macOS 与 Linux">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue" alt="MIT 许可"></a>
</p>

<h4 align="center"><a href="#安装">安装 CLI</a> &nbsp;·&nbsp; <a href="https://github.com/corral-dev/corral-apple/releases/latest">下载 Mac 应用</a> &nbsp;·&nbsp; <a href="https://github.com/corral-dev/corral-apple/blob/main/README.zh-CN.md#iphone">iPhone 编译指南</a></h4>

<p align="center">
  <img src="docs/screenshots/demo.gif" alt="在 Corral 中内嵌实时 Claude Code TUI、展开 Your prompts 跳转大纲、双栏并行实时 Claude 与 Codex TUI，以及全文检索演示" width="100%">
</p>

## 核心能力

<table>
<tr>
<td width="46%" valign="middle">

### 直接内嵌运行实时 Agent TUI

无需跳出 Corral，直接在右栏里实时交互 **Claude Code、Codex、OpenCode、Cursor、Pi 与 Antigravity** 的原生终端 TUI。所有会话托管于独立隔离的 `tmux` 保活进程中，关掉窗口或 SSH 断线都不会停机，按 `Enter` 随时重连；支持划词自动复制与粘贴截图进输入栏。

[终端交互指南 →](docs/TERMINAL_UI_KNOWLEDGE_BASE.md)

</td>
<td width="54%">
  <img src="docs/screenshots/live-tui.png" alt="Corral 右栏直接内嵌运行实时 Claude Code 终端界面，左侧统一展示六大助手状态" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### 多路实时 Agent TUI 并排分屏

在侧栏用 `Space` 勾选同项目下 2～4 个会话后按 `Enter`，即可在同一终端里**并排同屏监控 Claude Code 与 Codex 等多个实时 Agent TUI**，也能将实时终端与对话预览混排，按 `Ctrl+\` 一键收回焦点至侧栏。

</td>
<td width="54%">
  <img src="docs/screenshots/split-panes.png" alt="Corral 双栏并行分屏：左侧运行实时 Claude Code TUI，右侧运行实时 Codex TUI" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### 「Your prompts」提问跳转与快筛一键清除

长会话不再迷路：展开右上角悬浮 **Your prompts** 大纲（`Ctrl+G`），点击任意历史提问即可直接定位跳转——无论在**静态对话预览**还是**实时 `tmux` 终端回滚屏**里都精准生效，点「Back to latest」即回最新输出。侧栏快筛折叠后右侧出现 `×` 按钮一键清空。

</td>
<td width="54%">
  <img src="docs/screenshots/prompts-jump.png" alt="展开的 Your prompts (4) 提问跳转面板，以及左侧助手快筛折叠后的高亮标签与右侧 × 清除按钮" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### 跨助手无缝上下文接力

写了半截想让 Codex 审查，或者遇到上下文瓶颈/限流？按 `Ctrl+T` 选择「**基于当前历史新建会话**」，立即把上下文连同工作目录转交给六大助手中的任意一位；同一菜单还可导出全文、同助手分叉、原地重启与复制会话 ID。

[命令与接力参考 →](docs/SKILL.md)

</td>
<td width="54%">
  <img src="docs/screenshots/handoff.png" alt="Corral Ctrl+T 会话动作与跨助手接力菜单：覆盖 Claude、Codex、OpenCode、Cursor、Pi 与 Antigravity" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### A2A 多助手通信与安全治理

让多路并发的助手在同一开发机上有序协同：通过 `corral peers` 发现活跃同伴，`corral send <id> "…" --ask` 发起免轮询点对点询问（消息自动带 `[from <agent> · peer, not user]` 来源声明），内置 4 跳链预算、并发配额、`corral a2a pause/resume` 急停开关与 `corral a2a ledger` 账本审计。

</td>
<td width="54%">
  <img src="docs/screenshots/a2a.png" alt="Corral A2A 协同演示：展示同行探测、带 --ask 自动回传的 corral send、状态流控开关与 24 小时往来账本" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### 秒级跨助手全文搜索

按 `Ctrl+F` 直接穿透本机全部助手与所有仓库的完整对话正文，秒级列出高亮命中摘录并回车直达原消息位置，且不会打扰当前正在运行的实时分屏窗格。

</td>
<td width="54%">
  <img src="docs/screenshots/search.png" alt="Corral 全文搜索弹窗：跨多个助手实时高亮命中正文摘要" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### Quick Start 快捷启动与 Shell 直启 / Shim

按 `Ctrl+N` 从最近常用的 5 组「助手 × 项目」一键新建、过滤仓库或点 `More…` 挑选目录；也支持命令行直启 `corral claude`、`corral codex`，以及通过无锁 `shim` 拦截自动纳管在普通终端里直接拉起的助手会话。

</td>
<td width="54%">
  <img src="docs/screenshots/new-session.png" alt="Corral 新建会话弹窗：Quick Start 快捷组合、项目检索、More 目录选择器与六大助手" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### 后台工作流编排与限流自动降级

使用 `corral workflow` 运行多阶段 Python DAG 编排任务，支持按能力路由、触发限流后自动跨助手降级切换（如 `claude` → `codex`）及检查点续跑；编排过程与主会话列表干净隔离，并可在 Mac 上直观查看执行拓扑图。

</td>
<td width="54%">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/mac-workflows-dark.png">
    <img src="docs/screenshots/mac-workflows-light.png" alt="Mac 端 24 节点并行工作流 DAG 拓扑图：展示限流自动切换路由、JSON 步骤输出详情与断点续跑" width="100%">
  </picture>
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### 多助手配额余量实时查询

通过官方 `subswap` 插件与 `corral quotas`，无需切窗口即可实时掌握 Claude Code、Codex、Antigravity、OpenCode 与 Pi 等账号的 5 小时/7 天剩余配额百分比与重置倒计时，并在 Mac 与 iPhone 面板同步呈现只读环形仪表盘。

</td>
<td width="54%">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/mac-quotas-dark.png">
    <img src="docs/screenshots/mac-quotas-light.png" alt="多助手配额余量查询面板：展示 Claude、Codex 与 Antigravity 账号的 5 小时及 7 天剩余环形配额" width="100%">
  </picture>
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### Mac 端精排 Chat 与 Metal 实时终端互切

宿主运行 `corral remote pair` 配对后，即可在原生 Mac 应用（[corral-apple](https://github.com/corral-dev/corral-apple)）内随意切换窗格形态：左栏看可划选的高亮代码块与 `:line` Finder 跳转，右栏直接操控原生 Metal 渲染的实时 Agent TUI。

[corral-apple →](https://github.com/corral-dev/corral-apple) · [远程协议文档 →](docs/REMOTE_KNOWLEDGE_BASE.md)

</td>
<td width="54%">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/mac-terminal-dark.png">
    <img src="docs/screenshots/mac-terminal-light.png" alt="Corral Mac 客户端左右并排：左侧为精排代码对话流，右侧为原生 Metal 实时 Agent TUI 终端" width="100%">
  </picture>
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### 出门在外用 iPhone 随时推进

离开开发机后，通过局域网或自建端到端加密的 [corral-relay](https://github.com/corral-dev/corral-relay) 在 iPhone 上优先处理等待回答（`?`）与未读结果（`●`），查看代码卡片、追加后续指令排队，并接收 APNs 通知直达会话。

</td>
<td width="54%" align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/iphone-sessions-dark.png">
    <img src="docs/screenshots/iphone-sessions-light.png" alt="Corral iPhone 会话列表：清晰展示各助手等待与未读角标" width="48%">
  </picture>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/iphone-chat-dark.png">
    <img src="docs/screenshots/iphone-chat-light.png" alt="Corral iPhone 对话页：清晰代码块与工具调用反馈" width="48%">
  </picture>
</td>
</tr>
</table>

**更多内建能力：**

- **每周工作战报（`corral flex`）：** 本地汇总六大助手 Token 用量、峰值并发与活跃时段热力图并保存 1200×630 PNG 分享卡（由 [agentflex](https://github.com/corral-dev/agentflex) 驱动）。
- **面向脚本与智能体的只读/执行契约：** `corral list --compact`、`corral search "…" --deep` 与 `corral show <id>` 提供稳定 JSON/TSV/JSONL 输出。
- **官方插件生态（`corral plugin`）：** 内置 `workflow`、`a2a`、`subswap` 三大官方插件并支持自动依赖校验修复。
- **智能摘要标题：** 可调用本机网关或安装助手为无标题长会话生成简明标题。

---

## 支持的编程助手

直接使用本机已安装的命令行工具与现有订阅账号，不绑定中间代理计费：

<p align="center">
  <kbd>Claude Code</kbd> &nbsp;
  <kbd>Codex</kbd> &nbsp;
  <kbd>OpenCode</kbd> &nbsp;
  <kbd>Cursor</kbd> &nbsp;
  <kbd>Pi</kbd> &nbsp;
  <kbd>Antigravity</kbd>
</p>

---

## Corral 全家桶组件

| 组件 | 定位 | 平台与协议 |
| --- | --- | --- |
| **[corral-tui](https://github.com/corral-dev/corral-tui)** | 终端工作台、实时 TUI 托管、A2A、工作流与宿主 CLI | macOS / Linux · MIT |
| **[corral-apple](https://github.com/corral-dev/corral-apple)** | 原生 Mac（`macOS 26+`）与 iPhone（`iOS 17+`）伴侣端 | Mac：[公证 DMG](https://github.com/corral-dev/corral-apple/releases/latest) / Homebrew Cask · iPhone：Xcode 源码构建 · GPL-3.0 |
| **[corral-relay](https://github.com/corral-dev/corral-relay)** | 可自建的端到端加密 WebSocket 中继及 APNs 推送桥 | macOS / Linux / Windows · AGPL-3.0-only |

---

## 安装

在 **macOS 或 Linux（Homebrew）** 下：

```bash
brew install x0c/tap/corral
corral
```

请使用完整 tap 名称：直接运行 `brew install corral` 会安装另一个同名工具。Homebrew 会自动补全 Python 与 `tmux`。

更新执行 `brew update && brew upgrade x0c/tap/corral`，或运行 `corral update` 交互升级（会联动保持 `/Applications/Corral.app` 主版本一致，加 `--no-mac` 可跳过）。

<details>
<summary>不使用 Homebrew（macOS / Linux 安装脚本）</summary>

依赖 **Python 3.10+** 与 **tmux 3.2+**（macOS 若未安装脚本会准备隔离环境）：

```bash
curl -fsSL https://raw.githubusercontent.com/corral-dev/corral-tui/main/install.sh | bash
corral
```

若提示找不到 `corral`，请按脚本结尾输出补充 `PATH`。源码降级构建原生扩展需要 Rust。

</details>

请单独安装并登录至少一个支持的编程助手 CLI。Corral 在允许的范围内默认携带自动授权模式以便后台顺畅运行。**不支持 Windows 及 WSL。**

### 配对 Mac 与 iPhone

```bash
brew install --cask x0c/tap/corral-mac   # 安装 Mac 客户端并同步 corral CLI
corral remote pair                        # 在开发机上执行配对
```

同局域网扫码或粘贴配对码直连（可加 `--readonly` 设成只读模式）。外网使用请自建 [corral-relay](https://github.com/corral-dev/corral-relay#quick-start)；开源版不提供公共中继。

---

## 常用快捷键与 CLI 命令

| 快捷键 | 操作 |
| --- | --- |
| `/` | 按项目名或标题即时筛选列表 |
| `Ctrl+F` | 跨助手全文搜索历史内容 |
| `Enter` | 接入活跃托管 Agent TUI 或恢复已结束会话 |
| `Ctrl+G` | 展开 / 收起 **Your prompts** 提问跳转浮窗 |
| `Ctrl+N` | 新建会话（Quick Start 快捷组合 / 挑目录） |
| `Ctrl+P` | 置顶或取消置顶会话 |
| `Space` 后按 `Enter` | 同仓库 2～4 个会话并排分屏（支持多路实时 TUI） |
| `Ctrl+T` | 会话菜单：导出、分叉、重启或跨助手上下文接力 |
| `Ctrl+\` | 焦点一键切回侧边栏 |
| `Esc` | 关闭当前弹窗或退出（托管中的 `tmux` 会话持续运行） |

```bash
corral claude                      # 直启新会话（支持 codex / opencode / cursor / pi / antigravity）
corral peers --project . --active  # 查看同项目当前活跃同伴
corral send <id> "question" --ask  # 发送 A2A 询问并自动接收回复
corral a2a status && corral a2a ledger --hours 24
corral quotas                      # 只读查询各助手配额余量
corral flex                        # 打开近 7 天活动统计动效卡（按 `s` 存 PNG）
```

完整 JSON/TSV/JSONL 输出规范与编排协议见 [docs/SKILL.md](docs/SKILL.md)。

---

## 隐私与支持

- 会话浏览、全文检索与 `corral flex` 全部只在本机读取，不上传任何源码与会话内容。
- 可选自动标题会经本地配置的模型网关或已有助手登录态请求摘要；更新检查请求 GitHub。
- 与 Apple 客户端间传输全程端到端加密。详情见 [隐私声明](PRIVACY.md)。
- **文档与反馈：** [命令参考](docs/SKILL.md) · [终端使用指南](docs/TERMINAL_UI_KNOWLEDGE_BASE.md) · [远程指南](docs/REMOTE_KNOWLEDGE_BASE.md) · [参与贡献](CONTRIBUTING.md) · [问题反馈](https://github.com/corral-dev/corral-tui/issues/new/choose)

## 相关工具

| 仓库 | 说明 |
| :--- | :--- |
| **[corral-apple](https://github.com/corral-dev/corral-apple)** | 原生 Mac（`macOS 26+`）与 iPhone（`iOS 17+`）伴侣客户端，支持多栏分屏、实时 Metal 终端、工作流拓扑与配额仪表盘。 |
| **[corral-relay](https://github.com/corral-dev/corral-relay)** | 可自建的端到端加密 WebSocket 中继及 APNs 推送桥接服务。 |
| **[subswap](https://github.com/x0c/subswap)** | 无需退出登录，一站式查看剩余额度并切换 Claude Code、Codex、Cursor、Kimi Code、OpenCode、Command Code 与 Antigravity 账号。 |
| **[agentsync](https://github.com/x0c/agentsync)** | 从单一真实来源向各编程助手统一同步 `AGENTS.md`、`CLAUDE.md`、Skills 与 MCP 配置。 |
| **[agent-doc-skills](https://github.com/x0c/agent-doc-skills)** | 为仓库构建可导航文档体系的技能集（`doc-init`、`doc-update`、`doc-compact`），减少助手每次重新摸索仓库。 |
| **[sesskit](https://github.com/x0c/sesskit)** | 解析并导出 Claude Code、Codex、OpenCode、Cursor、Pi 与 Antigravity 的本地历史记录。 |

[MIT 许可协议](LICENSE)
