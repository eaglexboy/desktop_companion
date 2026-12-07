"""The companion's words when a task ends, and its offer to open the file."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from brain import pipeline
from brain.agents import report


@pytest.fixture
def state(monkeypatch):
    said = []

    async def say(state, language, text, *, provider, spoken, aloud=None):
        said.append((text, aloud))
        return "utt"

    monkeypatch.setattr(pipeline, "_say", say)
    return SimpleNamespace(
        said=said,
        file_offer=None,
        language=SimpleNamespace(autonomous=lambda: "en"),
        capacity=SimpleNamespace(dialogue_active=lambda: False),
        approvals=SimpleNamespace(pending=lambda: []),
    )


def _task(ended, summary="It began in 1991.", status="completed"):
    return SimpleNamespace(
        status=status,
        summary=summary,
        error="",
        goal="rename the photos.",
        report=ended,
        language="",
    )


async def test_a_question_gets_its_answer_and_an_offer(state):
    ended = report.Report("answer", "/w/t/answer.md", True)
    await pipeline.task_finished(state, _task(ended))
    text, aloud = state.said[0]
    assert "It began in 1991." in text and "/w/t/answer.md" in text
    assert "Should I open it" in text
    assert "/w/t" not in aloud and "Should I open it" in aloud
    assert state.file_offer[0] == "/w/t/answer.md"


async def test_an_action_is_reported_as_finished(state):
    ended = report.Report("action", "/w/out.txt", False)
    await pipeline.task_finished(state, _task(ended, summary="Done them."))
    assert state.said[0][0] == (
        "Finished: rename the photos. I saved it in /w/out.txt."
    )
    assert state.file_offer is None


async def test_a_finished_job_is_named_not_recited(state):
    ended = report.Report("action", name="counting the mentions")
    task = _task(ended)
    task.goal = "Save the page. Then count one word. Then count another."
    await pipeline.task_finished(state, task)
    assert state.said[0][0] == "Finished: counting the mentions."


def test_without_a_name_only_the_first_sentence_is_said():
    goal = "Save https://a.org/wiki/Linux to a file. Then count the words."
    assert pipeline._brief(goal) == "Save https://a.org/wiki/Linux to a file"


@pytest.mark.parametrize(
    ("reply", "key", "opened"),
    [
        ("yes", "task.opening", 1),
        ("no", "task.not_opened", 0),
        ("tell me a joke", None, 0),
    ],
)
async def test_the_next_message_answers_the_offer(
    state, monkeypatch, reply, key, opened
):
    calls = []
    monkeypatch.setattr(
        report, "open_file", lambda path: calls.append(path) or True
    )
    await pipeline.task_finished(
        state, _task(report.Report("answer", "/w/a.md", True))
    )
    assert pipeline._answer_file_offer(state, reply) == key
    assert len(calls) == opened
    assert pipeline._answer_file_offer(state, "yes") is None  # asked once


async def test_a_permission_question_is_answered_first(state):
    await pipeline.task_finished(
        state, _task(report.Report("answer", "/w/a.md", True))
    )
    state.approvals = SimpleNamespace(pending=lambda: [object()])
    assert pipeline._answer_file_offer(state, "yes") is None
    assert state.file_offer is not None


def test_what_was_asked_is_said_back_whole():
    goal = (
        "Fetch the page, take its last section and save it " * 4 + "to /w/x.md."
    )
    assert pipeline._brief(goal) == goal.rstrip(".")
    assert pipeline._brief("word " * 200).endswith("word and more")


async def test_an_address_is_shown_whole_and_said_by_its_site(state):
    task = _task(
        report.Report("answer"),
        summary="https://example.org/page is for examples.",
    )
    await pipeline.task_finished(state, task)
    text, aloud = state.said[0]
    assert text == "All done. https://example.org/page is for examples."
    assert aloud == "All done. example.org is for examples."


async def test_the_end_is_told_in_the_language_it_was_asked_in(state):
    task = _task(report.Report("answer"), summary="Es una artesania.")
    task.language = "es-mx"
    await pipeline.task_finished(state, task)
    assert not state.said[0][0].startswith("All done.")


async def test_with_nothing_to_say_done_is_said_once(state):
    await pipeline.task_finished(
        state, _task(report.Report("answer"), summary="done")
    )
    assert state.said[0][0] == "All done."
