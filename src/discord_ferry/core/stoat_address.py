"""Decide whether a Stoat address is safe to build requests from (#1807).

Ferry joins the address and a request path as plain text, so a ``?`` or ``#`` in the
address pushes every path into the query or fragment. This rule is shared by every
entry point and by the migration's late check in ``state._service_digest``.
No message repeats any part of the address, so a password typed into it never
reaches a screen or a log.
"""

from __future__ import annotations

import unicodedata
from urllib.parse import urlsplit

_SUBJECT = "The Stoat address"


def stoat_address_problem(url: str) -> str | None:
    """Return a plain sentence naming what is wrong with ``url``, or ``None`` if usable."""
    if any(
        ord(char) < 33 or ord(char) == 127 or char.isspace() or unicodedata.category(char) == "Cf"
        for char in url
    ):
        return f"{_SUBJECT} contains a space or an invisible character."
    try:
        url.encode("utf-8")
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"}:
            return f"{_SUBJECT} must start with http:// or https://."
        if "?" in url:
            return f"{_SUBJECT} must not contain '?'. Remove it and everything after it."
        if "#" in url:
            return f"{_SUBJECT} must not contain '#'. Remove it and everything after it."
        if parsed.username is not None:
            return f"{_SUBJECT} must not contain a login name or password."
        if not parsed.hostname:
            return f"{_SUBJECT} has no server name after http:// or https://."
    except (ValueError, UnicodeError):
        return f"{_SUBJECT} is not a valid web address."
    try:
        parsed.port  # noqa: B018 -- reading it raises ValueError for a non-numeric port
    except ValueError:
        return f"{_SUBJECT} has an invalid port number."
    return None
