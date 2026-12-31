"""The shape of the files in `brain/locales/`: a misspelt section or key would
otherwise be ignored without a word."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from brain.locales import LOCALES, words

TOP = {
    "name", "native_name", "priority", "codes", "rtl", "script",
    "grammatical_gender",
}  # fmt: skip
SECTIONS = {
    "messages": None,  # checked by test_messages.py
    "language_names": None,  # name -> tag
    "gendered_lines": None,  # checked by test_messages.py
    "user_gender": {
        "leads", "tails", "feminine", "masculine", "neutral", "mentions",
    },
    "identify": {"stopwords", "accents"},
    "answers": {"allow_once", "always_allow", "deny", "yes", "no"},
    "stop": {"leads", "verbs", "tails"},
    "transcribe": {"asks"},
    "language_request": {"pin", "auto"},
    "advance": {
        "permission", "asking_lead", "asking_if", "asking_you", "harmless",
        "negation", "internet_verbs", "internet_nouns", "internet",
        "local_network", "write_verbs", "read_verbs", "possessives",
        "folder_words", "clause_breaks", "folders",
    },
    "revoke": {
        "lead_words", "end_words", "forget", "stop_allowing", "rest_kinds",
        "local_kind", "file_kind", "permission_nouns", "all_names",
        "articles", "skill_words",
    },
    "speech": {"clause_words", "cues", "action_verbs", "action_forms"},
    "search": {"filler", "endings"},
    "user_name": {"statements", "not_names"},
    "appearance": {
        "change_keywords", "revert_keywords", "rollback", "unlock_phrases",
        "generated_words", "switch_filler", "switch_words", "rebuild_words",
        "rebuild_targets", "promises", "version_in_request",
    },
}  # fmt: skip


@pytest.mark.parametrize("tag", sorted(LOCALES))
def test_only_known_sections_and_keys(tag):
    data = LOCALES[tag]
    assert data["name"] and data["native_name"]
    assert set(data) <= TOP | set(SECTIONS), set(data) - TOP - set(SECTIONS)
    for section, keys in SECTIONS.items():
        if keys is not None:
            assert set(data.get(section, {})) <= keys, f"{tag} [{section}]"


@pytest.mark.parametrize("tag", sorted(LOCALES))
def test_references_and_patterns(tag):
    data = LOCALES[tag]
    assert set(data.get("language_names", {}).values()) <= set(LOCALES)
    folders = data.get("advance", {}).get("folders", {})
    assert set(folders.values()) <= {
        "DOCUMENTS", "DOWNLOAD", "DESKTOP", "PICTURES", "MUSIC", "VIDEOS"
    }  # fmt: skip
    for pattern in data.get("language_request", {}).get("pin", ()):
        assert pattern.count("{language}") == 1
    for pattern, _sound in data.get("speech", {}).get("cues", ()):
        re.compile(pattern)
    for pattern in data.get("user_name", {}).get("statements", ()):
        assert pattern.count("{name}") == 1
        re.compile(pattern.replace("{name}", "(x)"))


def test_no_answer_means_both_yes_and_no():
    def said(*keys):
        return {w for key in keys for w in words("answers", key)}

    assert not said("deny") & said("allow_once", "always_allow")
    assert not said("allow_once") & said("always_allow")
    assert not said("yes") & said("no")


def test_clients_keep_no_list_of_right_to_left_languages():
    root = Path(__file__).resolve().parents[2]
    for client in ("overlay/qml/Main.qml", "status_page/static/js/overview.js"):
        assert "ar|he" not in (root / client).read_text(encoding="utf-8")
