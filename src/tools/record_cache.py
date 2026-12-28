"""
Parsed task records kept in memory for LISTING reads, validated by stat on every listing.

The YAML files stay the only source of truth. This cache only saves re-parsing a file whose
stat identity has not changed since it was last parsed. Every listing still runs a scandir and
a stat per file, so a change on disk is seen by the next listing that sees the file, whoever
made it. (A readdir that runs while a writer renames a new copy over a record can miss that
name for one listing. That is older than this cache, which neither causes nor fixes it.)

This reverses task-queue-read-perf-2026-09 p1, which rejected "an in-process cache of parsed
tasks, invalidated by mtime or inotify": the queue has direct-YAML writers that bypass this
server (task-dispatcher among them, vikunja#1719 (id 1802), #324 (id 335)), and a wrong
invalidation would serve stale state to a control plane. Three rules answer that
(#1898 (id 1981)):

1. Only listings use it. `_find_task`/`_find_in`, the dedupe re-read and every
   read-modify-write path keep reading disk: they act on what they read. A listing is a
   snapshot that can be out of date the moment it returns, and the cache never makes it
   older than the files as they were when this listing stat'ed them.
2. No trust in mtime alone. An entry is valid only while the whole identity
   (st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns) is unchanged. A tmp+rename writer
   (`_write_task_atomic`, the dispatcher) gives a new inode; an in-place rewrite moves ctime,
   which no user-space call can set back.
3. The racy window (git's "racily clean" index). Timestamps come from the kernel's coarse
   clock, so two rewrites inside one tick that keep size and inode leave the same identity.
   A file whose mtime or ctime is within RACY_WINDOW_NS of the listing's start is parsed on
   every listing and never cached until it is older than that.

The file is stat'ed BEFORE it is read. If it changes between the two, the entry holds newer
content under the older identity, and the next listing's stat no longer matches, so it is
parsed again: the order can cost a parse, never serve a stale record. The reverse order
could cache old content under the new identity, which is the one thing this must not do.

Only a deterministic result is cached: a record, or a file whose content is not a task (the
loader returns None). A read that failed (the loader raises OSError or MemoryError: EMFILE,
EIO, ENOMEM) says nothing about the file, so it is not stored and the next listing reads the
file again. Caching it would hide the record from every listing until the file changed
(audit F-01 of task-queue-mcp-listing-cache-2026-12).
"""

import logging
import os
import stat
import threading
import time
from collections.abc import Callable

logger = logging.getLogger(__name__)

# Rule 3. Far above the coarse clock's tick (a few ms) and any clock skew between this
# container and a host-side writer on the same bind mount that matters in practice.
RACY_WINDOW_NS = 2_000_000_000

# Module-level so tests can drive the clock and the stat result.
_clock_ns = time.time_ns
_stat = os.stat

# A file that failed to parse, cached against its identity so the loader's warning is
# logged once per identity rather than on every listing. `archive/` is never kept, so an
# unparseable archived file warns on every archived listing.
_UNPARSEABLE = object()

# Longest file name a warning quotes. Names come from the directory, so any writer chooses them.
_NAME_LOG_MAX = 120


def _name_for_log(name: str) -> str:
    """repr() so a control character in a name can't forge a log line; cut to a fixed length."""
    return repr(name[:_NAME_LOG_MAX])


def _identity(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


class RecordCache:
    """
    {(directory, location): {name: (identity, record | _UNPARSEABLE)}}, behind one lock.
    A directory loaded with keep=False has no entry.

    The lock guards the dict only. Parsing runs outside it, and each listing builds that
    directory's new map and swaps it in at the end, last writer wins. Two concurrent
    listings that both parse a file store the same identity for it, and an entry stored by
    a listing that started earlier is still checked against the next listing's stat, so a
    lost race costs a parse, never correctness. A path missing from a sweep (archived,
    dead-lettered, deleted) falls out with the swap.

    Records are returned SHARED, not copied: the copy is the caller's (see _public_tasks).
    Every caller of load_dir only reads them.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._dirs: dict[tuple[str, str], dict[str, tuple[tuple, object]]] = {}

    def clear(self) -> None:
        with self._lock:
            self._dirs.clear()

    def load_dir(
        self,
        directory: str,
        location: str,
        loader: Callable[[str], dict | None],
        keep: bool = True,
    ) -> list[dict]:
        """
        Every *.yml record in `directory`, in scandir order, tagged with _path and _location.

        Answers what queue._load_dir would: the same files (glob's `*.yml`, so no dot-names
        and no `.tmp`), the same order, the same skipped unparseable files. Two differences,
        both skips: a name that is not a regular file (a FIFO would block open() forever,
        audit F-03), and a file whose stat or read failed, each with a warning.

        `loader` returns the record, or None for content that is not a task, and raises
        OSError or MemoryError when the read itself failed. With keep=False the directory is
        read the same way and nothing is stored for it.
        """
        key = (directory, location)
        start_ns = _clock_ns()
        racy_after = start_ns - RACY_WINDOW_NS
        with self._lock:
            old = self._dirs.get(key, {})

        try:
            with os.scandir(directory) as it:
                names = [e.name for e in it if e.name.endswith(".yml") and e.name[0] != "."]
        except OSError as e:
            # glob answers [] for a missing or unreadable directory; so does this. Only a
            # missing one is normal (archive/ and dead-letters/ are created on first use).
            if not isinstance(e, FileNotFoundError):
                logger.warning(
                    "record cache: cannot list %s directory: %s", location, e.strerror or e
                )
            with self._lock:
                self._dirs.pop(key, None)
            return []

        new: dict[str, tuple[tuple, object]] = {}
        records: list[dict] = []
        hits = parsed = racy = 0
        for name in names:
            path = os.path.join(directory, name)
            try:
                st = _stat(path)
            except OSError as e:
                # Gone between scandir and stat is the archive move racing this listing, and
                # stays silent. Anything else (EIO, ELOOP, a dangling symlink) is logged.
                if not isinstance(e, FileNotFoundError) or os.path.lexists(path):
                    logger.warning(
                        "Skipping task file %s in %s: stat failed: %s",
                        _name_for_log(name),
                        location,
                        e.strerror or e,
                    )
                continue
            if not stat.S_ISREG(st.st_mode):
                logger.warning(
                    "Skipping task file %s in %s: not a regular file",
                    _name_for_log(name),
                    location,
                )
                continue
            ident = _identity(st)
            is_racy = max(st.st_mtime_ns, st.st_ctime_ns) >= racy_after
            cached = old.get(name)
            if cached is not None and cached[0] == ident and not is_racy:
                hits += 1
                value = cached[1]
            else:
                parsed += 1
                try:
                    record = loader(path)
                except (OSError, MemoryError) as e:
                    # Not cached: the next listing reads the file again.
                    logger.warning(
                        "Skipping task file %s in %s for this listing: read failed: %s",
                        _name_for_log(name),
                        location,
                        getattr(e, "strerror", None) or e,
                    )
                    continue
                if record is None:
                    value = _UNPARSEABLE
                else:
                    record["_path"] = path
                    record["_location"] = location
                    value = record
            if is_racy:
                racy += 1
            elif keep:
                new[name] = (ident, value)
            if value is not _UNPARSEABLE:
                records.append(value)

        with self._lock:
            if keep:
                self._dirs[key] = new
            else:
                self._dirs.pop(key, None)
        evicted = sum(1 for name in old if name not in new)
        logger.debug(
            "record cache %s/%s: hits=%d parsed=%d racy=%d evicted=%d",
            location,
            os.path.basename(directory) or directory,
            hits,
            parsed,
            racy,
            evicted,
        )
        return records
