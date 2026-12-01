"""Tests for Discord REST API client."""

from __future__ import annotations

import asyncio
import logging
import ssl

import aiohttp
import pytest
from aioresponses import aioresponses

from discord_ferry import __version__
from discord_ferry.discord import fetch_and_translate_guild_metadata
from discord_ferry.discord.client import (
    _parse_channel,
    _parse_role,
    discord_get_once,
    download_role_icon,
    fetch_channel,
    fetch_guild_channels,
    fetch_guild_roles,
)
from discord_ferry.discord.models import DiscordChannel, DiscordRole
from discord_ferry.errors import DiscordAuthError, MigrationError
from tests.local_cdn import ENDLESS_LIMIT, RewritingSession, local_cdn

DISCORD_API = "https://discord.com/api/v10"
TOKEN = "test-discord-token"
GUILD_ID = "111222333"


@pytest.mark.parametrize(
    "value", [True, False, 0.5, 0.0, -1, "-1", "", "1.0", " 1 ", "١", None, [], {}]
)
def test_permission_parsing_rejects_non_integer_facts(value: object) -> None:
    with pytest.raises(MigrationError, match="Discord returned an invalid permission value"):
        _parse_role({"id": "111", "name": "ordinary", "permissions": value})
    for key in ("allow", "deny"):
        overwrite = {"id": "111", "type": 0, "allow": "0", "deny": "0", key: value}
        with pytest.raises(MigrationError, match="Discord returned an invalid permission value"):
            _parse_channel(
                {"id": "222", "name": "general", "type": 0, "permission_overwrites": [overwrite]}
            )


def test_permission_parsing_keeps_valid_integer_and_decimal_string_inputs() -> None:
    for value in (0, 1, 1 << 100):
        for raw in (value, str(value)):
            role = _parse_role({"id": "111", "name": "ordinary", "permissions": raw})
            channel = _parse_channel(
                {
                    "id": "222",
                    "name": "general",
                    "type": 0,
                    "permission_overwrites": [{"id": "111", "type": 0, "allow": raw, "deny": raw}],
                }
            )
            assert role.permissions == value
            assert channel.permission_overwrites[0].allow == value
            assert channel.permission_overwrites[0].deny == value


def test_invalid_permission_error_does_not_echo_received_value() -> None:
    marker = "unexpected-sensitive-input"
    with pytest.raises(MigrationError) as caught:
        _parse_role({"id": "111", "name": "ordinary", "permissions": marker})
    assert marker not in str(caught.value)


def test_omitted_overwrites_are_not_verified_empty() -> None:
    omitted = _parse_channel({"id": "222", "name": "general", "type": 0})
    explicit = _parse_channel(
        {"id": "222", "name": "general", "type": 0, "permission_overwrites": []}
    )
    assert getattr(omitted, "capture_fields", None) == frozenset({"id", "name", "type"})
    assert explicit.capture_fields == frozenset({"id", "name", "type", "permission_overwrites"})
    assert omitted.permission_overwrites == explicit.permission_overwrites == []


def test_parse_channel_keeps_public_thread_parent_and_lifecycle_presence() -> None:
    channel = _parse_channel(
        {
            "id": "100000000000000011",
            "guild_id": "100000000000000001",
            "name": "public",
            "type": 11,
            "parent_id": "100000000000000010",
            "thread_metadata": {"archived": False, "locked": False},
        }
    )
    assert channel.parent_id == "100000000000000010"
    assert channel.thread_archived is False and channel.thread_locked is False
    assert {
        "parent_id",
        "thread_metadata.archived",
        "thread_metadata.locked",
    } <= channel.capture_fields


def test_role_defaults_do_not_prove_capture() -> None:
    omitted = _parse_role({"id": "111", "name": "ordinary", "permissions": "0"})
    explicit = _parse_role(
        {"id": "111", "name": "ordinary", "permissions": "0", "position": 0, "managed": False}
    )
    assert getattr(omitted, "capture_fields", None) == frozenset({"id", "name", "permissions"})
    assert explicit.capture_fields == frozenset(
        {"id", "name", "permissions", "position", "managed"}
    )
    assert omitted.permissions == explicit.permissions == 0
    assert omitted.position == explicit.position == 0
    assert omitted.managed is explicit.managed is False


def test_manual_rest_models_have_no_capture_evidence() -> None:
    role = DiscordRole("111", "ordinary", 0)
    channel = DiscordChannel("222", "general", 0)
    assert getattr(role, "capture_fields", None) == frozenset()
    assert getattr(channel, "capture_fields", None) == frozenset()


def test_capture_fields_snapshot_received_keys_without_filtering() -> None:
    role_raw = {
        "id": "111",
        "name": "managed",
        "permissions": "0",
        "managed": True,
        "position": 1,
        "extra": "not retained as a value",
    }
    channel_raw = {
        "id": "222",
        "name": "general",
        "type": 0,
        "permission_overwrites": [],
        "extra": "not retained as a value",
    }
    role = _parse_role(role_raw)
    channel = _parse_channel(channel_raw)
    assert getattr(role, "capture_fields", None) == frozenset(role_raw)
    assert getattr(channel, "capture_fields", None) == frozenset(channel_raw)
    assert isinstance(role.capture_fields, frozenset)
    assert isinstance(channel.capture_fields, frozenset)
    del role_raw["managed"]
    del channel_raw["permission_overwrites"]
    assert "managed" in role.capture_fields and role.managed is True
    assert "permission_overwrites" in channel.capture_fields


def test_present_malformed_values_are_not_misclassified_as_missing() -> None:
    role = _parse_role(
        {"id": "111", "name": "ordinary", "permissions": "0", "position": None, "managed": None}
    )
    channel = _parse_channel({"id": "222", "name": "general", "type": None})
    assert getattr(role, "capture_fields", None) == frozenset(
        {"id", "name", "permissions", "position", "managed"}
    )
    assert getattr(channel, "capture_fields", None) == frozenset({"id", "name", "type"})
    assert role.position is None and role.managed is None
    assert channel.type is None


@pytest.fixture
def mock_discord() -> aioresponses:
    with aioresponses() as m:
        yield m


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({}, None),
        ({"position": 0}, 0),
        ({"position": 4}, 4),
        ({"position": None}, None),
        ({"position": -1}, None),
        ({"position": 1.5}, None),
        ({"position": True}, None),
        ({"position": False}, None),
        ({"position": "2"}, None),
        ({"position": []}, None),
        ({"position": {}}, None),
    ],
)
def test_channel_response_position(raw: dict[str, object], expected: int | None) -> None:
    channel = _parse_channel({"id": "2", "name": "general", "type": 0, **raw})
    assert channel.position == expected


async def test_unknown_category_position_is_not_captured(mock_discord: aioresponses) -> None:
    mock_discord.get(f"{DISCORD_API}/guilds/{GUILD_ID}", payload={})
    mock_discord.get(f"{DISCORD_API}/guilds/{GUILD_ID}/roles", payload=[])
    mock_discord.get(
        f"{DISCORD_API}/guilds/{GUILD_ID}/channels",
        payload=[
            {"id": "2", "name": "Known", "type": 4, "position": 0},
            {"id": "3", "name": "Unknown", "type": 4},
        ],
    )
    async with aiohttp.ClientSession() as session:
        meta = await fetch_and_translate_guild_metadata(session, TOKEN, GUILD_ID)
    assert meta.category_positions == {"2": 0}
    assert sum(len(calls) for calls in mock_discord.requests.values()) == 3


async def test_fetch_retains_channel_positions(mock_discord: aioresponses) -> None:
    mock_discord.get(f"{DISCORD_API}/guilds/{GUILD_ID}", payload={})
    mock_discord.get(f"{DISCORD_API}/guilds/{GUILD_ID}/roles", payload=[])
    mock_discord.get(
        f"{DISCORD_API}/guilds/{GUILD_ID}/channels",
        payload=[
            {"id": "2", "name": "zero", "type": 0, "position": 0},
            {"id": "10", "name": "four", "type": 0, "position": 4},
            {"id": "30", "name": "unknown", "type": 0},
        ],
    )
    async with aiohttp.ClientSession() as session:
        meta = await fetch_and_translate_guild_metadata(session, TOKEN, GUILD_ID)
    assert {cid: cm.position for cid, cm in meta.channel_metadata.items()} == {
        "2": 0,
        "10": 4,
        "30": None,
    }
    assert sum(len(calls) for calls in mock_discord.requests.values()) == 3


async def test_fetch_guild_roles_parses_response(mock_discord: aioresponses) -> None:
    mock_discord.get(
        f"{DISCORD_API}/guilds/{GUILD_ID}/roles",
        payload=[
            {
                "id": "role1",
                "name": "Admin",
                "permissions": "2147483647",  # String, not int!
                "position": 5,
                "color": 16711680,
                "hoist": True,
                "managed": False,
            },
            {
                "id": "role2",
                "name": "BotRole",
                "permissions": "8",
                "position": 3,
                "color": 0,
                "hoist": False,
                "managed": True,
            },
        ],
    )
    async with aiohttp.ClientSession() as session:
        roles = await fetch_guild_roles(session, TOKEN, GUILD_ID)
    assert len(roles) == 2
    assert roles[0].id == "role1"
    assert roles[0].permissions == 2147483647  # Parsed from string
    assert roles[1].managed is True


def _role_payload(role_id: str, name: str, **extra: object) -> dict[str, object]:
    """One Discord role in the shape the roles endpoint returns, with a flat colour."""
    return {
        "id": role_id,
        "name": name,
        "permissions": "0",
        "position": 1,
        "color": 0x112233,
        "hoist": False,
        "managed": False,
        **extra,
    }


_GRADIENT_COLOURS = {
    "primary_color": 0x112233,
    "secondary_color": 0x445566,
    "tertiary_color": None,
}


async def _fetch_roles(
    mock_discord: aioresponses, payload: list[dict[str, object]]
) -> list[DiscordRole]:
    mock_discord.get(f"{DISCORD_API}/guilds/{GUILD_ID}/roles", payload=payload)
    async with aiohttp.ClientSession() as session:
        return await fetch_guild_roles(session, TOKEN, GUILD_ID)


async def test_fetch_guild_roles_keeps_a_gradient_in_discords_order(
    mock_discord: aioresponses,
) -> None:
    """SC-1.1 (#1247): a gradient role keeps its colours in Discord's order."""
    roles = await _fetch_roles(
        mock_discord, [_role_payload("r1", "Gradient", colors=_GRADIENT_COLOURS)]
    )
    assert roles[0].color == 0x112233
    assert roles[0].secondary_color == 0x445566
    assert roles[0].tertiary_color is None


async def test_fetch_guild_roles_keeps_a_holographic_role_whole(
    mock_discord: aioresponses,
) -> None:
    """SC-1.2 (#1247): the three holographic colours are all kept."""
    holographic = {
        "primary_color": 11127295,
        "secondary_color": 16759788,
        "tertiary_color": 16761760,
    }
    roles = await _fetch_roles(
        mock_discord, [_role_payload("r1", "Holo", color=11127295, colors=holographic)]
    )
    assert roles[0].color == 11127295
    assert roles[0].secondary_color == 16759788
    assert roles[0].tertiary_color == 16761760


async def test_fetch_guild_roles_reads_a_flat_role_as_before(mock_discord: aioresponses) -> None:
    """SC-1.3 (#1247): a null secondary, or no `colors` key at all, is a flat role."""
    roles = await _fetch_roles(
        mock_discord,
        [
            _role_payload(
                "r1",
                "FlatWithColors",
                colors={"primary_color": 0x112233, "secondary_color": None, "tertiary_color": None},
            ),
            _role_payload("r2", "FlatWithoutColors"),
        ],
    )
    for role in roles:
        assert role.color == 0x112233
        assert role.secondary_color is None
        assert role.tertiary_color is None


@pytest.mark.parametrize(
    "colors",
    [
        pytest.param({"secondary_color": "445566", "tertiary_color": None}, id="secondary-string"),
        pytest.param({"secondary_color": True, "tertiary_color": None}, id="secondary-bool"),
        pytest.param({"secondary_color": -1, "tertiary_color": None}, id="secondary-negative"),
        pytest.param(
            {"secondary_color": 0x1000000, "tertiary_color": None}, id="secondary-too-large"
        ),
        pytest.param({"secondary_color": 0x445566, "tertiary_color": "x"}, id="tertiary-string"),
        pytest.param({"secondary_color": 0x445566, "tertiary_color": True}, id="tertiary-bool"),
        pytest.param(
            {"secondary_color": None, "tertiary_color": 0x778899}, id="tertiary-without-secondary"
        ),
        pytest.param([0x445566], id="colors-list"),
        pytest.param(None, id="colors-null"),
    ],
)
async def test_fetch_guild_roles_ignores_a_malformed_style(
    mock_discord: aioresponses, colors: object
) -> None:
    """SC-1.4 (#1247): a bad value empties BOTH extra colours, keeps the flat colour, and the
    next role in the same reply still keeps its gradient."""
    roles = await _fetch_roles(
        mock_discord,
        [
            _role_payload("r1", "Broken", colors=colors),
            _role_payload("r2", "Fine", colors=_GRADIENT_COLOURS),
        ],
    )
    broken, fine = roles
    assert (broken.secondary_color, broken.tertiary_color) == (None, None)
    assert broken.color == 0x112233
    assert fine.secondary_color == 0x445566


async def test_fetch_guild_channels_parses_nsfw_and_overwrites(
    mock_discord: aioresponses,
) -> None:
    mock_discord.get(
        f"{DISCORD_API}/guilds/{GUILD_ID}/channels",
        payload=[
            {
                "id": "ch1",
                "name": "general",
                "type": 0,
                "nsfw": False,
                "permission_overwrites": [],
            },
            {
                "id": "ch2",
                "name": "nsfw-channel",
                "type": 0,
                "nsfw": True,
                "permission_overwrites": [
                    {"id": "role1", "type": 0, "allow": "4194304", "deny": "0"},
                ],
            },
        ],
    )
    async with aiohttp.ClientSession() as session:
        channels = await fetch_guild_channels(session, TOKEN, GUILD_ID)
    assert len(channels) == 2
    assert channels[0].nsfw is False
    assert channels[1].nsfw is True
    assert len(channels[1].permission_overwrites) == 1
    assert channels[1].permission_overwrites[0].allow == 4194304  # Parsed from string


async def test_fetch_channel_parses_thread_identity(mock_discord: aioresponses) -> None:
    channel_id = "thread1"
    mock_discord.get(
        f"{DISCORD_API}/channels/{channel_id}",
        payload={
            "id": channel_id,
            "guild_id": GUILD_ID,
            "name": "thread",
            "type": 11,
            "parent_id": "parent1",
            "thread_metadata": {"archived": False, "locked": False},
        },
    )
    async with aiohttp.ClientSession() as session:
        channel = await fetch_channel(session, TOKEN, channel_id)
    assert channel.guild_id == GUILD_ID
    assert channel.parent_id == "parent1"
    assert channel.thread_archived is False and channel.thread_locked is False


async def test_fetch_guild_roles_401_raises_discord_auth_error(
    mock_discord: aioresponses,
) -> None:
    mock_discord.get(
        f"{DISCORD_API}/guilds/{GUILD_ID}/roles",
        status=401,
        body="401: Unauthorized",
    )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(DiscordAuthError):
            await fetch_guild_roles(session, TOKEN, GUILD_ID)


async def test_fetch_guild_roles_429_retries(mock_discord: aioresponses) -> None:
    url = f"{DISCORD_API}/guilds/{GUILD_ID}/roles"
    mock_discord.get(url, status=429, payload={"retry_after": 0.01})
    mock_discord.get(
        url,
        payload=[
            {
                "id": "r1",
                "name": "R",
                "permissions": "0",
                "position": 0,
                "color": 0,
                "hoist": False,
                "managed": False,
            }
        ],
    )
    async with aiohttp.ClientSession() as session:
        roles = await fetch_guild_roles(session, TOKEN, GUILD_ID)
    assert len(roles) == 1


async def test_fetch_and_translate_metadata(mock_discord: aioresponses) -> None:
    """Full pipeline: fetch -> translate -> DiscordMetadata."""
    guild_id = "111"
    mock_discord.get(
        f"{DISCORD_API}/guilds/{guild_id}",
        payload={"id": guild_id, "name": "Test", "banner": None},
    )
    mock_discord.get(
        f"{DISCORD_API}/guilds/{guild_id}/roles",
        payload=[
            # @everyone role (id == guild_id)
            {
                "id": guild_id,
                "name": "@everyone",
                "permissions": str(1 << 11),
                "position": 0,
                "color": 0,
                "hoist": False,
                "managed": False,
            },
            # Normal role with MANAGE_CHANNELS
            {
                "id": "role1",
                "name": "Mod",
                "permissions": str(1 << 4),
                "position": 2,
                "color": 0,
                "hoist": False,
                "managed": False,
            },
            # Bot-managed role — should be excluded from role_permissions
            {
                "id": "role2",
                "name": "BotRole",
                "permissions": str(1 << 4),
                "position": 1,
                "color": 0,
                "hoist": False,
                "managed": True,
            },
        ],
    )
    mock_discord.get(
        f"{DISCORD_API}/guilds/{guild_id}/channels",
        payload=[
            {
                "id": "ch1",
                "name": "general",
                "type": 0,
                "nsfw": False,
                "permission_overwrites": [
                    {"id": "role1", "type": 0, "allow": str(1 << 11), "deny": "0"},
                    {"id": "user1", "type": 1, "allow": str(1 << 11), "deny": "0"},  # user override
                    # @everyone channel override (id == guild_id)
                    {"id": guild_id, "type": 0, "allow": "0", "deny": str(1 << 10)},
                ],
            },
            {"id": "ch2", "name": "nsfw-ch", "type": 0, "nsfw": True, "permission_overwrites": []},
        ],
    )
    async with aiohttp.ClientSession() as session:
        meta = await fetch_and_translate_guild_metadata(session, TOKEN, guild_id)

    # @everyone -> server_default_permissions (SEND_MESSAGES -> SendMessage bit 22)
    assert meta.server_default_permissions == (1 << 22)

    # Mod role has MANAGE_CHANNELS -> ManageChannel (bit 0)
    assert "role1" in meta.role_permissions
    assert meta.role_permissions["role1"].allow == (1 << 0)

    # Bot role excluded
    assert "role2" not in meta.role_permissions
    assert hasattr(meta, "permission_source"), "Fetch did not capture raw source evidence"
    assert meta.permission_source is not None
    source_roles = {role.id: role for role in meta.permission_source.roles}
    assert source_roles["role2"].managed is True
    assert guild_id in source_roles
    source_channels = {channel.id: channel for channel in meta.permission_source.channels}
    assert source_channels["ch1"].member_overwrite_count == 1

    # @everyone role excluded from role_permissions
    assert guild_id not in meta.role_permissions

    # Channel metadata
    assert meta.channel_metadata["ch1"].nsfw is False
    assert meta.channel_metadata["ch2"].nsfw is True

    # Only role overrides kept (user override type=1 filtered out, @everyone → default_override)
    assert len(meta.channel_metadata["ch1"].role_overrides) == 1
    assert meta.channel_metadata["ch1"].role_overrides[0].discord_role_id == "role1"

    # @everyone channel override extracted as default_override (VIEW_CHANNEL denied → bit 20)
    assert meta.channel_metadata["ch1"].default_override is not None
    assert meta.channel_metadata["ch1"].default_override.allow == 0
    assert meta.channel_metadata["ch1"].default_override.deny == (1 << 20)

    # Channel without @everyone override has no default_override
    assert meta.channel_metadata["ch2"].default_override is None


async def test_fetch_captures_hoist_position_desc_nsfw(mock_discord: aioresponses) -> None:
    """Capture role hoist/position, category position, and guild description/nsfw."""
    guild_id = "100"
    mock_discord.get(
        f"{DISCORD_API}/guilds/{guild_id}",
        payload={
            "id": guild_id,
            "name": "T",
            "description": "Hello",
            "nsfw_level": 1,
            "banner": None,
        },
    )
    mock_discord.get(
        f"{DISCORD_API}/guilds/{guild_id}/roles",
        payload=[
            {
                "id": guild_id,
                "name": "@everyone",
                "permissions": "0",
                "position": 0,
                "color": 0,
                "hoist": False,
                "managed": False,
            },
            {
                "id": "role-x",
                "name": "Mods",
                "permissions": "0",
                "position": 3,
                "color": 0,
                "hoist": True,
                "managed": False,
            },
        ],
    )
    mock_discord.get(
        f"{DISCORD_API}/guilds/{guild_id}/channels",
        payload=[
            {"id": "cat-1", "name": "INFO", "type": 4, "position": 2, "permission_overwrites": []},
            {
                "id": "txt-1",
                "name": "general",
                "type": 0,
                "position": 0,
                "permission_overwrites": [],
            },
        ],
    )
    async with aiohttp.ClientSession() as session:
        meta = await fetch_and_translate_guild_metadata(session, TOKEN, guild_id)

    assert meta.role_metadata["role-x"].hoist is True
    assert meta.role_metadata["role-x"].position == 3
    assert guild_id not in meta.role_metadata  # @everyone excluded
    assert meta.category_positions == {"cat-1": 2}  # only type-4 captured
    assert meta.guild_description == "Hello"
    assert meta.guild_nsfw is True  # nsfw_level 1 (EXPLICIT) → NSFW


@pytest.mark.parametrize(
    ("nsfw_level", "expected"),
    [(0, False), (1, True), (2, False), (3, True)],  # SAFE (2) must NOT flag NSFW
)
async def test_fetch_guild_nsfw_level_mapping(
    mock_discord: aioresponses, nsfw_level: int, expected: bool
) -> None:
    """Only EXPLICIT (1) and AGE_RESTRICTED (3) map to guild_nsfw=True."""
    guild_id = "200"
    mock_discord.get(
        f"{DISCORD_API}/guilds/{guild_id}",
        payload={"id": guild_id, "name": "T", "nsfw_level": nsfw_level, "banner": None},
    )
    mock_discord.get(f"{DISCORD_API}/guilds/{guild_id}/roles", payload=[])
    mock_discord.get(f"{DISCORD_API}/guilds/{guild_id}/channels", payload=[])
    async with aiohttp.ClientSession() as session:
        meta = await fetch_and_translate_guild_metadata(session, TOKEN, guild_id)
    assert meta.guild_nsfw is expected


async def test_capture_batch2_fields(mock_discord: aioresponses) -> None:
    """Capture slowmode/user_limit/role-icon/unicode_emoji into metadata."""
    guild_id = "100"
    mock_discord.get(
        f"{DISCORD_API}/guilds/{guild_id}",
        payload={"description": "", "nsfw_level": 0, "banner": None},
    )
    mock_discord.get(
        f"{DISCORD_API}/guilds/{guild_id}/roles",
        payload=[
            {
                "id": "200",
                "name": "Mod",
                "permissions": "0",
                "position": 2,
                "color": 0,
                "hoist": True,
                "managed": False,
                "icon": "iconhash123",
                "unicode_emoji": None,
            }
        ],
    )
    mock_discord.get(
        f"{DISCORD_API}/guilds/{guild_id}/channels",
        payload=[
            {
                "id": "300",
                "name": "gen",
                "type": 0,
                "nsfw": False,
                "position": 0,
                "rate_limit_per_user": 30,
                "permission_overwrites": [],
            },
            {
                "id": "301",
                "name": "vc",
                "type": 2,
                "nsfw": False,
                "position": 1,
                "user_limit": 5,
                "permission_overwrites": [],
            },
        ],
    )
    async with aiohttp.ClientSession() as session:
        meta = await fetch_and_translate_guild_metadata(session, TOKEN, guild_id)
    assert meta.channel_metadata["300"].slowmode == 30
    assert meta.channel_metadata["301"].user_limit == 5
    assert meta.role_metadata["200"].icon_hash == "iconhash123"
    assert meta.role_metadata["200"].unicode_emoji == ""


@pytest.mark.asyncio
async def test_download_role_icon_returns_bytes():
    url = "https://cdn.discordapp.com/role-icons/r1/hash.png"
    with aioresponses() as m:
        m.get(url, body=b"\x89PNG-data", status=200)
        async with aiohttp.ClientSession() as s:
            from discord_ferry.discord.client import download_role_icon

            data = await download_role_icon(s, "r1", "hash")
    assert data == b"\x89PNG-data"


@pytest.mark.asyncio
async def test_download_role_icon_none_on_404():
    url = "https://cdn.discordapp.com/role-icons/r1/hash.png"
    with aioresponses() as m:
        m.get(url, status=404)
        async with aiohttp.ClientSession() as s:
            from discord_ferry.discord.client import download_role_icon

            assert await download_role_icon(s, "r1", "hash") is None


@pytest.mark.asyncio
async def test_download_role_icon_none_when_oversize(monkeypatch):
    # Patch the limit down so a small body exercises the oversize branch without
    # streaming a multi-MB body through aioresponses (which trips an internal
    # parser assertion on aiohttp 3.14).
    from discord_ferry.discord import client as discord_client

    monkeypatch.setattr(discord_client, "get_tag_size_limit", lambda tag: 4)
    url = "https://cdn.discordapp.com/role-icons/r1/hash.png"
    with aioresponses() as m:
        m.get(url, body=b"toobig", status=200)
        async with aiohttp.ClientSession() as s:
            assert await discord_client.download_role_icon(s, "r1", "hash") is None


@pytest.mark.asyncio
async def test_download_role_icon_none_on_client_error():
    url = "https://cdn.discordapp.com/role-icons/r1/hash.png"
    with aioresponses() as m:
        m.get(url, exception=aiohttp.ClientError())
        async with aiohttp.ClientSession() as s:
            from discord_ferry.discord.client import download_role_icon

            assert await download_role_icon(s, "r1", "hash") is None


async def test_a_role_icon_download_failure_logs_its_reason(caplog) -> None:
    """Killing: swallowing the reason. Today any ClientError returns None and
    structure.py reports 'Role icon download failed' with no cause."""
    with aioresponses() as m:
        m.get(
            "https://cdn.discordapp.com/role-icons/r1/abc.png",
            exception=aiohttp.ClientProxyConnectionError(
                aiohttp.client_reqrep.ConnectionKey("corp", 8080, False, True, None, None, None),
                OSError("refused"),
            ),
        )
        async with aiohttp.ClientSession() as s:
            with caplog.at_level(logging.WARNING):
                assert await download_role_icon(s, "r1", "abc") is None
    assert "corp" in caplog.text


@pytest.mark.asyncio
async def test_capture_role_name_and_hex_color() -> None:
    guild_id = "100"
    with aioresponses() as m:
        m.get(
            f"{DISCORD_API}/guilds/{guild_id}",
            payload={"description": "", "nsfw_level": 0, "banner": None},
        )
        m.get(
            f"{DISCORD_API}/guilds/{guild_id}/roles",
            payload=[
                {
                    "id": "200",
                    "name": "Mod",
                    "permissions": "0",
                    "position": 2,
                    "color": 16711680,
                    "hoist": False,
                    "managed": False,
                    "icon": None,
                    "unicode_emoji": None,
                },
                {
                    "id": "201",
                    "name": "NoColor",
                    "permissions": "0",
                    "position": 1,
                    "color": 0,
                    "hoist": False,
                    "managed": False,
                    "icon": None,
                    "unicode_emoji": None,
                },
            ],
        )
        m.get(f"{DISCORD_API}/guilds/{guild_id}/channels", payload=[])
        async with aiohttp.ClientSession() as s:
            meta = await fetch_and_translate_guild_metadata(s, "tok", guild_id)
    assert meta.role_metadata["200"].name == "Mod"
    assert meta.role_metadata["200"].color == "#ff0000"  # 16711680 -> hex
    assert meta.role_metadata["201"].color == ""  # color 0 -> ""


# ---------------------------------------------------------------------------
# Batch 6 — S3: Discord 429 honors Retry-After + separate bounded budget + DRY
# ---------------------------------------------------------------------------


def _sleep_capture():  # type: ignore[no-untyped-def]
    from unittest.mock import AsyncMock

    calls: list[float] = []
    return calls, AsyncMock(side_effect=lambda d: calls.append(d))


async def test_discord_get_429_html_honors_header(mock_discord: aioresponses) -> None:  # SC-15
    from unittest.mock import patch

    url = f"{DISCORD_API}/guilds/{GUILD_ID}/roles"
    mock_discord.get(
        url,
        status=429,
        body="<html>rl</html>",
        content_type="text/html",
        headers={"Retry-After": "2"},
    )
    mock_discord.get(url, payload=[])
    calls, sleep = _sleep_capture()
    with patch("discord_ferry.discord.client.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            roles = await fetch_guild_roles(session, TOKEN, GUILD_ID)
    assert roles == []
    assert calls[0] == pytest.approx(2.0, abs=0.05)  # header seconds, not fixed 1s


async def test_discord_object_429_html_honors_header(mock_discord: aioresponses) -> None:  # SC-16
    from unittest.mock import patch

    from discord_ferry.discord.client import _discord_get_object

    url = f"{DISCORD_API}/guilds/{GUILD_ID}"
    mock_discord.get(
        url,
        status=429,
        body="<html>rl</html>",
        content_type="text/html",
        headers={"Retry-After": "2"},
    )
    mock_discord.get(url, payload={"id": GUILD_ID, "name": "G"})
    calls, sleep = _sleep_capture()
    with patch("discord_ferry.discord.client.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            obj = await _discord_get_object(session, TOKEN, f"/guilds/{GUILD_ID}")
    assert obj["id"] == GUILD_ID
    assert calls[0] == pytest.approx(2.0, abs=0.05)  # DRY: same fix covers both getters


async def test_discord_429_json_body_seconds(mock_discord: aioresponses) -> None:  # SC-17
    from unittest.mock import patch

    url = f"{DISCORD_API}/guilds/{GUILD_ID}/roles"
    mock_discord.get(url, status=429, payload={"retry_after": 0.5})
    mock_discord.get(url, payload=[])
    calls, sleep = _sleep_capture()
    with patch("discord_ferry.discord.client.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            await fetch_guild_roles(session, TOKEN, GUILD_ID)
    assert calls[0] == pytest.approx(0.5, abs=0.05)  # Discord body = seconds (no ÷1000)


async def test_discord_429_separate_budget(mock_discord: aioresponses) -> None:  # SC-18
    from unittest.mock import AsyncMock, patch

    url = f"{DISCORD_API}/guilds/{GUILD_ID}/roles"
    for _ in range(4):  # 4 > _MAX_RETRIES(3) but < _MAX_429_RETRIES(5)
        mock_discord.get(url, status=429, payload={"retry_after": 0.0})
    mock_discord.get(url, payload=[])
    with patch("discord_ferry.discord.client.asyncio.sleep", new_callable=AsyncMock):
        async with aiohttp.ClientSession() as session:
            roles = await fetch_guild_roles(session, TOKEN, GUILD_ID)
    assert roles == []  # 429s did NOT exhaust the network budget


async def test_discord_429_budget_bounded(mock_discord: aioresponses) -> None:  # SC-19
    from unittest.mock import AsyncMock, patch

    from discord_ferry.errors import MigrationError

    url = f"{DISCORD_API}/guilds/{GUILD_ID}/roles"
    for _ in range(5):
        mock_discord.get(url, status=429, payload={"retry_after": 0.0})
    with patch("discord_ferry.discord.client.asyncio.sleep", new_callable=AsyncMock):
        async with aiohttp.ClientSession() as session:
            with pytest.raises(MigrationError, match="rate-limited after 5 retries"):
                await fetch_guild_roles(session, TOKEN, GUILD_ID)


async def test_discord_network_error_bounded(mock_discord: aioresponses) -> None:  # SC-20
    from unittest.mock import AsyncMock, patch

    from discord_ferry.errors import MigrationError

    url = f"{DISCORD_API}/guilds/{GUILD_ID}/roles"
    for _ in range(3):
        mock_discord.get(url, exception=aiohttp.ClientError("boom"))
    with patch("discord_ferry.discord.client.asyncio.sleep", new_callable=AsyncMock):
        async with aiohttp.ClientSession() as session:
            with pytest.raises(MigrationError, match="Discord API network error"):
                await fetch_guild_roles(session, TOKEN, GUILD_ID)


async def test_discord_get_retries_transient_5xx(mock_discord: aioresponses) -> None:
    from unittest.mock import AsyncMock, patch

    url = f"{DISCORD_API}/guilds/{GUILD_ID}/roles"
    mock_discord.get(url, status=502, body="bad gateway")
    mock_discord.get(url, payload=[])

    with patch("discord_ferry.discord.client.asyncio.sleep", new_callable=AsyncMock) as sleep:
        async with aiohttp.ClientSession() as session:
            roles = await fetch_guild_roles(session, TOKEN, GUILD_ID)

    assert roles == []
    sleep.assert_awaited_once_with(1.0)


async def test_discord_get_5xx_exhaustion_keeps_existing_error(
    mock_discord: aioresponses,
) -> None:
    from unittest.mock import AsyncMock, patch

    from discord_ferry.errors import MigrationError

    url = f"{DISCORD_API}/guilds/{GUILD_ID}/roles"
    for _ in range(3):
        mock_discord.get(url, status=502, body="bad gateway")

    with patch("discord_ferry.discord.client.asyncio.sleep", new_callable=AsyncMock) as sleep:
        async with aiohttp.ClientSession() as session:
            with pytest.raises(MigrationError, match="Discord API error 502: bad gateway"):
                await fetch_guild_roles(session, TOKEN, GUILD_ID)

    assert sleep.await_count == 2


async def test_discord_get_sends_documented_user_agent(mock_discord: aioresponses) -> None:
    url = f"{DISCORD_API}/guilds/{GUILD_ID}/roles"
    mock_discord.get(url, payload=[])

    async with aiohttp.ClientSession() as session:
        await fetch_guild_roles(session, TOKEN, GUILD_ID)

    request = next(iter(mock_discord.requests.values()))[0]
    assert request.kwargs["headers"]["User-Agent"] == (
        f"DiscordBot (https://github.com/nordscope-fi/Discord-stoat-ferry, {__version__})"
    )


async def test_certificate_error_skips_the_network_retry(mock_discord: aioresponses) -> None:
    """SC-134-27.

    Mirrors the api.py and manager.py short-circuit tests. A certificate
    failure cannot succeed on retry, so the 1s sleep must never be paid, and
    the await_count assertion also proves only one request was attempted
    instead of _MAX_RETRIES.
    """
    from unittest.mock import AsyncMock, patch

    from discord_ferry.errors import MigrationError

    url = f"{DISCORD_API}/guilds/{GUILD_ID}/roles"
    key = aiohttp.client_reqrep.ConnectionKey("discord.com", 443, True, True, None, None, None)
    cert_error = aiohttp.ClientConnectorCertificateError(key, ssl.SSLCertVerificationError("bad"))
    mock_discord.get(url, exception=cert_error)

    with patch("discord_ferry.discord.client.asyncio.sleep", new_callable=AsyncMock) as sleep:
        async with aiohttp.ClientSession() as session:
            with pytest.raises(MigrationError) as caught:
                await fetch_guild_roles(session, TOKEN, GUILD_ID)

    assert "SSL_CERT_FILE" in str(caught.value)
    assert sleep.await_count == 0, "a certificate error must not pay the 1s retry sleep"


async def test_discord_403_raises_migration_error(mock_discord: aioresponses) -> None:  # SC-21
    from discord_ferry.errors import MigrationError

    url = f"{DISCORD_API}/guilds/{GUILD_ID}/roles"
    mock_discord.get(url, status=403, body="Forbidden")
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError, match="Insufficient permissions"):
            await fetch_guild_roles(session, TOKEN, GUILD_ID)


async def test_discord_429_delay_capped(mock_discord: aioresponses) -> None:  # SC-22
    from unittest.mock import patch

    url = f"{DISCORD_API}/guilds/{GUILD_ID}/roles"
    mock_discord.get(
        url,
        status=429,
        body="<html>",
        content_type="text/html",
        headers={"Retry-After": "9999"},
    )
    mock_discord.get(url, payload=[])
    calls, sleep = _sleep_capture()
    with patch("discord_ferry.discord.client.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            await fetch_guild_roles(session, TOKEN, GUILD_ID)
    assert calls[0] == 60  # _MAX_RETRY_DELAY_SECONDS


async def test_discord_non_json_200_clear_error(
    mock_discord: aioresponses,
) -> None:  # SC-23 (review M1)
    """A non-JSON 200 raises a clear content-type error, not a misclassified network error."""
    from discord_ferry.errors import MigrationError

    url = f"{DISCORD_API}/guilds/{GUILD_ID}/roles"
    mock_discord.get(url, status=200, body="<html>nope</html>", content_type="text/html")
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError) as exc:
            await fetch_guild_roles(session, TOKEN, GUILD_ID)
    assert "network error" not in str(exc.value).lower()
    assert "text/html" in str(exc.value)


async def test_discord_429_null_retry_after_falls_back(
    mock_discord: aioresponses,
) -> None:  # SC-24 (review M2)
    """A 429 body with retry_after=null must not crash; falls back to the default delay."""
    from unittest.mock import patch

    url = f"{DISCORD_API}/guilds/{GUILD_ID}/roles"
    mock_discord.get(url, status=429, payload={"retry_after": None})
    mock_discord.get(url, payload=[])
    calls, sleep = _sleep_capture()
    with patch("discord_ferry.discord.client.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            await fetch_guild_roles(session, TOKEN, GUILD_ID)
    assert calls[0] == pytest.approx(1.0, abs=0.05)


async def test_discord_reset_after_header_is_seconds_not_milliseconds(
    mock_discord: aioresponses,
) -> None:
    """UNIT PIN: Discord's ``X-RateLimit-Reset-After`` is delta-SECONDS.

    Stoat's identically-named header is MILLISECONDS, and is parsed by a
    deliberately differently-named function (``migrator.api._stoat_rate_delay_seconds``).
    The two parsers look like duplicates and MUST NOT be merged: unifying them
    silently breaks one side by a factor of 1000. This test fails if the Discord
    side is ever "tidied up" to divide by 1000.

    The sibling test ``test_discord_get_429_html_honors_header`` covers
    ``Retry-After``, which is seconds on both services and so cannot detect the
    hazard; only this header distinguishes them.
    """
    from unittest.mock import patch

    url = f"{DISCORD_API}/guilds/{GUILD_ID}/roles"
    mock_discord.get(url, status=429, headers={"X-RateLimit-Reset-After": "5"})
    mock_discord.get(url, payload=[])
    calls, sleep = _sleep_capture()
    with patch("discord_ferry.discord.client.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            roles = await fetch_guild_roles(session, TOKEN, GUILD_ID)

    assert roles == []
    assert calls[0] == pytest.approx(5.0, abs=0.05), (
        "Discord's X-RateLimit-Reset-After is delta-seconds: 5 must mean 5s, not 0.005s"
    )


# ---------------------------------------------------------------------------
# #135 — a refusing proxy must name itself at discord/client.py:163
# ---------------------------------------------------------------------------


async def test_a_refused_proxy_names_the_proxy(fake_proxy, proxy_env, os_proxy) -> None:
    """SC-135-28. Killing: proxy_hint defined and never called at client.py:163.

    A real socket: aioresponses patches ClientSession._request, so the request
    object that carries a proxy is never built.

    `asyncio.sleep` is patched so an unwired run costs no wall time, and the
    await_count assertion pins the permanence half -- a refused proxy is
    permanent, so it must jump over the _MAX_RETRIES loop rather than pay it.
    That assertion is LAST, so the wiring assertions above it fail first.
    """
    from unittest.mock import AsyncMock, patch

    from discord_ferry.core.http import new_session
    from discord_ferry.errors import MigrationError

    make, _ = fake_proxy
    server = await make(b"403 Forbidden")
    port = server.sockets[0].getsockname()[1]
    async with server:
        with (
            os_proxy({}),
            proxy_env(HTTPS_PROXY=f"http://127.0.0.1:{port}"),
            patch("discord_ferry.discord.client.asyncio.sleep", new_callable=AsyncMock) as sleep,
        ):
            async with new_session() as session:
                with pytest.raises(MigrationError) as caught:
                    await fetch_guild_roles(session, TOKEN, GUILD_ID)

    message = str(caught.value)
    assert "Discord API network error" in message
    assert f"The request to discord.com went through the proxy at 127.0.0.1:{port}" in message
    assert "FERRY_DISABLE_PROXY" in message
    assert sleep.await_count == 0, "a refused proxy must not pay the 1s retry sleep"


async def test_a_proxy_502_still_retries(fake_proxy, proxy_env, os_proxy) -> None:
    """SC-135-37 at discord/client.py. Killing: wiring proxy_hint here without
    the permanence gate, i.e. `if hint is not None:` alone.

    This handler jumps over the whole _MAX_RETRIES loop, so an ungated hint
    would abort the metadata phase on a proxy blip it used to survive. The
    captured-request count is the FIRST assertion, so it is the one that fails
    under the mutant.
    """
    from unittest.mock import AsyncMock, patch

    from discord_ferry.core.http import new_session
    from discord_ferry.discord.client import _MAX_RETRIES
    from discord_ferry.errors import MigrationError

    make, captured = fake_proxy
    server = await make(b"502 Bad Gateway")
    port = server.sockets[0].getsockname()[1]
    async with server:
        with (
            os_proxy({}),
            proxy_env(HTTPS_PROXY=f"http://127.0.0.1:{port}"),
            patch("discord_ferry.discord.client.asyncio.sleep", new_callable=AsyncMock),
        ):
            async with new_session() as session:
                with pytest.raises(MigrationError) as caught:
                    await fetch_guild_roles(session, TOKEN, GUILD_ID)

    assert len(captured) == _MAX_RETRIES, "the 502 was treated as permanent and never retried"
    message = str(caught.value)
    assert "Discord API network error" in message
    assert f"The request to discord.com went through the proxy at 127.0.0.1:{port}" in message


# ---------------------------------------------------------------------------
# download_role_icon against a real local server (#980)
# ---------------------------------------------------------------------------

_ICON_CAP = 2_500_000


async def _download_icon(cdn_path: str):
    """Run download_role_icon with its CDN URL redirected to the local server."""
    async with local_cdn() as cdn, aiohttp.ClientSession() as real:
        session = RewritingSession(real, cdn.url(cdn_path))
        icon = await asyncio.wait_for(
            download_role_icon(session, "r1", "hash"),  # type: ignore[arg-type]
            timeout=10,
        )
        await asyncio.sleep(0.2)  # let the server notice a closed connection
        return icon, cdn, session


async def test_download_role_icon_accepts_a_body_of_exactly_the_cap():
    icon, _, _ = await _download_icon(f"/chunked/{_ICON_CAP}")
    assert icon is not None
    assert len(icon) == _ICON_CAP


async def test_download_role_icon_rejects_a_body_one_byte_over_the_cap():
    icon, _, _ = await _download_icon(f"/body/{_ICON_CAP + 1}")
    assert icon is None


async def test_download_role_icon_stops_reading_an_undeclared_oversize_body():
    icon, cdn, _ = await _download_icon("/endless")
    assert icon is None
    assert cdn.sent < ENDLESS_LIMIT // 2, f"server sent {cdn.sent} bytes, the client kept reading"


async def test_download_role_icon_rejects_a_declared_oversize_without_reading_it():
    icon, cdn, _ = await _download_icon("/lying/30000000")
    assert icon is None
    assert cdn.sent <= 2 * 65536


async def test_download_role_icon_does_not_follow_a_redirect():
    icon, cdn, _ = await _download_icon("/redirect")
    assert icon is None
    assert cdn.target_hits == 0


async def test_download_role_icon_requests_without_following_redirects():
    _, _, session = await _download_icon("/body/10")
    assert len(session.calls) == 1
    assert session.calls[0]["allow_redirects"] is False


async def test_download_role_icon_none_on_a_mid_body_disconnect():
    icon, _, _ = await _download_icon("/cutoff/1000000")
    assert icon is None


async def test_download_role_icon_none_on_timeout():
    class _TimingOut:
        def get(self, url: str, **kwargs: object) -> None:
            raise TimeoutError

    assert await download_role_icon(_TimingOut(), "r1", "hash") is None  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 403 gets its own error class (#1208)
# ---------------------------------------------------------------------------


async def test_discord_403_raises_the_forbidden_subclass(mock_discord: aioresponses) -> None:
    from discord_ferry.errors import DiscordForbiddenError

    url = f"{DISCORD_API}/guilds/{GUILD_ID}/roles"
    mock_discord.get(url, status=403, body="Forbidden")
    async with aiohttp.ClientSession() as session:
        with pytest.raises(DiscordForbiddenError, match="Insufficient permissions"):
            await fetch_guild_roles(session, TOKEN, GUILD_ID)


def test_discord_forbidden_error_is_a_migration_error_but_not_an_auth_error() -> None:
    from discord_ferry.errors import DiscordForbiddenError

    assert issubclass(DiscordForbiddenError, MigrationError)
    assert not issubclass(DiscordForbiddenError, DiscordAuthError)


# ---------------------------------------------------------------------------
# fetch_user (#1208)
# ---------------------------------------------------------------------------


async def test_fetch_user_requests_the_user_route_with_the_token(
    mock_discord: aioresponses,
) -> None:
    from discord_ferry.discord.client import fetch_user

    mock_discord.get(
        f"{DISCORD_API}/users/1505988963628879902",
        payload={"id": "1505988963628879902", "avatar": "4551a51a7078abcdef0123456789abcd"},
    )
    async with aiohttp.ClientSession() as session:
        user = await fetch_user(session, TOKEN, "1505988963628879902")

    assert user["avatar"] == "4551a51a7078abcdef0123456789abcd"
    request = next(iter(mock_discord.requests.values()))[0]
    assert request.kwargs["headers"]["Authorization"] == TOKEN


async def test_fetch_user_returns_a_null_avatar_unchanged(mock_discord: aioresponses) -> None:
    from discord_ferry.discord.client import fetch_user

    mock_discord.get(f"{DISCORD_API}/users/42", payload={"id": "42", "avatar": None})
    async with aiohttp.ClientSession() as session:
        user = await fetch_user(session, TOKEN, "42")
    assert user["avatar"] is None


@pytest.mark.parametrize(
    "user_id", ["abc", "../guilds/1", "1/../2", "", "٣", "0", "12 3", "1" * 21, "1" * 5000]
)
async def test_fetch_user_refuses_a_non_snowflake_before_any_request(
    mock_discord: aioresponses, user_id: str
) -> None:
    from discord_ferry.discord.client import fetch_user

    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError, match="not a snowflake"):
            await fetch_user(session, TOKEN, user_id)
    assert mock_discord.requests == {}


async def test_fetch_user_unknown_user_is_a_plain_migration_error(
    mock_discord: aioresponses,
) -> None:
    from discord_ferry.discord.client import fetch_user
    from discord_ferry.errors import DiscordForbiddenError

    mock_discord.get(
        f"{DISCORD_API}/users/1", status=404, payload={"code": 10013, "message": "Unknown User"}
    )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError) as caught:
            await fetch_user(session, TOKEN, "1")
    assert not isinstance(caught.value, DiscordForbiddenError | DiscordAuthError)


async def test_fetch_user_401_raises_discord_auth_error(mock_discord: aioresponses) -> None:
    from discord_ferry.discord.client import fetch_user

    mock_discord.get(f"{DISCORD_API}/users/1", status=401, body="401: Unauthorized")
    async with aiohttp.ClientSession() as session:
        with pytest.raises(DiscordAuthError):
            await fetch_user(session, TOKEN, "1")


async def test_fetch_user_403_raises_the_forbidden_error(mock_discord: aioresponses) -> None:
    from discord_ferry.discord.client import fetch_user
    from discord_ferry.errors import DiscordForbiddenError

    mock_discord.get(f"{DISCORD_API}/users/1", status=403, body="Forbidden")
    async with aiohttp.ClientSession() as session:
        with pytest.raises(DiscordForbiddenError):
            await fetch_user(session, TOKEN, "1")


async def test_fetch_user_refuses_a_response_that_is_not_an_object(
    mock_discord: aioresponses,
) -> None:
    from discord_ferry.discord.client import fetch_user

    mock_discord.get(f"{DISCORD_API}/users/1", payload=["not", "an", "object"])
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError, match="unexpected user response"):
            await fetch_user(session, TOKEN, "1")


@pytest.mark.parametrize("status", [200, 302, 401, 429, 503])
async def test_discord_get_once_sends_exactly_one_request(status: int) -> None:
    """The setup check's Discord GET never retries or follows a redirect (#1668)."""
    with aioresponses() as mocked:
        mocked.get(
            f"{DISCORD_API}/users/@me",
            status=status,
            payload={"id": "1"},
            headers={"Location": "https://evil.test/"},
            repeat=True,
        )
        mocked.get("https://evil.test/", payload={"id": "2"})
        async with aiohttp.ClientSession() as session:
            got_status, body = await discord_get_once(session, "discord-token", "/users/@me")
        requests = [str(url) for (_method, url) in mocked.requests]
        calls = sum(len(entries) for entries in mocked.requests.values())
    assert calls == 1
    assert not any("evil.test" in url for url in requests)
    assert got_status == status
    assert body == ({"id": "1"} if status == 200 else None)
