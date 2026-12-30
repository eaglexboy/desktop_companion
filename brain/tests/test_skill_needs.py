"""What a skill needs (variables it reads) and where the values are kept."""

from __future__ import annotations

import json
import os
import stat

import pytest

from brain.skills.agentskills import load_skill_dir
from brain.skills.needs import name_problem, needs_of
from brain.skills.skill_env import SkillEnvError, SkillEnvStore
from brain.tests.test_agentskills import make_skill


def _skill(tmp_path, front: str = "", body: str = "body", **files):
    text = f"---\nname: demo\ndescription: Does a thing.\n{front}---\n{body}\n"
    return load_skill_dir(make_skill(tmp_path, "demo", text=text, **files))


def test_names_the_skill_declares_come_first_and_required_ones_are_marked(
    tmp_path,
):
    skill = _skill(
        tmp_path,
        'metadata:\n  deskmate.env: "SERVICE_API_KEY, SERVICE_URL?"\n'
        "  openclaw:\n    requires:\n      env: [OTHER_TOKEN]\n    primaryEnv: OTHER_TOKEN\n",
    )
    got = {n.name: n for n in needs_of(skill)}
    assert got["SERVICE_API_KEY"].required and got["SERVICE_API_KEY"].secret
    assert not got["SERVICE_URL"].required and not got["SERVICE_URL"].secret
    assert (
        got["OTHER_TOKEN"].required and "openclaw" in got["OTHER_TOKEN"].origin
    )


def test_names_that_look_like_settings_are_found_in_every_text_file_as_suggestions(
    tmp_path,
):
    skill = _skill(
        tmp_path,
        body="Run it. Set `FIRECRAWL_API_KEY` first.",
        **{
            "rules/install.md": "export FIRECRAWL_API_URL=http://localhost:3002\nPATH=/x\nLD_PRELOAD_URL=1"
        },
    )
    got = {n.name: n for n in needs_of(skill)}
    assert set(got) == {"FIRECRAWL_API_KEY", "FIRECRAWL_API_URL"}
    assert (
        got["FIRECRAWL_API_KEY"].secret and not got["FIRECRAWL_API_URL"].secret
    )
    assert not any(n.required for n in got.values())
    assert got["FIRECRAWL_API_URL"].origin == "found in rules/install.md"


def test_names_that_change_how_programs_start_are_never_settings():
    for bad in (
        "PATH",
        "LD_PRELOAD",
        "HTTPS_PROXY",
        "PYTHONPATH",
        "DESKMATE_X",
        "lower",
        "A",
        "1X",
    ):
        assert name_problem(bad), bad
    assert name_problem("FIRECRAWL_API_URL") == ""


def test_the_store_is_private_validates_and_hides_secrets(tmp_path):
    path = tmp_path / "deploy" / "skill_env.json"
    store = SkillEnvStore(path)
    store.set("s/demo", "FIRECRAWL_API_KEY", "fc-123")
    store.set("s/demo", "FIRECRAWL_API_URL", "http://localhost:3002")
    if (
        os.name != "nt"
    ):  # Windows has no POSIX mode bits to check (ADR_WINDOWS_PORT.md 2.6)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    needs = [
        {
            "name": "FIRECRAWL_API_KEY",
            "secret": True,
            "required": False,
            "origin": "x",
        },
        {
            "name": "FIRECRAWL_API_URL",
            "secret": False,
            "required": False,
            "origin": "x",
        },
        {
            "name": "OTHER_TOKEN",
            "secret": True,
            "required": True,
            "origin": "x",
        },
    ]
    seen = store.describe("s/demo", needs)
    rows = {r["name"]: r for r in seen["needs"]}
    assert (
        rows["FIRECRAWL_API_KEY"]["set"]
        and rows["FIRECRAWL_API_KEY"]["value"] == ""
    )
    assert rows["FIRECRAWL_API_URL"]["value"] == "http://localhost:3002"
    assert not rows["OTHER_TOKEN"]["set"]
    assert "fc-123" not in json.dumps(seen)
    store.set("s/demo", "EXTRA_SECRET", "zzz")
    assert "EXTRA_SECRET" in {
        r["name"] for r in store.describe("s/demo", needs)["needs"]
    }
    assert store.values("s/other") == {}
    store.clear("s/demo", "FIRECRAWL_API_KEY")
    assert "FIRECRAWL_API_KEY" not in store.values("s/demo")
    for name, value in (
        ("PATH", "x"),
        ("OK_KEY", ""),
        ("OK_KEY", "a\nb"),
        ("OK_KEY", "x" * 5000),
    ):
        with pytest.raises(SkillEnvError):
            store.set("s/demo", name, value)
