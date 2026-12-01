**语言：** [English](README.md) | 简体中文

<p align="center">
  <img src="docs/screenshots/corral-icon.png" alt="Corral" width="112" height="112">
</p>
<h1 align="center">Corral</h1>
<p align="center"><strong>在一个终端里运行所有编程助手，离开电脑也能用手机接着做。</strong></p>
<p align="center">Claude Code、Codex、OpenCode、Cursor、Pi 和 Antigravity 并排工作。一眼看出哪个助手在等你、最多四格分屏协作，关掉工作区后托管助手依然继续运行。</p>

<p align="center">
  <a href="https://github.com/corral-dev/corral-tui/releases/latest"><img src="https://img.shields.io/github/v/release/corral-dev/corral-tui?color=256B4C&label=release" alt="最新版本"></a>
  <a href="https://github.com/corral-dev/corral-tui/actions/workflows/test.yml"><img src="https://img.shields.io/github/actions/workflow/status/corral-dev/corral-tui/test.yml?label=tests" alt="测试"></a>
  <a href="https://github.com/x0c/homebrew-tap"><img src="https://img.shields.io/badge/homebrew-x0c%2Ftap%2Fcorral-256B4C" alt="Homebrew"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue" alt="MIT 许可证"></a>
</p>

<p align="center">
  <img src="docs/screenshots/demo.gif" alt="在 Corral 里切换编程助手会话、搜索对话历史，并把两个会话并排打开" width="100%">
</p>
<p align="center"><em>一个侧栏管齐六种助手：随时预览对话、搜索历史，或分屏并排推进。</em></p>

<p align="center">
  <img src="docs/screenshots/list.png" alt="Corral 浅色主题终端界面：左侧为 Claude Code、Antigravity、Cursor、Codex 会话列表，右侧为对话预览" width="100%">
</p>

## 组件与下载

| 组件 | 用途 | 平台与获取方式 |
| --- | --- | --- |
| **[终端工作区与主机](https://github.com/corral-dev/corral-tui)** | 在一个终端里运行、监控、搜索和接力全部编程助手。 | macOS / Linux · 见下文安装 |
| **[Mac 与 iPhone 客户端](https://github.com/corral-dev/corral-apple)** | 离开终端也能跟进对话、切换实时终端与回答提问。 | Mac（`macOS 26+`）：[签名 DMG](https://github.com/corral-dev/corral-apple/releases/latest) 或 Homebrew Cask · iPhone（`iOS 17+`）：Xcode 源码构建 |
| **[自建中继](https://github.com/corral-dev/corral-relay)** | 跨网络端到端加密连接开发机与 Apple 客户端（可选 APNs 推送）。 | macOS / Linux / Windows · AGPL-3.0-only |
| **Corral Ideas** | 在本地随手记录想法，由统筹助手拆解成任务交给编程助手推进。 | 规划中 |

## 安装

**已安装 Homebrew 的 macOS 或 Linux**：

```bash
brew install x0c/tap/corral
corral
```

请使用完整名称：`brew install corral` 会安装另一个不相关的项目。Homebrew 会一并安装 Python 和 tmux。

升级使用 `brew update && brew upgrade x0c/tap/corral`，或执行 `corral update` 交互式自更新。若本机已安装 `/Applications/Corral.app`，`corral update` 还会同步更新桌面端到同版本（加 `--no-mac` 可跳过）。

<details>
<summary>不使用 Homebrew（macOS / Linux 一键安装脚本）</summary>

先安装 **Python 3.10+** 和 **tmux 3.2+**（macOS 若缺少运行环境，安装脚本会自动准备独立的 Python 与 tmux），然后运行：

```bash
curl -fsSL https://raw.githubusercontent.com/corral-dev/corral-tui/main/install.sh | bash
corral
```

如果终端找不到 `corral`，按安装器提示设置 PATH。回退到源码构建时需要 Rust。

</details>

请另外安装并登录至少一个支持的编程助手。Corral 免费，采用 MIT 许可证；各助手使用自己的账号，可能产生费用。**不支持 Windows 和 WSL。**

## 能帮你做什么

- **知道哪个在等你。** Claude Code、Codex、OpenCode、Cursor、Pi 和 Antigravity 中正在运行、刚出结果、或等你回答的会话，集中显示在同一个侧栏。
- **同时推进多个任务。** 最多四个会话分屏，相关任务可以分组、置顶。
- **走开了助手照样跑。** 关掉 Corral 或断开 SSH 后，托管会话继续运行（需保持开发机唤醒）。
- **换个助手接着做。** 把任务连同对话历史交给另一个助手新开会话，比如 Claude 写完交给 Codex 检查。
- **用 Mac 或 iPhone 接着做。** 不开终端，也能用原生应用实时看输出、排队追问、查看助手用量限额或回答提问。
- **快速找回历史对话。** 快速筛选按「关注 → 活跃 → 全部」循环切换，可组合助手与项目下拉筛选（筛选收起时右侧可直接点 `×` 一键清除），也可跨所有助手全文搜索；所有筛选只过滤侧栏，不影响右侧已打开的会话。

## 开始使用

打开 `corral`，侧栏会列出已有的助手会话。选中对话即可预览记录，这一步不会启动助手。按 `Enter` 恢复已结束的会话，或进入正在托管的助手终端。

按 `Ctrl+N` 新建会话。「快捷启动」会记住最近用过的五个助手＋项目组合，点选即可直接启动，右键可移除。也可以在终端里指定助手直启：

```bash
corral claude
# 也支持：corral codex | corral opencode | corral cursor | corral pi | corral antigravity
```

用 `Space` 选中二至四个会话，再按 `Enter` 分屏打开。关闭其中一个分屏只是收起画面，不会结束正在托管的助手。

想换助手继续时，选中或打开会话，按 `Ctrl+T` 选择目标助手。例如 Claude 完成实现后，可以让 Codex 新开会话检查这段对话。源对话保持完整，接手的助手自行读取所需历史。要用原助手原生恢复，按 `Enter` 即可。

按 `Ctrl+\` 把键盘焦点交回侧栏。退出 Corral 后，托管的助手继续运行。

Corral 启动助手时，会在支持的情况下启用自动批准模式，助手将以你当前本机用户的权限执行操作。

### 记住这几个快捷键

| 按键 | 操作 |
| --- | --- |
| `/` | 筛选项目和会话标题 |
| `Ctrl+F` | 搜索对话正文 |
| `Enter` | 恢复或进入选中的会话 |
| `Ctrl+N` | 新建会话 |
| `Ctrl+P` | 置顶或取消置顶选中的会话 |
| `Space`，然后 `Enter` | 选中二至四个会话并分屏打开 |
| `Ctrl+T` | 操作菜单：导出、复制或交给另一个助手 |
| `Ctrl+\` | 把输入焦点交回侧栏 |
| `Esc` | 关闭当前弹窗或退出 |

侧栏快捷键在侧栏获得焦点时生效。当前界面可用的操作会显示在底部提示栏。

<details>
<summary>更多 TUI 界面：全文搜索与新建会话弹窗</summary>

<p align="center">
  <img src="docs/screenshots/search.png" alt="全文搜索结果与命中的对话片段" width="100%">
</p>
<p align="center">
  <img src="docs/screenshots/new-session.png" alt="新建会话弹窗：Quick Start 快捷组合、项目筛选与六种助手列表" width="100%">
</p>

</details>

## 晒出你的一周

`corral flex` 会播放一张动态卡片，汇总最近 7 天所有助手的 token、会话数、每天用量、最高并行会话数、各助手占比，以及按星期和小时排布的活跃热力图。按 `s` 保存 1200×630 PNG 用来分享。数据全部在本地读取，不上传任何内容。卡片由 [agentflex](https://github.com/corral-dev/agentflex) 驱动，不装 Corral 也能单独运行：

```bash
corral flex          # 或：npx agentflex
corral flex --month  # 或 --all、--png week.png
```

<p align="center">
  <img src="https://raw.githubusercontent.com/corral-dev/agentflex/main/docs/demo.gif" alt="使用虚构数据的 agentflex 动态卡片" width="100%">
</p>

## 用 Mac 或 iPhone 接着做

原生 Apple 应用与终端看到的是同一批会话：并排查看带语法高亮的代码块对话或切换实时终端、按 `⌥↩` 排队追问，或在离开电脑时回答助手提问。

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/mac-split-dark.png">
    <img src="docs/screenshots/mac-split-light.png" alt="Corral Mac 版：左侧为会话列表，右侧并排显示一个 Claude Code 会话和一个 Codex 评审会话" width="100%">
  </picture>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/iphone-sessions-dark.png">
    <img src="docs/screenshots/iphone-sessions-light.png" alt="Corral iPhone 版会话列表（演示数据）" width="45%">
  </picture>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/iphone-chat-dark.png">
    <img src="docs/screenshots/iphone-chat-light.png" alt="Corral iPhone 版代码评审对话（含语法高亮代码块与工具调用）" width="45%">
  </picture>
</p>

- **Mac：** 执行 `brew install --cask x0c/tap/corral-mac` 安装，或下载[签名 DMG](https://github.com/corral-dev/corral-apple/releases/latest)（需要 macOS 26 及以上），内置 Sparkle 自动更新。
- **iPhone：** 使用 Xcode [从源码构建](https://github.com/corral-dev/corral-apple/blob/main/README.zh-CN.md#iphone)（iOS 17+）。目前尚无公开的 App Store 或 TestFlight 下载。

安装命令行工具不会同时安装 Mac 应用；安装或更新 Mac 应用时，会自动安装并同步匹配的 Corral CLI（源码开发版不会被覆盖）。装好应用后，在运行助手的开发机上执行：

```bash
corral remote pair
```

配对会开启远程连接，并自动补装缺失的远程组件。在同一局域网内，用应用扫描或粘贴配对码即可。外出使用需要自行部署中继；Corral 不内置共享公共中继。远程通信采用端到端加密，跨网络配置见[中继快速开始](https://github.com/corral-dev/corral-relay#quick-start)。若设备只需查看会话，可使用 `corral remote pair --readonly` 配对。

## 隐私

- 会话浏览、全文搜索和 `corral flex` 仅读取本地助手历史。
- 可选的标题生成优先使用你配置的模型网关；未配置时复用已安装助手的现有登录，简短摘录可能消耗对应账号额度。
- 更新检查会访问 GitHub。
- 配对即表示授权该设备读取并操作你的会话；远程通信采用端到端加密。

数据流向与控制方式见[隐私说明](PRIVACY.md)。

## 给脚本和编程助手

```bash
corral list --top 10 --compact
corral search "login" --deep
corral show <session-id> --messages 10 --compact
```

JSON / TSV 与 JSONL 导出、自动化参数与接力计划详见[命令参考](docs/SKILL.md)。

## 常见问题

### Corral 与云端沙箱或纯 tmux 有什么区别？

Corral 是运行在 macOS 和 Linux 本机 `tmux` 上的本地优先终端工作区，直接驱动你本机已安装的编程 CLI，不用一次性容器，也没有托管中继；同时补齐了统一的状态提醒、最多四格分屏、全历史正文搜索、跨助手接力，以及原生 iPhone / Mac 同步。

### 如何在 iPhone 或 Mac 上查看并回复 Claude Code / Codex 会话？

安装原生 [Corral Apple 应用](https://github.com/corral-dev/corral-apple)，并在运行助手的电脑上执行 `corral remote pair`。同一局域网内直连，跨网络则通过你自建的 [corral-relay](https://github.com/corral-dev/corral-relay) 进行端到端加密通信。Mac 版可通过 Homebrew Cask 安装或在 [Releases](https://github.com/corral-dev/corral-apple/releases/latest) 直接下载签名版；iPhone 版目前需用 Xcode 从源码构建。

### 如何把 Claude Code 的会话交给 Codex 或其他助手接着做？

选中或打开会话后按 `Ctrl+T`，选择目标助手。Corral 会为目标助手新建一个会话并让它读取原对话历史，原会话本身保持不变。

### Corral 会上传我的代码或对话历史吗？

不会。会话浏览、正文搜索和 `corral flex` 全部在本地运行。仅在开启标题生成时使用你配置的模型网关或已有助手登录，检查更新会访问 GitHub，已配对的远程设备之间采用端到端加密。

## 获取帮助与参与贡献

- [命令参考](docs/SKILL.md)：命令行用法与自动化
- [终端指南](docs/TERMINAL_UI_KNOWLEDGE_BASE.md)：分屏、分组、焦点与快捷键
- [远程指南](docs/REMOTE_KNOWLEDGE_BASE.md)：手机配对与自建中继
- [参与贡献](CONTRIBUTING.md)：开发与提交改动
- [报告问题或提出建议](https://github.com/corral-dev/corral-tui/issues/new/choose)：请附系统、终端、Corral 版本和复现步骤，并去除对话中的隐私内容

如果 Corral 适合你的工作方式，可以点 Star 收藏，方便以后找到。

## 相关工具

如果你每天在多个 AI 编程助手之间切换，看看这套本地优先工具链的其余部分：

| 仓库 | 说明 |
| :--- | :--- |
| **[corral-apple](https://github.com/corral-dev/corral-apple)** | 原生 Mac（macOS 26+）与 iPhone（iOS 17+）客户端，支持多格分屏对话与实时终端。 |
| **[corral-relay](https://github.com/corral-dev/corral-relay)** | 自建端到端加密中继与可选 APNs 推送桥接服务，用于跨网络连接 Corral。 |
| **[subswap](https://github.com/x0c/subswap)** | 查剩余额度，一键切换 Claude Code、Codex、Cursor、Kimi Code、OpenCode、Command Code 和 Antigravity 账号，不用反复登录。 |
| **[agentsync](https://github.com/x0c/agentsync)** | 以一份本地源统一同步 `AGENTS.md`、`CLAUDE.md`、skills 和 MCP 配置到各编程助手。 |
| **[agent-doc-skills](https://github.com/x0c/agent-doc-skills)** | 可导航的项目知识库 skills（`doc-init`、`doc-update`、`doc-compact`），让编程助手不再每个会话都重新认识你的仓库。 |
| **[sesskit](https://github.com/x0c/sesskit)** | 从磁盘解析并导出 Claude Code、Codex、OpenCode、Cursor、Pi 和 Antigravity 的本地会话记录。 |

[MIT 许可证](LICENSE)
