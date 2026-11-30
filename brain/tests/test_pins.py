"""Standing preferences: pinned notes, and the remember skill noticing a changed preference."""

from __future__ import annotations

import sqlite3

import pytest

from brain.config import MOOD_NAMES, TRAIT_NAMES
from brain.personality import pins
from brain.personality.state import MAX_STANDING_IN_PROMPT, PersonalityStore
from brain.pipeline import _standing_notes


@pytest.fixture
def store(tmp_path):
    s = PersonalityStore(tmp_path / "s.db", TRAIT_NAMES, MOOD_NAMES)
    yield s
    s.close()


class _Pool:
    """A model that answers with `reply` (or is absent)."""

    def __init__(self, reply: str | None = None):
        self.reply, self.asked = reply, []

    @property
    def is_empty(self) -> bool:
        return self.reply is None

    async def chat(self, messages, **_kw):
        self.asked.append(messages[0]["content"])
        return "stub", self.reply


def test_a_pinned_note_survives_pruning_and_stays_out_of_the_ordinary_list(
    store,
):
    pinned = store.add_memory_note("prefers metric units", pinned=True)
    for i in range(30):
        store.add_memory_note(f"note {i}")
    store.prune_memory_notes(keep=5)
    assert [n.id for n in store.pinned_memory_notes()] == [pinned]
    ordinary = [n.note for n in store.recent_memory_notes(50)]
    assert len(ordinary) == 5 and "prefers metric units" not in ordinary


def test_any_number_can_be_pinned_but_a_prompt_carries_the_most_relevant_fifteen(
    store,
):
    ids = [
        store.add_memory_note(f"topic{i} detail", pinned=True)
        for i in range(40)
    ]
    assert store.count_pinned() == 40
    # no message: the newest fifteen
    newest = _standing_notes(store)
    assert len(newest) == MAX_STANDING_IN_PROMPT == 15
    assert newest[0] == "topic39 detail"
    # a message about an older topic brings that note in, ahead of newer ones
    asked = _standing_notes(store, "what do you know about topic3?")
    assert len(asked) == 15 and asked[0] == "topic3 detail"
    # unpinning works, and an unknown id is reported
    assert store.set_memory_pinned(ids[0], False) and store.count_pinned() == 39
    assert store.set_memory_pinned(9999, True) is False


def test_an_older_database_gains_the_pinned_column(tmp_path):
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE memories (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, note TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO memories(ts, note) VALUES (1, 'likes tea')")
    conn.commit()
    conn.close()
    s = PersonalityStore(db, TRAIT_NAMES, MOOD_NAMES)
    try:
        assert [n.note for n in s.recent_memory_notes()] == ["likes tea"]
        assert s.set_memory_pinned(1, True)
        assert [n.note for n in s.pinned_memory_notes()] == ["likes tea"]
    finally:
        s.close()


async def test_always_remember_pins_and_a_plain_remember_does_not(store):
    pool = _Pool(None)
    assert "standing" in await pins.remember(
        store, pool, "call me Sam", always=True
    )
    assert await pins.remember(store, pool, "went to Lisbon") == "saved"
    assert [n.note for n in store.pinned_memory_notes()] == ["call me Sam"]
    assert [n.note for n in store.recent_memory_notes()] == ["went to Lisbon"]


async def test_a_changed_preference_rewrites_the_pinned_note_with_the_model(
    store,
):
    store.add_memory_note("Drinks coffee with milk", pinned=True)
    store.add_memory_note("Prefers metric units", pinned=True)
    pool = _Pool('{"replaces": 1}')
    result = await pins.remember(store, pool, "Now drinks coffee black")
    assert result.startswith("updated") and "with milk" in result
    assert {n.note for n in store.pinned_memory_notes()} == {
        "Prefers metric units",
        "Now drinks coffee black",
    }
    assert store.count_pinned() == 2  # rewritten in place, not added
    assert "1. Drinks coffee with milk" in pool.asked[0]


async def test_an_unrelated_note_is_kept_beside_the_pinned_ones(store):
    store.add_memory_note("Prefers metric units", pinned=True)
    await pins.remember(
        store, _Pool('{"replaces": null}'), "Has a dog called Rex"
    )
    assert [n.note for n in store.pinned_memory_notes()] == [
        "Prefers metric units"
    ]
    assert [n.note for n in store.recent_memory_notes()] == [
        "Has a dog called Rex"
    ]


async def test_without_a_model_a_close_restatement_still_updates_it(store):
    store.add_memory_note("Prefers dark mode in every app", pinned=True)
    result = await pins.remember(
        store, _Pool(None), "Prefers light mode in every app"
    )
    assert result.startswith("updated")
    assert [n.note for n in store.pinned_memory_notes()] == [
        "Prefers light mode in every app"
    ]
    # but an unrelated note is not mistaken for a change
    await pins.remember(store, _Pool(None), "Visited Lisbon last week")
    assert store.count_pinned() == 1


async def test_a_broken_judge_or_nonsense_answer_just_saves_the_note(store):
    store.add_memory_note("Prefers metric units", pinned=True)

    class Broken(_Pool):
        async def chat(self, *_a, **_kw):
            raise RuntimeError("down")

    await pins.remember(store, Broken("x"), "Has a cat called Mo")
    await pins.remember(store, _Pool('{"replaces": 7}'), "Likes jazz")
    assert store.count_pinned() == 1
    assert {n.note for n in store.recent_memory_notes()} == {
        "Has a cat called Mo",
        "Likes jazz",
    }


def test_the_pin_tool_lists_pins_and_unpins(
    store, tmp_path, monkeypatch, capsys
):
    a = store.add_memory_note("likes tea")
    from brain import config

    class _S:
        personality_db_path = tmp_path / "s.db"

        class personality:
            identity_name = "Deskmate"

    monkeypatch.setattr(config, "load_settings", lambda: _S)
    assert pins.main(["pin", str(a), "999"]) == 1  # 999 does not exist
    out = capsys.readouterr()
    assert f"{a}: pinned" in out.out and "no note 999" in out.err
    assert (
        pins.main(["list"]) == 0
        and "pinned  likes tea" in capsys.readouterr().out
    )
    assert pins.main(["unpin", str(a)]) == 0
