"""Time list_tasks_page_handler, cold and warm, over a queue directory.

Not run by CI. Usage:

    python scripts/bench_listing.py <queue_dir> [--runs 5]
    python scripts/bench_listing.py --synthesize <empty_dir> --count 1000

Cold is the first listing in a fresh cache (the module's record cache is cleared before
it, where there is one); warm is a second listing with nothing changed on disk. Each is the
median of --runs. The directory is only read, except under --synthesize, which writes
synthetic records into an empty directory and nothing else.

Never point --synthesize at a live queue, and never commit a copy of one: records hold
task descriptions.
"""

import argparse
import os
import statistics
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta

import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.tools import queue


def _clear_cache() -> None:
    cache = getattr(queue, "_RECORD_CACHE", None)
    if cache is not None:
        cache.clear()


def _time_listing(queue_dir: str) -> float:
    start = time.perf_counter()
    queue.list_tasks_page_handler(queue_dir=queue_dir, limit=200)
    return time.perf_counter() - start


def bench(queue_dir: str, runs: int) -> dict:
    cold, warm = [], []
    for _ in range(runs):
        _clear_cache()
        cold.append(_time_listing(queue_dir))
        warm.append(_time_listing(queue_dir))
    files = sum(1 for n in os.listdir(queue_dir) if n.endswith(".yml"))
    return {
        "files": files,
        "cold_ms": statistics.median(cold) * 1000,
        "warm_ms": statistics.median(warm) * 1000,
    }


def synthesize(directory: str, count: int) -> None:
    """Write `count` records shaped like the live queue's: mostly completed, some history."""
    if os.listdir(directory):
        sys.exit(f"refusing to synthesize into a non-empty directory: {directory}")
    now = datetime.now(UTC)
    for i in range(count):
        created = now - timedelta(minutes=i)
        task_id = str(uuid.uuid4())
        status = "completed" if i % 10 else "approved"
        record = {
            "id": task_id,
            "created": created,
            "source_agent": "research",
            "target_agent": ["developer", "sysadmin", "writer", "security"][i % 4],
            "task_type": "build",
            "risk_level": "low",
            "requires_approval": False,
            "workflow_mode": "semi-auto",
            "status": status,
            "summary": f"synthetic task {i}",
            "ttl_days": 30,
            "payload": {"description": "x " * 400, "context_refs": [], "priority": "normal"},
            "result": {"output": None, "completed_by": None, "completed_at": None},
            "history": [
                {"timestamp": created, "status": "submitted", "actor": "research", "note": "n"},
                {"timestamp": created, "status": status, "actor": "dispatcher", "note": "n"},
            ],
        }
        name = f"{created.strftime('%Y%m%d-%H%M%S')}-{task_id[:8]}.yml"
        with open(os.path.join(directory, name), "w") as f:
            yaml.dump(record, f, default_flow_style=False, sort_keys=False)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("queue_dir")
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--synthesize", action="store_true")
    parser.add_argument("--count", type=int, default=1000)
    args = parser.parse_args()
    if args.synthesize:
        synthesize(args.queue_dir, args.count)
    r = bench(args.queue_dir, args.runs)
    print(
        f"{args.queue_dir}: files={r['files']} loader={queue.YAML_LOADER_NAME} "
        f"cold={r['cold_ms']:.1f}ms warm={r['warm_ms']:.1f}ms (median of {args.runs})"
    )


if __name__ == "__main__":
    main()
