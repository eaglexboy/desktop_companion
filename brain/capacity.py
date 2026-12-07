"""The Inference Capacity Governor (docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md, §3).

Decides when a request for the language model may start, so that an agent
working in the background can never make the companion slow to answer.

Each backend (the local server, each cloud provider) has a number of slots.
One is always the companion's: a companion turn (priority 0) never waits and
never counts against the others. Agents share the rest. A task the user asked
for (priority 1) goes before background work (priority 2), and background work
also waits while the user is typing or talking to the companion, or the
companion is speaking. With a single local slot and no cloud backend there is
no room for an agent at all; the user may then hand the whole companion over to
one task (Dedicated Task Mode), and may take it back at any time.

Limits come from the configuration, never from probing the backend. A cloud
provider that answers "too many requests" holds agents back for the time it
asked; the companion carries on (the pool fails over). Requests and tokens per
minute, where configured, hold agents back the same way.

Waiting is first come, first served within a priority, and nothing here polls:
a waiter is woken when something it waited for changes.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import itertools
import logging
import time
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass

from brain.events import emit

logger = logging.getLogger("deskmate.capacity")

COMPANION = 0  # a turn of the conversation: never waits
USER_TASK = 1  # something the user asked for
BACKGROUND = 2  # work nobody is waiting for
LOCAL = "local"
WINDOW_S = 60.0  # requests and tokens per minute are counted over this
# The overlay says when speech ends; if it never does (it closed, it crashed)
# the companion is not considered to be speaking for longer than this.
MAX_SPEECH_S = 120.0
DEFAULT_WAIT_S = 60.0


class CapacityTimeout(TimeoutError):
    """No slot became free in time."""


class NoRoom(CapacityTimeout):
    """The backend has no slot a task could ever have: only the companion's,
    and it is not lent."""


class DedicatedModeActive(RuntimeError):
    """The companion has been handed over to a task: it does not answer now."""


@dataclass(frozen=True)
class Backend:
    """What one backend can take at once. `slots` counts the companion's own;
    `requests_per_minute` and `tokens_per_minute` are 0 for no limit."""

    slots: int = 1
    requests_per_minute: int = 0
    tokens_per_minute: int = 0
    lend: bool = False  # the companion's own slot may be lent while it is idle

    @property
    def workers(self) -> int:
        return max(0, self.slots - 1)


@dataclass(frozen=True)
class Lease:
    task_id: str
    backend: str
    priority: int
    slot: int  # 0 is the companion's; a worker holding it has it on loan
    waited_s: float

    @property
    def on_loan(self) -> bool:
        return self.priority != COMPANION and self.slot == 0


def backends_from(llm) -> dict[str, Backend]:
    """The backends in a configuration (`Settings.llm`): the local server and
    every enabled cloud provider."""
    found = {
        LOCAL: Backend(
            llm.local.max_parallel_slots, lend=llm.local.lend_companion_slot
        )
    }
    for name, cfg in llm.cloud.items():
        if cfg.enabled:
            found[name] = Backend(
                cfg.max_concurrency,
                cfg.requests_per_minute,
                cfg.tokens_per_minute,
            )
    return found


@dataclass
class _Waiter:
    priority: int
    order: int
    task_id: str
    backend: str
    tokens: int
    future: asyncio.Future[Lease]
    since: float
    on_preempt: Callable[[], None] | None = None


class InferenceCapacityGovernor:
    def __init__(
        self,
        backends: Mapping[str, Backend],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._backends = dict(backends)
        self._clock = clock
        self._leases: dict[str, Lease] = {}  # worker leases, by task id
        self._companion_turns: collections.Counter[str] = collections.Counter()
        self._waiters: list[_Waiter] = []
        self._order = itertools.count()
        self._interacting = False
        self._speaking: dict[str, float] = {}  # utterance id -> when it began
        self._paused_until: dict[str, float] = {}
        self._requests: dict[str, collections.deque[float]] = {}
        self._tokens: dict[str, collections.deque[tuple[float, int]]] = {}
        self._wake: asyncio.TimerHandle | None = None
        self._dedicated: tuple[Lease, Callable[[], None]] | None = None
        self._preempt: dict[str, Callable[[], None]] = {}  # loans, by task id

    # --- configuration ------------------------------------------------------

    def configure(self, backends: Mapping[str, Backend]) -> None:
        """New limits, from a changed configuration. Work already running is
        left alone; waiting work is looked at again."""
        self._backends = dict(backends)
        self._dispatch()

    def backends(self) -> dict[str, Backend]:
        return dict(self._backends)

    def needs_dedicated_mode(self) -> bool:
        """True when no agent could ever run beside the companion: a single
        local slot and no cloud backend."""
        return (
            set(self._backends) == {LOCAL} and self._backends[LOCAL].slots <= 1
        )

    def needs_hand_over(self) -> bool:
        """True when a task could only run by handing the whole companion over
        to it: no room beside the companion, and its slot is not lent."""
        return self.needs_dedicated_mode() and not self._backends[LOCAL].lend

    def holds_dedicated(self, task_id: str) -> bool:
        return (
            self._dedicated is not None
            and self._dedicated[0].task_id == task_id
        )

    # --- what the user is doing ---------------------------------------------

    def set_interacting(self, active: bool) -> None:
        """The input bar is open or the microphone is recording."""
        if active != self._interacting:
            self._interacting = active
            if active:
                self._take_back_all()
            self._dispatch()

    def speech_started(self, utterance_id: str) -> None:
        if utterance_id not in self._speaking:
            self._speaking[utterance_id] = self._clock()
            self._take_back_all()

    def speech_finished(self, utterance_id: str) -> None:
        if self._speaking.pop(utterance_id, None) is not None:
            self._dispatch()

    def dialogue_active(self) -> bool:
        now = self._clock()
        for key, began in list(self._speaking.items()):
            if now - began >= MAX_SPEECH_S:
                del self._speaking[key]
        return self._interacting or bool(self._speaking)

    # --- slots ----------------------------------------------------------------

    def _backend(self, name: str) -> Backend:
        try:
            return self._backends[name]
        except KeyError:
            raise ValueError(f"no inference backend named {name!r}") from None

    def workers_in_use(self, backend: str) -> int:
        return sum(
            1 for lease in self._leases.values() if lease.backend == backend
        )

    def _free_slot(self, backend: str) -> int | None:
        taken = {
            lease.slot
            for lease in self._leases.values()
            if lease.backend == backend
        }
        return next(
            (
                s
                for s in range(1, self._backend(backend).slots)
                if s not in taken
            ),
            None,
        )

    async def acquire(
        self,
        priority: int,
        task_id: str,
        backend: str = LOCAL,
        *,
        tokens: int = 0,
        timeout_s: float = DEFAULT_WAIT_S,
        on_preempt: Callable[[], None] | None = None,
    ) -> Lease:
        """A slot for one request. The companion's own never waits. Raises
        CapacityTimeout if a task waited `timeout_s` for nothing, and
        DedicatedModeActive for a companion turn while it is handed over.

        A task that passes `on_preempt` may be lent the companion's slot while
        the companion is idle (where the backend allows it). The moment the
        companion needs it back, `on_preempt` is called: the task must stop its
        request at once and ask for a slot again."""
        spec = self._backend(backend)
        now = self._clock()
        if priority == COMPANION:
            if self._dedicated is not None:
                raise DedicatedModeActive("the companion is busy with a task")
            self._take_back(backend)
            self._companion_turns[backend] += 1
            self._note_request(backend, now, tokens)
            return Lease(task_id, backend, COMPANION, 0, 0.0)
        if task_id in self._leases or any(
            w.task_id == task_id for w in self._waiters
        ):
            raise ValueError(f"task {task_id!r} already holds or awaits a slot")
        if spec.workers == 0 and not (spec.lend and on_preempt):
            raise NoRoom(
                f"{backend} has no room for a task beside the companion"
            )
        waiter = _Waiter(
            priority,
            next(self._order),
            task_id,
            backend,
            tokens,
            asyncio.get_running_loop().create_future(),
            now,
            on_preempt,
        )
        self._waiters.append(waiter)
        self._dispatch()
        try:
            return await asyncio.wait_for(
                asyncio.shield(waiter.future), timeout_s
            )
        except (TimeoutError, asyncio.CancelledError) as exc:
            if waiter in self._waiters:
                self._waiters.remove(waiter)
            elif waiter.future.done() and not waiter.future.cancelled():
                self.release(waiter.future.result())  # granted as it gave up
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise CapacityTimeout(
                f"no inference slot for {task_id!r} within {timeout_s:g} s"
            ) from None

    def release(self, lease: Lease) -> None:
        if lease.priority == COMPANION:
            if self._companion_turns[lease.backend] > 0:
                self._companion_turns[lease.backend] -= 1
                self._dispatch()  # a loan may be possible again
            return
        if self._leases.get(lease.task_id) == lease:
            del self._leases[lease.task_id]
            self._preempt.pop(lease.task_id, None)
            if self._dedicated and self._dedicated[0] == lease:
                self._dedicated = None
            self._dispatch()

    @contextlib.asynccontextmanager
    async def slot(
        self,
        priority: int,
        task_id: str,
        backend: str = LOCAL,
        *,
        tokens: int = 0,
        timeout_s: float = DEFAULT_WAIT_S,
        on_preempt: Callable[[], None] | None = None,
    ) -> AsyncIterator[Lease]:
        lease = await self.acquire(
            priority,
            task_id,
            backend,
            tokens=tokens,
            timeout_s=timeout_s,
            on_preempt=on_preempt,
        )
        try:
            yield lease
        finally:
            self.release(lease)

    # --- rate limits ------------------------------------------------------------

    def rate_limited(self, backend: str, retry_after_s: float) -> None:
        """The provider said too many requests: no task starts on it for this
        long. The companion is not held back."""
        until = self._clock() + max(0.0, retry_after_s)
        if until > self._paused_until.get(backend, 0.0):
            self._paused_until[backend] = until
            emit(
                "capacity.rate_limited",
                {"backend": backend, "retry_after_s": retry_after_s},
            )

    def record_tokens(self, backend: str, tokens: int) -> None:
        """What a finished request really used, for the tokens-per-minute count."""
        if tokens > 0:
            self._tokens.setdefault(backend, collections.deque()).append(
                (self._clock(), tokens)
            )

    def _note_request(self, backend: str, now: float, tokens: int) -> None:
        self._requests.setdefault(backend, collections.deque()).append(now)
        if tokens > 0:
            self._tokens.setdefault(backend, collections.deque()).append(
                (now, tokens)
            )

    def _window(
        self, backend: str, now: float
    ) -> tuple[int, int, float | None]:
        """Requests and tokens in the last minute, and when the oldest leaves it."""
        requests = self._requests.get(backend, collections.deque())
        tokens = self._tokens.get(backend, collections.deque())
        while requests and now - requests[0] >= WINDOW_S:
            requests.popleft()
        while tokens and now - tokens[0][0] >= WINDOW_S:
            tokens.popleft()
        firsts = [requests[0]] if requests else []
        if tokens:
            firsts.append(tokens[0][0])
        oldest = min(firsts, default=None)
        return len(requests), sum(n for _, n in tokens), oldest

    # --- granting ---------------------------------------------------------------

    def _blocked_until(self, w: _Waiter, now: float) -> float | None:
        """None if the waiter may start now; else when to look again
        (infinity: not before something else changes)."""
        spec = self._backends.get(w.backend)
        if spec is None:
            return float("inf")
        if w.priority == BACKGROUND and self.dialogue_active():
            woken = [t + MAX_SPEECH_S for t in self._speaking.values()]
            return (
                min(woken) if woken and not self._interacting else float("inf")
            )
        if now < self._paused_until.get(w.backend, 0.0):
            return self._paused_until[w.backend]
        if self._pick_slot(w) is None:
            # A slot on loan is refused while someone is speaking; speech that
            # is never reported finished is forgotten after MAX_SPEECH_S, so
            # look again then (nothing else would wake this waiter).
            if self._speaking and not self._interacting:
                return min(self._speaking.values()) + MAX_SPEECH_S
            return float("inf")
        used_requests, used_tokens, oldest = self._window(w.backend, now)
        later = None if oldest is None else oldest + WINDOW_S
        over_requests = (
            spec.requests_per_minute
            and used_requests >= spec.requests_per_minute
        )
        over_tokens = (
            spec.tokens_per_minute
            and used_tokens
            and used_tokens + w.tokens > spec.tokens_per_minute
        )
        if over_requests or over_tokens:
            return later if later is not None else float("inf")
        return None

    def _dispatch(self) -> None:
        now = self._clock()
        look_again = float("inf")
        granted = True
        while granted:
            granted = False
            look_again = float("inf")
            for w in sorted(self._waiters, key=lambda x: (x.priority, x.order)):
                if w.future.done():
                    self._waiters.remove(w)
                    granted = True
                    break
                wait = self._blocked_until(w, now)
                if wait is not None:
                    look_again = min(look_again, wait)
                    continue
                slot = self._pick_slot(w)
                if slot is None:
                    continue
                lease = Lease(
                    w.task_id, w.backend, w.priority, slot, now - w.since
                )
                self._leases[w.task_id] = lease
                if lease.on_loan and w.on_preempt is not None:
                    self._preempt[w.task_id] = w.on_preempt
                self._note_request(w.backend, now, w.tokens)
                self._waiters.remove(w)
                w.future.set_result(lease)
                emit(
                    "capacity.granted",
                    {
                        "task": w.task_id,
                        "backend": w.backend,
                        "priority": w.priority,
                        "waited_s": round(lease.waited_s, 3),
                        "on_loan": lease.on_loan,
                    },
                )
                granted = True
                break
        self._schedule(look_again, now)

    def _schedule(self, look_again: float, now: float) -> None:
        if self._wake is not None:
            self._wake.cancel()
            self._wake = None
        if look_again == float("inf") or not self._waiters:
            return
        with contextlib.suppress(
            RuntimeError
        ):  # no running loop: nothing waits
            self._wake = asyncio.get_running_loop().call_later(
                max(0.0, look_again - now) + 0.01, self._dispatch
            )

    # --- lending the companion's slot ------------------------------------------

    def _pick_slot(self, w: _Waiter) -> int | None:
        """A worker slot if one is free; failing that, the companion's own on
        loan, if the backend lends it, the waiter can give it back at once,
        and the companion is neither in a turn nor in a conversation."""
        slot = self._free_slot(w.backend)
        if slot is not None:
            return slot
        spec = self._backends.get(w.backend)
        if (
            spec is not None
            and spec.lend
            and w.on_preempt is not None
            and self._dedicated is None
            and self._companion_turns[w.backend] == 0
            and not self.dialogue_active()
            and not any(
                lease.slot == 0 and lease.backend == w.backend
                for lease in self._leases.values()
            )
        ):
            return 0
        return None

    def _take_back(self, backend: str) -> None:
        """The companion needs its slot: every loan on `backend` ends now."""
        for task_id, lease in list(self._leases.items()):
            if lease.backend == backend and lease.on_loan:
                self._end_loan(task_id, lease)

    def _take_back_all(self) -> None:
        for task_id, lease in list(self._leases.items()):
            if lease.on_loan:
                self._end_loan(task_id, lease)

    def _end_loan(self, task_id: str, lease: Lease) -> None:
        if self._dedicated and self._dedicated[0] == lease:
            return  # a user-agreed hand-over is not a loan
        del self._leases[task_id]
        callback = self._preempt.pop(task_id, None)
        emit("capacity.preempted", {"task": task_id, "backend": lease.backend})
        if callback is not None:
            try:
                callback()
            except (
                Exception
            ):  # noqa: BLE001 -- a task that cannot stop must not stop the companion
                logger.warning("a task did not stop when its loan ended")

    def status(self) -> dict:
        """For the status page: how full each backend is and what holds work back."""
        now = self._clock()
        return {
            "dialogue_active": self.dialogue_active(),
            "dedicated": self.dedicated,
            "backends": {
                name: {
                    "slots": spec.slots,
                    "agent_slots": spec.workers,
                    "agents_running": self.workers_in_use(name),
                    "on_loan": sum(
                        1
                        for lease in self._leases.values()
                        if lease.backend == name and lease.on_loan
                    ),
                    "agents_waiting": sum(
                        1 for w in self._waiters if w.backend == name
                    ),
                    "paused_for_s": round(
                        max(0.0, self._paused_until.get(name, 0.0) - now), 1
                    ),
                }
                for name, spec in self._backends.items()
            },
        }

    # --- Dedicated Task Mode -------------------------------------------------------

    @property
    def dedicated(self) -> bool:
        return self._dedicated is not None

    def enter_dedicated(
        self, task_id: str, on_cancel: Callable[[], None]
    ) -> Lease:
        """Hands the companion's slot to one task, which the user agreed to.
        Only where nothing else could run (`needs_dedicated_mode`). While it
        lasts a companion turn raises DedicatedModeActive; `cancel_dedicated`
        stops the task by calling `on_cancel`, and releasing the lease ends it.
        """
        if not self.needs_dedicated_mode():
            raise ValueError(
                "this setup has room for tasks beside the companion"
            )
        if self._dedicated is not None:
            raise ValueError("the companion is already handed over")
        lease = Lease(task_id, LOCAL, USER_TASK, 0, 0.0)
        self._leases[task_id] = lease
        self._dedicated = (lease, on_cancel)
        emit("capacity.dedicated", {"task": task_id, "on": True})
        return lease

    def cancel_dedicated(self) -> bool:
        """The user takes the companion back: the task is stopped and the slot
        is the companion's again. False if it was not handed over."""
        if self._dedicated is None:
            return False
        lease, on_cancel = self._dedicated
        try:
            on_cancel()
        finally:
            self.release(lease)
            emit("capacity.dedicated", {"task": lease.task_id, "on": False})
        return True
