"""Verify API snapshots preserve the task bytes and observed branch history."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import green_bridge as bridge
from tests.test_github_watch import FakeGit, Response


class GitHubRequestApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="request-api-snapshot-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        config = root / "config.json"
        config.write_text(json.dumps({"git_dir": str(root / "git"), "state_dir": str(root / "state")}),
                          encoding="utf-8")
        self.settings = bridge.load_settings(config)
        self.content = bridge.json_bytes({"version": 2, "task_id": "project", "commands": []})
        self.old = "a" * 40
        self.head = "b" * 40
        self.oid = hashlib.sha1(b"blob " + str(len(self.content)).encode() + b"\0" + self.content).hexdigest()

    def response(self, *, ahead: int = 0, oid: str = None, missing: bool = False) -> bytes:
        entry = None if missing else {"object": {"oid": oid or self.oid, "byteSize": len(self.content),
                                                   "isBinary": False, "text": self.content.decode()}}
        value = {"data": {"repository": {"ref": {"name": "pingpong/requests",
                 "target": {"oid": self.head, "file": entry},
                 "c0": {"aheadBy": ahead, "baseTarget": {"oid": self.head},
                        "headTarget": {"oid": self.old}}}}}}
        return json.dumps(value).encode()

    def snapshot(self, body: bytes) -> tuple:
        connection = mock.Mock()
        connection.getresponse.return_value = Response(200, body)
        with mock.patch.object(bridge.http.client, "HTTPSConnection", return_value=connection):
            client = bridge.GitHubRequestTransport(FakeGit(), self.settings)
            try:
                result = client.snapshot("pingpong/requests", "project", [self.old])
            finally:
                client.close()
        request = json.loads(connection.request.call_args.kwargs["body"])
        self.assertEqual(request["variables"]["head0"], self.old)
        self.assertEqual(request["variables"]["path"], "pingpong/task-requests/project.json")
        return result

    def test_valid_snapshot_checks_bytes_and_history(self) -> None:
        self.assertEqual(self.snapshot(self.response()), (self.head, self.content))

    def test_missing_task_is_an_empty_snapshot(self) -> None:
        self.assertEqual(self.snapshot(self.response(missing=True)), (self.head, None))

    def test_diverged_history_requires_git_verification(self) -> None:
        with self.assertRaises(bridge.ApiPublicationError):
            self.snapshot(self.response(ahead=1))

    def test_changed_blob_bytes_are_rejected(self) -> None:
        with self.assertRaises(bridge.ApiPublicationError):
            self.snapshot(self.response(oid="c" * 40))

    def test_result_snapshot_uses_result_ref_and_recovers_a_closed_connection(self) -> None:
        body = self.response().replace(b"pingpong/requests", b"pingpong/results")
        connection = mock.Mock()
        connection.getresponse.side_effect = [ConnectionResetError(), Response(200, body)]
        with mock.patch.object(bridge.http.client, "HTTPSConnection", return_value=connection):
            client = bridge.GitHubRequestTransport(FakeGit(), self.settings)
            self.addCleanup(client.close)
            self.assertEqual(client.result_snapshot("pingpong/results", "project"), (self.head, self.content))
        self.assertEqual(connection.request.call_count, 2)
        connection.close.assert_called_once()
        request = json.loads(connection.request.call_args.kwargs["body"])
        self.assertEqual(request["variables"]["ref"], "refs/heads/pingpong/results")
        self.assertEqual(request["variables"]["path"], "pingpong/task-results/project.json")
        self.assertNotIn("compare(", request["query"])

    def test_snapshot_rejects_wrong_branch(self) -> None:
        connection = mock.Mock()
        connection.getresponse.return_value = Response(200, self.response())
        with mock.patch.object(bridge.http.client, "HTTPSConnection", return_value=connection):
            client = bridge.GitHubRequestTransport(FakeGit(), self.settings)
            self.addCleanup(client.close)
            with self.assertRaises(bridge.ApiPublicationError):
                client.result_snapshot("pingpong/results", "project")

    def test_graphql_limit_preserves_shared_backoff(self) -> None:
        with self.assertRaises(bridge.ApiRateLimit) as error:
            self.snapshot(b'{"errors":[{"type":"RATE_LIMITED"}]}')
        self.assertGreaterEqual(error.exception.retry_seconds, 60)


if __name__ == "__main__":
    unittest.main()
