"""Where a skill's commands run (docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md, §4).

One object holds what every run shares: the permission broker, the resource
governor, the sandbox runner and the audit log. Whatever starts a skill's
commands (the agent runtime of Phase 2, a script skill, a test) goes through
`SkillRuntime.run`, so none of them can run something without the same
questions, limits and records.

A run needs three things, in this order: the skill is installed and enabled;
the broker says what it may touch (asking the user if it must); the sandbox
runs the command with exactly that. A disabled skill, an unknown or ambiguous
name, and a skill with no folder all stop here, before anything is asked.
"""

from __future__ import annotations

import asyncio
import dataclasses
import ipaddress
from collections.abc import Callable, Sequence
from pathlib import Path
from urllib.parse import urlsplit

import brain
from brain.config import Settings
from brain.process import MAX_OUTPUT_BYTES, ProcessResult
from brain.skills.agentskills import discover
from brain.skills.approval import ApprovalDesk
from brain.skills.audit import AuditLog
from brain.skills.limits import ResourceGovernor
from brain.skills.manage import (
    SkillView,
    StateChangeError,
    build_views,
    resolve,
)
from brain.skills.needs import is_secret
from brain.skills.permissions import (
    Access,
    PermissionBroker,
    PermissionStore,
    Subject,
    TaskGrant,
)
from brain.skills.programs import ProgramFinder
from brain.skills.sandbox import (
    DEFAULT_TIMEOUT_S,
    SandboxPolicyError,
    SandboxRunner,
    check_grant,
)
from brain.skills.skill_env import SkillEnvStore
from brain.skills.state import SkillStateStore


def _host_of(value: str) -> str | None:
    text = value.strip()
    try:
        return urlsplit(text if "//" in text else f"//{text}").hostname
    except ValueError:
        return None


def on_local_network(host: str) -> bool:
    """True for a name or address that is another device on the user's own
    network (a private address, or a `.lan`, `.local` or one-word name), not
    this machine and not the internet."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        name = host.rstrip(".").lower()
        return (
            "." not in name
            and name != "localhost"
            or name.endswith(
                (
                    ".lan",
                    ".local",
                    ".internal",
                    ".home.arpa",
                    ".home",
                    ".localdomain",
                )
            )
        )
    return address.is_private and not address.is_loopback


class SkillNotRunnable(PermissionError):
    """The skill may not run, and why."""


def protected_paths(settings: Settings) -> tuple[Path, ...]:
    """What no run may be given, nor anything inside or around it: the
    deployment (state, keys, logs, the skills themselves) and the code."""
    return (settings.deploy_dir, Path(brain.__file__).resolve().parent.parent)


class SkillRuntime:
    """`settings` are those at start-up; `get_settings` is asked on every run,
    so a changed `[skills]` section applies to the next one. `record(event, **fields)` is the audit log.
    """

    def __init__(
        self,
        settings: Settings,
        get_settings: Callable[[], Settings],
        *,
        states: SkillStateStore,
        permissions: PermissionStore,
        desk: ApprovalDesk,
        audit: AuditLog,
        skill_env: SkillEnvStore | None = None,
    ) -> None:
        self._skill_env = skill_env
        self.programs = ProgramFinder(
            settings.skills.program_dirs, enabled=settings.skills.find_programs
        )
        self._settings = get_settings
        self._states = states
        self.audit = audit
        self.governor = ResourceGovernor(approve_excess=desk.approve_excess)
        self.runner = SandboxRunner(
            settings.skills.max_script_workers,
            governor=self.governor,
            audit=audit,
            protected=protected_paths(settings),
            trace_level=lambda skill: self._settings().skills.file_audit_for(
                skill
            ),
        )
        self.broker = PermissionBroker(
            permissions,
            desk,
            lambda event, **fields: audit.write(event, **fields),
            protected=(*protected_paths(settings), audit.directory),
        )

    def local_hosts(self, skill_id: str) -> list[str]:
        """The devices on the user's own network that the skill's saved
        addresses (not its secrets) point at, so that whoever runs it knows to
        ask for the local network."""
        if self._skill_env is None:
            return []
        found: dict[str, None] = {}
        for name, value in self._skill_env.values(skill_id).items():
            if is_secret(name):
                continue
            host = _host_of(value)
            if host and on_local_network(host):
                found.setdefault(host)
        return list(found)

    def has_program(self, name: str) -> bool:
        """Whether a command starting with `name` could be started here."""
        return self.programs.has(name)

    async def steps_allowed(self, ref: str, programs: Sequence[str]) -> bool:
        return self.broker.steps_allowed(self.subject(ref).skill_id, programs)

    async def allow_steps(self, ref: str, programs: Sequence[str]) -> None:
        self.broker.allow_steps(self.subject(ref).skill_id, programs)

    def grantable(self, path: str) -> bool:
        """True if the user could be asked to let a run see `path`."""
        try:
            check_grant(path, self.runner.protected)
        except SandboxPolicyError:
            return False
        return True

    def views(self) -> list[SkillView]:
        root = self._settings().skills_dir
        skills, _rejected = discover(root)
        return build_views(root, skills, self._states.all())

    def subject(self, ref: str) -> Subject:
        """The skill named `ref` (`source/name`, an alias or a bare name),
        provided it is installed and enabled."""
        try:
            view = resolve(self.views(), ref)
        except StateChangeError as exc:
            raise SkillNotRunnable(str(exc)) from exc
        if not view.enabled:
            raise SkillNotRunnable(f"{view.id} is not enabled")
        if view.skill.path is None:
            raise SkillNotRunnable(f"{view.id} has no folder to run from")
        return Subject(view.id, view.tier, view.skill.path)

    async def run(
        self,
        ref: str,
        command: Sequence[str],
        access: Access | None = None,
        task: TaskGrant | None = None,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_output_bytes: int = MAX_OUTPUT_BYTES,
        scratch: Path | None = None,
        outputs: Path | None = None,
    ) -> ProcessResult:
        """Runs `command` for the skill, inside its sandbox, with what the user
        allows of `access` (their own request's grant, `task`, counts). Raises
        SkillNotRunnable or PermissionDenied (a PermissionError either way)
        when it may not run; a command that fails is in the result."""
        subject = self.subject(ref)
        access = access or Access()
        if self._settings().skills.find_programs and command:
            plan = await asyncio.to_thread(self.programs.plan_command, command)
            if plan:
                access = dataclasses.replace(
                    access,
                    program_roots=plan.roots,
                    program_links=plan.links,
                    path_dirs=plan.path_dirs,
                )
        policy = await self.broker.authorize(subject, access, task)
        if scratch or outputs:
            policy = dataclasses.replace(
                policy, scratch=scratch, outputs=outputs
            )
        if self._skill_env is not None:
            # Only what the person set for this skill, added to a minimal environment.
            given = await asyncio.to_thread(
                self._skill_env.values, subject.skill_id
            )
            if given:
                policy = dataclasses.replace(
                    policy, env={**policy.env, **given}
                )
        return await self.runner.run(
            command,
            policy,
            skill_dir=subject.directory,
            timeout_s=timeout_s,
            max_output_bytes=max_output_bytes,
        )
