"""The companion's own folder: where it keeps files it makes while it is on its own.

Its commands see it at `/home/companion` (read and write). It is only ever given to a run the companion
started itself, and nothing in it is run without the user's approval (brain/agents/loop.py asks the gate
about a file's hash first). The user reads it from the Admin app or on disk.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from brain.constants import MEGABYTE

MAX_FILES = 500  # a listing shows no more than this
MAX_READ_BYTES = 200_000  # the most of one file the Admin app is sent
MAX_WRITE_CHARS = 100_000  # the most one save adds to a file
MAX_PATH_CHARS = 200


@dataclass(frozen=True)
class HomeFile:
    path: str  # relative, with "/"
    size: int
    modified: float

    def view(self) -> dict:
        return {"path": self.path, "size": self.size, "modified": self.modified}


class CompanionHome:
    def __init__(self, folder: Path, max_mb: int) -> None:
        self.folder = Path(folder)
        self._max = max_mb * MEGABYTE

    def prepare(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)

    def size(self) -> int:
        total = 0
        for root, _, files in os.walk(self.folder, followlinks=False):
            for name in files:
                try:
                    total += (Path(root) / name).lstat().st_size
                except OSError:
                    continue
        return total

    def full(self) -> bool:
        return self.size() >= self._max

    def files(self) -> list[HomeFile]:
        """What is in it, newest first. Links and anything else that is not a plain file are left out."""
        found: list[HomeFile] = []
        for root, _, names in os.walk(self.folder, followlinks=False):
            for name in names:
                path = Path(root) / name
                try:
                    info = path.lstat()
                except OSError:
                    continue
                if not path.is_file() or path.is_symlink():
                    continue
                found.append(
                    HomeFile(
                        path.relative_to(self.folder).as_posix(),
                        info.st_size,
                        info.st_mtime,
                    )
                )
        found.sort(key=lambda f: f.modified, reverse=True)
        return found[:MAX_FILES]

    def resolve(self, relative: str) -> Path | None:
        """The real file a path in the folder means, or None if it is not a plain file inside it."""
        if not relative or "\0" in relative:
            return None
        candidate = self.folder / relative
        try:
            real = candidate.resolve(strict=True)
            if (
                candidate.is_symlink()
                or not real.is_file()
                or not real.is_relative_to(self.folder.resolve())
            ):
                return None
        except OSError:
            return None
        return real

    def read(self, relative: str) -> tuple[str, bool] | None:
        """(text, cut) for a plain file, or None. A file that is not text is shown as far as it decodes."""
        real = self.resolve(relative)
        if real is None:
            return None
        with real.open("rb") as handle:
            data = handle.read(MAX_READ_BYTES + 1)
        return (
            data[:MAX_READ_BYTES].decode("utf-8", errors="replace"),
            len(data) > MAX_READ_BYTES,
        )

    def write(
        self, relative: str, text: str, *, append: bool = False
    ) -> str | None:
        """Saves text as a file in the folder: None if done, else why it was not. Only a plain file inside
        the folder, never through a link, never executable, and never past the folder's size limit.
        """
        if not isinstance(relative, str) or not relative.strip():
            return "give the file a path inside your home folder, such as notes/today.txt"
        if len(relative) > MAX_PATH_CHARS or "\0" in relative:
            return "that path is too long"
        pure = PurePosixPath(relative.replace("\\", "/"))
        if pure.is_absolute() or ".." in pure.parts or not pure.parts:
            return "the path must be inside your home folder, like notes/today.txt (no leading / and no ..)"
        if not isinstance(text, str) or len(text) > MAX_WRITE_CHARS:
            return f"the text is longer than {MAX_WRITE_CHARS} characters: save it in several parts, appending"
        data = text.encode("utf-8")
        if self.size() + len(data) > self._max:
            return "your home folder is full"
        try:
            self.prepare()
            root = self.folder.resolve(strict=True)
            target = root.joinpath(*pure.parts)
            parent = target.parent
            parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not parent.resolve(strict=True).is_relative_to(root):
                return "that path leaves your home folder"
            flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            flags |= os.O_APPEND if append else os.O_TRUNC
            descriptor = os.open(target, flags, 0o600)
        except OSError as exc:
            return f"it could not be saved ({type(exc).__name__})"
        with os.fdopen(descriptor, "wb") as handle:
            if not os.path.isfile(target) or os.path.islink(target):
                return "that is not a plain file"
            handle.write(data)
        return None

    def digest(self, relative: str) -> str | None:
        real = self.resolve(relative)
        if real is None:
            return None
        sha = hashlib.sha256()
        with real.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                sha.update(chunk)
        return sha.hexdigest()


def home_folder(
    workspace_dir: str | Path, configured: str, personality: str | None = None
) -> Path:
    """The folder of one personality: each has its own inside the shared base, so what one keeps is
    never seen or changed by another. No active personality is its own folder too.
    """
    base = (
        Path(configured)
        if configured
        else Path(workspace_dir) / "companion_home"
    )
    return base / _folder_name(personality)


def _folder_name(personality: str | None) -> str:
    """A personality's id as a single safe folder name (never a path, never hidden)."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", personality or "").strip(".")
    return cleaned[:64] or "default"
