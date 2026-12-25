"""What the idle companion keeps (`idle_wishes`, `idle_runs`, `idle_thoughts` in state.db).

* A *wish* is one thing a skill needed while the companion was working alone and
  was refused, because nobody could be asked. The user reviews the list; an
  approved wish lets that skill have that access in later idle runs, and only
  there: it is not an "always allow" for the user's own requests. Approval is
  tied to the skill's files as they were, like an "always allow".
* A *run* is one thing it started, for the budgets.
* A *thought* is its private log of what it decided and how it went.

Same file as the other stores, its own connection.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from brain.skills.permissions import covers, describe

PENDING, APPROVED, DISMISSED = "pending", "approved", "dismissed"
DAY_S = 86_400.0
MAX_TEXT = 2000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS idle_wishes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    target TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    status TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 1,
    reason TEXT NOT NULL DEFAULT '',
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    UNIQUE(skill_id, tool_name, target)
);
CREATE TABLE IF NOT EXISTS idle_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT,
    started_at REAL NOT NULL,
    kind TEXT NOT NULL,
    planner_tokens INTEGER NOT NULL DEFAULT 0,
    goal TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS idle_thoughts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class Wish:
    id: int
    skill_id: str
    tool_name: str
    target: str
    status: str
    count: int
    reason: str
    first_seen: float
    last_seen: float
    fingerprint: str = ""

    def view(self) -> dict:
        return {
            "id": self.id,
            "skill_id": self.skill_id,
            "tool_name": self.tool_name,
            "target": self.target,
            "description": describe(self.tool_name, self.target),
            "status": self.status,
            "count": self.count,
            "reason": self.reason,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
        }


class IdleStore:
    def __init__(
        self,
        db_path: Path,
        *,
        limit: int = 200,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._clock = clock
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            db_path, check_same_thread=False, timeout=5.0
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._lock = threading.Lock()
        self._limit = limit
        with self._lock, self._conn:
            self._conn.executescript(_SCHEMA)

    # --- wishes ---------------------------------------------------------------------

    @staticmethod
    def _wish(r: sqlite3.Row) -> Wish:
        return Wish(
            r["id"],
            r["skill_id"],
            r["tool_name"],
            r["target"],
            r["status"],
            r["count"],
            r["reason"],
            r["first_seen"],
            r["last_seen"],
            r["fingerprint"],
        )

    def wishes(self, status: str | None = None) -> list[Wish]:
        query = "SELECT * FROM idle_wishes"
        args: tuple[str, ...] = ()
        if status is not None:
            query, args = query + " WHERE status = ?", (status,)
        with self._lock:
            rows = self._conn.execute(
                query + " ORDER BY last_seen DESC, id DESC", args
            ).fetchall()
        return [self._wish(r) for r in rows]

    def wish(
        self,
        skill_id: str,
        items: Iterable[tuple[str, str]],
        version: str,
        reason: str,
    ) -> None:
        """Notes what a run needed and was refused. A wish already approved for
        other files of the skill goes back to pending; one the user dismissed
        stays dismissed (it is counted, not shown again)."""
        now = self._clock()
        reason = " ".join(reason.split())[:MAX_TEXT]
        with self._lock, self._conn:
            for tool, target in items:
                self._conn.execute(
                    "INSERT INTO idle_wishes(skill_id, tool_name, target, fingerprint, status, count, reason,"
                    " first_seen, last_seen) VALUES (?,?,?,?,?,1,?,?,?)"
                    " ON CONFLICT(skill_id, tool_name, target) DO UPDATE SET count = count + 1,"
                    " last_seen = excluded.last_seen, reason = excluded.reason,"
                    " fingerprint = excluded.fingerprint,"
                    " status = CASE WHEN status = 'approved' AND idle_wishes.fingerprint != excluded.fingerprint"
                    " THEN 'pending' ELSE status END",
                    (
                        skill_id,
                        tool,
                        target,
                        version,
                        PENDING,
                        reason,
                        now,
                        now,
                    ),
                )
            # the list stays bounded: the oldest dismissed or pending go first
            self._conn.execute(
                "DELETE FROM idle_wishes WHERE status != 'approved' AND id NOT IN ("
                " SELECT id FROM idle_wishes WHERE status != 'approved' ORDER BY last_seen DESC LIMIT ?)",
                (self._limit,),
            )

    def approved(
        self, skill_id: str, items: Iterable[tuple[str, str]], version: str
    ) -> bool:
        """Whether every item is covered by an approved wish of this skill made
        for these very files."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT tool_name, target FROM idle_wishes WHERE skill_id = ? AND status = ? AND fingerprint = ?",
                (skill_id, APPROVED, version),
            ).fetchall()
        granted = [(r["tool_name"], r["target"]) for r in rows]
        wanted = list(items)
        return bool(wanted) and all(covers(t, g, granted) for t, g in wanted)

    def decide(self, wish_id: int, status: str) -> bool:
        if status not in (APPROVED, DISMISSED, PENDING):
            raise ValueError(status)
        with self._lock, self._conn:
            return (
                self._conn.execute(
                    "UPDATE idle_wishes SET status = ? WHERE id = ?",
                    (status, wish_id),
                ).rowcount
                > 0
            )

    def forget(self, wish_id: int) -> bool:
        with self._lock, self._conn:
            return (
                self._conn.execute(
                    "DELETE FROM idle_wishes WHERE id = ?", (wish_id,)
                ).rowcount
                > 0
            )

    # --- runs and budgets --------------------------------------------------------------

    def start_run(
        self, kind: str, goal: str, *, planner_tokens: int = 0
    ) -> int:
        with self._lock, self._conn:
            return self._conn.execute(
                "INSERT INTO idle_runs(started_at, kind, planner_tokens, goal) VALUES (?,?,?,?)",
                (self._clock(), kind, planner_tokens, goal[:MAX_TEXT]),
            ).lastrowid  # type: ignore[return-value]

    def attach_task(self, run_id: int, task_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE idle_runs SET task_id = ? WHERE id = ?",
                (task_id, run_id),
            )

    def last_run_at(self) -> float | None:
        with self._lock:
            r = self._conn.execute(
                "SELECT MAX(started_at) AS t FROM idle_runs"
            ).fetchone()
        return r["t"]

    def runs_since(self, since: float) -> int:
        with self._lock:
            return self._conn.execute(
                "SELECT COUNT(*) FROM idle_runs WHERE started_at >= ?",
                (since,),
            ).fetchone()[0]

    def tokens_used(self, kind: str, since: float | None = None) -> int:
        """Tokens spent on a backend kind ("local" or "cloud") since then (a
        rolling day by default): what the planner used plus what each task
        used so far, from the task table."""
        since = self._clock() - DAY_S if since is None else since
        with self._lock:
            planner = self._conn.execute(
                "SELECT COALESCE(SUM(planner_tokens), 0) FROM idle_runs WHERE kind = ? AND started_at >= ?",
                (kind, since),
            ).fetchone()[0]
            try:
                tasks = self._conn.execute(
                    "SELECT COALESCE(SUM(t.tokens_used), 0) FROM idle_runs r JOIN tasks t ON t.task_id = r.task_id"
                    " WHERE r.kind = ? AND r.started_at >= ?",
                    (kind, since),
                ).fetchone()[0]
            except sqlite3.OperationalError:  # no task table yet
                tasks = 0
        return int(planner + tasks)

    def runs(self, limit: int = 30) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM idle_runs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    # --- the private log ----------------------------------------------------------------

    def think(self, kind: str, text: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO idle_thoughts(ts, kind, text) VALUES (?,?,?)",
                (self._clock(), kind, " ".join(text.split())[:MAX_TEXT]),
            )
            self._conn.execute(
                "DELETE FROM idle_thoughts WHERE id NOT IN (SELECT id FROM idle_thoughts ORDER BY id DESC LIMIT 500)"
            )

    def thoughts(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts, kind, text FROM idle_thoughts ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        self._conn.close()
