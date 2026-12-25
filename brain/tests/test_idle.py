"""The companion on its own while nobody is using it (brain/idle/)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from brain.agents.manager import IdleJob
from brain.agents.store import COMPLETED
from brain.idle import gate as idle_gate
from brain.idle.runner import IdleCompanion, Signals
from brain.idle.store import APPROVED, DISMISSED, PENDING, IdleStore
from brain.skills.approval import (
    ALLOW_ONCE,
    ALWAYS_ALLOW,
    DENY,
    Answer,
    ApprovalDesk,
    Question,
)
from brain.skills.permissions import (
    NETWORK,
    READ,
    Access,
    PermissionBroker,
    PermissionDenied,
    PermissionStore,
    Subject,
    fingerprint,
)
from brain.tests.test_agents import PLAN, _finish
from brain.tests.test_agents import (
    rig as agents_rig,  # noqa: F401  (a fixture, used by name)
)

INTERNET = (NETWORK, "internet")


@pytest.fixture
def rig(request):
    return request.getfixturevalue("agents_rig")


@pytest.fixture
def store(tmp_path):
    s = IdleStore(tmp_path / "state.db", limit=5)
    yield s
    s.close()


# --- the wish list ---------------------------------------------------------------------


def test_a_refused_need_is_listed_once_and_counted(store):
    store.wish("src/a", [INTERNET], "v1", "read the news")
    store.wish("src/a", [INTERNET], "v1", "read the news again")
    [w] = store.wishes()
    assert (w.skill_id, w.status, w.count) == ("src/a", PENDING, 2)
    assert "internet" in w.view()["description"].lower()


def test_approval_covers_the_same_files_only_and_lapses_with_them(store):
    store.wish("src/a", [INTERNET], "v1", "x")
    assert not store.approved("src/a", [INTERNET], "v1")  # not yet
    store.decide(store.wishes()[0].id, APPROVED)
    assert store.approved("src/a", [INTERNET], "v1")
    assert not store.approved("src/b", [INTERNET], "v1")  # another skill
    assert not store.approved("src/a", [INTERNET], "v2")  # the skill changed
    assert not store.approved("src/a", [], "v1")  # nothing asked is not covered
    # asked about the changed skill again: back to waiting
    store.wish("src/a", [INTERNET], "v2", "x")
    assert store.wishes()[0].status == PENDING


def test_an_approved_folder_covers_what_is_inside_it(store):
    store.wish("src/a", [(READ, "/home/u/docs")], "v1", "x")
    store.decide(store.wishes()[0].id, APPROVED)
    assert store.approved("src/a", [(READ, "/home/u/docs/sub/f.txt")], "v1")
    assert not store.approved("src/a", [(READ, "/home/u/other")], "v1")


def test_a_dismissed_wish_stays_dismissed_and_the_list_is_bounded(store):
    store.wish("src/a", [INTERNET], "v1", "x")
    wish = store.wishes()[0]
    store.decide(wish.id, DISMISSED)
    store.wish("src/a", [INTERNET], "v1", "x")
    assert store.wishes()[0].status == DISMISSED
    for i in range(12):
        store.wish("src/b", [(READ, f"/f{i}")], "v1", "x")
    assert len(store.wishes()) <= 5


def test_budgets_are_counted_per_backend_over_a_day(store):
    run = store.start_run("cloud", "g", planner_tokens=100)
    store.start_run("local", "g", planner_tokens=7)
    assert store.tokens_used("cloud") == 100 and store.tokens_used("local") == 7
    assert store.tokens_used("cloud", since=run + 10**10) == 0
    assert store.runs_since(0) == 2


# --- the gate, through the real permission broker --------------------------------------------


class Here:
    """Everything a runner needs, with nobody at the overlay."""

    def __init__(self, tmp_path):
        self.sent: list = []
        self.records: list = []
        state_db = tmp_path / "state.db"
        self.idle = IdleStore(state_db)
        self.desk = ApprovalDesk(self.send, self.record)
        self.permissions = PermissionStore(state_db)
        self.broker = PermissionBroker(
            self.permissions, self.desk, self.record, protected=()
        )
        self.skill = tmp_path / "skill"
        self.skill.mkdir()
        (self.skill / "SKILL.md").write_text("one")
        self.subject = Subject("src/a", "imported", self.skill)
        self.runner = IdleCompanion(
            self.idle,
            lambda: SimpleNamespace(idle=None),
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            self.record,
        )

    async def send(self, event, payload):
        self.sent.append(event)

    def record(self, event, **fields):
        self.records.append(event)


@pytest.fixture
def here(tmp_path):
    return Here(tmp_path)


async def test_an_idle_run_that_needs_access_is_refused_and_listed(here):
    async def alone():
        idle_gate.install(here.runner.gate("look around"))
        return await here.broker.authorize(
            here.subject, Access(network=True, read_paths=())
        )

    with pytest.raises(PermissionDenied):
        await asyncio.create_task(alone())
    assert here.sent == []  # nothing was shown to anyone
    [w] = here.idle.wishes()
    assert (w.skill_id, w.status, w.reason) == ("src/a", PENDING, "look around")
    assert idle_gate.current() is None  # nothing leaked into this context


async def test_an_approved_wish_lets_the_next_idle_run_through(here):
    async def alone():
        idle_gate.install(here.runner.gate("again"))
        return await here.broker.authorize(here.subject, Access(network=True))

    with pytest.raises(PermissionDenied):
        await asyncio.create_task(alone())
    here.idle.decide(here.idle.wishes()[0].id, APPROVED)
    policy = await asyncio.create_task(alone())
    assert policy.allow_network
    assert here.sent == []
    # ...and it is not an "always allow" for the user's own requests
    assert here.permissions.list("src/a") == []


async def test_an_always_allow_the_user_gave_works_while_idle(here):
    here.permissions.add("src/a", [INTERNET], fingerprint(here.skill))

    async def alone():
        idle_gate.install(here.runner.gate("x"))
        return await here.broker.authorize(here.subject, Access(network=True))

    assert (await asyncio.create_task(alone())).allow_network
    assert here.idle.wishes() == []


async def test_a_question_that_is_not_about_access_is_refused_unlisted(here):
    gate = here.runner.gate("x")
    for kind in ("task", "memory", "test"):
        assert gate(Question(kind, "s", "t", ("l",))) == Answer(DENY, "idle")
    assert here.idle.wishes() == []


async def test_a_skill_flagged_and_unreviewed_gets_no_wish(here):
    q = Question(
        "access", "src/a", "t", ("l",), (ALLOW_ONCE, DENY), (INTERNET,), "v"
    )
    assert here.runner.gate("x")(q).decision == DENY
    assert here.idle.wishes() == []
    q = Question(
        "access",
        "src/a",
        "t",
        ("l",),
        (ALLOW_ONCE, ALWAYS_ALLOW, DENY),
        (INTERNET,),
        "v",
    )
    assert here.runner.gate("x")(q).decision == DENY
    assert len(here.idle.wishes()) == 1


async def test_the_desk_shows_the_user_nothing_for_an_idle_run(here):
    async def alone():
        idle_gate.install(lambda q: Answer(DENY, "idle"))
        return await here.desk.ask(Question("access", "s", "t", ("l",)))

    assert (await asyncio.create_task(alone())).decision == DENY
    assert here.sent == []


# --- deciding whether to start ----------------------------------------------------------------


class FakeTasks:
    def __init__(self):
        self.started: list = []
        self.idle_running: list[str] = []
        self.user_idle = True
        self.cancelled = 0

    def idle_tasks(self):
        return self.idle_running

    def idle(self):
        return self.user_idle

    def start(self, goal, **kw):
        self.started.append((goal, kw))
        return SimpleNamespace(task_id=f"task_{len(self.started)}")

    def cancel_idle(self):
        self.cancelled += 1
        return 1


class World:
    def __init__(self, tmp_path, **idle):
        cfg = {"enabled": True, "min_idle_s": 100, "cooldown_s": 1000, **idle}
        self.cfg = SimpleNamespace(
            idle=SimpleNamespace(
                **{
                    "require_user_away": True,
                    "max_runs_per_day": 0,
                    "backend": "local",
                    "local_token_budget_per_day": None,
                    "cloud_token_budget_per_day": 20_000,
                    "max_turns": 15,
                    "max_tokens": 60_000,
                    "timeout_s": 600.0,
                    "monologue": True,
                    **cfg,
                }
            ),
            agents=SimpleNamespace(enabled=True, backend="auto"),
        )
        self.now = 10_000.0
        self.quiet = 500.0
        self.away = True
        self.here = False
        self.store = IdleStore(tmp_path / "state.db", clock=lambda: self.now)
        self.tasks = FakeTasks()
        self.cloud = False
        self.runner = IdleCompanion(
            self.store,
            lambda: self.cfg,
            self.tasks,  # type: ignore[arg-type]
            Signals(
                quiet_s=lambda: self.quiet,
                away=lambda: self.away,
                interacting=lambda: self.here,
                persona=lambda: "You are feeling curious.",
                backend_for=lambda choice: (
                    "claude"
                    if choice == "cloud" or (choice == "auto" and self.cloud)
                    else "local"
                ),
            ),
            clock=lambda: self.now,
        )


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


async def test_it_starts_something_when_nobody_is_around(world):
    assert await world.runner.tick() == "started"
    goal, kw = world.tasks.started[0]
    assert "whatever you would like" in goal and "feeling curious" in goal
    assert len(goal) <= 1000
    assert kw["priority"] == 2 and kw["max_tokens"] == 60_000
    assert isinstance(kw["idle"], IdleJob) and kw["idle"].backend == "local"


async def test_it_does_nothing_unless_enabled(world):
    world.cfg.idle.enabled = False
    assert await world.runner.tick() == "off"
    assert world.tasks.started == []


async def test_it_waits_for_quiet_and_for_the_user_to_be_away(world):
    world.quiet = 5.0
    assert await world.runner.tick() == "user"
    world.quiet, world.away = 500.0, False
    assert await world.runner.tick() == "user"
    world.away, world.cfg.idle.require_user_away = False, False
    assert await world.runner.tick() == "started"
    assert world.tasks.started


async def test_the_user_coming_back_stops_what_it_is_doing(world):
    world.here = True
    assert await world.runner.tick() == "user"
    assert world.tasks.cancelled == 1 and not world.tasks.started


async def test_it_does_not_start_beside_a_job_the_user_asked_for_or_itself(
    world,
):
    world.tasks.user_idle = False
    assert await world.runner.tick() == "busy"
    world.tasks.user_idle = True
    world.tasks.idle_running = ["task_x"]
    assert await world.runner.tick() == "busy"


async def test_a_cooldown_and_a_daily_limit_space_its_runs(world):
    assert await world.runner.tick() == "started"
    world.now += 10
    assert await world.runner.tick() == "cooldown"
    world.now += 2000
    world.cfg.idle.max_runs_per_day = 1
    assert await world.runner.tick() == "limit"


async def test_the_local_model_is_unlimited_by_default_and_can_have_a_budget(
    world,
):
    world.store.start_run("local", "g", planner_tokens=10**9)
    world.now += 5000
    assert await world.runner.tick() == "started"
    world.now += 5000
    world.cfg.idle.local_token_budget_per_day = (
        10**9 + 1000
    )  # 1000 left: too little
    assert await world.runner.tick() == "budget"


async def test_a_cloud_run_is_capped_to_what_is_left_of_its_budget(world):
    world.cfg.idle.backend = "cloud"
    world.store.start_run("cloud", "g", planner_tokens=12_000)
    world.now += 5000
    assert await world.runner.tick() == "started"
    assert world.tasks.started[0][1]["max_tokens"] == 8_000
    assert world.runner.budget_view()["cloud"]["left"] == 8_000
    world.now += 5000
    world.store.start_run("cloud", "g", planner_tokens=7_000)  # 1000 left
    world.now += 5000
    assert await world.runner.tick() == "budget"


async def test_auto_falls_back_to_the_local_model_when_the_cloud_budget_is_spent(
    world,
):
    world.cfg.idle.backend, world.cloud = "auto", True
    world.store.start_run("cloud", "g", planner_tokens=20_000)
    world.now += 5000
    assert await world.runner.tick() == "started"
    assert world.tasks.started[0][1]["idle"].backend == "local"


async def test_what_it_was_refused_and_did_lately_goes_into_its_goal(world):
    world.store.wish("src/a", [INTERNET], "v", "x")
    world.store.think("outcome", "tidied the notes")
    await world.runner.tick()
    goal = world.tasks.started[0][0]
    assert "src/a" in goal and "tidied the notes" in goal and len(goal) <= 1000


# --- a task of its own in the manager: silent, unspoken, stoppable -------------------------------


def _job(rig, outcomes):
    async def finished(task):
        outcomes.append(task)

    return IdleJob(lambda q: Answer(DENY, "idle"), "local", finished)


async def test_an_idle_task_runs_without_a_word_to_anyone(rig):
    rig.script.replies = [
        PLAN,
        {"action": "done", "summary": "Tidied up."},
    ]
    outcomes: list = []
    task = rig.manager.start(
        "whatever you like", priority=2, idle=_job(rig, outcomes)
    )
    assert rig.manager.state_line().startswith("No background job")
    done = await _finish(rig, task)
    assert done.status == COMPLETED
    await asyncio.sleep(0.05)
    assert [e for e, _ in rig.sent if e.startswith("agent_task")] == []
    assert rig.finished == []  # never spoken
    assert [o.summary for o in outcomes] == ["Tidied up."]
    assert rig.manager.idle() and rig.manager.jobs() == 0


async def test_an_idle_task_does_not_show_in_what_the_user_is_told(rig):
    gate = asyncio.Event()

    async def wait():
        await gate.wait()
        return "{}"

    rig.script.replies = [wait]
    task = rig.manager.start("whatever", priority=2, idle=_job(rig, []))
    await asyncio.sleep(0.05)
    assert rig.manager.idle_tasks() == [task.task_id]
    assert (
        rig.manager.idle() and "No background job" in rig.manager.state_line()
    )
    assert rig.manager.cancel_idle() == 1
    await _finish(rig, task)
    assert rig.manager.get(task.task_id).status == "cancelled"
    assert rig.manager.idle_tasks() == []
    gate.set()


async def test_an_idle_task_sees_its_own_gate_and_nothing_else_does(rig):
    seen = []

    async def look():
        seen.append(idle_gate.current())
        return {"action": "done", "summary": "ok"}

    rig.script.replies = [PLAN, look]
    task = rig.manager.start("g", priority=2, idle=_job(rig, []))
    await _finish(rig, task)
    assert seen and seen[0] is not None
    assert idle_gate.current() is None
