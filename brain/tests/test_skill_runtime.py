"""Where a skill's commands run (brain/skills/runtime.py): which skills may run,
and that every run goes through the broker and the sandbox."""

from __future__ import annotations

from typing import Any, cast

import pytest

from brain.config import Settings
from brain.process import ProcessResult
from brain.skills.approval import ALLOW_ONCE, DENY, ApprovalDesk
from brain.skills.audit import AuditLog
from brain.skills.permissions import (
    Access,
    PermissionDenied,
    PermissionStore,
    TaskGrant,
)
from brain.skills.runtime import SkillNotRunnable, SkillRuntime
from brain.skills.state import SkillStateStore

_SKILL = "---\nname: {name}\ndescription: does {name}\n---\nbody\n"


class Overlay:
    """The overlay and the person at it: answers from a script, else denies."""

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.asked: list[dict] = []
        self.desk = ApprovalDesk(self.send, lambda *a, **k: None, typed_arm_s=0)

    async def send(self, event, payload):
        if event == "agent_permission_request":
            self.asked.append(payload)
            answer = self.answers.pop(0) if self.answers else DENY
            self.desk.answer(payload["request_id"], answer)


class FakeRunner:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def run(self, command, policy, **kw):
        self.calls.append((list(command), policy, kw))
        return ProcessResult(
            returncode=0,
            stdout="ok",
            stderr="",
            timed_out=False,
            stopped="",
            duration_s=0.0,
            stdout_truncated=False,
            stderr_truncated=False,
        )


@pytest.fixture
def made(tmp_path):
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
                }
            },
        }
    )
    skills = settings.skills_dir
    for name in ("mine", "other"):
        folder = skills / name
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(_SKILL.format(name=name))
    states = SkillStateStore(tmp_path / "state.db")
    store = PermissionStore(tmp_path / "state.db")
    overlay = Overlay()
    runtime = SkillRuntime(
        settings,
        lambda: settings,
        states=states,
        permissions=store,
        desk=overlay.desk,
        audit=AuditLog(tmp_path / "audit"),
    )
    runtime.runner = cast(Any, FakeRunner())
    yield runtime, overlay, states, settings
    states.close()
    store.close()


async def test_an_enabled_skill_runs_in_the_sandbox_from_its_own_folder(made):
    runtime, _, _, settings = made
    result = await runtime.run("mine", ["echo", "hi"])
    assert result.stdout == "ok"
    [(command, policy, kw)] = runtime.runner.calls
    assert command == ["echo", "hi"]
    assert not policy.allow_network and not policy.read_paths
    assert kw["skill_dir"] == settings.skills_dir / "mine"


async def test_a_disabled_skill_does_not_run_and_is_not_asked_about(made):
    runtime, overlay, states, _ = made
    states.put(
        "local/mine", enabled=False, pinned=False, alias=None, changed_by="test"
    )
    with pytest.raises(SkillNotRunnable, match="not enabled"):
        await runtime.run("mine", ["echo"], Access(network=True))
    assert overlay.asked == [] and runtime.runner.calls == []


async def test_an_unknown_skill_does_not_run(made):
    runtime, _, _, _ = made
    with pytest.raises(SkillNotRunnable, match="no installed skill"):
        await runtime.run("missing", ["echo"])
    assert runtime.runner.calls == []


async def test_access_the_user_refuses_stops_the_run(made, tmp_path):
    runtime, overlay, _, _ = made
    (tmp_path / "docs").mkdir()
    with pytest.raises(PermissionDenied):
        await runtime.run(
            "mine", ["cat"], Access(read_paths=(tmp_path / "docs",))
        )
    assert len(overlay.asked) == 1 and runtime.runner.calls == []


async def test_access_the_user_allows_reaches_the_sandbox(made, tmp_path):
    runtime, overlay, _, _ = made
    docs = tmp_path / "docs"
    docs.mkdir()
    overlay.answers.append(ALLOW_ONCE)
    await runtime.run("mine", ["cat"], Access(read_paths=(docs,)))
    [(_, policy, _)] = runtime.runner.calls
    assert policy.read_paths == (docs.resolve(),)


async def test_what_the_request_already_allowed_is_not_asked_again(
    made, tmp_path
):
    runtime, overlay, _, _ = made
    docs = tmp_path / "docs"
    docs.mkdir()
    grant = TaskGrant(read_paths=(docs.resolve(),))
    await runtime.run("mine", ["cat"], Access(read_paths=(docs,)), grant)
    assert overlay.asked == []
    assert runtime.runner.calls[0][1].read_paths == (docs.resolve(),)


async def test_the_deployment_and_the_code_can_never_be_granted(made):
    runtime, overlay, _, settings = made
    with pytest.raises(PermissionDenied):
        await runtime.run(
            "mine", ["ls"], Access(read_paths=(settings.deploy_dir,))
        )
    assert overlay.asked == [] and runtime.runner.calls == []


def test_a_changed_setting_applies_to_the_next_run(made):
    runtime, _, _, settings = made
    real = SkillRuntime(
        settings,
        lambda: settings,
        states=runtime._states,
        permissions=runtime.broker._store,
        desk=runtime.broker._desk,
        audit=runtime.audit,
    )
    assert real.runner._trace_level("mine") == "full"
    settings.skills.file_audit_by_skill["mine"] = "off"
    assert real.runner._trace_level("mine") == "off"


async def test_only_the_values_set_for_a_skill_reach_that_skills_commands(made):
    from brain.skills.skill_env import SkillEnvStore

    runtime, _, _, settings = made
    env = SkillEnvStore(settings.skill_env_path)
    mine = runtime.subject("mine").skill_id
    other = runtime.subject("other").skill_id
    env.set(mine, "FIRECRAWL_API_URL", "http://localhost:3002")
    env.set(other, "OTHER_API_KEY", "secret")
    runtime._skill_env = env
    await runtime.run("mine", ["echo"])
    _, policy, _ = runtime.runner.calls[-1]
    assert dict(policy.env) == {"FIRECRAWL_API_URL": "http://localhost:3002"}
    await runtime.run("other", ["echo"])
    assert dict(runtime.runner.calls[-1][1].env) == {"OTHER_API_KEY": "secret"}


def test_what_counts_as_another_device_on_the_users_network():
    from brain.skills.runtime import on_local_network

    for host in (
        "firecrawl.lan",
        "nas.local",
        "192.168.0.4",
        "10.1.2.3",
        "box",
    ):
        assert on_local_network(host), host
    for host in (
        "example.com",
        "api.firecrawl.dev",
        "8.8.8.8",
        "127.0.0.1",
        "localhost",
    ):
        assert not on_local_network(host), host


def test_a_skill_whose_saved_address_is_on_the_local_network_says_so(
    made, tmp_path
):
    from brain.skills.skill_env import SkillEnvStore

    runtime, *_ = made
    store = SkillEnvStore(tmp_path / "env.json")
    runtime._skill_env = store
    store.set("local/mine", "SERVICE_URL", "http://firecrawl.lan:3002")
    store.set("local/mine", "OTHER_URL", "https://api.example.com")
    store.set("local/mine", "API_KEY", "http://secret.lan")
    assert runtime.local_hosts("local/mine") == ["firecrawl.lan"]
    assert runtime.local_hosts("local/other") == []
