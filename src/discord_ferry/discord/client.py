"""Async HTTP client for the Discord REST API (guild metadata only)."""

from __future__ import annotations

import asyncio
import json
import logging
import math
from typing import TYPE_CHECKING, Any, cast

import aiohttp

from discord_ferry import __version__
from discord_ferry.core.http import proxy_error_is_permanent, proxy_hint, read_bounded, tls_hint
from discord_ferry.discord.models import (
    DiscordChannel,
    DiscordRole,
    PermissionOverwrite,
    normalize_channel_position,
)
from discord_ferry.errors import DiscordAuthError, DiscordForbiddenError, MigrationError
from discord_ferry.uploader.autumn import get_tag_size_limit

if TYPE_CHECKING:
    from collections.abc import Mapping

logger = logging.getLogger(__name__)

DISCORD_API = "https://discord.com/api/v10"
DISCORD_API_USER_AGENT = (
    f"DiscordBot (https://github.com/nordscope-fi/Discord-stoat-ferry, {__version__})"
)
DISCORD_5XX_MAX_ATTEMPTS = 3
DISCORD_5XX_RETRY_DELAY_SECONDS = 1.0
_MAX_RETRIES = 3
_MAX_429_RETRIES = 5  # separate bounded budget for 429s (does not consume _MAX_RETRIES)
_MAX_RETRY_DELAY_SECONDS = 60  # cap any server/body-advertised 429 retry delay


async def fetch_guild(session: aiohttp.ClientSession, token: str, guild_id: str) -> dict[str, Any]:
    """Fetch the guild object from the Discord API.

    Args:
        session: An active aiohttp ClientSession.
        token: Discord user token (no "Bot " prefix).
        guild_id: Discord guild/server ID.

    Returns:
        Raw guild data dict.

    Raises:
        DiscordAuthError: On 401 Unauthorized.
        MigrationError: On other non-retryable errors.
    """
    return await _discord_get_object(session, token, f"/guilds/{guild_id}")


async def fetch_guild_roles(
    session: aiohttp.ClientSession, token: str, guild_id: str
) -> list[DiscordRole]:
    """Fetch all roles for a guild from the Discord API.

    Args:
        session: An active aiohttp ClientSession.
        token: Discord user token (no "Bot " prefix).
        guild_id: Discord guild/server ID.

    Returns:
        List of DiscordRole dataclasses with permissions parsed from strings.

    Raises:
        DiscordAuthError: On 401 Unauthorized.
        MigrationError: On other non-retryable errors.
    """
    data = await _discord_get(session, token, f"/guilds/{guild_id}/roles")
    return [_parse_role(r) for r in data]


async def fetch_guild_channels(
    session: aiohttp.ClientSession, token: str, guild_id: str
) -> list[DiscordChannel]:
    """Fetch all channels for a guild from the Discord API.

    Args:
        session: An active aiohttp ClientSession.
        token: Discord user token.
        guild_id: Discord guild/server ID.

    Returns:
        List of DiscordChannel dataclasses with NSFW flags and permission overwrites.

    Raises:
        DiscordAuthError: On 401 Unauthorized.
        MigrationError: On other non-retryable errors.
    """
    data = await _discord_get(session, token, f"/guilds/{guild_id}/channels")
    return [_parse_channel(c) for c in data]


def _source_id(value: object) -> str | None:
    if isinstance(value, str) and value.isascii() and value.isdecimal() and int(value) > 0:
        return value
    return None


async def _thread_page_ids(
    session: aiohttp.ClientSession, token: str, path: str
) -> tuple[tuple[str, ...], bool]:
    """Read paginated thread objects and refuse malformed or non-progressing pages."""
    ids: set[str] = set()
    offset = 0
    while True:
        separator = "&" if "?" in path else "?"
        data = await _discord_get_object(
            session, token, f"{path}{separator}limit=100&offset={offset}"
        )
        threads = data.get("threads")
        if not isinstance(threads, list):
            return (), False
        page_ids: list[str] = []
        for thread in threads:
            if not isinstance(thread, dict) or (thread_id := _source_id(thread.get("id"))) is None:
                return (), False
            page_ids.append(thread_id)
        ids.update(page_ids)
        if data.get("has_more") is not True:
            return tuple(sorted(ids)), data.get("has_more") is False
        if not page_ids:
            return (), False
        next_offset = offset + len(page_ids)
        if next_offset <= offset:
            return (), False
        offset = next_offset


async def fetch_export_source_ids(
    session: aiohttp.ClientSession, token: str, guild_id: str
) -> tuple[tuple[str, ...], bool]:
    """Return current regular-channel and active or archived thread IDs for an export."""
    if _source_id(guild_id) is None:
        return (), False
    channels = await _discord_get(session, token, f"/guilds/{guild_id}/channels")
    parent_ids: list[str] = []
    for channel in channels:
        if not isinstance(channel, dict) or (channel_id := _source_id(channel.get("id"))) is None:
            return (), False
        parent_ids.append(channel_id)
    source_ids = set(parent_ids)
    if token.startswith("Bot "):
        active = await _discord_get_object(session, token, f"/guilds/{guild_id}/threads/active")
        threads = active.get("threads")
        if not isinstance(threads, list):
            return (), False
        for thread in threads:
            if not isinstance(thread, dict) or (thread_id := _source_id(thread.get("id"))) is None:
                return (), False
            source_ids.add(thread_id)
    for parent_id in parent_ids:
        if not token.startswith("Bot "):
            for archived in ("false", "true"):
                thread_ids, complete = await _thread_page_ids(
                    session, token, f"/channels/{parent_id}/threads/search?archived={archived}"
                )
                if not complete:
                    return (), False
                source_ids.update(thread_ids)
        for kind in ("public", "private"):
            thread_ids, complete = await _thread_page_ids(
                session, token, f"/channels/{parent_id}/threads/archived/{kind}"
            )
            if not complete:
                return (), False
            source_ids.update(thread_ids)
    return tuple(sorted(source_ids)), True


async def fetch_channel(
    session: aiohttp.ClientSession, token: str, channel_id: str
) -> DiscordChannel:
    """Fetch and parse one Discord channel."""
    return _parse_channel(await _discord_get_object(session, token, f"/channels/{channel_id}"))


async def fetch_user(session: aiohttp.ClientSession, token: str, user_id: str) -> dict[str, Any]:
    """Fetch one Discord user object (``GET /users/{id}``).

    Args:
        session: An active aiohttp ClientSession.
        token: Discord token, sent as given in the ``Authorization`` header.
        user_id: Discord user id. It must be a snowflake, so it can never alter the
            request path.

    Returns:
        The raw user data dict. ``avatar`` holds the picture hash, or ``None``.

    Raises:
        DiscordAuthError: On 401 Unauthorized.
        DiscordForbiddenError: On 403 Forbidden.
        MigrationError: On a malformed id or response, a 404, or any other error that
            does not retry.
    """
    # A snowflake is at most 20 digits. Checking the length first keeps an export-supplied id of
    # thousands of digits from reaching int(), which raises ValueError past 4300 digits.
    if len(user_id) > 20 or _source_id(user_id) is None:
        raise MigrationError("Discord user id is not a snowflake")
    data = await _discord_get_object(session, token, f"/users/{user_id}")
    if not isinstance(data, dict):
        raise MigrationError("Discord returned an unexpected user response")
    return data


def _retry_after_seconds(headers: Mapping[str, str]) -> float | None:
    """Parse a rate-limit delay (seconds) from standard headers; None if absent/non-numeric.

    ``Retry-After`` may be an HTTP-date rather than delta-seconds — a non-numeric value is
    ignored (returns None) so the caller falls back to the body / default delay.
    """
    for name in ("Retry-After", "X-RateLimit-Reset-After"):
        raw = headers.get(name)
        if raw:
            try:
                return float(raw)
            except ValueError:
                continue
    return None


async def _discord_429_delay_seconds(resp: aiohttp.ClientResponse) -> float:
    """Resolve the 429 sleep (seconds): header → body ``retry_after`` (Discord secs) → 1s; capped.

    The body parse is content-type-guarded so a non-JSON 429 (Cloudflare HTML) can't escape into
    the network-error path.
    """
    header_s = _retry_after_seconds(resp.headers)
    if header_s is not None:
        return min(header_s, _MAX_RETRY_DELAY_SECONDS)
    try:
        body = await resp.json(content_type=None)
    except (json.JSONDecodeError, ValueError):
        body = None
    raw = body.get("retry_after") if isinstance(body, dict) else None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
        retry_after = float(raw)
    else:
        retry_after = 1.0
    return min(retry_after, _MAX_RETRY_DELAY_SECONDS)


async def _discord_request(session: aiohttp.ClientSession, token: str, path: str) -> Any:
    """GET the Discord API with separate bounded 429, 5xx, and network budgets.

    429s advance only ``rate_limit_retries`` (bounded by ``_MAX_429_RETRIES``); network errors
    advance only ``network_attempts`` (bounded by ``_MAX_RETRIES``); 5xx responses advance only
    ``server_error_attempts`` (bounded by ``DISCORD_5XX_MAX_ATTEMPTS``).
    """
    url = f"{DISCORD_API}{path}"
    headers = {
        "Authorization": token,
        "Content-Type": "application/json",
        "User-Agent": DISCORD_API_USER_AGENT,
    }
    network_attempts = 0
    rate_limit_retries = 0
    server_error_attempts = 0

    while True:
        try:
            async with session.get(url, headers=headers) as resp:
                if resp.status == 200:
                    try:
                        return await resp.json()
                    except (aiohttp.ContentTypeError, json.JSONDecodeError) as exc:
                        raise MigrationError(
                            f"Unexpected non-JSON 200 response (content-type: {resp.content_type})"
                        ) from exc
                if resp.status == 401:
                    raise DiscordAuthError("Discord token is invalid or expired")
                if resp.status == 403:
                    raise DiscordForbiddenError(
                        "Insufficient permissions to read guild metadata. "
                        "The token must belong to a member of the guild."
                    )
                if resp.status == 429:
                    rate_limit_retries += 1
                    if rate_limit_retries >= _MAX_429_RETRIES:
                        raise MigrationError(
                            f"Discord API rate-limited after {_MAX_429_RETRIES} retries"
                        )
                    await asyncio.sleep(await _discord_429_delay_seconds(resp))
                    continue
                if 500 <= resp.status < 600:
                    server_error_attempts += 1
                    if server_error_attempts < DISCORD_5XX_MAX_ATTEMPTS:
                        await asyncio.sleep(DISCORD_5XX_RETRY_DELAY_SECONDS)
                        continue
                text = await resp.text()
                raise MigrationError(f"Discord API error {resp.status}: {text}")
        except (DiscordAuthError, MigrationError):
            raise
        except aiohttp.ClientError as exc:
            # Two lines: message and control flow are separate decisions over
            # the same two values. Proxy wins over the certificate hint and they
            # are never concatenated, for the reason in api.py.
            cert = tls_hint(exc)
            hint = proxy_hint(exc, target=url) or cert
            if hint is not None and (cert is not None or proxy_error_is_permanent(exc)):
                # Gated on permanence because this jumps over the whole
                # _MAX_RETRIES loop. A proxy 502, 503, 504 or connect timeout can
                # recover, and turning one into a hard failure would abort the
                # metadata phase on a blip it used to survive.
                raise MigrationError(f"Discord API network error: {exc}{hint}") from exc
            network_attempts += 1
            if network_attempts >= _MAX_RETRIES:
                raise MigrationError(f"Discord API network error: {exc}{hint or ''}") from exc
            await asyncio.sleep(1)


async def discord_get_once(
    session: aiohttp.ClientSession, token: str, path: str
) -> tuple[int, Any]:
    """One GET to the Discord API: no retry, no redirect, body parsed only for a 200.

    The setup page's connection check uses this (#1668, ADR-051). The migration
    keeps ``_discord_request`` and its retry budgets.
    """
    headers = {
        "Authorization": token,
        "Content-Type": "application/json",
        "User-Agent": DISCORD_API_USER_AGENT,
    }
    async with session.get(f"{DISCORD_API}{path}", headers=headers, allow_redirects=False) as resp:
        body: Any = None
        if resp.status == 200:
            try:
                body = await resp.json(content_type=None)
            except ValueError:
                body = None
        return resp.status, body


async def _discord_get(
    session: aiohttp.ClientSession, token: str, path: str
) -> list[dict[str, Any]]:
    """Make an authenticated GET request to the Discord API with retry on 429."""
    return cast("list[dict[str, Any]]", await _discord_request(session, token, path))


async def _discord_get_object(
    session: aiohttp.ClientSession, token: str, path: str
) -> dict[str, Any]:
    """Make an authenticated GET request returning a single JSON object."""
    return cast("dict[str, Any]", await _discord_request(session, token, path))


async def download_role_icon(
    session: aiohttp.ClientSession, role_id: str, icon_hash: str
) -> bytes | None:
    """Download a Discord role icon PNG from the CDN.

    Returns the image bytes, or ``None`` on any non-200 status, network error,
    or when the image exceeds the Autumn icons limit. The CDN URL is public
    (no token) — safe to log.
    """
    url = f"https://cdn.discordapp.com/role-icons/{role_id}/{icon_hash}.png"
    try:
        # No redirects: the CDN answers directly, and a 3xx would send the
        # download to a host Ferry never chose.
        async with session.get(url, allow_redirects=False) as resp:
            if resp.status != 200:
                return None
            return await read_bounded(resp, get_tag_size_limit("icons"))
    except (aiohttp.ClientError, TimeoutError) as exc:
        logger.warning("Role icon download failed for role %s: %s", role_id, exc)
        return None


def _parse_permission_bits(value: object) -> int:
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        try:
            return int(value)
        except ValueError:
            pass
    raise MigrationError("Discord returned an invalid permission value") from None


def _is_rgb_integer(value: object) -> bool:
    """A Discord colour: a real integer (a bool is not one) from 0 to 0xFFFFFF."""
    return type(value) is int and 0 <= value <= 0xFFFFFF


def _parse_role_colours(data: dict[str, Any]) -> tuple[int | None, int | None]:
    """The secondary and tertiary colours of a gradient or holographic role (#1247).

    Read from Discord's ``colors`` object and validated as ONE style. The result is
    ``(None, None)`` when ``colors`` is missing or not an object, when there is no secondary
    colour (a tertiary colour alone is not a style), or when either value is not a whole
    number from 0 to 0xFFFFFF. A null tertiary colour with a valid secondary one is an
    ordinary two-colour gradient. Nothing here raises, so a malformed role never stops the
    fetch.
    """
    colors = data.get("colors")
    if not isinstance(colors, dict):
        return None, None
    secondary = colors.get("secondary_color")
    tertiary = colors.get("tertiary_color")
    if not _is_rgb_integer(secondary):
        return None, None
    if tertiary is None:
        return secondary, None
    if not _is_rgb_integer(tertiary):
        return None, None
    return secondary, tertiary


def _parse_role(data: dict[str, Any]) -> DiscordRole:
    secondary_color, tertiary_color = _parse_role_colours(data)
    return DiscordRole(
        id=str(data["id"]),
        name=data["name"],
        permissions=_parse_permission_bits(data["permissions"]),
        position=data.get("position", 0),
        color=data.get("color", 0),
        hoist=data.get("hoist", False),
        managed=data.get("managed", False),
        icon=str(data.get("icon") or ""),
        unicode_emoji=str(data.get("unicode_emoji") or ""),
        secondary_color=secondary_color,
        tertiary_color=tertiary_color,
        capture_fields=frozenset(data),
    )


def _parse_channel(data: dict[str, Any]) -> DiscordChannel:
    overwrites = [
        PermissionOverwrite(
            id=str(ow["id"]),
            type=ow["type"],
            allow=_parse_permission_bits(ow["allow"]),
            deny=_parse_permission_bits(ow["deny"]),
        )
        for ow in data.get("permission_overwrites", [])
    ]
    thread_metadata = data.get("thread_metadata")
    archived = thread_metadata.get("archived") if isinstance(thread_metadata, dict) else None
    locked = thread_metadata.get("locked") if isinstance(thread_metadata, dict) else None
    capture_fields = set(data)
    if type(archived) is bool:
        capture_fields.add("thread_metadata.archived")
    if type(locked) is bool:
        capture_fields.add("thread_metadata.locked")
    return DiscordChannel(
        id=str(data["id"]),
        name=data["name"],
        type=data["type"],
        guild_id=data.get("guild_id") if isinstance(data.get("guild_id"), str) else None,
        parent_id=data.get("parent_id") if isinstance(data.get("parent_id"), str) else None,
        thread_archived=archived if type(archived) is bool else None,
        thread_locked=locked if type(locked) is bool else None,
        nsfw=data.get("nsfw", False),
        position=normalize_channel_position(data.get("position")),
        rate_limit_per_user=data.get("rate_limit_per_user", 0),
        user_limit=data.get("user_limit", 0),
        permission_overwrites=overwrites,
        capture_fields=frozenset(capture_fields),
    )
