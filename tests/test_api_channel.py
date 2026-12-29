"""API channel checks. All remotes here are disposable local Git repositories."""
from __future__ import annotations

from contextlib import closing, ExitStack
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from scripts import api_channel as ac
from scripts import api_service as service
from scripts import green_bridge as gb
from tests.test_green_bridge import git


def entry(name: str = "one", text: str = "ok") -> dict:
    return {"task": "sample", "value": {"id": name, "action": "command.execute", "version": 1,
            "command": {"mode": "argv", "argv": [sys.executable, "-c", "print('ok')"],
                        "report_running": False, "cwd": str(Path.cwd())}, "description": text}}


class Response:
    def __init__(self, status: int, headers: dict, data: dict) -> None:
        self.status = status
        self.headers = headers
        self.data = data

    def getheader(self, key: str, default: str = "") -> str:
        return self.headers.get(key, default)

    def read(self, size: int) -> bytes:
        return ac.compact(self.data)[:size]


class SharedConnectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.api = Mock(repository="owner/transport")
        self.channel = Mock(repository=self.api.repository, identity="local")
        self.channel.quota.limited.return_value = False
        self.shared = service.ServiceConnection(self.channel, self.api)
        self.reader = service.ServiceWire(self.channel, self.shared, intake=True)
        self.writer = service.ServiceWire(self.channel, self.shared, intake=False)
        self.connection = self.api.connection
        self.connection.sock = None
        self.connection.request.side_effect = self.request
        self.connection.close.side_effect = self.disconnect
        self.connection.getresponse.return_value = Response(200, {}, {})
        self.peers = []

    def request(self, method: str, path: str, body: bytes | None, headers: dict) -> None:
        if self.connection.sock is None:
            client, peer = socket.socketpair()
            self.addCleanup(client.close)
            self.addCleanup(peer.close)
            self.connection.sock = client
            self.peers.append(peer)

    def disconnect(self) -> None:
        if self.connection.sock is not None:
            self.connection.sock.close()
            self.connection.sock = None

    def test_idle_poll_and_result_share_socket_without_additional_reads(self) -> None:
        self.connection.getresponse.side_effect = [
            Response(200, {"ETag": "ref"}, {}), Response(304, {}, {}), Response(200, {}, {})]
        self.reader.request("/incoming", watch=True)
        with patch.object(service.time, "monotonic", return_value=self.shared.last_response + 2):
            self.reader.request("/incoming", watch=True)
        with self.assertLogs(gb.LOGGER, level=gb.TASK_LOG_LEVEL) as logs:
            self.writer.request("/graphql", b"{}", write=True)
        self.assertIn("API_SHARED_HTTPS", logs.output[0])
        self.assertEqual(len(self.peers), 1)
        calls = self.connection.request.call_args_list
        self.assertEqual([c.args[0] for c in calls], ["GET", "GET", "POST"])
        self.assertEqual(calls[1].args[3]["If-None-Match"], "ref")
        self.assertNotIn("If-None-Match", calls[2].args[3])
        self.assertIsNone(self.writer.etag)

    def test_read_body_must_finish_before_result_can_start(self) -> None:
        reading, writing, release = threading.Event(), threading.Event(), threading.Event()

        def block_read(size: int) -> bytes:
            reading.set()
            self.assertTrue(release.wait(5))
            return b"{}"

        def publish() -> tuple[int, bytes]:
            writing.set()
            return self.writer.request("/graphql", b"{}", write=True)

        first = Mock(status=200)
        first.read.side_effect = block_read
        self.connection.getresponse.side_effect = [first, Response(200, {}, {})]
        with ThreadPoolExecutor(max_workers=2) as pool:
            read = pool.submit(self.reader.request, "/incoming")
            try:
                self.assertTrue(reading.wait(2))
                write = pool.submit(publish)
                self.assertTrue(writing.wait(2))
                self.assertFalse(write.done())
                self.assertEqual(self.connection.request.call_count, 1)
            finally:
                release.set()
            self.assertEqual(read.result(timeout=3), (200, b"{}"))
            self.assertEqual(write.result(timeout=3), (200, b"{}"))
        self.assertEqual(len(self.peers), 1)

    def test_local_eof_and_long_idle_retire_socket_without_probes(self) -> None:
        self.reader.request("/incoming")
        self.peers[-1].close()
        self.writer.request("/graphql", b"{}", write=True)
        self.assertEqual(len(self.peers), 2)
        with patch.object(service.time, "monotonic", return_value=self.shared.last_response + 28):
            self.reader.request("/incoming")
        self.assertEqual(len(self.peers), 3)
        self.assertEqual(self.connection.request.call_count, 3)

    def test_write_uncertainty_is_classified_without_retry_or_sensitive_details(self) -> None:
        self.connection.getresponse.side_effect = [BrokenPipeError("private"), Response(503, {}, {})]
        with self.assertLogs(gb.LOGGER, level="WARNING") as logs:
            for _ in range(2):
                with self.assertRaises(ac.Uncertain):
                    self.writer.request("/graphql", b"{}", write=True)
        self.assertIn("BrokenPipeError", logs.output[0])
        self.assertIn("HTTP_408_or_5xx", logs.output[1])
        self.assertNotIn("private", str(logs.output))
        self.assertEqual(self.connection.request.call_count, 2)

    def test_changed_channel_is_rejected_before_io(self) -> None:
        other = Mock(identity="different", repository=self.api.repository)
        with self.assertRaises(gb.BridgeError):
            service.ServiceWire(other, self.shared, intake=False)
        self.connection.request.assert_not_called()


class ApiChannelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.remote = self.root / "remote.git"
        git("init", "--bare", str(self.remote))
        seed = self.root / "seed"
        git("init", str(seed))
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "--allow-empty", "-m", "seed", cwd=seed)
        self.base = git("rev-parse", "HEAD", cwd=seed)
        self.branch = "bridge-api/test/"
        git("push", str(self.remote), *("HEAD:refs/heads/" + self.branch + side
                                        for side in ("requests", "results")), cwd=seed)
        self.clone = self.root / "control.git"
        git("clone", "--bare", str(self.remote), str(self.clone))
        self.config = self.root / "local.json"
        self.config.write_text(json.dumps({"git_dir": str(self.clone), "state_dir": str(self.root / "blue")}))
        self.profile = self.root / "local.api.json"
        self.profile.write_bytes(ac.compact({"repository": "owner/transport", "channel": "test", "base": self.base}))
        self.settings = gb.load_settings(self.config)
        # Only URL inspection sees the test HTTPS alias. Git I/O stays local.
        original = gb.GitTransport.run

        def local(transport: gb.GitTransport, args: list, *a, **kw) -> bytes:
            if args[:2] == ["remote", "get-url"]:
                return b"https://github.com/owner/transport.git\n"
            return original(transport, args, *a, **kw)

        self.stack.enter_context(patch.object(gb.GitTransport, "run", local))
        self.api = Mock(repository="owner/transport")
        self.wire = self.connect("blue")
        self.journal = self.open_log(self.wire)

    def connect(self, name: str) -> ac.Wire:
        settings = replace(self.settings, state_dir=self.root / name)
        channel = ac.Channel(gb.GitTransport(settings), self.profile)
        self.stack.callback(channel.quota.close)
        return ac.Wire(channel, self.api)

    def open_log(self, wire: ac.Wire, **kwargs) -> ac.Journal:
        return self.stack.enter_context(closing(ac.Journal(wire, "requests", **kwargs)))

    def head(self, direction: str = "requests") -> str:
        return git("rev-parse", self.branch + direction, cwd=self.remote)

    def test_cold_quota_never_contacts_unverified_git_remote(self) -> None:
        self.api.connection.getresponse.return_value = Response(429, {"Retry-After": "60"}, {})
        with self.assertRaisesRegex(gb.BridgeError, "private repository"):
            self.journal.submit([entry()])
        self.assertEqual(self.wire.counters["git_fetch"], 0)
        self.assertEqual(self.wire.counters["git_push"], 0)
        self.assertEqual(self.head(), self.base)

    def test_snapshot_binds_fallback_to_the_verified_channel(self) -> None:
        repo = {"isPrivate": True, "visibility": "PRIVATE", "nameWithOwner": "owner/transport",
                "ref": {"name": self.branch + "requests", "target": {"oid": self.base}}}
        self.api.connection.getresponse.return_value = Response(200, {}, {"data": {"repository": repo}})
        self.assertEqual(self.journal.sync(), self.base)
        self.assertTrue(self.connect("blue").channel.quota.private_confirmed())
        self.assertFalse(self.connect("green").channel.quota.private_confirmed())
        for visibility, name in (("PUBLIC", "owner/transport"), ("INTERNAL", "owner/transport"),
                                 ("PRIVATE", "other/transport")):
            repo.update(visibility=visibility, nameWithOwner=name)
            with self.assertRaisesRegex(gb.BridgeError, "private"):
                self.journal.sync()
            with self.assertRaisesRegex(gb.BridgeError, "private"):
                self.wire.push("requests", self.base, {ac.PACKET: b"{}"})
        self.assertEqual(self.head(), self.base)

    def test_quota_falls_back_to_git_and_recovers(self) -> None:
        self.wire.channel.quota.record_private(True)
        self.api.connection.getresponse.return_value = Response(429, {"Retry-After": "60"}, {})
        head = self.journal.submit([entry(), entry("second")])
        self.assertEqual(head, self.head())
        self.assertEqual(self.wire.counters["git_push"], 1)
        self.assertEqual(self.wire.counters["api_read"], 1)
        self.assertEqual(self.journal.submit([entry()]), head)
        self.assertEqual(self.wire.counters["git_push"], 1)
        with self.assertRaisesRegex(gb.BridgeError, "different content"):
            self.journal.submit([entry(text="changed")])
        second = self.connect("blue")
        self.assertTrue(second.channel.quota.limited())
        later = time.time() + 61
        with patch("time.time", return_value=later):
            self.assertFalse(second.channel.quota.limited())
        self.assertEqual(git("rev-list", "--count", self.base+".."+head, cwd=self.remote), "1")

    def test_authorization_is_not_a_quota(self) -> None:
        self.api.connection.getresponse.return_value = Response(403, {}, {})
        with self.assertRaisesRegex(gb.BridgeError, "403"):
            self.journal.submit([entry()])
        self.assertEqual(self.head(), self.base)
        self.assertFalse(self.wire.channel.quota.limited())
        self.assertEqual(self.wire.counters["git_fetch"], 0)

    def test_graphql_limit_after_accepted_write(self) -> None:
        self.wire.channel.quota.record_private(True)
        with patch.object(self.wire, "snapshot", return_value=(self.base, None, None)):
            self.journal.sync()

        def lost(direction: str, base: str, files: dict) -> str:
            self.wire.push(direction, base, files)
            self.api.connection.getresponse.return_value = Response(200, {}, {"errors": [{"type": "RATE_LIMITED"}]})
            self.wire.graphql("mutation", {}, write=True)
            self.fail("expected explicit limit")

        with patch.object(self.wire, "publish", side_effect=lost):
            self.assertEqual(self.journal.submit([entry()]), self.head())
        self.assertEqual(self.wire.counters["git_push"], 1)

    def test_low_water_and_throttled_writes(self) -> None:
        budget = self.wire.channel.quota
        budget.db.executemany("INSERT INTO writes VALUES (?)", [(time.time()-90,)]*190)
        with self.assertRaises(ac.Limit):
            budget.reserve("requests")
        self.assertTrue(budget.limited(True))
        self.assertFalse(budget.limited())
        budget.headers(Response(200, {"X-RateLimit-Remaining": "150"}, {}))
        self.assertTrue(budget.limited())

    def test_coalescing_history_and_atomic_rejection(self) -> None:
        entries = [entry(), entry("other")]
        first, second = "1"*40, "2"*40
        p1, p2 = [ac.compact({"version": 3, "direction": "requests", "entries": [item],
                              "parts": {}, "parent": parent}) for item, parent in zip(entries, [self.base, first])]
        snapshots = [(second, first, p2), (first, self.base, p1)]
        with patch.object(self.wire, "snapshot", side_effect=snapshots) as read:
            self.assertEqual(self.journal.sync(), second)
            sibling = self.open_log(self.connect("blue"))
            self.assertEqual(sibling.sync(interval=3), second)
            self.assertEqual(read.call_count, 2)
        bad = self.open_log(self.connect("other"))
        with patch.object(bad.wire, "snapshot", side_effect=[(second, first, p1), snapshots[1]]):
            with self.assertRaises(gb.BridgeError):
                bad.sync()
        self.assertIsNone(bad.current())
        self.assertIsNone(bad.find(ac.key_for(entries[0])))

    def test_stale_head_and_lost_ack(self) -> None:
        first = "1"*40
        packet = ac.compact({"version": 3, "direction": "requests", "entries": [entry()],
                             "parts": {}, "parent": self.base})
        for name, error in (("cas", gb.ApiHeadConflict("stale")), ("unknown", ac.Uncertain("lost"))):
            wire = self.connect(name)
            journal = self.open_log(wire)
            with patch.object(wire, "publish", side_effect=error) as send, patch.object(
                    wire, "snapshot", side_effect=[(self.base, None, None), (first, self.base, packet)]):
                self.assertEqual(journal.submit([entry()]), first)
                self.assertEqual(send.call_count, 1)

    def test_receiver_reuses_jobs_and_batches_outputs(self) -> None:
        self.wire.channel.quota.record_private(True)
        self.wire.channel.quota.pause(120)
        self.journal.submit([entry(), entry("two")])
        receiver = self.connect("green")
        receiver.channel.quota.record_private(True)
        receiver.channel.quota.pause(120)
        settings = replace(receiver.settings, state_dir=receiver.channel.path)
        db = self.stack.enter_context(closing(gb.connect_database(settings.state_dir / "state.sqlite3")))
        consumer = self.open_log(receiver, consume=lambda head, rows: service.claim(
            db, self.root / "no-old-db", head, rows))
        consumer.sync()
        consumer.sync()
        rows = db.execute("SELECT * FROM jobs").fetchall()
        self.assertEqual(len(rows), 2)
        for row in rows:
            gb.update_job(db, row["id"], "accepted", gb.make_result(row, "accepted", "test"))
            self.assertTrue(gb.task_worker(settings, row["id"]))
        results = self.stack.enter_context(closing(ac.Journal(receiver, "results")))
        service.deliver(db, settings, results)
        self.assertFalse(gb.pending_jobs(db))
        self.assertEqual(receiver.counters["git_push"], 1)
        blue = self.stack.enter_context(closing(ac.Journal(self.wire, "results")))
        self.assertEqual(blue.sync(), self.head("results"))
        record = json.loads(blue.find(ac.key_for(entry()))["result"])
        self.assertEqual(gb.decode_inline_output(record["command_result"]["stdout"]).strip(), b"ok")

    def test_corrupt_blob_and_public_repository_are_blocked(self) -> None:
        raw = b"{}"
        target = {"oid": "1"*40, "parents": {"nodes": [{"oid": self.base}]},
                  "file": {"object": {"oid": "a"*40, "byteSize": len(raw), "isBinary": False, "text": "{}"}}}
        repo = {"isPrivate": False, "visibility": "PRIVATE", "nameWithOwner": "owner/transport",
                "ref": {"target": target, "name": self.branch+"requests"}}
        self.api.connection.getresponse.return_value = Response(200, {}, {"data": {"repository": repo}})
        with self.assertRaisesRegex(gb.BridgeError, "private"):
            self.journal.sync()
        repo["isPrivate"] = True
        with self.assertRaisesRegex(gb.BridgeError, "identity"):
            self.journal.sync()
        target["file"]["object"]["oid"] = hashlib.sha1(b"blob 2\0{}").hexdigest()
        with self.assertRaisesRegex(gb.BridgeError, "packet"):
            self.journal.sync()
        self.assertIsNone(self.journal.current())

    def test_existing_legacy_id_is_held(self) -> None:
        record = entry()
        changes = [(self.base, "one", gb.json_bytes(record["value"]), "sample")]
        old = self.root / "old.sqlite3"
        with closing(gb.connect_database(old)) as db:
            gb.register_requests(db, self.base, changes)
        with closing(gb.connect_database(self.root / "new.sqlite3")) as db:
            service.claim(db, old, self.base, changes)
            self.assertEqual(db.execute("SELECT state FROM jobs").fetchone()[0], "needs_input")

    def test_mcp_service_round_trip_during_cooldown(self) -> None:
        try:
            from scripts import green_bridge_mcp as server
        except ImportError as exc:
            raise unittest.SkipTest("requires the blue MCP dependencies") from exc
        green = self.root / "green.json"
        green.write_text(json.dumps({"git_dir": str(self.clone), "state_dir": str(self.root / "green")}))
        self.wire.channel.quota.record_private(True)
        self.wire.channel.quota.pause(120)
        receiver = self.connect("green")
        receiver.channel.quota.record_private(True)
        receiver.channel.quota.pause(120)
        api = self.api
        api.connection.sock = None
        api.watcher.proxy_headers = {}
        transport = self.stack.enter_context(patch.object(gb, "GitHubAtomicTransport", return_value=api))
        self.stack.enter_context(patch.object(gb, "GitHubRequestTransport", return_value=api))
        stop = threading.Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            service_run = pool.submit(service.serve, green, self.profile, stop)
            try:
                log = receiver.channel.path / "service.log"
                deadline = time.monotonic() + 12
                while not log.exists() or "API_CHANNEL_READY" not in log.read_text(encoding="utf-8-sig"):
                    if service_run.done():
                        service_run.result()
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.1)
                args = {"command_id": "chunk", "task_id": "roundtrip", "description": "test",
                        "cwd": str(self.root), "wait_seconds": 25,
                        "argv": [sys.executable, "-c", "print('z'*8192)"]}
                answer = server.invoke(self.config, "execute", args).structured_content
                self.assertEqual(answer.get("state"), "completed", answer.get("error"))
                self.assertEqual(answer["transport"]["git_push"], 1)
                self.assertEqual(answer["receiver_version"], gb.VERSION)
                self.assertEqual(answer["stdout"]["next_offset"], 4096)
                self.assertTrue(answer["stderr"]["verified"])
                result = server.invoke(self.config, "output", {"command_id": "chunk", "task_id": "roundtrip",
                    "results_commit": answer["results_commit"], "offset": 8192}).structured_content
                self.assertEqual(result["stdout"]["data"].strip(), "")
                self.assertTrue(result["stdout"]["verified"])
            finally:
                stop.set()
                service_run.result(timeout=15)
        transport.assert_called_once()
