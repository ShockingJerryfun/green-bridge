"""GitHub private channel with a single CAS history shared by GraphQL and Git."""
from __future__ import annotations

import base64
import email.utils
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote

if __package__:
    from . import green_bridge as gb
else:
    import green_bridge as gb

PACKET = "bridge/packet.json"
MAX_PACKET = 768 * 1024
MAX_FILES = 6 * 1024 * 1024
OID = re.compile(r"[0-9a-f]{40}")
OUTPUT = re.compile(r"pingpong/outputs/g-[0-9a-f]{64}/(?:stdout|stderr)\.[0-9]{6}")
Json = Dict[str, Any]
Frame = Tuple[str, Optional[str], Optional[bytes]]
FIELDS = """oid ... on Commit {
  parents(first:2){nodes{oid}}
  file(path:"bridge/packet.json"){object{oid ... on Blob{byteSize isBinary text}}}
}"""
MUTATION = """mutation($input:CreateCommitOnBranchInput!){
  createCommitOnBranch(input:$input){commit{oid parents(first:2){nodes{oid}}}}
}"""


class Limit(gb.BridgeError):
    """Signals a confirmed or locally budgeted API limit."""


class Uncertain(gb.BridgeError):
    """A transport failure must be reconciled before another write."""


def require(ok: object, reason: str) -> None:
    if not ok:
        raise gb.BridgeError(reason)


def compact(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def checked_oid(value: object) -> str:
    require(isinstance(value, str) and OID.fullmatch(value), "invalid GitHub commit ID")
    return str(value)


class Channel:
    """The profile is separate from the legacy configuration and contains no credentials."""

    def __init__(self, git: gb.GitTransport, profile: Path) -> None:
        config = gb.parse_json(profile.read_bytes(), "API channel")
        require(set(config) == {"repository", "channel", "base"}, "invalid API channel settings")
        self.name = gb.validate_identifier(config["channel"], "API channel")
        self.base = checked_oid(config["base"])
        self.repository = config["repository"]
        require(isinstance(self.repository, str) and re.fullmatch(
            r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repository), "invalid repository")
        self.git = git
        self.verify_remote()
        self.path = git.settings.state_dir / ("api-" + self.name)
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.identity = compact([self.repository, self.name, self.base, git.remote_fingerprint()]).decode()
        self.quota = Budget(self.path / "budget.sqlite3", self.identity)

    def verify_remote(self) -> None:
        expected = "https://github.com/" + self.repository
        remote = self.git.settings.remote
        url = self.git.run(["remote", "get-url", "--all", remote]).decode().splitlines()
        push = self.git.run(["remote", "get-url", "--push", "--all", remote]).decode().splitlines()
        pinned = self.git.settings.transport_url
        require(len(url) == 1 and url == push and url[0] in {expected, expected + ".git"}
                and (pinned is None or pinned == url[0]),
                "API channel requires matching HTTPS fetch and push URLs")

    def branch(self, direction: str) -> str:
        require(direction in {"requests", "results"}, "invalid channel direction")
        ref = "bridge-api/" + self.name + "/" + direction
        require(ref not in {self.git.settings.requests_branch, self.git.settings.results_branch},
                "API and legacy branches must be separate")
        return ref


class Budget:
    """One rolling budget per machine across CLI and MCP processes. Never save headers."""

    def __init__(self, path: Path, identity: str) -> None:
        self.db = sqlite3.connect(str(path), timeout=15, isolation_level=None)
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS identity(id INTEGER PRIMARY KEY, name TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS pauses(scope TEXT PRIMARY KEY, until_time REAL);
          CREATE TABLE IF NOT EXISTS writes(at REAL);
          CREATE TABLE IF NOT EXISTS privacy(verified INTEGER PRIMARY KEY CHECK(verified=1));
        """)
        self.db.execute("INSERT OR IGNORE INTO identity VALUES (1,?)", (identity,))
        require(self.db.execute("SELECT name FROM identity WHERE id=1").fetchone()[0] == identity,
                "API state belongs to another repository or baseline")

    def close(self) -> None:
        self.db.close()

    def private_confirmed(self) -> bool:
        return self.db.execute("SELECT 1 FROM privacy").fetchone() is not None

    def record_private(self, verified: bool) -> None:
        if not verified:
            self.db.execute("DELETE FROM privacy")
            raise gb.BridgeError("expected the configured private repository")
        self.db.execute("INSERT OR IGNORE INTO privacy VALUES(1)")

    def pause(self, seconds: float, scope: str = "all") -> None:
        self.db.execute("INSERT INTO pauses VALUES (?,?) ON CONFLICT(scope) DO UPDATE SET "
                        "until_time=MAX(until_time, excluded.until_time)", (scope, time.time() + seconds))

    def limited(self, writing: bool = False) -> bool:
        scope = "write" if writing else "all"
        return bool(self.db.execute("SELECT 1 FROM pauses WHERE scope IN ('all',?) AND until_time>?",
                                    (scope, time.time())).fetchone())

    def reserve(self, direction: str) -> None:
        # Keep the combined local ceilings below GitHub's general content limits.
        maximum = 190 if direction == "requests" else 225
        while True:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if self.limited(True):
                    raise Limit("API cooling down")
                now = time.time()
                self.db.execute("DELETE FROM writes WHERE at<=?", (now - 3600,))
                times = [r[0] for r in self.db.execute("SELECT at FROM writes ORDER BY at")]
                if len(times) >= maximum:
                    self.pause(max(1, times[-maximum] + 3601 - now), "write")
                    break
                if len(times) >= 32 and times[-32] > now - 60:
                    self.pause(times[-32] + 61 - now, "write")
                    break
                delay = times[-1] + 1 - now if times else 0
                if delay <= 0:
                    self.db.execute("INSERT INTO writes VALUES (?)", (now,))
                    return
            time.sleep(min(delay, 1))
        raise Limit("local API write budget reserved")

    def headers(self, response: http.client.HTTPResponse) -> None:
        remaining = response.getheader("X-RateLimit-Remaining", "")
        reset = response.getheader("X-RateLimit-Reset", "")
        retry = response.getheader("Retry-After", "")
        seconds = 60
        if reset.isdecimal():
            try:
                now = email.utils.parsedate_to_datetime(response.getheader("Date", "")).timestamp()
            except (ValueError, TypeError, OverflowError):
                now = time.time()
            seconds = max(1, math.ceil(int(reset) - now) + 1)
        if response.status == 429 or (response.status == 403 and (remaining == "0" or retry)):
            self.pause(max(int(retry) if retry.isdecimal() else 60, seconds if remaining == "0" else 0))
            raise Limit("GitHub API rate limit")
        if response.status in (200, 304) and remaining.isdecimal() and int(remaining) < 250:
            self.pause(seconds)


class Wire:
    """Only exchange data on the configured private channel. No generic GitHub client."""

    def __init__(self, channel: Channel, api: gb.GitHubAtomicTransport) -> None:
        require(api.repository == channel.repository, "GitHub channel identity mismatch")
        self.channel = channel
        self.api = api
        self.etag: Optional[str] = None
        self.watch_head: Optional[str] = None
        self.next_watch = 0.0
        self.settings = channel.git.settings
        self.counters = {"api_read": 0, "api_write": 0, "git_fetch": 0, "git_push": 0}

    def request(self, path: str, body: Optional[bytes] = None, *, write: bool = False,
                watch: bool = False, raw: bool = False) -> Tuple[int, bytes]:
        quota = self.channel.quota
        if quota.limited(write):
            raise Limit("API cooling down")
        headers = {"User-Agent": "green-bridge", "Authorization": self.api.watcher.authorization,
                   "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if watch and self.etag:
            headers["If-None-Match"] = self.etag
        connection = self.api.connection
        for attempt in range(2):
            self.counters["api_write" if write else "api_read"] += 1
            try:
                connection.request("GET" if body is None else "POST", path, body, headers)
                response = connection.getresponse()
                data = response.read(MAX_FILES + 1)
                break
            except (OSError, http.client.HTTPException) as exc:
                connection.close()
                if write or attempt:
                    raise Uncertain("GitHub transport interrupted; reconcile by original ID") from exc
        require(len(data) <= MAX_FILES, "GitHub response exceeds channel limit")
        quota.headers(response)
        if response.status >= 500 or response.status == 408:
            raise Uncertain("GitHub response unavailable; reconcile by original ID")
        if response.status in (401, 403, 404) or (300 <= response.status < 400 and response.status != 304):
            quota.db.execute("DELETE FROM privacy")
        require(response.status == 200 or (watch and response.status == 304),
                "GitHub HTTP %d" % response.status)
        if watch:
            self.etag = response.getheader("ETag") or self.etag
            interval = response.getheader("X-Poll-Interval", "")
            self.next_watch = time.monotonic() + (int(interval) if interval.isdecimal() else 0)
        return response.status, data

    def graphql(self, query: str, variables: Json, *, write: bool = False) -> Json:
        _, raw = self.request("/graphql", compact({"query": query, "variables": variables}), write=write)
        payload = gb.parse_json(raw, "GraphQL")
        errors = payload.get("errors") or []
        require(isinstance(errors, list) and all(isinstance(e, dict) for e in errors), "invalid GraphQL errors")
        if any(e.get("type") == "RATE_LIMITED" for e in errors):
            self.channel.quota.pause(60)
            raise Limit("GraphQL rate limit")
        if write and errors and all(e.get("type") == "STALE_DATA" for e in errors):
            raise gb.ApiHeadConflict("API channel changed")
        if errors:
            # The initial README-only commit has no packet. No other missing file is valid.
            require(not write and len(errors) == 1 and errors[0].get("type") == "NOT_FOUND"
                    and errors[0].get("path") in (["repository", "ref", "target", "file"],
                                                 ["repository", "object", "file"]),
                    "GitHub rejected the channel operation")
        data = payload.get("data")
        require(isinstance(data, dict), "missing GraphQL response")
        return data

    def check_fallback(self) -> None:
        # During cooldown reuse the last GitHub observation for this exact channel.
        self.channel.verify_remote()
        require(self.channel.quota.private_confirmed(), "private repository not yet confirmed by GitHub")

    def snapshot(self, branch: str, oid: Optional[str] = None) -> Frame:
        owner, name = self.channel.repository.split("/")
        if oid is None:
            which = "ref(qualifiedName:$id){name target{" + FIELDS + "}}"
            arg = "String!"
        else:
            which = "object(oid:$id){" + FIELDS + "}"
            arg = "GitObjectID!"
        query = ("query($owner:String!,$name:String!,$id:" + arg + "){repository(owner:$owner,name:$name)"
                 "{isPrivate visibility nameWithOwner " + which + "}}")
        data = self.graphql(query, {"owner": owner, "name": name, "id": oid or "refs/heads/" + branch})
        try:
            repo = data["repository"]
            self.channel.quota.record_private(
                isinstance(repo, dict) and repo.get("isPrivate") is True and repo.get("visibility") == "PRIVATE"
                and repo.get("nameWithOwner") == self.channel.repository)
            if oid is None:
                require(repo["ref"]["name"] == branch, "unexpected branch")
                target = repo["ref"]["target"]
            else:
                target = repo["object"]
            head = checked_oid(target["oid"])
            require(oid is None or head == oid, "wrong history snapshot")
            if head == self.channel.base:
                return head, None, None
            parents = target["parents"]["nodes"]
            require(len(parents) == 1, "API channel history is disconnected or merged")
            parent = checked_oid(parents[0]["oid"])
            blob = target["file"]["object"]
            raw = blob["text"].encode("utf-8")
            require(blob["isBinary"] is False and blob["byteSize"] == len(raw) <= MAX_PACKET,
                    "invalid or truncated channel packet")
            require(hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest() == blob["oid"],
                    "channel blob identity mismatch")
        except (AttributeError, KeyError, TypeError, IndexError, UnicodeError) as exc:
            raise gb.BridgeError("invalid GitHub channel snapshot") from exc
        return head, parent, raw

    def watch(self, branch: str, previous: str) -> bool:
        if time.monotonic() < self.next_watch:
            return self.watch_head != previous
        url = "/repos/%s/branches/%s" % (self.channel.repository, quote(branch, safe=""))
        status, data = self.request(url, watch=True)
        if status == 200:
            value = gb.parse_json(data, "branch")
            require(value.get("name") == branch and isinstance(value.get("commit"), dict), "invalid watched ref")
            self.watch_head = checked_oid(value["commit"].get("sha"))
        require(self.watch_head, "conditional request without a baseline")
        return self.watch_head != previous

    def publish(self, direction: str, base: str, files: Dict[str, bytes]) -> str:
        validate_files(files)
        branch = self.channel.branch(direction)
        if not self.channel.quota.private_confirmed():
            self.snapshot(branch)
        self.channel.quota.reserve(direction)
        changes = [{"path": path, "contents": base64.b64encode(raw).decode("ascii")}
                   for path, raw in files.items()]
        args = {"branch": {"repositoryNameWithOwner": self.channel.repository, "branchName": branch},
                "expectedHeadOid": checked_oid(base), "message": {"headline": "Green Bridge " + direction},
                "fileChanges": {"additions": changes}}
        data = self.graphql(MUTATION, {"input": args}, write=True)
        try:
            commit = data["createCommitOnBranch"]["commit"]
            require(commit["parents"]["nodes"] == [{"oid": base}], "unexpected API commit parent")
            return checked_oid(commit["oid"])
        except (TypeError, KeyError) as exc:
            raise Uncertain("missing GitHub publication receipt") from exc

    def fetch(self, branch: str) -> str:
        self.check_fallback()
        self.counters["git_fetch"] += 1
        return self.channel.git.branch_tip(branch)

    def push(self, direction: str, base: str, files: Dict[str, bytes]) -> str:
        validate_files(files)
        git = self.channel.git
        with tempfile.TemporaryDirectory(prefix="bridge-index-") as tmp:
            env = os.environ.copy()
            env["GIT_INDEX_FILE"] = str(Path(tmp) / "index")
            for role in ("AUTHOR", "COMMITTER"):
                env["GIT_" + role + "_NAME"] = git.settings.author_name
                env["GIT_" + role + "_EMAIL"] = git.settings.author_email
            git.run(["read-tree", checked_oid(base)], env=env)
            for path, raw in files.items():
                blob = git.run(["hash-object", "-w", "--stdin"], data=raw).decode("ascii").strip()
                git.run(["update-index", "--add", "--cacheinfo", "100644", blob, path], env=env)
            tree = git.run(["write-tree"], env=env).decode("ascii").strip()
            oid = git.run(["commit-tree", tree, "-p", base, "-m", "Green Bridge " + direction],
                          env=env).decode("ascii").strip()
        self.check_fallback()
        self.counters["git_push"] += 1
        git.push_commit(self.channel.branch(direction), base, checked_oid(oid))
        return oid

    def blob(self, head: str, path: str, limit: int) -> Optional[bytes]:
        require(OUTPUT.fullmatch(path) and limit <= gb.COMMAND_CHUNK_BYTES, "invalid output path")
        ref = checked_oid(head)
        try:
            _, data = self.request("/repos/%s/contents/%s?ref=%s" % (self.channel.repository, path, ref), raw=True)
        except Limit:
            tip = self.fetch(self.channel.branch("results"))
            require(self.channel.git.is_ancestor(ref, tip), "output snapshot left result history")
            return self.channel.git.blob(ref, path, limit)
        require(len(data) <= limit, "output too large")
        return data


def validate_files(files: Dict[str, bytes]) -> None:
    require(PACKET in files and len(files[PACKET]) <= MAX_PACKET and
            all(path == PACKET or OUTPUT.fullmatch(path) for path in files) and
            sum(map(len, files.values())) <= MAX_FILES, "invalid channel payload")


# The branch tip is just the newest batch. Only a contiguous chain of packets
# may advance the local cursor. A dropped HTTP response never changes an ID.
Change = Tuple[str, str, bytes, Optional[str]]
Consumer = Callable[[str, List[Change]], None]


def digest(request: Json) -> str:
    return hashlib.sha256(gb.json_bytes(request)).hexdigest()


def key_for(entry: Json) -> str:
    require(isinstance(entry, dict) and set(entry) == {"task", "value"}
            and isinstance(entry["value"], dict), "invalid channel entry")
    return gb.group_job_id(entry["task"], entry["value"].get("id"))


class Journal:
    """A per-direction SQLite cursor shared across independent MCP processes."""

    def __init__(self, wire: Wire, direction: str, consume: Optional[Consumer] = None) -> None:
        self.wire = wire
        self.direction = direction
        self.branch = wire.channel.branch(direction)
        self.consume = consume
        self.db = sqlite3.connect(str(wire.channel.path / (direction + ".sqlite3")), timeout=35)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS cursor(head TEXT NOT NULL, checked REAL NOT NULL,
                id INTEGER PRIMARY KEY CHECK(id=1));
            CREATE TABLE IF NOT EXISTS entries(job TEXT PRIMARY KEY, digest TEXT NOT NULL,
                head TEXT NOT NULL, result BLOB);
            CREATE TABLE IF NOT EXISTS parts(path TEXT PRIMARY KEY, digest TEXT NOT NULL);
        """)

    def close(self) -> None:
        self.db.close()

    def current(self) -> Optional[str]:
        row = self.db.execute("SELECT head FROM cursor WHERE id=1").fetchone()
        return row["head"] if row else None

    def find(self, job: str) -> Optional[sqlite3.Row]:
        return self.db.execute("SELECT * FROM entries WHERE job=?", (job,)).fetchone()

    def sync(self, *, idle: bool = False, interval: float = 0) -> str:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            state = self.db.execute("SELECT * FROM cursor WHERE id=1").fetchone()
            if state and 0 <= time.time() - state["checked"] < interval:
                return state["head"]
            return self._refresh(idle)

    def submit(self, entries: Sequence[Json], files: Optional[Dict[str, bytes]] = None) -> str:
        require(entries or files, "empty submission")
        require(len(set(key_for(e) for e in entries)) == len(entries), "duplicate batch ID")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            quota = self.wire.channel.quota
            head = self.current()
            use_git = quota.limited(True)
            if not head or use_git:
                head = self._refresh(force_git=use_git)
            for attempt in range(4):
                pending = [e for e in entries if self._new(e)]
                additions = {}
                manifest = {}
                for path, raw in (files or {}).items():
                    sha = hashlib.sha256(raw).hexdigest()
                    if self._new_part(path, sha):
                        additions[path] = raw
                        manifest[path] = sha
                if not pending and not additions:
                    return head
                data = compact({"version": gb.API_PROTOCOL, "direction": self.direction, "parent": head,
                                "entries": pending, "parts": manifest})
                additions[PACKET] = data
                try:
                    publisher = self.wire.push if use_git else self.wire.publish
                    oid = publisher(self.direction, head, additions)
                except (Limit, gb.ApiHeadConflict, gb.PushError, Uncertain) as exc:
                    if isinstance(exc, Limit):
                        use_git = True
                    # A mutation can succeed even when the response is lost. Always
                    # re-read the authoritative journal, including on a quota change.
                    head = self._refresh(force_git=use_git)
                    if isinstance(exc, (gb.PushError, Uncertain)):
                        require(not any(self._new(e) for e in entries) and
                                not any(self._new_part(k, v) for k, v in manifest.items()),
                                "publication uncertain; check original IDs before retrying")
                        return head
                    if attempt == 3:
                        raise gb.BridgeError("channel remained busy; check original IDs") from exc
                    continue
                self._apply(head, [(oid, head, data)])
                return oid
        raise gb.BridgeError("channel publication failed")

    def _new_part(self, path: str, sha: str) -> bool:
        require(self.direction == "results" and isinstance(path, str) and OUTPUT.fullmatch(path)
                and isinstance(sha, str) and re.fullmatch("[0-9a-f]{64}", sha), "invalid output receipt")
        old = self.db.execute("SELECT digest FROM parts WHERE path=?", (path,)).fetchone()
        require(not old or old["digest"] == sha, "output part collision")
        return old is None

    def _new(self, entry: Json) -> bool:
        job = key_for(entry)
        value = entry["value"]
        old = self.find(job)
        if self.direction == "requests":
            request = gb.validate_request(gb.json_bytes(value))
            require(request["action"] == "command.execute", "API channel supports MCP commands only")
            sha = digest(value)
        else:
            sha = value.get("request_sha256")
            require(isinstance(sha, str) and re.fullmatch("[0-9a-f]{64}", sha)
                    and value.get("action") == "command.execute" and isinstance(value.get("state"), str)
                    and value["state"] in gb.TERMINAL_STATES | {"running"}, "invalid result envelope")
        if not old:
            return True
        require(old["digest"] == sha, "command ID already has different content")
        if self.direction == "requests":
            return False
        previous = gb.parse_json(old["result"], "previous result")
        if previous == value:
            return False
        require(previous["state"] not in gb.TERMINAL_STATES, "terminal result cannot change")
        return True

    def _refresh(self, idle: bool = False, force_git: bool = False) -> str:
        previous = self.current()
        base = previous or self.wire.channel.base
        try:
            if force_git:
                raise Limit("Git reconciliation")
            if previous and idle and not self.wire.watch(self.branch, previous):
                return previous
            frames = self._api_frames(base)
        except Limit:
            frames = self._git_frames(base)
        return self._apply(base, frames)

    def _api_frames(self, base: str) -> List[Frame]:
        frames = []
        node = self.wire.snapshot(self.branch)
        seen = set()
        while node[0] != base:
            head, parent, _ = node
            require(parent and head not in seen, "channel rewritten or checkpoint missing")
            seen.add(head)
            frames.append(node)
            if parent == base:
                break
            node = self.wire.snapshot(self.branch, parent)
        return list(reversed(frames))

    def _git_frames(self, base: str) -> List[Frame]:
        git = self.wire.channel.git
        head = self.wire.fetch(self.branch)
        require(git.is_ancestor(base, head), "channel was rewritten during API cooldown")
        if base == head:
            return []
        lines = git.run(["rev-list", "--parents", "--first-parent", "--reverse", base+".."+head])
        edges = [line.split() for line in lines.decode("ascii").splitlines()]
        require(edges and all(len(edge) == 2 for edge in edges) and edges[-1][0] == head,
                "incomplete or merged Git history")
        data = git.batch_blobs([(edge[0], PACKET) for edge in edges], MAX_PACKET)
        require(len(data) == len(edges), "missing packet")
        return [(edge[0], edge[1], raw) for edge, raw in zip(edges, data)]

    def _apply(self, previous: str, frames: List[Frame]) -> str:
        changes: List[Change] = []
        for head, parent, raw in frames:
            require(checked_oid(head) != previous and parent == previous and raw is not None,
                    "missing channel commit or packet")
            packet = gb.parse_json(raw, "packet")
            items = packet.get("entries")
            parts = packet.get("parts")
            require(packet.get("direction") == self.direction and packet.get("version") == gb.API_PROTOCOL
                    and packet.get("parent") == previous and isinstance(items, list)
                    and isinstance(parts, dict) and (items or parts), "invalid channel packet")
            for path, sha in parts.items():
                require(self._new_part(path, sha), "duplicate output path")
                self.db.execute("INSERT INTO parts VALUES (?,?)", (path, sha))
            for entry in items:
                require(self._new(entry), "replayed channel entry")
                job = key_for(entry)
                value = entry["value"]
                if self.direction == "requests":
                    sha, record = digest(value), None
                    if self.consume:
                        changes.append((head, value["id"], gb.json_bytes(value), entry["task"]))
                else:
                    sha, record = value["request_sha256"], compact(value)
                self.db.execute("INSERT OR REPLACE INTO entries VALUES (?,?,?,?)", (job, sha, head, record))
            previous = head
        if changes and self.consume:
            self.consume(previous, changes)
        self.db.execute("INSERT OR REPLACE INTO cursor VALUES (?,?,1)", (previous, time.time()))
        return previous
