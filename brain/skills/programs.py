"""Finding the programs a skill's command needs, wherever they are installed.

The sandbox shows a command only the system's folders (`/usr`). A program the
user installed for themselves (nvm, cargo, pipx, `~/.local`, `/opt`, Homebrew)
is somewhere it cannot see, and its interpreter (`node`, `python`) often is too.
So for the first word of a command that the system does not have, this looks it
up as the user's own shell would, works out the few folders and files it needs,
and hands them to the permission broker as a question for the user: "use the
program in this folder, read-only". Nothing is shown until they allow it.

What a skill or a model can say is a program's *name*. Where it is, what is
shown of it and what is refused are decided here and in `sandbox.check_grant`.

Only what the program needs is shown, not the folder it was installed into: the
program's own file; for a script, its package (the folder under `node_modules`
or `site-packages`); for a virtual environment, that environment; and the
program named on the script's first line (`#!/usr/bin/env node`), found the
same way. A program that needs more than that (libraries in its install
folder) fails inside the sandbox, with the system's own message, rather than
being given a whole install tree.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

SYSTEM_PATH = "/usr/bin:/bin"  # what the sandbox searches itself
# Folders where installs put programs, searched even when the daemon was started without them.
COMMON_DIRS = (
    "~/.local/bin",
    "~/.cargo/bin",
    "~/go/bin",
    "~/bin",
    "/usr/local/bin",
    "/usr/local/sbin",
    "/opt/homebrew/bin",
    "/home/linuxbrew/.linuxbrew/bin",
)
# Folders that hold many programs' files: a program's own folder is the one below the last of these.
CONTAINERS = frozenset(
    {
        "bin", "sbin", "lib", "lib32", "lib64", "libexec", "node_modules",
        "site-packages", "dist-packages", "venvs", "versions", "share", "opt",
        "local", "pkg", "packages", "tools", "installs",
    }
)  # fmt: skip
LOGIN_SHELL_TIMEOUT_S = 8.0
LOGIN_PATH_TTL_S = 600.0
MAX_LINK_HOPS = 8
MAX_INTERPRETERS = 3  # a program run by one run by another...
SHELLS = frozenset({"bash", "sh"})
MAX_SHELL_PROGRAMS = 8  # looked for in one shell line
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_BEFORE_A_COMMAND = frozenset(
    {"if", "then", "elif", "else", "fi", "while", "until", "do", "done", "esac", "!", "{", "}", "time", "exec", "command"}
)  # fmt: skip
_SHEBANG_BYTES = 256
_MARK = "DESKMATE_PATH"
_SYSTEM_PREFIXES = ("/usr/", "/bin/", "/sbin/", "/lib/", "/lib32/", "/lib64/")


@dataclass(frozen=True)
class ProgramPlan:
    """What one command's first word needs to run in the sandbox."""

    name: str
    roots: tuple[Path, ...] = ()  # shown read-only, at their own paths
    links: tuple[
        tuple[str, str], ...
    ] = ()  # (target, where) symlinks to recreate
    path_dirs: tuple[str, ...] = ()  # searched for commands, after the system's

    def __bool__(self) -> bool:
        return bool(self.roots or self.links or self.path_dirs)


def login_shell_path(shell: str | None = None) -> str:
    """The PATH the user's own terminal has: their login shell, run once, so
    that what `nvm`, `asdf`, `volta` or their profile add is found. A shell
    that does not answer in time, or prints nothing usable, gives ''."""
    shell = shell or os.environ.get("SHELL") or ""
    if not shell or not os.path.isabs(shell) or not os.access(shell, os.X_OK):
        return ""
    # `-i` reads the file nvm is usually set up in; the markers keep a noisy profile from mattering.
    script = f'printf "%s" "{_MARK}<$PATH>{_MARK}"'
    try:
        done = subprocess.run(
            [shell, "-i", "-l", "-c", script],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=LOGIN_SHELL_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    text = done.stdout
    start = text.rfind(f"{_MARK}<")
    end = text.rfind(f">{_MARK}")
    if start < 0 or end < start:
        return ""
    return text[start + len(_MARK) + 1 : end]


def _is_system(path: Path) -> bool:
    """True if the sandbox already has this file at this path."""
    text = str(path)
    if not text.startswith(_SYSTEM_PREFIXES):
        return False
    try:
        return str(path.resolve()).startswith("/usr/")
    except OSError:
        return False


def _executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def shell_programs(script: str) -> tuple[str, ...]:
    """The names a shell line starts programs by: the first word of each of its
    commands. Not a shell: a name it misses is "command not found" inside the
    sandbox, and a word wrongly taken for one is only ever asked about."""
    found: dict[str, None] = {}
    for line in script.splitlines():
        words = shlex.shlex(line, posix=True, punctuation_chars=True)
        words.whitespace_split = True
        starts = True
        try:
            for word in words:
                if word and all(c in "();&|" for c in word):
                    starts = True
                elif not starts or _ASSIGNMENT.match(word):
                    continue
                elif word not in _BEFORE_A_COMMAND:
                    found.setdefault(word)
                    starts = False
        except ValueError:  # a quote left open
            continue
    return tuple(found)[:MAX_SHELL_PROGRAMS]


def _interpreter(real: Path) -> tuple[str, str] | None:
    """(program, "env" name or "") from a script's first line, if it has one."""
    try:
        with real.open("rb") as f:
            head = f.read(_SHEBANG_BYTES)
    except OSError:
        return None
    if not head.startswith(b"#!"):
        return None
    line = head[2:].split(b"\n", 1)[0].decode("utf-8", "replace").split()
    if not line:
        return None
    program = line[0]
    if Path(program).name != "env":
        return program, ""
    for arg in line[1:]:
        if arg.startswith("-") or "=" in arg:
            continue  # `env -S`, `env VAR=x node`
        return program, arg
    return None


def program_root(real: Path, home: Path) -> Path:
    """The smallest folder or file that is this program's own: its file, or its
    package when it is a script inside one (the folder under `node_modules`)."""
    if real.parent.name in ("bin", "sbin", "libexec"):
        return real
    root = real
    for each in real.parents:
        if each.name in CONTAINERS or each == home or each == Path(each.anchor):
            break
        root = each
    return root if root.is_dir() else real


def environment_of(found: Path) -> Path | None:
    """The virtual environment a program in its `bin` belongs to: it finds its
    libraries from where it is, not from where its link leads."""
    folder = found.parent.parent
    if found.parent.name == "bin" and (folder / "pyvenv.cfg").is_file():
        return folder
    return None


class ProgramFinder:
    """`extra` are folders to search as well (`[skills] program_dirs`);
    `enabled` false finds nothing (`[skills] find_programs`). `login_path` is how
    the user's own PATH is read; it is cached for a few minutes."""

    def __init__(
        self,
        extra: Iterable[str] = (),
        *,
        enabled: bool = True,
        login_path: Callable[[], str] = login_shell_path,
        clock: Callable[[], float] = time.monotonic,
        home: Path | None = None,
    ) -> None:
        self._extra = tuple(extra)
        self._enabled = enabled
        self._login_path = login_path
        self._clock = clock
        self._home = (home or Path.home()).resolve()
        self._cached: tuple[float, list[str]] | None = None

    def search_path(self) -> list[str]:
        now = self._clock()
        if self._cached is None or now - self._cached[0] > LOGIN_PATH_TTL_S:
            seen: dict[str, None] = {}
            for each in (
                *self._extra,
                *self._login_path().split(os.pathsep),
                *os.environ.get("PATH", "").split(os.pathsep),
                *(os.path.expanduser(c) for c in COMMON_DIRS),
            ):
                if each and os.path.isabs(each) and os.path.isdir(each):
                    seen.setdefault(each)
            self._cached = (now, list(seen))
        return self._cached[1]

    def find(self, name: str) -> Path | None:
        if not name or "\0" in name:
            return None
        if "/" in name:
            path = Path(name)
            return path if path.is_absolute() and _executable(path) else None
        for folder in self.search_path():
            candidate = Path(folder) / name
            if _executable(candidate):
                return candidate
        return None

    def has(self, name: str) -> bool:
        """False only when a command named `name` certainly cannot be started.
        A path is left to the run itself: it may be in the skill's folder or
        the task's."""
        if "/" in name:
            return True
        if shutil.which(name, path=SYSTEM_PATH):
            return True
        return self._enabled and self.find(name) is not None

    def plan_command(self, command: Sequence[str]) -> ProgramPlan:
        """What a whole command needs: its first word and, for `bash -c "..."`,
        the programs that line starts."""
        first = self.plan(command[0])
        if Path(command[0]).name not in SHELLS or list(command[1:2]) != ["-c"]:
            return first
        roots, links = dict.fromkeys(first.roots), dict.fromkeys(first.links)
        dirs = dict.fromkeys(first.path_dirs)
        for name in shell_programs(" ".join(command[2:3])):
            plan = self.plan(name)
            roots.update(dict.fromkeys(plan.roots))
            links.update(dict.fromkeys(plan.links))
            dirs.update(dict.fromkeys(plan.path_dirs))
        return ProgramPlan(command[0], tuple(roots), tuple(links), tuple(dirs))

    def plan(self, name: str) -> ProgramPlan:
        """What `name` needs; empty if the sandbox has it already, or it is not
        to be found (the command then fails with the system's own message)."""
        if not self._enabled or "/" in name and not Path(name).is_absolute():
            return ProgramPlan(name)
        if "/" not in name and shutil.which(name, path=SYSTEM_PATH):
            return ProgramPlan(name)
        roots: dict[Path, None] = {}
        links: dict[tuple[str, str], None] = {}
        dirs: dict[str, None] = {}
        self._add(name, roots, links, dirs, depth=0)
        # a link inside a folder that is shown is already there
        inner = [
            r
            for r in roots
            if any(r != o and r.is_relative_to(o) for o in roots)
        ]
        for each in inner:
            del roots[each]
        kept = tuple(
            link
            for link in links
            if not any(Path(link[1]).is_relative_to(r) for r in roots)
        )
        return ProgramPlan(name, tuple(roots), kept, tuple(dirs))

    def _add(
        self,
        name: str,
        roots: dict[Path, None],
        links: dict[tuple[str, str], None],
        dirs: dict[str, None],
        depth: int,
        by_path: bool = False,
    ) -> None:
        found = self.find(name)
        if found is None or depth >= MAX_INTERPRETERS:
            return
        try:
            real = found.resolve(strict=True)
        except OSError:
            return
        if not by_path and str(found.parent) not in SYSTEM_PATH.split(":"):
            dirs.setdefault(
                str(found.parent)
            )  # started by name, so searched for
        if not _is_system(found):
            if (env := environment_of(found)) is not None:
                roots.setdefault(env.resolve())
            else:
                self._show(found, real, roots, links)
        if real != found and not _is_system(real) and environment_of(found):
            roots.setdefault(program_root(real, self._home))
        shebang = _interpreter(real)
        if shebang is None:
            return
        program, env_name = shebang
        if env_name:
            self._add(env_name, roots, links, dirs, depth + 1)
        elif Path(program).is_absolute():
            self._add(program, roots, links, dirs, depth + 1, by_path=True)

    def _show(
        self,
        found: Path,
        real: Path,
        roots: dict[Path, None],
        links: dict[tuple[str, str], None],
    ) -> None:
        """The program's real files, and the links that lead to them from where
        it was found (a command is found by its link's name, and a script finds
        its own package from where it really is)."""
        if not _is_system(real):
            roots.setdefault(program_root(real, self._home))
        here = found
        for _ in range(MAX_LINK_HOPS):
            if not here.is_symlink():
                break
            target = os.readlink(here)
            ahead = Path(os.path.normpath(here.parent / target))
            last = not ahead.is_symlink()
            # where the last link leads must be where the files really are
            links.setdefault(
                (str(real) if last and ahead != real else target, str(here))
            )
            here = ahead
        if here == found and found != real:
            links.setdefault(
                (str(real), str(found))
            )  # reached through a linked folder
