"""The audit log of what skills were allowed to do and did.

One JSON object per line in `<deploy_dir>/logs/skill_audit/YYYY-MM-DD.jsonl`
(UTC), only ever appended to, readable only by the user. Another process can
follow it to look for anomalies; the format is in docs/SPEC_BRAIN.md ("Skill
audit log"). No sandbox can be granted the directory.

Nothing here deletes old files.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

VERSION = 1


class AuditError(RuntimeError):
    """The log cannot be written. A skill must not run unrecorded."""


class AuditLog:
    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        try:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as exc:
            raise AuditError(
                f"cannot create the audit directory: {exc}"
            ) from exc

    def write(
        self, event: str, run: str | None = None, /, **fields: Any
    ) -> None:
        """Appends one record. `fields` never replace the record's own keys."""
        now = time.time()
        record = {
            **fields,
            "v": VERSION,
            "ts": round(now, 6),
            "run": run,
            "event": event,
        }
        line = json.dumps(record, default=str, separators=(",", ":")) + "\n"
        path = self.directory / time.strftime(
            "%Y-%m-%d.jsonl", time.gmtime(now)
        )
        try:
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                data = line.encode()
                while data:
                    data = data[os.write(fd, data) :]
            finally:
                os.close(fd)
        except OSError as exc:
            raise AuditError(
                f"cannot write the audit log {path}: {exc}"
            ) from exc
