"""Core mirror logic for hermes-plugin-kb-lessons.

Observes two public Hermes plugin hooks and mirrors what ``background_review``
(or any foreground write) actually wrote into the KB as a PROPOSAL.

* ``post_tool_call`` (model_tools._emit_post_tool_call_hook) is the content
  source: it carries the full tool args (the skill content, the memory
  operations) plus ``status``, ``session_id``, ``turn_id``. Filtered to
  ``tool_name in {"skill_manage", "memory"}`` at the very top (zero overhead for
  every other tool), and only acted on when ``status == "ok"``.
* ``on_skill_lifecycle`` (skill_usage._emit_skill_lifecycle) is a cross-check
  only: it confirms a skill write really happened but carries no content.

Design rule: no lesson is a valid outcome: the plugin mirrors only what the
review actually wrote and never generates a lesson itself. No model call here.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

#: The only tools whose post_tool_call events carry lesson content.
MIRRORED_TOOLS = frozenset({"skill_manage", "memory"})

#: skill_manage actions that carry new lesson content. ``create``/``edit``/``patch``
#: mirror a SKILL.md write; ``write_file`` mirrors a supporting file's content.
#: ``delete``/``remove_file`` carry no content (a removal, not a lesson).
_SKILL_CONTENT_ACTIONS = frozenset({"create", "edit", "patch", "write_file"})
#: memory operations that carry new content (vs a removal).
_MEMORY_CONTENT_OPS = frozenset({"add", "patch"})

#: The scrubber shape: text in, (scrubbed text, num_redactions) out.
Scrubber = Callable[[str], tuple[str, int]]

#: A pathological tool arg must not bloat the file or the POST.
MAX_CONTENT_CHARS = 10_000
#: The skill name is model-chosen: cap its length and restrict its charset.
MAX_NAME_CHARS = 100
_NAME_SAFE = re.compile(r"[^a-zA-Z0-9._/-]")
#: Upper bound on the seen-key set (mirrors the sink's bound).
MAX_SEEN_KEYS = 1000


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if raw == "":
        return default
    return raw in ("1", "true", "yes", "on")


def _dry_run_flag(name: str, default: bool = True) -> bool:
    # Only an explicit 0/false/no/off leaves dry-run; anything else (including a
    # typo like "ture") stays dry.
    raw = os.environ.get(name, "").strip().lower()
    if raw == "":
        return default
    return raw not in ("0", "false", "no", "off")


@dataclass(frozen=True)
class Config:
    """Plugin config, read from the environment (no Hermes config dependency)."""

    enabled: bool
    dry_run: bool
    agent: str
    out_path: str
    endpoint: str

    @classmethod
    def from_env(cls) -> Config:
        return cls(
            # Kill switch: off = byte-identical no-op (no hooks registered).
            enabled=_env_flag("KB_LESSONS_ENABLED"),
            # Canary starts in dry-run: write proposals to a local file only.
            dry_run=_dry_run_flag("KB_LESSONS_DRY_RUN", default=True),
            agent=os.environ.get("KB_LESSONS_AGENT", "").strip() or socket.gethostname(),
            out_path=os.environ.get("KB_LESSONS_OUT", "").strip()
            or os.path.expanduser("~/.hermes/kb-lessons/proposals.jsonl"),
            endpoint=os.environ.get("KB_LESSONS_ENDPOINT", "").strip(),
        )


class Counters:
    """Thread-safe counters for the rollout measurement.

    The sink also counts into this object in real mode (``posted``, ``updated``,
    ``skipped_duplicate`` and the dynamic ``failed_http{status}`` family), so
    ``snapshot`` returns every counter ever incremented, not a fixed set.
    """

    #: Always-present counters (so a snapshot reads deterministically even when a
    #: family was never incremented).
    _BASE_NAMES = (
        "writes",
        "dropped",
        "scrubbed",
        "deduped",
        "lifecycle",
        "posted",
        "path_exists",
        "duplicate_content",
        "tier_refused",
        "skipped_duplicate",
        "dropped_overflow",
        "staged_skipped",
    )

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {name: 0 for name in self._BASE_NAMES}

    def inc(self, name: str) -> None:
        with self._lock:
            self._counts[name] = self._counts.get(name, 0) + 1

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counts)

    def __getattr__(self, name: str) -> int:
        # Attribute-style reads for tests/back-compat (``counters.writes``); a
        # never-incremented counter reads 0. Real/dunder attributes stay off this
        # path, so a genuine missing attribute still raises AttributeError.
        if name.startswith("_"):
            raise AttributeError(name)
        with self._lock:
            return self._counts.get(name, 0)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Mirror:
    """Observes the two hooks and mirrors writes into the sink."""

    def __init__(
        self,
        config: Config,
        *,
        sink: Any,
        scrubber: Scrubber | None = None,
        counters: Counters | None = None,
        now: Callable[[], str] = _now_iso,
    ) -> None:
        self.config = config
        self.sink = sink
        self.scrubber = scrubber
        self.counters = counters or Counters()
        self.now = now
        # Ordered so the oldest can be evicted past MAX_SEEN_KEYS.
        self._seen: dict[str, None] = {}
        self._lock = threading.Lock()

    # -- hook callbacks ----------------------------------------------------

    def on_tool_call(self, **kwargs: Any) -> None:
        """post_tool_call: mirror skill/memory writes, and nothing else."""
        tool_name = kwargs.get("tool_name")
        # Guard unhashable values first, then the zero-overhead filter: nothing
        # runs for any tool that is not skill_manage/memory.
        if not isinstance(tool_name, str) or tool_name not in MIRRORED_TOOLS:
            return
        if kwargs.get("status") != "ok":
            return  # only mirror what actually succeeded
        # An unattended memory consolidation reports success:true staged:true without
        # touching MEMORY.md (memory_tool.py:199): the batch was staged for approval,
        # not committed. A proposal for content that never landed must not be mirrored.
        result = kwargs.get("result")
        if isinstance(result, str):
            try:
                parsed = json.loads(result)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, dict) and parsed.get("staged"):
                self.counters.inc("staged_skipped")
                return
        args = kwargs.get("args") or {}
        if not isinstance(args, dict):
            return

        if tool_name == "skill_manage":
            proposals = self._extract_skill(args, kwargs)
        else:
            proposals = self._extract_memory(args, kwargs)

        for proposal in proposals:
            self._mirror(proposal)

    def on_skill_lifecycle(self, **kwargs: Any) -> None:
        """Cross-check only: a skill write really happened (no content here)."""
        self.counters.inc("lifecycle")
        skill_name = kwargs.get("skill_name")
        if isinstance(skill_name, str) and self.scrubber is not None:
            try:
                skill_name, _n = self.scrubber(skill_name)
            except Exception:
                skill_name = "[unscrubbed-name]"
        logger.debug(
            "kb_lessons: skill lifecycle %s %s (cross-check)",
            kwargs.get("action"),
            skill_name,
        )

    # -- extraction --------------------------------------------------------

    def _extract_skill(self, args: dict[str, Any], hook: dict[str, Any]) -> list[dict[str, Any]]:
        operations = args.get("operations")
        if operations is not None:
            # Advertised batch shape (tools/skill_manager_tool.py:880-937): the call
            # IS an `operations` array (each op its own action shape). A non-list
            # value here is an unknown/future shape — log once and drop rather than
            # silently mirror zero.
            if not isinstance(operations, list):
                self._drop_skill("args shape not recognized")
                return []
            # The top-level `name` is the staged-replay default (the batch handler's
            # default_name, tools/skill_manager_batch.py): an op may omit `name` and
            # fall back to it.
            default_name = args.get("name")
            proposals: list[dict[str, Any]] = []
            for op in operations:
                if not isinstance(op, dict):
                    self._drop_skill("non-dict operation in batch")
                    continue
                action = op.get("action")
                if not isinstance(action, str) or not action:
                    self._drop_skill("operation missing action")
                    continue
                name = op.get("name") or default_name
                if not isinstance(name, str) or not name:
                    self._drop_skill("operation missing name")
                    continue
                if action not in _SKILL_CONTENT_ACTIONS:
                    continue  # delete/remove_file carry no lesson content (valid)
                content = (
                    op.get("content") or op.get("new_string") or op.get("file_content") or ""
                )
                if not content:
                    # A patch whose new_string is explicitly "" is a legitimate
                    # deletion (removing text), not a miss: skip quietly.
                    if action == "patch" and op.get("new_string") == "":
                        continue
                    # Any other empty: a content action whose content sat in an
                    # unrecognized key.
                    self._drop_skill(f"{action} op with no recognizable content")
                    continue
                proposals.append(
                    self._proposal("skill", action, name, content, hook, file=self._skill_file(op))
                )
            return proposals
        # Legacy flat single-op shape (compat_args: tools/skill_manager_tool.py:948).
        action = args.get("action")
        name = args.get("name")
        if isinstance(action, str) and isinstance(name, str):
            if action not in _SKILL_CONTENT_ACTIONS:
                return []
            content = (
                args.get("content") or args.get("new_string") or args.get("file_content") or ""
            )
            if not content:
                if action == "patch" and args.get("new_string") == "":
                    return []  # explicit empty new_string is a legitimate deletion
                self._drop_skill(f"{action} op with no recognizable content")
                return []
            return [
                self._proposal("skill", action, name, content, hook, file=self._skill_file(args))
            ]
        # Neither a batch nor a flat op: a shape this plugin does not recognize.
        # A fully empty args is a no-op, not a shape change.
        if args:
            self._drop_skill("args shape not recognized")
        return []

    def _skill_file(self, op: dict[str, Any]) -> str:
        """The file an op targets: SKILL.md unless it names a supporting file."""
        fp = op.get("file_path")
        if isinstance(fp, str) and fp.strip():
            return fp.strip()
        return "SKILL.md"

    def _drop_skill(self, reason: str) -> None:
        self.counters.inc("dropped")
        logger.warning("kb_lessons: skill_manage %s; dropped", reason)

    def _extract_memory(self, args: dict[str, Any], hook: dict[str, Any]) -> list[dict[str, Any]]:
        target = args.get("target") or "memory"
        proposals: list[dict[str, Any]] = []
        operations = args.get("operations")
        if isinstance(operations, list) and operations:
            for raw_op in operations:
                if not isinstance(raw_op, dict):
                    continue
                action = raw_op.get("action")
                if not isinstance(action, str):
                    continue
                if action in _MEMORY_CONTENT_OPS:
                    # ``new_text`` aliases ``content`` (memory_tool.py:253,
                    # memory_tool_store.py:601): read content first, then new_text.
                    content = raw_op.get("content") or raw_op.get("new_text")
                    if content:
                        proposals.append(self._proposal("memory", action, target, content, hook))
                elif action == "remove":
                    proposals.append(self._proposal("memory", "remove", target, None, hook))
            return proposals
        # Legacy single-op shape (action/content).
        action = args.get("action")
        if not isinstance(action, str):
            return []
        if action in _MEMORY_CONTENT_OPS:
            content = args.get("content") or args.get("new_text")
            if content:
                return [self._proposal("memory", action, target, content, hook)]
        if action == "remove":
            return [self._proposal("memory", "remove", target, None, hook)]
        return []

    def _proposal(
        self, kind: str, action: str, name: str, content: str | None, hook: dict[str, Any],
        file: str = "",
    ) -> dict[str, Any]:
        proposal: dict[str, Any] = {
            "kind": kind,
            "agent": self.config.agent,
            "action": action,
            "name": name,
            "content": content,  # None = a removal, mirrored as a removal not content
            "session_id": hook.get("session_id") or "",
            "turn_id": hook.get("turn_id") or "",
            "timestamp": self.now(),
        }
        if file:
            proposal["file"] = file
        return proposal

    # -- mirror path -------------------------------------------------------

    def _mirror(self, proposal: dict[str, Any]) -> None:
        if self.scrubber is None:
            # Fail-closed: no redactor means we cannot certify anything is safe to
            # leave the host — drop it (register already refuses to start without
            # one, so this is a belt-and-suspenders guard).
            self.counters.inc("dropped")
            logger.warning("kb_lessons: scrubber unavailable; dropped")
            return

        # The name is model-chosen: scrub it, cap it, restrict its charset.
        try:
            name = self._sanitize_name(str(proposal["name"]))
        except Exception as exc:
            self.counters.inc("dropped")
            logger.warning("kb_lessons: name scrub failed (%s); dropped", type(exc).__name__)
            return
        if not name:
            self.counters.inc("dropped")
            logger.warning("kb_lessons: name failed sanitization; dropped")
            return
        proposal["name"] = name

        # The file path is model-chosen too: scrub it the same way (scrub, cap,
        # safe charset) before it reaches the key, the proposal, or any log.
        file = proposal.get("file")
        if file is not None:
            try:
                proposal["file"] = self._sanitize_name(str(file)) or "SKILL.md"
            except Exception as exc:
                self.counters.inc("dropped")
                logger.warning("kb_lessons: file scrub failed (%s); dropped", type(exc).__name__)
                return

        content = proposal.get("content")
        if content is not None:
            try:
                # Scrub FIRST (a credential straddling the cap still gets masked),
                # then truncate.
                scrubbed, n = self.scrubber(str(content))
                scrubbed = scrubbed[:MAX_CONTENT_CHARS]
            except Exception as exc:
                self.counters.inc("dropped")
                logger.warning("kb_lessons: scrub failed (%s); dropped", type(exc).__name__)
                return
            proposal["content"] = scrubbed
            if n > 0:
                self.counters.inc("scrubbed")

        key = self._key(proposal)
        with self._lock:
            if key not in self._seen:
                if len(self._seen) >= MAX_SEEN_KEYS:
                    self._seen.pop(next(iter(self._seen)))
                self._seen[key] = None
                self.counters.inc("writes")
            else:
                self.counters.inc("deduped")

        try:
            self.sink.upsert(key, proposal)
        except Exception as exc:
            self.counters.inc("dropped")
            logger.warning(
                "kb_lessons: submit failed for %s (%s)", proposal["name"], type(exc).__name__
            )

    def _sanitize_name(self, name: str) -> str:
        scrubbed, _n = self.scrubber(name)  # type: ignore[misc]
        return _NAME_SAFE.sub("_", scrubbed[:MAX_NAME_CHARS]).strip("_")

    def _key(self, proposal: dict[str, Any]) -> str:
        if proposal["kind"] == "skill":
            return f"skill:{proposal['name']}:{proposal.get('file', 'SKILL.md')}"
        content = proposal.get("content")
        if content is None:
            return f"memory:remove:{proposal['name']}"
        digest = hashlib.sha256(str(content).encode("utf-8", "replace")).hexdigest()[:16]
        return f"memory:{digest}"


def register(ctx: Any, mirror: Mirror | None = None) -> None:
    """Register the hooks, or nothing when the kill switch is off or the redactor
    is unavailable (fail-closed)."""
    config = Config.from_env()
    if not config.enabled:
        return  # byte-identical no-op: no hooks registered
    if mirror is None:
        try:
            from .redact import load_redactor, scrub
            from .sink import Sink
        except ImportError:  # flat (CI) layout, not loaded as a package
            from redact import load_redactor, scrub
            from sink import Sink

        redactor = load_redactor()
        if redactor is None:
            # Fail-closed: without the host egress redactor we cannot certify
            # content is safe to leave the host, so register NOTHING.
            logger.warning(
                "kb_lessons: agent.redact.redact_for_egress unavailable; registering nothing"
            )
            return

        def scrubber(text: str) -> tuple[str, int]:
            return scrub(text, redactor)

        # One shared counter object: the mirror counts extraction/scrub/dedupe,
        # the sink counts real-mode post outcomes (posted/path_exists/…/failed_http*).
        counters = Counters()
        sink = Sink(
            dry_run=config.dry_run,
            out_path=config.out_path,
            endpoint=config.endpoint,
            counters=counters,
        )
        if not config.dry_run:
            # Real mode: start the background POST worker so the hook never blocks
            # a turn on network (the worker drains the bounded queue asynchronously).
            sink.start()
        mirror = Mirror(config, sink=sink, scrubber=scrubber, counters=counters)
    ctx.register_hook("post_tool_call", mirror.on_tool_call)
    ctx.register_hook("on_skill_lifecycle", mirror.on_skill_lifecycle)
