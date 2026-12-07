"""SQLite-backed personality state: slow-drifting traits (who it is),
fast-decaying mood (how it's doing right now), a running memory-notes log
(things learned about the user/itself), a short interaction log that
brain/personality/reflect.py consumes periodically and marks done, and a
generic agent_state KV table reserved for future voice/appearance-evolution
accommodations.

Deliberately synchronous (sqlite3, no ORM) — this is small, local, and fast
enough that a simple blocking implementation is the right amount of
complexity here. Callers on the async side wrap calls in
``asyncio.to_thread`` where it matters (see brain/main.py).

The ``interactions`` table has a ``reflected`` column: nothing else in the
schema can distinguish "already reflected on" from "pending," and without
it ``reflect.py``'s whole "only look at new interactions" design has no way
to work at all.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from brain.events import emit

logger = logging.getLogger("deskmate.personality")

# Longest raw model reply kept per assistant turn (replies are a few hundred
# characters; this only stops a runaway generation filling the database).
RAW_REPLY_MAX_CHARS = 20_000

NEUTRAL_TRAIT = 50.0
NEUTRAL_MOOD = 50.0
# Placeholder default — the agent (or the user) can rename it later via
# set_identity_name(); every subsequent prompt build reads it back from here,
# so a chosen name actually sticks instead of resetting each call.
DEFAULT_NAME = "Deskmate"
_NAME_KEY = "name"
_PERSONA_KEY = "persona"

# Canonical agent_state keys -- reserved for future features (autonomous
# voice selection, avatar evolution staging). Never pre-seeded:
# get_agent_state() returns None until something actually writes one, so
# adding new state fields never requires a DDL migration.
AGENT_STATE_KEYS = (
    "current_voice_id",
    "previous_voice_id",
    "staged_voice_id",
    "voice_pinned",
    "staged_version",
    "last_redesign_timestamp",
    "base_template_since",
    "language_pin",  # a language the user asked for, or absent for auto-detect
    "last_language",  # the language of the most recent turn
    "active_personality",  # id of the loaded personality profile, or absent
    "user_gender",  # what the user said theirs is, or absent for neutral
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS traits (
    name TEXT PRIMARY KEY,
    value REAL NOT NULL DEFAULT 50.0
);
CREATE TABLE IF NOT EXISTS mood (
    name TEXT PRIMARY KEY,
    value REAL NOT NULL DEFAULT 50.0,
    baseline REAL NOT NULL DEFAULT 50.0,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS identity (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS interactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    role TEXT NOT NULL,          -- 'user' | 'assistant'
    text TEXT NOT NULL,
    provider TEXT,                -- which LLM server produced it (assistant turns)
    escalated INTEGER NOT NULL DEFAULT 0,
    reflected INTEGER NOT NULL DEFAULT 0
);
-- What the model actually returned for an assistant turn, before the reply
-- was parsed and cleaned for speech. `interactions.text` keeps the cleaned
-- text (that is what was said and shown); this is the evidence for debugging
-- the cleanup. A separate table, not a column, so an existing database needs
-- no ALTER (CREATE IF NOT EXISTS is the whole migration).
CREATE TABLE IF NOT EXISTS reply_raw (
    interaction_id INTEGER PRIMARY KEY REFERENCES interactions(id),
    raw TEXT NOT NULL
);
-- The actions an assistant turn took (skill name and arguments), so the conversation shown to the
-- model later says what was actually done, not only what was said.
CREATE TABLE IF NOT EXISTS reply_actions (
    interaction_id INTEGER PRIMARY KEY REFERENCES interactions(id),
    actions TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    note TEXT NOT NULL,
    -- 1 = a standing preference the user asked to always remember: put in every prompt, never pruned.
    pinned INTEGER NOT NULL DEFAULT 0
);
-- The live self-tier notes of the active personality (ADR_PERSONALITY_PROFILES 2.2): what this
-- character holds about its own experiences. `memories` stays the user tier.
CREATE TABLE IF NOT EXISTS self_memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    note TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_state (
    key TEXT PRIMARY KEY,
    value TEXT
);
-- Time series of mood/trait values, for the status page's timeline. Written
-- on every deliberate change, and otherwise only when the value has visibly
-- drifted (decay) or a few minutes have passed, so it stays small.
CREATE TABLE IF NOT EXISTS personality_history (
    ts REAL NOT NULL,
    kind TEXT NOT NULL,           -- 'mood' | 'traits'
    name TEXT NOT NULL,
    value REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_personality_history_ts ON personality_history(kind, ts);
"""

HISTORY_RETENTION_S = 30 * 24 * 3600.0
_HISTORY_MIN_DRIFT = 0.25
_HISTORY_MAX_GAP_S = 300.0


# The most pinned notes put in one prompt (the ones most relevant to the message). How many can
# be pinned is not limited.
MAX_STANDING_IN_PROMPT = 15


@dataclass
class MemoryNote:
    id: int
    ts: float
    note: str


def _brief_actions(actions: list[dict]) -> list[dict]:
    """Skill names and arguments, long text cut: enough to show what was done."""
    return [
        {
            "skill": str(a.get("skill", ""))[:80],
            "args": {
                str(k)[:40]: v[:300] if isinstance(v, str) else v
                for k, v in (a.get("args") or {}).items()
            },
        }
        for a in actions[:10]
    ]


class PersonalityStore:
    def __init__(
        self,
        db_path: Path,
        trait_names: tuple[str, ...],
        mood_names: tuple[str, ...],
        identity_name: str = DEFAULT_NAME,
    ) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            db_path, check_same_thread=False, timeout=5.0
        )
        self._conn.row_factory = sqlite3.Row
        # WAL: the status page and backup read state.db while the brain writes.
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(_SCHEMA)
        self._migrate()
        self._seed(trait_names, mood_names, identity_name)
        self._conn.commit()
        self._last_snapshot: dict[str, tuple[float, dict[str, float]]] = {}
        with self._conn:
            self._conn.execute(
                "DELETE FROM personality_history WHERE ts < ?",
                (time.time() - HISTORY_RETENTION_S,),
            )
        self._record("mood", self.get_mood(), {}, "startup")
        self._record("traits", self.get_traits(), {}, "startup")

    def _migrate(self) -> None:
        """Additive column changes. A row written before the column existed
        reads NULL, which callers treat as the default language."""
        columns = {
            r["name"]
            for r in self._conn.execute("PRAGMA table_info(interactions)")
        }
        if "language" not in columns:
            self._conn.execute(
                "ALTER TABLE interactions ADD COLUMN language TEXT"
            )
        memory_columns = {
            r["name"] for r in self._conn.execute("PRAGMA table_info(memories)")
        }
        if "pinned" not in memory_columns:
            self._conn.execute(
                "ALTER TABLE memories ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0"
            )

    def _record(
        self,
        kind: str,
        values: dict[str, float],
        deltas: dict[str, float],
        cause: str,
    ) -> None:
        """Announce a change on the event bus and, if it is worth a point on
        the timeline, persist it. Never raises: observation must not be able
        to break a mood update."""
        try:
            now = time.time()
            last = self._last_snapshot.get(kind)
            drifted = last is None or any(
                abs(v - last[1].get(n, v)) >= _HISTORY_MIN_DRIFT
                for n, v in values.items()
            )
            if (
                cause != "decay"
                or last is None
                or drifted
                or now - last[0] >= _HISTORY_MAX_GAP_S
            ):
                # Routine decay is announced only when it is also worth a point
                # on the timeline; per-minute drift of a few hundredths isn't.
                emit(
                    f"personality.{kind}",
                    {"values": values, "deltas": deltas, "cause": cause},
                )
                with self._conn:
                    self._conn.executemany(
                        "INSERT INTO personality_history(ts, kind, name, value) VALUES (?, ?, ?, ?)",
                        [(now, kind, n, v) for n, v in values.items()],
                    )
                self._last_snapshot[kind] = (now, dict(values))
        except Exception:
            logger.debug("could not record personality history", exc_info=True)

    def _seed(
        self,
        trait_names: tuple[str, ...],
        mood_names: tuple[str, ...],
        identity_name: str,
    ) -> None:
        now = time.time()
        with self._conn:
            for name in trait_names:
                self._conn.execute(
                    "INSERT OR IGNORE INTO traits(name, value) VALUES (?, ?)",
                    (name, NEUTRAL_TRAIT),
                )
            for name in mood_names:
                self._conn.execute(
                    "INSERT OR IGNORE INTO mood(name, value, baseline, updated_at) VALUES (?, ?, ?, ?)",
                    (name, NEUTRAL_MOOD, NEUTRAL_MOOD, now),
                )
            # INSERT OR IGNORE: only takes effect on a brand-new database.
            # Seeding (not UPSERT-ing) means a later autonomous self-rename
            # (set_identity_name()) persists across restarts instead of
            # being stomped back to whatever config.toml currently says.
            self._conn.execute(
                "INSERT OR IGNORE INTO identity(key, value) VALUES (?, ?)",
                (_NAME_KEY, identity_name),
            )

    # --- identity ---
    def get_identity_name(self) -> str:
        row = self._conn.execute(
            "SELECT value FROM identity WHERE key = ?", (_NAME_KEY,)
        ).fetchone()
        return row["value"] if row else DEFAULT_NAME

    def set_identity_name(self, name: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO identity(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (_NAME_KEY, name),
            )

    def get_persona(self) -> str:
        """The free-text description of who the companion is and how it speaks ("" if none)."""
        row = self._conn.execute(
            "SELECT value FROM identity WHERE key = ?", (_PERSONA_KEY,)
        ).fetchone()
        return row["value"] if row else ""

    def set_persona(self, persona: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO identity(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (_PERSONA_KEY, persona),
            )

    # --- traits (slow) ---
    def get_traits(self) -> dict[str, float]:
        rows = self._conn.execute("SELECT name, value FROM traits").fetchall()
        return {row["name"]: row["value"] for row in rows}

    def adjust_traits(
        self, deltas: dict[str, float], cause: str = ""
    ) -> dict[str, float]:
        """Apply small deltas, clamped to [0, 100]. Returns the new values."""
        with self._conn:
            for name, delta in deltas.items():
                self._conn.execute(
                    "UPDATE traits SET value = MAX(0, MIN(100, value + ?)) WHERE name = ?",
                    (delta, name),
                )
        values = self.get_traits()
        self._record("traits", values, deltas, cause or "adjust")
        return values

    # --- mood (fast, decays toward its own per-row baseline over time) ---
    def get_mood(self) -> dict[str, float]:
        rows = self._conn.execute("SELECT name, value FROM mood").fetchall()
        return {row["name"]: row["value"] for row in rows}

    def nudge_mood(
        self, deltas: dict[str, float], cause: str = ""
    ) -> dict[str, float]:
        now = time.time()
        with self._conn:
            for name, delta in deltas.items():
                self._conn.execute(
                    "UPDATE mood SET value = MAX(0, MIN(100, value + ?)), updated_at = ? WHERE name = ?",
                    (delta, now, name),
                )
        values = self.get_mood()
        self._record("mood", values, deltas, cause or "nudge")
        return values

    def decay_mood(self, half_life_s: float = 1800.0) -> dict[str, float]:
        """Exponentially relax each mood value toward its own ``baseline``
        column based on elapsed time since it was last touched. Call this
        before reading mood for anything user-facing (idle behavior
        weighting, tone). Baseline is baked into the row rather than passed
        as a runtime argument, so it can't drift out of sync between calls."""
        now = time.time()
        rows = self._conn.execute(
            "SELECT name, value, baseline, updated_at FROM mood"
        ).fetchall()
        with self._conn:
            for row in rows:
                elapsed = max(0.0, now - row["updated_at"])
                factor = (
                    0.5 ** (elapsed / half_life_s) if half_life_s > 0 else 0.0
                )
                new_value = (
                    row["baseline"] + (row["value"] - row["baseline"]) * factor
                )
                self._conn.execute(
                    "UPDATE mood SET value = ?, updated_at = ? WHERE name = ?",
                    (new_value, now, row["name"]),
                )
        values = self.get_mood()
        self._record("mood", values, {}, "decay")
        return values

    # --- memory notes (no weight column -- retrieval is recency + keyword
    # overlap, computed in brain/personality/prompts.py, not stored here) ---
    def add_memory_note(self, note: str, *, pinned: bool = False) -> int:
        """Stores a user-tier note and returns its id. A pinned one is a standing preference
        (see `pinned_memory_notes`)."""
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO memories(ts, note, pinned) VALUES (?, ?, ?)",
                (time.time(), note, int(pinned)),
            )
        return int(cur.lastrowid or 0)

    def recent_memory_notes(self, limit: int = 20) -> list[MemoryNote]:
        """The newest ordinary notes (pinned ones come from `pinned_memory_notes`, always)."""
        rows = self._conn.execute(
            "SELECT id, ts, note FROM memories WHERE pinned = 0 ORDER BY ts DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [MemoryNote(row["id"], row["ts"], row["note"]) for row in rows]

    def pinned_memory_notes(self) -> list[MemoryNote]:
        """Every standing preference, newest first. A prompt carries the most relevant few."""
        rows = self._conn.execute(
            "SELECT id, ts, note FROM memories WHERE pinned = 1 ORDER BY ts DESC, id DESC"
        ).fetchall()
        return [MemoryNote(row["id"], row["ts"], row["note"]) for row in rows]

    def count_pinned(self) -> int:
        return int(
            self._conn.execute(
                "SELECT COUNT(*) FROM memories WHERE pinned = 1"
            ).fetchone()[0]
        )

    def all_memory_notes(self) -> list[tuple[MemoryNote, bool]]:
        """Every user-tier note with whether it is pinned, newest first (for the pin tool)."""
        rows = self._conn.execute(
            "SELECT id, ts, note, pinned FROM memories ORDER BY ts DESC, id DESC"
        ).fetchall()
        return [
            (MemoryNote(r["id"], r["ts"], r["note"]), bool(r["pinned"]))
            for r in rows
        ]

    def set_memory_pinned(self, note_id: int, pinned: bool) -> bool:
        """Pins or unpins a note. False if there is no such note."""
        row = self._conn.execute(
            "SELECT pinned FROM memories WHERE id = ?", (note_id,)
        ).fetchone()
        if row is None:
            return False
        with self._conn:
            self._conn.execute(
                "UPDATE memories SET pinned = ? WHERE id = ?",
                (int(pinned), note_id),
            )
        return True

    def update_memory_note(self, note_id: int, note: str) -> None:
        """Rewrites a note in place (a changed preference), keeping it pinned if it was."""
        with self._conn:
            self._conn.execute(
                "UPDATE memories SET note = ?, ts = ? WHERE id = ?",
                (note, time.time(), note_id),
            )

    def prune_memory_notes(self, keep: int = 200) -> None:
        """Keeps the newest `keep` ordinary notes. A pinned note is never pruned."""
        with self._conn:
            self._conn.execute(
                "DELETE FROM memories WHERE pinned = 0 AND id NOT IN "
                "(SELECT id FROM memories WHERE pinned = 0 ORDER BY ts DESC LIMIT ?)",
                (keep,),
            )

    # --- self tier: the active personality's own notes (ADR_PERSONALITY_PROFILES 2.2) ---
    def add_self_note(self, note: str, ts: float | None = None) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO self_memories(ts, note) VALUES (?, ?)",
                (time.time() if ts is None else ts, note),
            )

    def recent_self_notes(self, limit: int = 20) -> list[MemoryNote]:
        rows = self._conn.execute(
            "SELECT id, ts, note FROM self_memories ORDER BY ts DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [MemoryNote(row["id"], row["ts"], row["note"]) for row in rows]

    def all_self_notes(self) -> list[MemoryNote]:
        """Every live self note, oldest first."""
        rows = self._conn.execute(
            "SELECT id, ts, note FROM self_memories ORDER BY ts ASC, id ASC"
        ).fetchall()
        return [MemoryNote(row["id"], row["ts"], row["note"]) for row in rows]

    def prune_self_notes(self, keep: int = 200) -> None:
        with self._conn:
            self._conn.execute(
                "DELETE FROM self_memories WHERE id NOT IN "
                "(SELECT id FROM self_memories ORDER BY ts DESC, id DESC LIMIT ?)",
                (keep,),
            )

    def set_traits(self, values: dict[str, float]) -> None:
        """Set the given traits outright (an edit from the personalities page)."""
        with self._conn:
            for name, value in values.items():
                self._conn.execute(
                    "UPDATE traits SET value = MAX(0, MIN(100, ?)) WHERE name = ?",
                    (value, name),
                )
        self._record("traits", self.get_traits(), {}, "edit")

    def replace_self_notes(self, notes: list[tuple[float, str]]) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM self_memories")
            self._conn.executemany(
                "INSERT INTO self_memories(ts, note) VALUES (?, ?)", notes
            )

    def replace_live_character(
        self,
        *,
        traits: dict[str, float],
        name: str,
        persona: str = "",
        self_notes: list[tuple[float, str]],
        agent_state: dict[str, str | None],
    ) -> None:
        """Make the stored character the live one, in one transaction (a personality load,
        ADR_PERSONALITY_PROFILES 2.4 step 4): traits (any not given go back to neutral), the
        name, mood back to its baselines, the self tier, and the given agent_state keys.
        """
        now = time.time()
        with self._conn:
            for row in self._conn.execute("SELECT name FROM traits").fetchall():
                value = max(
                    0.0,
                    min(100.0, float(traits.get(row["name"], NEUTRAL_TRAIT))),
                )
                self._conn.execute(
                    "UPDATE traits SET value = ? WHERE name = ?",
                    (value, row["name"]),
                )
            self._conn.execute(
                "INSERT INTO identity(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (_NAME_KEY, name),
            )
            self._conn.execute(
                "INSERT INTO identity(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (_PERSONA_KEY, persona),
            )
            self._conn.execute(
                "UPDATE mood SET value = baseline, updated_at = ?", (now,)
            )
            self._conn.execute("DELETE FROM self_memories")
            self._conn.executemany(
                "INSERT INTO self_memories(ts, note) VALUES (?, ?)", self_notes
            )
            for key, value in agent_state.items():
                self._conn.execute(
                    "INSERT INTO agent_state(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )
        self._record("traits", self.get_traits(), {}, "personality")
        self._record("mood", self.get_mood(), {}, "personality")

    # --- interaction log (feeds reflect.py) ---
    def log_interaction(
        self,
        role: str,
        text: str,
        *,
        provider: str | None = None,
        escalated: bool = False,
        raw_text: str | None = None,
        language: str | None = None,
        actions: list[dict] | None = None,
    ) -> int:
        """Returns the new row's id. `raw_text` is the model's reply as it came
        back, kept next to the cleaned `text` for comparison on the status
        page; capped, since it only exists to be read by a person."""
        with self._conn:
            cursor = self._conn.execute(
                "INSERT INTO interactions(ts, role, text, provider, escalated, language) VALUES (?, ?, ?, ?, ?, ?)",
                (time.time(), role, text, provider, int(escalated), language),
            )
            interaction_id = cursor.lastrowid
            if raw_text is not None:
                self._conn.execute(
                    "INSERT INTO reply_raw(interaction_id, raw) VALUES (?, ?)",
                    (interaction_id, raw_text[:RAW_REPLY_MAX_CHARS]),
                )
            if actions:
                self._conn.execute(
                    "INSERT INTO reply_actions(interaction_id, actions) VALUES (?, ?)",
                    (interaction_id, json.dumps(_brief_actions(actions))),
                )
        assert interaction_id is not None  # an INSERT always sets it
        return interaction_id

    def recent_conversation(
        self, limit: int = 12, max_age_s: float = 3600.0
    ) -> list[dict[str, str]]:
        """The latest chat turns, oldest first, as LLM messages. Call before
        logging the current user turn. Turns older than `max_age_s` are
        dropped (a new conversation, not a continuation), and the window
        always starts on a user turn since some providers reject otherwise."""
        rows = self._conn.execute(
            "SELECT i.role, i.text, a.actions FROM interactions i "
            "LEFT JOIN reply_actions a ON a.interaction_id = i.id "
            "WHERE i.ts >= ? ORDER BY i.id DESC LIMIT ?",
            (time.time() - max_age_s, limit),
        ).fetchall()
        messages = []
        for r in reversed(rows):
            message = {"role": r["role"], "content": r["text"]}
            if r["actions"]:
                message["do"] = json.loads(r["actions"])
            messages.append(message)
        while messages and messages[0]["role"] != "user":
            messages.pop(0)
        return messages

    def pending_interactions(self, limit: int = 200) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM interactions WHERE reflected = 0 ORDER BY ts ASC LIMIT ?",
            (limit,),
        ).fetchall()

    def mark_reflected(self, ids: list[int]) -> None:
        if not ids:
            return
        with self._conn:
            self._conn.executemany(
                "UPDATE interactions SET reflected = 1 WHERE id = ?",
                [(i,) for i in ids],
            )

    # --- agent_state (generic KV, V2+ accommodation -- see AGENT_STATE_KEYS) ---
    def get_agent_state(self, key: str) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM agent_state WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else None

    def set_agent_state(self, key: str, value: str | None) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO agent_state(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def close(self) -> None:
        self._conn.close()
