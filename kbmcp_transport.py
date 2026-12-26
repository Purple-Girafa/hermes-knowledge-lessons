"""Vendored kb-mcp Streamable HTTP transport, shared by the Hermes KB plugins.

This is the transport both ``hermes-plugin-kb-lessons`` and
``hermes-plugin-kb-prompt-context`` POST through to the agent's own ``kb-mcp``
server entry: urllib with a no-redirect opener, a credential-digest session
key, and a 1 MiB response cap. The file is byte-identical in both repos; the
plugin-specific bits (client name/version, log prefix, server name, timeouts)
are set on the module-level config below by each plugin at import, before the
first call.

Credential contract (copied from kb-prompt-context v0.3.0):

* the plugin sends the *same* MCP credential Hermes already uses for its own
  ``mcp_servers.<name>`` entry, read from the live config at call time;
* nothing is minted, refreshed, persisted, or added to ``config.yaml``;
* the header value is never logged, counted, or returned, so it can never
  surface in an error string;
* an entry whose value is still an unresolved ``${VAR}`` placeholder, or whose
  auth is not a header ``Authorization``, is treated as *no credential* - the
  POST is refused rather than sending a placeholder.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from pathlib import Path
from typing import Any

# -- plugin-configurable module config ------------------------------------
# Each plugin sets these before the first transport call. The defaults match
# the common case (a plain ``kb-mcp`` entry with a header credential).

SERVER_NAME = "kb-mcp"
CLIENT_NAME = "hermes-kb-mcp"
CLIENT_VERSION = "0.0.0"
LOG_PREFIX = "kb-mcp"
PROTOCOL_VERSION = "2025-06-18"
MAX_RESPONSE_BYTES = 1024 * 1024  # 1 MiB
TIMEOUT_S = 4.0
INIT_TIMEOUT_S = 3.0
SESSION_TTL_S = 300.0
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

_LOG = logging.getLogger(__name__)
_WARNED_UNRESOLVED_ENTRY = False
_WARNED_UNRESOLVED_LOCK = threading.Lock()

# One MCP session per (server URL, credential): the handshake costs a round trip
# and the hook posts on every write/turn. The credential is part of the key (as
# a digest) so a token rotation or a second profile can never reuse a session
# opened under different credentials. Bounded (LRU) so a credential-rotation
# churn can never grow the cache without limit.
_SESSION_LOCK = threading.Lock()
_SESSIONS: OrderedDict[tuple[str, str], tuple[str, float]] = OrderedDict()
_MAX_SESSIONS = 1024


class MissingCredential(RuntimeError):
    """No usable ``mcp_servers.<name>`` credential to send (skip, do not guess)."""


class InsecureURL(RuntimeError):
    """The entry's URL would carry the bearer in clear text (or off-origin)."""


class RedirectRefused(RuntimeError):
    """The transport answered with a redirect; the bearer is never sent onward."""


class MalformedResponse(ValueError):
    """The MCP reply did not carry a usable tool result payload."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: urlopen's default would re-POST to the new origin and
    forward every non-Content header, bearer included."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RedirectRefused(f"redirect refused (HTTP {code})")


_OPENER = urllib.request.build_opener(_NoRedirect)


def _warn_once(message: str) -> None:
    global _WARNED_UNRESOLVED_ENTRY
    with _WARNED_UNRESOLVED_LOCK:
        if _WARNED_UNRESOLVED_ENTRY:
            return
        _WARNED_UNRESOLVED_ENTRY = True
    _LOG.warning(message)


@contextlib.contextmanager
def _resolution_scope():
    """Bind this profile's secret scope when a multiplexed gateway left none.

    The hook fires from inside the policy scope, which binds the terminal
    policy and the profile read but NOT ``agent.secret_scope``. Single-profile
    deployments are fine - an unbound read is ``os.environ``, the same env the
    MCP transport resolves against. Under multiplexing the read must be the
    served profile's own ``.env``/secret sources, never the launch profile's,
    so bind it here.
    """
    try:
        from agent.secret_scope import (
            build_profile_secret_scope,
            current_secret_scope,
            reset_secret_scope,
            serves_routed_profile,
            set_secret_scope,
        )
    except Exception:  # noqa: BLE001 - standalone import (tests, older core): nothing to bind
        yield
        return
    if current_secret_scope() is not None or not serves_routed_profile():
        yield
        return
    try:
        from hermes_constants import get_hermes_home
    except ImportError:  # pragma: no cover - defensive for standalone imports

        def get_hermes_home() -> Path:  # type: ignore[no-redef]
            return Path.home() / ".hermes"

    home = get_hermes_home()
    token = set_secret_scope(build_profile_secret_scope(home), profile_home=str(home))
    try:
        yield
    finally:
        reset_secret_scope(token)


def _require_secure_url(url: str) -> None:
    """https everywhere; plain http only to a loopback host (a local sidecar)."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == "https":
        return
    if parts.scheme == "http" and (parts.hostname or "").lower() in _LOOPBACK_HOSTS:
        return
    _warn_once(
        f"{LOG_PREFIX}: mcp server '{SERVER_NAME}' is not an https (or loopback) "
        "URL; refusing to send the credential"
    )
    raise InsecureURL(f"insecure url scheme {parts.scheme!r}")


def _server(name: str | None = None) -> tuple[str, dict[str, str]]:
    """``(url, headers)`` of the configured kb-mcp entry, or raise MissingCredential.

    The values come from Hermes' own config load, so ``${VAR}`` / ``${env:VAR}``
    references are resolved against this profile's secret scope - the identical
    credential Hermes' MCP transport sends. A value that is still a literal
    placeholder is never sent (the core transport fails closed the same way).
    """
    server_name = name or SERVER_NAME
    try:
        from hermes_cli.config import load_config

        with _resolution_scope():
            entry = (load_config().get("mcp_servers") or {}).get(server_name) or {}
    except Exception as exc:  # config unreadable is a skip, not a crash
        _LOG.debug("%s: config unavailable: %s", LOG_PREFIX, type(exc).__name__)
        raise MissingCredential("config unavailable") from exc
    if not isinstance(entry, dict):
        raise MissingCredential("server entry is not a mapping")
    url = str(entry.get("url") or "").strip()
    headers = {
        str(hname): str(value)
        for hname, value in (entry.get("headers") or {}).items()
        if isinstance(hname, str) and value is not None
    }
    if not url or "${" in url or any("${" in value for value in headers.values()):
        _warn_once(
            f"{LOG_PREFIX}: mcp server '{server_name}' has an unresolved "
            "credential reference; refusing to send a credential"
        )
        raise MissingCredential("unresolved reference")
    _require_secure_url(url)
    if not any(
        hname.lower() == "authorization" and value.strip()
        for hname, value in headers.items()
    ):
        # ``auth: oauth`` keeps the token in Hermes' MCP token store instead of a
        # header; header-only resolution has no supported read for that shape, so
        # treat it as no credential rather than sending a placeholder.
        raise MissingCredential("no header credential")
    return url, headers


def _post(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    *,
    timeout: float,
    session_id: str = "",
) -> tuple[int, Any, str]:
    """POST one JSON-RPC payload; ``(status, response_headers, body_text)``."""
    request_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        **headers,
    }
    if session_id:
        request_headers["Mcp-Session-Id"] = session_id
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers=request_headers,
        method="POST",
    )
    with _OPENER.open(request, timeout=timeout) as response:
        body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise MalformedResponse("response exceeded the size cap")
        return response.status, response.headers, body.decode("utf-8", "replace")


def _parse_reply(text: str) -> dict[str, Any]:
    """Parse a JSON or SSE MCP reply; return the first frame carrying a ``result``."""
    frames: list[dict[str, Any]] = []
    stripped = text.lstrip()
    if stripped.startswith("{"):
        try:
            frame = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise MalformedResponse("invalid JSON reply") from exc
        if isinstance(frame, dict):
            frames.append(frame)
    else:
        for line in text.splitlines():
            if not line.startswith("data:"):
                continue
            chunk = line[5:].strip()
            if not chunk or chunk == "[DONE]":
                continue
            try:
                frame = json.loads(chunk)
            except json.JSONDecodeError:
                continue
            if isinstance(frame, dict):
                frames.append(frame)
    for frame in frames:
        if isinstance(frame.get("result"), dict):
            return frame
        if isinstance(frame.get("error"), dict):
            raise MalformedResponse("JSON-RPC error reply")
    raise MalformedResponse("no result frame")


def _session_key(url: str, headers: dict[str, str]) -> tuple[str, str]:
    """``(url, digest of the resolved headers)`` - the credential is part of a session's identity."""
    digest = hashlib.sha256(
        json.dumps(sorted(headers.items()), separators=(",", ":")).encode()
    ).hexdigest()
    return (url, digest[:32])


def _session_for(url: str, headers: dict[str, str]) -> str:
    """Cached MCP session id for *(url, credential)*, handshaking when absent or stale."""
    now = time.monotonic()
    key = _session_key(url, headers)
    with _SESSION_LOCK:
        cached = _SESSIONS.get(key)
        if cached is not None:
            _SESSIONS.move_to_end(key)
    if cached is not None and now - cached[1] < SESSION_TTL_S:
        return cached[0]
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION},
        },
    }
    status, response_headers, body = _post(url, headers, payload, timeout=INIT_TIMEOUT_S)
    if status >= 400:
        raise urllib.error.HTTPError(url, status, "initialize failed", None, None)  # type: ignore[arg-type]
    reply = _parse_reply(body)
    # Streamable HTTP carries the session on the response header; some
    # transports echo it in the result instead.
    session_id = str(
        response_headers.get("Mcp-Session-Id")
        or response_headers.get("mcp-session-id")
        or (reply.get("result") or {}).get("sessionId")
        or ""
    )
    try:
        _post(
            url,
            headers,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            timeout=INIT_TIMEOUT_S,
            session_id=session_id,
        )
    except urllib.error.HTTPError:
        pass  # some transports answer the notification with 202/204 and no body
    with _SESSION_LOCK:
        _SESSIONS[key] = (session_id, now)
        _SESSIONS.move_to_end(key)
        while len(_SESSIONS) > _MAX_SESSIONS:
            _SESSIONS.popitem(last=False)
    return session_id


def _drop_session(url: str, headers: dict[str, str]) -> None:
    with _SESSION_LOCK:
        _SESSIONS.pop(_session_key(url, headers), None)


def call_tool(name: str, arguments: dict[str, Any], *, timeout: float) -> dict[str, Any]:
    """One ``tools/call`` over MCP (initialize, notify, call); returns the result dict."""
    url, headers = _server()
    body = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    session_id = _session_for(url, headers)
    status, _, text = _post(url, headers, body, timeout=timeout, session_id=session_id)
    if status >= 400:
        raise urllib.error.HTTPError(url, status, "tools/call failed", None, None)  # type: ignore[arg-type]
    reply = _parse_reply(text)
    return reply.get("result") or {}


def reset_diagnostics() -> None:
    """Reset the cached session map and the one-shot warning, for tests."""
    global _WARNED_UNRESOLVED_ENTRY
    with _SESSION_LOCK:
        _SESSIONS.clear()
    with _WARNED_UNRESOLVED_LOCK:
        _WARNED_UNRESOLVED_ENTRY = False
