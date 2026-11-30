"""Tests for Discord metadata persistence."""

import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import aiohttp
import pytest

from discord_ferry.discord import fetch_and_translate_guild_metadata
from discord_ferry.discord import metadata as metadata_module
from discord_ferry.discord.client import _parse_channel, _parse_role
from discord_ferry.discord.metadata import (
    ChannelMeta,
    DiscordMetadata,
    PermissionPair,
    RoleMeta,
    RoleOverride,
    _dict_to_meta,
    _meta_to_dict,
    load_bound_discord_metadata,
    load_discord_metadata,
    load_discord_metadata_for_resume,
    read_cached_metadata,
    save_discord_metadata,
)
from discord_ferry.discord.permissions import ALL_STOAT_PERMISSIONS, translate_permissions
from discord_ferry.errors import MigrationError


def _permission_capture() -> Any:
    assert hasattr(metadata_module, "capture_permission_source"), "Raw source capture is missing"
    roles = [
        _parse_role(
            {
                "id": "111",
                "name": "private-name",
                "permissions": "8",
                "position": 0,
                "managed": False,
                "token": "private-token-value",
            }
        ),
        _parse_role(
            {
                "id": "222",
                "name": "managed-name",
                "permissions": str(1 << 100),
                "position": 2,
                "managed": True,
            }
        ),
    ]
    channels = [
        _parse_channel(
            {
                "id": "333",
                "name": "private-channel-name",
                "type": 0,
                "permission_overwrites": [
                    {"id": "111", "type": 0, "allow": "0", "deny": str(1 << 10)},
                    {"id": "222", "type": 0, "allow": str(1 << 100), "deny": "0"},
                    {"id": "987654321098765432", "type": 1, "allow": "0", "deny": "0"},
                ],
            }
        )
    ]
    return metadata_module.capture_permission_source("111", roles, channels)


def test_legacy_and_absent_source_evidence_round_trip() -> None:
    meta = DiscordMetadata("111", "old", 0, {}, {})
    assert hasattr(meta, "permission_source"), "Optional source evidence is missing"
    assert meta.permission_source is None
    assert _dict_to_meta(_meta_to_dict(meta)).permission_source is None


def test_permission_source_preserves_raw_inventory_and_excludes_private_values(
    tmp_path: Path,
) -> None:
    source = _permission_capture()
    assert source.schema_version == 1 and source.guild_id == "111"
    assert source.roles[0].permissions == 8
    assert source.roles[1].managed is True and source.roles[1].permissions == 1 << 100
    assert source.channels[0].member_overwrite_count == 1
    assert len(source.channels[0].overwrites) == 2
    assert source.covered_channel_ids == frozenset({"333"})
    meta = DiscordMetadata("111", "now", 0, {}, {}, permission_source=source)
    save_discord_metadata(meta, tmp_path)
    loaded = load_discord_metadata(tmp_path)
    assert loaded is not None and loaded.permission_source == source
    text = (tmp_path / "discord_metadata.json").read_text()
    for excluded in (
        "private-name",
        "managed-name",
        "private-channel-name",
        "private-token-value",
        "987654321098765432",
        "ready",
    ):
        assert excluded not in text


def test_thread_source_validation_requires_complete_parent() -> None:
    from discord_ferry.core.permissions import PermissionSourceEvidence, SourceChannel, SourceRole

    source = PermissionSourceEvidence(
        "111",
        "discord-to-stoat-v1",
        (SourceRole("111", 0, 0, False, frozenset({"id", "permissions", "position", "managed"})),),
        (
            SourceChannel(
                "222",
                11,
                None,
                None,
                frozenset(
                    {
                        "id",
                        "type",
                        "parent_id",
                        "thread_metadata.archived",
                        "thread_metadata.locked",
                    }
                ),
                parent_id="223",
                thread_archived=False,
                thread_locked=False,
            ),
        ),
        frozenset({"222"}),
        "",
    )
    meta = DiscordMetadata("111", "now", 0, {}, {}, permission_source=source)
    assert metadata_module.validate_permission_source(meta, frozenset({"222"}))


def test_thread_source_validation_accepts_complete_active_parent() -> None:
    roles = [
        _parse_role(
            {
                "id": "111",
                "name": "everyone",
                "permissions": "8",
                "position": 0,
                "managed": False,
            }
        )
    ]
    parent = _parse_channel(
        {
            "id": "223",
            "name": "parent",
            "type": 0,
            "nsfw": False,
            "permission_overwrites": [],
        }
    )
    child = _parse_channel(
        {
            "id": "222",
            "name": "thread",
            "type": 11,
            "parent_id": "223",
            "thread_metadata": {"archived": False, "locked": False},
        }
    )
    source = metadata_module.capture_permission_source("111", roles, [parent, child])
    meta = DiscordMetadata("111", "now", translate_permissions(8), {}, {}, permission_source=source)
    assert metadata_module.validate_permission_source(meta, frozenset({"222"})) == ()


def test_source_fingerprint_is_structural_canonical_and_input_independent() -> None:
    original = _permission_capture()
    roles = [
        _parse_role(
            {
                "id": r.id,
                "name": "renamed",
                "permissions": str(r.permissions),
                "position": r.position,
                "managed": r.managed,
                **({"token": "another-private-value"} if r.id == "111" else {}),
            }
        )
        for r in reversed(original.roles)
    ]
    channel = _parse_channel(
        {
            "id": "333",
            "name": "renamed",
            "type": 0,
            "permission_overwrites": [
                {"id": "222", "type": 0, "allow": str(1 << 100), "deny": "0"},
                {"id": "111", "type": 0, "allow": "0", "deny": str(1 << 10)},
                {"id": "888888888888888888", "type": 1, "allow": "0", "deny": "0"},
            ],
        }
    )
    reordered = metadata_module.capture_permission_source("111", roles, [channel])
    assert original.fingerprint == reordered.fingerprint
    roles[0].permissions = 0
    channel.permission_overwrites[0].allow = 0
    assert reordered.roles[1].permissions == 1 << 100
    assert reordered.channels[0].overwrites[1].allow == 1 << 100
    changed = metadata_module.capture_permission_source("111", roles, [channel])
    assert changed.fingerprint != original.fingerprint


def test_capture_never_upgrades_absent_fields_from_parser_defaults() -> None:
    assert hasattr(metadata_module, "capture_permission_source"), "Raw source capture is missing"
    role = _parse_role({"id": "111", "name": "ordinary", "permissions": "0"})
    omitted = _parse_channel({"id": "333", "name": "general", "type": 0})
    explicit = _parse_channel(
        {"id": "444", "name": "general", "type": 0, "permission_overwrites": []}
    )
    source = metadata_module.capture_permission_source("111", [role], [omitted, explicit])
    assert source.roles[0].position is None and source.roles[0].managed is None
    assert source.channels[0].overwrites is None
    assert source.channels[0].member_overwrite_count is None
    assert source.channels[1].overwrites == ()
    assert source.channels[1].member_overwrite_count == 0


def test_source_codec_keeps_versions_and_fingerprints_without_inventing_authority() -> None:
    source = replace(
        _permission_capture(),
        schema_version=99,
        translation_version="unknown",
        fingerprint="not-validated",
    )
    meta = DiscordMetadata("111", "now", 0, {}, {}, permission_source=source)
    loaded = _dict_to_meta(_meta_to_dict(meta))
    assert loaded.permission_source == source


def test_malformed_source_payload_does_not_make_legacy_metadata_unreadable() -> None:
    source = _permission_capture()
    meta = DiscordMetadata("111", "now", 0, {}, {}, permission_source=source)
    for bad in (True, [], "invalid", {"schema_version": 1}):
        data = _meta_to_dict(meta)
        data["permission_source"] = bad
        loaded = _dict_to_meta(data)
        assert loaded.guild_id == "111" and loaded.permission_source is None
    data = _meta_to_dict(meta)
    data["permission_source"]["roles"][0]["permissions"] = True
    assert _dict_to_meta(data).permission_source is None


def test_source_save_uses_existing_atomic_owner_and_preserves_previous_bytes(
    tmp_path: Path,
) -> None:
    source = _permission_capture()
    meta = DiscordMetadata("111", "old", 0, {}, {})
    save_discord_metadata(meta, tmp_path)
    path = tmp_path / "discord_metadata.json"
    before = path.read_bytes()
    meta.permission_source = source
    with (
        patch("discord_ferry.discord.metadata.atomic_write_text", side_effect=OSError("synthetic")),
        pytest.raises(OSError, match="synthetic"),
    ):
        save_discord_metadata(meta, tmp_path)
    assert path.read_bytes() == before


def _validation_metadata() -> DiscordMetadata:
    roles = [
        _parse_role(
            {"id": "111", "name": "everyone", "permissions": "0", "position": 0, "managed": False}
        ),
        _parse_role(
            {
                "id": "222",
                "name": "ordinary",
                "permissions": str(1 << 10),
                "position": 1,
                "managed": False,
            }
        ),
        _parse_role(
            {
                "id": "555",
                "name": "managed",
                "permissions": str(1 << 100),
                "position": 2,
                "managed": True,
            }
        ),
    ]
    channels = [
        _parse_channel(
            {
                "id": "333",
                "name": "general",
                "type": 0,
                "permission_overwrites": [
                    {"id": "111", "type": 0, "allow": str(1 << 10), "deny": "0"},
                    {"id": "222", "type": 0, "allow": "0", "deny": str(1 << 11)},
                ],
            }
        ),
        _parse_channel({"id": "444", "name": "empty", "type": 0, "permission_overwrites": []}),
        _parse_channel({"id": "666", "name": "unselected", "type": 4}),
    ]
    return DiscordMetadata(
        "111",
        "now",
        0,
        {"222": PermissionPair(translate_permissions(1 << 10), 0)},
        {
            "333": ChannelMeta(
                False,
                PermissionPair(translate_permissions(1 << 10), 0),
                [RoleOverride("222", 0, translate_permissions(1 << 11))],
            ),
            "444": ChannelMeta(False),
            "666": ChannelMeta(False),
        },
        role_metadata={"222": RoleMeta(position=1)},
        permission_source=metadata_module.capture_permission_source("111", roles, channels),
    )


def _validate_source(
    meta: DiscordMetadata, selected: frozenset[str] = frozenset({"333", "444"})
) -> Any:
    assert hasattr(metadata_module, "validate_permission_source"), (
        "Source evidence validation is missing"
    )
    return metadata_module.validate_permission_source(meta, selected)


def _refingerprint(meta: DiscordMetadata, **changes: Any) -> None:
    source = replace(meta.permission_source, **changes)
    meta.permission_source = replace(
        source, fingerprint=metadata_module._permission_source_fingerprint(source)
    )


def test_legacy_metadata_cannot_prove_permissions() -> None:
    problems = _validate_source(DiscordMetadata("111", "old", 0, {}, {}))
    assert problems and all(p.reason == "unverified" for p in problems)


@pytest.mark.parametrize("channel_id", ["", " ", "not-a-source-id"])
@pytest.mark.parametrize("legacy", [False, True])
def test_source_validation_reports_malformed_selection_as_unverified(
    channel_id: str, legacy: bool
) -> None:
    meta = _validation_metadata()
    if legacy:
        meta.permission_source = None
    for validate in (
        metadata_module.validate_permission_source,
        metadata_module.validate_source_snapshot,
    ):
        problems = validate(meta, frozenset({"333", channel_id}))
        assert problems and problems[0].reason == "unverified"
        assert problems[0].entity_ids == ("333",)


def test_complete_selected_source_validates_without_claiming_target_authority(
    tmp_path: Path,
) -> None:
    meta = _validation_metadata()
    before = _meta_to_dict(meta)
    assert _validate_source(meta) == ()
    assert _meta_to_dict(meta) == before
    save_discord_metadata(meta, tmp_path)
    loaded = load_discord_metadata(tmp_path)
    assert loaded is not None and _validate_source(loaded) == ()
    assert "ready" not in json.dumps(_meta_to_dict(loaded))
    assert _validate_source(meta, frozenset({"666"}))
    assert _validate_source(meta, frozenset({"999"}))


@pytest.mark.parametrize(
    "field,value",
    [
        ("schema_version", 2),
        ("translation_version", "unknown"),
        ("guild_id", "999"),
        ("fingerprint", "changed"),
    ],
)
def test_source_validation_rejects_wrong_binding_or_contract(field: str, value: object) -> None:
    meta = _validation_metadata()
    meta.permission_source = replace(meta.permission_source, **{field: value})
    problems = _validate_source(meta)
    assert problems and problems[0].reason == "unverified"


@pytest.mark.parametrize(
    "change",
    [
        "role-duplicate",
        "channel-duplicate",
        "overwrite-duplicate",
        "unknown-role",
        "everyone-missing",
        "coverage-missing",
        "coverage-extra",
        "role-presence",
        "role-permissions",
        "role-position",
        "role-managed",
        "channel-presence",
        "channel-type",
        "channel-overwrites",
        "member-count",
    ],
)
def test_source_validation_rejects_incomplete_or_ambiguous_facts(change: str) -> None:
    meta = _validation_metadata()
    source = meta.permission_source
    assert source is not None
    role, channel = source.roles[1], source.channels[0]
    changes: dict[str, Any]
    if change == "role-duplicate":
        changes = {"roles": (*source.roles, role)}
    elif change == "channel-duplicate":
        changes = {"channels": (*source.channels, channel)}
    elif change in ("overwrite-duplicate", "unknown-role"):
        assert channel.overwrites is not None
        overwrite = channel.overwrites[0]
        if change == "unknown-role":
            overwrite = replace(overwrite, role_id="999")
        changes = {
            "channels": (
                replace(channel, overwrites=(*channel.overwrites, overwrite)),
                *source.channels[1:],
            )
        }
    elif change == "everyone-missing":
        changes = {"roles": source.roles[1:]}
    elif change.startswith("coverage"):
        changes = {
            "covered_channel_ids": frozenset({"333"})
            if change == "coverage-missing"
            else source.covered_channel_ids | {"999"}
        }
    elif change.startswith("role-"):
        field = change.removeprefix("role-")
        kwargs = (
            {"capture_fields": role.capture_fields - {"permissions"}}
            if field == "presence"
            else {field: None}
        )
        changes = {"roles": (source.roles[0], replace(role, **kwargs), *source.roles[2:])}
    else:
        field = change.removeprefix("channel-")
        if field == "presence":
            kwargs = {"capture_fields": channel.capture_fields - {"permission_overwrites"}}
        else:
            kwargs = {"member_overwrite_count" if field == "member-count" else field: None}
        changes = {"channels": (replace(channel, **kwargs), *source.channels[1:])}
    _refingerprint(meta, **changes)
    problems = _validate_source(meta)
    assert problems and problems[0].reason == "unverified"


@pytest.mark.parametrize(
    "change",
    [
        "default",
        "role-allow",
        "role-deny",
        "role-missing",
        "role-extra",
        "default-overwrite",
        "default-overwrite-missing",
        "role-overwrite",
        "role-overwrite-missing",
        "role-overwrite-extra",
        "role-overwrite-duplicate",
        "empty-overwrite-extra",
        "channel-missing",
        "boolean-default",
        "boolean-role",
        "boolean-overwrite",
    ],
)
def test_source_validation_rejects_inconsistent_translated_permissions(change: str) -> None:
    meta = _validation_metadata()
    channel = meta.channel_metadata["333"]
    if change == "default":
        meta.server_default_permissions = translate_permissions(1 << 10)
    elif change == "role-allow":
        meta.role_permissions["222"].allow = 0
    elif change == "role-deny":
        meta.role_permissions["222"].deny = translate_permissions(1 << 10)
    elif change == "role-missing":
        del meta.role_permissions["222"]
    elif change == "role-extra":
        meta.role_permissions["555"] = PermissionPair(0, 0)
    elif change == "default-overwrite":
        channel.default_override = PermissionPair(0, 0)
    elif change == "default-overwrite-missing":
        channel.default_override = None
    elif change == "role-overwrite":
        channel.role_overrides[0].deny = 0
    elif change == "role-overwrite-missing":
        channel.role_overrides.clear()
    elif change == "role-overwrite-extra":
        channel.role_overrides.append(RoleOverride("555", 0, 0))
    elif change == "role-overwrite-duplicate":
        channel.role_overrides.append(channel.role_overrides[0])
    elif change == "empty-overwrite-extra":
        meta.channel_metadata["444"].default_override = PermissionPair(0, 0)
    elif change == "channel-missing":
        del meta.channel_metadata["333"]
    elif change == "boolean-default":
        meta.server_default_permissions = False
    elif change == "boolean-role":
        meta.role_permissions["222"].deny = False
    else:
        channel.role_overrides[0].allow = False
    problems = _validate_source(meta)
    assert problems and all(p.reason == "unverified" for p in problems)


@pytest.mark.parametrize("value", [True, -1, 1.5, "0"])
def test_source_validation_refuses_malformed_persisted_raw_values(value: object) -> None:
    data = _meta_to_dict(_validation_metadata())
    data["permission_source"]["roles"][0]["permissions"] = value
    meta = _dict_to_meta(data)
    assert _validate_source(meta)


def test_source_validation_uses_existing_administrator_and_overwrite_translation() -> None:
    meta = _validation_metadata()
    source = meta.permission_source
    assert source is not None
    roles = (replace(source.roles[0], permissions=8), *source.roles[1:])
    channel = source.channels[0]
    assert channel.overwrites is not None
    overwrites = (replace(channel.overwrites[0], allow=8), *channel.overwrites[1:])
    _refingerprint(
        meta, roles=roles, channels=(replace(channel, overwrites=overwrites), *source.channels[1:])
    )
    meta.server_default_permissions = ALL_STOAT_PERMISSIONS
    meta.channel_metadata["333"].default_override = PermissionPair(0, 0)
    assert _validate_source(meta) == ()


def test_metadata_roundtrip_preserves_new_fields(tmp_path: Path) -> None:
    meta = DiscordMetadata(
        guild_id="123",
        fetched_at="2026-06-23T00:00:00+00:00",
        server_default_permissions=7,
        role_permissions={"role-a": PermissionPair(allow=1, deny=2)},
        channel_metadata={"chan-a": ChannelMeta(nsfw=True)},
        role_metadata={"role-a": RoleMeta(hoist=True, position=5)},
        category_positions={"cat-a": 3, "cat-b": 0},
        guild_description="A server",
        guild_nsfw=True,
    )
    save_discord_metadata(meta, tmp_path)
    loaded = load_discord_metadata(tmp_path)
    assert loaded == meta


def test_metadata_legacy_file_loads_with_defaults(tmp_path: Path) -> None:
    # A pre-upgrade discord_metadata.json without the new keys must load.
    legacy = {
        "guild_id": "123",
        "fetched_at": "2026-06-23T00:00:00+00:00",
        "server_default_permissions": 0,
        "role_permissions": {},
        "channel_metadata": {},
    }
    (tmp_path / "discord_metadata.json").write_text(json.dumps(legacy))
    loaded = load_discord_metadata(tmp_path)
    assert loaded is not None
    assert loaded.role_metadata == {}
    assert loaded.category_positions == {}
    assert loaded.guild_description == ""
    assert loaded.guild_nsfw is False


def test_save_load_roundtrip(tmp_path: Path) -> None:
    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="2026-03-01T00:00:00Z",
        server_default_permissions=1_048_576,
        role_permissions={
            "role1": PermissionPair(allow=4_194_304, deny=0),
        },
        channel_metadata={
            "ch1": ChannelMeta(
                nsfw=True,
                default_override=PermissionPair(allow=4_194_304, deny=8_388_608),
                role_overrides=[
                    RoleOverride(discord_role_id="role1", allow=4_194_304, deny=0),
                ],
            ),
        },
    )
    save_discord_metadata(meta, tmp_path)
    loaded = load_discord_metadata(tmp_path)
    assert loaded is not None
    assert loaded.guild_id == "111"
    assert loaded.server_default_permissions == 1_048_576
    assert loaded.role_permissions["role1"].allow == 4_194_304
    assert loaded.channel_metadata["ch1"].nsfw is True
    assert loaded.channel_metadata["ch1"].default_override is not None
    assert loaded.channel_metadata["ch1"].default_override.deny == 8_388_608
    assert len(loaded.channel_metadata["ch1"].role_overrides) == 1
    assert loaded.channel_metadata["ch1"].role_overrides[0].discord_role_id == "role1"


def test_load_missing_returns_none(tmp_path: Path) -> None:
    assert load_discord_metadata(tmp_path) is None


def test_save_creates_directory(tmp_path: Path) -> None:
    nested = tmp_path / "deep" / "dir"
    meta = DiscordMetadata(
        guild_id="x",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
    )
    save_discord_metadata(meta, nested)
    assert (nested / "discord_metadata.json").exists()


def test_empty_metadata_roundtrip(tmp_path: Path) -> None:
    meta = DiscordMetadata(
        guild_id="empty",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
    )
    save_discord_metadata(meta, tmp_path)
    loaded = load_discord_metadata(tmp_path)
    assert loaded is not None
    assert loaded.role_permissions == {}
    assert loaded.channel_metadata == {}


def test_channel_without_overrides(tmp_path: Path) -> None:
    meta = DiscordMetadata(
        guild_id="g",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={
            "ch1": ChannelMeta(nsfw=False),
        },
    )
    save_discord_metadata(meta, tmp_path)
    loaded = load_discord_metadata(tmp_path)
    assert loaded is not None
    assert loaded.channel_metadata["ch1"].default_override is None
    assert loaded.channel_metadata["ch1"].role_overrides == []


_DISCORD_API = "https://discord.com/api/v10"
_GUILD_ID = "999000000000000001"


async def test_guild_emoji_catalog_captures_valid_records_and_discards_malformed_ones() -> None:
    """Guild metadata keeps only usable custom-emoji records for later phases."""
    from aioresponses import aioresponses

    with aioresponses() as mocked:
        mocked.get(
            f"{_DISCORD_API}/guilds/{_GUILD_ID}",
            payload={
                "id": _GUILD_ID,
                "name": "Test",
                "emojis": [
                    {"id": "111", "name": "still", "animated": False, "available": True},
                    {"id": "222", "name": "spin", "animated": True, "available": False},
                    {"id": "not-an-id", "name": "bad", "animated": False, "available": True},
                    {"id": "333", "name": "wrong-type", "animated": 0, "available": True},
                ],
            },
        )
        mocked.get(f"{_DISCORD_API}/guilds/{_GUILD_ID}/roles", payload=[])
        mocked.get(f"{_DISCORD_API}/guilds/{_GUILD_ID}/channels", payload=[])
        async with aiohttp.ClientSession() as session:
            metadata = await fetch_and_translate_guild_metadata(session, "test-token", _GUILD_ID)

    assert metadata.guild_emojis == (
        metadata_module.GuildEmojiMeta("111", "still", False, True),
        metadata_module.GuildEmojiMeta("222", "spin", True, False),
    )


def test_guild_emoji_catalog_round_trip_and_legacy_default(tmp_path: Path) -> None:
    meta = DiscordMetadata(
        _GUILD_ID,
        "now",
        0,
        {},
        {},
        guild_emojis=(metadata_module.GuildEmojiMeta("111", "still", False, True),),
    )
    save_discord_metadata(meta, tmp_path)
    loaded = load_discord_metadata(tmp_path)
    assert loaded is not None and loaded.guild_emojis == meta.guild_emojis
    payload = _meta_to_dict(meta)
    payload.pop("guild_emojis")
    assert _dict_to_meta(payload).guild_emojis == ()


async def test_everyone_deny_view_channel_produces_stoat_deny_bit() -> None:
    """Discord @everyone VIEW_CHANNEL deny -> Stoat ViewChannel deny bit."""
    from aioresponses import aioresponses

    discord_view_channel = 1 << 10  # Discord VIEW_CHANNEL bit
    stoat_view_channel = 1 << 20  # Stoat ViewChannel bit

    channel_id = "555000000000000001"

    mock_roles = [
        {
            "id": _GUILD_ID,  # @everyone role id == guild_id
            "name": "@everyone",
            "permissions": "0",
            "position": 0,
            "color": 0,
            "hoist": False,
            "managed": False,
        },
    ]

    mock_channels = [
        {
            "id": channel_id,
            "name": "private-channel",
            "type": 0,
            "nsfw": False,
            "permission_overwrites": [
                {
                    "id": _GUILD_ID,  # @everyone override
                    "type": 0,  # role type
                    "allow": "0",
                    "deny": str(discord_view_channel),
                },
            ],
        },
    ]

    mock_guild = {"id": _GUILD_ID, "name": "Test", "banner": None}

    with aioresponses() as m:
        m.get(f"{_DISCORD_API}/guilds/{_GUILD_ID}", payload=mock_guild)
        m.get(f"{_DISCORD_API}/guilds/{_GUILD_ID}/roles", payload=mock_roles)
        m.get(f"{_DISCORD_API}/guilds/{_GUILD_ID}/channels", payload=mock_channels)

        async with aiohttp.ClientSession() as session:
            meta = await fetch_and_translate_guild_metadata(session, "test-token", _GUILD_ID)

    ch_meta = meta.channel_metadata[channel_id]
    assert ch_meta.default_override is not None, "Expected default_override for @everyone deny"
    assert ch_meta.default_override.deny & stoat_view_channel, (
        f"Expected Stoat ViewChannel deny bit (1<<20), got {ch_meta.default_override.deny}"
    )


_STAFF_CHANNEL = "555000000000000002"
_ADMIN_ROLE = "777000000000000001"
_ADMINISTRATOR = 1 << 3  # Discord ADMINISTRATOR


def _role(role_id: str, name: str, permissions: int = 0, position: int = 0) -> dict[str, object]:
    """One Discord role payload, in the shape the roles endpoint returns."""
    return {
        "id": role_id,
        "name": name,
        "permissions": str(permissions),
        "position": position,
        "color": 0,
        "hoist": False,
        "managed": False,
    }


async def _fetch_one_channel(
    overwrites: list[dict[str, object]],
    *,
    roles: list[dict[str, object]] | None = None,
) -> DiscordMetadata:
    """Fetch metadata for a guild with one text channel carrying ``overwrites``."""
    from aioresponses import aioresponses

    channels = [
        {
            "id": _STAFF_CHANNEL,
            "name": "staff",
            "type": 0,
            "nsfw": False,
            "permission_overwrites": overwrites,
        }
    ]
    with aioresponses() as m:
        m.get(
            f"{_DISCORD_API}/guilds/{_GUILD_ID}",
            payload={"id": _GUILD_ID, "name": "Test", "banner": None},
        )
        m.get(
            f"{_DISCORD_API}/guilds/{_GUILD_ID}/roles",
            payload=roles if roles is not None else [_role(_GUILD_ID, "@everyone")],
        )
        m.get(f"{_DISCORD_API}/guilds/{_GUILD_ID}/channels", payload=channels)
        async with aiohttp.ClientSession() as session:
            return await fetch_and_translate_guild_metadata(session, "test-token", _GUILD_ID)


async def test_everyone_overwrite_allowing_administrator_translates_to_zero() -> None:
    """SC-1.1 (#986): Discord grants nothing by ADMINISTRATOR inside an overwrite."""
    meta = await _fetch_one_channel(
        [{"id": _GUILD_ID, "type": 0, "allow": str(_ADMINISTRATOR), "deny": "0"}]
    )
    override = meta.channel_metadata[_STAFF_CHANNEL].default_override
    assert override is not None
    assert override.allow == 0


async def test_role_overwrite_allowing_administrator_keeps_only_send_messages() -> None:
    """SC-1.2 (#986): the overwrite's other bits survive, the shortcut does not."""
    meta = await _fetch_one_channel(
        [
            {
                "id": _ADMIN_ROLE,
                "type": 0,
                "allow": str(_ADMINISTRATOR | (1 << 11)),  # plus SEND_MESSAGES
                "deny": "0",
            }
        ]
    )
    (override,) = meta.channel_metadata[_STAFF_CHANNEL].role_overrides
    assert override.allow == translate_permissions(1 << 11)
    assert override.allow == 1 << 22  # Stoat SendMessage and nothing else


async def test_everyone_overwrite_denying_administrator_keeps_the_other_deny_bits() -> None:
    """SC-1.4: the deny side behaves exactly as before the fix."""
    meta = await _fetch_one_channel(
        [{"id": _GUILD_ID, "type": 0, "allow": "0", "deny": str(_ADMINISTRATOR | (1 << 10))}]
    )
    override = meta.channel_metadata[_STAFF_CHANNEL].default_override
    assert override is not None
    assert override.deny == 1 << 20  # Stoat ViewChannel only


async def test_role_level_administrator_still_expands_while_an_overwrite_does_not() -> None:
    """SC-1.5: the keyword reaches overwrites only, never role or server-default permissions."""
    meta = await _fetch_one_channel(
        [{"id": _ADMIN_ROLE, "type": 0, "allow": str(_ADMINISTRATOR), "deny": "0"}],
        roles=[
            _role(_GUILD_ID, "@everyone", _ADMINISTRATOR),
            _role(_ADMIN_ROLE, "Admin", _ADMINISTRATOR, position=1),
        ],
    )
    assert meta.server_default_permissions == ALL_STOAT_PERMISSIONS
    assert meta.role_permissions[_ADMIN_ROLE].allow == ALL_STOAT_PERMISSIONS
    (override,) = meta.channel_metadata[_STAFF_CHANNEL].role_overrides
    assert override.allow == 0


def test_user_override_channels_roundtrip(tmp_path: Path) -> None:
    """user_override_channels persists through save/load cycle."""
    overrides = [
        {"channel_id": "ch1", "channel_name": "general", "override_count": 3},
        {"channel_id": "ch2", "channel_name": "mods", "override_count": 1},
    ]
    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="2026-03-01T00:00:00Z",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        user_override_channels=overrides,
    )
    save_discord_metadata(meta, tmp_path)
    loaded = load_discord_metadata(tmp_path)
    assert loaded is not None
    assert len(loaded.user_override_channels) == 2
    assert loaded.user_override_channels[0]["channel_id"] == "ch1"
    assert loaded.user_override_channels[0]["override_count"] == 3
    assert loaded.user_override_channels[1]["channel_name"] == "mods"


def test_user_override_channels_empty_by_default(tmp_path: Path) -> None:
    """user_override_channels defaults to empty list."""
    meta = DiscordMetadata(
        guild_id="g",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
    )
    assert meta.user_override_channels == []
    save_discord_metadata(meta, tmp_path)
    loaded = load_discord_metadata(tmp_path)
    assert loaded is not None
    assert loaded.user_override_channels == []


def test_user_override_channels_backward_compat(tmp_path: Path) -> None:
    """Loading old metadata without user_override_channels field returns empty list."""
    import json

    old_data = {
        "guild_id": "111",
        "fetched_at": "t",
        "server_default_permissions": 0,
        "role_permissions": {},
        "channel_metadata": {},
        # No user_override_channels key — old format
    }
    (tmp_path / "discord_metadata.json").write_text(json.dumps(old_data), encoding="utf-8")
    loaded = load_discord_metadata(tmp_path)
    assert loaded is not None
    assert loaded.user_override_channels == []


async def test_user_overrides_counted_in_fetch() -> None:
    """fetch_and_translate_guild_metadata counts user overrides per channel."""
    from aioresponses import aioresponses

    guild_id = "999000000000000001"

    mock_roles = [
        {
            "id": guild_id,
            "name": "@everyone",
            "permissions": "0",
            "position": 0,
            "color": 0,
            "hoist": False,
            "managed": False,
        },
    ]

    mock_channels = [
        {
            "id": "ch1",
            "name": "general",
            "type": 0,
            "nsfw": False,
            "permission_overwrites": [
                {"id": "user1", "type": 1, "allow": "0", "deny": "1024"},
                {"id": "user2", "type": 1, "allow": "0", "deny": "1024"},
                {"id": guild_id, "type": 0, "allow": "0", "deny": "0"},
            ],
        },
        {
            "id": "ch2",
            "name": "no-overrides",
            "type": 0,
            "nsfw": False,
            "permission_overwrites": [],
        },
    ]

    mock_guild = {"id": guild_id, "name": "Test", "banner": None}

    with aioresponses() as m:
        m.get(
            f"https://discord.com/api/v10/guilds/{guild_id}",
            payload=mock_guild,
        )
        m.get(
            f"https://discord.com/api/v10/guilds/{guild_id}/roles",
            payload=mock_roles,
        )
        m.get(
            f"https://discord.com/api/v10/guilds/{guild_id}/channels",
            payload=mock_channels,
        )

        async with aiohttp.ClientSession() as session:
            meta = await fetch_and_translate_guild_metadata(session, "test-token", guild_id)

    assert len(meta.user_override_channels) == 1
    assert meta.user_override_channels[0]["channel_id"] == "ch1"
    assert meta.user_override_channels[0]["channel_name"] == "general"
    assert meta.user_override_channels[0]["override_count"] == 2


async def test_banner_hash_extracted() -> None:
    """fetch_and_translate_guild_metadata extracts banner hash from guild data."""
    from aioresponses import aioresponses

    guild_id = "999000000000000001"

    mock_guild = {
        "id": guild_id,
        "name": "Test Guild",
        "banner": "abc123",
    }

    mock_roles = [
        {
            "id": guild_id,
            "name": "@everyone",
            "permissions": "0",
            "position": 0,
            "color": 0,
            "hoist": False,
            "managed": False,
        },
    ]

    mock_channels: list[dict[str, object]] = []

    with aioresponses() as m:
        m.get(f"{_DISCORD_API}/guilds/{guild_id}", payload=mock_guild)
        m.get(f"{_DISCORD_API}/guilds/{guild_id}/roles", payload=mock_roles)
        m.get(f"{_DISCORD_API}/guilds/{guild_id}/channels", payload=mock_channels)

        async with aiohttp.ClientSession() as session:
            meta = await fetch_and_translate_guild_metadata(session, "test-token", guild_id)

    assert meta.banner_hash == "abc123"


async def test_no_banner_hash() -> None:
    """fetch_and_translate_guild_metadata returns empty banner_hash when guild has no banner."""
    from aioresponses import aioresponses

    guild_id = "999000000000000001"

    mock_guild = {
        "id": guild_id,
        "name": "Test Guild",
        "banner": None,
    }

    mock_roles = [
        {
            "id": guild_id,
            "name": "@everyone",
            "permissions": "0",
            "position": 0,
            "color": 0,
            "hoist": False,
            "managed": False,
        },
    ]

    mock_channels: list[dict[str, object]] = []

    with aioresponses() as m:
        m.get(f"{_DISCORD_API}/guilds/{guild_id}", payload=mock_guild)
        m.get(f"{_DISCORD_API}/guilds/{guild_id}/roles", payload=mock_roles)
        m.get(f"{_DISCORD_API}/guilds/{guild_id}/channels", payload=mock_channels)

        async with aiohttp.ClientSession() as session:
            meta = await fetch_and_translate_guild_metadata(session, "test-token", guild_id)

    assert meta.banner_hash == ""


async def _fetch_with_guild_fields(guild_fields: dict[str, object]) -> DiscordMetadata:
    """Run the real fetch against a mocked Discord guild object with these extra fields."""
    from aioresponses import aioresponses

    guild = {"id": _GUILD_ID, "name": "Test Guild", **guild_fields}
    with aioresponses() as m:
        m.get(f"{_DISCORD_API}/guilds/{_GUILD_ID}", payload=guild)
        m.get(f"{_DISCORD_API}/guilds/{_GUILD_ID}/roles", payload=[])
        m.get(f"{_DISCORD_API}/guilds/{_GUILD_ID}/channels", payload=[])
        async with aiohttp.ClientSession() as session:
            return await fetch_and_translate_guild_metadata(session, "test-token", _GUILD_ID)


async def test_system_channel_fields_are_captured_from_the_guild_object() -> None:
    """SC-3.1: the join-notice channel id and the flags come from the guild object."""
    meta = await _fetch_with_guild_fields({"system_channel_id": "100", "system_channel_flags": 5})
    assert meta.system_channel_id == "100"
    assert meta.system_channel_flags == 5


@pytest.mark.parametrize(
    ("guild_fields", "expected_id", "expected_flags"),
    [
        ({"system_channel_id": None, "system_channel_flags": None}, "", 0),
        ({"system_channel_id": "abc", "system_channel_flags": "x"}, "", 0),
        ({"system_channel_id": "../1"}, "", 0),
        ({"system_channel_id": 12345}, "", 0),
        ({"system_channel_id": "100", "system_channel_flags": True}, "100", 0),
        ({"system_channel_id": "100", "system_channel_flags": -1}, "100", 0),
        ({}, "", 0),
    ],
)
async def test_malformed_system_channel_values_from_discord_are_kept_out(
    guild_fields: dict[str, object], expected_id: str, expected_flags: int
) -> None:
    """SC-3.2: null, a non-snowflake, a wrong type or a missing key never raises."""
    meta = await _fetch_with_guild_fields(guild_fields)
    assert meta.system_channel_id == expected_id
    assert meta.system_channel_flags == expected_flags


@pytest.mark.parametrize("system_channel_id", ["100", "", None])
def test_system_channel_fields_round_trip_through_the_saved_file(
    tmp_path: Path, system_channel_id: str | None
) -> None:
    """SC-3.3: both fields survive save then load, and "not recorded" stays not recorded."""
    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="2026-11-27T00:00:00+00:00",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        system_channel_id=system_channel_id,
        system_channel_flags=5,
    )
    save_discord_metadata(meta, tmp_path)
    loaded = load_discord_metadata(tmp_path)
    assert loaded is not None
    assert loaded.system_channel_id == system_channel_id
    assert loaded.system_channel_flags == 5


def test_a_metadata_file_from_an_older_ferry_loads_as_not_recorded(tmp_path: Path) -> None:
    """SC-3.4 (load half): without the keys, the id is None and the flags are 0."""
    legacy = {
        "guild_id": "123",
        "fetched_at": "2026-06-23T00:00:00+00:00",
        "server_default_permissions": 0,
        "role_permissions": {},
        "channel_metadata": {},
    }
    (tmp_path / "discord_metadata.json").write_text(json.dumps(legacy))
    loaded = load_discord_metadata(tmp_path)
    assert loaded is not None
    assert loaded.system_channel_id is None
    assert loaded.system_channel_flags == 0


@pytest.mark.parametrize("bad_flags", ["1", [1], True, -3, 1.5])
def test_hand_edited_system_channel_flags_load_as_zero(tmp_path: Path, bad_flags: object) -> None:
    """SC-3.5: a flags value that is not a whole number cannot reach the bit test."""
    meta = DiscordMetadata("111", "t", 0, {}, {}, system_channel_id="100")
    raw = _meta_to_dict(meta)
    raw["system_channel_flags"] = bad_flags
    (tmp_path / "discord_metadata.json").write_text(json.dumps(raw))
    loaded = load_discord_metadata(tmp_path)
    assert loaded is not None
    assert loaded.system_channel_flags == 0


@pytest.mark.parametrize("bad_id", ["abc", "../1", 12345, ["1"]])
def test_hand_edited_system_channel_id_loads_as_no_channel(tmp_path: Path, bad_id: object) -> None:
    """SC-3.5: an id that is not a snowflake string reads as "" (none), never as an error."""
    meta = DiscordMetadata("111", "t", 0, {}, {}, system_channel_id="100")
    raw = _meta_to_dict(meta)
    raw["system_channel_id"] = bad_id
    (tmp_path / "discord_metadata.json").write_text(json.dumps(raw))
    loaded = load_discord_metadata(tmp_path)
    assert loaded is not None
    assert loaded.system_channel_id == ""


def test_batch2_fields_round_trip():
    meta = DiscordMetadata(
        guild_id="g1",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={
            "c1": ChannelMeta(nsfw=False, slowmode=30, user_limit=5),
        },
        role_metadata={"r1": RoleMeta(hoist=True, position=3, icon_hash="abc", unicode_emoji="")},
    )
    restored = _dict_to_meta(_meta_to_dict(meta))
    assert restored.channel_metadata["c1"].slowmode == 30
    assert restored.channel_metadata["c1"].user_limit == 5
    assert restored.role_metadata["r1"].icon_hash == "abc"
    assert restored.role_metadata["r1"].unicode_emoji == ""


def test_batch2_fields_default_on_legacy_json():
    # Legacy metadata without the new keys loads with zero/empty defaults.
    legacy = {
        "guild_id": "g",
        "fetched_at": "t",
        "server_default_permissions": 0,
        "role_permissions": {},
        "channel_metadata": {"c1": {"nsfw": False}},
        "role_metadata": {"r1": {"hoist": False, "position": 0}},
    }
    restored = _dict_to_meta(legacy)
    assert restored.channel_metadata["c1"].slowmode == 0
    assert restored.channel_metadata["c1"].user_limit == 0
    assert restored.role_metadata["r1"].icon_hash == ""


def test_rolemeta_name_color_round_trip():
    from discord_ferry.discord.metadata import (
        DiscordMetadata,
        RoleMeta,
        _dict_to_meta,
        _meta_to_dict,
    )

    meta = DiscordMetadata(
        guild_id="g",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        role_metadata={"r1": RoleMeta(hoist=True, position=3, name="Mod", color="#ff0000")},
    )
    restored = _dict_to_meta(_meta_to_dict(meta))
    assert restored.role_metadata["r1"].name == "Mod"
    assert restored.role_metadata["r1"].color == "#ff0000"


def test_rolemeta_legacy_json_defaults_name_color():
    from discord_ferry.discord.metadata import _dict_to_meta

    legacy = {
        "guild_id": "g",
        "fetched_at": "t",
        "server_default_permissions": 0,
        "role_permissions": {},
        "channel_metadata": {},
        "role_metadata": {"r1": {"hoist": False, "position": 0}},  # no name/color keys
    }
    restored = _dict_to_meta(legacy)
    assert restored.role_metadata["r1"].name == ""
    assert restored.role_metadata["r1"].color == ""


def _meta_with_roles(role_metadata: dict[str, RoleMeta]) -> DiscordMetadata:
    return DiscordMetadata(
        guild_id="g",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        role_metadata=role_metadata,
    )


def _raw_with_role_entries(entries: dict[str, dict[str, object]]) -> dict[str, object]:
    return {
        "guild_id": "g",
        "fetched_at": "t",
        "server_default_permissions": 0,
        "role_permissions": {},
        "channel_metadata": {},
        "role_metadata": entries,
    }


def test_gradient_colours_survive_a_save_and_load(tmp_path: Path) -> None:
    """SC-1.5 (#1247)."""
    role = RoleMeta(
        name="Mod", color="#112233", secondary_color="#445566", tertiary_color="#778899"
    )
    save_discord_metadata(_meta_with_roles({"r1": role}), tmp_path)
    loaded = load_discord_metadata(tmp_path)
    assert loaded is not None
    restored = loaded.role_metadata["r1"]
    assert (restored.color, restored.secondary_color, restored.tertiary_color) == (
        "#112233",
        "#445566",
        "#778899",
    )


def test_a_metadata_file_from_3_9_2_loads_flat() -> None:
    """SC-1.6 (#1247): no gradient keys means both fields are empty; other fields are kept."""
    legacy = {
        "hoist": True,
        "position": 4,
        "icon_hash": "abc",
        "unicode_emoji": "",
        "name": "Mod",
        "color": "#112233",
    }
    restored = _dict_to_meta(_raw_with_role_entries({"r1": legacy})).role_metadata["r1"]
    assert (restored.secondary_color, restored.tertiary_color) == ("", "")
    assert (restored.hoist, restored.position, restored.icon_hash) == (True, 4, "abc")
    assert (restored.name, restored.color) == ("Mod", "#112233")


@pytest.mark.parametrize(
    ("secondary", "tertiary"),
    [
        pytest.param(123, "", id="secondary-int"),
        pytest.param("445566", "", id="secondary-no-hash"),
        pytest.param("#44556", "", id="secondary-five-digits"),
        pytest.param("#gg5566", "", id="secondary-not-hex"),
        pytest.param("#445566", [], id="tertiary-list"),
        pytest.param("#445566", "#77889", id="tertiary-five-digits"),
        pytest.param("", "#778899", id="tertiary-without-secondary"),
    ],
)
def test_bad_saved_gradient_values_empty_the_whole_style(
    secondary: object, tertiary: object
) -> None:
    """SC-1.7 (#1247): one bad value empties both fields; the file and other roles still load."""
    good = {"name": "Good", "color": "#112233", "secondary_color": "#445566"}
    bad = {
        "name": "Bad",
        "color": "#112233",
        "secondary_color": secondary,
        "tertiary_color": tertiary,
    }
    restored = _dict_to_meta(_raw_with_role_entries({"r1": bad, "r2": good}))
    broken = restored.role_metadata["r1"]
    assert (broken.secondary_color, broken.tertiary_color) == ("", "")
    assert broken.color == "#112233"
    assert restored.role_metadata["r2"].secondary_color == "#445566"


def test_saved_gradient_colours_are_lower_cased() -> None:
    entry = {"name": "Mod", "secondary_color": "#AABBCC", "tertiary_color": "#DDEEFF"}
    restored = _dict_to_meta(_raw_with_role_entries({"r1": entry})).role_metadata["r1"]
    assert (restored.secondary_color, restored.tertiary_color) == ("#aabbcc", "#ddeeff")


async def test_role_metadata_carries_the_gradient_colours() -> None:
    """SC-1.8 (#1247): the fetch builds lower-case six-digit hex, and "" for a flat role."""
    gradient = {
        **_role("777000000000000002", "Gradient"),
        "color": 0x112233,
        "colors": {"primary_color": 0x112233, "secondary_color": 0x445566, "tertiary_color": None},
    }
    holographic = {
        **_role("777000000000000003", "Holo"),
        "color": 11127295,
        "colors": {
            "primary_color": 11127295,
            "secondary_color": 16759788,
            "tertiary_color": 16761760,
        },
    }
    flat = {**_role("777000000000000004", "Flat"), "color": 0x112233}
    meta = await _fetch_one_channel(
        [], roles=[_role(_GUILD_ID, "@everyone"), gradient, holographic, flat]
    )

    def colours(role_id: str) -> tuple[str, str, str]:
        role = meta.role_metadata[role_id]
        return (role.color, role.secondary_color, role.tertiary_color)

    assert colours("777000000000000002") == ("#112233", "#445566", "")
    assert colours("777000000000000003") == ("#a9c9ff", "#ffbbec", "#ffc3a0")
    assert colours("777000000000000004") == ("#112233", "", "")


def test_save_metadata_overwrites_existing_file_on_windows(
    windows_filesystem: None, tmp_path: Path
) -> None:
    """Issue #172, the third swap site."""
    first = DiscordMetadata(
        guild_id="123",
        fetched_at="2026-06-23T00:00:00+00:00",
        server_default_permissions=7,
        role_permissions={"role-a": PermissionPair(allow=1, deny=2)},
        channel_metadata={"chan-a": ChannelMeta(nsfw=True)},
    )
    second = DiscordMetadata(
        guild_id="456",
        fetched_at="2026-06-24T00:00:00+00:00",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
    )

    save_discord_metadata(first, tmp_path)
    save_discord_metadata(second, tmp_path)

    # Full-object equality, matching test_metadata_roundtrip_preserves_new_fields.
    # Asserting guild_id alone would pass even if the second write landed only
    # partially, because every other field would still read back as `first`'s.
    assert load_discord_metadata(tmp_path) == second


# --- Resume checks (#971) ----------------------------------------------------

_GUILD = "111111111111111111"
_ROLE = "222222222222222222"
_CHAN = "333333333333333333"


def _good_dict() -> dict[str, object]:
    return {
        "guild_id": _GUILD,
        "fetched_at": "2026-06-23T00:00:00+00:00",
        "server_default_permissions": 1 << 22,
        "role_permissions": {_ROLE: {"allow": 1 << 22, "deny": 0}},
        "channel_metadata": {
            _CHAN: {
                "nsfw": False,
                "default_override": {"allow": 0, "deny": 1 << 20},
                "role_overrides": [{"discord_role_id": _ROLE, "allow": 1 << 22, "deny": 0}],
            }
        },
    }


def _write(tmp_path: Path, data: dict[str, object]) -> None:
    (tmp_path / "discord_metadata.json").write_text(json.dumps(data))


def test_resume_load_returns_none_without_a_file(tmp_path: Path) -> None:
    assert load_discord_metadata_for_resume(tmp_path, configured_guild_id=_GUILD) is None


def test_resume_load_keeps_valid_metadata_exactly(tmp_path: Path) -> None:
    _write(tmp_path, _good_dict())
    loaded = load_discord_metadata_for_resume(tmp_path, configured_guild_id=_GUILD)
    assert loaded is not None
    assert loaded == load_discord_metadata(tmp_path)
    assert loaded.server_default_permissions == 1 << 22
    assert loaded.role_permissions[_ROLE] == PermissionPair(allow=1 << 22, deny=0)


def test_resume_load_without_a_configured_guild_skips_the_guild_comparison(
    tmp_path: Path,
) -> None:
    _write(tmp_path, _good_dict())
    assert load_discord_metadata_for_resume(tmp_path) is not None


def test_resume_load_rejects_a_different_configured_guild(tmp_path: Path) -> None:
    _write(tmp_path, _good_dict())
    with pytest.raises(MigrationError) as err:
        load_discord_metadata_for_resume(tmp_path, configured_guild_id="999999999999999999")
    message = str(err.value)
    assert _GUILD in message
    assert "999999999999999999" in message
    assert "discord_metadata.json" in message


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda d: d.update(guild_id="not-a-guild"), id="guild-id-letters"),
        pytest.param(lambda d: d.update(guild_id=123), id="guild-id-int"),
        pytest.param(lambda d: d.update(guild_id=""), id="guild-id-empty"),
        pytest.param(lambda d: d.update(guild_id="1" * 21), id="guild-id-too-long"),
        pytest.param(lambda d: d.update(guild_id="１２３"), id="guild-id-unicode-digits"),
        pytest.param(
            lambda d: d.update(role_permissions={"role-a": {"allow": 0, "deny": 0}}),
            id="role-key",
        ),
        pytest.param(
            lambda d: d.update(channel_metadata={"chan-a": {"nsfw": False}}), id="channel-key"
        ),
        pytest.param(
            lambda d: d["channel_metadata"][_CHAN]["role_overrides"][0].update(  # type: ignore[index,union-attr]
                discord_role_id="x"
            ),
            id="override-role-id",
        ),
        pytest.param(lambda d: d.update(role_metadata={"r": {}}), id="role-metadata-key"),
        pytest.param(lambda d: d.update(category_positions={"c": 1}), id="category-key"),
    ],
)
def test_resume_load_rejects_malformed_identifiers(tmp_path: Path, mutate: Any) -> None:
    data = _good_dict()
    mutate(data)
    _write(tmp_path, data)
    with pytest.raises(MigrationError, match="not a Discord id"):
        load_discord_metadata_for_resume(tmp_path)


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda d: d.update(server_default_permissions=True), id="default-bool"),
        pytest.param(lambda d: d.update(server_default_permissions=-1), id="default-negative"),
        pytest.param(lambda d: d.update(server_default_permissions="5"), id="default-string"),
        pytest.param(lambda d: d.update(server_default_permissions=1.5), id="default-float"),
        pytest.param(
            lambda d: d.update(role_permissions={_ROLE: {"allow": True, "deny": 0}}),
            id="role-allow-bool",
        ),
        pytest.param(
            lambda d: d.update(role_permissions={_ROLE: {"allow": 0, "deny": -4}}),
            id="role-deny-negative",
        ),
        pytest.param(
            lambda d: d["channel_metadata"][_CHAN]["default_override"].update(allow=False),  # type: ignore[index,union-attr]
            id="channel-default-bool",
        ),
        pytest.param(
            lambda d: d["channel_metadata"][_CHAN]["role_overrides"][0].update(deny=-1),  # type: ignore[index,union-attr]
            id="channel-override-negative",
        ),
    ],
)
def test_resume_load_rejects_bool_negative_and_non_int_permissions(
    tmp_path: Path, mutate: Any
) -> None:
    data = _good_dict()
    mutate(data)
    _write(tmp_path, data)
    with pytest.raises(MigrationError, match="non-negative whole number"):
        load_discord_metadata_for_resume(tmp_path)


@pytest.mark.parametrize(
    "text",
    [
        "{not json",
        "[]",
        '{"fetched_at": "x"}',
        '{"guild_id": "1", "fetched_at": "x", "role_permissions": {"1": 5}}',
    ],
    ids=["bad-json", "not-an-object", "missing-guild-id", "pair-not-an-object"],
)
def test_resume_load_rejects_a_file_that_is_not_ferry_metadata(tmp_path: Path, text: str) -> None:
    (tmp_path / "discord_metadata.json").write_text(text)
    with pytest.raises(MigrationError, match="not a valid Ferry metadata file"):
        load_discord_metadata_for_resume(tmp_path)


def test_unknown_permission_bits_are_dropped_like_the_fetch_path_drops_them(
    tmp_path: Path,
) -> None:
    """Bits Stoat does not define (5, 14-19, 41+) cannot come from a fetch, so they go."""
    unknown = (1 << 5) | (1 << 14) | (1 << 41) | (1 << 60)
    known = 1 << 22  # SendMessage
    data = _good_dict()
    data["server_default_permissions"] = known | unknown
    data["role_permissions"] = {_ROLE: {"allow": known | unknown, "deny": unknown}}
    data["channel_metadata"] = {
        _CHAN: {
            "nsfw": False,
            "default_override": {"allow": unknown, "deny": known | unknown},
            "role_overrides": [{"discord_role_id": _ROLE, "allow": known | unknown, "deny": 0}],
        }
    }
    _write(tmp_path, data)
    loaded = load_discord_metadata_for_resume(tmp_path, configured_guild_id=_GUILD)
    assert loaded is not None
    assert loaded.server_default_permissions == known
    assert loaded.role_permissions[_ROLE] == PermissionPair(allow=known, deny=0)
    override = loaded.channel_metadata[_CHAN]
    assert override.default_override == PermissionPair(allow=0, deny=known)
    assert override.role_overrides == [RoleOverride(discord_role_id=_ROLE, allow=known, deny=0)]
    # Masking only ever removes bits: nothing outside the defined set survives, and
    # nothing is added.
    for value in (known | unknown, unknown):
        assert (value & ALL_STOAT_PERMISSIONS) & ~value == 0


def test_every_defined_stoat_bit_survives_the_load(tmp_path: Path) -> None:
    data = _good_dict()
    data["server_default_permissions"] = ALL_STOAT_PERMISSIONS
    _write(tmp_path, data)
    loaded = load_discord_metadata_for_resume(tmp_path)
    assert loaded is not None
    assert loaded.server_default_permissions == ALL_STOAT_PERMISSIONS


def test_read_cached_metadata_accepts_a_listed_export_guild(tmp_path: Path) -> None:
    _write(tmp_path, _good_dict())
    cached = read_cached_metadata(tmp_path, export_guild_ids={_GUILD, "555555555555555555"})
    assert cached.problem is None
    assert cached.meta is not None


def test_read_cached_metadata_rejects_another_export_guild(tmp_path: Path) -> None:
    _write(tmp_path, _good_dict())
    cached = read_cached_metadata(tmp_path, export_guild_ids={"555555555555555555"})
    assert cached.meta is None
    assert cached.problem is not None
    assert _GUILD in cached.problem
    assert "555555555555555555" in cached.problem


def test_read_cached_metadata_never_raises_on_a_bad_file(tmp_path: Path) -> None:
    (tmp_path / "discord_metadata.json").write_text("{not json")
    cached = read_cached_metadata(tmp_path)
    assert cached.meta is None
    assert cached.problem is not None
    assert "not a valid Ferry metadata file" in cached.problem


def test_read_cached_metadata_reports_a_missing_file_as_absent(tmp_path: Path) -> None:
    cached = read_cached_metadata(tmp_path, export_guild_ids={_GUILD})
    assert (cached.meta, cached.problem, cached.dropped_unknown_bits) == (None, None, False)


def test_read_cached_metadata_reports_dropped_unknown_bits_only_when_there_are_some(
    tmp_path: Path,
) -> None:
    data = _good_dict()
    _write(tmp_path, data)
    assert read_cached_metadata(tmp_path).dropped_unknown_bits is False
    data["role_permissions"] = {_ROLE: {"allow": (1 << 22) | (1 << 41), "deny": 0}}
    _write(tmp_path, data)
    cached = read_cached_metadata(tmp_path)
    assert cached.dropped_unknown_bits is True
    assert cached.meta is not None
    assert cached.meta.role_permissions[_ROLE].allow == 1 << 22


def test_a_bool_is_not_counted_as_dropped_bits(tmp_path: Path) -> None:
    """A bool is rejected as a problem, not silently masked."""
    data = _good_dict()
    data["server_default_permissions"] = True
    _write(tmp_path, data)
    cached = read_cached_metadata(tmp_path)
    assert cached.dropped_unknown_bits is False
    assert cached.problem is not None


def test_load_bound_discord_metadata_uses_the_configured_guild_and_exports(
    tmp_path: Path,
) -> None:
    from discord_ferry.config import FerryConfig
    from discord_ferry.parser.models import DCEChannel, DCEExport, DCEGuild

    _write(tmp_path, _good_dict())

    def export(guild_id: str) -> DCEExport:
        return DCEExport(
            guild=DCEGuild(id=guild_id, name="g"),
            channel=DCEChannel(id=_CHAN, type=0, name="c"),
        )

    def config(server: str | None) -> FerryConfig:
        return FerryConfig(
            export_dir=tmp_path,
            stoat_url="https://api.test",
            token="t",
            output_dir=tmp_path,
            discord_server_id=server,
        )

    assert load_bound_discord_metadata(config(None)) is not None
    assert load_bound_discord_metadata(config(_GUILD), [export(_GUILD)]) is not None
    assert load_bound_discord_metadata(config(None), [export("555555555555555555")]) is None
    assert load_bound_discord_metadata(config("555555555555555555"), [export(_GUILD)]) is None


@pytest.mark.parametrize(
    "entry",
    [
        {},
        {"channel_id": "222222222222222222", "override_count": 1},
        {"channel_id": "222222222222222222", "channel_name": "c", "override_count": "1"},
        "not a dict",
    ],
)
def test_read_cached_metadata_rejects_a_malformed_user_override_entry(
    tmp_path: Path, entry: object
) -> None:
    """The review step and the report read channel_name and override_count from each
    entry, so a malformed one used to raise KeyError there (#971 review)."""
    data = _good_dict()
    data["user_override_channels"] = [entry]
    _write(tmp_path, data)
    cached = read_cached_metadata(tmp_path)
    assert cached.meta is None
    assert cached.problem is not None
    assert "user_override_channels" in cached.problem


@pytest.mark.parametrize("position", [0, 5, None])
def test_channel_position_roundtrip(tmp_path: Path, position: int | None) -> None:
    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={"2": ChannelMeta(nsfw=False, position=position)},
    )
    save_discord_metadata(meta, tmp_path)
    loaded = load_discord_metadata_for_resume(tmp_path, configured_guild_id="111")
    assert loaded == meta
    record = json.loads((tmp_path / "discord_metadata.json").read_text())["channel_metadata"]["2"]
    assert ("position" in record) is (position is not None)


@pytest.mark.parametrize("value", [None, -1, 1.5, True, False, "2", [], {}])
def test_bad_channel_positions_load_as_unknown(tmp_path: Path, value: object) -> None:
    raw: dict[str, Any] = {
        "guild_id": "111",
        "fetched_at": "t",
        "server_default_permissions": 0,
        "role_permissions": {},
        "channel_metadata": {"2": {"nsfw": False, "position": value}},
    }
    (tmp_path / "discord_metadata.json").write_text(json.dumps(raw))
    meta = load_discord_metadata_for_resume(tmp_path, configured_guild_id="111")
    assert meta is not None
    assert meta.channel_metadata["2"].position is None
    del raw["channel_metadata"]["2"]["position"]
    (tmp_path / "discord_metadata.json").write_text(json.dumps(raw))
    legacy = load_discord_metadata_for_resume(tmp_path, configured_guild_id="111")
    assert legacy == meta
