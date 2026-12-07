"""Values a person gives a skill (an API key, the address of their own server),
kept apart from `config.toml` and from the skill's files.

A private file in the deployment folder (owner-only permissions; the sandbox can
never be granted that folder). Only the variables set for a skill reach that
skill's commands, and only there: never the daemon's own environment, never
another skill. The Admin app can set or clear a value but is never shown a
secret again; what was set is recorded in the audit log by name, never by value.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from brain.skills.needs import is_secret, name_problem

MAX_VALUE = 4096
MAX_PER_SKILL = 40


class SkillEnvError(ValueError):
    """The message is shown to the person."""


class SkillEnvStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()

    def _read(self) -> dict[str, dict[str, str]]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write(self, data: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        scratch = self._path.with_name(f".{self._path.name}.{os.getpid()}")
        fd = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        scratch.replace(self._path)

    def values(self, skill_id: str) -> dict[str, str]:
        with self._lock:
            return dict(self._read().get(skill_id, {}))

    def set(self, skill_id: str, name: str, value: str) -> None:
        problem = name_problem(name)
        if problem:
            raise SkillEnvError(problem)
        if (
            not value
            or len(value) > MAX_VALUE
            or any(c in value for c in "\x00\r\n")
        ):
            raise SkillEnvError(
                f"a value is 1 to {MAX_VALUE} characters on one line"
            )
        with self._lock:
            data = self._read()
            mine = data.setdefault(skill_id, {})
            if name not in mine and len(mine) >= MAX_PER_SKILL:
                raise SkillEnvError(f"at most {MAX_PER_SKILL} values per skill")
            mine[name] = value
            self._write(data)

    def clear(self, skill_id: str, name: str) -> None:
        with self._lock:
            data = self._read()
            if data.get(skill_id, {}).pop(name, None) is not None:
                if not data[skill_id]:
                    del data[skill_id]
                self._write(data)

    def describe(self, skill_id: str, needs: list[dict]) -> dict:
        """What the page may see: every need and whether it is set (a value only
        if it is not a secret), plus anything else set by hand."""
        mine = self.values(skill_id)
        rows = []
        for n in needs:
            name = n["name"]
            rows.append(
                {
                    **n,
                    "set": name in mine,
                    "value": (
                        mine[name] if name in mine and not n["secret"] else ""
                    ),
                }
            )
        known = {n["name"] for n in needs}
        extra = [
            {
                "name": k,
                "secret": is_secret(k),
                "required": False,
                "origin": "added by you",
                "set": True,
                "value": "" if is_secret(k) else v,
            }
            for k, v in mine.items()
            if k not in known
        ]
        return {"skill": skill_id, "needs": rows + extra}
