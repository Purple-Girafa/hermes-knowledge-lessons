"""Tests for the sink: dry-run keyed file, rolling, atomicity, bounds, and real mode."""

import json
import os
import shutil
import stat
import threading
import time
from pathlib import Path

import pytest

from sink import MAX_STORE_KEYS, Sink


def _read_lines(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def test_dry_run_writes_one_line_per_key_latest_content(tmp_path) -> None:
    out = str(tmp_path / "proposals.jsonl")
    sink = Sink(dry_run=True, out_path=out)
    sink.upsert("skill:foo", {"name": "foo", "content": "v1"})
    sink.upsert("skill:foo", {"name": "foo", "content": "v2"})
    sink.upsert("skill:bar", {"name": "bar", "content": "b"})
    lines = _read_lines(out)
    assert [l["name"] for l in lines] == ["bar", "foo"]
    foo = next(l for l in lines if l["name"] == "foo")
    assert foo["content"] == "v2"


def test_dry_run_requires_out_path(tmp_path) -> None:
    sink = Sink(dry_run=True, out_path=None)
    with pytest.raises(RuntimeError):
        sink.upsert("skill:foo", {"name": "foo"})


def test_dry_run_file_is_0600_and_atomic(tmp_path) -> None:
    out = str(tmp_path / "proposals.jsonl")
    sink = Sink(dry_run=True, out_path=out)
    sink.upsert("skill:foo", {"name": "foo", "content": "v"})
    mode = stat.S_IMODE(os.stat(out).st_mode)
    assert mode == 0o600
    leftovers = [f for f in os.listdir(tmp_path) if f.startswith(".proposals-")]
    assert leftovers == []


def test_store_is_bounded_and_evicts_oldest(tmp_path) -> None:
    out = str(tmp_path / "proposals.jsonl")
    sink = Sink(dry_run=True, out_path=out)
    for i in range(MAX_STORE_KEYS + 5):
        sink.upsert(f"skill:s{i}", {"name": f"s{i}", "content": str(i)})
    lines = _read_lines(out)
    assert len(lines) == MAX_STORE_KEYS
    assert all(l["name"] != "s0" for l in lines)
    assert any(l["name"] == f"s{MAX_STORE_KEYS + 4}" for l in lines)


# -- real mode (non-dry-run) -------------------------------------------


class _RecordingPost:
    def __init__(self, result=None, exc=None):
        self.calls = []
        self.result = result if result is not None else {"status": "ok"}
        self.exc = exc

    def __call__(self, payload):
        self.calls.append(payload)
        if self.exc is not None:
            raise self.exc
        return self.result


class _BlockingPost:
    """A post that records and blocks until released (for async/race tests)."""

    def __init__(self, result=None):
        self.calls = []
        self.result = result if result is not None else {"status": "ok"}
        self.started = threading.Event()
        self.release = threading.Event()

    def __call__(self, payload):
        self.calls.append(payload)
        self.started.set()
        self.release.wait(timeout=5.0)
        return self.result


class _RecordingCounters:
    def __init__(self):
        self.counts = {}

    def inc(self, name):
        self.counts[name] = self.counts.get(name, 0) + 1


class _HttpError(Exception):
    def __init__(self, code):
        super().__init__(f"HTTP {code}")
        self.code = code  # urllib.error.HTTPError carries the status as ``.code``


class _Days:
    """Injectable ``today``: returns the next day, then clamps to the last."""

    def __init__(self, days):
        self._days = list(days)
        self._i = 0

    def __call__(self):
        d = self._days[min(self._i, len(self._days) - 1)]
        self._i += 1
        return d


def _proposal(content, **over):
    p = {
        "kind": "skill",
        "agent": "example-agent",
        "action": "patch",
        "name": "foo",
        "content": content,
        "file": "SKILL.md",
        "session_id": "s1",
        "turn_id": "t1",
        "timestamp": "2026-01-01T00:00:00+00:00",
    }
    p.update(over)
    return p


def _drain(sink):
    sink.start()
    sink.stop()


def test_dry_run_default_never_posts(tmp_path) -> None:
    out = str(tmp_path / "proposals.jsonl")
    post = _RecordingPost()
    sink = Sink(dry_run=True, out_path=out, post=post)
    sink.upsert("skill:foo:SKILL.md", _proposal("v1"))
    assert post.calls == []
    assert _read_lines(out)  # still wrote the local file


def test_real_mode_async_posts_and_counts() -> None:
    post = _RecordingPost(result={"status": "ok"})
    counters = _RecordingCounters()
    sink = Sink(dry_run=False, post=post, counters=counters)
    sink.upsert("skill:foo:SKILL.md", _proposal("v1"))
    sink.upsert("skill:bar:SKILL.md", _proposal("b"))
    _drain(sink)
    assert len(post.calls) == 2
    assert counters.counts["posted"] == 2


def test_upsert_starts_worker_when_not_running() -> None:
    """Upsert respawns a worker that is not running."""
    post = _RecordingPost(result={"status": "ok"})
    sink = Sink(dry_run=False, post=post)
    assert not sink._worker_running
    sink.upsert("skill:a:SKILL.md", _proposal("a"))
    assert sink._worker_running
    sink.stop()
    assert len(post.calls) == 1


def test_dead_worker_is_respawned() -> None:
    post = _RecordingPost(result={"status": "ok"})
    sink = Sink(dry_run=False, post=post)
    sink.upsert("skill:a:SKILL.md", _proposal("a"))
    sink.stop()  # worker drains and exits
    assert not sink._worker_running
    sink.upsert("skill:b:SKILL.md", _proposal("b"))  # respawns a dead worker
    assert sink._worker_running
    sink.stop()
    assert [p["key"] for p in post.calls] == ["skill:a:SKILL.md", "skill:b:SKILL.md"]


def test_worker_slot_released_atomically_with_exit() -> None:
    """_worker_running clears under the exit lock, so no item strands."""
    post = _BlockingPost()
    sink = Sink(dry_run=False, post=post)
    sink.start()
    # Enqueue A; the worker picks it up and blocks.
    sink.upsert("skill:a:SKILL.md", _proposal("a"))
    assert post.started.wait(timeout=5.0)
    # Release A and stop: the worker drains A, then decides to exit and clears the
    # slot under the SAME lock as that decision (no window for an upsert to strand).
    post.release.set()
    sink.stop(timeout=5.0)
    assert not sink._worker_running
    assert len(post.calls) == 1
    # An item enqueued immediately after the exit is drained by a respawned worker.
    sink.upsert("skill:b:SKILL.md", _proposal("b"))
    sink.stop(timeout=5.0)
    assert [p["key"] for p in post.calls] == ["skill:a:SKILL.md", "skill:b:SKILL.md"]


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_base_exception_post_still_releases_in_flight() -> None:
    """A BaseException must still clear the in-flight mark."""
    class _Boom(BaseException):
        pass

    calls = []
    state = {"boom": True}

    def flaky_post(payload):
        calls.append(payload)
        if state["boom"]:
            state["boom"] = False
            raise _Boom()
        return {"status": "ok"}

    counters = _RecordingCounters()
    sink = Sink(dry_run=False, post=flaky_post, counters=counters)
    sink.upsert("skill:foo:SKILL.md", _proposal("v1"))
    sink.stop()  # worker posts -> BaseException -> dies; the finally clears _enqueued
    assert "skill:foo:SKILL.md" not in sink._enqueued
    # The same key re-enqueues and posts (NOT skipped forever).
    sink.upsert("skill:foo:SKILL.md", _proposal("v1"))
    _drain(sink)
    assert len(calls) == 2  # re-enqueued + re-posted
    assert counters.counts["posted"] == 1


def test_upsert_returns_without_waiting_for_post() -> None:
    """Upsert enqueues and returns; it never blocks on the POST."""
    post = _BlockingPost()
    sink = Sink(dry_run=False, post=post)
    t0 = time.monotonic()
    sink.upsert("skill:a:SKILL.md", _proposal("a"))
    assert time.monotonic() - t0 < 1.0
    post.release.set()
    sink.stop()


def test_stop_start_race_does_not_spawn_second_worker() -> None:
    """stop -> (join timeout) -> start must never spawn a second worker."""
    post = _BlockingPost()
    sink = Sink(dry_run=False, post=post)
    sink.start()
    worker_a = sink._worker
    sink.upsert("skill:a:SKILL.md", _proposal("a"))
    assert post.started.wait(timeout=5.0)  # worker is now blocked in the post
    sink.stop(timeout=0.01)  # join times out (the post is still blocking)
    sink.start()  # must be a no-op: the worker is still running
    assert sink._worker is worker_a  # no second worker spawned
    post.release.set()
    sink.stop(timeout=5.0)
    assert len(post.calls) == 1  # the payload was POSTed exactly once


def test_in_flight_dedup_prevents_duplicate_enqueue() -> None:
    post = _RecordingPost(result={"status": "ok"})
    counters = _RecordingCounters()
    sink = Sink(
        dry_run=False, post=post, counters=counters, today=_Days(["2026-01-01", "2026-01-01"])
    )
    sink.upsert("skill:foo:SKILL.md", _proposal("v1"))
    sink.upsert("skill:foo:SKILL.md", _proposal("v2"))  # in-flight -> skipped
    _drain(sink)
    assert len(post.calls) == 1
    assert counters.counts["skipped_duplicate"] == 1


def test_same_day_rolling_skips_later_writes() -> None:
    post = _RecordingPost(result={"status": "ok"})
    counters = _RecordingCounters()
    sink = Sink(
        dry_run=False, post=post, counters=counters, today=_Days(["2026-01-01", "2026-01-01"])
    )
    sink.upsert("skill:foo:SKILL.md", _proposal("v1"))
    _drain(sink)  # day 1 POST succeeds -> the day is marked done
    sink.upsert("skill:foo:SKILL.md", _proposal("v2"))  # same day -> skipped, not re-POSTed
    _drain(sink)
    assert len(post.calls) == 1
    assert counters.counts["posted"] == 1
    assert counters.counts["skipped_duplicate"] == 1


def test_new_day_posts_again() -> None:
    post = _RecordingPost(result={"status": "ok"})
    counters = _RecordingCounters()
    sink = Sink(
        dry_run=False, post=post, counters=counters, today=_Days(["2026-01-01", "2026-01-02"])
    )
    sink.upsert("skill:foo:SKILL.md", _proposal("v1"))
    _drain(sink)  # day 1 POST succeeds
    sink.upsert("skill:foo:SKILL.md", _proposal("v2"))  # a new day re-posts the key
    _drain(sink)
    assert len(post.calls) == 2
    assert counters.counts["posted"] == 2


def test_failed_post_is_retryable_same_day() -> None:
    """A failed POST does not mark the day, so the next upsert retries."""
    post = _RecordingPost(exc=RuntimeError("down"))
    counters = _RecordingCounters()
    sink = Sink(
        dry_run=False, post=post, counters=counters, today=_Days(["2026-01-01", "2026-01-01"])
    )
    sink.upsert("skill:foo:SKILL.md", _proposal("v1"))
    _drain(sink)  # POST fails -> dropped, day NOT marked
    assert counters.counts["dropped"] == 1
    sink.upsert("skill:foo:SKILL.md", _proposal("v1"))  # same day, retryable
    _drain(sink)
    assert counters.counts["dropped"] == 2
    assert len(post.calls) == 2  # re-POSTed, not skipped


def test_status_path_exists_counted() -> None:
    post = _RecordingPost(result={"status": "path_exists"})
    counters = _RecordingCounters()
    sink = Sink(dry_run=False, post=post, counters=counters)
    sink.upsert("skill:foo:SKILL.md", _proposal("v1"))
    _drain(sink)
    assert counters.counts["path_exists"] == 1
    assert counters.counts.get("posted", 0) == 0


def test_status_duplicate_content_counted() -> None:
    post = _RecordingPost(result={"status": "duplicate_content"})
    counters = _RecordingCounters()
    sink = Sink(dry_run=False, post=post, counters=counters)
    sink.upsert("skill:foo:SKILL.md", _proposal("v1"))
    _drain(sink)
    assert counters.counts["duplicate_content"] == 1


def test_status_tier_refused_counted() -> None:
    post = _RecordingPost(result={"status": "tier_refused"})
    counters = _RecordingCounters()
    sink = Sink(dry_run=False, post=post, counters=counters)
    sink.upsert("skill:foo:SKILL.md", _proposal("v1"))
    _drain(sink)
    assert counters.counts["tier_refused"] == 1


def test_status_error_counts_dropped() -> None:
    post = _RecordingPost(result={"status": "error"})
    counters = _RecordingCounters()
    sink = Sink(dry_run=False, post=post, counters=counters)
    sink.upsert("skill:foo:SKILL.md", _proposal("v1"))
    _drain(sink)
    assert counters.counts["dropped"] == 1


def test_http_failure_counts_failed_http_status() -> None:
    post = _RecordingPost(exc=_HttpError(403))
    counters = _RecordingCounters()
    sink = Sink(dry_run=False, post=post, counters=counters)
    sink.upsert("skill:foo:SKILL.md", _proposal("v1"))
    _drain(sink)
    assert counters.counts["failed_http403"] == 1
    assert counters.counts.get("posted", 0) == 0


def test_non_http_failure_counts_dropped() -> None:
    post = _RecordingPost(exc=RuntimeError("down"))
    counters = _RecordingCounters()
    sink = Sink(dry_run=False, post=post, counters=counters)
    sink.upsert("skill:foo:SKILL.md", _proposal("v1"))
    _drain(sink)
    assert counters.counts["dropped"] == 1


def test_never_raises_out_of_upsert() -> None:
    sink = Sink(dry_run=False, post=_RecordingPost(exc=RuntimeError("boom")))
    # Must not raise; a hook must never block a turn.
    sink.upsert("skill:foo:SKILL.md", _proposal("v1"))
    sink.upsert("skill:foo:SKILL.md", _proposal("v2"))
    _drain(sink)


def test_title_is_stable_per_key_and_min_tier_public() -> None:
    post = _RecordingPost(result={"status": "ok"})
    sink = Sink(
        dry_run=False, post=post, today=_Days(["2026-01-01", "2026-01-02", "2026-01-02"])
    )
    sink.upsert("skill:foo:SKILL.md", _proposal("v1"))
    _drain(sink)
    sink.upsert("skill:foo:SKILL.md", _proposal("v2"))  # new day -> same key re-posted
    _drain(sink)
    sink.upsert("skill:bar:references/api.md", _proposal("b"))
    _drain(sink)
    t1 = post.calls[0]["title"]
    t2 = post.calls[1]["title"]
    t3 = post.calls[2]["title"]
    assert t1 == t2  # same key -> same (stable) title
    assert t1 != t3  # different key -> different title
    for t in (t1, t3):
        assert all(c.isalnum() or c in ".-_" for c in t)
    assert post.calls[0]["content"].startswith("{")
    assert post.calls[0]["min_tier"] == "public"


def test_queue_overflow_drops_oldest_and_counts() -> None:
    post = _BlockingPost()
    counters = _RecordingCounters()
    sink = Sink(dry_run=False, post=post, counters=counters, max_queue=2)
    sink.upsert("skill:a:SKILL.md", _proposal("a"))  # worker pops a, blocks in the post
    assert post.started.wait(timeout=5.0)  # worker is now blocked
    sink.upsert("skill:b:SKILL.md", _proposal("b"))
    sink.upsert("skill:c:SKILL.md", _proposal("c"))
    sink.upsert("skill:d:SKILL.md", _proposal("d"))  # queue full -> drops oldest (b)
    post.release.set()
    _drain(sink)
    assert counters.counts["dropped_overflow"] == 1
    keys = [p["key"] for p in post.calls]
    assert keys[0] == "skill:a:SKILL.md"  # in-flight a was not dropped
    assert set(keys[1:]) == {"skill:c:SKILL.md", "skill:d:SKILL.md"}
    assert "skill:b:SKILL.md" not in keys


def test_real_mode_path_resolves_as_package(tmp_path, monkeypatch) -> None:
    """HIGH 1: the client AND shared-transport imports must resolve AS A PACKAGE."""
    src = Path(__file__).resolve().parent.parent
    pkg = tmp_path / "kb_lessons"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    shutil.copy(src / "sink.py", pkg / "sink.py")
    shutil.copy(src / "kb_mcp.py", pkg / "kb_mcp.py")
    shutil.copy(src / "kbmcp_transport.py", pkg / "kbmcp_transport.py")
    monkeypatch.syspath_prepend(str(tmp_path))
    import kb_lessons.kb_mcp as pkg_kbmcp
    import kb_lessons.sink as pkg_sink

    cls = pkg_sink._kb_mcp_client_cls()
    assert cls.__name__ == "KbMcpClient"
    # The relative import must have bound the PACKAGE's own transport (not the
    # flat repo-root one): its qualified name is kb_lessons.kbmcp_transport.
    assert pkg_kbmcp._transport.__name__ == "kb_lessons.kbmcp_transport"
    assert pkg_kbmcp._kb_server is pkg_kbmcp._transport._server


def test_dry_run_read_merges_prior_evidence(tmp_path) -> None:
    """A fresh process must not truncate prior dry-run evidence.

    On init the sink read-merges the existing JSONL at out_path, so an upsert
    adds to the prior line rather than replacing the file (which would wipe it).
    """
    out = str(tmp_path / "proposals.jsonl")
    prior = {
        "kind": "skill",
        "agent": "example-agent",
        "action": "create",
        "name": "prior",
        "content": "old lesson",
        "file": "SKILL.md",
        "session_id": "s0",
        "turn_id": "t0",
        "timestamp": "2026-01-01T00:00:00+00:00",
    }
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(prior) + "\n")

    sink = Sink(dry_run=True, out_path=out)  # init read-merges the prior line
    sink.upsert(
        "skill:new",
        {
            "kind": "skill",
            "agent": "example-agent",
            "action": "create",
            "name": "new",
            "content": "new lesson",
            "file": "SKILL.md",
        },
    )

    lines = _read_lines(out)
    names = [l["name"] for l in lines]
    assert "prior" in names  # prior evidence survives (not truncated)
    assert "new" in names  # the new write lands alongside it
    assert len(lines) == 2


def test_fresh_install_creates_dir_and_does_not_crash(tmp_path) -> None:
    """A home without ~/.hermes/kb-lessons/ must not crash Sink construction.

    On a first install the output dir does not exist, so the lock open would raise
    FileNotFoundError. The sink must create the dir (0700) and fail open.
    """
    out = str(tmp_path / "nested" / "kb-lessons" / "proposals.jsonl")
    sink = Sink(dry_run=True, out_path=out)  # must not raise
    sink.upsert("skill:foo", {"kind": "skill", "name": "foo", "content": "v1", "file": "SKILL.md"})
    lines = _read_lines(out)
    assert [l["name"] for l in lines] == ["foo"]
    parent = os.path.dirname(out)
    assert stat.S_IMODE(os.stat(parent).st_mode) == 0o700


def test_write_remerges_a_concurrent_writers_line(tmp_path) -> None:
    """Two processes must not lose each other's lines.

    Writer A writes after writer B is constructed (so B's init saw an empty file).
    B's write re-reads + merges the file under the lock, so A's line survives.
    """
    out = str(tmp_path / "proposals.jsonl")
    a = Sink(dry_run=True, out_path=out)
    b = Sink(dry_run=True, out_path=out)
    a.upsert("skill:a", {"kind": "skill", "name": "a", "content": "A", "file": "SKILL.md"})
    b.upsert("skill:b", {"kind": "skill", "name": "b", "content": "B", "file": "SKILL.md"})
    lines = _read_lines(out)
    names = {l["name"] for l in lines}
    assert names == {"a", "b"}  # neither line was truncated away
