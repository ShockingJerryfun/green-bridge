"""New installs use local bare repositories, synthetic GitHub replies and isolated Codex homes."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from scripts import api_channel as ac
from scripts import green_bridge as gb
from scripts import setup_bridge as setup
from tests.test_green_bridge import git


class InstallTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.home = self.root / "test data"
        self.remote = self.root / "remote.git"
        git("init", "--bare", str(self.remote))
        seed = self.root / "seed"
        git("init", str(seed))
        (seed / "README.md").write_text("test\n", encoding="utf-8")
        git("add", "README.md", cwd=seed)
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "init", cwd=seed)
        self.base = git("rev-parse", "HEAD", cwd=seed)
        git("push", str(self.remote), "HEAD:refs/heads/main", cwd=seed)
        git("symbolic-ref", "HEAD", "refs/heads/main", cwd=self.remote)
        self.repo = "example/transport"
        self.private = True

        original_run = subprocess.run
        original_git = gb.GitTransport.run

        def redirect_clone(cmd, *args, **kwargs):
            if isinstance(cmd, list) and "clone" in cmd:
                self.assertEqual(cmd[-2], "https://github.com/example/transport.git")
                cmd = [*cmd[:-2], str(self.remote), cmd[-1]]
            return original_run(cmd, *args, **kwargs)

        def remote_alias(transport, args, *a, **kw):
            if args[:2] == ["remote", "get-url"]:
                return b"https://github.com/example/transport.git\n"
            return original_git(transport, args, *a, **kw)

        def snapshot(wire, query, variables):
            ref = variables["id"]
            head = git("rev-parse", "--verify", ref, cwd=self.remote)
            return {"repository": {"nameWithOwner": self.repo, "isPrivate": self.private,
                    "visibility": "PRIVATE" if self.private else "PUBLIC",
                    "ref": {"name": ref[len("refs/heads/"):], "target": {"oid": head}}}}

        for fixture in (patch.object(subprocess, "run", redirect_clone),
                        patch.object(gb.GitTransport, "run", remote_alias),
                        patch.object(gb, "GitHubAtomicTransport", return_value=MagicMock(repository=self.repo)),
                        patch.object(ac.Wire, "graphql", snapshot),
                        patch.dict(os.environ, {"CODEX_HOME": str(self.root)})):
            fixture.start()
            self.addCleanup(fixture.stop)

    def test_pair_new_installs_dedicated_branches_and_preserve_configuration(self) -> None:
        blue = setup.initialize(self.home, "blue", self.repo, "team", True)
        green = setup.initialize(self.home, "green", self.repo, "team", False)
        self.assertEqual(blue.with_suffix(".api.json").read_bytes(), green.with_suffix(".api.json").read_bytes())
        for path in (blue, green):
            settings = gb.load_settings(path)
            self.assertTrue(settings.api_only)
            self.assertTrue(settings.git_dir.is_dir())
            self.assertTrue((settings.state_dir / "api-team" / "budget.sqlite3").is_file())
        for side in ("requests", "results"):
            self.assertEqual(git("rev-parse", "refs/heads/bridge-api/team/" + side, cwd=self.remote), self.base)
        before = blue.read_bytes()
        with self.assertRaisesRegex(gb.BridgeError, "已有配置"):
            setup.initialize(self.home, "blue", self.repo, "team", True)
        with self.assertRaisesRegex(gb.BridgeError, "分支已存在"):
            setup.initialize(self.root / "other", "blue", self.repo, "team", True)
        self.assertEqual(blue.read_bytes(), before)
        self.assertFalse((self.root / "other" / "blue").exists())
        blue.with_suffix(".api.json").unlink()
        with self.assertRaisesRegex(gb.BridgeError, "profile missing"):
            gb.load_settings(blue)

    def test_public_repo_never_gets_branches_or_local_config(self) -> None:
        self.private = False
        with self.assertRaisesRegex(gb.BridgeError, "private"):
            setup.initialize(self.home, "blue", self.repo, "team", True)
        self.assertFalse((self.home / "blue").exists())
        self.assertEqual(git("branch", "--list", "bridge-api/*", cwd=self.remote), "")

    def test_configured_stdio_server_is_discovered_without_a_remote(self) -> None:
        config = setup.initialize(self.home, "blue", self.repo, "team", True)
        spec = setup.startup(config)
        path = self.root / "config.toml"
        path.write_text('[mcp_servers.green_bridge]\ncommand = "another"\n', encoding="utf-8")
        with self.assertRaisesRegex(gb.BridgeError, "同名"):
            setup.registration(config, add=True)
        self.assertIn("another", path.read_text())
        path.write_text("[mcp_servers.green_bridge]\n" + "".join(
            k + " = " + json.dumps(v, ensure_ascii=False) + "\n" for k, v in spec.items()), encoding="utf-8")
        loaded = setup.registration(config, add=True)
        asyncio.run(setup.probe(loaded, False, "", None))
        self.assertEqual(git("rev-parse", "bridge-api/team/requests", cwd=self.remote), self.base)


class VerificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.good = {"state": "completed", "exit_code": 0, "output_complete": True,
                     "stdout": {"verified": True, "data": setup.MARKER + "\r\n"},
                     "stderr": {"verified": True, "data": ""}, "receiver_version": gb.VERSION}

    def test_version_and_output_are_both_required(self) -> None:
        setup.validate_echo(self.good)
        for change in ({"receiver_version": "0.0.0"}, {"stdout": {"verified": True, "data": "x"}},
                       {"stderr": {"verified": False}}, {"exit_code": 1}, {"output_complete": False}):
            with self.assertRaises(gb.BridgeError):
                setup.validate_echo({**self.good, **change})

    def test_local_setup_error_keeps_its_message_through_stdio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = setup.write_config(Path(tmp), "blue", "example/test", "team", "0"*40, "git")
            with self.assertRaisesRegex(gb.BridgeError, "git_dir does not exist"):
                asyncio.run(setup.probe(setup.startup(config), True, "", "check-1"))

    def test_resume_only_reads_the_existing_id(self) -> None:
        with patch("mcp.Client") as client:
            instance = client.return_value.__aenter__.return_value
            tools = [MagicMock() for _ in setup.TOOLS]
            for item, name in zip(tools, setup.TOOLS):
                item.name = name
            instance.list_tools = AsyncMock(return_value=MagicMock(tools=tools))
            instance.call_tool = AsyncMock(return_value=MagicMock(structured_content=self.good))
            asyncio.run(setup.probe({"command": sys.executable}, True, "", "check-1"))
            instance.call_tool.assert_awaited_once_with("status", {"task_id": "bridge-check",
                "command_id": "check-1", "include_output": True, "wait_seconds": 30})
            instance.call_tool.return_value = MagicMock(structured_content={"state": "not_found"})
            with self.assertRaisesRegex(gb.BridgeError, "verify --resume check-1"):
                asyncio.run(setup.probe({"command": sys.executable}, True, "", "check-1"))
