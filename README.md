**Languages:** English | [简体中文](README.zh-CN.md)

<p align="center">
  <img src="docs/screenshots/corral-icon.png" alt="Corral" width="112" height="112">
</p>
<h1 align="center">Corral</h1>
<p align="center"><strong>Run all your coding agents from one terminal — and pick them up from your Mac or iPhone.</strong></p>
<p align="center">
  Claude Code, Codex, OpenCode, Cursor, Pi, and Antigravity side by side.<br>
  Bring your own local subscriptions. See who needs an answer, search across every session, hand off work between assistants, and keep hosted agents running after you close the terminal.
</p>

<p align="center">
  <a href="https://github.com/corral-dev/corral-tui/releases/latest"><img src="https://img.shields.io/github/v/release/corral-dev/corral-tui?color=256B4C&label=release" alt="Latest release"></a>
  <a href="https://github.com/corral-dev/corral-tui/actions/workflows/test.yml"><img src="https://img.shields.io/github/actions/workflow/status/corral-dev/corral-tui/test.yml?label=tests" alt="Tests"></a>
  <a href="https://github.com/x0c/homebrew-tap"><img src="https://img.shields.io/badge/homebrew-x0c%2Ftap%2Fcorral-256B4C" alt="Homebrew"></a>
  <img src="https://img.shields.io/badge/platform-macOS%20%7C%20Linux-256B4C" alt="Platforms: macOS and Linux">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue" alt="MIT license"></a>
</p>

<h4 align="center"><a href="#install">Install CLI</a> &nbsp;·&nbsp; <a href="https://github.com/corral-dev/corral-apple/releases/latest">Download Mac App</a> &nbsp;·&nbsp; <a href="https://github.com/corral-dev/corral-apple#iphone">iPhone Source Guide</a></h4>

<p align="center">
  <img src="docs/screenshots/demo.gif" alt="Switching between coding-agent sessions, searching conversation history, and opening two sessions side by side in Corral" width="100%">
</p>

## Features

<table>
<tr>
<td width="46%" valign="middle">

### Unified 6-Agent Cockpit

Track Claude Code, Codex, OpenCode, Cursor, Pi, and Antigravity in one live sidebar with unread, working, and waiting-for-answer status indicators. Cycle **Focus**, **Active**, or **All**, filter by assistant and project, and clear folded filters with a single click (`×`).

[Terminal guide →](docs/TERMINAL_UI_KNOWLEDGE_BASE.md)

</td>
<td width="54%">
  <img src="docs/screenshots/list.png" alt="Corral terminal UI with Claude Code, Antigravity, Cursor, and Codex sessions in the sidebar next to a live Markdown preview" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### Cross-Agent Context Handoff

Want Codex to review what Claude built, or hit a limit mid-task? Press `Ctrl+T` and pick **New session from this history** to transfer context and the exact working directory cleanly across all six assistants—or export, fork, and restart in place.

[Handoff & CLI guide →](docs/SKILL.md)

</td>
<td width="54%">
  <img src="docs/screenshots/handoff.png" alt="Corral session action and cross-agent handoff modal transferring a Claude Code session to Codex, OpenCode, Cursor, Pi, or Antigravity" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### Parallel Split Panes & Live Terminals

Mark two to four sessions in the same project (`Space`, then `Enter`) to supervise multiple assistants side by side. Mix embedded live terminals with transcript previews, jump focus back with `Ctrl+\`, and leave hosted agents running cleanly in `tmux`.

</td>
<td width="54%">
  <img src="docs/screenshots/split-panes.png" alt="Corral split view running a Claude Code session and a Cursor session side by side with the multi-assistant top bar" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### Instant Full-Text Search

Press `Ctrl+F` to search across user prompts and assistant replies from every installed agent in milliseconds—with highlighted match excerpts and direct jump into the conversation while leaving open panes untouched.

</td>
<td width="54%">
  <img src="docs/screenshots/search.png" alt="Full-text search modal matching regression test hits across Claude Code, Antigravity, Cursor, and Codex sessions" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### Quick Start & Direct CLI Launch

Start a fresh session (`Ctrl+N`) from your five most recent assistant × project combos, filter project folders, browse any directory via `More…`, or launch directly from the shell with `corral claude`, `corral codex`, or `corral antigravity`.

</td>
<td width="54%">
  <img src="docs/screenshots/new-session.png" alt="New session picker showing Quick Start combinations, project filtering, and all six coding assistants" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### Background Workflows & Quota Fallback

Orchestrate multi-step playbooks (`corral workflow`) with capability routing, automatic quota fallback (`claude` → `codex`), and resumable checkpoints in the background—keeping automated tasks out of your interactive session list while viewing live task graphs on macOS.

</td>
<td width="54%">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/mac-workflows-dark.png">
    <img src="docs/screenshots/mac-workflows-light.png" alt="Live 24-module parallel workflow graph on macOS showing capability routing, automatic fallback from Claude quota limits to Codex, step inspection, and resume actions" width="100%">
  </picture>
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### Native Mac Split View & Code Cards

Install the native macOS companion (`corral-apple`) and run `corral remote pair` to open up to four panes side by side—reading syntax-highlighted rounded code cards, opening `:line` paths in Finder, or toggling any pane straight into its live Metal terminal.

[corral-apple →](https://github.com/corral-dev/corral-apple) · [Remote guide →](docs/REMOTE_KNOWLEDGE_BASE.md)

</td>
<td width="54%">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/mac-split-dark.png">
    <img src="docs/screenshots/mac-split-light.png" alt="Corral for Mac showing side-by-side Claude Code and Codex sessions with syntax-highlighted code cards and session sidebar" width="100%">
  </picture>
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### Pick Up from Your iPhone

Step away from your desk without pausing your agents. Triage unread and waiting sessions over local Wi-Fi or your self-hosted E2EE [corral-relay](https://github.com/corral-dev/corral-relay), queue follow-ups, answer prompts, and receive APNs push notifications.

</td>
<td width="54%" align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/iphone-sessions-dark.png">
    <img src="docs/screenshots/iphone-sessions-light.png" alt="Corral for iPhone session list showing unread and waiting badges across assistants" width="48%">
  </picture>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/iphone-chat-dark.png">
    <img src="docs/screenshots/iphone-chat-light.png" alt="Corral for iPhone conversation view with code cards and tool activity" width="48%">
  </picture>
</td>
</tr>
</table>

**Also in the box:**

- **Keepalive across disconnects:** Hosted agents run inside `tmux`, so closing Corral or dropping SSH never interrupts active work.
- **Zero-lock shell interception (`shim`):** Launch `claude`, `codex`, `opencode`, `cursor`, `pi`, or `antigravity` from any shell and still inspect or attach to them cleanly inside Corral.
- **Weekly activity card (`corral flex`):** Generate an animated local summary or 1200×630 PNG across all your assistants—powered by [agentflex](https://github.com/corral-dev/agentflex).
- **Scriptable & automation-ready:** Run `corral list --compact`, `corral search "term" --deep`, and `corral show <id>` with structured JSON/TSV/JSONL output for scripts and orchestrators.
- **Extensible plugins & quotas:** Manage host plugins (`corral plugin`) and view read-only quota limits when [subswap](https://github.com/x0c/subswap) is available.

---

## Supported Coding Agents

Works directly with your existing local CLI installations and subscriptions—no proxy billing or vendor lock-in:

<p align="center">
  <kbd>Claude Code</kbd> &nbsp;
  <kbd>Codex</kbd> &nbsp;
  <kbd>OpenCode</kbd> &nbsp;
  <kbd>Cursor</kbd> &nbsp;
  <kbd>Pi</kbd> &nbsp;
  <kbd>Antigravity</kbd>
</p>

---

## Corral Suite

| Component | Role | Platform & Availability |
| --- | --- | --- |
| **[corral-tui](https://github.com/corral-dev/corral-tui)** | Terminal workspace, session manager, workflows, and remote host CLI | macOS / Linux · MIT |
| **[corral-apple](https://github.com/corral-dev/corral-apple)** | Native Mac (`macOS 26+`) and iPhone (`iOS 17+`) companion apps | Mac: [signed DMG](https://github.com/corral-dev/corral-apple/releases/latest) / Homebrew Cask · iPhone: Xcode source build · GPL-3.0 |
| **[corral-relay](https://github.com/corral-dev/corral-relay)** | Self-hosted, end-to-end encrypted WebSocket relay + optional APNs | macOS / Linux / Windows · AGPL-3.0-only |

---

## Install

On **macOS or Linux with Homebrew**:

```bash
brew install x0c/tap/corral
corral
```

Use the full tap name: bare `brew install corral` installs an unrelated project. Homebrew handles Python and `tmux` automatically.

Upgrade with `brew update && brew upgrade x0c/tap/corral`, or run `corral update` for interactive upgrades (also keeps `/Applications/Corral.app` synchronized unless `--no-mac` is passed).

<details>
<summary>Without Homebrew (macOS / Linux direct installer)</summary>

Install **Python 3.10+** and **tmux 3.2+** (on macOS, the installer sets up an isolated Python and `tmux` bundle if missing), then run:

```bash
curl -fsSL https://raw.githubusercontent.com/corral-dev/corral-tui/main/install.sh | bash
corral
```

Follow the printed `PATH` instructions if your shell cannot find `corral`. Building wheels from source requires Rust.

</details>

Install and sign in to at least one supported coding assistant separately. Corral launches supported CLIs with automatic-approval modes enabled where available so agents run without blocking on local prompts. **Windows and WSL are not supported.**

### Pair Mac & iPhone

```bash
brew install --cask x0c/tap/corral-mac   # installs Mac app + synced corral CLI
corral remote pair                        # run on your agent host machine
```

Scan or paste the code over your local network (use `corral remote pair --readonly` for view-only access). Away from LAN, run your own [corral-relay](https://github.com/corral-dev/corral-relay#quick-start); Corral does not include a shared hosted relay.

---

## Shortcuts & CLI Usage

| Key | Action |
| --- | --- |
| `/` | Filter projects and session titles |
| `Ctrl+F` | Full-text search across conversation history |
| `Enter` | Resume ended session or attach to live pane |
| `Ctrl+N` | Start a new session (`NewSessionModal`) |
| `Ctrl+P` | Pin or unpin session |
| `Space`, then `Enter` | Open 2–4 same-project sessions in split view |
| `Ctrl+T` | Session actions: export, fork, restart, or cross-agent handoff |
| `Ctrl+\` | Return focus to the sidebar |
| `Esc` | Dismiss modal or quit (`tmux` sessions keep running) |

```bash
corral claude                     # launch new session (also codex, opencode, cursor, pi, antigravity)
corral list --top 10 --compact    # scriptable session list
corral search "login" --deep      # full-text search from the shell
corral show <id> --messages 10    # inspect conversation messages
corral flex                       # animated 7-day activity card (press `s` to export PNG)
```

See the [command reference](docs/SKILL.md) for JSON/TSV/JSONL options and automation contracts.

---

## Privacy & Help

- Session browsing, full-text search, and `corral flex` run strictly locally on your machine.
- Optional title generation uses your configured model gateway or an installed assistant's local session. Update checks contact GitHub.
- Paired Apple devices communicate over end-to-end encryption. See [PRIVACY.md](PRIVACY.md) for full details.
- **Docs & Issues:** [Command reference](docs/SKILL.md) · [Terminal guide](docs/TERMINAL_UI_KNOWLEDGE_BASE.md) · [Remote guide](docs/REMOTE_KNOWLEDGE_BASE.md) · [Contributing](CONTRIBUTING.md) · [Report an issue](https://github.com/corral-dev/corral-tui/issues/new/choose)

## Related Tools

| Repository | Description |
| :--- | :--- |
| **[corral-apple](https://github.com/corral-dev/corral-apple)** | Native Mac (`macOS 26+`) and iPhone (`iOS 17+`) clients for Corral sessions, workflows, split chat, and live terminals. |
| **[corral-relay](https://github.com/corral-dev/corral-relay)** | Self-hosted, end-to-end encrypted WebSocket relay and optional APNs bridge for Corral. |
| **[subswap](https://github.com/x0c/subswap)** | Check remaining quota and switch Claude Code, Codex, Cursor, Kimi Code, OpenCode, Command Code, and Antigravity accounts without logging out. |
| **[agentsync](https://github.com/x0c/agentsync)** | Sync `AGENTS.md`, `CLAUDE.md`, skills, and MCP configs across coding agents from one local source of truth. |
| **[agent-doc-skills](https://github.com/x0c/agent-doc-skills)** | Navigable project knowledge base skills (`doc-init`, `doc-update`, `doc-compact`) so coding agents do not rediscover your repo every session. |
| **[sesskit](https://github.com/x0c/sesskit)** | Parse and export local session transcripts from Claude Code, Codex, OpenCode, Cursor, Pi, and Antigravity. |

[MIT License](LICENSE)
