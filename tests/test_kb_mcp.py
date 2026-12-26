"""Tests for the kb-mcp client: handshake, https/redirect/cap, token hygiene.

No Hermes and no network: the transport seam is the module-level ``_OPENER``
(monkeypatched with a scripted fake), and the Hermes config read is faked by
injecting ``sys.modules`` stubs for ``hermes_cli.config``.
"""

from __future__ import annotations

import json
import secrets
import sys
import types
import urllib.error

import pytest

import kb_mcp
from kb_mcp import (
    MAX_RESPONSE_BYTES,
    InsecureURL,
    KbMcpClient,
    MalformedResponse,
    MissingCredential,
    RedirectRefused,
)


def _make_token() -> str:
    return secrets.token_hex(24)


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    kb_mcp.reset_diagnostics()
    yield
    kb_mcp.reset_diagnostics()


# -- fakes ---------------------------------------------------------------


class FakeResponse:
    def __init__(self, status=200, headers=None, body=b""):
        self.status = status
        self.headers = headers or {}
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, n=-1):
        return self._body if n < 0 else self._body[:n]


class FakeOpener:
    """Scripted ``_OPENER``: each ``open`` consumes the next response (a FakeResponse,
    an Exception to raise, or a zero-arg callable)."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        r = self.responses.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r() if callable(r) else r


def _install_fake_config(monkeypatch, servers):
    config_mod = types.ModuleType("hermes_cli.config")
    config_mod.load_config = lambda: {"mcp_servers": servers}
    hermes_cli = types.ModuleType("hermes_cli")
    hermes_cli.config = config_mod
    monkeypatch.setitem(sys.modules, "hermes_cli", hermes_cli)
    monkeypatch.setitem(sys.modules, "hermes_cli.config", config_mod)


def _auth(token=None):
    return {"Authorization": f"Bearer {token or _make_token()}"}


def _result_frame(payload):
    return json.dumps(
        {"jsonrpc": "2.0", "id": 2, "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}}
    )


def _handshake_responses(tool_payload):
    """initialize -> notifications/initialized -> tools/call (3 _post calls)."""
    return [
        FakeResponse(
            200,
            {"Mcp-Session-Id": "sid-1"},
            body=json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}}).encode(),
        ),
        FakeResponse(202),  # notifications/initialized (no body)
        FakeResponse(200, {"content-type": "application/json"}, body=_result_frame(tool_payload).encode()),
    ]


def _ingest_client(opener):
    return KbMcpClient("https://kb-mcp.example/mcp", _auth())


# -- secure URL ----------------------------------------------------------


def test_require_secure_url_refuses_plain_http() -> None:
    with pytest.raises(InsecureURL):
        kb_mcp._require_secure_url("http://kb-mcp.example/mcp")


def test_require_secure_url_allows_https_and_loopback_http() -> None:
    kb_mcp._require_secure_url("https://kb-mcp.example/mcp")
    kb_mcp._require_secure_url("http://localhost:9000/mcp")
    kb_mcp._require_secure_url("http://127.0.0.1:9000/mcp")


def test_reset_diagnostics_clears_warn_once_flag() -> None:
    """reset_diagnostics clears the transport's once-only warning flag, so the
    insecure-URL warning can fire again after a reset."""
    transport = kb_mcp._transport
    with pytest.raises(InsecureURL):
        kb_mcp._require_secure_url("http://insecure.example/mcp")
    assert transport._WARNED_UNRESOLVED_ENTRY is True
    kb_mcp.reset_diagnostics()
    assert transport._WARNED_UNRESOLVED_ENTRY is False


# -- redirects refused ---------------------------------------------------


def test_redirect_handler_refuses() -> None:
    handler = kb_mcp._NoRedirect()
    with pytest.raises(RedirectRefused):
        handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example")


# -- kb_server credential contract ---------------------------------------


def test_kb_server_reads_mcp_servers(monkeypatch) -> None:
    _install_fake_config(
        monkeypatch,
        {"kb-mcp": {"url": "https://kb.example/mcp", "headers": _auth("abc")}},
    )
    url, headers = kb_mcp._kb_server()
    assert url == "https://kb.example/mcp"
    assert headers == {"Authorization": "Bearer abc"}


def test_kb_server_refuses_when_absent(monkeypatch) -> None:
    _install_fake_config(monkeypatch, {})
    with pytest.raises(MissingCredential):
        kb_mcp._kb_server()


def test_kb_server_refuses_unresolved_placeholder(monkeypatch) -> None:
    _install_fake_config(
        monkeypatch,
        {"kb-mcp": {"url": "https://kb.example/mcp", "headers": {"Authorization": "Bearer ${TOKEN}"}}},
    )
    with pytest.raises(MissingCredential):
        kb_mcp._kb_server()


def test_kb_server_refuses_non_https(monkeypatch) -> None:
    _install_fake_config(
        monkeypatch,
        {"kb-mcp": {"url": "http://kb.example/mcp", "headers": _auth("abc")}},
    )
    with pytest.raises(InsecureURL):
        kb_mcp._kb_server()


def test_kb_server_refuses_no_auth_header(monkeypatch) -> None:
    _install_fake_config(
        monkeypatch,
        {"kb-mcp": {"url": "https://kb.example/mcp", "headers": {"X-Custom": "x"}}},
    )
    with pytest.raises(MissingCredential):
        kb_mcp._kb_server()


# -- 1 MiB response cap ---------------------------------------------------


def test_post_rejects_oversized_body(monkeypatch) -> None:
    opener = FakeOpener([FakeResponse(200, body=b"x" * (MAX_RESPONSE_BYTES + 1))])
    monkeypatch.setattr(kb_mcp._transport, "_OPENER", opener)
    with pytest.raises(MalformedResponse) as exc:
        kb_mcp._post("https://kb", _auth(), {"jsonrpc": "2.0", "method": "initialize"}, timeout=1.0)
    assert "cap" in str(exc.value)


# -- token hygiene --------------------------------------------------------


def test_token_never_appears_in_error(monkeypatch) -> None:
    token = _make_token()
    opener = FakeOpener(
        [
            FakeResponse(
                200,
                {"Mcp-Session-Id": "s"},
                body=json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode(),
            ),
            FakeResponse(202),
            # The server echoes the token back in a JSON-RPC error reply.
            FakeResponse(
                200,
                {"content-type": "application/json"},
                body=json.dumps(
                    {"jsonrpc": "2.0", "id": 2, "error": {"code": -1, "message": f"bad {token}"}}
                ).encode(),
            ),
        ]
    )
    monkeypatch.setattr(kb_mcp._transport, "_OPENER", opener)
    client = KbMcpClient("https://kb-mcp.example/mcp", {"Authorization": f"Bearer {token}"})
    with pytest.raises(Exception) as exc:
        client.ingest_inbox("lesson")
    assert token not in str(exc.value)


# -- session identity ------------------------------------------------------


def test_session_key_is_credential_digest() -> None:
    a = kb_mcp._session_key("https://kb", {"Authorization": "Bearer a", "Content-Type": "x"})
    b = kb_mcp._session_key("https://kb", {"Authorization": "Bearer b", "Content-Type": "x"})
    a_reordered = kb_mcp._session_key("https://kb", {"Content-Type": "x", "Authorization": "Bearer a"})
    assert a[0] == b[0] == "https://kb"
    assert a[1] != b[1]  # different credential -> different session identity
    assert a == a_reordered  # sorted headers -> order-independent digest


def test_session_cache_is_bounded_oldest_first(monkeypatch) -> None:
    """_SESSIONS is bounded (LRU): the oldest credential's session is evicted."""
    transport = kb_mcp._transport
    monkeypatch.setattr(transport, "_MAX_SESSIONS", 2)
    url = "https://kb-mcp.example/mcp"
    headers = [
        {"Authorization": "Bearer cache-one"},
        {"Authorization": "Bearer cache-two"},
        {"Authorization": "Bearer cache-three"},
    ]
    # Each _session_for handshake = initialize + notifications/initialized (2 posts).
    responses = []
    for i in range(len(headers)):
        responses.append(
            FakeResponse(
                200,
                {"Mcp-Session-Id": f"sid-{i}"},
                body=json.dumps(
                    {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}}
                ).encode(),
            )
        )
        responses.append(FakeResponse(202))  # notifications/initialized
    monkeypatch.setattr(transport, "_OPENER", FakeOpener(responses))

    for entry in headers:
        transport._session_for(url, entry)

    assert len(transport._SESSIONS) == 2
    assert transport._session_key(url, headers[0]) not in transport._SESSIONS
    assert transport._session_key(url, headers[1]) in transport._SESSIONS
    assert transport._session_key(url, headers[2]) in transport._SESSIONS


# -- ingest happy path ------------------------------------------------------


def test_ingest_happy_path_and_arguments(monkeypatch) -> None:
    opener = FakeOpener(_handshake_responses({"status": "ok", "file": "_inbox/foo-md"}))
    monkeypatch.setattr(kb_mcp._transport, "_OPENER", opener)
    client = KbMcpClient("https://kb-mcp.example/mcp", _auth())
    result = client.ingest_inbox('{"kind": "skill"}', title="foo-md", min_tier="trusted")
    assert result == {"status": "ok", "file": "_inbox/foo-md"}

    # initialize (no session header yet)
    init = opener.requests[0]
    assert init.data is not None
    assert json.loads(init.data)["method"] == "initialize"
    assert init.headers.get("Mcp-session-id") is None

    # notifications/initialized carries the session id
    notif = opener.requests[1]
    assert json.loads(notif.data)["method"] == "notifications/initialized"
    assert notif.headers.get("Mcp-session-id") == "sid-1"

    # tools/call carries the session id and the exact arguments
    call = opener.requests[2]
    body = json.loads(call.data)
    assert body["method"] == "tools/call"
    assert call.headers.get("Mcp-session-id") == "sid-1"
    assert body["params"]["name"] == "kb_ingest_inbox"
    assert body["params"]["arguments"] == {
        "content": '{"kind": "skill"}',
        "title": "foo-md",
        "min_tier": "trusted",
    }


def test_ingest_defaults_min_tier_public_and_omits_title(monkeypatch) -> None:
    opener = FakeOpener(_handshake_responses({"status": "ok"}))
    monkeypatch.setattr(kb_mcp._transport, "_OPENER", opener)
    KbMcpClient("https://kb-mcp.example/mcp", _auth()).ingest_inbox("content")
    args = json.loads(opener.requests[2].data)["params"]["arguments"]
    assert args["min_tier"] == "public"
    assert "title" not in args


def test_ingest_raises_http_error_with_code(monkeypatch) -> None:
    opener = FakeOpener(
        [
            FakeResponse(
                200,
                {"Mcp-Session-Id": "s"},
                body=json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode(),
            ),
            FakeResponse(202),
            urllib.error.HTTPError("https://kb", 403, "forbidden", {}, None),
        ]
    )
    monkeypatch.setattr(kb_mcp._transport, "_OPENER", opener)
    client = KbMcpClient("https://kb-mcp.example/mcp", _auth())
    with pytest.raises(urllib.error.HTTPError) as exc:
        client.ingest_inbox("lesson")
    assert exc.value.code == 403


def test_ingest_retries_once_on_404_stale_session(monkeypatch) -> None:
    """MED 4: a 404 tools/call drops the stale session and retries once with a fresh handshake."""
    opener = FakeOpener(
        [
            FakeResponse(
                200,
                {"Mcp-Session-Id": "sid-1"},
                body=json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode(),
            ),
            FakeResponse(202),  # first notification
            FakeResponse(404),  # tools/call -> stale session
            FakeResponse(
                200,
                {"Mcp-Session-Id": "sid-2"},
                body=json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode(),
            ),
            FakeResponse(202),  # second notification
            FakeResponse(200, {"content-type": "application/json"}, body=_result_frame({"status": "ok"}).encode()),
        ]
    )
    monkeypatch.setattr(kb_mcp._transport, "_OPENER", opener)
    client = KbMcpClient("https://kb-mcp.example/mcp", _auth())
    result = client.ingest_inbox("lesson")
    assert result == {"status": "ok"}
    # Two full handshakes (initialize+notify) plus two tools/call posts.
    assert len(opener.requests) == 6
    # The retry used a FRESH session id.
    assert opener.requests[3].headers.get("Mcp-session-id") is None  # second initialize has no session yet
    assert opener.requests[5].headers.get("Mcp-session-id") == "sid-2"  # second tools/call uses sid-2


def _iserror_responses(text):
    """initialize -> notifications/initialized -> tools/call returning an isError reply."""
    return [
        FakeResponse(
            200,
            {"Mcp-Session-Id": "s"},
            body=json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode(),
        ),
        FakeResponse(202),
        FakeResponse(
            200,
            {"content-type": "application/json"},
            body=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {"isError": True, "content": [{"type": "text", "text": text}]},
                }
            ).encode(),
        ),
    ]


def test_ingest_iserror_tier_denial_maps_to_tier_refused(monkeypatch) -> None:
    """Defensive isError path: the specific "may not call" denial marker maps to tier_refused."""
    opener = FakeOpener(_iserror_responses("may not call 'kb_ingest_inbox' (requires 'trusted')"))
    monkeypatch.setattr(kb_mcp._transport, "_OPENER", opener)
    client = KbMcpClient("https://kb-mcp.example/mcp", _auth())
    result = client.ingest_inbox("lesson")
    assert result == {"status": "tier_refused"}


def test_ingest_iserror_min_tier_validation_still_raises(monkeypatch) -> None:
    """A min_tier VALIDATION error (contains "tier") is NOT a tier refusal."""
    opener = FakeOpener(_iserror_responses("invalid min_tier value 'banana'"))
    monkeypatch.setattr(kb_mcp._transport, "_OPENER", opener)
    client = KbMcpClient("https://kb-mcp.example/mcp", _auth())
    with pytest.raises(MalformedResponse):
        client.ingest_inbox("lesson")


def test_ingest_tier_denial_result_maps_to_tier_refused(monkeypatch) -> None:
    """A registry ToolDenied (caller below the trusted floor) is a plain RESULT
    {"status": "error", "detail": "... may not call ..."} — not an isError."""
    detail = "identity 'x' (tier 'public') may not call 'kb_ingest_inbox' (requires 'trusted')"
    opener = FakeOpener(_handshake_responses({"status": "error", "detail": detail}))
    monkeypatch.setattr(kb_mcp._transport, "_OPENER", opener)
    client = KbMcpClient("https://kb-mcp.example/mcp", _auth())
    result = client.ingest_inbox("lesson")
    assert result == {"status": "tier_refused"}


def test_ingest_min_tier_validation_result_not_tier_refused(monkeypatch) -> None:
    """An "unknown min_tier" validation error (contains "tier") passes through, NOT mapped."""
    detail = "unknown min_tier 'banana'; valid: ['public', 'trusted', 'maintainer', 'owner']"
    opener = FakeOpener(_handshake_responses({"status": "error", "detail": detail}))
    monkeypatch.setattr(kb_mcp._transport, "_OPENER", opener)
    client = KbMcpClient("https://kb-mcp.example/mcp", _auth())
    result = client.ingest_inbox("lesson")
    assert result == {"status": "error", "detail": detail}  # NOT {"status": "tier_refused"}


def test_ingest_tier_floor_above_caller_status_maps_to_tier_refused(monkeypatch) -> None:
    """The authoring service's tier_floor_above_caller status maps to tier_refused."""
    opener = FakeOpener(
        _handshake_responses({"status": "tier_floor_above_caller", "detail": "floor is above you"})
    )
    monkeypatch.setattr(kb_mcp._transport, "_OPENER", opener)
    client = KbMcpClient("https://kb-mcp.example/mcp", _auth())
    result = client.ingest_inbox("lesson")
    assert result == {"status": "tier_refused"}
