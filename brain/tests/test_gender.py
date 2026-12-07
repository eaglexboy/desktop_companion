"""Grammatical gender (docs/ADR_MULTI_LANGUAGE_CHAT.md 2.12)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from brain import messages
from brain.agents.request import set_request
from brain.config import Gender, LanguageConfig, LanguageProfileConfig
from brain.language import TurnLanguage, detect_user_gender, gender_notes
from brain.personality.profiles import LanguageDoc
from brain.personality.state import PersonalityStore
from brain.skills.builtin import _set_user_gender


def _language(tmp_path, gender: Gender = "neutral"):
    store = PersonalityStore(tmp_path / "state.db", (), ())
    config = LanguageConfig(profile=LanguageProfileConfig(gender=gender))
    return TurnLanguage(config, store)


@pytest.mark.parametrize(
    "text,gender",
    [
        ("I'm a woman", "feminine"),
        ("Hi! By the way, I am a guy.", "masculine"),
        ("my pronouns are they/them", "neutral"),
        ("don't gender me", "neutral"),
        ("Por cierto, soy mujer", "feminine"),
        ("soy un hombre", "masculine"),
        ("trátame en femenino", "feminine"),
        ("No, soy hombre", "masculine"),
        ("I'm not a woman", None),
        ("no soy mujer", None),
        ("no I am a man", None),
        ("Do you think I'm a man?", None),
        ("if I'm a woman then so what", None),
        ("I'm a man of few words", None),
        ('She wrote "I am a man" on it', None),
        ("my friend is a woman", None),
        ("I'm a woman. Actually I'm a man.", None),
    ],
)
def test_only_a_plain_statement_about_oneself_counts(text, gender):
    assert detect_user_gender(text) == gender


def test_the_user_is_neutral_until_they_say_and_it_is_kept(tmp_path):
    language = _language(tmp_path)
    assert language.user_gender == "neutral"
    language.note_user_gender("soy mujer")
    language.note_user_gender("what's the weather?")
    assert language.user_gender == "feminine"
    assert _language(tmp_path).user_gender == "feminine"


def test_a_personality_sets_its_own_gender_over_the_global(tmp_path):
    language = _language(tmp_path, gender="masculine")
    language.set_character(LanguageDoc(gender="feminine"))
    assert language.genders()[0] == "feminine"
    language.set_character(LanguageDoc(code_switching=10))
    assert language.genders()[0] == "masculine"
    language.set_character(None)
    assert language.genders()[0] == "masculine"


def test_the_prompt_speaks_of_gender_only_where_the_language_marks_it():
    assert gender_notes("en", "feminine", "masculine") == []
    assert gender_notes("ja", "feminine", "masculine") == []
    mine, theirs = gender_notes("es-mx", "feminine", "neutral")
    assert "feminine grammatical forms about yourself" in mine
    assert "not to be assumed" in theirs
    mine, theirs = gender_notes("fr", "neutral", "masculine")
    assert "never use a gendered form about yourself" in mine
    assert "The user is masculine" in theirs


@pytest.mark.parametrize(
    "own,user,ready,reveal",
    [
        ("neutral", "neutral", "Aquí ando para", "¡Qué bueno"),
        ("feminine", "masculine", "lista", "¡Bienvenido"),
        ("masculine", "feminine", "listo", "¡Bienvenida"),
    ],
)
def test_lines_follow_both_genders(monkeypatch, own, user, ready, reveal):
    monkeypatch.setattr(messages, "_genders", lambda: (own, user))
    assert ready in messages.message(
        "es-mx", "greet.return.ready", part="evening"
    )
    assert messages.message("es-mx", "greet.reveal").startswith(reveal)
    assert messages.message("en", "greet.reveal").startswith("Welcome back")


async def test_the_models_action_needs_the_user_to_have_spoken_of_it(tmp_path):
    state = SimpleNamespace(language=_language(tmp_path))
    set_request("my name is Alex", spoken=False)
    assert "not changed" in await _set_user_gender(
        {"gender": "masculine"}, state
    )
    assert state.language.user_gender == "neutral"
    set_request("I go by she and her", spoken=False)
    await _set_user_gender({"gender": "feminine"}, state)
    assert state.language.user_gender == "feminine"
