"""The two folders a task's commands see, besides what the user grants.

Each command runs in a fresh sandbox, so without these nothing it writes outlives
it and a long result can only be read once, cut short. A task has:

  scratch  the task's own, seen at `/tmp/task`: its commands read and write it,
           and it is removed when the task ends. Starting empty and holding only
           what the task's own commands put there, it needs no permission.
  outputs  where the brain saves the whole of a command's output when the helper
           is shown only part of it, seen read-only at `/tmp/outputs`. A command
           cannot write there, so nothing it leaves behind (a link, say) can
           steer where the brain writes. Kept for a few days.

On this computer they are folders of the task's own area in the workspace.
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

from brain.constants import MEGABYTE
from brain.skills.sandbox import SANDBOX_OUTPUTS, SANDBOX_SCRATCH

__all__ = ["SANDBOX_OUTPUTS", "SANDBOX_SCRATCH", "TaskFolders", "prune_outputs"]

MAX_SCRATCH_BYTES = 200 * MEGABYTE
KEEP_OUTPUTS_S = 7 * 24 * 3600.0


class TaskFolders:
    def __init__(self, area: Path) -> None:
        self.scratch = Path(area) / "scratch"
        self.outputs = Path(area) / "outputs"

    def prepare(self) -> None:
        for folder in (self.scratch, self.outputs):
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)

    def save_output(self, step: int, text: str) -> str:
        """Saves all of `text`; the path a command of this task reads it at."""
        self.outputs.mkdir(parents=True, exist_ok=True, mode=0o700)
        name = f"step-{step}.txt"
        number = 1
        while (self.outputs / name).exists():
            number += 1
            name = f"step-{step}-{number}.txt"
        with (self.outputs / name).open("x", encoding="utf-8") as f:
            f.write(text)
        return f"{SANDBOX_OUTPUTS}/{name}"

    def empty_if_too_big(self, limit: int = MAX_SCRATCH_BYTES) -> bool:
        """Removes what is in scratch if it has grown past `limit` (the disk it
        is on has no cap of its own). True if it did."""
        total = 0
        stack = [self.scratch]
        while stack:
            try:
                with os.scandir(stack.pop()) as entries:
                    for entry in entries:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
            except OSError:
                continue
        if total <= limit:
            return False
        shutil.rmtree(self.scratch, ignore_errors=True)
        self.prepare()
        return True

    def remove_scratch(self) -> None:
        shutil.rmtree(self.scratch, ignore_errors=True)  # never follows links


def prune_outputs(
    root: Path, *, keep_s: float = KEEP_OUTPUTS_S, now: float | None = None
) -> None:
    """Removes the saved outputs of tasks older than `keep_s`, and nothing else
    of their areas."""
    now = time.time() if now is None else now
    try:
        areas = [p for p in Path(root).iterdir() if p.name.startswith("task_")]
    except OSError:
        return
    for area in areas:
        outputs = area / "outputs"
        try:
            old = outputs.is_dir() and now - outputs.stat().st_mtime > keep_s
        except OSError:
            continue
        if old:
            shutil.rmtree(outputs, ignore_errors=True)
