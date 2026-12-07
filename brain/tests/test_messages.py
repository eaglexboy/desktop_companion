"""The per-language files in `brain/locales/`."""

from __future__ import annotations

from string import Formatter

import pytest

from brain.language import normalize_language, primary_language
from brain.messages import CATALOGUE, GENDERED

TRANSLATIONS = sorted(set(CATALOGUE) - {"en"})


def _fields(template: str) -> set[str]:
    # Spanish writes the day part as an ending: {part_suffix} for {part}.
    return {
        "part" if name == "part_suffix" else name
        for _, name, _, _ in Formatter().parse(template)
        if name
    }


@pytest.mark.parametrize("tag", sorted(CATALOGUE))
def test_file_is_named_by_its_normalized_tag(tag):
    assert normalize_language(tag) == tag


@pytest.mark.parametrize("tag", TRANSLATIONS)
def test_translation_uses_the_english_keys_and_placeholders(tag):
    english = CATALOGUE["en"]
    for key, template in CATALOGUE[tag].items():
        assert key in english, f"{tag}: unknown key {key!r}"
        assert _fields(template) == _fields(english[key]), f"{tag}: {key}"


@pytest.mark.parametrize(
    "tag", [t for t in TRANSLATIONS if primary_language(t) == t]
)
def test_primary_language_is_complete(tag):
    assert set(CATALOGUE["en"]) - set(CATALOGUE[tag]) == set()


@pytest.mark.parametrize("tag", sorted(GENDERED))
def test_gendered_lines_vary_a_known_line_by_one_person(tag):
    for key, variants in GENDERED[tag].items():
        assert key in CATALOGUE[tag], f"{tag}: {key} has no neutral line"
        people = {name.split("_")[0] for name in variants}
        assert people in ({"self"}, {"user"}), f"{tag}: {key}"
        assert {n.split("_")[1] for n in variants} <= {"feminine", "masculine"}
        for line in variants.values():
            assert _fields(line) == _fields(CATALOGUE["en"][key])
