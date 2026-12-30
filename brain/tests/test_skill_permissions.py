"""Who may be given what (brain/skills/permissions.py) and how the user is asked
(brain/skills/approval.py)."""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from typing import Any

import pytest

import brain
from brain.skills import approval, permissions
from brain.skills.approval import (
    ALLOW_ONCE,
    ALWAYS_ALLOW,
    DENY,
    ApprovalDesk,
    Question,
)
from brain.skills.audit import AuditError
from brain.skills.limits import ExcessRequest
from brain.skills.permissions import (
    Access,
    PermissionBroker,
    PermissionDenied,
    PermissionStore,
    Subject,
    TaskGrant,
)
from brain.skills.sandbox import SandboxPolicy, SandboxPolicyError, build_argv

NET = Access(network=True)


class User:
    """The overlay and the person at it: answers each question from a script,
    then with `otherwise` (None: leaves it waiting)."""

    def __init__(self, *answers: str, otherwise: str | None = DENY) -> None:
        self.answers = list(answers)
        self.otherwise = otherwise
        self.asked: list[dict] = []
        self.resolved: list[dict] = []
        self.records: list[tuple[str, dict]] = []
        self.desk = ApprovalDesk(self.send, self.record, typed_arm_s=0)

    def record(self, event, **fields):
        self.records.append((event, fields))

    async def send(self, event, payload):
        if event != approval.REQUEST_EVENT:
            self.resolved.append(payload)
            return
        self.asked.append(payload)
        if answer := self.answers.pop(0) if self.answers else self.otherwise:
            self.desk.answer(payload["request_id"], answer)

    def events(self):
        return [e for e, _ in self.records]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    if os.name == "nt":  # expanduser() reads USERPROFILE here, not HOME
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for folder in ("skill", "docs/inner", "other", ".ssh", "state"):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / "skill" / "SKILL.md").write_text("one")
    return tmp_path


def make(home, user, tier="local"):
    broker = PermissionBroker(
        PermissionStore(home / "state" / "state.db"),
        user.desk,
        user.record,
        protected=(home / "state",),
    )
    return broker, Subject("local/thing", tier, home / "skill")


# --- the desk ---------------------------------------------------------------------


async def test_a_question_waits_until_it_is_answered():
    user = User(otherwise=None)
    task = asyncio.create_task(
        user.desk.ask(Question("access", "s", "t", ("x",)))
    )
    await asyncio.sleep(0.05)
    assert not task.done() and len(user.desk.pending()) == 1
    [question] = user.desk.pending()
    assert "expires_in_s" not in question
    user.desk.answer(question["request_id"], DENY)
    assert (await task) == approval.Answer(DENY, "clicked")
    assert user.resolved[0]["how"] == "clicked" and user.desk.pending() == []
    assert user.events() == ["permission.asked", "permission.answered"]


@pytest.mark.parametrize(
    ("text", "decision"),
    [
        ("yes", ALLOW_ONCE),
        (" Allow once. ", ALLOW_ONCE),
        ("Sí", ALLOW_ONCE),
        ("always allow", ALWAYS_ALLOW),
        ("Yes, always!", ALWAYS_ALLOW),
        ("No.", DENY),
        ("don\u2019t allow", DENY),
        ("yes?", None),
        ("yes, and tell me a joke", None),
        ("ok", None),
        ("", None),
    ],
)
def test_only_a_whole_plain_answer_is_one(text, decision):
    assert approval.read_answer(text) == decision


async def test_a_typed_answer_goes_to_the_question_waiting_longest():
    user = User(otherwise=None)
    assert user.desk.answer_typed("yes") is None  # nothing is asked
    choices = (ALLOW_ONCE, DENY)
    first, second = (
        asyncio.create_task(
            user.desk.ask(Question("access", name, "t", (), choices))
        )
        for name in ("first", "second")
    )
    await asyncio.sleep(0)
    assert user.desk.answer_typed("hello there") is None
    assert user.desk.answer_typed("always allow") == "not_offered"
    assert user.desk.answer_typed("yes") == "answered"
    assert (await first) == approval.Answer(ALLOW_ONCE, "typed")
    assert not second.done()
    assert user.desk.answer_typed("no") == "answered"
    assert (await second).decision == DENY


async def test_a_yes_typed_as_the_question_appears_is_not_taken_for_it():
    user = User(otherwise=None)
    user.desk._typed_arm = 60
    task = asyncio.create_task(user.desk.ask(Question("access", "s", "t", ())))
    await asyncio.sleep(0)
    assert user.desk.answer_typed("yes") is None and not task.done()
    assert user.desk.answer_typed("no") == "answered"  # a no is always safe
    assert not (await task).allowed


async def test_only_an_open_question_and_an_offered_choice_can_be_answered():
    user = User(otherwise=None)
    task = asyncio.create_task(
        user.desk.ask(Question("access", "s", "t", ("x",)))
    )
    await asyncio.sleep(0)
    [open_question] = user.desk.pending()
    request = open_question["request_id"]
    assert not user.desk.answer("guess", ALLOW_ONCE)
    assert not user.desk.answer(request, ALWAYS_ALLOW)  # not offered
    assert not user.desk.answer(request, "yes")
    assert user.desk.answer(request, ALLOW_ONCE)
    assert not user.desk.answer(request, DENY)  # the first one counts
    assert (await task).decision == ALLOW_ONCE
    assert not user.desk.answer(request, ALLOW_ONCE)


async def test_stopping_or_cancelling_leaves_nothing_open():
    user = User(otherwise=None)
    waiting = asyncio.create_task(
        user.desk.ask(Question("access", "s", "t", ("x",)))
    )
    await asyncio.sleep(0)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert user.desk.pending() == [] and user.resolved[-1]["how"] == "cancelled"
    waiting = asyncio.create_task(
        user.desk.ask(Question("access", "s", "t", ("x",)))
    )
    await asyncio.sleep(0)
    user.desk.close()
    assert (await waiting).how == "shutdown"
    assert (await user.desk.ask(Question("access", "s", "t", ()))).how == (
        "shutdown"
    )


async def test_a_flood_of_questions_is_refused(monkeypatch):
    monkeypatch.setattr(approval, "MAX_PENDING", 2)
    user = User(otherwise=None)
    asking = asyncio.gather(
        *(user.desk.ask(Question("access", "s", "t", ())) for _ in range(4))
    )
    await asyncio.sleep(0.01)
    user.desk.close()
    answers = await asking
    assert [a.how for a in answers].count("too_many") == 2
    assert len(user.asked) == 2


async def test_what_is_shown_cannot_be_disguised():
    user = User(DENY)
    await user.desk.ask(
        Question("access", "s", "t", ("a\nb\u202ec", "/x" * 900 + "/end"))
    )
    first, long = user.asked[0]["lines"]
    assert first == "a\\u000ab\\u202ec"
    assert len(long) < 1100 and long.endswith("/end")


async def test_a_question_that_cannot_be_recorded_is_not_asked():
    sent = []

    def record(*_a, **_k):
        raise AuditError("full")

    async def send(*a):
        sent.append(a)

    desk = ApprovalDesk(send, record)
    with pytest.raises(AuditError):
        await desk.ask(Question("access", "s", "t", ()))
    assert sent == [] and desk.pending() == []


@pytest.mark.parametrize(
    ("answer", "allowed"), [(ALLOW_ONCE, True), (DENY, False)]
)
async def test_extra_memory_is_the_users_call(answer, allowed):
    user = User(answer)
    request = ExcessRequest("hog", 2**30, 2**31, 2**32)
    assert await user.desk.approve_excess(request) is allowed
    assert user.asked[0]["choices"] == [ALLOW_ONCE, DENY]
    assert "4,096 MB" in " ".join(user.asked[0]["lines"])


# --- the broker -------------------------------------------------------------------


async def test_a_run_that_asks_for_nothing_gets_nothing_and_no_questions(home):
    user = User()
    broker, skill = make(home, user, tier="imported")
    policy = await broker.authorize(skill, Access())
    assert policy == SandboxPolicy(resolved=True)
    assert user.asked == [] and user.records == []


@pytest.mark.parametrize("tier", ["local", "bundled"])
async def test_the_companion_allows_the_internet_to_trusted_skills_without_files(
    home, tier
):
    user = User()
    broker, skill = make(home, user, tier)
    assert (await broker.authorize(skill, NET)).allow_network
    assert user.asked == []
    assert user.events() == ["permission.granted_by_companion"]


@pytest.mark.parametrize(
    ("tier", "access"),
    [
        ("imported", NET),
        ("flagged", NET),
        ("local", Access(network=True, read_paths=("~/docs",))),
        ("local", Access(network=True, write_paths=("~/docs",))),
    ],
)
async def test_otherwise_the_user_is_asked_for_the_internet(home, tier, access):
    user = User(DENY)
    broker, skill = make(home, user, tier)
    with pytest.raises(PermissionDenied):
        await broker.authorize(skill, access)
    assert "internet" in " ".join(user.asked[0]["lines"])
    assert (ALWAYS_ALLOW in user.asked[0]["choices"]) == (tier != "flagged")


async def test_files_the_user_approved_for_the_task_do_not_free_the_internet(
    home,
):
    user = User(DENY)
    broker, skill = make(home, user)
    access = Access(network=True, read_paths=(home / "docs",))
    with pytest.raises(PermissionDenied):
        await broker.authorize(
            skill, access, TaskGrant(read_paths=(home / "docs",))
        )
    assert user.asked[0]["lines"] == ["Use the internet (any site)"]


async def test_the_local_network_is_its_own_question_for_the_user(home):
    user = User(DENY)
    broker, skill = make(home, user)
    with pytest.raises(PermissionDenied):
        await broker.authorize(skill, Access(local_network=True))
    # the internet part was the companion's to give, the local part was not
    assert user.asked[0]["lines"] == [
        "Reach other devices on your local network"
    ]
    user = User(ALLOW_ONCE, ALLOW_ONCE)
    broker, skill = make(home, user, "imported")
    policy = await broker.authorize(skill, Access(local_network=True))
    assert policy.allow_network and policy.allow_local_network
    assert len(user.asked) == 2


async def test_allow_once_asks_again_and_always_allow_does_not(home):
    user = User(ALLOW_ONCE, ALWAYS_ALLOW)
    broker, skill = make(home, user)
    access = Access(read_paths=("~/docs",))
    for _ in range(3):
        policy = await broker.authorize(skill, access)
        assert policy.read_paths == (home / "docs",)
    assert len(user.asked) == 2
    assert "Read everything in the folder" in user.asked[0]["lines"][0]
    # what is inside is covered; changing it, or anything else, is not
    await broker.authorize(skill, Access(read_paths=(home / "docs/inner",)))
    for more in (
        Access(write_paths=(home / "docs",)),
        Access(read_paths=(home / "other",)),
        Access(network=True, read_paths=(home / "docs",)),
    ):
        with pytest.raises(PermissionDenied):
            await broker.authorize(skill, more)
    assert len(user.asked) == 5
    # nor does it carry to another skill
    with pytest.raises(PermissionDenied):
        await broker.authorize(
            Subject("local/another", "local", skill.directory), access
        )


async def test_permission_to_change_includes_reading(home):
    user = User(ALWAYS_ALLOW)
    broker, skill = make(home, user)
    await broker.authorize(skill, Access(write_paths=(home / "docs",)))
    await broker.authorize(skill, Access(read_paths=(home / "docs",)))
    assert len(user.asked) == 1


@pytest.mark.parametrize("change", ["edit", "add", "executable", "link"])
async def test_a_skill_that_changed_is_asked_about_again(home, change):
    user = User(ALWAYS_ALLOW)
    broker, skill = make(home, user)
    access = Access(read_paths=(home / "docs",))
    await broker.authorize(skill, access)
    file = home / "skill" / "SKILL.md"
    if change == "edit":
        file.write_text("two")
    elif change == "add":
        (home / "skill" / "run.py").write_text("")
    elif change == "executable":
        if os.name == "nt":
            pytest.skip("Windows has no POSIX executable bit to flip")
        file.chmod(0o755)
    else:
        try:
            os.symlink("/etc", home / "skill" / "elsewhere")
        except OSError as exc:
            pytest.skip(
                f"cannot create a symlink here without extra rights: {exc}"
            )
    with pytest.raises(PermissionDenied):
        await broker.authorize(skill, access)
    assert "permission.outdated" in user.events()


async def test_a_skill_that_changes_while_waiting_does_not_run(home):
    user = User()
    broker, skill = make(home, user)

    async def send(event, payload):
        if event == approval.REQUEST_EVENT:
            (home / "skill" / "SKILL.md").write_text("swapped")
            user.desk.answer(payload["request_id"], ALLOW_ONCE)

    user.desk._send = send
    with pytest.raises(PermissionDenied, match="changed while waiting"):
        await broker.authorize(skill, Access(read_paths=(home / "docs",)))


async def test_revoking_forgets_one_skill_only(home):
    user = User(ALWAYS_ALLOW, ALWAYS_ALLOW)
    broker, skill = make(home, user)
    other = Subject("local/another", "local", skill.directory)
    access = Access(read_paths=(home / "docs",))
    await broker.authorize(skill, access)
    await broker.authorize(other, access)
    store = PermissionStore(home / "state" / "state.db")
    assert store.revoke("local/thing") == 1
    assert [p.skill_id for p in store.list()] == ["local/another"]
    with pytest.raises(PermissionDenied):
        await broker.authorize(skill, access)


@pytest.mark.parametrize("path", ["~/.ssh", "~", "/etc", "~/state", "~/gone"])
async def test_what_can_never_be_granted_is_refused_without_asking(home, path):
    user = User(ALLOW_ONCE)
    broker, skill = make(home, user)
    with pytest.raises(PermissionDenied):
        await broker.authorize(skill, Access(read_paths=(path,)))
    with pytest.raises(PermissionDenied):
        await broker.approve_in_advance(
            Access(read_paths=(path,)),
            spoken=False,
            typed_counts_as_approved=True,
        )
    assert user.asked == []


async def test_a_link_is_asked_about_as_where_it_leads(home):
    user = User(ALWAYS_ALLOW)
    broker, skill = make(home, user)
    link = home / "docs" / "link"
    try:
        link.symlink_to(home / "other")
    except OSError as exc:
        pytest.skip(f"cannot create a symlink here without extra rights: {exc}")
    policy = await broker.authorize(skill, Access(read_paths=(link,)))
    assert str(home / "other") in user.asked[0]["lines"][0]
    assert policy.read_paths == (home / "other",)
    # pointed somewhere new, it is a new question
    link.unlink()
    (home / "third").mkdir()
    link.symlink_to(home / "third")
    with pytest.raises(PermissionDenied):
        await broker.authorize(skill, Access(read_paths=(link,)))


def test_an_approved_path_that_has_since_moved_is_refused_by_the_sandbox(home):
    try:
        (home / "link").symlink_to(home / "other")
    except OSError as exc:
        pytest.skip(f"cannot create a symlink here without extra rights: {exc}")
    policy = SandboxPolicy(read_paths=(home / "link",), resolved=True)
    with pytest.raises(SandboxPolicyError, match="no longer leads"):
        build_argv(["true"], policy, bwrap="bwrap")


# --- approval in advance ----------------------------------------------------------

ASKED = Access(network=True, read_paths=("~/docs",))


@pytest.mark.parametrize(
    ("spoken", "setting", "questions"),
    [(True, False, 1), (True, True, 1), (False, False, 1), (False, True, 0)],
)
async def test_speech_is_always_confirmed_and_typing_unless_set_otherwise(
    home, spoken, setting, questions
):
    user = User(ALLOW_ONCE)
    broker, _ = make(home, user)
    grant = await broker.approve_in_advance(
        ASKED, spoken=spoken, typed_counts_as_approved=setting
    )
    assert len(user.asked) == questions
    assert grant == TaskGrant(network=True, read_paths=(home / "docs",))
    if questions:
        assert user.asked[0]["choices"] == [ALLOW_ONCE, DENY]


async def test_a_task_grant_covers_what_was_said_and_nothing_is_kept(home):
    user = User(ALLOW_ONCE)
    broker, skill = make(home, user, "imported")
    grant = await broker.approve_in_advance(
        ASKED, spoken=True, typed_counts_as_approved=False
    )
    policy = await broker.authorize(
        skill, Access(network=True, read_paths=(home / "docs/inner",)), grant
    )
    assert policy.allow_network and len(user.asked) == 1
    for more in (
        Access(write_paths=(home / "docs",)),
        Access(local_network=True),
        Access(read_paths=(home / "other",)),
    ):
        with pytest.raises(PermissionDenied):
            await broker.authorize(skill, more, grant)
    with pytest.raises(PermissionDenied):  # the next task starts from nothing
        await broker.authorize(skill, ASKED)
    assert PermissionStore(home / "state" / "state.db").list() == []


async def test_a_refused_confirmation_grants_nothing(home):
    broker, _ = make(home, User(DENY))
    with pytest.raises(PermissionDenied):
        await broker.approve_in_advance(
            ASKED, spoken=True, typed_counts_as_approved=False
        )


async def test_if_the_decision_cannot_be_recorded_nothing_is_granted(home):
    user = User()
    broker, skill = make(home, user)

    def record(*_a, **_k):
        raise AuditError("full")

    broker._record = record
    with pytest.raises(AuditError):
        await broker.authorize(skill, NET)


# --- nothing a model writes can answer --------------------------------------------


def test_only_the_socket_answers_and_only_the_runner_to_be_asks():
    """The invariant: an answer comes from the user's client. If something new
    needs these, it must not be reachable from a model reply or from speech."""
    root = Path(brain.__file__).parent
    uses = {
        name: sorted(
            p.relative_to(root).as_posix()
            for p in root.rglob("*.py")
            if "tests" not in p.parts
            and re.search(pattern, p.read_text(encoding="utf-8"))
        )
        for name, pattern in (
            ("answers", r"approvals\.answer\(|desk\.answer\("),
            ("grants", r"approve_in_advance\("),
        )
    }
    assert uses == {
        "answers": ["main.py"],
        "grants": ["skills/permissions.py"],
    }
    assert permissions.TRUSTED_TIERS == ("local", "bundled")


async def test_a_flagged_skill_is_offered_always_allow_once_vetted_until_it_changes(
    tmp_path,
):
    from brain.skills.permissions import VETTED, VETTED_TARGET, fingerprint

    folder = tmp_path / "skills" / "s"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("x")
    store = PermissionStore(tmp_path / "p.db")
    asked: list[dict] = []

    async def send(event, payload):
        if event == "agent_permission_request":
            asked.append(payload)
            desk.answer(payload["request_id"], "deny")

    desk = ApprovalDesk(send, lambda *a, **k: None, typed_arm_s=0)
    broker = PermissionBroker(store, desk, lambda *a, **k: None)
    subject = Subject("src/s", "flagged", folder)

    async def choices() -> list[str]:
        with pytest.raises(PermissionDenied):
            await broker.authorize(subject, Access(network=True))
        return asked[-1]["choices"]

    assert "always_allow" not in await choices()
    store.add("src/s", [(VETTED, VETTED_TARGET)], fingerprint(folder))
    assert "always_allow" in await choices()
    (folder / "SKILL.md").write_text("changed")  # an update, or a tampered file
    assert "always_allow" not in await choices()
    store.close()


def test_only_a_flagged_skill_can_be_vetted_and_its_name_must_be_typed(
    tmp_path,
):
    from types import SimpleNamespace

    from brain.skills.manage import StateChangeError, set_vetted
    from brain.skills.permissions import VETTED

    folder = tmp_path / "s"
    folder.mkdir()
    (folder / "SKILL.md").write_text("x")
    store = PermissionStore(tmp_path / "p.db")

    def view(tier) -> Any:  # a stand-in for SkillView
        return SimpleNamespace(
            id="src/s",
            display="s",
            alias=None,
            tier=tier,
            skill=SimpleNamespace(name="s", path=folder),
        )

    with pytest.raises(StateChangeError, match="type the skill's name"):
        set_vetted(store, [view("flagged")], "src/s", vetted=True)
    with pytest.raises(StateChangeError, match="not flagged"):
        set_vetted(
            store, [view("reviewed")], "src/s", vetted=True, confirm_text="s"
        )
    assert store.list("src/s") == []
    set_vetted(store, [view("flagged")], "src/s", vetted=True, confirm_text="S")
    assert [p.tool_name for p in store.list("src/s")] == [VETTED]
    store.add("src/s", [("network", "internet")], "any")  # an "always allow"
    set_vetted(store, [view("flagged")], "src/s", vetted=False)
    assert store.list("src/s") == []  # it goes with the mark
    store.close()
