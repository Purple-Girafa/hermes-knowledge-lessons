<p align="center"><img src="assets/logo.png" alt="Purple Girafa logo" width="100"></p>

<h1 align="center">Hermes Knowledge Lessons</h1>

<p align="center"><b>Mirrors Hermes background-review skill and memory writes into Knowledge Base proposals</b></p>

<p align="center">No extra model call. Fail-closed redaction. Proposals only, dry-run by default.</p>

<p align="center">
<img src="https://img.shields.io/badge/version-0.2.9-8a2be2" alt="version 0.2.9">
<img src="https://img.shields.io/badge/python-3.10%2B-6a0dad" alt="Python 3.10 or newer">
<img src="https://img.shields.io/badge/license-Apache--2.0-4b0891" alt="license Apache-2.0">
</p>

> [!IMPORTANT]
> <sub>Hermes Agent plugin. Dry-run by default; real mode works with your own compatible Knowledge Base MCP server using the credential Hermes already holds (Purple Girafa login is not wired in today).</sub>

Mirrors what Hermes's built-in `background_review` actually writes (a skill it
created or patched, a memory entry it added or removed) into the Knowledge Base
as a **proposal**, so agents share lessons automatically with no extra model call
and no one remembering to file a note.

## What it does and does not do

**Core contract: no lesson is a valid outcome.** The plugin
mirrors only what the review actually wrote and **never generates a lesson
itself**. There is no model call, no summarization, no synthesis; it copies
exactly what was written and nothing else.

What it does:

- Observes `skill_manage` and `memory` writes via the public `post_tool_call`
  hook, and mirrors each successful, content-bearing write into the KB as a
  **proposal** (never auto-committed).
- Scrubs every value (skill name, file path, and content) before it leaves the
  host, using Hermes's own egress redactor plus a vendored credential set.
- Deduplicates by key (five patches to one skill are one rolling line).

What it does **not** do:

- **Never generates a lesson.** If nothing concise and reusable was written,
  nothing is mirrored. An empty list is a valid and expected outcome.
- **Never commits** to the wiki. It writes proposals only; a human or a later
  path decides what becomes a real KB entry.
- **No model call.** Zero added latency to a turn beyond the scrub.
- **Real mode is opt-in and default-off.** With `KB_LESSONS_DRY_RUN` explicitly
  off, proposals POST to kb-mcp's `kb_ingest_inbox` (raw material in `_inbox/`
  for human curation); otherwise the local dry-run file is the only output.

## Who it is for

Operators running Hermes agents that use the built-in `background_review`
(self-review between turns) together with a Knowledge Base MCP server. If your
agents already write skills and memories from reviews, this plugin files those
writes as KB proposals so other agents and people can pick them up, with no
extra model call and nobody remembering to copy a note.

## How it works

Two public Hermes plugin hooks, no core patch:

- `post_tool_call` is the content source. It is filtered to
  `tool_name in {"skill_manage", "memory"}` at the very top (zero overhead for
  every other tool) and acted on only when the result reports success.
- `on_skill_lifecycle` is a cross-check only: it confirms a skill write really
  happened but carries no content.

Both `skill_manage` call shapes are handled: the native **batch** shape (the
`operations` array, one proposal per content-bearing op: `create`/`patch`/
`write_file`) and the **legacy flat** single-op shape. A skill key is file-scoped
(`skill:<name>:<file_path or SKILL.md>`), so a `create` and a `write_file` on the
same skill do not overwrite each other.

## Install

The rollout is **disabled-first**, so install disabled (`--no-enable`), pinned
to the release you want:

```bash
RELEASE_SHA=$(git ls-remote https://github.com/Purple-Girafa/hermes-knowledge-lessons.git \
  "refs/tags/v0.2.9" | cut -f1)
hermes plugins install https://github.com/Purple-Girafa/hermes-knowledge-lessons.git \
  --ref "$RELEASE_SHA" --no-enable --yes-deps
```

Verified against Hermes Agent v1.1.1. `--ref` pins the install to one immutable
40-character Git commit SHA (supported on Hermes v1.1.1 and newer);
`--yes-deps` keeps the install non-interactive. The plugin registers as
`kb_lessons`. Read back the installed state before enabling:

```bash
hermes plugins show kb_lessons
hermes plugins list --plain --no-bundled | grep kb_lessons
#   enabled      user     0.2.9    kb_lessons
```

For a local git checkout, install through an explicit `file://` URL (a bare
local path is rewritten to a github.com URL and fails):

```bash
hermes plugins install "file:///path/to/hermes-knowledge-lessons" --ref "$RELEASE_SHA" --no-enable --yes-deps
```

## Activation (separate and deliberate)

Nothing loads until you opt in, and there are two independent switches: the
plugin must be enabled in Hermes, and its own `KB_LESSONS_ENABLED` kill switch
must be on. Enable both only when you are ready to canary:

```bash
hermes plugins enable kb_lessons --allow-tool-override
```

The `--allow-tool-override` flag makes the enable non-interactive.

```bash
# in the profile's environment (~/.hermes/.env or the process env)
KB_LESSONS_ENABLED=1    # turn the kill switch ON (off is a byte-identical no-op)
# leave KB_LESSONS_DRY_RUN unset so it stays dry-run (proposals to a local file only)
KB_LESSONS_OUT="$HOME/.hermes/kb-lessons/proposals.jsonl"   # a private, profile-specific path
```

Until both switches are on the plugin registers no hooks and does nothing.

## Configuration (environment)

All configuration is environment only (no Hermes config dependency).

| var | default | meaning |
|---|---|---|
| `KB_LESSONS_ENABLED` | off | kill switch: off is a byte-identical no-op (no hooks registered). Set `1` (with the plugin enabled in Hermes) to activate |
| `KB_LESSONS_DRY_RUN` | on | write proposals to a local file only (the canary mode). Leave unset to stay dry |
| `KB_LESSONS_OUT` | `~/.hermes/kb-lessons/proposals.jsonl` | dry-run output path (a private, profile-specific path) |
| `KB_LESSONS_AGENT` | hostname | the agent label stamped on each proposal |
| `KB_LESSONS_ENDPOINT` | (unset) | legacy/unused: real mode reads the kb-mcp endpoint from Hermes config `mcp_servers.kb-mcp` |

**`KB_LESSONS_DRY_RUN` parses strictly.** Only the literal `0`, `false`, `no`, or
`off` leaves dry-run. An empty value means dry-run, and any other value,
including a typo like `ture`, **stays dry**. A typo can never flip the canary
into a live POST.

## Dry-run output

Proposals land one-per-line in `~/.hermes/kb-lessons/proposals.jsonl` (JSONL),
written atomically (temp + rename, mode `0600`) and bounded to 1000 keys. One
line per deduped key, latest content wins. The store is durable across
processes: a fresh process read-merges any existing file (guarded by an
`fcntl.flock` on a sibling `.lock` file) instead of truncating it.

Each line is a JSON object:

```json
{"kind": "skill", "agent": "example-agent", "action": "create", "name": "foo",
 "content": "...", "file": "SKILL.md", "session_id": "...", "turn_id": "...",
 "timestamp": "..."}
```

- `kind` is `skill` or `memory`.
- `action` is the underlying op (`create`/`patch`/`write_file` for skill;
  `add`/`patch`/`remove` for memory).
- `file` is `SKILL.md` or a supporting-file path.
- `content` is the scrubbed content (`null` for a memory removal).
- `_key` is the internal dedupe key (`skill:<name>:<file>` or `memory:<digest>` /
  `memory:remove:<name>`); it is written so a later process can read-merge the
  file without re-deriving the key, and is not part of the mirrored proposal.

To read it: `tail -f ~/.hermes/kb-lessons/proposals.jsonl | jq .`.

## Real mode (opt-in)

With `KB_LESSONS_DRY_RUN=0`, proposals are POSTed to kb-mcp's `kb_ingest_inbox`
tool (raw material in `_inbox/` for human curation) instead of being written to
the JSONL. The transport is the same MCP StreamableHTTP client Hermes already
uses for its own `mcp_servers.kb-mcp` entry, and it enforces:

- **https only** (plain http only to loopback);
- **redirects refused** (the bearer is never re-sent to a new origin);
- **1 MiB response cap**;
- **the credential is never logged or echoed in any error**: it rides only the
  request `Authorization` header.

Posting is **asynchronous** and never blocks a turn: `upsert` enqueues a payload
into a bounded queue (drop-oldest past the cap, counted `dropped_overflow`) and
returns immediately; one background worker POSTs outside the lock with short
(4s/3s) timeouts. The worker is self-healing (respawned on the next write if it
died) and single-threaded (a stop/start race can never spawn a second worker). A
failed POST is logged and counted, never raised.

**Rolling = at most one successful POST per `(kind, name, file)` per day.**
kb-mcp's `kb_ingest_inbox` writes `_inbox/<date>-<slug>.md`: a date-prefixed
**new file each day**, and cannot update in place. So the first write of a day is
POSTed, and any later write for the same key that same day is skipped as
`skipped_duplicate` (a newer same-day version is **not** filed; file it
separately if it must be kept). The day is marked done only after the POST
succeeds, so a failed POST is retried by the next same-day write. A new day
re-posts the key. The `title` POSTed is a stable slug derived from the dedupe
key.

The sink reads kb-mcp's tool-result `status` as the **source of truth** for the
outcome: `posted` (fresh write), `path_exists`, `duplicate_content`, or
`tier_refused`; `error`/missing → `dropped`.

**Tier.** kb-mcp's `kb_ingest_inbox` floors at the **trusted** tier, so real mode
requires each agent's kb-mcp tier to be at least trusted (the rollout check
confirms this). The plugin never asserts its own tier: it POSTs
`min_tier="public"` and lets the server resolve the agent's actual tier from the
credential (capping it, and refusing with a tier error when the agent is below
trusted, counted `tier_refused`).

`KB_LESSONS_ENDPOINT` is not used: the kb-mcp URL and credential come from
Hermes config (`mcp_servers.kb-mcp`), not the plugin's own env.

## Counters

The mirror exposes thread-safe counters, logged for the rollout:

| counter | meaning |
|---|---|
| `writes` | proposals actually written (first sighting of a key) |
| `deduped` | a key already seen (rolled into the existing line) |
| `scrubbed` | proposals whose content had at least one redaction |
| `dropped` | proposals dropped (failed scrub, failed submit, or unrecognized shape) |
| `lifecycle` | `on_skill_lifecycle` cross-check sightings |
| `staged_skipped` | a write skipped because the tool result reported `staged` (staged for approval, nothing landed) |

Real mode adds these (only ever incremented when `KB_LESSONS_DRY_RUN` is off):

| counter | meaning |
|---|---|
| `posted` | a proposal kb-mcp accepted as a fresh write (status `ok`/absent) |
| `path_exists` | kb-mcp reported the path already exists with different content (cannot update in place) |
| `duplicate_content` | kb-mcp reported identical content already pending/applied |
| `tier_refused` | kb-mcp refused for the agent's tier (below trusted) |
| `skipped_duplicate` | a later same-day write for the same key (not re-POSTed) |
| `failed_http{status}` | a POST kb-mcp refused at HTTP level (e.g. `failed_http403`): log-and-drop |
| `dropped_overflow` | a payload dropped because the bounded queue was full (oldest evicted) |

## Fail-closed redactor requirement

The primary scrubber is Hermes's own egress redactor,
`agent.redact.redact_for_egress` (`agent/redact.py`), the same scrub applied to
text leaving the process. The plugin is **fail-closed** on it: if that symbol
cannot be imported, `register()` registers **nothing**, so no content can leave
the host scrubbed only by the thin vendored set. The vendored set (GitLab/GitHub/
Slack/OpenAI/AWS/JWT/bearer/PEM/password shapes) is defense-in-depth only.

There is no fallback that ships unscrubbed content: no redactor means no plugin.

## Never silently zero

If a `skill_manage` call arrives in a shape the plugin does not recognize (a
non-list `operations`, a non-dict op, a missing action or name, or a content
action whose content sits in an unrecognized key), the plugin logs one warning
and counts a `dropped`, rather than silently mirroring nothing. The one
deliberate exception: a `patch` whose `new_string` is the empty string is a
legitimate deletion and is skipped quietly.

## Rollback

```bash
hermes plugins remove kb_lessons
# remove KB_LESSONS_ENABLED (and any other KB_LESSONS_*) from ~/.hermes/.env
systemctl --user restart hermes-gateway.service
```

The plugin is stateless (the JSONL is a local artifact, never read by Hermes),
so removal is clean; deleting the JSONL is optional.

## Rollout

The plugin is **disabled-first**: it installs disabled and registers nothing
until you enable it in Hermes (`hermes plugins enable kb_lessons`) AND set
`KB_LESSONS_ENABLED=1`. Canary on one host first, staying dry-run (leave
`KB_LESSONS_DRY_RUN` unset) and watch the counters and the JSONL, then widen to
more hosts. Real mode (an explicit `KB_LESSONS_DRY_RUN=0`) comes only after the
proposals have been reviewed. Because the plugin only proposes and never
commits, enabling it is safe, but each host should be enabled deliberately
rather than by default.

## Purple Girafa login and workspace

The Purple Girafa login is **not wired into this plugin today**, and no part of
this plugin connects to the Purple Girafa workspace.

Real mode reuses the credential Hermes already holds for an MCP server entry
named `kb-mcp` (the `mcp_servers.kb-mcp` entry in the Hermes config): the same
bearer Hermes' own MCP transport sends. The plugin therefore works with a
Knowledge Base MCP server that you run or are given access to. No Purple
Girafa account, key, or approval flow is involved, and no Purple Girafa login
service (Models, Tools, Knowledge, Messaging) is claimed to work with this
plugin.

## Security notes

- **Nothing leaves the host in dry-run mode** (the default): proposals are
  written only to a private JSONL file (mode `0600`).
- **Everything is scrubbed before it is stored or sent.** Hermes' own egress
  redactor is primary and the plugin is fail-closed on it (no redactor, no
  registration). A vendored set of credential shapes is defense-in-depth: PEM
  blocks, GitLab/GitHub/Slack/OpenAI/AWS keys, JWTs, bearer headers, URL
  userinfo, and labeled secrets. PEM blocks are consumed first, so no other
  pattern can split a block and leak its body.
- **Real mode keeps the credential contained.** It rides only the request
  `Authorization` header; the transport is https-only (plain http to loopback
  excepted), refuses redirects, caps responses at 1 MiB, and never logs or
  echoes the credential.
- **No content is generated and nothing is committed.** The plugin mirrors
  writes that already happened and proposes them for human curation.

## License

Apache-2.0. See [LICENSE](LICENSE).

Copyright 2026 Purple Girafa. See [NOTICE](NOTICE).
