"""Text on the companion's screen: permission questions and the overlay's own
(docs/ADR_MULTI_LANGUAGE_CHAT.md 2.8)."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from brain import messages
from brain.agents.plan import floor
from brain.agents.proposal import _shown_reason
from brain.config import LanguageConfig
from brain.language import TurnLanguage
from brain.personality.state import PersonalityStore
from brain.skills import approval, permissions

OVERLAY = Path(__file__).resolve().parents[2] / "overlay" / "qml"


def _spanish(monkeypatch):
    monkeypatch.setattr(messages, "_interface", lambda: "es-mx")


async def test_a_question_keeps_one_language_buttons_and_all(monkeypatch):
    sent: list[dict] = []

    async def send(event, payload):
        if event == approval.REQUEST_EVENT:
            sent.append(payload)

    desk = approval.ApprovalDesk(send, lambda *a, **k: None)
    _spanish(monkeypatch)
    asking = asyncio.create_task(
        desk.ask(
            approval.Question(
                kind="test",
                skill="",
                title=messages.ui("ask.test.title"),
                lines=(permissions.describe("network", "internet", "es-mx"),),
            )
        )
    )
    while not sent:
        await asyncio.sleep(0)
    # the screen changes language while it waits: an overlay that reconnects
    # is still shown the question as it was asked
    monkeypatch.setattr(messages, "_interface", lambda: "en")
    for shown in (sent[0], desk.pending()[0]):
        assert shown["title"].startswith("Pregunta de prueba")
        assert shown["lines"] == ["Usar internet (cualquier sitio)"]
        assert shown["labels"]["deny"] == "Denegar"
        assert shown["labels"]["waiting"] == "Quedan {count} más."
        assert shown["rtl"] is False
    desk.answer(sent[0]["request_id"], approval.DENY)
    await asking


def test_every_button_label_is_also_an_answer_that_can_be_typed():
    for language in ("en", "es"):
        labels = messages.templates(language, "overlay.prompt.")
        for decision in approval.DECISIONS:
            assert approval.read_answer(labels[decision]) == decision


def test_a_permission_is_described_in_english_unless_asked(tmp_path):
    assert permissions.describe("network", "internet") == (
        "Use the internet (any site)"
    )
    assert str(tmp_path) in permissions.describe("read", str(tmp_path), "es")
    assert "carpeta" in permissions.describe("write", str(tmp_path), "es")


def test_oversight_reasons_are_translated_only_for_showing(
    monkeypatch, tmp_path
):
    step = {"tool": "run", "what": "tidy", "writes": ["/etc/x"], "skill": ""}
    (reason,) = floor([step], max_turns=20, working_area=tmp_path).reasons
    assert _shown_reason(reason) == reason
    _spanish(monkeypatch)
    assert _shown_reason(reason) == (
        "tidy: escribe fuera de la carpeta de la tarea"
    )
    assert _shown_reason("something new") == "something new"


def test_the_screen_follows_the_pin_else_the_home_language(tmp_path):
    store = PersonalityStore(tmp_path / "state.db", (), ())
    language = TurnLanguage(LanguageConfig(default="en"), store)
    changes: list[str] = []
    language.on_interface_change = lambda: changes.append(language.interface())
    language.resolve("Hola, quiero que me ayudes con esto, por favor.")
    assert language.interface() == "en"  # detection alone changes nothing
    language.set_pin("es_MX")
    language.set_pin(None)
    assert changes == ["es-mx", "en"]


def test_the_overlays_built_in_english_matches_the_catalogue():
    main = (OVERLAY / "Main.qml").read_text(encoding="utf-8")
    block = main.split("uiDefaults: ({", 1)[1].split("\n        })", 1)[0]
    built_in = dict(re.findall(r'"([\w.]+)": "([^"]*)"', block))
    catalogue = messages.templates("en", "overlay.")
    assert built_in == {
        key: line
        for key, line in catalogue.items()
        if not key.startswith("prompt.")
    }
    prompt = (OVERLAY / "PermissionPrompt.qml").read_text(encoding="utf-8")
    shown = dict(re.findall(r'label\("(\w+)", "([^"]*)"\)', prompt))
    assert shown == messages.templates("en", "overlay.prompt.")
