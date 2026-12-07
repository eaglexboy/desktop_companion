"""The Inference Capacity Governor (brain/capacity.py)."""

from __future__ import annotations

import asyncio

import pytest

from brain.capacity import (
    BACKGROUND,
    COMPANION,
    LOCAL,
    MAX_SPEECH_S,
    USER_TASK,
    Backend,
    CapacityTimeout,
    DedicatedModeActive,
    InferenceCapacityGovernor,
)


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


def make(slots=2, **cloud):
    clock = Clock()
    backends = {LOCAL: Backend(slots)}
    backends.update(cloud)
    return InferenceCapacityGovernor(backends, clock), clock


async def _settle():
    await asyncio.sleep(0.01)


async def test_the_companion_never_waits_and_takes_no_agent_slot():
    gov, _ = make(slots=2)
    agent = await gov.acquire(BACKGROUND, "a")
    assert agent.slot == 1
    turns = [await gov.acquire(COMPANION, f"t{i}") for i in range(3)]
    assert all(t.slot == 0 and t.waited_s == 0 for t in turns)
    assert gov.workers_in_use(LOCAL) == 1
    for t in turns:
        gov.release(t)


async def test_one_slot_always_stays_the_companions():
    gov, _ = make(slots=3)
    a = await gov.acquire(BACKGROUND, "a")
    b = await gov.acquire(BACKGROUND, "b")
    assert {a.slot, b.slot} == {1, 2}
    third = asyncio.create_task(gov.acquire(BACKGROUND, "c"))
    await _settle()
    assert not third.done()
    gov.release(a)
    assert (await third).slot == a.slot


async def test_a_single_slot_has_no_room_for_a_task():
    gov, _ = make(slots=1)
    assert gov.needs_dedicated_mode()
    with pytest.raises(CapacityTimeout, match="no room"):
        await gov.acquire(USER_TASK, "a")


async def test_a_user_task_goes_before_background_work_and_order_is_first_come():
    gov, _ = make(slots=2)
    held = await gov.acquire(BACKGROUND, "held")
    order = []

    async def want(priority, name):
        async with gov.slot(priority, name):
            order.append(name)

    tasks = [
        asyncio.create_task(want(BACKGROUND, "bg1")),
        asyncio.create_task(want(BACKGROUND, "bg2")),
        asyncio.create_task(want(USER_TASK, "user")),
    ]
    await _settle()
    gov.release(held)
    await asyncio.gather(*tasks)
    assert order == ["user", "bg1", "bg2"]


async def test_background_waits_while_the_user_is_interacting_but_a_task_does_not():
    gov, _ = make(slots=3)
    gov.set_interacting(True)
    background = asyncio.create_task(gov.acquire(BACKGROUND, "bg"))
    user_task = await gov.acquire(USER_TASK, "user")
    await _settle()
    assert not background.done()
    gov.set_interacting(False)
    assert (await background).task_id == "bg"
    gov.release(user_task)


async def test_background_waits_while_the_companion_speaks():
    gov, _ = make(slots=2)
    gov.speech_started("utt_1")
    gov.speech_started("utt_1")  # again: still one
    waiting = asyncio.create_task(gov.acquire(BACKGROUND, "bg"))
    await _settle()
    assert not waiting.done()
    gov.speech_finished("utt_1")
    assert (await waiting).task_id == "bg"


async def test_speech_the_overlay_never_finishes_does_not_hold_work_back_forever():
    gov, clock = make(slots=2)
    gov.speech_started("utt_1")
    assert gov.dialogue_active()
    clock.now += MAX_SPEECH_S + 1
    assert not gov.dialogue_active()


async def test_a_task_that_waits_too_long_times_out_and_leaves_the_queue():
    gov, _ = make(slots=2)
    held = await gov.acquire(BACKGROUND, "held")
    with pytest.raises(CapacityTimeout):
        await gov.acquire(BACKGROUND, "late", timeout_s=0.05)
    gov.release(held)
    again = await gov.acquire(BACKGROUND, "late")  # not left behind as waiting
    assert again.slot == 1


async def test_a_cancelled_wait_leaves_the_queue_and_never_takes_a_slot():
    gov, _ = make(slots=2)
    held = await gov.acquire(BACKGROUND, "held")
    waiting = asyncio.create_task(gov.acquire(BACKGROUND, "gone"))
    await _settle()
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    gov.release(held)
    assert gov.workers_in_use(LOCAL) == 0


async def test_the_slot_is_released_when_the_work_fails():
    gov, _ = make(slots=2)
    with pytest.raises(RuntimeError):
        async with gov.slot(BACKGROUND, "a"):
            raise RuntimeError("boom")
    assert gov.workers_in_use(LOCAL) == 0


async def test_one_task_cannot_hold_two_slots():
    gov, _ = make(slots=3)
    await gov.acquire(BACKGROUND, "a")
    with pytest.raises(ValueError, match="already"):
        await gov.acquire(BACKGROUND, "a")


async def test_a_provider_that_says_slow_down_holds_agents_but_not_the_companion():
    gov = InferenceCapacityGovernor(
        {LOCAL: Backend(2), "cloud": Backend(3)}
    )  # the real clock: the wake-up is a real timer
    gov.rate_limited("cloud", 0.15)
    waiting = asyncio.create_task(gov.acquire(BACKGROUND, "bg", "cloud"))
    turn = await gov.acquire(COMPANION, "turn", "cloud")
    other = await gov.acquire(BACKGROUND, "other")  # a different backend
    await asyncio.sleep(0.05)
    assert not waiting.done() and turn.slot == 0 and other.backend == LOCAL
    lease = await asyncio.wait_for(waiting, 2)  # woken by itself, no polling
    assert lease.backend == "cloud" and lease.waited_s >= 0.1


async def test_requests_per_minute_hold_agents_until_the_window_moves():
    gov, clock = make(slots=2, cloud=Backend(5, requests_per_minute=2))
    leases = [await gov.acquire(BACKGROUND, f"t{i}", "cloud") for i in range(2)]
    for lease in leases:
        gov.release(lease)
    waiting = asyncio.create_task(gov.acquire(BACKGROUND, "third", "cloud"))
    await _settle()
    assert not waiting.done()
    clock.now += 61
    gov._dispatch()
    assert (await waiting).task_id == "third"


async def test_tokens_per_minute_count_what_was_asked_and_what_was_used():
    gov, clock = make(slots=2, cloud=Backend(5, tokens_per_minute=1000))
    first = await gov.acquire(BACKGROUND, "a", "cloud", tokens=600)
    gov.release(first)
    gov.record_tokens("cloud", 300)
    waiting = asyncio.create_task(
        gov.acquire(BACKGROUND, "b", "cloud", tokens=200)
    )
    await _settle()
    assert not waiting.done()  # 600 + 300 + 200 > 1000
    clock.now += 61
    gov._dispatch()
    assert (await waiting).task_id == "b"


async def test_an_unknown_backend_is_a_mistake_not_a_wait():
    gov, _ = make()
    with pytest.raises(ValueError, match="no inference backend"):
        await gov.acquire(BACKGROUND, "a", "nowhere")


async def test_a_changed_configuration_wakes_waiting_work():
    gov, _ = make(slots=2)
    held = await gov.acquire(BACKGROUND, "held")
    waiting = asyncio.create_task(gov.acquire(BACKGROUND, "bg"))
    await _settle()
    gov.configure({LOCAL: Backend(3)})
    assert (await waiting).slot == 2
    gov.release(held)


async def test_dedicated_mode_hands_over_the_companion_and_gives_it_back():
    gov, _ = make(slots=1)
    stopped = []
    lease = gov.enter_dedicated("big-task", lambda: stopped.append(True))
    assert gov.dedicated and lease.slot == 0
    with pytest.raises(DedicatedModeActive):
        await gov.acquire(COMPANION, "turn")
    assert gov.cancel_dedicated() is True
    assert stopped == [True] and not gov.dedicated
    assert (await gov.acquire(COMPANION, "turn")).slot == 0
    assert gov.cancel_dedicated() is False


async def test_dedicated_mode_ends_when_the_task_does():
    gov, _ = make(slots=1)
    lease = gov.enter_dedicated("t", lambda: None)
    gov.release(lease)
    assert not gov.dedicated
    await gov.acquire(COMPANION, "turn")


async def test_dedicated_mode_is_only_for_setups_with_no_other_room():
    for gov in (make(slots=2)[0], make(slots=1, cloud=Backend(2))[0]):
        assert not gov.needs_dedicated_mode()
        with pytest.raises(ValueError):
            gov.enter_dedicated("t", lambda: None)
    gov, _ = make(slots=1)
    gov.enter_dedicated("t", lambda: None)
    with pytest.raises(ValueError, match="already"):
        gov.enter_dedicated("u", lambda: None)


# --- lending the companion's slot ------------------------------------------------


def lender(slots=1):
    clock = Clock()
    return (
        InferenceCapacityGovernor({LOCAL: Backend(slots, lend=True)}, clock),
        clock,
    )


async def test_an_idle_companions_slot_is_lent_to_a_task_that_can_give_it_back():
    gov, _ = lender()
    stopped = []
    lease = await gov.acquire(
        USER_TASK, "t", on_preempt=lambda: stopped.append(1)
    )
    assert (lease.slot, lease.on_loan) == (0, True)
    assert gov.status()["backends"][LOCAL]["on_loan"] == 1
    # a task that cannot be interrupted is not given it
    with pytest.raises(CapacityTimeout):
        await gov.acquire(USER_TASK, "u", timeout_s=0.05)
    assert stopped == []


async def test_a_companion_turn_takes_the_slot_back_at_once():
    gov, _ = lender()
    stopped = []
    lease = await gov.acquire(
        BACKGROUND, "t", on_preempt=lambda: stopped.append("t")
    )
    turn = await gov.acquire(COMPANION, "turn")
    assert stopped == ["t"] and turn.waited_s == 0
    assert gov.workers_in_use(LOCAL) == 0
    gov.release(lease)  # releasing a revoked lease is harmless

    # not lent again while the turn runs; lent once it ends
    again = asyncio.create_task(
        gov.acquire(BACKGROUND, "t", on_preempt=lambda: None)
    )
    await _settle()
    assert not again.done()
    gov.release(turn)
    assert (await again).on_loan


async def test_typing_or_speech_ends_a_loan_and_holds_the_next_one_back():
    gov, _ = lender()
    stopped = []
    await gov.acquire(USER_TASK, "t", on_preempt=lambda: stopped.append(1))
    gov.set_interacting(True)
    assert stopped == [1]
    waiting = asyncio.create_task(
        gov.acquire(USER_TASK, "t", on_preempt=lambda: None)
    )
    await _settle()
    assert not waiting.done()  # even a user's task: the companion comes first
    gov.set_interacting(False)
    assert (await waiting).on_loan
    gov.speech_started("u1")
    assert gov.status()["backends"][LOCAL]["on_loan"] == 0


async def test_worker_slots_are_used_before_the_loan_and_a_loan_is_not_doubled():
    gov, _ = lender(slots=2)
    a = await gov.acquire(USER_TASK, "a", on_preempt=lambda: None)
    b = await gov.acquire(USER_TASK, "b", on_preempt=lambda: None)
    assert (a.slot, b.slot) == (1, 0)
    third = asyncio.create_task(
        gov.acquire(USER_TASK, "c", on_preempt=lambda: None)
    )
    await _settle()
    assert not third.done()
    third.cancel()


async def test_a_failing_stop_function_does_not_hold_the_companion_up():
    gov, _ = lender()

    def broken():
        raise RuntimeError("cannot stop")

    await gov.acquire(USER_TASK, "t", on_preempt=broken)
    turn = await gov.acquire(COMPANION, "turn")
    assert turn.slot == 0


async def test_a_backend_that_does_not_lend_keeps_the_slot_for_the_companion():
    gov, _ = make(slots=1)
    with pytest.raises(CapacityTimeout):
        await gov.acquire(USER_TASK, "t", on_preempt=lambda: None)


async def test_a_task_waiting_on_speech_that_never_ends_is_woken_when_it_is_forgotten(
    monkeypatch,
):
    from brain import capacity

    monkeypatch.setattr(capacity, "MAX_SPEECH_S", 0.2)
    gov = InferenceCapacityGovernor(
        {LOCAL: Backend(1, lend=True)}
    )  # real clock
    gov.speech_started("utt")  # the overlay crashed: no speech_finished comes
    waiting = asyncio.create_task(
        gov.acquire(USER_TASK, "t", on_preempt=lambda: None)
    )
    await asyncio.sleep(0.05)
    assert not waiting.done()
    lease = await asyncio.wait_for(waiting, 2)  # woken by itself
    assert lease.on_loan
