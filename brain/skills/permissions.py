"""Who may be given what (docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md,
"Permission Pre-Approval Flow" and "Network approval").

A run starts with nothing. `PermissionBroker.authorize` turns what it asks for
into the `SandboxPolicy` it gets, or raises. Each item is allowed by the first
of:

  1. the user's own advance approval for this task (`TaskGrant`);
  2. an earlier "always allow" for this skill, as long as the skill's files have
     not changed since;
  3. for internet access only: the companion itself, when the skill is the
     user's own or bundled and the run asks for no files (nothing to send out);
  4. the user, asked now.

Access to the local network is a separate question that only the user answers.
Anything denied refuses the whole run. What the sandbox never grants
(`sandbox.check_grant`) is refused without asking.

The rules are fixed: no model call takes part. Commands reach it through
brain/skills/runtime.py.

Approval in advance is read from the user's request by brain/skills/advance.py
(`grant_for_request`).
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
import threading
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from brain.messages import interface_language, message, ui
from brain.skills import advance
from brain.skills.approval import (
    ALLOW_ONCE,
    ALWAYS_ALLOW,
    DENY,
    ApprovalDesk,
    Question,
    Record,
)
from brain.skills.sandbox import (
    SandboxPolicy,
    SandboxPolicyError,
    check_grant,
)

READ = "filesystem_read"
WRITE = "filesystem_write"
NETWORK = "network"
PROGRAM = "program"
# Not a thing a run may touch: the user's own mark that they reviewed a skill's files, which lets a flagged
# skill be offered "Always allow". Stored like an answer, so it lapses when any file changes.
VETTED = "vetted"
VETTED_TARGET = "always_allow"
# Not something a run may touch either: a program the user said a task's step need not be asked about
# (brain/skills/step_programs.py). It is about the program, whichever skill uses it, so it is stored
# under no skill's name and no skill's files.
STEP_PROGRAM = "step_program"
# A file the companion wrote in its own folder, to be run: target is its path there, and the files it
# was approved for are its hash (brain/idle/home.py). Only ever asked about an idle run.
RUN_FILE = "run_file"
ANY_SKILL = "*"
INTERNET = "internet"
LOCAL = "local"
TRUSTED_TIERS = ("local", "bundled")
_CHUNK = 1 << 20


class PermissionDenied(PermissionError):
    """The run was not given what it asked for."""


@dataclass(frozen=True)
class Access:
    """What one run asks for: a request, never a grant."""

    network: bool = False  # the internet
    local_network: bool = False  # other devices here too
    read_paths: tuple[str | Path, ...] = ()
    write_paths: tuple[str | Path, ...] = ()
    # The program the command starts, when it lives outside the system's folders (brain/skills/programs.py):
    # worked out by the runtime from a command's name, never taken from a skill or a model.
    program_roots: tuple[Path, ...] = ()
    program_links: tuple[tuple[str, str], ...] = ()
    path_dirs: tuple[str, ...] = ()


@dataclass(frozen=True)
class TaskGrant:
    """What the user approved along with one request, for that task only. Make
    it with `PermissionBroker.approve_in_advance`, from the user's own words."""

    network: bool = False
    local_network: bool = False
    read_paths: tuple[Path, ...] = ()
    write_paths: tuple[Path, ...] = ()


@dataclass(frozen=True)
class Subject:
    """The skill that is asking."""

    skill_id: str  # "<source>/<name>"
    tier: str
    directory: Path
    # docs/ADR_WINDOWS_PORT.md §2.5, phase 9: set by runtime.py's own
    # subject() from needs_linux.classify(), never computed here -- this
    # module has no view of a skill's instructions or files, only that a
    # run asking about one may need to route to WSL2 instead of the native
    # sandbox. False everywhere off Windows (classify() still runs, but
    # nothing downstream reads this field there).
    needs_linux: bool = False


@dataclass(frozen=True)
class StoredPermission:
    skill_id: str
    tool_name: str
    target: str
    fingerprint: str
    created_at: float


def fingerprint(directory: Path) -> str:
    """A digest of everything in a skill's folder, so that an approval does not
    carry over to files the user never approved."""
    root = Path(directory)
    digest = hashlib.sha256()

    def part(data: bytes) -> None:
        digest.update(len(data).to_bytes(8, "big") + data)

    for folder, folders, files in os.walk(root, onerror=_raise):
        folders.sort()
        links = [f for f in folders if os.path.islink(os.path.join(folder, f))]
        for name in sorted([*files, *links]):
            path = Path(folder) / name
            part(os.fsencode(path.relative_to(root)))
            if path.is_symlink():
                part(b"link")
                part(os.fsencode(os.readlink(path)))
                continue
            if not path.is_file():
                raise PermissionDenied(f"{path} is not an ordinary file")
            content = hashlib.sha256()
            with path.open("rb") as f:
                while chunk := f.read(_CHUNK):
                    content.update(chunk)
            part(b"x" if os.access(path, os.X_OK) else b"-")
            part(content.digest())
    return digest.hexdigest()


def _raise(error: OSError) -> None:
    raise error


_SCHEMA = """
CREATE TABLE IF NOT EXISTS skill_permissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    target_pattern TEXT NOT NULL,
    decision TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(skill_id, tool_name, target_pattern)
);
"""


class PermissionStore:
    """The "always allow" answers (`skill_permissions` in state.db). A path's
    pattern is the folder or file itself, and covers what is inside it."""

    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            db_path, check_same_thread=False, timeout=5.0
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._lock = threading.Lock()
        with self._lock, self._conn:
            self._conn.executescript(_SCHEMA)

    def add(
        self,
        skill_id: str,
        items: Iterable[tuple[str, str]],
        fingerprint: str,
    ) -> None:
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT INTO skill_permissions(skill_id, tool_name, target_pattern, decision, fingerprint, created_at)"
                " VALUES (?,?,?,?,?,?) ON CONFLICT(skill_id, tool_name, target_pattern) DO UPDATE SET"
                " fingerprint=excluded.fingerprint, created_at=excluded.created_at",
                [
                    (
                        skill_id,
                        tool,
                        target,
                        ALWAYS_ALLOW,
                        fingerprint,
                        time.time(),
                    )
                    for tool, target in items
                ],
            )

    def list(self, skill_id: str | None = None) -> list[StoredPermission]:
        query = "SELECT * FROM skill_permissions"
        args: tuple[str, ...] = ()
        if skill_id is not None:
            query, args = query + " WHERE skill_id = ?", (skill_id,)
        with self._lock:
            rows = self._conn.execute(
                query + " ORDER BY skill_id, tool_name, target_pattern", args
            ).fetchall()
        return [
            StoredPermission(
                r["skill_id"],
                r["tool_name"],
                r["target_pattern"],
                r["fingerprint"],
                r["created_at"],
            )
            for r in rows
        ]

    def revoke(
        self,
        skill_id: str | None = None,
        *,
        tool: str | None = None,
        target: str | None = None,
    ) -> int:
        """Forgets "always allow" answers: those of one skill, or of every skill
        if none is named, narrowed to one kind or one target if given. Returns
        how many there were."""
        with self._lock, self._conn:
            return self._conn.execute(
                "DELETE FROM skill_permissions WHERE"
                " (?1 IS NULL OR skill_id = ?1)"
                " AND (?2 IS NULL OR tool_name = ?2)"
                " AND (?3 IS NULL OR target_pattern = ?3)",
                (skill_id, tool, target),
            ).rowcount

    def close(self) -> None:
        self._conn.close()


def describe_stored(store: PermissionStore, skills_dir: Path) -> list[dict]:
    """Every "always allow" for showing to the user: what it allows in words, and
    `in_force`, false once the skill's files changed or the skill is gone."""
    root = Path(skills_dir)
    versions: dict[str, str | None] = {}

    def version(skill_id: str) -> str | None:
        if skill_id == ANY_SKILL:
            return ""  # tied to no files: always in force
        if skill_id not in versions:
            folder = (root / skill_id).resolve()
            try:
                inside = folder.is_relative_to(root.resolve())
                versions[skill_id] = (
                    fingerprint(folder) if inside and folder.is_dir() else None
                )
            except OSError:
                versions[skill_id] = None
        return versions[skill_id]

    return [
        {
            "skill_id": p.skill_id,
            "tool_name": p.tool_name,
            "target": p.target,
            "description": describe(p.tool_name, p.target),
            "created_at": p.created_at,
            "in_force": version(p.skill_id) == p.fingerprint,
        }
        for p in store.list()
    ]


def _covers(tool: str, target: str, allowed: Iterable[tuple[str, str]]) -> bool:
    for other_tool, other in allowed:
        if tool == NETWORK:
            if (tool, target) == (other_tool, other):
                return True
        # being allowed to change something includes reading it
        elif (
            other_tool == tool or (tool, other_tool) == (READ, WRITE)
        ) and Path(target).is_relative_to(other):
            return True
    return False


covers = _covers  # public name, for brain/idle/


def describe(tool: str, target: str, language: str = "en") -> str:
    """One permission in words, as the user is shown it. English unless asked:
    a refusal is also read by the model and listed on the status page."""

    def say(key: str, **values: str) -> str:
        return message(language, f"ask.may.{key}", **values)

    if tool == NETWORK:
        return say("local_network" if target == LOCAL else "internet")
    if tool == VETTED:
        return say("vetted")
    if tool == STEP_PROGRAM:
        return say("step_program", program=target)
    if tool == RUN_FILE:
        return say("run_file", path=target)
    if tool == PROGRAM:
        kind = "use_folder" if os.path.isdir(target) else "use_program"
        return say(kind, path=target)
    verb = "change" if tool == WRITE else "read"
    what = "folder" if os.path.isdir(target) else "file"
    return say(f"{verb}_{what}", path=target)


def _items(access: Access | TaskGrant) -> list[tuple[str, str]]:
    items = [(WRITE, str(p)) for p in access.write_paths]
    items += [(READ, str(p)) for p in access.read_paths]
    items += [(PROGRAM, str(p)) for p in getattr(access, "program_roots", ())]
    if access.network:
        items.append((NETWORK, INTERNET))
    if access.local_network:
        items.append((NETWORK, LOCAL))
    return items


class PermissionBroker:
    """`protected` are the paths nothing may be granted (the runner's own list);
    `record(event, **fields)` is the audit log, and a failure to write it
    refuses the run."""

    def __init__(
        self,
        store: PermissionStore,
        desk: ApprovalDesk,
        record: Record,
        *,
        protected: Iterable[Path] = (),
    ) -> None:
        self._store = store
        self._desk = desk
        self._record = record
        self._protected = tuple(protected)

    def _real(
        self,
        skill_id: str,
        paths: Sequence[str | Path],
        *,
        program: bool = False,
    ) -> tuple[Path, ...]:
        try:
            return tuple(
                dict.fromkeys(
                    check_grant(p, self._protected, program=program)
                    for p in paths
                )
            )
        except SandboxPolicyError as exc:
            self._record("permission.refused", skill=skill_id, reason=str(exc))
            raise PermissionDenied(str(exc)) from exc

    async def approve_in_advance(
        self,
        asked: Access,
        *,
        spoken: bool,
        typed_counts_as_approved: bool,
    ) -> TaskGrant:
        """What the user said a task may use, as the companion understood it.
        `spoken` is how the request arrived, known from the channel it came in
        on. The user confirms with a click what was understood, unless it was
        typed and `[skills] typed_counts_as_approved` is set. Only ever call
        this with what the user's own request says: never with text from a
        skill, a file, a web page, a tool result or a model's own wish."""
        local = asked.local_network
        grant = TaskGrant(
            network=asked.network or local,
            local_network=local,
            read_paths=self._real("(task)", asked.read_paths),
            write_paths=self._real("(task)", asked.write_paths),
        )
        items = _items(grant)
        if not items:
            return grant
        if typed_counts_as_approved and not spoken:
            self._record(
                "permission.granted_in_advance", items=items, how="typed"
            )
            return grant
        answer = await self._desk.ask(
            Question(
                kind="task",
                skill="",
                title=ui("ask.task.title"),
                lines=(
                    *(describe(*item, interface_language()) for item in items),
                    *(() if grant.network else (ui("ask.task.no_network"),)),
                    ui("ask.task.only"),
                ),
            )
        )
        if not answer.allowed:
            raise PermissionDenied("the user did not approve the access")
        self._record(
            "permission.granted_in_advance", items=items, how="confirmed"
        )
        return grant

    async def grant_for_request(
        self, text: str, *, spoken: bool, typed_counts_as_approved: bool
    ) -> TaskGrant:
        """What the user's own request allows its task to use, confirmed with
        them as `approve_in_advance` requires. Empty if it allows nothing. A
        folder that cannot be granted is left out, not a reason to refuse the
        task: it is asked about, and refused, if the task reaches for it."""
        read = advance.read_request(text)

        def grantable(paths: Iterable[str]) -> tuple[Path, ...]:
            found = []
            for path in paths:
                try:
                    found.append(check_grant(Path(path), self._protected))
                except SandboxPolicyError as exc:
                    self._record(
                        "permission.refused", skill="(task)", reason=str(exc)
                    )
            return tuple(found)

        return await self.approve_in_advance(
            Access(
                network=read.network,
                local_network=read.local_network,
                read_paths=grantable(read.read_paths),
                write_paths=grantable(read.write_paths),
            ),
            spoken=spoken,
            typed_counts_as_approved=typed_counts_as_approved,
        )

    def steps_allowed(self, skill_id: str, programs: Sequence[str]) -> bool:
        """Whether the user said each of these needs no question. `skill_id`
        is only who is asking, for the record."""
        saved = {
            p.target
            for p in self._store.list(ANY_SKILL)
            if p.tool_name == STEP_PROGRAM
        }
        if not programs or not set(programs) <= saved:
            return False
        self._record(
            "permission.used_stored",
            skill=skill_id,
            items=[(STEP_PROGRAM, name) for name in programs],
        )
        return True

    def allow_steps(self, skill_id: str, programs: Sequence[str]) -> None:
        """The user chose "Always allow" on a step question. Never call this
        with anything but such an answer."""
        items = [(STEP_PROGRAM, name) for name in programs]
        self._store.add(ANY_SKILL, items, "")
        self._record("permission.stored", skill=skill_id, items=items)

    async def authorize(
        self,
        subject: Subject,
        access: Access,
        task: TaskGrant | None = None,
    ) -> SandboxPolicy:
        local = access.local_network
        read_paths = self._real(subject.skill_id, access.read_paths)
        write_paths = self._real(subject.skill_id, access.write_paths)
        program_roots = self._real(
            subject.skill_id, access.program_roots, program=True
        )
        wanted = Access(
            network=access.network or local,
            local_network=local,
            read_paths=read_paths,
            write_paths=write_paths,
            program_roots=program_roots,
            program_links=access.program_links,
            path_dirs=access.path_dirs,
        )
        needed = _items(wanted)
        if needed:
            await self._allow(subject, needed, task)
        return SandboxPolicy(
            read_paths=read_paths,
            write_paths=write_paths,
            allow_network=wanted.network,
            allow_local_network=wanted.local_network,
            resolved=True,
            tool_roots=program_roots,
            tool_links=wanted.program_links,
            path_dirs=wanted.path_dirs,
        )

    async def _allow(
        self,
        subject: Subject,
        needed: list[tuple[str, str]],
        task: TaskGrant | None,
    ) -> None:
        skill = subject.skill_id
        try:
            version = await asyncio.to_thread(fingerprint, subject.directory)
        except OSError as exc:
            raise PermissionDenied(f"cannot read the skill: {exc}") from exc

        def settle(event: str, covered: list[tuple[str, str]]) -> None:
            if covered:
                self._record(event, skill=skill, items=covered)
            needed[:] = [i for i in needed if i not in covered]

        asks_for_files = any(tool != NETWORK for tool, _ in needed)
        if task is not None:
            granted = _items(task)
            settle(
                "permission.used_task_grant",
                [i for i in needed if _covers(*i, granted)],
            )
        stored = self._store.list(skill)
        vetted = any(
            p.tool_name == VETTED and p.fingerprint == version for p in stored
        )
        current = [
            (p.tool_name, p.target) for p in stored if p.fingerprint == version
        ]
        if len(current) < len(stored):
            self._record("permission.outdated", skill=skill)
        settle(
            "permission.used_stored",
            [i for i in needed if _covers(*i, current)],
        )
        if subject.tier in TRUSTED_TIERS and not asks_for_files:
            settle(
                "permission.granted_by_companion",
                [i for i in needed if i == (NETWORK, INTERNET)],
            )
        questions = [
            [i for i in needed if i != (NETWORK, LOCAL)],
            [i for i in needed if i == (NETWORK, LOCAL)],
        ]
        for items in filter(None, questions):
            choices = [ALLOW_ONCE, DENY]
            if subject.tier != "flagged" or vetted:
                choices.insert(1, ALWAYS_ALLOW)
            answer = await self._desk.ask(
                Question(
                    kind="access",
                    skill=skill,
                    title=ui("ask.access.title", skill=skill),
                    lines=tuple(
                        describe(*item, interface_language()) for item in items
                    ),
                    choices=tuple(choices),
                    items=tuple(items),
                    version=version,
                )
            )
            if not answer.allowed:
                raise PermissionDenied(
                    f"{skill} was not allowed to: "
                    + "; ".join(describe(*item) for item in items)
                )
            if answer.decision == ALWAYS_ALLOW:
                self._store.add(skill, items, version)
                self._record("permission.stored", skill=skill, items=items)
        # what was approved must be what runs
        if await asyncio.to_thread(fingerprint, subject.directory) != version:
            self._record(
                "permission.refused",
                skill=skill,
                reason="the skill changed while waiting",
            )
            raise PermissionDenied(
                f"{skill} changed while waiting for approval"
            )
