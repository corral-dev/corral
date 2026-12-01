**Languages:** English | [简体中文](README.zh-CN.md)

<p align="center"><img src="corral-icon.png" alt="Corral" width="112" height="112"></p>
<h1 align="center">Corral</h1>
<p align="center"><strong>Run all your coding agents from one terminal — and pick them up from your Mac or iPhone.</strong></p>

<p align="center">Claude Code, Codex, OpenCode, Cursor, Pi, and Antigravity side by side. See who needs an answer, keep hosted agents running, search history locally, and continue from native Apple clients.</p>

<p align="center">
  <a href="https://github.com/corral-dev/corral-tui/releases/latest"><img src="https://img.shields.io/github/v/release/corral-dev/corral-tui?color=256B4C&label=CLI%20%2F%20TUI" alt="Corral TUI release"></a>
  <a href="https://github.com/corral-dev/corral-apple/releases/latest"><img src="https://img.shields.io/github/v/release/corral-dev/corral-apple?color=256B4C&label=Mac%20app" alt="Corral Mac release"></a>
  <a href="https://github.com/corral-dev/corral-relay/releases/latest"><img src="https://img.shields.io/github/v/release/corral-dev/corral-relay?color=256B4C&label=Relay" alt="Corral Relay release"></a>
</p>

<p align="center">
  <img src="https://raw.githubusercontent.com/corral-dev/corral-tui/main/docs/screenshots/demo.gif" alt="Corral TUI workspace switching sessions, searching history, and opening split panes" width="100%">
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/corral-dev/corral-tui/main/docs/screenshots/mac-split-dark.png">
    <img src="https://raw.githubusercontent.com/corral-dev/corral-tui/main/docs/screenshots/mac-split-light.png" alt="Corral for Mac displaying side-by-side Claude Code and Codex conversations" width="100%">
  </picture>
</p>

| Repository | What it does | Platform |
| --- | --- | --- |
| **[corral-tui](https://github.com/corral-dev/corral-tui)** | Run, monitor, search, and hand off all six coding agents in one terminal. | macOS / Linux |
| **[corral-apple](https://github.com/corral-dev/corral-apple)** | Native Mac and iPhone clients for live split chat, agent terminals, and push alerts. | Mac (`macOS 26+`): signed DMG &amp; Homebrew Cask · iPhone (`iOS 17+`): Xcode source build |
| **[corral-relay](https://github.com/corral-dev/corral-relay)** | Self-hosted, end-to-end encrypted WebSocket relay and APNs bridge across networks. | macOS / Linux / Windows · self-hosted |
| **[agentflex](https://github.com/corral-dev/agentflex)** | Animated shareable summary card of your local coding-agent week (`npx agentflex` / `corral flex`). | macOS / Linux / Windows |

## Start quickly

On **macOS or Linux** with Homebrew:

```bash
# Terminal workspace & host CLI
brew install x0c/tap/corral
corral

# Native Mac app (macOS 26+)
brew install --cask x0c/tap/corral-mac
```

Install and sign in to at least one supported coding assistant separately. Same-network access works directly; deploy [corral-relay](https://github.com/corral-dev/corral-relay#quick-start) when you need access away from home. [Additional installation options](https://github.com/corral-dev/corral-tui#install).

## Get help

[corral-tui](https://github.com/corral-dev/corral-tui/issues/new/choose) · [corral-apple](https://github.com/corral-dev/corral-apple/issues/new/choose) · [corral-relay](https://github.com/corral-dev/corral-relay/issues/new/choose)

Keep keys, pairing codes, and private conversations out of public reports. For vulnerabilities, use **Security → Report a vulnerability** in the affected repository.

CLI: MIT · Apple clients: GPL-3.0-only · Relay: AGPL-3.0-only. See each repository for its license and contribution terms.
