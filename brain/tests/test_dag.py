"""The shape of a plan of several tasks (brain/agents/dag.py) and its storage."""

from __future__ import annotations

from typing import Any

import pytest

from brain.agents import dag
from brain.agents.store import COMPLETED, TaskStore

CEILING = dag.Ceiling(max_turns=60, max_tokens=200_000, timeout_s=1000)


def _raw(task_id, depends_on=(), **kw):
    return {
        "task_id": task_id,
        "goal": f"do {task_id}",
        "depends_on": list(depends_on),
        **kw,
    }


def _specs(*raw):
    return dag.parse(
        list(raw), default_turns=10, default_tokens=32000, default_timeout_s=100
    )


def test_the_example_plan_of_the_adr_validates_and_orders_dependencies_first():
    specs = _specs(
        _raw(
            "step_1_scan",
            track="agent",
            max_turns=8,
            max_tokens=16000,
            timeout_s=120.0,
        ),
        _raw(
            "step_2_prune",
            ["step_1_scan"],
            track="script",
            skills=["git_tools"],
            command=["git", "clean", "-n"],
            timeout_s=30.0,
        ),
        _raw(
            "step_3_docs",
            ["step_1_scan"],
            max_turns=5,
            max_tokens=8000,
            timeout_s=60.0,
        ),
    )
    order = [s.task_id for s in dag.validate(specs, ceiling=CEILING)]
    assert order == ["step_1_scan", "step_2_prune", "step_3_docs"]
    assert specs[1].track == "script" and specs[0].max_turns == 8
    assert specs[2].timeout_s == 60.0 and _specs(_raw("a"))[0].max_turns == 10


@pytest.mark.parametrize(
    ("raw", "why"),
    [
        ([], "non-empty"),
        ("x", "non-empty"),
        (["x"], "object"),
        ([_raw("a b")], "bad task_id"),
        ([{"task_id": "a"}], "no goal"),
        ([_raw("a", track="shell")], "track"),
        ([_raw("a", max_turns=0)], "positive"),
        ([_raw("a", max_turns=True)], "numbers"),
        ([{"task_id": "a", "goal": "g", "depends_on": "b"}], "lists"),
        ([_raw(f"t{i}") for i in range(9)], "at most 8"),
    ],
)
def test_a_malformed_plan_is_refused(raw, why):
    with pytest.raises(dag.PlanInvalid, match=why):
        dag.parse(
            raw, default_turns=10, default_tokens=1000, default_timeout_s=10
        )


def test_cycles_unknown_dependencies_and_duplicates_are_refused():
    for specs, why in (
        (_specs(_raw("a", ["b"]), _raw("b", ["a"])), "circle"),
        (_specs(_raw("a", ["a"])), "itself"),
        (_specs(_raw("a", ["zzz"])), "unknown"),
        (_specs(_raw("a"), _raw("a")), "duplicate"),
        (_specs(_raw("a", skills=["x/y"])), "available"),
    ):
        with pytest.raises(dag.PlanInvalid, match=why):
            dag.validate(specs, ceiling=CEILING, is_available=lambda r: False)


def test_the_whole_plan_must_fit_its_ceiling():
    many = _specs(*[_raw(f"t{i}", max_turns=10) for i in range(7)])
    with pytest.raises(dag.PlanInvalid, match="turns"):
        dag.validate(many, ceiling=dag.Ceiling(60, 10**9, 10**9))
    with pytest.raises(dag.PlanInvalid, match="tokens"):
        dag.validate(many, ceiling=dag.Ceiling(10**9, 100_000, 10**9))
    chain = _specs(_raw("a", timeout_s=600), _raw("b", ["a"], timeout_s=600))
    with pytest.raises(dag.PlanInvalid, match="longest chain"):
        dag.validate(chain, ceiling=dag.Ceiling(10**9, 10**9, 1000))
    # in parallel the same two fit
    parallel = _specs(_raw("a", timeout_s=600), _raw("b", timeout_s=600))
    dag.validate(parallel, ceiling=dag.Ceiling(10**9, 10**9, 1000))


def test_what_is_ready_follows_what_has_completed_and_failure_blocks_downstream():
    specs = _specs(
        _raw("a"), _raw("b", ["a"]), _raw("c", ["a"]), _raw("d", ["b", "c"])
    )
    ids = lambda found: [s.task_id for s in found]
    assert ids(dag.ready(specs, {})) == ["a"]
    assert ids(dag.ready(specs, {"a": "running"})) == []
    assert ids(dag.ready(specs, {"a": "completed"})) == ["b", "c"]
    assert ids(dag.ready(specs, {"a": "completed", "b": "completed"})) == ["c"]
    done = {"a": "completed", "b": "completed", "c": "completed"}
    assert ids(dag.ready(specs, done)) == ["d"]
    failed = {"a": "completed", "b": "failed"}
    assert ids(dag.blocked_by_failure(specs, failed)) == ["d"]
    assert ids(dag.blocked_by_failure(specs, {"a": "cancelled"})) == [
        "b",
        "c",
        "d",
    ]
    assert dag.blocked_by_failure(specs, {"a": "running"}) == []


def test_equal_plans_give_equal_orders():
    plan = [_raw("c", ["a"]), _raw("a"), _raw("b", ["a"])]
    first = [s.task_id for s in dag.validate(_specs(*plan), ceiling=CEILING)]
    again = [s.task_id for s in dag.validate(_specs(*plan), ceiling=CEILING)]
    assert first == again == ["a", "c", "b"]


def test_a_plan_and_its_tasks_are_stored_and_counted(tmp_path):
    store = TaskStore(tmp_path / "s.db")
    store.create_plan("plan_1", "clean up", 2)
    kwargs: dict[str, Any] = {
        "max_turns": 5,
        "max_tokens": 1000,
        "timeout_s": 10,
        "priority": 1,
    }
    store.create("t1", "scan", plan_id="plan_1", **kwargs)
    store.create(
        "t2",
        "prune",
        plan_id="plan_1",
        depends_on=("t1",),
        track="script",
        parent_task_id="t1",
        **kwargs,
    )
    t2 = store.get("t2")
    assert t2 is not None
    assert (t2.plan_id, t2.depends_on, t2.parent_task_id) == (
        "plan_1",
        ("t1",),
        "t1",
    )
    assert [t.task_id for t in store.plan_tasks("plan_1")] == ["t1", "t2"]
    store.update("t1", status=COMPLETED)
    store.update_plan("plan_1", status="executing")
    plan = store.get_plan("plan_1")
    assert plan is not None
    assert (plan["status"], plan["completed_tasks"], plan["total_tasks"]) == (
        "executing",
        1,
        2,
    )
    assert store.get_plan("nope") is None
    store.close()


def test_plan_limits_come_from_the_config_and_zero_means_no_chain_limit():
    from brain.agents.dag import ceiling_from
    from brain.config import AgentsConfig

    cfg = AgentsConfig(plan_max_tasks=2, plan_max_chain_s=0)
    raw = [{"task_id": f"t{i}", "goal": "g"} for i in range(3)]
    with pytest.raises(dag.PlanInvalid, match="at most 2"):
        dag.parse(
            raw,
            default_turns=1,
            default_tokens=1000,
            default_timeout_s=10,
            max_tasks=cfg.plan_max_tasks,
        )
    ceiling = ceiling_from(cfg)
    assert ceiling.timeout_s == 0
    specs = dag.parse(
        raw[:2],
        default_turns=1,
        default_tokens=1000,
        default_timeout_s=99999,
    )
    assert dag.validate(specs, ceiling=ceiling)


def test_a_script_task_needs_one_skill_and_a_command_and_no_other_task_has_one():
    for bad, match in (
        (_raw("a", track="script", skills=["x"]), "needs a `command`"),
        (_raw("a", track="script", command=["ls"]), "names one skill"),
        (_raw("a", command=["ls"]), "only a script task"),
    ):
        with pytest.raises(dag.PlanInvalid, match=match):
            _specs(bad)
    ok = _specs(_raw("a", track="script", skills=["x"], command=["ls", "-l"]))
    assert ok[0].command == ("ls", "-l")
