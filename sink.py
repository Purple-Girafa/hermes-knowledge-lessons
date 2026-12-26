"""Proposal sink: dry-run (local file) or real (async POST via kb-mcp).

Dry-run (the default, and the canary mode) writes proposals to a local JSONL
file, one line per deduped key (latest content), atomically (temp + rename,
mode 0600), and nothing leaves the host. The dry-run store is durable across
processes: on init the sink read-merges any existing JSONL at ``out_path``
(skipping unparseable lines, bounded to ``MAX_STORE_KEYS``) and guards the
read/write with ``fcntl.flock`` on a sibling ``.lock`` file (a graceful
no-lock fallback on non-POSIX), so a fresh process appends to prior evidence
instead of truncating it.

Real mode (``dry_run=False``) POSTs proposals to kb-mcp's ``kb_ingest_inbox``
tool. Real mode is only reached when ``KB_LESSONS_DRY_RUN`` is explicitly off
(the config flag defaults dry). Posting is ASYNCHRONOUS and never blocks a turn:
``upsert`` enqueues a payload into a bounded queue (drop-oldest past the cap) and
returns immediately; one background worker thread drains the queue and POSTs
outside the lock with short timeouts. A failed submit is logged and counted,
NEVER raised. The worker is self-healing: ``upsert`` respawns it if it is not
running, and a single-worker guard (``_worker_running``) ensures only ONE worker
ever runs across stop/start races.

Rolling and idempotency. kb-mcp's ``kb_ingest_inbox`` writes ``_inbox/<date>-<slug>.md``
(a date-prefixed NEW file each day) and cannot update in place, so there is no
"update-in-place" semantics. "Rolling" therefore means **at most one successful
POST per ``(kind, name, file)`` per day**: the first write of a day is enqueued,
and any later write for the same key that same day is skipped as
``skipped_duplicate``. The day is marked *only after the POST succeeds* (status
``posted`` or ``duplicate_content``), so a FAILED POST is retryable the same day.
A separate in-flight set (``_enqueued``) dedupes while a POST is queued/in-flight,
so a slow POST does not enqueue the same key repeatedly.

The sink treats kb-mcp's tool-result ``status`` as the source of truth for the
outcome (not its own guess): ``posted`` (a fresh write), ``path_exists``,
``duplicate_content``, ``tier_refused``, or ``dropped`` (``error``/missing).

The store is thread-safe (a background_review fork writes from its own thread)
and bounded. In dry-run a failed write raises so the mirror can count it
``dropped``; in real mode the sink catches its own failures and counts them.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from collections import deque
from collections.abc import Callable
from typing import Any

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-POSIX (Windows): advisory locks unavailable
    _fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

#: Upper bound on the number of deduped keys kept in the dry-run store.
MAX_STORE_KEYS = 1000
#: Upper bound on the real-mode queue; past it the OLDEST payload is dropped.
MAX_QUEUE = 100

_TITLE_UNSAFE = re.compile(r"[^a-zA-Z0-9._-]")

#: kb_ingest_inbox tool-result ``status`` values that mean "not a fresh write".
_STATUS_PATH_EXISTS = "path_exists"
_STATUS_DUPLICATE = "duplicate_content"
_STATUS_ERROR = "error"
_TIER_STATUSES = frozenset({"tier_refused", "tier_error", "tier_denied"})


def title_for_key(key: str) -> str:
    """A stable filesystem-safe slug for ``key`` (stable per key, not per content)."""
    digest = hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:12]
    slug = _TITLE_UNSAFE.sub("-", key).strip(".-_")[:64]
    if not slug:
        slug = "proposal"
    return f"{slug}-{digest}"


def _proposal_key(proposal: dict[str, Any]) -> str:
    """Reconstruct the dedupe key for a stored proposal line.

    The dry-run JSONL persists proposal values only (the dedupe key is the map
    key and is not written to the file). To read-merge prior evidence on init,
    the sink rebuilds the same key the mirror computes (``mirror._key``):
    ``skill:<name>:<file>`` or ``memory:<digest>`` / ``memory:remove:<name>``.
    """
    if proposal.get("kind") == "skill":
        return f"skill:{proposal.get('name', '')}:{proposal.get('file', 'SKILL.md')}"
    content = proposal.get("content")
    if content is None:
        return f"memory:remove:{proposal.get('name', '')}"
    digest = hashlib.sha256(str(content).encode("utf-8", "replace")).hexdigest()[:16]
    return f"memory:{digest}"


def _today_iso() -> str:
    return datetime.date.today().isoformat()


def _kb_mcp_client_cls() -> type[Any]:
    """``KbMcpClient``, with the package-relative-then-flat import fallback.

    The plugin is loaded by Hermes as a package (``kb_lessons``), so the relative
    import must be tried first; the flat fallback keeps the CI/test layout working
    (the same pattern :func:`mirror.register` uses).
    """
    try:
        from .kb_mcp import KbMcpClient
    except ImportError:
        from kb_mcp import KbMcpClient
    return KbMcpClient


class Sink:
    """Writes proposals somewhere. Dry-run is a bounded, atomic local JSONL store;
    real mode enqueues each proposal for an asynchronous kb-mcp POST."""

    def __init__(
        self,
        *,
        dry_run: bool = True,
        out_path: str | None = None,
        endpoint: str | None = None,
        post: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        counters: Any | None = None,
        today: Callable[[], str] = _today_iso,
        max_queue: int = MAX_QUEUE,
    ) -> None:
        self.dry_run = dry_run
        self.out_path = out_path
        self.endpoint = endpoint
        self._post = post
        self._counters = counters
        self._today = today
        self._max_queue = max_queue
        self._lock = threading.Lock()
        self._store: dict[str, dict[str, Any]] = {}
        if dry_run and out_path:
            # Read-merge prior dry-run evidence so a fresh process does not
            # truncate proposals.jsonl (the store persists across processes).
            self._load_existing()
        # Real mode: key -> last successfully-POSTed day ("YYYY-MM-DD").
        self._last_day: dict[str, str] = {}
        # Real mode: keys currently queued/in-flight (released on post completion).
        self._enqueued: set[str] = set()
        self._queue: deque[dict[str, Any]] = deque()
        self._cond = threading.Condition(self._lock)
        self._stop_event = threading.Event()
        self._worker: threading.Thread | None = None
        # Single-worker guard: True from start() until the worker thread exits
        # (cleared in a finally), so stop/start races never spawn two workers.
        self._worker_running = False

    def upsert(self, key: str, proposal: dict[str, Any]) -> None:
        """Write (or roll up) ``proposal`` under ``key`` (thread-safe).

        Dry-run keeps the latest proposal per key (bounded, atomic JSONL). Real
        mode enqueues at most one payload per key per day and returns immediately
        (the worker POSTs later). Never raises out of real-mode ``upsert``.
        """
        if self.dry_run:
            with self._lock:
                if key not in self._store and len(self._store) >= MAX_STORE_KEYS:
                    oldest = next(iter(self._store))
                    del self._store[oldest]
                self._store[key] = proposal
                self._write_snapshot_locked()
        else:
            self._upsert_real(key, proposal)

    # -- real mode: enqueue (async) -----------------------------------------

    def _upsert_real(self, key: str, proposal: dict[str, Any]) -> None:
        today = self._today()
        with self._cond:
            if self._last_day.get(key) == today or key in self._enqueued:
                # At most one POST per (kind, name, file) per day, and no
                # duplicate while one is queued/in-flight.
                self._count("skipped_duplicate")
                logger.debug("kb_lessons: skipped same-day/in-flight repeat for %s", key)
                return
            self._enqueued.add(key)
            title = title_for_key(key)
            content = json.dumps(proposal, sort_keys=True, ensure_ascii=False)
            payload = {
                "key": key,
                "day": today,
                "title": title,
                "content": content,
                "min_tier": "public",
            }
            if len(self._queue) >= self._max_queue:
                dropped = self._queue.popleft()  # drop oldest
                self._enqueued.discard(dropped.get("key"))
                self._count("dropped_overflow")
            self._queue.append(payload)
            self._cond.notify()
        # Outside the lock: ensure a worker is running (respawns a dead one).
        self.start()

    def start(self) -> None:
        """Start the background POST worker (idempotent, single-worker)."""
        with self._cond:
            if self._worker_running:
                return
            self._stop_event.clear()
            self._worker_running = True
            self._worker = threading.Thread(
                target=self._worker_loop, name="kb-lessons-post", daemon=True
            )
            self._worker.start()

    def stop(self, timeout: float = 10.0) -> None:
        """Signal the worker and join; drains any already-queued payloads first."""
        with self._cond:
            self._stop_event.set()
            self._cond.notify_all()
            worker = self._worker
        if worker is not None:
            worker.join(timeout=timeout)

    def _worker_loop(self) -> None:
        try:
            while True:
                with self._cond:
                    while not self._queue and not self._stop_event.is_set():
                        self._cond.wait(timeout=0.5)
                    if not self._queue:
                        # Clear the slot UNDER the SAME lock as the exit decision,
                        # so an upsert can never land between "decide to exit" and
                        # "release the slot" and strand a queued item (its start()
                        # would see _worker_running True and skip the respawn).
                        self._worker_running = False
                        return  # stopped and drained
                    payload = self._queue.popleft()
                self._post_payload(payload)
        except BaseException:
            # A BaseException (e.g. KeyboardInterrupt) must still release the worker
            # slot so the next upsert can respawn a fresh worker.
            with self._cond:
                self._worker_running = False
            raise

    def _post_payload(self, payload: dict[str, Any]) -> None:
        key = str(payload.get("key") or "")
        day = str(payload.get("day") or "")
        done = False
        try:
            tool_status = None
            try:
                result = self._post_fn()(payload)
            except Exception as exc:  # noqa: BLE001 - log-and-drop, never block a turn
                # urllib raises HTTPError with ``.code``; an injected post may raise
                # with ``.status``. Either carries the HTTP status for failed_http{status}.
                status = getattr(exc, "code", None)
                if not isinstance(status, int):
                    status = getattr(exc, "status", None)
                if isinstance(status, int):
                    self._count(f"failed_http{status}")
                else:
                    self._count("dropped")
                logger.warning(
                    "kb_lessons: submit failed for %s (%s)", key, type(exc).__name__
                )
            else:
                tool_status = result.get("status") if isinstance(result, dict) else None
                if tool_status in _TIER_STATUSES:
                    self._count("tier_refused")
                elif tool_status == _STATUS_PATH_EXISTS:
                    self._count("path_exists")
                elif tool_status == _STATUS_DUPLICATE:
                    self._count("duplicate_content")
                    done = True
                elif tool_status == _STATUS_ERROR:
                    self._count("dropped")
                else:
                    self._count("posted")
                    done = True
                logger.debug("kb_lessons: posted %s status=%r", key, tool_status)
        finally:
            # Always release the in-flight mark — even on a BaseException — so the
            # key is never stranded; mark the day done only on success, so a failed
            # POST stays retryable the same day.
            with self._cond:
                self._enqueued.discard(key)
                if done:
                    if key not in self._last_day and len(self._last_day) >= MAX_STORE_KEYS:
                        oldest = next(iter(self._last_day))
                        del self._last_day[oldest]
                    self._last_day[key] = day

    def _post_fn(self) -> Callable[[dict[str, Any]], dict[str, Any]]:
        if self._post is not None:
            return self._post
        # Default post: the kb-mcp client, built lazily (real mode only). The
        # credential is re-resolved per POST (matching the reference transport's
        # per-call _kb_server()), so a credential rotation is picked up; the MCP
        # session cache still dedupes the handshake by credential digest.
        cls = _kb_mcp_client_cls()

        def post(payload: dict[str, Any]) -> dict[str, Any]:
            return cls.from_hermes_config().ingest_inbox(
                payload["content"],
                title=payload.get("title"),
                min_tier=payload.get("min_tier", "public"),
            )

        self._post = post
        return post

    def _count(self, name: str) -> None:
        if self._counters is not None:
            self._counters.inc(name)

    # -- dry-run ------------------------------------------------------------

    def _lock_file(self) -> str:
        return f"{self.out_path}.lock"

    def _ensure_parent_dir(self, out_path: str) -> None:
        """Create the output dir (0700) so a fresh install can open the lock file.

        ``~/.hermes/kb-lessons/`` does not exist on a first install; without this
        the lock open below raises ``FileNotFoundError`` and takes down ``register``.
        """
        parent = os.path.dirname(os.path.abspath(out_path))
        os.makedirs(parent, mode=0o700, exist_ok=True)

    def _acquire_lock(self) -> Any:
        """Take the exclusive advisory lock on the sibling .lock file.

        Returns an open file handle to hold the lock, or None when there is no
        ``fcntl`` (non-POSIX) or no out_path (a graceful no-lock fallback).
        """
        fcntl_mod: Any = _fcntl
        if fcntl_mod is None or not self.out_path:
            return None
        # SIM115: the handle must stay open for the lifetime of the flock (released
        # only on unlock/close), so a context manager cannot be used here.
        fh = open(self._lock_file(), "a")  # noqa: SIM115
        fcntl_mod.flock(fh.fileno(), fcntl_mod.LOCK_EX)
        return fh

    def _release_lock(self, fh: Any) -> None:
        if fh is None:
            return
        try:
            fcntl_mod: Any = _fcntl
            if fcntl_mod is not None:
                fcntl_mod.flock(fh.fileno(), fcntl_mod.LOCK_UN)
        finally:
            fh.close()

    @staticmethod
    def _newer(a: dict[str, Any], b: dict[str, Any]) -> bool:
        # ISO-8601 UTC timestamps sort lexicographically; a missing timestamp is
        # treated as oldest.
        return (a.get("timestamp") or "") > (b.get("timestamp") or "")

    def _read_merge_locked(self, out_path: str) -> None:
        """Merge the on-disk JSONL into ``_store`` (newest-wins) under the held lock.

        Every parseable line is re-keyed and merged: a key not already present is
        added (bounded to ``MAX_STORE_KEYS``), and a key already present keeps the
        entry with the later timestamp. Unparseable lines are skipped; a missing
        file means no prior evidence.
        """
        try:
            with open(out_path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue  # skip an unparseable line, never fail the merge
                    if not isinstance(obj, dict):
                        continue
                    stored_key = obj.pop("_key", None)
                    key = (
                        stored_key
                        if isinstance(stored_key, str) and stored_key
                        else _proposal_key(obj)
                    )
                    existing = self._store.get(key)
                    if existing is None:
                        if len(self._store) >= MAX_STORE_KEYS:
                            break  # bounded: a new key past the cap is not merged
                        self._store[key] = obj
                    elif self._newer(obj, existing):
                        self._store[key] = obj
        except FileNotFoundError:
            pass  # no prior evidence yet

    def _load_existing(self) -> None:
        """Read-merge prior dry-run evidence into the store on init (never truncates).

        Fails OPEN: any error here (a missing dir, an unopenable lock file, a
        corrupt line) logs a warning and leaves an empty store, so a fresh install
        never crashes ``register``.
        """
        out_path = self.out_path
        if not out_path:
            return
        try:
            self._ensure_parent_dir(out_path)
            lock_fh = self._acquire_lock()
            try:
                self._read_merge_locked(out_path)
            finally:
                self._release_lock(lock_fh)
        except Exception:
            logger.warning(
                "kb_lessons: failed to load prior dry-run evidence; starting empty",
                exc_info=True,
            )

    def _write_snapshot_locked(self) -> None:
        out_path = self.out_path
        if not out_path:
            raise RuntimeError("dry-run requires out_path")
        self._ensure_parent_dir(out_path)
        parent = os.path.dirname(os.path.abspath(out_path))
        # Serialize across processes with the sibling lock, and re-read + merge the
        # current file UNDER that lock before writing, so a second process's lines
        # are not lost (the atomic temp+rename below guards only against a partial
        # write, not a lost update from a concurrent writer).
        lock_fh = self._acquire_lock()
        try:
            self._read_merge_locked(out_path)
            # Atomic + private: mkstemp creates the temp file 0600 in the same dir
            # (no fixed name to collide across processes), then rename over the target.
            fd, tmp = tempfile.mkstemp(dir=parent, prefix=".proposals-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.writelines(
                        json.dumps({"_key": key, **self._store[key]}) + "\n"
                        for key in sorted(self._store)
                    )
                os.replace(tmp, out_path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        finally:
            self._release_lock(lock_fh)
