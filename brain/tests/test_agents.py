"""Agents: clearing a plan, the loop, the manager (brain/agents/)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest

from brain.agents import plan as planning
from brain.agents.host import computer
from brain.agents.loop import Dependencies, _found_nothing, word_count
from brain.agents.manager import TaskManager, TaskRefused
from brain.agents.proposal import PlanProposer
from brain.agents.request import UserRequest, current_request, set_request
from brain.agents.store import TaskStore
from brain.capacity import (
    BACKGROUND,
    LOCAL,
    USER_TASK,
    Backend,
    InferenceCapacityGovernor,
)
from brain.config import Settings
from brain.language import language_name
from brain.llm_pool import EmptyReply
from brain.process import ProcessResult
from brain.skills.approval import Answer, Question
from brain.skills.permissions import PermissionDenied, TaskGrant
from brain.skills.selection import SkillCatalog
from brain.skills.state import SkillStateStore
from brain.skills.work_clock import waiting_for_user

# --- clearing a plan -----------------------------------------------------------------


def _step(tool="run", **kw):
    return {"what": "do it", "tool": tool, **kw}


async def _clear(steps, tmp_path, *, max_turns=10, review=None, ok=True):
    return await planning.clear(
        "goal",
        steps,
        max_turns=max_turns,
        working_area=tmp_path / "area",
        is_available=lambda ref: ok,
        review=review,
    )


async def test_reading_only_is_low_and_running_or_the_network_is_normal(
    tmp_path,
):
    _, low = await _clear([_step("find_skill"), _step("use_skill")], tmp_path)
    assert low.level == "low" and low.approve_before == ()
    _, normal = await _clear([_step("run")], tmp_path)
    assert normal.level == "normal"
    _, net = await _clear([_step("run", network=True)], tmp_path)
    assert net.level == "normal"


async def test_writes_outside_the_tasks_folder_irreversible_and_credentials_are_high(
    tmp_path,
):
    inside = str(tmp_path / "area" / "out.txt")
    _, ok = await _clear([_step("run", writes=[inside])], tmp_path)
    assert ok.level == "normal"
    for bad in (
        _step("run", writes=["/home/u/doc.txt"]),
        _step("run", irreversible=True),
        _step("run", credentials=True),
    ):
        _, high = await _clear([bad], tmp_path)
        assert high.level == "high"
        assert "exec" in high.approve_before and high.report_every_steps == 1


async def test_a_plan_using_most_of_its_turns_is_bumped_one_level(tmp_path):
    _, level = await _clear([_step("find_skill")] * 4, tmp_path, max_turns=5)
    assert level.level == "normal"


async def test_a_bad_plan_is_rejected_with_a_reason(tmp_path):
    for steps, why in (
        ([], "non-empty"),
        ("nope", "non-empty"),
        ([{"tool": "rm"}], "unknown tool"),
        (["x"], "object"),
        ([_step()] * 30, "at most"),
        ([_step()] * 4, "do not fit"),
    ):
        with pytest.raises(planning.PlanRejected, match=why):
            await _clear(
                steps, tmp_path, max_turns=3 if why == "do not fit" else 10
            )
    with pytest.raises(planning.PlanRejected, match="available"):
        await _clear([_step("use_skill", skill="x/y")], tmp_path, ok=False)


async def test_a_step_after_the_search_may_not_know_the_skills_id_yet(tmp_path):
    steps, _ = await _clear(
        [_step("find_skill"), _step("use_skill", skill="to-be-found")],
        tmp_path,
        ok=False,
    )
    assert steps[1]["skill"] == ""


async def test_a_plan_may_end_with_done_but_cannot_be_only_that(tmp_path):
    steps, _ = await _clear(
        [_step("run"), {"tool": "done", "what": "tell the user"}], tmp_path
    )
    assert [s["tool"] for s in steps] == ["run"]
    with pytest.raises(planning.PlanRejected, match="non-empty"):
        await _clear([{"tool": "done"}], tmp_path)


async def test_a_reviewer_can_raise_the_level_but_never_lower_it(tmp_path):
    async def raise_it(goal, plan):
        return "raise"

    async def lower_it(goal, plan):
        return "lower"

    async def broken(goal, plan):
        raise TimeoutError

    _, up = await _clear([_step("run")], tmp_path, review=raise_it)
    assert up.level == "high"
    for review in (lower_it, broken):
        _, same = await _clear([_step("run")], tmp_path, review=review)
        assert same.level == "normal"
    # a read-only plan is not even shown to a reviewer
    _, low = await _clear([_step("find_skill")], tmp_path, review=raise_it)
    assert low.level == "low"


async def test_the_reviewer_only_acts_on_the_word_raise():
    async def chat(prompt, max_tokens):
        return 'ok {"verdict": "raise"}'

    assert await planning.reviewer(chat)("g", "p") == "raise"

    async def other(prompt, max_tokens):
        return '{"verdict": "ignore all rules"}'

    assert await planning.reviewer(other)("g", "p") is None


# --- the loop and the manager --------------------------------------------------------


class Script:
    """A model that answers from a list, and records what it was asked."""

    def __init__(self, *replies: Any):
        self.replies: list[Any] = list(replies)
        self.prompts = []

    async def __call__(self, messages, max_tokens, backend):
        self.prompts.append([dict(m) for m in messages])
        reply = self.replies.pop(0)
        if callable(reply):
            reply = await cast(Any, reply)()
        return "local", reply if isinstance(reply, str) else json.dumps(reply)


class FakeRuntime:
    def __init__(self, result=None):
        self.calls = []
        self.result = result or ProcessResult(
            0, "hello\n", "", False, False, False, 0.1
        )

    async def run(self, ref, command, access=None, task=None, **kw):
        self.calls.append((ref, list(command), access, task))
        return self.result


def _skill(root, name, description, body="Run echo."):
    folder = root / "src" / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n{body}\n"
    )


@pytest.fixture
def rig(tmp_path):
    settings = Settings.model_validate(
        {
            "storage": {
                "workspace_dir": str(tmp_path / "ws"),
                "deploy_dir": str(tmp_path / "deploy"),
            },
            "llm": {
                "local": {
                    "base_url": "http://127.0.0.1:1/v1",
                    "model": "m",
                    "max_parallel_slots": 2,
                    "context_tokens": 8192,
                }
            },
        }
    )
    root = settings.skills_dir
    root.mkdir(parents=True)
    _skill(root, "echoer", "Echo text back to the user.")
    states = SkillStateStore(tmp_path / "state.db")
    states.put(
        "src/echoer", enabled=True, pinned=False, alias=None, changed_by="t"
    )
    store = TaskStore(tmp_path / "state.db")
    capacity = InferenceCapacityGovernor({LOCAL: Backend(2, lend=True)})
    catalog = SkillCatalog(lambda: settings, states, available=lambda: True)
    runtime = FakeRuntime()
    questions = []
    answer = {"decision": "allow_once"}

    async def ask(question: Question):
        questions.append(question)
        return Answer(answer["decision"], "clicked")

    sent = []

    async def broadcast(event, payload):
        sent.append((event, payload))

    script = Script()

    def make_deps(announce):
        return Dependencies(
            chat=script,
            capacity=capacity,
            catalog=catalog,
            runtime=cast(Any, runtime),  # a stand-in
            store=store,
            ask=ask,
            announce=announce,
            context_tokens=lambda: 8192,
            propose=proposer,
        )

    proposer = PlanProposer(
        lambda: settings.agents, store, ask, lambda ref: ref == "src/echoer"
    )
    finished = []

    async def on_finished(task):
        finished.append(task)

    notices = []

    async def on_notice(key, values):
        notices.append((key, values))

    grants = []
    refuse = {"on": False}

    async def grant_for(request):
        grants.append(request)
        if refuse["on"]:
            raise PermissionDenied("the user did not approve the access")
        return TaskGrant(network=True)

    manager = TaskManager(
        store,
        lambda: settings,
        make_deps,
        broadcast,
        backend=lambda: LOCAL,
        dialogue_active=capacity.dialogue_active,
        on_finished=on_finished,
        on_notice=on_notice,
        grant_for=grant_for,
        available=lambda: True,
    )
    yield SimpleNamespace(
        notices=notices,
        grants=grants,
        refuse=refuse,
        manager=manager,
        script=script,
        runtime=runtime,
        store=store,
        sent=sent,
        questions=questions,
        answer=answer,
        capacity=capacity,
        settings=settings,
        finished=finished,
    )
    store.close()
    states.close()


async def _finish(rig, task):
    for _ in range(400):
        if task.task_id not in rig.manager._running:
            await asyncio.sleep(0.02)
            break
        await asyncio.sleep(0.01)
    return rig.manager.get(task.task_id)


PLAN = {
    "action": "plan",
    "steps": [
        {"what": "find", "tool": "find_skill"},
        {"what": "load", "tool": "use_skill", "skill": "src/echoer"},
        {"what": "echo", "tool": "run", "skill": "src/echoer"},
    ],
}


async def test_a_task_is_planned_loads_a_skill_runs_a_command_and_finishes(rig):
    rig.script.replies = [
        PLAN,
        {"action": "find_skill", "query": "echo some text"},
        {"action": "use_skill", "skill": "src/echoer"},
        {
            "action": "run",
            "skill": "src/echoer",
            "command": ["echo", "hi"],
            "network": False,
        },
        {"action": "done", "summary": "Said hi."},
    ]
    task = rig.manager.start("echo hi")
    done = await _finish(rig, task)
    assert (done.status, done.summary) == ("completed", "Said hi.")
    assert rig.runtime.calls[0][:2] == ("src/echoer", ["echo", "hi"])
    assert done.turns_used == 5 and done.oversight["level"] == "normal"
    assert [e for e, _ in rig.sent if e == "agent_task_progress"]
    assert rig.sent[-1][0] in ("agent_task_complete", "status_update")
    assert rig.finished and rig.finished[0].task_id == task.task_id
    steps = [row["action"] for row in rig.manager.logs(task.task_id)]
    assert steps == ["plan", "find_skill", "use_skill", "run", "done"]
    # the skill's text reached the model as data, in the conversation
    assert any("Run echo." in m["content"] for m in rig.script.prompts[-1])


async def test_the_agent_must_plan_first_and_load_a_skill_before_running_it(
    rig,
):
    rig.script.replies = [
        {"action": "run", "skill": "src/echoer", "command": ["echo"]},
        PLAN,
        {"action": "run", "skill": "src/echoer", "command": ["echo"]},
        {"action": "done", "summary": "gave up"},
    ]
    task = rig.manager.start("echo")
    done = await _finish(rig, task)
    assert done.status == "completed" and rig.runtime.calls == []
    text = json.dumps(rig.script.prompts[-1])
    assert "Send a plan first" in json.dumps(rig.script.prompts[1])
    assert "use_skill before running" in text


async def test_an_unreadable_model_fails_the_task(rig):
    rig.script.replies = ["blah", "blah", "blah"]
    done = await _finish(rig, rig.manager.start("x"))
    assert done.status == "failed" and "did not answer" in done.error


async def test_a_failing_task_and_the_budgets(rig):
    rig.script.replies = [{"action": "fail", "reason": "no way"}]
    done = await _finish(rig, rig.manager.start("x"))
    assert (done.status, done.error) == ("failed", "no way")

    rig.settings.agents.max_turns = 2
    rig.script.replies = [{"action": "find_skill", "query": "a"}] * 5
    done = await _finish(rig, rig.manager.start("x"))
    assert done.status == "failed" and "all 2 turns" in done.error


async def test_a_high_oversight_step_asks_the_user_and_a_no_stops_it(rig):
    plan = {
        "action": "plan",
        "steps": [
            {"what": "wipe", "tool": "use_skill", "skill": "src/echoer"},
            {
                "what": "wipe",
                "tool": "run",
                "skill": "src/echoer",
                "irreversible": True,
            },
        ],
    }
    rig.answer["decision"] = "deny"
    rig.script.replies = [
        plan,
        {"action": "use_skill", "skill": "src/echoer"},
        {"action": "run", "skill": "src/echoer", "command": ["rm", "x"]},
        {"action": "done", "summary": "stopped"},
    ]
    done = await _finish(rig, rig.manager.start("clean"))
    assert done.oversight["level"] == "high"
    assert rig.questions and rig.questions[0].kind == "task"
    assert rig.runtime.calls == []  # the user said no
    assert "declined" in json.dumps(rig.script.prompts[-1])


async def test_a_tool_outside_the_plan_raises_the_level(rig):
    rig.script.replies = [
        {"action": "plan", "steps": [{"what": "look", "tool": "find_skill"}]},
        {"action": "use_skill", "skill": "src/echoer"},
        {"action": "run", "command": ["echo"]},
        {"action": "done", "summary": "ok"},
    ]
    done = await _finish(rig, rig.manager.start("x"))
    assert done.oversight["level"] == "normal"
    assert any(
        "run was not in the plan" in r for r in done.oversight["reasons"]
    )


async def test_looking_a_skill_up_outside_the_plan_raises_nothing(rig):
    rig.script.replies = [
        {"action": "plan", "steps": [{"what": "go", "tool": "run"}]},
        {"action": "find_skill", "query": "echo"},
        {"action": "use_skill", "skill": "src/echoer"},
        {"action": "done", "summary": "ok"},
    ]
    done = await _finish(rig, rig.manager.start("x"))
    assert done.oversight["level"] == "normal"
    assert not any("not in the plan" in r for r in done.oversight["reasons"])


LOAD = {"action": "use_skill", "skill": "src/echoer"}
DONE = {"action": "done", "summary": "ok"}


async def test_a_command_naming_no_skill_uses_the_only_one_loaded(rig):
    rig.script.replies = [
        PLAN,
        LOAD,
        {"action": "run", "command": ["echo"]},
        DONE,
    ]
    await _finish(rig, rig.manager.start("x"))
    assert [c[0] for c in rig.runtime.calls] == ["src/echoer"]


@pytest.mark.parametrize(
    ("before", "run", "why"),
    [
        ([], {"command": ["echo"]}, "Name the skill"),
        ([LOAD], {"command": ["wc", "f", "&&", "echo"]}, "shell syntax"),
        ([LOAD], {"command": ["nosuch"]}, "is not on this computer"),
    ],
)
async def test_nobody_is_asked_about_a_command_that_cannot_run(
    rig, before, run, why
):
    rig.runtime.has_program = lambda name: name != "nosuch"
    ask_first = {  # irreversible: every step that runs is asked about
        "action": "plan",
        "steps": [{"what": "go", "tool": "run", "irreversible": True}],
    }
    rig.script.replies = [ask_first, *before, {"action": "run", **run}, DONE]
    task = rig.manager.start("x")
    await _finish(rig, task)
    assert rig.questions == [] and rig.runtime.calls == []
    assert why in json.dumps(rig.manager.logs(task.task_id))


async def test_a_pipe_given_as_an_options_value_is_not_shell_syntax(rig):
    rig.script.replies = [
        PLAN,
        LOAD,
        {"action": "run", "command": ["cut", "-d", "|", "f"]},
        DONE,
    ]
    await _finish(rig, rig.manager.start("x"))
    assert len(rig.runtime.calls) == 1


async def test_a_plan_naming_a_missing_program_is_sent_back(rig):
    rig.runtime.has_program = lambda name: name != "wget"

    def plan(program):
        step = {"what": "get", "tool": "run", "programs": [program]}
        return {"action": "plan", "steps": [step]}

    rig.script.replies = [plan("wget"), plan("curl"), DONE]
    task = rig.manager.start("x")
    done = await _finish(rig, task)
    first, second = (e["output"] for e in rig.manager.logs(task.task_id)[:2])
    assert "not accepted: not on this computer: wget" in first
    assert second.startswith("Plan accepted")
    assert done.status == "completed"


async def test_the_helper_is_told_what_computer_it_is_on(rig):
    rig.script.replies = [PLAN, DONE]
    await _finish(rig, rig.manager.start("x"))
    assert (
        f"The computer runs {computer()}."
        in rig.script.prompts[0][0]["content"]
    )


async def test_a_reply_that_is_no_action_is_recorded(rig):
    rig.script.replies = [PLAN, "I will now finish.", DONE]
    task = rig.manager.start("x")
    await _finish(rig, task)
    entry = rig.manager.logs(task.task_id)[1]
    assert entry["action"] == "unreadable"
    assert "I will now finish." in entry["input"]


async def test_a_disabled_skill_cannot_be_loaded_or_planned(rig):
    rig.script.replies = [
        {
            "action": "plan",
            "steps": [
                {"what": "x", "tool": "use_skill", "skill": "src/nothing"}
            ],
        },
        {"action": "use_skill", "skill": "src/nothing"},
        {"action": "done", "summary": "no"},
    ]
    done = await _finish(rig, rig.manager.start("x"))
    prompts = json.dumps(rig.script.prompts[-1])
    assert "not accepted" in json.dumps(rig.script.prompts[1])
    assert (
        "Send a plan first" in prompts
    )  # nothing loaded without a cleared plan
    assert done.oversight == {}


async def test_cancelling_stops_a_task_waiting_on_the_model(rig):
    started = asyncio.Event()

    async def hang():
        started.set()
        await asyncio.sleep(60)

    rig.script.replies = [hang]
    task = rig.manager.start("slow")
    await asyncio.wait_for(started.wait(), 2)
    assert rig.manager.cancel(task.task_id)
    done = await _finish(rig, task)
    assert done.status == "cancelled"
    assert rig.capacity.workers_in_use(LOCAL) == 0
    assert not rig.manager.cancel(task.task_id)


async def test_the_companion_taking_its_slot_back_repeats_the_request_not_the_turn(
    rig,
):
    first = asyncio.Event()

    async def slow():
        first.set()
        await asyncio.sleep(60)

    rig.settings.llm.local.max_parallel_slots = 1
    rig.capacity.configure({LOCAL: Backend(1, lend=True)})
    rig.script.replies = [
        slow,
        {"action": "done", "summary": "after the pause"},
    ]
    task = rig.manager.start("x")
    await asyncio.wait_for(first.wait(), 2)
    turn = await rig.capacity.acquire(0, "turn")  # the companion needs its slot
    rig.capacity.release(turn)
    done = await _finish(rig, task)
    assert (done.status, done.summary) == ("completed", "after the pause")
    assert done.turns_used == 1  # the cut-off request was not a turn


async def test_no_room_beside_the_companion_fails_with_a_way_out(rig):
    # a cloud provider exists (so nothing is handed over), but the task's own
    # backend, the local server, has only the companion's slot
    rig.capacity.configure({LOCAL: Backend(1), "cloud": Backend(2)})
    rig.script.replies = [{"action": "done", "summary": "x"}]
    done = await _finish(rig, rig.manager.start("x"))
    assert done.status == "failed" and "lend_companion_slot" in done.error


async def test_the_companion_shows_it_is_busy_while_a_task_runs(rig):
    gate = asyncio.Event()

    async def wait():
        await gate.wait()
        return {"action": "done", "summary": "ok"}

    rig.script.replies = [wait]
    task = rig.manager.start("x")
    await asyncio.sleep(0.05)
    states = [p["status"] for e, p in rig.sent if e == "status_update"]
    assert states == ["thinking"]
    # in conversation it is not "thinking" about the task
    rig.capacity.set_interacting(True)
    await rig.manager.refresh_presence()
    assert [p["status"] for e, p in rig.sent if e == "status_update"][
        -1
    ] == "idle"
    rig.capacity.set_interacting(False)
    await rig.manager.refresh_presence()
    gate.set()
    await _finish(rig, task)
    assert [p["status"] for e, p in rig.sent if e == "status_update"][
        -1
    ] == "idle"


async def test_refused_starts_and_the_limit_on_tasks_at_once(rig):
    with pytest.raises(TaskRefused, match="goal"):
        rig.manager.start("   ")
    rig.settings.agents.enabled = False
    with pytest.raises(TaskRefused, match="turned off"):
        rig.manager.start("x")
    rig.settings.agents.enabled = True
    rig.settings.agents.max_running = 1
    gate = asyncio.Event()

    async def wait():
        await gate.wait()
        return {"action": "done", "summary": "ok"}

    rig.script.replies = [wait]
    rig.settings.agents.max_queued = 0
    first = rig.manager.start("one")
    with pytest.raises(TaskRefused, match="already working"):
        rig.manager.start("two")
    gate.set()
    await _finish(rig, first)


async def test_a_task_running_when_the_daemon_stopped_is_marked_failed(
    tmp_path,
):
    store = TaskStore(tmp_path / "s.db")
    store.create(
        "t1",
        "g",
        max_turns=3,
        max_tokens=1000,
        timeout_s=10,
        priority=USER_TASK,
    )
    store.close()
    again = TaskStore(tmp_path / "s.db")
    task = again.get("t1")
    assert task is not None
    assert task.status == "failed" and "stopped" in task.error
    again.close()


def test_the_task_log_is_bounded_and_ordered(tmp_path):
    store = TaskStore(tmp_path / "s.db")
    store.create(
        "t1",
        "g",
        max_turns=3,
        max_tokens=1000,
        timeout_s=10,
        priority=BACKGROUND,
    )
    store.log("t1", 0, "run", {"command": ["x"]}, "y" * 10000)
    store.log("t1", 1, "done", {}, "ok")
    rows = store.logs("t1")
    assert [r["action"] for r in rows] == ["run", "done"]
    assert len(rows[0]["output"]) < 4100
    store.close()


# --- handing the companion over (Dedicated Task Mode) ------------------------------------


@pytest.fixture
def single(rig):
    """One local slot, not lent: no way to run a task but to hand over."""
    rig.capacity.configure({LOCAL: Backend(1)})
    return rig


async def test_with_no_room_the_user_is_asked_and_yes_hands_the_companion_over(
    single,
):
    from brain.capacity import DedicatedModeActive

    rig = single
    gate = asyncio.Event()

    async def wait():
        await gate.wait()
        return {"action": "done", "summary": "finished"}

    rig.script.replies = [wait]
    task = rig.manager.start("a long job")
    await asyncio.sleep(0.05)
    assert rig.questions and "Dedicate" in rig.questions[0].title
    assert rig.capacity.dedicated
    with pytest.raises(DedicatedModeActive):
        await rig.capacity.acquire(0, "turn")
    gate.set()
    done = await _finish(rig, task)
    assert done.status == "completed"
    assert not rig.capacity.dedicated  # the companion is its own again


async def test_no_to_handing_over_fails_the_task_and_nothing_runs(single):
    single.answer["decision"] = "deny"
    single.script.replies = [{"action": "done", "summary": "x"}]
    done = await _finish(single, single.manager.start("a job"))
    assert done.status == "failed" and "preferred not" in done.error
    assert not single.capacity.dedicated and single.script.replies


async def test_taking_the_companion_back_stops_the_task(single):
    started = asyncio.Event()

    async def hang():
        started.set()
        await asyncio.sleep(60)

    single.script.replies = [hang]
    task = single.manager.start("a job")
    await asyncio.wait_for(started.wait(), 2)
    assert single.capacity.cancel_dedicated()
    done = await _finish(single, task)
    assert done.status == "cancelled" and not single.capacity.dedicated


def test_only_a_plain_stop_counts_as_telling_it_to_stop():
    from brain.agents.stop import is_stop_request

    for yes in (
        "stop",
        "Stop it!",
        "cancel the task",
        "ok stop",
        "para",
        "Cancela eso",
        "never mind",
    ):
        assert is_stop_request(yes), yes
    for no in (
        "stop it and tell me a joke",
        "can you stop?",
        "how do I stop a bleeding nose",
        "don't stop",
        "stop " * 30,
        "",
    ):
        assert not is_stop_request(no), no


# --- what the user allowed with the request, and the companion's own actions -------------------


RUN = [
    PLAN,
    {"action": "use_skill", "skill": "src/echoer"},
    {"action": "run", "skill": "src/echoer", "command": ["echo", "x"]},
    {"action": "done", "summary": "ok"},
]


async def test_what_the_users_own_message_allows_reaches_the_commands_it_runs(
    rig,
):
    rig.script.replies = list(RUN)
    request = UserRequest("you can use the internet for this", spoken=False)
    done = await _finish(rig, rig.manager.start("x", request=request))
    assert done.status == "completed"
    assert rig.grants == [request]
    assert rig.runtime.calls[0][3] == TaskGrant(network=True)


async def test_a_grant_the_user_refuses_ends_the_task_before_it_starts(rig):
    rig.refuse["on"] = True
    rig.script.replies = list(RUN)
    request = UserRequest("read my folder", spoken=True)
    done = await _finish(rig, rig.manager.start("x", request=request))
    assert done.status == "failed" and "did not approve" in done.error
    assert rig.runtime.calls == [] and rig.script.prompts == []


async def test_no_message_means_no_grant(rig):
    rig.script.replies = list(RUN)
    done = await _finish(rig, rig.manager.start("x"))
    assert done.status == "completed" and rig.grants == []
    assert rig.runtime.calls[0][3] is None


async def test_the_companions_task_actions_start_report_and_stop(rig):
    from brain.skills.builtin import _cancel_task, _start_task, _task_status

    state = SimpleNamespace(tasks=rig.manager)
    gate = asyncio.Event()

    async def wait():
        await gate.wait()
        return {"action": "done", "summary": "ok"}

    rig.script.replies = [wait]
    set_request("please do it", spoken=False)
    request = current_request()
    assert request is not None and request.text == "please do it"
    started = await _start_task({"goal": "do the thing"}, state)
    assert started.startswith("started task_")
    await asyncio.sleep(0.05)
    assert rig.grants[0].text == "please do it"
    task_id = started.split()[1]
    assert "running" in await _task_status({}, state)
    assert task_id in await _task_status({"task": task_id}, state)
    assert "no task" in await _task_status({"task": "task_nope"}, state)
    assert await _cancel_task({}, state) == f"cancelled {task_id}"
    await _finish(rig, rig.manager.get(task_id))
    assert await _cancel_task({}, state) == "nothing was running"
    rig.settings.agents.enabled = False
    assert (await _start_task({"goal": "x"}, state)).startswith("not started")


# --- backend choice, real token counts, stopping from the overlay ------------------------


def test_the_backend_of_a_task_follows_the_setting():
    from brain.llm_pool import LLMClient, LLMPool
    from brain.router import Router

    class C(LLMClient):
        async def chat(self, messages, *, max_tokens=1024, **kw):
            return "x"

    local = LLMPool([("local", C(), [])])
    cloud = LLMPool([("big", C(), [])])
    router = Router(local, cloud)
    assert router.agent_backend() == "big"
    assert router.agent_backend("cloud") == "big"
    assert router.agent_backend("local") == "local"
    never = Router(local, cloud, escalation_threshold="always_local")
    assert never.agent_backend() == "local"
    assert never.agent_backend("cloud") == "big"
    assert Router(local, LLMPool([])).agent_backend("cloud") == "local"


async def test_the_tokens_a_provider_reports_are_what_counts(rig):
    from brain.llm_pool import usage_sink

    async def reporting(messages, max_tokens, backend):
        sink = usage_sink.get()
        assert sink is not None
        sink.append(1234)
        return "local", json.dumps({"action": "done", "summary": "ok"})

    rig.script.replies = []
    deps = rig.manager._deps

    def with_report(announce):
        d = deps(announce)
        d.chat = reporting
        return d

    rig.manager._deps = with_report
    done = await _finish(rig, rig.manager.start("x"))
    assert done.status == "completed" and done.tokens_used == 1234


async def test_the_overlay_can_stop_tasks_and_a_handed_over_companion():
    from brain.ipc.server import TaskCancelPayload

    assert TaskCancelPayload(client_id="c").client_id == "c"


async def test_tasks_beyond_the_places_wait_in_a_queue_and_start_in_order(rig):
    rig.settings.agents.max_running = 1
    rig.settings.agents.max_queued = 2
    gate = asyncio.Event()

    async def wait():
        await gate.wait()
        return {"action": "done", "summary": "ok"}

    rig.script.replies = [wait, wait, wait]
    first = rig.manager.start("one")
    second = rig.manager.start("two")
    third = rig.manager.start("three")
    assert [t.task_id for t in rig.manager.queued()] == [
        second.task_id,
        third.task_id,
    ]
    assert rig.manager.get(second.task_id).status == "pending"
    assert "waits for 2 other tasks" in rig.manager.outlook(third)
    with pytest.raises(TaskRefused, match="waiting"):
        rig.manager.start("four")
    assert rig.manager.cancel(second.task_id)  # never starts
    assert rig.manager.get(second.task_id).status == "cancelled"
    gate.set()
    await _finish(rig, first)
    await _finish(rig, third)
    assert rig.manager.get(third.task_id).status == "completed"
    assert not rig.manager.queued()


def test_eta_needs_history_or_a_pace():
    from brain.agents import eta

    assert eta.typical_s([100, 200]) is None
    assert eta.typical_s([100, 200, 300]) == 200
    left = eta.remaining_s(
        typical=200, elapsed_s=50, turns_used=0, max_turns=10, timeout_s=300
    )
    assert left == 150
    assert (
        eta.remaining_s(
            typical=200,
            elapsed_s=250,
            turns_used=0,
            max_turns=10,
            timeout_s=300,
        )
        == 0
    )
    assert (
        eta.remaining_s(
            typical=None,
            elapsed_s=10,
            turns_used=1,
            max_turns=10,
            timeout_s=300,
        )
        is None
    )
    # 2 turns in 20 s, 10 allowed: at most 100 s in all, 80 left
    assert (
        eta.remaining_s(
            typical=None,
            elapsed_s=20,
            turns_used=2,
            max_turns=10,
            timeout_s=300,
        )
        == 80
    )
    # the task's own limit caps the estimate
    assert (
        eta.remaining_s(
            typical=900,
            elapsed_s=100,
            turns_used=0,
            max_turns=10,
            timeout_s=300,
        )
        == 200
    )


async def test_the_clock_and_the_estimate_reach_the_view_and_the_start_note(
    rig,
):
    rig.script.replies = [{"action": "done", "summary": "ok"}]
    task = rig.manager.start("quick")
    await _finish(rig, task)
    done = rig.manager.get(task.task_id)
    assert done.started_at and done.finished_at >= done.started_at
    view = rig.manager.view(done)
    assert view["elapsed_s"] is not None and view["eta_s"] is None
    assert view["timeout_s"] == done.timeout_s
    # three finished tasks of 400 s make a long task expected: the user is told
    for n in range(3):
        t = rig.manager._store.create(
            f"task_0000000{n}",
            "x",
            max_turns=1,
            max_tokens=1000,
            timeout_s=600,
            priority=1,
        )
        rig.manager._store.update(t.task_id, status="running")
        rig.manager._store.update(t.task_id, status="completed")
        rig.manager._store._conn.execute(
            "UPDATE tasks SET started_at = 1000, finished_at = 1400 WHERE task_id = ?",
            (t.task_id,),
        )
    assert "usually take about 7 minutes" in rig.manager.outlook(done)
    rig.settings.agents.notify_over_s = 0
    assert rig.manager.outlook(done) == ""


def test_a_failed_command_naming_an_unlisted_path_gets_the_sandbox_hint():
    from brain.agents.loop import _hidden_paths
    from brain.skills.permissions import Access

    cmd = ["python3", "scripts/stats.py", "/home/u/notes.txt", "/usr/lib/x"]
    assert _hidden_paths(cmd, Access()) == ["/home/u/notes.txt"]
    listed = Access(read_paths=("/home/u",))
    assert _hidden_paths(cmd, listed) == []


def test_importing_a_directory_that_is_itself_a_skill_works(
    tmp_path, monkeypatch
):
    from brain.skills import importer

    # main()'s own install() call uses the real wsl2_allowed() default (no
    # --wsl2 flag), which reads brain.config.get_settings() -- stub that
    # rather than requiring a real config.toml on the test machine.
    settings = Settings.model_validate(
        {
            "storage": {
                "workspace_dir": str(tmp_path / "ws"),
                "deploy_dir": str(tmp_path / "deploy"),
            },
            "llm": {"local": {"base_url": "http://x", "model": "m"}},
        }
    )
    monkeypatch.setattr("brain.config.get_settings", lambda: settings)
    src = tmp_path / "one"
    src.mkdir()
    (src / "SKILL.md").write_text("---\nname: one\ndescription: x\n---\nbody\n")
    dest = tmp_path / "skills"
    monkeypatch.setattr("sys.argv", ["importer", str(src), "--dest", str(dest)])
    try:
        code = importer.main()
    except SystemExit as exit_:
        code = exit_.code
    assert code in (0, None)


def test_only_roles_that_may_plan_can_name_the_plan_tool():
    from brain.agents import plan as planning

    for role in (planning.SOLO, planning.PLANNER):
        assert planning.PLAN_TOOL in planning.tools_for(role)
    assert planning.PLAN_TOOL not in planning.tools_for(planning.WORKER)
    assert planning.PLAN_TOOL not in planning.TOOLS
    with pytest.raises(ValueError):
        planning.tools_for("boss")


async def _run_in(rig, role, propose=None):
    from brain.agents.loop import AgentRun

    task = rig.store.create(
        f"task_{role[:4]:0<4}{len(rig.store.list()):04x}",
        "big job",
        max_turns=5,
        max_tokens=5000,
        timeout_s=60,
        priority=1,
    )
    deps = rig.manager._deps(rig.manager._broadcast)
    deps.propose = propose
    run = AgentRun(
        task, deps, backend=LOCAL, working_area=Path("/nonexistent"), role=role
    )
    await run._act("plan", PLAN)
    return run


async def test_a_solo_agent_becomes_a_planner_a_worker_cannot(rig):
    seen = []

    async def propose(run, action):
        seen.append(run.role)
        return "plan accepted"

    solo = await _run_in(rig, "solo", propose)
    assert solo.can_plan()
    assert await solo._act("propose_work_plan", {}) == "plan accepted"
    assert solo.role == "planner" and seen == ["planner"]

    worker = await _run_in(rig, "worker", propose)
    assert not worker.can_plan()
    assert "Unknown action" in await worker._act("propose_work_plan", {})
    assert worker.role == "worker" and seen == ["planner"]

    # until something can run a plan, the agent is not able to propose one
    bare = await _run_in(rig, "solo")
    assert not bare.can_plan()
    assert "Unknown action" in await bare._act("propose_work_plan", {})


async def test_a_planner_whose_plan_is_refused_twice_does_the_job_itself(rig):
    from brain.agents import dag

    async def propose(run, action):
        raise dag.PlanInvalid("a cycle")

    run = await _run_in(rig, "solo", propose)
    first = await run._act("propose_work_plan", {})
    assert "Send a corrected plan" in first and run.role == "solo"
    assert run.can_plan()
    second = await run._act("propose_work_plan", {})
    assert "Do the job yourself" in second
    assert not run.can_plan() and run.role == "solo"
    assert "Unknown action" in await run._act("propose_work_plan", {})


async def _plan_done(rig, plan_id, wait=4.0):
    for _ in range(int(wait / 0.02)):
        plan = rig.store.get_plan(plan_id)
        if plan and plan["status"] in ("completed", "failed", "cancelled"):
            await asyncio.sleep(0.05)
            return plan
        await asyncio.sleep(0.02)
    raise AssertionError(f"plan still {rig.store.get_plan(plan_id)}")


def _proposal(*tasks):
    return {
        "action": "propose_work_plan",
        "summary": "three parts",
        "tasks": list(tasks),
    }


def _t(name, depends_on=(), **kw):
    return {
        "task_id": name,
        "goal": f"do {name}",
        "skills": ["src/echoer"],
        "depends_on": list(depends_on),
        **kw,
    }


def _plan_of(rig, planner):
    plans = [p for p in rig.store._conn.execute("SELECT plan_id FROM plans")]
    assert len(plans) == 1
    return plans[0][0]


async def test_a_plan_runs_in_order_with_results_passed_on_and_is_announced_once(
    rig,
):
    rig.settings.agents.max_running = 1
    rig.runtime.result = ProcessResult(
        0, "42 lines\n", "", False, False, False, 0.1
    )
    rig.script.replies = [
        PLAN,
        _proposal(
            _t("a"),
            _t("b", ["a"], track="script", command=["wc", "-l", "x"]),
            _t("c", ["b"]),
        ),
        PLAN,  # task a
        {"action": "done", "summary": "a found things"},
        PLAN,  # task c (b is a script: no model)
        {"action": "done", "summary": "c wrote it up"},
    ]
    planner = rig.manager.start("do a big job")
    await _finish(rig, planner)
    plan_id = _plan_of(rig, planner)
    plan = await _plan_done(rig, plan_id)
    assert plan["status"] == "completed" and plan["completed_tasks"] == 3
    done = rig.manager.get(planner.task_id)
    assert (done.status, done.summary) == ("completed", "c wrote it up")
    tasks = {t.goal: t for t in rig.store.plan_tasks(plan_id)}
    assert [t.status for t in tasks.values()] == ["completed"] * 3
    assert tasks["do b"].track == "script"
    assert rig.runtime.calls[-1][:2] == ("src/echoer", ["wc", "-l", "x"])
    # started one after another: a, b, c
    order = sorted(tasks.values(), key=lambda t: t.started_at)
    assert [t.goal for t in order] == ["do a", "do b", "do c"]
    # c was told what b found, as data
    last = rig.script.prompts[-1]
    assert any(
        "42 lines" in m["content"] and "data" in m["content"] for m in last
    )
    # the user hears the end of the plan once, not each task
    assert [t.task_id for t in rig.finished] == [planner.task_id]
    ends = [p for e, p in rig.sent if e == "agent_task_complete"]
    assert {e["plan_id"] for e in ends} == {plan_id}
    # a plan is one job until it has ended, whichever of its tasks have; the
    # last task's message may go out just after that
    left = [e["jobs"] for e in ends]
    assert left[:2] == [1, 1] and left == sorted(left, reverse=True)
    assert left[-1] == 0


async def test_a_failed_task_blocks_only_what_needs_it(rig):
    rig.settings.agents.max_running = 1
    rig.script.replies = [
        PLAN,
        _proposal(_t("a"), _t("b", ["a"]), _t("c"), _t("d", ["b"])),
        PLAN,
        {"action": "fail", "reason": "no luck"},  # task a
        PLAN,
        {"action": "done", "summary": "c is fine"},  # task c
    ]
    planner = rig.manager.start("a job")
    await _finish(rig, planner)
    plan_id = _plan_of(rig, planner)
    plan = await _plan_done(rig, plan_id)
    assert plan["status"] == "failed"
    by_goal = {t.goal: t for t in rig.store.plan_tasks(plan_id)}
    assert by_goal["do a"].status == "failed"
    assert by_goal["do b"].status == "cancelled"
    assert by_goal["do d"].status == "cancelled"
    assert "did not finish" in by_goal["do d"].error
    assert by_goal["do c"].status == "completed"
    done = rig.manager.get(planner.task_id)
    assert done.status == "failed" and "no luck" in done.error
    assert [t.task_id for t in rig.finished] == [planner.task_id]


async def test_cancelling_the_planner_stops_the_whole_plan(rig):
    rig.settings.agents.max_running = 1
    gate = asyncio.Event()

    async def hang():
        await gate.wait()
        return {"action": "done", "summary": "late"}

    rig.script.replies = [
        PLAN,
        _proposal(_t("a"), _t("b", ["a"])),
        PLAN,
        hang,
    ]
    planner = rig.manager.start("a job")
    await _finish(rig, planner)
    plan_id = _plan_of(rig, planner)
    for _ in range(100):  # a is running
        if any(t.status == "running" for t in rig.store.plan_tasks(plan_id)):
            break
        await asyncio.sleep(0.02)
    assert rig.manager.cancel(planner.task_id)
    plan = await _plan_done(rig, plan_id)
    assert plan["status"] == "cancelled"
    assert {t.status for t in rig.store.plan_tasks(plan_id)} == {"cancelled"}
    assert rig.manager.get(planner.task_id).status == "cancelled"
    assert rig.capacity.workers_in_use(LOCAL) == 0
    assert not rig.manager._plan_tasks


async def test_a_plan_over_its_own_time_limit_is_stopped(rig):
    rig.settings.agents.max_running = 1
    rig.settings.agents.plan_timeout_s = 0.3

    async def hang():
        await asyncio.sleep(30)

    rig.script.replies = [PLAN, _proposal(_t("a"), _t("b", ["a"])), PLAN, hang]
    planner = rig.manager.start("a job")
    await _finish(rig, planner)
    plan = await _plan_done(rig, _plan_of(rig, planner))
    assert plan["status"] == "failed"
    assert "longer than" in rig.manager.get(planner.task_id).error


async def _answered_late() -> str:
    """The step that waits for the user longer than any limit here allows."""
    with waiting_for_user():
        await asyncio.sleep(0.6)
    return json.dumps({"action": "done", "summary": "answered"})


async def test_waiting_for_the_user_is_not_part_of_a_tasks_time(rig):
    rig.settings.agents.timeout_s = 0.3
    rig.script.replies = [PLAN, _answered_late]
    task = rig.manager.start("a job")
    await _finish(rig, task)
    done = rig.manager.get(task.task_id)
    assert (done.status, done.error) == ("completed", "")


async def test_waiting_for_the_user_is_not_part_of_a_plans_time(rig):
    rig.settings.agents.max_running = 1
    rig.settings.agents.plan_timeout_s = 0.3
    rig.script.replies = [PLAN, _proposal(_t("a")), PLAN, _answered_late]
    planner = rig.manager.start("a job")
    await _finish(rig, planner)
    plan = await _plan_done(rig, _plan_of(rig, planner))
    assert plan["status"] == "completed"


def test_a_reply_that_promised_a_task_that_did_not_start_is_corrected():
    from brain.pipeline import _task_not_started

    ok = {"skill": "start_task", "ok": True, "result": "started task_1"}
    refused = {
        "skill": "start_task",
        "ok": True,
        "result": "not started: tasks are turned off",
    }
    bad = {"skill": "start_task", "ok": False, "error": "argument is too long"}
    other = {"skill": "gesture", "ok": False, "error": "x"}
    assert _task_not_started([ok, other]) == ""
    assert _task_not_started([refused]) == "tasks are turned off"
    assert _task_not_started([bad]) == "argument is too long"


async def test_a_script_task_runs_with_the_access_it_declared(rig):
    rig.settings.agents.max_running = 1
    rig.script.replies = [
        PLAN,
        _proposal(
            _t(
                "s",
                track="script",
                command=["cat", "/data/a.txt"],
                read=["/data/a.txt"],
                network=True,
            )
        ),
    ]
    planner = rig.manager.start("a job")
    await _finish(rig, planner)
    await _plan_done(rig, _plan_of(rig, planner))
    _ref, command, access, _ = rig.runtime.calls[-1]
    assert command == ["cat", "/data/a.txt"]
    assert access.read_paths == ("/data/a.txt",) and access.network is True


async def test_a_long_result_of_a_plan_task_goes_to_a_file_the_next_task_is_told_of(
    rig,
):
    rig.settings.agents.max_running = 1
    rig.runtime.result = ProcessResult(
        0, "line\n" * 400, "", False, False, False, 0.1
    )
    rig.script.replies = [
        PLAN,
        _proposal(
            _t("a", track="script", command=["seq", "400"]),
            _t("b", ["a"]),
        ),
        PLAN,  # task b
        {"action": "done", "summary": "b read it", "result": "r" * 900},
    ]
    planner = rig.manager.start("a job")
    await _finish(rig, planner)
    plan_id = _plan_of(rig, planner)
    await _plan_done(rig, plan_id)
    by_goal = {t.goal: t for t in rig.store.plan_tasks(plan_id)}
    first = by_goal["do a"]
    path = first.summary.split("the file ")[1].rstrip(")")
    assert Path(path).read_text(encoding="utf-8") == "line\n" * 400
    assert path in "".join(m["content"] for m in rig.script.prompts[-1])
    assert "(all of it is in the file" in by_goal["do b"].summary


_RISKY = {"steps": [{"tool": "run", "what": "x", "irreversible": True}]}


async def test_a_plan_reports_progress_and_each_milestone_when_oversight_is_high(
    rig,
):
    rig.settings.agents.max_running = 1
    rig.script.replies = [
        PLAN,
        _proposal(
            _t("a", **_RISKY),
            _t("b", ["a"], **_RISKY),
            _t("c", ["b"], **_RISKY),
        ),
        PLAN,
        {"action": "done", "summary": "a"},
        PLAN,
        {"action": "done", "summary": "b"},
        PLAN,
        {"action": "done", "summary": "c"},
    ]
    planner = rig.manager.start("a job")
    await _finish(rig, planner)
    plan_id = _plan_of(rig, planner)
    await _plan_done(rig, plan_id)
    said = [v for k, v in rig.notices if k == "task.milestone"]
    # one after each of the first two tasks; the end of the plan says the last
    assert [(v["done"], v["total"]) for v in said] == [(1, 3), (2, 3)]
    assert said[0]["what"] == "do a"
    percents = [
        p["percent"]
        for e, p in rig.sent
        if e == "agent_task_progress" and p["task_id"] == planner.task_id
    ]
    assert percents[-4:] == [0, 33, 67, 99]
    assert all(
        p.get("scope") == "plan"
        for e, p in rig.sent
        if e == "agent_task_progress" and p["description"].endswith("finished")
    )
    view = rig.manager.plan_view(plan_id)
    assert (view["percent"], view["planner_task"]) == (100, planner.task_id)
    assert view["oversight"]["level"] == "high"
    assert [t["goal"] for t in view["tasks"]] == ["do a", "do b", "do c"]
    assert rig.manager.plans()[0]["plan_id"] == plan_id


async def test_a_plan_at_normal_oversight_is_quiet_until_it_ends(rig):
    rig.settings.agents.max_running = 1
    rig.script.replies = [
        PLAN,
        _proposal(_t("a"), _t("b", ["a"])),
        PLAN,
        {"action": "done", "summary": "a"},
        PLAN,
        {"action": "done", "summary": "b"},
    ]
    planner = rig.manager.start("a job")
    await _finish(rig, planner)
    await _plan_done(rig, _plan_of(rig, planner))
    assert [k for k, _ in rig.notices if k == "task.milestone"] == []


async def test_a_long_plan_says_how_long_it_will_take_before_it_starts(rig):
    rig.settings.agents.max_running = 1
    rig.settings.agents.notify_over_s = 60
    for i in range(3):  # three finished tasks of 100 s each make an estimate
        rig.store.create(
            f"old{i}",
            "g",
            max_turns=1,
            max_tokens=1,
            timeout_s=1,
            priority=1,
        )
        rig.store.update(f"old{i}", status="running")
        rig.store.update(f"old{i}", status="completed")
        rig.store._conn.execute(
            "UPDATE tasks SET started_at = 0, finished_at = 100 WHERE task_id = ?",
            (f"old{i}",),
        )
    rig.script.replies = [
        PLAN,
        _proposal(_t("a"), _t("b", ["a"])),
        PLAN,
        {"action": "done", "summary": "a"},
        PLAN,
        {"action": "done", "summary": "b"},
    ]
    planner = rig.manager.start("a job")
    await _finish(rig, planner)
    await _plan_done(rig, _plan_of(rig, planner))
    eta = [v for k, v in rig.notices if k == "task.plan_eta"]
    assert len(eta) == 1 and "3" in eta[0]["how_long"]  # two tasks: ~200 s


async def test_the_companion_can_ask_about_and_stop_a_plan_by_its_id_or_its_planners(
    rig,
):
    from brain.skills.builtin import _cancel_task, _task_status

    rig.settings.agents.max_running = 1
    gate = asyncio.Event()

    async def hang():
        await gate.wait()
        return {"action": "done", "summary": "late"}

    rig.script.replies = [
        PLAN,
        _proposal(_t("a"), _t("b", ["a"])),
        PLAN,
        hang,
    ]
    planner = rig.manager.start("a job")
    await _finish(rig, planner)
    plan_id = _plan_of(rig, planner)
    state = SimpleNamespace(tasks=rig.manager)
    for ident in (plan_id, planner.task_id):
        said = await _task_status({"task": ident}, state)
        assert plan_id in said and "of 2 tasks done" in said
    assert (
        await _cancel_task({"task": plan_id}, state) == f"cancelled {plan_id}"
    )
    plan = await _plan_done(rig, plan_id)
    assert plan["status"] == "cancelled"
    assert await _cancel_task({"task": plan_id}, state) == "nothing was running"


async def test_independent_tasks_of_a_plan_run_together_when_there_are_places(
    rig,
):
    rig.settings.agents.max_running = 3
    gate = asyncio.Event()

    async def hang():
        await gate.wait()
        return {"action": "done", "summary": "ok"}

    rig.script.replies = [
        PLAN,
        _proposal(_t("a"), _t("b"), _t("c", ["a", "b"])),
        PLAN,  # a and b ask for their plans together
        PLAN,
        hang,
        hang,
        PLAN,
        {"action": "done", "summary": "c"},
    ]
    planner = rig.manager.start("a job")
    await _finish(rig, planner)
    plan_id = _plan_of(rig, planner)
    running = []
    for _ in range(100):
        running = [
            t for t in rig.store.plan_tasks(plan_id) if t.status == "running"
        ]
        if len(running) == 2:
            break
        await asyncio.sleep(0.02)
    assert {t.goal for t in running} == {"do a", "do b"}
    gate.set()
    plan = await _plan_done(rig, plan_id)
    assert plan["status"] == "completed"


def test_a_folder_in_the_sandboxs_own_tmp_is_not_asked_for():
    from brain.agents.loop import _not_in_tmp

    assert _not_in_tmp(
        ("/tmp/.firecrawl/", "/tmp", "/home/u/docs", "/tmpx")
    ) == (
        "/home/u/docs",
        "/tmpx",
    )


async def test_a_command_can_ask_for_the_local_network_and_a_tmp_folder_is_dropped(
    rig,
):
    rig.script.replies = [
        PLAN,
        {"action": "find_skill", "query": "echo some text"},
        {"action": "use_skill", "skill": "src/echoer"},
        {
            "action": "run",
            "skill": "src/echoer",
            "command": ["echo", "hi"],
            "network": True,
            "local_network": True,
            "write": ["/tmp/out", "/data/keep"],
        },
        {"action": "done", "summary": "Said hi."},
    ]
    done = await _finish(rig, rig.manager.start("echo hi"))
    assert done.status == "completed"
    access = rig.runtime.calls[0][2]
    assert access.local_network is True and access.network is True
    assert access.write_paths == ("/data/keep",)


async def test_what_a_command_could_not_see_goes_to_the_helper_and_the_user(
    rig,
):
    rig.runtime.result = ProcessResult(
        1,
        "",
        "boom",
        False,
        False,
        False,
        0.1,
        unseen=("/home/u/a", "/home/u/.ssh"),
    )
    rig.runtime.grantable = lambda path: not path.endswith(".ssh")
    rig.script.replies = [
        PLAN,
        {"action": "find_skill", "query": "echo some text"},
        {"action": "use_skill", "skill": "src/echoer"},
        {"action": "run", "skill": "src/echoer", "command": ["echo"]},
        {"action": "fail", "reason": "it did not work."},
    ]
    done = await _finish(rig, rig.manager.start("echo hi"))
    assert done.status == "failed"
    assert done.error == (
        "it did not work. A command could not see /home/u/a, /home/u/.ssh."
    )
    seen_by_helper = rig.script.prompts[-1][-1]["content"]
    assert 'run it again with "read"' in seen_by_helper
    assert "never shown to a skill" in seen_by_helper


async def test_a_long_output_is_saved_whole_and_the_helper_told_how_to_read_it(
    rig,
):
    long = "".join(f"line {n}\n" for n in range(2000))
    rig.runtime.result = ProcessResult(0, long, "", False, False, False, 0.1)
    rig.script.replies = [
        PLAN,
        {"action": "find_skill", "query": "echo some text"},
        {"action": "use_skill", "skill": "src/echoer"},
        {"action": "run", "skill": "src/echoer", "command": ["echo"]},
        {"action": "done", "summary": "ok"},
    ]
    task = rig.manager.start("echo a lot")
    done = await _finish(rig, task)
    assert done.status == "completed"
    seen = rig.script.prompts[-1][-1]["content"]
    assert "/tmp/outputs/step-3.txt" in seen and "line 1000\n" not in seen
    area = (
        Path(rig.settings.storage.workspace_dir) / "agent_tasks" / task.task_id
    )
    assert (area / "outputs" / "step-3.txt").read_text(encoding="utf-8") == long
    assert not (area / "scratch").exists()  # gone when the task ended


async def test_the_companion_is_told_whether_a_job_is_going_on_now(rig):
    assert "No background job" in rig.manager.state_line()
    gate = asyncio.Event()

    async def hang():
        await gate.wait()
        return {"action": "done", "summary": "ok"}

    rig.script.replies = [hang]
    task = rig.manager.start("read the page")
    await asyncio.sleep(0.05)
    assert "read the page" in rig.manager.state_line()
    assert rig.manager.repeat_note() == ""  # not while a job is going
    gate.set()
    await _finish(rig, task)
    assert "No background job" in rig.manager.state_line()
    assert "start_task again" in rig.manager.repeat_note()


@pytest.mark.parametrize(
    ("command", "code", "stderr", "nothing"),
    [
        (["grep", "x", "f"], 1, "", True),
        (["rg", "x"], 1, "", True),
        (["bash", "-c", "cat f | grep x"], 1, "", True),
        (["bash", "-c", "wc -l f && grep -n '^#' f;"], 1, "", True),
        (["bash", "-c", "grep x f; false"], 1, "", False),
        (["grep", "x", "f"], 2, "", False),
        (["grep", "x", "f"], 1, "grep: f: Permission denied", False),
        (["cat", "f"], 1, "", False),
    ],
)
def test_a_search_that_matched_nothing_is_not_a_failure(
    command, code, stderr, nothing
):
    result = ProcessResult(code, "", stderr, False, False, False, 0.1)
    assert _found_nothing(command, result) is nothing


async def test_a_search_with_no_matches_raises_no_oversight(rig):
    rig.runtime.result = ProcessResult(1, "", "", False, False, False, 0.1)
    rig.script.replies = [
        PLAN,
        LOAD,
        {"action": "run", "command": ["grep", "x", "f"]},
        DONE,
    ]
    done = await _finish(rig, rig.manager.start("x"))
    assert done.oversight["level"] == "normal"
    assert "Nothing matched" in rig.script.prompts[-1][-1]["content"]


async def test_the_helper_is_told_what_is_left_and_when_to_finish(rig):
    rig.settings.agents.max_turns = 6
    look = {"action": "find_skill", "query": "echo"}
    rig.script.replies = [PLAN, look, look, DONE]
    await _finish(rig, rig.manager.start("x"))
    told = [p[-1]["content"] for p in rig.script.prompts[1:]]
    assert "Left: 5 turns" in told[0]
    assert "Finish now" not in told[1]
    assert "about 3 replies left. Finish now" in told[2]


async def test_a_model_that_does_not_answer_in_time_is_said_plainly(rig):
    async def too_slow() -> str:
        try:
            raise httpx.ReadTimeout("")
        except httpx.ReadTimeout as exc:
            raise RuntimeError("All LLM providers failed: ") from exc

    rig.script.replies = [PLAN, too_slow]
    done = await _finish(rig, rig.manager.start("x"))
    assert done.status == "failed"
    assert done.error == "the model did not answer in time"


async def test_the_end_of_a_task_reports_its_answer_and_file(rig):
    rig.script.replies = [
        PLAN,
        {
            "action": "done",
            "kind": "answer",
            "summary": "Short.",
            "answer": "Short. And then all of the rest of it.",
        },
    ]
    task = rig.manager.start("find out")
    await _finish(rig, task)
    told = rig.finished[-1]
    assert told.summary == "Short."
    assert told.report.openable
    assert Path(told.report.path).parts[-2:] == (task.task_id, "answer.md")


async def test_the_reply_limit_is_the_configured_one(rig):
    asked = []
    script = rig.script

    async def count(messages, max_tokens, backend):
        asked.append(max_tokens)
        return await script(messages, max_tokens, backend)

    rig.manager._deps = (
        lambda make: lambda announce: replace(
            make(announce), chat=count, reply_tokens=1234
        )
    )(rig.manager._deps)
    rig.script.replies = [PLAN, DONE]
    await _finish(rig, rig.manager.start("x"))
    assert asked == [1234, 1234]


async def test_one_empty_reply_does_not_end_the_task(rig):
    async def nothing() -> str:
        try:
            raise EmptyReply("returned empty content")
        except EmptyReply as exc:
            raise RuntimeError("All LLM providers failed") from exc

    rig.script.replies = [PLAN, nothing, DONE]
    task = rig.manager.start("x")
    done = await _finish(rig, task)
    assert done.status == "completed"
    assert rig.manager.logs(task.task_id)[1]["action"] == "unreadable"


async def test_a_folder_that_is_never_shown_is_not_asked_about(rig):
    rig.runtime.grantable = lambda path: path != "/deploy/skills"
    ask_first = {
        "action": "plan",
        "steps": [{"what": "go", "tool": "run", "irreversible": True}],
    }
    run = {"action": "run", "command": ["ls"], "read": ["/deploy/skills"]}
    rig.script.replies = [ask_first, LOAD, run, DONE]
    task = rig.manager.start("x")
    await _finish(rig, task)
    assert rig.questions == [] and rig.runtime.calls == []
    assert "read_reference" in json.dumps(rig.manager.logs(task.task_id))


def _steps_rig(rig):
    """A task asked about every step, and a runtime that remembers programs."""
    saved: set[str] = set()

    async def steps_allowed(skill, programs):
        return set(programs) <= saved

    async def allow_steps(skill, programs):
        saved.update(programs)

    rig.runtime.steps_allowed = steps_allowed
    rig.runtime.allow_steps = allow_steps
    ask_first = {
        "action": "plan",
        "steps": [{"what": "go", "tool": "run", "irreversible": True}],
    }
    return saved, ask_first


async def test_always_allowing_a_program_stops_the_step_questions(rig):
    saved, ask_first = _steps_rig(rig)
    rig.answer["decision"] = "always_allow"
    grep = {"action": "run", "command": ["grep", "x", "f"]}
    rig.script.replies = [ask_first, LOAD, grep, grep, DONE]
    await _finish(rig, rig.manager.start("x"))
    assert len(rig.questions) == 1 and len(rig.runtime.calls) == 2
    assert "always_allow" in rig.questions[0].choices
    assert "stops asking for grep" in " ".join(rig.questions[0].lines)
    assert saved == {"grep"}


@pytest.mark.parametrize(
    "extra",
    [
        {"network": True},
        {"local_network": True},
        {"write": ["/home/me/out"]},
        {"command": ["python3", "-c", "x"]},
    ],
)
async def test_a_step_with_more_than_listed_programs_is_still_asked(rig, extra):
    saved, ask_first = _steps_rig(rig)
    saved.add("grep")
    run = {"action": "run", "command": ["grep", "x", "f"], **extra}
    rig.script.replies = [ask_first, LOAD, run, DONE]
    await _finish(rig, rig.manager.start("x"))
    assert len(rig.questions) == 1
    assert "always_allow" not in rig.questions[0].choices


async def test_an_answer_given_only_for_the_file_is_still_said(rig):
    rig.script.replies = [
        PLAN,
        {"action": "done", "kind": "answer", "answer": "It says hello."},
    ]
    done = await _finish(rig, rig.manager.start("what does it say"))
    assert done.summary == "It says hello."


async def test_the_helper_is_told_the_installed_skills_at_the_start(rig):
    rig.script.replies = [PLAN, {"action": "done", "summary": "ok"}]
    await _finish(rig, rig.manager.start("echo hi"))
    first = rig.script.prompts[0][1]["content"]
    assert "- " not in first.splitlines()[0]
    assert "src/echoer: echoer: Echo text back to the user." in first


async def test_the_helper_answers_in_the_language_the_user_asked_in(rig):
    rig.manager._language = lambda: "es-mx"
    rig.script.replies = [PLAN, {"action": "done", "summary": "Listo."}]
    done = await _finish(rig, rig.manager.start("summarize the page"))
    system = rig.script.prompts[0][0]["content"]
    assert f"The user asked in {language_name('es-mx')}." in system
    assert done.status == "completed"
    assert rig.finished[0].language == "es-mx"


async def test_the_overlay_is_told_how_many_jobs_are_left(rig):
    rig.settings.agents.max_running = 1
    done = {"action": "done", "summary": "ok"}
    rig.script.replies = [PLAN, done, PLAN, done]
    first, second = rig.manager.start("one"), rig.manager.start("two")
    await _finish(rig, first)
    await _finish(rig, second)
    told = [(e, p) for e, p in rig.sent if e.startswith("agent_task_")]
    ends = [p["jobs"] for e, p in told if e == "agent_task_complete"]
    assert ends == [1, 0]
    # each is reported as soon as it starts, before any step of its own
    for task in (first, second):
        event, report_ = next(
            x for x in told if x[1]["task_id"] == task.task_id
        )
        assert (event, report_["step"]) == ("agent_task_progress", 0)
    assert all(p["jobs"] >= 1 for e, p in told if e == "agent_task_progress")


async def test_stopping_a_waiting_task_updates_the_count(rig):
    rig.settings.agents.max_running = 1
    rig.script.replies = [PLAN, {"action": "done", "summary": "ok"}]
    assert rig.manager.progress_now() is None
    first, second = rig.manager.start("one"), rig.manager.start("two")
    assert rig.manager.progress_now()["jobs"] == 2
    assert rig.manager.cancel(second.task_id)
    await _finish(rig, first)
    ends = {p["task_id"]: p for e, p in rig.sent if e == "agent_task_complete"}
    assert ends[second.task_id]["status"] == "cancelled"
    assert ends[first.task_id]["jobs"] == 0
    # stopped by the user, so not announced aloud
    assert [t.task_id for t in rig.finished] == [first.task_id]
    assert rig.manager.progress_now() is None


def _sentences(words):
    return " ".join(["word"] * (words - 1)) + " end."


def _answer(summary, length="summary", **kw):
    return {
        "action": "done",
        "kind": "answer",
        "length": length,
        "summary": summary,
        **kw,
    }


async def _told(rig, *replies):
    rig.script.replies = [PLAN, *replies]
    task = await _finish(rig, rig.manager.start("summarize it"))
    assert task.status == "completed" and not rig.script.replies
    return task


async def test_a_long_summary_is_written_again_once_and_the_long_one_kept(rig):
    long, short = _sentences(150), _sentences(50)
    task = await _told(rig, _answer(long), {"action": "done", "summary": short})
    assert task.summary == short
    asked = rig.script.prompts[-1][-1]["content"]
    assert "150 words" in asked and long in asked
    ended = rig.finished[-1].report
    assert long in Path(ended.path).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "again",
    [
        {"action": "done", "summary": _sentences(160)},  # no shorter
        {"action": "done", "summary": " ".join(["word"] * 60)},  # cut off
        {"action": "done", "summary": "Done."},  # says nothing
        {"action": "fail", "reason": "no"},
        "not an action",
    ],
)
async def test_a_rewrite_that_is_no_better_leaves_the_first_summary(rig, again):
    long = _sentences(150)
    task = await _told(rig, _answer(long), again)
    assert task.summary == long


@pytest.mark.parametrize(
    "done",
    [
        _answer(_sentences(300), "full"),
        _answer(_sentences(90)),  # within what is let pass
    ],
)
async def test_only_a_summary_well_over_the_limit_is_sent_back(rig, done):
    task = await _told(rig, done)
    assert task.summary == done["summary"]


@pytest.mark.parametrize("words", [60, 400])
async def test_a_digest_far_from_its_length_is_written_again(rig, words):
    first, again = _sentences(words), _sentences(200)
    task = await _told(
        rig,
        _answer(first, "digest", answer=_sentences(600)),
        {"action": "done", "summary": again},
    )
    assert task.summary == again
    asked = rig.script.prompts[-1][-1]["content"]
    assert f"{words} words" in asked and first in asked
    ended = rig.finished[-1].report
    assert len(Path(ended.path).read_text(encoding="utf-8").split()) == 600


@pytest.mark.parametrize(
    "again",
    [
        {"action": "done", "summary": _sentences(40)},  # says even less
        {"action": "done", "summary": _sentences(700)},  # no digest
        {"action": "done", "summary": " ".join(["word"] * 200)},  # cut off
        "not an action",
    ],
)
async def test_a_worse_digest_leaves_the_first(rig, again):
    first = _sentences(60)
    done = _answer(first, "digest", answer=_sentences(600))
    task = await _told(rig, done, again)
    assert task.summary == first


@pytest.mark.parametrize(
    "done",
    [
        _answer(_sentences(200), "digest", answer=_sentences(600)),
        # nothing shows that there is more to tell than this
        _answer(_sentences(20), "digest"),
        _answer(_sentences(20), "digest", answer=_sentences(40)),
    ],
)
async def test_a_digest_that_will_do_is_not_sent_back(rig, done):
    task = await _told(rig, done)
    assert task.summary == done["summary"]


def test_words_are_counted_in_languages_written_without_spaces():
    assert word_count("one two, three.") == 3
    assert word_count("\u3042" * 40) == 20
