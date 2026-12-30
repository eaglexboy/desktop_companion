"""A task's own folders (brain/agents/folders.py): what lasts between its
commands, and where the whole of a long output is kept."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from brain.agents import plan as planning
from brain.agents.folders import TaskFolders, prune_outputs
from brain.skills.sandbox import (
    SandboxPolicy,
    SandboxPolicyError,
    build_argv,
)
from brain.tests.test_sandbox import make_runner, needs_bwrap


def folders(tmp_path: Path) -> TaskFolders:
    made = TaskFolders(tmp_path / "task_1")
    made.prepare()
    return made


def policy(made: TaskFolders) -> SandboxPolicy:
    return SandboxPolicy(scratch=made.scratch, outputs=made.outputs)


def test_a_saved_output_never_replaces_an_earlier_one(tmp_path):
    made = folders(tmp_path)
    first = made.save_output(3, "one")
    second = made.save_output(3, "two")
    assert (first, second) == (
        "/tmp/outputs/step-3.txt",
        "/tmp/outputs/step-3-2.txt",
    )
    assert (made.outputs / "step-3.txt").read_text(encoding="utf-8") == "one"


def test_a_scratch_folder_that_grows_too_big_is_emptied(tmp_path):
    made = folders(tmp_path)
    (made.scratch / "sub").mkdir()
    (made.scratch / "sub" / "big").write_bytes(b"x" * 2000)
    assert not made.empty_if_too_big(limit=10_000)
    assert made.empty_if_too_big(limit=1000)
    assert made.scratch.is_dir() and not list(made.scratch.iterdir())


def test_removing_scratch_does_not_follow_a_link_out_of_it(tmp_path):
    made = folders(tmp_path)
    outside = tmp_path / "keep"
    outside.mkdir()
    (outside / "mine").write_text("x")
    try:
        (made.scratch / "link").symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"cannot create a symlink here without extra rights: {exc}")
    made.remove_scratch()
    assert (outside / "mine").exists() and not made.scratch.exists()


def test_only_old_saved_outputs_are_pruned(tmp_path):
    old, new = folders(tmp_path), TaskFolders(tmp_path / "task_2")
    new.prepare()
    old.save_output(1, "x")
    new.save_output(1, "y")
    (old.outputs.parent / "result.txt").write_text("kept")
    other = tmp_path / "not_a_task" / "outputs"
    other.mkdir(parents=True)
    os.utime(old.outputs, (0, 0))
    os.utime(other, (0, 0))
    prune_outputs(tmp_path, keep_s=3600)
    assert not old.outputs.exists() and new.outputs.exists()
    assert (old.outputs.parent / "result.txt").exists() and other.exists()


def test_a_task_folder_inside_a_protected_place_is_refused(tmp_path):
    made = folders(tmp_path)
    with pytest.raises(SandboxPolicyError, match="task folder"):
        build_argv(["true"], policy(made), bwrap="bwrap", protected=[tmp_path])


def test_writing_in_the_sandboxs_tmp_does_not_raise_the_oversight():
    def level(path):
        steps = planning.clean_steps([{"tool": "run", "writes": [path]}])
        return planning.floor(
            steps, max_turns=10, working_area=Path("/w/task")
        ).level

    assert level("/tmp/task/page.md") == planning.NORMAL
    assert level("/tmp/../home/u/doc") == planning.HIGH
    assert level("/home/u/doc") == planning.HIGH


@needs_bwrap
async def test_what_one_command_leaves_in_the_task_folder_the_next_finds(
    tmp_path,
):
    made = folders(tmp_path)
    runner = make_runner()
    ran = await runner.run(
        [
            "/bin/sh",
            "-c",
            "echo hello > /tmp/task/page.md; echo gone > /tmp/other",
        ],
        policy(made),
    )
    assert ran.ok, ran.stderr
    again = await runner.run(
        ["/bin/sh", "-c", "cat /tmp/task/page.md; ls /tmp/other"], policy(made)
    )
    assert again.stdout == "hello\n" and again.returncode != 0


@needs_bwrap
async def test_a_command_can_read_the_saved_outputs_but_not_write_there(
    tmp_path,
):
    made = folders(tmp_path)
    path = made.save_output(1, "saved text")
    runner = make_runner()
    ran = await runner.run(["/bin/cat", path], policy(made))
    assert ran.stdout == "saved text"
    for attempt in (
        "echo x > /tmp/outputs/new",
        "ln -s /etc /tmp/outputs/link",
    ):
        refused = await runner.run(["/bin/sh", "-c", attempt], policy(made))
        assert refused.returncode != 0
    assert sorted(p.name for p in made.outputs.iterdir()) == ["step-1.txt"]
