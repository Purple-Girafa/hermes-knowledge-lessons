"""Property-based tests for the logic that must hold for every input.

Credential-shaped strings are assembled at runtime (the convention set by
test_redact.py) so static secret scanners never see a literal fixture.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import string

import hypothesis.strategies as st
import pytest
from hypothesis import given

import kbmcp_transport as transport
import mirror
import redact
import sink

# -- redaction -----------------------------------------------------------------

_LABEL_WORDS = st.sampled_from(
    ["password", "passwd", "token", "secret", "api_key", "access_token", "refresh_token"]
)
_PEM_KINDS = st.sampled_from(["", "RSA ", "EC ", "OPENSSH "])


@given(
    kind=_PEM_KINDS,
    label=_LABEL_WORDS,
    value=st.text(alphabet=string.ascii_letters + string.digits, min_size=1, max_size=16),
    body=st.binary(min_size=8, max_size=96),
)
def test_pem_block_never_survives_scrub(kind: str, label: str, value: str, body: bytes) -> None:
    """A complete PEM block is always scrubbed, even when another pattern
    matches inside it.

    Regression: the label-assignment pattern used to run before the PEM
    pattern; its ``[REDACTED]`` mask contains characters outside the PEM body
    charset, which split the block so the key material survived unscrubbed.
    """
    body_b64 = base64.b64encode(body).decode("ascii")
    begin = f"-----{'BEGIN'} {kind}PRIVATE {'KEY'}-----"
    end = f"-----{'END'} {kind}PRIVATE {'KEY'}-----"
    text = f"{begin}\n{label}={value}\n{body_b64}\n{end}"
    scrubbed, _count = redact.scrub(text, None)
    assert "KEY-----" not in scrubbed, "a PEM header survived scrubbing"
    assert body_b64 not in scrubbed, "PEM key material survived scrubbing"


# -- redaction: stability and residue ------------------------------------------


def _frag_gitlab() -> str:
    return "-".join(("glpat", "AbCdEf" + "GhIjKlMnOpQrStUvWx"))


def _frag_github() -> str:
    return "_".join(("ghp", "0123456789" + "abcdefghijklmnopqrstuvwxyzABCD"))


def _frag_slack() -> str:
    return "xoxb" + "-123456789012-" + "abcdefghij"


def _frag_openai() -> str:
    return "-".join(("sk", "AbCdEf" + "GhIjKlMnOpQrStUvWx"))


def _frag_aws_access() -> str:
    return "AKIA" + "IOSFODNN7EXAMPLE"


def _frag_aws_secret() -> str:
    label = "aws" + "_secret" + "_access" + "_key"
    return label + "=" + "wJalrXUtnFEMI" + "/K7MDENG/bPxRfiCYEXAMPLEKEY"


def _frag_jwt() -> str:
    return "eyJ" + "abcDEF" + "." + "ghiJKL" + "." + "mnoPQR"


def _frag_bearer() -> str:
    return "Authorization" + ": Bearer " + "abcDEF.ghiJKL_mnoPQRstu"


def _frag_dsn() -> str:
    userinfo = "usr" + ":" + "pw" + "d" + "@"
    return "postgres" + "://" + userinfo + "localhost"


def _frag_label() -> str:
    word = "password"
    return word + "=" + "hunter2hunter2"


def _frag_pem_with_label() -> str:
    body = base64.b64encode(bytes(range(16))).decode("ascii")
    label = "api" + "_key" + "=" + "hunter2"
    begin = f"-----{'BEGIN'} RSA PRIVATE {'KEY'}-----"
    end = f"-----{'END'} RSA PRIVATE {'KEY'}-----"
    return begin + "\n" + label + "\n" + body + "\n" + end


_FRAGMENT_BUILDERS = (
    _frag_gitlab,
    _frag_github,
    _frag_slack,
    _frag_openai,
    _frag_aws_access,
    _frag_aws_secret,
    _frag_jwt,
    _frag_bearer,
    _frag_dsn,
    _frag_label,
    _frag_pem_with_label,
)


@given(builders=st.lists(st.sampled_from(_FRAGMENT_BUILDERS), max_size=5))
def test_scrub_is_stable_and_residue_free(builders: list) -> None:
    """Scrubbing a pile of credential-shaped fragments leaves no pattern match
    behind, and a second scrub changes nothing (a fixed point)."""
    text = " ".join(build() for build in builders)
    scrubbed, _count = redact.scrub(text, None)
    for _name, pat in redact._PATTERNS:
        assert pat.search(scrubbed) is None, f"residue for {_name}: {scrubbed!r}"
    scrubbed2, count2 = redact.scrub(scrubbed, None)
    assert scrubbed2 == scrubbed
    assert count2 == 0


# -- mirror / sink key consistency ----------------------------------------------


class _RecordingSink:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def upsert(self, key: str, proposal: dict) -> None:
        self.calls.append((key, proposal))


def _recording_mirror() -> tuple[mirror.Mirror, _RecordingSink]:
    config = mirror.Config(
        enabled=True, dry_run=True, agent="prop-test", out_path="", endpoint=""
    )
    rec = _RecordingSink()
    m = mirror.Mirror(
        config,
        sink=rec,
        scrubber=lambda text: (text, 0),
        now=lambda: "2026-01-01T00:00:00+00:00",
    )
    return m, rec


_SKILL_ACTIONS = st.sampled_from(sorted(mirror._SKILL_CONTENT_ACTIONS))
_CONTENT_KEYS = st.sampled_from(["content", "new_string", "file_content"])
_SAFE_NAME_CHARS = string.ascii_letters + string.digits


@st.composite
def _skill_args(draw: st.DrawFn) -> dict:
    action = draw(_SKILL_ACTIONS)
    name = draw(st.text(alphabet=_SAFE_NAME_CHARS, min_size=1, max_size=20))
    content = draw(st.text(min_size=1, max_size=40))
    content_key = draw(_CONTENT_KEYS)
    file_path = draw(st.sampled_from([None, "", "   ", "refs/a.md", " refs/b.md "]))
    args: dict = {}
    if draw(st.booleans()):
        op: dict = {"action": action, "name": name, content_key: content}
        if file_path is not None:
            op["file_path"] = file_path
        args = {"operations": [op], "name": name}
    else:
        args = {"action": action, "name": name, content_key: content}
        if file_path is not None:
            args["file_path"] = file_path
    return args


@st.composite
def _memory_args(draw: st.DrawFn) -> dict:
    target = draw(st.sampled_from(["memory", "user"]))
    if draw(st.booleans()):
        ops: list[dict] = []
        for _ in range(draw(st.integers(min_value=1, max_value=3))):
            action = draw(st.sampled_from(["add", "patch", "remove"]))
            if action == "remove":
                ops.append({"action": "remove"})
            else:
                content_key = draw(st.sampled_from(["content", "new_text"]))
                content = draw(st.text(min_size=1, max_size=40))
                ops.append({"action": action, content_key: content})
        return {"operations": ops, "target": target}
    action = draw(st.sampled_from(["add", "patch", "remove"]))
    if action == "remove":
        return {"action": "remove", "target": target}
    content_key = draw(st.sampled_from(["content", "new_text"]))
    content = draw(st.text(min_size=1, max_size=40))
    return {"action": action, "target": target, content_key: content}


@given(args=_skill_args())
def test_skill_keys_agree_between_mirror_and_sink(args: dict) -> None:
    m, rec = _recording_mirror()
    m.on_tool_call(tool_name="skill_manage", status="ok", args=args)
    assert rec.calls, "a well-formed skill write must produce a proposal"
    for key, proposal in rec.calls:
        assert key == m._key(proposal)
        assert key == sink._proposal_key(proposal)
        assert key.startswith("skill:")
        # The dry-run store persists JSON; the reloaded line must re-key the same.
        assert sink._proposal_key(json.loads(json.dumps(proposal))) == key


@given(args=_memory_args())
def test_memory_keys_agree_between_mirror_and_sink(args: dict) -> None:
    m, rec = _recording_mirror()
    m.on_tool_call(tool_name="memory", status="ok", args=args)
    for key, proposal in rec.calls:
        assert key == m._key(proposal)
        assert key == sink._proposal_key(proposal)
        if proposal.get("content") is None:
            assert key == f"memory:remove:{proposal['name']}"
        else:
            assert key.startswith("memory:")
        assert sink._proposal_key(json.loads(json.dumps(proposal))) == key


def test_staged_and_non_ok_results_are_not_mirrored() -> None:
    m, rec = _recording_mirror()
    args = {"action": "add", "content": "a lesson"}
    m.on_tool_call(
        tool_name="memory", status="ok", result=json.dumps({"staged": True}), args=args
    )
    m.on_tool_call(tool_name="memory", status="error", args=args)
    m.on_tool_call(tool_name="skill_manage", status="ok", args={"nonsense": 1})
    assert rec.calls == []
    assert m.counters.staged_skipped == 1


# -- title_for_key ---------------------------------------------------------------


@given(key=st.text(max_size=200))
def test_title_for_key_contract(key: str) -> None:
    title = sink.title_for_key(key)
    assert re.fullmatch(r"[A-Za-z0-9._-]+-[0-9a-f]{12}", title)
    assert len(title) <= 77
    assert sink.title_for_key(key) == title  # deterministic per key
    digest = hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:12]
    assert title.endswith("-" + digest)


def test_title_for_key_separates_keys() -> None:
    keys = ["a", "b", "skill:x:SKILL.md", "memory:remove:y", ""]
    titles = {sink.title_for_key(k) for k in keys}
    assert len(titles) == len(keys)


# -- env flag parsing --------------------------------------------------------------

_FLAG = "KB_LESSONS_PROPERTIES_FLAG"


@given(s=st.text(alphabet=string.printable, max_size=6))
def test_env_flag_and_dry_run_flag_parsing(s: str) -> None:
    os.environ[_FLAG] = s
    try:
        raw = s.strip().lower()
        if raw == "":
            assert mirror._env_flag(_FLAG) is False
            assert mirror._env_flag(_FLAG, default=True) is True
            assert mirror._dry_run_flag(_FLAG) is True
            assert mirror._dry_run_flag(_FLAG, default=False) is False
        else:
            truthy = raw in ("1", "true", "yes", "on")
            assert mirror._env_flag(_FLAG, default=False) is truthy
            assert mirror._env_flag(_FLAG, default=True) is truthy
            falsy = raw not in ("0", "false", "no", "off")
            assert mirror._dry_run_flag(_FLAG, default=True) is falsy
            assert mirror._dry_run_flag(_FLAG, default=False) is falsy
    finally:
        os.environ.pop(_FLAG, None)


# -- name sanitization ---------------------------------------------------------------


@given(name=st.text(max_size=250))
def test_sanitize_name_charset_and_cap(name: str) -> None:
    m, _rec = _recording_mirror()
    out = m._sanitize_name(name)
    assert len(out) <= mirror.MAX_NAME_CHARS
    allowed = set(string.ascii_letters + string.digits + "._/-")
    assert set(out) <= allowed
    assert out == out.strip("_")
    assert m._sanitize_name(out) == out  # idempotent


@given(name=st.text(alphabet=string.ascii_letters + string.digits + "._/-", min_size=1, max_size=100))
def test_sanitize_name_preserves_safe_names(name: str) -> None:
    if not name or name.startswith("_") or name.endswith("_"):
        return
    m, _rec = _recording_mirror()
    assert m._sanitize_name(name) == name


# -- transport URL contract (pinned module, behaviour only) --------------------------

_LOOPBACK_HOSTS = ["localhost", "127.0.0.1", "[::1]"]
_PUBLIC_HOSTS = ["example.com", "192.0.2.7", "db.example.org", "172.32.0.1"]


@given(host=st.sampled_from(_PUBLIC_HOSTS), port=st.sampled_from(["", ":8443"]))
def test_secure_url_refuses_public_http(host: str, port: str) -> None:
    with pytest.raises(transport.InsecureURL):
        transport._require_secure_url(f"http://{host}{port}/mcp")


@given(scheme=st.sampled_from(["ftp", "file", "ws", "gopher"]))
def test_secure_url_refuses_other_schemes(scheme: str) -> None:
    with pytest.raises(transport.InsecureURL):
        transport._require_secure_url(f"{scheme}://example.com/mcp")


@given(host=st.sampled_from(_LOOPBACK_HOSTS))
def test_secure_url_allows_loopback_http_and_https(host: str) -> None:
    assert transport._require_secure_url(f"http://{host}/mcp") is None
    assert transport._require_secure_url(f"https://{host}/mcp") is None
    assert transport._require_secure_url("https://example.com/mcp") is None


# -- transport session key -------------------------------------------------------------

_VALUE_ALPHABET = string.ascii_uppercase  # disjoint from lowercase hex digests


@given(
    headers=st.dictionaries(
        st.text(alphabet=string.ascii_lowercase, min_size=1, max_size=12),
        st.text(alphabet=_VALUE_ALPHABET, min_size=1, max_size=24),
        max_size=5,
    )
)
def test_session_key_shape_order_and_secrecy(headers: dict) -> None:
    url = "https://example.com/mcp"
    key = transport._session_key(url, headers)
    assert key[0] == url
    assert re.fullmatch(r"[0-9a-f]{32}", key[1])
    reversed_key = transport._session_key(url, dict(reversed(list(headers.items()))))
    assert key == reversed_key  # order-insensitive
    joined = key[0] + key[1]
    for value in headers.values():
        assert value not in joined  # the credential never appears in the key


# -- dry-run sink round trip (deterministic) ------------------------------------------


def test_dry_run_sink_round_trip_and_merge(tmp_path) -> None:
    out = str(tmp_path / "nested" / "proposals.jsonl")
    s1 = sink.Sink(dry_run=True, out_path=out)
    p1 = {
        "kind": "memory",
        "name": "memory",
        "content": "first",
        "timestamp": "2026-01-01T00:00:00+00:00",
    }
    s1.upsert("memory:aaa", p1)
    p2 = dict(p1, content="second", timestamp="2026-01-02T00:00:00+00:00")
    s1.upsert("memory:aaa", p2)
    assert s1._store == {"memory:aaa": p2}
    assert os.stat(out).st_mode & 0o777 == 0o600
    with open(out, encoding="utf-8") as fh:
        lines = [json.loads(line) for line in fh if line.strip()]
    assert len(lines) == 1
    assert lines[0]["_key"] == "memory:aaa"
    assert lines[0]["content"] == "second"

    # A fresh process read-merges instead of truncating.
    s2 = sink.Sink(dry_run=True, out_path=out)
    assert s2._store["memory:aaa"]["content"] == "second"

    # Corrupt and blank lines are skipped; newest-wins per key; a line without
    # _key re-keys via _proposal_key.
    with open(out, "a", encoding="utf-8") as fh:
        fh.write("\nnot-json\n")
        fh.write(
            json.dumps(
                {"_key": "memory:bbb", "content": "old", "timestamp": "2020-01-01T00:00:00+00:00"}
            )
            + "\n"
        )
        fh.write(
            json.dumps(
                {"_key": "memory:bbb", "content": "new", "timestamp": "2021-01-01T00:00:00+00:00"}
            )
            + "\n"
        )
        fh.write(
            json.dumps(
                {
                    "kind": "memory",
                    "name": "memory",
                    "content": "ccc",
                    "timestamp": "2022-01-01T00:00:00+00:00",
                }
            )
            + "\n"
        )
    s3 = sink.Sink(dry_run=True, out_path=out)
    assert s3._store["memory:bbb"]["content"] == "new"
    assert s3._store["memory:aaa"]["content"] == "second"
    ccc_key = "memory:" + hashlib.sha256(b"ccc").hexdigest()[:16]
    assert s3._store[ccc_key]["content"] == "ccc"


def test_dry_run_merge_respects_store_cap(tmp_path) -> None:
    out = str(tmp_path / "proposals.jsonl")
    rows = (
        json.dumps(
            {
                "_key": f"memory:{i:05d}",
                "content": f"c{i}",
                "timestamp": "2026-01-01T00:00:00+00:00",
            }
        )
        + "\n"
        for i in range(sink.MAX_STORE_KEYS + 25)
    )
    with open(out, "w", encoding="utf-8") as fh:
        fh.writelines(rows)
    s = sink.Sink(dry_run=True, out_path=out)
    assert len(s._store) == sink.MAX_STORE_KEYS
