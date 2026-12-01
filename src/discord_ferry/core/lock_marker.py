"""The migration lock marker kept in a Stoat server description (S17).

One home for the rules, so the migration lock (`core/engine.py`) and the GUI
connection check (`migrator/connection_check.py`) cannot drift apart (#1668).
"""

from __future__ import annotations

from dataclasses import dataclass

FERRY_LOCK_MARKER = "[FERRY_LOCK:"
LOCK_EXPIRY_SECONDS = 86400  # 24 hours


@dataclass(frozen=True)
class LockMarkerScan:
    """A description with any parsed lock marker removed, and that marker's age."""

    without_marker: str
    lock_age: float | None


def scan_lock_marker(description: str, now: float) -> LockMarkerScan:
    """Find the first lock marker; strip it and report its age when its time parses."""
    lock_start = description.find(FERRY_LOCK_MARKER)
    if lock_start == -1:
        return LockMarkerScan(description, None)
    lock_end = description.find("]", lock_start)
    if lock_end == -1:
        return LockMarkerScan(description, None)
    marker = description[lock_start : lock_end + 1]
    parts = marker[len(FERRY_LOCK_MARKER) :].rstrip("]").split(":")
    try:
        lock_ts = float(parts[0])
    except (ValueError, IndexError):
        return LockMarkerScan(description, None)
    stripped = (description[:lock_start] + description[lock_end + 1 :]).strip()
    return LockMarkerScan(stripped, now - lock_ts)


def lock_marker_text(ts: int, hostname: str) -> str:
    """Build the marker text for a lock taken at ``ts`` by ``hostname``."""
    return f"{FERRY_LOCK_MARKER}{ts}:{hostname}]"


def with_lock_marker(description: str, marker: str) -> str:
    """Append the marker after one space, or return the marker alone."""
    return f"{description} {marker}".strip() if description else marker


def description_too_long_message(length: int, limit: int) -> str:
    """The refusal both the lock and the connection check show."""
    return (
        f"The server description is {length} characters, too long to add the migration "
        f"lock (Stoat allows {limit} in total). Shorten the server description."
    )
