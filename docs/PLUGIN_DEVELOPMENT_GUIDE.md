# Corral Plugin Development Guide

Build optional CLI commands, Agent skills, and remote UI extensions for Corral in any language—without importing Corral internals or surviving Homebrew/uv upgrades by luck.

For internal architecture rationale and Core extension contracts, see [PLUGIN_ARCHITECTURE_DESIGN.md](design/PLUGIN_ARCHITECTURE_DESIGN.md).

---

## 1. Two Ways to Extend Corral

### Mode A — Zero-Config `PATH` Executable (30 seconds)

Place any executable named `corral-<cmd>` on `PATH` (for example `/usr/local/bin/corral-hello` or `~/.local/bin/corral-hello`):

```bash
#!/usr/bin/env bash
echo "hello from corral-hello: $*"
```

```bash
chmod +x ~/.local/bin/corral-hello
corral hello world
```

- Works in any language (Bash, Python, Go, Rust, Node.js).
- Reserved Core built-ins (`list`, `search`, `show`, `remote`, `tcc`, `plugin`, etc.) cannot be shadowed.
- Shows up automatically under `path_plugins` in `corral plugin list --json` and client Plugins settings.

### Mode B — Managed Plugin (`plugin.json` + Lifecycle + Agent Skills)

Use a managed plugin when you want:
- `corral plugin install / upgrade / enable / disable / remove / doctor` lifecycle management;
- `corral describe <cmd>` integration so coding agents can inspect flags and examples;
- Automatic Agent skill injection (`skills/<skill-name>/SKILL.md` synced via `agentsync` / `skills` CLI on enable, removed on disable);
- Isolated Python virtualenv (`runtime: "python-venv"`) or self-contained binary (`runtime: "executable"`);
- Optional live remote RPC (`--rpc-stdio`) for Mac/iOS client UIs.

---

## 2. 5-Minute Quickstart (`corral plugin init`)

Scaffold a complete working plugin with one command:

```bash
# Executable plugin (Python/shell/binary) with an Agent skill
corral plugin init mytool --with-skill --json

# Or an isolated Python package plugin with pyproject.toml
corral plugin init mytool --runtime python-venv --with-skill --json
```

Install it in editable mode and test immediately:

```bash
corral plugin install --editable ./corral-plugin-mytool --json
corral mytool --help
corral mytool hello
corral describe mytool
corral plugin doctor --json
```

When finished testing:

```bash
corral plugin disable mytool --json   # Unsyncs skills & blocks dispatch
corral plugin enable mytool --json    # Re-syncs skills & restores dispatch
corral plugin remove mytool --json    # Removes plugin (preserves state unless --purge-state)
```

---

## 3. Directory Layout & `plugin.json` Schema

```text
corral-plugin-mytool/
├── plugin.json                 # Required manifest (schema_version: 1)
├── bin/
│   └── corral-mytool           # Executable entrypoint (chmod 0755)
├── describe.json               # Optional: command specs for `corral describe`
├── skills/                     # Optional: auto-synced to coding agents
│   └── corral-mytool/
│       └── SKILL.md
└── pyproject.toml              # Required only when runtime == "python-venv"
```

### `plugin.json` Fields

| Field | Required | Description |
|---|---|---|
| `schema_version` | Yes | Must be `1`. |
| `name` | Yes | Lowercase alphanumeric + `-` (`^[a-z0-9][a-z0-9-]{0,31}$`). |
| `version` | Yes | Semantic version string (e.g. `"0.1.0"`). |
| `description` | No | Concise one-line summary shown in CLI/TUI/Mac/iOS. |
| `core_api` | No | SemVer range for Corral Core compatibility (e.g. `">=1.0,<2.0"`). |
| `runtime` | No | `"executable"` (default) or `"python-venv"`. |
| `commands` | Yes | Non-empty list of top-level subcommands claimed (e.g. `["mytool", "mt"]`). Cannot collide with `RESERVED_COMMANDS` or other enabled plugins. |
| `entrypoint` | Yes | Relative path inside the plugin directory (must stay within the plugin root; `chmod 0755` for `executable`, or console script name/path for `python-venv`). |
| `describe_file` | No | Relative path to `describe.json`. |
| `skills_dir` | No | Relative path to a directory containing `<skill-name>/SKILL.md` folders. |
| `external_dependencies` | No | List of reviewed external dependencies, e.g. `[{"name":"subswap","minimum_version":"1.16.5"}]`. Corral accepts registered names only; arbitrary download URLs are not supported. |
| `rpc_args` | No | Optional argv appended when Corral spawns the plugin as an on-demand JSON-RPC stdio bridge (e.g. `["--rpc-stdio"]`). |
| `remote_namespaces` | No | Optional remote RPC prefixes (e.g. `["mytool."]`). |
| `session_hide_prefixes` | No | Optional prompt prefixes hidden from user session lists (e.g. `["[corral-mytool:"]`). |

---

## 4. Runtime Environment & Core Contracts

When Corral dispatches `corral <cmd> ...`, it executes your entrypoint via `os.execv` (preserving TTY, signals, stdin/stdout, and exit codes) and injects:

| Variable | Meaning |
|---|---|
| `CORRAL_BIN` | Absolute path to the active `corral` executable. |
| `CORRAL_PLUGIN_NAME` | Installed plugin `name`. |
| `CORRAL_PLUGIN_DIR` | Installed plugin root directory under `$XDG_CONFIG_HOME/corral/plugins/<name>`. |
| `CORRAL_DEPENDENCY_<NAME>` | Verified absolute executable path for a declared dependency, with the name uppercased and hyphens replaced by underscores. Use this path instead of resolving it again on `PATH`. |
| `CORRAL_DEPENDENCY_<NAME>_ERROR` | Error after automatic dependency recovery fails; surface it as a structured failure. |
| `CORRAL_STATE_DIR` | Corral state root (`~/.config/corral/state` by default). |
| `CORRAL_ACTIVE_RUNTIMES` | Comma-separated active runtime allowlist (`claude,codex,opencode,cursor,pi,antigravity`). |

On install, upgrade, and normal invocation, Corral verifies declared dependencies and automatically installs or updates incompatible ones from a registered official source. Help remains available offline. `corral plugin list` and `doctor` check locally without changing dependencies; `doctor --fix` requests repair subject to the same failure backoff. Recovery preserves accounts and plugin state, and reports persistent failures rather than claiming the plugin is ready. See [the recovery contract](design/PLUGIN_ARCHITECTURE_DESIGN.md#61-external-dependency-recovery-owner-correction-2026-11-30).

### Interacting with Core Without Importing `corral`

Plugins must **never** `import corral` directly (Core upgrades via Homebrew/uv replace Core's private Python environment). Instead, call the stable `corral internal` CLI helpers using `$CORRAL_BIN`:

```bash
# Protect a hosted tmux session from Corral idle reclamation
"$CORRAL_BIN" internal lease acquire --owner mytool --lease-id run-1 --keepalive <tmux-name> --ttl 300
"$CORRAL_BIN" internal lease release --owner mytool --lease-id run-1

# Hide internal/ephemeral plugin worker sessions from TUI/Mac/iOS session lists
"$CORRAL_BIN" internal hidden add --owner mytool --session-key codex:abc123 --group-id run-1
"$CORRAL_BIN" internal hidden remove --owner mytool --group-id run-1
```

---

## 5. Agent Skill Awareness (`skills/`)

To make coding agents (Claude Code, Codex, OpenCode, Cursor, Pi, Antigravity) automatically discover your plugin when enabled—and forget it when disabled—include `skills_dir: "skills"` in `plugin.json` and place one or more `SKILL.md` files under `skills/<skill-name>/SKILL.md`:

```markdown
---
name: corral-mytool
description: Short trigger description telling agents when to call corral mytool.
---

# corral mytool

```bash
corral mytool status --json
```
```

On `install` / `enable` / `upgrade` / `disable` / `remove`, Corral delegates skill synchronization to `agentsync` (if installed) or the `skills` CLI (`npx skills`).

---

## 6. Distribution & Installation

Users can install third-party plugins locally via CLI:

```bash
corral plugin install /path/to/corral-plugin-mytool
corral plugin install --editable /path/to/corral-plugin-mytool
corral plugin install https://github.com/<owner>/<repo>/archive/refs/tags/v0.1.0.tar.gz
```

Once installed on the host, the plugin appears automatically in TUI (`F8`), Mac Settings → **Plugins**, and iPhone/iPad Host Settings → **Plugins** for toggling, health inspection, and removal.
(Remote one-click installation from clients is restricted to verified official plugins unless `CORRAL_REMOTE_ALLOW_UNVERIFIED_PLUGINS=1` is explicitly set on the host.)
