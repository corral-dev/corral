#!/usr/bin/env python3
"""corral 的机器可读数据接口：面向大模型 Agent 的命令集合。

查询命令（list / search / show / export / share / context / plan continue / describe / diagnose）
只读，不启动会话、不提交指令。`run …` 是独立的委派控制命令族（corral.control_cli）：
续跑精确历史会话或新建会话、注入提示词并持续观察结果；`skills …` 管理随包 skill。
所有命令输出统一 JSON envelope：{ok, data, error, meta}。

退出码：0 成功、1 一般失败、2 用法错误、3 不存在、5 冲突/歧义/状态不满足、6 等待超时。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from corral import liveness, titles
from corral.cache import cache_dir, get_cache, scan_period
from corral.cli_contract import corral_bin
from corral.legacy_names import getenv
from corral.models import (
    corral_id_for_session,
    format_message_time,
    is_shell_session,
    matches_corral_id,
    session_key,
)
from corral.runtime import LaunchError, default_registry
from corral.runtime.base import usable_cwd
from corral.textutil import parse_loop_count
from corral.transcript import SCHEMA_ID, count_events, load_events

AGENT_API_VERSION = 1

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_NOT_FOUND = 3
EXIT_AMBIGUOUS = 5

STATUS_LABELS = {
    titles.STATUS_DONE: "done",
    titles.STATUS_PENDING: "pending",
    titles.STATUS_ABORTED: "aborted",
    titles.STATUS_NONE: "unknown",
}

_RESOLVE_SCAN_LIMIT = 200  # show/share/context 按标识定位会话时的扫描深度，独立于 list/search 的展示条数

# --compact 模式下 list 的精简默认字段集（省 token）；需要更多字段用 --fields 显式指定
# live/keepalive/attention/last_user/last_agent 默认就带上：调用方一眼看懂这条会话在跑没跑、
# 有没有挂在 corral 托管里、界面关注态是等你 / 干活 / 未读，不必再多一次 show。
# pid 体积小但多数为 null，不进精简集，需要时用 --fields 或 --live 取。
DEFAULT_LIST_FIELDS = (
    "ref", "id", "corral_id", "runtime", "title", "status", "live", "keepalive", "attention", "mtime",
    "cwd_display", "resumable", "resume_command", "last_user", "last_agent",
)
# search 的精简字段集在 list 基础上额外保留命中方式、命中字段和相关性得分，方便调用方理解排序
DEFAULT_SEARCH_FIELDS = DEFAULT_LIST_FIELDS + ("matched_via", "matched_fields", "score")
DEFAULT_SHOW_FIELDS = DEFAULT_LIST_FIELDS + ("messages", "message_count_shown", "message_count_total", "control", "session_origin")  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档

_SUMMARY_TRIM_LEN = 120  # last_user/last_agent 摘要的硬截断长度


def _trim(text: str | None, limit: int = _SUMMARY_TRIM_LEN) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


class ApiError(Exception):
    """携带退出码和结构化提示的命令级错误，由 dispatch 统一转成 JSON envelope。"""

    def __init__(self, code, message, exit_code=EXIT_ERROR, hint=None, next_commands=None, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.hint = hint
        self.next_commands = next_commands or []
        self.details = details


_ACTIVE_ARGV: list[str] = []


def _infer_subcommand(argv: list[str]) -> str:
    """Infer matched leaf command from raw argv for accurate usage_error recovery."""
    tokens = [tok for tok in argv if tok and not tok.startswith("-")]
    if len(tokens) >= 2 and f"{tokens[0]} {tokens[1]}" in COMMAND_NAMES:
        return f"{tokens[0]} {tokens[1]}"
    if tokens and tokens[0] in COMMAND_NAMES:
        return tokens[0]
    return ""


class JSONArgumentParser(argparse.ArgumentParser):
    """参数错误时输出 JSON envelope + 退出码 2，而不是纯文本 usage 信息。"""

    def parse_args(self, args=None, namespace=None):
        global _ACTIVE_ARGV
        prev = _ACTIVE_ARGV
        _ACTIVE_ARGV = list(args) if args is not None else sys.argv[1:]
        try:
            return super().parse_args(args, namespace)
        finally:
            _ACTIVE_ARGV = prev

    def error(self, message):
        subcmd = self.prog.removeprefix("corral ").strip() if self.prog != "corral" else _infer_subcommand(_ACTIVE_ARGV)
        hint = f"运行 corral describe {subcmd} 查看用法" if subcmd else "运行 corral describe 查看用法"
        next_commands = [f"{_bin()} describe {subcmd}" if subcmd else f"{_bin()} describe"]
        before_dd = _ACTIVE_ARGV[:_ACTIVE_ARGV.index("--")] if "--" in _ACTIVE_ARGV else _ACTIVE_ARGV
        known_search_flags = (
            "--since", "--until", "--runtime", "--limit", "--top", "-n", "--format",
            "--json", "--compact", "--deep", "--any", "--scope", "--project",
            "--live", "--keepalive", "--fields", "--out", "--fresh",
        )
        dashed = [
            tok for tok in before_dd
            if tok.startswith("-") and tok not in {"-h", "--help"}
            and not tok.startswith(known_search_flags)
        ]
        if subcmd == "search" and (dashed or "unrecognized arguments:" in message):
            bad_tok = dashed[0] if dashed else message.split("unrecognized arguments:", 1)[-1].strip().split()[0]
            if bad_tok.startswith("-"):
                hint = "以 '-' 开头的关键词需放在 '--' 之后（且所有选项放 '--' 之前）"
                next_commands = [
                    f"{_bin()} search --deep -- {shlex.quote(bad_tok)}",
                    f"{_bin()} describe search",
                ]
        elif not subcmd and ("invalid choice: 'session'" in message or "invalid choice: 'sessions'" in message):
            hint = "会话查询命令为 list / search / show / share，而非 session(s)"
            next_commands = [f"{_bin()} list --since 7d --format tsv", f"{_bin()} describe"]
        elif subcmd == "describe":
            hint = "可用命令可通过 corral describe 查看；skill 命令为 skills status / install / uninstall"
            next_commands = [f"{_bin()} describe", f"{_bin()} skills status"]
        _print_envelope({
            "ok": False,
            "data": None,
            "error": {
                "code": "usage_error",
                "message": message,
                "hint": hint,
                "next_commands": next_commands,
            },
            "meta": {"version": AGENT_API_VERSION},
        })
        raise SystemExit(EXIT_USAGE)


def _print_envelope(payload: dict, compact: bool = False) -> None:
    if compact:
        print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))


def _tsv_cell(value) -> str:
    return str(value if value is not None else "").replace("\t", " ").replace("\r", " ").replace("\n", " ").strip()


def _print_tsv(command: str, data: dict) -> None:
    """Compact tab-separated summary for list/search/peers/share/run list (low-token, avoids stdout truncation)."""
    if command == "run list":
        print("run_id\ttarget\tdelivery\texecution\tfrom_agent\tblocked_by")
        runs = data.get("runs") or []
        for run in runs:
            blocker = (run.get("blocked_by") or {}).get("run_id") or ""
            print("\t".join((
                _tsv_cell(run.get("run_id")),
                _tsv_cell(run.get("session_ref") or run.get("runtime")),
                _tsv_cell(run.get("delivery")),
                _tsv_cell(run.get("execution")),
                _tsv_cell(run.get("from_agent") or ""),
                _tsv_cell(blocker),
            )))
        print(f"# returned={data.get('returned', len(runs))}")
        return

    if command == "share":
        print("seq\ttype\tname\tstatus\tsummary")
        events = data.get("events") or []
        for idx, ev in enumerate(events, 1):
            seq = ev.get("seq") if ev.get("seq") is not None else idx
            raw_summary = ev.get("text")
            if raw_summary is None or raw_summary == "":
                raw_summary = ev.get("output") if ev.get("type") == "tool_result" else ev.get("input")
            if raw_summary is not None and not isinstance(raw_summary, str):
                try:
                    raw_summary = json.dumps(raw_summary, ensure_ascii=False, separators=(",", ":"), default=str)
                except (TypeError, ValueError):
                    raw_summary = str(raw_summary)
            print("\t".join((
                _tsv_cell(seq),
                _tsv_cell(ev.get("type")),
                _tsv_cell(ev.get("name") or ""),
                _tsv_cell(ev.get("status") or ""),
                _tsv_cell(_trim(raw_summary, 200)),
            )))
        ref = data.get("ref") or f"{data.get('runtime') or ''}:{data.get('id') or ''}"
        total = data.get("event_count_total", data.get("event_count", len(events)))
        print(f"# returned={len(events)} total={total} ref={ref}")
        return

    if command == "peers":
        print("ref\tstate\treachable\tsame_project\tproject\ttitle\tfiles")
        for peer in data.get("peers") or []:
            touched = peer.get("touched_files") or []
            files_cell = ",".join(touched[:5]) if touched else "-"
            print("\t".join((
                _tsv_cell(peer.get("ref")),
                _tsv_cell(peer.get("state")),
                "true" if peer.get("reachable") else "false",
                "true" if peer.get("same_project") else "false",
                _tsv_cell(peer.get("project") or peer.get("cwd")),
                _tsv_cell(_trim(peer.get("title"), 80)),
                _tsv_cell(files_cell),
            )))
        print(f"# self={data.get('self') or 'none'} count={data.get('count', 0)}")
        return

    is_search = command == "search"
    header = "ref\ttime\tstatus\tattention\tcwd\ttitle"
    if is_search:
        header += "\tscore\tmatched_via"
    print(header)
    sessions = data.get("sessions") or []
    for session in sessions:
        fallback_ref = f"{session.get('runtime') or ''}:{session.get('id') or session.get('short_id') or ''}"
        ref = session.get("ref") or session.get("corral_id") or fallback_ref
        time_str = session.get("time")
        if not time_str and session.get("mtime"):
            time_str = format_message_time(session["mtime"])
        cols = [
            _tsv_cell(ref),
            _tsv_cell(time_str),
            _tsv_cell(session.get("status")),
            _tsv_cell(session.get("attention")),
            _tsv_cell(session.get("cwd_display") or session.get("cwd")),
            _tsv_cell(_trim(session.get("title"), 80)),
        ]
        if is_search:
            cols.append(_tsv_cell(session.get("score")))
            cols.append(_tsv_cell(session.get("matched_via")))
        print("\t".join(cols))
    meta_parts = [
        f"returned={data.get('returned', len(sessions))}",
        f"matched={data.get('matched', len(sessions))}",
        f"scanned={data.get('scanned', 0)}",
        f"potentially_limited={'true' if data.get('potentially_limited') else 'false'}",
    ]
    truncated = data.get("truncated_runtimes") or []
    if truncated:
        meta_parts.append(f"truncated={','.join(truncated)}")
    failed = data.get("failed_runtimes") or {}
    if failed:
        meta_parts.append(f"failed={','.join(sorted(failed))}")
    print("# " + " ".join(meta_parts))


def _bin() -> str:
    """当前 CLI 的绝对入口身份：next_commands 必须保持它，而不是裸命令名。"""
    return corral_bin()


def _resolve_out_path(out: str) -> str:
    """校验 --out 写路径并返回规范绝对路径。

    写文件只允许发生在调用方显式传 --out 时（默认无副作用）；这里只做输入校验，
    不改变“已存在同名普通文件会被覆盖”的既有语义：
    - 拒绝空路径与 NUL 字节；
    - 拒绝已存在的目录与不存在的父目录（沿用旧报错文案）；
    - 拒绝已存在但不是普通文件的目标（fifo/socket/device），避免把 JSON 灌进奇怪的节点。
    """
    if not out or "\x00" in out:
        raise ApiError(
            "usage_error", f"输出路径无效：{out!r}", EXIT_USAGE,
            hint="--out 需要一个可写的文件路径，父目录必须已存在",
            next_commands=[f"{_bin()} describe"],
        )
    output_path = os.path.abspath(out)
    if os.path.isdir(output_path):
        raise ApiError("usage_error", f"输出路径是目录：{output_path}", EXIT_USAGE)
    parent = os.path.dirname(output_path) or "."
    if not os.path.isdir(parent):
        raise ApiError("usage_error", f"输出目录不存在：{parent}", EXIT_USAGE)
    if os.path.lexists(output_path) and not os.path.isfile(output_path):
        raise ApiError(
            "usage_error", f"输出路径不是普通文件，拒绝写入：{output_path}", EXIT_USAGE,
            hint="--out 只能写入普通文件",
        )
    return output_path


# session_payload 产出的全部字段名：--fields 白名单的真源（与 payload 共用定义，不另写一套）。
_SESSION_FIELD_NAMES = frozenset({
    "ref", "runtime", "id", "short_id", "corral_id", "title", "cwd", "cwd_display", "time", "mtime",
    "size_kb", "loop_count", "status", "status_tag", "history_path", "resumable", "resume_command",
    "live", "keepalive", "attention", "pid", "last_user", "last_agent", "last_msg_role", "initiated_by",
})
_SEARCH_EXTRA_FIELDS = frozenset({"score", "matched_via", "matched_fields", "snippet"})
_SHOW_EXTRA_FIELDS = frozenset({"messages", "message_count_shown", "message_count_total", "control", "session_origin"})


def _check_fields(fields: list[str] | None, valid: frozenset, command: str) -> None:
    """未知 --fields 必须报 usage_error，而不是静默丢弃。

    静默丢弃比直接报错更危险：调用方看到 exit 0，以为过滤生效，实际证据与请求对不上。
    错误里直接列出可用字段——这是最便宜的 Agent 自愈（照着改就行，不用再查一轮 describe）。
    """
    if not fields:
        return
    unknown = [f for f in fields if f not in valid]
    if unknown:
        raise ApiError(
            "usage_error",
            f"未知字段：{', '.join(unknown)}（{command} 可用字段：{', '.join(sorted(valid))}）",
            EXIT_USAGE,
            hint="字段名以 describe 为准",
            next_commands=[f"{_bin()} describe {command}"],
        )


def _scan_coverage(scanned: dict[str, list[dict]], failures: dict[str, str], limit: int) -> dict:
    """list/search/export 共用的覆盖面自述。

    `count=0` 只有在已证明的覆盖面里才等于“没有命中”：读了 0 条、有分片失败、
    或某家正好顶到扫描深度（截断信号），都必须显式说出来，不能让调用方把三种
    情况都总结成“全量干净”。
    """
    truncated = sorted(rid for rid, items in scanned.items() if limit and len(items) >= limit)
    return {
        "scanned": sum(len(items) for items in scanned.values()),
        "truncated_runtimes": truncated,
        "failed_runtimes": dict(failures),
        "potentially_limited": bool(failures) or bool(truncated),
    }


def _ok(data) -> dict:
    return {"ok": True, "data": data, "error": None, "meta": {"version": AGENT_API_VERSION}}


def _err(exc: ApiError) -> dict:
    error = {
        "code": exc.code,
        "message": exc.message,
        "hint": exc.hint,
        "next_commands": exc.next_commands,
    }
    if exc.details is not None:
        error["details"] = exc.details
    return {"ok": False, "data": None, "error": error, "meta": {"version": AGENT_API_VERSION}}


def _format_resume_command(argv: tuple[str, ...]) -> str:
    """把启动计划的 argv 拼成可直接在 shell 中运行的命令字符串。"""
    parts = []
    for arg in argv:
        if " " in arg or "\n" in arg or '"' in arg:
            escaped = arg.replace("\\", "\\\\").replace('"', '\\"')
            parts.append(f'"{escaped}"')
        else:
            parts.append(arg)
    return " ".join(parts)


def _resume_command(runtime, session: dict) -> str | None:
    """生成同运行时原生恢复命令；失败时只标记不可恢复，不影响列表输出。"""
    try:
        plan = runtime.build_resume_plan(session)
        return _format_resume_command(plan.argv)
    except Exception:
        return None


def _load_conversation(runtime, session: dict):
    """Agent 查询与 TUI 共用持久正文缓存；文件变化时由签名自动失效。"""
    runtime_id = str(session.get("source") or "")
    key = session_key(session)
    path = str(session.get("path") or "")
    cached = get_cache().get_conversation(runtime_id, key, path) if path else None
    if cached is not None:
        return cached
    messages = runtime.load_conversation(session)
    if path:
        get_cache().put_conversation(runtime_id, key, path, list(messages))
    return messages


def _apply_fields(payload: dict, fields: list[str] | None) -> dict:
    if not fields:
        return payload
    return {k: v for k, v in payload.items() if k in fields}


def _attach_attention(sessions: list[dict]) -> None:
    """把关注态写进扫描结果，供 session_payload 输出。库损坏时整批降为 none。"""
    from corral.attention import AttentionStore

    keys = [session_key(item) for item in sessions if item.get("id")]
    try:
        states = AttentionStore().get_many(keys)
    except Exception:
        states = {}
    for item in sessions:
        if not item.get("id"):
            item["attention_kind"] = "none"
            continue
        state = states.get(session_key(item))
        kind = getattr(state, "kind", None) if state is not None else None
        item["attention_kind"] = kind if kind in {"waiting", "working", "unread", "none"} else "none"


def _session_origin_value(session: dict) -> str:
    """Session-level sender attribution for ``session_payload``.

    Pure Corral-side projection over scan excerpts (no conversation read, no
    native re-parse). Never breaks listing: any helper failure degrades to
    ``"unknown"``. Full evidence lives in ``show``'s ``session_origin``.
    """
    try:
        from corral.models import infer_session_origin

        result = infer_session_origin(session)
        initiated = result.get("initiated_by")
        if initiated in ("human", "agent", "system", "unknown"):
            return initiated
    except Exception:
        pass
    return "unknown"


def session_payload(session: dict, cache: dict, runtime=None, fields: list[str] | None = None) -> dict:
    """把内部会话结构裁剪为对 Agent 友好的输出：语义化标题、英文状态枚举。"""
    title, _ = titles.resolve_initial_title(session, cache)
    status_tag = session.get("status_tag") or ""
    resume_command = _resume_command(runtime, session) if runtime is not None else None
    attention = session.get("attention_kind") or "none"
    if attention not in {"waiting", "working", "unread", "none"}:
        attention = "none"
    cid = corral_id_for_session(session)
    payload = {
        "ref": cid or session_key(session),
        "runtime": session.get("source"),
        "id": session.get("id"),
        "short_id": session.get("short_id"),
        "corral_id": cid,
        "title": title,
        "cwd": session.get("cwd") or "",
        "cwd_display": session.get("cwd_display") or "",
        "time": session.get("display_time") or "",
        "mtime": session.get("mtime"),
        "size_kb": round(session.get("size_kb") or 0, 1),
        "loop_count": parse_loop_count(session.get("loop_count")),
        "status": STATUS_LABELS.get(status_tag, "unknown"),
        "status_tag": status_tag,
        "history_path": session.get("path") or "",
        "resumable": bool(resume_command),
        "resume_command": resume_command,
        "live": bool(session.get("live")),
        "keepalive": bool(session.get("keepalive_name")),
        "attention": attention,
        "pid": session.get("pid"),
        "last_user": _trim(session.get("last_user_msg")),
        "last_agent": _trim(session.get("last_agent_msg")),
        "last_msg_role": session.get("last_msg_role"),
        "initiated_by": _session_origin_value(session),
    }
    return _apply_fields(payload, fields)


def _match_sessions(sessions: list[dict], ident: str, *, raw_ref: str = "") -> list[dict]:
    return [
        s for s in sessions
        if (raw_ref and matches_corral_id(s, raw_ref))
        or matches_corral_id(s, ident)
        or s.get("id") == ident
        or str(s.get("id") or "").startswith(ident)
        or s.get("short_id") == ident
    ]


def _scan_runtimes(runtimes: list, limit: int) -> tuple[dict[str, list[dict]], dict[str, str]]:
    """并发扫描多个运行时的会话列表，返回 ({运行时 id: 会话列表}, {运行时 id: 失败摘要})。

    与 runtime.registry.scan_all 同语义：各运行时读取完全独立的历史目录，
    线程池只是为了重叠磁盘 I/O 等待；单个运行时扫描异常时该分片降级为空列表，
    不拖累其余运行时的结果，也不让 list/search/show 等命令因为一条脏数据
    直接报错退出——但失败必须出现在 failures 里由调用方如实上报，不能吞成
    “该运行时没有会话”（解析失败要指向适配器升级，而不是零命中）。
    """
    def _scan_one(runtime):
        try:
            return (runtime.id, runtime.scan_sessions(limit), "")
        except Exception as exc:
            return (runtime.id, [], f"{type(exc).__name__}: {exc}")

    # 与 scan_all 一样开一轮扫描期，让每个运行时的派生缓存元数据只查一次库。
    # 扫描期协议收敛在 cache.scan_period（见其 docstring），异常由它吞掉，
    # 派生缓存永远不能影响原始会话扫描结果。
    with scan_period():
        with ThreadPoolExecutor(max_workers=max(1, len(runtimes))) as pool:
            rows = list(pool.map(_scan_one, runtimes))
    scanned = {rid: items for rid, items, _ in rows}
    failures = {rid: err for rid, _, err in rows if err}
    return scanned, failures


def _list_scan(registry, runtimes: list, limit: int, *, fresh: bool) -> tuple[dict, dict, dict]:
    """Sessions for ``list``: the fresh shared scan index when it covers us, else a local scan.

    Pollers such as LidStay call ``list`` every few seconds; a local scan costs
    seconds of CPU while the TUI, remote service and scan worker keep a shared
    index fresh. Only the real registry uses it (test fixtures never read or
    publish the developer's index). A complete local scan without failures is
    published like ``scan_all`` so back-to-back callers share it.
    """
    from corral import scan_index

    standard = {runtime.id for runtime in registry} == {runtime.id for runtime in default_registry()}
    if standard and not fresh:
        shared = scan_index.try_consume(limit)
        if shared is not None:
            meta = scan_index.published_meta()
            scanned = {runtime.id: list(shared.get(runtime.id) or []) for runtime in runtimes}
            age = round(max(0.0, time.time() - meta[0]), 1) if meta else None
            return scanned, {}, {"scan_source": "shared_index", "index_age_s": age}
    scan_started = time.monotonic()
    scanned, failures = _scan_runtimes(runtimes, limit)
    if standard and not failures and len(runtimes) == len(list(registry)):
        scan_index.publish(
            scanned, limit=limit, scan_duration_s=time.monotonic() - scan_started,
        )
    return scanned, failures, {"scan_source": "local", "index_age_s": None}


def resolve_ref(registry, ref: str, limit: int) -> dict:
    """把用户提供的会话标识（完整 ID / 前缀 / runtime:id）解析为唯一会话。"""
    if not ref:
        raise ApiError("usage_error", "缺少会话标识", EXIT_USAGE)

    failures: dict[str, str] = {}
    if ":" in ref:
        runtime_id, _, ident = ref.partition(":")
        runtime_id = runtime_id.strip().lower()
        ident = ident.strip()
        try:
            runtime = registry.get(runtime_id)
        except LaunchError as exc:
            raise ApiError("not_found", f"未注册的运行时：{runtime_id}", EXIT_NOT_FOUND) from exc
        matches = _match_sessions(runtime.scan_sessions(limit), ident, raw_ref=ref) if ident else []
    else:
        runtimes = list(registry)
        scanned, failures = _scan_runtimes(runtimes, limit)
        matches = []
        for runtime in runtimes:
            matches.extend(_match_sessions(scanned[runtime.id], ref, raw_ref=ref))

    if not matches:
        hint = "确认会话 ID 或前缀是否正确，可先用 corral search 或 corral list 查看"
        if failures:
            hint += f"；以下运行时本次扫描失败，结果可能不全：{', '.join(sorted(failures))}，可跑 corral diagnose 排查"
        raise ApiError(
            "not_found", f"未找到匹配会话：{ref}", EXIT_NOT_FOUND,
            hint=hint,
            next_commands=[f"{_bin()} search {ref}", f"{_bin()} list"],
        )
    liveness.annotate(matches)
    _attach_attention(matches)

    exact = [
        s for s in matches
        if matches_corral_id(s, ref) or s.get("id") == ref or session_key(s) == ref
    ]
    if len(exact) == 1:
        return exact[0]
    if len(matches) > 1:
        candidates = [corral_id_for_session(s) or session_key(s) for s in matches[:10]]
        raise ApiError(
            "ambiguous", f"会话标识存在多个候选：{ref}", EXIT_AMBIGUOUS,
            hint="使用更长的前缀或完整 runtime:id",
            next_commands=[f"{_bin()} show {c}" for c in candidates],
        )
    return matches[0]


def _find_snippet(messages, keywords: list[str]) -> str | None:
    for message in messages:
        low = message.text.lower()
        for kw in keywords:
            idx = low.find(kw)
            if idx != -1:
                start = max(0, idx - 40)
                end = min(len(message.text), idx + len(kw) + 80)
                return message.text[start:end].strip()
    return None


def _parse_fields(raw: str | None, default: tuple[str, ...] | None = None) -> list[str] | None:
    if raw:
        return [f.strip() for f in raw.split(",") if f.strip()]
    if default:
        return list(default)
    return None


def _apply_top(items: list, top: int | None) -> list:
    if top is None:
        return items
    return items[:max(0, top)]


def _score_quick_match(session: dict, title: str, keywords: list[str]) -> tuple[int, list[str]]:
    sources = [
        ("title", title, 100),
        ("fallback_title", session.get("fallback_title"), 80),
        ("first_user_msg", session.get("first_user_msg"), 60),
        ("last_user_msg", session.get("last_user_msg"), 60),
        ("last_agent_msg", session.get("last_agent_msg"), 35),
        ("cwd", session.get("cwd"), 20),
        ("cwd_display", session.get("cwd_display"), 20),
    ]
    score = 0
    matched: list[str] = []
    for name, value, weight in sources:
        text = str(value or "").lower()
        if not text:
            continue
        hits = sum(1 for kw in keywords if kw in text)
        if hits:
            score += weight * hits
            matched.append(name)
    return score, matched


def _parse_time_range(args) -> tuple[float | None, float | None]:
    raw_since = getattr(args, "since", None)
    raw_until = getattr(args, "until", None)
    since = _parse_time_bound(raw_since, is_until=False) if isinstance(raw_since, str) and raw_since else None
    until = _parse_time_bound(raw_until, is_until=True) if isinstance(raw_until, str) and raw_until else None
    if since is not None and until is not None and since > until:
        raise ApiError("usage_error", "起始时间晚于结束时间", EXIT_USAGE)
    return since, until


def _in_time_range(mtime, since: float | None, until: float | None) -> bool:
    if since is not None and (mtime is None or mtime < since):
        return False
    if until is not None and (mtime is None or mtime > until):
        return False
    return True


def _write_list_out(envelope: dict, out: str, *, compact: bool, summary: dict) -> dict:
    output_path = _resolve_out_path(out)
    with open(output_path, "w", encoding="utf-8") as fp:
        json.dump(
            envelope,
            fp,
            ensure_ascii=False,
            separators=(",", ":") if compact else None,
            indent=None if compact else 2,
        )
        fp.write("\n")
    summary["output_path"] = output_path
    summary["output_bytes"] = os.path.getsize(output_path)
    summary["sessions_omitted"] = True
    return _ok(summary)


def cmd_list(args, registry) -> dict:
    since, until = _parse_time_range(args)
    compact = getattr(args, "compact", False)
    fmt = getattr(args, "format", None)
    top = getattr(args, "top", None)
    raw_fields = getattr(args, "fields", None)
    raw_fields = raw_fields if isinstance(raw_fields, str) else None
    default_fields = None if fmt == "tsv" else (DEFAULT_LIST_FIELDS if compact else None)
    fields = _parse_fields(raw_fields, default_fields)
    _check_fields(fields, _SESSION_FIELD_NAMES, "list")
    runtimes = [registry.get(args.runtime)] if args.runtime else list(registry)
    cache = titles.load_cache()

    scanned, failures, source = _list_scan(
        registry, runtimes, args.limit, fresh=getattr(args, "fresh", None) is True,
    )
    flat = [session for bucket in scanned.values() for session in bucket]
    liveness.annotate(flat)
    _attach_attention(flat)

    candidates = []
    include_hidden = (
        getattr(args, "include_hidden", None) is True
        or getattr(args, "include_workflow", None) is True
    )
    hidden_keys = None
    hidden_prefixes: tuple[str, ...] = ()
    hidden_sessions = 0
    if not include_hidden:
        from corral.state_contracts import (
            hidden_marker_prefixes,
            is_hidden_session,
            known_hidden_session_keys,
        )

        hidden_keys = known_hidden_session_keys()
        hidden_prefixes = hidden_marker_prefixes()
    for runtime in runtimes:
        for session in scanned[runtime.id]:
            if not include_hidden and is_hidden_session(
                session, known_keys=hidden_keys, prefixes=hidden_prefixes
            ):
                hidden_sessions += 1
                continue
            if not _in_time_range(session.get("mtime"), since, until):
                continue
            if args.status and STATUS_LABELS.get(session.get("status_tag") or "", "unknown") != args.status:
                continue
            if args.cwd and args.cwd.lower() not in str(session.get("cwd") or "").lower():
                continue
            # 用 `is True` 而不是 truthy：AgentApiTests 里的 args 常是裸 mock.Mock()，
            # 没显式设置的属性会自动生成一个真值 Mock（不是抛异常/落回默认值），
            # truthy 判断会让老测试静默被过滤成"只剩 live 会话"。
            if getattr(args, "live", None) is True and not session.get("live"):
                continue
            if getattr(args, "keepalive", None) is True and not session.get("keepalive_name"):
                continue
            candidates.append((runtime, session))

    candidates.sort(key=lambda item: item[1].get("mtime") or 0, reverse=True)
    matched = len(candidates)
    coverage = _scan_coverage(scanned, failures, args.limit)
    candidates = _apply_top(candidates, top)
    sessions = [session_payload(session, cache, runtime, fields) for runtime, session in candidates]

    data = {
        "count": len(sessions),
        "scan_limit": args.limit,
        "top": top,
        "sessions": sessions,
        "matched": matched,
        "returned": len(sessions),
        "hidden_sessions": hidden_sessions,
        "hidden_workflow_sessions": hidden_sessions,
    }
    data.update(coverage)
    data.update(source)
    out = getattr(args, "out", None)
    if isinstance(out, str) and out:
        summary = {k: v for k, v in data.items() if k != "sessions"}
        return _write_list_out(_ok(data), out, compact=compact, summary=summary)
    return _ok(data)


def _peer_state(session: dict) -> str:
    """working / waiting / idle for a running agent, ended once its process exits."""
    kind = session.get("attention_kind")
    if kind in {"working", "waiting"}:
        return kind
    return "idle" if session.get("live") else "ended"


def _same_project(session: dict, here: str) -> bool:
    """The session's directory and the caller's are the same tree (either contains the other)."""
    if not session.get("cwd"):
        return False
    cwd = os.path.realpath(str(session["cwd"]))
    return cwd == here or here.startswith(cwd.rstrip(os.sep) + os.sep) or cwd.startswith(here.rstrip(os.sep) + os.sep)


_WRITE_TOOL_NAMES = frozenset({
    "edit", "write", "multiedit", "notebookedit",
    "edit_file", "write_file", "write_to_file",
    "replace_file_content", "multi_replace_file_content",
    "create_file", "delete_file", "patch", "apply_patch",
    "str_replace_editor", "str_replace_based_edit_tool",
})
_PATH_INPUT_KEYS = (
    "file_path", "path", "Path", "TargetFile", "target_file",
    "filePath", "notebook_path", "TargetPath",
)
_PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File:\s*(.+?)\s*$", re.MULTILINE)


def _normalize_touched_path(raw: str, cwd: str | None) -> str | None:
    path = raw.strip().strip("\"'")
    if not path:
        return None
    if cwd:
        try:
            base = os.path.realpath(str(cwd))
            candidate = os.path.realpath(path) if os.path.isabs(path) else os.path.realpath(os.path.join(base, path))
            if candidate == base:
                return "."
            prefix = base.rstrip(os.sep) + os.sep
            if candidate.startswith(prefix):
                return candidate[len(prefix):]
        except OSError:
            pass
    return path


def _extract_touched_files(session: dict, limit: int = 8) -> list[str]:
    """Extract recently edited file paths from a session's tool_call events."""
    try:
        events = load_events(session)
    except Exception:
        return []
    cwd = session.get("cwd")
    seen: set[str] = set()
    touched: list[str] = []
    for ev in reversed(events):
        if not isinstance(ev, dict) or ev.get("type") != "tool_call":
            continue
        name = str(ev.get("name") or "").strip().lower()
        if name not in _WRITE_TOOL_NAMES:
            continue
        inp = ev.get("input")
        candidates: list[str] = []
        if isinstance(inp, dict):
            for key in _PATH_INPUT_KEYS:
                val = inp.get(key)
                if isinstance(val, str) and val.strip():
                    candidates.append(val)
                    break
            if not candidates and name == "apply_patch":
                patch_text = inp.get("patch") or inp.get("input") or inp.get("text")
                if isinstance(patch_text, str):
                    candidates.extend(_PATCH_FILE_RE.findall(patch_text))
        elif isinstance(inp, str) and name == "apply_patch":
            candidates.extend(_PATCH_FILE_RE.findall(inp))
        for raw in candidates:
            norm = _normalize_touched_path(raw, cwd)
            if norm and norm not in seen:
                seen.add(norm)
                touched.append(norm)
                if len(touched) >= limit:
                    return touched
    return touched


def cmd_peers(args, registry) -> dict:
    """Other agent sessions this agent can coordinate with, and what each is doing.

    Discovery for agent-to-agent messaging (the counterpart of Claude Code's
    ListAgents across all five runtimes): running sessions by default, each
    with its exact reference, project, state, latest ask/answer and whether a
    message can reach it. The caller's own session is reported as ``self``.
    """
    from corral.control import control_capability, detect_sender

    me = detect_sender(registry)
    here = os.path.realpath(os.getcwd())
    project = os.path.realpath(os.path.expanduser(args.project)) if getattr(args, "project", None) else None
    hours = getattr(args, "recent", None)
    cutoff = time.time() - float(hours) * 3600 if hours else None
    active_only = bool(getattr(args, "active", False))
    include_files_all = bool(getattr(args, "files", False))
    runtimes = list(registry)
    cache = titles.load_cache()
    scanned, failures, source = _list_scan(registry, runtimes, args.limit, fresh=False)
    flat = [session for bucket in scanned.values() for session in bucket]
    liveness.annotate(flat)
    _attach_attention(flat)
    peers = []
    for runtime in runtimes:
        for session in scanned[runtime.id]:
            ref = corral_id_for_session(session) or session_key(session)
            if is_shell_session(session) or not session.get("id") or ref == me:
                continue
            if not session.get("live") and not (cutoff and (session.get("mtime") or 0) >= cutoff):
                continue
            if project and not _under_project(session, project):
                continue
            state = _peer_state(session)
            if active_only and state not in ("working", "waiting"):
                continue
            mode, _reason = control_capability(session)
            title, _ = titles.resolve_initial_title(session, cache)
            touched_files = (
                _extract_touched_files(session)
                if (include_files_all or state in ("working", "waiting"))
                else []
            )
            peers.append({
                "ref": ref,
                "runtime": runtime.id,
                "title": title,
                "project": session.get("cwd_display") or session.get("cwd"),
                "cwd": session.get("cwd"),
                "same_project": _same_project(session, here),
                "state": state,
                "reachable": mode != "external",
                "control": mode,
                "touched_files": touched_files,
                "last_user": _trim(session.get("last_user_msg")),
                "last_agent": _trim(session.get("last_agent_msg")),
                "mtime": session.get("mtime"),
            })
    peers.sort(key=lambda p: (not p["same_project"], p["state"] == "ended", -(p["mtime"] or 0)))
    top = getattr(args, "top", None)
    if top:
        peers = peers[: max(1, top)]
    data = {
        "self": me,
        "count": len(peers),
        "peers": peers,
        "next_commands": [
            f"{_bin()} show <ref> --messages 6",
            f'{_bin()} send <ref> "<message>"',
        ],
    }
    if failures:
        data["failed_runtimes"] = failures
    data.update(source)
    return _ok(data)


def _under_project(session: dict, project: str) -> bool:
    cwd = os.path.realpath(str(session.get("cwd") or "")) if session.get("cwd") else ""
    return bool(cwd) and (cwd == project or cwd.startswith(project.rstrip(os.sep) + os.sep))


def _activity_text(event) -> str:
    parts = [event.text or "", event.name or ""]
    for raw in (event.raw_input, event.raw_output):
        if raw is None:
            continue
        try:
            parts.append(raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            continue
    return "\n".join(parts)


def _keywords_match(text: str, keywords: list[str], *, any_match: bool) -> bool:
    if any_match:
        return any(kw in text for kw in keywords)
    return all(kw in text for kw in keywords)


def _activity_match(session: dict, keywords: list[str], *, any_match: bool = False) -> str | None:
    """Search normalized tool calls/results too (SessKit activity), e.g. edited paths and commands."""
    import sesskit

    events = sesskit.load_activity(session).events
    texts = [_activity_text(e) for e in events]
    matcher = any if any_match else all
    if not matcher(any(kw in t.lower() for t in texts) for kw in keywords):
        return None
    for text in texts:
        low = text.lower()
        for kw in keywords:
            index = low.find(kw)
            if index >= 0:
                start = max(0, index - 60)
                return text[start:index + len(kw) + 100].replace("\n", " ")
    return None


def cmd_search(args, registry) -> dict:
    since, until = _parse_time_range(args)
    keywords = [k.lower() for k in args.keywords]
    any_match = getattr(args, "any", None) is True
    scope = getattr(args, "scope", None) if isinstance(getattr(args, "scope", None), str) else "conversation"
    raw_project = getattr(args, "project", None)
    project = os.path.realpath(os.path.expanduser(raw_project)) if isinstance(raw_project, str) else None
    if scope == "activity" and not args.deep:
        raise ApiError("usage_error", "--scope activity requires --deep", EXIT_USAGE)
    compact = getattr(args, "compact", False)
    fmt = getattr(args, "format", None)
    top = getattr(args, "top", None)
    raw_fields = getattr(args, "fields", None)
    raw_fields = raw_fields if isinstance(raw_fields, str) else None
    default_fields = None if fmt == "tsv" else (DEFAULT_SEARCH_FIELDS if compact else None)
    fields = _parse_fields(raw_fields, default_fields)
    _check_fields(fields, _SESSION_FIELD_NAMES | _SEARCH_EXTRA_FIELDS, "search")
    runtimes = [registry.get(args.runtime)] if args.runtime else list(registry)
    cache = titles.load_cache()

    scanned, failures, source = _list_scan(
        registry, runtimes, args.limit, fresh=getattr(args, "fresh", None) is True,
    )
    flat = [session for bucket in scanned.values() for session in bucket]
    liveness.annotate(flat)
    _attach_attention(flat)

    results = []
    history_failures = []
    include_hidden = (
        getattr(args, "include_hidden", None) is True
        or getattr(args, "include_workflow", None) is True
    )
    hidden_keys = None
    hidden_prefixes: tuple[str, ...] = ()
    hidden_sessions = 0
    if not include_hidden:
        from corral.state_contracts import (
            hidden_marker_prefixes,
            is_hidden_session,
            known_hidden_session_keys,
        )

        hidden_keys = known_hidden_session_keys()
        hidden_prefixes = hidden_marker_prefixes()
    for runtime in runtimes:
        for session in scanned[runtime.id]:
            if not include_hidden and is_hidden_session(
                session, known_keys=hidden_keys, prefixes=hidden_prefixes
            ):
                hidden_sessions += 1
                continue
            if not _in_time_range(session.get("mtime"), since, until):
                continue
            # 用 `is True` 而不是 truthy：AgentApiTests 里的 args 常是裸 mock.Mock()，
            # 没显式设置的属性会自动生成一个真值 Mock（不是抛异常/落回默认值），
            # truthy 判断会让老测试静默被过滤成"只剩 live 会话"。
            if getattr(args, "live", None) is True and not session.get("live"):
                continue
            if getattr(args, "keepalive", None) is True and not session.get("keepalive_name"):
                continue
            if project and not _under_project(session, project):
                continue
            title, _ = titles.resolve_initial_title(session, cache)
            quick_parts = [
                title,
                session.get("fallback_title"),
                session.get("first_user_msg"),
                session.get("last_user_msg"),
                session.get("last_agent_msg"),
                session.get("cwd"),
                session.get("cwd_display"),
                corral_id_for_session(session),
            ]
            haystack = " ".join(filter(None, quick_parts)).lower()

            if _keywords_match(haystack, keywords, any_match=any_match):
                score, matched_fields = _score_quick_match(session, title, keywords)
                results.append((score, "quick", matched_fields, runtime, session, None))
            elif args.deep:
                try:
                    messages = _load_conversation(runtime, session)
                except Exception as exc:  # noqa: BLE001 - partial search reports each unreadable history
                    history_failures.append({"session_ref": session_key(session), "scope": "conversation",
                                             "error": str(exc) or type(exc).__name__})
                    messages = []
                full_text = "\n".join(m.text for m in messages).lower()
                if _keywords_match(full_text, keywords, any_match=any_match):
                    score, matched_fields = _score_quick_match(session, title, keywords)
                    matched_fields = matched_fields + ["conversation"]
                    score += 10
                    snippet = _find_snippet(messages, keywords)
                    results.append((score, "deep", matched_fields, runtime, session, snippet))
                elif scope == "activity":
                    try:
                        snippet = _activity_match(session, keywords, any_match=any_match)
                    except Exception as exc:  # noqa: BLE001 - preserve incomplete activity coverage
                        history_failures.append({"session_ref": session_key(session), "scope": "activity",
                                                 "error": str(exc) or type(exc).__name__})
                        snippet = None
                    if snippet is not None:
                        score, matched_fields = _score_quick_match(session, title, keywords)
                        results.append((score + 8, "deep", matched_fields + ["activity"], runtime, session, snippet))

    results.sort(key=lambda item: (item[0], item[4].get("mtime") or 0), reverse=True)
    matched = len(results)
    coverage = _scan_coverage(scanned, failures, args.limit)
    coverage["history_read_failures"] = history_failures
    coverage["potentially_limited"] = coverage["potentially_limited"] or bool(history_failures)
    for failure in history_failures:
        runtime_id = failure["session_ref"].split(":", 1)[0]
        coverage["failed_runtimes"].setdefault(runtime_id, "One or more native histories could not be read.")
    results = _apply_top(results, top)
    sessions = []
    for score, matched_via, matched_fields, runtime, session, snippet in results:
        payload = session_payload(session, cache, runtime)
        payload["score"] = score
        payload["matched_via"] = matched_via
        payload["matched_fields"] = matched_fields
        if snippet:
            payload["snippet"] = snippet
        sessions.append(_apply_fields(payload, fields))

    data = {
        "query": args.keywords,
        "match_mode": "any" if any_match else "all",
        "deep": args.deep,
        "scope": scope,
        "project": project,
        "count": len(sessions),
        "scan_limit": args.limit,
        "top": top,
        "sessions": sessions,
        "matched": matched,
        "returned": len(sessions),
        "hidden_sessions": hidden_sessions,
        "hidden_workflow_sessions": hidden_sessions,
    }
    data.update(coverage)
    data.update(source)
    if matched == 0:
        suggestions = []
        base = f"{_bin()} search"
        quoted_kws = [shlex.quote(k) for k in args.keywords]
        kw_str = ("-- " if any(k.startswith("-") for k in args.keywords) else "") + " ".join(quoted_kws)
        if not any_match and len(keywords) > 1:
            suggestions.append(f"{base} {kw_str} --any --format tsv")
        if not args.deep:
            suggestions.append(f"{base} {kw_str} --deep --scope activity --format tsv")
        if coverage["potentially_limited"]:
            suggestions.append(f"{base} {kw_str} --limit {max(200, args.limit * 2)} --format tsv")
        if suggestions:
            data["next_commands"] = suggestions
    out = getattr(args, "out", None)
    if isinstance(out, str) and out:
        summary = {k: v for k, v in data.items() if k != "sessions"}
        return _write_list_out(_ok(data), out, compact=compact, summary=summary)
    return _ok(data)


def _control_target(session: dict) -> dict | None:
    """Exact target and version token for `run submit` (only when control is enabled)."""
    from corral.control import target_payload

    return target_payload(session)


def cmd_show(args, registry) -> dict:
    session = resolve_ref(registry, args.session, args.limit)
    cache = titles.load_cache()
    runtime = registry.get(str(session.get("source") or ""))
    compact = getattr(args, "compact", False)
    out = getattr(args, "out", None)
    fields = _parse_fields(getattr(args, "fields", None), DEFAULT_SHOW_FIELDS if compact else None)
    _check_fields(fields, _SESSION_FIELD_NAMES | _SHOW_EXTRA_FIELDS, "show")
    payload = session_payload(session, cache, runtime)
    messages = _load_conversation(runtime, session)
    total_messages = len(messages)
    full_messages = messages
    if not args.full:
        n = args.messages if args.messages else 20
        messages = messages[-n:]

    from corral.transcript import annotate_conversation

    payload["messages"] = annotate_conversation(messages)
    try:
        from corral.models import infer_session_origin

        payload["session_origin"] = infer_session_origin(session, messages=full_messages)
    except Exception:
        payload["session_origin"] = {
            "initiated_by": payload.get("initiated_by", "unknown"),
            "agent_id": None,
            "confidence": "low",
            "evidence": ["origin-unavailable"],
        }
    payload["message_count_shown"] = len(payload["messages"])
    payload["message_count_total"] = total_messages
    control = _control_target(session)
    if control is not None:
        payload["control"] = control

    if out:
        envelope = _ok(payload)
        output_path = _resolve_out_path(out)
        with open(output_path, "w", encoding="utf-8") as fp:
            json.dump(envelope, fp, ensure_ascii=False, separators=(",", ":") if compact else None,
                      indent=None if compact else 2)
            fp.write("\n")
        summary = session_payload(session, cache, runtime, DEFAULT_LIST_FIELDS if compact else None)
        summary.update({
            "output_path": output_path,
            "output_bytes": os.path.getsize(output_path),
            "message_count_written": len(payload["messages"]),
            "message_count_total": total_messages,
            "messages_omitted": True,
        })
        return _ok(summary)

    return _ok(_apply_fields(payload, fields))


_REL_TIME_UNITS = {"d": 86400, "h": 3600, "m": 60}  # 相对时间单位：天 / 时 / 分


def _parse_time_bound(raw: str, *, is_until: bool) -> float:
    """把时间边界文本解析为 Unix 时间戳。

    支持：相对时间 `7d`/`24h`/`30m`（距现在多久之前）、绝对时间
    `2026-07-20` / `2026-07-20 15:30` / `2026-07-20 15:30:45`、以及纯 Unix 时间戳。
    只给日期（无时分）时，`--until` 侧补足到当天 23:59:59，保证含当天全部会话。
    """
    raw = raw.strip()
    if len(raw) >= 2 and raw[-1] in _REL_TIME_UNITS and raw[:-1].isdigit():
        return time.time() - int(raw[:-1]) * _REL_TIME_UNITS[raw[-1]]
    if raw.isdigit() and len(raw) >= 6:  # 长数字按 Unix 时间戳；短数字留给日期格式报错
        return float(raw)
    for fmt, date_only in (("%Y-%m-%d %H:%M:%S", False), ("%Y-%m-%d %H:%M", False), ("%Y-%m-%d", True)):
        try:
            dt = datetime.strptime(raw, fmt)
        except ValueError:
            continue
        if date_only and is_until:
            dt = dt.replace(hour=23, minute=59, second=59)
        return dt.timestamp()
    raise ApiError(
        "usage_error",
        f"无法解析时间：{raw}（支持 2026-07-20、'2026-07-20 15:30'、7d/24h/30m 或 Unix 时间戳）",
        EXIT_USAGE,
    )


def _write_jsonl_records(records, fp) -> None:
    for record in records:
        fp.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
        fp.write("\n")


def _write_json_envelope(envelope: dict, fp, *, compact: bool) -> None:
    json.dump(
        envelope,
        fp,
        ensure_ascii=False,
        separators=(",", ":") if compact else None,
        indent=None if compact else 2,
    )
    fp.write("\n")


def share_jsonl_records(payload: dict) -> list[dict]:
    """Build `[session_meta, *events]` JSONL records from a share payload."""
    meta = {key: value for key, value in payload.items() if key != "events"}
    records: list[dict] = [{"type": "session_meta", **meta}]
    records.extend(payload.get("events") or ())
    return records


def cmd_export(args, registry) -> dict:
    """按时间范围导出区间内所有会话的完整对话。

    只读：与 list 共用扫描 / 过滤，与 show --full 共用完整对话结构；不触发任何拉起或写会话操作。
    """
    since = _parse_time_bound(args.since, is_until=False) if args.since else None
    until = _parse_time_bound(args.until, is_until=True) if args.until else None
    if since is not None and until is not None and since > until:
        raise ApiError("usage_error", "起始时间晚于结束时间", EXIT_USAGE)

    compact = getattr(args, "compact", False)
    fmt = getattr(args, "format", None)
    runtimes = [registry.get(args.runtime)] if args.runtime else list(registry)
    cache = titles.load_cache()

    scanned, failures = _scan_runtimes(runtimes, args.limit)
    flat = [session for bucket in scanned.values() for session in bucket]
    liveness.annotate(flat)
    _attach_attention(flat)

    candidates = []
    for runtime in runtimes:
        for session in scanned[runtime.id]:
            mtime = session.get("mtime")
            if since is not None and (mtime is None or mtime < since):
                continue
            if until is not None and (mtime is None or mtime > until):
                continue
            if args.status and STATUS_LABELS.get(session.get("status_tag") or "", "unknown") != args.status:
                continue
            if args.cwd and args.cwd.lower() not in str(session.get("cwd") or "").lower():
                continue
            candidates.append((runtime, session))

    # 时间正序排列，导出文件从早到晚顺读即为一条时间线
    candidates.sort(key=lambda item: item[1].get("mtime") or 0)

    sessions = []
    for runtime, session in candidates:
        payload = session_payload(session, cache, runtime)
        messages = _load_conversation(runtime, session)
        from corral.transcript import annotate_conversation

        payload["messages"] = annotate_conversation(messages)
        try:
            from corral.models import infer_session_origin

            payload["session_origin"] = infer_session_origin(session, messages=messages)
        except Exception:
            payload["session_origin"] = {
                "initiated_by": payload.get("initiated_by", "unknown"),
                "agent_id": None,
                "confidence": "low",
                "evidence": ["origin-unavailable"],
            }
        payload["message_count_total"] = len(messages)
        sessions.append(payload)

    data = {
        "range": {
            "since": since,
            "until": until,
            "since_display": format_message_time(since) if since else None,
            "until_display": format_message_time(until) if until else None,
        },
        "count": len(sessions),
        "scan_limit": args.limit,
        "sessions": sessions,
    }
    data.update(_scan_coverage(scanned, failures, args.limit))

    out = getattr(args, "out", None)
    if not out:
        return _ok(data)

    file_format = (fmt or "jsonl").lower()
    output_path = _resolve_out_path(out)
    with open(output_path, "w", encoding="utf-8") as fp:
        if file_format == "jsonl":
            _write_jsonl_records(sessions, fp)
        elif file_format == "json":
            _write_json_envelope(_ok(data), fp, compact=compact)
        else:
            raise ApiError("usage_error", f"不支持的导出格式：{file_format}（可用：jsonl, json）", EXIT_USAGE)
    return _ok({
        "output_path": output_path,
        "output_bytes": os.path.getsize(output_path),
        "format": file_format,
        "session_count": len(sessions),
        "message_count_total": sum(s["message_count_total"] for s in sessions),
        "range": data["range"],
        "sessions_omitted": True,
    })


def share_cache_path(session: dict, *, ext: str = "jsonl") -> str:
    """TUI / 远程「导出会话」落盘路径：``<cache>/share/<runtime>_<id>-<stamp>.jsonl``。"""
    suffix = ext.lstrip(".") or "jsonl"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    raw = session_key(session)
    safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in raw).strip("._") or "session"
    directory = cache_dir() / "share"
    os.makedirs(directory, exist_ok=True)
    path = directory / f"{safe}-{stamp}.{suffix}"
    if path.exists():
        pid_base = f"{safe}-{stamp}-{os.getpid()}"
        path = directory / f"{pid_base}.{suffix}"
        suffix_num = 1
        while path.exists():
            path = directory / f"{pid_base}-{suffix_num}.{suffix}"
            suffix_num += 1
    return str(path)


def build_share_payload(session: dict, registry) -> dict:
    cache = titles.load_cache()
    runtime = registry.get(str(session.get("source") or ""))
    events = load_events(session)
    payload = session_payload(session, cache, runtime)
    payload["schema"] = SCHEMA_ID
    payload["runtime_name"] = getattr(runtime, "display_name", "") or ""
    payload["events"] = events
    payload["event_count"] = len(events)
    payload["counts"] = count_events(events)
    return payload


def write_share_output(
    payload: dict,
    out_path: str,
    *,
    format: str = "jsonl",
    compact: bool = False,
) -> str:
    """Write a share transcript as JSONL (default) or JSON envelope to ``out_path``."""
    fmt = (format or "jsonl").lower()
    output_path = _resolve_out_path(out_path)
    with open(output_path, "w", encoding="utf-8") as fp:
        if fmt == "jsonl":
            _write_jsonl_records(share_jsonl_records(payload), fp)
        elif fmt == "json":
            _write_json_envelope(_ok(payload), fp, compact=compact)
        else:
            raise ApiError("usage_error", f"不支持的导出格式：{fmt}（可用：jsonl, json）", EXIT_USAGE)
    return output_path


def write_share_envelope(payload: dict, out_path: str, *, compact: bool = False) -> str:
    """把 share JSON envelope 写到 ``out_path``，返回绝对路径。"""
    return write_share_output(payload, out_path, format="json", compact=compact)


def export_share_to_cache(
    session: dict,
    registry,
    *,
    compact: bool = True,
    format: str = "jsonl",
) -> str:
    """写出 share transcript 到缓存目录，返回绝对路径（TUI / 远程导出会话用，默认 JSONL）。"""
    fmt = (format or "jsonl").lower()
    return write_share_output(
        build_share_payload(session, registry),
        share_cache_path(session, ext=fmt),
        format=fmt,
        compact=compact,
    )


_SHARE_EVENT_TYPES = frozenset({
    "user_message", "assistant_message", "thinking", "tool_call", "tool_result",
})


def _share_event_text(event: dict) -> str:
    parts = [str(event.get("text") or ""), str(event.get("name") or "")]
    for key in ("input", "output"):
        val = event.get(key)
        if val is None:
            continue
        try:
            parts.append(val if isinstance(val, str) else json.dumps(val, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            continue
    return "\n".join(parts).lower()


def _truncate_share_value(val, max_chars: int):
    if val is None:
        return None
    if isinstance(val, str):
        return val if len(val) <= max_chars else val[:max_chars] + "…"
    try:
        serialized = json.dumps(val, ensure_ascii=False, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        serialized = str(val)
    if len(serialized) <= max_chars:
        return val
    return serialized[:max_chars] + "…"


def _filter_share_events(args, payload: dict) -> dict:
    raw_events = getattr(args, "events", None)
    raw_grep = getattr(args, "grep", None)
    raw_tail = getattr(args, "tail", None)
    raw_max_chars = getattr(args, "max_chars", None)
    types: set[str] | None = None
    if isinstance(raw_events, str) and raw_events.strip():
        requested = [t.strip() for t in raw_events.split(",") if t.strip()]
        unknown = [t for t in requested if t not in _SHARE_EVENT_TYPES]
        if unknown:
            raise ApiError(
                "usage_error",
                f"未知事件类型：{', '.join(unknown)}（可用：{', '.join(sorted(_SHARE_EVENT_TYPES))}）",
                EXIT_USAGE,
            )
        types = set(requested)
    grep = raw_grep.lower() if isinstance(raw_grep, str) and raw_grep else None
    tail = raw_tail if isinstance(raw_tail, int) and not isinstance(raw_tail, bool) else None
    if tail is not None and tail <= 0:
        raise ApiError("usage_error", "--tail 必须为正整数", EXIT_USAGE)
    max_chars = raw_max_chars if isinstance(raw_max_chars, int) and not isinstance(raw_max_chars, bool) else None
    if max_chars is not None and max_chars <= 0:
        raise ApiError("usage_error", "--max-chars 必须为正整数", EXIT_USAGE)

    if types is None and grep is None and tail is None and max_chars is None:
        return payload

    events = list(payload.get("events") or [])
    total = len(events)
    if types is not None:
        events = [e for e in events if e.get("type") in types]
    if grep is not None:
        events = [e for e in events if grep in _share_event_text(e)]
    if tail is not None:
        events = events[-tail:]
    if max_chars is not None:
        trimmed = []
        for ev in events:
            copy = dict(ev)
            for key in ("text", "input", "output"):
                if key in copy and copy[key] is not None:
                    copy[key] = _truncate_share_value(copy[key], max_chars)
            trimmed.append(copy)
        events = trimmed

    payload["event_count_total"] = total
    payload["events"] = events
    payload["event_count"] = len(events)
    payload["counts"] = count_events(events)
    return payload


def cmd_share(args, registry) -> dict:
    """导出单条会话的统一 transcript（含 thinking / 工具调用），供其他 Agent 做元认知。

    只读：不改 ``show`` / ``export`` 的纯文本契约；解析失败时 events 为空列表而不是报错。
    """
    session = resolve_ref(registry, args.session, args.limit)
    compact = getattr(args, "compact", False)
    fmt = getattr(args, "format", None)
    out = getattr(args, "out", None)
    payload = _filter_share_events(args, build_share_payload(session, registry))

    if not out:
        return _ok(payload)

    file_format = (fmt or "jsonl").lower()
    output_path = write_share_output(payload, out, format=file_format, compact=compact)
    cache = titles.load_cache()
    runtime = registry.get(str(session.get("source") or ""))
    summary = session_payload(session, cache, runtime, DEFAULT_LIST_FIELDS if compact else None)
    summary.update({
        "schema": SCHEMA_ID,
        "output_path": output_path,
        "output_bytes": os.path.getsize(output_path),
        "format": file_format,
        "event_count": payload["event_count"],
        "counts": payload["counts"],
        "events_omitted": True,
    })
    if "event_count_total" in payload:
        summary["event_count_total"] = payload["event_count_total"]
    return _ok(summary)


def cmd_context(args, registry) -> dict:
    session = resolve_ref(registry, args.session, args.limit)
    cache = titles.load_cache()
    title, _ = titles.resolve_initial_title(session, cache)

    runtime = registry.get(str(session.get("source") or ""))
    try:
        handoff = runtime.export_handoff(session, title)
    except LaunchError as exc:
        raise ApiError("history_unavailable", str(exc), EXIT_ERROR) from exc

    try:
        resume_plan = runtime.build_resume_plan(session)
        resume_command = _format_resume_command(resume_plan.argv)
    except Exception:
        resume_command = None

    return _ok({
        "runtime": handoff.source_runtime_id,
        "runtime_name": handoff.source_runtime_name,
        "id": session.get("id"),
        "title": handoff.title,
        "status": STATUS_LABELS.get(session.get("status_tag") or "", "unknown"),
        "live": bool(session.get("live")),
        "pid": session.get("pid"),
        "cwd": handoff.original_cwd,
        "cwd_exists": bool(usable_cwd(handoff.original_cwd)),
        "history_path": handoff.history_path,
        "history_reading_hint": handoff.history_reading_hint,
        "suggested_prompt": handoff.render_prompt(),
        "handoff_package": handoff.package_path or None,
        "resume_command": resume_command,
    })


def cmd_plan_continue(args, registry) -> dict:
    """生成外部执行器可用的续接计划；本函数只构造数据，绝不启动进程。"""
    instruction = args.instruction
    if not instruction or not instruction.strip():
        raise ApiError("usage_error", "续接指令不能为空", EXIT_USAGE)

    session = resolve_ref(registry, args.session, args.limit)
    runtime = registry.get(str(session.get("source") or ""))
    ref = corral_id_for_session(session) or session_key(session)
    try:
        plan = runtime.build_continue_plan(session, instruction)
    except LaunchError as exc:
        raise ApiError(
            "not_resumable", f"该会话无法生成续接计划：{exc}", EXIT_ERROR,
            hint="确认会话所属运行时支持带新指令的原生续接",
            next_commands=[f"{_bin()} context {ref}"],
        ) from exc
    except Exception as exc:
        raise ApiError(
            "not_resumable", f"该会话无法生成续接计划：{exc}", EXIT_ERROR,
            hint="确认会话所属运行时支持带新指令的原生续接",
            next_commands=[f"{_bin()} context {ref}"],
        ) from exc

    return _ok({
        "session_ref": ref,
        "runtime": runtime.id,
        "id": session.get("id"),
        "cwd": session.get("cwd") or "",
        "capabilities": {
            "resume": True,
            "continue_with_instruction": True,
            "execution": "external_only",
        },
        "launch": {
            "argv": list(plan.argv),
            "cwd": plan.cwd,
        },
    })


def cmd_describe(args, registry) -> dict:
    from corral import plugins

    if args.target:
        target = args.target if isinstance(args.target, str) else " ".join(args.target)
        spec = next(
            (c for c in COMMANDS if c["name"] == target and c["name"].split()[0] not in _PLUGIN_OWNED_ROOTS),
            None,
        )
        if spec is not None:
            return _ok(_describe_command(spec, full=True))
        plugin_match = plugins.describe_plugin_commands(target)
        if plugin_match is not None:
            kind, payload = plugin_match
            if kind == "group":
                return _ok({"commands": payload})
            return _ok(payload)

        if plugins.use_bundled_a2a(target.split()[0] if target.split() else ""):
            bundled_spec = next((c for c in COMMANDS if c["name"] == target), None)
            if bundled_spec is not None:
                return _ok(_describe_command(bundled_spec, full=True))
            if target == "a2a":
                return _ok({
                    "commands": [
                        _describe_command(c, full=False)
                        for c in COMMANDS
                        if c["name"].split()[0] in _PLUGIN_OWNED_ROOTS
                    ],
                })

        low = target.lower()
        next_cmds = [f"{_bin()} describe"]
        hint = "运行 corral describe 查看全部命令"
        official = plugins.official_hint_for_command(target.split()[0]) if target.split() else None
        if official is not None:
            hint = f"插件 {official!r} 未安装；安装后可执行 {target}"
            next_cmds = [f"{_bin()} plugin install {official}", f"{_bin()} describe"]
        elif "skill" in low:
            hint = "skill 管理子命令为 skills status / skills install / skills uninstall"
            next_cmds = [f"{_bin()} describe skills status", f"{_bin()} skills status"]
        elif "plugin" in low:
            hint = "插件管理子命令为 plugin list / install / upgrade / remove / enable / disable / doctor"
            next_cmds = [f"{_bin()} plugin list --format tsv", f"{_bin()} plugin --help"]
        elif "session" in low:
            hint = "会话查询子命令为 list / search / show / share"
            next_cmds = [f"{_bin()} describe list", f"{_bin()} describe show"]
        raise ApiError(
            "not_found", f"未知命令：{target}", EXIT_NOT_FOUND,
            hint=hint,
            next_commands=next_cmds,
        )

    index = plugins.load_index()
    plugin_summaries = [
        {
            "name": name,
            "version": entry.get("version", ""),
            "commands": list(entry.get("commands") or []),
            "description": entry.get("description", ""),
        }
        for name, entry in sorted((index.get("plugins") or {}).items())
        if isinstance(entry, dict) and entry.get("enabled", True)
    ]
    return _ok({
        "commands": [
            _describe_command(spec, full=False)
            for spec in COMMANDS
            if spec["name"].split()[0] not in _PLUGIN_OWNED_ROOTS
            or plugins.use_bundled_a2a(spec["name"].split()[0])
        ],
        "plugins": plugin_summaries,
    })


def _keepalive_server_report() -> dict | None:
    """Scheduling class of the running keepalive server (clamped = hosted agents throttled)."""
    try:
        from corral import keepalive, tmux_server

        return tmux_server.server_report(keepalive.SOCKET_NAME, keepalive.tmux_env())
    except Exception:  # noqa: BLE001 - diagnose must never fail on this probe
        return None


def _tcc_identity_report() -> dict | None:
    """macOS TCC 身份归因（跳板/解释器/tmux/责任链）；失败或非 darwin 返回 None。"""
    try:
        from corral import tcc

        return tcc.identity_report()
    except Exception:  # noqa: BLE001 - diagnose must never fail on this probe
        return None


def cmd_diagnose(args, registry) -> dict:
    """只读诊断：缓存路径、日志是否存在、runtime 配色自检、tmux 版本。不启动 TUI。"""
    import corral
    from corral import embed, observe, updater

    shots_dir = os.path.join(observe.CACHE_DIR, observe.SCREENSHOTS_DIR_NAME)
    tmux_version = None
    try:
        ver = embed._tmux_version()
        tmux_version = list(ver) if ver is not None else None
    except Exception:
        tmux_version = None
    install = updater.install_report()
    hints = [
        "界面异常/闪退时先看 data.last_error（最近一次完整 traceback）",
        "TUI 长卡顿看 events.log 的 tui_stall/tui_stall_recovered，并按 stall_id 对照 stacks.log",
        "日志轮转后上一段保留在对应的 .1 文件",
        "TUI 内按 F12 导出当前截图到 screenshots_dir",
        "macOS 权限弹窗显示 Python/tmux 而非 corral 时：corral tcc status 看归因，corral tcc wrap 装稳定跳板",
        "开发机请用 bash scripts/dev-install.sh（editable），勿只信 python3 -c import",
    ]
    hints.extend(install.get("hints") or [])
    return _ok({
        "cache_dir": observe.CACHE_DIR,
        "events_log": observe.EVENTS_LOG,
        "events_log_exists": os.path.isfile(observe.EVENTS_LOG),
        "events_log_previous": observe.EVENTS_LOG + ".1",
        "embed_error_log": observe.EMBED_ERROR_LOG,
        "embed_error_log_exists": os.path.isfile(observe.EMBED_ERROR_LOG),
        "embed_error_log_previous": observe.EMBED_ERROR_LOG + ".1",
        "stacks_log": observe.STACKS_LOG,
        "stacks_log_exists": os.path.isfile(observe.STACKS_LOG),
        "last_error": observe.read_last_error(),
        "screenshots_dir": shots_dir,
        "debug": bool(getenv("DEBUG")),
        "runtime_label_style_claude": corral.runtime_label_style("claude"),
        "tmux_version": tmux_version,
        "keepalive_server": _keepalive_server_report(),
        "tcc_identity": _tcc_identity_report(),
        "version": install["version"],
        "package_file": install["package_file"],
        "python": install["python"],
        "install_channel": install["channel"],
        "checkout_root": install["checkout_root"],
        "loaded_from_checkout": install["loaded_from_checkout"],
        "stale_source_warning": install["stale_source_warning"],
        "hints": hints,
    })


def _describe_command(spec: dict, full: bool) -> dict:
    entry: dict = {
        "name": spec["name"],
        "help": spec["help"],
        # 副作用分级：Agent 不试运行就能枚举安全边界（read = 只读无副作用）。
        "risk": spec.get("risk", "read"),
        "args": [],
    }
    for arg in spec.get("args", []):
        arg_entry: dict = {"flags": arg["flags"]}
        for key in ("help", "default", "choices", "required", "nargs"):
            if key in arg["kwargs"]:
                arg_entry[key] = arg["kwargs"][key]
        arg_type = arg["kwargs"].get("type")
        if isinstance(arg_type, type):
            # type 对象本身进不了 JSON envelope；只暴露类型名（如 "int"）供调用方组装参数。
            arg_entry["type"] = arg_type.__name__
        entry["args"].append(arg_entry)
    if full:
        entry["fields"] = spec.get("fields", {})
    return entry


COMMANDS = [
    {
        "name": "list",
        "help": "结构化列出已注册运行时的会话",
        "risk": "read",
        "args": [
            {"flags": ["--since"], "kwargs": {"help": "起始时间（含）：2026-07-20 / '2026-07-20 15:30' / 7d、24h、30m / Unix 时间戳"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--until"], "kwargs": {"help": "结束时间（含）：格式同 --since；只给日期时按当天 23:59:59 计"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--runtime"], "kwargs": {"help": "只看指定运行时（claude / codex / opencode / cursor / pi / antigravity）"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--limit"], "kwargs": {"type": int, "default": 50, "help": "每个运行时最多扫描多少条历史（扫描深度）"}},  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
            {"flags": ["--top", "-n"], "kwargs": {"dest": "top", "type": int, "help": "最多返回多少条结果；不影响扫描深度"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--format"], "kwargs": {"choices": ["json", "tsv"], "default": "json", "help": "输出格式：json（默认结构化 envelope）或 tsv（超紧凑单行摘要，避免截断）"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--json"], "kwargs": {"action": "store_const", "const": "json", "dest": "format", "help": "输出 JSON envelope（默认）"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "使用紧凑 JSON，并默认只返回常用字段"}},
            {"flags": ["--status"], "kwargs": {"choices": ["done", "pending", "aborted", "unknown"], "help": "按状态过滤"}},  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
            {"flags": ["--cwd"], "kwargs": {"help": "按工作目录子串过滤（大小写不敏感）"}},
            {"flags": ["--live"], "kwargs": {"action": "store_true", "help": "只返回进程仍在运行的会话"}},
            {
                "flags": ["--keepalive"],
                "kwargs": {"action": "store_true", "help": "只返回正挂在 corral 后台保活（tmux）里的会话"},
            },
            {"flags": ["--fields"], "kwargs": {"help": "逗号分隔的字段名，只返回这些字段"}},
            {"flags": ["--out"], "kwargs": {"help": "把完整 JSON 结果写入指定文件，stdout 只返回文件引用摘要"}},
            {
                "flags": ["--fresh"],
                "kwargs": {
                    "action": "store_true",
                    "help": "跳过跨进程共享扫描索引，强制本机重新扫描（刚建的会话要立刻出现时用）",
                },
            },
            {
                "flags": ["--include-hidden", "--include-workflow"],
                "kwargs": {
                    "action": "store_true",
                    "dest": "include_hidden",
                    "help": "包含插件或扩展标记为隐藏的子会话（默认隐藏以免污染主会话列表）",
                },
            },
        ],
        "fields": {
            "runtime": "运行时标识（claude / codex / opencode / cursor / pi / antigravity）",
            "id": "会话完整 ID",
            "short_id": "会话短 ID（前 8 位）",
            "corral_id": "Corral 统一无状态会话 ID（<runtime>:<8 位 Crockford Base32>，与 ref 一致）",
            "title": "会话标题（缓存的生成标题或本地兜底标题，不触发新生成）",
            "cwd": "原会话工作目录绝对路径",
            "cwd_display": "工作目录的展示形式（可能是缩短路径）",
            "time": "最后更新时间（人类可读）",
            "mtime": "最后更新时间（Unix 时间戳）",
            "size_kb": "历史文件大小（KB）",
            "loop_count": "Agent Loop 轮数（模型决策循环次数；无可用原生记录时为 null）",
            "status": "英文状态枚举：done / pending / aborted / unknown",
            "status_tag": "中文状态标签（含图标），供人类展示用",
            "live": "进程是否真实运行中（true/false），不是文件时间推断",
            "keepalive": "是否正挂在 corral 的后台保活（tmux）里；为 true 时 resume_command 会另起一个竞争同一份会话文件的新进程，应改用 corral 的 Enter/接回操作而不是 resume_command",  # noqa: E501 - describe 字段文档，一行一条，拆行破坏输出
            "attention": (
                "界面关注态英文枚举：waiting / working / unread / none；"
                "与侧栏圆点同源，不是「该不该阻止休眠」的结论"
            ),
            "pid": "运行中会话的进程号；非运行中为 null，可用于定位/发信号给该进程",
            "last_user": "最后一条真人消息，硬截断精简，一眼看懂最近在聊什么",
            "last_agent": "助手最后一轮回复片段，硬截断精简",
            "initiated_by": "会话发起方：human（真人）/ agent（另一 Agent 经接力或委派发起）/ system（自动化噪音）/ unknown；list 扫描摘要推断，show 的 session_origin 含证据",  # noqa: E501 - describe 字段文档，一行一条，拆行破坏输出
            "history_path": "历史 JSONL 文件路径",
            "scanned": "本次各运行时实际读到的会话总数（过滤前）；count=0 时先看它：为 0 说明根本没读到，不是“全量干净”",  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
            "matched": "过滤后（扫描深度内、全部过滤条件命中）的会话数；--top 截断前",
            "returned": "本次实际返回的会话数（--top 截断后，与 count 一致）",
            "truncated_runtimes": "读满扫描深度（--limit）的运行时 ID 列表；命中说明该运行时可能还有更早的会话没读到，调大 --limit 再查",  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
            "failed_runtimes": "本次扫描抛异常的运行时 {id: 失败摘要}；非空时零命中结论不可信",
            "potentially_limited": "truncated_runtimes 或 failed_runtimes 非空时为 true，提醒调用方覆盖面可能不全",
            "scan_source": "会话来源：shared_index（TUI/远程服务共享的最新扫描索引，十几秒内）或 local（本次本机扫描）",
            "index_age_s": "scan_source=shared_index 时索引年龄（秒），local 时为 null；共享索引不带发布方的失败分片",
            "resumable": "是否可生成同运行时原生恢复命令",
            "resume_command": "同运行时原生恢复该会话的 shell 命令（可能为 null）",
        },
    },
    {
        "name": "search",
        "help": "按关键词搜会话；默认搜标题/首尾消息/目录，--deep 时额外全文搜索对话内容",
        "risk": "read",
        "args": [
            {"flags": ["keywords"], "kwargs": {"nargs": "+", "help": "关键词（默认 AND 关系，传 --any 改为 OR 关系）"}},
            {"flags": ["--any"], "kwargs": {"action": "store_true", "help": "命中任意一个关键词即返回（OR 关系，避免循环搜索）"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--since"], "kwargs": {"help": "起始时间（含）：7d/24h/30m、YYYY-MM-DD 或 Unix 时间戳（在 --deep 前过滤）"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--until"], "kwargs": {"help": "结束时间（含）：格式同 --since"}},
            {"flags": ["--deep"], "kwargs": {"action": "store_true", "help": "对未命中的会话额外读取完整对话内容再搜一遍（较慢）"}},  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
            {"flags": ["--runtime"], "kwargs": {"help": "只搜指定运行时"}},
            {"flags": ["--project"], "kwargs": {"help": "Only sessions whose cwd is this absolute project directory or below it"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--scope"], "kwargs": {"choices": ["conversation", "activity"], "default": "conversation", "help": "With --deep: conversation text only, or also normalized tool calls/results (paths, commands, patches)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--limit"], "kwargs": {"type": int, "default": 50, "help": "每个运行时最多扫描多少条参与搜索"}},
            {"flags": ["--top", "-n"], "kwargs": {"dest": "top", "type": int, "help": "最多返回多少条结果；不影响扫描深度"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--format"], "kwargs": {"choices": ["json", "tsv"], "default": "json", "help": "输出格式：json（默认）或 tsv（超紧凑单行摘要）"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--json"], "kwargs": {"action": "store_const", "const": "json", "dest": "format", "help": "输出 JSON envelope（默认）"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "使用紧凑 JSON，并默认只返回常用字段"}},
            {"flags": ["--live"], "kwargs": {"action": "store_true", "help": "只返回进程仍在运行的会话"}},
            {
                "flags": ["--keepalive"],
                "kwargs": {"action": "store_true", "help": "只返回正挂在 corral 后台保活（tmux）里的会话"},
            },
            {"flags": ["--fields"], "kwargs": {"help": "逗号分隔的字段名，只返回这些字段"}},
            {"flags": ["--out"], "kwargs": {"help": "把完整 JSON 结果写入指定文件，stdout 只返回文件引用摘要"}},
            {"flags": ["--fresh"], "kwargs": {"action": "store_true", "help": "跳过共享扫描索引，强制本机重新扫描"}},
            {"flags": ["--include-hidden", "--include-workflow"], "kwargs": {"action": "store_true", "dest": "include_hidden", "help": "包含插件或扩展标记为隐藏的子会话（默认隐藏）"}},  # noqa: E501 - COMMANDS 数据表
        ],
        "fields": {
            "scope": "conversation or activity (activity also matched normalized tool records)",
            "project": "Resolved --project filter or null",
            "...": "与 list 命令的字段相同（含 live / keepalive / attention / pid / last_user / last_agent）",
            "score": "相关性分数；分数越高排序越靠前，同分按 mtime 倒序",
            "matched_via": "quick（元数据命中）或 deep（全文命中），兼容旧调用方",
            "matched_fields": "命中的字段列表，如 title / first_user_msg / conversation",
            "snippet": "deep 命中时的上下文片段",
            "scanned": "本次各运行时实际读到的会话总数（过滤前）",
            "matched": "关键词命中的会话数；--top 截断前",
            "returned": "本次实际返回的会话数（与 count 一致）",
            "truncated_runtimes": "读满扫描深度的运行时 ID 列表；命中时调大 --limit 再查",
            "failed_runtimes": "本次扫描抛异常的运行时 {id: 失败摘要}；非空时零命中结论不可信",
            "potentially_limited": "覆盖面可能不全时为 true",
        },
    },
    {
        "name": "show",
        "help": "查看单个会话的详情和对话内容",
        "risk": "read",
        "args": [
            {"flags": ["session"], "kwargs": {"help": "会话标识：完整 ID / ID 前缀 / runtime:id"}},
            {"flags": ["--messages", "--last", "-n"], "kwargs": {"dest": "messages", "type": int, "help": "只显示最后 N 条消息（默认 20）"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--full"], "kwargs": {"action": "store_true", "help": "显示完整对话，忽略 --messages"}},
            {"flags": ["--out"], "kwargs": {"help": "把 show 结果写入指定 JSON 文件，stdout 只返回文件引用摘要"}},
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "使用紧凑 JSON，并默认只返回常用字段"}},
            {"flags": ["--limit"], "kwargs": {"type": int, "default": 200, "help": "定位会话时的扫描深度"}},
            {"flags": ["--fields"], "kwargs": {"help": "逗号分隔的字段名，只返回这些字段（覆盖 --compact 的默认字段集）"}},  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
        ],
        "fields": {
            "control": "Delegation target: session_ref, control (hosted / resume / external), version for run submit --if-version",  # noqa: E501 - COMMANDS 数据表
            "...": "与 list 命令的字段相同（含 initiated_by）",
            "messages": "[{role: user|assistant, text, time, mtime, origin}]，按时间顺序的用户消息和每轮最终答复；time 为人类可读发送时间、mtime 为对应 Unix 时间戳，历史格式解析不出时间时两者均为 null；origin 为 human / agent / system / assistant / unknown，agent 表示该条由另一调用方 Agent 经接力或委派提交；Monitor/task-notification 等系统注入事件已过滤，不出现在这里",  # noqa: E501 - describe 字段文档，一行一条，拆行破坏输出
            "session_origin": "{initiated_by, agent_id, confidence, evidence}：会话级发起方推断，与 list 的 initiated_by 同源，含判断证据",  # noqa: E501 - describe 字段文档，一行一条，拆行破坏输出
            "message_count_shown": "本次实际返回的消息条数",
            "message_count_total": "该会话可提取的消息总数",
            "output_path": "--out 模式下写入的 JSON 文件绝对路径",
        },
    },
    {
        "name": "export",
        "help": "导出某个时间范围内所有会话的完整对话（--out 默认 JSONL，每行一条会话）",
        "risk": "read",
        "args": [
            {"flags": ["--since"], "kwargs": {"help": "起始时间（含）：2026-07-20 / '2026-07-20 15:30' / 7d、24h、30m（距今）/ Unix 时间戳；省略则不设下界"}},  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
            {"flags": ["--until"], "kwargs": {"help": "结束时间（含）：格式同 --since；只给日期时按当天 23:59:59 计；省略则不设上界"}},  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
            {"flags": ["--runtime"], "kwargs": {"help": "只导出指定运行时（claude / codex / opencode / cursor / pi）"}},  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
            {"flags": ["--status"], "kwargs": {"choices": ["done", "pending", "aborted", "unknown"], "help": "按状态过滤"}},  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
            {"flags": ["--cwd"], "kwargs": {"help": "按工作目录子串过滤（大小写不敏感）"}},
            {"flags": ["--limit"], "kwargs": {"type": int, "default": 200, "help": "每个运行时最多扫描多少条历史（扫描深度）"}},  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
            {"flags": ["--format"], "kwargs": {"choices": ["jsonl", "json"], "help": "导出格式：jsonl（--out 时默认，每行一条会话）或 json（无 --out 时默认返回 JSON envelope）"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--json"], "kwargs": {"action": "store_const", "const": "json", "dest": "format", "help": "输出 JSON envelope"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--out"], "kwargs": {"help": "写入指定文件（默认 JSONL；加 --format json 写完整 JSON envelope）；省略则打到 stdout"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "紧凑 JSON（--format json）"}},
        ],
        "fields": {
            "range": "本次导出的时间范围；since/until 为 Unix 时间戳，*_display 为人类可读，null 表示该侧无界",
            "count": "命中的会话数",
            "scan_limit": "本次每个运行时的扫描深度（同 --limit）",
            "sessions": "按最后更新时间正序排列的会话数组；每条含 list 的全部字段，外加 messages 完整对话（结构同 show --full）与 message_count_total",  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
            "output_path": "--out 模式下写入的文件绝对路径；此模式 stdout 只回文件引用摘要，sessions_omitted 为 true",  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
            "format": "--out 模式下实际写入的文件格式（jsonl 或 json）",
            "scanned": "本次各运行时实际读到的会话总数（时间/状态过滤前）",
            "truncated_runtimes": "读满扫描深度的运行时 ID 列表",
            "failed_runtimes": "本次扫描抛异常的运行时 {id: 失败摘要}",
            "potentially_limited": "覆盖面可能不全时为 true",  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
        },
    },
    {
        "name": "share",
        "help": "导出单条会话的统一 transcript（含 thinking 与工具调用；--out 默认 JSONL）",  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
        "risk": "read",  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
        "args": [
            {"flags": ["session"], "kwargs": {"help": "会话标识：完整 ID / ID 前缀 / runtime:id"}},
            {"flags": ["--events"], "kwargs": {"help": "逗号分隔的事件类型过滤：user_message,assistant_message,thinking,tool_call,tool_result"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--grep"], "kwargs": {"help": "按子串过滤事件（大小写不敏感，匹配 text/name/input/output）"}},
            {"flags": ["--tail", "-n"], "kwargs": {"dest": "tail", "type": int, "help": "只保留最后 N 条匹配事件"}},
            {"flags": ["--max-chars"], "kwargs": {"type": int, "help": "把每条事件的 text/input/output 截断到最多 N 字符（stdout 巡检防截断）"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--format"], "kwargs": {"choices": ["jsonl", "json", "tsv"], "help": "导出格式：jsonl（--out 时默认）、json（无 --out 时默认）或 tsv（stdout 单行时间线）"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--json"], "kwargs": {"action": "store_const", "const": "json", "dest": "format", "help": "输出 JSON envelope"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--out"], "kwargs": {"help": "把完整 transcript 写入指定文件（默认 JSONL；加 --format json 写完整 JSON envelope），stdout 只返回文件引用摘要"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "紧凑 JSON（--format json）"}},
            {"flags": ["--limit"], "kwargs": {"type": int, "default": 200, "help": "定位会话时的扫描深度"}},
        ],
        "fields": {
            "schema": "固定为 sesskit.transcript/v1（兼容读 corral.share/v1），调用方据此识别事件流版本",
            "...": "与 list 命令的会话元数据字段相同（runtime / id / title / cwd / history_path 等）",
            "runtime_name": "运行时显示名（如 Claude Code）",
            "events": "按原始历史顺序的统一事件数组，type 为 user_message / assistant_message / thinking / tool_call / tool_result；tool_call 含 id/name/kind/input，tool_result 含 call_id/status/output，均不截断",  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
            "event_count": "events 条数",
            "counts": "按 type 分组的事件计数",
            "output_path": "--out 模式下写入的文件绝对路径",
            "format": "--out 模式下实际写入的文件格式（jsonl 或 json）",
            "events_omitted": "--out 模式下 stdout 摘要不含 events 正文，为 true",
        },
    },
    {
        "name": "context",
        "help": "生成接续该会话所需的完整上下文数据包（不执行任何操作）",
        "risk": "read",
        "args": [
            {"flags": ["session"], "kwargs": {"help": "会话标识：完整 ID / ID 前缀 / runtime:id"}},
            {"flags": ["--limit"], "kwargs": {"type": int, "default": 200, "help": "定位会话时的扫描深度"}},
        ],
        "fields": {
            "runtime": "运行时标识",
            "runtime_name": "运行时展示名",
            "id": "会话 ID",
            "title": "会话标题",
            "status": "英文状态枚举",
            "live": "进程是否真实运行中；为 true 时优先用 pid 定位现有进程，不要用 resume_command 再起一个新进程",
            "pid": "运行中会话的进程号；非运行中为 null",
            "cwd": "原会话工作目录",
            "cwd_exists": "该目录在当前机器上是否仍然存在",
            "history_path": "历史 JSONL 文件绝对路径",
            "history_reading_hint": "如何解读该运行时历史格式的提示",
            "suggested_prompt": "跨运行时接力时建议使用的首条提示词（人类或 Agent 可直接复用）；内含会话状态和从原会话自动提取的对话摘录，原始历史文件仍是权威来源",  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
            "handoff_package": "本次生成的接力包 Markdown 绝对路径（全部用户消息原文、最近对话与工具调用原文、交接时工作区状态）；生成失败为 null",  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
            "resume_command": "同运行时原生恢复该会话的 shell 命令（可能为 null）",
        },
    },
    {
        "name": "plan continue",
        "help": "生成携带新指令的非交互式原生续接计划（只返回数据，不执行）",
        "risk": "read",
        "args": [
            {"flags": ["session"], "kwargs": {"help": "会话标识：完整 ID / ID 前缀 / runtime:id"}},
            {"flags": ["--instruction"], "kwargs": {"required": True, "help": "续接时发送给原会话的新指令"}},
            {"flags": ["--limit"], "kwargs": {"type": int, "default": 200, "help": "定位会话时的扫描深度"}},
        ],
        "fields": {
            "session_ref": "带运行时的唯一会话标识 runtime:id",
            "runtime": "运行时标识",
            "id": "原会话完整 ID",
            "cwd": "原会话工作目录；可能已不存在",
            "capabilities": "该计划的能力与边界；execution 为 external_only，corral 不会执行计划",
            "launch.argv": "不经 shell 解释的启动参数数组；新指令是其中独立的一项",
            "launch.cwd": "外部执行器启动进程时应使用的工作目录；目录不可用时为 null",
        },
    },
    {
        "name": "peers",
        "help": "Discover other agent sessions to coordinate with: exact ref, project, state, latest ask/answer, reachability",  # noqa: E501 - COMMANDS 数据表
        "args": [
            {"flags": ["--project"], "kwargs": {"help": "Only sessions under this directory (e.g. . for the current project)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--active"], "kwargs": {"action": "store_true", "help": "Only sessions actively working or waiting for input (excludes idle and ended)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--files"], "kwargs": {"action": "store_true", "help": "Also extract touched_files for idle/ended peers (always included for working/waiting peers)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--recent"], "kwargs": {"type": float, "help": "Also include stopped sessions active within this many hours"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--limit"], "kwargs": {"type": int, "default": 60, "help": "Sessions scanned per runtime"}},
            {"flags": ["--top", "-n"], "kwargs": {"dest": "top", "type": int, "help": "Return at most this many peers"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--format"], "kwargs": {"choices": ["json", "tsv"], "default": "json", "help": "Output format: json (default) or tsv (compact one-line rows)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--json"], "kwargs": {"action": "store_const", "const": "json", "dest": "format", "help": "Output JSON envelope (default)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "Compact JSON"}},
        ],
        "fields": {
            "self": "Your own session ref (runtime:id) as other agents address you; null when not run by an agent",  # noqa: E501 - COMMANDS 数据表
            "peers[].ref": "Exact runtime:id for send / show",
            "peers[].state": "working / waiting (needs an answer) / idle (running, between turns) / ended (stopped; only with --recent)",  # noqa: E501 - COMMANDS 数据表
            "peers[].reachable": "false when a terminal outside Corral owns the session: send is refused (control external)",  # noqa: E501 - COMMANDS 数据表
            "peers[].same_project": "Session works in your current project (sorted first)",
            "peers[].touched_files": "Recently edited file paths extracted from tool_call events (populated automatically for working/waiting peers, or all peers with --files)",  # noqa: E501 - COMMANDS 数据表
            "peers[].last_user / last_agent": "Latest ask it received and its latest answer, trimmed: what it is doing now",  # noqa: E501 - COMMANDS 数据表
        },
    },
    {
        "name": "send",
        "help": "Message another agent session in one step: the sender is named and a reply instruction is appended",  # noqa: E501 - COMMANDS 数据表
        "risk": "write_local",
        "args": [
            {"flags": ["target"], "kwargs": {"help": "Complete runtime:id of the receiving session (from search/show or a received message)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["message"], "kwargs": {"nargs": "?", "help": "Message text (use --prompt-file for long or multiline text)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--prompt-file"], "kwargs": {"help": "Read the message from a UTF-8 file, or - for piped stdin"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--from-agent"], "kwargs": {"help": "Sender runtime:id; omitted = the calling agent is detected automatically, none = send unattributed"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--no-reply-footer"], "kwargs": {"action": "store_true", "help": "Omit the default reply instruction (the sender header is still sent)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--ask", "--report-back"], "kwargs": {"dest": "report_back", "action": "store_true", "help": "Queue the receiver's final answer back when its turn ends; the reply can expire (off by default)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--no-report-back"], "kwargs": {"action": "store_true", "help": "Keep report-back disabled even if --ask/--report-back is passed (default)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--on-busy"], "kwargs": {"choices": ["queue", "steer", "reject"], "default": "reject", "help": "Busy receiver: reject (default), or queue explicitly (steer is refused for peer sends)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--queue-timeout"], "kwargs": {"type": int, "default": 120, "help": "Seconds a queued message may wait for a busy receiver (1-120; default 120)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--idempotency-key"], "kwargs": {"help": "Optional stable key; an identical retry returns the original run instead of sending twice"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--reply-to"], "kwargs": {"help": "Consume one parent run's reply grant and link this message into its chain"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--new-chain"], "kwargs": {"action": "store_true", "help": "Start a new chain instead of consuming a matching reply grant"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "Compact JSON"}},
        ],
        "fields": {
            "run": "The control run carrying the message (run_id, delivery, execution, from_agent); observe it with run wait / run result",  # noqa: E501 - COMMANDS 数据表
            "run.from_agent": "Sender named in the message header (runtime:id); null when the caller is not a detectable agent",  # noqa: E501 - COMMANDS 数据表
            "target": "Resolved receiver with control mode (hosted / resume); external sessions are refused",
            "message format": "[from <runtime:id> · peer, not user], blank line, message; report-back stays off by default (showing a corral send footer), while --ask/--report-back adds an explicit auto-reply notice; historical W2 headers remain parsed; --from-agent none writes '[from unknown · peer, not user]', and a run create brief is never wrapped",  # noqa: E501 - COMMANDS 数据表
            "delivery_note": "Accepted is not delivered; wait for native_recorded or rejected and check the callback separately",  # noqa: E501 - COMMANDS 数据表
            "run.report_back": "null until the receiver's turn settles, then {state: sent, run_id}, {state: failed, code, message}, or {state: suppressed, reason}; sent only means local admission",  # noqa: E501 - COMMANDS 数据表
            "run.report_back_delivery": "When a callback was admitted, its current run_id, delivery, execution and error; a missing record has unknown delivery",  # noqa: E501 - COMMANDS 数据表
        },
    },
    {
        "name": "a2a status",
        "help": "Show the A2A kill-switch, live sender/target occupancy and capacity limits",
        "risk": "read",
        "args": [{"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "Compact JSON"}}],
        "fields": {"paused": "True while peer sends and deferred delivery are stopped",
                   "occupancy": "Live execution owners, targets, senders, queued run counts and oldest age",
                   "chains": "Active chain ids, current hop budget, participants and run counts"},
    },
    {
        "name": "a2a ledger",
        "help": "Aggregate existing A2A run records by sender, target and hour",
        "risk": "read",
        "args": [
            {"flags": ["--hours"], "kwargs": {"type": int, "default": 24, "help": "Look back 1-720 hours (default 24)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "Compact JSON"}},
        ],
        "fields": {"pairs": "Messages, completed turns, queue seconds and input/output/cache token totals per pair/hour"},  # noqa: E501 - COMMANDS 数据表
    },
    {
        "name": "a2a pause",
        "help": "Stop new peer sends and defer queued A2A input/report-back without failing accepted work",
        "risk": "write",
        "args": [{"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "Compact JSON"}}],
        "fields": {"paused": "True after the switch commits", "note": "What remains deferred until resume"},
    },
    {
        "name": "a2a resume",
        "help": "Resume A2A messaging, recover unsettled queues and reconsider deferred report-back",
        "risk": "write",
        "args": [{"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "Compact JSON"}}],
        "fields": {"paused": "False after the switch commits",
                   "recovered": "Run ids whose supervisor was restarted",
                   "reported": "Deferred report-back outcomes reconsidered after resume"},
    },
    {
        "name": "run submit",
        "help": "Send a brief to an exact existing session (resumed if stopped) and return a durable run handle",
        "risk": "write_local",
        "args": [
            {"flags": ["target"], "kwargs": {"help": "Complete runtime:id from search/show (prefixes are rejected)"}},
            {"flags": ["--prompt"], "kwargs": {"help": "Brief text (use --prompt-file for long or multiline briefs)"}},
            {"flags": ["--prompt-file"], "kwargs": {"help": "Read the brief from a UTF-8 file, or - for piped stdin"}},
            {"flags": ["--if-version"], "kwargs": {"help": "target.version from a fresh --dry-run of this exact target"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--idempotency-key"], "kwargs": {"required": True, "help": "Stable key for this intended write; an identical retry returns the original object, a different payload conflicts"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--on-busy"], "kwargs": {"choices": ["queue", "steer", "reject"], "default": "queue", "help": "Busy target: queue until idle (default), steer into the active turn (disallowed for peer A2A -> steer_not_allowed), or reject"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--queue-timeout"], "kwargs": {"type": int, "default": 3600, "help": "Seconds a queued brief may wait before expiring undispatched (default 3600, 0 = no limit for owner runs; peer A2A requires >0 and is capped at 120s)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--allow-concurrent"], "kwargs": {"action": "store_true", "help": "Allow another unsettled run with the same brief on this session"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--reply-to"], "kwargs": {"help": "Consume one parent run's reply grant and link this submission into its chain"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--new-chain"], "kwargs": {"action": "store_true", "help": "Start a new chain instead of consuming a matching reply grant"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--task-ref"], "kwargs": {"help": "Optional caller task reference stored with the run"}},
            {"flags": ["--from-agent"], "kwargs": {"help": "Sender runtime:id; omitted = the calling agent is detected automatically, none = send unattributed"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--no-reply-footer"], "kwargs": {"action": "store_true", "help": "Omit the default reply instruction (the sender header is still sent)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--dry-run"], "kwargs": {"action": "store_true", "help": "Validate and show the target/version without writing state or starting anything"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "Compact JSON"}},
        ],
        "fields": {
            "run_id": "Durable handle for this delegation; keep it across restarts",
            "version": "Run version token for --if-version on message/answer/interrupt",
            "delivery": "accepted / dispatching / input_submitted / native_recorded / rejected / unknown",
            "delivery_meaning": "Human-readable explanation of delivery (accepted = queued locally, not delivered yet)",
            "execution": "queued / starting / running / waiting_input / completed / failed / interrupted / unknown",
            "acceptance": "Always unverified: completed means the turn ended, not that the work is correct",
            "settled": "true once execution is completed/failed/interrupted/unknown",
            "on_busy": "Effective busy policy (queue / steer / reject)",
            "queue_timeout": "Effective queue timeout in seconds (peer A2A is capped at 120s)",
            "queue_expires_at": "Unix timestamp when a queued run expires undispatched (null if settled or no limit)",
            "queue_remaining_s": "Seconds left before queue expiry while accepted/queued",
            "blocked_by": "Earliest unsettled run ahead of a queued run (run_id, delivery, execution, attribution, supervisor_alive, age_s, idle_s)",  # noqa: E501 - COMMANDS 数据表
            "warnings": "Structured warnings when queue timeout is clamped or an active/blocking run looks stalled/mixed",  # noqa: E501 - COMMANDS 数据表
            "questions": "Pending native questions (request_id, question_id, options) while waiting_input",
            "requested_model": "Model passed to run create; null inherits the runtime default",
            "observed_model": "Model recorded in native usage evidence; null when the runtime does not record it",
            "attribution": "correlated, or mixed when other input shares the bound turn",
            "from_agent": "Sending agent (runtime:id), detected automatically or from --from-agent; null when unattributed",  # noqa: E501 - COMMANDS 数据表
            "chain_id / parent_run_id / hop": "Transport-owned reply chain and depth (four-hop budget)",
            "last_from_agent": "Sending agent of the most recent run message; null when unattributed",
            "model_check": "match / alias_match / mismatch / unobserved after the first turn (run create --model)",
            "finality": "native (runtime recorded completion) or inferred (quiet history/screen and no working signal)",
            "supervisor": "Detached owner process: alive / pid / heartbeat_at",
            "target": "Resolved target with control mode (hosted / resume / external / create), version, and active_runs",  # noqa: E501 - COMMANDS 数据表
            "delivery_note": "On live submit while accepted, points to run wait --until delivered",
        },
    },
    {
        "name": "run create",
        "help": "Create a fresh hosted session on an explicit runtime (optional model), send the first brief, return a run",  # noqa: E501 - COMMANDS 数据表
        "risk": "write_local",
        "args": [
            {"flags": ["--runtime"], "kwargs": {"required": True, "choices": ["claude", "codex", "opencode", "cursor", "pi", "antigravity"], "help": "Runtime to launch"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--cwd"], "kwargs": {"required": True, "help": "Absolute project directory for the new session"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--model"], "kwargs": {"help": "Model for this launch only; omitted inherits the runtime default. Unsupported runtimes fail instead of ignoring it"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--prompt"], "kwargs": {"help": "Brief text (use --prompt-file for long or multiline briefs)"}},
            {"flags": ["--prompt-file"], "kwargs": {"help": "Read the brief from a UTF-8 file, or - for piped stdin"}},
            {"flags": ["--idempotency-key"], "kwargs": {"required": True, "help": "Stable key for this intended write; an identical retry returns the original object, a different payload conflicts"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--task-ref"], "kwargs": {"help": "Optional caller task reference stored with the run"}},
            {"flags": ["--from-agent"], "kwargs": {"help": "Sender runtime:id; omitted = the calling agent is detected automatically, none = send unattributed"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--no-reply-footer"], "kwargs": {"action": "store_true", "help": "Omit the default reply instruction (the sender header is still sent)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--dry-run"], "kwargs": {"action": "store_true", "help": "Validate runtime/cwd/model and show the launch without writing state or starting anything"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "Compact JSON"}},
        ],
        "fields": {
            "run_id": "Durable handle for this delegation; keep it across restarts",
            "version": "Run version token for --if-version on message/answer/interrupt/withdraw",
            "delivery": "accepted / dispatching / input_submitted / native_recorded / rejected / unknown",
            "delivery_meaning": "Human-readable explanation of delivery (accepted = queued locally, not delivered yet)",
            "execution": "queued / starting / running / waiting_input / completed / failed / interrupted / unknown",
            "acceptance": "Always unverified: completed means the turn ended, not that the work is correct",
            "settled": "true once execution is completed/failed/interrupted/unknown",
            "on_busy": "Effective busy policy (queue / steer / reject)",
            "queue_timeout": "Effective queue timeout in seconds (0 = unlimited; peer A2A is capped at 120s)",
            "queue_expires_at": "Unix timestamp when a queued run expires undispatched (null if settled or no limit)",
            "queue_remaining_s": "Seconds left before queue expiry while accepted/queued",
            "blocked_by": "Earliest unsettled run ahead of a queued run (run_id, delivery, execution, attribution, supervisor_alive, age_s, idle_s)",  # noqa: E501 - COMMANDS 数据表
            "warnings": "Structured warnings when stalled, mixed-attribution, dead supervisor, or past queue_timeout",  # noqa: E501 - COMMANDS 数据表
            "questions": "Pending native questions (request_id, question_id, options) while waiting_input",
            "requested_model": "Model passed to run create; null inherits the runtime default",
            "observed_model": "Model recorded in native usage evidence; null when the runtime does not record it",
            "attribution": "correlated, or mixed when other input shares the bound turn",
            "model_check": "match / alias_match / mismatch / unobserved after the first turn (run create --model)",
            "finality": "native (runtime recorded completion) or inferred (quiet history/screen and no working signal)",
            "supervisor": "Detached owner process: alive / pid / heartbeat_at",
            "target": "Resolved target with control mode (hosted / resume / external / create) and version",
        },
    },
    {
        "name": "run status",
        "help": "Read one or more runs (read-only; never starts or repairs supervision)",
        "risk": "read",
        "args": [
            {"flags": ["run_ids"], "kwargs": {"nargs": "+", "help": "One or more run ids"}},
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "Compact JSON and fewer fields"}},
        ],
        "fields": {
            "report_back_delivery": "When a callback was admitted, its current run_id, delivery, execution and error; a missing record has unknown delivery",  # noqa: E501 - COMMANDS 数据表
            "run_id": "Durable handle for this delegation; keep it across restarts",
            "version": "Run version token for --if-version on message/answer/interrupt/withdraw",
            "delivery": "accepted / dispatching / input_submitted / native_recorded / rejected / unknown",
            "delivery_meaning": "Human-readable explanation of delivery (accepted = queued locally, not delivered yet)",
            "execution": "queued / starting / running / waiting_input / completed / failed / interrupted / unknown",
            "acceptance": "Always unverified: completed means the turn ended, not that the work is correct",
            "settled": "true once execution is completed/failed/interrupted/unknown",
            "on_busy": "Effective busy policy (queue / steer / reject)",
            "queue_timeout": "Effective queue timeout in seconds (0 = unlimited; peer A2A is capped at 120s)",
            "queue_expires_at": "Unix timestamp when a queued run expires undispatched (null if settled or no limit)",
            "queue_remaining_s": "Seconds left before queue expiry while accepted/queued",
            "blocked_by": "Earliest unsettled run ahead of a queued run (run_id, delivery, execution, attribution, supervisor_alive, age_s, idle_s)",  # noqa: E501 - COMMANDS 数据表
            "warnings": "Structured warnings when stalled, mixed-attribution, dead supervisor, or past queue_timeout",  # noqa: E501 - COMMANDS 数据表
            "questions": "Pending native questions (request_id, question_id, options) while waiting_input",
            "requested_model": "Model passed to run create; null inherits the runtime default",
            "observed_model": "Model recorded in native usage evidence; null when the runtime does not record it",
            "attribution": "correlated, or mixed when other input shares the bound turn",
            "model_check": "match / alias_match / mismatch / unobserved after the first turn (run create --model)",
            "finality": "native (runtime recorded completion) or inferred (quiet history/screen and no working signal)",
            "supervisor": "Detached owner process: alive / pid / heartbeat_at",
            "target": "Resolved target with control mode (hosted / resume / external / create) and version",
        },
    },
    {
        "name": "run events",
        "help": "Read run events after a cursor: state changes, messages, and the run's own normalized activity",
        "risk": "read",
        "args": [
            {"flags": ["run_id"], "kwargs": {"help": "Run id"}},
            {"flags": ["--after"], "kwargs": {"type": int, "default": 0, "help": "Return events with seq greater than this cursor (use next_cursor)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--limit"], "kwargs": {"type": int, "default": 50, "help": "Maximum events per page (1-500)"}},
            {"flags": ["--tail", "-n"], "kwargs": {"dest": "tail", "type": int, "help": "Return only the last N events (skips manual cursor paging)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "Compact JSON"}},
        ],
        "fields": {"events": "seq-ordered records: kind=state/message/activity", "next_cursor": "Pass to --after next time", "has_more": "More events are available now"},  # noqa: E501 - COMMANDS 数据表
    },
    {
        "name": "run wait",
        "help": "Block up to --timeout seconds until any listed run settles, delivers, needs input, or loses its supervisor",  # noqa: E501 - COMMANDS 数据表
        "risk": "read",
        "args": [
            {"flags": ["run_ids"], "kwargs": {"nargs": "+", "help": "One or more run ids"}},
            {"flags": ["--timeout"], "kwargs": {"type": int, "default": 60, "help": "Seconds (max 600); exit 6 on deadline, the work keeps running"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--until"], "kwargs": {"choices": ["actionable", "settled", "delivered"], "default": "actionable", "help": "delivered returns on native_recorded, rejection, settled/uncertain work, or supervisor_lost; inspect delivery"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "Compact JSON"}},
        ],
        "fields": {"ready": "run_id -> reason it became actionable", "runs": "Compact run views"},
    },
    {
        "name": "run result",
        "help": "Correlated result of a settled run: final response, tools, errors, usage and observed model",
        "risk": "read",
        "args": [
            {"flags": ["run_id"], "kwargs": {"help": "Run id"}},
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "Compact JSON"}},
        ],
        "fields": {"result": "final_response / tool_calls / tools_used / errors / usage / observed_models / attribution / acceptance"},  # noqa: E501 - COMMANDS 数据表
    },
    {
        "name": "run message",
        "help": "Steer an active run with an additional brief (typed into the same session)",
        "risk": "write_local",
        "args": [
            {"flags": ["run_id"], "kwargs": {"help": "Run id"}},
            {"flags": ["--prompt"], "kwargs": {"help": "Brief text (use --prompt-file for long or multiline briefs)"}},
            {"flags": ["--prompt-file"], "kwargs": {"help": "Read the brief from a UTF-8 file, or - for piped stdin"}},
            {"flags": ["--if-version"], "kwargs": {"help": "Run version from a fresh run status"}},
            {"flags": ["--idempotency-key"], "kwargs": {"required": True, "help": "Stable key for this intended write; an identical retry returns the original object, a different payload conflicts"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--from-agent"], "kwargs": {"help": "Sender runtime:id; omitted = the calling agent is detected automatically, none = send unattributed"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--no-reply-footer"], "kwargs": {"action": "store_true", "help": "Omit the default reply instruction (the sender header is still sent)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "Compact JSON"}},
        ],
        "fields": {"message": "message_id / action / state (queued, input_submitted, rejected, unknown)"},
    },
    {
        "name": "run answer",
        "help": "Answer a pending native question of a run waiting_input",
        "risk": "write_local",
        "args": [
            {"flags": ["run_id"], "kwargs": {"help": "Run id"}},
            {"flags": ["--request-id"], "kwargs": {"required": True, "help": "questions[].request_id from run status"}},
            {"flags": ["--answers-json"], "kwargs": {"required": True, "help": 'JSON list: [{"question_id": "...", "selected": ["<option id>"], "text": "..."}]'}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--if-version"], "kwargs": {"help": "Run version from a fresh run status"}},
            {"flags": ["--idempotency-key"], "kwargs": {"required": True, "help": "Stable key for this intended write; an identical retry returns the original object, a different payload conflicts"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "Compact JSON"}},
        ],
        "fields": {"message": "message_id / action / state"},
    },
    {
        "name": "run interrupt",
        "help": "Interrupt this run's active turn (or cancel it synchronously while accepted/queued); never other sessions",  # noqa: E501 - COMMANDS 数据表
        "risk": "write_local",
        "args": [
            {"flags": ["run_id"], "kwargs": {"help": "Run id"}},
            {"flags": ["--if-version"], "kwargs": {"help": "Run version from a fresh run status"}},
            {"flags": ["--idempotency-key"], "kwargs": {"required": True, "help": "Stable key for this intended write; an identical retry returns the original object, a different payload conflicts"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "Compact JSON"}},
        ],
        "fields": {"message": "message_id / action / state (applied immediately if queued, else queued)"},
    },
    {
        "name": "run withdraw",
        "help": "Withdraw a still-queued control or follow-up message before dispatch",
        "risk": "write_local",
        "args": [
            {"flags": ["run_id"], "kwargs": {"help": "Run id"}},
            {"flags": ["--message-id"], "kwargs": {"required": True, "help": "Queued message id to withdraw"}},
            {"flags": ["--if-version"], "kwargs": {"help": "Run version from a fresh run status"}},
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "Compact JSON"}},
        ],
        "fields": {"status": "withdrawn", "message": "message_id / action / state=withdrawn", "run": "Updated run snapshot"},  # noqa: E501 - COMMANDS 数据表
    },
    {
        "name": "run list",
        "help": "Recent runs, newest first (read-only)",
        "risk": "read",
        "args": [
            {"flags": ["--top", "-n"], "kwargs": {"dest": "top", "type": int, "default": 20, "help": "Maximum runs to return (1-200)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--mine"], "kwargs": {"action": "store_true", "help": "Only runs created by the calling actor"}},
            {"flags": ["--target"], "kwargs": {"help": "Only runs on this runtime:id (find in-flight work after losing a run id)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--active"], "kwargs": {"action": "store_true", "help": "Only unsettled runs"}},
            {"flags": ["--format"], "kwargs": {"choices": ["json", "tsv"], "default": "json", "help": "Output format: json (default) or tsv (compact one-line rows)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--json"], "kwargs": {"action": "store_const", "const": "json", "dest": "format", "help": "Output JSON envelope (default)"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "Compact JSON"}},
        ],
        "fields": {"runs": "Compact run views", "actor_filter": "Actor used by --mine"},
    },
    {
        "name": "run recover",
        "help": "Restart supervision of an unsettled run whose supervisor stopped; never re-sends a possibly typed brief",  # noqa: E501 - COMMANDS 数据表
        "risk": "write_local",
        "args": [
            {"flags": ["run_id"], "kwargs": {"help": "Run id"}},
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "Compact JSON"}},
        ],
        "fields": {"status": "recovered / unchanged / settled"},
    },
    {
        "name": "skills status",
        "help": "Bundled corral skill per installed runtime (read-only)",
        "risk": "read",
        "args": [
            {"flags": ["--runtime"], "kwargs": {"choices": ["claude", "codex", "opencode", "cursor", "pi", "antigravity"], "help": "Only this runtime"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "Compact JSON"}},
        ],
        "fields": {"targets": "Unique physical skill roots with the runtimes that read them and per-skill state (current / outdated / missing / modified / conflict)"},  # noqa: E501 - COMMANDS 数据表
    },
    {
        "name": "skills install",
        "help": "Install or update the bundled skills into each installed runtime's skill root; never overwrites foreign or edited skills",  # noqa: E501 - COMMANDS 数据表
        "risk": "write_local",
        "args": [
            {"flags": ["--runtime"], "kwargs": {"choices": ["claude", "codex", "opencode", "cursor", "pi", "antigravity"], "help": "Only this runtime"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--dry-run"], "kwargs": {"action": "store_true", "help": "Show planned actions without writing"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "Compact JSON"}},
        ],
        "fields": {"actions": "create / update / unchanged / conflict per skill path", "conflicts": "Same-name skills Corral left untouched"},  # noqa: E501 - COMMANDS 数据表
    },
    {
        "name": "skills uninstall",
        "help": "Remove bundled skills Corral installed and that are unchanged; edited copies are kept",
        "risk": "write_local",
        "args": [
            {"flags": ["--runtime"], "kwargs": {"choices": ["claude", "codex", "opencode", "cursor", "pi", "antigravity"], "help": "Only this runtime"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--dry-run"], "kwargs": {"action": "store_true", "help": "Show planned actions without writing"}},  # noqa: E501 - COMMANDS 数据表
            {"flags": ["--compact"], "kwargs": {"action": "store_true", "help": "Compact JSON"}},
        ],
        "fields": {"actions": "remove / forget / keep_modified per skill path"},
    },
    {
        "name": "describe",
        "help": "查看命令列表或某个命令的完整参数 / 输出字段说明",
        "risk": "read",
        "args": [
            {"flags": ["target"], "kwargs": {"nargs": "*", "help": "命令名；省略则列出全部命令，可使用 plan continue"}},
        ],
        "fields": {},
    },
    {
        "name": "diagnose",
        "help": "只读诊断 TUI/缓存可观测性路径（events.log、embed-error.log、最近闪退、截图目录、tmux、安装路径）；不启动界面",  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
        "risk": "read",  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
        "args": [],
        "fields": {
            "cache_dir": "本地缓存目录（默认 ~/.cache/corral）",
            "events_log": "结构化事件日志路径",
            "events_log_exists": "events.log 是否已存在",
            "events_log_previous": "轮转前一段事件日志路径（.1）",
            "embed_error_log": "异常 traceback 日志路径（后台线程 + 致命闪退）",
            "embed_error_log_exists": "embed-error.log 是否已存在",
            "embed_error_log_previous": "轮转前一段异常日志路径（.1）",
            "stacks_log": "TUI 长卡顿或 SIGUSR1 的全线程栈路径",
            "stacks_log_exists": "stacks.log 是否已存在",
            "last_error": "embed-error.log 末条解析结果（ts/where/exc_type/exc_msg/traceback；已展开 WorkerFailed 等包装）；无记录时为 null",  # noqa: E501 - COMMANDS 数据表，一行一条参数/字段文档
            "screenshots_dir": "F12 截图输出目录",
            "debug": "当前是否开启 CORRAL_DEBUG",
            "runtime_label_style_claude": "配色自检样例（应为 bold #D97757）",
            "tmux_version": "探测到的 tmux 版本三元组或 null",
            "tcc_identity": "macOS TCC 身份归因（跳板/解释器/tmux/责任链）；非 darwin 为 null",
            "keepalive_server": (
                "保活 tmux server 调度档：running/pid/priority/interactive_job/clamped；"
                "clamped=true 表示托管助手被系统限流，需重启一次 server"
            ),
            "version": "当前加载的 corral.__version__",
            "package_file": "当前进程 import 的 corral.__file__ 绝对路径",
            "python": "当前解释器 sys.executable",
            "install_channel": "安装渠道：brew / pip / dev",
            "checkout_root": "若 cwd 落在源码树内则为该树根，否则 null",
            "loaded_from_checkout": "package_file 是否来自 checkout_root（开发验收用）",
            "stale_source_warning": "源码树内却加载了别处副本时的告警文案；正常为 null",
            "hints": "给 Agent/维护者的下一步排查提示",
        },
    },
]

HANDLERS = {
    "list": cmd_list,
    "search": cmd_search,
    "show": cmd_show,
    "export": cmd_export,
    "share": cmd_share,
    "context": cmd_context,
    "plan continue": cmd_plan_continue,
    "describe": cmd_describe,
    "diagnose": cmd_diagnose,
    "peers": cmd_peers,
}
for _name in [spec["name"] for spec in COMMANDS
              if spec["name"].startswith("run ") or spec["name"].startswith("a2a ") or spec["name"] == "send"]:
    HANDLERS[_name] = (lambda name: lambda args, registry: _control_dispatch(name, args, registry))(_name)


def _skills_handler(verb: str):
    def handler(args, registry) -> dict:
        from corral import skill_bundle

        if verb == "status":
            return _ok(skill_bundle.status(args.runtime))
        action = skill_bundle.install if verb == "install" else skill_bundle.uninstall
        return _ok(action(dry_run=args.dry_run, runtime=args.runtime))
    return handler


for _verb in ("status", "install", "uninstall"):
    if any(spec["name"] == f"skills {_verb}" for spec in COMMANDS):
        HANDLERS[f"skills {_verb}"] = _skills_handler(_verb)

_PLUGIN_OWNED_ROOTS = frozenset({"a2a", "send"})
# The handler registry includes plugin-owned commands exposed through the
# internal bridge. Public bootstrap roots below still exclude those groups.
COMMAND_NAMES = tuple(spec["name"] for spec in COMMANDS)
COMMAND_ROOT_NAMES = tuple(
    dict.fromkeys(
        spec["name"].split()[0]
        for spec in COMMANDS
        if spec["name"].split()[0] not in _PLUGIN_OWNED_ROOTS
    )
)


def _control_dispatch(name: str, args, registry) -> dict:
    # Lazy: query commands never import the control layer or SessionHub.
    from corral.control_cli import dispatch as control_dispatch

    return control_dispatch(name, args, registry)


def build_parser() -> JSONArgumentParser:
    parser = JSONArgumentParser(
        prog="corral",
        description="corral 的机器可读数据接口：查询本地会话（只读），以及 run 委派控制命令族。",
    )
    sub = parser.add_subparsers(dest="command")
    parents: dict[tuple[str, ...], argparse.ArgumentParser] = {}
    groups: dict[tuple[str, ...], argparse._SubParsersAction] = {(): sub}
    for spec in COMMANDS:
        parts = spec["name"].split()
        for depth in range(1, len(parts) + 1):
            key = tuple(parts[:depth])
            leaf = depth == len(parts)
            sp = parents.get(key)
            if sp is None:
                sp = groups[key[:-1]].add_parser(key[-1], help=spec["help"] if leaf else None)
                parents[key] = sp
            sp.set_defaults(command=spec["name"] if leaf else " ".join(key))
            if not leaf and key not in groups:
                groups[key] = sp.add_subparsers(dest=f"command_part_{depth}")
        for arg in spec.get("args", []):
            sp.add_argument(*arg["flags"], **arg["kwargs"])
        if not any("--json" in arg["flags"] for arg in spec.get("args", [])):
            sp.add_argument("--json", action="store_true", help="输出 JSON envelope（默认即为此格式）")
    return parser


def _print_jsonl(command: str, data: dict) -> None:
    records = share_jsonl_records(data) if command == "share" else list(data.get("sessions") or ())
    _write_jsonl_records(records, sys.stdout)


def dispatch(argv: list[str]) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.error("缺少子命令，请使用 corral describe 查看可用命令")
        return EXIT_USAGE  # pragma: no cover — parser.error 内部已 sys.exit

    if args.command not in HANDLERS:
        parser.error(f"子命令不完整，请使用 corral describe {args.command} 查看用法")
        return EXIT_USAGE  # pragma: no cover — parser.error 内部已 sys.exit

    registry = default_registry()
    handler = HANDLERS[args.command]
    try:
        result = handler(args, registry)
    except ApiError as exc:
        _print_envelope(_err(exc), compact=getattr(args, "compact", False))
        return exc.exit_code
    except Exception as exc:  # noqa: BLE001 - 机器契约：任何未预料异常都必须是 stdout envelope，不能是裸 traceback
        _print_envelope({
            "ok": False,
            "data": None,
            "error": {
                "code": "internal_error",
                "message": f"命令执行失败：{exc}",
                "hint": "这是 corral 未预料的内部错误；请带上本输出提 issue，可先跑 diagnose 收集环境信息",
                "next_commands": [f"{_bin()} diagnose"],
            },
            "meta": {"version": AGENT_API_VERSION},
        }, compact=getattr(args, "compact", False))
        return EXIT_ERROR

    fmt = getattr(args, "format", "json")
    if fmt == "tsv" and not getattr(args, "out", None):
        _print_tsv(args.command, result["data"])
    elif fmt == "jsonl" and not getattr(args, "out", None) and args.command in ("export", "share"):
        _print_jsonl(args.command, result["data"])
    else:
        _print_envelope(result, compact=getattr(args, "compact", False))
    return EXIT_OK


def main() -> None:
    sys.exit(dispatch(sys.argv[1:]))


if __name__ == "__main__":
    main()
