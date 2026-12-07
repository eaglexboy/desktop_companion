"""Skills: the reply parser's forgiving-in-one-direction rule, the registry's validation, and the chat wiring."""

from __future__ import annotations

import pytest

from brain.skills.builtin import register_builtin
from brain.skills.registry import (
    Param,
    Skill,
    SkillCall,
    SkillError,
    SkillRegistry,
)
from brain.skills.reply import parse_reply


class FakeHub:
    def __init__(self):
        self.sent = []

    async def broadcast(self, kind, payload):
        self.sent.append((kind, payload))


class FakeStore:
    def __init__(self):
        self.notes = []

    def add_memory_note(self, note):
        self.notes.append(note)


class FakeState:
    def __init__(self):
        self.hub, self.store = FakeHub(), FakeStore()


# --- parse_reply -----------------------------------------------------------------


def test_structured_reply_splits_dialogue_from_actions():
    r = parse_reply(
        '{"say": "Hi there!", "do": [{"skill": "gesture", "args": {"name": "greet"}}]}'
    )
    assert r.structured and r.say == "Hi there!"
    assert [(a.skill, a.args) for a in r.actions] == [
        ("gesture", {"name": "greet"})
    ]


def test_code_fenced_json_and_surrounding_chatter_still_parse():
    r = parse_reply('Sure!\n```json\n{"say": "ok", "do": []}\n```')
    assert r.structured and r.say == "ok" and r.actions == []


def test_plain_text_is_all_dialogue_with_no_actions():
    r = parse_reply("Just chatting, no JSON here.")
    assert (
        not r.structured
        and r.say == "Just chatting, no JSON here."
        and r.actions == []
    )


def test_json_without_say_is_not_guessed_into_actions():
    r = parse_reply(
        '{"do": [{"skill": "change_look", "args": {"request": "x"}}]}'
    )
    assert not r.structured and r.actions == []


def test_a_code_sample_in_dialogue_does_not_become_actions():
    r = parse_reply('Here you go: {"name": "value"} is a dict.')
    assert not r.structured and r.actions == []


def test_malformed_do_entries_are_skipped():
    r = parse_reply(
        '{"say": "x", "do": ["gesture", {"args": {}}, {"skill": "remember", "args": "nope"}]}'
    )
    assert (
        r.structured
        and [a.skill for a in r.actions] == ["remember"]
        and r.actions[0].args == {}
    )


# --- registry --------------------------------------------------------------------


def _registry(**kw) -> SkillRegistry:
    reg = SkillRegistry(**kw)
    register_builtin(reg)
    return reg


def test_prompt_block_lists_enabled_skills_only():
    block = _registry(disabled={"change_look"}).prompt_block()
    assert (
        "gesture(name: greet|agree|disagree|celebrate|shrug|angry|hip_thrust)"
        in block
    )
    assert "change_look" not in block
    assert SkillRegistry().prompt_block() == ""


def test_validation_rejects_unknown_skills_and_bad_arguments():
    reg = _registry()
    with pytest.raises(SkillError):
        reg.validate(SkillCall("rm_rf", {}))
    with pytest.raises(SkillError):
        reg.validate(SkillCall("gesture", {"name": "backflip"}))
    with pytest.raises(SkillError):
        reg.validate(SkillCall("gesture", {"name": "greet", "extra": "x"}))
    with pytest.raises(SkillError):
        reg.validate(SkillCall("remember", {}))
    with pytest.raises(SkillError):
        reg.validate(SkillCall("remember", {"note": "x" * 1000}))
    assert reg.validate(SkillCall("gesture", {"name": " shrug "})) == {
        "name": "shrug"
    }


async def test_run_all_executes_valid_calls_and_refuses_the_rest():
    reg, state = _registry(max_actions=2), FakeState()
    calls = [
        SkillCall("gesture", {"name": "greet"}),
        SkillCall("nope", {}),
        SkillCall(
            "remember", {"note": "likes tea"}
        ),  # third: over the limit of 2
    ]
    results = await reg.run_all(calls, state)
    assert [r["ok"] for r in results] == [True, False]
    assert state.hub.sent == [
        (
            "play_gesture",
            {"name": "greet", "clip": "greet", "loop": False, "intensity": 0.5},
        )
    ]  # a store with no mood: resting
    assert state.store.notes == []


async def test_a_failing_skill_does_not_break_the_others():
    reg = SkillRegistry()

    async def boom(_a, _s):
        raise RuntimeError("bad")

    async def fine(_a, _s):
        return "done"

    reg.register(Skill("boom", "x", boom))
    reg.register(Skill("fine", "y", fine, (Param("q", "z", required=False),)))
    results = await reg.run_all(
        [SkillCall("boom", {}), SkillCall("fine", {})], FakeState()
    )
    assert [r["ok"] for r in results] == [False, True]
    assert "RuntimeError" in results[0]["error"]


def test_skills_config_parses_the_reserved_worker_key():
    from brain.config import Settings

    s = Settings.model_validate(
        {
            "storage": {"workspace_dir": "/tmp/a", "deploy_dir": "/tmp/b"},
            "llm": {"local": {"base_url": "http://x/v1", "model": "m"}},
            "skills": {"max_script_workers": 2, "disabled": ["change_look"]},
        }
    )
    assert (
        s.skills.enabled
        and s.skills.disabled == ["change_look"]
        and s.skills.max_script_workers == 2
    )


async def test_describe_reports_every_skill_with_usage_counters():
    reg, state = _registry(disabled={"change_look"}), FakeState()
    await reg.run_all(
        [
            SkillCall("gesture", {"name": "greet"}),
            SkillCall("gesture", {"name": "nope"}),
        ],
        state,
    )
    by_name = {s["name"]: s for s in reg.describe()}
    assert set(by_name) == {
        "gesture",
        "remember",
        "change_look",
        "revert_look",
        "set_language",
        "get_language",
        "auto_language",
        "set_user_gender",
        "unlock_look",
        "load_personality",
        "list_personalities",
        "save_personality",
        "create_personality",
        "transcribe_audio",
        "start_task",
        "task_status",
        "cancel_task",
    }
    assert (
        by_name["change_look"]["enabled"] is False
        and by_name["gesture"]["enabled"] is True
    )
    assert (by_name["gesture"]["calls"], by_name["gesture"]["refused"]) == (
        1,
        1,
    )
    assert by_name["gesture"]["params"][0]["enum"] == [
        "greet",
        "agree",
        "disagree",
        "celebrate",
        "shrug",
        "angry",
        "hip_thrust",
    ]
    assert (
        by_name["gesture"]["last_used"] is not None
        and by_name["remember"]["last_used"] is None
    )


def test_a_gesture_is_more_animated_when_the_companion_is_happy_and_less_when_it_is_low():
    from brain.skills.builtin import gesture_intensity

    class Store:
        def __init__(self, **mood):
            self.mood = {
                "energy": 50.0,
                "valence": 50.0,
                "stress": 50.0,
                **mood,
            }

        def get_mood(self):
            return self.mood

    class State:
        def __init__(self, **mood):
            self.store = Store(**mood)

    assert gesture_intensity(State()) == pytest.approx(0.5)
    assert (
        gesture_intensity(State(valence=85.0, energy=75.0)) > 0.65
    )  # very happy to see you
    assert (
        gesture_intensity(State(valence=20.0, energy=30.0, stress=70.0)) < 0.35
    )
    assert (
        gesture_intensity(State(valence=100.0, energy=100.0, stress=0.0)) <= 1.0
    )
    assert (
        gesture_intensity(object()) == 0.5
    )  # no store: a gesture never fails for want of a mood


def test_a_reply_cut_off_before_its_closing_brace_is_still_the_dialogue_not_the_raw_text():
    from brain.skills.reply import parse_reply

    cut = parse_reply('{"say": "Hey! *waves*", "do": []')
    assert (cut.say, cut.actions, cut.structured) == ("Hey! *waves*", [], True)

    gesture = parse_reply(
        '{"say": "ok", "do": [{"skill": "gesture", "args": {"name": "greet"}}]'
    )
    assert [a.skill for a in gesture.actions] == [
        "gesture"
    ]  # complete but for the closing brace


def test_a_reply_cut_off_inside_the_sentence_keeps_what_was_said_and_runs_nothing():
    from brain.skills.reply import parse_reply

    mid = parse_reply('{"say": "Hi, there')
    assert (mid.say, mid.actions) == ("Hi, there", [])

    half = parse_reply(
        '{"say": "ok", "do": [{"skill": "change_look", "args": {"request": "BMO'
    )
    assert (half.say, half.actions) == (
        "ok",
        [],
    )  # an action cut off in the middle is never guessed


def test_a_param_may_allow_longer_text_than_the_default():
    from brain.skills.registry import (
        MAX_STRING_ARG,
        Param,
        Skill,
        SkillCall,
        SkillRegistry,
    )

    async def handler(args, state):
        return "ok"

    registry = SkillRegistry()
    registry.register(
        Skill("long", "x", handler, (Param("goal", "g", max_chars=1000),))
    )
    registry.register(Skill("short", "x", handler, (Param("goal", "g"),)))
    text = "x" * (MAX_STRING_ARG + 50)
    assert registry.validate(SkillCall("long", {"goal": text}))["goal"] == text
    with pytest.raises(Exception, match="too long"):
        registry.validate(SkillCall("short", {"goal": text}))


def test_the_helper_hand_off_stays_on_while_an_installed_skill_is_enabled():
    from brain.skills.builtin import DELEGATION, register_builtin

    everything = SkillRegistry(disabled={"start_task", "gesture"})
    register_builtin(everything)
    assert everything.get("start_task") is None
    on = {"yes": True}
    everything.keep_on = lambda: DELEGATION if on["yes"] else frozenset()
    assert everything.get("start_task") is not None
    assert everything.get("task_status") is not None
    assert everything.get("gesture") is None  # only the hand-off is kept
    assert "start_task(" in everything.prompt_block()
    on["yes"] = False
    assert everything.get("start_task") is None


def test_with_every_built_in_off_and_no_installed_skill_the_model_just_talks():
    from brain.skills.builtin import register_builtin

    bare = SkillRegistry(disabled={"start_task"})
    register_builtin(bare)
    for each in list(bare._skills):
        bare._disabled.add(each)
    assert bare.prompt_block() == ""
