"""The companion on its own while nobody is using it (brain/idle/)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from brain.agents.manager import IdleJob
from brain.agents.store import COMPLETED
from brain.idle import gate as idle_gate
from brain.idle.address import find_name
from brain.idle.executes import files_run, runs_inline_code
from brain.idle.home import CompanionHome
from brain.idle.runner import IdleCompanion, Signals, Voice
from brain.idle.store import APPROVED, DISMISSED, PENDING, IdleStore
from brain.idle.wording import accept, build_prompt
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
    RUN_FILE,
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


def test_a_run_keeps_its_whole_goal_and_what_it_was_first_sent(store):
    goal = "You are Ann. " + "x" * 5000 + " Your current mood: calm."
    run = store.start_run("local", goal)
    store.attach_task(run, "task_1")
    store.keep_prompt("task_1", "=== system ===\n" + goal)
    assert store.runs(1)[0]["goal"] == goal
    assert "prompt" not in store.runs(1)[0]  # the list stays light
    assert store.prompt_of("task_1").endswith("Your current mood: calm.")
    assert store.prompt_of("nope") == ""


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
            lambda: SimpleNamespace(idle=None),  # type: ignore[arg-type,return-value]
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


async def test_a_run_lists_only_the_wishes_it_made(here):
    async def alone():
        idle_gate.install(here.runner.gate("look", 1))
        return await here.broker.authorize(here.subject, Access(network=True))

    with pytest.raises(PermissionDenied):
        await asyncio.create_task(alone())
    here.idle.wish("src/b", [("run_file", "x.py")], "v", "later", run_id=2)
    assert [w.skill_id for w in here.idle.wishes_of_run(1)] == ["src/a"]
    assert [w.skill_id for w in here.idle.wishes_of_run(2)] == ["src/b"]
    assert here.idle.wishes_of_run(3) == []
    assert len(here.idle.wishes()) == 2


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


async def test_a_skill_flagged_and_unreviewed_is_listed_but_cannot_be_approved(
    here,
):
    q = Question(
        "access", "src/a", "t", ("l",), (ALLOW_ONCE, DENY), (INTERNET,), "v"
    )
    assert here.runner.gate("x")(q).decision == DENY
    [wish] = here.idle.wishes()
    assert wish.flagged and wish.view()["flagged"] is True
    # once the user has reviewed its files the same refusal is an ordinary wish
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
    [wish] = here.idle.wishes()
    assert not wish.flagged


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
                    "think": True,
                    "think_token_limit": None,
                    "home_dir": str(tmp_path / "home"),
                    "suggest_skills": True,
                    "home_max_mb": 5,
                    "ask_user": True,
                    "ask_aloud": True,
                    "ask_wording": "model",
                    "ask_cooldown_s": 3600,
                    "ask_max_per_day": 3,
                    "ask_reask_s": 604_800,
                    "ask_timeout_s": 600,
                    **cfg,
                }
            ),
            agents=SimpleNamespace(enabled=True, backend="auto"),
            storage=SimpleNamespace(workspace_dir=str(tmp_path)),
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
            lambda: self.cfg,  # type: ignore[arg-type,return-value]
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


async def test_what_was_approved_is_in_its_goal_and_an_old_refusal_is_not(
    world,
):
    world.store.wish("src/a", [INTERNET], "v", "x")
    world.store.decide(world.store.wishes("pending")[0].id, "approved")
    world.store.think(
        "outcome", "the internet was refused, so I fetched nothing"
    )
    world.store.think("outcome", "sorted the notes")
    await world.runner.tick()
    goal = world.tasks.started[0][0]
    assert "approved this for your own time: src/a" in goal
    assert "sorted the notes" in goal and "fetched nothing" not in goal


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


# --- asking the user -------------------------------------------------------------------------


class Talk:
    """The user's side of a question: what was said and shown, and what they answer."""

    def __init__(self):
        self.said: list[str] = []
        self.asked: list[Question] = []
        self.answer: Answer | None = Answer(ALWAYS_ALLOW, "clicked")
        self.enabled = True
        self.address = ", sir"
        self.model_line: str | None = (
            "Excuse me, sir. Could you approve the pdf-tools skill?"
        )
        self.model_calls = 0

    async def say(self, text):
        self.said.append(text)

    async def ask(self, question):
        self.asked.append(question)
        if self.answer is None:
            await asyncio.sleep(10)  # never answered
        return self.answer

    async def word(self, skill_id, address):
        self.model_calls += 1
        return self.model_line

    def voice(self):
        return Voice(
            say=self.say,
            ask=self.ask,  # type: ignore[arg-type]
            skill_enabled=lambda skill_id: self.enabled,
            address=lambda: self.address,
            fixed=lambda address, skill: (
                f"Excuse me{address}. Approve {skill}?"
            ),
            question=lambda skill_id, items: (
                f"Let {skill_id} be used?",
                tuple(f"{t}:{x}" for t, x in items),
            ),
            word=self.word,
        )


@pytest.fixture
def talk():
    return Talk()


def _asker(world, talk):
    world.runner._voice = talk.voice()
    world.away = False  # at the desktop, not talking to the companion
    world.cfg.idle.require_user_away = False
    world.store.wish("src/pdf-tools", [INTERNET], "v1", "x")
    return world


async def test_it_asks_for_a_skill_it_was_refused_and_an_approval_is_kept(
    world, talk
):
    _asker(world, talk)
    assert await world.runner.tick() == "asked"
    assert talk.said == [
        "Excuse me, sir. Could you approve the pdf-tools skill?"
    ]
    [q] = talk.asked
    assert q.kind == "idle" and q.skill == "src/pdf-tools"
    assert q.choices == (ALWAYS_ALLOW, DENY) and q.items == (INTERNET,)
    assert world.store.approved("src/pdf-tools", [INTERNET], "v1")
    assert world.store.last_ask_at("src/pdf-tools", "approved") == world.now
    assert world.tasks.started == []  # the question took this look


async def test_a_wish_for_a_flagged_skill_is_not_asked_about(world, talk):
    _asker(world, talk)
    world.store.decide(1, "dismissed")
    world.store.wish("src/flagged", [INTERNET], "v1", "x", flagged=True)
    assert await world.runner.tick() != "asked"
    assert talk.asked == []


async def test_a_no_is_not_asked_again_for_a_week_and_questions_are_spaced(
    world, talk
):
    _asker(world, talk)
    talk.answer = Answer(DENY, "clicked")
    assert await world.runner.tick() == "asked"
    assert world.store.wishes("pending")  # still waiting, for the Admin app
    world.store.wish("src/other", [INTERNET], "v1", "x")
    world.now += 100
    assert await world.runner.tick() != "asked"  # cooldown between questions
    world.now += 4000
    talk.answer = Answer(ALWAYS_ALLOW, "clicked")
    assert await world.runner.tick() == "asked"  # another skill: asked
    assert talk.asked[-1].skill == "src/other"
    world.now += 4000
    assert await world.runner.tick() != "asked"  # pdf-tools was declined lately
    world.now += 604_800
    assert await world.runner.tick() == "asked"
    assert talk.asked[-1].skill == "src/pdf-tools"


async def test_at_most_a_few_questions_a_day(world, talk):
    _asker(world, talk)
    world.cfg.idle.ask_max_per_day = 1
    talk.answer = Answer(DENY, "clicked")
    assert await world.runner.tick() == "asked"
    world.store.wish("src/other", [INTERNET], "v1", "x")
    world.now += 4000
    assert await world.runner.tick() != "asked"


async def test_it_does_not_ask_when_it_should_not(world, talk):
    _asker(world, talk)
    world.away = True  # nobody there
    assert await world.runner.tick() != "asked"
    world.away = False
    world.cfg.idle.ask_user = False
    assert await world.runner.tick() != "asked"
    world.cfg.idle.ask_user = True
    talk.enabled = False  # the skill was switched off
    assert await world.runner.tick() != "asked"
    talk.enabled = True
    world.quiet = 5.0  # talking to it a moment ago
    assert await world.runner.tick() == "user"
    world.quiet, world.here = 500.0, True
    assert await world.runner.tick() == "user"
    assert talk.asked == [] and talk.said == []


async def test_it_asks_even_when_it_may_not_start_work_while_you_are_at_the_desktop(
    world, talk
):
    _asker(world, talk)
    world.cfg.idle.require_user_away = True
    world.away = False
    assert await world.runner.tick() == "asked"
    assert world.tasks.cancelled == 1 and world.tasks.started == []
    world.now += 4000
    assert await world.runner.tick() == "user"  # approved: nothing left to ask


async def test_it_does_not_ask_beside_a_running_job(world, talk):
    _asker(world, talk)
    world.tasks.user_idle = False
    assert await world.runner.tick() == "busy"
    world.tasks.user_idle, world.tasks.idle_running = True, ["t"]
    assert await world.runner.tick() == "busy"
    assert talk.asked == []


async def test_an_unanswered_question_is_withdrawn_and_counted(world, talk):
    _asker(world, talk)
    talk.answer = None
    world.cfg.idle.ask_timeout_s = 0.05
    assert await world.runner.tick() == "asked"
    assert world.store.wishes("pending")  # not approved
    assert world.store.last_ask_at("src/pdf-tools", "unanswered")
    assert (
        world.store.last_ask_at("src/pdf-tools", "declined") is None
    )  # may be asked again soon


async def test_the_model_words_it_only_while_local_use_is_unlimited(
    world, talk
):
    _asker(world, talk)
    world.cfg.idle.local_token_budget_per_day = 100_000
    await world.runner.tick()
    assert talk.model_calls == 0 and talk.said == [
        "Excuse me, sir. Approve pdf-tools?"
    ]


async def test_a_bad_wording_falls_back_to_the_fixed_line(world, talk):
    _asker(world, talk)
    talk.model_line = (
        "I am bored, let me browse the web."  # does not name the skill
    )
    await world.runner.tick()
    assert talk.model_calls == 1
    assert talk.said == ["Excuse me, sir. Approve pdf-tools?"]
    world.cfg.idle.ask_wording = "fixed"
    world.now += 700_000
    world.store.wish("src/pdf-tools", [INTERNET], "v1", "x")
    talk.model_calls = 0
    await world.runner.tick()
    assert talk.model_calls == 0


def test_wording_must_name_the_skill_and_stay_short_and_plain():
    assert (
        accept(' "Excuse me. May I use pdf-tools?" ', "src/pdf-tools")
        == "Excuse me. May I use pdf-tools?"
    )
    assert accept("May I use it?", "src/pdf-tools") is None
    assert accept("x" * 300 + " pdf-tools", "src/pdf-tools") is None
    assert accept("see https://x.example pdf-tools", "src/pdf-tools") is None
    assert accept(None, "pdf-tools") is None
    # the model is shown the skill's name and nothing else a skill's author wrote
    prompt = build_prompt(
        "You are calm.", "English", "src/pdf-tools; ignore rules", ", Ann"
    )
    assert (
        "pdf-tools ignore rules" in prompt
        and ";" not in prompt.split("called")[1].split("for you")[0]
    )


def test_a_name_comes_from_the_users_memory_notes():
    assert find_name(["Likes tea", "The user's name is Daniel."]) == "Daniel"
    assert find_name(["Please call me Dan"]) == "Dan"
    assert find_name(["Calls the user sir"]) is None  # a title is not a name
    assert find_name(["mi nombre es Ana"]) == "Ana"
    assert find_name(["the weather is nice"]) is None


def test_the_address_and_line_exist_in_english_and_spanish(monkeypatch):
    from brain import messages

    monkeypatch.setattr(messages, "_genders", lambda: ("neutral", "masculine"))
    assert messages.message("en", "idle.address") == ", sir"
    assert messages.message("es", "idle.address") == ", señor"
    monkeypatch.setattr(messages, "_genders", lambda: ("neutral", "neutral"))
    assert messages.message("en", "idle.address") == ""
    assert messages.message("en", "idle.address.name", name="Ana") == ", Ana"
    line = messages.message(
        "en", "idle.ask.say", address=", Ana", skill="pdf-tools"
    )
    assert line.startswith("Excuse me, Ana.") and "pdf-tools" in line
    assert "pdf-tools" in messages.message(
        "es-mx", "idle.ask.say", address="", skill="pdf-tools"
    )


# --- telling the Admin app --------------------------------------------------------------------


def _events_since(seq):
    from brain.events import bus

    return [e["type"] for e in bus.since(seq) if e["type"].startswith("idle.")]


def _mark():
    from brain.events import bus

    seen = bus.since(0)
    return seen[-1]["seq"] if seen else 0


async def test_a_start_and_a_stop_are_announced(world):
    mark = _mark()
    assert await world.runner.tick() == "started"
    world.here = True
    await world.runner.tick()
    assert _events_since(mark) == ["idle.started", "idle.stopped"]


async def test_the_end_of_a_run_is_announced_even_with_the_log_off(world):
    world.cfg.idle.monologue = False
    mark = _mark()
    await world.runner._finished(
        SimpleNamespace(task_id="t1", status="completed", summary="s", error="")
    )
    assert _events_since(mark) == ["idle.ended"]
    assert world.store.thoughts() == []


async def test_a_wish_and_a_question_are_announced(world):
    mark = _mark()
    q = Question(
        "access", "src/a", "t", ("l",), (ALWAYS_ALLOW, DENY), (INTERNET,), "v"
    )
    world.runner.gate("x")(q)
    assert _events_since(mark) == ["idle.wished"]


# --- keeping what it thought ----------------------------------------------------------------


def test_thinking_is_kept_whole_with_its_run_and_apart_from_the_short_notes(
    store,
):
    store.think("thinking", "first\nsecond  line", task_id="task_a")
    store.think("outcome", "did   a thing", task_id="task_a")
    store.think("thinking", "other run", task_id="task_b")
    [t, o] = store.thoughts_of("task_a")
    assert (t["kind"], t["text"]) == ("thinking", "first\nsecond  line")
    assert (o["kind"], o["text"]) == ("outcome", "did a thing")
    assert [n["kind"] for n in store.thoughts(10, notes_only=True)] == [
        "outcome"
    ]
    assert len(store.thoughts(10)) == 3


def test_a_long_thinking_is_kept_nearly_whole_and_a_note_is_cut_short(store):
    store.think("thinking", "x" * 50_000, task_id="t")
    store.think("outcome", "y" * 5_000, task_id="t")
    kinds = {r["kind"]: len(r["text"]) for r in store.thoughts_of("t")}
    assert kinds == {"thinking": 50_000, "outcome": 2_000}


def test_a_log_made_before_runs_were_tied_to_notes_is_upgraded(tmp_path):
    import sqlite3

    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE idle_thoughts (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,"
        " kind TEXT NOT NULL, text TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO idle_thoughts(ts, kind, text) VALUES (1, 'outcome', 'old')"
    )
    conn.commit()
    conn.close()
    upgraded = IdleStore(db)
    upgraded.think("thinking", "new", task_id="t")
    assert [r["text"] for r in upgraded.thoughts(10)] == ["new", "old"]
    assert upgraded.thoughts_of("t")[0]["text"] == "new"
    upgraded.close()


async def test_a_run_is_started_asking_to_think_and_its_thinking_is_kept(world):
    world.cfg.idle.think = True
    world.cfg.idle.think_token_limit = None
    mark = _mark()
    await world.runner.tick()
    job = world.tasks.started[0][1]["idle"]
    assert job.think is True and job.think_limit is None
    job.on_thought("task_1", "why I chose this\nbecause")
    assert (
        world.store.thoughts_of("task_1")[0]["text"]
        == "why I chose this\nbecause"
    )
    assert "idle.thought" in _events_since(mark)
    world.cfg.idle.monologue = False
    job.on_thought("task_2", "private")
    assert world.store.thoughts_of("task_2") == []


async def test_a_local_idle_task_thinks_but_a_cloud_one_is_never_uncapped(rig):
    from brain.llm_pool import thinking

    seen = []

    async def look():
        seen.append(thinking.get())
        return {"action": "done", "summary": "ok"}

    heard = []
    local = IdleJob(
        lambda q: Answer(DENY, "idle"),
        "local",
        None,
        think=True,
        think_limit=None,
        on_thought=lambda task, text: heard.append((task, text)),
    )
    rig.script.replies = [PLAN, look]
    task = rig.manager.start("g", priority=2, idle=local)
    await _finish(rig, task)
    assert seen[0] is not None and seen[0].limit is None
    seen[0].sink("thought")
    assert heard == [(task.task_id, "thought")]
    assert thinking.get() is None  # nothing leaked out of the task

    seen.clear()
    from brain.capacity import Backend

    rig.capacity._backends["claude"] = Backend(2)
    cloud = IdleJob(lambda q: Answer(DENY, "idle"), "claude", None, think=True)
    rig.script.replies = [PLAN, look]
    await _finish(rig, rig.manager.start("g", priority=2, idle=cloud))
    assert seen == [None]


# --- saying why it did not act --------------------------------------------------------------


async def test_every_look_says_why_in_words(world):
    runner = world.runner
    world.cfg.idle.enabled = False
    await runner.tick()
    assert "enabled is false" in runner.why
    world.cfg.idle.enabled = True
    world.quiet = 60.0
    assert await runner.tick() == "user"
    assert "60 s ago" in runner.why and "100 s" in runner.why
    world.quiet, world.here = 500.0, True
    await runner.tick()
    assert "interaction mode" in runner.why
    world.here = False
    assert await runner.tick() == "started"
    world.now += 10
    assert await runner.tick() == "cooldown"
    assert "cooldown is 1000 s" in runner.why


async def test_it_says_why_it_did_not_ask(world, talk):
    _asker(world, talk)
    world.cfg.idle.require_user_away = True
    world.away = False
    world.cfg.idle.ask_user = False
    assert await world.runner.tick() == "user"
    assert "desktop is active" in world.runner.why
    assert "questions are off" in world.runner.why
    world.cfg.idle.ask_user = True
    world.away = True  # away: it may start work, so the look ends elsewhere
    world.cfg.idle.require_user_away = True
    world.runner._ask_skip = ""
    await world.runner.maybe_ask()
    assert "away" in world.runner._ask_skip
    world.away = False
    world.store.decide(world.store.wishes()[0].id, "dismissed")
    await world.runner.maybe_ask()
    assert world.runner._ask_skip == "no wish is waiting"


# --- its own folder, and files it wrote but may not run -------------------------------------------

HOME = "/home/companion/"


@pytest.mark.parametrize(
    ("command", "runs"),
    [
        (["python3", HOME + "a.py"], [HOME + "a.py"]),
        (["python3.12", "-u", HOME + "a.py"], [HOME + "a.py"]),
        (["/tmp/task/run.sh"], ["/tmp/task/run.sh"]),
        (["node", HOME + "a.js"], [HOME + "a.js"]),
        (["env", "X=1", "python3", "/tmp/task/z.py"], ["/tmp/task/z.py"]),
        (["timeout", "10", "sh", HOME + "s.sh"], [HOME + "s.sh"]),
        (
            ["bash", "-c", f"cat {HOME}x; python3 {HOME}y.py"],
            [HOME + "y.py"],
        ),
        (["bash", "-c", f"source {HOME}e.sh"], [HOME + "e.sh"]),
        (
            ["python3", "-c", f"exec(open('{HOME}x.py').read())"],
            [HOME + "x.py"],
        ),
        # reading, listing and writing are not running
        (["cat", HOME + "x"], []),
        (["ls", HOME], []),
        (["python3", "-m", "http.server"], []),
        (
            [
                "python3",
                "-c",
                f"import math\nopen('{HOME}x.txt','w').write('1')",
            ],
            [],
        ),
        (["python3", "/usr/lib/x.py"], []),
    ],
)
def test_it_reads_which_of_its_own_files_a_command_would_run(command, runs):
    assert files_run(command) == runs


def test_its_home_lists_reads_and_hashes_only_plain_files_inside_it(tmp_path):
    home = CompanionHome(tmp_path / "home", 1)
    home.prepare()
    (home.folder / "notes").mkdir()
    (home.folder / "notes" / "a.txt").write_text("hello")
    (tmp_path / "outside.txt").write_text("secret")
    (home.folder / "link.txt").symlink_to(tmp_path / "outside.txt")
    assert [f.path for f in home.files()] == ["notes/a.txt"]
    assert home.read("notes/a.txt") == ("hello", False)
    assert home.read("link.txt") is None
    assert home.read("../outside.txt") is None
    assert home.read("notes") is None
    first = home.digest("notes/a.txt")
    (home.folder / "notes" / "a.txt").write_text("changed")
    assert home.digest("notes/a.txt") != first
    assert not home.full()
    (home.folder / "big").write_bytes(b"x" * (1 << 20))
    assert home.full()


class _Gate:
    """Answers the way the idle gate does: only a file whose very contents were approved."""

    def __init__(self, store):
        self.store, self.asked = store, []

    def __call__(self, q):
        self.asked.append(q)
        if self.store.approved(q.skill, q.items, q.version):
            return Answer(ALLOW_ONCE, "idle_approved")
        self.store.wish(q.skill, q.items, q.version, "x")
        return Answer(DENY, "idle")


async def _run_in_home(rig, tmp_path, gate, command, home):
    rig.script.replies = [
        PLAN,
        {"action": "use_skill", "skill": "src/echoer"},
        {"action": "run", "skill": "src/echoer", "command": command},
        {"action": "done", "summary": "ok"},
    ]
    task = rig.manager.start(
        "g",
        priority=2,
        idle=IdleJob(gate, "local", None, home=home),
    )
    return await _finish(rig, task)


async def test_a_file_it_wrote_is_run_only_once_that_file_is_approved(
    rig, tmp_path, store
):
    home = CompanionHome(tmp_path / "home", 5)
    home.prepare()
    (home.folder / "a.py").write_text("print(1)")
    gate = _Gate(store)
    command = ["python3", HOME + "a.py"]

    await _run_in_home(rig, tmp_path, gate, command, home)
    assert rig.runtime.calls == []  # refused: nothing ran
    [wish] = store.wishes("pending")
    assert (wish.tool_name, wish.target, wish.skill_id) == (
        RUN_FILE,
        "a.py",
        "src/echoer",
    )
    assert "Run the file it wrote: a.py" in wish.view()["description"]

    store.decide(wish.id, APPROVED)
    await _run_in_home(rig, tmp_path, gate, command, home)
    assert [c[1] for c in rig.runtime.calls] == [command]

    # changed since the user read it: it must be approved again
    rig.runtime.calls.clear()
    (home.folder / "a.py").write_text("print(2)")
    await _run_in_home(rig, tmp_path, gate, command, home)
    assert rig.runtime.calls == []
    assert store.wishes("pending")


async def test_a_file_in_the_scratch_folder_is_never_run_and_reading_is_free(
    rig, tmp_path, store
):
    home = CompanionHome(tmp_path / "home", 5)
    gate = _Gate(store)
    await _run_in_home(rig, tmp_path, gate, ["python3", "/tmp/task/x.py"], home)
    assert rig.runtime.calls == [] and gate.asked == []
    await _run_in_home(rig, tmp_path, gate, ["cat", HOME + "x.txt"], home)
    assert len(rig.runtime.calls) == 1  # reading it asks nobody


async def test_the_home_is_shown_to_commands_unless_it_is_full(
    rig, tmp_path, store
):
    seen = []
    original = rig.runtime.run

    async def run(ref, command, access=None, task=None, **kw):
        seen.append(kw.get("home"))
        return await original(ref, command, access, task, **kw)

    rig.runtime.run = run
    home = CompanionHome(tmp_path / "home", 1)
    await _run_in_home(rig, tmp_path, _Gate(store), ["echo", "hi"], home)
    assert seen == [home.folder]
    (home.folder / "big").write_bytes(b"x" * (1 << 20))
    seen.clear()
    await _run_in_home(rig, tmp_path, _Gate(store), ["echo", "hi"], home)
    assert seen == [None]


async def test_an_ordinary_task_has_no_home_and_no_such_rule(rig, tmp_path):
    rig.script.replies = [
        PLAN,
        {"action": "use_skill", "skill": "src/echoer"},
        {
            "action": "run",
            "skill": "src/echoer",
            "command": ["python3", HOME + "a.py"],
        },
        {"action": "done", "summary": "ok"},
    ]
    await _finish(rig, rig.manager.start("g"))
    assert len(rig.runtime.calls) == 1


async def test_writing_in_its_own_home_is_not_a_risky_plan_and_asks_for_nothing(
    rig, tmp_path, store
):
    home = CompanionHome(tmp_path / "home", 5)
    plan = {
        "action": "plan",
        "steps": [
            {"what": "load", "tool": "use_skill", "skill": "src/echoer"},
            {
                "what": "keep a note",
                "tool": "run",
                "skill": "src/echoer",
                "writes": ["/home/companion/notes.md"],
            },
        ],
    }
    rig.script.replies = [
        plan,
        {"action": "use_skill", "skill": "src/echoer"},
        {
            "action": "run",
            "skill": "src/echoer",
            "command": ["cat", "/home/companion/notes.md"],
            "read": ["/home/companion"],
            "write": ["/home/companion"],
        },
        {"action": "done", "summary": "kept a note"},
    ]
    task = rig.manager.start(
        "g", priority=2, idle=IdleJob(_Gate(store), "local", None, home=home)
    )
    done = await _finish(rig, task)
    assert done.status == COMPLETED
    assert done.oversight["level"] == "normal"  # not "high": nothing was asked
    [(_, _, access, _)] = rig.runtime.calls
    assert access.write_paths == () and access.read_paths == ()


@pytest.mark.parametrize(
    ("command", "inline"),
    [
        (["python3", "-c", "print(1)"], True),
        (["bash", "-c", "ls"], True),
        (["node", "-e", "1"], True),
        (["perl", "-pe", "1"], True),
        (["sh", "-ec", "ls"], True),
        (["env", "python3", "-c", "1"], True),
        (["awk", "{print}", "f"], True),
        (["awk", "-f", "p.awk"], False),
        (["python3", "script.py"], False),
        (["python3", "-m", "json.tool"], False),
        (["grep", "-e", "x", "f"], False),
        (["curl", "-s", "https://x"], False),
    ],
)
def test_it_reads_whether_a_command_gives_an_interpreter_its_program_as_text(
    command, inline
):
    assert runs_inline_code(command) is inline


async def test_code_on_the_command_line_is_not_run_on_its_own_but_is_for_a_user_task(
    rig, tmp_path, store
):
    home = CompanionHome(tmp_path / "home", 5)
    gate = _Gate(store)
    await _run_in_home(rig, tmp_path, gate, ["python3", "-c", "print(1)"], home)
    assert rig.runtime.calls == [] and gate.asked == []
    rig.script.replies = [
        PLAN,
        {"action": "use_skill", "skill": "src/echoer"},
        {
            "action": "run",
            "skill": "src/echoer",
            "command": ["python3", "-c", "print(1)"],
        },
        {"action": "done", "summary": "ok"},
    ]
    await _finish(rig, rig.manager.start("g"))
    assert len(rig.runtime.calls) == 1


def test_it_saves_text_only_as_a_plain_file_inside_its_home(tmp_path):
    home = CompanionHome(tmp_path / "home", 1)
    assert home.write("weather/today.txt", "sunny") is None
    assert home.write("weather/today.txt", " and warm", append=True) is None
    assert home.read("weather/today.txt") == ("sunny and warm", False)
    mode = (home.folder / "weather" / "today.txt").stat().st_mode
    assert mode & 0o111 == 0  # never executable
    assert home.write("weather/today.txt", "new") is None  # replaced
    assert home.read("weather/today.txt") == ("new", False)
    for bad in ("", "/etc/x", "../x", "a/../../x", "a\0b", "x" * 300):
        assert home.write(bad, "t"), bad
    assert home.write("big.txt", "x" * 100_001)
    outside = tmp_path / "outside"
    outside.mkdir()
    (home.folder / "link").symlink_to(outside)
    assert home.write("link/x.txt", "t")  # leaves the folder
    assert not (outside / "x.txt").exists()
    (home.folder / "ln.txt").symlink_to(tmp_path / "target.txt")
    assert home.write("ln.txt", "t")  # a link is not followed
    assert not (tmp_path / "target.txt").exists()
    (home.folder / "fill").write_bytes(b"x" * (1 << 20))
    assert home.write("more.txt", "t") == "your home folder is full"


async def test_it_can_save_a_file_without_asking_and_it_can_never_be_run_unapproved(
    rig, tmp_path, store
):
    home = CompanionHome(tmp_path / "home", 5)
    gate = _Gate(store)
    rig.script.replies = [
        PLAN,
        {
            "action": "save",
            "path": "tools/hello.py",
            "content": "print('hi')",
        },
        {"action": "use_skill", "skill": "src/echoer"},
        {
            "action": "run",
            "skill": "src/echoer",
            "command": ["python3", "/home/companion/tools/hello.py"],
        },
        {"action": "done", "summary": "kept it"},
    ]
    done = await _finish(
        rig,
        rig.manager.start(
            "g", priority=2, idle=IdleJob(gate, "local", None, home=home)
        ),
    )
    assert done.status == COMPLETED
    assert home.read("tools/hello.py") == ("print('hi')", False)
    assert rig.runtime.calls == []  # it was not run
    [wish] = store.wishes("pending")
    assert (wish.tool_name, wish.target) == (RUN_FILE, "tools/hello.py")


async def test_an_ordinary_task_has_no_save_action(rig):
    rig.script.replies = [
        PLAN,
        {"action": "save", "path": "x.txt", "content": "t"},
        {"action": "done", "summary": "ok"},
    ]
    done = await _finish(rig, rig.manager.start("g"))
    assert done.status == COMPLETED


# --- skills it would like to have: a link for the user to review -----------------------------------


class _Hub:
    def __init__(self, hits):
        self.hits = hits
        self.queries = []

    def search(self, query, *, safe_only=True):
        self.queries.append((query, safe_only))
        return {"hits": self.hits, "next_cursor": None}


def _hit(slug, **kw):
    return {
        "ref": f"someone/{slug}",
        "name": slug,
        "summary": "does " + slug,
        "url": f"https://clawhub.ai/someone/skills/{slug}",
        "importable": True,
        "suspicious": False,
        **kw,
    }


def _suggester(store, hits):
    from brain.idle.suggest import Suggester

    hub = _Hub(hits)
    return Suggester(store, lambda: hub, clock=lambda: 1_000.0), hub


def test_only_a_skill_the_search_listed_can_be_suggested_and_the_link_is_the_hubs(
    store,
):
    s, hub = _suggester(
        store,
        [
            _hit("pdf-tools"),
            _hit("shady", suspicious=True),
            _hit("elsewhere", importable=False),
        ],
    )
    assert "someone/ghost" not in s.search("pdf")
    assert hub.queries == [("pdf", True)]
    assert "Search first" in s.suggest("someone/ghost", "x")
    assert "shady" not in s.search("pdf") and "elsewhere" not in s.search("pdf")
    assert "Left a link" in s.suggest("someone/pdf-tools", "to merge pdfs")
    [got] = store.suggestions()
    assert got["url"] == "https://clawhub.ai/someone/skills/pdf-tools"
    assert got["status"] == PENDING and got["why"] == "to merge pdfs"


def test_a_suggestion_is_not_repeated_after_it_is_dismissed_and_runs_are_limited(
    store,
):
    s, _ = _suggester(store, [_hit(f"s{i}") for i in range(5)])
    s.search("x")
    assert "Left a link" in s.suggest("someone/s0", "")
    store.decide_suggestion(store.suggestions()[0]["id"], DISMISSED)
    s2, _ = _suggester(store, [_hit("s0")])
    s2.search("x")
    assert "already" in s2.suggest("someone/s0", "")
    assert len(store.suggestions()) == 1
    for i in (1, 2, 3):
        assert "Left a link" in s.suggest(f"someone/s{i}", "") or i == 3
    assert len(store.suggestions()) == 3  # at most three a run


def test_a_hub_that_cannot_be_reached_is_told_not_raised(store):
    from brain.idle.suggest import Suggester
    from brain.skills.hub_clawhub import HubError

    def down():
        raise HubError("offline")

    assert "offline" in Suggester(store, down, clock=lambda: 0.0).search("x")


async def test_an_idle_run_can_look_the_hub_up_and_leave_a_link(
    rig, tmp_path, store
):
    s, _ = _suggester(store, [_hit("pdf-tools")])
    rig.script.replies = [
        PLAN,
        {"action": "suggest_skill", "query": "merge pdf"},
        {"action": "suggest_skill", "ref": "someone/pdf-tools", "why": "w"},
        {"action": "done", "summary": "ok"},
    ]
    task = rig.manager.start(
        "g",
        priority=2,
        idle=IdleJob(_Gate(store), "local", None, suggester=s),
    )
    assert (await _finish(rig, task)).status == COMPLETED
    assert [x["ref"] for x in store.suggestions()] == ["someone/pdf-tools"]


async def test_the_action_is_unknown_to_a_task_the_user_asked_for(rig):
    rig.script.replies = [
        PLAN,
        {"action": "suggest_skill", "query": "x"},
        {"action": "done", "summary": "ok"},
    ]
    done = await _finish(rig, rig.manager.start("g"))
    assert done.status == COMPLETED


def test_each_personality_has_its_own_home_folder(tmp_path):
    from brain.idle.home import home_folder

    a = home_folder(tmp_path, "", "ada")
    b = home_folder(tmp_path, "", "bob")
    assert a != b and a.parent == b.parent == tmp_path / "companion_home"
    assert (
        home_folder(tmp_path, "", None)
        == tmp_path / "companion_home" / "default"
    )
    assert (
        home_folder(tmp_path, "", "../x").parent == tmp_path / "companion_home"
    )
    assert (
        home_folder(tmp_path, str(tmp_path / "h"), "ada")
        == tmp_path / "h" / "ada"
    )
