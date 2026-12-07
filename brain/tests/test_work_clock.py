"""Time spent waiting for the user does not count against a time limit."""

from __future__ import annotations

import asyncio

import pytest

from brain.skills.approval import ALLOW_ONCE, ApprovalDesk, Question
from brain.skills.work_clock import WorkClock, counting, waiting_for_user

LIMIT = 0.2
LONGER = 0.5


async def _wait_for_user(seconds: float = LONGER) -> None:
    with waiting_for_user():
        await asyncio.sleep(seconds)


async def test_work_over_the_limit_times_out():
    with pytest.raises(TimeoutError):
        async with WorkClock(LIMIT).running():
            await asyncio.sleep(LONGER)


async def test_waiting_for_the_user_does_not_count():
    clock = WorkClock(LIMIT)
    with counting(clock):
        async with clock.running():
            await _wait_for_user()


async def test_the_limit_still_applies_after_an_answer():
    clock = WorkClock(LIMIT)
    with counting(clock), pytest.raises(TimeoutError):
        async with clock.running():
            await _wait_for_user()
            await asyncio.sleep(LONGER)


async def test_time_worked_before_a_question_is_not_given_back():
    clock = WorkClock(0.4)
    with counting(clock), pytest.raises(TimeoutError):
        async with clock.running():
            await asyncio.sleep(0.25)
            await _wait_for_user()
            await asyncio.sleep(0.25)


async def test_it_runs_again_only_when_every_question_is_answered():
    clock = WorkClock(LIMIT)
    with counting(clock):
        async with clock.running():
            await asyncio.gather(_wait_for_user(0.1), _wait_for_user())


async def test_a_question_already_open_when_the_clock_starts():
    clock = WorkClock(LIMIT)
    clock.pause()
    async with clock.running():
        await asyncio.sleep(LONGER)
        clock.resume()


async def test_no_limit():
    clock = WorkClock(0)
    with counting(clock):
        async with clock.running():
            await _wait_for_user(0.01)


async def test_other_work_keeps_its_clock_running():
    mine, other = WorkClock(LIMIT), WorkClock(LIMIT)

    async def ask() -> None:
        with counting(mine):
            async with mine.running():
                await _wait_for_user()

    async def work() -> None:
        with counting(other):
            async with other.running():
                await asyncio.sleep(LONGER)

    asked, worked = await asyncio.gather(ask(), work(), return_exceptions=True)
    assert asked is None
    assert isinstance(worked, TimeoutError)


async def test_cancelling_while_a_question_is_open():
    clock = WorkClock(LIMIT)

    async def ask() -> None:
        with counting(clock):
            async with clock.running():
                await _wait_for_user(60)

    task = asyncio.create_task(ask())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_the_approval_desk_stops_the_clock():
    async def send(event: str, payload: dict) -> None:
        pass

    desk = ApprovalDesk(send, lambda event, **fields: None)
    clock = WorkClock(LIMIT)
    asyncio.get_running_loop().call_later(
        LONGER,
        lambda: desk.answer(desk.pending()[0]["request_id"], ALLOW_ONCE),
    )
    with counting(clock):
        async with clock.running():
            answer = await desk.ask(Question("access", "s", "May it?", ()))
    assert answer.allowed
