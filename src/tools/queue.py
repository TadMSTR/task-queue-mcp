import fcntl
import glob
import hashlib
import logging
import os
import re
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import yaml
from pydantic_core import to_jsonable_python

from src.tools import events

logger = logging.getLogger(__name__)

VALID_RISK_LEVELS = {"low", "medium", "high"}
VALID_STATUSES = {
    "submitted",
    "approved",
    "pending-approval",
    "in-progress",
    "parked",
    "routing-failed",
    "completed",
    "failed",
    "cancelled",
}
VALID_PRIORITIES = {"normal", "high", "urgent"}
# `docs` is the writer's work-list type, introduced when doc-update-queue.jsonl was retired
# (task-queue-lifecycle-and-doc-queue-2026-08 Phase 5). `ticket_audit` and
# `ticket_audit_complete` were already documented in research's and security's CLAUDE.md and
# in the vikunja ticket-audit workflow — every such submit_task call failed validation here
# until they were added.
VALID_TASK_TYPES = {
    "build",
    "deploy",
    "fix",
    "research",
    "review",
    "audit",
    "notify",
    "docs",
    "ticket_audit",
    "ticket_audit_complete",
    "pre_audit",
    "fixcheck",
}
# `manual-then-auto` gates only its OWN leg: the dispatcher queues it for operator pickup
# exactly like `semi-auto`, but every task spawned by the resulting session inherits `auto`.
# It answers a different question from the other two — those describe how this task starts,
# this one describes the shape of the chain hanging off it. Added by
# task-queue-headless-chain-2026-08 (vikunja#533) because an operator's `semi-auto` start
# pinned every downstream handoff to `semi-auto` too, which is how four security→steward
# return tasks sat unactioned from 2026-08-18.
#
# The downgrade itself lives in the dispatcher (`child_workflow_mode()`), not here — this
# module never spawns anything. What this set does is make the value expressible at all.
VALID_WORKFLOW_MODES = {"semi-auto", "auto", "manual-then-auto"}

# Task types that are self-terminal: recorded and closed by `submit_task`, never launched,
# never queued for anyone. A `notify` task carries a result somebody may want to read, not
# work anybody has to do. (vikunja#507)
#
# SECURITY: this bypasses the approval path by design, so the bound that matters is that a
# `notify` task must never be able to carry an instruction an agent would act on. Two things
# hold that line: `requires_approval` is forced False (there is nothing left to approve once
# the task is already terminal, so honouring it would only produce an unreachable state),
# and the task is never `approved`, so it cannot appear in the `list_tasks(status="approved")`
# sweep every agent uses as its work list. Note it IS still visible to an unfiltered
# `list_tasks` until its TTL expires — terminal records age out on the clock, they are not
# excluded by status — which is the intent: readable, not assignable.
#
# Converting an ACTIONABLE return task to `notify` would therefore silently drop real work.
# See CHANGELOG for the one call site that was converted and the three that deliberately
# were not.
SELF_TERMINAL_TASK_TYPES = {"notify"}

TERMINAL_STATUSES = {"completed", "failed", "cancelled"}
NON_TERMINAL_STATUSES = VALID_STATUSES - TERMINAL_STATUSES

# Valid source statuses for each target transition in update_task (agent-facing, strict).
# NB: `cancelled` is operator-only and is NOT reachable here — agents cannot cancel.
#
# SECURITY[fixed]: `failed` used to be defined in terms of NON_TERMINAL_STATUSES, so adding
# `parked` to the vocabulary silently admitted it here — an agent that could still see a
# parked task via list_tasks could mark it `failed`, terminally ending a task the operator
# deliberately paused. Closed 2026-08-11 two ways: this set is now a literal (a future status
# addition can no longer silently widen it) and update_task_handler gained a target_agent
# ownership check, closing the class rather than just the parked-specific case.
# `routing-failed` is deliberately absent — an agent must not be able to terminally fail a
# task the dispatcher is still retrying. See vikunja#325 (task-queue-park-amend-2026-08 audit,
# originally accepted LOW, now fixed) and vikunja#324 (routing-failed vocabulary).
VALID_TRANSITIONS: dict[str, set[str]] = {
    "in-progress": {"approved"},  # agents must not claim unapproved tasks
    "completed": {"in-progress"},
    "failed": {"submitted", "pending-approval", "approved", "in-progress"},
}

# Operator-facing transitions (set_task_status). Broader than the agent-facing path but
# still audited and bounded. Standard moves below; `allow_override=True` additionally
# permits any non-terminal → any non-terminal (the "advance a missed task" feature).
# Terminal tasks are always immutable, even for operators.
OPERATOR_TRANSITIONS: dict[str, set[str]] = {
    "approved": {"submitted", "pending-approval"},
    "cancelled": NON_TERMINAL_STATUSES,  # any non-terminal task may be cancelled
    "parked": NON_TERMINAL_STATUSES - {"parked"},  # park any non-terminal task
}

# Set when a task is parked, recording the status to return to on unpark. Unparking is a
# non-terminal → non-terminal move, so it goes through the audited allow_override path.
PARKED_FROM_KEY = "parked_from"

# Statuses an agent may not park its own task from. Park + unpark is the only agent-held
# non-terminal → non-terminal move, so it must not be a way across the approval gate:
# nothing legitimate needs an agent to pause work it has not been cleared to start, and
# `routing-failed` belongs to the dispatcher's retry loop. The operator may still park from
# any non-terminal status. Unparking is the other half — an agent may only restore the
# recorded `parked_from`, never choose a target (F-01, research-task-pickup-2026-10-p1-
# manifest-grant audit; vikunja#1135).
AGENT_PARK_REFUSED_FROM = {"submitted", "pending-approval", "routing-failed"}

# Statuses the submit-time auto-close (_auto_close_originating_task) may fire from.
# Deliberately narrower than "any non-terminal": `completed` is only reachable from
# `in-progress`, and each remaining non-terminal status is one the auto-close must not
# sweep — `parked` is a deliberate operator pause that closing would defeat,
# `submitted`/`pending-approval` have not been approved yet, and `routing-failed` is still
# being retried by the dispatcher.
AUTO_CLOSE_FROM_STATUSES = {"approved", "in-progress"}

# amend_task bounds. More than one or two amendments on a task is a signal to cancel and
# re-queue rather than accrete — these are a backstop, not a budget.
MAX_AMENDMENTS = 10
MAX_AMENDMENT_CHARS = 4096

# Only the agent that queued the task, or the operator, may amend it. The *target* agent
# must not be able to rewrite the instructions it was handed — the same trust boundary
# that already makes `cancelled` operator-only.
#
# THE SINGLE SOURCE OF TRUTH for the operator identity. server.py and auth.py import it
# from here; do not re-spell the literal in either. Every ownership check in this file
# reads `actor != owner and actor != OPERATOR_ACTOR`, and auth.py refuses to mint a token
# for this name — which is the assumption require_operator_surface rests on. Three
# independent spellings of one string, any of which could drift without an import error or
# a type error, and the failure is silent in both directions: strip the HTTP control routes
# of their exemption, or let a token be minted for an identity the handlers still exempt.
# (audit 2026-08-16, LOW)
#
# It lives here rather than in auth.py, which was the audit's suggestion, because this
# module is the domain layer and depends only on the standard library plus yaml. auth.py
# pulls in fastmcp, and homing the constant there would make the queue logic transitively
# depend on a server framework for a string. queue -> auth -> server has no cycle.
OPERATOR_ACTOR = "operator"

# ---------------------------------------------------------------------------
# Where a record lives
# ---------------------------------------------------------------------------
#
# The queue is three directories, not one. Until now only two of them were reachable:
# `get_task` searched the root then `archive/`, `list_tasks` searched the root, and
# `/queue/summary` counted the root. `dead-letters/` — written by the dispatcher when a
# task exhausts its routing retries — was addressable by no tool at all. Seventeen tasks
# accumulated there between 2026-05-29 and 2026-07-25, every one of them a security audit
# request, all seventeen carrying the identical `failed_reason`, and the only notice any of
# them ever got was a single Matrix message at the moment it was dropped.
# A failure path nothing can enumerate is a failure path nobody checks. (vikunja#557)
#
# The directory names are the dispatcher's — task_dispatcher.cli.DEAD_LETTER_DIR and
# ARCHIVE_DIR — and this module is the reader of what that writer produces.
#
# THESE TWO LITERALS ARE AN UNGATED CROSS-REPO CONTRACT. `task-dispatcher` owns
# `DEAD_LETTER_DIR = TASK_QUEUE_DIR / "dead-letters"`; this module now names the same string
# on the reader side. They are byte-identical today (verified), and nothing checks that they
# stay so. If the writer's name ever changes without a matching change here, `get_task` and
# `list_tasks` silently stop finding new dead letters — which is precisely the failure this
# build exists to end, recurring one layer down.
#
# Deliberately NOT gated in Phase 1: task-dispatcher is outside this phase's file set, and a
# gate needs the machinery Phase 5 is already building for the agent-bus vocabulary. Fold it
# in there. (audit 2026-08-29/agent-workflow-interop-2026-08-phase1, INFO, no action for
# Phase 1; parent plan's shared contract #1 — "task-queue YAML schema, gate: none".)
ARCHIVE_DIRNAME = "archive"
DEAD_LETTER_DIRNAME = "dead-letters"

LOCATION_QUEUE = "queue"
LOCATION_ARCHIVE = "archive"
LOCATION_DEAD_LETTER = "dead-letters"

# Surfaced on every record `list_tasks` and `get_task` return, as `queue_location`. A
# caller must be able to tell a dead-lettered record from a live one without inspecting
# file paths — which it cannot see anyway, since `_path` is stripped on the way out.
QUEUE_LOCATION_KEY = "queue_location"

# build_name: the dispatcher's own audit build-name charset (task_dispatcher.cli,
# launch_security_audit: `[a-zA-Z0-9_\-]+`), so a name accepted here is one the dispatcher
# would also accept — no dots, no slashes. The 128 cap is this server's: the name ends up
# in event metadata, and agent-bus caps that.
_BUILD_NAME_RE = re.compile(r"[a-zA-Z0-9_\-]{1,128}")
# ttl_days has a ceiling because _matching_tasks adds it to `created` for every terminal
# record before any filter runs: one value past ~2.9 million days overflowed datetime and
# made every list_tasks raise (code-review 7df67658ab479588). A year is well past the
# longest TTL any caller uses.
TTL_DAYS_MAX = 365
AUDIT_ROUND_MIN = 1
# task-dispatcher's FIXER_AUDIT_ROUND_MAX must equal this; its
# tests/test_task_queue_vocabulary.py compares the two against this repo's main.
AUDIT_ROUND_MAX = 20
# The audit types, which may carry or inherit a round. pre_audit is the one other type
# with a round, and it must carry one (_pre_audit_error); no other type may.
AUDIT_TASK_TYPES = {"audit", "ticket_audit"}

# `pre_audit` is a fixer task: a build agent queues it to itself after a build, and the
# dispatcher launches a fresh session of that agent on the handoff file
# `fixer-handoffs/<build_name>/r<audit_round>-h<handoff_seq>.md`. Every field the
# dispatcher builds that path from is required and bounded here, and the dispatcher checks
# them again, because a queue file can be written without going through submit_task.
#
# SECURITY: source == target is enforced after `bind_actor`, which ties source_agent to the
# caller's bearer token, so an agent can queue a fixer of itself only. That holds against
# mistakes and cross-agent prompt injection. It does not hold against a process running as
# the same uid that reads another agent's token from its .env: every agent except steward
# runs as ted (agent isolation, vikunja #1193 (id 1276)).
PRE_AUDIT_TASK_TYPE = "pre_audit"
# The build agents. task-dispatcher keeps its own FIXER_AGENTS (a separate repo, no shared
# import); its tests/test_task_queue_vocabulary.py fails CI if the two sets differ.
# SECURITY[accepted]: two definitions of one privileged set, not one shared import (HA-22).
# A drift fails closed both ways: an agent only the dispatcher lists can't get a pre_audit
# submitted here, and one only listed here is refused by the dispatcher's launcher. Ted,
# 2026-11-02 (pre-audit, audit-fixer-2026-11-p2-fixer-autolaunch); accepted-risks.md.
FIXER_AGENTS = frozenset({"developer", "sysadmin", "fleet"})
# The h<k> in the handoff path: h0 plus two relays. This is the upstream copy, and both
# others are pinned to it by a CI gate that fetches this file from main and ast-parses
# this literal: task-dispatcher's FIXER_HANDOFF_SEQ_MAX (tests/test_task_queue_vocabulary.py)
# and host-forge/scripts pre-audit-gate.py's MAX_RELAYS_DEFAULT, the --max-relays default
# (scripts/tests/test_handoff_seq_parity.py). Keep it a plain int literal, or both fail.
HANDOFF_SEQ_MIN = 0
HANDOFF_SEQ_MAX = 2

# `fixcheck` is the code-review fix check of one repo (fixcheck-lane-2026-12 p2). The nightly
# sweep submits it as its own identity, keyed one per repo, and task-dispatcher holds it in
# `submitted` until the repo's verdict file reads READY, then starts developer headlessly. It
# is the one type a non-agent identity can have auto-launched into an agent session, so the
# shape is fixed here and the dispatcher checks every field again before it launches.
#
# SECURITY: the source check runs after `bind_actor`, so only the code-review-sweep token
# can submit one. The same-uid limit of pre_audit applies (#1193 (id 1276)).
FIXCHECK_TASK_TYPE = "fixcheck"
# task-dispatcher holds a copy of each of these four; its tests/test_task_queue_vocabulary.py
# fetches this file from main and fails CI on a mismatch. Keep them plain literals.
FIXCHECK_SOURCE = "code-review-sweep"
FIXCHECK_TARGET = "developer"
# A repo name as host-forge/scripts' code-review-ledger.py writes it (its REPO_RE). No dots,
# so `fixcheck-<repo>` is always a valid build_name.
FIXCHECK_REPO_PATTERN = "[a-z0-9][a-z0-9-]{0,99}"
# A successor task, after the first reached MAX_AMENDMENTS, takes the key
# `fixcheck:<repo>:<n>`, 2 <= n <= this, so the full task can't absorb it.
FIXCHECK_KEY_SEQ_MAX = 99
# The launched developer session hands its task's mode to every task it submits
# (FORGE_WORKFLOW_MODE). A fixcheck is the one launch a non-agent identity triggers, so it
# can't choose that mode: `auto` here would make the session's children headless.
FIXCHECK_WORKFLOW_MODE = "semi-auto"
_FIXCHECK_KEY_RE = re.compile(rf"fixcheck:({FIXCHECK_REPO_PATTERN})(?::([1-9][0-9]{{0,1}}))?")

# `audit_outcome` is the structured result security attaches to an audit's return
# (build-loop-autostart-2026-12 p1, #1736 (id 1819)). task-dispatcher reads it to decide
# whether the return starts the build agent without Ted or is held for him, so it is a
# launch input: only security may set it, only on a `build` return whose
# originating_task_id names an `audit` task. Before this the same numbers lived only in
# summary prose, which a reworded template breaks silently.
#
# SECURITY: the source check runs after `bind_actor`. The same-uid limit of pre_audit
# applies (#1193 (id 1276)): a direct writer of the queue directory can put any field on a
# record, which is why the dispatcher validates the field again and holds on anything
# malformed. operator_hold is free text that reaches a Matrix message; it is bounded and
# printable here and quoted and truncated there, and never reaches a launch prompt.
#
# task-dispatcher holds a copy of each of these five; its tests/test_task_queue_vocabulary.py
# fetches this file from main and fails CI on a mismatch. Keep them plain literals.
AUDIT_OUTCOME_SOURCE = "security"
AUDIT_OUTCOME_SEVERITIES = frozenset({"critical", "high", "medium", "low", "info", "none"})
OPERATOR_HOLD_MAX = 200
AUDIT_OUTCOME_KEYS = frozenset({"finding_count", "severity_max", "operator_hold"})
# Far above any real report; bounds the value that lands in event metadata.
FINDING_COUNT_MAX = 10000

# dedupe_key: a repeat submit from the same source to the same target with the same key is
# absorbed into the open, unclaimed task instead of creating another (repo-watch-2026-12 p1,
# #1680 (id 1763)). A producer that resubmits on every run, like the repo-watch poller, then
# keeps one waiting task per key however long it waits.
#
# SECURITY: the match is scoped by source_agent, which bind_actor ties to the bearer token.
# Without that, any identity could suppress another's task to a target by submitting its key
# first. Keep the scoping and DEDUPE_ABSORB_STATUSES exactly as they are: widening either is
# Ted's decision, not a refactor.
_DEDUPE_KEY_RE = re.compile(r"[a-z0-9][a-z0-9:._/-]{0,127}")
# Nobody has started these. Never `in-progress`: the claiming agent may already have read
# the state, so a new submit makes a new task and that one takes the later repeats. Never
# `routing-failed`: it belongs to the dispatcher's retry loop.
DEDUPE_ABSORB_STATUSES = frozenset({"submitted", "approved", "pending-approval", "parked"})
# Types whose lifecycle a merge would corrupt: a self-terminal record is finished on write,
# an audit is one round of one build, and a pre_audit names one handoff file.
DEDUPE_REFUSED_TASK_TYPES = frozenset(
    SELF_TERMINAL_TASK_TYPES | AUDIT_TASK_TYPES | {PRE_AUDIT_TASK_TYPE}
)
# The `dedupe.recent` ring: the last few absorbed submits, so a task that waits a year does
# not grow without bound. Each entry's text is capped like an amendment.
DEDUPE_RECENT_MAX = 5
# An absorb re-reads the record if it changed while being rewritten. The dispatcher writes
# queue files without .locks/, so this is the only guard against reverting its write.
_DEDUPE_WRITE_ATTEMPTS = 3
_PRIORITY_RANK = {"normal": 0, "high": 1, "urgent": 2}
# An absorb never loosens approval: a repeat whose risk_level ranks above the open task's, or
# that asks for approval the task was not submitted with or has already had, is not absorbed.
# The dispatcher decides approval once, on the submitted record, so text folded into an
# approved task would reach its agent without the approval the repeat asked for.
_RISK_RANK = {"low": 0, "medium": 1, "high": 2}
# The statuses at which a repeat asking for approval may still be absorbed: no approval has
# been given yet, so none is reused for the repeat. The approval notice and the operator panel
# don't show absorbed text, so the decision still to come does not review it either.
_AWAITING_APPROVAL = frozenset({"submitted", "pending-approval"})

# context_refs validation: enforce absolute paths (must start with '/').
# Trust model: we do not restrict to a specific prefix allowlist — consumers
# are responsible for validating that dereferenced paths are accessible and safe.
# This is the accepted trust model for internal agent-to-agent coordination.
_CONTEXT_REF_MIN_LEN = 2  # at minimum "/<char>"


# libyaml's C parser when PyYAML was built with it, the pure-Python one otherwise.
#
# `yaml.safe_load` never uses libyaml: it is hard-wired to the pure-Python SafeLoader
# whatever `yaml.__with_libyaml__` says. On the live queue (1563 files, 2026-09-30) that was
# 2.55 s per full parse against 0.23 s with CSafeLoader, and the two produced identical
# output for every file. Every HTTP read parses the whole queue, so this was most of the
# latency the CloudCLI tab saw after plugin v0.11.0 (vikunja#1003).
#
# The fallback keeps a PyYAML without libyaml working, slowly, rather than failing to
# import. CI asserts libyaml is present in the published image.
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
YAML_LOADER_NAME = _YAML_LOADER.__name__


def _load_task_file(path: str) -> dict | None:
    """Load a single YAML task file. Returns None on parse or type error."""
    try:
        with open(path) as f:
            # A safe loader either way: CSafeLoader and SafeLoader build plain types only.
            data = yaml.load(f, Loader=_YAML_LOADER)
        if isinstance(data, dict):
            return data
        return None
    except Exception as e:
        logger.warning("Skipping unparseable task file %s: %s", path, e)
        return None


def _load_dir(directory: str, location: str, into: list[dict]) -> None:
    """Load every *.yml in one queue directory, tagging each record with its location."""
    for path in glob.glob(os.path.join(directory, "*.yml")):
        if path.endswith(".tmp"):
            continue
        task = _load_task_file(path)
        if task is not None:
            task["_path"] = path
            task["_location"] = location
            into.append(task)


def _load_all_tasks(
    queue_dir: str,
    include_archived: bool = False,
    include_dead_letters: bool = False,
) -> list[dict]:
    """
    Load all *.yml task files from queue_dir, skipping .tmp files.

    Attaches _path and _location to each task dict for internal use; both are stripped
    before anything is returned to a caller or written back to disk.

    Both opt-ins default off, and dead letters are deliberately the stricter of the two:
    an archived record is finished work, but a dead letter is *unfinished* work that no
    longer has a route, and it must never land in the `list_tasks` sweep an agent uses as
    its work list. See list_tasks_handler.
    """
    tasks: list[dict] = []
    for directory, location in _queue_dirs(queue_dir, include_archived, include_dead_letters):
        _load_dir(directory, location, tasks)
    return tasks


def _queue_dirs(
    queue_dir: str, include_archived: bool, include_dead_letters: bool
) -> list[tuple[str, str]]:
    """(directory, location) pairs to search, in search order. Shared so _find_task
    and _load_all_tasks cannot disagree about which copy of an id wins."""
    dirs = [(queue_dir, LOCATION_QUEUE)]
    if include_archived:
        dirs.append((os.path.join(queue_dir, ARCHIVE_DIRNAME), LOCATION_ARCHIVE))
    if include_dead_letters:
        dirs.append((os.path.join(queue_dir, DEAD_LETTER_DIRNAME), LOCATION_DEAD_LETTER))
    return dirs


_ID_PREFIX_RE = re.compile(r"[0-9a-fA-F]{8}")


def _find_task(
    queue_dir: str,
    task_id: str,
    *,
    include_archived: bool = False,
    include_dead_letters: bool = False,
) -> dict | None:
    """
    The record whose id is task_id, with _path/_location attached, or None.

    Answers what `next(t for t in _load_all_tasks(...) if t["id"] == task_id)` would, with
    the same directories and opt-ins, without parsing the whole archive to find one record.

    Fast path: submit_task_handler names every file `<timestamp>-<id[:8]>.yml`, so only
    files carrying that suffix are parsed. The full id is compared, never the prefix:
    eight hex characters can collide.

    Fallback: the queue has other direct-YAML writers, and not all of them follow that
    naming. `archive/20260603-121702-856b868d.yml` holds id `741bf127-…`. So a fast-path
    miss is followed by the full scan, and None is only returned after it. Answering
    `not found` for a record on disk is the bug get_task_handler and DEAD_LETTER_REFUSAL
    were written to remove; a filename-only lookup would bring it back. A fallback hit is
    logged, so misnamed files are visible and can be counted.

    SECURITY[accepted]: one divergence from the full scan. If the same id existed twice,
    misnamed in an earlier directory and correctly named in a later one, the fast path
    returns the later copy, and a mutation would write to it. No agent-facing path creates
    a duplicate id: submit_task_handler mints a fresh uuid4 for every record, and there were
    none on 2026-09-30. Only an external direct-YAML writer could, and that class of writer
    already bypasses _task_lock. Closing it means a full scan of every earlier directory
    before the fast path moves on, which puts back the whole-queue parse this function
    exists to avoid. test_read_path pins the behaviour, so a change to it is deliberate.
    Audit: 2026-09-30/task-queue-read-perf-2026-09-p1-api-read-path (CR-02, Low).
    """
    return _find_in(_queue_dirs(queue_dir, include_archived, include_dead_letters), task_id)


def _find_in(dirs: list[tuple[str, str]], task_id: str) -> dict | None:
    """_find_task's search over an explicit (directory, location) list."""
    # Every caller validates task_id as a UUID first, but the id becomes part of a glob
    # pattern here, so the guard is co-located too: anything whose prefix is not 8 hex
    # characters skips the fast path and goes to the exact-match scan, which never builds
    # a path from it.
    prefix = task_id[:8]
    fast = _ID_PREFIX_RE.fullmatch(prefix) is not None
    for directory, location in dirs if fast else []:
        for path in glob.glob(os.path.join(glob.escape(directory), f"*-{prefix}.yml")):
            task = _load_task_file(path)
            if task is not None and task.get("id") == task_id:
                task["_path"] = path
                task["_location"] = location
                return task

    for directory, location in dirs:
        records: list[dict] = []
        _load_dir(directory, location, records)
        task = next((t for t in records if t.get("id") == task_id), None)
        if task is not None:
            logger.warning(
                "task %s found only by full scan, in %s/%s: filename does not end in -%s.yml",
                task_id,
                location,
                os.path.basename(task["_path"]),
                task_id[:8],
            )
            return task
    return None


def _is_internal_key(key: object) -> bool:
    # A hand-written record can carry a non-string key (YAML reads `1:`, `true:` and
    # `null:` as int, bool and None). str.startswith on one raised AttributeError, so one
    # such record failed every listing and every write to it. Only str keys are internal.
    return isinstance(key, str) and key.startswith("_")


def _public_task(task: dict) -> dict:
    """
    The caller-facing view of a loaded record: internal keys out, `queue_location` in.

    Every internal key is prefixed `_`, and this strips the whole class rather than
    naming them one at a time — the previous `k != "_path"` spelling would have leaked
    `_location` into every response the day it was added.
    """
    public = {k: v for k, v in task.items() if not _is_internal_key(k)}
    public[QUEUE_LOCATION_KEY] = task.get("_location", LOCATION_QUEUE)
    return public


def _public_tasks(tasks: list[dict]) -> list[dict]:
    """
    _public_task over a listing, per record: one that raises is skipped and logged.

    Each row is also encoded once here, the way the transports will encode the list, so a
    record that can't be (a YAML alias that refers to itself) drops out alone instead of
    failing the whole result when FastMCP or the HTTP route serialises it.
    """
    public = []
    for task in tasks:
        try:
            row = _public_task(task)
            to_jsonable_python(row, fallback=str)
            public.append(row)
        except Exception as exc:  # per-record guard: logged, not swallowed
            logger.warning(
                "Skipping task file %s in list_tasks: %s",
                str(task.get("_path"))[-128:],
                type(exc).__name__,
            )
    return public


# Recorded on history entries written through the HTTP control routes: which client made
# the change. `actor` stays OPERATOR_ACTOR for all of them, because every one of those
# clients acts as the operator. `channel` answers the question actor cannot: whether it
# was the panel, the CloudCLI plugin or the Matrix bot. MCP tool calls pass nothing and
# write no key, and existing records are never rewritten.
CHANNEL_KEY = "channel"


def _attribute(entry: dict, channel: str | None) -> dict:
    if channel is not None:
        entry[CHANNEL_KEY] = channel
    return entry


def _write_task_atomic(path: str, data: dict) -> None:
    """Write task data atomically: write to .tmp then os.rename() to final path."""
    tmp = path + ".tmp"
    # Remove internal metadata before serialization — always use yaml.dump,
    # never string interpolation, to correctly escape user-supplied strings.
    #
    # Strips every `_`-prefixed key, not just `_path`. The handlers pop `_path` and then
    # hand the rest of the loaded dict straight here, so anything else the loader attaches
    # would be persisted into the YAML on the next transition — a load-time annotation
    # silently becoming a stored field.
    write_data = {k: v for k, v in data.items() if not _is_internal_key(k)}
    with open(tmp, "w") as f:
        yaml.dump(write_data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
    os.rename(tmp, path)


def _now() -> datetime:
    return datetime.now(UTC)


def _validate_context_refs(context_refs: list) -> str | None:
    """Return an error string if any context_ref is invalid, else None."""
    for ref in context_refs:
        if not isinstance(ref, str) or not ref.startswith("/") or len(ref) < _CONTEXT_REF_MIN_LEN:
            return f"Invalid context_ref: {ref!r} — must be an absolute path starting with '/'"
    return None


@contextmanager
def _task_lock(queue_dir: str, task_id: str):
    """Acquire an exclusive per-task file lock for the duration of a load-modify-write."""
    lock_dir = os.path.join(queue_dir, ".locks")
    os.makedirs(lock_dir, exist_ok=True)
    lock_path = os.path.join(lock_dir, f"{task_id}.lock")
    with open(lock_path, "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _find_dead_letter(queue_dir: str, task_id: str) -> dict | None:
    """The dead-lettered record for task_id, with _path/_location attached, or None."""
    return _find_in([(os.path.join(queue_dir, DEAD_LETTER_DIRNAME), LOCATION_DEAD_LETTER)], task_id)


# The refusal a mutating handler gives for a dead-lettered task. It is a distinct message
# from `not found` on purpose: the mutating handlers deliberately do not load
# `dead-letters/` at all, which is what keeps a dead letter unreachable from update_task,
# set_task_status, park/unpark and amend — but that made every one of them answer
# `not found` for a record plainly on disk, which is the exact confusion this build exists
# to remove. The refusal names the state and the one door out of it.
DEAD_LETTER_REFUSAL = (
    "task is dead-lettered and cannot be mutated in place — requeue it first "
    "(operator only, POST /tasks/<id>/requeue)"
)


def _not_found(queue_dir: str, task_id: str) -> dict:
    """`not found`, refined to the dead-letter refusal when the record is dead-lettered."""
    if _find_dead_letter(queue_dir, task_id) is not None:
        return {"ok": False, "error": DEAD_LETTER_REFUSAL}
    return {"ok": False, "error": "not found"}


def count_dead_letters(queue_dir: str) -> int:
    """How many records sit in dead-letters/. Used by the /queue/summary route."""
    records: list[dict] = []
    _load_dir(os.path.join(queue_dir, DEAD_LETTER_DIRNAME), LOCATION_DEAD_LETTER, records)
    return len(records)


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------


def _is_valid_audit_round(value) -> bool:
    # bool is an int subclass; True must not read as round 1.
    return (
        not isinstance(value, bool)
        and isinstance(value, int)
        and AUDIT_ROUND_MIN <= value <= AUDIT_ROUND_MAX
    )


def _is_valid_handoff_seq(value) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, int)
        and HANDOFF_SEQ_MIN <= value <= HANDOFF_SEQ_MAX
    )


def _pre_audit_error(
    source_agent: str,
    target_agent: str,
    build_name: str | None,
    audit_round: int | None,
    handoff_seq: int | None,
    originating_task_id: str | None,
    requires_approval: bool,
) -> str | None:
    """Why a `pre_audit` task is refused, or None. Field formats are checked by the caller."""
    if source_agent != target_agent:
        return (
            f"pre_audit must be addressed to its submitter: source_agent {source_agent!r} "
            f"!= target_agent {target_agent!r}"
        )
    if target_agent not in FIXER_AGENTS:
        return (
            f"pre_audit target_agent must be a build agent {sorted(FIXER_AGENTS)}, "
            f"not {target_agent!r}"
        )
    if build_name is None:
        return "pre_audit requires build_name"
    if audit_round is None:
        return "pre_audit requires audit_round"
    if handoff_seq is None:
        return "pre_audit requires handoff_seq"
    # A fixer is not a return. With a parent, the submit-time auto-close and the round
    # ledger's return matching would both read it as one.
    if originating_task_id is not None:
        return "pre_audit must not carry originating_task_id"
    # An approval gate on a self-addressed fixer is a stall, not a control.
    if requires_approval:
        return "pre_audit must not set requires_approval"
    return None


def _fixcheck_error(
    source_agent: str,
    target_agent: str,
    build_name: str | None,
    dedupe_key,
    risk_level: str,
    requires_approval: bool,
    originating_task_id: str | None,
    workflow_mode: str,
) -> str | None:
    """Why a `fixcheck` task is refused, or None. dedupe_key has been stripped, not checked."""
    if source_agent != FIXCHECK_SOURCE:
        return f"fixcheck source_agent must be {FIXCHECK_SOURCE!r}, not {source_agent!r}"
    if target_agent != FIXCHECK_TARGET:
        return f"fixcheck target_agent must be {FIXCHECK_TARGET!r}, not {target_agent!r}"
    m = _FIXCHECK_KEY_RE.fullmatch(dedupe_key) if isinstance(dedupe_key, str) else None
    if m is None:
        return (
            f"fixcheck dedupe_key must be 'fixcheck:<repo>' or 'fixcheck:<repo>:<n>' "
            f"(<repo> matching {FIXCHECK_REPO_PATTERN}), not {dedupe_key!r}"
        )
    if m.group(2) is not None and not 2 <= int(m.group(2)) <= FIXCHECK_KEY_SEQ_MAX:
        return (
            f"fixcheck dedupe_key successor number must be 2-{FIXCHECK_KEY_SEQ_MAX}, "
            f"not {m.group(2)}"
        )
    repo = m.group(1)
    if build_name != f"fixcheck-{repo}":
        return (
            f"fixcheck build_name must be 'fixcheck-{repo}' for dedupe_key {dedupe_key!r}, "
            f"not {build_name!r}"
        )
    # One posture per key, so a repeat never forks a second task (see _RISK_RANK).
    if risk_level != "low":
        return f"fixcheck risk_level must be 'low', not {risk_level!r}"
    if requires_approval:
        return (
            "fixcheck must not set requires_approval: the dispatcher launches it on a READY verdict"
        )
    if originating_task_id is not None:
        return "fixcheck must not carry originating_task_id"
    if workflow_mode != FIXCHECK_WORKFLOW_MODE:
        return (
            f"fixcheck workflow_mode must be {FIXCHECK_WORKFLOW_MODE!r}, not {workflow_mode!r}: "
            "the launched session passes it to every task it submits"
        )
    return None


def _audit_outcome_error(
    outcome,
    source_agent: str,
    task_type: str,
    originating_task_id: str | None,
    queue_dir: str,
) -> tuple[str | None, dict | None]:
    """(why `audit_outcome` is refused, None) or (None, the normalised value to store).

    Shape first, then who may send it, then the parent: the parent read is the only
    filesystem access, so it runs last.
    """
    if not isinstance(outcome, dict):
        return f"audit_outcome must be an object, not {type(outcome).__name__}", None
    unknown = sorted(str(k) for k in outcome if k not in AUDIT_OUTCOME_KEYS)
    if unknown:
        return (
            f"audit_outcome has unknown keys {unknown}; allowed: {sorted(AUDIT_OUTCOME_KEYS)}",
            None,
        )
    count = outcome.get("finding_count")
    if isinstance(count, bool) or not isinstance(count, int) or not 0 <= count <= FINDING_COUNT_MAX:
        return (
            f"audit_outcome.finding_count must be an integer from 0 to {FINDING_COUNT_MAX}, "
            f"not {count!r}",
            None,
        )
    severity = outcome.get("severity_max")
    if not isinstance(severity, str) or severity not in AUDIT_OUTCOME_SEVERITIES:
        return (
            f"audit_outcome.severity_max must be one of {sorted(AUDIT_OUTCOME_SEVERITIES)}, "
            f"not {severity!r}",
            None,
        )
    hold = outcome.get("operator_hold")
    if hold is not None and (
        not isinstance(hold, str)
        or not hold.strip()
        or len(hold) > OPERATOR_HOLD_MAX
        or not hold.isprintable()
    ):
        return (
            f"audit_outcome.operator_hold must be null or 1-{OPERATOR_HOLD_MAX} printable "
            f"characters (no newlines or control characters)",
            None,
        )
    if source_agent != AUDIT_OUTCOME_SOURCE:
        return (
            f"audit_outcome may only be sent by {AUDIT_OUTCOME_SOURCE!r}, not {source_agent!r}: "
            "the dispatcher reads it to decide whether a return starts an agent",
            None,
        )
    if task_type != "build":
        return f"audit_outcome is only valid on task_type 'build', not {task_type!r}", None
    if originating_task_id is None:
        return "audit_outcome requires originating_task_id naming the audit it answers", None
    try:
        parent = _find_task(queue_dir, originating_task_id, include_archived=True)
    except Exception as exc:
        logger.warning(
            "audit_outcome parent read failed for %s (%s)",
            originating_task_id[:8],
            type(exc).__name__,
        )
        parent = None
    if not isinstance(parent, dict) or parent.get("task_type") != "audit":
        return (
            f"audit_outcome requires originating_task_id to name an 'audit' task; "
            f"{originating_task_id[:8]} is not one",
            None,
        )
    return None, {"finding_count": count, "severity_max": severity, "operator_hold": hold}


def _inherited_audit_round(
    queue_dir: str,
    originating_task_id: str,
    build_name: str,
    source_agent: str,
    target_agent: str,
    task_type: str,
) -> int | None:
    """
    The audit_round a new task copies from the task it answers, or None.

    Copied only when the originating task is an audit type with a valid round and the same
    build_name, so a round can't leak across builds or come from a non-audit parent, and
    only when the new task is that audit's *return*: the same return shape the auto-close
    checks (parent.target_agent == new.source_agent and parent.source_agent ==
    new.target_agent), and not itself an audit type. `originating_task_id` is overloaded
    (see _auto_close_originating_task), so without the shape a forward task that cites the
    audit (a deploy task to sysadmin, say) or a round-N+1 audit request that omits its own
    round would be stamped with round N. Audit F-02, audit-workflow-2026-11 p1. The
    record on disk is the only source: an audit_round the caller passes on a non-audit task
    is still refused upstream. Never raises. A missing parent or an unreadable queue means
    the task is created without the field, never that the submit fails.
    """
    # The whole read is guarded, not just the lookup: the record is YAML any direct writer
    # can produce, so a list-valued task_type (unhashable, raises on `in`) must not fail the
    # submit either.
    try:
        parent = _find_task(queue_dir, originating_task_id, include_archived=True)
        if not isinstance(parent, dict):
            return None
        parent_type = parent.get("task_type")
        if not isinstance(parent_type, str) or parent_type not in AUDIT_TASK_TYPES:
            return None
        if parent.get("build_name") != build_name:
            return None
        if parent.get("target_agent") != source_agent or parent.get("source_agent") != target_agent:
            return None
        if task_type in AUDIT_TASK_TYPES:
            return None
        rnd = parent.get("audit_round")
        return rnd if _is_valid_audit_round(rnd) else None
    except Exception as exc:
        logger.warning(
            "audit_round inherit skipped: reading %s failed (%s)",
            originating_task_id[:8],
            type(exc).__name__,
        )
        return None


def _dedupe_key_error(dedupe_key, task_type: str, originating_task_id: str | None) -> str | None:
    """Why a dedupe_key is refused, or None. The caller has already stripped it."""
    if not isinstance(dedupe_key, str) or not _DEDUPE_KEY_RE.fullmatch(dedupe_key):
        return (
            f"Invalid dedupe_key: {dedupe_key!r} — lowercase letters, digits and ':._/-', "
            f"starting with a letter or digit, 1-128 characters"
        )
    if task_type in DEDUPE_REFUSED_TASK_TYPES:
        return f"dedupe_key is not allowed on task_type {task_type!r}"
    # An absorbed submit writes no task, so the auto-close of its parent would never run
    # and the parent would stay open.
    if originating_task_id is not None:
        return "dedupe_key must not be combined with originating_task_id"
    return None


@contextmanager
def _dedupe_lock(queue_dir: str, source_agent: str, target_agent: str, dedupe_key: str):
    """
    The per-key lock held across the scan and the absorb or create.

    Hashed, so no part of the key reaches a path. Lock order is always this, then
    _task_lock. No other path takes a key lock, so it cannot deadlock against update_task.
    """
    digest = hashlib.sha256(f"{source_agent}|{target_agent}|{dedupe_key}".encode()).hexdigest()
    lock_dir = os.path.join(queue_dir, ".locks")
    os.makedirs(lock_dir, exist_ok=True)
    with open(os.path.join(lock_dir, f"dedupe-{digest[:32]}.lock"), "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _dedupe_match(task: dict, source_agent: str, target_agent: str, dedupe_key: str) -> bool:
    # The record is YAML any direct writer can produce. A list-valued status is unhashable,
    # and one such record must not make every later submit with its key raise.
    status = task.get("status")
    return (
        task.get("dedupe_key") == dedupe_key
        and task.get("source_agent") == source_agent
        and task.get("target_agent") == target_agent
        and isinstance(status, str)
        and status in DEDUPE_ABSORB_STATUSES
    )


def _file_identity(path: str) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _posture_covers(task: dict, risk_level: str, requires_approval: bool) -> bool:
    """Whether the open task's approval posture is at least as strict as the repeat's.

    An unreadable risk_level on the record covers nothing, so a malformed record never
    absorbs a submit it can't be shown to cover. A repeat that asks for approval is
    covered only by a task that asked for it too and is still waiting on that decision:
    an approval already given (`approved`, or `parked`, which may have been) was for the
    first text, not the repeat's. The decision still to come doesn't review the repeat's
    text either (no approval surface shows `dedupe.recent`), which is why absorbed text is
    reference only.
    """
    task_risk = task.get("risk_level")
    task_rank = _RISK_RANK.get(task_risk, -1) if isinstance(task_risk, str) else -1
    if _RISK_RANK[risk_level] > task_rank:
        return False
    if not requires_approval:
        return True
    return task.get("requires_approval") is True and task.get("status") in _AWAITING_APPROVAL


def _mark_announced(path: str, task_id: str, status: str, absorbed_at: str) -> None:
    """Record that the absorb at absorbed_at announced status. Caller holds _task_lock.

    Skipped if the record changed since that absorb wrote it. The next absorb at the same
    status then announces again: a repeated event at worst, never a missing one.
    """
    seen = _file_identity(path)
    task = _load_task_file(path)
    if task is None or task.get("id") != task_id or task.get("status") != status:
        return
    block = task.get("dedupe")
    if not isinstance(block, dict) or block.get("last_absorbed_at") != absorbed_at:
        return
    block["announced_status"] = status
    if _file_identity(path) != seen:
        return
    _write_task_atomic(path, task)


def _absorb(
    queue_dir: str,
    task_id: str,
    source_agent: str,
    target_agent: str,
    dedupe_key: str,
    task_type: str,
    summary: str,
    description: str,
    priority: str,
    risk_level: str,
    requires_approval: bool,
) -> dict | None:
    """
    Fold a repeat submit into open task task_id. The result dict, or None when the task
    no longer qualifies (claimed, finished or moved since the scan), so the caller tries
    the next candidate or creates a new task.

    Writes no history entry: an absorb changes no status, and a history line per absorb
    would grow without bound on a task a poller resubmits every run. It emits task.amended
    only when the absorb raises the priority, or is the first at a status past `submitted`
    (text arriving after approval), so the routine repeats stay quiet.
    """
    with _task_lock(queue_dir, task_id):
        for _ in range(_DEDUPE_WRITE_ATTEMPTS):
            found = _find_in([(queue_dir, LOCATION_QUEUE)], task_id)
            if found is None:
                return None
            # Stat, then read: a write after the stat changes the identity checked below.
            # The other order misses a write that lands between the read and the stat.
            path = found["_path"]
            seen = _file_identity(path)
            task = _load_task_file(path)
            if (
                task is None
                or task.get("id") != task_id
                or not _dedupe_match(task, source_agent, target_agent, dedupe_key)
            ):
                return None
            if task.get("task_type") != task_type:
                return {
                    "ok": False,
                    "error": (
                        f"dedupe_key {dedupe_key!r} already names open task {task_id} of "
                        f"task_type {task.get('task_type')!r}, not {task_type!r}"
                    ),
                }
            if not _posture_covers(task, risk_level, requires_approval):
                return None

            now = _now()
            status = task.get("status")
            block = task.get("dedupe")
            if not isinstance(block, dict):
                block = {}
            count = block.get("absorbed_count")
            count = (count if isinstance(count, int) and not isinstance(count, bool) else 0) + 1
            recent = block.get("recent")
            recent = list(recent) if isinstance(recent, list) else []
            recent.append(
                {
                    "at": now,
                    "status": status,
                    "summary": summary[:MAX_AMENDMENT_CHARS],
                    "description": (description or "")[:MAX_AMENDMENT_CHARS],
                }
            )
            # The last status an absorb announced. One event per status reached, not per
            # absorb: bounded by the number of statuses, however often the poller runs. An
            # absorb at `submitted` clears it, so a requeued task announces again.
            announced = block.get("announced_status")
            announce = status != "submitted" and announced != status
            task["dedupe"] = {
                "key": dedupe_key,
                "absorbed_count": count,
                "last_absorbed_at": now,
                "recent": recent[-DEDUPE_RECENT_MAX:],
            }
            # A new mark goes on only after its event is out (_mark_announced): written first,
            # one failed emit would silence this status for good.
            if status != "submitted" and not announce:
                task["dedupe"]["announced_status"] = status

            # Raised, never lowered. payload.description is left alone: the original
            # instruction is append-only, the same rule as amend_task.
            payload = task.get("payload")
            if not isinstance(payload, dict):
                payload = {}
                task["payload"] = payload
            old_priority = payload.get("priority")
            old_rank = _PRIORITY_RANK.get(old_priority, -1) if isinstance(old_priority, str) else -1
            raised = _PRIORITY_RANK[priority] > old_rank
            if raised:
                payload["priority"] = priority

            # Same file as when it was read, or read it again. Narrows, but cannot close,
            # the window in which a dispatcher write (no flock) lands between the read and
            # the rename; the same exposure amend_task and update_task have.
            if _file_identity(path) != seen:
                continue
            _write_task_atomic(path, task)
            if raised or announce:
                written = events.emit(
                    queue_dir, task, status, status, source_agent, action=events.ACTION_AMEND
                )
                if announce and written is not None:
                    # The absorb is on disk and its event is out. A mark that fails costs a
                    # repeated event at worst, so it must not turn the absorb into an error
                    # the caller retries (audit R3-02).
                    try:
                        _mark_announced(path, task_id, status, now)
                    except Exception as exc:
                        logger.warning(
                            "task.absorb_mark_skipped id=%s status=%s: %s",
                            task_id[:8],
                            status,
                            type(exc).__name__,
                        )
            logger.info(
                "task.absorbed id=%s key=%s count=%d status=%s raised=%s",
                task_id[:8],
                dedupe_key,
                count,
                status,
                raised,
            )
            return {"ok": True, "task_id": task_id, "absorbed": True, "absorbed_count": count}

    logger.warning(
        "task.absorb_skipped id=%s key=%s: record kept changing under the absorb",
        task_id[:8],
        dedupe_key,
    )
    return None


def _absorb_into_open(
    queue_dir: str,
    source_agent: str,
    target_agent: str,
    dedupe_key: str,
    task_type: str,
    summary: str,
    description: str,
    priority: str,
    risk_level: str,
    requires_approval: bool,
) -> dict | None:
    """Absorb into the oldest open task with this key, or None if there is none.

    Only the queue root is scanned: an archived record is finished, and a dead letter
    belongs to the requeue path, never to a producer.
    """
    records: list[dict] = []
    _load_dir(queue_dir, LOCATION_QUEUE, records)
    candidates = [r for r in records if _dedupe_match(r, source_agent, target_agent, dedupe_key)]
    candidates.sort(key=_created_sort_key)
    for candidate in candidates:
        # The id comes from queue YAML and goes into _task_lock's path, so it gets the same
        # UUID check every handler gives a caller's task_id.
        task_id = candidate.get("id")
        if not _is_uuid(task_id):
            continue
        result = _absorb(
            queue_dir,
            task_id,
            source_agent,
            target_agent,
            dedupe_key,
            task_type,
            summary,
            description,
            priority,
            risk_level,
            requires_approval,
        )
        if result is not None:
            return result
    return None


def _past_ttl(task: dict, created: datetime, now: datetime) -> bool:
    """
    Whether a record has aged out. A ttl_days that is not a usable day count (not an int,
    below 1, or so large the date arithmetic overflows) counts as NOT expired: the record
    stays listed where the operator can see it, with a warning. The submit-time cap does
    not cover this read, because records are also written straight to disk (the
    dispatcher, a hand edit), and one bad record must never fail the whole listing.

    A naive `created` (a hand-written timestamp with no zone) is read as UTC, as
    _created_sort_key does: compared with the aware `now` it would raise TypeError.
    The logged id and value are the record's own, so both are cut to a fixed length.
    """
    ttl_days = task.get("ttl_days", 30)
    task_ref = repr(task.get("id"))[:64]
    if isinstance(ttl_days, bool) or not isinstance(ttl_days, int) or ttl_days < 1:
        logger.warning(
            "unusable ttl_days on task %s: %s — listed as not expired",
            task_ref,
            repr(ttl_days)[:64],
        )
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    try:
        return now > created + timedelta(days=ttl_days)
    except OverflowError:
        logger.warning(
            "ttl_days on task %s overflows the date range: %s — listed as not expired",
            task_ref,
            repr(ttl_days)[:64],
        )
        return False


def _stored_status(task: dict) -> object:
    # `status` is read from disk, and a direct-YAML writer can leave a list or mapping there.
    # Both are unhashable, so every `in` test on a status set raised TypeError and the caller
    # got a tool exception instead of a refusal, with the repair path never reached. A
    # non-string status is read as its repr, cut to 64 characters: a string outside
    # VALID_STATUSES, which the repair path and the refusals already handle.
    status = task.get("status")
    if status is None or isinstance(status, str):
        return status
    return repr(status)[:64]


def _created_sort_key(task: dict) -> datetime:
    # A naive and an aware datetime can't be compared, so one hand-written naive `created`
    # would make every later submit with the key raise. A naive value is read as UTC.
    created = task.get("created")
    if not isinstance(created, datetime):
        return datetime.min.replace(tzinfo=UTC)
    return created if created.tzinfo is not None else created.replace(tzinfo=UTC)


def _is_uuid(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def submit_task_handler(
    source_agent: str,
    target_agent: str,
    task_type: str,
    summary: str,
    description: str,
    risk_level: str = "low",
    requires_approval: bool = False,
    priority: str = "normal",
    context_refs: list | None = None,
    ttl_days: int = 30,
    workflow_mode: str = "semi-auto",
    originating_task_id: str | None = None,
    queue_dir: str | None = None,
    build_name: str | None = None,
    audit_round: int | None = None,
    handoff_seq: int | None = None,
    dedupe_key: str | None = None,
    audit_outcome: dict | None = None,
) -> dict:
    if context_refs is None:
        context_refs = []
    if queue_dir is None:
        queue_dir = os.environ.get("TASK_QUEUE_DIR", "/task-queue")

    if not source_agent or not source_agent.strip():
        return {"ok": False, "error": "source_agent must not be empty"}
    if not target_agent or not target_agent.strip():
        return {"ok": False, "error": "target_agent must not be empty"}
    if not summary or not summary.strip():
        return {"ok": False, "error": "summary must not be empty"}
    if task_type not in VALID_TASK_TYPES:
        return {
            "ok": False,
            "error": (
                f"Invalid task_type: {task_type!r}. Must be one of: {sorted(VALID_TASK_TYPES)}"
            ),
        }
    if risk_level not in VALID_RISK_LEVELS:
        return {
            "ok": False,
            "error": (
                f"Invalid risk_level: {risk_level!r}. Must be one of: {sorted(VALID_RISK_LEVELS)}"
            ),
        }
    if priority not in VALID_PRIORITIES:
        return {
            "ok": False,
            "error": f"Invalid priority: {priority!r}. Must be one of: {sorted(VALID_PRIORITIES)}",
        }
    if workflow_mode not in VALID_WORKFLOW_MODES:
        return {
            "ok": False,
            "error": (
                f"Invalid workflow_mode: {workflow_mode!r}. "
                f"Must be one of: {sorted(VALID_WORKFLOW_MODES)}"
            ),
        }
    # bool is refused explicitly: isinstance(True, int) holds, so True passed as 1.
    if (
        isinstance(ttl_days, bool)
        or not isinstance(ttl_days, int)
        or not 1 <= ttl_days <= TTL_DAYS_MAX
    ):
        return {
            "ok": False,
            "error": (
                f"Invalid ttl_days: {ttl_days!r}. Must be an integer from 1 to {TTL_DAYS_MAX}."
            ),
        }
    if originating_task_id is not None:
        try:
            uuid.UUID(originating_task_id)
        except ValueError:
            return {
                "ok": False,
                "error": f"Invalid originating_task_id: {originating_task_id!r} — must be a UUID",
            }

    if context_refs:
        err = _validate_context_refs(context_refs)
        if err:
            return {"ok": False, "error": err}

    # Both optional, so every existing caller is unchanged. They exist so a build's audit
    # rounds are structured: the timeline joins tasks on build_name, and audit_round says
    # which round an audit task is, where before both lived only in description prose.
    if build_name is not None and (
        not isinstance(build_name, str) or not _BUILD_NAME_RE.fullmatch(build_name)
    ):
        return {
            "ok": False,
            "error": (
                f"Invalid build_name: {build_name!r} — letters, digits, '_' and '-' only "
                f"(no dots, no slashes), 1-128 characters"
            ),
        }
    if audit_round is not None:
        if not _is_valid_audit_round(audit_round):
            return {
                "ok": False,
                "error": (
                    f"Invalid audit_round: {audit_round!r} — an integer from "
                    f"{AUDIT_ROUND_MIN} to {AUDIT_ROUND_MAX}"
                ),
            }
        if task_type not in AUDIT_TASK_TYPES and task_type != PRE_AUDIT_TASK_TYPE:
            return {
                "ok": False,
                "error": (
                    f"audit_round is only valid for task_type "
                    f"{sorted(AUDIT_TASK_TYPES | {PRE_AUDIT_TASK_TYPE})}, not {task_type!r}"
                ),
            }
    if handoff_seq is not None:
        if not _is_valid_handoff_seq(handoff_seq):
            return {
                "ok": False,
                "error": (
                    f"Invalid handoff_seq: {handoff_seq!r} — an integer from "
                    f"{HANDOFF_SEQ_MIN} to {HANDOFF_SEQ_MAX}"
                ),
            }
        if task_type != PRE_AUDIT_TASK_TYPE:
            return {
                "ok": False,
                "error": f"handoff_seq is only valid for task_type 'pre_audit', not {task_type!r}",
            }
    if task_type == PRE_AUDIT_TASK_TYPE:
        err = _pre_audit_error(
            source_agent,
            target_agent,
            build_name,
            audit_round,
            handoff_seq,
            originating_task_id,
            requires_approval,
        )
        if err:
            return {"ok": False, "error": err}
    if isinstance(dedupe_key, str):
        dedupe_key = dedupe_key.strip()
    if task_type == FIXCHECK_TASK_TYPE:
        err = _fixcheck_error(
            source_agent,
            target_agent,
            build_name,
            dedupe_key,
            risk_level,
            requires_approval,
            originating_task_id,
            workflow_mode,
        )
        if err:
            return {"ok": False, "error": err}
    if dedupe_key is not None:
        err = _dedupe_key_error(dedupe_key, task_type, originating_task_id)
        if err:
            return {"ok": False, "error": err}
    if audit_outcome is not None:
        err, audit_outcome = _audit_outcome_error(
            audit_outcome, source_agent, task_type, originating_task_id, queue_dir
        )
        if err:
            return {"ok": False, "error": err}

    # A security return is task_type `build`, so it can never carry a round of its own. It
    # inherits one from the audit it answers. Read from the queue, never from the caller.
    if audit_round is None and originating_task_id is not None and build_name is not None:
        audit_round = _inherited_audit_round(
            queue_dir, originating_task_id, build_name, source_agent, target_agent, task_type
        )

    create = dict(
        source_agent=source_agent,
        target_agent=target_agent,
        task_type=task_type,
        summary=summary,
        description=description,
        risk_level=risk_level,
        requires_approval=requires_approval,
        priority=priority,
        context_refs=context_refs,
        ttl_days=ttl_days,
        workflow_mode=workflow_mode,
        originating_task_id=originating_task_id,
        queue_dir=queue_dir,
        build_name=build_name,
        audit_round=audit_round,
        handoff_seq=handoff_seq,
        audit_outcome=audit_outcome,
    )
    if dedupe_key is None:
        return _create_task(**create)

    # The key lock covers the scan and the absorb or the create, so two concurrent submits
    # with one key cannot both find nothing and both create.
    with _dedupe_lock(queue_dir, source_agent, target_agent, dedupe_key):
        absorbed = _absorb_into_open(
            queue_dir,
            source_agent,
            target_agent,
            dedupe_key,
            task_type,
            summary,
            description,
            priority,
            risk_level,
            requires_approval,
        )
        if absorbed is not None:
            return absorbed
        result = _create_task(**create, dedupe_key=dedupe_key)
    result["absorbed"] = False
    return result


def _create_task(
    *,
    source_agent: str,
    target_agent: str,
    task_type: str,
    summary: str,
    description: str,
    risk_level: str,
    requires_approval: bool,
    priority: str,
    context_refs: list,
    ttl_days: int,
    workflow_mode: str,
    originating_task_id: str | None,
    queue_dir: str,
    build_name: str | None,
    audit_round: int | None,
    handoff_seq: int | None,
    audit_outcome: dict | None = None,
    dedupe_key: str | None = None,
) -> dict:
    """Write a new task record. submit_task_handler has validated every argument."""
    task_id = str(uuid.uuid4())
    now = _now()
    slug = task_id[:8]
    filename = f"{now.strftime('%Y%m%d-%H%M%S')}-{slug}.yml"
    path = os.path.join(queue_dir, filename)

    payload: dict = {
        "description": description,
        "context_refs": context_refs,
        "priority": priority,
    }
    if originating_task_id is not None:
        payload["originating_task_id"] = originating_task_id

    # A self-terminal type is recorded and closed in the same write. The `submitted` entry
    # is kept and a `completed` entry appended rather than writing `completed` alone, for
    # the same reason the auto-close walks approved → in-progress → completed instead of
    # teleporting: the history should read as something that happened, not as a task that
    # sprang into existence finished.
    #
    # This does not go through VALID_TRANSITIONS (`completed` from `submitted` is not a
    # legal agent move, and must not become one). It is a distinct creation path, not a
    # transition — nothing here widens what `update_task` will accept.
    self_terminal = task_type in SELF_TERMINAL_TASK_TYPES
    approval_overridden = False
    if self_terminal:
        # Forced, not honoured. See SELF_TERMINAL_TASK_TYPES. Recorded in the note when the
        # caller actually asked for the opposite, so the override is visible in the trail
        # rather than being a silent disagreement between the call and the record.
        approval_overridden = bool(requires_approval)
        requires_approval = False

    task = {
        "id": task_id,
        "created": now,
        "source_agent": source_agent,
        "target_agent": target_agent,
        "task_type": task_type,
        "risk_level": risk_level,
        "requires_approval": requires_approval,
        "workflow_mode": workflow_mode,
        "status": "completed" if self_terminal else "submitted",
        "summary": summary,
        "ttl_days": ttl_days,
        "payload": payload,
        "result": {
            "output": description if self_terminal else None,
            "completed_by": f"{source_agent} ({task_type})" if self_terminal else None,
            "completed_at": now if self_terminal else None,
        },
        "history": [
            {
                "timestamp": now,
                "status": "submitted",
                "actor": source_agent,
                "note": "Task submitted via task-queue-mcp",
            }
        ],
        "retry_policy": {
            "next_retry_at": None,
            "retry_count": 0,
        },
    }

    if self_terminal:
        note = "Notification delivered — no session required"
        if approval_overridden:
            note = f"{note} (requires_approval=True ignored: {task_type} is self-terminal)"
        task["history"].append(
            {
                "timestamp": now,
                "status": "completed",
                "actor": source_agent,
                "note": note,
            }
        )

    if build_name is not None:
        task["build_name"] = build_name
    if audit_round is not None:
        task["audit_round"] = audit_round
    if handoff_seq is not None:
        task["handoff_seq"] = handoff_seq
    if dedupe_key is not None:
        task["dedupe_key"] = dedupe_key
    if audit_outcome is not None:
        task["audit_outcome"] = audit_outcome

    _write_task_atomic(path, task)

    # A self-terminal task was written as `completed` in one write, but its history reads
    # submitted → completed, and so do its events: the feed should show it arrive and end.
    events.emit(queue_dir, task, None, "submitted", source_agent)
    if self_terminal:
        events.emit(queue_dir, task, "submitted", "completed", source_agent)

    result = {"ok": True, "task_id": task_id, "filename": filename}
    if self_terminal:
        result["status"] = "completed"
        result["self_terminal"] = True
        logger.info(
            "task.notify_delivered id=%s %s→%s summary=%r",
            task_id[:8],
            source_agent,
            target_agent,
            summary,
        )

    # Fail-safe close of the parent request task. Runs after the write, and cannot fail it.
    if originating_task_id is not None:
        closed = _auto_close_originating_task(
            originating_task_id=originating_task_id,
            source_agent=source_agent,
            target_agent=target_agent,
            new_task_id=task_id,
            queue_dir=queue_dir,
            new_task_summary=summary,
        )
        if closed:
            result["auto_closed_task_id"] = closed

    return result


def _listing_keeps(
    task: dict,
    now: datetime,
    target_agent: str | None,
    source_agent: str | None,
    status_filter: set[str] | None,
    task_type: str | None,
) -> bool:
    """Whether _matching_tasks lists this record: the TTL exemptions, then the filters."""
    # TTL filter: skip tasks past their TTL. TTL enforcement is authoritative in the
    # dispatcher, but we filter here too so agents don't act on stale items if the
    # dispatcher falls behind.
    #
    # NON-TERMINAL TASKS ARE EXEMPT (vikunja#395). This used to exempt only `parked`,
    # which meant open work — submitted, approved, in-progress, routing-failed —
    # silently disappeared from every listing once it passed ttl_days, while still
    # sitting on disk waiting for someone. That is not a stale-item guard, it is a
    # blind spot, and it is how a queue sweep found 17 stranded tasks after this same
    # tool reported 13: the four oldest had aged out of the listing that was used to
    # count them.
    #
    # The original reasoning still holds for finished work, so terminal records still
    # age out of the default view. But nothing that is still someone's responsibility
    # should be hidden by a clock — an agent handed a stale open task can judge it,
    # whereas nobody can act on a task they cannot see.
    # DEAD LETTERS ARE EXEMPT TOO, for the same reason parked and open work are. A
    # dead-lettered task carries the status the dispatcher last wrote — `failed`,
    # which is terminal — so without this every one of the seventeen would age out of
    # the very listing added to reveal them: the newest is past its ttl_days, and
    # `include_dead_letters=True` would have returned an empty list. Ageing out is for
    # finished work. A dead letter is unfinished work with no route, and a clock must
    # not be what hides it.
    created = task.get("created")
    # A status written to disk as a list or mapping is unhashable, and a set lookup on
    # it raised TypeError for the whole listing. Such a record never ages out and never
    # matches a status filter, so it stays visible in the unfiltered view.
    status = task.get("status")
    status_is_str = isinstance(status, str)
    if (
        task.get("_location") != LOCATION_DEAD_LETTER
        and status_is_str
        and status not in NON_TERMINAL_STATUSES
        and created
        and isinstance(created, datetime)
        and _past_ttl(task, created, now)
    ):
        return False

    if target_agent and task.get("target_agent") != target_agent:
        return False
    if source_agent and task.get("source_agent") != source_agent:
        return False
    if status_filter and (not status_is_str or status not in status_filter):
        return False
    return not (task_type and task.get("task_type") != task_type)


def _matching_tasks(
    target_agent: str | None,
    source_agent: str | None,
    status: str | None,
    task_type: str | None,
    include_archived: bool,
    include_dead_letters: bool,
    queue_dir: str,
) -> list[dict]:
    """
    Every record that matches the filters, sorted, with no limit applied.

    Shared by list_tasks_handler and list_tasks_page_handler. Truncation is left to the
    callers because only one of them has to say it happened: the MCP tool's output is a
    bare list and stays that way, while the HTTP read API reports how many records matched.
    Raises ValueError on an unrecognised status.
    """
    # Reject an unrecognised status rather than filtering on it and returning [].
    #
    # This used to be permissive, and the silence cost real work: writer/CLAUDE.md swept its
    # queue with status="pending" — not a status this server has ever had — so the call
    # matched nothing and returned an empty list for months, indistinguishable from "no work
    # for you". Raising is deliberate: an empty list is a legitimate answer to a well-formed
    # question, so the only way to distinguish a typo from an empty queue is to refuse the
    # typo. FastMCP surfaces the message verbatim to the caller.
    status_filter = None
    if status:
        requested = [s.strip() for s in status.split(",") if s.strip()]
        invalid = [s for s in requested if s not in VALID_STATUSES]
        if invalid or not requested:
            raise ValueError(
                f"Invalid status filter: {sorted(invalid) or status!r}. "
                f"Must be one of: {sorted(VALID_STATUSES)} "
                f"(single value or comma-separated)."
            )
        status_filter = set(requested)

    # Dead letters are opt-in and OFF by default, mirroring include_archived. A dead
    # letter is not actionable work: every agent's work sweep is a `list_tasks` call, and
    # folding seventeen permanently-unroutable records into it would hand each agent a
    # backlog it cannot act on. Visibility is the point, not re-delivery.
    tasks = _load_all_tasks(
        queue_dir,
        include_archived=include_archived,
        include_dead_letters=include_dead_letters,
    )

    now = _now()
    filtered = []
    for task in tasks:
        # Per record: a shape nobody listed drops this one record, with a warning naming its
        # file, instead of failing every listing. The guards inside are hardened one shape at
        # a time (ttl_days, naive created, unhashable status); this is the catch for the rest.
        try:
            keep = _listing_keeps(task, now, target_agent, source_agent, status_filter, task_type)
        except Exception as exc:  # per-record guard: logged, not swallowed
            logger.warning(
                "Skipping task file %s in list_tasks: %s",
                str(task.get("_path"))[-128:],
                type(exc).__name__,
            )
            continue
        if keep:
            filtered.append(task)

    # Created descending, but DEAD LETTERS FIRST when they were asked for.
    #
    # This is not a cosmetic preference. A dead letter is by construction among the oldest
    # records in the queue — it got there by exhausting retries — so under a plain
    # created-descending sort all seventeen land at the very bottom, behind several hundred
    # live tasks, and `filtered[:limit]` discards every one of them. Verified against the
    # live queue while building this: `include_dead_letters=True, limit=200` returned 200
    # rows and zero dead letters. A flag whose whole purpose is to reveal them, returning
    # none of them on the only queue that has any, is the same silence in a new shape.
    #
    # Nobody passes this flag except to audit the failure path, so the thing asked for is
    # the thing shown first. The ordering within each group is unchanged.
    def _sort_key(t: dict) -> tuple[int, datetime]:
        return (1 if t.get("_location") == LOCATION_DEAD_LETTER else 0, _created_sort_key(t))

    filtered.sort(key=_sort_key, reverse=True)
    return filtered


# The MCP tool's ceiling. The HTTP read API has its own, higher one (LIST_PAGE_MAX).
LIST_TASKS_MAX = 200

# The HTTP read API's ceiling. The Matrix bot reads the whole active queue in one call, and
# the active queue held 535 records on 2026-09-27. A client that needs more than this should
# say so and why rather than have the cap raised quietly.
LIST_PAGE_MAX = 1000


def list_tasks_handler(
    target_agent: str | None = None,
    source_agent: str | None = None,
    status: str | None = None,
    task_type: str | None = None,
    include_archived: bool = False,
    include_dead_letters: bool = False,
    limit: int = 20,
    queue_dir: str | None = None,
) -> list:
    if queue_dir is None:
        queue_dir = os.environ.get("TASK_QUEUE_DIR", "/task-queue")

    limit = max(1, min(limit, LIST_TASKS_MAX))
    matched = _matching_tasks(
        target_agent,
        source_agent,
        status,
        task_type,
        include_archived,
        include_dead_letters,
        queue_dir,
    )
    return _public_tasks(matched[:limit])


def list_tasks_page_handler(
    target_agent: str | None = None,
    source_agent: str | None = None,
    status: str | None = None,
    task_type: str | None = None,
    include_archived: bool = False,
    include_dead_letters: bool = False,
    limit: int = 200,
    queue_dir: str | None = None,
) -> dict:
    """
    list_tasks for the HTTP read API: the same records, plus what the limit cut off.

    Returns {tasks, count, truncated}. `count` is the number of records that MATCHED, not
    the number returned, and `truncated` is true whenever it exceeds `len(tasks)`. The MCP
    tool returns a bare list and cannot say it truncated; that silence is how a
    dead-letter listing once returned 200 rows and none of the records it was asked for
    (see _matching_tasks's sort). A client reading over HTTP gets told.

    Raises ValueError on an unrecognised status, like list_tasks_handler.
    """
    if queue_dir is None:
        queue_dir = os.environ.get("TASK_QUEUE_DIR", "/task-queue")

    limit = max(1, min(limit, LIST_PAGE_MAX))
    matched = _matching_tasks(
        target_agent,
        source_agent,
        status,
        task_type,
        include_archived,
        include_dead_letters,
        queue_dir,
    )
    page = matched[:limit]
    tasks = _public_tasks(page)
    return {
        "tasks": tasks,
        # A row _public_tasks dropped is not counted as matched either.
        "count": len(matched) - (len(page) - len(tasks)),
        "truncated": len(matched) > len(page),
    }


def get_task_handler(task_id: str, queue_dir: str | None = None) -> dict:
    if queue_dir is None:
        queue_dir = os.environ.get("TASK_QUEUE_DIR", "/task-queue")

    try:
        uuid.UUID(task_id)
    except ValueError:
        return {"ok": False, "error": "invalid task_id format"}

    # Search main queue, then archive/, then dead-letters/.
    #
    # Dead letters are included here with no opt-in, unlike in list_tasks: asking for a
    # task by id is not a work sweep, it is someone holding a specific id and wanting to
    # know what became of it. Answering `not found` for a record sitting on disk is the
    # bug — a dropped audit request looked identical to an id that never existed. The
    # returned record keeps its `failed_reason` block and carries `queue_location`, so a
    # caller can tell a dead letter from live work without inspecting paths.
    task = _find_task(queue_dir, task_id, include_archived=True, include_dead_letters=True)
    if task is not None:
        return _public_task(task)

    return {"ok": False, "error": "not found"}


def update_task_handler(
    task_id: str,
    status: str,
    actor: str,
    note: str = "",
    output: str | None = None,
    queue_dir: str | None = None,
    on_behalf_of: str | None = None,
    channel: str | None = None,
) -> dict:
    """
    Transition a task and append a history entry.

    on_behalf_of is the audited operator sweep path, and exists because closing the MCP
    path closed the dishonest one. Agents used to tidy up another agent's stranded task by
    passing that agent's name as `actor` — 17 were swept that way in the release before
    this one, honestly annotated, and only possible because `actor` was a free string. Once
    `actor` is derived from a bearer token that route is gone, and nothing replaces it:
    set_task_status cannot make terminal transitions, and update_task now demands the
    resolved identity. Without this, every future stray needs the operator personally.

    So the operator may close another agent's task, but must say whose it is, and the
    history records both — `actor: operator` alongside `on_behalf_of: <agent>`. Reachable
    only where OPERATOR_ACTOR can be asserted, which is the HTTP control routes (client
    token with the operator-write scope) and nowhere else.
    """
    if queue_dir is None:
        queue_dir = os.environ.get("TASK_QUEUE_DIR", "/task-queue")

    try:
        uuid.UUID(task_id)
    except ValueError:
        return {"ok": False, "error": "invalid task_id format"}

    if on_behalf_of is not None and actor != OPERATOR_ACTOR:
        return {
            "ok": False,
            "error": (
                f"on_behalf_of is reserved for the {OPERATOR_ACTOR!r} actor; "
                f"{actor!r} may not act for another agent."
            ),
        }

    valid_update_statuses = {"in-progress", "completed", "failed"}
    if status not in valid_update_statuses:
        return {
            "ok": False,
            "error": (
                f"Invalid status: {status!r}. update_task accepts: {sorted(valid_update_statuses)}"
            ),
        }

    with _task_lock(queue_dir, task_id):
        task = _find_task(queue_dir, task_id, include_archived=True)

        if task is None:
            return _not_found(queue_dir, task_id)

        if task.get("_location") == LOCATION_ARCHIVE:
            return {"ok": False, "error": "task is archived and cannot be updated"}

        current_status = _stored_status(task)

        if current_status in TERMINAL_STATUSES:
            return {
                "ok": False,
                "error": f"Task is in terminal status {current_status!r} and cannot be updated",
            }

        target_agent = task.get("target_agent")
        if actor != target_agent and actor != OPERATOR_ACTOR:
            return {
                "ok": False,
                "error": (
                    f"actor {actor!r} is not the target agent for this task "
                    f"({target_agent!r}) and may not update it."
                ),
            }

        # A sweep names the agent it is acting for, and that name has to be right — an
        # operator closing the wrong task should be told, not have the mistake recorded as
        # deliberate. Checked here, under the lock, against the task actually being written.
        if on_behalf_of is not None and on_behalf_of != target_agent:
            return {
                "ok": False,
                "error": (
                    f"on_behalf_of {on_behalf_of!r} is not the target agent for this task "
                    f"({target_agent!r})."
                ),
            }

        allowed_from = VALID_TRANSITIONS.get(status, set())
        if current_status not in allowed_from:
            return {
                "ok": False,
                "error": (
                    f"Invalid transition: {current_status!r} → {status!r}. "
                    f"Allowed from: {sorted(allowed_from)}"
                ),
            }

        now = _now()
        task["status"] = status

        if status in {"completed", "failed"}:
            if task.get("result") is None:
                task["result"] = {}
            task["result"]["completed_by"] = actor
            task["result"]["completed_at"] = now
            if output is not None:
                task["result"]["output"] = output

        history_entry = {
            "timestamp": now,
            "status": status,
            "actor": actor,
            "note": note,
        }
        if on_behalf_of is not None:
            history_entry["on_behalf_of"] = on_behalf_of
        _attribute(history_entry, channel)
        if task.get("history") is None:
            task["history"] = []
        task["history"].append(history_entry)

        # retry_policy is owned by the task-dispatcher — never modify it
        path = task.pop("_path")
        _write_task_atomic(path, task)
        events.emit(
            queue_dir,
            task,
            current_status,
            status,
            actor,
            channel=channel,
            on_behalf_of=on_behalf_of,
        )

    logger.info(
        "task.transition id=%s %s→%s actor=%s%s",
        task_id[:8],
        current_status,
        status,
        actor,
        f" on_behalf_of={on_behalf_of}" if on_behalf_of else "",
    )
    return {"ok": True, "task_id": task_id}


def _auto_close_originating_task(
    originating_task_id: str,
    source_agent: str,
    target_agent: str,
    new_task_id: str,
    queue_dir: str,
    new_task_summary: str = "",
) -> str | None:
    """
    Fail-safe: close a request task when its return task is submitted.

    The problem it solves: the agent that does the work is not the agent that closes the
    record of it. A build agent submits an audit request targeting `security`; security
    files the audit and submits a return task; nobody closes the request, because the build
    agent is not its target agent and may not update it. 14 audit tasks accumulated that way
    between 2026-07-19 and 2026-08-15.

    Fires only on the *return shape*: the new task must be addressed back to whoever asked.

        parent.target_agent == new.source_agent    # I did the parent's work
        parent.source_agent == new.target_agent    # and I am answering the asker

    BOTH are required, and the second one is not optional bookkeeping — it is the fix for a
    bug this feature shipped with. `originating_task_id` is overloaded: it means "inherit
    workflow_mode from this parent" on a *forward* request as much as "this is the return
    for that request" on a return. `shared-build-pre-audit` Step 4 has always told the build
    agent to pass its own build task when submitting the audit request, purely for
    workflow_mode inheritance. Under the first condition alone that looks identical to a
    return — parent build task targets developer, developer submits — so the very first
    audit request filed after v0.6.0 shipped auto-closed its own in-flight build task, and
    terminal tasks are immutable, so it could not be reopened. (2026-08-16, live.)

    Checking the pair distinguishes them: a genuine return is symmetric (audit task
    developer→security, return security→developer), while a forward request is not
    (build task research→developer, request developer→security — `research != security`).

    The first condition is also what keeps this from being a cross-agent close primitive —
    agent A naming agent B's task as its parent must not close it. It is checked here
    explicitly rather than relying on update_task_handler's ownership check, which also
    admits OPERATOR_ACTOR: a caller submitting as source_agent="operator" would otherwise be
    able to close anyone's task.

    Deliberately narrower than "any non-terminal parent" (see AUTO_CLOSE_FROM_STATUSES).

    Returns the parent's id if it was closed, else None. Never raises — the auto-close is a
    convenience, and a failure here must not fail the submit that triggered it.
    """
    try:
        parent = _find_task(queue_dir, originating_task_id, include_archived=True)

        if parent is None:
            logger.warning(
                "auto-close skipped: originating task %s not found", originating_task_id[:8]
            )
            return None
        if parent.get("_location") == LOCATION_ARCHIVE:
            return None

        parent_status = parent.get("status")
        if parent_status not in AUTO_CLOSE_FROM_STATUSES:
            return None

        # The return shape, both halves. See the docstring — dropping the second check is
        # what closed an in-flight build task on 2026-08-16.
        if parent.get("target_agent") != source_agent:
            return None
        if parent.get("source_agent") != target_agent:
            logger.info(
                "auto-close skipped: %s is a forward request, not a return "
                "(parent asked by %r, this task is addressed to %r)",
                originating_task_id[:8],
                parent.get("source_agent"),
                target_agent,
            )
            return None

        # Carry the return task's summary into the note. The auto-close always wins the
        # race against the answering agent's own explicit close — it fires during
        # submit_task of the return task, which necessarily precedes that call — so this
        # note is what the history actually ends up recording, and the agent's own wording
        # never lands. Without the summary the trail reads "auto-closed: return task
        # <uuid> submitted", which says a reply happened but not what it said.
        note = f"auto-closed: return task {new_task_id} submitted"
        if new_task_summary:
            note = f"{note} — {new_task_summary}"

        # Walk approved → in-progress first. `completed` is only reachable from
        # `in-progress` (VALID_TRANSITIONS), and going through the real transition rather
        # than writing the status directly keeps the history legible: the record shows the
        # task was claimed and then closed, not teleported.
        if parent_status == "approved":
            claim = update_task_handler(
                task_id=originating_task_id,
                status="in-progress",
                actor=source_agent,
                note=note,
                queue_dir=queue_dir,
            )
            if not claim.get("ok"):
                logger.warning(
                    "auto-close skipped: could not claim %s — %s",
                    originating_task_id[:8],
                    claim.get("error"),
                )
                return None

        result = update_task_handler(
            task_id=originating_task_id,
            status="completed",
            actor=source_agent,
            note=note,
            queue_dir=queue_dir,
        )
        if not result.get("ok"):
            logger.warning(
                "auto-close failed for %s — %s", originating_task_id[:8], result.get("error")
            )
            return None

        logger.info(
            "task.auto_close id=%s actor=%s trigger=%s",
            originating_task_id[:8],
            source_agent,
            new_task_id[:8],
        )
        return originating_task_id
    except Exception:
        logger.warning(
            "auto-close raised for originating task %s — submit unaffected",
            originating_task_id[:8],
            exc_info=True,
        )
        return None


def set_task_status_handler(
    task_id: str,
    status: str | None,
    actor: str,
    note: str = "",
    allow_override: bool = False,
    queue_dir: str | None = None,
    enforce_ownership: bool = False,
    channel: str | None = None,
    *,
    require_current: str | None = None,
    restore_parked_from: bool = False,
) -> dict:
    """
    Operator-facing status change. Broader than update_task but audited and bounded:

      - submitted/pending-approval → approved
      - any non-terminal          → cancelled
      - any non-terminal          → parked
      - any non-terminal → any non-terminal (only with allow_override=True; the
        deliberate "advance a missed task" override — a non-empty note is required)
      - any *unrecognised* status → any valid status (only with allow_override=True and
        a non-empty note; the repair path for records written outside this server)

    Parking records the prior status in `parked_from` so unpark_task can restore it; the
    key is cleared on the way out. Terminal tasks (completed/failed/cancelled) are
    immutable. Archived tasks cannot be mutated. Every change appends a history entry.

    enforce_ownership restricts the change to the task's own target_agent (or the
    operator). It is off by default because the control routes are an operator surface and
    the direct handler calls predate any ownership rule; the MCP park/unpark tools pass it
    on, which is what lets an agent pause its own work without being able to pause anyone
    else's. The remaining transitions this handler serves stay operator-only, so they never
    reach it with it set. With it set, a non-operator actor is further held to the agent
    path: no parking from AGENT_PARK_REFUSED_FROM, and unparking only to `parked_from`.

    require_current and restore_parked_from exist for unpark_task, and both are resolved
    from the record read under the lock, never from an earlier read. require_current
    refuses the change unless the task is in that status now. restore_parked_from (with
    status=None) takes the target from the locked record's `parked_from`, so the caller
    cannot act on a target that a concurrent change has already made stale.
    """
    if queue_dir is None:
        queue_dir = os.environ.get("TASK_QUEUE_DIR", "/task-queue")

    try:
        uuid.UUID(task_id)
    except ValueError:
        return {"ok": False, "error": "invalid task_id format"}

    if restore_parked_from:
        if status is not None:
            return {
                "ok": False,
                "error": "restore_parked_from and an explicit status are mutually exclusive",
            }
    elif not isinstance(status, str) or status not in VALID_STATUSES:
        return {
            "ok": False,
            "error": (
                f"Invalid status: {repr(status)[:64]}. Must be one of: {sorted(VALID_STATUSES)}"
            ),
        }

    if not actor or not actor.strip():
        return {"ok": False, "error": "actor must not be empty"}

    with _task_lock(queue_dir, task_id):
        task = _find_task(queue_dir, task_id, include_archived=True)

        if task is None:
            return _not_found(queue_dir, task_id)

        current_status = _stored_status(task)

        # First, and under the lock: an unpark that lost a race to another unpark finds the
        # task already moved and stops here. Before 0.20.0 it fell through to the operator
        # rules below, carrying a target chosen from a stale read.
        if require_current is not None and current_status != require_current:
            return {
                "ok": False,
                "error": f"task is not {require_current} (status: {repr(current_status)[:64]})",
            }

        if task.get("_location") == LOCATION_ARCHIVE:
            return {"ok": False, "error": "task is archived and cannot be updated"}

        if current_status in TERMINAL_STATUSES:
            return {
                "ok": False,
                "error": f"Task is in terminal status {current_status!r} and cannot be updated",
            }

        if restore_parked_from:
            status = task.get(PARKED_FROM_KEY)
            if not status:
                return {
                    "ok": False,
                    "error": (
                        "task has no recorded parked_from status — pass an explicit status "
                        f"to unpark it. Valid statuses: {sorted(NON_TERMINAL_STATUSES)}"
                    ),
                }
            # parked_from is read from disk: a list or mapping there is unhashable, and the
            # set lookup raised TypeError instead of refusing. The echoed value is cut.
            if not isinstance(status, str) or status not in VALID_STATUSES:
                return {
                    "ok": False,
                    "error": (
                        f"Invalid status: {repr(status)[:64]}. "
                        f"Must be one of: {sorted(VALID_STATUSES)}"
                    ),
                }
            note = note or f"Unparked by {actor} (→ {status})"

        # A target equal to the current status moves nothing, but it still wrote an
        # "Unparked" history entry and reported ok with the task left parked (a hand-written
        # `parked_from: parked`, or an explicit status="parked"). Refuse it instead.
        if require_current is not None and status == current_status:
            return {
                "ok": False,
                "error": (
                    f"task is already {current_status!r}: pass an explicit status to move it. "
                    f"Valid statuses: {sorted(NON_TERMINAL_STATUSES - {current_status})}"
                ),
            }

        if enforce_ownership:
            owner = task.get("target_agent")
            if actor != owner and actor != OPERATOR_ACTOR:
                return {
                    "ok": False,
                    "error": (
                        f"actor {actor!r} is not the target agent for this task "
                        f"({owner!r}) and may not park or unpark it."
                    ),
                }

            # Agent path. Checked here, under the lock, rather than in the wrappers: the
            # wrappers read the task before the lock is taken, so a check made there could
            # be validated against a parked_from that has since changed.
            if actor != OPERATOR_ACTOR:
                if status == "parked" and current_status in AGENT_PARK_REFUSED_FROM:
                    return {
                        "ok": False,
                        "error": (
                            f"an agent may not park a task in status {current_status!r} — "
                            "it has not been cleared to start. Ask the operator to park it."
                        ),
                    }
                if current_status == "parked" and status != task.get(PARKED_FROM_KEY):
                    return {
                        "ok": False,
                        "error": (
                            "an agent may only unpark a task to the status it was parked "
                            f"from ({task.get(PARKED_FROM_KEY)!r}), not {status!r}. Ask the "
                            "operator to move it anywhere else."
                        ),
                    }

        standard_ok = current_status in OPERATOR_TRANSITIONS.get(status, set())
        override_ok = (
            allow_override
            and status in NON_TERMINAL_STATUSES
            and current_status in NON_TERMINAL_STATUSES
        )
        # Repair path: a record whose current status is not in our vocabulary at all (e.g.
        # `complete` vs `completed`, or the dispatcher's `routing-failed`) is unreachable by
        # every other branch — standard_ok needs it in an OPERATOR_TRANSITIONS set and
        # override_ok needs it in NON_TERMINAL_STATUSES. Written by a direct-YAML writer,
        # such a task is otherwise permanently stuck. This is the narrowest unsticking that
        # loosens no legitimate transition: it requires an explicit override plus a note,
        # and only ever moves *out of* an invalid status.
        repair_ok = allow_override and current_status not in VALID_STATUSES

        if not (standard_ok or override_ok or repair_ok):
            error = (
                f"Invalid operator transition: {current_status!r} → {status!r}. "
                f"Standard targets: approved (from submitted/pending-approval), "
                f"cancelled or parked (from any non-terminal). For other non-terminal moves "
                f"pass allow_override=True."
            )
            # If this exact transition is one the agent-facing update_task tool accepts
            # (e.g. in-progress→completed, approved→in-progress, or →failed), point the
            # caller there. set_task_status is operator-only and structurally cannot reach
            # terminal statuses even with allow_override — the forward
            # in-progress→completed path lives on update_task. Naming it here is what
            # actually unblocks agents that hit this wall instead of retrying override.
            if current_status in VALID_TRANSITIONS.get(status, set()):
                error += (
                    " This transition is available via update_task (agent-facing) — "
                    "set_task_status is operator-only and cannot reach terminal statuses "
                    "via override."
                )
            return {"ok": False, "error": error}

        if (override_ok or repair_ok) and not standard_ok and not (note and note.strip()):
            return {
                "ok": False,
                "error": "an override transition requires a non-empty note for the audit trail",
            }

        now = _now()
        task["status"] = status

        # Parking records where to return to; leaving parked clears the marker so it can
        # never go stale and point at a status the task is no longer in.
        if status == "parked":
            if current_status != "parked":
                task[PARKED_FROM_KEY] = current_status
        else:
            task.pop(PARKED_FROM_KEY, None)

        if status in TERMINAL_STATUSES:
            if task.get("result") is None:
                task["result"] = {}
            task["result"]["completed_by"] = actor
            task["result"]["completed_at"] = now

        history_entry = {
            "timestamp": now,
            "status": status,
            "actor": actor,
            "note": note,
        }
        if (override_ok or repair_ok) and not standard_ok:
            history_entry["override"] = True
        if repair_ok:
            history_entry["repaired_from"] = current_status
        _attribute(history_entry, channel)
        if task.get("history") is None:
            task["history"] = []
        task["history"].append(history_entry)

        # retry_policy is owned by the task-dispatcher — never modify it
        path = task.pop("_path")
        _write_task_atomic(path, task)
        events.emit(queue_dir, task, current_status, status, actor, channel=channel)

    logger.info(
        "task.operator_transition id=%s %s→%s actor=%s override=%s",
        task_id[:8],
        current_status,
        status,
        actor,
        (override_ok or repair_ok) and not standard_ok,
    )
    return {"ok": True, "task_id": task_id}


def cancel_task_handler(
    task_id: str,
    actor: str,
    note: str = "",
    queue_dir: str | None = None,
    channel: str | None = None,
) -> dict:
    """
    Cancel a task: a graceful, audited terminal state for stale/unwanted tasks.
    Recoverable as a record (the YAML stays on disk) but, like any terminal status,
    cannot be transitioned out of. Thin wrapper over set_task_status_handler.
    """
    return set_task_status_handler(
        task_id=task_id,
        status="cancelled",
        actor=actor,
        note=note or "Cancelled by operator",
        queue_dir=queue_dir,
        channel=channel,
    )


def park_task_handler(
    task_id: str,
    actor: str,
    note: str = "",
    queue_dir: str | None = None,
    enforce_ownership: bool = False,
    channel: str | None = None,
) -> dict:
    """
    Park a task: pause it without hiding it. The YAML stays exactly where it is and the
    task keeps appearing in list_tasks — only its status changes, so the dispatcher's
    pickup loops (which match `submitted` and `routing-failed`) skip it and nothing sweeps
    it at TTL. The prior status is recorded in `parked_from` for unpark_task.

    With enforce_ownership, an agent may not park a task it has not been cleared to start
    (submitted, pending-approval, routing-failed); see AGENT_PARK_REFUSED_FROM.

    Thin wrapper over set_task_status_handler, same as cancel_task.
    """
    return set_task_status_handler(
        task_id=task_id,
        status="parked",
        actor=actor,
        note=note or f"Parked by {actor}",
        queue_dir=queue_dir,
        enforce_ownership=enforce_ownership,
        channel=channel,
    )


def unpark_task_handler(
    task_id: str,
    actor: str,
    note: str = "",
    status: str | None = None,
    queue_dir: str | None = None,
    enforce_ownership: bool = False,
    channel: str | None = None,
) -> dict:
    """
    Unpark a task, returning it to the status it was parked from. Pass `status` to send it
    somewhere else instead. Errors if the task is not parked, or if it carries no
    `parked_from` (a task parked before this field existed, or by a direct-YAML writer) and
    no explicit status was given.

    With enforce_ownership, an agent may only restore `parked_from`: an explicit `status`
    that differs from it, or any unpark of a task with no `parked_from`, is refused and
    left to the operator. Otherwise park → unpark(status="approved") would let an agent
    approve its own task. That check is made under the lock in set_task_status_handler.

    The "is it parked" check and the `parked_from` lookup are both made under the lock, by
    set_task_status_handler (require_current, restore_parked_from). Of two racing unparks,
    the second finds the task no longer parked and is refused, so it never reaches a
    transition. History: until 0.20.0 both were read outside the lock, and the race was
    accepted twice (2026-08, and on a narrower premise on 2026-09-30) as at worst a
    redundant but valid transition. On the agent path it was not: the losing call fell
    through to the operator rules, and could land approved, cancelled or routing-failed.
    """
    status = status or None  # "" restores parked_from, as it always has
    return set_task_status_handler(
        task_id=task_id,
        status=status,
        actor=actor,
        # With no explicit status the target is only known under the lock, so the default
        # note for that case is written there.
        note=note or (f"Unparked by {actor} (→ {status})" if status else ""),
        allow_override=True,
        queue_dir=queue_dir,
        enforce_ownership=enforce_ownership,
        channel=channel,
        require_current="parked",
        restore_parked_from=status is None,
    )


def amend_task_handler(
    task_id: str,
    amendment: str,
    actor: str,
    reason: str = "",
    queue_dir: str | None = None,
    channel: str | None = None,
) -> dict:
    """
    Append an amendment to a queued task. Append-only by construction: the original
    `payload.description` is never mutated, so the record of what the task was originally
    asked to do survives every correction.

    Authorization: the task's `source_agent` or the operator. The *target* agent is
    rejected — it must not be able to rewrite the instructions it was handed.

    Amending an in-progress task is permitted (it is the case that matters most), but the
    response carries `agent_may_have_started` so the caller knows the agent may already
    have read the original and needs telling out of band.
    """
    if queue_dir is None:
        queue_dir = os.environ.get("TASK_QUEUE_DIR", "/task-queue")

    try:
        uuid.UUID(task_id)
    except ValueError:
        return {"ok": False, "error": "invalid task_id format"}

    if not actor or not actor.strip():
        return {"ok": False, "error": "actor must not be empty"}

    if not amendment or not amendment.strip():
        return {"ok": False, "error": "amendment must not be empty"}

    if len(amendment) > MAX_AMENDMENT_CHARS:
        return {
            "ok": False,
            "error": (
                f"amendment is {len(amendment)} chars, over the {MAX_AMENDMENT_CHARS} limit. "
                f"Cancel and re-queue the task rather than accreting a large correction."
            ),
        }

    with _task_lock(queue_dir, task_id):
        task = _find_task(queue_dir, task_id, include_archived=True)

        if task is None:
            return _not_found(queue_dir, task_id)

        if task.get("_location") == LOCATION_ARCHIVE:
            return {"ok": False, "error": "task is archived and cannot be amended"}

        current_status = _stored_status(task)
        if current_status in TERMINAL_STATUSES:
            return {
                "ok": False,
                "error": f"Task is in terminal status {current_status!r} and cannot be amended",
            }

        source_agent = task.get("source_agent")
        if actor != source_agent and actor != OPERATOR_ACTOR:
            return {
                "ok": False,
                "error": (
                    f"actor {actor!r} may not amend this task. Only its source_agent "
                    f"({source_agent!r}) or {OPERATOR_ACTOR!r} may amend — the target agent "
                    f"must not rewrite its own instructions."
                ),
            }

        payload = task.get("payload")
        if not isinstance(payload, dict):
            payload = {}
            task["payload"] = payload

        amendments = payload.get("amendments")
        if not isinstance(amendments, list):
            amendments = []
            payload["amendments"] = amendments

        if len(amendments) >= MAX_AMENDMENTS:
            return {
                "ok": False,
                "error": (
                    f"task already has {len(amendments)} amendments (limit {MAX_AMENDMENTS}). "
                    f"Cancel and re-queue rather than accreting further."
                ),
            }

        now = _now()
        amendments.append(
            _attribute(
                {
                    "timestamp": now,
                    "actor": actor,
                    "reason": reason,
                    "text": amendment,
                },
                channel,
            )
        )

        history_entry = {
            "timestamp": now,
            "status": current_status,
            "actor": actor,
            "note": reason or "Task amended",
            "action": "amend",
        }
        _attribute(history_entry, channel)
        if task.get("history") is None:
            task["history"] = []
        task["history"].append(history_entry)

        # retry_policy is owned by the task-dispatcher — never modify it
        path = task.pop("_path")
        _write_task_atomic(path, task)
        events.emit(
            queue_dir,
            task,
            current_status,
            current_status,
            actor,
            channel=channel,
            action=events.ACTION_AMEND,
        )

    logger.info(
        "task.amend id=%s actor=%s count=%d status=%s",
        task_id[:8],
        actor,
        len(amendments),
        current_status,
    )
    return {
        "ok": True,
        "task_id": task_id,
        "amendment_count": len(amendments),
        "agent_may_have_started": current_status == "in-progress",
    }


def requeue_dead_letter_handler(
    task_id: str,
    actor: str,
    note: str = "",
    queue_dir: str | None = None,
    channel: str | None = None,
) -> dict:
    """
    Move a dead-lettered task back into the active queue at `submitted`.

    OPERATOR ONLY. This is the one path in the whole module that walks a record out of a
    terminal status, and it exists because the alternative — a dropped task being
    unrecoverable except by hand-editing YAML — is what let seventeen of them sit for
    three months. Resurrecting work is an operator judgement in the same way cancelling it
    is; an agent must not be able to bring back its own dropped request, or a routing bug
    becomes an agent-driven retry loop with no ceiling. The gate is enforced one level up,
    in server.py, on both surfaces that reach this handler: the MCP tool is refused for any
    resolved agent identity by the same `require_operator_surface` that gates
    set_task_status, and the HTTP route requires a client token with the `operator-write`
    scope.

    The terminal-immutability rule is not weakened by this. It is scoped to the
    dead-letter directory and nowhere else: the record is looked up ONLY under
    `dead-letters/`, so a `failed` task in the queue root or in `archive/` is not
    reachable here however its id is spelled. A dead letter's `failed` status is the
    dispatcher's record of exhausting its retries, not an agent's judgement that the work
    is over.

    What changes: status → `submitted`, `failed_reason` dropped, `retry_policy` reset to
    a fresh `{next_retry_at: None, retry_count: 0}` — the whole block, since leaving a
    `last_failure_reason` and a long-past `next_retry_at` behind would describe a failure
    that is no longer this task's state. `created` is NOT refreshed: when the work was
    first asked for is the record, and rewriting it to make the age look better is exactly
    the thing that made this backlog invisible. `alert_state` is left alone — the
    dispatcher owns it.

    NOTE the root cause is not fixed by this. Requeueing one of the seventeen tasks that
    were dropped for `Invalid or missing build_name in payload: 'unknown'` sends it back
    through the same routing that rejected it, and it will dead-letter again after three
    retries. That bug is vikunja#63/#169. Amend the task's payload first, or expect it
    back.

    Returns {ok, task_id, filename, requeued_from} or {ok: false, error}.
    """
    if queue_dir is None:
        queue_dir = os.environ.get("TASK_QUEUE_DIR", "/task-queue")

    try:
        uuid.UUID(task_id)
    except ValueError:
        return {"ok": False, "error": "invalid task_id format"}

    if not actor or not actor.strip():
        return {"ok": False, "error": "actor must not be empty"}

    with _task_lock(queue_dir, task_id):
        task = _find_dead_letter(queue_dir, task_id)
        if task is None:
            return {"ok": False, "error": "not found"}

        src = task.pop("_path")
        dest = os.path.join(queue_dir, os.path.basename(src))

        # A live file under the same name means some other record already occupies this
        # slot in the queue root. Overwriting it would destroy live work to recover dead
        # work, so refuse and let an operator look.
        #
        # SECURITY[accepted]: this is a check-then-act, not an atomic guard. `_task_lock`
        # is keyed on the DEAD-LETTERED TASK'S id, not on `dest`, so it serialises against
        # another requeue of this same task and nothing else. Between this `os.path.exists`
        # and the `os.rename` inside `_write_task_atomic` — which overwrites unconditionally
        # on POSIX — another writer (most plausibly `submit_task`) could create `dest`, and
        # the rename would clobber it silently.
        #
        # Accepted because the window is bounded by filename entropy: names are
        # `<YYYYMMDD-HHMMSS>-<id8>.yml`, so a real collision needs the same second AND the
        # same 8 hex characters of a different UUID, which in practice means the same task.
        # It is also not attacker-reachable — requeue is operator-only and `dead-letters/`
        # is not agent-writable — so the exposure is data integrity, not privilege.
        #
        # NOTE FOR WHOEVER TOUCHES THIS NEXT: wrapping the existence check in a try/except,
        # or hardening it in place, does NOT close the gap. Only a lock keyed on `dest`, or
        # an `O_EXCL` create of `dest` before the write, would. Do not read the presence of
        # this check as evidence the race is handled.
        # (audit 2026-08-29/agent-workflow-interop-2026-08-phase1, F-01 LOW, confirmed
        # no-action; originally self-flagged in the audit request's Known Risks #3.)
        if os.path.exists(dest):
            return {
                "ok": False,
                "error": (
                    f"cannot requeue: {os.path.basename(dest)} already exists in the "
                    f"queue root. Resolve the collision by hand."
                ),
            }

        now = _now()
        previous_status = task.get("status")
        failed_reason = task.pop("failed_reason", None)
        task["status"] = "submitted"
        task["retry_policy"] = {"next_retry_at": None, "retry_count": 0}

        history_entry = {
            "timestamp": now,
            "status": "submitted",
            "actor": actor,
            "note": note or "Requeued from dead-letters",
            "action": "requeue",
            "requeued_from": LOCATION_DEAD_LETTER,
        }
        if isinstance(failed_reason, dict) and failed_reason.get("reason"):
            # The reason it was dropped survives its own field being cleared. Without
            # this, a requeued task carries no trace of why it was ever dead, and the
            # second drop reads as the first.
            history_entry["cleared_failed_reason"] = failed_reason["reason"]
        _attribute(history_entry, channel)
        if task.get("history") is None:
            task["history"] = []
        task["history"].append(history_entry)

        # Write the destination first, then unlink the source: a crash between the two
        # leaves the task visible in both places, which an operator can see and fix. The
        # reverse order can lose it entirely. Same order the dispatcher uses on the way in.
        _write_task_atomic(dest, task)
        os.remove(src)
        events.emit(
            queue_dir,
            task,
            previous_status,
            "submitted",
            actor,
            channel=channel,
            action=events.ACTION_REQUEUE,
        )

    logger.info(
        "task.requeue id=%s %s→submitted actor=%s from=%s",
        task_id[:8],
        previous_status,
        actor,
        LOCATION_DEAD_LETTER,
    )
    return {
        "ok": True,
        "task_id": task_id,
        "filename": os.path.basename(dest),
        "requeued_from": LOCATION_DEAD_LETTER,
    }
