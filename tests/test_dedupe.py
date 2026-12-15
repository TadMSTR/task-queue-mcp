"""
dedupe_key on submit_task: a repeat submit from the same source to the same target with the
same key is absorbed into the open, unclaimed task (repo-watch-2026-12 p1, #1680 (id 1763)).

The cross-agent suppression case is in test_adversarial.py, with the other ownership tests.
"""

import glob
import os
import sys
import threading
import time
from datetime import datetime

import pytest
import yaml

import src.tools.queue as queue_mod
from src.tools.queue import (
    DEDUPE_ABSORB_STATUSES,
    DEDUPE_RECENT_MAX,
    MAX_AMENDMENT_CHARS,
    get_task_handler,
    submit_task_handler,
    update_task_handler,
)

KEY = "dependabot:tadmstr/task-queue-mcp"


def submit(tmp_path, **kwargs) -> dict:
    defaults = dict(
        source_agent="repo-watch",
        target_agent="developer",
        task_type="review",
        summary="Dependabot sweep",
        description="Sweep the live state of the open Dependabot PRs.",
        queue_dir=str(tmp_path),
        dedupe_key=KEY,
    )
    defaults.update(kwargs)
    return submit_task_handler(**defaults)


def task_files(tmp_path) -> list[str]:
    return sorted(glob.glob(os.path.join(str(tmp_path), "*.yml")))


def on_disk(tmp_path, task_id) -> dict:
    for path in task_files(tmp_path):
        data = yaml.safe_load(open(path))
        if data["id"] == task_id:
            return data
    raise AssertionError(f"{task_id} not on disk")


def set_status(tmp_path, task_id, status) -> None:
    """Write a status directly, as the dispatcher and operator paths do."""
    for path in task_files(tmp_path):
        data = yaml.safe_load(open(path))
        if data["id"] == task_id:
            data["status"] = status
            with open(path, "w") as f:
                yaml.dump(data, f, default_flow_style=False, sort_keys=False)
            return
    raise AssertionError(f"{task_id} not on disk")


# ---------------------------------------------------------------------------
# Create and absorb
# ---------------------------------------------------------------------------


def test_first_submit_creates_and_stores_the_key(tmp_path):
    r = submit(tmp_path)

    assert r["ok"] is True
    assert r["absorbed"] is False
    data = on_disk(tmp_path, r["task_id"])
    assert data["dedupe_key"] == KEY
    assert "dedupe" not in data


def test_submit_without_a_key_is_unchanged(tmp_path):
    r = submit(tmp_path, dedupe_key=None)
    again = submit(tmp_path, dedupe_key=None)

    assert "absorbed" not in r
    assert r["task_id"] != again["task_id"]
    assert len(task_files(tmp_path)) == 2
    assert "dedupe_key" not in on_disk(tmp_path, r["task_id"])


def test_key_is_stripped(tmp_path):
    first = submit(tmp_path, dedupe_key=f"  {KEY}\n")
    second = submit(tmp_path)

    assert on_disk(tmp_path, first["task_id"])["dedupe_key"] == KEY
    assert second["absorbed"] is True


@pytest.mark.parametrize("status", sorted(DEDUPE_ABSORB_STATUSES))
def test_repeat_is_absorbed_into_an_unclaimed_task(tmp_path, status):
    first = submit(tmp_path, description="original")
    if status != "submitted":
        set_status(tmp_path, first["task_id"], status)

    second = submit(tmp_path, summary="Dependabot sweep (run 2)", description="newer")

    assert second == {
        "ok": True,
        "task_id": first["task_id"],
        "absorbed": True,
        "absorbed_count": 1,
    }
    assert len(task_files(tmp_path)) == 1
    data = on_disk(tmp_path, first["task_id"])
    assert data["status"] == status
    assert data["payload"]["description"] == "original"
    assert data["summary"] == "Dependabot sweep"
    block = data["dedupe"]
    assert block["key"] == KEY
    assert block["absorbed_count"] == 1
    assert isinstance(block["last_absorbed_at"], datetime)
    assert block["recent"] == [
        {
            "at": block["last_absorbed_at"],
            "summary": "Dependabot sweep (run 2)",
            "description": "newer",
        }
    ]


def test_absorb_writes_no_history_entry(tmp_path):
    first = submit(tmp_path)
    before = on_disk(tmp_path, first["task_id"])["history"]

    submit(tmp_path)

    assert on_disk(tmp_path, first["task_id"])["history"] == before


def test_absorb_emits_no_event(tmp_path, monkeypatch):
    calls = []
    first = submit(tmp_path)
    monkeypatch.setattr(queue_mod.events, "emit", lambda *a, **k: calls.append(a))

    submit(tmp_path)

    assert calls == []
    assert first["absorbed"] is False


def test_in_progress_match_creates_a_new_task_which_takes_later_repeats(tmp_path):
    first = submit(tmp_path)
    set_status(tmp_path, first["task_id"], "approved")
    claimed = update_task_handler(
        first["task_id"], "in-progress", actor="developer", queue_dir=str(tmp_path)
    )
    assert claimed["ok"] is True

    second = submit(tmp_path)
    third = submit(tmp_path)

    assert second["absorbed"] is False
    assert second["task_id"] != first["task_id"]
    assert third["absorbed"] is True
    assert third["task_id"] == second["task_id"]
    assert "dedupe" not in on_disk(tmp_path, first["task_id"])


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled", "routing-failed"])
def test_terminal_or_routing_failed_match_creates_a_new_task(tmp_path, status):
    first = submit(tmp_path)
    set_status(tmp_path, first["task_id"], status)

    second = submit(tmp_path)

    assert second["absorbed"] is False
    assert second["task_id"] != first["task_id"]
    assert "dedupe" not in on_disk(tmp_path, first["task_id"])


@pytest.mark.parametrize("dirname", ["archive", "dead-letters"])
def test_archived_and_dead_lettered_records_never_absorb(tmp_path, dirname):
    # Left `submitted`, so only the directory keeps them out.
    first = submit(tmp_path)
    moved = tmp_path / dirname
    moved.mkdir()
    path = task_files(tmp_path)[0]
    os.rename(path, moved / os.path.basename(path))

    again = submit(tmp_path)

    assert again["absorbed"] is False
    assert again["task_id"] != first["task_id"]


def test_different_target_is_not_absorbed(tmp_path):
    first = submit(tmp_path)
    other = submit(tmp_path, target_agent="sysadmin")

    assert other["absorbed"] is False
    assert other["task_id"] != first["task_id"]


def test_different_key_is_not_absorbed(tmp_path):
    first = submit(tmp_path)
    other = submit(tmp_path, dedupe_key="dependabot:tadmstr/agent-bus")

    assert other["absorbed"] is False
    assert other["task_id"] != first["task_id"]


def test_task_type_mismatch_is_refused_not_absorbed(tmp_path):
    first = submit(tmp_path, task_type="review")

    other = submit(tmp_path, task_type="fix")

    assert other["ok"] is False
    assert first["task_id"] in other["error"]
    assert len(task_files(tmp_path)) == 1
    assert "dedupe" not in on_disk(tmp_path, first["task_id"])


def test_oldest_open_match_absorbs(tmp_path):
    # Two open tasks with one key exist only if something wrote around the key lock;
    # the stable id is the older one.
    first = submit(tmp_path)
    second = submit_task_handler(
        source_agent="repo-watch",
        target_agent="developer",
        task_type="review",
        summary="s",
        description="d",
        queue_dir=str(tmp_path),
    )
    path = next(p for p in task_files(tmp_path) if second["task_id"][:8] in p)
    data = yaml.safe_load(open(path))
    data["dedupe_key"] = KEY
    yaml.dump(data, open(path, "w"), sort_keys=False)

    again = submit(tmp_path)

    assert again["task_id"] == first["task_id"]


# ---------------------------------------------------------------------------
# Priority and bounds
# ---------------------------------------------------------------------------


def test_priority_is_raised_on_absorb(tmp_path):
    first = submit(tmp_path, priority="normal")
    submit(tmp_path, priority="high")

    assert on_disk(tmp_path, first["task_id"])["payload"]["priority"] == "high"


def test_priority_is_never_lowered(tmp_path):
    first = submit(tmp_path, priority="high")
    submit(tmp_path, priority="normal")

    assert on_disk(tmp_path, first["task_id"])["payload"]["priority"] == "high"


def test_urgent_beats_high(tmp_path):
    first = submit(tmp_path, priority="high")
    submit(tmp_path, priority="urgent")
    submit(tmp_path, priority="high")

    assert on_disk(tmp_path, first["task_id"])["payload"]["priority"] == "urgent"


def test_recent_is_bounded_and_count_is_not(tmp_path):
    first = submit(tmp_path)
    for i in range(7):
        r = submit(tmp_path, summary=f"run {i}")
    assert r["absorbed_count"] == 7

    block = on_disk(tmp_path, first["task_id"])["dedupe"]
    assert block["absorbed_count"] == 7
    assert len(block["recent"]) == DEDUPE_RECENT_MAX
    assert [e["summary"] for e in block["recent"]] == [f"run {i}" for i in range(2, 7)]


def test_absorbed_text_is_truncated(tmp_path):
    first = submit(tmp_path)
    submit(tmp_path, summary="s" * (MAX_AMENDMENT_CHARS + 10), description="d" * 10_000)

    entry = on_disk(tmp_path, first["task_id"])["dedupe"]["recent"][0]
    assert len(entry["summary"]) == MAX_AMENDMENT_CHARS
    assert len(entry["description"]) == MAX_AMENDMENT_CHARS


def test_get_task_returns_the_key_and_block(tmp_path):
    first = submit(tmp_path)
    submit(tmp_path)

    got = get_task_handler(first["task_id"], queue_dir=str(tmp_path))

    assert got["dedupe_key"] == KEY
    assert got["dedupe"]["absorbed_count"] == 1


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("task_type", ["notify", "audit", "ticket_audit"])
def test_key_refused_on_lifecycle_types(tmp_path, task_type):
    r = submit(tmp_path, task_type=task_type)

    assert r["ok"] is False
    assert "dedupe_key is not allowed" in r["error"]
    assert task_files(tmp_path) == []


def test_key_refused_on_pre_audit(tmp_path):
    r = submit(
        tmp_path,
        source_agent="developer",
        task_type="pre_audit",
        build_name="b",
        audit_round=1,
        handoff_seq=0,
    )

    assert r["ok"] is False
    assert "dedupe_key is not allowed" in r["error"]
    assert task_files(tmp_path) == []


def test_key_refused_with_originating_task_id(tmp_path):
    r = submit(tmp_path, originating_task_id="00000000-0000-4000-8000-000000000000")

    assert r["ok"] is False
    assert "originating_task_id" in r["error"]
    assert task_files(tmp_path) == []


@pytest.mark.parametrize(
    "key",
    ["", "   ", "Dependabot:x", "has space", "k" * 129, "-leading", "/leading", "a\nb", 7],
)
def test_malformed_keys_are_refused(tmp_path, key):
    r = submit(tmp_path, dedupe_key=key)

    assert r["ok"] is False
    assert "Invalid dedupe_key" in r["error"]
    assert task_files(tmp_path) == []


def test_longest_key_is_accepted(tmp_path):
    assert submit(tmp_path, dedupe_key="k" * 128)["ok"] is True


def test_key_never_reaches_a_lock_path(tmp_path):
    submit(tmp_path, dedupe_key="a/../../escape")

    locks = os.listdir(tmp_path / ".locks")
    assert all(name.startswith("dedupe-") or name.endswith(".lock") for name in locks)
    assert not any("escape" in name for name in locks)
    assert not (tmp_path.parent / "escape").exists()


# ---------------------------------------------------------------------------
# Races
# ---------------------------------------------------------------------------


def _slow_scan(monkeypatch):
    """Widen the scan so, without the key lock, every thread would scan before any wrote."""
    real = queue_mod._load_dir

    def slow(*args, **kwargs):
        real(*args, **kwargs)
        time.sleep(0.05)

    monkeypatch.setattr(queue_mod, "_load_dir", slow)


def test_race_concurrent_submits_leave_one_task(tmp_path, monkeypatch):
    _slow_scan(monkeypatch)
    n = 8
    barrier = threading.Barrier(n)
    results: list[dict] = []

    def worker(i):
        barrier.wait()
        results.append(submit(tmp_path, summary=f"run {i}"))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert all(r["ok"] for r in results)
    assert len(task_files(tmp_path)) == 1
    assert len({r["task_id"] for r in results}) == 1
    assert sorted(r["absorbed"] for r in results) == [False] + [True] * (n - 1)
    data = yaml.safe_load(open(task_files(tmp_path)[0]))
    assert data["dedupe"]["absorbed_count"] == n - 1


def test_race_claim_between_scan_and_absorb_creates_a_new_task(tmp_path, monkeypatch):
    """The scan sees `approved`; the claim lands before the absorb takes the task lock."""
    first = submit(tmp_path)
    set_status(tmp_path, first["task_id"], "approved")
    real = queue_mod._load_dir

    def scan_then_claim(*args, **kwargs):
        real(*args, **kwargs)
        monkeypatch.setattr(queue_mod, "_load_dir", real)
        out = update_task_handler(
            first["task_id"], "in-progress", actor="developer", queue_dir=str(tmp_path)
        )
        assert out["ok"] is True

    monkeypatch.setattr(queue_mod, "_load_dir", scan_then_claim)

    second = submit(tmp_path)

    assert second["absorbed"] is False
    assert second["task_id"] != first["task_id"]
    claimed = on_disk(tmp_path, first["task_id"])
    assert claimed["status"] == "in-progress"
    assert "dedupe" not in claimed


def test_race_unlocked_writer_between_read_and_write_is_not_reverted(tmp_path, monkeypatch):
    """
    The dispatcher writes queue files without .locks/. If it moves the task just after the
    absorb has read it, the absorb must notice and re-read, not write its stale copy back.
    """
    first = submit(tmp_path)
    set_status(tmp_path, first["task_id"], "approved")
    real = queue_mod._load_task_file
    fired = []

    def read_then_dispatch(path):
        task = real(path)
        if not fired and sys._getframe(1).f_code.co_name == "_absorb":
            fired.append(1)
            time.sleep(0.01)  # an mtime the identity check can tell apart
            set_status(tmp_path, first["task_id"], "in-progress")
        return task

    monkeypatch.setattr(queue_mod, "_load_task_file", read_then_dispatch)

    second = submit(tmp_path)

    assert fired
    assert second["absorbed"] is False
    data = on_disk(tmp_path, first["task_id"])
    assert data["status"] == "in-progress"
    assert "dedupe" not in data


def test_race_unlocked_writer_after_the_read_forces_a_reread(tmp_path, monkeypatch):
    """The write lands after the absorb has read the record, while it builds the update."""
    first = submit(tmp_path)
    set_status(tmp_path, first["task_id"], "approved")
    real = queue_mod._now
    fired = []

    def now_then_dispatch():
        if not fired:
            fired.append(1)
            time.sleep(0.01)
            set_status(tmp_path, first["task_id"], "in-progress")
        return real()

    monkeypatch.setattr(queue_mod, "_now", now_then_dispatch)

    second = submit(tmp_path)

    assert fired
    assert second["absorbed"] is False
    data = on_disk(tmp_path, first["task_id"])
    assert data["status"] == "in-progress"
    assert "dedupe" not in data


def test_record_that_keeps_changing_is_left_alone(tmp_path, monkeypatch, caplog):
    first = submit(tmp_path)
    before = on_disk(tmp_path, first["task_id"])
    calls = iter(range(1000))
    monkeypatch.setattr(queue_mod, "_file_identity", lambda path: next(calls))

    with caplog.at_level("WARNING"):
        second = submit(tmp_path)

    assert second["absorbed"] is False
    assert on_disk(tmp_path, first["task_id"]) == before
    assert "task.absorb_skipped" in caplog.text


def test_race_absorb_against_claim_never_writes_into_in_progress(tmp_path):
    """
    Real threads, repeated. Absorb and claim both take the task lock, so they serialise;
    any absorb recorded on the claimed task must predate the claim.
    """
    for round_ in range(20):
        qdir = tmp_path / f"r{round_}"
        qdir.mkdir()
        first = submit(qdir)
        set_status(qdir, first["task_id"], "approved")
        barrier = threading.Barrier(2)
        results: dict = {}

        def absorb():
            barrier.wait()
            results["submit"] = submit(qdir)

        def claim():
            barrier.wait()
            results["claim"] = update_task_handler(
                first["task_id"], "in-progress", actor="developer", queue_dir=str(qdir)
            )

        threads = [threading.Thread(target=absorb), threading.Thread(target=claim)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert results["claim"]["ok"] is True
        data = on_disk(qdir, first["task_id"])
        assert data["status"] == "in-progress"
        claimed_at = next(h["timestamp"] for h in data["history"] if h["status"] == "in-progress")
        if results["submit"]["absorbed"]:
            assert results["submit"]["task_id"] == first["task_id"]
            assert data["dedupe"]["last_absorbed_at"] < claimed_at
        else:
            assert results["submit"]["task_id"] != first["task_id"]
            assert "dedupe" not in data


def test_record_archived_between_scan_and_absorb_creates_a_new_task(tmp_path, monkeypatch):
    first = submit(tmp_path)
    real = queue_mod._load_dir
    archive = tmp_path / "archive"
    archive.mkdir()

    def scan_then_archive(*args, **kwargs):
        real(*args, **kwargs)
        monkeypatch.setattr(queue_mod, "_load_dir", real)
        path = task_files(tmp_path)[0]
        os.rename(path, archive / os.path.basename(path))

    monkeypatch.setattr(queue_mod, "_load_dir", scan_then_archive)

    second = submit(tmp_path)

    assert second["absorbed"] is False
    assert second["task_id"] != first["task_id"]
    archived = yaml.safe_load(open(glob.glob(str(archive / "*.yml"))[0]))
    assert "dedupe" not in archived


@pytest.mark.parametrize(
    "field, value",
    [("status", ["approved"]), ("status", {"a": 1}), ("priority", ["high"]), ("priority", {})],
)
def test_malformed_keyed_record_does_not_block_later_submits(tmp_path, field, value):
    """A direct YAML writer can leave an unhashable value; one such record must not make
    every later submit with its key raise."""
    first = submit(tmp_path)
    path = task_files(tmp_path)[0]
    data = yaml.safe_load(open(path))
    if field == "status":
        data["status"] = value
    else:
        data["payload"]["priority"] = value
    yaml.dump(data, open(path, "w"), sort_keys=False)

    again = submit(tmp_path, priority="high")

    assert again["ok"] is True
    if field == "status":
        # Not an open status, so not a match: a new task.
        assert again["absorbed"] is False
        assert again["task_id"] != first["task_id"]
    else:
        # Still open; the unreadable priority is replaced by the submit's.
        assert again["absorbed"] is True
        assert on_disk(tmp_path, first["task_id"])["payload"]["priority"] == "high"
