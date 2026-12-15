"""Finding a skill's programs wherever they are installed (brain/skills/programs.py),
and showing them to the sandbox only once the user has allowed it."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.name == "nt",
    reason=(
        "brain/skills/programs.py finds a skill's programs for the Linux "
        "bwrap sandbox (Unix PATH search, shebangs, the executable bit, "
        "nvm/cargo/pipx symlinks); skills are off on Windows until the "
        "native sandbox of docs/ADR_WINDOWS_PORT.md phase 8"
    ),
)

from brain.skills import sandbox
from brain.skills.approval import ALLOW_ONCE, DENY, ApprovalDesk
from brain.skills.permissions import (
    PROGRAM,
    Access,
    PermissionBroker,
    PermissionDenied,
    PermissionStore,
    Subject,
    describe,
)
from brain.skills.programs import (
    ProgramFinder,
    environment_of,
    login_shell_path,
    program_root,
    shell_programs,
)
from brain.skills.sandbox import (
    SandboxPolicy,
    SandboxPolicyError,
    build_argv,
    sandbox_env,
)
from brain.tests.test_sandbox import make_runner, needs_bwrap


def make_node_install(home: Path) -> Path:
    """What nvm leaves: a `bin` with `node` and a link to a script in a package
    that runs on `/usr/bin/env node`, all inside a hidden folder."""
    prefix = home / ".nvm" / "versions" / "node" / "v1"
    (prefix / "bin").mkdir(parents=True)
    node = prefix / "bin" / "node"
    node.write_text('#!/bin/sh\nexec /bin/sh "$@"\n')
    node.chmod(0o755)
    package = prefix / "lib" / "node_modules" / "tool"
    (package / "dist").mkdir(parents=True)
    launcher = package / "dist" / "launcher.js"
    launcher.write_text("#!/usr/bin/env node\necho running tool\n")
    launcher.chmod(0o755)
    (package / "other.js").write_text("x")
    (prefix / "lib" / "node_modules" / "unrelated").mkdir()
    (prefix / "bin" / "tool").symlink_to(
        "../lib/node_modules/tool/dist/launcher.js"
    )
    return prefix


def finder(home: Path, *dirs: Path, **kw) -> ProgramFinder:
    return ProgramFinder(
        [str(d) for d in dirs], login_path=lambda: "", home=home, **kw
    )


def test_a_program_in_a_hidden_install_is_found_with_what_it_runs_on(tmp_path):
    prefix = make_node_install(tmp_path)
    plan = finder(tmp_path, prefix / "bin").plan("tool")
    assert set(plan.roots) == {
        prefix / "lib" / "node_modules" / "tool",
        prefix / "bin" / "node",
    }
    assert plan.path_dirs == (str(prefix / "bin"),)
    # the command is found by its link's name, and the link leads to the real file
    assert (
        "../lib/node_modules/tool/dist/launcher.js",
        str(prefix / "bin" / "tool"),
    ) in plan.links


def test_only_the_programs_own_package_is_shown_not_its_install(tmp_path):
    prefix = make_node_install(tmp_path)
    plan = finder(tmp_path, prefix / "bin").plan("tool")
    shown = {str(r) for r in plan.roots}
    assert not any("unrelated" in r for r in shown)
    assert str(prefix) not in shown and str(prefix / "lib") not in shown


def test_what_the_system_has_needs_nothing(tmp_path):
    assert not finder(tmp_path).plan("ls")
    assert not finder(tmp_path).plan("no-such-program-anywhere")


def test_a_program_in_the_systems_other_folder_only_needs_the_search_path(
    tmp_path,
):
    # the sandbox has all of /usr but searches only /usr/bin and /bin
    local = Path("/usr/local/bin")
    if not local.is_dir():
        pytest.skip("no /usr/local/bin here")
    program = local / "deskmate-test-only"
    if os.access(local, os.W_OK):
        program.write_text("#!/bin/sh\n")
        program.chmod(0o755)
        try:
            plan = finder(tmp_path, local).plan(program.name)
        finally:
            program.unlink()
        assert plan.roots == () and plan.path_dirs == (str(local),)


def test_finding_programs_can_be_switched_off(tmp_path):
    prefix = make_node_install(tmp_path)
    assert not finder(tmp_path, prefix / "bin", enabled=False).plan("tool")


def test_a_relative_path_is_not_looked_up(tmp_path):
    prefix = make_node_install(tmp_path)
    assert not finder(tmp_path, prefix / "bin").plan("./tool")
    assert not finder(tmp_path, prefix / "bin").plan("bin/tool")


def test_a_program_in_a_virtual_environment_shows_the_environment(tmp_path):
    env = tmp_path / ".local" / "share" / "pipx" / "venvs" / "t"
    (env / "bin").mkdir(parents=True)
    (env / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (env / "bin" / "python").symlink_to("/usr/bin/python3")
    script = env / "bin" / "t"
    script.write_text(f"#!{env}/bin/python\n")
    script.chmod(0o755)
    assert environment_of(script) == env
    plan = finder(tmp_path, env / "bin").plan("t")
    assert plan.roots == (env.resolve(),)


def test_the_program_root_is_the_file_in_a_bin_folder_and_the_package_in_a_module_tree(
    tmp_path,
):
    prefix = make_node_install(tmp_path)
    assert (
        program_root(prefix / "bin" / "node", tmp_path)
        == prefix / "bin" / "node"
    )
    launcher = prefix / "lib/node_modules/tool/dist/launcher.js"
    assert program_root(launcher, tmp_path) == prefix / "lib/node_modules/tool"


def test_the_users_shell_path_is_read_between_markers(tmp_path):
    shell = tmp_path / "shell"
    shell.write_text(
        '#!/bin/sh\necho "noise from a profile"\n'
        'printf "%s" "DESKMATE_PATH</opt/a:/opt/b>DESKMATE_PATH"\n'
    )
    shell.chmod(0o755)
    assert login_shell_path(str(shell)) == "/opt/a:/opt/b"
    assert login_shell_path("/nonexistent/shell") == ""
    assert login_shell_path("relative") == ""


def test_the_login_path_is_asked_once_for_a_while(tmp_path):
    asked = []
    now = [0.0]
    f = ProgramFinder(
        login_path=lambda: asked.append(1) or "",
        clock=lambda: now[0],
        home=tmp_path,
    )
    f.search_path()
    f.search_path()
    assert len(asked) == 1
    now[0] = 10_000
    f.search_path()
    assert len(asked) == 2


# --- what the sandbox does with it ---------------------------------------------


def test_tool_folders_are_shown_read_only_and_links_recreated(tmp_path):
    prefix = make_node_install(tmp_path)
    root = prefix / "lib/node_modules/tool"
    policy = SandboxPolicy(
        tool_roots=(root,),
        tool_links=(("../lib/x", str(prefix / "bin" / "tool")),),
        path_dirs=(str(prefix / "bin"),),
    )
    argv = build_argv(["tool"], policy, bwrap="bwrap")
    i = argv.index(str(root))
    assert argv[i - 1] == "--ro-bind" and argv[i + 1] == str(root)
    j = len(argv) - 1 - argv[::-1].index("--symlink")
    assert argv[j + 1 : j + 3] == ["../lib/x", str(prefix / "bin" / "tool")]


def test_a_program_may_live_in_a_hidden_folder_but_not_beside_keys(tmp_path):
    hidden = tmp_path / ".nvm" / "bin"
    hidden.mkdir(parents=True)
    keys = tmp_path / ".ssh"
    keys.mkdir()
    with pytest.raises(SandboxPolicyError, match="hidden files"):
        sandbox.check_grant(
            hidden, home=tmp_path
        )  # an ordinary grant still may not
    assert sandbox.check_grant(hidden, home=tmp_path, program=True) == hidden
    with pytest.raises(SandboxPolicyError, match="keys"):
        sandbox.check_grant(keys, home=tmp_path, program=True)


def test_a_program_folder_is_still_refused_where_nothing_may_be_shown(tmp_path):
    for place in ("/etc", "/root", "/run", "/proc"):
        with pytest.raises(SandboxPolicyError):
            sandbox.check_grant(Path(place), home=tmp_path, program=True)
    protected = tmp_path / "deploy"
    (protected / "tools").mkdir(parents=True)
    with pytest.raises(SandboxPolicyError, match="protected"):
        sandbox.check_grant(
            protected / "tools", [protected], tmp_path, program=True
        )


def test_the_systems_commands_come_first_on_the_search_path():
    env = sandbox_env({}, ("/home/u/.nvm/bin",))
    assert env["PATH"] == "/usr/bin:/bin:/home/u/.nvm/bin"
    for bad in ("relative", "/a:/b", "/a\n"):
        with pytest.raises(SandboxPolicyError):
            sandbox_env({}, (bad,))


def test_a_link_cannot_be_made_in_a_system_place():
    policy = SandboxPolicy(tool_links=(("/x", "/usr/bin/ls"),))
    with pytest.raises(SandboxPolicyError, match="system"):
        build_argv(["ls"], policy, bwrap="bwrap")


# --- asking the user -----------------------------------------------------------


class Overlay:
    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.asked: list[dict] = []
        self.desk = ApprovalDesk(self.send, lambda *a, **k: None, typed_arm_s=0)

    async def send(self, event, payload):
        if event == "agent_permission_request":
            self.asked.append(payload)
            answer = self.answers.pop(0) if self.answers else DENY
            self.desk.answer(payload["request_id"], answer)


def broker(tmp_path, overlay):
    return PermissionBroker(
        PermissionStore(tmp_path / "p.db"),
        overlay.desk,
        lambda *a, **k: None,
        protected=(tmp_path / "deploy",),
    )


def subject(tmp_path) -> Subject:
    folder = tmp_path / "skills" / "s"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("x")
    return Subject("cli/s", "reviewed", folder)


async def test_the_user_is_asked_before_a_program_is_shown(tmp_path):
    prefix = make_node_install(tmp_path)
    plan = finder(tmp_path, prefix / "bin").plan("tool")
    overlay = Overlay(ALLOW_ONCE)
    policy = await broker(tmp_path, overlay).authorize(
        subject(tmp_path),
        Access(
            program_roots=plan.roots,
            program_links=plan.links,
            path_dirs=plan.path_dirs,
        ),
    )
    [asked] = overlay.asked
    assert any(str(prefix / "bin" / "node") in line for line in asked["lines"])
    assert set(policy.tool_roots) == set(plan.roots)
    assert policy.path_dirs == plan.path_dirs


async def test_a_refusal_shows_nothing(tmp_path):
    prefix = make_node_install(tmp_path)
    plan = finder(tmp_path, prefix / "bin").plan("tool")
    with pytest.raises(PermissionDenied):
        await broker(tmp_path, Overlay(DENY)).authorize(
            subject(tmp_path), Access(program_roots=plan.roots)
        )


async def test_a_folder_that_may_never_be_shown_is_refused_without_asking(
    tmp_path,
):
    overlay = Overlay(ALLOW_ONCE)
    with pytest.raises(PermissionDenied):
        await broker(tmp_path, overlay).authorize(
            subject(tmp_path), Access(program_roots=(Path("/etc"),))
        )
    assert overlay.asked == []


async def test_a_program_that_needs_only_the_search_path_asks_nothing(tmp_path):
    overlay = Overlay()
    policy = await broker(tmp_path, overlay).authorize(
        subject(tmp_path), Access(path_dirs=("/usr/local/bin",))
    )
    assert overlay.asked == [] and policy.path_dirs == ("/usr/local/bin",)


def test_the_question_says_what_is_shown_in_words(tmp_path):
    prefix = make_node_install(tmp_path)
    assert "Use the files in the folder" in describe(
        PROGRAM, str(prefix / "lib/node_modules/tool")
    )
    assert "Use the program" in describe(PROGRAM, str(prefix / "bin" / "node"))


# --- a real run ------------------------------------------------------------------


@needs_bwrap
async def test_an_approved_program_in_a_hidden_install_runs_in_the_sandbox(
    tmp_path,
):
    prefix = make_node_install(tmp_path)
    plan = finder(tmp_path, prefix / "bin").plan("tool")
    policy = SandboxPolicy(
        tool_roots=plan.roots, tool_links=plan.links, path_dirs=plan.path_dirs
    )
    runner = make_runner()
    ran = await runner.run(["tool"], policy)
    assert ran.stdout.strip() == "running tool", ran.stderr
    # without the approval the sandbox cannot even see it
    refused = await runner.run(["tool"], SandboxPolicy())
    assert refused.returncode != 0
    # and what was not shown stays hidden
    peek = await runner.run(
        ["/bin/sh", "-c", f"ls {prefix}/lib/node_modules"], policy
    )
    assert "unrelated" not in peek.stdout


def test_whether_a_program_can_be_started(tmp_path):
    folder = tmp_path / "bin"
    folder.mkdir()
    own = folder / "my-own-tool"
    own.write_text("#!/bin/sh\n")
    own.chmod(0o755)
    finder = ProgramFinder([str(folder)], login_path=lambda: "")
    assert finder.has("sh")  # the system's
    assert finder.has("my-own-tool")
    assert finder.has("scripts/run.sh")  # a path is left to the run
    assert not finder.has("no-such-program-anywhere")
    off = ProgramFinder([str(folder)], enabled=False, login_path=lambda: "")
    assert not off.has("my-own-tool")  # it would not be shown to the command


@pytest.mark.parametrize(
    ("script", "names"),
    [
        ("firecrawl scrape 'a|b' -o x && wc -l x", ("firecrawl", "wc")),
        (
            "A=1 node x.js | head -3; (cd /tmp || true)",
            ("node", "head", "cd", "true"),
        ),
        ("if grep -q x f; then echo y; fi", ("grep", "echo")),
        ("echo 'unclosed", ("echo",)),
    ],
)
def test_the_programs_a_shell_line_starts(script, names):
    assert shell_programs(script) == names


def test_a_program_started_inside_bash_is_found_too(tmp_path):
    folder = tmp_path / "bin"
    folder.mkdir()
    own = folder / "my-own-tool"
    own.write_text("#!/bin/sh\n")
    own.chmod(0o755)
    made = ProgramFinder([str(folder)], login_path=lambda: "", home=tmp_path)
    plan = made.plan_command(["bash", "-c", "my-own-tool a && wc -l b"])
    assert own.resolve() in plan.roots
    assert str(folder) in plan.path_dirs
    assert not made.plan_command(["bash", "-c", "wc -l b"])
