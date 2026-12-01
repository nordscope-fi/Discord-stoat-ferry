"""Tests for the shared migration-lock marker rules (#1668, S17)."""

from __future__ import annotations

from discord_ferry.core.lock_marker import (
    FERRY_LOCK_MARKER,
    LOCK_EXPIRY_SECONDS,
    description_too_long_message,
    lock_marker_text,
    scan_lock_marker,
    with_lock_marker,
)


def test_scan_without_marker_returns_description_unchanged() -> None:
    scan = scan_lock_marker("Hello", now=1000.0)
    assert scan.without_marker == "Hello"
    assert scan.lock_age is None


def test_scan_strips_a_parsed_marker_and_reports_its_age() -> None:
    scan = scan_lock_marker("Hello [FERRY_LOCK:900:host]", now=1000.0)
    assert scan.without_marker == "Hello"
    assert scan.lock_age == 100.0


def test_scan_leaves_an_unparseable_marker_in_place() -> None:
    scan = scan_lock_marker("Hello [FERRY_LOCK:abc:host]", now=1000.0)
    assert scan.without_marker == "Hello [FERRY_LOCK:abc:host]"
    assert scan.lock_age is None


def test_with_lock_marker_appends_after_one_space() -> None:
    marker = lock_marker_text(1700000000, "host")
    assert marker == f"{FERRY_LOCK_MARKER}1700000000:host]"
    assert with_lock_marker("Hello", marker) == f"Hello {marker}"
    assert with_lock_marker("", marker) == marker


def test_expiry_and_message_are_unchanged() -> None:
    assert LOCK_EXPIRY_SECONDS == 86400
    assert description_too_long_message(1010, 1024) == (
        "The server description is 1010 characters, too long to add the migration "
        "lock (Stoat allows 1024 in total). Shorten the server description."
    )
