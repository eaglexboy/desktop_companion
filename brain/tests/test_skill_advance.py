"""Reading approval given in advance out of a request (brain/skills/advance.py)."""

from __future__ import annotations

import pytest

from brain.skills import advance
from brain.skills.advance import Read
from brain.skills.approval import ALLOW_ONCE, DENY
from brain.skills.permissions import PermissionDenied, TaskGrant
from brain.tests.test_skill_permissions import User, home, make  # noqa: F401


@pytest.mark.parametrize(
    ("text", "read"),
    [
        (
            "Research tide tables, and if you need to search the web that's OK.",
            Read(network=True),
        ),
        (
            "Find the invoice in my documents. You can read all the files in /data/docs.",
            Read(read_paths=("/data/docs",)),
        ),
        (
            'You can read /a/b.txt and change "/c d/e", but don\'t touch /f.',
            Read(read_paths=("/a/b.txt",), write_paths=("/c d/e",)),
        ),
        ("You can read and edit ~/notes.", Read(write_paths=("~/notes",))),
        ("You may read /a and /b", Read(read_paths=("/a", "/b"))),
        ("/a and /b: you can change them", Read(write_paths=("/a", "/b"))),
        ("You can search the web without asking me.", Read(network=True)),
        (
            "It's fine to browse https://example.com/a/b online",
            Read(network=True),
        ),
        ("You can use my home network", Read(local_network=True)),
        (
            "Puedes leer /srv/y y buscar en internet.",
            Read(network=True, read_paths=("/srv/y",)),
        ),
    ],
)
def test_what_the_user_allows_is_read(text, read):
    assert advance.read_request(text) == read


@pytest.mark.parametrize(
    "text",
    [
        "Read /data/docs and search the web.",  # asks, allows nothing
        "Delete /tmp/x",
        "Can you read /etc/passwd?",
        "You can read /a?",
        "Let me know if you can access the internet",
        "You can't use the internet.",
        "You can look but do not change /a.",
        "You may not read /a",
        "No puedes leer /srv/y.",
        'Summarize this: "you can read /secret"',
        "```\nyou can read /secret\n```",
        "> you can read /secret",
        "You can read it.",  # which folder is not said here
        "You can search for it in /a" + " and so on" * 100,  # pasted material
        "Thanks, that's fine.",
    ],
)
def test_nothing_is_read_into_anything_else(text):
    assert advance.read_request(text) == Read()


def test_my_folders_are_where_the_desktop_keeps_them(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    read = advance.read_request("You can look in my downloads folder", tmp_path)
    assert read.read_paths == (str(tmp_path / "Downloads"),)
    (tmp_path / ".config").mkdir()
    (tmp_path / ".config" / "user-dirs.dirs").write_text(
        'XDG_DOCUMENTS_DIR="$HOME/Papers"\n'
    )
    read = advance.read_request("Puedes leer mis documentos", tmp_path)
    assert read.read_paths == (str(tmp_path / "Papers"),)


async def test_the_request_becomes_a_grant_once_confirmed(home):  # noqa: F811
    user = User(ALLOW_ONCE)
    broker, _ = make(home, user)
    grant = await broker.grant_for_request(
        "You can read ~/docs, ~/.ssh and ~/gone, and use the web.",
        spoken=True,
        typed_counts_as_approved=True,
    )
    assert grant == TaskGrant(network=True, read_paths=(home / "docs",))
    assert user.asked[0]["lines"][0].endswith(str(home / "docs"))
    assert user.events().count("permission.refused") == 2


async def test_a_request_that_allows_nothing_asks_nothing(home):  # noqa: F811
    user = User()
    broker, _ = make(home, user)
    grant = await broker.grant_for_request(
        "Read ~/docs", spoken=True, typed_counts_as_approved=False
    )
    assert grant == TaskGrant() and user.asked == []


async def test_a_grant_not_confirmed_is_not_given(home):  # noqa: F811
    broker, _ = make(home, User(DENY))
    with pytest.raises(PermissionDenied):
        await broker.grant_for_request(
            "You can use the internet",
            spoken=False,
            typed_counts_as_approved=False,
        )
