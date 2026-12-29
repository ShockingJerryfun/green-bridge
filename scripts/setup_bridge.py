"""Initialize a dedicated GitHub channel and check the local MCP registration."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import uuid
from contextlib import closing
from importlib.util import find_spec
from pathlib import Path

if __package__:
    from . import api_channel as channel
    from . import green_bridge as gb
else:
    import api_channel as channel
    import green_bridge as gb

ROOT = Path(__file__).resolve().parents[1]
TOOLS = {"execute", "submit", "submit_batch", "status", "output"}
MARKER = "GREEN_BRIDGE_OK"


def write_config(folder: Path, role: str, repo: str, name: str, base: str, git: str) -> Path:
    config = folder / (role + ".json")
    values = {"git_dir": str(folder / "control.git"), "state_dir": str(folder / "state"),
              "git_executable": git, "transport_url": "https://github.com/" + repo + ".git",
              "channel_protocol": gb.API_PROTOCOL, "author_name": "Green Bridge " + role,
              "author_email": role + "@localhost"}
    config.write_bytes(gb.json_bytes(values))
    config.with_suffix(".api.json").write_bytes(gb.json_bytes(
        {"repository": repo, "channel": name, "base": base}))
    return config


def prepare_branches(git: gb.GitTransport, wire: channel.Wire, default: str, create: bool) -> None:
    route = wire.channel
    base = route.base
    refs = ["refs/heads/" + route.branch(side) for side in ("requests", "results")]
    if create:
        channel.require(not git.run(["ls-remote", "--heads", "origin", *refs]).strip(),
                        "通道分支已存在。请核对目标仓库和通道，不要重复创建。")
        channel.require(wire.snapshot(default)[0] == base, "默认分支已更新，请重新初始化。")
        channel.require(not git.run(["ls-tree", base, "--", channel.PACKET]), "基线中存在任务包。")
        # Empty leases require both refs to be absent even if another installer races us.
        git.run(["push", "--atomic", "--no-follow-tags",
                 *["--force-with-lease=" + ref + ":" for ref in refs], "origin",
                 *[base + ":" + ref for ref in refs]])
    for side in ("requests", "results"):
        channel.require(wire.snapshot(route.branch(side))[0] == base,
                        "通道已有任务或基线不同。请使用新通道，或恢复该通道的本地状态。")


def initialize(home: Path, role: str, repo: str, name: str, create: bool) -> Path:
    channel.require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+", repo)
                    and not repo.endswith(".git") and repo.split("/")[1] not in (".", ".."),
                    "请填写 OWNER/REPO，名称大小写与 GitHub 一致。")
    gb.validate_identifier(name, "channel")
    git = shutil.which("git")
    channel.require(git, "请安装 Git。")
    folder = home / role
    channel.require(not folder.exists(), "当前角色已有配置。请检查配置或用 --home 指定独立目录。")
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=home) as tmp:
        work = Path(tmp) / role
        work.mkdir(mode=0o700)
        control = work / "control.git"
        url = "https://github.com/" + repo + ".git"
        result = subprocess.run([git, "-c", "credential.https://github.com.useHttpPath=true",
                                 "clone", "--bare", "--single-branch", "--no-tags", url, str(control)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=False)
        if result.returncode:
            raise gb.BridgeError("Git clone failed: " + gb.classify_git_error(result.stderr))

        def local(*args: str) -> str:
            return subprocess.check_output([git, "--git-dir", str(control), *args],
                                           stderr=subprocess.PIPE).decode().strip()

        local("config", "--local", "credential.https://github.com.useHttpPath", "true")
        default = local("symbolic-ref", "--short", "HEAD")
        base = local("rev-parse", "--verify", "HEAD^{commit}")
        config = write_config(work, role, repo, name, base, git)
        transport = gb.GitTransport(gb.load_settings(config))
        route = channel.Channel(transport, config.with_suffix(".api.json"))
        with closing(route.quota), closing(gb.GitHubAtomicTransport(transport, transport.settings)) as api:
            prepare_branches(transport, channel.Wire(route, api), default, create)
        # Only publish local configuration after the private branch checks succeed.
        values = gb.parse_json(config.read_bytes(), "configuration")
        values.update(git_dir=str(folder / "control.git"), state_dir=str(folder / "state"))
        config.write_bytes(gb.json_bytes(values))
        work.rename(folder)
    return folder / config.name


def startup(config: Path) -> dict:
    return {"command": sys.executable,
            "args": ["-E", "-s", "-B", str(ROOT / "scripts" / "green_bridge_mcp.py"),
                     "--config", str(config)]}


def registration(config: Path, add: bool = False) -> dict:
    if sys.version_info >= (3, 11):
        import tomllib
    else:
        import tomli as tomllib
    path = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "config.toml"
    existing = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    server = existing.get("mcp_servers", {}).get("green_bridge")
    expected = startup(config)
    if server is None and add:
        cli = shutil.which("codex")
        if not cli:
            print("[mcp_servers.green_bridge]")
            for key, value in expected.items():
                print(key, "=", json.dumps(value, ensure_ascii=False))
            print("tool_timeout_sec = 180")
            raise gb.BridgeError("请将上面的配置加入本机 Codex 配置文件，再运行 check。")
        subprocess.run([cli, "mcp", "add", "green_bridge", "--", expected["command"], *expected["args"]],
                       check=True, capture_output=True)
        return registration(config)
    channel.require(server is not None, "未注册 green_bridge。请先运行 register。")
    channel.require(server.get("enabled", True) and all(server.get(k) == v for k, v in expected.items()),
                    "已有同名服务的启动配置不匹配或已停用。请手动核对，未覆盖配置。")
    return expected


def validate_echo(reply: dict) -> None:
    channel.require(reply.get("state") == "completed" and reply.get("exit_code") == 0
                    and reply.get("output_complete") is True
                    and all(reply.get(key, {}).get("verified") for key in ("stdout", "stderr"))
                    and reply["stdout"].get("data", "").strip() == MARKER, "未收到完整的校验结果。")
    channel.require(reply.get("receiver_version") == gb.VERSION,
                    "接收端版本与本地不一致或未提供版本。请核对两端安装包。")


async def probe(spec: dict, verify: bool, cwd: str, resume: str | None) -> None:
    from mcp import Client, StdioServerParameters
    if resume:
        gb.validate_identifier(resume, "command ID")
    async with Client(StdioServerParameters(**spec), read_timeout_seconds=180) as client:
        available = {t.name for t in (await client.list_tools()).tools}
        if TOOLS <= available and verify:
            command = resume or "check-" + uuid.uuid4().hex[:12]
            print("task_id=bridge-check command_id=" + command, flush=True)
            args = {"task_id": "bridge-check", "command_id": command, "wait_seconds": 30}
            if resume:
                result = await client.call_tool("status", {**args, "include_output": True})
            else:
                result = await client.call_tool("execute", {**args, "cwd": cwd,
                    "description": "Green Bridge 连通性验证", "script": "Write-Output '" + MARKER + "'"})
    # Check replies after the client's task group exits so callers get the original error.
    channel.require(TOOLS <= available, "MCP 工具不完整。")
    print("MCP_OK", gb.VERSION, ", ".join(sorted(TOOLS)))
    if not verify:
        return
    body = result.structured_content or {}
    if body.get("stage") == "config":
        raise gb.BridgeError(body.get("error", "请检查蓝区配置。"))
    if body.get("state") not in gb.TERMINAL_STATES:
        raise gb.BridgeError("未确认结果。请保留原 ID，使用 verify --resume " + command + " 查询。")
    validate_echo(body)
    print("ROUND_TRIP_OK", gb.VERSION)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, default=Path.home() / ".green-bridge", help="Local data directory")
    parser.add_argument("--version", action="version", version=gb.VERSION)
    commands = parser.add_subparsers(dest="action", required=True)
    for role in ("blue", "green"):
        init = commands.add_parser(role, help="Initialize a new " + role + " installation")
        init.add_argument("--repo", required=True, help="OWNER/REPO of a private transport repository")
        init.add_argument("--channel", default="team")
        if role == "blue":
            init.add_argument("--create", action="store_true", help="Create both channel branches")
    commands.add_parser("register", help="Register this MCP if the service name is free")
    commands.add_parser("check", help="Check local registration and tool discovery without submitting work")
    verify = commands.add_parser("verify", help="Send a fixed echo and verify both versions and the output")
    verify.add_argument("--resume", help="Only query this previous verification ID")
    verify.add_argument("--cwd", default=r"C:\Windows", help="Existing directory on the receiver")
    args = parser.parse_args()
    try:
        home = args.home.expanduser().resolve()
        if args.action in ("blue", "green"):
            config = initialize(home, args.action, args.repo, args.channel, getattr(args, "create", False))
            print("CHANNEL_OK", gb.VERSION, config)
        else:
            config = home / "blue" / "blue.json"
            gb.load_settings(config)
            if not find_spec("mcp") or not find_spec("jsonschema"):
                raise ImportError
            spec = registration(config, args.action == "register")
            asyncio.run(probe(spec, args.action == "verify", getattr(args, "cwd", ""), getattr(args, "resume", None)))
        return 0
    except gb.BridgeError as exc:
        print(exc, file=sys.stderr)
    except ImportError:
        print("请在蓝区虚拟环境安装 scripts/requirements_mcp.txt。", file=sys.stderr)
    except subprocess.CalledProcessError:
        print("请检查仓库是否有初始提交，以及 Git 和 Codex CLI 配置。", file=sys.stderr)
    except (OSError, ValueError, sqlite3.Error, TimeoutError) as exc:
        print("Setup failed:", type(exc).__name__, file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
