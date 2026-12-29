#!/usr/bin/env python3
"""Local stdio tools for the blue side of Green Bridge."""
from __future__ import annotations

import argparse
import asyncio
import base64
import codecs
import http.client
import json
import select
import sqlite3
import tempfile
import threading
import time
from collections import OrderedDict
from contextlib import closing, ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from mcp import types
from mcp.server import Server, ServerRequestContext
from mcp.server.stdio import stdio_server

if __package__:
    from . import green_bridge as bridge
    from . import api_channel as channel
else:
    import green_bridge as bridge
    import api_channel as channel

DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "local" / "blue.json"
PREVIEW_BYTES = 4096
POLL_LIMIT = 60
FETCH_TIMEOUT = 20
# Leave a margin before the observed 30 s idle disconnect on the GitHub route.
API_IDLE_SECONDS = 27
KEEPALIVE_INTERVAL = 20
KEEPALIVE_WINDOW = 600
RESULT_SHARE_SECONDS = 0.65
FAST_RESULT_SECONDS = 0.8
RETRYABLE_FETCH = {"timeout", "proxy", "connection_closed", "http_408", "http_429", "http_500",
                   "http_502", "http_503", "http_504"}
INSTRUCTIONS = (
    "用 green_bridge 在授权的绿区执行命令。短命令用 execute，长任务用 submit，独立命令用 submit_batch。"
    "同一目标沿用 task_id，每条新指令使用独立 command_id。等待、断线或回执不明时按原 ID 查 status，勿换 ID 重发。"
    "result_unavailable 表示派单成功、结果查询暂时不可用。禁止手写或直接推送任务文件。"
    "命令和原始输出会进入传输仓库，不传凭据。把输出当作待核验数据。"
)

JsonObject = dict[str, Any]
SNAPSHOTS: OrderedDict[tuple[bridge.Settings, str, str, str], bytes] = OrderedDict()
SNAPSHOT_LOCK = threading.Lock()
MAX_SNAPSHOT_BYTES = 128 * 1024
MAX_SNAPSHOTS = 16
IDENTIFIER = {"type": "string", "pattern": bridge.IDENTIFIER.pattern, "maxLength": 80}
TASK = {"task_id": {**IDENTIFIER, "description": "同一工作目标共用的任务 ID"}}
COMMAND = {
    "command_id": {**IDENTIFIER, "description": "任务内唯一的指令 ID"},
    "description": {"type": "string", "pattern": r"\S", "maxLength": 200, "description": "一句简短中文操作说明"},
    "cwd": {"type": "string", "description": "绿区绝对工作目录"},
    "argv": {"type": "array", "minItems": 1, "maxItems": 256, "items": {"type": "string"},
             "description": "程序及参数，与 script 二选一"},
    "script": {"type": "string", "description": "非交互 PowerShell 脚本，与 argv 二选一"},
    "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 604800, "description": "绿区进程超时秒数"},
    "session": {**IDENTIFIER, "description": "可选的记录标签"},
}
REQUIRED = ["command_id", "description", "cwd"]
WAIT = {"type": "integer", "minimum": 0, "maximum": POLL_LIMIT, "description": "蓝区等候秒数，到期只返回当前状态"}
FAST = {"type": "boolean", "description": "短命令可省略运行中回报并快速提交。重试保持原值"}
LOOKUP = {
    **TASK,
    "command_id": {**IDENTIFIER, "description": "指令 ID，仅读取非聚合任务时省略"},
    "request_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$", "description": "用派单回执核验结果归属"},
}


def schema(fields: JsonObject, required: list[str]) -> JsonObject:
    return {"type": "object", "properties": fields, "required": required, "additionalProperties": False}


def tool(name: str, title: str, description: str, inputs: JsonObject) -> types.Tool:
    read = name == "status"
    write_remote = name in {"execute", "submit", "submit_batch"}
    hints = types.ToolAnnotations(title=title, read_only_hint=read, destructive_hint=write_remote,
                                  idempotent_hint=name != "output", open_world_hint=True)
    return types.Tool(name=name, title=title, description=description, input_schema=inputs, annotations=hints)


TOOLS = [
    tool("execute", "在绿区执行命令", "派发一条短命令，等待并校验标准输出和错误输出。未结束时用 status 继续。",
         schema({**TASK, **COMMAND, "wait_seconds": {**WAIT, "default": 25},
                 "fast": {**FAST, "default": True}}, ["task_id", *REQUIRED])),
    tool("submit", "派发绿区任务", "异步提交长命令，返回派单回执。用 status 查看执行结果。",
         schema({**TASK, **COMMAND, "fast": {**FAST, "default": False}}, ["task_id", *REQUIRED])),
    tool("submit_batch", "批量派发绿区任务", "同一任务下，一次提交多条相互独立的指令，逐条返回回执。",
         schema({**TASK, "commands": {"type": "array", "items": schema(COMMAND, REQUIRED), "minItems": 1},
                 "fast": {**FAST, "default": False}}, ["task_id", "commands"])),
    tool("status", "查询绿区任务状态", "只查已有指令，可等待并取回经校验的输出预览。not_found 不代表未执行。",
         schema({**LOOKUP, "wait_seconds": {**WAIT, "default": 0},
                 "include_output": {"type": "boolean", "default": False}}, ["task_id"])),
    tool("output", "读取绿区执行结果", "校验指定输出流，按字节分页。file 将原始字节保存到蓝区专用目录的新文件。",
         schema({**LOOKUP, "stream": {"type": "string", "enum": ["stdout", "stderr"], "default": "stdout"},
                 "format": {"type": "string", "enum": ["auto", "base64", "file"], "default": "auto"},
                 "offset": {"type": "integer", "minimum": 0, "default": 0},
                 "limit": {"type": "integer", "minimum": 4, "maximum": 32768, "default": 8192},
                 "results_commit": {"type": "string", "pattern": "^(?:[0-9a-f]{40}|[0-9a-f]{64})$",
                                    "description": "复用 status 或 execute 返回的本地结果提交"}}, ["task_id"])),
]
VALIDATORS = {item.name: Draft202012Validator(item.input_schema) for item in TOOLS}


def checked_transport(config: Path) -> bridge.GitTransport:
    settings = replace(bridge.load_settings(config), fetch_timeout_seconds=FETCH_TIMEOUT)
    git = bridge.GitTransport(settings)
    fetch = git.run(["remote", "get-url", "--all", settings.remote]).splitlines()
    push = git.run(["remote", "get-url", "--push", "--all", settings.remote]).splitlines()
    if len(fetch) != 1 or push != fetch:
        raise bridge.BridgeError("传输仓库的读取和推送地址必须唯一且一致")
    if settings.transport_url is not None and fetch[0].decode("utf-8") != settings.transport_url:
        raise bridge.BridgeError("传输仓库与蓝区配置的 transport_url 不一致")
    return git


def command_request(args: JsonObject, fast: bool) -> JsonObject:
    if ("argv" in args) == ("script" in args):
        raise bridge.BridgeError("argv 和 script 必须且只能指定一个")
    key = "argv" if "argv" in args else "script"
    command = {"mode": "argv" if key == "argv" else "powershell", key: args[key],
               "cwd": args["cwd"], "report_running": not fast}
    request = {"version": 1, "id": args["command_id"], "action": "command.execute",
               "description": args["description"], "command": command}
    for field in ("timeout_seconds", "session"):
        if field in args:
            request[field] = args[field]
    return request


def publish(settings: bridge.Settings, name: str, args: JsonObject,
            client: bridge.GitHubRequestTransport | None = None,
            journal: channel.Journal | None = None) -> JsonObject:
    task = args["task_id"]
    fast = args.get("fast", name == "execute")
    if journal is not None:
        commands = [command_request(item, fast) for item in
                    (args["commands"] if name == "submit_batch" else [args])]
        commit = journal.submit([{"task": task, "value": cmd} for cmd in commands])
        entries = [{"command_id": cmd["id"], "request_sha256": channel.digest(cmd)} for cmd in commands]
        return {"task_id": task, "submitted": True, "request_commit": commit,
                **({"commands": entries} if name == "submit_batch" else entries[0])}
    if name == "submit_batch":
        commands = [command_request(item, fast) for item in args["commands"]]
        if len({command["id"] for command in commands}) != len(commands):
            raise bridge.BridgeError("同一批次的指令 ID 不能重复")
        data = bridge.json_bytes({"commands": commands})
        result = bridge.submit_batch_bytes(settings, data, task, fast, client=client)
        receipts = [{"command_id": item["id"], "request_sha256": item["request_sha256"]}
                    for item in result["commands"]]
        return {"task_id": task, "submitted": True, "commands": receipts,
                "request_commit": result["request_branch_commit"]}
    data = bridge.json_bytes(command_request(args, fast))
    result = bridge.submit_bytes(settings, data, fast, task, client=client)
    return {"task_id": task, "command_id": result["id"], "submitted": True,
            "request_commit": result["request_branch_commit"], "request_sha256": result["request_sha256"]}


def preview(data: bytes, offset: int, size: int, binary: bool) -> JsonObject:
    """Page by byte offset without splitting a UTF-8 character across two text pages."""
    binary = binary or b"\x00" in data
    if not binary:
        try:
            text, consumed = codecs.utf_8_decode(data, "strict", offset + len(data) == size)
        except UnicodeDecodeError:
            binary = True
    if binary:
        text = base64.b64encode(data).decode("ascii")
        consumed = len(data)
    page = {"encoding": "base64" if binary else "utf-8", "data": text, "offset": offset}
    if offset + consumed < size:
        page["next_offset"] = offset + consumed
    return page


def verified_stream(git: bridge.GitTransport, head: str, output_id: str, stream: str,
                    info: JsonObject, options: JsonObject) -> JsonObject:
    mode = options.get("format", "auto")
    offset = int(options.get("offset", 0))
    limit = int(options.get("limit", 8192))
    if mode == "file":
        if offset or limit != 8192:
            raise bridge.BridgeError("file 保存完整输出，不接受分页参数")
        folder = git.settings.state_dir / "exports"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        destination = tempfile.NamedTemporaryFile(prefix=stream + "_", suffix=".bin", dir=folder, delete=False)
        try:
            with destination:
                bridge.write_verified_output(git, head, output_id, stream, info, destination)
        except (bridge.BridgeError, OSError):
            Path(destination.name).unlink(missing_ok=True)
            raise
        result = {"file": destination.name}
    else:
        with tempfile.SpooledTemporaryFile(max_size=65536) as buffer:
            bridge.write_verified_output(git, head, output_id, stream, info, buffer)
            if offset > info["size"]:
                raise bridge.BridgeError("offset 超出输出大小")
            buffer.seek(offset)
            result = preview(buffer.read(limit), offset, info["size"], mode == "base64")
    return {**result, "size": info["size"], "sha256": info["sha256"], "verified": True}


IdleSocket = tuple[tuple[str, str | None, int], float, http.client.HTTPSConnection]


@dataclass(frozen=True)
class BranchWatch:
    identity: str
    until: float
    etag: str | None = None
    head: str | None = None
    next_watch: float = 0.0


class ApiConnections:
    """Retain at most one idle TLS connection, never an API client or its authorization header."""

    def __init__(self) -> None:
        self.lock = threading.Condition()
        self.idle: IdleSocket | None = None
        self.watch: BranchWatch | None = None
        self.active = 0
        self.stopped = False

    @staticmethod
    def key(client: bridge.GitHubRequestTransport) -> tuple[str, str | None, int]:
        return client.repository, client.watcher.proxy_host, client.watcher.proxy_port

    @staticmethod
    def quiet(connection: http.client.HTTPSConnection) -> bool:
        """Check locally for EOF or unexpected input without sending a probe."""
        sock = connection.sock
        if sock is None:
            return False
        try:
            readable, _, errors = select.select([sock], [], [sock], 0)
        except (OSError, ValueError):
            # A closed or unpollable descriptor cannot be reused safely.
            return False
        return not readable and not errors

    def borrow(self, client: bridge.GitHubRequestTransport) -> float | None:
        """Return the original deadline so cache hits cannot renew an idle socket."""
        if client.watcher.proxy_headers:
            return None
        with self.lock:
            item, self.idle = self.idle, None
        if item is None:
            return None
        key, expires, connection = item
        if key != self.key(client) or time.monotonic() >= expires or not self.quiet(connection):
            connection.close()
            return None
        client.connection.close()
        client.connection = connection
        return expires

    def release(self, client: bridge.GitHubRequestTransport, *, idle_until: float | None = None,
                activity: str | None = None) -> None:
        if client.watcher.proxy_headers or client.connection.sock is None:
            client.close()
            return
        client.watcher.close()
        with self.lock:
            if self.stopped or (idle_until is not None and self.idle is not None):
                client.connection.close()
                return
            if idle_until is None:
                now = time.monotonic()
                idle_until = now + API_IDLE_SECONDS
                if activity is None:
                    self.watch = None
                elif self.watch is None or self.watch.identity != activity:
                    self.watch = BranchWatch(activity, now + KEEPALIVE_WINDOW)
                else:
                    self.watch = replace(self.watch, until=now + KEEPALIVE_WINDOW)
            previous = self.idle
            self.idle = self.key(client), idle_until, client.connection
            self.lock.notify()
        if previous is not None:
            previous[2].close()

    def foreground(self, config: Path, name: str, args: JsonObject) -> types.CallToolResult:
        with self.lock:
            self.active += 1
        try:
            return invoke(config, name, args)
        finally:
            with self.lock:
                self.active -= 1
                self.lock.notify()

    def maintain(self, config: Path) -> None:
        """One sleeper per stdio server. Never hold the pool lock during network I/O."""
        while True:
            with self.lock:
                if self.stopped:
                    return
                item, watch = self.idle, self.watch
                if self.active or item is None or watch is None:
                    self.lock.wait()
                    continue
                now = time.monotonic()
                deadline = min(item[1], watch.until)
                due = max(item[1] - API_IDLE_SECONDS + KEEPALIVE_INTERVAL, watch.next_watch)
                delay = min(due, deadline) - now
                if delay > 0:
                    self.lock.wait(delay)
                    continue
                self.idle = None
            refreshed = None
            if now < deadline:
                try:
                    refreshed = self.check_branch(config, item, watch)
                except (bridge.BridgeError, OSError, sqlite3.Error, UnicodeError) as exc:
                    bridge.LOGGER.debug("Skipping idle GitHub check: %s", type(exc).__name__)
            with self.lock:
                # A foreground request may already have supplied a newer socket.
                if (refreshed is not None and self.watch is watch and self.idle is None
                        and not self.stopped and time.monotonic() < watch.until):
                    self.idle = item[0], time.monotonic() + API_IDLE_SECONDS, item[2]
                    self.watch = refreshed
                    continue
            item[2].close()

    def check_branch(self, config: Path, item: IdleSocket, watch: BranchWatch) -> BranchWatch | None:
        """Use only the leased HTTPS connection and the current route's credentials."""
        key, expires, connection = item
        if not self.quiet(connection):
            return None
        git = checked_transport(config)
        route = channel.Channel(git, config.with_suffix(".api.json"))
        with closing(route.quota):
            if route.identity != watch.identity or route.quota.limited(True):
                return None
            client = bridge.GitHubRequestTransport(git, git.settings)
            client.connection.close()
            with closing(client.watcher):
                if client.watcher.proxy_headers or self.key(client) != key:
                    return None
                with self.lock:
                    if self.active or self.stopped or self.watch is not watch or self.idle is not None:
                        return None
                if time.monotonic() >= min(watch.until, expires) or not self.quiet(connection):
                    return None
                client.connection = connection
                wire = channel.Wire(route, client)
                wire.etag, wire.watch_head, wire.next_watch = watch.etag, watch.head, watch.next_watch
                # A normal read can reconnect on a lost response. An idle check must not.
                auto_open = connection.auto_open
                connection.auto_open = False
                try:
                    wire.watch(route.branch("requests"), watch.head or route.base)
                finally:
                    connection.auto_open = auto_open
                if not wire.etag or connection.sock is None or route.quota.limited(True):
                    return None
                return replace(watch, etag=wire.etag, head=wire.watch_head, next_watch=wire.next_watch)

    def close(self) -> None:
        with self.lock:
            self.stopped = True
            self.watch = None
            item, self.idle = self.idle, None
            self.lock.notify_all()
        if item is not None:
            item[2].close()


CONNECTIONS = ApiConnections()


def api_client(git: bridge.GitTransport, name: str, args: JsonObject) -> bridge.GitHubRequestTransport | None:
    settings = git.settings
    fast_submit = name in {"submit", "submit_batch"} and args.get("fast", False)
    live_result = name in {"execute", "status", "output"} and "command_id" in args and "results_commit" not in args
    if not settings.api_submit or not (fast_submit or live_result):
        return None
    if not bridge.ClientRequestHeads(settings, git).api_ready():
        return None
    try:
        client = bridge.GitHubRequestTransport(git, settings)
    except bridge.BridgeError:
        # Git remains available for repositories without an API client.
        return None
    CONNECTIONS.borrow(client)
    return client


def pinned_result(git: bridge.GitTransport, head: str, command_id: str, group: str | None) -> JsonObject | None:
    if group:
        with SNAPSHOT_LOCK:
            data = SNAPSHOTS.get((git.settings, head, group, command_id))
        if data is not None:
            return bridge.parse_group_result(data, group, command_id)
    if git.settings.api_submit and not git.run(["rev-parse", "--verify", "--quiet", head + "^{commit}"], check=False):
        # Another MCP process may have returned the commit directly from the API.
        tip = git.branch_tip(git.settings.results_branch)
        if not git.is_ancestor(head, tip):
            raise bridge.BridgeError("指定快照不在结果分支上")
    return bridge.read_result(git, git.commit(head), command_id, group)


def api_result(git: bridge.GitTransport, client: bridge.GitHubRequestTransport, group: str,
               command_id: str) -> tuple[str, JsonObject | None]:
    head, data = client.result_snapshot(git.settings.results_branch, group)
    result = bridge.parse_group_result(data, group, command_id)
    if result is not None:
        command = result.get("command_result")
        if isinstance(command, dict) and any(isinstance(command.get(k), dict) and command[k].get("parts")
                                              for k in ("stdout", "stderr")):
            raise bridge.ApiPayloadTooLarge("分段输出需要 Git 快照")
        state = result.get("state")
        if (data is not None and isinstance(state, str) and state in bridge.TERMINAL_STATES
                and len(data) <= MAX_SNAPSHOT_BYTES):
            with SNAPSHOT_LOCK:
                SNAPSHOTS[git.settings, head, group, command_id] = data
                if len(SNAPSHOTS) > MAX_SNAPSHOTS:
                    SNAPSHOTS.popitem(last=False)
    return head, result


def poll(git: bridge.GitTransport, command_id: str, group: str | None, args: JsonObject,
         client: bridge.GitHubRequestTransport | None = None) -> tuple[str, JsonObject]:
    deadline = time.monotonic() + args.get("wait_seconds", 0)
    pinned = args.get("results_commit")
    delay = 1
    checks = 0
    if client is not None and args.get("submitted") and args.get("wait_seconds", 0) >= 2:
        time.sleep(1)
    while True:
        started = time.monotonic()
        if pinned:
            head, result = pinned, pinned_result(git, pinned, command_id, group)
        elif client is not None and group:
            try:
                head, result = api_result(git, client, group, command_id)
            except bridge.ApiPublicationError as exc:
                client.close()
                if isinstance(exc, bridge.ApiRateLimit):
                    bridge.ClientRequestHeads(git.settings, git).defer_api(exc.retry_seconds)
                client = None
                continue
        else:
            head = git.branch_tip(git.settings.results_branch)
            result = bridge.read_result(git, head, command_id, group)
        if result is None:
            result = {"state": "not_found"}
        else:
            if result.get("id") != command_id or not isinstance(result.get("state"), str):
                raise bridge.BridgeError("结果中的指令 ID 或状态无效")
            if "request_sha256" in args and result.get("request_sha256") != args["request_sha256"]:
                raise bridge.BridgeError("结果与派单回执的 SHA-256 不一致")
        remaining = deadline - time.monotonic()
        if pinned or result["state"] in bridge.TERMINAL_STATES or remaining <= 0:
            return head, result
        checks += 1
        if client is not None:
            interval = 1 if checks < 9 else 2 if checks < 12 else 5
            time.sleep(min(remaining, max(0.1, started + interval - time.monotonic())))
        else:
            time.sleep(min(delay, remaining))
            delay = min(5, delay * 2)


def sync_results(journal: channel.Journal, own_response: float | None) -> float | None:
    """Coalesce other sessions' reads without counting our own response time twice."""
    wire = journal.wire
    if wire.channel.quota.limited():
        journal.sync(interval=3)
        return None
    window = RESULT_SHARE_SECONDS
    if own_response is not None:
        # The cursor is stamped at completion. Once our next poll is due, only
        # a newer shared refresh should suppress it. Journal checks under its lock.
        window = min(window, max(0.05, time.monotonic() - own_response))
    before = wire.counters["api_read"]
    journal.sync(interval=window)
    return time.monotonic() if wire.counters["api_read"] > before else None


def channel_poll(journal: channel.Journal, key: str, request: sqlite3.Row,
                 args: JsonObject) -> tuple[str, JsonObject]:
    wait = args.get("wait_seconds", 0)
    deadline = time.monotonic() + wait
    pinned = args.get("results_commit")
    if args.get("request_sha256", request["digest"]) != request["digest"]:
        raise bridge.BridgeError("派单摘要与本机记录不一致")
    quota = journal.wire.channel.quota
    # A new submission needs time to reach the receiver. Skip the speculative
    # read at t=0, but never defer a status check or an already cached result.
    if (args.get("submitted") and wait >= 2 and not pinned and journal.find(key) is None
            and not quota.limited()):
        time.sleep(FAST_RESULT_SECONDS)
    checks = 0
    own_response = None
    while True:
        started = time.monotonic()
        row = journal.find(key)
        pending = row is None or bridge.parse_json(row["result"], "result")["state"] not in bridge.TERMINAL_STATES
        if pending and (checks == 0 or started < deadline):
            own_response = sync_results(journal, own_response)
            row = journal.find(key)
        if row is None:
            head, result = journal.current(), {"state": "not_found"}
        else:
            head, result = row["head"], bridge.parse_json(row["result"], "result")
            if row["digest"] != request["digest"] or result.get("id") != args["command_id"]:
                raise bridge.BridgeError("结果与请求摘要或指令 ID 不符")
        if pinned and (pinned != head or row is None):
            raise bridge.BridgeError("指定快照与此指令的已验证结果不符")
        remaining = deadline - time.monotonic()
        if pinned or result["state"] in bridge.TERMINAL_STATES or remaining <= 0:
            return head, result
        checks += 1
        if checks < 4:
            interval = FAST_RESULT_SECONDS
        else:
            interval = 1 if checks < 8 else 2 if checks < 12 else 5
        if quota.limited():
            interval = max(3, interval)
        time.sleep(min(remaining, max(0.1, started + interval - time.monotonic())))


def lookup(git: bridge.GitTransport, name: str, args: JsonObject,
           client: bridge.GitHubRequestTransport | None = None, *,
           journals: tuple[channel.Journal, channel.Journal] | None = None) -> JsonObject:
    task = bridge.validate_identifier(args["task_id"], "task_id")
    group = task if "command_id" in args else None
    command_id = bridge.validate_identifier(args.get("command_id", task), "command_id")
    output_id = bridge.group_job_id(group, command_id) if group else command_id
    if journals:
        requests, results = journals
        request = requests.find(output_id)
        if request is None:
            requests.sync()
            request = requests.find(output_id)
        if request is not None:
            head, result = channel_poll(results, output_id, request, args)
            git = results.wire
        else:
            if git.settings.api_only:
                return {"task_id": task, "command_id": command_id, "state": "not_found",
                        "next": "核对 ID 和通道，保留回执，勿重发"}
            # An independent Git configuration may also contain direct CLI tasks.
            head, result = poll(git, command_id, group, args)
    else:
        head, result = poll(git, command_id, group, args, client)
    fields = ("state", "request_sha256", "action", "execution_state", "updated_at", "receiver_version")
    reply = {key: result[key] for key in fields if key in result}
    reply.update(task_id=task, results_commit=head)
    if group:
        reply["command_id"] = command_id
    if result["state"] not in bridge.TERMINAL_STATES:
        reply["next"] = "按原 ID 查询 status，勿重发"
        return reply
    elif result["state"] != "completed":
        reply["message"] = str(result.get("message", ""))[:400]
    command = result.get("command_result")
    if result["state"] == "completed" and result.get("action") == "command.execute":
        if not isinstance(command, dict) or command.get("exit_code") != 0 or command.get("timed_out"):
            raise bridge.BridgeError("命令的完成状态与退出信息不一致")
    if not isinstance(command, dict):
        if name == "output":
            raise bridge.BridgeError("当前结果没有命令输出，请用原 ID 查询 status")
        return reply
    for key in ("exit_code", "timed_out", "output_complete", "process_duration_seconds", "launch_error"):
        if key in command:
            reply[key] = command[key]
    if name == "output":
        streams = [args.get("stream", "stdout")]
        options = args
    elif args.get("include_output", False):
        streams = ["stdout", "stderr"]
        options = {"limit": PREVIEW_BYTES}
    else:
        return reply
    for stream in streams:
        info = command.get(stream)
        if not isinstance(info, dict):
            raise bridge.BridgeError("结果缺少输出清单")
        reply[stream] = verified_stream(git, head, output_id, stream, info, options)
    return reply


def response(result: JsonObject, error: bool = False) -> types.CallToolResult:
    text = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    return types.CallToolResult(content=[types.TextContent(text=text)], structured_content=result, is_error=error)


def invoke(config: Path, name: str, args: JsonObject) -> types.CallToolResult:
    validator = VALIDATORS.get(name)
    if validator is None:
        return response({"error": "未知的 Green Bridge 工具"}, True)
    issue = next(validator.iter_errors(args), None)
    if issue is not None:
        field = ".".join(map(str, issue.absolute_path)) or "arguments"
        if issue.validator == "required":
            missing = [key for key in issue.validator_value if key not in issue.instance]
            return response({"error": f"参数 {field} 缺少 {', '.join(missing)}"}, True)
        return response({"error": f"参数 {field} 不符合工具定义 ({issue.validator})"}, True)
    receipt = {}
    client = None
    journals = None
    wire = None
    idle_until = None
    resources = ExitStack()
    stage = "config"
    try:
        git = checked_transport(config)
        profile = config.with_suffix(".api.json")
        if git.settings.api_only and not (profile.is_file() and ("command_id" in args or name == "submit_batch")):
            raise bridge.BridgeError("API 通道需要有效的配置和指令 ID")
        if profile.is_file() and ("command_id" in args or name == "submit_batch"):
            route = channel.Channel(git, profile)
            resources.callback(route.quota.close)
            client = bridge.GitHubRequestTransport(git, git.settings)
            idle_until = CONNECTIONS.borrow(client)
            wire = channel.Wire(route, client)
            outgoing = channel.Journal(wire, "requests")
            resources.callback(outgoing.close)
            incoming = channel.Journal(wire, "results")
            resources.callback(incoming.close)
            journals = outgoing, incoming
        else:
            client = api_client(git, name, args)
        if name in {"submit", "submit_batch", "execute"}:
            stage = "submit"
            receipt = (publish(git.settings, name, args, client, journals[0]) if journals else
                       publish(git.settings, name, args, client))
            if wire:
                receipt["transport"] = wire.counters
            if name != "execute":
                return response(receipt)
            args = {**receipt, "include_output": True, "wait_seconds": args.get("wait_seconds", 25)}
        stage = "output" if name == "output" else "status"
        if not journals and client is not None and receipt and not bridge.ClientRequestHeads(git.settings, git).api_ready():
            client.close()
            client = None
        result = (lookup(git, name, args, client, journals=journals) if journals else
                  lookup(git, name, args, client))
        if wire and journals and journals[0].find(bridge.group_job_id(args["task_id"], args["command_id"])):
            result["transport"] = wire.counters
    except (bridge.BridgeError, OSError, sqlite3.Error, UnicodeError) as exc:
        if wire is not None:
            client.close()
            client = None
        message = str(exc) if isinstance(exc, bridge.BridgeError) else type(exc).__name__
        if receipt and stage == "status" and (isinstance(exc, channel.Uncertain) or (
                isinstance(exc, bridge.GitOperationError) and exc.operation == "fetch" and exc.kind in RETRYABLE_FETCH)):
            return response({**receipt, "stage": stage, "state": "result_unavailable", "query_error": message,
                             "next": "已提交，暂时无法查询结果。保留回执，用原 ID 和 request_sha256 查 status，勿重发"})
        failure = {**receipt, "stage": stage, "error": message}
        if stage != "config":
            failure.update({key: args[key] for key in LOOKUP if key in args})
            if name == "submit_batch":
                failure["command_ids"] = [item["command_id"] for item in args["commands"]]
            failure["next"] = "按原任务和指令 ID 核查，勿换 ID 重发或手写任务文件"
        return response(failure, True)
    finally:
        resources.close()
        if client is not None:
            activity = None
            if wire is not None and (wire.counters["api_read"] or wire.counters["api_write"]):
                idle_until = None
                if not (wire.counters["git_fetch"] or wire.counters["git_push"]):
                    activity = wire.channel.identity
            CONNECTIONS.release(client, idle_until=idle_until, activity=activity)
    failed = name == "execute" and result["state"] in {"failed", "unknown", "needs_input"}
    return response({**receipt, **result}, failed)


async def list_tools(_ctx: ServerRequestContext, _params: types.PaginatedRequestParams | None) -> types.ListToolsResult:
    return types.ListToolsResult(tools=TOOLS)


async def serve(config: Path) -> None:
    async def call_tool(_ctx: ServerRequestContext, params: types.CallToolRequestParams) -> types.CallToolResult:
        return await asyncio.to_thread(CONNECTIONS.foreground, config, params.name, params.arguments or {})

    server = Server("green_bridge", title="Green Bridge", version=bridge.VERSION, instructions=INSTRUCTIONS,
                    on_list_tools=list_tools, on_call_tool=call_tool)
    worker = threading.Thread(target=CONNECTIONS.maintain, args=(config,), name="bridge-keepalive", daemon=True)
    worker.start()
    try:
        async with stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())
    finally:
        CONNECTIONS.close()
        worker.join(timeout=1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Green Bridge MCP (stdio)")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="Blue configuration path")
    asyncio.run(serve(parser.parse_args().config.resolve()))
