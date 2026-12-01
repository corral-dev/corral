**Languages:** English | [简体中文](README.zh-CN.md)

<p align="center">
  <img src="docs/screenshots/corral-icon.png" alt="Corral" width="112" height="112">
</p>
<h1 align="center">Corral</h1>
<p align="center"><strong>Run live coding-agent TUIs in one workspace — and pick them up anywhere.</strong></p>
<p align="center">
  Claude Code, Codex, OpenCode, Cursor, Pi, and Antigravity side by side.<br>
  Embed live agent terminals, jump straight to any prompt, hand off context across assistants, coordinate agents via A2A, monitor quotas, and continue from Mac or iPhone.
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
  <img src="docs/screenshots/demo.gif" alt="Corral running a live embedded Claude Code TUI, expanding Your prompts to jump, splitting live Claude Code and Codex TUIs side by side, and searching history" width="100%">
</p>

## Features

<table>
<tr>
<td width="46%" valign="middle">

### Embedded Live Agent TUIs

Run real **Claude Code, Codex, OpenCode, Cursor, Pi, and Antigravity** interactive terminal TUIs right inside Corral. Sessions stay hosted in isolated `tmux` keepalive panes so closing Corral or dropping SSH never interrupts running agents (`Enter` reattaches anytime; drag-select copies via OSC 52, paste images straight into prompts).

[Terminal guide →](docs/TERMINAL_UI_KNOWLEDGE_BASE.md)

</td>
<td width="54%">
  <img src="docs/screenshots/live-tui.png" alt="Corral embedding a live Claude Code interactive terminal session beside the unified six-assistant sidebar" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### Side-by-Side Live Multi-Agent Split View

Mark two to four sessions in the same repository (`Space`, then `Enter`) to supervise multiple live agent TUIs simultaneously in one terminal—pair Claude Code implementing with Codex reviewing, or mix live terminals with Markdown transcript previews (`Ctrl+\` returns focus to the sidebar).

</td>
<td width="54%">
  <img src="docs/screenshots/split-panes.png" alt="Corral running live Claude Code and OpenAI Codex TUIs side by side inside split panes with project sidebar" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### Your Prompts Outline, Jump & Quick Filters

Stay oriented in long sessions: expand the floating **Your prompts** card (`Ctrl+G`) to jump straight to any previous prompt in **both** rendered transcripts and live terminal scrollback (`Back to latest` returns to live output). Filter the sidebar by **Focus / Active / All**, assistant, or project—and clear folded filters in one click (`×`).

</td>
<td width="54%">
  <img src="docs/screenshots/prompts-jump.png" alt="Expanded Your prompts jump outline over the session view together with collapsed Agent quick-filter chip and click-to-clear cross button" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### Cross-Agent Context Handoff

Want Codex to audit what Claude built, or hit a model limit mid-task? Press `Ctrl+T` and pick **New session from this history** to transfer conversation context and the exact working directory cleanly across all six assistants—or export, fork, restart in place, and copy canonical IDs.

[CLI & handoff guide →](docs/SKILL.md)

</td>
<td width="54%">
  <img src="docs/screenshots/handoff.png" alt="Corral Ctrl+T action and cross-agent handoff dialog listing Claude, Codex, OpenCode, Cursor, Pi, and Antigravity" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### Agent-to-Agent (A2A) Peer Coordination

Coordinate parallel agents safely from one workspace: discover sibling sessions (`corral peers`), send non-polling questions (`corral send <id> "..." --ask`, auto-tagged `[from <agent> · peer, not user]`), enforce 4-hop chain & concurrency limits, freeze peer sends anytime (`corral a2a pause`), and audit pair telemetry (`corral a2a ledger`).

</td>
<td width="54%">
  <img src="docs/screenshots/a2a.png" alt="Corral A2A peer coordination running corral peers, corral send --ask, corral a2a status, and corral a2a ledger" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### Instant Full-Text Search

Press `Ctrl+F` to search across user prompts and assistant outputs from every coding CLI and repository in milliseconds—with highlighted excerpts and direct jump into the matching conversation without disturbing open panes.

</td>
<td width="54%">
  <img src="docs/screenshots/search.png" alt="Full-text search modal showing matched conversation excerpts across Claude Code, Antigravity, Cursor, and Codex" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### Quick Start, Direct CLI & Shell Shims

Launch a fresh session (`Ctrl+N`) from your five most recent assistant × project combinations, pick any directory via `More…`, launch straight from the shell (`corral claude`, `corral codex`, `corral antigravity`), or use zero-lock shell `shim`s so standalone runs remain visible and manageable.

</td>
<td width="54%">
  <img src="docs/screenshots/new-session.png" alt="New session picker with Quick Start presets, project filter, More directory chooser, and all six coding assistants" width="100%">
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### Background Workflows & Quota Fallback

Orchestrate multi-stage Python playbooks (`corral workflow`) with capability routing, automatic rate-limit fallback (`claude` → `codex`), and resumable checkpoints in the background—without polluting your interactive session list—and inspect live task DAGs on macOS.

</td>
<td width="54%">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/mac-workflows-dark.png">
    <img src="docs/screenshots/mac-workflows-light.png" alt="Live 24-module workflow DAG graph showing capability routing, automatic fallback routing from quota limits, step JSON details, and resume button" width="100%">
  </picture>
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### Real-Time Multi-Assistant Quotas

Inspect read-only 5-hour and 7-day remaining quotas and countdowns across Claude Code, Codex, Antigravity, OpenCode, and Pi via `corral quotas` and the official [subswap](https://github.com/x0c/subswap) plugin—in the CLI as well as Mac and iPhone dashboards.

</td>
<td width="54%">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/mac-quotas-dark.png">
    <img src="docs/screenshots/mac-quotas-light.png" alt="Real-time account quota dashboard showing 5-hour and 7-day ring gauges across Claude, Codex, and Antigravity accounts" width="100%">
  </picture>
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### Chat UI <-> Metal Terminal on Mac

Pair with `corral remote pair` and open the native Mac companion (`corral-apple`) to toggle any pane cleanly between rendered Markdown code cards (with drag-selection, Copy, and `:line` Finder links) and a Metal-backed live agent terminal.

[corral-apple →](https://github.com/corral-dev/corral-apple) · [Remote guide →](docs/REMOTE_KNOWLEDGE_BASE.md)

</td>
<td width="54%">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/mac-terminal-dark.png">
    <img src="docs/screenshots/mac-terminal-light.png" alt="Corral for Mac displaying rendered Markdown chat on the left beside a live Metal-rendered Codex agent terminal on the right" width="100%">
  </picture>
</td>
</tr>
<tr>
<td width="46%" valign="middle">

### Pick Up from Your iPhone

Leave your desk without stopping your agents. Connect over local Wi-Fi or your self-hosted E2EE [corral-relay](https://github.com/corral-dev/corral-relay) to triage waiting (`?`) and unread (`●`) sessions, read syntax-highlighted code cards, queue follow-ups, answer questions, and get APNs alerts.

</td>
<td width="54%" align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/iphone-sessions-dark.png">
    <img src="docs/screenshots/iphone-sessions-light.png" alt="Corral for iPhone session list with unread and waiting status indicators across assistants" width="48%">
  </picture>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/iphone-chat-dark.png">
    <img src="docs/screenshots/iphone-chat-light.png" alt="Corral for iPhone conversation view with code cards and tool activity" width="48%">
  </picture>
</td>
</tr>
</table>

**Also in the box:**

- **Weekly activity card (`corral flex`):** Generate an animated local summary or 1200×630 PNG across all six assistants—powered by [agentflex](https://github.com/corral-dev/agentflex).
- **Scriptable automation contract:** `corral list --compact`, `corral search "term" --deep`, and `corral show <id>` emit clean JSON/TSV/JSONL for scripts and coding agents.
- **Official plugin runtime (`corral plugin`):** Bundles `workflow`, `a2a`, and `subswap` cleanly with zero lock-in and automatic dependency checks.
- **Concise generated titles:** Optional local-gateway or installed-CLI title summaries keep long histories recognizable at a glance.

---

## Supported Coding Agents

Bring your own local CLI installations and subscriptions—no proxy billing, no cloud sandbox lock-in:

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
| **[corral-tui](https://github.com/corral-dev/corral-tui)** | Terminal cockpit, live TUI host, A2A, workflows & CLI | macOS / Linux · MIT |
| **[corral-apple](https://github.com/corral-dev/corral-apple)** | Native Mac (`macOS 26+`) & iPhone (`iOS 17+`) companions | Mac: [signed DMG](https://github.com/corral-dev/corral-apple/releases/latest) / Homebrew Cask · iPhone: Xcode source build · GPL-3.0 |
| **[corral-relay](https://github.com/corral-dev/corral-relay)** | Self-hosted, E2EE WebSocket relay + optional APNs bridge | macOS / Linux / Windows · AGPL-3.0-only |

---

## Install

On **macOS or Linux with Homebrew**:

```bash
brew install x0c/tap/corral
corral
```

Use the full tap name: bare `brew install corral` installs an unrelated tool. Homebrew handles Python and `tmux` automatically.

Upgrade with `brew update && brew upgrade x0c/tap/corral`, or run `corral update` for interactive self-updates (keeps `/Applications/Corral.app` aligned unless `--no-mac` is passed).

<details>
<summary>Without Homebrew (macOS / Linux direct installer)</summary>

Requires **Python 3.10+** and **tmux 3.2+** (on macOS, the installer bundles an isolated Python and `tmux` automatically if missing):

```bash
curl -fsSL https://raw.githubusercontent.com/corral-dev/corral-tui/main/install.sh | bash
corral
```

Follow the printed `PATH` guidance if needed. Source-wheel fallback requires Rust.

</details>

Install and sign in to at least one supported coding assistant separately. Corral launches CLIs with automatic-approval flags where available so tasks run smoothly without blocking. **Windows and WSL are not supported.**

### Pair Mac & iPhone

```bash
brew install --cask x0c/tap/corral-mac   # installs Mac app + synced corral CLI
corral remote pair                        # run on your agent host machine
```

Scan or paste the code over your LAN (`--readonly` for view-only access). Outside LAN, deploy your own [corral-relay](https://github.com/corral-dev/corral-relay#quick-start); Corral bundles no shared hosted relay.

---

## Shortcuts & CLI Reference

| Key | Action |
| --- | --- |
| `/` | Filter project names and session titles |
| `Ctrl+F` | Full-text search across conversation history |
| `Enter` | Attach to live Agent TUI or resume ended session |
| `Ctrl+G` | Expand / collapse floating **Your prompts** outline |
| `Ctrl+N` | Start new session (`Quick Start` combos & directory picker) |
| `Ctrl+P` | Pin or unpin session |
| `Space`, then `Enter` | Open 2–4 same-project sessions in split view |
| `Ctrl+T` | Session actions: export, fork, restart, or cross-agent handoff |
| `Ctrl+\` | Return focus to the sidebar |
| `Esc` | Dismiss modal or quit (hosted `tmux` agents keep running) |

```bash
corral claude                      # direct launch (codex / opencode / cursor / pi / antigravity)
corral peers --project . --active  # list active sibling sessions on the same repo
corral send <id> "question" --ask  # A2A message with auto report-back
corral a2a status && corral a2a ledger --hours 24
corral quotas                      # read-only Subswap quota check
corral flex                        # animated 7-day activity card (`s` saves PNG)
```

See [docs/SKILL.md](docs/SKILL.md) for JSON/TSV/JSONL schemas and workflow/A2A contracts.

---

## Privacy & Help

- Session browsing, full-text search, and `corral flex` read local history strictly on-device.
- Optional title generation calls your configured gateway or installed assistant login; update checks query GitHub.
- Paired Apple devices use end-to-end encryption. See [PRIVACY.md](PRIVACY.md).
- **Links:** [Command reference](docs/SKILL.md) · [Terminal guide](docs/TERMINAL_UI_KNOWLEDGE_BASE.md) · [Remote guide](docs/REMOTE_KNOWLEDGE_BASE.md) · [Contributing](CONTRIBUTING.md) · [Issues](https://github.com/corral-dev/corral-tui/issues/new/choose)

## Related Tools

| Repository | Description |
| :--- | :--- |
| **[corral-apple](https://github.com/corral-dev/corral-apple)** | Native Mac (`macOS 26+`) and iPhone (`iOS 17+`) clients for live terminal/chat splits, workflow DAGs, quotas, and remote triage. |
| **[corral-relay](https://github.com/corral-dev/corral-relay)** | Self-hosted, end-to-end encrypted WebSocket relay and optional APNs bridge for Corral. |
| **[subswap](https://github.com/x0c/subswap)** | Check remaining quota and switch Claude Code, Codex, Cursor, Kimi Code, OpenCode, Command Code, and Antigravity accounts without logging out. |
| **[agentsync](https://github.com/x0c/agentsync)** | Sync `AGENTS.md`, `CLAUDE.md`, skills, and MCP configs across coding agents from one local source of truth. |
| **[agent-doc-skills](https://github.com/x0c/agent-doc-skills)** | Navigable project knowledge base skills (`doc-init`, `doc-update`, `doc-compact`) so coding agents do not rediscover your repo every session. |
| **[sesskit](https://github.com/x0c/sesskit)** | Parse and export local session transcripts from Claude Code, Codex, OpenCode, Cursor, Pi, and Antigravity. |

[MIT License](LICENSE)
