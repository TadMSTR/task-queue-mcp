"""
`audit_outcome` on a security return (build-loop-autostart-2026-12 p1, #1736 (id 1819)).

task-dispatcher reads the field to decide whether a return starts the build agent without
Ted, so it is a launch input. Every refusal is tested with a submit that would otherwise be
accepted, so it is the condition named that refuses it.
"""

import importlib
import json
from pathlib import Path

import pytest
import yaml

import src.auth as auth_mod
from src.tools import events
from src.tools.queue import (
    AUDIT_OUTCOME_KEYS,
    AUDIT_OUTCOME_SEVERITIES,
    FINDING_COUNT_MAX,
    OPERATOR_HOLD_MAX,
    get_task_handler,
    list_tasks_handler,
    submit_task_handler,
)

GOOD = {"finding_count": 2, "severity_max": "medium", "operator_hold": None}


def _audit(tmp_path, task_type="audit", **kw):
    args = dict(
        source_agent="developer",
        target_agent="security",
        task_type=task_type,
        summary="Audit b-1",
        description="d",
        queue_dir=str(tmp_path),
        build_name="b-1",
    )
    if task_type in ("audit", "ticket_audit"):
        args["audit_round"] = 3
    args.update(kw)
    r = submit_task_handler(**args)
    assert r["ok"], r
    return r["task_id"]


def _return(tmp_path, parent_id, outcome=GOOD, **kw):
    args = dict(
        source_agent="security",
        target_agent="developer",
        task_type="build",
        summary="Audit complete: b-1",
        description="Report: x",
        queue_dir=str(tmp_path),
        build_name="b-1",
        originating_task_id=parent_id,
        audit_outcome=outcome,
    )
    args.update(kw)
    return submit_task_handler(**args)


def _no_return_written(tmp_path, parent_id):
    for f in tmp_path.glob("*.yml"):
        if yaml.safe_load(f.read_text())["id"] != parent_id:
            raise AssertionError(f"a task was written: {f.name}")


# --- accepted and stored ----------------------------------------------------------------


def test_round_trip_through_get_and_list(tmp_path):
    parent = _audit(tmp_path)
    r = _return(tmp_path, parent, {"finding_count": 0, "severity_max": "none"})
    assert r["ok"], r
    stored = {"finding_count": 0, "severity_max": "none", "operator_hold": None}
    assert get_task_handler(r["task_id"], queue_dir=str(tmp_path))["audit_outcome"] == stored
    [listed] = [
        t
        for t in list_tasks_handler(source_agent="security", queue_dir=str(tmp_path))
        if t["id"] == r["task_id"]
    ]
    assert listed["audit_outcome"] == stored
    # the inherited round sits beside it, both read by the dispatcher
    assert listed["audit_round"] == 3


def test_a_hold_reason_is_stored_verbatim(tmp_path):
    parent = _audit(tmp_path)
    reason = "rotation list is non-empty: 1 credential (F-02)"
    r = _return(tmp_path, parent, {**GOOD, "operator_hold": reason})
    assert r["ok"], r
    t = get_task_handler(r["task_id"], queue_dir=str(tmp_path))
    assert t["audit_outcome"]["operator_hold"] == reason


def test_an_obs_secret_scan_return_to_sysadmin_is_accepted(tmp_path):
    """The scanner's audit has no round and its return goes to sysadmin, not the source."""
    parent = submit_task_handler(
        "obs-secret-scan",
        "security",
        "audit",
        "Observability secret scan",
        "d",
        queue_dir=str(tmp_path),
        build_name="obs-secret-scan-2026-12-17",
    )["task_id"]
    r = _return(
        tmp_path,
        parent,
        {"finding_count": 3, "severity_max": "low", "operator_hold": None},
        target_agent="sysadmin",
        build_name="obs-secret-scan-2026-12-17",
    )
    assert r["ok"], r
    t = get_task_handler(r["task_id"], queue_dir=str(tmp_path))
    assert "audit_round" not in t and t["audit_outcome"]["severity_max"] == "low"


def test_an_archived_audit_parent_is_found(tmp_path):
    parent = _audit(tmp_path)
    archive = tmp_path / "archive"
    archive.mkdir()
    [f] = [f for f in tmp_path.glob("*.yml")]
    f.rename(archive / f.name)
    assert _return(tmp_path, parent)["ok"]


def test_the_field_is_absent_when_not_sent(tmp_path):
    parent = _audit(tmp_path)
    r = _return(tmp_path, parent, None)
    assert r["ok"]
    assert "audit_outcome" not in get_task_handler(r["task_id"], queue_dir=str(tmp_path))


@pytest.mark.parametrize("severity", sorted(AUDIT_OUTCOME_SEVERITIES))
def test_every_severity_is_accepted(tmp_path, severity):
    parent = _audit(tmp_path)
    assert _return(tmp_path, parent, {"finding_count": 1, "severity_max": severity})["ok"]


# --- bus metadata -----------------------------------------------------------------------


def _event_for(tmp_path, task_id):
    d = Path(tmp_path) / events.OUTBOX_DIRNAME
    for p in sorted(d.iterdir()):
        body = json.loads(p.read_text())
        if body["metadata"]["task_id"] == task_id:
            return body
    raise AssertionError("no event")


def test_event_metadata_carries_the_outcome_but_not_the_reason(tmp_path):
    import outbox as bus_outbox

    parent = _audit(tmp_path)
    reason = "needs Ted: F-04 disposition"
    r = _return(
        tmp_path, parent, {"finding_count": 4, "severity_max": "high", "operator_hold": reason}
    )
    body = _event_for(tmp_path, r["task_id"])
    md = body["metadata"]
    assert (md["finding_count"], md["severity_max"], md["operator_hold"]) == (4, "high", True)
    assert md["audit_round"] == 3
    assert reason not in json.dumps(body)
    for p in (tmp_path / events.OUTBOX_DIRNAME).iterdir():
        bus_outbox.read_and_validate(p, {events.EVENT_SOURCE})


def test_event_metadata_says_no_hold(tmp_path):
    parent = _audit(tmp_path)
    r = _return(tmp_path, parent)
    assert _event_for(tmp_path, r["task_id"])["metadata"]["operator_hold"] is False


def test_event_metadata_is_unchanged_without_an_outcome(tmp_path):
    parent = _audit(tmp_path)
    r = _return(tmp_path, parent, None)
    md = _event_for(tmp_path, r["task_id"])["metadata"]
    assert not {"finding_count", "severity_max", "operator_hold"} & set(md)


# --- refusals: who and where ------------------------------------------------------------


@pytest.mark.parametrize("source", ["developer", "research", "sysadmin", "obs-secret-scan"])
def test_refused_from_any_identity_but_security(tmp_path, source):
    parent = _audit(tmp_path)
    r = _return(tmp_path, parent, source_agent=source)
    assert not r["ok"] and "may only be sent by 'security'" in r["error"]
    _no_return_written(tmp_path, parent)


@pytest.mark.parametrize("task_type", ["deploy", "fix", "review", "notify", "research"])
def test_refused_off_a_build_task(tmp_path, task_type):
    parent = _audit(tmp_path)
    r = _return(tmp_path, parent, task_type=task_type)
    assert not r["ok"] and "only valid on task_type 'build'" in r["error"]


def test_refused_without_an_originating_task(tmp_path):
    parent = _audit(tmp_path)
    r = _return(tmp_path, parent, originating_task_id=None)
    assert not r["ok"] and "requires originating_task_id" in r["error"]
    _no_return_written(tmp_path, parent)


@pytest.mark.parametrize("parent_type", ["build", "ticket_audit", "review"])
def test_refused_when_the_parent_is_not_an_audit(tmp_path, parent_type):
    parent = _audit(tmp_path, task_type=parent_type, source_agent="developer")
    r = _return(tmp_path, parent)
    assert not r["ok"] and "name an 'audit' task" in r["error"]


def test_refused_when_the_parent_does_not_exist(tmp_path):
    r = _return(tmp_path, "0f99402c-9339-40fc-904c-3df72121e8f3")
    assert not r["ok"] and "name an 'audit' task" in r["error"]
    assert not list(tmp_path.glob("*.yml"))


def test_refused_when_the_parent_read_raises(tmp_path, monkeypatch):
    """The parent read failing is a refusal, never a pass (fail closed)."""
    import src.tools.queue as queue_mod

    parent = _audit(tmp_path)
    real = queue_mod._find_task

    def boom(queue_dir, task_id, *a, **kw):
        if task_id == parent:
            raise OSError("unreadable")
        return real(queue_dir, task_id, *a, **kw)

    monkeypatch.setattr(queue_mod, "_find_task", boom)
    r = _return(tmp_path, parent)
    assert not r["ok"] and "name an 'audit' task" in r["error"]
    _no_return_written(tmp_path, parent)


# --- refusals: shape --------------------------------------------------------------------


@pytest.mark.parametrize(
    "outcome, fragment",
    [
        ("medium", "must be an object"),
        ([2, "medium"], "must be an object"),
        ({**GOOD, "auto_start": True}, "unknown keys ['auto_start']"),
        ({"severity_max": "low"}, "finding_count must be an integer"),
        ({**GOOD, "finding_count": -1}, "finding_count must be an integer"),
        ({**GOOD, "finding_count": FINDING_COUNT_MAX + 1}, "finding_count must be an integer"),
        ({**GOOD, "finding_count": True}, "finding_count must be an integer"),
        ({**GOOD, "finding_count": "2"}, "finding_count must be an integer"),
        ({**GOOD, "finding_count": 2.0}, "finding_count must be an integer"),
        ({"finding_count": 1}, "severity_max must be one of"),
        ({**GOOD, "severity_max": "Medium"}, "severity_max must be one of"),
        ({**GOOD, "severity_max": "moderate"}, "severity_max must be one of"),
        ({**GOOD, "operator_hold": ""}, "operator_hold must be null"),
        ({**GOOD, "operator_hold": "   "}, "operator_hold must be null"),
        ({**GOOD, "operator_hold": "x" * (OPERATOR_HOLD_MAX + 1)}, "operator_hold must be null"),
        ({**GOOD, "operator_hold": "line one\nline two"}, "operator_hold must be null"),
        ({**GOOD, "operator_hold": "bell\x07"}, "operator_hold must be null"),
        ({**GOOD, "operator_hold": "rtl‮override"}, "operator_hold must be null"),
        ({**GOOD, "operator_hold": True}, "operator_hold must be null"),
    ],
)
def test_malformed_outcomes_are_refused(tmp_path, outcome, fragment):
    parent = _audit(tmp_path)
    r = _return(tmp_path, parent, outcome)
    assert not r["ok"] and fragment in r["error"], r
    _no_return_written(tmp_path, parent)


def test_a_hold_at_the_cap_is_accepted(tmp_path):
    parent = _audit(tmp_path)
    assert _return(tmp_path, parent, {**GOOD, "operator_hold": "x" * OPERATOR_HOLD_MAX})["ok"]


def test_the_key_set_is_the_documented_one():
    assert AUDIT_OUTCOME_KEYS == {"finding_count", "severity_max", "operator_hold"}


# --- through the tool, with identity binding --------------------------------------------


@pytest.fixture
def server(tmp_path, monkeypatch):
    import src.server as srv

    importlib.reload(srv)
    monkeypatch.setattr(srv, "QUEUE_DIR", str(tmp_path))
    return srv


def _tool_return(server, source, parent):
    return server.submit_task(
        source_agent=source,
        target_agent="developer",
        task_type="build",
        summary="Audit complete: b-1",
        description="Report: x",
        originating_task_id=parent,
        build_name="b-1",
        audit_outcome=dict(GOOD),
    )


def test_tool_accepts_security(server, monkeypatch, tmp_path):
    parent = _audit(tmp_path)
    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: "security")
    r = _tool_return(server, "security", parent)
    assert r["ok"], r


def test_tool_refuses_a_developer_claiming_to_be_security(server, monkeypatch, tmp_path):
    parent = _audit(tmp_path)
    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: "developer")
    r = _tool_return(server, "security", parent)
    assert r["ok"] is False and "does not match the authenticated identity" in r["error"]
    _no_return_written(tmp_path, parent)


def test_tool_refuses_a_developer_as_itself(server, monkeypatch, tmp_path):
    parent = _audit(tmp_path)
    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: "developer")
    r = _tool_return(server, "developer", parent)
    assert r["ok"] is False and "may only be sent by 'security'" in r["error"]
