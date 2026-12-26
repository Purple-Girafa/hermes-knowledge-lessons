# Configuration

The plugin reads its settings from environment variables at registration time
(when the plugin loads). There is no separate configuration file. The only
Hermes-side value it uses is the `mcp_servers.kb-mcp` entry in the live Hermes
config, and only in real mode (see [Real mode](#real-mode)).

## Environment variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `KB_LESSONS_ENABLED` | unset (off) | Kill switch. Only `1`, `true`, `yes`, or `on` turn the plugin on (trimmed, case-insensitive). When off, no hooks are registered at all: the plugin is a byte-identical no-op. |
| `KB_LESSONS_DRY_RUN` | `true` | Canary mode. Only `0`, `false`, `no`, or `off` leave dry-run. Any other value stays dry. |
| `KB_LESSONS_AGENT` | hostname | Label stamped on every proposal. |
| `KB_LESSONS_OUT` | `~/.hermes/kb-lessons/proposals.jsonl` | Dry-run output file. |
| `KB_LESSONS_ENDPOINT` | unset | Legacy and unused. Real mode reads the endpoint from the `mcp_servers.kb-mcp` config entry, not from this variable. |

### Flag parsing is strict on purpose

- `KB_LESSONS_ENABLED`: an empty or unset value means off. Truthy values are
  exactly `1`, `true`, `yes`, `on`.
- `KB_LESSONS_DRY_RUN`: the default is dry-run. Only an explicit `0`, `false`,
  `no`, or `off` leaves it. An empty value means dry-run, and any other value
  (including a typo such as `ture`) stays dry, so a typo can never flip the
  canary into live POSTs.
- All flag values are trimmed and lowercased before comparison.

## Dry-run mode (default)

Proposals are appended to a local JSONL file; nothing leaves the host.

### File handling

- The parent directory is created if missing; the file is written with `0600`
  permissions.
- Writes are atomic (temporary file plus rename) and guarded by `fcntl.flock`
  on a sibling `.lock` file, with a graceful no-lock fallback on non-POSIX
  platforms.
- On startup the sink read-merges any existing file at `KB_LESSONS_OUT`:
  unparseable lines are skipped, the newest entry per key wins, and the store
  is capped at 1000 keys (`MAX_STORE_KEYS`).

### Record shape

Each line is one JSON proposal. The mirror produces these fields:

| Field | Meaning |
| --- | --- |
| `kind` | `skill` or `memory` |
| `agent` | the `KB_LESSONS_AGENT` label |
| `action` | the tool action (`create`, `patch`, `write_file`, `remove`, ...) |
| `name` | the skill name or memory target (sanitized: charset-restricted, capped at 100 characters) |
| `content` | the scrubbed, truncated (10000 characters) content; `null` for a removal |
| `session_id`, `turn_id` | copied from the hook context, empty when absent |
| `timestamp` | ISO-8601 UTC time of the mirror |
| `file` | only on skill proposals: the file the write targeted |

The sink adds two fields when it writes a line:

- `_key`: the dedupe key. Skills use `skill:<name>:<file or SKILL.md>`; memory
  removals use `memory:remove:<name>`; memory writes use `memory:` followed by
  the first 16 hex characters of the sha256 of the content.
- `title`: a stable, filesystem-safe slug for the key, built from a sanitized
  key prefix plus the first 12 hex characters of the sha256 of the key. It is
  stable per key, not per content, so a title never collides between keys.

Content is scrubbed by the vendored redactor before it is stored. The plugin
never judges or generates content; it only mirrors what the tools wrote.

## Real mode

Real mode requires all of the following:

1. `KB_LESSONS_ENABLED` truthy and `KB_LESSONS_DRY_RUN` explicitly off
   (`0`, `false`, `no`, or `off`).
2. A redactor available at registration. The plugin is fail-closed: without a
   working redactor it registers nothing.
3. A `mcp_servers.kb-mcp` entry in the live Hermes config. The plugin reads the
   endpoint and the credential from that entry at call time. It never mints,
   refreshes, persists, or adds credentials to the config. Purple Girafa login
   is not involved; the plugin reuses the credential Hermes already holds for
   that entry.
4. A credential whose tier meets the server-side floor for `kb_ingest_inbox`
   (that tool floors at `trusted`). The plugin sends `min_tier="public"` and
   lets the server resolve the agent's actual tier. A refusal below the floor
   is counted as `tier_refused` and dropped.

### Transport guarantees

The real-mode POST goes through a vendored, sha-pinned transport module:

- https only; plain http is accepted for loopback addresses only
  (`localhost`, `127.0.0.1`, `[::1]`).
- Redirects are refused, so the bearer credential is never re-sent to a new
  origin.
- A `${...}` placeholder in the credential is refused rather than sent
  literally.
- Responses are capped at 1 MiB.
- The credential rides only the `Authorization` header and is never logged or
  echoed in any error.
- POSTs are asynchronous: a bounded queue (100 entries, oldest dropped on
  overflow) and a single daemon worker. The hook never blocks a turn, and every
  failure is logged and dropped rather than raised into the session.

### Daily rolling

`kb_ingest_inbox` writes a date-prefixed file under `_inbox/` and cannot update
in place, so the sink enforces at most one successful POST per
`(kind, name, file)` per day. A later same-day write for the same key is
counted as `skipped_duplicate` and not re-POSTed.

## Troubleshooting

- **Nothing is recorded.** Check `KB_LESSONS_ENABLED` first: when off, no hooks
  are registered and this is the intended behavior. Then check that the write
  was a `skill_manage` or `memory` tool call and that the result reported
  success. A staged (awaiting-approval) write is not mirrored; it is counted as
  `staged_skipped`.
- **The dry-run file is missing or empty.** Check the `KB_LESSONS_OUT` path and
  its permissions. The sink creates the parent directory, but a read-only or
  wrongly owned location will fail; failures are logged, not raised.
- **`tier_refused` counts appear.** The credential for the `kb-mcp` entry is
  below the server-side trusted floor for `kb_ingest_inbox`. Ask whoever runs
  that server about the entry's tier; the plugin cannot raise it.
- **`failed_http403` counts appear.** The credential was refused by the server.
  Verify the `mcp_servers.kb-mcp` entry in the Hermes config. The credential is
  never logged, so compare it by hand against the server side.
- **Repeated writes to the same key do not appear.** Expected: daily rolling
  files at most one POST per key per day (`skipped_duplicate`).
- **An unrecognized `skill_manage` shape.** The plugin logs one warning and
  counts a `dropped`; it never mirrors nothing silently.
- **Counters.** Counters (including `writes`, `deduped`, `dropped`, `scrubbed`,
  `staged_skipped`, and in real mode `posted`, `skipped_duplicate`,
  `tier_refused`, `failed_http{status}`, `dropped_overflow`) are an
  in-process measurement mechanism for the rollout. They are not written to the
  dry-run file; the file itself and the log output are the observable surfaces.
