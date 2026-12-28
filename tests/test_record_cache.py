"""
The listing cache (#1898 (id 1981)): parsed records reused across listings, validated by stat.

Every test drives the real handlers over a tmp_path queue. Most of them move the cache's
clock 10 s ahead (`aged`), so files a test has just written are outside RACY_WINDOW_NS and
the cache really serves them. Without that, every file a test writes is "racy" and parsed on
every listing, which is correct but tests nothing.

The property under test is record_cache.py's three rules: a change on disk by ANY writer is
seen by the next listing, and nothing that acts on a record reads it from the cache.
"""

import logging
import os
import threading
import time
import uuid
from datetime import UTC, datetime

import pytest
import yaml

import src.tools.queue as q
import src.tools.record_cache as rc
from src.server import _queue_summary
from src.tools.queue import (
    get_task_handler,
    list_tasks_handler,
    list_tasks_page_handler,
    update_task_handler,
)

AHEAD_NS = 10_000_000_000


@pytest.fixture
def aged(monkeypatch):
    """The cache's clock 10 s ahead: every file already on disk is outside the racy window."""
    monkeypatch.setattr(rc, "_clock_ns", lambda: time.time_ns() + AHEAD_NS)


@pytest.fixture
def parses(monkeypatch):
    """A list that collects the path of every file the loader parses."""
    seen: list[str] = []
    real = q._parse_task_file

    def counting(path):
        seen.append(path)
        return real(path)

    monkeypatch.setattr(q, "_parse_task_file", counting)
    return seen


def _record(status: str = "completed", summary: str = "aaaa", task_id: str | None = None) -> dict:
    return {
        "id": task_id or str(uuid.uuid4()),
        "created": datetime.now(UTC),
        "source_agent": "research",
        "target_agent": "developer",
        "task_type": "build",
        "status": status,
        "summary": summary,
        "ttl_days": 30,
        "payload": {"description": "d", "context_refs": ["/a"]},
        "history": [{"status": "submitted", "actor": "research", "note": "n"}],
    }


def _text(record: dict) -> str:
    return yaml.dump(record, default_flow_style=False, sort_keys=False)


def _write(directory, record: dict) -> str:
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(str(directory), f"20261228-120000-{record['id'][:8]}.yml")
    with open(path, "w") as f:
        f.write(_text(record))
    return path


def _replace_atomic(path: str, text: str) -> None:
    """The dispatcher's pattern: a tmp file renamed over the record."""
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def _summaries(queue_dir, **kw) -> dict[str, str]:
    return {t["id"]: t["summary"] for t in list_tasks_handler(queue_dir=str(queue_dir), **kw)}


def _statuses(queue_dir, **kw) -> dict[str, str]:
    return {t["id"]: t["status"] for t in list_tasks_handler(queue_dir=str(queue_dir), **kw)}


# ---------------------------------------------------------------------------
# 1. Nothing changed: nothing parsed
# ---------------------------------------------------------------------------


def test_second_listing_parses_nothing(tmp_path, aged, parses):
    for _ in range(5):
        _write(tmp_path, _record())
    first = list_tasks_page_handler(queue_dir=str(tmp_path))
    assert len(parses) == 5

    parses.clear()
    second = list_tasks_page_handler(queue_dir=str(tmp_path))
    assert parses == []
    assert second == first


def test_queue_summary_is_served_from_the_cache(tmp_path, aged, parses):
    for status in ("approved", "completed", "completed"):
        _write(tmp_path, _record(status=status))
    _write(tmp_path / "dead-letters", _record(status="failed"))
    first = _queue_summary(str(tmp_path))
    parses.clear()
    assert _queue_summary(str(tmp_path)) == first
    assert parses == []
    assert first["counts"] == {"approved": 1, "completed": 2}
    assert first["dead_letters"] == 1


@pytest.mark.parametrize("field", [1, 2, 3, 4], ids=["ino", "size", "mtime", "ctime"])
def test_each_identity_field_alone_invalidates(tmp_path, aged, parses, monkeypatch, field):
    # On a real filesystem a size or mtime change also moves ctime, so no other test can
    # show that each field counts on its own. Faked here, one field at a time (st_dev, 0, is
    # left out: a file can't change device without a new path in this layout).
    path = _write(tmp_path, _record())
    list_tasks_handler(queue_dir=str(tmp_path))
    st = os.stat(path)
    fields = [st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, st.st_size]
    ns = [st.st_atime_ns, st.st_mtime_ns, st.st_ctime_ns]
    if field == 1:
        fields[1] += 1
    elif field == 2:
        fields[6] += 1
    else:
        ns[field - 2] += 1
    # os.stat_result takes the int seconds, then the float seconds, then the _ns fields.
    fake = os.stat_result((*fields, *(n // 10**9 for n in ns), *(n / 10**9 for n in ns), *ns))
    real_stat = rc._stat
    monkeypatch.setattr(rc, "_stat", lambda p: fake if p == path else real_stat(p))
    parses.clear()
    list_tasks_handler(queue_dir=str(tmp_path))
    assert parses == [path]


def test_racy_file_is_parsed_on_every_listing(tmp_path, parses):
    # No `aged`: a file written just now is inside the window, and is never cached.
    _write(tmp_path, _record())
    list_tasks_handler(queue_dir=str(tmp_path))
    list_tasks_handler(queue_dir=str(tmp_path))
    assert len(parses) == 2


def test_debug_line_counts_hits_parsed_racy_and_evicted(tmp_path, monkeypatch, caplog):
    clock = {"ahead": AHEAD_NS}
    monkeypatch.setattr(rc, "_clock_ns", lambda: time.time_ns() + clock["ahead"])
    keep = _write(tmp_path, _record())
    gone = _write(tmp_path, _record())
    list_tasks_handler(queue_dir=str(tmp_path))
    os.remove(gone)
    _write(tmp_path, _record())

    with caplog.at_level(logging.DEBUG, logger="src.tools.record_cache"):
        list_tasks_handler(queue_dir=str(tmp_path))
    line = next(r.getMessage() for r in caplog.records if "record cache" in r.getMessage())
    # A hit, a new file parsed, the deleted one evicted.
    assert "hits=1 parsed=1 racy=0 evicted=1" in line
    assert os.path.exists(keep)

    clock["ahead"] = 0  # the real clock: every file here was written just now
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="src.tools.record_cache"):
        list_tasks_handler(queue_dir=str(tmp_path))
    line = next(r.getMessage() for r in caplog.records if "record cache" in r.getMessage())
    # Both racy: parsed, and dropped from the cache until they are older than the window.
    assert "hits=0 parsed=2 racy=2 evicted=2" in line


# ---------------------------------------------------------------------------
# 2. Out-of-process writer, atomic (tmp + os.replace)
# ---------------------------------------------------------------------------


def test_atomic_rewrite_with_same_size_and_mtime_is_seen(tmp_path, aged):
    record = _record(status="completed")
    path = _write(tmp_path, record)
    before = os.stat(path)
    assert _statuses(tmp_path) == {record["id"]: "completed"}

    _replace_atomic(path, _text({**record, "status": "cancelled"}))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = os.stat(path)
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    assert after.st_ino != before.st_ino

    assert _statuses(tmp_path) == {record["id"]: "cancelled"}


# ---------------------------------------------------------------------------
# 3. In-place rewrite, and the identity ctime can't tell apart
# ---------------------------------------------------------------------------


def test_in_place_rewrite_with_same_size_and_mtime_is_seen(tmp_path, aged):
    record = _record(status="completed")
    path = _write(tmp_path, record)
    before = os.stat(path)
    assert _statuses(tmp_path) == {record["id"]: "completed"}

    time.sleep(0.05)  # several coarse-clock ticks, so ctime can move
    with open(path, "r+") as f:
        f.write(_text({**record, "status": "cancelled"}))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = os.stat(path)
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    )
    assert after.st_ctime_ns != before.st_ctime_ns

    assert _statuses(tmp_path) == {record["id"]: "cancelled"}


def _rewrite_behind_an_unchanged_identity(tmp_path, monkeypatch) -> str:
    """A rewrite inside one clock tick: the stat the cache sees is byte-for-byte the old one.

    Built by patching the stat, since a real filesystem can't be made to produce it on
    demand. Returns the record id; the file on disk now says `cancelled`.
    """
    record = _record(status="completed")
    path = _write(tmp_path, record)
    frozen = os.stat(path)
    real_stat = rc._stat
    monkeypatch.setattr(rc, "_stat", lambda p: frozen if p == path else real_stat(p))
    assert _statuses(tmp_path) == {record["id"]: "completed"}
    with open(path, "r+") as f:
        f.write(_text({**record, "status": "cancelled"}))
    return record["id"]


def test_identical_identity_is_caught_by_the_racy_window(tmp_path, monkeypatch):
    # Real clock: the file's ctime is "now", inside RACY_WINDOW_NS, so it is re-parsed even
    # though every field of its identity is unchanged.
    task_id = _rewrite_behind_an_unchanged_identity(tmp_path, monkeypatch)
    assert _statuses(tmp_path) == {task_id: "cancelled"}


def test_old_mtime_with_a_recent_ctime_is_racy(tmp_path, monkeypatch):
    # A writer that sets mtime back (utime, `touch -d`, `cp -p`) still moves ctime to now.
    # The window is judged on the later of the two, so this file is not cached yet, and a
    # same-tick rewrite behind it is still seen.
    record = _record(status="completed")
    path = _write(tmp_path, record)
    hour_ago = time.time_ns() - 3600 * 1_000_000_000
    os.utime(path, ns=(hour_ago, hour_ago))
    frozen = os.stat(path)
    real_stat = rc._stat
    monkeypatch.setattr(rc, "_stat", lambda p: frozen if p == path else real_stat(p))
    assert _statuses(tmp_path) == {record["id"]: "completed"}
    with open(path, "r+") as f:
        f.write(_text({**record, "status": "cancelled"}))
    assert _statuses(tmp_path) == {record["id"]: "cancelled"}


def test_identical_identity_outside_the_window_is_served_from_cache(tmp_path, monkeypatch, aged):
    # The control for the test above: the same rewrite, with the clock past the window,
    # is NOT seen. So the window is the only thing that catches it, and it can't be removed.
    task_id = _rewrite_behind_an_unchanged_identity(tmp_path, monkeypatch)
    assert _statuses(tmp_path) == {task_id: "completed"}


# ---------------------------------------------------------------------------
# 4. Files appear, disappear and move
# ---------------------------------------------------------------------------


def test_new_deleted_and_archived_files(tmp_path, aged):
    a, b, c = _record(), _record(), _record()
    path_a = _write(tmp_path, a)
    path_b = _write(tmp_path, b)
    assert set(_statuses(tmp_path)) == {a["id"], b["id"]}

    _write(tmp_path, c)
    assert set(_statuses(tmp_path)) == {a["id"], b["id"], c["id"]}

    os.remove(path_a)
    os.makedirs(tmp_path / "archive")
    os.replace(path_b, tmp_path / "archive" / os.path.basename(path_b))
    assert set(_statuses(tmp_path)) == {c["id"]}

    rows = list_tasks_handler(queue_dir=str(tmp_path), include_archived=True)
    assert {(t["id"], t["queue_location"]) for t in rows} == {
        (b["id"], "archive"),
        (c["id"], "queue"),
    }


def test_missing_directory_lists_nothing(tmp_path, aged):
    assert list_tasks_handler(queue_dir=str(tmp_path / "absent")) == []


def test_dot_and_non_yml_names_are_skipped_like_glob(tmp_path, aged, parses):
    _write(tmp_path, _record())
    for name in (".hidden.yml", "x.yml.tmp", "notes.txt"):
        (tmp_path / name).write_text(_text(_record()))
    assert len(list_tasks_handler(queue_dir=str(tmp_path))) == 1
    assert [os.path.basename(p) for p in parses] == [
        f for f in os.listdir(tmp_path) if f.startswith("2026")
    ]


def test_file_gone_between_scandir_and_stat_is_skipped(tmp_path, aged, monkeypatch):
    keep = _record()
    _write(tmp_path, keep)
    vanished = _write(tmp_path, _record())
    real_stat = rc._stat

    def stat(p):
        if p == vanished:
            raise FileNotFoundError(p)
        return real_stat(p)

    monkeypatch.setattr(rc, "_stat", stat)
    assert set(_statuses(tmp_path)) == {keep["id"]}


# ---------------------------------------------------------------------------
# 5. Unparseable files
# ---------------------------------------------------------------------------


def test_unparseable_file_warns_once_and_reappears_when_fixed(tmp_path, aged, caplog):
    good = _record()
    _write(tmp_path, good)
    bad = _record()
    bad_path = os.path.join(str(tmp_path), f"20261228-120000-{bad['id'][:8]}.yml")
    with open(bad_path, "w") as f:
        f.write("id: [unclosed\n")

    with caplog.at_level(logging.WARNING, logger="src.tools.queue"):
        assert set(_statuses(tmp_path)) == {good["id"]}
        assert set(_statuses(tmp_path)) == {good["id"]}
    warnings = [r for r in caplog.records if "unparseable" in r.getMessage()]
    assert len(warnings) == 1

    _replace_atomic(bad_path, _text(bad))
    assert set(_statuses(tmp_path)) == {good["id"], bad["id"]}


# ---------------------------------------------------------------------------
# 6. A caller's edits never reach the cache
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("handler", ["mcp", "http"])
def test_editing_a_returned_row_does_not_change_the_next_listing(tmp_path, aged, handler):
    _write(tmp_path, _record())

    def listing():
        if handler == "mcp":
            return list_tasks_handler(queue_dir=str(tmp_path))
        return list_tasks_page_handler(queue_dir=str(tmp_path))["tasks"]

    first = listing()
    expected = yaml.safe_load(yaml.dump(first))  # an independent copy
    row = first[0]
    row["status"] = "EDITED"
    row["payload"]["description"] = "EDITED"
    row["payload"]["context_refs"].append("/EDITED")
    row["history"].append({"status": "EDITED"})
    row["history"][0]["note"] = "EDITED"

    assert yaml.safe_load(yaml.dump(listing())) == expected


# ---------------------------------------------------------------------------
# 7. Concurrency
# ---------------------------------------------------------------------------


def test_concurrent_listings_while_files_are_replaced(tmp_path, aged):
    records = [_record(summary="v000") for _ in range(20)]
    paths = [_write(tmp_path, r) for r in records]
    versions = {f"v{n:03d}" for n in range(60)}
    known_ids = {r["id"] for r in records}
    errors: list[BaseException] = []
    stop = threading.Event()

    def writer():
        try:
            for n in range(1, 60):
                for record, path in zip(records, paths, strict=True):
                    _replace_atomic(path, _text({**record, "summary": f"v{n:03d}"}))
        except BaseException as exc:
            errors.append(exc)
        finally:
            stop.set()

    def reader():
        try:
            while not stop.is_set():
                rows = list_tasks_handler(queue_dir=str(tmp_path), limit=200)
                # Not `len(rows) == 20`: a readdir that runs while a name is renamed over
                # can miss that entry, with or without the cache. Plain glob on btrfs (the
                # live queue's filesystem) returned 18 or 19 of 20 names in 1,763 listings
                # under this load on 2026-12-28. Every row returned must still be a record
                # that was on disk, in a version that was on disk.
                ids = [row["id"] for row in rows]
                assert set(ids) <= known_ids
                for row in rows:
                    assert row["summary"] in versions
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=reader) for _ in range(6)]
    threads.append(threading.Thread(target=writer))
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors
    # Quiescent again: every record listed, each in its last version.
    assert _summaries(tmp_path) == {r["id"]: "v059" for r in records}


# ---------------------------------------------------------------------------
# 8. Paths that act on a record read disk, never the cache
# ---------------------------------------------------------------------------


def test_get_and_update_read_disk_even_when_the_listing_is_stale(tmp_path, monkeypatch, aged):
    record = _record(status="approved", summary="old!")
    path = _write(tmp_path, record)
    frozen = os.stat(path)
    real_stat = rc._stat
    # Make the cache unable to see the rewrite below, so a cached read would be stale.
    monkeypatch.setattr(rc, "_stat", lambda p: frozen if p == path else real_stat(p))
    assert _summaries(tmp_path) == {record["id"]: "old!"}

    with open(path, "r+") as f:
        f.write(_text({**record, "summary": "new!"}))
    assert _summaries(tmp_path) == {record["id"]: "old!"}  # the listing is stale, by design

    assert get_task_handler(record["id"], queue_dir=str(tmp_path))["summary"] == "new!"
    result = update_task_handler(record["id"], "in-progress", "developer", queue_dir=str(tmp_path))
    assert result.get("ok") is not False, result
    with open(path) as f:
        on_disk = yaml.safe_load(f)
    assert on_disk["summary"] == "new!"
    assert on_disk["status"] == "in-progress"


# ---------------------------------------------------------------------------
# 9. Failures that say nothing about the file (audit task-queue-mcp-listing-cache-2026-12)
# ---------------------------------------------------------------------------


def _fail_open_once(monkeypatch, target: str, exc: BaseException) -> list[str]:
    """queue.py's open() raises `exc` the first time `target` is opened, then works."""
    failed: list[str] = []

    def flaky_open(path, *a, **kw):
        if path == target and not failed:
            failed.append(path)
            raise exc
        return open(path, *a, **kw)

    monkeypatch.setattr(q, "open", flaky_open, raising=False)
    return failed


@pytest.mark.parametrize(
    "exc",
    [OSError(24, "Too many open files"), OSError(5, "Input/output error"), MemoryError()],
    ids=["EMFILE", "EIO", "MemoryError"],
)
def test_transient_read_failure_hides_the_record_for_one_listing_only(
    tmp_path, aged, monkeypatch, caplog, exc
):
    # F-01: a failed read was cached as "unparseable" under an unchanged identity, so the
    # record stayed out of every later listing until its file changed.
    keep = _record()
    _write(tmp_path, keep)
    flaky = _record(status="approved")
    path = _write(tmp_path, flaky)
    failed = _fail_open_once(monkeypatch, path, exc)

    with caplog.at_level(logging.WARNING, logger="src.tools.record_cache"):
        assert set(_statuses(tmp_path)) == {keep["id"]}
    assert failed == [path]
    assert set(_statuses(tmp_path)) == {keep["id"], flaky["id"]}
    assert _queue_summary(str(tmp_path))["counts"] == {"approved": 1, "completed": 1}
    assert any("read failed" in r.getMessage() for r in caplog.records)


def test_transient_failure_of_a_cached_record_is_not_cached_either(tmp_path, monkeypatch):
    # The record was cached, then its file changed (so it is re-read) and that read failed:
    # the old entry must not survive, and the failure must not replace it.
    clock = [time.time_ns() + AHEAD_NS]
    monkeypatch.setattr(rc, "_clock_ns", lambda: clock[0])
    record = _record(summary="old!")
    path = _write(tmp_path, record)
    assert _summaries(tmp_path) == {record["id"]: "old!"}

    _replace_atomic(path, _text({**record, "summary": "new!"}))
    clock[0] = time.time_ns() + AHEAD_NS
    _fail_open_once(monkeypatch, path, OSError(24, "Too many open files"))
    assert _summaries(tmp_path) == {}
    assert _summaries(tmp_path) == {record["id"]: "new!"}


def test_a_yaml_error_is_still_cached(tmp_path, aged, parses):
    # The other half of F-01's fix: a deterministic parse failure keeps its negative entry.
    bad = os.path.join(str(tmp_path), "20261228-120000-badbadba.yml")
    with open(bad, "w") as f:
        f.write("id: [unclosed\n")
    assert _statuses(tmp_path) == {}
    parses.clear()
    assert _statuses(tmp_path) == {}
    assert parses == []


def test_load_task_file_still_returns_none_on_a_read_failure(tmp_path, monkeypatch):
    # get_task and the mutation paths keep their contract: None, never a raise.
    path = _write(tmp_path, _record())
    _fail_open_once(monkeypatch, path, OSError(5, "Input/output error"))
    assert q._load_task_file(path) is None
    assert q._load_task_file(path)["id"]


def test_stat_failure_other_than_gone_is_logged(tmp_path, aged, monkeypatch, caplog):
    # F-02: every OSError from stat used to skip the record silently.
    keep = _record()
    _write(tmp_path, keep)
    broken = _write(tmp_path, _record())
    real_stat = rc._stat

    def stat(p):
        if p == broken:
            raise OSError(5, "Input/output error")
        return real_stat(p)

    monkeypatch.setattr(rc, "_stat", stat)
    with caplog.at_level(logging.WARNING, logger="src.tools.record_cache"):
        assert set(_statuses(tmp_path)) == {keep["id"]}
    msgs = [r.getMessage() for r in caplog.records]
    assert any("stat failed" in m and os.path.basename(broken) in m for m in msgs), msgs


def test_file_gone_between_scandir_and_stat_stays_silent(tmp_path, aged, monkeypatch, caplog):
    keep = _record()
    _write(tmp_path, keep)
    vanished = _write(tmp_path, _record())
    real_stat = rc._stat

    def stat(p):
        if p == vanished:
            os.remove(p)
            raise FileNotFoundError(p)
        return real_stat(p)

    monkeypatch.setattr(rc, "_stat", stat)
    with caplog.at_level(logging.WARNING, logger="src.tools.record_cache"):
        assert set(_statuses(tmp_path)) == {keep["id"]}
    assert caplog.records == []


def test_dangling_symlink_is_logged(tmp_path, aged, caplog):
    keep = _record()
    _write(tmp_path, keep)
    os.symlink(tmp_path / "nowhere", tmp_path / "20261228-120000-dangling.yml")
    with caplog.at_level(logging.WARNING, logger="src.tools.record_cache"):
        assert set(_statuses(tmp_path)) == {keep["id"]}
    assert any("stat failed" in r.getMessage() for r in caplog.records)


def test_a_name_in_a_warning_cannot_forge_a_log_line(tmp_path, aged, caplog):
    keep = _record()
    _write(tmp_path, keep)
    os.symlink(tmp_path / "nowhere", tmp_path / ("x\nFORGED " + "y" * 200 + ".yml"))
    with caplog.at_level(logging.WARNING, logger="src.tools.record_cache"):
        assert set(_statuses(tmp_path)) == {keep["id"]}
    (msg,) = [r.getMessage() for r in caplog.records]
    assert "\n" not in msg
    assert "y" * 121 not in msg


def test_fifo_named_yml_is_skipped_without_blocking(tmp_path, aged, caplog):
    # F-03: open() on a FIFO blocks until a writer appears, holding the listing's worker
    # thread forever. Run the listing on a daemon thread so the pre-fix code fails, not hangs.
    keep = _record()
    _write(tmp_path, keep)
    os.mkfifo(tmp_path / "20261228-120000-fifofifo.yml")
    result: list = []

    def listing():
        result.append(set(_statuses(tmp_path)))

    with caplog.at_level(logging.WARNING, logger="src.tools.record_cache"):
        t = threading.Thread(target=listing, daemon=True)
        t.start()
        t.join(5)
    assert not t.is_alive(), "listing blocked on a FIFO"
    assert result == [{keep["id"]}]
    assert any("not a regular file" in r.getMessage() for r in caplog.records)


def test_archive_is_read_but_never_kept(tmp_path, aged, parses):
    # F-04: one include_archived listing used to keep every archived record in memory for
    # the life of the process.
    active = _record()
    _write(tmp_path, active)
    archived = _record()
    _write(tmp_path / "archive", archived)
    _write(tmp_path / "dead-letters", _record(status="failed"))

    rows = list_tasks_handler(queue_dir=str(tmp_path), include_archived=True)
    assert {t["id"] for t in rows} == {active["id"], archived["id"]}
    keys = {loc for _d, loc in q._RECORD_CACHE._dirs if _d.startswith(str(tmp_path))}
    assert keys == {"queue"}

    parses.clear()
    list_tasks_handler(queue_dir=str(tmp_path), include_archived=True)
    assert [os.path.basename(os.path.dirname(p)) for p in parses] == ["archive"]

    _queue_summary(str(tmp_path))
    keys = {loc for _d, loc in q._RECORD_CACHE._dirs if _d.startswith(str(tmp_path))}
    assert keys == {"queue", "dead-letters"}


def test_unlistable_directory_is_logged_and_lists_nothing(tmp_path, aged, caplog):
    # F-02's scandir half: a missing archive/ is normal and silent; anything else is logged.
    _write(tmp_path, _record())
    (tmp_path / "dead-letters").write_text("not a directory")
    with caplog.at_level(logging.WARNING, logger="src.tools.record_cache"):
        assert _queue_summary(str(tmp_path))["dead_letters"] == 0
        list_tasks_handler(queue_dir=str(tmp_path), include_archived=True)
    msgs = [r.getMessage() for r in caplog.records]
    assert msgs == [msgs[0]] and "cannot list dead-letters directory" in msgs[0], msgs


def test_a_non_mapping_document_is_skipped_and_cached(tmp_path, aged, parses):
    path = os.path.join(str(tmp_path), "20261228-120000-listlist.yml")
    with open(path, "w") as f:
        f.write("- just\n- a list\n")
    assert _statuses(tmp_path) == {}
    parses.clear()
    assert _statuses(tmp_path) == {}
    assert parses == []
