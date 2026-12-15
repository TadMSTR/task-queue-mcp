"""
The `fixcheck` task type (fixcheck-lane-2026-12 p2, #1716 (id 1799)): one keyed task per repo
from code-review-sweep to developer, which task-dispatcher launches on a READY verdict.
"""

import ast
import glob
import os
import re

import pytest
import yaml

import src.tools.queue as queue_mod
from src.tools.queue import (
    FIXCHECK_KEY_SEQ_MAX,
    FIXCHECK_REPO_PATTERN,
    FIXCHECK_SOURCE,
    FIXCHECK_TARGET,
    VALID_TASK_TYPES,
    submit_task_handler,
    update_task_handler,
)


def submit(tmp_path, repo="scoped-mcp", **kwargs) -> dict:
    defaults = dict(
        source_agent="code-review-sweep",
        target_agent="developer",
        task_type="fixcheck",
        summary=f"Fixcheck {repo}",
        description="Close the tickets whose fingerprint reads absent.",
        queue_dir=str(tmp_path),
        build_name=f"fixcheck-{repo}",
        dedupe_key=f"fixcheck:{repo}",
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
    for path in task_files(tmp_path):
        data = yaml.safe_load(open(path))
        if data["id"] == task_id:
            data["status"] = status
            with open(path, "w") as f:
                yaml.dump(data, f, default_flow_style=False, sort_keys=False)
            return
    raise AssertionError(f"{task_id} not on disk")


def test_fixcheck_is_a_valid_type_and_is_keyable():
    assert "fixcheck" in VALID_TASK_TYPES
    assert "fixcheck" not in queue_mod.DEDUPE_REFUSED_TASK_TYPES


def test_accepted_submit_writes_the_keyed_task(tmp_path):
    res = submit(tmp_path)

    assert res["ok"] is True, res
    assert res["absorbed"] is False
    task = on_disk(tmp_path, res["task_id"])
    assert task["task_type"] == "fixcheck"
    assert task["source_agent"] == "code-review-sweep"
    assert task["target_agent"] == "developer"
    assert task["build_name"] == "fixcheck-scoped-mcp"
    assert task["dedupe_key"] == "fixcheck:scoped-mcp"
    assert task["status"] == "submitted"
    assert task["requires_approval"] is False
    assert task["workflow_mode"] == "semi-auto"


def test_successor_key_is_accepted(tmp_path):
    res = submit(tmp_path, dedupe_key="fixcheck:scoped-mcp:2")

    assert res["ok"] is True, res
    assert on_disk(tmp_path, res["task_id"])["dedupe_key"] == "fixcheck:scoped-mcp:2"


def test_highest_successor_key_is_accepted(tmp_path):
    res = submit(tmp_path, dedupe_key=f"fixcheck:scoped-mcp:{FIXCHECK_KEY_SEQ_MAX}")

    assert res["ok"] is True, res


def test_key_is_stripped_before_the_check(tmp_path):
    res = submit(tmp_path, dedupe_key="  fixcheck:scoped-mcp \n")

    assert res["ok"] is True, res
    assert on_disk(tmp_path, res["task_id"])["dedupe_key"] == "fixcheck:scoped-mcp"


# ---------------------------------------------------------------------------
# Refusals: each names the field
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs, field",
    [
        ({"source_agent": "developer"}, "source_agent"),
        ({"source_agent": "research"}, "source_agent"),
        ({"target_agent": "research"}, "target_agent"),
        ({"target_agent": "sysadmin"}, "target_agent"),
        ({"dedupe_key": None}, "dedupe_key"),
        ({"dedupe_key": "fixcheck-scoped-mcp"}, "dedupe_key"),
        ({"dedupe_key": "fixcheck:Scoped-MCP"}, "dedupe_key"),
        ({"dedupe_key": "fixcheck:scoped.mcp"}, "dedupe_key"),
        ({"dedupe_key": "fixcheck:scoped-mcp/x"}, "dedupe_key"),
        ({"dedupe_key": "fixcheck:-scoped"}, "dedupe_key"),
        ({"dedupe_key": "fixcheck:scoped-mcp:"}, "dedupe_key"),
        ({"dedupe_key": "fixcheck:scoped-mcp:0"}, "dedupe_key"),
        ({"dedupe_key": "fixcheck:scoped-mcp:1"}, "successor number"),
        ({"dedupe_key": "fixcheck:scoped-mcp:02"}, "dedupe_key"),
        ({"dedupe_key": "fixcheck:scoped-mcp:100"}, "dedupe_key"),
        ({"dedupe_key": "fixcheck:scoped-mcp:2:3"}, "dedupe_key"),
        ({"dedupe_key": "review:scoped-mcp"}, "dedupe_key"),
        ({"dedupe_key": "fixcheck:" + "a" * 101}, "dedupe_key"),
        ({"build_name": None}, "build_name"),
        ({"build_name": "fixcheck-githost-mcp"}, "build_name"),
        ({"build_name": "scoped-mcp"}, "build_name"),
        ({"risk_level": "medium"}, "risk_level"),
        ({"risk_level": "high"}, "risk_level"),
        ({"requires_approval": True}, "requires_approval"),
        ({"workflow_mode": "auto"}, "workflow_mode"),
        ({"workflow_mode": "manual-then-auto"}, "workflow_mode"),
        (
            {"originating_task_id": "5c496d77-8418-4e32-8cc8-20104a2c3a61"},
            "originating_task_id",
        ),
    ],
)
def test_refusal_names_the_field(tmp_path, kwargs, field):
    res = submit(tmp_path, **kwargs)

    assert res["ok"] is False
    assert field in res["error"]
    assert task_files(tmp_path) == []


def test_successor_build_name_is_still_the_repo(tmp_path):
    # A successor key does not change the build_name the dispatcher reads.
    res = submit(tmp_path, dedupe_key="fixcheck:scoped-mcp:3", build_name="fixcheck-scoped-mcp-3")

    assert res["ok"] is False
    assert "build_name" in res["error"]


def test_key_and_build_name_must_name_the_same_repo(tmp_path):
    res = submit(tmp_path, repo="scoped-mcp", build_name="fixcheck-githost-mcp")

    assert res["ok"] is False
    assert "fixcheck-scoped-mcp" in res["error"]


def test_audit_fields_are_refused(tmp_path):
    assert submit(tmp_path, audit_round=1)["ok"] is False
    assert submit(tmp_path, handoff_seq=0)["ok"] is False
    assert task_files(tmp_path) == []


def test_other_types_are_not_bound_by_the_fixcheck_rules(tmp_path):
    # The sweep's research tasks use keys too; only the fixcheck type has a fixed shape.
    res = submit_task_handler(
        source_agent="code-review-sweep",
        target_agent="research",
        task_type="research",
        summary="Fixcheck attention scoped-mcp",
        description="PRESENT",
        queue_dir=str(tmp_path),
        build_name="fixcheck-attention-scoped-mcp",
        dedupe_key="fixcheck-attention:scoped-mcp",
    )

    assert res["ok"] is True, res


# ---------------------------------------------------------------------------
# The key: one open task per repo
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["submitted", "approved", "parked"])
def test_second_submit_is_absorbed(tmp_path, status):
    first = submit(tmp_path)
    set_status(tmp_path, first["task_id"], status)

    second = submit(tmp_path, summary="Fixcheck scoped-mcp: 31 fingerprints")

    assert second["ok"] is True
    assert second["absorbed"] is True
    assert second["task_id"] == first["task_id"]
    assert len(task_files(tmp_path)) == 1
    assert on_disk(tmp_path, first["task_id"])["status"] == status


def test_submit_after_claim_creates_a_new_task(tmp_path):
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


def test_successor_key_is_not_absorbed_into_the_full_task(tmp_path):
    first = submit(tmp_path)

    successor = submit(tmp_path, dedupe_key="fixcheck:scoped-mcp:2")

    assert successor["absorbed"] is False
    assert successor["task_id"] != first["task_id"]


def test_other_repos_are_separate_tasks(tmp_path):
    a = submit(tmp_path, repo="scoped-mcp")
    b = submit(tmp_path, repo="githost-mcp")

    assert a["task_id"] != b["task_id"]
    assert b["absorbed"] is False


def test_review_task_with_the_same_key_is_refused_as_a_type_mismatch(tmp_path):
    # p1's tasks were `review`; a keyed review task under the fixcheck key is the mismatch.
    first = submit_task_handler(
        source_agent="code-review-sweep",
        target_agent="developer",
        task_type="review",
        summary="Fixcheck scoped-mcp",
        description="old shape",
        queue_dir=str(tmp_path),
        build_name="fixcheck-scoped-mcp",
        dedupe_key="fixcheck:scoped-mcp",
    )
    assert first["ok"] is True

    res = submit(tmp_path)

    assert res["ok"] is False
    assert first["task_id"] in res["error"]
    assert len(task_files(tmp_path)) == 1


def test_unkeyed_review_task_does_not_block_the_fixcheck(tmp_path):
    # The migration path: p1's unkeyed review task is open, the first fixcheck submit creates.
    old = submit_task_handler(
        source_agent="code-review-sweep",
        target_agent="developer",
        task_type="review",
        summary="Fixcheck scoped-mcp",
        description="p1 shape",
        queue_dir=str(tmp_path),
        build_name="fixcheck-scoped-mcp",
    )

    res = submit(tmp_path)

    assert res["ok"] is True
    assert res["absorbed"] is False
    assert res["task_id"] != old["task_id"]


# ---------------------------------------------------------------------------
# The cross-repo contract: task-dispatcher's vocabulary test parses these with ast
# ---------------------------------------------------------------------------


def test_contract_constants_are_plain_literals():
    tree = ast.parse(open(queue_mod.__file__).read())
    found = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Constant)
        ):
            found[node.targets[0].id] = node.value.value
    assert found["FIXCHECK_SOURCE"] == FIXCHECK_SOURCE == "code-review-sweep"
    assert found["FIXCHECK_TARGET"] == FIXCHECK_TARGET == "developer"
    assert found["FIXCHECK_REPO_PATTERN"] == FIXCHECK_REPO_PATTERN
    assert type(found["FIXCHECK_KEY_SEQ_MAX"]) is int


def test_repo_pattern_builds_a_valid_build_name():
    longest = "a" * 100
    assert re.fullmatch(FIXCHECK_REPO_PATTERN, longest)
    assert queue_mod._BUILD_NAME_RE.fullmatch(f"fixcheck-{longest}")
