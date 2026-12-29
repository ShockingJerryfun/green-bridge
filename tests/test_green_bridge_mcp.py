"""Exercise the installed protocol over stdio using only disposable local Git remotes."""
from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from scripts import green_bridge as bridge
from tests.test_green_bridge import git

try:
    from mcp import Client, StdioServerParameters
except ImportError as exc:
    raise unittest.SkipTest("MCP tests need scripts/requirements_mcp.txt") from exc

from scripts import green_bridge_mcp as server

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
TASK = {"task_id": "local-test", "command_id": "check"}


class GreenBridgeMcpTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="bridge-mcp-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.seed = self.root / "seed"
        self.remote = self.root / "remote.git"
        git("init", "--bare", str(self.remote))
        git("init", str(self.seed))
        git("config", "user.name", "Bridge Test", cwd=self.seed)
        git("config", "user.email", "test@example.invalid", cwd=self.seed)
        git("commit", "--allow-empty", "-m", "seed", cwd=self.seed)
        git("remote", "add", "origin", str(self.remote), cwd=self.seed)
        git("push", "origin", "HEAD:refs/heads/pingpong/requests", "HEAD:refs/heads/pingpong/results", cwd=self.seed)
        for side in ("blue", "green"):
            clone = self.root / (side + ".git")
            git("clone", "--bare", str(self.remote), str(clone))
            config = {"git_dir": str(clone), "state_dir": str(self.root / side),
                      "transport_url": str(self.remote), "poll_seconds": 1, "result_confirmation": "push_ack"}
            (self.root / (side + ".json")).write_text(json.dumps(config), encoding="utf-8")
        self.worker = [sys.executable, str(SCRIPTS / "green_bridge.py"), "--config", str(self.root / "green.json"),
                       "serve"]
        self.blue = self.root / "blue.json"
        self.server = StdioServerParameters(command=sys.executable, cwd=self.root,
                                           args=["-E", "-s", "-B", str(SCRIPTS / "green_bridge_mcp.py"),
                                                 "--config", str(self.blue)])
        self.run_once()

    def run_once(self) -> None:
        subprocess.run([*self.worker, "--once"], check=True, capture_output=True, timeout=30)

    def command(self, source: str) -> dict[str, Any]:
        return {**TASK, "description": "验证命令回传", "cwd": str(self.root), "argv": [sys.executable, "-c", source]}

    def request_head(self) -> str:
        return git("--git-dir", str(self.remote), "rev-parse", "refs/heads/pingpong/requests")

    async def test_execute_waits_verifies_and_deduplicates(self) -> None:
        args = self.command("import sys; open('marker','ab').write(b'x'); sys.stdout.buffer.write('成功'.encode())")
        worker = subprocess.Popen(self.worker, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            async with Client(self.server, read_timeout_seconds=30) as client:
                tools = {item.name: item for item in (await client.list_tools()).tools}
                self.assertEqual(set(tools), {"execute", "submit", "submit_batch", "status", "output"})
                self.assertTrue(tools["status"].annotations.read_only_hint)
                self.assertFalse(tools["execute"].annotations.read_only_hint)
                result = await client.call_tool("execute", args)
                self.assertFalse(result.is_error, result.content)
                body = result.structured_content
                self.assertEqual((body["state"], body["exit_code"]), ("completed", 0))
                self.assertTrue(body["stdout"]["verified"] and body["stderr"]["verified"])
                self.assertEqual(body["stdout"]["data"], "成功")
                head = self.request_head()
                again = await client.call_tool("execute", args)
                self.assertEqual(again.structured_content["request_sha256"], body["request_sha256"])
                conflict = await client.call_tool("submit", {**args, "description": "不同指令", "fast": True})
                self.assertTrue(conflict.is_error)
                self.assertEqual(head, self.request_head())
                self.assertEqual((self.root / "marker").read_bytes(), b"x")
        finally:
            worker.terminate()
            worker.wait(timeout=10)

    async def test_wait_expiry_and_nonzero_exit_with_binary_output(self) -> None:
        args = self.command("import sys; sys.stderr.buffer.write(b'\\x00\\xff'); sys.exit(7)")
        async with Client(self.server, read_timeout_seconds=20) as client:
            pending = await client.call_tool("execute", {**args, "wait_seconds": 0})
            self.assertFalse(pending.is_error, pending.content)
            receipt = pending.structured_content
            self.assertTrue(receipt["submitted"])
            self.assertEqual(receipt["state"], "not_found")
            await asyncio.to_thread(self.run_once)
            wrong = await client.call_tool("status", {**TASK, "request_sha256": "0" * 64})
            self.assertTrue(wrong.is_error)
            status = await client.call_tool("status", {**TASK, "request_sha256": receipt["request_sha256"],
                                                       "include_output": True})
            body = status.structured_content
            self.assertEqual((body["state"], body["exit_code"]), ("failed", 7))
            self.assertEqual(base64.b64decode(body["stderr"]["data"]), b"\x00\xff")
            self.assertEqual(body["stderr"]["encoding"], "base64")
            self.assertNotIn("inline_base64", status.content[0].text)
            failed = await client.call_tool("execute", args)
            self.assertTrue(failed.is_error)
            self.assertEqual(failed.structured_content["exit_code"], 7)

    async def test_batch_is_atomic_and_long_output_is_pageable(self) -> None:
        source = "import sys; sys.stdout.buffer.write(('中文'*2000).encode())"
        commands = [self.command(source), {**self.command("pass"), "command_id": "other"}]
        for command in commands:
            command.pop("task_id")
        args = {"task_id": TASK["task_id"], "commands": commands}
        original = self.request_head()
        async with Client(self.server, read_timeout_seconds=20) as client:
            duplicate = await client.call_tool("submit_batch", {**args, "commands": [commands[0]] * 2})
            self.assertTrue(duplicate.is_error)
            invalid = [commands[0], {**commands[1], "argv": []}]
            bad = await client.call_tool("submit_batch", {**args, "commands": invalid})
            self.assertTrue(bad.is_error)
            self.assertEqual(original, self.request_head())
            receipt = await client.call_tool("submit_batch", args)
            self.assertEqual(len(receipt.structured_content["commands"]), 2)
            self.assertEqual(git("--git-dir", str(self.remote), "rev-parse", self.request_head() + "^"), original)
            await asyncio.to_thread(self.run_once)
            status = (await client.call_tool("status", TASK)).structured_content
            self.assertNotIn("stdout", status)
            query = {**TASK, "results_commit": status["results_commit"]}
            page = (await client.call_tool("output", {**query, "limit": 4096})).structured_content["stdout"]
            self.assertEqual(page["next_offset"], 4095)
            rest = (await client.call_tool("output", {**query, "offset": page["next_offset"]})).structured_content
            self.assertEqual(page["data"] + rest["stdout"]["data"], "中文" * 2000)
            raw = ("中文" * 2000).encode()
            self.assertEqual(page["sha256"], hashlib.sha256(raw).hexdigest())
            saved = await client.call_tool("output", {**query, "format": "file"})
            path = Path(saved.structured_content["stdout"]["file"])
            self.assertEqual(path.parent, self.root / "blue" / "exports")
            self.assertEqual(path.read_bytes(), raw)
            self.assertFalse((await client.call_tool("status", {**TASK, "command_id": "other"})).is_error)

    async def test_rejects_wrong_remote_malformed_requests_and_corrupt_output(self) -> None:
        original = self.request_head()
        args = self.command("import sys; sys.stdout.write('test-data')")
        async with Client(self.server, read_timeout_seconds=20) as client:
            invalid = ({"cwd": "relative"}, {"config": "leak-me"}, {"script": "leak-me"}, {"action": "task.execute"})
            for extra in invalid:
                reply = await client.call_tool("submit", {**args, **extra})
                self.assertTrue(reply.is_error)
                self.assertNotIn("leak-me", reply.content[0].text)
            git("--git-dir", str(self.root / "blue.git"), "remote", "set-url", "--push", "origin", "wrong")
            self.assertTrue((await client.call_tool("submit", args)).is_error)
            self.assertEqual(self.request_head(), original)
            git("--git-dir", str(self.root / "blue.git"), "remote", "set-url", "--push", "origin", str(self.remote))
            result = await client.call_tool("submit", args)
            self.assertFalse(result.is_error, result.content)
            await asyncio.to_thread(self.run_once)
            git("fetch", "origin", "pingpong/results", cwd=self.seed)
            git("checkout", "--detach", "FETCH_HEAD", cwd=self.seed)
            path = self.seed / "pingpong/task-results/local-test.json"
            data = json.loads(path.read_bytes())
            data["results"]["check"]["command_result"]["stdout"]["sha256"] = "0" * 64
            path.write_text(json.dumps(data), encoding="utf-8")
            git("commit", "-am", "corrupt result", cwd=self.seed)
            git("push", "origin", "HEAD:refs/heads/pingpong/results", cwd=self.seed)
            corrupt = await client.call_tool("output", {**TASK, "format": "file"})
            self.assertTrue(corrupt.is_error)
            self.assertNotIn("test-data", corrupt.content[0].text)
            self.assertFalse(list((self.root / "blue" / "exports").iterdir()))

    async def test_receipt_survives_unavailable_results_branch(self) -> None:
        git("--git-dir", str(self.remote), "update-ref", "-d", "refs/heads/pingpong/results")
        async with Client(self.server, read_timeout_seconds=20) as client:
            result = await client.call_tool("execute", {**self.command("pass"), "wait_seconds": 0})
            self.assertTrue(result.is_error)
            receipt = result.structured_content
            self.assertEqual(receipt["stage"], "status")
            self.assertTrue(receipt["submitted"])
            self.assertEqual(receipt["request_commit"], self.request_head())
            self.assertEqual(receipt["command_id"], TASK["command_id"])

    def test_fetch_timeout_after_submission_keeps_receipt_and_recovers(self) -> None:
        run = subprocess.run
        timeouts = []

        def interrupt_results(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
            if "fetch" in command and any(part.startswith("+refs/heads/pingpong/results:") for part in command):
                timeouts.append(kwargs["timeout"])
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return run(command, **kwargs)

        with mock.patch.object(subprocess, "run", side_effect=interrupt_results):
            pending = server.invoke(self.blue, "execute", self.command("print('received')"))
            self.assertFalse(pending.is_error)
            receipt = pending.structured_content
            self.assertTrue(receipt["submitted"])
            self.assertEqual(receipt["state"], "result_unavailable")
            self.assertEqual(receipt["query_error"], "Git fetch failed (timeout)")
            self.assertEqual(receipt["request_commit"], self.request_head())
            query = {**TASK, "request_sha256": receipt["request_sha256"], "include_output": True}
            status = server.invoke(self.blue, "status", query)
            self.assertTrue(status.is_error)
            self.assertEqual(status.structured_content["request_sha256"], receipt["request_sha256"])
            self.assertNotIn("submitted", status.structured_content)
        self.assertEqual(timeouts, [20, 20])
        self.run_once()
        recovered = server.invoke(self.blue, "status", query)
        self.assertEqual(recovered.structured_content["stdout"]["data"].strip(), "received")
        self.assertEqual(receipt["request_commit"], self.request_head())

    def test_unconfirmed_batch_identifies_commands_without_claiming_success(self) -> None:
        original = self.request_head()
        first = self.command("pass")
        task = first.pop("task_id")
        args = {"task_id": task, "commands": [first, {**first, "command_id": "other"}]}
        error = bridge.GitOperationError("fetch", "timeout")
        with mock.patch.object(bridge.GitTransport, "branch_tip", side_effect=error):
            reply = server.invoke(self.blue, "submit_batch", args)
        self.assertTrue(reply.is_error)
        self.assertEqual(reply.structured_content["stage"], "submit")
        self.assertEqual(reply.structured_content["command_ids"], [TASK["command_id"], "other"])
        self.assertNotIn("submitted", reply.structured_content)
        self.assertEqual(self.request_head(), original)

    def result_snapshot(self, source: str) -> tuple[str, bytes, str]:
        receipt = server.invoke(self.blue, "submit", self.command(source)).structured_content
        self.run_once()
        head = git("--git-dir", str(self.remote), "rev-parse", "refs/heads/pingpong/results")
        data = git("--git-dir", str(self.remote), "show", head + ":pingpong/task-results/local-test.json")
        self.blue.write_text(json.dumps({**json.loads(self.blue.read_bytes()), "api_submit": True}), encoding="utf-8")
        return head, data.encode("utf-8"), receipt["request_sha256"]

    def test_small_result_and_pinned_read_avoid_fetch_and_survive_cache_loss(self) -> None:
        head, data, digest = self.result_snapshot("print('verified')")
        api = mock.Mock()
        api.result_snapshot.return_value = head, data
        query = {**TASK, "request_sha256": digest}
        with mock.patch.object(server, "api_client", return_value=api), mock.patch.object(
                bridge.GitTransport, "branch_tip", side_effect=AssertionError("unexpected fetch")):
            result = server.invoke(self.blue, "status", {**query, "include_output": True}).structured_content
            self.assertEqual(result["results_commit"], head)
            self.assertTrue(result["stdout"]["verified"])
            output = server.invoke(self.blue, "output", {**query, "results_commit": head}).structured_content
            self.assertEqual(output["stdout"]["data"].strip(), "verified")
            self.assertEqual(api.result_snapshot.call_count, 1)
            wrong = server.invoke(self.blue, "status", {**query, "request_sha256": "0" * 64})
            self.assertTrue(wrong.is_error)
        with mock.patch.object(server, "SNAPSHOTS", {}):
            recovered = server.invoke(self.blue, "output", {**query, "results_commit": head})
            self.assertEqual(recovered.structured_content["stdout"], output["stdout"])

    def test_api_result_does_not_bypass_inline_integrity_checks(self) -> None:
        head, data, digest = self.result_snapshot("print('not-verified')")
        group = json.loads(data)
        group["results"]["check"]["command_result"]["stdout"]["sha256"] = "0" * 64
        api = mock.Mock()
        api.result_snapshot.return_value = head, bridge.json_bytes(group)
        with mock.patch.object(server, "api_client", return_value=api):
            result = server.invoke(self.blue, "status", {**TASK, "request_sha256": digest, "include_output": True})
        self.assertTrue(result.is_error)
        self.assertNotIn("not-verified", result.content[0].text)

    def test_chunked_result_and_rate_limit_use_git(self) -> None:
        head, data, digest = self.result_snapshot("print('a' * 8000)")
        api = mock.Mock()
        api.result_snapshot.side_effect = [(head, data), bridge.ApiRateLimit(120)]
        with mock.patch.object(server, "api_client", return_value=api):
            for _ in range(2):
                result = server.invoke(self.blue, "output", {**TASK, "request_sha256": digest})
                self.assertFalse(result.is_error)
                self.assertTrue(result.structured_content["stdout"]["verified"])
                self.assertEqual(result.structured_content["stdout"]["data"].strip(), "a" * 8000)
        git_client = server.checked_transport(self.blue)
        self.assertFalse(bridge.ClientRequestHeads(git_client.settings, git_client).api_ready())

    async def test_remote_timeout_is_unknown_and_not_retried(self) -> None:
        source = "import time; open('marker','ab').write(b'x'); time.sleep(10)"
        args = {**self.command(source), "timeout_seconds": 1, "wait_seconds": 0}
        async with Client(self.server, read_timeout_seconds=20) as client:
            self.assertFalse((await client.call_tool("execute", args)).is_error)
            await asyncio.to_thread(self.run_once)
            reply = await client.call_tool("status", {**TASK, "include_output": True})
            body = reply.structured_content
            self.assertEqual(body["state"], "unknown")
            self.assertTrue(body["timed_out"])
            self.assertFalse(body["output_complete"])
            await asyncio.to_thread(self.run_once)
            self.assertEqual((self.root / "marker").read_bytes(), b"x")


class ResultPollingTests(unittest.TestCase):
    """Exercise the real SQLite result cursor with a deterministic API and clock."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.clock = 0.0
        self.duration = 0.551
        self.ready = 1.5
        self.starts: list[float] = []
        self.base = "a" * 40
        self.head = "b" * 40
        self.request = {"digest": "c" * 64}
        self.key = bridge.group_job_id(TASK["task_id"], TASK["command_id"])
        self.journal = self.open_results()
        for name, function in (("monotonic", lambda: self.clock), ("time", lambda: 1000 + self.clock),
                               ("sleep", self.advance)):
            replacement = mock.patch.object(server.time, name, side_effect=function)
            replacement.start()
            self.addCleanup(replacement.stop)

    def advance(self, seconds: float) -> None:
        self.clock += seconds

    def open_results(self) -> server.channel.Journal:
        wire = mock.Mock(counters={"api_read": 0})
        wire.channel.path = self.path
        wire.channel.base = self.base
        wire.channel.quota.limited.return_value = False

        def snapshot(branch: str) -> server.channel.Frame:
            wire.counters["api_read"] += 1
            self.starts.append(round(self.clock, 3))
            visible = self.clock >= self.ready
            self.advance(self.duration)
            if not visible:
                return self.base, None, None
            value = {"id": TASK["command_id"], "request_sha256": self.request["digest"],
                     "action": "command.execute", "state": "completed"}
            packet = {"version": 3, "direction": "results", "parent": self.base, "parts": {},
                      "entries": [{"task": TASK["task_id"], "value": value}]}
            return self.head, self.base, server.channel.compact(packet)

        wire.snapshot.side_effect = snapshot
        journal = server.channel.Journal(wire, "results")
        self.addCleanup(journal.close)
        return journal

    def poll(self, **args: Any) -> tuple[str, server.JsonObject]:
        return server.channel_poll(self.journal, self.key, self.request, {**TASK, **args})

    def test_response_time_does_not_skip_the_next_poll(self) -> None:
        head, result = self.poll(submitted=True, wait_seconds=5)
        self.assertEqual((head, result["state"]), (self.head, "completed"))
        self.assertEqual(len(self.starts), 2)
        self.assertGreater(self.starts[0], 0)
        self.assertLessEqual(self.starts[1] - self.starts[0], 1)
        self.assertLess(self.clock, 2.5)

    def test_slow_requests_never_start_a_catch_up_burst(self) -> None:
        self.duration = 1.3
        self.ready = 1.2
        _, result = self.poll(wait_seconds=5)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(self.starts[0], 0)
        self.assertGreater(self.starts[1], self.duration)
        self.assertLess(self.starts[1], 1.6)

    def test_newer_refresh_by_another_session_is_shared(self) -> None:
        other = self.open_results()
        self.duration = 0.3
        own = server.sync_results(self.journal, None)
        self.advance(0.1)
        other.sync()
        self.advance(0.1)
        self.assertIsNone(server.sync_results(self.journal, own))
        self.assertEqual(self.starts, [0.0, 0.4])
        self.ready = self.clock
        other.sync()
        before = self.clock
        head, result = self.poll(submitted=True, wait_seconds=5)
        self.assertEqual((head, result["state"]), (self.head, "completed"))
        self.assertEqual(self.clock, before)
        self.assertEqual(self.journal.wire.counters["api_read"], 1)

    def test_simultaneous_sessions_observe_one_remote_read(self) -> None:
        self.ready = 0
        start = threading.Barrier(2)

        def poll_from_session() -> tuple[str, server.JsonObject]:
            with closing(server.channel.Journal(self.journal.wire, "results")) as journal:
                start.wait(timeout=3)
                return server.channel_poll(journal, self.key, self.request, TASK)

        with ThreadPoolExecutor(max_workers=2) as workers:
            pending = [workers.submit(poll_from_session) for _ in range(2)]
            results = [item.result(timeout=5) for item in pending]
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0][0], self.head)
        self.assertEqual(self.starts, [0])

    def test_long_running_job_backs_off_and_stops_at_deadline(self) -> None:
        self.ready = 60
        _, result = self.poll(submitted=True, wait_seconds=30)
        self.assertEqual(result["state"], "not_found")
        self.assertAlmostEqual(self.clock, 30)
        self.assertLessEqual(len(self.starts), 15)
        self.assertAlmostEqual(self.starts[-1] - self.starts[-2], 5)

    def test_immediate_lookup_pinned_read_and_digest_checks(self) -> None:
        self.ready = 0
        head, result = self.poll(submitted=True, wait_seconds=0)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(self.starts, [0])
        with self.assertRaises(bridge.BridgeError):
            self.poll(results_commit=self.base)
        with self.assertRaises(bridge.BridgeError):
            self.poll(request_sha256="d" * 64)
        self.assertEqual(self.poll(results_commit=head), (head, result))
        self.assertEqual(self.starts, [0])

    def test_deadline_and_cooldown_do_not_issue_extra_reads(self) -> None:
        self.journal.wire.channel.quota.limited.return_value = True
        with mock.patch.object(self.journal, "sync") as sync:
            _, result = self.poll(submitted=True, wait_seconds=3)
        self.assertEqual(result["state"], "not_found")
        self.assertEqual(self.clock, 3)
        sync.assert_called_once_with(interval=3)


class ApiConnectionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.pool = server.ApiConnections()
        self.addCleanup(self.pool.close)
        self.sock, self.peer = socket.socketpair()
        self.addCleanup(self.sock.close)
        self.addCleanup(self.peer.close)
        self.first = self.client_for()
        self.first.connection.sock = self.sock

    @staticmethod
    def client_for(host: str = "local") -> mock.Mock:
        client = mock.Mock(repository="repo")
        client.watcher.proxy_headers = {}
        client.watcher.authorization = "test"
        client.watcher.proxy_host = host
        client.watcher.proxy_port = 80
        client.connection.sock = None
        return client

    def test_idle_connection_is_exclusive_and_bound_to_its_route(self) -> None:
        second = self.client_for()
        self.pool.release(self.first)
        self.pool.borrow(second)
        self.assertIs(self.first.connection, second.connection)
        other = self.client_for()
        self.pool.borrow(other)
        self.assertIsNot(other.connection, second.connection)
        self.pool.release(second)
        self.pool.borrow(self.client_for("changed"))
        self.first.connection.close.assert_called_once()

    def test_passive_reuse_and_cache_hit_preserves_original_deadline(self) -> None:
        cached = self.client_for()
        with mock.patch.object(server.time, "monotonic", return_value=100) as clock:
            self.pool.release(self.first)
            clock.return_value = 124
            expires = self.pool.borrow(cached)
            self.assertIs(cached.connection, self.first.connection)
            self.assertIsNotNone(expires)
            self.pool.release(cached, idle_until=expires)
            clock.return_value = 127
            self.assertIsNone(self.pool.borrow(self.client_for()))
        self.first.connection.close.assert_called_once()
        self.first.connection.request.assert_not_called()
        self.peer.setblocking(False)
        with self.assertRaises(BlockingIOError):
            self.peer.recv(1)

    def test_peer_disconnect_is_discarded_before_first_request(self) -> None:
        self.pool.release(self.first)
        self.peer.close()
        next_client = self.client_for()
        self.assertIsNone(self.pool.borrow(next_client))
        self.assertIsNot(self.first.connection, next_client.connection)
        self.first.connection.close.assert_called_once()
        self.first.connection.request.assert_not_called()

    def test_closed_local_socket_and_authenticated_proxy_are_not_reused(self) -> None:
        self.pool.release(self.first)
        self.sock.close()
        self.assertIsNone(self.pool.borrow(self.client_for()))
        self.first.connection.close.assert_called_once()
        private = self.client_for()
        private.watcher.proxy_headers = {"Proxy-Authorization": "test"}
        private.connection.sock = self.peer
        self.pool.release(private)
        private.close.assert_called_once()
        self.assertIsNone(self.pool.borrow(self.client_for()))


    @staticmethod
    def route_for_idle() -> mock.Mock:
        route = mock.Mock(identity="test", repository="repo", base="0" * 40, interval="")
        route.branch.return_value = "bridge-api/test/requests"
        route.quota.limited.return_value = False
        return route

    def run_idle_clock(self, route: mock.Mock, *, disconnect: bool = False) -> list[float]:
        """Advance only the idle scheduler's clock, keeping real HTTP parsing and guards."""
        calls = []
        clock = mock.Mock()
        clock.monotonic.return_value = 0.0

        def advance(delay: float | None = None) -> bool:
            if delay is None:
                self.pool.close()
            else:
                clock.monotonic.return_value += delay
            return True

        def reply() -> mock.Mock:
            if disconnect:
                raise ConnectionResetError("idle socket closed")
            calls.append(clock.monotonic())
            response = mock.Mock(status=200 if len(calls) == 1 else 304)
            response.getheader.side_effect = {"ETag": '"branch-token"', "X-Poll-Interval": route.interval}.get
            response.read.return_value = json.dumps({"name": route.branch("requests"),
                                                     "commit": {"sha": "1" * 40}}).encode()
            return response

        self.first.connection.getresponse.side_effect = reply
        with (mock.patch.object(server, "time", clock), mock.patch.object(server.channel, "time", clock),
              mock.patch.object(self.pool.lock, "wait", side_effect=advance),
              mock.patch.object(server, "checked_transport"),
              mock.patch.object(server.channel, "Channel", return_value=route),
              mock.patch.object(bridge, "GitHubRequestTransport", side_effect=self.idle_client)):
            self.pool.release(self.first, activity="test")
            self.pool.maintain(Path("blue.json"))
        return calls

    def idle_client(self, _git: bridge.GitTransport, _settings: bridge.Settings) -> mock.Mock:
        return self.client_for()

    def test_keepalive_uses_etag_on_same_socket_and_stops_at_ten_minutes(self) -> None:
        route = self.route_for_idle()
        times = self.run_idle_clock(route)
        self.assertEqual(times, list(range(20, 600, 20)))
        calls = self.first.connection.request.call_args_list
        self.assertEqual(len(calls), len(times))
        for index, call in enumerate(calls):
            self.assertEqual(call.args[:3], ("GET", "/repos/repo/branches/bridge-api%2Ftest%2Frequests", None))
            self.assertEqual(call.args[3].get("If-None-Match"), '"branch-token"' if index else None)
        self.first.connection.close.assert_called_once()
        route.quota.reserve.assert_not_called()

    def test_disconnect_during_keepalive_never_reopens_socket(self) -> None:
        connection = server.http.client.HTTPSConnection("example.invalid")
        connection.sock = self.sock
        self.first.connection = connection
        with (mock.patch.object(connection, "getresponse") as read,
              mock.patch.object(connection, "connect", side_effect=AssertionError("background reconnect"))):
            self.assertEqual(self.run_idle_clock(self.route_for_idle(), disconnect=True), [])
        self.assertTrue(connection.auto_open)
        read.assert_called_once()

    def test_foreground_suppresses_idle_requests(self) -> None:
        def busy(*args: object) -> None:
            self.assertEqual(self.run_idle_clock(self.route_for_idle()), [])

        with mock.patch.object(server, "invoke", side_effect=busy):
            self.pool.foreground(Path("blue.json"), "status", {})
        self.first.connection.request.assert_not_called()

    def test_quota_blocks_idle_request(self) -> None:
        route = self.route_for_idle()
        route.quota.limited.return_value = True
        self.assertEqual(self.run_idle_clock(route), [])
        self.first.connection.request.assert_not_called()

    def test_wrong_channel_cannot_borrow_idle_connection(self) -> None:
        route = self.route_for_idle()
        route.identity = "different"
        self.assertEqual(self.run_idle_clock(route), [])
        self.first.connection.request.assert_not_called()

    def test_server_poll_interval_beyond_socket_lifetime_stops_probes(self) -> None:
        route = self.route_for_idle()
        route.interval = "60"
        self.assertEqual(self.run_idle_clock(route), [20])

    def test_idle_refresh_never_displaces_a_foreground_connection(self) -> None:
        started = threading.Event()
        resume = threading.Event()
        route = self.route_for_idle()

        def slow_response() -> mock.Mock:
            started.set()
            if not resume.wait(5):
                raise TimeoutError("test probe blocked")
            response = mock.Mock(status=200)
            response.getheader.side_effect = {"ETag": '"token"'}.get
            response.read.return_value = json.dumps({"name": route.branch("requests"),
                                                     "commit": {"sha": "2" * 40}}).encode()
            return response

        self.first.connection.getresponse.side_effect = slow_response
        closed = threading.Event()
        self.first.connection.close.side_effect = closed.set
        newer, peer = socket.socketpair()
        with (newer, peer, mock.patch.object(server, "KEEPALIVE_INTERVAL", 0),
              mock.patch.object(server, "checked_transport"),
              mock.patch.object(server.channel, "Channel", return_value=route),
              mock.patch.object(bridge, "GitHubRequestTransport", side_effect=self.idle_client)):
            self.pool.release(self.first, activity="test")
            task = threading.Thread(target=self.pool.maintain, args=(Path("blue.json"),), daemon=True)
            task.start()
            try:
                self.assertTrue(started.wait(2))
                foreground = self.client_for()
                foreground.connection.sock = newer
                self.assertIsNone(self.pool.borrow(foreground))
                self.pool.release(foreground)
                resume.set()
                self.assertTrue(closed.wait(2))
                following = self.client_for()
                self.pool.borrow(following)
                self.assertIs(following.connection, foreground.connection)
            finally:
                resume.set()
                self.pool.close()
                task.join(2)
            self.assertFalse(task.is_alive())
