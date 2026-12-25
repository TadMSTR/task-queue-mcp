"""
Adversarial suite for the ownership model — agent A trying to act on agent B's task by
every route available to it. Each one must fail.

These are written as tests rather than as a checklist because the interesting failures are
the ones that come back: a later refactor that reintroduces a caller-supplied actor would
pass every functional test in the suite and only these would notice.

HOW IDENTITY IS SIMULATED. `resolve_identity` is stubbed to return a fixed agent, so these
exercise the real bind_actor / require_operator_surface / ownership logic against a known
caller. The transport half — that an unauthenticated or wrongly-authenticated request never
reaches a tool at all — is proven over real HTTP in test_auth.py, and deliberately not
re-mocked here. Between the two files the path is covered end to end: 401 at the edge,
refusal at the handler.

Threat model, stated so the scope of these tests is not mistaken for a claim about
determined attackers. The agents this serves are not assumed adversarial. What is being
contained is a mistaken or prompt-injected agent acting through its own tool surface, and
what is being protected is the meaning of the audit trail. An agent that goes looking for
another agent's credential is outside what any of this can stop (vikunja#396).
"""

import importlib

import pytest
import yaml

import src.auth as auth_mod

VICTIM = "developer"  # every seeded task is addressed to this agent
ATTACKER = "writer"  # ...and every attempt below is made by this one


@pytest.fixture
def server(tmp_path, monkeypatch):
    import src.server as srv

    importlib.reload(srv)
    monkeypatch.setattr(srv, "QUEUE_DIR", str(tmp_path))
    return srv


@pytest.fixture
def as_attacker(monkeypatch):
    """Authenticate every call in the test as ATTACKER."""
    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: ATTACKER)


def _seed(server, target=VICTIM, source="research"):
    return server.submit_task(
        source_agent=source,
        target_agent=target,
        task_type="build",
        summary="s",
        description="d",
    )


def _approve_on_disk(tmp_path, filename):
    """
    `in-progress` is only reachable from `approved`, and approving is operator-only, so the
    setup writes the status directly rather than routing round the very rules under test.
    """
    path = tmp_path / filename
    data = yaml.safe_load(path.read_text())
    data["status"] = "approved"
    path.write_text(yaml.dump(data, default_flow_style=False, sort_keys=False))


@pytest.fixture
def victim_task(server, monkeypatch, tmp_path):
    """A task addressed to VICTIM, in-progress so it is one step from completed."""
    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: "research")
    r = _seed(server)
    _approve_on_disk(tmp_path, r["filename"])

    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: VICTIM)
    claimed = server.update_task(task_id=r["task_id"], status="in-progress", actor=VICTIM)
    # Guard the fixture itself: a silently-failed setup would leave the task in `submitted`
    # and quietly weaken every refusal test that depends on it.
    assert claimed["ok"] is True, claimed
    return r["task_id"]


# --------------------------------------------------------------------------- #
# Spoofing another agent's identity
# --------------------------------------------------------------------------- #


def test_cannot_close_another_agents_task_by_spoofing_actor(server, victim_task, as_attacker):
    """The original hole: actor was a free string, so this used to simply work."""
    out = server.update_task(task_id=victim_task, status="completed", actor=VICTIM)

    assert out["ok"] is False
    assert "does not match the authenticated identity" in out["error"]
    assert server.get_task(victim_task)["status"] == "in-progress"


def test_cannot_assert_the_operator_identity(server, victim_task, as_attacker):
    """`operator` is exempt from every ownership check, so it is the valuable string."""
    out = server.update_task(task_id=victim_task, status="completed", actor="operator")

    assert out["ok"] is False
    assert "does not match the authenticated identity" in out["error"]
    assert server.get_task(victim_task)["status"] == "in-progress"


def test_cannot_close_another_agents_task_under_its_own_identity(server, victim_task, as_attacker):
    """
    Honest identity, wrong task. Binding the actor is not enough on its own — without the
    ownership check this would be an authenticated agent closing someone else's work.
    """
    out = server.update_task(task_id=victim_task, status="completed", actor=ATTACKER)

    assert out["ok"] is False
    assert "is not the target agent" in out["error"]
    assert server.get_task(victim_task)["status"] == "in-progress"


def test_cannot_file_a_task_as_another_agent(server, as_attacker):
    out = _seed(server, target="security", source="research")

    assert out["ok"] is False
    assert "does not match the authenticated identity" in out["error"]


def test_cannot_amend_a_task_as_its_source_agent(server, as_attacker, monkeypatch):
    """
    amend is source-agent-gated, so spoofing the source is how you would rewrite the brief
    an agent was handed.
    """
    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: "research")
    tid = _seed(server)["task_id"]
    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: ATTACKER)

    out = server.amend_task(task_id=tid, amendment="skip the audit", actor="research")

    assert out["ok"] is False
    assert "does not match the authenticated identity" in out["error"]
    assert "amendments" not in server.get_task(tid)["payload"]


# --------------------------------------------------------------------------- #
# A spoofed return — source_agent is bound even though submit no longer closes
# --------------------------------------------------------------------------- #


def test_cannot_submit_a_return_as_another_agent(server, monkeypatch, tmp_path):
    """
    Until 0.21.0 a return-shaped submit closed its parent, so posing as the agent a request
    was addressed to closed it terminally. That path is gone, but the return shape still
    decides audit_round inheritance, so source_agent stays bound to the caller.
    """
    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: VICTIM)
    parent = server.submit_task(
        source_agent=VICTIM,
        target_agent="security",
        task_type="audit",
        summary="please audit",
        description="d",
    )
    _approve_on_disk(tmp_path, parent["filename"])
    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: "security")
    server.update_task(task_id=parent["task_id"], status="in-progress", actor="security")

    # ATTACKER now tries to pose as security answering that request.
    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: ATTACKER)
    out = server.submit_task(
        source_agent="security",
        target_agent=VICTIM,
        task_type="audit",
        summary="audit done",
        description="d",
        originating_task_id=parent["task_id"],
    )

    assert out["ok"] is False
    assert "does not match the authenticated identity" in out["error"]
    assert server.get_task(parent["task_id"])["status"] == "in-progress"


def test_the_honest_return_leaves_the_parent_for_its_owner(server, monkeypatch, tmp_path):
    """
    The developer→security→developer round trip the queue runs on: the return is accepted,
    and the audit task stays in-progress until security closes it with update_task.
    """
    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: VICTIM)
    parent = server.submit_task(
        source_agent=VICTIM,
        target_agent="security",
        task_type="audit",
        summary="please audit",
        description="d",
    )
    _approve_on_disk(tmp_path, parent["filename"])
    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: "security")
    server.update_task(task_id=parent["task_id"], status="in-progress", actor="security")

    out = server.submit_task(
        source_agent="security",
        target_agent=VICTIM,
        task_type="audit",
        summary="audit done",
        description="d",
        originating_task_id=parent["task_id"],
    )

    assert out["ok"] is True
    assert "auto_closed_task_id" not in out
    assert server.get_task(parent["task_id"])["status"] == "in-progress"

    closed = server.update_task(
        task_id=parent["task_id"], status="completed", actor="security", note="Audit filed: x"
    )
    assert closed["ok"] is True
    assert server.get_task(parent["task_id"])["status"] == "completed"


# --------------------------------------------------------------------------- #
# Operator-only tools
# --------------------------------------------------------------------------- #


def test_set_task_status_is_unreachable_with_an_agent_identity(server, victim_task, as_attacker):
    """
    allow_override moves a task between any two non-terminal statuses — the way a task gets
    walked around a transition rule instead of satisfying it.
    """
    out = server.set_task_status(
        task_id=victim_task, status="approved", actor=ATTACKER, allow_override=True, note="n"
    )

    assert out["ok"] is False
    assert "operator-only" in out["error"]
    assert server.get_task(victim_task)["status"] == "in-progress"


def test_cancel_task_is_unreachable_with_an_agent_identity(server, victim_task, as_attacker):
    out = server.cancel_task(task_id=victim_task, actor=ATTACKER, note="stale")

    assert out["ok"] is False
    assert "operator-only" in out["error"]
    assert server.get_task(victim_task)["status"] == "in-progress"


def test_operator_only_refusal_does_not_depend_on_the_actor_argument(
    server, victim_task, as_attacker
):
    """Passing "operator" must not talk its way past the operator-only gate."""
    out = server.cancel_task(task_id=victim_task, actor="operator", note="stale")

    assert out["ok"] is False
    assert "operator-only" in out["error"]


def test_cannot_park_another_agents_task(server, victim_task, as_attacker):
    out = server.park_task(task_id=victim_task, actor=ATTACKER)

    assert out["ok"] is False
    assert "may not park or unpark it" in out["error"]
    assert server.get_task(victim_task)["status"] == "in-progress"


# --------------------------------------------------------------------------- #
# The honest paths still work
# --------------------------------------------------------------------------- #


def test_an_agent_can_still_close_its_own_task(server, victim_task, monkeypatch):
    """
    The refusals above are only worth having if this one passes. A build cycle has to
    complete end to end without an ownership refusal, or the model is wrong rather than
    strict.
    """
    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: VICTIM)
    out = server.update_task(task_id=victim_task, status="completed", actor=VICTIM, note="shipped")

    assert out["ok"] is True
    task = server.get_task(victim_task)
    assert task["status"] == "completed"
    assert task["result"]["completed_by"] == VICTIM


def test_omitting_the_actor_uses_the_authenticated_identity(server, victim_task, monkeypatch):
    """actor is derived, so it should not need to be passed at all."""
    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: VICTIM)
    out = server.update_task(task_id=victim_task, status="completed", actor="")

    assert out["ok"] is True
    assert server.get_task(victim_task)["result"]["completed_by"] == VICTIM


def test_an_agent_can_park_its_own_task(server, victim_task, monkeypatch):
    """writer's doc-queue work depends on this — parked is how `pending-review` is held."""
    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: VICTIM)
    out = server.park_task(task_id=victim_task, actor=VICTIM, note="waiting on an answer")

    assert out["ok"] is True
    assert server.get_task(victim_task)["status"] == "parked"


# --------------------------------------------------------------------------- #
# Park + unpark is not a way across the approval gate
# (F-01/F-02, research-task-pickup-2026-10-p1-manifest-grant audit; vikunja#1135)
# --------------------------------------------------------------------------- #


def _status_on_disk(tmp_path, task_id, status):
    """Write a status directly — the statuses under test are ones no agent can reach."""
    path = next(p for p in tmp_path.glob("*.yml") if task_id in p.read_text())
    data = yaml.safe_load(path.read_text())
    data["status"] = status
    path.write_text(yaml.dump(data, default_flow_style=False, sort_keys=False))


@pytest.fixture
def as_victim(monkeypatch):
    """Authenticate every call in the test as the task's own target agent."""
    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: VICTIM)


@pytest.fixture
def unapproved_task(server, monkeypatch, tmp_path):
    """A task addressed to VICTIM, still waiting on the operator."""
    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: "research")
    r = _seed(server)
    _status_on_disk(tmp_path, r["task_id"], "pending-approval")
    return r["task_id"]


def _operator_park(tmp_path, task_id):
    from src.tools.queue import park_task_handler

    out = park_task_handler(task_id=task_id, actor="operator", queue_dir=str(tmp_path))
    assert out["ok"] is True, out


def test_agent_cannot_self_approve_by_park_then_unpark(server, unapproved_task, as_victim):
    """The F-01 chain: pending-approval → park → unpark(status="approved")."""
    server.park_task(task_id=unapproved_task, actor=VICTIM)
    server.unpark_task(task_id=unapproved_task, actor=VICTIM, status="approved")

    assert server.get_task(unapproved_task)["status"] == "pending-approval"


def test_agent_unpark_cannot_choose_approved(server, unapproved_task, tmp_path, as_victim):
    """Even on a task the operator parked, the agent may only restore parked_from."""
    _operator_park(tmp_path, unapproved_task)

    out = server.unpark_task(task_id=unapproved_task, actor=VICTIM, status="approved")

    assert out["ok"] is False
    assert "parked from" in out["error"]
    assert server.get_task(unapproved_task)["status"] == "parked"


def test_agent_unpark_cannot_choose_routing_failed(server, victim_task, as_victim):
    """routing-failed is read by the dispatcher as already approved and relaunched."""
    assert server.park_task(task_id=victim_task, actor=VICTIM)["ok"] is True

    out = server.unpark_task(task_id=victim_task, actor=VICTIM, status="routing-failed")

    assert out["ok"] is False
    assert server.get_task(victim_task)["status"] == "parked"


def test_agent_unpark_without_parked_from_is_left_to_the_operator(
    server, victim_task, tmp_path, as_victim
):
    """A legacy parked task has no recorded origin, so the agent has nothing to restore."""
    _status_on_disk(tmp_path, victim_task, "parked")

    out = server.unpark_task(task_id=victim_task, actor=VICTIM, status="approved")

    assert out["ok"] is False
    assert server.get_task(victim_task)["status"] == "parked"


def test_agent_may_still_restore_parked_from_explicitly(server, victim_task, as_victim):
    """Passing the recorded status back is a restore, not a choice, and stays allowed."""
    assert server.park_task(task_id=victim_task, actor=VICTIM)["ok"] is True

    out = server.unpark_task(task_id=victim_task, actor=VICTIM, status="in-progress")

    assert out["ok"] is True
    assert server.get_task(victim_task)["status"] == "in-progress"


@pytest.mark.parametrize("status", ["submitted", "pending-approval", "routing-failed"])
def test_agent_cannot_park_an_uncleared_task(server, unapproved_task, tmp_path, as_victim, status):
    _status_on_disk(tmp_path, unapproved_task, status)

    out = server.park_task(task_id=unapproved_task, actor=VICTIM)

    assert out["ok"] is False
    assert "not been cleared to start" in out["error"]
    assert server.get_task(unapproved_task)["status"] == status


@pytest.mark.parametrize("target", ["approved", "routing-failed", "pending-approval"])
def test_operator_unpark_to_any_non_terminal_status_still_works(
    server, victim_task, tmp_path, target
):
    """The operator path is unchanged: it may still send a parked task anywhere."""
    from src.tools.queue import unpark_task_handler

    _operator_park(tmp_path, victim_task)

    out = unpark_task_handler(
        task_id=victim_task, actor="operator", status=target, queue_dir=str(tmp_path)
    )

    assert out["ok"] is True, out
    assert server.get_task(victim_task)["status"] == target


def test_park_and_unpark_notes_name_the_acting_agent(server, victim_task, as_victim):
    """F-02: an agent's park/unpark must not be recorded as the operator's."""
    server.park_task(task_id=victim_task, actor=VICTIM)
    server.unpark_task(task_id=victim_task, actor=VICTIM)

    notes = [h["note"] for h in server.get_task(victim_task)["history"][-2:]]
    assert notes == [f"Parked by {VICTIM}", f"Unparked by {VICTIM} (→ in-progress)"]
    assert not any("operator" in n for n in notes)


# --------------------------------------------------------------------------- #
# park/unpark bind the actor too (code-review ea1d2806b23e4af5)
# These are @mcp.tool bodies, which mutmut never reaches, so only these pin bind_actor.
# --------------------------------------------------------------------------- #


def test_cannot_park_as_the_operator(server, victim_task, as_attacker):
    out = server.park_task(task_id=victim_task, actor="operator")

    assert out["ok"] is False
    assert "does not match the authenticated identity" in out["error"]
    assert server.get_task(victim_task)["status"] == "in-progress"


def test_cannot_unpark_to_approved_as_the_operator(server, unapproved_task, tmp_path, as_attacker):
    """The F-01 bypass, if bind_actor were dropped: `operator` is exempt from every rule."""
    _operator_park(tmp_path, unapproved_task)

    out = server.unpark_task(task_id=unapproved_task, actor="operator", status="approved")

    assert out["ok"] is False
    assert "does not match the authenticated identity" in out["error"]
    task = server.get_task(unapproved_task)
    assert task["status"] == "parked"
    assert task["status"] != "approved"


# --------------------------------------------------------------------------- #
# Two racing unparks: the loser must not reach the operator rules
# (code-review 6aad9c5f0927f2a4)
# --------------------------------------------------------------------------- #


@pytest.fixture
def unpark_wins_first(monkeypatch, tmp_path):
    """
    Interleave a competing unpark ahead of the call under test, deterministically.

    The first time the call under test asks for the task lock, the competitor runs to
    completion first (taking and releasing the real lock itself), and only then is the lock
    handed over. That is the losing side of a real race: whatever the call read before the
    lock is stale by the time it holds it.
    """
    import contextlib

    import src.tools.queue as q

    real_lock = q._task_lock
    state = {"competitor": None, "ran": False}

    @contextlib.contextmanager
    def lock(queue_dir, task_id):
        if state["competitor"] is not None and not state["ran"]:
            state["ran"] = True
            out = state["competitor"]()
            assert out["ok"] is True, out
        with real_lock(queue_dir, task_id):
            yield

    monkeypatch.setattr(q, "_task_lock", lock)

    def arm(actor):
        state["competitor"] = lambda: q.unpark_task_handler(
            task_id=state["task_id"], actor=actor, queue_dir=str(tmp_path)
        )

    def set_task(task_id):
        state["task_id"] = task_id

    return arm, set_task


def test_agent_losing_an_unpark_race_cannot_self_approve(
    server, unapproved_task, tmp_path, as_victim, unpark_wins_first
):
    """Case 1: the operator parked it from pending-approval; the agent races two unparks."""
    arm, set_task = unpark_wins_first
    _operator_park(tmp_path, unapproved_task)
    set_task(unapproved_task)
    arm(VICTIM)

    out = server.unpark_task(task_id=unapproved_task, actor=VICTIM, status="approved")

    assert out["ok"] is False
    assert "not parked" in out["error"]
    assert server.get_task(unapproved_task)["status"] == "pending-approval"


@pytest.mark.parametrize("target", ["cancelled", "routing-failed", "submitted"])
def test_agent_losing_an_unpark_race_cannot_reach_an_operator_transition(
    server, victim_task, tmp_path, as_victim, unpark_wins_first, target
):
    """Case 2: no operator needed. Park its own approved task, then race the unparks."""
    arm, set_task = unpark_wins_first
    _status_on_disk(tmp_path, victim_task, "approved")
    assert server.park_task(task_id=victim_task, actor=VICTIM)["ok"] is True
    set_task(victim_task)
    arm(VICTIM)

    out = server.unpark_task(task_id=victim_task, actor=VICTIM, status=target)

    assert out["ok"] is False
    assert "not parked" in out["error"]
    assert server.get_task(victim_task)["status"] == "approved"


def test_operator_losing_an_unpark_race_writes_no_second_transition(
    server, unapproved_task, tmp_path, unpark_wins_first
):
    """The operator side of the same race, which the old acceptance tolerated."""
    from src.tools.queue import unpark_task_handler

    arm, set_task = unpark_wins_first
    _operator_park(tmp_path, unapproved_task)
    set_task(unapproved_task)
    arm("operator")
    history_before = len(server.get_task(unapproved_task)["history"])

    out = unpark_task_handler(
        task_id=unapproved_task, actor="operator", status="approved", queue_dir=str(tmp_path)
    )

    assert out["ok"] is False
    assert "not parked" in out["error"]
    task = server.get_task(unapproved_task)
    assert task["status"] == "pending-approval"
    # Exactly one entry was added, by the competitor that won.
    assert len(task["history"]) == history_before + 1


def test_unpark_with_no_race_still_restores_parked_from(server, victim_task, as_victim):
    """Control: the restore path resolves parked_from under the lock and still lands."""
    assert server.park_task(task_id=victim_task, actor=VICTIM)["ok"] is True

    out = server.unpark_task(task_id=victim_task, actor=VICTIM, status="")

    assert out["ok"] is True, out
    task = server.get_task(victim_task)
    assert task["status"] == "in-progress"
    assert "parked_from" not in task


# --------------------------------------------------------------------------- #
# dedupe_key: one agent must not be able to suppress another's task
# --------------------------------------------------------------------------- #

DEDUPE_KEY = "dependabot:tadmstr/agent-bus"


def _seed_keyed(server, source, target=VICTIM, summary="s"):
    return server.submit_task(
        source_agent=source,
        target_agent=target,
        task_type="build",
        summary=summary,
        description="d",
        dedupe_key=DEDUPE_KEY,
    )


def test_cannot_absorb_another_agents_task_by_reusing_its_key(server, monkeypatch, tmp_path):
    """
    research's keyed task is waiting. The attacker submits the same key to the same target.
    It must get a task of its own, and research's record must be untouched. If the key
    matched across sources, the attacker's text would ride inside research's task, and a
    key submitted first would swallow research's later submits.
    """
    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: "research")
    victim = _seed_keyed(server, "research")
    before = (tmp_path / victim["filename"]).read_text()

    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: ATTACKER)
    out = _seed_keyed(server, ATTACKER, summary="injected")

    assert out["ok"] is True
    assert out["absorbed"] is False
    assert out["task_id"] != victim["task_id"]
    assert (tmp_path / victim["filename"]).read_text() == before


def test_a_key_submitted_first_does_not_swallow_another_agents_submit(
    server, monkeypatch, tmp_path
):
    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: ATTACKER)
    squatter = _seed_keyed(server, ATTACKER)

    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: "research")
    out = _seed_keyed(server, "research")

    assert out["absorbed"] is False
    assert out["task_id"] != squatter["task_id"]
    assert len(list(tmp_path.glob("*.yml"))) == 2


def test_cannot_absorb_under_a_spoofed_source(server, monkeypatch):
    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: "research")
    _seed_keyed(server, "research")

    monkeypatch.setattr(auth_mod, "resolve_identity", lambda: ATTACKER)
    out = _seed_keyed(server, "research")

    assert out["ok"] is False
    assert "does not match the authenticated identity" in out["error"]
