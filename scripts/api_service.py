"""Green Bridge receiver for an explicitly configured private API channel."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import http.client
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import select
import sqlite3
import threading
import time
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

if __package__:
    from . import green_bridge as gb
    from .api_channel import Change, Channel, Journal, Json, Uncertain, Wire, compact, require, MAX_PACKET
else:
    import green_bridge as gb
    from api_channel import Change, Channel, Journal, Json, Uncertain, Wire, compact, require, MAX_PACKET


class ServiceConnection:
    """One HTTPS transport per service. Each worker owns its own journal and quota connection."""

    def __init__(self, channel: Channel, api: gb.GitHubAtomicTransport) -> None:
        self.identity = channel.identity
        self.api = api
        self.lock = threading.Lock()
        self.last_response = 0.0
        self.last_intake = False
        self.logged_reuse = False

    def prepare(self) -> None:
        """Retire stale sockets locally, without sending a probe. Caller holds the exchange lock."""
        connection = self.api.connection
        sock = connection.sock
        if sock is None:
            return
        if time.monotonic() - self.last_response >= 27:
            connection.close()
            return
        try:
            readable, _, errors = select.select([sock], [], [sock], 0)
        except (OSError, ValueError):
            # A closed descriptor cannot be safely used for a commit.
            connection.close()
            return
        if readable or errors:
            connection.close()


class ServiceWire(Wire):
    """Serialize a complete request/response, never a journal transaction or a Git fallback."""

    def __init__(self, channel: Channel, shared: ServiceConnection, *, intake: bool) -> None:
        require(channel.identity == shared.identity, "service channel identity changed")
        super().__init__(channel, shared.api)
        self.shared = shared
        self.intake = intake

    def request(self, path: str, body: Optional[bytes] = None, *, write: bool = False,
                watch: bool = False, raw: bool = False) -> Tuple[int, bytes]:
        shared = self.shared
        with shared.lock:
            shared.prepare()
            connection = self.api.connection
            previous = connection.sock
            try:
                result = super().request(path, body, write=write, watch=watch, raw=raw)
            except Uncertain as exc:
                # Wire.request reports a transport exception or a transient HTTP status here.
                cause = type(exc.__cause__).__name__ if exc.__cause__ else "HTTP_408_or_5xx"
                gb.LOGGER.warning("API %s interrupted: %s", "write" if write else "read", cause)
                raise
            except (gb.BridgeError, OSError, http.client.HTTPException):
                # A rejected or partially read response must not poison the other worker.
                connection.close()
                raise
            shared.last_response = time.monotonic()
            if (write and shared.last_intake and not shared.logged_reuse and
                    previous is not None and previous is connection.sock):
                gb.LOGGER.log(gb.TASK_LOG_LEVEL, "API_SHARED_HTTPS intake_to_result")
                shared.logged_reuse = True
            shared.last_intake = self.intake
            return result


def claim(db: sqlite3.Connection, legacy: Path, head: str, changes: List[Change]) -> None:
    blocked = []
    if legacy.is_file():
        with closing(sqlite3.connect(legacy.resolve().as_uri() + "?mode=ro", uri=True)) as old:
            for _, command, _, group in changes:
                job = gb.group_job_id(group, command)
                if old.execute("SELECT 1 FROM jobs WHERE id=?", (job,)).fetchone():
                    blocked.append(job)
    gb.register_requests(db, head, changes, blocked)


def output_parts(settings: gb.Settings, job: str, value: Json) -> Iterator[Tuple[str, bytes]]:
    command = value.get("command_result")
    if command is None:
        return
    for stream in ("stdout", "stderr"):
        snapshot = settings.state_dir / "commands" / job / (stream + ".snapshot")
        info = command[stream]
        require(gb.command_output_info(snapshot, job, stream, omit_empty=True, inline_small=True) == info,
                "output has changed since completion")
        if info["parts"]:
            with snapshot.open("rb") as src:
                for part in info["parts"]:
                    raw = src.read(part["size"])
                    require(hashlib.sha256(raw).hexdigest() == part["sha256"], "invalid output chunk")
                    yield part["path"], raw


def publish_batch(db: sqlite3.Connection, settings: gb.Settings, journal: Journal,
                  rows: Sequence[sqlite3.Row]) -> None:
    entries: List[Json] = []
    pending: List[sqlite3.Row] = []
    files: Dict[str, bytes] = {}
    for row in rows:
        value = json.loads(row["result_json"])
        value["receiver_version"] = gb.VERSION
        entry = {"task": row["group_id"], "value": value}
        if entries and len(compact(entries + [entry])) > MAX_PACKET // 2:
            break
        for path, data in output_parts(settings, row["id"], value):
            if files and sum(map(len, files.values())) + len(data) > gb.COMMAND_CHUNK_BYTES:
                journal.submit([], files)
                files = {}
            files[path] = data
        entries.append(entry)
        pending.append(row)
    journal.submit(entries, files)
    completed = []
    with db:
        for job in pending:
            if gb.mark_published(db, job) and job["state"] in gb.TERMINAL_STATES:
                completed.append(job)
    for job in completed:
        gb.log_task_completed(db, job)


def pending_results(db: sqlite3.Connection) -> List[sqlite3.Row]:
    rows = db.execute("""
        SELECT j.*,g.group_id FROM jobs j JOIN task_groups g ON j.id=g.job_id
        LEFT JOIN delivery_attempts d ON j.id=d.job_id
        WHERE j.state NOT IN ('queued','accepted') AND j.published_state!=j.state
        AND COALESCE(d.next_retry_at,0)<=? ORDER BY j.state='running',j.rowid
    """, (time.time(),)).fetchall()
    ready = []
    for job in rows:
        if job["state"] == "running":
            request = json.loads(job["request_json"])
            updated = json.loads(job["result_json"])["updated_at"]
            age = gb.elapsed_since(updated, datetime.now(timezone.utc))
            if not request["command"].get("report_running", True) or age is None or age < 5:
                continue
        ready.append(job)
        if len(ready) >= 16:
            break
    return ready


def deliver(db: sqlite3.Connection, settings: gb.Settings, journal: Journal) -> None:
    rows = pending_results(db)
    if not rows:
        return
    try:
        publish_batch(db, settings, journal, rows)
    except (gb.BridgeError, OSError, sqlite3.Error) as exc:
        db.rollback()
        gb.LOGGER.warning("API delivery pending: %s", type(exc).__name__)
        for row in rows:
            gb.record_delivery_attempt(db, row["id"], exc, row["state"])


def delivery_loop(config: Path, profile: Path, stop: threading.Event,
                  wake: threading.Event, online: threading.Event, shared: ServiceConnection) -> None:
    with ExitStack() as stack:
        git = gb.GitTransport(gb.load_settings(config))
        channel = Channel(git, profile)
        stack.callback(channel.quota.close)
        settings = replace(git.settings, state_dir=channel.path)
        db = stack.enter_context(closing(gb.connect_database(channel.path / "state.sqlite3")))
        output = stack.enter_context(closing(Journal(ServiceWire(channel, shared, intake=False), "results")))
        output.sync()
        online.set()
        while not stop.is_set():
            wake.wait(0.5)
            wake.clear()
            if pending_results(db):
                stop.wait(0.08)
                deliver(db, settings, output)


def poll_requests(config: Path, profile: Path, stop: threading.Event, ready: threading.Event,
                  wake: threading.Event, shared: ServiceConnection) -> None:
    with ExitStack() as stack:
        git = gb.GitTransport(gb.load_settings(config))
        channel = Channel(git, profile)
        stack.callback(channel.quota.close)
        db = stack.enter_context(closing(gb.connect_database(channel.path / "state.sqlite3")))
        legacy = git.settings.state_dir / "state.sqlite3"

        def consume(head: str, changes: List[Change]) -> None:
            require(gb.metadata(db, "api_initialized") == channel.identity,
                    "green history exists without local checkpoints; restore the API state directory")
            claim(db, legacy, head, changes)

        wire = ServiceWire(channel, shared, intake=True)
        incoming = stack.enter_context(closing(Journal(wire, "requests", consume)))
        binding = gb.metadata(db, "api_initialized")
        require(binding in (None, channel.identity), "incorrect service state")
        cursor = incoming.current()
        require(not cursor or cursor == channel.base or gb.metadata(db, "request_head"),
                "missing receiver state; restore the API state directory")
        active_until = time.monotonic() + 30
        delay = 1.0
        while not stop.is_set():
            t = time.monotonic()
            idle = t >= active_until
            try:
                head = incoming.sync(idle=idle)
            except (gb.BridgeError, OSError, sqlite3.Error) as exc:
                ready.clear()
                db.rollback()
                gb.LOGGER.warning("API intake paused: %s", str(exc) if isinstance(exc, gb.BridgeError)
                                  else type(exc).__name__)
                delay = min(60, delay * 2)
                stop.wait(delay)
                continue
            if binding is None:
                with db:
                    gb.set_metadata(db, "api_initialized", channel.identity)
                binding = channel.identity
            ready.set()
            changed = head != cursor
            if changed:
                cursor = head
                active_until = time.monotonic() + 30
                wake.set()
            delay = 6 if channel.quota.limited() else 2 if idle else 1
            # After a slow intake, leave time for dispatch and the 80 ms result batch.
            stop.wait(max(0.30 if changed else 0.05, t + delay - time.monotonic()))


def serve(config: Path, profile: Path, stop: threading.Event) -> None:
    git = gb.GitTransport(gb.load_settings(config))
    channel = Channel(git, profile)
    channel.quota.close()
    settings = replace(git.settings, state_dir=channel.path, api_results=False, api_submit=False)
    with ExitStack() as stack:
        stack.enter_context(closing(gb.acquire_service_lock(channel.path / "service-lock.sqlite3")))
        log = RotatingFileHandler(str(channel.path / "service.log"), maxBytes=5242880,
                                  backupCount=3, encoding="utf-8-sig")
        log.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        stack.callback(log.close)
        gb.LOGGER.addHandler(log)
        stack.callback(gb.LOGGER.removeHandler, log)
        stack.callback(gb.LOGGER.setLevel, gb.LOGGER.level)
        gb.LOGGER.setLevel(gb.TASK_LOG_LEVEL)
        db = stack.enter_context(closing(gb.connect_database(channel.path / "state.sqlite3")))
        gb.recover_interrupted(db)
        dispatcher = stack.enter_context(closing(gb.ConcurrentDispatcher(settings)))
        api = stack.enter_context(closing(gb.GitHubAtomicTransport(git, git.settings)))
        shared = ServiceConnection(channel, api)
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=2))
        stack.callback(stop.set)
        delivery, ready, online = threading.Event(), threading.Event(), threading.Event()
        receiver = pool.submit(poll_requests, config, profile, stop, ready, dispatcher.wakeup, shared)
        sender = pool.submit(delivery_loop, config, profile, stop, delivery, online, shared)
        announced = False
        while not stop.is_set():
            for worker in (receiver, sender):
                if worker.done():
                    worker.result()
                    require(stop.is_set(), "channel worker stopped")
            dispatcher.wakeup.clear()
            dispatcher.reap(db)
            enabled = ready.is_set() and online.is_set()
            if enabled and not announced:
                gb.LOGGER.log(gb.TASK_LOG_LEVEL, "API_CHANNEL_READY %s shared_https", channel.name)
                announced = True
            dispatcher.schedule(db, enabled, allow_git_publication=False, allow_api_publication=False)
            if pending_results(db):
                delivery.set()
            dispatcher.wakeup.wait(0.15)


def preflight(config: Path, profile: Path) -> None:
    """Check new private branches and any independent Git receiver before starting."""
    settings = gb.load_settings(config)
    git = gb.GitTransport(settings)
    channel = Channel(git, profile)
    with closing(channel.quota), closing(gb.GitHubAtomicTransport(git, settings)) as api:
        wire = Wire(channel, api)
        for side in ("requests", "results"):
            require(wire.snapshot(channel.branch(side))[0] == channel.base, "channel already in use")
        if settings.api_only:
            print("API_PREFLIGHT_OK", gb.VERSION)
            return
        legacy_head = api.watcher.check()
    source = settings.state_dir / "state.sqlite3"
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        require(not gb.pending_jobs(db), "unfinished work in legacy receiver")
        require(gb.metadata(db, "request_head") == legacy_head, "legacy request backlog")
    print("API_PREFLIGHT_OK", channel.path)


def main() -> int:
    parser = argparse.ArgumentParser(description="Green Bridge private API service")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        if args.check:
            preflight(args.config, args.profile)
        else:
            serve(args.config, args.profile, threading.Event())
    except KeyboardInterrupt:
        return 0
    except (gb.BridgeError, sqlite3.Error, OSError) as exc:
        gb.LOGGER.error("API service stopped: %s", str(exc) if isinstance(exc, gb.BridgeError)
                        else type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
