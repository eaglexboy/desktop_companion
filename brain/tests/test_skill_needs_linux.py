"""Whether a skill needs a real Unix shell (docs/ADR_WINDOWS_PORT.md,
"Skills that need Linux")."""

from __future__ import annotations

from brain.config import Settings
from brain.skills.agentskills import load_skill_dir
from brain.skills.needs_linux import classify, decide, wsl2_allowed
from brain.tests.test_agentskills import make_skill

SKILL = "---\nname: demo\ndescription: Does a thing.\n{front}---\n{body}\n"


def _skill(
    tmp_path, front: str = "", body: str = "Just explains something.", **files
):
    text = SKILL.format(front=front, body=body)
    return load_skill_dir(make_skill(tmp_path, "demo", text=text, **files))


def test_plain_instructions_run_on_windows(tmp_path):
    skill = _skill(tmp_path)
    assert classify(skill).category == "windows_ok"


def test_bash_tool_alone_is_not_a_sign(tmp_path):
    skill = _skill(
        tmp_path,
        front="allowed-tools: [Bash]\n",
        body="Use the Bash tool to run a cross-platform command-line program.",
    )
    assert classify(skill).category == "windows_ok"


def test_a_real_shebang_script_needs_linux(tmp_path):
    skill = _skill(tmp_path, **{"scripts/run.sh": "#!/bin/bash\necho hi\n"})
    need = classify(skill)
    assert need.category == "needs_linux"
    assert "shebang" in need.evidence[0]


def test_a_bare_sh_extension_with_no_shebang_is_only_weak_evidence(tmp_path):
    """A `.sh` file with ordinary, portable content is a common placeholder in
    tests and real skills alike; the extension alone must not block import."""
    skill = _skill(tmp_path, **{"scripts/run.sh": "echo hi"})
    assert classify(skill).category == "unknown"


def test_a_bash_fenced_block_in_the_instructions_needs_linux(tmp_path):
    skill = _skill(
        tmp_path,
        body="Run this:\n\n```bash\nls -la /etc\n```\n",
    )
    need = classify(skill)
    assert need.category == "needs_linux"
    assert "bash" in need.evidence[0]


def test_a_python_fenced_block_runs_on_windows(tmp_path):
    skill = _skill(tmp_path, body="```python\nprint('hi')\n```\n")
    assert classify(skill).category == "windows_ok"


def test_unix_only_commands_in_a_command_block_need_linux(tmp_path):
    skill = _skill(tmp_path, body="```\nsudo apt-get install things\n```\n")
    assert classify(skill).category == "needs_linux"


def test_a_unix_path_in_a_command_block_needs_linux(tmp_path):
    skill = _skill(tmp_path, body="```\ncat /etc/hosts\n```\n")
    assert classify(skill).category == "needs_linux"


def test_declared_metadata_platform_needs_linux(tmp_path):
    skill = _skill(tmp_path, front="metadata:\n  deskmate.platform: linux\n")
    need = classify(skill)
    assert need.category == "needs_linux"
    assert "linux" in need.evidence[0]


def test_declared_compatibility_mentioning_only_linux_needs_linux(tmp_path):
    skill = _skill(tmp_path, front="compatibility: Linux and macOS only\n")
    assert classify(skill).category == "needs_linux"


def test_compatibility_mentioning_windows_too_is_not_a_sign(tmp_path):
    skill = _skill(tmp_path, front="compatibility: Windows, Linux and macOS\n")
    assert classify(skill).category == "windows_ok"


def test_decide_blocks_only_on_windows_without_wsl2(tmp_path):
    skill = _skill(tmp_path, **{"scripts/run.sh": "#!/bin/bash\necho hi\n"})
    on_windows_blocked = decide(skill, is_windows=True, wsl2_allowed=False)
    assert on_windows_blocked.blocked
    assert "needs Linux" in on_windows_blocked.reason

    on_windows_with_wsl2 = decide(skill, is_windows=True, wsl2_allowed=True)
    assert not on_windows_with_wsl2.blocked

    on_linux = decide(skill, is_windows=False, wsl2_allowed=False)
    assert not on_linux.blocked


def test_decide_never_blocks_an_unknown_skill(tmp_path):
    skill = _skill(tmp_path, **{"scripts/run.sh": "echo hi"})
    assert not decide(skill, is_windows=True, wsl2_allowed=False).blocked


def test_wsl2_allowed_reads_the_users_own_setting(monkeypatch):
    """Permission only, not readiness (brain.skills.sandbox_wsl2's job): this
    must not spawn `wsl.exe` or do anything slower than reading a config
    value, since it is called on every skill-list build."""
    off = Settings.model_validate(
        {
            "storage": {
                "workspace_dir": "/tmp/ws",
                "deploy_dir": "/tmp/deploy",
            },
            "llm": {"local": {"base_url": "http://x", "model": "m"}},
        }
    )
    monkeypatch.setattr("brain.config.get_settings", lambda: off)
    assert wsl2_allowed() is False

    on = off.model_copy(deep=True)
    on.skills.wsl2_allowed = True
    monkeypatch.setattr("brain.config.get_settings", lambda: on)
    assert wsl2_allowed() is True
