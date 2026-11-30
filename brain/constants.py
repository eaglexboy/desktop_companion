"""Constants shared across the project. Standard library only: the resource sidecar imports this."""

from __future__ import annotations

# Storage sizes in bytes. Binary (1024-based), so KILOBYTE is a KiB, MEGABYTE a MiB, and so on.
KILOBYTE = 1024
MEGABYTE = 1024 * KILOBYTE
GIGABYTE = 1024 * MEGABYTE
TERABYTE = 1024 * GIGABYTE
