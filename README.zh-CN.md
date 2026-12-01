**语言：** [English](README.md) | 简体中文

<p align="center">
  <img src="docs/screenshots/corral-icon.png" alt="Corral" width="112" height="112">
</p>
<h1 align="center">Corral</h1>
<p align="center"><strong>在一个终端里调度所有 AI 编程助手，并在 Mac 与 iPhone 上无缝接手。</strong></p>
<p align="center">
  Claude Code、Codex、OpenCode、Cursor、Pi 与 Antigravity 同屏协作。<br>
  沿用本地已有订阅，实时掌握待回复会话、全局搜索历史、跨助手转交上下文，关闭终端后后台任务依然持续运行。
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
  <img src="docs/screenshots/demo.gif" alt="在 Corral 中切换会话、搜索历史记录并开启多栏分屏" width="100%">
</p>

## 核心能力

<table>
<tr>
<td width="46%" valign="middle">

### 六大助手统一驾驶舱

在一个侧栏里汇集 Claude Code、Codex、OpenCode、Cursor、Pi 与 Antigravity 的全部会话，用统一的状态标识区分执行中、新结果与等待回答。支持 **Focus** / **Active** / **All** 快速切换、按助手与项目过滤，筛选折叠后可直接点击右侧 `×` 一键清除。

[终端操作指南 →](docs/TERMINAL_UI_KNOWLEDGE_BASE.md)

</td>
<td width="54%">
  <img src="docs/screenshots/list.png" alt="Corral 终端界面：侧栏统一展示多个助手会话，右侧同步显示 Markdown 对话预览" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### 跨助手上下文接力

写了半截想让 Codex 接手审查，或者某助手额满需要切模型？按 `Ctrl+T` 选择「**基于当前历史新建会话**」，即可在六大助手间无缝转交历史上下文并保留原工作目录；同一菜单也支持导出记录、同助手分叉或原地重启。

[接力与命令参考 →](docs/SKILL.md)

</td>
<td width="54%">
  <img src="docs/screenshots/handoff.png" alt="Corral 会话操作与跨助手接力弹窗：可将当前 Claude 会话上下文直接转交给 Codex、OpenCode、Cursor、Pi 或 Antigravity" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### 同仓库多栏并行分屏

用 `Space` 多选同一仓库下的 2～4 个会话后按 `Enter`，即可分屏并排查看多路助手进展。内嵌实时终端与对话预览可随时切换，按 `Ctrl+\` 一键将焦点收回合栏，托管任务全程运行于 `tmux` 中。

</td>
<td width="54%">
  <img src="docs/screenshots/split-panes.png" alt="Corral 多栏分屏：同时并排运行多个助手会话并展示顶部多助手创建栏" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### 秒级跨助手全文搜索

按 `Ctrl+F` 直接穿透全部助手与项目的完整历史正文进行检索，实时高亮命中片段并支持回车直达原对话位置，同时保持当前打开的分屏与终端状态不被打断。

</td>
<td width="54%">
  <img src="docs/screenshots/search.png" alt="Corral 全文搜索弹窗：跨 Claude、Antigravity、Cursor 与 Codex 命中关键词并高亮摘录" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### Quick Start 与直启命令

按 `Ctrl+N` 从最近常用的 5 组「助手 × 项目」快捷启动、搜索历史项目或通过 `More…` 浏览任意目录；也能直接在 Shell 中运行 `corral claude`、`corral codex` 或 `corral antigravity` 直启。

</td>
<td width="54%">
  <img src="docs/screenshots/new-session.png" alt="新建会话弹窗：展示 Quick Start 快捷组合、项目过滤与全部六个编程助手选择" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### 后台工作流编排与配额降级

通过 `corral workflow` 执行多阶段 DAG 工作流编排，支持按能力路由、触发限流后自动降级切换（如 `claude` → `codex`）以及断点续跑；编排会话不会污染主列表，并可在 Mac 端以拓扑图直观跟踪每一步状态。

</td>
<td width="54%">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/mac-workflows-dark.png">
    <img src="docs/screenshots/mac-workflows-light.png" alt="Mac 端 24 模块并行工作流拓扑图：展示阶段状态、配额自动降级路由、步骤输出与单步续跑操作" width="100%">
  </picture>
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### 原生 Mac 分屏与代码块卡片

搭配 [corral-apple](https://github.com/corral-dev/corral-apple) 并在宿主机执行 `corral remote pair`，即可在 macOS 上多窗格并排查阅语法高亮代码块、点击 `:line` 路径直达文件或一键切换至原生 Metal 终端界面。

[corral-apple →](https://github.com/corral-dev/corral-apple) · [远程访问指南 →](docs/REMOTE_KNOWLEDGE_BASE.md)

</td>
<td width="54%">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/mac-split-dark.png">
    <img src="docs/screenshots/mac-split-light.png" alt="Corral Mac 客户端分屏界面：并排查看不同助手的会话输出、代码卡片与侧栏" width="100%">
  </picture>
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### 离开电脑，在 iPhone 上随时推进

出门后通过局域网或自建端到端加密的 [corral-relay](https://github.com/corral-dev/corral-relay) 连回开发机，用 iPhone 优先处理待回答提问、追加后续指令排队，并接收 APNs 推送提醒。

</td>
<td width="54%" align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/iphone-sessions-dark.png">
    <img src="docs/screenshots/iphone-sessions-light.png" alt="Corral iPhone 会话列表：清晰展示各助手的未读与等待状态" width="48%">
  </picture>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/iphone-chat-dark.png">
    <img src="docs/screenshots/iphone-chat-light.png" alt="Corral iPhone 对话视图：支持完整代码卡片与工具调用进度" width="48%">
  </picture>
</td>
</tr>
</table>

**更多内建能力：**

- **断网不断会话（Keepalive）：** 托管助手全部运行于 `tmux`，关闭 Corral 或 SSH 掉线均不会中止后台任务。
- **命令行无感接管（Shim）：** 在任何 Shell 中直接运行的 `claude` / `codex` / `opencode` / `cursor` / `pi` / `antigravity` 会话，同样可在 Corral 中接管查看。
- **每周工作战报（`corral flex`）：** 本地统计全助手 Token 消耗、并发峰值与活跃热力图并导出 1200×630 PNG 分享卡（由 [agentflex](https://github.com/corral-dev/agentflex) 驱动）。
- **脚本与自动化友好：** 提供 `corral list --compact`、`corral search --deep`、`corral show` 与标准 JSON/TSV/JSONL 输出契约。
- **插件与配额整合：** 通过 `corral plugin` 扩展宿主工作流等插件能力，配合 [subswap](https://github.com/x0c/subswap) 可直接在客户端查看只读剩余配额。

---

## 支持的编程助手

直接使用本机已安装的命令行工具与个人订阅账号，不绑定代理计费：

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

| 组件 | 定位 | 平台与分发方式 |
| --- | --- | --- |
| **[corral-tui](https://github.com/corral-dev/corral-tui)** | 终端工作台、会话管理、工作流与远程宿主守护 CLI | macOS / Linux · MIT |
| **[corral-apple](https://github.com/corral-dev/corral-apple)** | 原生 Mac（`macOS 26+`）与 iPhone（`iOS 17+`）伴侣端 | Mac：[公证 DMG](https://github.com/corral-dev/corral-apple/releases/latest) / Homebrew Cask · iPhone：Xcode 源码构建 · GPL-3.0 |
| **[corral-relay](https://github.com/corral-dev/corral-relay)** | 自建端到端加密 WebSocket 中继与 APNs 推送桥 | macOS / Linux / Windows · AGPL-3.0-only |

---

## 安装

在 **macOS 或 Linux（Homebrew）** 下：

```bash
brew install x0c/tap/corral
corral
```

请保留完整 tap 名称：直接运行 `brew install corral` 会安装另一个无关工具。Homebrew 会自动补齐 Python 与 `tmux`。

更新请执行 `brew update && brew upgrade x0c/tap/corral`，或运行 `corral update` 交互升级（若本机装有 `/Applications/Corral.app`，也会保持主版本联动更新，可加 `--no-mac` 跳过）。

<details>
<summary>不使用 Homebrew（macOS / Linux 一键安装脚本）</summary>

预先准备好 **Python 3.10+** 与 **tmux 3.2+**（macOS 若缺失时脚本会自动补全独立环境），随后执行：

```bash
curl -fsSL https://raw.githubusercontent.com/corral-dev/corral-tui/main/install.sh | bash
corral
```

若终端提示找不到 `corral`，请按脚本结尾打印的 `PATH` 指引添加到 Shell 配置。从源码构建原生轮子需要 Rust 环境。

</details>

使用前至少安装并登录任意一款支持的 CLI 编程助手。Corral 会在能力允许的范围内默认启用自动授权参数以便顺利执行。**不支持 Windows 及 WSL。**

### 配对 Mac 与 iPhone 客户端

```bash
brew install --cask x0c/tap/corral-mac   # 同时安装 Mac 客户端与同版本 CLI
corral remote pair                        # 在运行助手的开发机上执行
```

局域网内扫码或粘贴配对码即可直接直连（需要只读查看可使用 `corral remote pair --readonly`）。跨网络访问请搭配自建的 [corral-relay](https://github.com/corral-dev/corral-relay#quick-start)；开源版不内置公共共享中继。

---

## 常用快捷键与 CLI 命令

| 快捷键 | 操作 |
| --- | --- |
| `/` | 过滤项目名称与会话标题 |
| `Ctrl+F` | 跨助手全文检索历史正文 |
| `Enter` | 恢复已结束会话，或接入活跃托管终端 |
| `Ctrl+N` | 新建会话 |
| `Ctrl+P` | 置顶或取消置顶当前会话 |
| `Space` 后按 `Enter` | 勾选同项目 2～4 个会话并排分屏 |
| `Ctrl+T` | 会话菜单：导出、同助手分叉、重启或跨助手接力 |
| `Ctrl+\` | 将输入焦点切回侧边栏 |
| `Esc` | 关闭当前弹窗或退出（托管终端继续后台运行） |

```bash
corral claude                     # 直启新会话（同样支持 codex / opencode / cursor / pi / antigravity）
corral list --top 10 --compact    # 脚本可用的精简会话列表
corral search "login" --deep      # 命令行深度检索会话内容
corral show <id> --messages 10    # 查看指定会话消息
corral flex                       # 打开近 7 天活动统计动效卡（按 `s` 导出分享图）
```

更多导出格式与自动化参数见 [命令参考文档](docs/SKILL.md)。

---

## 隐私与反馈

- 会话列表、全文检索与 `corral flex` 全部只在本机读取与统计，不上传任何代码或历史对话。
- 可选的自动标题生成会调用你配置的模型网关或本机已有助手登录态；版本更新检查会请求 GitHub。
- 与 Apple 客户端之间的远程传输全程端到端加密。详见 [隐私声明](PRIVACY.md)。
- **更多文档与反馈：** [命令参考](docs/SKILL.md) · [终端交互指南](docs/TERMINAL_UI_KNOWLEDGE_BASE.md) · [远程访问指南](docs/REMOTE_KNOWLEDGE_BASE.md) · [参与贡献](CONTRIBUTING.md) · [提交问题](https://github.com/corral-dev/corral-tui/issues/new/choose)

## 相关工具

| 仓库 | 说明 |
| :--- | :--- |
| **[corral-apple](https://github.com/corral-dev/corral-apple)** | 原生 Mac（`macOS 26+`）与 iPhone（`iOS 17+`）伴侣客户端，支持多窗格对话、工作流视图与实时终端。 |
| **[corral-relay](https://github.com/corral-dev/corral-relay)** | 可自建的端到端加密 WebSocket 中继及 APNs 推送桥接服务。 |
| **[subswap](https://github.com/x0c/subswap)** | 无需退出登录，一站式查看剩余额度并切换 Claude Code、Codex、Cursor、Kimi Code、OpenCode、Command Code 与 Antigravity 账号。 |
| **[agentsync](https://github.com/x0c/agentsync)** | 从单一真实来源向各编程助手统一同步 `AGENTS.md`、`CLAUDE.md`、Skills 与 MCP 配置。 |
| **[agent-doc-skills](https://github.com/x0c/agent-doc-skills)** | 为仓库构建可导航文档体系的技能集（`doc-init`、`doc-update`、`doc-compact`），减少助手每次重新摸索仓库。 |
| **[sesskit](https://github.com/x0c/sesskit)** | 解析并导出 Claude Code、Codex、OpenCode、Cursor、Pi 与 Antigravity 的本地历史记录。 |

[MIT 许可协议](LICENSE)
