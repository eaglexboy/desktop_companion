"""Rotating file logging for every deskmate process (docs/ADR_WINDOWS_PORT.md
§2.8). Standard library only, so the resource sidecar can use it too
(brain/constants.py's own docstring: "the resource sidecar imports this").

Each process calls configure_logging(name) once, in place of calling
logging.basicConfig directly, so the Admin app and the installer can always
find a given process's log at a fixed, predictable path -- needed on
Windows, which has no journal a service manager fills in the way systemd's
does on Linux; kept the same on both platforms so the Admin app's own
log-reading code does not need two different mechanisms.
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from brain.constants import MEGABYTE, deskmate_log_dir

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
MAX_BYTES = 5 * MEGABYTE
BACKUP_COUNT = 3


def log_path(process_name: str) -> Path:
    return deskmate_log_dir() / f"{process_name}.log"


def configure_logging(process_name: str, level: int = logging.INFO) -> None:
    log_dir = deskmate_log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(
        log_dir / f"{process_name}.log",
        maxBytes=MAX_BYTES,
        backupCount=BACKUP_COUNT,
        encoding="utf-8",
    )
    logging.basicConfig(
        level=level,
        format=LOG_FORMAT,
        handlers=[logging.StreamHandler(), file_handler],
    )
