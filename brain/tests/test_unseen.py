"""What a failed sandboxed command could not see (brain/skills/unseen.py)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from brain.skills.sandbox import SandboxPolicy
from brain.skills.unseen import Misses
from brain.tests.test_sandbox import make_runner, needs_bwrap


@pytest.mark.skipif(
    os.name == "nt",
    reason=(
        "Misses.hidden() checks what exists on this machine's real "
        "filesystem against the Linux bwrap sandbox's own FHS roots "
        "(brain/skills/unseen.py); meaningless before the Windows sandbox "
        "of docs/ADR_WINDOWS_PORT.md phase 8"
    ),
)
def test_only_hidden_files_that_exist_are_reported(tmp_path):
    there = tmp_path / "config.json"
    there.write_text("x")
    shown = tmp_path / "shown"
    shown.mkdir()
    (shown / "inside").write_text("x")
    misses = Misses()
    for path in (
        str(there),
        str(tmp_path / "nowhere"),  # missing everywhere: a probe
        str(shown / "inside"),  # the run was given this
        "/usr/bin/env",  # the sandbox has the system's own
        "relative",
    ):
        misses.note("file.open", {"path": path, "error": "ENOENT"})
    misses.note("file.open", {"path": str(there)})  # a success says nothing
    misses.note("proc.exec", {"path": str(tmp_path), "error": "ENOENT"})
    assert Misses().hidden([]) == ()
    # (tmp_path is under /tmp, which the sandbox has its own of)
    assert misses.hidden([shown]) == ()


def test_a_folder_stands_for_what_is_inside_it(tmp_path):
    home = Path.home()
    misses = Misses()
    misses.note("file.lookup", {"path": str(home), "error": "EACCES"})
    misses.note("file.lookup", {"path": str(home / "x"), "error": "ENOENT"})
    assert misses.hidden([]) == (str(home),)


@needs_bwrap
async def test_a_failed_run_says_what_it_was_not_shown(tmp_path):
    secret = Path(__file__).resolve()  # a real file the sandbox does not have
    ran = await make_runner().run(["/bin/cat", str(secret)], SandboxPolicy())
    assert not ran.ok
    assert str(secret) in ran.unseen


@needs_bwrap
async def test_a_run_that_works_reports_nothing():
    ran = await make_runner().run(["/bin/true"], SandboxPolicy())
    assert ran.ok and ran.unseen == ()
