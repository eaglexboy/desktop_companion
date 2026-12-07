"""Which programs a step starts, and the user's "Always allow" for them."""

from __future__ import annotations

import pytest

from brain.skills.permissions import (
    ANY_SKILL,
    STEP_PROGRAM,
    PermissionBroker,
    PermissionStore,
    describe_stored,
)
from brain.skills.step_programs import programs_of


@pytest.mark.parametrize(
    ("command", "programs"),
    [
        (["grep", "-n", "x", "f"], ("grep",)),
        (["bash", "-c", "grep -n '^## ' /tmp/task/a.md"], ("grep",)),
        (
            ["bash", "-c", "wc -l f && tail -60 f | head"],
            ("wc", "tail", "head"),
        ),
        (["sh", "-c", "grep 'a|b;c' f; grep x$ f 2>/dev/null"], ()),
        (["sh", "-c", "grep 'a|b;c' f 2>/dev/null"], ("grep",)),
        (["bash", "-c", "sed -n '1,4p' f > /tmp/task/b 2>&1"], ("sed",)),
        (["bash", "-c", "echo 'x$(rm y)'"], ("echo",)),  # only text
        (["bash", "-c", "cat f\nwc f"], ("cat", "wc")),
        (["bash", "-c", ">out grep x"], ("grep",)),
    ],
)
def test_the_programs_of_a_step(command, programs):
    assert programs_of(command) == programs


@pytest.mark.parametrize(
    "line",
    [
        "grep x $(cat f)",
        'echo "$(rm f)"',
        "echo `rm f`",
        "$CMD x",
        "(rm f)",
        "{ rm f; }",
        "grep x f & rm f",
        "cat <<EOF\nx\nEOF",
        "diff <(ls a) <(ls b)",
        "A=1 grep x",
        "if true; then rm f; fi",
        "cat f | python3",
        "cat f | python3.14 -",
        "ls | xargs rm",
        "env rm f",
        "/tmp/task/mine x",
        "./run.sh",
        "grep 'unclosed",
        "grep x # rm",
        "grep x \\\n; rm",
        "",
    ],
)
def test_anything_not_certain_is_asked_about(line):
    assert programs_of(["bash", "-c", line]) == ()


@pytest.mark.parametrize(
    "command",
    [
        ["python3", "-c", "x"],
        ["bash", "script.sh"],
        ["bash", "-c", "ls", "extra"],
        ["bash", "-lc", "ls"],
        ["scripts/run.sh"],
        ["npx", "x"],
    ],
)
def test_programs_that_could_run_anything_are_never_offered(command):
    assert programs_of(command) == ()


def test_an_allowed_program_is_allowed_whoever_calls_it(tmp_path):
    store = PermissionStore(tmp_path / "state.db")
    broker = PermissionBroker(store, desk=None, record=lambda *a, **k: None)  # type: ignore[arg-type]
    assert not broker.steps_allowed("src/s", ["grep"])
    broker.allow_steps("src/s", ["grep"])
    assert broker.steps_allowed("src/s", ["grep"])
    assert broker.steps_allowed("src/t", ["grep"])  # any skill
    assert not broker.steps_allowed("src/s", ["grep", "sed"])  # only grep
    assert not broker.steps_allowed("src/s", [])
    assert store.revoke("src/s") == 0  # forgetting a skill leaves it
    shown = describe_stored(store, tmp_path)
    assert shown[0]["in_force"] and "grep" in shown[0]["description"]
    assert store.revoke(ANY_SKILL, tool=STEP_PROGRAM, target="grep") == 1
    assert not broker.steps_allowed("src/s", ["grep"])
    store.close()
