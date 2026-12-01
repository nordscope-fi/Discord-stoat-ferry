"""The shared Stoat address rule (#1807)."""

from __future__ import annotations

import pytest

from discord_ferry.core.stoat_address import stoat_address_problem

_Q = "The Stoat address must not contain '?'. Remove it and everything after it."
_H = "The Stoat address must not contain '#'. Remove it and everything after it."
_SPACE = "The Stoat address contains a space or an invisible character."
_SCHEME = "The Stoat address must start with http:// or https://."
_LOGIN = "The Stoat address must not contain a login name or password."
_HOST = "The Stoat address has no server name after http:// or https://."
_PORT = "The Stoat address has an invalid port number."
_INVALID = "The Stoat address is not a valid web address."

# Shared with tests/test_state.py, which runs the same rows against the late check.
REFUSED: list[tuple[str, str]] = [
    ("https://s.example/api?x=1", _Q),
    ("https://s.example/api?", _Q),
    ("https://s.example/api#a", _H),
    ("https://s.example/api#", _H),
    ("https://user:pw@s.example/api", _LOGIN),
    ("https://:pw@s.example/api", _LOGIN),
    ("https:///api", _HOST),
    ("https://s.example/a pi", _SPACE),
    (" https://s.example/api", _SPACE),
    ("https://s.example/api\t", _SPACE),
    ("ftp://s.example/api", _SCHEME),
    ("s.example/api", _SCHEME),
    ("", _SCHEME),
    ("https://s.example:abc/api", _PORT),
    ("https://[::1", _INVALID),
    ("https://[zz]/api", _INVALID),
    ("https://s.example/api\ud800", _INVALID),
    *[
        (f"https://s.example/api{char}", _SPACE)
        for char in (
            " ",  # no-break space
            " ",  # figure space
            "　",  # ideographic space
            " ",  # line separator
            " ",  # paragraph separator
            "​",  # zero-width space
            "⁠",  # word joiner
            "﻿",  # byte-order mark
            "‮",  # right-to-left override
        )
    ],
    ("https://s​example/api", _SPACE),
]
ACCEPTED: list[str] = [
    "https://stoat.chat/api",
    "https://stoat.chat/api/",
    "https://stoat.example:8443/api",
    "http://192.168.1.10/api",
    "http://[::1]:14702/api",
    "http://localhost:14702",
    "https://stöat.example/api",
]


@pytest.mark.parametrize(("address", "message"), REFUSED)
def test_refused_address_gets_its_message(address: str, message: str) -> None:
    assert stoat_address_problem(address) == message


@pytest.mark.parametrize("address", ["https://s.example/api?", "https://s.example/api#"])
def test_bare_query_and_fragment_are_refused(address: str) -> None:
    assert stoat_address_problem(address) is not None


@pytest.mark.parametrize("address", ACCEPTED)
def test_usable_address_passes(address: str) -> None:
    assert stoat_address_problem(address) is None


def test_no_message_repeats_the_address() -> None:
    secret = "https://alice:hunter2secret@s.example/api?x=1"
    for address, _ in [*REFUSED, (secret, "")]:
        message = stoat_address_problem(address) or ""
        for part in ("alice", "hunter2secret", "s.example", "[zz]", "abc"):
            assert part not in message, (address, message)
