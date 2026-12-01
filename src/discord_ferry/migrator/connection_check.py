"""Read-only connection checks for the GUI setup page (#1668, ADR-051).

Every check makes one attempt, follows no redirect, and reports a reason Ferry
wrote itself. No server response text reaches a reason, so no token can leak
through one. Requests go straight through the session and never through
``migrator.api._api_request``, so a failed press cannot move the migration's
module-level circuit breaker.
"""

from __future__ import annotations

import asyncio
import re
import socket
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

import aiohttp
from yarl import URL

from discord_ferry.core.credential_transport import credential_transport_allowed
from discord_ferry.core.http import new_session, proxy_hint, redact_url, tls_hint
from discord_ferry.core.lock_marker import (
    LOCK_EXPIRY_SECONDS,
    description_too_long_message,
    lock_marker_text,
    scan_lock_marker,
    with_lock_marker,
)
from discord_ferry.core.stoat_address import stoat_address_problem
from discord_ferry.discord.client import discord_get_once
from discord_ferry.migrator.api import SERVER_DESCRIPTION_MAX_CHARS
from discord_ferry.state import is_stoat_id

if TYPE_CHECKING:
    from collections.abc import Awaitable

CheckName = Literal[
    "stoat_address",
    "stoat_token",
    "stoat_server",
    "stoat_rights",
    "stoat_description",
    "discord_token",
    "discord_server",
]
CheckStatus = Literal["passed", "failed", "warning", "skipped"]

CHECK_ORDER: tuple[CheckName, ...] = (
    "stoat_address",
    "stoat_token",
    "stoat_server",
    "stoat_rights",
    "stoat_description",
    "discord_token",
    "discord_server",
)
CHECK_TIMEOUT_SECONDS = 15.0
_SERVER_CHECKS: tuple[CheckName, ...] = ("stoat_server", "stoat_rights", "stoat_description")


@dataclass(frozen=True)
class CheckResult:
    """One line of the connection report."""

    name: CheckName
    status: CheckStatus
    reason: str


Found = dict[CheckName, CheckResult]


def _set(found: Found, name: CheckName, status: CheckStatus, reason: str) -> None:
    found[name] = CheckResult(name, status, reason)


def _skip(found: Found, names: tuple[CheckName, ...], reason: str) -> None:
    for name in names:
        _set(found, name, "skipped", reason)


def _shared_status(status: int) -> tuple[CheckStatus, str] | None:
    """Map the statuses every check treats alike; None leaves the decision to the caller."""
    if 300 <= status < 400:
        return "failed", "The address redirected elsewhere; enter the final address"
    if status == 429:
        return "warning", "The server asked us to slow down, try again in a minute"
    if 500 <= status < 600:
        return "warning", "The server had a temporary problem, try again"
    return None


def _discord_shared_status(status: int) -> tuple[CheckStatus, str] | None:
    """As ``_shared_status``, but a user cannot change Discord's address (#1807)."""
    if 300 <= status < 400:
        return "failed", "Discord sent an unexpected redirect, try again later"
    return _shared_status(status)


def _unreachable(exc: aiohttp.ClientError, url: str) -> str:
    """Name only the scheme and host: a path can hold whatever the user typed, a token included."""
    try:
        shown = redact_url(URL(url).origin())
    except ValueError:
        shown = "this address"
    hint = proxy_hint(exc, target=shown) or tls_hint(exc) or ""
    return f"Couldn't reach {shown}{hint}"


async def _get(
    session: aiohttp.ClientSession, url: str, headers: dict[str, str] | None = None
) -> tuple[int, Any]:
    """One GET with redirects off; the body is parsed only for a 200."""
    async with session.get(url, headers=headers, allow_redirects=False) as response:
        body: Any = None
        if response.status == 200:
            try:
                body = await response.json(content_type=None)
            except ValueError:
                body = None
        return response.status, body


def _has_autumn(body: object) -> bool:
    if not isinstance(body, dict):
        return False
    features = body.get("features")
    autumn = features.get("autumn") if isinstance(features, dict) else None
    return isinstance(autumn, dict) and bool(autumn.get("url"))


async def _check_stoat(
    session: aiohttp.ClientSession,
    stoat_url: str,
    token: str,
    server_id: str | None,
    found: Found,
) -> None:
    problem = stoat_address_problem(stoat_url)
    if problem is not None:
        _set(found, "stoat_address", "failed", problem)
        _skip(found, ("stoat_token", *_SERVER_CHECKS), "Needs a usable Stoat address")
        return
    base = stoat_url.rstrip("/")
    root = f"{base}/"
    try:
        status, body = await _get(session, root)
    except aiohttp.ClientError as exc:
        _set(found, "stoat_address", "failed", _unreachable(exc, root))
        _skip(found, ("stoat_token", *_SERVER_CHECKS), "Needs a reachable Stoat address")
        return
    shared = _shared_status(status)
    if shared is not None:
        _set(found, "stoat_address", *shared)
    elif status != 200 or not _has_autumn(body):
        _set(found, "stoat_address", "failed", "This address doesn't look like a Stoat server")
    else:
        _set(found, "stoat_address", "passed", "Stoat answered")
    if found["stoat_address"].status != "passed":
        _skip(found, ("stoat_token", *_SERVER_CHECKS), "Needs a reachable Stoat address")
        return

    if not token:
        _skip(found, ("stoat_token", *_SERVER_CHECKS), "No Stoat token entered")
        return
    me_url = f"{base}/users/@me"
    if not credential_transport_allowed(me_url):
        _set(
            found,
            "stoat_token",
            "failed",
            "Tokens are only sent over HTTPS, or to this computer or a private network",
        )
        _skip(found, _SERVER_CHECKS, "Needs an accepted Stoat token")
        return
    try:
        status, body = await _get(session, me_url, {"x-session-token": token})
    except aiohttp.ClientError as exc:
        _set(found, "stoat_token", "failed", _unreachable(exc, me_url))
        _skip(found, _SERVER_CHECKS, "Needs an accepted Stoat token")
        return
    shared = _shared_status(status)
    if status == 401:
        _set(found, "stoat_token", "failed", "Stoat didn't accept this token")
    elif shared is not None:
        _set(found, "stoat_token", *shared)
    elif status != 200:
        _set(found, "stoat_token", "failed", f"Unexpected problem (HTTP {status})")
    else:
        _set(found, "stoat_token", "passed", "Stoat accepted the token")
    if found["stoat_token"].status != "passed":
        _skip(found, _SERVER_CHECKS, "Needs an accepted Stoat token")
        return

    if not server_id:
        _skip(found, _SERVER_CHECKS, "No existing server ID entered")
        return
    user_id = body.get("_id") if isinstance(body, dict) else None
    await _check_server(session, base, token, server_id, user_id, found)


async def _check_server(
    session: aiohttp.ClientSession,
    base: str,
    token: str,
    server_id: str,
    user_id: object,
    found: Found,
) -> None:
    if not is_stoat_id(server_id):
        # Never put an arbitrary typed value, such as a mistakenly pasted token, into a
        # request path where server and proxy logs would record it.
        _set(found, "stoat_server", "failed", "This doesn't look like a Stoat server ID")
        _skip(found, ("stoat_rights", "stoat_description"), "Needs the server")
        return
    url = f"{base}/servers/{server_id}"
    try:
        status, body = await _get(session, url, {"x-session-token": token})
    except aiohttp.ClientError as exc:
        _set(found, "stoat_server", "failed", _unreachable(exc, url))
        _skip(found, ("stoat_rights", "stoat_description"), "Needs the server")
        return
    shared = _shared_status(status)
    if status == 404:
        _set(found, "stoat_server", "failed", "No server with this ID")
    elif status in (401, 403):
        _set(found, "stoat_server", "failed", "This account can't see that server")
    elif shared is not None:
        _set(found, "stoat_server", *shared)
    elif status != 200 or not isinstance(body, dict):
        _set(found, "stoat_server", "failed", f"Unexpected problem (HTTP {status})")
    else:
        _set(found, "stoat_server", "passed", "The server exists")
    if found["stoat_server"].status != "passed" or not isinstance(body, dict):
        _skip(found, ("stoat_rights", "stoat_description"), "Needs the server")
        return

    if isinstance(user_id, str) and body.get("owner") == user_id:
        _set(found, "stoat_rights", "passed", "You own this server")
    else:
        _set(
            found,
            "stoat_rights",
            "warning",
            "Can't confirm this account's rights here; owning the server is the supported setup",
        )

    description = body.get("description") or ""
    if not isinstance(description, str):
        description = ""
    now = datetime.now(UTC).timestamp()
    scan = scan_lock_marker(description, now)
    if scan.lock_age is not None and scan.lock_age < LOCK_EXPIRY_SECONDS:
        _set(
            found,
            "stoat_description",
            "warning",
            f"Another migration is using this server (lock set {int(scan.lock_age)} seconds ago)",
        )
        return
    if scan.lock_age is not None:
        description = scan.without_marker
    candidate = with_lock_marker(description, lock_marker_text(int(now), socket.gethostname()))
    if len(candidate) > SERVER_DESCRIPTION_MAX_CHARS:
        _set(
            found,
            "stoat_description",
            "failed",
            description_too_long_message(len(description), SERVER_DESCRIPTION_MAX_CHARS),
        )
    else:
        _set(found, "stoat_description", "passed", "Room for the migration lock")


_DISCORD_CHECKS: tuple[CheckName, ...] = ("discord_token", "discord_server")
_DISCORD_ORIGIN = "https://discord.com"
_SNOWFLAKE = re.compile(r"[1-9][0-9]{16,19}")  # a real guild id: 17 to 20 digits, no leading zero


async def _check_discord(
    session: aiohttp.ClientSession,
    discord_token: str | None,
    discord_server_id: str | None,
    found: Found,
) -> None:
    if not discord_token:
        _skip(found, _DISCORD_CHECKS, "No Discord token entered")
        return
    try:
        status, _body = await discord_get_once(session, discord_token, "/users/@me")
    except aiohttp.ClientError as exc:
        _set(found, "discord_token", "failed", _unreachable(exc, _DISCORD_ORIGIN))
        _skip(found, ("discord_server",), "Needs an accepted Discord token")
        return
    shared = _discord_shared_status(status)
    if status == 401:
        _set(found, "discord_token", "failed", "Discord didn't accept this token")
    elif shared is not None:
        _set(found, "discord_token", *shared)
    elif status != 200:
        _set(found, "discord_token", "failed", f"Unexpected problem (HTTP {status})")
    else:
        _set(found, "discord_token", "passed", "Discord accepted the token")
    if found["discord_token"].status != "passed":
        _skip(found, ("discord_server",), "Needs an accepted Discord token")
        return
    if not discord_server_id:
        _skip(found, ("discord_server",), "No Discord server ID entered")
        return
    if _SNOWFLAKE.fullmatch(discord_server_id) is None:
        # Same reason as the Stoat server id: never put a typed value into a request path.
        _set(found, "discord_server", "failed", "This doesn't look like a Discord server ID")
        return
    try:
        status, _body = await discord_get_once(
            session, discord_token, f"/guilds/{discord_server_id}"
        )
    except aiohttp.ClientError as exc:
        _set(found, "discord_server", "failed", _unreachable(exc, _DISCORD_ORIGIN))
        return
    shared = _discord_shared_status(status)
    if status in (403, 404):
        _set(found, "discord_server", "failed", "This token can't see that Discord server")
    elif shared is not None:
        _set(found, "discord_server", *shared)
    elif status != 200:
        _set(found, "discord_server", "failed", f"Unexpected problem (HTTP {status})")
    else:
        _set(found, "discord_server", "passed", "The token can see this Discord server")


async def _guarded(group: tuple[CheckName, ...], found: Found, check: Awaitable[None]) -> None:
    """Run one group of checks; an unexpected error fails whatever it left unset."""
    try:
        await check
    except Exception as exc:  # noqa: BLE001 -- every check must report, never raise
        for name in group:
            if name not in found:
                _set(found, name, "failed", f"Unexpected problem ({type(exc).__name__})")


async def check_connection(
    stoat_url: str,
    token: str,
    server_id: str | None,
    discord_token: str | None,
    discord_server_id: str | None,
) -> list[CheckResult]:
    """Run every setup check once and return one result per name in ``CHECK_ORDER``."""
    found: Found = {}
    timed_out = False
    try:
        async with asyncio.timeout(CHECK_TIMEOUT_SECONDS), new_session() as session:
            # Concurrent, so a silent Stoat server cannot starve the Discord checks.
            await asyncio.gather(
                _guarded(
                    ("stoat_address", "stoat_token", *_SERVER_CHECKS),
                    found,
                    _check_stoat(session, stoat_url, token, server_id, found),
                ),
                _guarded(
                    _DISCORD_CHECKS,
                    found,
                    _check_discord(session, discord_token, discord_server_id, found),
                ),
            )
    except TimeoutError:
        timed_out = True
    pending = f"No answer within {CHECK_TIMEOUT_SECONDS:g} seconds" if timed_out else "Not checked"
    return [
        found.get(name) or CheckResult(name, "warning" if timed_out else "skipped", pending)
        for name in CHECK_ORDER
    ]
