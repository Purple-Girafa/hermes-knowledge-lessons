# Changelog

All notable changes to Hermes Knowledge Lessons are documented here. Format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.9] - 2026-12-26

- README: replaced the stale Hermes v0.19.0 install wording with verified Hermes Agent v1.1.1 instructions: `--ref "$RELEASE_SHA"` pins the install to one immutable 40-character commit SHA, `--yes-deps` keeps installs non-interactive, and `file://` URLs work for local git checkouts. Version-pin bump only; no code changes.

## [0.2.8] - 2026-12-26

### Fixed
- README: replaced the invalid `--ref` install flag and the non-existent `hermes plugins show` subcommand with verified Hermes v0.19.0 commands; documented `--allow-tool-override` for non-interactive enable.

## [0.2.7] - 2026-12-26

### Changed
- Normalized the public GitHub repository name to `Purple-Girafa/hermes-knowledge-lessons`, updated the README title, install URL, `NOTICE`, and version metadata.

## [0.2.6] - 2026-12-26

### Fixed
- Replace paraphrased `LICENSE` text with the verbatim OSI Apache License 2.0 text.

## [0.2.5] - 2026-12-26

### Added

- Purple Girafa logo (`assets/logo.png`) and root `NOTICE` file.

### Changed

- Standardized the README header, badges, and license footer to match the Purple Girafa GitHub layout.

## [0.2.4] - 2026-12-22

### Added

- Property-based tests for redaction, dedupe keys, title slugs, flag parsing,
  the transport contracts and the dry-run store.
- `docs/configuration.md`, and README sections on the audience, the Purple
  Girafa login and workspace, and security notes.

### Fixed

- Private key blocks are now scrubbed whole: when another pattern matched inside
  one, when it carries encryption headers or escaped newlines, and when its END
  line is missing. Lowercase PEM headers are matched too, and PuTTY PPK files
  are masked from the `PuTTY-User-Key-File-` header through the `Private-MAC:`
  line (or to end of text when that line is missing).

### Changed

- Licensed under Apache-2.0.

## [0.2.3] - 2026-12-03 - transport reset regression test

### Tests

- Added `test_reset_diagnostics_clears_warn_once_flag`: verifies that
  `reset_diagnostics()` (the re-exported transport-level reset) clears the shared
  `_WARNED_UNRESOLVED_ENTRY` once-only flag, so the insecure-URL warning can fire
  again after a reset.

## [0.2.2] - 2026-12-03 - bounded transport session cache

### Changed

- **Bounded MCP session cache** in the shared `kbmcp_transport.py`: `_SESSIONS`
  is now an `OrderedDict` capped at `_MAX_SESSIONS = 1024` with LRU eviction
  (`move_to_end` on hit, `popitem(last=False)` on overflow), matching
  kb-prompt-context v0.4.0, so credential-rotation churn can never grow the
  cache without limit. The sha-pin is re-pinned to the new hash.

## [0.2.1] - 2026-12-03 - staged-write gate, new_text alias, durable dry-run store, install fix

### Fixed

- **Staged writes are no longer mirrored**. An unattended
  memory consolidation reports `success:true staged:true` without touching
  `MEMORY.md` (the `_background_delete_gate` staged return,
  `memory_tool.py:199`), but `on_tool_call` only checked `status == "ok"` and
  ignored the tool `result`, so a staged-for-approval batch still added JSONL
  rows for content that never landed. The mirror now parses the `result` and
  skips any call whose parsed result carries a truthy `staged`, counting it
  `staged_skipped`.

- **The `new_text` alias is read**. The native memory tool
  accepts `new_text` as an alias for `content` (`memory_tool.py:253`,
  `memory_tool_store.py:601`), but `_extract_memory` read only `content`, so a
  `new_text` write produced no proposal. Both the batch loop and the flat path
  now read `content` first, then `new_text`.

- **The dry-run store is durable**. The sink started with an
  empty `_store` and replaced the file on every snapshot, so each fresh process
  truncated `proposals.jsonl`. On init the sink now read-merges any existing
  JSONL at `out_path` (skipping unparseable lines, bounded to `MAX_STORE_KEYS`,
  re-keyed via the same scheme `mirror._key` uses) and guards reads/writes with
  `fcntl.flock` on a sibling `.lock` file (graceful no-lock fallback on
  non-POSIX), keeping the atomic temp+rename.

- **Install from a full commit SHA, disabled first**. The
  README installed with `--ref v0.2.0 --enable`, but the pinned Hermes CLI
  requires `--ref` to be a full 40-character SHA and the rollout is
  disabled-first. The Install section now pins the tag's full SHA, installs
  disabled, shows the read-back, and documents a separate later activation step.

## [0.2.0] - 2026-12-03 - real write path to kb_ingest_inbox, plus the real-mode sink follow-ups

### Added

- **Real (non-dry-run) write path**. When `KB_LESSONS_DRY_RUN` is
  explicitly off, each proposal is POSTed to kb-mcp's `kb_ingest_inbox` tool (the
  proposals-only path: raw material for human curation in `_inbox/`) instead of
  the local JSONL. The transport is copied from `kb-prompt-context` v0.3.0
  (urllib no-redirect opener, `_resolution_scope`/`serves_routed_profile`,
  https-only + loopback, `${...}` placeholder refusal, header-credential contract,
  1 MiB response cap, `(url, sha256(headers))` session key, `initialize` handshake).
  No new secret: the credential is the agent's own `mcp_servers.kb-mcp` entry read
  from the live Hermes config. Posting is asynchronous (bounded drop-oldest queue
  + one daemon worker, short 4s/3s timeouts), so the hook never blocks a turn.
  Counters: `posted` / `path_exists` / `duplicate_content` / `tier_refused` /
  `skipped_duplicate` / `failed_http{status}` / `dropped_overflow`. "Rolling" is at
  most one POST per `(kind, name, file)` per day (kb_ingest_inbox writes a
  date-prefixed `_inbox` file and cannot update in place). Default stays dry-run.

### Fixed

- **Real-mode sink follow-ups**: the worker self-heals (a dead
  worker is respawned on the next write); a `_worker_running` flag guarantees a
  single worker across stop/start (no double-POST after a join timeout); the
  same-day mark is set only on POST success (a failed POST is retryable the same
  day, with a separate in-flight dedup set); and a tier refusal is detected by
  the specific plain-result shape kb-mcp emits for `ToolDenied` (`status:
  "error"` with detail `… may not call 'kb_ingest_inbox' (requires 'trusted')`)
  and mapped to `tier_refused` (the `isError` branch matches the same marker only
  defensively).

## [0.1.2] - 2026-11-30 - operator README and manifest/package version pin

### Changed

- Operator-grade README (mirrors only, never generates; install from tag; every
  env/config key; dry-run JSONL location; counters; the fail-closed redactor
  requirement; the never-silently-zero guarantee; rollback).
- `plugin.yaml` and package version pinned together by `tests/test_version.py`, so
  a tag can no longer disagree with the manifest (v0.1.1 shipped with `plugin.yaml`
  still at 0.1.0).

## [0.1.1] - 2026-11-29 - batch skill_manage shape

### Fixed

- The `skill_manage` batch shape (`operations` array) is mirrored correctly: every
  operation is scrubbed, capped and deduped per `(kind, name, file)`; an unknown
  shape warns and drops rather than silently mirroring zero.
