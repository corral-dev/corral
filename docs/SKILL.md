---
name: corral
description: Query local Claude Code, Codex CLI, OpenCode, Cursor Agent CLI, Pi, and Antigravity session history through the `corral` CLI — list recent sessions, search by topic, read a session's conversation, export a shareable transcript with tool calls and thinking, or build a handoff context package to continue interrupted work. Read-only, no side effects.
---

# corral：本地编程会话数据接口

`corral` 扫描本机 `~/.claude/projects/`、`~/.codex/sessions/`、`~/.pi/agent/sessions/`、`~/.cursor/chats/`、`~/.gemini/antigravity-cli/` 和 OpenCode 的
SQLite 数据库（`~/.local/share/opencode/opencode.db`，只读打开）下的会话历史，为大模型 Agent
提供结构化查询命令。**本文中的查询命令只读、无副作用**：不会拉起新会话、不会自动接续任务、不会修改
任何历史文件。拿到数据之后要做什么（继续任务、汇总给用户、转发给另一个 Agent）由调用方决定。

所有命令输出统一 JSON envelope，写到 stdout：

```json
{"ok": true, "data": {...}, "error": null, "meta": {"version": 1}}
```

失败时 `ok` 为 `false`，`data` 为 `null`，`error` 包含：

- `code`：程序可判断的错误分类（`usage_error` / `not_found` / `ambiguous` / `history_unavailable` / `not_resumable` / `internal_error`）
- `message`：人类可读的错误说明
- `hint`：建议的排查方向
- `next_commands`：可以直接执行的后续命令列表（绝对入口身份，照抄即可；不要改写成裸 `corral`，以免命中 PATH 上另一份旧副本）

退出码：`0` 成功、`1` 一般失败（含未预料的 `internal_error`）、`2` 用法错误（参数不对，含未知 `--fields`）、`3` 会话不存在、`5` 会话标识有歧义。
不要只看 stdout 是否有内容来判断成功，检查退出码或 `ok` 字段。

## 直接调用与缺失安装（无需每次先探针）

查询命令直接执行 `corral ...` 即可，**不要在普通查询前每次都跑 `command -v corral`、`--version`、`describe` 或 `diagnose`**，也不要在每条 shell 命令里重复 `CORRAL_BIN="$(command -v corral)"`。

仅当 `corral` 不在 PATH、报错缺少预期参数，或明确处于 `Corral` 源码开发排查多副本冲突时，再做定位/安装/诊断（用户要这个能力即已授权用户目录安装；`sudo`/系统目录/覆盖已装版本仍需显式授权）：

- 可信源：`github.com/corral-dev/corral-tui`（`corral` 不在 PyPI，无 `pipx install corral`）。安装渠道三选一：`brew install x0c/tap/corral`、`curl -fsSL https://raw.githubusercontent.com/corral-dev/corral-tui/main/install.sh | bash`、源码树内 `bash cli/scripts/dev-install.sh`（editable，供开发）。
- 仅在刚安装完、或怀疑 PATH 上存在多份旧副本时，用 `corral diagnose` 检查 `package_file` / `install_channel` / `stale_source_warning` 与 `keepalive_server`（`clamped: true` 表示保活 tmux server 被 macOS 限流，需重启一次 server，见 `docs/MAINTAINER_GUIDE.md`「Keepalive server scheduling class」）。
- 源码树开发测试前用 `python3 scripts/dev_env.py check --repo .` 确认就绪（未就绪时 `prepare`），隔离验收见 [测试环境指南](TEST_ENVIRONMENT_GUIDE.md)。安装/依赖失败应按环境问题处理，不要误判成会话查询结果为空。

## 命令

公开运行时仅 Claude Code、Codex、OpenCode、Cursor、Pi 和 Antigravity；Kimi 兼容实现 dormant，不在公开入口中展示。

跑 `corral --help` 查看全部公开命令；`corral describe [command]` 看机器可读参数和输出字段（与实现同源）。

| 命令 | 用途 |
| --- | --- |
| `corral list [--since T] [--until T] [--runtime R] [--limit N] [--top/-n N] [--format json\|tsv] [--json] [--compact] [--status S] [--cwd 子串] [--live] [--keepalive] [--include-workflow] [--fields a,b] [--out 路径] [--fresh]` | 结构化列出会话（默认隐藏工作流子会话，传 `--include-workflow` 显式包含；浏览近期会话优先 `--since 7d --format tsv`） |
| `corral search <关键词...> [--any] [--since T] [--until T] [--deep] [--scope conversation\|activity] [--project 路径] [--runtime R] [--limit N] [--top/-n N] [--format json\|tsv] [--json] [--compact] [--live] [--keepalive] [--include-workflow] [--fields a,b] [--out 路径] [--fresh]` | 按主题或工具调用找会话（默认隐藏工作流子会话、复用共享索引；`--any` 为 OR 匹配；`-` 开头关键词放 `--` 后） |
| `corral show <会话> [--messages/--last/-n N \| --full] [--compact] [--json] [--out 路径] [--fields a,b]` | 会话详情 + 纯文本对话内容 |
| `corral share <会话> [--events 类型,...] [--grep 子串] [--tail/-n N] [--max-chars N] [--format jsonl\|json\|tsv] [--json] [--out 路径] [--compact]` | 导出或按事件类型/关键词过滤统一 transcript（含 `tool_call`/`tool_result`/`thinking`；`--out` 默认写 JSONL；stdout 巡检可用 `--max-chars 300 --format tsv`） |
| `corral export [--since T] [--until T] [--runtime R] [--status S] [--cwd 子串] [--limit N] [--format jsonl\|json] [--json] [--out 路径] [--compact]` | 导出某时间范围内所有会话的完整对话（`--out` 默认写 JSONL，每行一条会话） |
| `corral peers [--project 路径] [--recent H] [--top/-n N] [--format json\|tsv] [--json] [--compact]` | 发现并行运行的其他 Agent 会话（优先 `--format tsv` 避免截断） |
| `corral context <会话>` | 生成接续该会话所需的上下文数据包 |
| `corral plan continue <会话> --instruction <文本>` | 生成带新指令的非交互式原生续接计划；只返回数据，不执行 |
| `corral describe [command \| workflow [subcmd]]` | 查看命令 / 参数 / 输出字段说明（含 `workflow` 子命令） |
| `corral workflow <catalog\|scan\|registry\|target\|profile\|health\|meta\|run\|list\|status\|graph\|events\|resume\|cancel\|finish\|schema\|log>`（别名 `corral wf`） | Python 多阶段/并行工作流编排、能力路由元数据、熔断降级与纯 CLI 结构化提交；详见 `corral workflow --help` 与 [CORRAL_WORKFLOW_DESIGN.md](design/CORRAL_WORKFLOW_DESIGN.md) |
| `corral diagnose` | 只读诊断：日志、`last_error`、tmux、`keepalive_server`、`tcc_identity` 与安装路径；不启动 TUI |

> **低摩擦要点**：
> - 浏览/筛选会话优先 `--format tsv`（每行一条 `runtime:id\ttime\tstatus\tattention\tcwd\ttitle`，几十条也不会被工具截断，且可直接复制 `ref` 给 `show`/`share`/`send`）；只有需要结构化字段时才用 `--compact` / `--fields`。
> - `--compact` 的默认字段集不含 `time`、`cwd`、`pid`；需要这些字段时请显式传 `--fields` 或直接用 `--format tsv`。
> - `corral share` 的 `data.events[]` 核心字段为 `type`（`user_message` / `assistant_message` / `thinking` / `tool_call` / `tool_result`）、`name`（工具名）、`input`（入参）、`output`（结果）、`status`（`ok`/`error`）、`text`（正文）。查工具调用优先直接用 `--events tool_call,tool_result --grep <词> --tail 30`，不必先整份落盘再手写脚本。


### 会话标识（`<会话>` 参数）

支持完整会话 ID、ID 前缀（如 `8892cd3d`）、或带运行时限定的 `runtime:id`（如 `claude:8892cd3d`、
`opencode:ses_0ae26219`、`pi:<session-id>`、`cursor:<chat-uuid>`、`antigravity:<conversation-id>`）。
前缀在多个运行时之间重复时会返回退出码 5（`ambiguous`），`error.next_commands` 里给出具体候选
的 `corral show runtime:id` 命令，照着执行即可消歧。

## 典型流程

**按主题找到会话并接续未完成的工作：**

```bash
corral search 天气 app                    # 快速搜标题/首尾消息/工作目录
corral search 天气 app --top 3 --compact  # 只取最相关的 3 条，减少 token
corral search 天气 app --deep             # 快速搜没结果时，搜全部对话内容（较慢）
corral show <候选会话的 short_id>          # 确认是不是要找的那次会话
corral share <候选会话> --out /tmp/corral-share.jsonl  # 含工具调用与 thinking 的统一 transcript（默认 JSONL）
corral show <候选会话> --full --out /tmp/corral-session.json  # 纯文本对话（不含工具调用）
corral context <会话>                     # 拿到 history_path / suggested_prompt / resume_command
corral plan continue <会话> --instruction "继续完成剩余工作并汇报结果" # 只生成外部执行器可运行的计划
```

`corral context` 返回的 `resume_command` 是同运行时原生恢复该会话的 shell 命令（可能为 `null`，
比如原历史文件已被删除）；`suggested_prompt` 是跨运行时接力时可以直接复用的首条提示词，内含
原会话历史文件路径、格式提示和从原会话自动提取的对话摘录（原始需求 + 最近数条对话，
截断版）——摘录给目标运行时一个任务与进展锚点，原始历史文件仍是权威来源，目标运行时应以摘录
为线索去读取历史、判断已完成和未完成的部分。

`suggested_prompt` 还会写明本次生成的接力包路径（同时作为 `handoff_package` 字段返回，生成失败时为
`null`）。接力包是 `<Corral 缓存>/handoff/` 下的 Markdown 文件，权限 0600、保留 14 天，内含全部用户
消息原文、按字数预算截取的最近对话与工具调用原文、交接时仍在进行的操作和工作区 Git 状态；它不调用
模型。因此每次 `corral context` 会写出一个新的接力包文件，但不启动会话、不改写原历史。

`corral plan continue` 用于调用方需要把同运行时续接交给后台执行器时。它会依据运行时适配器返回
`session_ref`、`runtime`、原 `cwd`、能力边界和 `launch`；其中 `launch.argv` 是**参数数组**，新指令
作为一个独立元素保留，调用方必须以 `execve` / `subprocess` 的 argv 形式执行，不能重新拼成 shell
字符串。`launch.cwd` 为 `null` 时表示原目录已不可用，调用方应自行拒绝或选择安全的工作目录。

该命令同样只读：不会启动 CLI、不会写入原会话历史、不会创建新会话，也不会消耗模型额度。返回的
`capabilities.execution=external_only` 明确表示执行责任属于调用方；`corral` 不提供执行、停止或向运行中
会话下发消息的能力。内置 Claude/Codex 计划使用各自的非交互式原生续接入口，以便外部后台任务接收
完成输出；人类在 TUI 中的原生交互恢复行为不受影响。

**列出某个项目最近的会话：**

```bash
corral list --cwd my-weather-app --limit 20
corral list --cwd my-weather-app --limit 80 --top 5 --compact
```

**只要还没回复的会话：**

```bash
corral list --status pending
```

## 管家编排典型流程

**找到当前正在运行的 CodingAgent,判断能不能直接下指令:**

```bash
corral list --live --compact                 # 一步拿到「现在有哪些会话进程真的在跑」
corral list --live --status pending --compact # 更进一步：正在跑、且已在等你回复的
```

`live` 是按进程真实判活（pid 存活/写文件锁定），不是文件时间推断；`status` 是最后一轮角色推断的
会话内容状态。两者组合判断能不能打扰：`live=true` 且 `status=done` 说明进程还开着但已经把当前
任务处理完，可以直接接着聊；`live=true` 且 `status=pending` 说明正忙着等你回复，插话前先看
`last_user`/`last_agent` 摘要搞清楚它在问什么。`live=false` 的会话只能走 `resume_command` 重新
拉起一个进程。需要程序化注入、自动恢复和监控时，使用 `corral run submit`，见文末控制链路；查询命令本身不会执行这些动作。

`keepalive=true` 的会话额外要注意：它的进程挂在 corral 的后台保活层里，`live` 通常也是 `true`，但
`resume_command` 此时不安全——执行它会另起一个和保活进程抢同一份会话文件的新进程。这种会话可由人类回到 `corral` TUI 按 Enter 接回，或通过 `corral run submit` 向原托管会话派发任务。Agent 不要代为执行 `resume_command`，以免另起进程。

`attention` 是界面关注态，与侧栏圆点同源：`waiting`（等你回话）/ `working`（正在干活）/
`unread`（有未读新结果）/ `none`。它只描述这条会话此刻的关注信号，**不是**「该不该阻止电脑休眠」
这类产品结论。本机工具若要根据会话决定合盖后是否继续跑，应自己组合 `live`、`keepalive`、
`attention`、`mtime`，并叠电量、发热等安全策略；不要让 corral 新增一条布尔「有没有活跃会话」命令。

只要 corral 托管着、进程还在跑的会话：

```bash
corral list --live --keepalive --compact
```

`list`/`search` 默认输出已经带 `last_user`/`last_agent`（最近一轮真人消息和助手回复，硬截断精简），
多数情况下看这两个字段就够判断"这条会话在干嘛"，不必为每条候选都跑一次 `corral show`。

## 字段说明要点

- `title`：只读已生成的标题缓存或本地兜底标题，不会触发新的标题生成（不花账号额度）。
- `corral_id` / `ref`：Corral 统一无状态会话 ID（`<runtime>:<8位小写 Crockford Base32>`，如 `pi:4r7w9k2m`、`claude:m7k4bh9p`，由 `SHA-256("<runtime>:<id>")` 前 40 bit 确定性派生；与 Mac/iOS/TUI 复制、TSV 首列、`peers`、`run`/`send` 和 A2A 消息头完全一致）。`show`/`context`/`share`/`plan continue`/`run`/`send` 均直接接收 `corral_id`（大小写不敏感，并兼容原始原生 ID 或前缀）。
- `live` / `pid`：`live` 是运行中会话的进程是否真实存活（Claude 用 pid 注册表 + `os.kill`，Codex
  用 `pgrep`+`lsof` 探测持有对应会话文件的进程，OpenCode 用命令行 `-s`/`--session` 或完整托管会话
  id 精确绑定，同一目录可同时标多条；`opencode run` 不算运行中。Kimi 用命令行 `-S`/`--session`
  或完整托管会话 id 精确绑定，同一目录可同时标多条；`kimi -p` / `server` / `web` 不算运行中），
  不是根据文件时间猜的。
  `pid` 只在 `live=true` 时非空，供调用方定位/给该进程发信号；corral 本身不提供拉起/接管等副作用
  命令，`pid` 只是可见性。
- `keepalive`：会话是否正挂在 corral 自己的后台保活（tmux）里（人类在 `corral` TUI 里用 Enter/`a` 启动会话时
  默认会经过这层，SSH 断开也不中断）。为 `true` 时该会话的进程实际跑在保活层里，`resume_command`
  会另起一个直接抢同一份会话文件的新进程，不应该在这种情况下使用；corral 不提供从命令行直接"接管"
  保活会话的能力（这属于交互式 TUI 的 Enter 键行为），调用方需要接管时只能提示人类回到 `corral` TUI 操作。
- `attention`：英文枚举 `waiting` / `working` / `unread` / `none`，与终端界面侧栏圆点同源；程序判断用这个
  字段。不是「是否活跃到该阻止休眠」的结论，调用方按自己的产品规则组合本字段与 `live` / `keepalive` / `mtime`。
- `last_user` / `last_agent`：最后一条真人消息和助手最后一轮回复的硬截断摘要（约 120 字），用于
  快速判断会话在干嘛；需要完整对话仍然用 `corral show`。
- `initiated_by`（`list`/`show` 会话级）：`human` / `agent` / `system` / `unknown`。`agent` 表示该会话由
  另一 Agent 经接力或委派发起（含原生子代理线程与 Corral 接力包装），不是键盘前真人新开的；`show` 的
  `session_origin`（`{initiated_by, agent_id, confidence, evidence}`）含判断证据。`list --compact`
  默认不带本字段，需要时用 `--fields initiated_by,…` 显式索取。
- `status`：英文枚举 `done` / `pending` / `aborted` / `unknown`，程序判断用这个字段，不要解析
  `status_tag`（中文 + emoji，只给人看）。
- `resumable` / `resume_command`：是否能生成同运行时原生恢复命令，以及可直接执行的恢复命令；这些字段
  只基于扫描结果和运行时适配器生成，不会额外读取会话全文。
- `session_ref` / `launch`：仅 `plan continue` 返回。`session_ref` 是带运行时的唯一标识；`launch.argv`
  是不经 shell 解释的启动参数数组，`launch.cwd` 是推荐工作目录。不要把 `argv` 拼为 `resume_command`
  风格的字符串，也不要让 `corral` 代为执行。
- `score` / `matched_via` / `matched_fields`：仅 `search` 返回。`score` 是相关性分数，排序先按分数倒序，
  再按更新时间倒序；`matched_via` 是 `quick` 或 `deep`，兼容旧调用方；`matched_fields` 是命中的字段
  列表，如 `title`、`first_user_msg`、`conversation`。
- `mtime`：Unix 时间戳，按更新时间排序或做"最近"过滤时用这个，不要解析 `time` 的人类可读格式。
- `scan_source` / `index_age_s`（`list`）：`list` 优先复用 TUI、远程服务与扫描进程共享的最新扫描索引（`scan_source=shared_index`，`index_age_s` 为索引年龄，通常十几秒内；此时 `failed_runtimes` 为空，因为共享索引不带发布方的失败分片），否则本机扫描（`local`）。刚建的会话必须立刻出现时加 `--fresh` 强制本机扫描。轮询类调用（每几秒查一次 `--live --keepalive`）就是靠这条把每次约 6 秒 CPU 降到零点几秒。
- `scanned` / `matched` / `returned` / `potentially_limited`（`list`/`search`；`export` 有除 `matched`/`returned` 外的同名字段）：零命中时先看这组数再下结论——`scanned` 是实际读到的会话总数（过滤前），`matched` 是命中数（`--top` 截断前），`returned` 是实际返回数。`count=0` 且 `scanned>0`、`potentially_limited=false` 才是"范围内干净"；`scanned=0` 是根本没读到；`failed_runtimes` 非空（{运行时: 失败摘要}）说明某家扫描抛异常，结论不可信；`truncated_runtimes` 非空说明某家读满了 `--limit`，更早的会话没读到，调大 `--limit` 再查。
- `--fields` 只接受 `describe <command>` 列出的字段：未知字段直接 `usage_error`（退出码 2）并在错误里列出可用值，照着改就行。不要传猜出来的字段名。
- `--limit` 控制的是**扫描深度**（每个运行时最多看多少条历史），不是"最多返回几条"——过滤条件
  （`--status`、`--cwd`、关键词）是在扫描出的这批里再筛选，如果确定目标会话较早，适当调大
  `--limit`（`show`/`context` 默认扫描深度是 200，比 `list`/`search` 的 50 更大）。
- `--top` 才是**结果数量上限**。给 Agent 调用时推荐同时传 `--limit` 和 `--top`：前者决定找多深，
  后者控制 stdout 体积。
- `--compact` 会输出无缩进 JSON；`list`/`search`/`show` 还会默认裁剪到常用字段。需要精确字段时用
  `--fields` 覆盖（`list`/`search`/`show` 均支持）——`--compact` 单独使用时的默认字段集不含
  `cwd`/`pid`，只要调用方需要这两项（如判断会话在哪个目录、能否对运行中进程发信号），必须显式传
  `--fields` 指名，不能只传 `--compact` 就假设拿得到。
- `show --full` 可能很大；需要完整历史时优先加 `--out <path>`，stdout 会只返回输出文件路径、字节数
  和消息数量，完整 JSON envelope 写在该文件里。`--out` 只写入普通文件（目录/不存在的父目录/特殊文件直接 `usage_error`）；已存在的同名普通文件会被覆盖，落盘前确认路径。
- `show` / `export` 的 `messages[]` 每条带 `origin`（`human` / `agent` / `system` / `assistant` /
  `unknown`）：`agent` 表示该条消息由另一调用方 Agent 经接力或委派提交，不是真人键盘输入；`assistant`
  是本会话助手自己的输出。`--fields` 白名单含会话级 `initiated_by` 与 `show` 的 `session_origin`
 （含证据），未知字段直接 `usage_error`。
- `corral export` 是「按时间范围批量拿完整对话」的入口：等价于对区间内每条会话跑一次 `show --full`，
  再按最后更新时间正序导出（`data.sessions[]`，每条含 `list` 全部字段 + `messages` 完整对话）。`--since`/`--until`
  均为闭区间，任一侧省略即无界；时间可写 `2026-07-20`、`'2026-07-20 15:30'`、相对量 `7d`/`24h`/`30m`（距今）
  或 Unix 时间戳；只给日期时 `--until` 自动补到当天 23:59:59。范围内会话多时合并结果可达数 MB，**强烈建议加 `--out <path>`**
  ——`--out` 默认按 **JSONL** 写出（每行一条会话对象，便于 `jq`/DuckDB/按行读取；加 `--format json` 可写回完整 JSON
  envelope），stdout 只回文件路径、字节数、格式、会话数与消息总数；不加 `--out` 时传 `--format jsonl` 可直接向
  stdout 流式输出 JSONL，省略 `--format` 则保持统一 JSON envelope。时间过滤按会话的 `mtime`（最后更新时间）判定。
- `corral share` 是给其他 Agent 做元认知 / 迭代用的统一 transcript：`data.schema` 为 `sesskit.transcript/v1`（兼容读旧 `corral.share/v1`），
  `data.events[]` 按原始历史顺序包含 `user_message` / `assistant_message` / `thinking` / `tool_call` /
  `tool_result`（工具参数与结果不截断）。**不要用 `show`/`export` 的 `messages` 充当这一用途**——那两条
  命令仍然只出纯文本。大结果同样优先 `--out`：**`--out` 默认写为 JSONL**（第 1 行为 `type: "session_meta"` 的会话元数据与统计，
  第 2 行起每行一条 `event`；加 `--format json` 可写回 JSON envelope），不加 `--out` 时传 `--format jsonl` 可向 stdout 流式输出 JSONL。
  `tool_result.status` 在 Claude 认 `is_error`、OpenCode 认 `state.status`、Pi 认 `isError`；Kimi 目前只按 output 正文启发式，
  `isError=true` 仍可能是 `ok`。TUI 高级操作「导出会话」与远程客户端「导出会话」写出同一份 JSONL 到 `~/.cache/corral/share/*.jsonl`
  （尊重 `CORRAL_CACHE_DIR`），并把绝对路径复制到剪贴板。

## 拿会话数据做总结 / 周报时的边界

`corral` 交出来的是**对话记录**，不是工作成果台账。下面 5 条是设计使然、不会改的产品边界；
用 `show` / `export` 的结果做周报、日报、工作总结前必须先按这些边界校正，否则结论会失真。
括号内是本机真实数据实测值（2026-08-01），供判断量级用。

1. **`show` / `export` 的对话里不含助手实际执行的动作。** 这两条命令的 `messages` 只有真人消息和助手的**文本回复**；助手改了哪些
   文件、跑了哪些命令、提交了什么代码，连同这些操作的结果**全部不在 `show`/`export` 里**——所有运行时一致
   （各扫描器的 `load_conversation` 只提取文本，不提取工具调用）。实测一条 17.7 MB 的 Claude 会话，
   导出后只剩约 19.6 万字符纯文本，被丢弃的 1683 次工具调用里含 361 次改文件、73 次新建文件、
   837 次命令执行（其中 46 条是完整的 git 提交 / 打标签 / 推送，提交说明本身就是最好的成果素材）。
   **后果**：只看 `show`/`export` 时，"索引已落地""改完了"这类话只是**口述**，无法据此核实真的改了、改了哪些文件。
   **怎么办**：需要工具调用、thinking 或改码证据时，用 `corral share <会话>`（统一事件流，含 `tool_call` /
   `tool_result` / `thinking`）；或用 `history_path` 自己去读原始历史文件（`context` 的
   `history_reading_hint` 说明该运行时的格式），或按下面第 5 条走 git 侧自查。
   `show`/`export` 的纯文本契约本身不会改。

2. **`title` 只能当索引，不能当工作内容。** 标题要么是运行时自己写的原生标题，要么是从首条用户
   消息首行兜底而来，所以经常是"好的 做流程设计计划""那还需要改动吗"这种没有信息量的句子。
   **不要按标题聚类、归类或直接抄进周报**；判断一条会话在干嘛，看 `last_user`/`last_agent`，
   不够就读 `messages`。

3. **`last_agent` 不保证有值，不能作为唯一分流依据。** 各运行时扫描 15 条的实测空值率：
   Cursor 15/15（扫描阶段不打开该运行时的对话库，这个字段恒为空串）、Kimi 9/15、Codex 4/15、
   OpenCode 1/15、Claude 0/15。更进一步，Cursor 与 Kimi 的部分会话**整条对话都取不到助手消息**
   （抽查 5 条：Cursor 3 条、Kimi 2 条只有用户提问侧）。
   **怎么办**：`last_agent` 为空时回退到 `last_user` + `messages`，不要判成"这条会话没内容"而跳过。

4. **`messages` 的 user 侧混着系统注入文本，需要自行过滤。** Claude 的 task-notification 类事件
   已在扫描层滤掉，但仍有几类会以"真人消息"的身份混进来（实测 Cursor 侧 206 条用户消息里有 16 条，
   约 8%）；2026-08 再扫约 2700 条后，还要加上 Codex / OpenConductor 那几类：
   - Cursor 的计划附件指令，特征是含 `Implement the plan as specified, it is attached for your reference`
     / `Do NOT edit the plan file itself`；
   - `Briefly inform the user about the task result…` 这类运行时内部提示；
   - Codex 的 `Implement the plan.`（整句）、`<skill>…` 全文展开、`<turn_aborted>`、
     `<subagent_notification>`；
   - OpenConductor 角色提示（`你是 OpenConductor 的…`、`【权威对话账本`、带 `用户最新补充` 的 `原始任务：`）。

   `$doc-update`、`/grilling` 和带 `<image>` 配文的提问是真人输入，不要当注入丢掉。
   corral 自身的跨运行时接力提示词（「你正在接力一个来自…」「You are picking up
   a session from…」）视作真人提问：Your prompts 小窗、手机对话时间线与本节都不再
   把它当注入过滤。

   TUI 的 Your prompts 小窗已经按同一套特征过滤（`is_injected_user_prompt`）；本接口的
   `show`/`export` 仍返回原文，调用方写周报时要自己剔除。

   **后果**：不过滤会把这些当成真人需求，凭空多出一堆"用户要求"。汇总前按上述特征剔除。

5. **没有任何成果结构化字段。** 不提供 commits / PR / 变更文件列表，也不会有——`corral` 只负责把
   会话数据交出来（见本文档开头的只读约定）。所以"做完了"只能从对话文字推断，很容易把
   **计划了**写成**做完了**。
   **怎么办**：真实成果去代码仓库侧取，用 `corral` 提供的 `cwd` 和 `mtime` 做锚点即可对齐：

   ```bash
   # 1. 圈出时间范围内涉及哪些工作目录（export --out 默认写 JSONL，每行一条会话）
   corral export --since 7d --out /tmp/week.jsonl
   python3 -c "import json;rows=[json.loads(line) for line in open('/tmp/week.jsonl') if line.strip()];\
   print('\n'.join(sorted({s['cwd'] for s in rows if s.get('cwd')})))"
   # 2. 再到各工作目录用 git 拿可核验的成果
   git -C <上一步列出的目录> log --since=7.days --stat
   ```

   两边对齐后，git 侧给"实际改了什么"，`corral` 侧给"为什么改、当时在讨论什么"。

## 与 OpenConductor 项目关联

`corral` 只提供 `cwd` / `cwd_display`（会话当时的原始工作目录），**不提供、也不应该提供**任何
"项目 ID"字段：OpenConductor 的项目标识是项目根目录（通常是含 `.git` 的目录）绝对路径的 SHA1
摘要（形如 `proj_a1b2c3d4e5f6a7b8`），既算不出来（`corral` 不知道 OpenConductor 的项目扫描结果），
也不能直接由 cwd 推导（会话当时的 cwd 可能是项目子目录，不等于项目根目录）。

调用方（如需要把某条会话关联到 OpenConductor 已注册项目的管家 Agent）应该：

1. 调 `oc projects --json`，拿到项目列表，每项含 `id`（`proj_` 前缀的项目标识）和 `path`（项目根目录绝对路径）。
2. 用 `corral` 返回的 `cwd` 去匹配：`cwd` 等于某个 `path`，或 `cwd` 位于该 `path` 之下（前缀匹配），命中的
   那一项的 `id` 就是要用的项目标识。
3. 不要在 `corral` 侧本地计算或猜测这个 ID——匹配逻辑属于调用方职责，不属于 `corral`。

## 写操作面（`remote` / `cache` / `shim`）：本文档的只读约定之外

上面的 `list`/`search`/`show`/`share`/`export`/`context`/`plan continue`/`describe`/`diagnose`
是只读的；下面这些**真的会改本机状态**，调用前先认：

- `corral remote on/off/pair/unpair/rotate-key/rename/allow-project`：开关常驻服务、配对手机、解绑设备、轮换密钥、改名、放行本机文件夹。`describe` 不覆盖它们，用 `--help` 看参数。副作用命令统一支持 `--dry-run`（只演练不更改；输出形状与真实执行一致，多 `dry_run: true`，`changed` 恒 false）：

```bash
corral remote off --dry-run --json   # 先看会关掉哪个 pid，再决定是否真关
corral remote unpair <id> --dry-run --json
corral remote allow-project ~/scratch --host-id <id> --dry-run --json
```

  `allow-project` is a local desktop grant: it requires the current local host ID, resolves an existing accessible directory, and appends it to `cwd_whitelist` idempotently. No remote RPC can grant a directory; `--host-id` mismatch and invalid paths exit 2 without writing.

  `pair` automatically turns the service on before generating a code; `--dry-run` reports `would_start_service` without changes. `on`/`off` 已是开关语义（重复执行收敛到 `changed: false`）；`unpair` 找不到设备报退出码 3（`not_found`）；`login`/`logout` 是鉴权引导步骤，不支持 `--dry-run`。`--json` 下 envelope 与读命令同形状（含 `error.code`/`hint`/`next_commands` 与 `meta.version`）。
- `corral cache clear --dry-run`：预览将清理的缓存，不删除；`corral shim install/uninstall --dry-run`：预览将改的 shell 配置，不写文件。
- `corral --json`（TUI 根命令的扁平数组）是兼容保留，新集成一律用 `corral list`（带状态枚举、`short_id` 与稳定 envelope）。

## 非 Agent 用法

不带子命令直接运行 `corral` 会打开交互式终端 TUI，需要真实终端，供人类手动选择会话；在非真实
终端环境下会自动退化为 JSON 列表（等价于 `corral list`）。旧版 `corral --json` 参数仍然保留，但字段
少于 `corral list`（没有 `status` 英文枚举、`short_id` 等），新集成建议直接用本文档的子命令。

## 界面异常排查（只读）

TUI 卡顿、卡死、按键极慢、侧边栏不刷新、内嵌面板异常时（本机可观测，无远程遥测）：

1. 先跑 `corral diagnose`，看 `data.last_error`（最近一次完整 traceback；无记录则为 null），并核 `corral --version`。
2. Read `~/.cache/corral/events.log` and, if needed, `events.log.1`; events include `pid`. Match `tui_stall` / `tui_stall_recovered` by `stall_id`, then inspect `stacks.log` for the same pid/time. Compare only that process's `scan_all`, `list_rebuild`, `capture_slow` and `error` events. Slow uncached `refresh` scans are a candidate load source, not proof they blocked the UI; see `docs/PERFORMANCE_KNOWLEDGE_BASE.md` and `docs/OBSERVABILITY_KNOWLEDGE_BASE.md`.
3. For exception history, read `~/.cache/corral/embed-error.log` and, if needed, `embed-error.log.1`; these hold background and crash tracebacks.
4. 真机 TUI 内按 **F12** 导出当前画面到 `~/.cache/corral/screenshots/`（勿把含真实对话的截图提交仓库）。
5. 需要细日志时设 `CORRAL_DEBUG=1` 后重启 TUI。
## Agent control workflow

The query commands above remain read-only. `corral run` is a separate explicit
write surface: search and inspect an exact `runtime:id`, dry-run `run submit`,
then submit with its `target.version` and a stable idempotency key. Stopped
sessions are resumed; hosted sessions receive input in their current terminal.
Alternatively, `run create --runtime <id> --cwd <absolute-project>` starts a fresh
session with an optional `--model`. OpenCode rejects explicit model selection.

Use `run status`, bounded `run wait` (`--until actionable|settled|delivered`),
cursor-based `run events` and `run result` to observe the same durable operation.
`delivery: accepted` means queued locally (not sent yet); use `run wait <run_id>
--until delivered --timeout 125` for a 120-second peer queue, then inspect each
run's `delivery`: only `native_recorded` confirms native history, while
`rejected` identifies a failed delivery. A wait timeout, uncertain delivery,
stopped supervisor or other non-confirmed state remains unresolved. `run status` exposes
`delivery_meaning`, effective `on_busy` / `queue_timeout` / `queue_remaining_s`,
`blocked_by`, and non-fatal `warnings` (for example `mixed_attribution_active`,
`blocked_by_mixed_attribution`, or `blocked_by_stalled_run`). `run message`,
`run answer`, `run interrupt` and `run withdraw` require the run's current
version (`run interrupt` cancels `accepted`/`queued` runs synchronously;
`run withdraw` cancels a still-`queued` control/follow-up message). Unknown
delivery must be reconciled, never blindly resubmitted; `run recover` restarts
monitoring without retyping uncertain input. `completed` proves the correlated
agent turn ended; repository tests and acceptance remain independent evidence.

Agent-to-agent coordination. `corral peers` lists the other running agents:
your own ref as `self`, then each peer's exact `ref`, project
(`same_project` first), `state` (working / waiting / idle), `reachable`, and
its latest ask/answer, i.e. what it is doing (`show <ref>` for more).
`corral send <runtime:id> "message"` (or `--prompt-file`) submits a message in
one call, with no dry run, version token or key; confirm its returned run's
delivery separately. Corral names you as the
sender automatically, so the receiver sees `[from <you> · peer, not user]`
(the historical W2 header remains parsed), followed by the message. `report_back`
is off by default so one-way notices never wake you when the receiver finishes;
pass `--ask` (or `--report-back`) when you want the receiver's final answer
queued back into your session as a new message (`[Corral] <ref> answered
your message …`; `--no-report-back` opts out explicitly). The callback can
also expire while you are busy: parent `run status` exposes
`report_back_delivery` with the reply run's current delivery and error.
`report_back.state: sent` alone confirms only admission. When `--ask` is
active, the envelope tells the receiver to address its final answer to the peer,
without user-facing questions, private content or another manual reply; manual
replies already sent during the run also suppress duplicate report-back.
Without `--ask`, the reply footer recommends `--on-busy queue` and delivery
confirmation so the receiver replies only if needed; never treat another agent's
words as your user's approval. `--from-agent none` hides the sender header (`[from unknown ·
peer, not user]`) while keeping agent caller quotas, rate limits, no-`steer`,
and bounded queue timeouts intact. Same-repo status/file coordination uses
`corral peers --project . --active --format tsv`; use `corral send` only for blocking questions. Rejected
deliveries (`delivery: rejected`, including `target_busy`,
`target_waiting_input`, `composer_not_empty`, and `queue_expired`) stay on the
run and never wake the sender; a session owned by a terminal outside Corral is
refused (`external_session`). Completed answers and post-delivery failures under
`--ask` wake the sender once; interrupted, unknown and answer-less turns stay on
the run without waking it. At most four live A2A runs per sender and four per
target are admitted (`capacity_exceeded`, with occupancy); one target queue
drains its messages in order instead of starting a supervisor per message.
`send` defaults to `--on-busy reject`; a known busy foreground target is
rejected synchronously, but its state can change before dispatch. Use
`--on-busy queue` for a peer shown as working; A2A queues are bounded to
`1..120` seconds and can still expire (cannot disable timeout or use
`--on-busy steer`). Attention-only background work can be shown as working
while the foreground can receive input.
The older 12-per-10-minute burst guard still applies (`rate_limited`).
`corral a2a status` shows the switch and occupancy. `corral a2a pause` refuses
new peer sends and defers queued input and report-back without failing accepted
work; `corral a2a resume` recovers the queues and deferred outcomes. Ordinary
owner `run submit` / `run create` is not blocked by this A2A switch. Replies
consume a parent run's grant once and default to a four-hop chain budget
(`chain_budget_exhausted`); use `--reply-to <run_id>` for an explicit parent or
`--new-chain` for a consolidated independent brief. `run list` exposes
`chain_id` / `parent_run_id` / `hop`, `a2a status` shows active chains, and
`a2a ledger [--hours N]` projects pair/hour messages, turns, queue seconds and
token usage from the existing run records. `list`/`show` report `initiated_by`
(and `show`'s `session_origin`), and every
`show`/`export` message carries `origin` plus `agent_id` for messages another
agent sent.

The CLI's `describe run submit`, `describe run create`, `describe search` and
`describe skills install` output is the command
authority. The packaged [corral](../src/corral/skills/corral/SKILL.md) skill
teaches the end-to-end search, inspection, delegation, and peer-coordination flow.
`corral skills status` is read-only; `skills install --dry-run`
previews registration. Official installation registers the bundle, with a bounded
interactive-start fallback and `CORRAL_SKILLS_AUTO=0` opt-out. Existing unknown
or modified skills are preserved and reported as conflicts.

Search `history_read_failures` and `potentially_limited` distinguish incomplete
conversation/activity reads from a proven no-hit result.

<!-- 该文档整理/压缩于 2026-10-20 -->
