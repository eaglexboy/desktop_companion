"""A planner's work plan: checked, cleared as a whole, asked about once, stored."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from brain.agents import dag
from brain.agents import plan as planning
from brain.agents.proposal import PlanProposer, clear
from brain.agents.store import TaskStore
from brain.config import AgentsConfig


def _task(name, depends_on=(), **kw):
    return {
        "task_id": name,
        "goal": f"do {name}",
        "skills": ["src/echoer"],
        "depends_on": list(depends_on),
        **kw,
    }


def _plan(*tasks, summary="a job in parts"):
    return {"summary": summary, "tasks": list(tasks)}


@pytest.fixture
def store(tmp_path):
    s = TaskStore(tmp_path / "t.db")
    yield s
    s.close()


def _parent(store):
    return store.create(
        "task_00000001",
        "big job",
        max_turns=10,
        max_tokens=32000,
        timeout_s=300,
        priority=1,
    )


class Asker:
    def __init__(self, allow=True):
        self.allow = allow
        self.questions = []

    async def __call__(self, question):
        self.questions.append(question)
        return SimpleNamespace(allowed=self.allow)


def _proposer(store, asker, cfg=None, review=None):
    return PlanProposer(
        lambda: cfg or AgentsConfig(),
        store,
        asker,
        lambda ref: ref in ("src/echoer", "src/other"),
        review,
    )


def _run(store, tmp_path):
    handed = []
    return SimpleNamespace(
        task=_parent(store),
        working_area=tmp_path / "area",
        hand_off=handed.append,
        handed=handed,
    )


async def test_a_good_plan_is_stored_in_dependency_order_with_real_ids(
    store, tmp_path
):
    asker = Asker()
    run = _run(store, tmp_path)
    reply = json.loads(
        await _proposer(store, asker)(
            run,
            _plan(_task("b", ["a"]), _task("a"), _task("c", ["a", "b"])),
        )
    )
    assert run.handed == [reply["plan_id"]]
    assert reply["status"] == "accepted" and reply["oversight"] == "normal"
    names = [n["name"] for n in reply["execution_graph"]]
    assert names == ["a", "b", "c"]
    ids = {n["name"]: n["task_id"] for n in reply["execution_graph"]}
    assert all(i.startswith("task_") for i in ids.values())
    c = store.get(ids["c"])
    assert c.plan_id == reply["plan_id"] and c.parent_task_id == "task_00000001"
    assert set(c.depends_on) == {ids["a"], ids["b"]} and c.status == "pending"
    assert store.get_plan(reply["plan_id"])["total_tasks"] == 3
    assert not asker.questions  # normal oversight: no question for the plan


async def test_a_bad_plan_is_refused_with_a_reason(store, tmp_path):
    run = _run(store, tmp_path)
    ask = _proposer(store, Asker())
    for bad, match in (
        ({"tasks": [_task("a")]}, "summary"),
        (_plan(_task("a", ["b"]), _task("b", ["a"])), "circle"),
        (_plan(_task("a", ["zzz"])), "unknown"),
        (_plan(_task("a", skills=["nope/nope"])), "no skill"),
        (_plan(_task("a", max_turns=99), _task("b", max_turns=99)), "turns"),
    ):
        with pytest.raises(
            (dag.PlanInvalid, planning.PlanRejected), match=match
        ):
            await ask(run, bad)
    assert not store.list()[1:]  # only the planner's own task exists


async def test_configured_limits_apply(store, tmp_path):
    cfg = AgentsConfig(plan_max_tasks=2)
    with pytest.raises(dag.PlanInvalid, match="at most 2"):
        await _proposer(store, Asker(), cfg)(
            _run(store, tmp_path), _plan(_task("a"), _task("b"), _task("c"))
        )


async def test_a_risky_task_makes_the_whole_plan_high_and_asks_once(
    store, tmp_path
):
    risky = _task(
        "b",
        steps=[{"tool": "run", "what": "delete", "irreversible": True}],
    )
    asker = Asker()
    reply = json.loads(
        await _proposer(store, asker)(
            _run(store, tmp_path), _plan(_task("a"), risky)
        )
    )
    assert reply["oversight"] == "high"
    assert len(asker.questions) == 1
    assert "do b" in "".join(asker.questions[0].lines)


async def test_a_declined_plan_is_not_stored(store, tmp_path):
    risky = _task(
        "a", steps=[{"tool": "run", "network": True, "irreversible": True}]
    )
    with pytest.raises(planning.PlanRejected, match="declined"):
        await _proposer(store, Asker(allow=False))(
            _run(store, tmp_path), _plan(risky)
        )
    assert len(store.list()) == 1


async def test_the_reviewer_can_raise_a_plan_but_never_lower_it(
    store, tmp_path
):
    async def raises(goal, listing):
        return "raise"

    plan = _plan(_task("a"))
    cleared = await clear(
        plan,
        cfg=AgentsConfig(),
        working_area=tmp_path,
        is_available=lambda r: True,
        review=raises,
    )
    assert cleared.oversight.level == "high"  # normal floor, raised once

    async def lowers(goal, listing):
        return "ok"

    cleared = await clear(
        plan,
        cfg=AgentsConfig(),
        working_area=tmp_path,
        is_available=lambda r: True,
        review=lowers,
    )
    assert cleared.oversight.level == "normal"


async def test_a_script_task_keeps_its_command(store, tmp_path):
    reply = json.loads(
        await _proposer(store, Asker())(
            _run(store, tmp_path),
            _plan(_task("s", track="script", command=["echo", "hi"])),
        )
    )
    saved = store.get(reply["execution_graph"][0]["task_id"])
    assert saved.track == "script" and saved.command == ("echo", "hi")


async def test_a_script_task_declares_what_it_needs_and_the_plan_is_cleared_on_it(
    store, tmp_path
):
    asker = Asker()
    run = _run(store, tmp_path)
    reply = json.loads(
        await _proposer(store, asker)(
            run,
            _plan(
                _task(
                    "s",
                    track="script",
                    command=["cat", "/data/a.txt"],
                    read=["/data/a.txt"],
                )
            ),
        )
    )
    saved = store.get(reply["execution_graph"][0]["task_id"])
    assert saved.access == {
        "read": ["/data/a.txt"],
        "write": [],
        "network": False,
    }
    assert reply["oversight"] == "normal" and not asker.questions

    # writing outside the task's own folder makes the whole plan high
    risky = json.loads(
        await _proposer(store, asker)(
            run,
            _plan(
                _task(
                    "w",
                    track="script",
                    command=["touch", "/data/b"],
                    write=["/data"],
                )
            ),
        )
    )
    assert risky["oversight"] == "high" and len(asker.questions) == 1


async def test_only_a_script_task_may_declare_access(store, tmp_path):
    with pytest.raises(dag.PlanInvalid, match="only a script task"):
        await _proposer(store, Asker())(
            _run(store, tmp_path), _plan(_task("a", read=["/x"]))
        )
