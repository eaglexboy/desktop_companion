"""Tasks and what happened in them (`tasks` and `task_logs` in state.db,
docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md, section 6).

Same file as the other stores, its own connection. A task that was running when
the daemon stopped did not finish, and is marked so on the next start.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from brain.agents.report import Report

PENDING, RUNNING, COMPLETED, FAILED, CANCELLED = (
    "pending",
    "running",
    "completed",
    "failed",
    "cancelled",
)
FINISHED = (COMPLETED, FAILED, CANCELLED)
MAX_TEXT = 4000  # what is kept of one logged payload

_SCHEMA = """
CREATE TABLE IF NOT EXISTS plans (
    plan_id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    status TEXT NOT NULL,
    goal_description TEXT NOT NULL,
    total_tasks INTEGER NOT NULL,
    completed_tasks INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    plan_id TEXT,
    parent_task_id TEXT,
    depends_on TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    status TEXT NOT NULL,
    track TEXT NOT NULL,
    goal_description TEXT NOT NULL,
    skill_manifests TEXT NOT NULL,
    assigned_provider TEXT,
    turns_used INTEGER DEFAULT 0,
    max_turns INTEGER DEFAULT 10,
    max_tokens INTEGER DEFAULT 32000,
    tokens_used INTEGER DEFAULT 0,
    timeout_s REAL DEFAULT 300.0,
    result_summary TEXT,
    error_message TEXT,
    oversight TEXT,
    priority INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS task_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    ts REAL NOT NULL,
    step_number INTEGER NOT NULL,
    action_name TEXT NOT NULL,
    input_payload TEXT,
    output_payload TEXT
);
CREATE INDEX IF NOT EXISTS task_logs_by_task ON task_logs(task_id, id);
"""


@dataclass(frozen=True)
class Task:
    task_id: str
    created_at: float
    updated_at: float
    status: str
    goal: str
    skills: tuple[str, ...]
    provider: str | None
    turns_used: int
    max_turns: int
    tokens_used: int
    max_tokens: int
    timeout_s: float
    summary: str
    error: str
    oversight: dict
    priority: int
    plan_id: str | None = None
    parent_task_id: str | None = None
    depends_on: tuple[str, ...] = ()
    started_at: float | None = None
    finished_at: float | None = None
    track: str = "agent"
    command: tuple[str, ...] = ()
    access: dict = field(
        default_factory=dict
    )  # a script task's read, write, network
    report: Report | None = (
        None  # how it ended, for telling the user; not stored
    )
    language: str = ""  # the one the user asked in, to answer in; not stored

    def view(
        self, now: float | None = None, eta_s: float | None = None
    ) -> dict:
        now = time.time() if now is None else now
        running = self.status == RUNNING
        if self.started_at is None:
            elapsed = None
        else:
            elapsed = (self.finished_at or now) - self.started_at
        return {
            "task_id": self.task_id,
            "status": self.status,
            "goal": self.goal,
            "skills": list(self.skills),
            "provider": self.provider,
            "turns": f"{self.turns_used}/{self.max_turns}",
            "tokens": f"{self.tokens_used}/{self.max_tokens}",
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "summary": self.summary,
            "error": self.error,
            "oversight": self.oversight,
            "priority": self.priority,
            "plan_id": self.plan_id,
            "depends_on": list(self.depends_on),
            "track": self.track,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_s": None if elapsed is None else round(max(elapsed, 0), 1),
            "timeout_s": self.timeout_s,
            # what is left, if it can be told; "longer than usual" when the estimate has been passed
            "eta_s": eta_s if running else None,
        }


def _clip(value: object) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "..."


def _plan(row: sqlite3.Row) -> dict:
    plan = dict(row)
    try:
        plan["oversight"] = json.loads(plan.get("oversight") or "{}")
    except ValueError:
        plan["oversight"] = {}
    return plan


class TaskStore:
    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            db_path, check_same_thread=False, timeout=5.0
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._lock = threading.Lock()
        with self._lock, self._conn:
            self._conn.executescript(_SCHEMA)
            have = {
                r[1] for r in self._conn.execute("PRAGMA table_info(tasks)")
            }
            for column in ("started_at", "finished_at", "command", "access"):
                if column not in have:
                    self._conn.execute(
                        f"ALTER TABLE tasks ADD COLUMN {column} "
                        + (
                            "TEXT"
                            if column in ("command", "access")
                            else "REAL"
                        )
                    )
            if "oversight" not in {
                r[1] for r in self._conn.execute("PRAGMA table_info(plans)")
            }:
                self._conn.execute(
                    "ALTER TABLE plans ADD COLUMN oversight TEXT"
                )
            self._conn.execute(
                "UPDATE tasks SET status=?, error_message=?, updated_at=? "
                "WHERE status IN (?, ?)",
                (
                    FAILED,
                    "the daemon stopped before it finished",
                    time.time(),
                    PENDING,
                    RUNNING,
                ),
            )
            self._conn.execute(
                "UPDATE plans SET status = ?, updated_at = ? "
                "WHERE status IN (?, ?)",
                (FAILED, time.time(), "planning", "running"),
            )

    @staticmethod
    def _task(r: sqlite3.Row) -> Task:
        try:
            oversight = json.loads(r["oversight"] or "{}")
        except ValueError:
            oversight = {}
        return Task(
            r["task_id"],
            r["created_at"],
            r["updated_at"],
            r["status"],
            r["goal_description"],
            tuple(json.loads(r["skill_manifests"] or "[]")),
            r["assigned_provider"],
            r["turns_used"],
            r["max_turns"],
            r["tokens_used"],
            r["max_tokens"],
            r["timeout_s"],
            r["result_summary"] or "",
            r["error_message"] or "",
            oversight,
            r["priority"],
            r["plan_id"],
            r["parent_task_id"],
            tuple(json.loads(r["depends_on"] or "[]")),
            r["started_at"],
            r["finished_at"],
            r["track"],
            tuple(json.loads(r["command"] or "[]")),
            json.loads(r["access"] or "{}"),
        )

    def create(
        self,
        task_id: str,
        goal: str,
        *,
        max_turns: int,
        max_tokens: int,
        timeout_s: float,
        priority: int,
        skills: tuple[str, ...] = (),
        plan_id: str | None = None,
        parent_task_id: str | None = None,
        depends_on: tuple[str, ...] = (),
        track: str = "agent",
        command: tuple[str, ...] = (),
        access: dict | None = None,
    ) -> Task:
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO tasks(task_id, created_at, updated_at, status, track, goal_description, "
                "skill_manifests, max_turns, max_tokens, timeout_s, priority, plan_id, parent_task_id, depends_on, command, access) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    task_id,
                    now,
                    now,
                    PENDING,
                    track,
                    goal,
                    json.dumps(list(skills)),
                    max_turns,
                    max_tokens,
                    timeout_s,
                    priority,
                    plan_id,
                    parent_task_id,
                    json.dumps(list(depends_on)),
                    json.dumps(list(command)),
                    json.dumps(access or {}),
                ),
            )
        task = self.get(task_id)
        assert task is not None
        return task

    def get(self, task_id: str) -> Task | None:
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        return self._task(r) if r else None

    def list(self, limit: int = 50) -> list[Task]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tasks ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._task(r) for r in rows]

    def update(
        self,
        task_id: str,
        *,
        status: str | None = None,
        provider: str | None = None,
        turns_used: int | None = None,
        tokens_used: int | None = None,
        summary: str | None = None,
        error: str | None = None,
        oversight: dict | None = None,
        skills: tuple[str, ...] | None = None,
    ) -> None:
        columns = {
            "status": status,
            "assigned_provider": provider,
            "turns_used": turns_used,
            "tokens_used": tokens_used,
            "result_summary": summary,
            "error_message": error,
            "oversight": None if oversight is None else json.dumps(oversight),
            "skill_manifests": (
                None if skills is None else json.dumps(list(skills))
            ),
        }
        sets = {k: v for k, v in columns.items() if v is not None}
        if not sets:
            return
        if status == RUNNING:
            sets["started_at"] = time.time()
        elif status in FINISHED:
            sets["finished_at"] = time.time()
        names = ", ".join(f"{k} = ?" for k in sets)
        with self._lock, self._conn:
            self._conn.execute(
                f"UPDATE tasks SET {names}, updated_at = ? WHERE task_id = ?",
                (*sets.values(), time.time(), task_id),
            )

    def durations(self, limit: int = 20) -> list[float]:
        """How long the latest completed tasks took, newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT finished_at - started_at AS d FROM tasks WHERE status = ? "
                "AND started_at IS NOT NULL AND finished_at IS NOT NULL "
                "ORDER BY finished_at DESC LIMIT ?",
                (COMPLETED, limit),
            ).fetchall()
        return [r["d"] for r in rows if r["d"] is not None and r["d"] > 0]

    def log(
        self,
        task_id: str,
        step: int,
        action: str,
        request: object,
        result: object,
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO task_logs(task_id, ts, step_number, action_name, input_payload, output_payload) "
                "VALUES (?,?,?,?,?,?)",
                (
                    task_id,
                    time.time(),
                    step,
                    action,
                    _clip(request),
                    _clip(result),
                ),
            )

    def logs(self, task_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts, step_number, action_name, input_payload, output_payload "
                "FROM task_logs WHERE task_id = ? ORDER BY id",
                (task_id,),
            ).fetchall()
        return [
            {
                "ts": r["ts"],
                "step": r["step_number"],
                "action": r["action_name"],
                "input": r["input_payload"],
                "output": r["output_payload"],
            }
            for r in rows
        ]

    # --- plans (several tasks with dependencies; Phase 3) ----------------------

    def create_plan(
        self,
        plan_id: str,
        goal: str,
        total_tasks: int,
        oversight: dict | None = None,
    ) -> None:
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO plans(plan_id, created_at, updated_at, status, goal_description, total_tasks, oversight) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    plan_id,
                    now,
                    now,
                    "planning",
                    goal,
                    total_tasks,
                    json.dumps(oversight or {}),
                ),
            )

    def update_plan(self, plan_id: str, *, status: str | None = None) -> None:
        """Sets the status and recounts the finished tasks."""
        with self._lock, self._conn:
            if status is not None:
                self._conn.execute(
                    "UPDATE plans SET status = ? WHERE plan_id = ?",
                    (status, plan_id),
                )
            self._conn.execute(
                "UPDATE plans SET updated_at = ?, completed_tasks = "
                "(SELECT COUNT(*) FROM tasks WHERE plan_id = ? AND status = ?) WHERE plan_id = ?",
                (time.time(), plan_id, COMPLETED, plan_id),
            )

    def get_plan(self, plan_id: str) -> dict | None:
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM plans WHERE plan_id = ?", (plan_id,)
            ).fetchone()
        return _plan(r) if r else None

    def plans(self, limit: int = 20) -> list[dict]:
        """The latest plans, newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM plans ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [_plan(r) for r in rows]

    def planner_of(self, plan_id: str) -> str | None:
        """The task that proposed a plan."""
        with self._lock:
            r = self._conn.execute(
                "SELECT parent_task_id FROM tasks WHERE plan_id = ? LIMIT 1",
                (plan_id,),
            ).fetchone()
        return r[0] if r else None

    def plan_started_by(self, task_id: str) -> str | None:
        """The plan a task proposed, if it did."""
        with self._lock:
            r = self._conn.execute(
                "SELECT plan_id FROM tasks WHERE parent_task_id = ? "
                "AND plan_id IS NOT NULL LIMIT 1",
                (task_id,),
            ).fetchone()
        return r[0] if r else None

    def plan_tasks(self, plan_id: str) -> list[Task]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE plan_id = ? ORDER BY created_at, rowid",
                (plan_id,),
            ).fetchall()
        return [self._task(r) for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
