"""Tests for the mirror: filtering, extraction, scrub, dedupe, counters, kill switch."""

from dataclasses import replace

from mirror import Config, Counters, Mirror


def _config(**over) -> Config:
    return replace(Config(True, True, "example-agent", "/tmp/proposals.jsonl", ""), **over)


class _RecordingSink:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def upsert(self, key, proposal):
        self.calls.append((key, proposal))


_IDENTITY_SCRUBBER = lambda text: (text, 0)


def _mirror(sink=None, scrubber=_IDENTITY_SCRUBBER, counters=None, **cfg):
    return Mirror(
        _config(**cfg),
        sink=sink or _RecordingSink(),
        scrubber=scrubber,
        counters=counters or Counters(),
        now=lambda: "2026-01-01T00:00:00+00:00",
    )


def test_non_mirrored_tool_is_zero_overhead_even_with_memory_shaped_args() -> None:
    # Memory-shaped args that WOULD produce a proposal if the tool filter were
    # removed: 'terminal'/'read_file' must still mirror nothing.
    sink = _RecordingSink()
    m = _mirror(sink=sink)
    m.on_tool_call(
        tool_name="terminal",
        args={"target": "memory", "operations": [{"action": "add", "content": "note"}]},
        status="ok",
    )
    m.on_tool_call(
        tool_name="read_file",
        args={"target": "memory", "operations": [{"action": "add", "content": "note"}]},
        status="ok",
    )
    assert sink.calls == []


def test_unhashable_tool_name_does_not_raise() -> None:
    sink = _RecordingSink()
    m = _mirror(sink=sink)
    # A dict/list tool_name would raise TypeError on `in MIRRORED_TOOLS` without
    # the isinstance guard; it must be dropped silently.
    m.on_tool_call(tool_name={"x": 1}, args={}, status="ok")
    m.on_tool_call(tool_name=["skill_manage"], args={}, status="ok")
    assert sink.calls == []


def test_error_status_is_not_mirrored() -> None:
    sink = _RecordingSink()
    _mirror(sink=sink).on_tool_call(
        tool_name="skill_manage",
        args={"action": "create", "name": "x", "content": "c"},
        status="error",
    )
    assert sink.calls == []


def test_skill_create_is_mirrored_with_content() -> None:
    sink = _RecordingSink()
    _mirror(sink=sink).on_tool_call(
        tool_name="skill_manage",
        args={"action": "create", "name": "foo", "content": "lesson"},
        status="ok",
        session_id="s1",
        turn_id="t1",
    )
    assert len(sink.calls) == 1
    key, p = sink.calls[0]
    assert key == "skill:foo:SKILL.md"
    assert p["kind"] == "skill" and p["action"] == "create" and p["content"] == "lesson"
    assert p["session_id"] == "s1" and p["turn_id"] == "t1"
    assert p["agent"] == "example-agent"


def test_skill_patch_uses_new_string() -> None:
    sink = _RecordingSink()
    _mirror(sink=sink).on_tool_call(
        tool_name="skill_manage",
        args={"action": "patch", "name": "foo", "old_string": "a", "new_string": "b"},
        status="ok",
    )
    assert sink.calls[0][1]["content"] == "b"


def test_skill_delete_is_skipped() -> None:
    sink = _RecordingSink()
    _mirror(sink=sink).on_tool_call(
        tool_name="skill_manage", args={"action": "delete", "name": "foo"}, status="ok"
    )
    assert sink.calls == []


def test_skill_batch_operations_mirrored() -> None:
    # Native batch shape (tools/skill_manager_tool.py:880-937): the call is an
    # `operations` array, one op per content-bearing action.
    sink = _RecordingSink()
    counters = Counters()
    _mirror(sink=sink, counters=counters).on_tool_call(
        tool_name="skill_manage",
        args={
            "operations": [
                {"name": "foo", "action": "create", "content": "lesson-a"},
                {"name": "bar", "action": "patch", "old_string": "a", "new_string": "lesson-b"},
                {
                    "name": "baz",
                    "action": "write_file",
                    "file_path": "references/api.md",
                    "file_content": "lesson-c",
                },
            ]
        },
        status="ok",
        session_id="s1",
        turn_id="t1",
    )
    assert len(sink.calls) == 3
    by_name = {p["name"]: (key, p) for key, p in sink.calls}
    assert by_name["foo"][0] == "skill:foo:SKILL.md" and by_name["foo"][1]["content"] == "lesson-a"
    assert by_name["foo"][1]["action"] == "create"
    assert by_name["bar"][1]["content"] == "lesson-b" and by_name["bar"][1]["action"] == "patch"
    assert by_name["baz"][1]["content"] == "lesson-c" and by_name["baz"][1]["action"] == "write_file"
    assert counters.writes == 3


def test_skill_batch_dedupes_per_name() -> None:
    # Two ops on the same skill name collapse to one write (dedupe per kind,name).
    sink = _RecordingSink()
    counters = Counters()
    _mirror(sink=sink, counters=counters).on_tool_call(
        tool_name="skill_manage",
        args={
            "operations": [
                {"name": "foo", "action": "create", "content": "first"},
                {"name": "foo", "action": "patch", "new_string": "second"},
            ]
        },
        status="ok",
    )
    assert counters.writes == 1
    assert counters.deduped == 1


def test_skill_batch_skips_non_content_ops() -> None:
    # delete / remove_file carry no lesson content and must not be mirrored.
    sink = _RecordingSink()
    _mirror(sink=sink).on_tool_call(
        tool_name="skill_manage",
        args={
            "operations": [
                {"name": "foo", "action": "create", "content": "lesson"},
                {"name": "bar", "action": "delete", "absorbed_into": "foo"},
                {"name": "baz", "action": "remove_file", "file_path": "references/old.md"},
            ]
        },
        status="ok",
    )
    assert len(sink.calls) == 1
    assert sink.calls[0][1]["name"] == "foo"


def test_skill_batch_op_omitting_name_uses_top_level_name() -> None:
    # Staged replay passes a top-level name as the default for ops that omit it
    # (the batch handler's default_name).
    sink = _RecordingSink()
    _mirror(sink=sink).on_tool_call(
        tool_name="skill_manage",
        args={"name": "foo", "operations": [{"action": "create", "content": "lesson"}]},
        status="ok",
    )
    assert len(sink.calls) == 1
    assert sink.calls[0][1]["name"] == "foo"
    assert sink.calls[0][1]["content"] == "lesson"


def test_skill_batch_non_dict_op_warns_and_drops(caplog) -> None:
    import logging

    sink = _RecordingSink()
    counters = Counters()
    m = _mirror(sink=sink, counters=counters)
    with caplog.at_level(logging.WARNING):
        m.on_tool_call(
            tool_name="skill_manage", args={"operations": ["not-a-dict"]}, status="ok"
        )
    assert sink.calls == []
    assert counters.dropped == 1
    assert "non-dict operation" in caplog.text


def test_skill_batch_content_in_unrecognized_key_warns_and_drops(caplog) -> None:
    import logging

    sink = _RecordingSink()
    counters = Counters()
    m = _mirror(sink=sink, counters=counters)
    with caplog.at_level(logging.WARNING):
        m.on_tool_call(
            tool_name="skill_manage",
            args={"operations": [{"name": "foo", "action": "create", "skill_content": "lesson"}]},
            status="ok",
        )
    assert sink.calls == []
    assert counters.dropped == 1
    assert "no recognizable content" in caplog.text


def test_skill_batch_create_and_write_file_get_distinct_keys() -> None:
    # create writes SKILL.md, write_file writes a supporting file: two distinct
    # proposals must not overwrite each other in the store.
    sink = _RecordingSink()
    counters = Counters()
    _mirror(sink=sink, counters=counters).on_tool_call(
        tool_name="skill_manage",
        args={
            "operations": [
                {"name": "foo", "action": "create", "content": "SKILL.md body"},
                {
                    "name": "foo",
                    "action": "write_file",
                    "file_path": "references/api.md",
                    "file_content": "api body",
                },
            ]
        },
        status="ok",
    )
    assert len(sink.calls) == 2
    assert {key for key, _ in sink.calls} == {
        "skill:foo:SKILL.md",
        "skill:foo:references/api.md",
    }
    assert counters.writes == 2


def test_skill_flat_write_file_reads_file_content() -> None:
    sink = _RecordingSink()
    _mirror(sink=sink).on_tool_call(
        tool_name="skill_manage",
        args={
            "action": "write_file",
            "name": "foo",
            "file_path": "references/api.md",
            "file_content": "api body",
        },
        status="ok",
    )
    assert len(sink.calls) == 1
    assert sink.calls[0][0] == "skill:foo:references/api.md"
    assert sink.calls[0][1]["content"] == "api body"


def test_skill_file_path_is_scrubbed_before_key_and_proposal() -> None:
    import re

    token = "glpat-" + "x" * 20  # built at runtime, never a literal
    scrubber = lambda text: (
        re.sub(r"glpat-[A-Za-z0-9_-]{20}", "[REDACTED]", text),
        text.count("glpat-"),
    )
    sink = _RecordingSink()
    _mirror(sink=sink, scrubber=scrubber).on_tool_call(
        tool_name="skill_manage",
        args={
            "operations": [
                {
                    "name": "foo",
                    "action": "write_file",
                    "file_path": f"references/{token}.md",
                    "file_content": "api",
                }
            ]
        },
        status="ok",
    )
    assert len(sink.calls) == 1
    key, p = sink.calls[0]
    assert token not in key
    assert token not in p["file"]
    assert p["file"].startswith("references/")


def test_skill_patch_empty_new_string_is_quiet_deletion(caplog) -> None:
    import logging

    sink = _RecordingSink()
    counters = Counters()
    m = _mirror(sink=sink, counters=counters)
    with caplog.at_level(logging.WARNING):
        m.on_tool_call(
            tool_name="skill_manage",
            args={
                "operations": [
                    {"name": "foo", "action": "patch", "old_string": "x", "new_string": ""}
                ]
            },
            status="ok",
        )
    assert sink.calls == []
    assert counters.dropped == 0
    assert "no recognizable content" not in caplog.text


def test_skill_unknown_shape_logs_warning_and_drops(caplog) -> None:
    import logging

    sink = _RecordingSink()
    counters = Counters()
    m = _mirror(sink=sink, counters=counters)
    with caplog.at_level(logging.WARNING):
        m.on_tool_call(
            tool_name="skill_manage",
            # `operations` present but not an array: an unknown/future shape.
            args={"operations": {"action": "create", "name": "foo"}},
            status="ok",
        )
    assert sink.calls == []
    assert counters.dropped == 1
    assert "shape not recognized" in caplog.text


def test_skill_future_shape_without_operations_or_action_warns(caplog) -> None:
    import logging

    sink = _RecordingSink()
    counters = Counters()
    m = _mirror(sink=sink, counters=counters)
    with caplog.at_level(logging.WARNING):
        m.on_tool_call(
            tool_name="skill_manage",
            # A future rename (e.g. `batch` instead of `operations`) and no flat
            # `action`: neither known shape. Must warn, never silently zero.
            args={"batch": [{"action": "create", "name": "foo", "content": "x"}]},
            status="ok",
        )
    assert sink.calls == []
    assert counters.dropped == 1
    assert "shape not recognized" in caplog.text


def test_memory_add_is_mirrored() -> None:
    sink = _RecordingSink()
    _mirror(sink=sink).on_tool_call(
        tool_name="memory",
        args={"target": "memory", "operations": [{"action": "add", "content": "note"}]},
        status="ok",
    )
    assert len(sink.calls) == 1
    key, p = sink.calls[0]
    assert key.startswith("memory:")
    assert p["kind"] == "memory" and p["content"] == "note"


def test_memory_remove_is_mirrored_as_removal() -> None:
    sink = _RecordingSink()
    _mirror(sink=sink).on_tool_call(
        tool_name="memory",
        args={"target": "memory", "operations": [{"action": "remove", "old_text": "secret-note"}]},
        status="ok",
    )
    p = sink.calls[0][1]
    assert p["action"] == "remove" and p["content"] is None


def test_multi_op_memory_mirrors_every_op() -> None:
    sink = _RecordingSink()
    _mirror(sink=sink).on_tool_call(
        tool_name="memory",
        args={
            "target": "memory",
            "operations": [
                {"action": "add", "content": "first"},
                {"action": "add", "content": "second"},
                {"action": "remove", "old_text": "gone"},
            ],
        },
        status="ok",
    )
    # Three ops -> three proposals, none truncated.
    assert len(sink.calls) == 3
    contents = [p["content"] for _, p in sink.calls]
    assert "first" in contents and "second" in contents
    assert any(p["action"] == "remove" for _, p in sink.calls)


def test_distinct_memory_entries_get_distinct_keys() -> None:
    sink = _RecordingSink()
    m = _mirror(sink=sink)
    m.on_tool_call(
        tool_name="memory",
        args={"target": "memory", "operations": [{"action": "add", "content": "alpha"}]},
        status="ok",
    )
    m.on_tool_call(
        tool_name="memory",
        args={"target": "memory", "operations": [{"action": "add", "content": "beta"}]},
        status="ok",
    )
    keys = [k for k, _ in sink.calls]
    assert keys[0] != keys[1]  # content-hash keys, not a shared memory:memory


def test_scrub_is_applied_and_counted() -> None:
    sink = _RecordingSink()
    counters = Counters()
    m = _mirror(sink=sink, counters=counters, scrubber=lambda text: ("[REDACTED]", 1))
    m.on_tool_call(
        tool_name="memory",
        args={"target": "memory", "operations": [{"action": "add", "content": "ghp_abc"}]},
        status="ok",
    )
    assert sink.calls[0][1]["content"] == "[REDACTED]"
    assert counters.scrubbed == 1


def test_name_is_scrubbed_capped_and_charset_restricted() -> None:
    sink = _RecordingSink()

    def scrubber(text):
        return (text.replace("secret-token", "[R]"), 1 if "secret-token" in text else 0)

    m = _mirror(sink=sink, scrubber=scrubber)
    name = "x" * 200 + " secret-token!@#bad"
    m.on_tool_call(
        tool_name="skill_manage", args={"action": "create", "name": name, "content": "c"},
        status="ok",
    )
    p = sink.calls[0][1]
    assert "secret-token" not in p["name"]
    assert len(p["name"]) <= 100
    assert all(c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._/-" for c in p["name"])


def test_no_scrubber_drops_the_item() -> None:
    sink = _RecordingSink()
    counters = Counters()
    m = _mirror(sink=sink, counters=counters, scrubber=None)
    m.on_tool_call(
        tool_name="memory",
        args={"target": "memory", "operations": [{"action": "add", "content": "x"}]},
        status="ok",
    )
    assert sink.calls == []
    assert counters.dropped == 1


def test_same_skill_five_times_is_one_write_four_deduped() -> None:
    sink = _RecordingSink()
    counters = Counters()
    m = _mirror(sink=sink, counters=counters)
    for i in range(5):
        m.on_tool_call(
            tool_name="skill_manage",
            args={"action": "patch", "name": "foo", "new_string": f"v{i}"},
            status="ok",
        )
    assert counters.writes == 1
    assert counters.deduped == 4
    assert sink.calls[-1][1]["content"] == "v4"  # latest content wins


def test_submit_failure_is_dropped_not_raised() -> None:
    class _Boom:
        def upsert(self, key, proposal):
            raise RuntimeError("down")

    counters = Counters()
    m = _mirror(sink=_Boom(), counters=counters)
    m.on_tool_call(
        tool_name="memory",
        args={"target": "memory", "operations": [{"action": "add", "content": "x"}]},
        status="ok",
    )
    assert counters.dropped == 1


def test_skill_lifecycle_cross_check_increments_only() -> None:
    sink = _RecordingSink()
    counters = Counters()
    _mirror(sink=sink, counters=counters).on_skill_lifecycle(action="patched", skill_name="foo")
    assert counters.lifecycle == 1
    assert sink.calls == []  # no content, no mirror


def test_dry_run_typo_stays_dry() -> None:
    import os

    import mirror as mirror_mod

    os.environ["KB_LESSONS_DRY_RUN"] = "ture"  # typo: must NOT leave dry-run
    try:
        assert mirror_mod.Config.from_env().dry_run is True
    finally:
        os.environ.pop("KB_LESSONS_DRY_RUN", None)


def test_counters_include_real_mode_families() -> None:
    counters = Counters()
    # Existing attribute-style reads still work (back-compat).
    assert counters.writes == 0
    counters.inc("posted")
    counters.inc("path_exists")
    counters.inc("duplicate_content")
    counters.inc("tier_refused")
    counters.inc("failed_http403")
    counters.inc("skipped_duplicate")
    counters.inc("dropped_overflow")
    snap = counters.snapshot()
    assert snap["posted"] == 1
    assert snap["path_exists"] == 1
    assert snap["duplicate_content"] == 1
    assert snap["tier_refused"] == 1
    assert snap["failed_http403"] == 1
    assert snap["skipped_duplicate"] == 1
    assert snap["dropped_overflow"] == 1
    # Base counters are always present (deterministic snapshot).
    for name in ("writes", "dropped", "scrubbed", "deduped", "lifecycle"):
        assert name in snap
    # Attribute read of a never-incremented counter is 0.
    assert counters.failed_http500 == 0


def test_dry_run_explicit_off() -> None:
    import os

    import mirror as mirror_mod

    os.environ["KB_LESSONS_DRY_RUN"] = "0"
    try:
        assert mirror_mod.Config.from_env().dry_run is False
    finally:
        os.environ.pop("KB_LESSONS_DRY_RUN", None)


def test_kill_switch_off_registers_nothing() -> None:
    import mirror as mirror_mod

    class _Ctx:
        def __init__(self) -> None:
            self.hooks = []

        def register_hook(self, name, cb):
            self.hooks.append(name)

    import os

    os.environ["KB_LESSONS_ENABLED"] = "0"
    try:
        ctx = _Ctx()
        mirror_mod.register(ctx)
        assert ctx.hooks == []
    finally:
        os.environ.pop("KB_LESSONS_ENABLED", None)


def test_register_fail_closed_without_redactor() -> None:
    """No Hermes egress redactor -> register NOTHING (HIGH 1)."""
    import mirror as mirror_mod
    import redact as redact_mod

    class _Ctx:
        def __init__(self) -> None:
            self.hooks = []

        def register_hook(self, name, cb):
            self.hooks.append(name)

    import os

    os.environ["KB_LESSONS_ENABLED"] = "1"
    orig = redact_mod.load_redactor
    redact_mod.load_redactor = lambda: None
    try:
        ctx = _Ctx()
        mirror_mod.register(ctx)
        assert ctx.hooks == []
    finally:
        redact_mod.load_redactor = orig
        os.environ.pop("KB_LESSONS_ENABLED", None)


def test_pem_straddling_truncation_is_scrubbed() -> None:
    """HIGH 1: scrub FIRST, then truncate, so a PEM block spanning the cap is masked."""
    from redact import scrub as _scrub

    sink = _RecordingSink()
    # Real vendored scrubber (no host redactor) so the PEM pattern is what catches it.
    m = _mirror(sink=sink, scrubber=lambda text: _scrub(text, None))
    filler = "x" * 9990
    pem = (
        f"-----{'BEGIN'} RSA PRIVATE {'KEY'}-----\n"
        + "MIIEow"
        + "IBAAKCAQEAfakefakefakefakefakefake\n"
        + f"-----{'END'} RSA PRIVATE {'KEY'}-----"
    )
    m.on_tool_call(
        tool_name="skill_manage",
        args={"action": "create", "name": "foo", "content": filler + pem},
        status="ok",
    )
    out = sink.calls[0][1]["content"]
    # No BEGIN marker, no key body, no PRIVATE KEY survives the scrub-first path.
    assert "BEGIN" not in out
    assert "PRIVATE KEY" not in out
    assert "MIIEow" not in out


def test_raising_scrubber_is_dropped_not_raised() -> None:
    """HIGH 2: a scrubber that raises must not escape on_tool_call."""
    sink = _RecordingSink()
    counters = Counters()

    def boom(text):
        raise RuntimeError("scrub down")

    m = _mirror(sink=sink, counters=counters, scrubber=boom)
    # The name is scrubbed first, so this exercises the name-scrub guard.
    m.on_tool_call(
        tool_name="skill_manage",
        args={"action": "create", "name": "foo", "content": "c"},
        status="ok",
    )
    assert sink.calls == []
    assert counters.dropped == 1


def test_skill_lifecycle_scrubs_name(caplog) -> None:
    """LOW: the debug log must carry the scrubbed name, not the raw one."""
    import logging

    sink = _RecordingSink()
    counters = Counters()

    def scrubber(text):
        return (text.replace("secret", "[R]"), 1 if "secret" in text else 0)

    m = _mirror(sink=sink, counters=counters, scrubber=scrubber)
    with caplog.at_level(logging.DEBUG):
        m.on_skill_lifecycle(action="patched", skill_name="my-secret-skill")
    assert counters.lifecycle == 1
    assert "my-secret-skill" not in caplog.text


def test_memory_staged_write_is_not_mirrored() -> None:
    """A staged-for-approval batch reports success:true staged:true without touching
    MEMORY.md (memory_tool.py:199), so it must not be mirrored as if it committed.

    Matrix: committed (success, no staged key) mirrors; staged (success + staged
    true) does not; rejected/failed does not. Absent result (no staged signal)
    still mirrors (covered by the other memory tests, which pass no ``result``).
    """
    import json

    sink = _RecordingSink()
    counters = Counters()
    m = _mirror(sink=sink, counters=counters)

    # committed: success true, no staged key -> mirrored
    m.on_tool_call(
        tool_name="memory",
        args={"target": "memory", "operations": [{"action": "add", "content": "committed"}]},
        status="ok",
        result=json.dumps({"success": True}),
    )
    assert len(sink.calls) == 1

    # staged: success true + staged true -> NOT mirrored (MEMORY.md unchanged)
    m.on_tool_call(
        tool_name="memory",
        args={"target": "memory", "operations": [{"action": "remove", "old_text": "gone"}]},
        status="ok",
        result=json.dumps(
            {"success": True, "staged": True, "proposal_staged": True, "pending_id": 1}
        ),
    )
    assert len(sink.calls) == 1  # unchanged: the staged write was skipped
    assert counters.staged_skipped == 1

    # rejected/failed: status != ok -> NOT mirrored
    m.on_tool_call(
        tool_name="memory",
        args={"target": "memory", "operations": [{"action": "add", "content": "rejected"}]},
        status="error",
        result=json.dumps({"success": False}),
    )
    assert len(sink.calls) == 1


def test_memory_new_text_alias_is_mirrored() -> None:
    """The native memory tool accepts new_text as an alias for content
    (memory_tool.py:253, memory_tool_store.py:601); both shapes must read it."""
    sink = _RecordingSink()
    m = _mirror(sink=sink)

    # flat single-op shape: action=patch with new_text
    m.on_tool_call(
        tool_name="memory",
        args={"target": "memory", "action": "patch", "new_text": "flat-lesson"},
        status="ok",
    )
    assert len(sink.calls) == 1
    assert sink.calls[0][1]["content"] == "flat-lesson"

    # batch shape: operations=[{action=add new_text=...}]
    m.on_tool_call(
        tool_name="memory",
        args={"target": "memory", "operations": [{"action": "add", "new_text": "batch-lesson"}]},
        status="ok",
    )
    assert len(sink.calls) == 2
    assert sink.calls[1][1]["content"] == "batch-lesson"
