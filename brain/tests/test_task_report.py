"""What the user is told when a task ends, and the file that goes with it."""

from __future__ import annotations

import os

import pytest

from brain.agents import report


def test_a_short_answer_is_said_and_no_file_is_made(tmp_path):
    made = report.build(
        tmp_path / "a", kind="answer", summary="It is 42.", answer=""
    )
    assert made == report.Report("answer", "", False)
    assert not (tmp_path / "a").exists()


def test_a_fuller_answer_is_saved_and_offered(tmp_path):
    made = report.build(
        tmp_path / "a",
        kind="answer",
        summary="It began in 1991.",
        answer="# History\n\nIt began in 1991, when... and much more.",
    )
    assert made.openable and made.path.endswith("answer.md")
    assert "much more" in (tmp_path / "a" / "answer.md").read_text(
        encoding="utf-8"
    )


def test_an_answer_is_said_whole_and_can_still_be_read(tmp_path):
    summary = "It began like this. " * 40
    assert report.said_part(summary) == summary.strip()
    made = report.build(
        tmp_path / "a", kind="answer", summary=summary, answer=""
    )
    assert made.openable and made.path.endswith("answer.md")


def test_an_absurdly_long_summary_is_cut_at_a_sentence_and_kept_whole(
    tmp_path,
):
    summary = "This is one sentence. " * 400
    said = report.said_part(summary)
    assert len(said) <= report.MAX_SAID and said.endswith("sentence.")
    made = report.build(tmp_path / "a", kind="", summary=summary, answer="")
    assert (tmp_path / "a" / "answer.md").read_text(
        encoding="utf-8"
    ) == summary.strip() + "\n"
    assert made.openable


def test_a_file_the_task_changed_is_named_and_an_action_offers_nothing(
    tmp_path,
):
    new, old = tmp_path / "out.txt", tmp_path / "old.txt"
    new.write_text("x")
    old.write_text("x")
    os.utime(old, (1, 1))
    made = report.build(
        tmp_path / "a",
        kind="action",
        summary="Written.",
        answer="",
        written=[str(old), str(tmp_path / "missing"), str(new)],
        since=new.stat().st_mtime,
    )
    assert made == report.Report("action", str(new), False)
    looked_up = report.build(
        tmp_path / "a",
        kind="answer",
        summary="Here.",
        answer="",
        written=[str(new)],
    )
    assert looked_up.openable


@pytest.mark.parametrize("name", ["run.sh", "app.desktop", "page.html", "x"])
def test_nothing_that_could_run_is_opened(tmp_path, monkeypatch, name):
    started = []
    monkeypatch.setattr(
        report.subprocess, "Popen", lambda *a, **k: started.append(a)
    )
    (tmp_path / name).write_text("x")
    assert not report.open_file(str(tmp_path / name))
    assert not report.open_file(str(tmp_path / "gone.md"))
    assert not started


@pytest.mark.parametrize(
    ("text", "meant"),
    [
        ("Yes", True),
        ("yes, please.", True),
        ("Sí, ábrelo", True),
        ("no thanks", False),
        ("yes, and tell me a joke", None),
        ("open it?", None),
        ("what is the weather", None),
    ],
)
def test_only_a_plain_yes_or_no_answers_the_offer(text, meant):
    assert report.read_yes_no(text) is meant


def test_a_folder_the_task_wrote_in_is_named_by_the_file_it_made(tmp_path):
    folder = tmp_path / "out"
    folder.mkdir()
    (folder / "old.txt").write_text("x")
    os.utime(folder / "old.txt", (1, 1))
    (folder / "new.md").write_text("x")
    made = report.build(
        tmp_path / "a",
        kind="action",
        summary="Saved.",
        answer="",
        written=[str(folder)],
        since=(folder / "new.md").stat().st_mtime,
    )
    assert made.path == str(folder / "new.md")


def test_a_job_name_is_a_few_words_or_nothing():
    assert report.short_name(" renaming\nthe photos. ") == "renaming the photos"
    assert report.short_name("step " * 40) == ""
