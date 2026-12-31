"""Records the files a sandboxed run touches and the programs it starts, for the
audit log (docs/SPEC_BRAIN.md, "Skill audit log").

`strace` runs outside the sandbox, around `bwrap`, so the skill cannot see or
signal it, and writes to a named pipe that is read here as the run goes. Only
what happens from the start of the skill's command is recorded, not bwrap
setting the sandbox up. brain/skills/seccomp.py closes the ways around it.

How much is kept is the run's level:

  full     every distinct file opened, looked at or changed and every program
           started, the system's own libraries included
  reduced  everything changed and every program, and the files opened; but only
           counted: looking at a file that is there (stat and the like), and
           successful or not-found reads and lookups under the system directories
  off      nothing is traced (the caller does not use this module)

Each distinct access is recorded once per run; repeats are counted. A run whose
activity cannot be recorded is stopped.

Linux names most files in full, or beside the directory they are relative to.
A few older calls give only a relative name: it is completed with the directory
that process was last seen in and marked `cwd_assumed`, or left as it is and
marked `relative` if it was never seen in one. (Following every new process
exactly, `--decode-pids=pidns`, cost over 100 ms per program started.)

Never recorded: file contents and environment variables.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import posixpath
import re
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, Self

from brain.constants import KILOBYTE, MEGABYTE

STRACE_MISSING = (
    "'strace' is required to audit what sandboxed skills do. "
    "Install 'strace' via your system package manager."
)
MAX_READS = 20_000  # distinct records per run, counted apart from everything
MAX_CHANGES = 20_000  # else, so that a flood of reads cannot crowd out a change
MAX_LINE_BYTES = 16 * MEGABYTE
_CHUNK = 64 * KILOBYTE
SYSTEM_DIRS = (
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib32",
    "/lib64",
    "/proc",
    "/sys",
    "/dev",
)

# system call -> (what it does, index of the path's directory fd or None, path index)
_CHANGES: dict[str, tuple[str, int | None, int]] = {
    "unlink": ("delete", None, 0),
    "unlinkat": ("delete", 0, 1),
    "rmdir": ("rmdir", None, 0),
    "mkdir": ("mkdir", None, 0),
    "mkdirat": ("mkdir", 0, 1),
    "mknod": ("mknod", None, 0),
    "mknodat": ("mknod", 0, 1),
    "truncate": ("truncate", None, 0),
    "chmod": ("chmod", None, 0),
    "fchmodat": ("chmod", 0, 1),
    "fchmodat2": ("chmod", 0, 1),
    "chown": ("chown", None, 0),
    "lchown": ("chown", None, 0),
    "fchownat": ("chown", 0, 1),
    "setxattr": ("setxattr", None, 0),
    "lsetxattr": ("setxattr", None, 0),
    "removexattr": ("removexattr", None, 0),
    "lremovexattr": ("removexattr", None, 0),
    "utime": ("touch", None, 0),
    "utimes": ("touch", None, 0),
    "utimensat": ("touch", 0, 1),
    "futimesat": ("touch", 0, 1),
}
# looking at a file without opening it -> (index of the directory fd or None, path index)
_LOOKUPS: dict[str, tuple[int | None, int]] = {
    "stat": (None, 0),
    "lstat": (None, 0),
    "newfstatat": (0, 1),
    "statx": (0, 1),
    "access": (None, 0),
    "faccessat": (0, 1),
    "faccessat2": (0, 1),
    "readlink": (None, 0),
    "readlinkat": (0, 1),
}
# the same, naming the file by an open descriptor
_FD_CHANGES = {
    "fchmod": "chmod",
    "fchown": "chown",
    "fsetxattr": "setxattr",
    "fremovexattr": "removexattr",
}
# system call -> (what it does, (dir fd, path) of the source, (dir fd, path) of the result)
_PAIRS = {
    "rename": ("rename", (None, 0), (None, 1)),
    "renameat": ("rename", (0, 1), (2, 3)),
    "renameat2": ("rename", (0, 1), (2, 3)),
    "link": ("link", (None, 0), (None, 1)),
    "linkat": ("link", (0, 1), (2, 3)),
}
_OTHERS = (
    "open", "openat", "openat2", "creat", "execve", "execveat", "symlink",
    "symlinkat", "chdir", "fchdir", "connect", "bind",
)  # fmt: skip
TRACED = tuple(sorted({*_CHANGES, *_FD_CHANGES, *_LOOKUPS, *_PAIRS, *_OTHERS}))

_LINE = re.compile(r"^(\d+)\s+(.*)$", re.DOTALL)
_RESUMED = re.compile(r"^<\.\.\. \w+ resumed>\s?(.*)$", re.DOTALL)
_RESULT = re.compile(
    r"^\s*=\s*(-?\d+|-?0x[0-9a-f]+|\?)"
    r"(?:<(?P<path>[^>]*)>(?:\(deleted\))?)?"
    r"(?:\s+(?P<error>E[A-Z0-9_]+))?"
)
_UNFINISHED = " <unfinished ...>"
_ESCAPE = re.compile(rb"\\([0-7]{1,3}|x[0-9a-fA-F]{2}|.)", re.DOTALL)
_ESCAPES = {
    b"n": b"\n",
    b"t": b"\t",
    b"r": b"\r",
    b"f": b"\f",
    b"v": b"\v",
}
_UNIX = re.compile(r'sa_family=AF_UNIX, sun_path=(@?)("(?:[^"\\]|\\.)*")')


def unescape(text: str) -> str:
    """strace's C-style escaping, undone."""

    def one(m: re.Match[bytes]) -> bytes:
        code = m.group(1)
        if code[:1] == b"x" and len(code) == 3:
            return bytes([int(code[1:], 16)])
        if code[:1].isdigit():
            return bytes([int(code, 8) & 0xFF])
        return _ESCAPES.get(code, code)

    return _ESCAPE.sub(one, text.encode()).decode(errors="replace")


def split_args(text: str) -> tuple[list[str], str]:
    """Splits `a, "b, c", {d, e}) = 0` at its top-level commas; returns the
    arguments and whatever follows the closing bracket."""
    args: list[str] = []
    depth, start, i = 0, 0, 0
    quoted = annotated = False
    while i < len(text):
        c = text[i]
        if quoted:
            if c == "\\":
                i += 1
            elif c == '"':
                quoted = False
        elif annotated:
            annotated = c != ">"
        elif c == '"':
            quoted = True
        elif (
            c == "<" and i and text[i - 1].isalnum()
        ):  # 3<path>, AT_FDCWD<path>
            annotated = True
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:
                args.append(text[start:i].strip())
                return [a for a in args if a], text[i + 1 :]
            depth -= 1
        elif c == "," and depth == 0:
            args.append(text[start:i].strip())
            start = i + 1
        i += 1
    raise ValueError("unterminated arguments")


def string(arg: str) -> str:
    if not arg.startswith('"'):
        raise ValueError(f"not a string: {arg[:40]!r}")
    return unescape(arg[1 : arg.rindex('"')])


def annotation(arg: str) -> str | None:
    """The path strace put beside a file descriptor."""
    start = arg.find("<")
    if start < 0:
        return None
    return unescape(arg[start + 1 : arg.rindex(">")])


def _under_system(path: str) -> bool:
    return any(path == d or path.startswith(d + "/") for d in SYSTEM_DIRS)


class Interpreter:
    """Turns strace's lines into audit records. `record(event, fields)`."""

    def __init__(
        self, level: str, record: Callable[[str, dict[str, Any]], None]
    ) -> None:
        self.level = level
        self._record = record
        self.started = False  # the skill's command has been reached
        self._root: str | None = None  # bwrap itself
        self._setup: set[str] = set()  # processes that only set the sandbox up
        self._cwd: dict[str, str] = {}  # where each process was last seen
        self._pending: dict[str, str] = {}
        self._seen: set[tuple] = set()
        self._reads = self._changes = 0
        self.repeats = self.skipped = self.dropped = self.unparsed = 0

    def summary(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "recorded": self._reads + self._changes,
            "repeats": self.repeats,
            "skipped": self.skipped,
            "not_recorded": self.dropped,
            "unparsed_lines": self.unparsed,
        }

    def line(self, line: str) -> None:
        matched = _LINE.match(line)
        if matched is None:
            return
        pid, rest = matched.groups()
        if rest.startswith(("+++", "---")):
            return
        if rest.endswith(_UNFINISHED):
            self._pending[pid] = rest.removesuffix(_UNFINISHED)
            return
        if resumed := _RESUMED.match(rest):
            head = self._pending.pop(pid, None)
            if head is None:
                self._bad(pid)
                return
            rest = head + resumed.group(1)
        name, opened, tail = rest.partition("(")
        if not opened or name not in TRACED:
            self._bad(pid)
            return
        try:
            args, after = split_args(tail)
            result = _RESULT.match(after)
            if result is None:
                raise ValueError("no result")
            self._call(pid, name, args, result)
        except (ValueError, IndexError):
            self._bad(pid)

    def _bad(self, pid: str) -> None:
        if self.started and pid not in self._setup:
            self.unparsed += 1

    def _call(
        self, pid: str, name: str, args: list[str], result: re.Match[str]
    ) -> None:
        error = result.group("error")
        failed = {"error": error} if error else {}
        if name == "execve":
            if self._root is None:
                self._root = pid
            elif not self.started and pid != self._root:
                self.started = True
                self._setup.discard(pid)
        if not self.started:
            self._setup.add(pid)
        for arg in args:
            if arg.startswith("AT_FDCWD<"):
                self._set_cwd(pid, annotation(arg))
        if name == "chdir" and not error:
            self._set_cwd(pid, self._path(pid, args, None, 0)[0])
        elif name == "fchdir" and not error:
            self._set_cwd(pid, annotation(args[0]))
        if not self.started or pid in self._setup:
            return

        if name in ("open", "openat", "openat2", "creat"):
            self._open(pid, name, args, result, failed)
        elif name in ("execve", "execveat"):
            at = 0 if name == "execveat" else None
            index = 1 if name == "execveat" else 0
            path, extra = self._path(pid, args, at, index)
            words, truncated = self._argv(args[index + 1])
            self._add(
                "proc.exec",
                {
                    "program": path,
                    "args": words,
                    **({"args_truncated": True} if truncated else {}),
                    **extra,
                    **failed,
                },
            )
        elif name in _LOOKUPS:
            self._lookup(pid, name, args, failed)
        elif name in _CHANGES:
            operation, at, index = _CHANGES[name]
            if args[index] == "NULL":  # utimensat on the descriptor itself
                path, extra = annotation(args[0]) or args[0], {}
            else:
                path, extra = self._path(pid, args, at, index)
            self._change(operation, path, {**extra, **failed})
        elif name in _FD_CHANGES:
            path = annotation(args[0]) or args[0]
            self._change(_FD_CHANGES[name], path, failed)
        elif name in _PAIRS:
            operation, source, target = _PAIRS[name]
            path, extra = self._path(pid, args, *source)
            to, other = self._path(pid, args, *target)
            self._change(
                operation, path, {"to": to, **other, **extra, **failed}
            )
        elif name in ("symlink", "symlinkat"):
            at, index = (1, 2) if name == "symlinkat" else (None, 1)
            path, extra = self._path(pid, args, at, index)
            self._change(
                "symlink", path, {"to": string(args[0]), **extra, **failed}
            )
        elif name in ("connect", "bind") and (
            found := _UNIX.search(", ".join(args[1:]))
        ):
            address = found.group(1) + string(found.group(2))
            self._add(f"unix.{name}", {"path": address, **failed})

    @staticmethod
    def _argv(raw: str) -> tuple[list[str], bool]:
        if not raw.startswith("["):
            return [], False  # not readable: a bad address
        items, _ = split_args(raw[1 : raw.rindex("]")] + ")")
        words = [string(a) for a in items if a.startswith('"')]
        return words, any(a.endswith("...") for a in items)

    def _set_cwd(self, pid: str, path: str | None) -> None:
        if path is not None and path.startswith("/"):
            self._cwd[pid] = path

    def _path(
        self, pid: str, args: list[str], at: int | None, index: int
    ) -> tuple[str, dict[str, Any]]:
        """The full path named by `args[index]`, and a flag if its directory is
        assumed or unknown."""
        # Always a Linux path (strace, inside the bwrap sandbox), whatever
        # host this runs on, so joined and normalised as one even on Windows.
        asked = string(args[index])
        if asked.startswith("/"):
            return posixpath.normpath(asked), {}
        base = annotation(args[at]) if at is not None else None
        flag: dict[str, Any] = {}
        if base is None:
            base = self._cwd.get(pid)
            if base is None:
                return asked, {"relative": True}
            flag = {"cwd_assumed": True}
        return posixpath.normpath(posixpath.join(base, asked)), flag

    def _open(
        self,
        pid: str,
        name: str,
        args: list[str],
        result: re.Match[str],
        failed: dict[str, Any],
    ) -> None:
        at, index = (0, 1) if name in ("openat", "openat2") else (None, 0)
        asked, extra = self._path(pid, args, at, index)
        flags = (
            "O_WRONLY|O_CREAT|O_TRUNC" if name == "creat" else args[index + 1]
        )
        words = set(re.findall(r"O_[A-Z_]+", flags))
        if "O_PATH" in words:
            mode = "path"
        elif "O_RDWR" in words:
            mode = "readwrite"
        elif words & {"O_WRONLY", "O_CREAT", "O_TRUNC"}:
            mode = "write"
        elif "O_DIRECTORY" in words:
            mode = "list"
        else:
            mode = "read"
        real = result.group("path")
        path = unescape(real) if real else asked
        reading = mode in ("read", "list", "path")
        if (
            self.level == "reduced"
            and reading
            and failed.get("error") in (None, "ENOENT", "ENOTDIR")
            and _under_system(path)
        ):
            self.skipped += 1
            return
        fields: dict[str, Any] = {"path": path, "mode": mode, **extra, **failed}
        if path != asked:
            fields["asked"] = asked
        for flag, label in (("O_CREAT", "create"), ("O_TRUNC", "truncate")):
            if flag in words:
                fields[label] = True
        self._add("file.open", fields, reading=reading)

    def _lookup(
        self, pid: str, name: str, args: list[str], failed: dict[str, Any]
    ) -> None:
        at, index = _LOOKUPS[name]
        if args[index] in ("NULL", '""'):
            return  # about a file already open
        path, extra = self._path(pid, args, at, index)
        if self.level == "reduced" and (
            not failed
            or (
                failed["error"] in ("ENOENT", "ENOTDIR", "EINVAL")
                and _under_system(path)
            )
        ):
            self.skipped += 1
            return
        self._add(
            "file.lookup", {"path": path, **extra, **failed}, reading=True
        )

    def _change(
        self, operation: str, path: str, fields: dict[str, Any]
    ) -> None:
        self._add("file.change", {"op": operation, "path": path, **fields})

    def _add(
        self, event: str, fields: dict[str, Any], *, reading: bool = False
    ) -> None:
        key = (event, *((k, str(v)) for k, v in sorted(fields.items())))
        if key in self._seen:
            self.repeats += 1
            return
        count = self._reads if reading else self._changes
        if count >= (MAX_READS if reading else MAX_CHANGES):
            if not self.dropped:
                self._record("trace.limit", {"reading": reading})
            self.dropped += 1
            return
        self._seen.add(key)
        if reading:
            self._reads += 1
        else:
            self._changes += 1
        self._record(event, fields)


def find_strace() -> str:
    found = shutil.which("strace")
    if found is None:
        raise RuntimeError(STRACE_MISSING)
    return found


class Tracer:
    """One run's tracing. Prefix the sandbox's command line with `argv`, and
    leave the context only once the run has ended. `directory` holds the pipe
    and must not be grantable to a sandbox.

    `failed(why)` is called if activity can no longer be recorded, and must stop
    the run.
    """

    def __init__(
        self,
        level: str,
        *,
        parent: Path,
        record: Callable[[str, dict[str, Any]], None],
        failed: Callable[[str], None],
    ) -> None:
        self._strace = find_strace()
        self._record = record
        self._failed = failed
        self._parent = parent
        self._interpreter = Interpreter(level, record)
        self._buffer = bytearray()
        self._broken = False
        self._read = self._keep = -1
        self.directory: Path | None = None
        self.argv: list[str] = []

    async def __aenter__(self) -> Self:
        try:
            self.directory = Path(
                tempfile.mkdtemp(prefix=".trace-", dir=self._parent)
            )
            pipe = self.directory / "pipe"
            os.mkfifo(pipe, 0o600)
            self._read = os.open(pipe, os.O_RDONLY | os.O_NONBLOCK)
            # our own writing end, so that there is no end-of-file before strace's
            self._keep = os.open(pipe, os.O_WRONLY)
        except OSError as exc:
            self._cleanup()
            raise RuntimeError(f"cannot set up the audit trace: {exc}") from exc
        self.argv = [
            self._strace,
            "-f",
            "-qq",
            "--seccomp-bpf",
            "--kill-on-exit",
            "--decode-pids=pidns",
            "-y",
            "-s", "4096",
            "-e", "abbrev=none",
            "-e", "signal=none",
            "-e", "trace=" + ",".join(f"?{name}" for name in TRACED),
            "-o", str(pipe),
            "--",
        ]  # fmt: skip
        asyncio.get_running_loop().add_reader(self._read, self._drain)
        return self

    def _drain(self) -> bool:
        """Reads what is waiting; False once there is nothing more."""
        try:
            chunk = os.read(self._read, _CHUNK)
        except BlockingIOError:
            return False
        if not chunk:
            return False
        if self._broken:
            return True  # still read, so that strace never blocks
        self._buffer += chunk
        try:
            *lines, rest = self._buffer.split(b"\n")
            self._buffer = bytearray(rest)
            if len(rest) > MAX_LINE_BYTES:
                raise ValueError("a trace line is too long")
            for line in lines:
                self._interpreter.line(line.decode(errors="replace"))
        except (
            Exception  # noqa: BLE001 -- unrecorded activity must not go on
        ) as exc:
            self._broke(exc)
        return True

    def _broke(self, exc: Exception) -> None:
        self._broken = True
        self._failed(f"its file activity could not be recorded ({exc})")

    async def __aexit__(self, kind: object, *exc: object) -> None:
        asyncio.get_running_loop().remove_reader(self._read)
        os.close(self._keep)
        self._keep = -1
        try:
            while self._drain():
                await asyncio.sleep(0)
            # a run that failed before its command started has run.failed to say why
            if not self._broken and (kind is None or self._interpreter.started):
                if not self._interpreter.started:
                    self._record(
                        "trace.incomplete",
                        {"reason": "the command was never seen to start"},
                    )
                self._record("trace.summary", self._interpreter.summary())
        except Exception as error:  # noqa: BLE001
            self._broke(error)
        finally:
            self._cleanup()

    def _cleanup(self) -> None:
        for fd in (self._read, self._keep):
            if fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(fd)
        self._read = self._keep = -1
        if self.directory is not None:
            shutil.rmtree(self.directory, ignore_errors=True)
