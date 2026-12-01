**语言：** [English](README.md) | 简体中文

<p align="center"><img src="corral-icon.png" alt="Corral" width="112" height="112"></p>
<h1 align="center">Corral</h1>
<p align="center"><strong>在一个终端里运行所有编程助手，离开电脑也能用 Mac 或 iPhone 接着做。</strong></p>

<p align="center">Claude Code、Codex、OpenCode、Cursor、Pi 和 Antigravity 并排工作。一眼看出哪个助手在等你回答，让托管会话后台持续运行，在本地搜索历史，并通过原生 Apple 客户端随时继续。</p>

<p align="center">
  <a href="https://github.com/corral-dev/corral-tui/releases/latest"><img src="https://img.shields.io/github/v/release/corral-dev/corral-tui?color=256B4C&label=CLI%20%2F%20TUI" alt="Corral TUI 最新版本"></a>
  <a href="https://github.com/corral-dev/corral-apple/releases/latest"><img src="https://img.shields.io/github/v/release/corral-dev/corral-apple?color=256B4C&label=Mac%20app" alt="Corral Mac 最新版本"></a>
  <a href="https://github.com/corral-dev/corral-relay/releases/latest"><img src="https://img.shields.io/github/v/release/corral-dev/corral-relay?color=256B4C&label=Relay" alt="Corral Relay 最新版本"></a>
</p>

<p align="center">
  <img src="https://raw.githubusercontent.com/corral-dev/corral-tui/main/docs/screenshots/demo.gif" alt="Corral 终端界面切换会话、全文检索和分屏展示" width="100%">
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/corral-dev/corral-tui/main/docs/screenshots/mac-split-dark.png">
    <img src="https://raw.githubusercontent.com/corral-dev/corral-tui/main/docs/screenshots/mac-split-light.png" alt="Corral Mac 客户端并排展示 Claude Code 与 Codex 会话" width="100%">
  </picture>
</p>

| 仓库 | 用途 | 平台 |
| --- | --- | --- |
| **[corral-tui](https://github.com/corral-dev/corral-tui)** | 在一个终端中运行、监控、检索并接力六种编程助手。 | macOS / Linux |
| **[corral-apple](https://github.com/corral-dev/corral-apple)** | 原生 Mac 与 iPhone 客户端，支持实时分屏对话、助手终端与推送提醒。 | Mac（`macOS 26+`）：签名 DMG 与 Homebrew Cask · iPhone（`iOS 17+`）：Xcode 源码构建 |
| **[corral-relay](https://github.com/corral-dev/corral-relay)** | 自建端到端加密 WebSocket 中继与 APNs 推送桥接服务。 | macOS / Linux / Windows · 自行部署 |
| **[agentflex](https://github.com/corral-dev/agentflex)** | 生成每周本地编程助手动态汇总分享卡（`npx agentflex` / `corral flex`）。 | macOS / Linux / Windows |

## 快速开始

在 **macOS 或 Linux** 上使用 Homebrew 安装：

```bash
# 终端工作区与主机 CLI
brew install x0c/tap/corral
corral

# 原生 Mac 应用（macOS 26+）
brew install --cask x0c/tap/corral-mac
```

请另外安装并登录至少一个支持的编程助手。同一局域网内支持直连；跨网络访问请自行部署 [corral-relay](https://github.com/corral-dev/corral-relay#quick-start)。[查看其他安装方式](https://github.com/corral-dev/corral-tui#install)。

## 获取帮助

[corral-tui](https://github.com/corral-dev/corral-tui/issues/new/choose) · [corral-apple](https://github.com/corral-dev/corral-apple/issues/new/choose) · [corral-relay](https://github.com/corral-dev/corral-relay/issues/new/choose)

请勿在公开报告中提交密钥、配对码或私人对话。漏洞请在对应仓库使用 **Security → Report a vulnerability** 私密报告。

CLI：MIT · Apple 客户端：GPL-3.0-only · 中继：AGPL-3.0-only。许可与贡献条款见各仓库。
