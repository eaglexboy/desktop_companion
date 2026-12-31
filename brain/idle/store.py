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
MAX_WHY = 300
MAX_PROMPT = 60_000  # what a run was started with, kept whole as far as this
MAX_THINKING = 60_000  # one request's thinking, kept whole as far as this
THINKING = "thinking"
KEEP_THINKING = (
    300  # rows of thinking kept; the other notes are kept apart from them
)
KEEP_NOTES = 300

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
    flagged INTEGER NOT NULL DEFAULT 0,
    UNIQUE(skill_id, tool_name, target)
);
CREATE TABLE IF NOT EXISTS idle_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT,
    started_at REAL NOT NULL,
    kind TEXT NOT NULL,
    planner_tokens INTEGER NOT NULL DEFAULT 0,
    goal TEXT NOT NULL DEFAULT '',
    prompt TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS idle_wish_runs (
    wish_id INTEGER NOT NULL,
    run_id INTEGER NOT NULL,
    UNIQUE(wish_id, run_id)
);
CREATE TABLE IF NOT EXISTS idle_asks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    skill_id TEXT NOT NULL,
    decision TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idle_suggestions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL,
    why TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS idle_thoughts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    task_id TEXT NOT NULL DEFAULT ''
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
    # the skill is flagged and its files not reviewed: it cannot be approved for idle use yet
    flagged: bool = False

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
            "flagged": self.flagged,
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
            # a table made by an earlier version has no run to tell a note by
            have = {
                r["name"]
                for r in self._conn.execute("PRAGMA table_info(idle_thoughts)")
            }
            if "task_id" not in have:
                self._conn.execute(
                    "ALTER TABLE idle_thoughts ADD COLUMN task_id TEXT NOT NULL DEFAULT ''"
                )
            made = {
                r["name"]
                for r in self._conn.execute("PRAGMA table_info(idle_runs)")
            }
            if "prompt" not in made:
                self._conn.execute(
                    "ALTER TABLE idle_runs ADD COLUMN prompt TEXT NOT NULL DEFAULT ''"
                )
            wished = {
                r["name"]
                for r in self._conn.execute("PRAGMA table_info(idle_wishes)")
            }
            if "flagged" not in wished:
                self._conn.execute(
                    "ALTER TABLE idle_wishes ADD COLUMN flagged INTEGER NOT NULL DEFAULT 0"
                )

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
            bool(r["flagged"]),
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
        *,
        flagged: bool = False,
        run_id: int = 0,
    ) -> None:
        """Notes what a run needed and was refused. A wish already approved for
        other files of the skill goes back to pending; one the user dismissed
        stays dismissed (it is counted, not shown again). `flagged`: the skill
        has findings its files were not reviewed for, so it cannot be approved
        until they are."""
        now = self._clock()
        reason = " ".join(reason.split())[:MAX_TEXT]
        with self._lock, self._conn:
            for tool, target in items:
                self._conn.execute(
                    "INSERT INTO idle_wishes(skill_id, tool_name, target, fingerprint, status, count, reason,"
                    " first_seen, last_seen, flagged) VALUES (?,?,?,?,?,1,?,?,?,?)"
                    " ON CONFLICT(skill_id, tool_name, target) DO UPDATE SET count = count + 1,"
                    " last_seen = excluded.last_seen, reason = excluded.reason,"
                    " fingerprint = excluded.fingerprint, flagged = excluded.flagged,"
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
                        int(flagged),
                    ),
                )
                if run_id:  # remembered, so a run can show what it asked for
                    self._conn.execute(
                        "INSERT OR IGNORE INTO idle_wish_runs(wish_id, run_id) SELECT id, ? FROM idle_wishes"
                        " WHERE skill_id = ? AND tool_name = ? AND target = ?",
                        (run_id, skill_id, tool, target),
                    )
            # the list stays bounded: the oldest dismissed or pending go first
            self._conn.execute(
                "DELETE FROM idle_wishes WHERE status != 'approved' AND id NOT IN ("
                " SELECT id FROM idle_wishes WHERE status != 'approved' ORDER BY last_seen DESC LIMIT ?)",
                (self._limit,),
            )

    def wishes_of_run(self, run_id: int) -> list[Wish]:
        """What this run asked for and was refused (as the wishes are now, newest first)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT w.* FROM idle_wishes w JOIN idle_wish_runs r ON r.wish_id = w.id"
                " WHERE r.run_id = ? ORDER BY w.last_seen DESC, w.id DESC",
                (run_id,),
            ).fetchall()
        return [self._wish(r) for r in rows]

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

    # --- skills it would like to have --------------------------------------------------

    def suggest(
        self, ref: str, name: str, summary: str, url: str, why: str
    ) -> bool:
        """Remember a skill from the public hub it would like the user to look at. False if it is already
        listed (whatever the user did with it), so a dismissed one never comes back.
        """
        with self._lock, self._conn:
            return (
                self._conn.execute(
                    "INSERT OR IGNORE INTO idle_suggestions(ref, name, summary, url, why, status, ts)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (
                        ref,
                        name[:120],
                        summary[:400],
                        url,
                        why[:MAX_WHY],
                        PENDING,
                        self._clock(),
                    ),
                ).rowcount
                > 0
            )

    def suggestions(self, status: str | None = None) -> list[dict]:
        query = "SELECT id, ref, name, summary, url, why, status, ts FROM idle_suggestions"
        args: tuple = ()
        if status:
            query += " WHERE status = ?"
            args = (status,)
        with self._lock:
            rows = self._conn.execute(
                query + " ORDER BY id DESC LIMIT ?", (*args, self._limit)
            ).fetchall()
        return [dict(r) for r in rows]

    def decide_suggestion(self, suggestion_id: int, status: str) -> bool:
        if status not in (PENDING, DISMISSED):
            raise ValueError(status)
        with self._lock, self._conn:
            return (
                self._conn.execute(
                    "UPDATE idle_suggestions SET status = ? WHERE id = ?",
                    (status, suggestion_id),
                ).rowcount
                > 0
            )

    def forget_suggestion(self, suggestion_id: int) -> bool:
        with self._lock, self._conn:
            return (
                self._conn.execute(
                    "DELETE FROM idle_suggestions WHERE id = ?",
                    (suggestion_id,),
                ).rowcount
                > 0
            )

    def suggested_since(self, since: float) -> int:
        with self._lock:
            return self._conn.execute(
                "SELECT COUNT(*) FROM idle_suggestions WHERE ts >= ?", (since,)
            ).fetchone()[0]

    # --- runs and budgets --------------------------------------------------------------

    def start_run(
        self, kind: str, goal: str, *, planner_tokens: int = 0
    ) -> int:
        with self._lock, self._conn:
            return self._conn.execute(
                "INSERT INTO idle_runs(started_at, kind, planner_tokens, goal) VALUES (?,?,?,?)",
                (self._clock(), kind, planner_tokens, goal[:MAX_PROMPT]),
            ).lastrowid  # type: ignore[return-value]

    def attach_task(self, run_id: int, task_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE idle_runs SET task_id = ? WHERE id = ?",
                (task_id, run_id),
            )

    def keep_prompt(self, task_id: str, text: str) -> None:
        """Everything the model was first sent for a run, as it was sent."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE idle_runs SET prompt = ? WHERE task_id = ?",
                (text[:MAX_PROMPT], task_id),
            )

    def prompt_of(self, task_id: str) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT prompt FROM idle_runs WHERE task_id = ?", (task_id,)
            ).fetchone()
        return row["prompt"] if row else ""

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
                "SELECT id AS run_id, task_id, started_at, kind, planner_tokens, goal FROM idle_runs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    # --- asking the user ---------------------------------------------------------------

    def note_ask(self, skill_id: str, decision: str) -> None:
        """A question put to the user: "approved", "declined" or "unanswered"."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO idle_asks(ts, skill_id, decision) VALUES (?,?,?)",
                (self._clock(), skill_id, decision),
            )

    def asks_since(self, since: float) -> int:
        with self._lock:
            return self._conn.execute(
                "SELECT COUNT(*) FROM idle_asks WHERE ts >= ?", (since,)
            ).fetchone()[0]

    def last_ask_at(
        self, skill_id: str | None = None, decision: str | None = None
    ) -> float | None:
        """When the user was last asked, about any skill or one, and with one outcome or any."""
        with self._lock:
            r = self._conn.execute(
                "SELECT MAX(ts) AS t FROM idle_asks WHERE (?1 IS NULL OR skill_id = ?1) AND (?2 IS NULL OR decision = ?2)",
                (skill_id, decision),
            ).fetchone()
        return r["t"]

    # --- the private log ----------------------------------------------------------------

    def think(self, kind: str, text: str, *, task_id: str = "") -> None:
        """A note of its own. Thinking keeps its line breaks and is kept nearly
        whole; every other note is one short line."""
        whole = kind == THINKING
        text = (
            text.strip()[:MAX_THINKING]
            if whole
            else " ".join(text.split())[:MAX_TEXT]
        )
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO idle_thoughts(ts, kind, text, task_id) VALUES (?,?,?,?)",
                (self._clock(), kind, text, task_id),
            )
            for is_thinking, keep in ((1, KEEP_THINKING), (0, KEEP_NOTES)):
                self._conn.execute(
                    "DELETE FROM idle_thoughts WHERE (kind = ?1) = ?2 AND id NOT IN ("
                    " SELECT id FROM idle_thoughts WHERE (kind = ?1) = ?2 ORDER BY id DESC LIMIT ?3)",
                    (THINKING, is_thinking, keep),
                )

    def thoughts(
        self, limit: int = 20, *, notes_only: bool = False
    ) -> list[dict]:
        """The newest notes first; `notes_only` leaves out the thinking."""
        query = "SELECT ts, kind, text, task_id FROM idle_thoughts"
        args: tuple = ()
        if notes_only:
            query += " WHERE kind != ?"
            args = (THINKING,)
        with self._lock:
            rows = self._conn.execute(
                query + " ORDER BY id DESC LIMIT ?", (*args, limit)
            ).fetchall()
        return [dict(r) for r in rows]

    def thoughts_of(self, task_id: str) -> list[dict]:
        """Everything noted during one run, oldest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts, kind, text FROM idle_thoughts WHERE task_id = ? ORDER BY id",
                (task_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        self._conn.close()
