"""How long a task is likely to take, for the companion and the status page.

Only said when it can be told. Two sources, the better first: how long the
latest completed tasks took (needs a few of them), and, once a running task has
done a couple of turns, its own pace. Never a promise: the task's own time limit
is what ends it.
"""

from __future__ import annotations

from statistics import median

MIN_HISTORY = 3  # completed tasks needed before their durations are trusted
MIN_TURNS = 2  # turns a running task needs before its pace says anything


def typical_s(durations: list[float]) -> float | None:
    """The usual length of a task, or None while there is too little to go on."""
    if len(durations) < MIN_HISTORY:
        return None
    return float(median(durations))


def remaining_s(
    *,
    typical: float | None,
    elapsed_s: float,
    turns_used: int,
    max_turns: int,
    timeout_s: float,
) -> float | None:
    """Seconds left for a running task. None if unknown. Zero means it has
    already taken longer than usual."""
    estimate = None
    if typical is not None:
        estimate = typical
    elif turns_used >= MIN_TURNS:
        # at its pace so far, if it used every turn it was allowed
        estimate = elapsed_s / turns_used * max_turns
    if estimate is None:
        return None
    return round(max(min(estimate, timeout_s) - elapsed_s, 0.0), 1)
