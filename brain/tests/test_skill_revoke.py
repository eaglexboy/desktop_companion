"""Taking permissions back by telling the companion (brain/skills/revoke.py)."""

from __future__ import annotations

import pytest

from brain.skills import revoke
from brain.skills.permissions import PermissionStore

NET = ("network", "internet")
LOCAL = ("network", "local")
READ = ("filesystem_read", "/data")


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("Forget my permissions for git", "git"),
        ("Pip, please revoke the permissions for pdf tools.", "pdf tools"),
        (
            "Can you remove all permissions from the arxiv skill?",
            "the arxiv skill",
        ),
        ("stop letting pdf-tools use the internet", "pdf-tools"),
        ("Olvida los permisos de git", "git"),
        ("forget all permissions", None),
        ("revoke all skill permissions, please", None),
        ("remove all permissions for every skill", None),
        ("Stop allowing all skills to use the internet", None),
    ],
)
def test_an_instruction_to_take_back_is_understood(text, name):
    request = revoke.parse(text)
    assert request is not None and request.name == name


@pytest.mark.parametrize(
    "text",
    [
        "don't forget my permissions for git",
        "How do I revoke permissions?",
        "Yesterday I had to revoke all permissions for an intern",
        "forget my permissions",  # whose?
        "forget it",
        "remove access",
        "what permissions does git have?",
    ],
)
def test_talk_about_permissions_is_left_to_the_conversation(text):
    assert revoke.parse(text) is None


def test_names_match_the_ways_a_skill_is_called():
    ids = ["local/pdf-tools", "repo/pdf-tools", "repo/arxiv"]
    aliases = {"repo/arxiv": "papers"}

    def found(name):
        return revoke.matching(name, ids, aliases)

    assert found("the PDF tools skill") == ids[:2]
    assert found("pdf-tools@repo") == found("repo/pdf-tools") == [ids[1]]
    assert found("papers") == ["repo/arxiv"]
    assert found("pdf") == found("") == []


@pytest.mark.parametrize(
    ("text", "left"),
    [
        ("forget all permissions for git", []),
        ("revoke internet access from git", [READ]),
        ("revoke local network access from git", [NET, READ]),
        ("revoke file access from git", [LOCAL, NET]),
        ("stop letting git use the internet", [READ]),
    ],
)
def test_only_the_kind_named_is_taken_back(tmp_path, text, left):
    store = PermissionStore(tmp_path / "state.db")
    store.add("local/git", [NET, LOCAL, READ], "f")
    store.add("local/other", [NET], "f")
    request = revoke.parse(text)
    assert request is not None
    revoke.revoke(store, ["local/git"], request.narrow)
    kept = [(p.tool_name, p.target) for p in store.list("local/git")]
    assert sorted(kept) == sorted(left)
    assert len(store.list("local/other")) == 1
