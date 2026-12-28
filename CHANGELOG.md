# Changelog

All notable changes to this project will be documented in this file.

## [0.23.0] - 2026-12-28

### Changed

- **Listings re-parse only files that changed** (#1898 (id 1981)). `list_tasks`,
  `GET /tasks` and `GET /queue/summary` (including its dead-letter count) used to parse every
  task file on every call: 0.17 s on the live queue's 1,109 files, whatever the filters or
  `limit`. A process-wide cache (`src/tools/record_cache.py`) now keeps parsed records and
  re-parses a file only when its stat identity changes. A repeat listing on a copy of the
  live queue went from 172 ms to 8 ms (1,000 records: 94 to 6 ms; 5,000: 467 to 20 ms;
  `scripts/bench_listing.py`, median of 5). The YAML files remain the only source of
  truth.

  This reverses task-queue-read-perf-2026-09 p1, which rejected an mtime cache because
  direct-YAML writers (task-dispatcher among them) bypass this server and a wrong
  invalidation would serve stale state to a control plane. That concern stands, and the
  cache answers it with three rules:
  1. **Only listings use it.** `get_task`, every mutation, `_find_task`/`_find_in`, the
     dedupe scan and re-read, and the announce marker all read from disk, as before.
  2. **Not mtime alone.** A cached record is valid only while device, inode, size, mtime
     and ctime are all unchanged. A tmp+rename writer gives a new inode; an in-place rewrite
     moves ctime.
  3. **The racy window.** A file whose mtime or ctime is less than 2 s before the listing
     started is parsed every time and not cached, since two rewrites inside one coarse
     clock tick can leave an identical stat.

  Each listing still lists the directory and stats every file, so it costs one `stat` per
  record. An unparseable file outside `archive/` now logs its warning once per version
  of the file rather than on every listing. Rows a listing returns are deep copies, made
  after filtering and paging, so editing one never changes the next listing.

  A read that fails for a reason unrelated to the file's content (`EMFILE`, `EIO`,
  `MemoryError`) skips the record for that listing only and is never cached, so it can't hide
  the record until the file changes. A stat failure other than "file gone" (an I/O error, a
  dangling symlink) and a name that is not a regular file (a FIFO would block the listing
  thread on `open()`) are skipped with a warning; names in these warnings are quoted and cut
  to 120 characters. `archive/` goes through the same checks but is never kept in memory, so
  an archived listing parses it every time, as before.

### Added

- `scripts/bench_listing.py`: times `list_tasks_page_handler` cold and warm over a queue
  directory, or over a synthetic one it writes into an empty directory. Not run by CI.

## [0.22.0] - 2026-12-27

### Added

- **`offset` on `GET /tasks`.** The HTTP read API can page: `offset` skips that many
  matches after the usual sort (dead letters first when asked for, then newest first).
  It must be an integer, 0 or more; anything else is a 400, never clamped, and absent
  means 0. `count` is still the total number of matches, and `truncated` now means "more
  remain after this page" (`offset + len(tasks) < count`). An offset past the end is an
  empty page with the full `count` and `truncated: false`. The old call shape (no
  `offset`) returns exactly what it did. The MCP tool `list_tasks` is unchanged. For the
  CloudCLI Task Queue plugin's paged list (task-queue-plugin-qol-2026-12); before this, it
  read up to 1,000 records on every refresh and the rest of the queue was out of reach.

### Changed

- **`limit` and `offset` take plain ASCII digits only** (at most 9). Python's `int()` also
  accepted `" 5"`, `"1_0"` and non-ASCII digits such as `"٣"`, so `limit` did too; those are
  now a 400 like any other malformed value. The error quotes at most 32 characters of it.

### Added (CI and repository)

- **Repository security controls.** CI and repository metadata only; nothing in the
  image or the server changes.
  - **Secret scanning (repo standard B14).** `.github/workflows/secret-scan.yml` runs
    gitleaks 8.30.1 (pinned by version and SHA-256) over full history, every branch, tag
    and PR head, on push to `main`, on every pull request and weekly, with
    `--log-opts="--all --full-history -m --text"`. A finding exits 42 and fails the job;
    any other non-zero exit is reported as a scanner error, not a clean result.
    `tests/check_gitleaks_gate.py` runs first and proves the gate can fail: it checks the
    scan step and `.gitleaks.toml` against the shapes it knows, then plants synthetic
    credentials in throwaway copies and requires each to be found and the real tree to
    scan clean. Copied from agent-bus `38d5a31`, with no repo-specific plants. Known
    limits, unchanged: Git LFS content is outside the scan, the workflow check outside the
    scan step is a text check, and gitleaks' default path allowlist skips images and PDFs.
  - **`.gitleaks.toml`**: `[extend] useDefault = true` and nothing else.
  - **CodeQL** (`codeql.yml`, Python and Actions, `security-and-quality`) and **OSSF
    Scorecard** (`scorecard.yml`, results published), each on push, pull request (CodeQL)
    and weekly.
  - **Dependabot** (`.github/dependabot.yml`): `pip`, `docker` and `github-actions`, each
    with an explicit open-PR limit and majors ignored; dev tools grouped by name;
    codeql-action's subpaths grouped for version and security updates. `agent-bus`, the
    SHA-pinned test dependency, stays hand-moved.
  - **`.github/CODEOWNERS`**: `* @TadMSTR`.
  - **`.gitignore`**: `*.key` and `*.pem` (repo standard B6).
  - The new workflows use the same checkout (v4.3.1) and setup-python (v5.6.0) SHAs as
    `ci.yml` and `release.yml`, one SHA per action, so Dependabot moves every copy together.

### Changed

- **Coverage floor raised from 80 to 96**, with the measurement it came from (96.50% on
  2026-12-24, Python 3.11, 3.12 and 3.13) recorded above `fail_under` in pyproject.toml.

## [0.21.0] - 2026-12-24

### Changed

- **Behaviour change for agents: `submit_task` no longer closes the task named in
  `originating_task_id`** (vikunja#1797). From v0.6.0, a return-shaped submit (parent
  `A → B`, new task `B → A`) closed an `approved` or `in-progress` parent as `completed`.
  That code (`_auto_close_originating_task`, `AUTO_CLOSE_FROM_STATUSES`) and the
  `auto_closed_task_id` response key are gone. The agent that holds a task closes it with
  `update_task`, so its own note and `output` are what the record keeps.
  `originating_task_id` still links the parent, the dispatcher still inherits its
  `workflow_mode`, and an audit's return still inherits its `audit_round`. A session that
  ends before closing its task now leaves it `in-progress`: the dispatcher's dead-run sweep
  marks it `failed` when the dispatcher launched that session, and otherwise it stays open.
  `failed` is terminal, the operator's transitions included, so anything that requires the
  task to end `completed` (a merge gate reading a build's audit task) refuses until it
  accepts the swept state (vikunja#1824).
  Deploy the skills that close their own tasks before this image.

### Fixed

- **A forward hand-off back to the build's requester no longer closes the build**
  (vikunja#1013). It had the return shape, so the auto-close closed the in-flight
  build task.
- **The answering agent's close note and `output` land on the record** (vikunja#1756).
  The auto-close always ran first, so the explicit close found the task already terminal
  and `result.output` stayed empty.

## [0.20.0] - 2026-12-24

### Fixed

- **A lost `unpark_task` race no longer reaches the operator's transitions**
  (code-review `6aad9c5f0927f2a4`). `unpark_task_handler` checked that the task was parked,
  and chose its target, from a read taken before the write lock. If a concurrent unpark had
  already restored the task, the agent-path check (which ran only while the task was still
  parked) did not fire, and the stale target went through the operator rules. An agent could
  land `approved` (on a task the operator had parked from `pending-approval`), `cancelled`,
  `routing-failed` or `submitted`. `set_task_status_handler` takes two new keyword-only
  arguments, `require_current` and `restore_parked_from`, and both are resolved from the
  record read under the lock. The losing unpark is now refused with `task is not parked`, on
  the operator path too, so it writes no second transition. The `SECURITY[accepted]` note on
  this race is retired.
- **`ttl_days` is bounded, and one bad record can no longer break `list_tasks`**
  (code-review `7df67658ab479588`). `submit_task` accepted any `ttl_days` of 1 or more. A
  value large enough to overflow `created + timedelta(days=ttl_days)` on one terminal record
  made every `list_tasks` raise, and every `GET /tasks` return 500. `submit_task` now takes an
  integer from 1 to `TTL_DAYS_MAX` (365), and refuses `bool`. On the read path, a record whose
  `ttl_days` is not a usable day count (it can be written to disk by other writers) is listed
  as not expired, with a warning naming the task (the value cut to 64 characters), instead of
  failing the listing. A naive `created` timestamp on such a record is read as UTC in the TTL
  check and the listing sort, where it used to raise `TypeError` the same way, and a record
  whose `status` is a list or mapping stays listed (it never ages out or matches a status
  filter) instead of raising. A record with a non-string key (YAML reads `1:`, `true:` and
  `null:` as int, bool and None) no longer makes every MCP listing, and every write to it,
  raise `AttributeError`. A list or mapping `parked_from`, or a non-string `status` argument,
  is refused as an invalid status instead of raising `TypeError`, with the echoed value cut
  to 64 characters.
- **The HTTP read API encodes records as the MCP transport does.** `GET /tasks` and
  `GET /tasks/{id}` encoded with `json.dumps`, which refuses a date-typed mapping key (YAML
  reads `2026-12-24:` as a date) at any depth, so one such record made every page that held it
  return 500. Both now encode through `pydantic_core`, which writes keys as strings. The
  listing also has a per-record catch, in the filter and in the page encode: a record that
  raises on a shape no guard names, or can't be encoded (a YAML alias that refers to itself
  failed the encode of the whole MCP `list_tasks` result), is left out with a warning naming
  its file, and `count` leaves it out too, instead of failing the whole listing.
- **A list or mapping `status` on disk no longer makes the write tools raise.**
  `set_task_status`, `park_task`, `update_task` and `amend_task` raised `TypeError` at their
  terminal-status check, so the `allow_override` repair path for a mis-written status was
  never reached for this shape. A non-string stored status is now read as an unknown status:
  the repair path takes it, transitions are refused, and an amendment is appended.
- **Unparking to `parked` is refused.** A target equal to the current status (a hand-written
  `parked_from: parked`, or an explicit `status="parked"`) reported `ok` and wrote an
  "Unparked" history entry with the task still parked.

### Tests

- `park_task` and `unpark_task` are pinned to `bind_actor` (code-review `ea1d2806b23e4af5`):
  an agent passing `actor="operator"` is refused, and the task is not moved. Replacing
  `bind_actor(actor)` with `True, actor` in either tool now fails the suite.

## [0.19.0] - 2026-12-17

### Added

- **`audit_outcome` on `submit_task`** (build-loop-autostart-2026-12 p1, #1736 (id 1819)). A
  security return carries `{finding_count, severity_max, operator_hold}` as a structured field,
  which task-dispatcher reads to start the build agent on the return or hold it for Ted.
  Accepted only from `security`, on a `build` task whose `originating_task_id` names an
  `audit` task; unknown keys, out-of-range counts, unknown severities and a hold reason that
  is empty, over 200 characters or not printable are refused. Stored on the task, returned by
  `get_task` / `list_tasks`, and carried in lifecycle event metadata (`finding_count`,
  `severity_max`, and `operator_hold` as a boolean, so the reason text stays off the bus).
  `AUDIT_OUTCOME_SOURCE`, `AUDIT_OUTCOME_SEVERITIES` and `OPERATOR_HOLD_MAX` are plain literals
  for task-dispatcher's vocabulary test.

## [0.18.0] - 2026-12-15

### Added

- **`fixcheck` task type** (fixcheck-lane-2026-12 p2, #1716 (id 1799)). A repo's code-review
  fix check: the nightly sweep keeps one per repo, and task-dispatcher 1.7.0 launches developer
  on it only when the repo's verdict file reads READY. Refused unless `source_agent` is
  `code-review-sweep`, `target_agent` is `developer`, `dedupe_key` is `fixcheck:<repo>` (or
  `fixcheck:<repo>:<n>`, n 2-99, for a successor after the amendment cap), `build_name` is
  `fixcheck-<repo>` for the same repo, `risk_level` is `low`, `requires_approval` is false and
  `workflow_mode` is `semi-auto` (the launched session hands its mode to every task it submits).
  Each refusal names the field. `FIXCHECK_SOURCE`, `FIXCHECK_TARGET`, `FIXCHECK_REPO_PATTERN`
  and `FIXCHECK_KEY_SEQ_MAX` are plain literals that task-dispatcher's vocabulary test compares
  with its own copies.

## [0.17.0] - 2026-12-15

### Added

- **`dedupe_key` on `submit_task`** (repo-watch-2026-12 p1, #1680 (id 1763)). A repeat submit
  from the same source to the same target with the same key is absorbed into the open,
  unclaimed task (`submitted`, `approved`, `pending-approval` or `parked`) instead of creating
  another. The existing task keeps its id, status, history and description; it gains a
  bounded `dedupe` block (`absorbed_count`, `last_absorbed_at`, the last 5 absorbed submits)
  and its priority is raised, never lowered. An `in-progress`, terminal or `routing-failed`
  task never absorbs, and neither does a repeat with a stricter approval posture (a higher
  `risk_level`, or `requires_approval` when the task lacks it or is already `approved` or
  `parked`). The key matches only tasks whose
  `source_agent` is the submitter's, so one agent cannot suppress another's through this
  server (a same-uid direct writer can; #1193 (id 1276)). Keys are lowercase. Refused on `notify`, `audit`, `ticket_audit` and `pre_audit`, and with
  `originating_task_id`. A per-key lock makes concurrent submits with one key leave one task.
  The response carries `absorbed` (and `absorbed_count` when true). No new status and no new
  lifecycle event type: an absorb that raises the priority, or is the first at a status past
  `submitted`, emits `task.amended`. Absorbed text is reference only: no approval surface
  shows it, so an approval never covers it. A failed write of the announcement mark is logged
  (`task.absorb_mark_skipped`) and the submit still reports the absorb.

### Fixed

- README: the per-task `.locks/` flocks were described as preventing races with the
  dispatcher. The dispatcher doesn't take them. The text now says so.

## [0.16.0] - 2026-11-02

### Added

- **A `pre_audit` task type: a build's fixer task** (audit-fixer-2026-11 p2, #1365 (id 1448)).
  A build agent queues it to itself, and the dispatcher launches a fresh session of that
  agent on a handoff file whose path it builds from the task's `build_name`, `audit_round`
  and `handoff_seq`. The server refuses a `pre_audit` task unless the source equals the
  target, the target is a build agent (`developer`, `sysadmin`, `fleet`), `build_name`,
  `audit_round` (1-20) and `handoff_seq` are all present, it has no `originating_task_id`,
  and `requires_approval` is false. Because `source_agent` is bound to the bearer token, an
  agent can queue only its own fixer. That does not hold against a same-uid process that
  reads another agent's token (agent isolation, #1193 (id 1276)).
- **`handoff_seq`**, a new optional `submit_task` field, an integer 0-2. It is required for
  `pre_audit` and refused on every other type. It is stored on the task and carried in its
  lifecycle events.
- `audit_round` is now accepted on `pre_audit` as well as `audit` and `ticket_audit`.

## [0.15.0] - 2026-11-01

### Added

- **A return task inherits `audit_round` from the audit it answers.** When
  `originating_task_id` names an `audit` or `ticket_audit` task that has `audit_round`,
  the new task has the same `build_name`, and the new task is that audit's return (it is
  addressed back to the asker by the audit's target, the shape the auto-close checks, and
  is not itself an audit type), the round is copied onto it. A forward task that cites the
  audit, or a later audit request that omits its round, gets nothing. A security return is
  `build`, so before this it could never say which round it closed. The value is read from the queue, never from the caller:
  passing `audit_round` on a non-audit type is still refused. A missing parent or an
  unreadable queue creates the task without the field; the submit doesn't fail. The
  lifecycle events for the task carry the inherited round.

## [0.14.1] - 2026-10-17

Security fix. Audit `research-task-pickup-2026-10-p1-manifest-grant`, F-01 (Medium) and
F-02 (Low); vikunja#1135.

### Security

- **An agent can no longer approve its own task with park + unpark.** `unpark_task` ran
  through the operator's override path, so the target agent could park a `submitted` or
  `pending-approval` task and unpark it with `status="approved"`, or with
  `status="routing-failed"`, which task-dispatcher treats as already approved and, in auto
  mode, launches headless. On the MCP tools (agent path) an unpark now only restores the
  recorded `parked_from`; an explicit `status` that differs from it, or an unpark of a task
  with no `parked_from`, is refused. An agent also may not park a task from `submitted`,
  `pending-approval` or `routing-failed`. Both checks run under the per-task lock. The
  operator path (HTTP control routes, `actor="operator"`) is unchanged and may still park
  from, or unpark to, any non-terminal status.

### Fixed

- **Park and unpark history notes name the actor** (`Parked by <actor>`,
  `Unparked by <actor> (→ <status>)`). They said "by operator" whoever made the call,
  so an agent's unpark read as the operator's.

## [0.14.0] - 2026-10-16

Owner-side task lifecycle events. Build `operator-panel-2026-09-p3-lifecycle-events`,
Phase 2.

### Added

- **Every transition this server writes is reported to agent-bus** as one event file in
  `<queue>/.outbox/`, written after the task write succeeds and inside the per-task lock:
  `task.submitted`, `task.approved`, `task.pending-approval`, `task.started`,
  `task.completed`, `task.failed`, `task.cancelled`, `task.parked`, `task.unparked`,
  `task.amended`, `task.requeued`, `task.routing-failed`. The mapping covers every
  (from, to) status pair, and a test fails on an unmapped one. Operator writes carry
  `channel`; the sweep carries `on_behalf_of`. Agents no longer need to log task events by
  hand. Until now they did, and most transitions were never logged.
- Event metadata is a fixed set of short fields. `payload.description`, amendment text and
  result output never appear in an event (tested with a sentinel).
- An unwritable outbox is logged at error and never fails the write.
- `submit_task` takes optional `build_name` (the dispatcher's audit build-name charset,
  `[A-Za-z0-9_-]`, 1-128) and `audit_round` (1-20, `audit` / `ticket_audit` only), stored
  top-level and returned by `get_task` / `list_tasks`. They let a build's audit rounds be
  joined and counted instead of read out of description prose.
- Test-only dev dependency on agent-bus, pinned by SHA: every event file is checked against
  agent-bus's own outbox validator.

## [0.13.0] - 2026-09-30

Fast read path, non-blocking HTTP routes, and a published image. Build
`task-queue-read-perf-2026-09-p1-api-read-path`; vikunja#1003, absorbs vikunja#362's
labels-and-tagged-image items.

Since CloudCLI plugin v0.11.0 moved its reads onto this API, the Task Queue tab has made
three to five of these calls per click. Timings are medians of 5 warm requests, v0.12.0's
deployed image against this release's image, both run with forge's container flags
against the same copy of forge's live queue (504 active, 1043 archive, 17 dead letters):

| Route | v0.12.0 | v0.13.0 |
|---|---|---|
| `GET /tasks?limit=1000` | 1.24 s | 0.10 s |
| `GET /tasks?status=failed&include_dead_letters=true&limit=1000` | 1.25 s | 0.10 s |
| `GET /tasks/{id}`, a record in `archive/` | 3.23 s | 0.0014 s |
| `GET /tasks/{id}`, the misnamed archive record (full-scan fallback) | 3.18 s | 0.28 s |
| `GET /queue/summary` | 1.18 s | 0.10 s |

### Changed
- **Task files are parsed with libyaml's `CSafeLoader`.** `yaml.safe_load` always used the
  pure-Python `SafeLoader`, even when libyaml was installed. The two loaders produced
  identical output for every file in the live queue. If PyYAML lacks libyaml, the server
  falls back to `SafeLoader`, and the startup log names the loader in use.
- **Looking up one task no longer parses the whole archive.** `get_task`, `update_task`,
  `set_task_status` (and so park and cancel), `unpark_task`, `amend_task`, the submit-time
  auto-close and the dead-letter lookup first parse only the files named
  `*-<id[:8]>.yml` and compare the full id. On a miss they fall back to the full scan, so
  a record whose filename does not match its id is still found. The live archive holds
  one (`20260603-121702-856b868d.yml` is id `741bf127-…`), and each fallback hit logs a
  warning naming the file. Each call site keeps its directory set: mutations still never
  read `dead-letters/`.
- **HTTP routes run their handlers on worker threads**, as FastMCP already does for every
  MCP tool. Before this, one slow scan blocked the event loop and every other HTTP caller
  waited behind it. Mutations stay serialised per task by the existing `fcntl` lock, and a
  new test races two mutations through the ASGI app to check it. A control test removes the
  lock and requires the race to corrupt the record, which proves the two requests really
  overlap.

### Added
- **Published image** `ghcr.io/tadmstr/task-queue-mcp`, built on every `v*` tag in
  `release.yml`. The job builds once, smoke-tests that exact image, then pushes `vX.Y.Z`
  and `X.Y.Z`; `X.Y` and `latest` move only for
  non-prereleases, meaning any version that is not plain digits and dots (so PEP 440's
  `0.14.0rc1` counts as well as `0.14.0-rc1`). It then attests build
  provenance and verifies the attestation in the same job, because forge's `gh` cannot
  (vikunja#1004). The GitHub Release is cut after the image is published and names the
  pushed digest. The workflow also refuses a tag that does not match `pyproject.toml`.
- **CI builds and smoke-tests the image** on every push and PR (`docker` job). It checks
  that libyaml is present, runs the image with forge's read-only, cap-dropped, UID-1000
  flags, and checks the token gate plus a real list, get and summary against a seeded task.
- **OCI labels**: `org.opencontainers.image.source`, `.version` and `.revision`
  (vikunja#362). A local build reports `dev` and `unknown`.

No MCP tool signature or output schema changed, and no new environment variables.

### Security
- Audit `task-queue-read-perf-2026-09-p1-api-read-path`: 2 Low, 1 Info, no fixes needed in
  runtime code. Two risks are accepted and documented where they live: the unpark race, now
  reachable by two concurrent HTTP requests but with the same worst case, and duplicate-id
  precedence in the fast lookup, which a test now pins. The release workflow's prerelease
  detection was fixed before first use.

## [0.12.0] - 2026-09-29

Remove the shared secret. Build `operator-panel-2026-09-p2-queue-read-api` Phase 5;
vikunja#396. **Deploy only after every client sends `X-Task-Queue-Token`** (CloudCLI plugin
v0.11.0, matrix-task-queue-bot v0.2.0).

### Removed
- **`TASK_QUEUE_API_SECRET` and the `X-Task-Queue-Secret` header.** The `legacy-shared`
  path from v0.11.0 is gone. The header is never read as a credential. A request carrying
  only the header gets a 401 and a log line naming it, so an unmigrated client is visible.

### Changed
- If `TASK_QUEUE_API_SECRET` is still set, the server logs a startup warning to delete it.
  Setting it again re-enables nothing; a test starts the server with it set and checks
  every custom route refuses the old header.
- `legacy-shared` stays a reserved channel name, because v0.11.0 history entries carry it.


## [0.11.0] - 2026-09-29

Scoped client tokens and a read API for the HTTP routes. Build
`operator-panel-2026-09-p2-queue-read-api`; closes vikunja#568, absorbs vikunja#396 on
this side (the shared secret leaves forge when the clients move, not at this release).

Until now one shared secret, `TASK_QUEUE_API_SECRET`, gated every custom route, including
the only read route. Nothing could read the queue over HTTP without also being able to
write it, so every client read the YAML directly, with its own copy of the TTL,
dead-letter and status rules. The secret was also ambient: on forge a `/proc` sweep found
it in 23 processes, including every Claude session CloudCLI launched.

### Added
- **Per-client scoped tokens.** `TASK_QUEUE_CLIENT_<NAME>=sha256:<hex>` plus
  `TASK_QUEUE_CLIENT_SCOPES_<NAME>=read|operator-write|read,operator-write`. The server
  stores only digests, so reading its env file yields no usable credential. Scopes are a
  closed vocabulary and neither implies the other. The server refuses to start on a
  malformed or shared digest, a digest or scopes line without its partner, an empty or
  unknown scope, a reserved channel (`operator`, `legacy-shared`), a channel named after an
  agent, or a client digest equal to an agent token's.
- **`X-Task-Queue-Token`** carries client tokens, never `Authorization`. FastMCP's
  `AuthenticationMiddleware` runs on every route, not only `/mcp`, so a valid agent bearer
  does authenticate a custom-route request at the Starlette layer. The routes now ignore
  that entirely; an agent bearer on any custom route is a 401.
- **`GET /tasks`**, over `list_tasks`: same filters, plus `limit` up to 1000, and
  `{ok, tasks, count, truncated}`. `count` is the number of records that matched, and
  `truncated` is true when that exceeds what was returned. An invalid status, an unknown
  query parameter, a non-boolean flag or an out-of-range limit is a 400.
- **`GET /tasks/{id}`**, over `get_task` (queue, archive, dead letters). `{ok, task}`,
  400 on a malformed id, 404 when not found.
- **`channel` on history entries** written through the HTTP routes, and on amendment
  records. `actor` stays `operator`; `channel` records which client. MCP tool writes carry
  none, and existing records are not rewritten.
- **`tests/conftest.py`** strips every `TASK_QUEUE_TOKEN_*`, `TASK_QUEUE_CLIENT_*` and
  `TASK_QUEUE_API_SECRET` before collection (vikunja#568). Before this, running the suite
  from a shell holding the real tokens used them, and a failing assertion printed them.

### Changed
- **`GET /queue/summary` now requires the `read` scope.** Behaviour change: a client
  holding only `operator-write` gets 403. The response body is unchanged.
- Every `POST` route requires `operator-write`. A valid token without the route's scope is
  403 `{"ok": false, "error": "scope <x> required"}`; no valid token is 401.
- `list_tasks_handler` was split so the HTTP route can count matches. The MCP tool's output
  is unchanged: a bare list, capped at 200.
- Custom-route responses serialise timestamps as ISO 8601 strings, as the MCP transport
  does.

### Deprecated
- **`TASK_QUEUE_API_SECRET` / `X-Task-Queue-Secret`.** Still accepted in this release as
  channel `legacy-shared` with both scopes, so the server can deploy before its clients
  move. A warning is logged at startup and on every use. If `X-Task-Queue-Token` is
  present it decides the request alone and never falls back. A secret shorter than 16
  characters is ignored, with a startup warning, rather than granting both scopes.
  **Removed in v0.12.0.**

## [0.10.0] - 2026-08-29

Make the dead-letter path visible. Build `agent-workflow-interop-2026-08` Phase 1;
vikunja#557.

`~/.claude/task-queue/dead-letters/` is written by task-dispatcher when a task exhausts its
routing retries. Nothing in this server could read it: `get_task` searched the queue root
then `archive/` and returned `not found`, `list_tasks` globbed the root, `/queue/summary`
counted the root. Seventeen tasks accumulated there between 2026-05-29 and 2026-07-25 —
every one a security audit request, all seventeen carrying the identical `failed_reason`
(`Invalid or missing build_name in payload: 'unknown'`) — and the only notice any of them
ever got was a single Matrix message at the moment it was dropped. A known bug quietly ate
seventeen security audits over three months and no interface could show it.

The root cause is **not** fixed here — that is vikunja#63/#169. This makes the damage
visible and recoverable.

### Added
- **`get_task` resolves `dead-letters/`**, after the queue root and `archive/`. No opt-in:
  asking for a task by id is not a work sweep, it is someone holding a specific id and
  wanting to know what became of it. The record keeps its `failed_reason` block.
- **`queue_location` on every record** returned by `get_task` and `list_tasks` — `"queue"`,
  `"archive"` or `"dead-letters"`. A caller must be able to tell a dead letter from live
  work without inspecting file paths, which it never sees.
- **`list_tasks(include_dead_letters=True)`**, off by default and deliberately *not*
  implied by `include_archived`. Every agent's work sweep is a `list_tasks` call, and a
  dead letter is a task nothing can route: folding them into the default listing would hand
  each agent a backlog it cannot act on. Visibility, not re-delivery.
- **`dead_letters` in `GET /queue/summary`**, as a sibling of `counts` rather than a member.
  Every dead letter carries `failed`, so counting them by status would bury them among
  genuinely finished work — the same invisibility, one field along.
- **`requeue_dead_letter` tool and `POST /tasks/{id}/requeue` route.** Moves the record back
  to the queue root at `submitted`, drops `failed_reason`, resets `retry_policy`, and
  appends a history entry carrying `action: requeue` and `cleared_failed_reason` so a second
  drop does not read as a first. `created` is not refreshed and `alert_state` is untouched.

  **Operator-only**, the same gate as `set_task_status`. An agent that could requeue its own
  dead letters turns a routing bug into an agent-driven retry loop with nothing bounding it.

  It is the only path in this server that walks a record out of a terminal status, and it is
  scoped to one directory: a `failed` task in the queue root or in `archive/` is unreachable
  here however its id is spelled. A dead letter's `failed` is the dispatcher's record of
  exhausting its retries, not an agent's judgement that the work is over.

### Security
- Audited 2026-08-29 (`agent-workflow-interop-2026-08-phase1`): no Critical/High/Medium
  findings, nothing to remediate. The new `requeue_dead_letter` primitive was confirmed
  bounded on all three axes it claims — operator-only at the MCP layer, scoped to
  `dead-letters/` alone at the handler layer, and absent from every one of the nine live
  agent manifests' tool allowlists.
- Two no-action findings are recorded **in the source** rather than only in the report,
  because both are traps for whoever edits these lines next: a `SECURITY[accepted]` block on
  requeue's destination collision check naming the `os.path.exists`/`os.rename` TOCTOU
  precisely (hardening the check in place does **not** close it), and a note on
  `DEAD_LETTER_DIRNAME` that it is an ungated cross-repo literal shared with
  `task-dispatcher`, to be gated by Phase 5's vocabulary machinery.

### Fixed
- **Dead letters are exempt from the TTL filter in `list_tasks`.** They carry terminal
  `failed`, and every one of the seventeen is past its `ttl_days` — the newest by a month,
  the oldest by three. Without the exemption `include_dead_letters=True` returns an empty
  list against the only queue that has any, which reads as "there are none". Same reasoning
  as vikunja#395: ageing out is for finished work, and a dead letter is unfinished work with
  no route.
- **Dead letters sort first when included.** Found by running the flag against the live
  queue: `include_dead_letters=True, limit=200` returned 200 rows and *zero* dead letters. A
  dead letter is among the oldest records in the queue by construction, so under a plain
  created-descending sort all seventeen land behind several hundred live tasks and the limit
  discards them. Ordering within each group is unchanged.
- **The mutating handlers name the state they are refusing.** `update_task`,
  `set_task_status`, `unpark_task` and `amend_task` do not load `dead-letters/` at all —
  that absence is what keeps a dead letter unreachable from every ordinary transition — but
  it meant each of them answered `not found` for a record `get_task` would happily return.
  They now refuse by name and point at the requeue path.
- **`_write_task_atomic` strips every `_`-prefixed key, not just `_path`.** The handlers pop
  `_path` and hand the rest of the loaded dict straight to the writer, so the new
  `_location` annotation would have been serialised into the YAML on the next transition.
  Filtering the class rather than naming one member closes it for the next annotation too.
- **Archive detection reads `_location`, not `"archive" in _path`.** The substring test
  would have matched any queue directory with `archive` anywhere in its path.

## [0.9.0] - 2026-08-27

Two changes so an operator can start a headless chain once and have it run and close
itself. Build `task-queue-headless-chain-2026-08`; vikunja#507, #533, #324.

### Added
- **`notify` is now self-terminal** (vikunja#507). `notify` has been in `VALID_TASK_TYPES`
  since the vocabulary was written and *nothing* honoured it — the dispatcher special-cases
  `workflow` and `audit` and had no branch for it, so a notification fell through to the
  generic launch path like any other work item.

  `submit_task` now writes a `notify` task straight to `completed`: `result.output` carries
  the description, `result.completed_by` is `<source> (notify)`, and the history reads
  `submitted → completed` rather than springing into existence finished. No session is
  launched, no row is left for anyone to close.

  The concrete waste this removes: `f42d3aeb` spent an entire steward session reading a
  one-line countersign verdict to conclude there was nothing to do, and three more
  countersign returns sat at `approved` from 2026-08-18 to 2026-08-25 with nobody to close
  them, because the *last* leg of a chain has nothing to return to.

  `requires_approval` is forced `False` for the type — there is nothing to approve once the
  task is already terminal, so honouring it would only produce an unreachable state. When a
  caller passed `True`, the override is recorded in the history note rather than silently
  disagreeing with the call.

  **The auto-close was deliberately not touched.** `_auto_close_originating_task` runs after
  the write and is independent of the new task's own status, so a `notify` still closes the
  request it answers exactly as any return task does. Both halves are asserted together —
  the terminal write must not short-circuit the parent close.

  Only ONE call site was converted: `security-config-countersign`'s return to steward, which
  is a verdict with a human merge and a password-gated apply behind it. Three others were
  audited and deliberately left alone, because converting an actionable return would drop
  real work silently: `shared-build-pre-audit` asks security to run an audit,
  `security-audit-run` asks the build agent to remediate findings, and
  `shared-build-finalize` asks the writer to write docs.

  Separately: that skill had been telling security to submit
  `task_type="config_countersign_complete"`, a value that has never been in
  `VALID_TASK_TYPES`. Every such call was rejected and security fell back to `review` —
  which routes as work. Fixed in the same change.

- **`manual-then-auto` workflow mode** (vikunja#533). Gates only its own leg: the dispatcher
  queues it for operator pickup exactly like `semi-auto`, while every task the resulting
  session spawns inherits `auto`.

  `workflow_mode` previously conflated two questions — "does *this* task need a Start?" and
  "does everything downstream?" — and #476 made the inheritance reliable, which is precisely
  why an operator's `semi-auto` start began pinning every downstream handoff to `semi-auto`.
  There was no way to express "gate the first leg only", which is how four return tasks
  accumulated unnoticed.

  This module only makes the value expressible; the downgrade itself lives in the
  dispatcher's `child_workflow_mode()`, because nothing here spawns anything. The value is
  stored verbatim on the parent — downgrading on write would leave the dispatcher nothing to
  gate on and make the mode behave as plain `auto`.

  `manual` remains invalid and always has been, despite `run-steward.sh` having accepted it
  since day one. That launcher now rejects it too.

### Notes
- `VALID_TRANSITIONS` is unchanged and asserted so. `completed` from `submitted` is legal
  for the new *creation* path and remains illegal as an agent move — the self-terminal write
  is not a back door into `update_task`.
- The dispatcher (`host-forge/scripts`) now carries a copy of this module's vocabulary and a
  CI check asserting the two literal sets are equal, closing the drift class in vikunja#324
  rather than adding a second instance of it. A vocabulary change here will turn that
  repository's pipeline red until its copy is updated. That is the alarm, not a malfunction.

## [0.8.2] - 2026-08-16

### Fixed
- **The operator identity was spelled independently in three places** (2026-08-16 audit,
  LOW). `queue.OPERATOR_ACTOR`, `server.OPERATOR_ACTOR`, and `auth.RESERVED_IDENTITIES`
  each held their own `"operator"` literal with nothing tying them together.

  Not exploitable as shipped — every caller pins or enforces correctly — but drift would
  raise neither an import error nor a type error, and fails silently in *both* directions:
  strip the HTTP control routes of the exemption every ownership check grants them, or let
  a token be minted for the very identity those checks exempt.

  `src/tools/queue.py` is now the single source of truth; `server.py` and `auth.py` import
  it. The audit suggested `auth.py` as the home — it lives in `queue.py` instead because
  that module is the domain layer and depends only on the standard library plus yaml, while
  `auth.py` pulls in fastmcp; homing it there would make the queue logic transitively
  depend on a server framework for a string. `queue → auth → server` has no cycle.

  The audit found two of the three sites. `RESERVED_IDENTITIES` was the third, and
  arguably the most coupled: it is what guarantees no agent token can carry the operator
  name, which is the assumption `require_operator_surface` rests on.

  Guarded by a **source-level** regression test. The obvious runtime check
  (`server.OPERATOR_ACTOR is queue.OPERATOR_ACTOR`) is vacuous — CPython interns
  identifier-like literals, so two separately-compiled `= "operator"` assignments are the
  same object and `is` passes. Verified rather than assumed; the test reads the files, and
  was confirmed to fail when a duplicate literal is reintroduced.

## [0.8.1] - 2026-08-16

### Fixed
- **`list_tasks` hid open work once it passed its TTL** (vikunja#395). The TTL filter
  exempted only `parked`, so `submitted`, `approved`, `pending-approval`, `in-progress`
  and `routing-failed` tasks silently disappeared from every listing after `ttl_days`
  while still sitting on disk waiting for someone.

  That is not a stale-item guard, it is a blind spot, and it had already cost something
  measurable: a queue sweep found **17** stranded tasks after this tool reported 13 — the
  four oldest had aged out of the listing used to count them.

  All non-terminal statuses are now exempt. Terminal records still age out of the default
  view, because the original reasoning holds for finished work: nothing that is still
  someone's responsibility should be hidden by a clock, and an agent handed a stale open
  task can judge it, whereas nobody can act on a task they cannot see.

- **The auto-close note now carries the return task's summary.** The submit-time auto-close
  always wins the race against the answering agent's own explicit close — it fires during
  `submit_task` of the return task, which necessarily precedes that call — so its note is
  what the history actually records and the agent's own wording never lands. It read
  `auto-closed: return task <uuid> submitted`, which says a reply happened but not what it
  said. It now appends the return task's summary, so the trail records the outcome.

### Changed
- Two tests retargeted rather than deleted, since TTL filtering still exists for terminal
  tasks. `test_list_excludes_expired_tasks` asserted the exact behaviour vikunja#395 calls
  a bug; it becomes `test_list_excludes_expired_terminal_tasks`. The
  "unparked, it expires out of the listing" assertion in `test_parked_task_survives_its_ttl`
  is dropped — every non-terminal status is exempt now, so the parked exemption is subsumed
  by the general rule. The test remains as a regression guard on parked specifically, which
  predates the general rule and should survive any future narrowing of it.

## [0.8.0] - 2026-08-16

### Added
- **`actor` is now derived from the bearer token instead of taken from the caller.** v0.7.0
  authenticated the caller; this binds identity to that authentication. A mismatched
  `actor` is refused rather than silently corrected — passing another agent's name is a
  bug worth surfacing, and quietly rewriting it would hide it. Omitting `actor` is fine
  and fills it in from the token.

  This covers `source_agent` on `submit_task`, which is an identity claim rather than a
  label: the submit-time auto-close decides whether to fire from `source_agent` /
  `target_agent`, so binding only the `actor` arguments would have left a route to
  terminally closing another agent's task without ever calling `update_task`. Terminal
  statuses are immutable, so that is not a recoverable mistake.

- **An ownership rule for `park_task` / `unpark_task`** — the task's `target_agent` or the
  operator. Park is "not now, but don't lose this" about your own queue, not a lever over
  someone else's.

- **`POST /tasks/{id}/update` — the audited operator sweep.** Closing the MCP path closed
  the *dishonest* way to tidy up another agent's stranded task (pass their name as
  `actor`; 17 were swept that way in the release before this one, honestly annotated, and
  only possible because `actor` was a free string). Nothing else reached it —
  `set_task_status` cannot make terminal transitions and the `update_task` tool now
  demands the resolved identity — so without a replacement every future stray would need
  the operator by hand.

  Pass `on_behalf_of` naming the agent whose task it is. It is verified against the task's
  real `target_agent` (a mismatch is a 400) and **both** names are written to history:
  `actor: operator` alongside `on_behalf_of: developer`. A sweep should read as a sweep
  years later, not as the agent having quietly closed its own work.

- **An adversarial test suite** (`tests/test_adversarial.py`) — agent A attempting to act
  on agent B's task by every route available to it: spoofed `actor`, asserted `operator`,
  own identity on someone else's task, spoofed `source_agent`, the auto-close path,
  `set_task_status` override, `cancel_task`, and `park_task`. Each must fail, and the
  honest paths are asserted alongside them so the model cannot be made strict by making it
  wrong.

### Changed
- **`set_task_status` and `cancel_task` are operator-only** and refuse any authenticated
  agent identity, pointing the caller at the control routes. `set_task_status` because its
  `allow_override` path moves a task between any two non-terminal statuses — how a task
  gets walked around a transition rule instead of satisfying it. `cancel_task` because it
  is a terminal, irreversible judgement about someone else's work; an agent abandoning its
  own task marks it `failed` with a reason.
- **`actor` is pinned to `operator` on all six control-route mutations** rather than
  defaulted via `body.get("actor", "operator")`. The default was correct in practice, but
  it made the operator identity something a caller inherited by omission rather than
  something anyone chose.

### Fixed
- Two tests were retargeted rather than deleted, since the behaviour they covered moved
  rather than disappeared. `test_amend_target_agent_rejected_400` asserted a 400 from the
  handler's authorization rule via HTTP; with the actor pinned, the body's actor never
  reaches the handler and that scenario is no longer expressible over HTTP. It now asserts
  the stronger property at that layer — a caller cannot choose an identity there at all.
  The original rule remains covered at `test_queue.py::test_amend_target_agent_rejected`.

### Notes
- The containment is bounded and worth stating plainly: this contains a *mistaken or
  prompt-injected* agent acting through its own tool surface. It is not a boundary against
  an agent that goes looking for credentials, since the control-route shared secret is
  readable wherever agents run as the user that owns it. That is tracked separately and
  needs per-agent OS users or a credential broker, not a change here.

## [0.7.0] - 2026-08-16

### Added
- **Bearer token authentication on the MCP tool path.** The transport had none. Only the
  seven HTTP *control* routes were gated; a comment in `server.py` referred to "the MCP
  auth middleware", but no auth provider was ever configured on
  `mcp.run(transport="streamable-http", ...)`.

  An unauthenticated `initialize` to `/mcp` returned HTTP 200 with an `mcp-session-id`
  issued — no bearer token, no shared secret. The port is published *and* the container
  joins a shared Docker network, so this was reachable from well beyond the local host.
  Any caller could invoke any tool while asserting any `actor`, including `operator`,
  which every ownership check explicitly exempts. `completed_by` and `history[].actor`
  were therefore claims rather than evidence, and the v0.5.0 `update_task` ownership
  check was advisory. (vikunja#387)

  Each agent now gets a distinct token via `TASK_QUEUE_TOKEN_<AGENT>`, so the token both
  authenticates the caller and identifies it. There is no separate identity header on
  purpose: an agent holding a token can set any header it likes on a direct request, so a
  header-derived identity would be a weaker second channel competing with the
  token-derived one.

  The configuration fails closed in every direction it can be got wrong. The HTTP
  transport refuses to start with no tokens at all; `load_agent_tokens` refuses an empty
  value, a token under 16 characters, a token shared between two agents (which would
  collapse in the identity map and mis-attribute both), and a token minted for the
  reserved `operator` identity.

### Changed
- The control routes keep `TASK_QUEUE_API_SECRET` as their only gate and are deliberately
  outside the new bearer auth — `custom_route` handlers bypass the transport's auth
  provider, and these routes are the operator surface. The CloudCLI plugin and Matrix bot
  need no changes. The stale comment claiming these routes sat outside an MCP auth
  middleware that did not exist has been corrected.
- README trust model rewritten. It previously argued loopback was a sufficient boundary
  and described the MCP endpoint as "limited to LAN/loopback"; both were wrong.

### Notes
- `actor` is still a caller-supplied parameter. This release authenticates the caller but
  does not yet derive `actor` from the authenticated identity; until it does, the
  ownership checks remain integrity controls over a self-asserted string.
- **Cutover is ordered.** Callers must hold their token *before* the server starts
  demanding one: provision the per-agent tokens and roll out the client config first,
  then restart this server. The reverse order locks every caller out at once.

## [0.6.1] - 2026-08-16

### Fixed
- **The auto-close fired on forward requests, not just returns — and closed a live
  in-flight build task within an hour of v0.6.0 shipping.**

  `originating_task_id` is overloaded. On a return task it means "this answers that
  request". On a *forward* request it means "inherit workflow_mode from this parent", and
  `shared-build-pre-audit` Step 4 has always told the build agent to pass its own build task
  when filing an audit request, for exactly that reason.

  v0.6.0 checked only `parent.target_agent == source_agent`, which cannot tell those apart:
  the build task targets `developer` and `developer` is the submitter. So the first audit
  request filed after the release auto-closed the build it belonged to. Terminal tasks are
  immutable, so the task could not be reopened.

  The auto-close now requires the full **return shape** — both halves:

  ```
  parent.target_agent == new.source_agent    # I did the parent's work
  parent.source_agent == new.target_agent    # and I am answering the asker
  ```

  A genuine return is symmetric (audit task `developer→security`, return
  `security→developer`). A forward request is not (build task `research→developer`, request
  `developer→security` — `research != security`). The forward case is now logged at info
  and skipped.

  Strictly narrower than v0.6.0; it cannot newly close anything that was previously safe.
  Two regression tests, both verified red against the v0.6.0 source.

## [0.6.0] - 2026-08-16

The theme: the agent that does the work should be the agent that closes the record of it.
`update_task`'s v0.5.0 ownership check made that the rule; nothing made it reachable.
14 audit-request tasks had accumulated at `approved` between 2026-07-19 and 2026-08-15,
each one a finished audit nobody could close. vikunja#382.

### Added
- **Auto-close on return-task submission.** `submit_task` with an `originating_task_id`
  now closes that parent, when — and only when — the parent exists, is unarchived, is at
  `approved` or `in-progress`, and **targets the submitting agent**. Submitting the return
  task *is* closing the request. The response carries `auto_closed_task_id` when it fires.

  `parent.target_agent == source_agent` is the whole bound on this feature, and it is
  checked explicitly rather than deferring to `update_task_handler`'s ownership check —
  that one also admits `operator`, so a caller submitting as `source_agent="operator"`
  would otherwise be able to close anybody's task.

  The eligible-source set is a literal `{"approved", "in-progress"}`, deliberately narrower
  than "any non-terminal": `parked` is an operator's deliberate pause, `submitted` and
  `pending-approval` have not been approved yet, and `routing-failed` is still being retried
  by the dispatcher. An `approved` parent is walked through `in-progress` first, so its
  history reads as claimed-then-closed rather than teleported.

  It is a fail-safe, not the primary path — agents still close their own tasks explicitly.
  Any failure inside it is logged at warning level and the submit returns normally.
- **Three task types: `docs`, `ticket_audit`, `ticket_audit_complete`.** All three were
  already documented in agent `CLAUDE.md` files and being called; every such `submit_task`
  failed validation here. `docs` is the writer's work-list type, introduced when
  `doc-update-queue.jsonl` was retired in favour of the queue.

### Changed
- **`list_tasks` rejects an unrecognised `status` instead of returning `[]`.** It used to
  accept anything and filter on it, which is how `writer/CLAUDE.md`'s
  `list_tasks(status="pending")` sweep — `pending` has never been a status here — returned
  an empty list for months, indistinguishable from "no work for you". An empty list is a
  legitimate answer to a well-formed question, so the only way to tell a typo apart from an
  empty queue is to refuse the typo. Raises `ValueError`; FastMCP surfaces the message and
  the valid vocabulary verbatim to the caller. Whitespace and a trailing comma are still
  tolerated.

  **Breaking for any caller passing a status outside `VALID_STATUSES`** — such a caller was
  already receiving nothing, so the change is from silent-empty to loud-error, not from
  working to broken.

## [0.5.0] - 2026-08-11

### Security
- **`update_task` ownership check.** `update_task_handler` now rejects any actor that is
  neither the task's `target_agent` nor `operator`. Previously any agent could transition
  any task, including one an operator had explicitly `parked` — closing an accepted-LOW
  finding from the `task-queue-park-amend-2026-08` audit. vikunja#325.
- **`VALID_TRANSITIONS["failed"]` is now an explicit literal set**, not derived from
  `NON_TERMINAL_STATUSES`. The derived form is how `parked` silently became a valid `failed`
  source when it was added — a future status addition can no longer widen this set without
  an explicit code change.

### Added
- **`routing-failed` admitted to `VALID_STATUSES`.** The dispatcher has always written this
  status on a failed dispatch attempt; it was never in the server's vocabulary, so an
  operator had no direct way to cancel or park a task stuck there — only the out-of-vocabulary
  repair path, with `allow_override=True` and a note. `routing-failed` is now a normal
  non-terminal status, reachable via the standard `cancelled` and `parked` operator
  transitions. It is deliberately **not** added to `VALID_TRANSITIONS["failed"]` — an agent
  must not be able to terminally fail a task the dispatcher is still retrying. vikunja#324.

## [0.4.0] - 2026-08-02

### Added
- **`parked` status** — pause a task without losing sight of it. Non-terminal, operator-only,
  reversible. New `park_task` / `unpark_task` tools and `POST /tasks/{id}/{park,unpark}`
  control routes. The prior status is recorded in `parked_from` and cleared on unpark, so
  `unpark_task` restores it without the caller having to know it; pass an explicit `status`
  to override, or to unpark a task that carries no marker.
- **Parked tasks are exempt from the TTL filter** in `list_tasks`. Parking is a deliberate
  bookmark — a parked task silently expiring out of the listing would defeat the point.
- **`amend_task`** — append-only corrections for queued tasks. Amendments accumulate under
  `payload.amendments` as `{timestamp, actor, reason, text}`; `payload.description` is never
  mutated. Permitted on any non-terminal task including `in-progress`, where the response
  sets `agent_may_have_started`. Only the task's `source_agent` or `operator` may amend —
  the target agent is rejected, so an agent cannot rewrite the instructions it was handed.
  Bounded at 10 amendments and 4096 chars each. Control route `POST /tasks/{id}/amend`.
- **`GET /queue/summary`** — counts by status across the active queue, behind the same
  shared-secret gate as the mutation routes. Statuses outside `VALID_STATUSES` are bucketed
  under `unknown` rather than dropped, so records from other direct-YAML writers stay visible.
- **Repair path for out-of-vocabulary statuses.** `set_task_status` now accepts a transition
  out of a status it does not recognise, given `allow_override=True` and a non-empty note.
  Two tasks on disk carried `complete` (not `completed`), written direct-to-YAML in May, and
  were unreachable by every mutation path — no tool could move them. The history entry
  records `repaired_from`. Only ever moves *out of* an invalid status; the target must be valid.

### Removed
- **`quarantine_task` / `restore_task`**, the `quarantine/` subdirectory, the
  `include_quarantined` loader parameter, and the `POST /tasks/{id}/{quarantine,restore}`
  routes. Superseded by `parked`. Quarantine moved a task's YAML into a subdirectory that no
  reader listed, so a quarantined task vanished from the only interface that showed it — and
  the confirm dialog promised a restore the UI never implemented. Making park a *status*
  dissolves that problem instead of requiring a second feature to patch it. Removed with no
  migration or compat shim: the mechanism was never used, `quarantine/` never existed on
  disk, no task ever carried `status: quarantined`, and no agent manifest granted either tool.
- **`alert_state`** is no longer initialised on task creation. The emitter was removed in
  July and nothing has read the block since. Existing task files keep theirs — the field is
  inert, and rewriting hundreds of YAMLs to strip a no-op buys nothing. This is deliberate,
  not an oversight; mutations preserve the residual block rather than silently dropping it.

### Fixed
- **`build-backend` was invalid.** `pyproject.toml` declared
  `setuptools.backends.legacy:build`, which is not a real backend, so both
  `pip install -e .` and `pip install .` failed with `BackendUnavailable` — including the
  `pip install -e ".[dev]"` that `AGENTS.md` documents as the test setup. Runtime was never
  affected (the image installs from `requirements.txt`), which is precisely why it went
  unnoticed: CI installed from `requirements.txt` too, so nothing ever built the package.
- README documented a **weaker port bind than production runs** — the compose example
  published `8485:8485` (all interfaces) while the same document's Security section states
  the port is loopback-limited and that any process with loopback access can mutate the queue
  without the secret. Copying it verbatim exposed an unauthenticated mutation endpoint to the
  LAN. Now `127.0.0.1:8485:8485`, with the reason stated inline.

### Changed
- CI installs via `pip install -e ".[dev]"` instead of `requirements.txt`, so packaging
  breakage fails CI in future. Python matrix narrowed to 3.11/3.12/3.13 and
  `requires-python` raised to `>=3.11`, aligning CI, `pyproject.toml`, the Dockerfile (3.12)
  and the fleet standard, which previously disagreed with each other three ways.
- Pinned `target-version = "py311"` for ruff and added the standard `tests/**` per-file
  ignores, closing the fleet ruff drift. This surfaced `UP017` (`datetime.UTC`), now applied.
- README sanitized for a public audience: hardcoded home paths, host-specific env-file
  locations and network names genericized. Documented the `parked`, `amend_task`, repair-path
  and `/queue/summary` behaviour, and added `amend_task` to the trust-model tool list — it is
  a new operator-mutating tool on the same unauthenticated loopback transport, and its
  source-agent check is an integrity control over a self-asserted actor, not authentication.

### Security
- Audited before merge (`task-queue-park-amend-2026-08`): **PASS — 0 Critical/High/Medium,
  2 Low, 10 Info**. Both Low findings confirmed and closed risks identified during the build
  rather than surfacing new ones, and neither required a code change. Both are now recorded
  as `SECURITY[accepted]` markers in `src/tools/queue.py`:
  - `unpark_task_handler` resolves its target status from a read taken outside the write
    lock. An illegal transition still cannot land — `set_task_status_handler` re-reads and
    re-validates under the lock — so the residual race is a redundant-but-valid transition
    plus a duplicate history entry, not a state-integrity bypass.
  - `parked` joining the derived `NON_TERMINAL_STATUSES` set automatically admitted it as a
    source for `update_task`'s `failed` transition, so an agent can fail a task the operator
    parked. The underlying gap — `update_task_handler` has no `target_agent` ownership check
    at all — is pre-existing. Tracked in vikunja#325.
- The `amend_task` authorization model was reviewed explicitly and confirmed sound: it is an
  integrity control over a self-asserted actor, not an authentication boundary, consistent
  with this server's documented unauthenticated-loopback trust model.

### Tests
- 122 tests, 91.9% coverage. New: park from each non-terminal status, park rejected from
  terminal, park unreachable via `update_task`, parked-past-TTL still listed, unpark
  round-trip and explicit-status unpark, unpark without a marker, parked task still
  cancellable; `amend_task` authorization (source accepted, operator accepted, target
  rejected, unrelated agent rejected), append-not-replace, both bounds, adversarial YAML in
  amendment text, terminal/archived rejection; repair path with and without override/note,
  `routing-failed` repair, and rejection of an invalid repair *target*; `/queue/summary`
  including the `unknown` bucket; and 404s proving the retired quarantine routes are gone.

## [0.3.1] - 2026-07-20

### Changed
- `set_task_status`'s rejection error now points at `update_task` when the
  rejected `(current → target)` transition is one `update_task` accepts
  (`approved→in-progress`, `in-progress→completed`, or `→failed` from any
  non-terminal). `set_task_status` is operator-only and structurally cannot
  reach terminal statuses even with `allow_override`; the forward
  `in-progress→completed` path lives on `update_task`. Message-only — no change
  to `VALID_TRANSITIONS`/`OPERATOR_TRANSITIONS` semantics.

## [0.3.0] - 2026-06-25

### Added
- Task-dismissal lifecycle: `cancelled` terminal status; `set_task_status` (operator transitions — approve, cancel, or advance a missed task via an audited `allow_override`); `cancel_task`; `quarantine_task` / `restore_task` (move a task's YAML to/from `quarantine/`, recoverable, no hard-delete). Four new MCP tools.
- Shared-secret HTTP control API mounted as FastMCP custom routes on the existing port 8485: `POST /tasks/{id}/{approve,cancel,status,quarantine,restore}`. Delegates to the lifecycle handlers (transition validation + `fcntl` locking + atomic writes), gated by an `X-Task-Queue-Secret` header (constant-time compare, fails closed). The single validated mutation path for the CloudCLI plugin and Matrix bot — ends the prior three-writer divergence.
- `workflow_mode` field on task schema (`semi-auto` | `auto`, default `semi-auto`). Controls whether the dispatcher auto-launches the target agent headlessly (`auto`) or queues for operator pickup with a Matrix room notification (`semi-auto`).
- `VALID_WORKFLOW_MODES` constant; `workflow_mode` validated at submission, stored as top-level task field, returned by `get_task` and `list_tasks`.

### Changed
- `get_task` now also resolves quarantined tasks; `list_tasks` excludes them (mirrors `archive/`).
- Baseline repo polish: ruff lint + format config, coverage gate (`fail_under = 80`), CI actions SHA-pinned with `ruff check` / `ruff format --check` / `pytest --cov` steps, README badges and docs.

### Security
- Control-API secret comparison uses byte operands, so a non-ASCII `X-Task-Queue-Secret` header yields a clean 401 instead of a 500 (audit L-02).
- Documented the loopback trust model in the README — the shared secret gates only the cross-process HTTP control routes; the operator-mutating MCP tools remain reachable via the unauthenticated loopback `/mcp/` endpoint by design (audit L-01).

### Tests
- Full coverage of the lifecycle handlers, the previously-untested `server.py` tool wiring, and the control API (including the secret gate: missing / wrong / non-ASCII / unconfigured → 401). 82 tests, 90.7% coverage.

## [0.2.0] - 2026-05-28

### Added
- `VALID_TASK_TYPES` constant defining the allowed task type values: `build`, `deploy`, `fix`, `research`, `review`, `audit`, `notify`.
- Validation of `task_type` in `submit_task_handler` — returns an error dict for unknown types.
- Blank-string guards for `source_agent`, `target_agent`, and `summary` at submission time.
- 8 new tests covering validation edge cases: blank fields, invalid task_type, all valid task types, archived task update, output=None preservation, TTL boundary values.

### Fixed
- `update_task_handler` now searches the archive directory — previously returned "not found" for archived tasks; now returns a clear "task is archived" error.
