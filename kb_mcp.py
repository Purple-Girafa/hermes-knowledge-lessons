"""kb-mcp Streamable HTTP client for the ``kb_ingest_inbox`` tool (real mode only).

This is the transport the non-dry-run sink uses to POST a lesson proposal into
the Knowledge Base as **raw material for human curation** (``_inbox/``). The
transport primitives (urllib no-redirect opener, credential-digest session key,
1 MiB response cap, header-only credential resolution) live in the shared,
vendored :mod:`kbmcp_transport` module, which is byte-identical to the copy in
``kb-prompt-context``. This module keeps only the ``kb_ingest_inbox``-specific
bits: the tool name, the tier-denial mapping, the 400/404 drop-and-retry, and
the :class:`KbMcpClient` wrapper the sink calls.

Credential contract (same as kb-prompt-context v0.3.0):

* the plugin sends the *same* MCP credential Hermes already uses for its own
  ``mcp_servers.kb-mcp`` entry, read from the live config at call time;
* nothing is minted, refreshed, persisted, or added to ``config.yaml``;
* the header value is never logged, counted, or returned - it lives only in the
  request headers, so it can never surface in an error string;
* an entry whose value is still an unresolved ``${VAR}`` placeholder, or whose
  auth is not a header ``Authorization``, is treated as *no credential* - the
  POST is refused rather than sending a placeholder.
"""

from __future__ import annotations

import importlib
import json
import urllib.error
from typing import Any


def _load_transport():
    """Return the shared transport module: package-relative, with a flat fallback."""
    if __package__:  # loaded as a package (kb_lessons.*)
        return importlib.import_module(__package__ + ".kbmcp_transport")
    return importlib.import_module("kbmcp_transport")


_transport = _load_transport()

# The names this module uses and its test seam reads, re-exported from the shared
# transport so the existing ``kb_mcp.<name>`` seam keeps working unchanged.
MAX_RESPONSE_BYTES = _transport.MAX_RESPONSE_BYTES
TIMEOUT_S = _transport.TIMEOUT_S
InsecureURL = _transport.InsecureURL
MalformedResponse = _transport.MalformedResponse
MissingCredential = _transport.MissingCredential
RedirectRefused = _transport.RedirectRefused
_drop_session = _transport._drop_session
_NoRedirect = _transport._NoRedirect
_parse_reply = _transport._parse_reply
_post = _transport._post
_require_secure_url = _transport._require_secure_url
_session_for = _transport._session_for
_session_key = _transport._session_key
_kb_server = _transport._server
reset_diagnostics = _transport.reset_diagnostics

# Pin this plugin's identity and framing on the shared transport. The shared
# module is byte-identical across both plugins; only these config values differ.
_transport.SERVER_NAME = "kb-mcp"
_transport.CLIENT_NAME = "hermes-kb-lessons"
_transport.CLIENT_VERSION = "0.2.9"
_transport.LOG_PREFIX = "kb lessons"
_transport.TIMEOUT_S = 4.0
_transport.INIT_TIMEOUT_S = 3.0
_transport.SESSION_TTL_S = 300.0

_INGEST_TOOL = "kb_ingest_inbox"

#: The registry's ToolDenied denial phrase - ``may not call {name!r} (requires {tier!r})``
#: (mcp_core/acl.py) - surfaced by mcp_core/server.py ``call_tool`` as a plain
#: ``{"status": "error", "detail": <phrase>}`` result when the caller is below the
#: tool's ``min_tier`` (kb_ingest_inbox floors at ``trusted``). We match this SPECIFIC
#: marker, not a bare "tier" substring: an unrelated ``unknown min_tier`` / ``min_tier
#: exceeds your tier`` validation error also contains "tier" but is not a tier refusal.
_TIER_DENIAL_MARKER = "may not call"


def _content_text(result: dict[str, Any]) -> str:
    """The joined ``text`` content of a CallToolResult (for tier-refusal detection)."""
    return "\n".join(
        str(block.get("text") or "")
        for block in result.get("content") or []
        if isinstance(block, dict) and block.get("type") == "text"
    )


def _ingest(url: str, headers: dict[str, str], arguments: dict[str, Any]) -> dict[str, Any]:
    """One ``kb_ingest_inbox`` tools/call over MCP; returns the tool result dict.

    The tool result carries a ``status`` field (e.g. ``path_exists``,
    ``duplicate_content``, a tier refusal, or ``error``) - returned verbatim so the
    caller can count truthfully. A caller below the tool's ``trusted`` floor gets a
    registry ``ToolDenied`` (a plain ``{"status": "error", "detail": "... may not
    call ..."}`` result, NOT an MCP ``isError``) which is mapped to
    ``{"status": "tier_refused"}`` here. A stale-session retry (400/404) lives in
    :meth:`KbMcpClient.ingest_inbox`, not here.
    """
    body = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": _INGEST_TOOL, "arguments": arguments},
    }
    session_id = _session_for(url, headers)
    status, _, text = _post(url, headers, body, timeout=TIMEOUT_S, session_id=session_id)
    if status >= 400:
        raise urllib.error.HTTPError(url, status, "tools/call failed", None, None)  # type: ignore[arg-type]
    reply = _parse_reply(text)
    result = reply.get("result") or {}
    if result.get("isError"):
        # A schema/validation failure surfaced as an MCP isError. A genuine tier
        # refusal is normally NOT here (ToolDenied is a plain result - see the
        # docstring), but match the specific denial marker defensively.
        if _TIER_DENIAL_MARKER in _content_text(result).lower():
            return {"status": "tier_refused"}
        raise MalformedResponse("tool reported an error")
    inner: dict[str, Any] | None = None
    for block in result.get("content") or []:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        try:
            parsed = json.loads(block.get("text") or "")
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            inner = parsed
            break
    if inner is None:
        raise MalformedResponse("kb_ingest_inbox payload missing")
    tool_status = inner.get("status")
    if tool_status == "tier_floor_above_caller" or (
        tool_status == "error"
        and _TIER_DENIAL_MARKER in str(inner.get("detail") or "").lower()
    ):
        # Registry ToolDenied (caller below the tool floor) or the authoring
        # service's tier-floor refusal -> tier_refused. A bare "tier" is NOT used:
        # "unknown min_tier"/"min_tier exceeds your tier" are validation errors.
        return {"status": "tier_refused"}
    return inner


class KbMcpClient:
    """Thin wrapper over the shared transport for the sink.

    Resolve the credential once via :meth:`from_hermes_config` (which reads the
    live Hermes config and enforces https + the header-credential contract), then
    call :meth:`ingest_inbox` per proposal. The bearer never leaves this module
    except as a request header, so it can never appear in a log or error string.
    """

    def __init__(self, url: str, headers: dict[str, str]) -> None:
        self._url = url
        self._headers = headers

    def ingest_inbox(
        self, content: str, *, title: str | None = None, min_tier: str = "public"
    ) -> dict[str, Any]:
        """One ``tools/call kb_ingest_inbox`` -> the tool result dict (incl. ``status``).

        ``title`` is the file-name slug. On a tools/call HTTP 400/404 (a stale
        session after a kb-mcp restart), the cached session is dropped and the call
        retried once with a fresh handshake - matching kb-prompt-context's
        ``_search`` recovery. A non-400/404 failure is re-raised.
        """
        arguments: dict[str, Any] = {"content": content, "min_tier": min_tier}
        if title is not None:
            arguments["title"] = title
        try:
            return _ingest(self._url, self._headers, arguments)
        except urllib.error.HTTPError as exc:
            if exc.code not in (400, 404):
                raise
            _drop_session(self._url, self._headers)  # expired session: one clean retry
            return _ingest(self._url, self._headers, arguments)

    @classmethod
    def from_hermes_config(cls) -> KbMcpClient:
        url, headers = _kb_server()
        return cls(url, headers)
