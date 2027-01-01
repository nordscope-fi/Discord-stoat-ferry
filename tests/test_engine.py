"""Tests for the migration engine orchestrator."""

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import re
import shutil
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest
from aioresponses import CallbackResult, aioresponses

from discord_ferry.config import FerryConfig
from discord_ferry.core import engine as engine_module
from discord_ferry.core.engine import (
    PHASE_ORDER,
    PhaseFunction,
    run_migration,
    run_repair,
    run_retry_failed,
)
from discord_ferry.core.events import EventCallback, MigrationEvent
from discord_ferry.discord.metadata import (
    DiscordMetadata,
    capture_permission_source,
    save_discord_metadata,
)
from discord_ferry.discord.models import DiscordChannel, DiscordRole
from discord_ferry.errors import (
    CheckError,
    DiscordAuthError,
    ExportError,
    MigrationError,
    PermissionSafetyError,
)
from discord_ferry.exporter.runner import ExportRequest
from discord_ferry.migrator import delivery as delivery_module
from discord_ferry.migrator import messages as messages_module
from discord_ferry.migrator.api import ServerReadView
from discord_ferry.migrator.avatars import run_avatars
from discord_ferry.migrator.structure import FERRY_MIN_PERMISSIONS
from discord_ferry.migrator.verify import CheckReport, CheckResult, RepairOutcome
from discord_ferry.parser.models import (
    DCEAuthor,
    DCEChannel,
    DCEEmoji,
    DCEExport,
    DCEGuild,
    DCEMessage,
)
from discord_ferry.state import FailedMessage, MigrationState, load_state
from tests.stoat_ids import stoat_id as valid_stoat_id
from tests.test_delivery import (
    publication_permission_collaborator as publication_permission_collaborator,
)
from tests.test_delivery import seed_rejected_messages

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def _valid_send_id(label: str) -> str:
    return valid_stoat_id(int.from_bytes(hashlib.sha256(label.encode()).digest()[:8], "big"))


@pytest.fixture(autouse=True)
def _keep_existing_send_mock_boundary(monkeypatch: pytest.MonkeyPatch):
    async def send(*args, **kwargs):
        return await messages_module.api_send_message(*args, **kwargs)

    monkeypatch.setattr(delivery_module, "api_send_message", send)


def _index_export(source_id, *, parent="Ideas & help", count=0):
    return DCEExport(
        DCEGuild("111", "source"),
        DCEChannel(source_id, 15, "post"),
        message_count=count,
        is_thread=True,
        parent_channel_name=parent,
    )


def test_permission_index_sources_cover_current_carried_zero_and_truncated_members():
    state = MigrationState(
        channel_map={"444": "target-carried", "forum-index-forum-Ideas & help": "target-index"},
        channel_categories={"444": "forum-Ideas & help"},
        forum_channel_members={"forum-Ideas & help": ["444"]},
    )
    before = dataclasses.asdict(state)
    # Neither zero messages nor a later rendering/channel budget removes an obligation.
    exports = [_index_export("333", count=10000), _index_export("222", count=0)]
    result = engine_module._permission_index_sources(exports, state)
    assert result == {"forum-index-forum-Ideas & help": ("222", "333", "444")}
    assert dataclasses.asdict(state) == before


def test_permission_index_sources_keep_distinct_real_ids_under_same_display_name():
    result = engine_module._permission_index_sources(
        [_index_export("222"), _index_export("333")], MigrationState()
    )
    assert result == {"forum-index-forum-Ideas & help": ("222", "333")}
    assert engine_module._permission_index_sources([], MigrationState()) == {}


@pytest.mark.parametrize(
    "change",
    [
        "missing_category",
        "missing_member",
        "missing_target",
        "wrong_category",
        "empty",
        "ambiguous_export",
        "digest",
    ],
)
def test_permission_index_sources_refuse_incomplete_or_inconsistent_membership(change):
    from discord_ferry.errors import PermissionSafetyError

    state = MigrationState(
        channel_map={"444": "target-carried", "forum-index-forum-Ideas & help": "target-index"},
        channel_categories={"444": "forum-Ideas & help"},
        forum_channel_members={"forum-Ideas & help": ["444"]},
    )
    exports = [_index_export("222")]
    if change == "missing_category":
        state.channel_categories.clear()
    elif change == "missing_member":
        state.forum_channel_members.clear()
    elif change == "missing_target":
        state.channel_map.pop("444")
    elif change == "wrong_category":
        state.channel_categories["444"] = "forum-other"
    elif change == "empty":
        exports = []
        state.channel_map.pop("444")
        state.channel_categories.clear()
        state.forum_channel_members.clear()
    elif change == "ambiguous_export":
        exports.append(_index_export("222", parent="other"))
    else:
        state.forum_channel_members["forum-Ideas & help"] = ["receipt-digest"]
    with pytest.raises(PermissionSafetyError) as caught:
        engine_module._permission_index_sources(exports, state)
    assert caught.value.outcome.stage == "preflight"
    assert caught.value.outcome.reason == "unverified"
    assert caught.value.outcome.effects == "none_confirmed"


@pytest.mark.parametrize(
    "field,value",
    [
        ("forum_channel_members", {"forum-name": None}),
        ("forum_channel_members", {"forum-name": [["222"]]}),
        ("channel_categories", {"222": None}),
        ("forum_category_names", {None: "name"}),
    ],
)
def test_permission_index_sources_refuse_malformed_saved_membership(field, value):
    from discord_ferry.errors import PermissionSafetyError

    state = MigrationState()
    setattr(state, field, value)
    with pytest.raises(PermissionSafetyError) as caught:
        engine_module._permission_index_sources([], state)
    assert caught.value.outcome.reason == "unverified"
    assert caught.value.outcome.stage == "preflight"


async def _noop_phase(
    config: FerryConfig,
    state: MigrationState,
    exports: list,
    emit: EventCallback,
) -> None:
    """No-op phase for tests that don't need real HTTP."""


# Use this for tests that don't care about phases making real API calls
_NOOP_OVERRIDES: dict[str, PhaseFunction] = {
    "connect": _noop_phase,
    "server": _noop_phase,
    "roles": _noop_phase,
    "categories": _noop_phase,
    "channels": _noop_phase,
    "emoji": _noop_phase,
    "avatars": _noop_phase,
    "messages": _noop_phase,
    "reactions": _noop_phase,
    "pins": _noop_phase,
}


def _make_config(tmp_path: Path, **overrides: object) -> FerryConfig:
    defaults: dict[str, object] = {
        "export_dir": FIXTURES_DIR,
        "stoat_url": "https://api.test",
        "token": "test-token",
        "output_dir": tmp_path,
        "skip_export": True,  # existing tests use offline mode
    }
    defaults.update(overrides)
    return FerryConfig(**defaults)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("channel_type", "parent_id", "state"),
    [
        (12, "100000000000000010", MigrationState()),
        (0, "100000000000000010", MigrationState()),
        (99, "100000000000000010", MigrationState()),
        (11, "not-a-snowflake", MigrationState()),
        (
            11,
            "100000000000000010",
            MigrationState(thread_parent_ids={"100000000000000011": "100000000000000012"}),
        ),
        (
            11,
            "100000000000000010",
            MigrationState(channel_map={"100000000000000011": "target-thread"}),
        ),
    ],
)
async def test_public_thread_classifier_refuses_before_source_fetch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    channel_type: int,
    parent_id: str,
    state: MigrationState,
) -> None:
    export = DCEExport(
        DCEGuild("100000000000000001", "source"),
        DCEChannel("100000000000000011", channel_type, "thread", category_id=parent_id),
        is_thread=True,
    )
    fetch = AsyncMock()
    monkeypatch.setattr(engine_module, "fetch_channel", fetch)
    with pytest.raises(PermissionSafetyError):
        await engine_module._classify_selected_public_threads(
            _make_config(tmp_path, discord_token="source-token"),
            state,
            [export],
            AsyncMock(),
            lambda _event: None,
        )
    fetch.assert_not_awaited()


def _seed_verified_public_thread(
    tmp_path: Path, *, parent_nsfw: bool
) -> tuple[DCEExport, DiscordChannel, DiscordChannel]:
    guild_id = "100000000000000001"
    parent_id = "100000000000000010"
    child_id = "100000000000000011"
    role = DiscordRole(
        guild_id,
        "@everyone",
        0,
        capture_fields=frozenset({"id", "permissions", "position", "managed"}),
    )
    child = DiscordChannel(
        child_id,
        "public",
        11,
        guild_id=guild_id,
        parent_id=parent_id,
        thread_archived=False,
        thread_locked=False,
        capture_fields=frozenset(
            {
                "id",
                "type",
                "guild_id",
                "parent_id",
                "thread_metadata.archived",
                "thread_metadata.locked",
            }
        ),
    )
    parent = DiscordChannel(
        parent_id,
        "parent",
        0,
        guild_id=guild_id,
        nsfw=parent_nsfw,
        capture_fields=frozenset({"id", "type", "guild_id", "permission_overwrites", "nsfw"}),
    )
    save_discord_metadata(
        DiscordMetadata(
            guild_id=guild_id,
            fetched_at="now",
            server_default_permissions=0,
            role_permissions={},
            channel_metadata={},
            permission_source=capture_permission_source(guild_id, [role], [child, parent]),
        ),
        tmp_path,
    )
    return (
        DCEExport(
            DCEGuild(guild_id, "source"),
            DCEChannel(child_id, 11, "public", category_id=parent_id),
            is_thread=True,
        ),
        child,
        parent,
    )


@pytest.mark.parametrize(
    ("parent_nsfw", "target", "refuses"),
    [
        (True, {"nsfw": True}, False),
        (True, {"nsfw": False}, True),
        (False, {"nsfw": True}, True),
        (False, {}, False),
        (False, {"nsfw": "not-a-bool"}, True),
    ],
)
async def test_public_thread_classifier_requires_carried_target_nsfw_match(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    parent_nsfw: bool,
    target: dict[str, object],
    refuses: bool,
) -> None:
    export, child, parent = _seed_verified_public_thread(tmp_path, parent_nsfw=parent_nsfw)
    child_id = export.channel.id
    source_fetch = AsyncMock(side_effect=[child, parent])
    target_fetch = AsyncMock(return_value=target)
    monkeypatch.setattr(engine_module, "fetch_channel", source_fetch)
    monkeypatch.setattr(engine_module, "api_fetch_channel", target_fetch)
    state = MigrationState(
        channel_map={child_id: "target-thread"},
        thread_parent_ids={child_id: parent.id},
    )
    session = AsyncMock()

    if refuses:
        with pytest.raises(PermissionSafetyError) as caught:
            await engine_module._classify_selected_public_threads(
                _make_config(tmp_path, discord_token="source-token"),
                state,
                [export],
                session,
                lambda _event: None,
            )
        assert caught.value.outcome.effects == "none_confirmed"
    else:
        await engine_module._classify_selected_public_threads(
            _make_config(tmp_path, discord_token="source-token"),
            state,
            [export],
            session,
            lambda _event: None,
        )
    target_fetch.assert_awaited_once_with(
        session, "https://api.test", "test-token", "target-thread"
    )


async def test_public_thread_classifier_keeps_carried_target_preview_source_only_in_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    export, child, parent = _seed_verified_public_thread(tmp_path, parent_nsfw=True)
    source_fetch = AsyncMock(side_effect=[child, parent])
    target_fetch = AsyncMock()
    monkeypatch.setattr(engine_module, "fetch_channel", source_fetch)
    monkeypatch.setattr(engine_module, "api_fetch_channel", target_fetch)
    state = MigrationState(
        channel_map={export.channel.id: "target-thread"},
        thread_parent_ids={export.channel.id: parent.id},
    )

    await engine_module._classify_selected_public_threads(
        _make_config(tmp_path, discord_token="source-token", dry_run=True),
        state,
        [export],
        AsyncMock(),
        lambda _event: None,
    )

    target_fetch.assert_not_awaited()


@pytest.mark.parametrize(("field", "value"), [("nsfw", "not-a-bool"), ("type", False)])
async def test_public_thread_classifier_refuses_malformed_fetched_parent_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: object
) -> None:
    export, child, parent = _seed_verified_public_thread(tmp_path, parent_nsfw=False)
    setattr(parent, field, value)
    source_fetch = AsyncMock(side_effect=[child, parent])
    target_fetch = AsyncMock()
    monkeypatch.setattr(engine_module, "fetch_channel", source_fetch)
    monkeypatch.setattr(engine_module, "api_fetch_channel", target_fetch)
    state = MigrationState(
        channel_map={export.channel.id: "target-thread"},
        thread_parent_ids={export.channel.id: parent.id},
    )
    metadata_path = tmp_path / "discord_metadata.json"
    before = metadata_path.read_bytes()

    with pytest.raises(PermissionSafetyError) as caught:
        await engine_module._classify_selected_public_threads(
            _make_config(tmp_path, discord_token="source-token"),
            state,
            [export],
            AsyncMock(),
            lambda _event: None,
        )

    assert caught.value.outcome.effects == "none_confirmed"
    assert metadata_path.read_bytes() == before
    target_fetch.assert_not_awaited()


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_incremental_inventory_auth_failure_stops_before_dce(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    guild_id = "1543572361285083187"
    config = _make_config(
        tmp_path,
        skip_export=False,
        incremental=True,
        export_dir=tmp_path / "dce_cache" / guild_id,
        discord_token="source-token",
        discord_server_id=guild_id,
    )
    auth_failure = DiscordAuthError("inventory authentication failed")
    inventory = AsyncMock(side_effect=auth_failure)
    run_dce = AsyncMock(side_effect=AssertionError("DCE started after fatal authentication"))
    monkeypatch.setattr(engine_module, "fetch_export_source_ids", inventory)
    monkeypatch.setattr(engine_module, "validate_discord_token", AsyncMock())
    monkeypatch.setattr(engine_module, "get_dce_path", lambda: Path("/dce"))
    monkeypatch.setattr(engine_module, "run_dce_export", run_dce)
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", AsyncMock())

    with pytest.raises(DiscordAuthError) as caught:
        await run_migration(config, lambda _event: None, phase_overrides=_NOOP_OVERRIDES)

    assert caught.value is auth_failure
    inventory.assert_awaited_once()
    run_dce.assert_not_awaited()


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_incremental_marker_gap_uses_full_owned_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from discord_ferry.state import save_state

    guild_id = "1543572361285083187"
    save_state(MigrationState(channel_high_water={guild_id: ""}, export_completed=True), tmp_path)
    config = _make_config(
        tmp_path,
        skip_export=False,
        incremental=True,
        export_dir=tmp_path / "dce_cache" / guild_id,
        discord_token=None,
        discord_server_id=guild_id,
    )
    events: list[MigrationEvent] = []

    async def write_requested_stage(
        _config: FerryConfig,
        _dce_path: Path,
        _on_event: EventCallback,
        *,
        request: ExportRequest,
        **_kwargs: object,
    ) -> Path:
        payload = json.loads((FIXTURES_DIR / "simple_channel.json").read_text())
        payload["channel"]["id"] = guild_id
        request.output_dir.mkdir(parents=True, exist_ok=True)
        (request.output_dir / f"{guild_id}.json").write_text(json.dumps(payload))
        return request.output_dir

    run_dce = AsyncMock(side_effect=write_requested_stage)
    monkeypatch.setattr(
        engine_module, "fetch_export_source_ids", AsyncMock(return_value=((guild_id,), True))
    )
    monkeypatch.setattr(engine_module, "validate_discord_token", AsyncMock())
    monkeypatch.setattr(engine_module, "get_dce_path", lambda: Path("/dce"))
    monkeypatch.setattr(engine_module, "run_dce_export", run_dce)
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", AsyncMock())

    await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)

    assert run_dce.await_args.args[0].export_dir.parent.name == "staged-exports"
    assert run_dce.await_args.kwargs["request"].after_id is None
    assert any("full export" in event.message.lower() for event in events)


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_accepted_stage_reaches_parser_and_message_media_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from discord_ferry.state import save_state

    guild_id = "1543572361285083187"
    stale_id = "1543572393384087642"
    cache = tmp_path / "dce_cache" / guild_id
    cache.mkdir(parents=True)

    def write_export(directory: Path, source_id: str) -> None:
        payload = json.loads((FIXTURES_DIR / "simple_channel.json").read_text())
        payload["channel"]["id"] = source_id
        payload["messages"] = []
        payload["messageCount"] = 0
        (directory / f"{source_id}.json").write_text(json.dumps(payload), encoding="utf-8")

    write_export(cache, stale_id)
    (cache / "media").mkdir()
    (cache / "media" / "handoff.bin").write_bytes(b"stale-cache")
    save_state(MigrationState(channel_high_water={guild_id: ""}), tmp_path)
    config = _make_config(
        tmp_path,
        skip_export=False,
        incremental=True,
        export_dir=cache,
        discord_token=None,
        discord_server_id=guild_id,
    )

    async def write_requested_stage(
        _config: FerryConfig,
        _dce_path: Path,
        _on_event: EventCallback,
        *,
        request: ExportRequest,
        **_kwargs: object,
    ) -> Path:
        write_export(request.output_dir, guild_id)
        request.media_dir.mkdir(exist_ok=True)
        (request.media_dir / "handoff.bin").write_bytes(b"accepted-stage")
        return request.output_dir

    observed: dict[str, object] = {}

    async def observe_messages(
        phase_config: FerryConfig,
        _state: MigrationState,
        exports: list[DCEExport],
        _emit: EventCallback,
    ) -> None:
        observed["export_dir"] = phase_config.export_dir
        observed["source_ids"] = tuple(export.channel.id for export in exports)
        observed["media"] = (phase_config.export_dir / "media" / "handoff.bin").read_bytes()

    monkeypatch.setattr(
        engine_module, "fetch_export_source_ids", AsyncMock(return_value=((guild_id,), True))
    )
    monkeypatch.setattr(engine_module, "validate_discord_token", AsyncMock())
    monkeypatch.setattr(engine_module, "get_dce_path", lambda: Path("/dce"))
    monkeypatch.setattr(
        engine_module, "run_dce_export", AsyncMock(side_effect=write_requested_stage)
    )
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", AsyncMock())

    await run_migration(
        config,
        lambda _event: None,
        phase_overrides={**_NOOP_OVERRIDES, "messages": observe_messages},
    )

    accepted = observed["export_dir"]
    assert isinstance(accepted, Path)
    assert accepted.parent == tmp_path / "staged-exports"
    assert observed["source_ids"] == (guild_id,)
    assert observed["media"] == b"accepted-stage"


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_malformed_bounded_tail_falls_back_before_message_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from discord_ferry.exporter.staging import create_stage, inspect_stage
    from discord_ferry.state import save_state

    guild_id = "1543572361285083187"
    payload = json.loads((FIXTURES_DIR / "simple_channel.json").read_text())
    payload["channel"]["id"] = guild_id
    previous = create_stage(tmp_path, "previous")
    (previous / f"{guild_id}.json").write_text(json.dumps(payload), encoding="utf-8")
    witness = dataclasses.replace(inspect_stage(previous, tmp_path, "full"), coverage_complete=True)
    save_state(
        MigrationState(
            channel_high_water={guild_id: "1543572360000000000"},
            export_completed=True,
            staged_input=witness,
        ),
        tmp_path,
    )
    runs = AsyncMock()

    async def write_requested_stage(
        _config: FerryConfig,
        _dce_path: Path,
        _on_event: EventCallback,
        *,
        request: ExportRequest,
        **_kwargs: object,
    ) -> Path:
        encoded = json.dumps(payload)
        if request.after_id is not None:
            encoded = encoded[:-1]
        (request.output_dir / f"{guild_id}.json").write_text(encoded, encoding="utf-8")
        return request.output_dir

    runs.side_effect = write_requested_stage
    messages = AsyncMock()
    config = _make_config(
        tmp_path,
        skip_export=False,
        incremental=True,
        export_dir=tmp_path / "dce_cache" / guild_id,
        discord_token=None,
        discord_server_id=guild_id,
    )
    monkeypatch.setattr(
        engine_module, "fetch_export_source_ids", AsyncMock(return_value=((guild_id,), True))
    )
    monkeypatch.setattr(engine_module, "validate_discord_token", AsyncMock())
    monkeypatch.setattr(engine_module, "get_dce_path", lambda: Path("/dce"))
    monkeypatch.setattr(engine_module, "run_dce_export", runs)
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", AsyncMock())

    await run_migration(
        config,
        lambda _event: None,
        phase_overrides={**_NOOP_OVERRIDES, "messages": messages},
    )

    assert runs.await_count == 2
    assert messages.await_count == 1


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_extra_bounded_source_runs_one_full_retry_before_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from discord_ferry.exporter.staging import create_stage, inspect_stage
    from discord_ferry.state import save_state

    guild_id = "1543572361285083187"
    thread_id = "1543572368977428611"
    extra_id = "1543572393384087642"

    def write_stage(stage: Path, source_ids: tuple[str, ...]) -> None:
        payload = json.loads((FIXTURES_DIR / "simple_channel.json").read_text())
        for source_id in source_ids:
            current = dict(payload)
            current["channel"] = dict(payload["channel"], id=source_id)
            current["messages"] = []
            (stage / f"{source_id}.json").write_text(json.dumps(current))

    previous = create_stage(tmp_path, "previous")
    write_stage(previous, (guild_id, thread_id))
    witness = dataclasses.replace(inspect_stage(previous, tmp_path, "full"), coverage_complete=True)
    save_state(
        MigrationState(
            channel_high_water={guild_id: "1543572393384087642", thread_id: extra_id},
            export_completed=True,
            staged_input=witness,
        ),
        tmp_path,
    )
    runs = AsyncMock()

    async def write_requested_stage(
        _config: FerryConfig,
        _dce_path: Path,
        _on_event: EventCallback,
        *,
        request: ExportRequest,
        **_kwargs: object,
    ) -> Path:
        write_stage(
            request.output_dir,
            (
                (guild_id, thread_id, extra_id)
                if request.after_id is not None
                else (guild_id, thread_id)
            ),
        )
        return request.output_dir

    runs.side_effect = write_requested_stage
    messages = AsyncMock()
    config = _make_config(
        tmp_path,
        skip_export=False,
        incremental=True,
        export_dir=tmp_path / "dce_cache" / guild_id,
        discord_token=None,
        discord_server_id=guild_id,
    )
    monkeypatch.setattr(
        engine_module,
        "fetch_export_source_ids",
        AsyncMock(return_value=((guild_id, thread_id), True)),
    )
    monkeypatch.setattr(engine_module, "validate_discord_token", AsyncMock())
    monkeypatch.setattr(engine_module, "get_dce_path", lambda: Path("/dce"))
    monkeypatch.setattr(engine_module, "run_dce_export", runs)
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", AsyncMock())

    await run_migration(
        config, lambda _event: None, phase_overrides={**_NOOP_OVERRIDES, "messages": messages}
    )

    assert runs.await_count == 2
    assert messages.await_count == 1


@pytest.fixture
def migration_preflight_unit_boundary(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
):
    """Isolate unrelated pipeline units, never permission integration or readiness."""
    from discord_ferry.core.permissions import PermissionRuntime

    # Legacy pipeline fixtures include mixed guilds and unsupported thread exports.
    # They test other collaborators, not whether those exports may be migrated.
    # Explicit opt-in keeps every real preflight regression on the actual owner.
    # Publication units explicitly isolate both boundaries. Keep their state
    # without an operation rather than passing a placeholder to a real guard.
    operation = AsyncMock(
        side_effect=lambda *args, **kwargs: (
            None
            if "publication_permission_collaborator" in request.fixturenames
            else PermissionRuntime()
        )
    )
    monkeypatch.setattr(engine_module, "_prepare_permission_operation", operation)
    monkeypatch.setattr(engine_module, "_classify_selected_public_threads", AsyncMock())
    return operation


async def test_permission_preflight_missing_source_stops_actual_migration_before_lock(tmp_path):
    from discord_ferry.errors import PermissionSafetyError

    for target in (None, valid_stoat_id(29001)):
        config = _make_config(tmp_path, server_id=target)
        lock = AsyncMock(return_value=True)
        connect = AsyncMock()
        with (
            patch("discord_ferry.core.engine._initialize_upload_limits", new=AsyncMock()),
            patch("discord_ferry.core.engine._acquire_migration_lock", new=lock),
            patch("discord_ferry.core.engine._release_migration_lock", new=AsyncMock()),
            pytest.raises(PermissionSafetyError) as caught,
        ):
            await run_migration(
                config,
                lambda event: None,
                phase_overrides={**_NOOP_OVERRIDES, "connect": connect},
            )
        assert caught.value.outcome.stage == "preflight"
        assert caught.value.outcome.reason == "unverified"
        assert caught.value.outcome.effects == "none_confirmed"
        lock.assert_not_awaited()
        connect.assert_not_awaited()
        assert config.session is None


@pytest.fixture
def repair_permission_unit_boundary(monkeypatch, request):
    """Isolate permission collaborators only for explicitly selected repair units.

    These units assert naming, delivery receipts, categories, attributes or
    accounting. They neither run permission guards nor claim access proof.
    Real preflight, writer and refusal scenarios never select this fixture.
    """
    from discord_ferry.core.permissions import PermissionOutcome, PermissionRuntime

    if "publication_permission_collaborator" in request.fixturenames:
        request.getfixturevalue("publication_permission_collaborator")
        # Keep that fixture's observed call counter, but isolate the supplied
        # operation too. No real guard consumes the unit collaborator.
        delivery_module.require_permission_runtime.side_effect = lambda *a, **k: runtime
        monkeypatch.setattr(messages_module, "verify_permission_channel", AsyncMock())
    runtime = Mock(spec=PermissionRuntime)
    runtime.plan = Mock()
    runtime.plan.target_layout.planned_channels = ()
    runtime.plan.target_layout.planned_role_facts = ()
    runtime.plan.target_layout.planned_server_default = None
    runtime.plan.target_layout.server_default = None
    runtime._active_plan.return_value = runtime.plan
    # A successful collaborator response lets these unrelated units reach their
    # own completion paths. It is not access evidence; real integration tests
    # never select this fixture or receive this response.
    runtime.outcome = PermissionOutcome("recheck", "verified", "none_confirmed")
    monkeypatch.setattr(
        engine_module, "_prepare_permission_operation", AsyncMock(return_value=runtime)
    )
    monkeypatch.setattr(engine_module, "apply_channel_permissions", AsyncMock())
    monkeypatch.setattr(engine_module, "apply_role_permissions", AsyncMock())
    monkeypatch.setattr(engine_module, "_repair_dependent_channel_permissions", AsyncMock())
    monkeypatch.setattr(engine_module, "require_permission_runtime", Mock(return_value=runtime))
    monkeypatch.setattr("discord_ferry.migrator.verify.verify_permission_channel", AsyncMock())
    return runtime


@pytest.fixture
def retry_permission_unit_boundary(monkeypatch):
    """Select only for unrelated receipt, upload and ID-binding retry units.

    No operation or readiness is installed in state. Actual permission tests
    keep their real preflight, runtime, transport readers and writer guards.
    """
    from discord_ferry.core.permissions import PermissionRuntime

    prepare = AsyncMock(return_value=None)
    monkeypatch.setattr(engine_module, "_prepare_permission_operation", prepare)
    monkeypatch.setattr(
        engine_module, "require_permission_runtime", Mock(return_value=Mock(spec=PermissionRuntime))
    )
    monkeypatch.setattr("discord_ferry.migrator.verify.verify_permission_channel", AsyncMock())
    return prepare


@pytest.fixture
def forum_permission_unit_boundary(monkeypatch):
    """Isolate selected index rendering, receipt and layout units, not access proof."""
    from discord_ferry.core.permissions import PermissionRuntime

    runtime = Mock(spec=PermissionRuntime)
    plan = Mock()
    runtime._active_plan.return_value = plan

    def require(state, **kwargs):
        plan.target_layout.planned_channels = tuple(
            (source, None)
            for source in state.created_channel_names
            if source.startswith("forum-index-")
        )
        return runtime

    monkeypatch.setattr(engine_module, "require_permission_runtime", Mock(side_effect=require))
    monkeypatch.setattr("discord_ferry.migrator.verify.verify_permission_channel", AsyncMock())
    monkeypatch.setattr(engine_module, "apply_channel_permissions", AsyncMock())
    return runtime


def _permission_preflight_case(
    tmp_path,
    *,
    everyone=0,
    forum=False,
    mixed=False,
    ordinary=None,
    source_ids=None,
    unsupported_source=None,
    role_deny=0,
):
    from discord_ferry.discord import client
    from discord_ferry.discord.metadata import (
        ChannelMeta,
        DiscordMetadata,
        PermissionPair,
        RoleMeta,
        RoleOverride,
        capture_permission_source,
        save_discord_metadata,
    )
    from discord_ferry.discord.permissions import translate_permissions

    view_send = (1 << 10) | (1 << 11)
    ordinary = (("112", view_send, 1),) if ordinary is None else ordinary
    raw_roles = [
        client._parse_role(
            {
                "id": "111",
                "name": "everyone",
                "permissions": str(everyone),
                "position": 0,
                "managed": False,
            }
        ),
        *(
            client._parse_role(
                {
                    "id": sid,
                    "name": "ordinary",
                    "permissions": str(grants),
                    "position": position,
                    "managed": False,
                }
            )
            for sid, grants, position in ordinary
        ),
    ]
    ids = source_ids if source_ids is not None else ("222", "333") if forum else ("222",)
    channels = []
    translated = {}
    for sid in ids:
        deny = (1 << 10) if mixed and sid == "333" else role_deny
        overwrites = [{"id": "112", "type": 0, "allow": "0", "deny": str(deny)}]
        if sid == unsupported_source:
            overwrites.append({"id": "999", "type": 1, "allow": "1024", "deny": "0"})
        channels.append(
            client._parse_channel(
                {
                    "id": sid,
                    "name": "selected",
                    "type": 15 if forum else 0,
                    "permission_overwrites": overwrites,
                }
            )
        )
        translated[sid] = ChannelMeta(
            False, role_overrides=[RoleOverride("112", 0, translate_permissions(deny))]
        )
    meta = DiscordMetadata(
        "111",
        "2026-10-20T08:00:00+00:00",
        translate_permissions(everyone),
        {sid: PermissionPair(translate_permissions(grants), 0) for sid, grants, _ in ordinary},
        translated,
        role_metadata={
            sid: RoleMeta(position=position, name="ordinary") for sid, _, position in ordinary
        },
        permission_source=capture_permission_source("111", raw_roles, channels),
    )
    save_discord_metadata(meta, tmp_path)
    exports = [
        _index_export(sid)
        if forum
        else DCEExport(DCEGuild("111", "source"), DCEChannel(sid, 0, "selected"))
        for sid in ids
    ]
    return _make_config(tmp_path, export_dir=tmp_path), exports, meta


def _real_forum_case(tmp_path, *, split_parents=False):
    """#1217: DCE 2.48 forum posts are type 11 threads under a type 15 parent."""
    from discord_ferry.discord import client
    from discord_ferry.discord.metadata import (
        ChannelMeta,
        DiscordMetadata,
        PermissionPair,
        RoleMeta,
        RoleOverride,
        capture_permission_source,
        save_discord_metadata,
    )
    from discord_ferry.discord.permissions import translate_permissions

    # View, send, and send-in-threads: a thread's send access must equal its parent's.
    view_send = (1 << 10) | (1 << 11) | (1 << 38)
    everyone = view_send
    raw_roles = [
        client._parse_role(
            {
                "id": "111",
                "name": "everyone",
                "permissions": str(everyone),
                "position": 0,
                "managed": False,
            }
        ),
        client._parse_role(
            {
                "id": "112",
                "name": "ordinary",
                "permissions": str(view_send),
                "position": 1,
                "managed": False,
            }
        ),
    ]
    parents = {"222": "300", "333": "301" if split_parents else "300"}
    channels = []
    translated = {}
    for pid in sorted(set(parents.values())):
        deny = (1 << 10) if pid == "301" else 0
        channels.append(
            client._parse_channel(
                {
                    "id": pid,
                    "name": "Ideas & help",
                    "type": 15,
                    "guild_id": "111",
                    "nsfw": False,
                    "permission_overwrites": [
                        {"id": "112", "type": 0, "allow": "0", "deny": str(deny)}
                    ],
                }
            )
        )
        translated[pid] = ChannelMeta(
            False, role_overrides=[RoleOverride("112", 0, translate_permissions(deny))]
        )
    for cid, pid in parents.items():
        channels.append(
            client._parse_channel(
                {
                    "id": cid,
                    "name": "post",
                    "type": 11,
                    "guild_id": "111",
                    "parent_id": pid,
                    "thread_metadata": {"archived": False, "locked": False},
                }
            )
        )
    meta = DiscordMetadata(
        "111",
        "2026-10-20T08:00:00+00:00",
        translate_permissions(everyone),
        {"112": PermissionPair(translate_permissions(view_send), 0)},
        translated,
        role_metadata={"112": RoleMeta(position=1, name="ordinary")},
        permission_source=capture_permission_source("111", raw_roles, channels),
    )
    save_discord_metadata(meta, tmp_path)
    exports = [
        DCEExport(
            DCEGuild("111", "source"),
            DCEChannel(cid, 11, "post", category_id=pid, category="Ideas & help"),
            is_thread=True,
            parent_channel_name="Ideas & help",
        )
        for cid, pid in parents.items()
    ]
    return _make_config(tmp_path, export_dir=tmp_path), exports


def _permission_preflight_operation():
    operation = getattr(engine_module, "_prepare_permission_operation", None)
    assert callable(operation), "The engine needs whole-operation permission preflight"
    return operation


def _explicit_channel_repair_case(
    tmp_path, *, missing=False, unsupported=False, everyone=(1 << 10) | (1 << 11)
):
    config, exports, meta = _permission_preflight_case(
        tmp_path,
        everyone=everyone,
        source_ids=("222", "333") if unsupported else None,
        unsupported_source="333" if unsupported else None,
    )
    config = dataclasses.replace(config, upload_delay=0, message_rate_limit=0)
    server_id, role_id, channel_id = (valid_stoat_id(n) for n in (29100, 29101, 29102))
    state = MigrationState(
        stoat_server_id=server_id,
        role_map={"112": role_id},
        channel_map={"222": channel_id},
        roles_finalized={"112"},
        created_channel_names={"222": "selected"},
    )
    if unsupported:
        state.channel_map["333"] = valid_stoat_id(29107)
        state.created_channel_names["333"] = "unsupported"
    server = {
        "_id": server_id,
        "channels": [] if missing else [channel_id],
        "default_permissions": meta.server_default_permissions,
        "roles": {
            role_id: {
                "_id": role_id,
                "name": "ordinary",
                "rank": 0,
                "permissions": {"a": meta.role_permissions["112"].allow | (1 << 27), "d": 0},
            }
        },
    }
    channel = {
        "_id": channel_id,
        "name": "selected",
        "channel_type": "TextChannel",
        "server": server_id,
        "default_permissions": {"a": 1 << 12, "d": 0},
        "role_permissions": {role_id: {"a": 0, "d": 1 << 20}},
    }
    return config, exports, state, server, channel


def _register_explicit_repair_reads(
    remote, config, server, channel, *, missing=False, version="0.15.7"
):
    remote.get(f"{config.stoat_url}/", payload={"revolt": version}, repeat=True)
    remote.get(f"{config.stoat_url}/servers/{server['_id']}", payload=server, repeat=True)
    remote.get(
        f"{config.stoat_url}/servers/{server['_id']}?include_channels=true",
        payload={**server, "channels": [] if missing else [channel]},
        repeat=True,
    )
    remote.get(
        f"{config.stoat_url}/channels/{channel['_id']}",
        status=404 if missing else 200,
        payload={} if missing else channel,
        repeat=True,
    )


@pytest.mark.parametrize("mode", ["migration", "retry", "backfill"])
@pytest.mark.parametrize("missing", [False, True])
async def test_explicit_channel_repair_does_not_relax_other_operation_modes(
    tmp_path, mode, missing
):
    from discord_ferry.errors import PermissionSafetyError

    config, exports, state, server, channel = _explicit_channel_repair_case(
        tmp_path, missing=missing
    )
    with aioresponses() as remote:
        _register_explicit_repair_reads(remote, config, server, channel, missing=missing)
        async with aiohttp.ClientSession() as session:
            with pytest.raises(PermissionSafetyError) as caught:
                await engine_module._prepare_permission_operation(
                    config, state, exports, session, mode=mode
                )
        assert all(method == "GET" for method, _ in remote.requests)
    assert caught.value.outcome.effects == "none_confirmed"
    assert caught.value.outcome.reason == ("unverified" if missing else "readback_mismatch")


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_explicit_channel_repair_stop_retains_actual_dead_letter_totals(
    tmp_path, monkeypatch
):
    config = _make_repair_config(tmp_path)
    state = MigrationState(stoat_server_id=valid_stoat_id(29105))
    state.failed_messages = [
        FailedMessage(discord_msg_id=str(n), stoat_channel_id=valid_stoat_id(29106), error="old")
        for n in (101, 102)
    ]
    error = _permission_stop("recheck", "readback_mismatch", "changes_confirmed")

    async def retry(*args, **kwargs):
        state.failed_messages.pop(0)
        raise error

    monkeypatch.setattr(
        "discord_ferry.migrator.verify.run_check", AsyncMock(return_value=CheckReport())
    )
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", AsyncMock())
    monkeypatch.setattr(
        engine_module, "api_fetch_server", AsyncMock(return_value={"default_permissions": 0})
    )
    monkeypatch.setattr(engine_module, "_repair_duplicate_forum_indexes", AsyncMock())
    monkeypatch.setattr(engine_module, "run_retry_failed", retry)
    outcome = await run_repair(config, state, [], lambda event: None)
    assert outcome.permissions is error.outcome
    assert outcome.dead_letter == {"drained": 1, "remaining": 1}
    assert outcome.failed_messages == [
        {"discord_msg_id": "102", "stoat_channel_id": valid_stoat_id(29106)}
    ]


@pytest.mark.parametrize("missing", [False, True])
async def test_explicit_channel_repair_preflight_proposes_correction_without_authority(
    tmp_path, missing
):
    config, exports, state, server, channel = _explicit_channel_repair_case(
        tmp_path, missing=missing
    )
    before = dataclasses.asdict(state)
    with aioresponses() as remote:
        _register_explicit_repair_reads(remote, config, server, channel, missing=missing)
        async with aiohttp.ClientSession() as session:
            runtime = await engine_module._prepare_permission_operation(
                config, state, exports, session, mode="repair"
            )
        assert all(method == "GET" for method, _ in remote.requests)
    assert not runtime.stopped
    assert not runtime.ready
    assert not runtime.outcome.verified
    layout = runtime.plan.target_layout
    assert dict(layout.planned_channels)["222"] == (None if missing else channel["_id"])
    assert len(layout.channels) == (0 if missing else 1)
    if not missing:
        assert layout.channels[0].default.allow == 1 << 12
        assert dict(layout.channels[0].roles)[state.role_map["112"]].deny == 1 << 20
    assert dataclasses.asdict(state) == before


async def test_explicit_channel_repair_unsupported_preflight_returns_outcome_before_writes(
    tmp_path, monkeypatch
):
    config, exports, state, server, channel = _explicit_channel_repair_case(
        tmp_path, missing=True, unsupported=True
    )
    report = CheckReport()
    report.add(
        name="channel:222",
        status="fail",
        kind="channel_missing",
        detail="missing",
        discord_id="222",
        stoat_id=channel["_id"],
    )
    report.add(
        name="emoji:999",
        status="fail",
        kind="emoji_missing",
        detail="missing",
        discord_id="999",
        stoat_id=valid_stoat_id(29103),
    )
    monkeypatch.setattr("discord_ferry.migrator.verify.run_check", AsyncMock(return_value=report))
    writes = AsyncMock()
    monkeypatch.setattr(engine_module, "_run_emoji_repair_pass", writes)
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", AsyncMock())
    monkeypatch.setattr(engine_module, "_repair_duplicate_forum_indexes", writes)
    events = []
    with aioresponses() as remote:
        _register_explicit_repair_reads(remote, config, server, channel, missing=True)
        outcome = await run_repair(config, state, exports, events.append)
        assert all(method == "GET" for method, _ in remote.requests)
    writes.assert_not_awaited()
    assert outcome.permissions.reason == "unsupported"
    assert outcome.permissions.effects == "none_confirmed"
    assert not outcome.permissions.verified
    assert not outcome.recreated_channels
    assert not any(event.status == "completed" for event in events)


async def test_explicit_channel_repair_healthy_access_needs_no_target_writes(tmp_path, monkeypatch):
    config, exports, state, server, channel = _explicit_channel_repair_case(tmp_path)
    channel["role_permissions"][state.role_map["112"]] = {"a": 0, "d": 1 << 27}
    ids = dict(state.channel_map)
    monkeypatch.setattr(
        "discord_ferry.migrator.verify.run_check", AsyncMock(return_value=CheckReport())
    )
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", AsyncMock())
    monkeypatch.setattr(engine_module, "_repair_duplicate_forum_indexes", AsyncMock())
    events = []
    with aioresponses() as remote:
        _register_explicit_repair_reads(remote, config, server, channel)
        outcome = await run_repair(config, state, exports, events.append)
        assert all(method == "GET" for method, _ in remote.requests)
    assert outcome.permissions.verified
    assert outcome.permissions.effects == "none_confirmed"
    assert not outcome.recreated_channels
    assert state.channel_map == ids
    assert any(event.status == "completed" for event in events)


def _record_permission_writer_scope(monkeypatch):
    """Record whether each real permission write treats its channel as new and empty."""
    real, scopes = engine_module.apply_channel_permissions, []

    async def writer(*args, new_channel=False, **kwargs):
        scopes.append(new_channel)
        await real(*args, new_channel=new_channel, **kwargs)

    monkeypatch.setattr(engine_module, "apply_channel_permissions", writer)
    return scopes


@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("reject_permissions", [None, "reject", "readback"])
@pytest.mark.parametrize("converge_default", [False, True])
@pytest.mark.parametrize("with_emoji", [False, True])
async def test_explicit_channel_repair_binds_and_proves_before_resend(
    tmp_path, monkeypatch, missing, reject_permissions, converge_default, with_emoji
):
    from discord_ferry.parser.models import DCEReaction

    config, exports, state, server, channel = _explicit_channel_repair_case(
        tmp_path, missing=missing
    )
    old_id, new_id = channel["_id"], valid_stoat_id(29104)
    original_default = server["default_permissions"]
    if converge_default:
        server["default_permissions"] |= FERRY_MIN_PERMISSIONS
    report = CheckReport()
    if missing:
        report.add(
            name="channel:222",
            status="fail",
            kind="channel_missing",
            detail="missing",
            discord_id="222",
            stoat_id=old_id,
        )
    exports[0].messages = [
        DCEMessage(
            id="101",
            type="Default",
            timestamp="2026-10-20T00:00:00Z",
            content="synthetic",
            author=DCEAuthor(id="114", name="Synthetic"),
        )
    ]
    monkeypatch.setattr("discord_ferry.migrator.verify.run_check", AsyncMock(return_value=report))
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", AsyncMock())
    monkeypatch.setattr(engine_module, "_repair_duplicate_forum_indexes", AsyncMock())
    scopes = _record_permission_writer_scope(monkeypatch)
    actions = []
    if with_emoji:
        old_emoji, new_emoji = valid_stoat_id(29111), valid_stoat_id(29112)
        state.emoji_map["777"] = old_emoji
        state.message_map["101"] = valid_stoat_id(29113)
        (tmp_path / "channel-repair-emoji.png").write_bytes(b"synthetic")
        exports[0].messages[0].content = "<:synthetic:777>"
        exports[0].messages[0].reactions = [
            DCEReaction(
                emoji=DCEEmoji(id="777", name="synthetic", image_url="channel-repair-emoji.png"),
                count=1,
            )
        ]
        report.add(
            name="emoji:777",
            status="fail",
            kind="emoji_missing",
            detail="missing",
            discord_id="777",
            stoat_id=old_emoji,
        )
        monkeypatch.setattr(
            engine_module,
            "upload_and_create_emoji",
            AsyncMock(return_value=(new_emoji, "synthetic")),
        )

        async def edit(*args, **kwargs):
            state.permission_runtime.require(args[3])
            actions.append("emoji_edit")
            return {}

        monkeypatch.setattr(engine_module, "api_edit_message", AsyncMock(side_effect=edit))

    async def process(**kwargs):
        target = kwargs["stoat_channel_id"]
        state.permission_runtime.require(target)
        actions.append("content")
        return True

    monkeypatch.setattr(engine_module, "_process_message", process)

    def read_server(url, **kwargs):
        return CallbackResult(payload=server)

    def read_view(url, **kwargs):
        return CallbackResult(
            payload={**server, "channels": [channel] if server["channels"] else []}
        )

    def read_channel(url, **kwargs):
        return CallbackResult(payload=channel)

    def create(url, **kwargs):
        actions.append("create")
        channel.update(_id=new_id, default_permissions={"a": 0, "d": 0}, role_permissions={})
        server["channels"] = [new_id]
        return CallbackResult(payload={"_id": new_id, "name": "selected"})

    def apply(url, **kwargs):
        actions.append("permissions")
        if reject_permissions == "reject":
            return CallbackResult(status=403, payload={"type": "Forbidden"})
        if reject_permissions == "readback":
            return CallbackResult(payload={})
        permissions = kwargs["json"]["permissions"]
        cell = {"a": permissions["allow"], "d": permissions["deny"]}
        if str(url).endswith("/default"):
            channel["default_permissions"] = cell
        else:
            channel["role_permissions"][state.role_map["112"]] = cell
        return CallbackResult(payload={})

    def converge(url, **kwargs):
        actions.append("default")
        server["default_permissions"] = kwargs["json"]["permissions"]
        return CallbackResult(payload={})

    events = []
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
        remote.get(f"{config.stoat_url}/servers/{server['_id']}", callback=read_server, repeat=True)
        remote.get(
            f"{config.stoat_url}/servers/{server['_id']}?include_channels=true",
            callback=read_view,
            repeat=True,
        )
        if missing:
            remote.get(f"{config.stoat_url}/channels/{old_id}", status=404, repeat=True)
        remote.get(
            f"{config.stoat_url}/channels/{new_id if missing else old_id}",
            callback=read_channel,
            repeat=True,
        )
        remote.post(f"{config.stoat_url}/servers/{server['_id']}/channels", callback=create)
        remote.put(re.compile(r".*/channels/.*/permissions/.*"), callback=apply, repeat=True)
        remote.put(
            f"{config.stoat_url}/servers/{server['_id']}/permissions/default",
            callback=converge,
            repeat=True,
        )
        outcome = await run_repair(config, state, exports, events.append)
    assert "permissions" in actions
    if with_emoji and (missing or not reject_permissions):
        assert state.emoji_map["777"] == new_emoji
        assert outcome.recreated_emoji[0]["messages_rewritten"] == (0 if missing else 1)
    if converge_default:
        assert server["default_permissions"] == original_default
        assert actions.index("default") < actions.index("permissions")
    assert outcome.permissions.verified is (not reject_permissions)
    if missing:
        if with_emoji:
            engine_module.api_edit_message.assert_not_awaited()
        assert "emoji_edit" not in actions
        assert state.channel_map["222"] == new_id
        assert outcome.recreated_channels[0]["stoat_id"] == new_id
        assert outcome.recreated_channels[0]["resent_count"] == (0 if reject_permissions else 1)
        assert ("content" in actions) is (not reject_permissions)
        if not reject_permissions:
            assert actions.index("permissions") < actions.index("content")
    else:
        assert state.channel_map["222"] == old_id
        assert not outcome.recreated_channels
        assert channel["default_permissions"]["a"] & (1 << 12)
    if reject_permissions:
        assert outcome.permissions.reason == (
            "write_uncertain" if reject_permissions == "reject" else "readback_mismatch"
        )
        assert outcome.permissions.effects == (
            "changes_possible" if reject_permissions == "reject" else "changes_confirmed"
        )
        assert not any(event.status == "completed" for event in events)
    else:
        assert any(event.status == "completed" for event in events)
    assert scopes, "Repair must reach the real permission writer"
    # A kept channel may hold messages, so only a recreated one may skip the safe order.
    assert set(scopes) == {missing}


async def test_permission_preflight_new_target_keeps_proposals_unready(tmp_path):
    from discord_ferry.discord.permissions import translate_permissions

    for everyone in (0, (1 << 10) | (1 << 11)):
        config, exports, _ = _permission_preflight_case(tmp_path, everyone=everyone)
        state = MigrationState()
        before = dataclasses.asdict(state)
        with aioresponses() as remote:
            remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
            async with aiohttp.ClientSession() as session:
                runtime = await _permission_preflight_operation()(
                    config, state, exports, session, mode="migration"
                )
        assert not runtime.ready and not runtime.stopped and not runtime.plan.problems
        layout = runtime.plan.target_layout
        assert not layout.server_id and layout.server_default is None
        assert layout.roles == layout.channels == ()
        assert layout.planned_server_default == translate_permissions(everyone)
        assert layout.planned_roles == (("112", None),)
        assert layout.planned_channels == (("222", None),)
        assert layout.planned_role_facts[0].rank == 0
        assert dataclasses.asdict(state) == before
        assert remote.requests and all(method == "GET" for method, _ in remote.requests)


def _drop_saved_server_default(tmp_path: Path) -> None:
    path = tmp_path / "discord_metadata.json"
    data = json.loads(path.read_text())
    del data["server_default_permissions"]
    path.write_text(json.dumps(data))


async def test_permission_preflight_refuses_missing_default_key_for_nonzero_source(tmp_path):
    from discord_ferry.errors import PermissionSafetyError

    config, exports, _ = _permission_preflight_case(tmp_path, everyone=(1 << 10) | (1 << 11))
    _drop_saved_server_default(tmp_path)
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
        async with aiohttp.ClientSession() as session:
            with pytest.raises(PermissionSafetyError) as caught:
                await _permission_preflight_operation()(
                    config, MigrationState(), exports, session, mode="migration"
                )
    assert caught.value.outcome.reason == "unverified"
    assert caught.value.outcome.effects == "none_confirmed"
    assert all(method == "GET" for method, _ in remote.requests)


async def test_permission_preflight_accepts_missing_default_key_for_zero_source(tmp_path):
    config, exports, _ = _permission_preflight_case(tmp_path, everyone=0)
    _drop_saved_server_default(tmp_path)
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
        async with aiohttp.ClientSession() as session:
            runtime = await _permission_preflight_operation()(
                config, MigrationState(), exports, session, mode="migration"
            )
    assert not runtime.stopped
    assert runtime.plan.target_layout.planned_server_default == 0


@pytest.mark.parametrize("version", ["0.16.3", "0.17.0"])
async def test_permission_preflight_new_target_accepts_current_official_service(tmp_path, version):
    config, exports, _ = _permission_preflight_case(tmp_path)
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload={"revolt": version}, repeat=True)
        async with aiohttp.ClientSession() as session:
            runtime = await _permission_preflight_operation()(
                config, MigrationState(), exports, session, mode="migration"
            )
        assert remote.requests and all(method == "GET" for method, _ in remote.requests)
    assert not runtime.stopped
    assert runtime.plan.target_layout.planned_channels


async def test_permission_preflight_new_target_refuses_unknown_creation_contract(tmp_path):
    from discord_ferry.errors import PermissionSafetyError

    for root in ({}, {"revolt": "0.15.8"}, {"revolt": "0.16.6"}, {"revolt": "0.15.7-custom"}):
        config, exports, _ = _permission_preflight_case(tmp_path)
        with aioresponses() as remote:
            remote.get(f"{config.stoat_url}/", payload=root, repeat=True)
            async with aiohttp.ClientSession() as session:
                with pytest.raises(PermissionSafetyError) as caught:
                    await _permission_preflight_operation()(
                        config, MigrationState(), exports, session, mode="migration"
                    )
        assert caught.value.outcome.reason == "unverified"
        assert caught.value.outcome.effects == "none_confirmed"
        assert all(method == "GET" for method, _ in remote.requests)


async def test_permission_preflight_binds_all_generated_index_sources_or_stops(tmp_path):
    from discord_ferry.errors import PermissionSafetyError

    for mixed in (False, True):
        config, exports, _ = _permission_preflight_case(
            tmp_path, everyone=(1 << 10) | (1 << 11), forum=True, mixed=mixed
        )
        with aioresponses() as remote:
            remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
            async with aiohttp.ClientSession() as session:
                if mixed:
                    with pytest.raises(PermissionSafetyError) as caught:
                        await _permission_preflight_operation()(
                            config, MigrationState(), exports, session, mode="migration"
                        )
                    assert caught.value.outcome.reason == "unsupported"
                else:
                    runtime = await _permission_preflight_operation()(
                        config, MigrationState(), exports, session, mode="migration"
                    )
                    index = next(
                        c for c in runtime.plan.channels if c.source_key.startswith("forum-index-")
                    )
                    assert index.source_ids == frozenset({"222", "333"})
                    assert index.source_key == "forum-index-forum-Ideas & help"
                    assert not runtime.ready
        assert all(method == "GET" for method, _ in remote.requests)


async def test_permission_preflight_binds_a_real_shape_forum_index(tmp_path):
    """#1217 SC-1.4: type 11 posts under a type 15 parent get a planned forum index."""
    config, exports = _real_forum_case(tmp_path)
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
        async with aiohttp.ClientSession() as session:
            runtime = await _permission_preflight_operation()(
                config, MigrationState(), exports, session, mode="migration"
            )
        assert all(method == "GET" for method, _ in remote.requests)
    index = next(c for c in runtime.plan.channels if c.source_key.startswith("forum-index-"))
    assert index.source_key == "forum-index-forum-Ideas & help"
    assert index.source_ids == frozenset({"222", "333"})


async def test_resend_channel_forum_header_follows_saved_routing(tmp_path, monkeypatch):
    """#1217 SC-1.11: the repair resend header matches the saved forum routing."""
    contents: list[str] = []

    async def capture(**kwargs):
        contents.append(kwargs["content"])
        raise RuntimeError("stop after header")

    monkeypatch.setattr(engine_module, "deliver_part", capture)
    monkeypatch.setattr(engine_module, "ensure_delivery_namespace", lambda *_a: None)
    monkeypatch.setattr(engine_module, "begin_delivery_replacement", lambda _s, _o, ref: ref)
    export = DCEExport(
        DCEGuild("111", "source"),
        DCEChannel("ch1", 11, "post", category_id="300"),
        is_thread=True,
        parent_channel_name="feedback-forum",
    )
    state = MigrationState(
        channel_map={"ch1": "t1"}, forum_channel_members={"forum-feedback-forum": ["ch1"]}
    )
    with pytest.raises(RuntimeError, match="stop after header"):
        await engine_module._resend_channel(
            AsyncMock(), _make_config(tmp_path), state, export, lambda _e: None
        )
    assert contents == ["[Forum post migrated from #feedback-forum]"]


async def test_resend_channel_forum_header_found_from_metadata(tmp_path, monkeypatch):
    """#1641: a pre-3.6.4 state has no forum_channel_members; metadata still names the forum."""
    from discord_ferry.discord.metadata import forum_parent_ids, load_bound_discord_metadata
    from tests.forum_metadata import write_forum_metadata

    write_forum_metadata(tmp_path, guild_id="111", forum_id="300")
    monkeypatch.setattr(engine_module, "ensure_delivery_namespace", lambda *_a: None)
    monkeypatch.setattr(engine_module, "begin_delivery_replacement", lambda _s, _o, ref: ref)
    config = _make_config(tmp_path)
    contents: list[str] = []

    async def capture(**kwargs):
        contents.append(kwargs["content"])
        raise RuntimeError("stop after header")

    monkeypatch.setattr(engine_module, "deliver_part", capture)
    for category_id, expected in (
        ("300", "[Forum post migrated from #feedback-forum]"),
        ("999", "[Thread migrated from #feedback-forum]"),
    ):
        contents.clear()
        export = DCEExport(
            DCEGuild("111", "source"),
            DCEChannel("ch1", 11, "post", category_id=category_id),
            is_thread=True,
            parent_channel_name="feedback-forum",
        )
        forum_ids = forum_parent_ids(load_bound_discord_metadata(config, [export]))
        assert forum_ids == {"300"}
        state = MigrationState(channel_map={"ch1": "t1"}, forum_channel_members={})
        with pytest.raises(RuntimeError, match="stop after header"):
            await engine_module._resend_channel(
                AsyncMock(), config, state, export, lambda _e: None, forum_ids=forum_ids
            )
        assert contents == [expected], f"category_id={category_id}"


def test_permission_index_sources_bind_a_carried_real_shape_forum():
    """#1217 SC-1.5: a carried real-shape forum keeps its index binding."""
    exports = [
        DCEExport(
            DCEGuild("111", "source"),
            DCEChannel(cid, 11, "post", category_id="300", category="Ideas & help"),
            is_thread=True,
            parent_channel_name="Ideas & help",
        )
        for cid in ("222", "333")
    ]
    state = MigrationState(
        channel_map={"222": "t222", "333": "t333", "forum-index-forum-Ideas & help": "tidx"},
        channel_categories={"222": "forum-Ideas & help", "333": "forum-Ideas & help"},
        forum_channel_members={"forum-Ideas & help": ["222", "333"]},
    )
    assert engine_module._permission_index_sources(
        exports, state, forum_ids=frozenset({"300"})
    ) == {"forum-index-forum-Ideas & help": ("222", "333")}


async def test_the_three_forum_key_sites_agree_for_two_same_named_forums(tmp_path):
    """#1640 SC-1.4: new-index count, index grouping and the channels phase read one table.

    The channels-phase leg is `test_run_channels_separates_two_same_named_forums` in
    tests/test_structure.py, which asserts the same two literal keys below.
    """
    from discord_ferry.discord.metadata import (
        forum_group_key,
        forum_key_table,
        forum_parent_ids,
        load_bound_discord_metadata,
    )

    config, exports = _real_forum_case(tmp_path, split_parents=True)
    meta = load_bound_discord_metadata(config, exports)
    forum_ids = forum_parent_ids(meta)
    table = forum_key_table(meta, MigrationState(), exports)
    keys = [forum_group_key(e, forum_ids, table, {}) for e in exports]
    assert keys == ["forum-Ideas & help", "forum-Ideas & help~301"]
    assert engine_module._permission_index_sources(
        exports, MigrationState(), forum_ids=forum_ids, forum_table=table
    ) == {
        "forum-index-forum-Ideas & help": ("222",),
        "forum-index-forum-Ideas & help~301": ("333",),
    }
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
        async with aiohttp.ClientSession() as session:
            runtime = await _permission_preflight_operation()(
                config, MigrationState(), exports, session, mode="migration"
            )
    planned = {
        c.source_key for c in runtime.plan.channels if c.source_key.startswith("forum-index-")
    }
    assert planned == {"forum-index-forum-Ideas & help", "forum-index-forum-Ideas & help~301"}


def test_permission_index_sources_keep_a_saved_key_over_the_table():
    """#1640 SC-3.2: a post saved under the plain key is kept when the table differs."""
    exports = [
        DCEExport(
            DCEGuild("111", "source"),
            DCEChannel("333", 11, "post", category_id="301", category="Ideas & help"),
            is_thread=True,
            parent_channel_name="Ideas & help",
        )
    ]
    state = MigrationState(
        channel_map={"333": "t333", "forum-index-forum-Ideas & help": "tidx"},
        channel_categories={"333": "forum-Ideas & help"},
        forum_channel_members={"forum-Ideas & help": ["333"]},
    )
    table = {"301": "forum-Ideas & help~301"}
    assert engine_module._permission_index_sources(
        exports, state, forum_ids=frozenset({"301"}), forum_table=table
    ) == {"forum-index-forum-Ideas & help": ("333",)}


async def test_permission_preflight_gives_two_same_named_forums_their_own_indexes(tmp_path):
    """#1640 SC-1.5: forums with different access no longer share an index, so nothing stops.

    Before #1640 both posts shared `forum-index-forum-Ideas & help` and the preflight
    refused with "Indexed source channels do not share one exact mapped access result"
    (#1217 SC-1.6). Each forum now has its own index holding only its own post.
    """
    config, exports = _real_forum_case(tmp_path, split_parents=True)
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
        async with aiohttp.ClientSession() as session:
            runtime = await _permission_preflight_operation()(
                config, MigrationState(), exports, session, mode="migration"
            )
        assert all(method == "GET" for method, _ in remote.requests)
    indexes = {
        c.source_key: c.source_ids
        for c in runtime.plan.channels
        if c.source_key.startswith("forum-index-")
    }
    assert indexes == {
        "forum-index-forum-Ideas & help": frozenset({"222"}),
        "forum-index-forum-Ideas & help~301": frozenset({"333"}),
    }


async def test_permission_preflight_carried_channel_reads_without_correcting(tmp_path):
    from discord_ferry.discord.permissions import translate_permissions
    from discord_ferry.errors import PermissionSafetyError

    config, exports, meta = _permission_preflight_case(tmp_path, everyone=(1 << 10) | (1 << 11))
    server_id, role_id, channel_id = (valid_stoat_id(n) for n in (29010, 29011, 29012))
    config.server_id = server_id
    state = MigrationState(
        stoat_server_id=server_id,
        role_map={"112": role_id},
        channel_map={"222": channel_id},
        roles_finalized={"112"},
    )
    before = dataclasses.asdict(state)
    server = {
        "_id": server_id,
        "channels": [channel_id],
        "default_permissions": meta.server_default_permissions,
        "roles": {
            role_id: {
                "_id": role_id,
                "rank": 0,
                "permissions": {"a": translate_permissions((1 << 10) | (1 << 11)), "d": 0},
            }
        },
    }
    for mismatched in (False, True):
        channel = {
            "_id": channel_id,
            "channel_type": "TextChannel",
            "server": server_id,
            "default_permissions": {"a": 1 << 12, "d": 0},
            "role_permissions": {role_id: {"a": 0, "d": (1 << 20) if mismatched else 0}},
        }
        with aioresponses() as remote:
            remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
            remote.get(f"{config.stoat_url}/servers/{server_id}", payload=server, repeat=True)
            remote.get(f"{config.stoat_url}/channels/{channel_id}", payload=channel, repeat=True)
            async with aiohttp.ClientSession() as session:
                if mismatched:
                    with pytest.raises(PermissionSafetyError) as caught:
                        await _permission_preflight_operation()(
                            config, state, exports, session, mode="migration"
                        )
                    assert caught.value.outcome.reason == "readback_mismatch"
                    assert caught.value.outcome.effects == "none_confirmed"
                else:
                    runtime = await _permission_preflight_operation()(
                        config, state, exports, session, mode="migration"
                    )
                    assert not runtime.stopped
                    assert (
                        runtime.plan.target_layout.server_default == server["default_permissions"]
                    )
                    assert runtime.plan.target_layout.channels[0].default.allow & (1 << 12)
            assert all(method == "GET" for method, _ in remote.requests)
        assert dataclasses.asdict(state) == before


async def test_permission_preflight_carried_exact_access_survives_pending_role_creation(tmp_path):
    config, exports, meta = _permission_preflight_case(tmp_path, everyone=(1 << 10) | (1 << 11))
    server_id, channel_id = (valid_stoat_id(n) for n in (29020, 29021))
    state = MigrationState(stoat_server_id=server_id, channel_map={"222": channel_id})
    server = {
        "_id": server_id,
        "channels": [channel_id],
        "default_permissions": meta.server_default_permissions,
    }
    channel = {"_id": channel_id, "channel_type": "TextChannel", "server": server_id}
    # Check the independent arithmetic before exercising the missing boundary.
    for has_role in (False, True):
        source_value = ((1 << 10) | (1 << 11)) | (((1 << 10) | (1 << 11)) if has_role else 0)
        target_value = server["default_permissions"] | (
            meta.role_permissions["112"].allow if has_role else 0
        )
        assert bool(source_value & (1 << 10)) == bool(target_value & (1 << 20))
        assert bool(source_value & (1 << 11)) == bool(target_value & (1 << 22))
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
        remote.get(f"{config.stoat_url}/servers/{server_id}", payload=server, repeat=True)
        remote.get(f"{config.stoat_url}/channels/{channel_id}", payload=channel, repeat=True)
        async with aiohttp.ClientSession() as session:
            runtime = await _permission_preflight_operation()(
                config, state, exports, session, mode="migration"
            )
    assert not runtime.stopped and not runtime.ready
    assert runtime.plan.target_layout.roles == ()
    assert runtime.plan.target_layout.planned_roles == (("112", None),)
    assert all(method == "GET" for method, _ in remote.requests)


async def test_permission_preflight_actual_pipeline_binds_before_limits_lock_and_phases(tmp_path):
    for existing in (False, True):
        config, exports, _ = _permission_preflight_case(tmp_path)
        target = valid_stoat_id(29030)
        config.server_id = target if existing else None
        order = []
        lock = AsyncMock(return_value=False)

        async def limits(*args, order=order):
            assert remote.requests
            order.append("limits")

        async def connect(config, state, exports, emit, *, order=order):
            assert state.permission_runtime is not None
            assert not state.permission_runtime.ready
            assert not state.permission_runtime.plan.problems
            assert state.stoat_server_id == ""
            order.append("phase")

        with (
            aioresponses() as remote,
            patch("discord_ferry.core.engine.parse_export_directory", return_value=exports),
            patch("discord_ferry.core.engine._initialize_upload_limits", new=limits),
            patch("discord_ferry.core.engine._acquire_migration_lock", new=lock),
        ):
            remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
            if existing:
                remote.get(
                    f"{config.stoat_url}/servers/{target}",
                    payload={
                        "_id": target,
                        "channels": [],
                        "default_permissions": 0,
                    },
                    repeat=True,
                )
            result = await run_migration(
                config,
                lambda event: None,
                phase_overrides={**_NOOP_OVERRIDES, "connect": connect},
            )
            assert all(method == "GET" for method, _ in remote.requests)
        assert order == ["limits", "phase"]
        assert lock.await_count == int(existing)
        assert result.stoat_server_id == "" and result.role_map == result.channel_map == {}
        assert config.session is None


async def test_permission_preflight_actual_pipeline_refuses_incomplete_cache_without_reads(
    tmp_path,
):
    from discord_ferry.discord.metadata import save_discord_metadata
    from discord_ferry.errors import PermissionSafetyError

    for change in ("legacy", "foreign", "fingerprint", "coverage"):
        config, exports, meta = _permission_preflight_case(tmp_path)
        config.server_id = valid_stoat_id(29031)
        if change == "legacy":
            meta.permission_source = None
        elif change == "foreign":
            meta.guild_id = "999"
        elif change == "fingerprint":
            meta.permission_source = dataclasses.replace(
                meta.permission_source, fingerprint="changed"
            )
        else:
            meta.permission_source = dataclasses.replace(
                meta.permission_source, covered_channel_ids=frozenset()
            )
        save_discord_metadata(meta, tmp_path)
        limits, lock, connect = AsyncMock(), AsyncMock(), AsyncMock()
        with (
            aioresponses() as remote,
            patch("discord_ferry.core.engine.parse_export_directory", return_value=exports),
            patch("discord_ferry.core.engine._initialize_upload_limits", new=limits),
            patch("discord_ferry.core.engine._acquire_migration_lock", new=lock),
            pytest.raises(PermissionSafetyError) as caught,
        ):
            await run_migration(
                config, lambda event: None, phase_overrides={**_NOOP_OVERRIDES, "connect": connect}
            )
        assert caught.value.outcome.reason == "unverified"
        assert caught.value.outcome.stage == "preflight"
        assert not remote.requests
        limits.assert_not_awaited()
        lock.assert_not_awaited()
        connect.assert_not_awaited()
        assert config.session is None


@pytest.mark.parametrize(
    "root",
    [
        {"revolt": "0.15.7", "features": None},
        {"revolt": "0.15.7", "features": {"limits": []}},
        {"revolt": "0.15.7", "features": {"limits": {"global": None}}},
        *(
            {"revolt": "0.15.7", "features": {"limits": {"global": {"server_roles": value}}}}
            for value in (None, "200", True, -1, 1 << 63)
        ),
    ],
)
async def test_permission_preflight_malformed_root_is_typed_before_writes(tmp_path, root):
    from discord_ferry.errors import PermissionSafetyError

    config, exports, _ = _permission_preflight_case(tmp_path)
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload=root, repeat=True)
        async with aiohttp.ClientSession() as session:
            with pytest.raises(PermissionSafetyError) as caught:
                await _permission_preflight_operation()(
                    config, MigrationState(), exports, session, mode="migration"
                )
    assert caught.value.outcome.reason == "unverified"
    assert caught.value.outcome.stage == "preflight"
    assert caught.value.outcome.effects == "none_confirmed"
    assert all(method == "GET" for method, _ in remote.requests)


async def test_permission_preflight_actual_cancel_before_lock_retains_no_authority(tmp_path):
    from discord_ferry.errors import PermissionSafetyError

    for when in ("entry", "limits"):
        config, exports, _ = _permission_preflight_case(tmp_path)
        config.server_id = target = valid_stoat_id(29032)
        config.cancel_event = asyncio.Event()
        if when == "entry":
            config.cancel_event.set()
        lock = AsyncMock(return_value=False)
        connect = AsyncMock()

        async def limits(*args, config=config):
            config.cancel_event.set()

        with (
            aioresponses() as remote,
            patch("discord_ferry.core.engine.parse_export_directory", return_value=exports),
            patch("discord_ferry.core.engine._initialize_upload_limits", new=limits),
            patch("discord_ferry.core.engine._acquire_migration_lock", new=lock),
            pytest.raises(PermissionSafetyError) as caught,
        ):
            remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
            remote.get(
                f"{config.stoat_url}/servers/{target}",
                payload={
                    "_id": target,
                    "channels": [],
                    "default_permissions": 0,
                },
                repeat=True,
            )
            await run_migration(
                config, lambda event: None, phase_overrides={**_NOOP_OVERRIDES, "connect": connect}
            )
        assert caught.value.outcome.reason == "interrupted"
        assert caught.value.outcome.stage == "preflight"
        assert caught.value.outcome.effects == "none_confirmed"
        lock.assert_not_awaited()
        connect.assert_not_awaited()
        assert config.session is None
        assert all(method == "GET" for method, _ in remote.requests)
        if when == "entry":
            assert not remote.requests


@pytest.mark.parametrize("limit", [1, 2])
async def test_permission_preflight_counts_existing_roles_against_total_creation_capacity(
    tmp_path, limit
):
    from discord_ferry.errors import PermissionSafetyError

    config, exports, _ = _permission_preflight_case(tmp_path)
    server_id, native_id = (valid_stoat_id(n) for n in (29310, 29311))
    state = MigrationState(stoat_server_id=server_id)
    server = {
        "_id": server_id,
        "channels": [],
        "default_permissions": 0,
        "roles": {native_id: {"_id": native_id, "rank": 0, "permissions": {"a": 0, "d": 0}}},
    }
    with aioresponses() as remote:
        remote.get(
            f"{config.stoat_url}/",
            payload={
                "revolt": "0.15.7",
                "features": {"limits": {"global": {"server_roles": limit}}},
            },
            repeat=True,
        )
        remote.get(f"{config.stoat_url}/servers/{server_id}", payload=server, repeat=True)
        async with aiohttp.ClientSession() as session:
            if limit == 1:
                with pytest.raises(PermissionSafetyError) as caught:
                    await _permission_preflight_operation()(
                        config, state, exports, session, mode="migration"
                    )
                assert caught.value.outcome.reason == "unverified"
                assert caught.value.outcome.stage == "preflight"
                assert caught.value.outcome.effects == "none_confirmed"
            else:
                runtime = await _permission_preflight_operation()(
                    config, state, exports, session, mode="migration"
                )
                layout = runtime.plan.target_layout
                assert len(layout.roles) + len(layout.planned_role_facts) == limit
                assert not runtime.ready
    assert not state.role_map
    assert all(method == "GET" for method, _ in remote.requests)


async def test_permission_preflight_resume_does_not_apply_a_skipped_creation_cap(tmp_path):
    config, exports, meta = _permission_preflight_case(tmp_path, everyone=(1 << 10) | (1 << 11))
    config.resume = True
    server_id, role_id, channel_id = (valid_stoat_id(n) for n in (29040, 29041, 29042))
    state = MigrationState(
        stoat_server_id=server_id,
        role_map={"112": role_id},
        channel_map={"222": channel_id},
        roles_finalized={"112"},
        current_phase="messages",
    )
    server = {
        "_id": server_id,
        "channels": [channel_id],
        "default_permissions": meta.server_default_permissions,
        "roles": {
            role_id: {
                "_id": role_id,
                "rank": 0,
                "permissions": {"a": meta.role_permissions["112"].allow, "d": 0},
            }
        },
    }
    with aioresponses() as remote:
        remote.get(
            f"{config.stoat_url}/",
            payload={"revolt": "0.15.7", "features": {"limits": {"global": {"server_roles": 0}}}},
            repeat=True,
        )
        remote.get(f"{config.stoat_url}/servers/{server_id}", payload=server, repeat=True)
        remote.get(
            f"{config.stoat_url}/channels/{channel_id}",
            payload={"_id": channel_id, "channel_type": "TextChannel", "server": server_id},
            repeat=True,
        )
        async with aiohttp.ClientSession() as session:
            runtime = await _permission_preflight_operation()(
                config, state, exports, session, mode="migration"
            )
    assert runtime.plan.target_layout.planned_role_updates == ()
    assert runtime.plan.target_layout.planned_role_facts == ()
    assert runtime.plan.target_layout.planned_server_default is None
    assert not runtime.ready
    assert all(method == "GET" for method, _ in remote.requests)


async def test_permission_preflight_cap_projection_matches_the_actual_role_owner(tmp_path):
    from discord_ferry.migrator.structure import run_roles

    bits = (1 << 10) | (1 << 11)
    config, exports, meta = _permission_preflight_case(
        tmp_path, everyone=bits, ordinary=(("112", bits, 1), ("113", bits, 2))
    )
    server_id, low, high = (valid_stoat_id(n) for n in (29050, 29051, 29052))
    state = MigrationState(stoat_server_id=server_id, role_map={"112": low, "113": high})
    server = {
        "_id": server_id,
        "channels": [],
        "default_permissions": meta.server_default_permissions,
        "roles": {
            rid: {"_id": rid, "rank": i, "permissions": {"a": 0, "d": 0}}
            for i, rid in enumerate((low, high))
        },
    }
    with aioresponses() as remote:
        remote.get(
            f"{config.stoat_url}/",
            payload={"revolt": "0.15.7", "features": {"limits": {"global": {"server_roles": 1}}}},
            repeat=True,
        )
        remote.get(f"{config.stoat_url}/servers/{server_id}", payload=server, repeat=True)
        remote.patch(
            f"{config.stoat_url}/servers/{server_id}/roles/{high}", payload={}, repeat=True
        )
        remote.put(f"{config.stoat_url}/servers/{server_id}/permissions/{high}", payload={})
        remote.put(f"{config.stoat_url}/servers/{server_id}/permissions/default", payload={})
        async with aiohttp.ClientSession() as session:
            runtime = await _permission_preflight_operation()(
                config, state, exports, session, mode="migration"
            )
            assert {r.source_id for r in runtime.plan.target_layout.planned_role_updates} == {"113"}
            state.permission_runtime = runtime
            config.session = session
            try:
                await run_roles(config, state, exports, lambda event: None)
            finally:
                config.session = None
        assert state.roles_finalized == {"113"}
        permission_urls = {str(url) for method, url in remote.requests if method == "PUT"}
        assert f"{config.stoat_url}/servers/{server_id}/permissions/{high}" in permission_urls
        assert f"{config.stoat_url}/servers/{server_id}/permissions/{low}" not in permission_urls
        assert not runtime.ready


async def test_permission_preflight_order_projection_matches_existing_rank_owner(tmp_path):
    from discord_ferry.migrator.structure import _apply_role_ordering, _collect_roles_to_order

    bits = (1 << 10) | (1 << 11)
    config, exports, meta = _permission_preflight_case(
        tmp_path, everyone=bits, ordinary=(("112", 0, 1), ("113", 0, 2))
    )
    server_id, low, native, high = (valid_stoat_id(n) for n in (29060, 29061, 29062, 29063))
    state = MigrationState(
        stoat_server_id=server_id,
        role_map={"112": low, "113": high},
        roles_finalized={"112", "113"},
    )
    server = {
        "_id": server_id,
        "channels": [],
        "default_permissions": meta.server_default_permissions,
        "roles": {
            rid: {"_id": rid, "rank": i, "permissions": {"a": 0, "d": 0}}
            for i, rid in enumerate((low, native, high))
        },
    }
    url = f"{config.stoat_url}/servers/{server_id}/roles/ranks"
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
        remote.get(f"{config.stoat_url}/servers/{server_id}", payload=server, repeat=True)
        remote.patch(url, payload={})
        async with aiohttp.ClientSession() as session:
            runtime = await _permission_preflight_operation()(
                config, state, exports, session, mode="migration"
            )
            updates = {r.source_id: r for r in runtime.plan.target_layout.planned_role_updates}
            assert updates["113"].rank == 0 and updates["112"].rank == 2
            assert next(r.rank for r in runtime.plan.target_layout.roles if r.id == native) == 1
            state.permission_runtime = runtime
            roles, _, _ = _collect_roles_to_order(config, exports)
            await _apply_role_ordering(session, config, state, roles, lambda event: None)
        calls = [
            call
            for (method, called), entries in remote.requests.items()
            if method == "PATCH" and str(called) == url
            for call in entries
        ]
        assert len(calls) == 1 and calls[0].kwargs["json"] == {"ranks": [high, native, low]}
        assert not runtime.ready and runtime.effects == "changes_confirmed"


async def test_permission_preflight_duplicate_role_binding_is_typed_before_ordering(tmp_path):
    from discord_ferry.errors import PermissionSafetyError
    from discord_ferry.state import check_state_ids

    config, exports, meta = _permission_preflight_case(
        tmp_path, everyone=(1 << 10) | (1 << 11), ordinary=(("112", 0, 1), ("113", 0, 2))
    )
    server_id, role_id = valid_stoat_id(29070), valid_stoat_id(29071)
    state = MigrationState(stoat_server_id=server_id, role_map={"112": role_id, "113": role_id})
    # The checkpoint ID validator accepts both well-shaped values. Permission
    # preflight must reject the ambiguous binding before the ordering owner.
    check_state_ids(state)
    server = {
        "_id": server_id,
        "channels": [],
        "default_permissions": meta.server_default_permissions,
        "roles": {role_id: {"_id": role_id, "rank": 0, "permissions": {"a": 0, "d": 0}}},
    }
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
        remote.get(f"{config.stoat_url}/servers/{server_id}", payload=server, repeat=True)
        async with aiohttp.ClientSession() as session:
            with pytest.raises(PermissionSafetyError) as caught:
                await _permission_preflight_operation()(
                    config, state, exports, session, mode="migration"
                )
    assert caught.value.outcome.reason == "unverified"
    assert caught.value.outcome.stage == "preflight"
    assert all(method == "GET" for method, _ in remote.requests)


async def test_permission_preflight_resume_refuses_uncreated_skipped_channel(tmp_path):
    from discord_ferry.errors import PermissionSafetyError

    config, exports, meta = _permission_preflight_case(tmp_path, everyone=(1 << 10) | (1 << 11))
    config.resume = True
    server_id, role_id = valid_stoat_id(29080), valid_stoat_id(29081)
    state = MigrationState(
        stoat_server_id=server_id,
        role_map={"112": role_id},
        roles_finalized={"112"},
        current_phase="messages",
    )
    server = {
        "_id": server_id,
        "channels": [],
        "default_permissions": meta.server_default_permissions,
        "roles": {
            role_id: {
                "_id": role_id,
                "rank": 0,
                "permissions": {"a": meta.role_permissions["112"].allow, "d": 0},
            }
        },
    }
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
        remote.get(f"{config.stoat_url}/servers/{server_id}", payload=server, repeat=True)
        async with aiohttp.ClientSession() as session:
            with pytest.raises(PermissionSafetyError) as caught:
                await _permission_preflight_operation()(
                    config, state, exports, session, mode="migration"
                )
    assert caught.value.outcome.reason == "unverified"
    assert not state.channel_map
    assert all(method == "GET" for method, _ in remote.requests)


async def test_permission_preflight_rejects_source_snapshot_changed_during_planning(
    tmp_path, monkeypatch
):
    from discord_ferry.errors import PermissionSafetyError

    config, exports, _ = _permission_preflight_case(tmp_path)
    original = engine_module._collect_roles_to_order

    def changed(config, exports):
        # A valid replacement snapshot, not a malformed mask, changes only source
        # role position. Planning must not combine two evidence generations.
        _permission_preflight_case(tmp_path, ordinary=(("112", (1 << 10) | (1 << 11), 2),))
        return original(config, exports)

    monkeypatch.setattr(engine_module, "_collect_roles_to_order", changed)
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
        async with aiohttp.ClientSession() as session:
            with pytest.raises(PermissionSafetyError) as caught:
                await _permission_preflight_operation()(
                    config, MigrationState(), exports, session, mode="migration"
                )
    assert caught.value.outcome.reason == "unverified"
    assert all(method == "GET" for method, _ in remote.requests)


async def test_permission_preflight_channel_budget_tracks_only_actual_destinations(tmp_path):
    config, exports, _ = _permission_preflight_case(tmp_path, source_ids=("222", "333"))
    config.max_channels = 1
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
        async with aiohttp.ClientSession() as session:
            runtime = await _permission_preflight_operation()(
                config, MigrationState(), exports, session, mode="migration"
            )
    assert dict(runtime.plan.target_layout.planned_channels) == {"222": None}
    assert {c.source_key for c in runtime.plan.channels} == {"222"}
    assert not runtime.ready
    assert all(method == "GET" for method, _ in remote.requests)


async def test_permission_preflight_unindexed_dropped_channel_needs_no_unused_proof(tmp_path):
    config, exports, _ = _permission_preflight_case(
        tmp_path, source_ids=("222", "333"), unsupported_source="333"
    )
    config.max_channels = 1
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
        async with aiohttp.ClientSession() as session:
            runtime = await _permission_preflight_operation()(
                config, MigrationState(), exports, session, mode="migration"
            )
    assert {c.source_key for c in runtime.plan.channels} == {"222"}
    assert not runtime.ready
    assert all(method == "GET" for method, _ in remote.requests)


@pytest.mark.parametrize("mixed", [False, True])
async def test_permission_preflight_budget_never_drops_index_source_obligations(tmp_path, mixed):
    from discord_ferry.errors import PermissionSafetyError

    config, exports, _ = _permission_preflight_case(
        tmp_path, everyone=(1 << 10) | (1 << 11), forum=True, mixed=mixed
    )
    config.max_channels = 2  # One source destination plus its generated index.
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
        async with aiohttp.ClientSession() as session:
            if mixed:
                with pytest.raises(PermissionSafetyError) as caught:
                    await _permission_preflight_operation()(
                        config, MigrationState(), exports, session, mode="migration"
                    )
                assert caught.value.outcome.reason == "unsupported"
            else:
                runtime = await _permission_preflight_operation()(
                    config, MigrationState(), exports, session, mode="migration"
                )
                assert {c.source_key for c in runtime.plan.channels} == {
                    "222",
                    "forum-index-forum-Ideas & help",
                }
                index = next(
                    c for c in runtime.plan.channels if c.source_key.startswith("forum-index-")
                )
                assert index.source_ids == frozenset({"222", "333"})
                assert not runtime.ready
        assert all(method == "GET" for method, _ in remote.requests)


@pytest.mark.parametrize("mixed", [False, True])
async def test_permission_preflight_resumed_index_retains_dropped_source_without_destination(
    tmp_path, mixed
):
    from discord_ferry.errors import PermissionSafetyError

    config, exports, meta = _permission_preflight_case(
        tmp_path, everyone=(1 << 10) | (1 << 11), forum=True, mixed=mixed
    )
    config.resume = True
    config.max_channels = 2
    server_id, role_id, channel_id, index_id = (valid_stoat_id(n) for n in range(29210, 29214))
    group, index_key = "forum-Ideas & help", "forum-index-forum-Ideas & help"
    state = MigrationState(
        stoat_server_id=server_id,
        current_phase="messages",
        role_map={"112": role_id},
        roles_finalized={"112"},
        channel_map={"222": channel_id, index_key: index_id},
        channel_categories={"222": group},
        forum_channel_members={group: ["222"]},
        forum_category_names={group: "Ideas & help"},
    )
    server = {
        "_id": server_id,
        "channels": [channel_id, index_id],
        "default_permissions": meta.server_default_permissions,
        "roles": {
            role_id: {
                "_id": role_id,
                "rank": 0,
                "permissions": {"a": meta.role_permissions["112"].allow, "d": 0},
            }
        },
    }
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
        remote.get(f"{config.stoat_url}/servers/{server_id}", payload=server, repeat=True)
        for target in (channel_id, index_id):
            remote.get(
                f"{config.stoat_url}/channels/{target}",
                payload={"_id": target, "channel_type": "TextChannel", "server": server_id},
                repeat=True,
            )
        async with aiohttp.ClientSession() as session:
            if mixed:
                with pytest.raises(PermissionSafetyError) as caught:
                    await _permission_preflight_operation()(
                        config, state, exports, session, mode="migration"
                    )
                assert caught.value.outcome.reason == "unsupported"
                assert caught.value.outcome.effects == "none_confirmed"
            else:
                runtime = await _permission_preflight_operation()(
                    config, state, exports, session, mode="migration"
                )
                assert {channel.source_key for channel in runtime.plan.channels} == {
                    "222",
                    index_key,
                }
                index = next(c for c in runtime.plan.channels if c.source_key == index_key)
                assert index.source_ids == frozenset({"222", "333"})
                assert set(dict(runtime.plan.target_layout.planned_channels)) == {"222", index_key}
                assert not runtime.ready
    assert set(state.channel_map) == {"222", index_key}
    assert all(method == "GET" for method, _ in remote.requests)


async def test_permission_preflight_budget_projection_matches_existing_channel_owner(
    tmp_path, monkeypatch
):
    from discord_ferry.migrator import structure

    config, exports, meta = _permission_preflight_case(tmp_path, source_ids=("222", "333"))
    config.max_channels = 1
    config.upload_delay = 0
    server_id, role_id, created_id = (valid_stoat_id(n) for n in (29090, 29091, 29092))
    state = MigrationState(
        stoat_server_id=server_id, role_map={"112": role_id}, roles_finalized={"112"}
    )
    server = {
        "_id": server_id,
        "channels": [],
        "default_permissions": 0,
        "roles": {
            role_id: {
                "_id": role_id,
                "rank": 0,
                "permissions": {"a": meta.role_permissions["112"].allow, "d": 0},
            }
        },
    }
    create = AsyncMock(return_value={"_id": created_id})
    permission_writer = AsyncMock()
    monkeypatch.setattr(structure, "api_create_channel", create)
    # This comparison tests the unchanged selection owner, not permission
    # application. Actual writer/readback integration has its own controls.
    monkeypatch.setattr(structure, "apply_channel_permissions", permission_writer)
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
        remote.get(f"{config.stoat_url}/servers/{server_id}", payload=server, repeat=True)
        async with aiohttp.ClientSession() as session:
            runtime = await _permission_preflight_operation()(
                config, state, exports, session, mode="migration"
            )
            state.permission_runtime = runtime
            config.session = session
            try:
                await structure.run_channels(config, state, exports, lambda event: None)
            finally:
                config.session = None
    assert create.await_count == permission_writer.await_count == 1
    assert set(state.channel_map) == {"222"}
    assert set(dict(runtime.plan.target_layout.planned_channels)) == set(state.channel_map)
    assert not runtime.ready


@pytest.mark.parametrize("strategy", ["merge", "archive"])
async def test_permission_preflight_does_not_bind_private_thread_info_to_public_parent(
    tmp_path, strategy
):
    from discord_ferry.errors import PermissionSafetyError

    config, exports, _ = _permission_preflight_case(
        tmp_path, source_ids=("222", "333"), everyone=(1 << 10) | (1 << 11), mixed=True
    )
    config.thread_strategy = strategy
    exports[1].is_thread = True
    exports[1].parent_channel_name = exports[0].channel.name
    # An ambiguous legacy thread label cannot redirect an independently proved
    # private source into a public parent without a combined-source binding.
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
        async with aiohttp.ClientSession() as session:
            with pytest.raises(PermissionSafetyError) as caught:
                await _permission_preflight_operation()(
                    config, MigrationState(), exports, session, mode="migration"
                )
    assert caught.value.outcome.reason == "unverified"
    assert caught.value.outcome.stage == "preflight"
    assert all(method == "GET" for method, _ in remote.requests)


async def test_permission_preflight_requires_missing_carried_index_to_have_a_creation_owner(
    tmp_path,
):
    from discord_ferry.errors import PermissionSafetyError

    config, exports, meta = _permission_preflight_case(
        tmp_path, source_ids=("222", "333"), everyone=(1 << 10) | (1 << 11)
    )
    exports = [exports[1]]  # A partial export does not recreate the carried forum.
    server_id, role_id, channel_id = (valid_stoat_id(n) for n in (29100, 29101, 29102))
    group = "forum-Ideas & help"
    state = MigrationState(
        stoat_server_id=server_id,
        role_map={"112": role_id},
        roles_finalized={"112"},
        channel_map={"222": channel_id},
        channel_categories={"222": group},
        forum_channel_members={group: ["222"]},
        forum_category_names={group: "Ideas & help"},
    )
    server = {
        "_id": server_id,
        "channels": [channel_id],
        "default_permissions": meta.server_default_permissions,
        "roles": {
            role_id: {
                "_id": role_id,
                "rank": 0,
                "permissions": {"a": meta.role_permissions["112"].allow, "d": 0},
            }
        },
    }
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
        remote.get(f"{config.stoat_url}/servers/{server_id}", payload=server, repeat=True)
        remote.get(
            f"{config.stoat_url}/channels/{channel_id}",
            payload={"_id": channel_id, "channel_type": "TextChannel", "server": server_id},
            repeat=True,
        )
        async with aiohttp.ClientSession() as session:
            with pytest.raises(PermissionSafetyError) as caught:
                await _permission_preflight_operation()(
                    config, state, exports, session, mode="migration"
                )
    assert caught.value.outcome.reason == "unverified"
    assert not any(key.startswith("forum-index-") for key in state.channel_map)
    assert all(method == "GET" for method, _ in remote.requests)


async def test_permission_preflight_root_timeout_is_unverified_without_fallback_authority(tmp_path):
    from discord_ferry.errors import PermissionSafetyError

    config, exports, _ = _permission_preflight_case(tmp_path)
    with patch(
        "discord_ferry.core.engine.api_fetch_root", new=AsyncMock(side_effect=TimeoutError())
    ):
        async with aiohttp.ClientSession() as session:
            with pytest.raises(PermissionSafetyError) as caught:
                await _permission_preflight_operation()(
                    config, MigrationState(), exports, session, mode="migration"
                )
    assert caught.value.outcome.reason == "unverified"
    assert caught.value.outcome.stage == "preflight"
    assert caught.value.outcome.effects == "none_confirmed"


async def test_permission_preflight_task_cancel_clears_session_before_any_lock(tmp_path):
    config, exports, _ = _permission_preflight_case(tmp_path)
    cancellation = asyncio.CancelledError()
    lock = AsyncMock(return_value=False)
    connect = AsyncMock()
    with (
        patch("discord_ferry.core.engine.parse_export_directory", return_value=exports),
        patch("discord_ferry.core.engine.api_fetch_root", new=AsyncMock(side_effect=cancellation)),
        patch("discord_ferry.core.engine._acquire_migration_lock", new=lock),
        pytest.raises(asyncio.CancelledError) as caught,
    ):
        await run_migration(
            config, lambda event: None, phase_overrides={**_NOOP_OVERRIDES, "connect": connect}
        )
    assert caught.value is cancellation
    assert config.session is None
    lock.assert_not_awaited()
    connect.assert_not_awaited()


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_delivery_namespace_exists_before_first_engine_phase(tmp_path: Path) -> None:
    async def check_namespace(
        config: FerryConfig, state: MigrationState, exports: list, emit: EventCallback
    ) -> None:
        assert state.delivery_namespace, "Namespace must be saved before message-capable phases"
        assert load_state(config.output_dir).delivery_namespace == state.delivery_namespace

    overrides = {**_NOOP_OVERRIDES, "connect": check_namespace}
    with patch("discord_ferry.core.engine._initialize_upload_limits", new_callable=AsyncMock):
        await run_migration(_make_config(tmp_path), lambda event: None, phase_overrides=overrides)


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_delivery_incremental_carries_identity_and_pending_followups(tmp_path: Path) -> None:
    from discord_ferry import state as state_module
    from tests.stoat_ids import stoat_id

    initialize = getattr(state_module, "ensure_delivery_namespace", None)
    assert callable(initialize), "Incremental recovery must retain delivery identity"
    prior = MigrationState()
    initialize(prior, tmp_path, "https://api.test")
    namespace = prior.delivery_namespace
    prior.delivery_bookkeeping["c" * 64] = stoat_id(9)
    prior.pending_delivery_replacements["d" * 64] = "e" * 32
    prior.pending_pins = [(stoat_id(7), stoat_id(9))]
    prior.pending_reactions = [
        {"channel_id": stoat_id(7), "message_id": stoat_id(9), "emoji": "👍"}
    ]
    state_module.save_state(prior, tmp_path)

    async def check_carry(
        config: FerryConfig, state: MigrationState, exports: list, emit: EventCallback
    ) -> None:
        assert state.delivery_namespace == namespace
        assert state.delivery_bookkeeping == {"c" * 64: stoat_id(9)}
        assert state.pending_delivery_replacements == {"d" * 64: "e" * 32}
        assert state.pending_pins == prior.pending_pins
        assert state.pending_reactions == prior.pending_reactions

    overrides = {**_NOOP_OVERRIDES, "connect": check_carry}
    with patch("discord_ferry.core.engine._initialize_upload_limits", new_callable=AsyncMock):
        await run_migration(
            _make_config(tmp_path, incremental=True), lambda event: None, phase_overrides=overrides
        )


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_validates_exports(tmp_path: Path, proxy_env: Any) -> None:
    """Engine parses exports and emits validate events.

    Wrapped in proxy_env() with no arguments: an ambient proxy variable on the
    developer's machine (set by a corp VPN, Docker Desktop, etc.) makes
    format_proxy_notices() append a preflight entry to state.warnings with no
    matching validate-phase warning event, which would otherwise make this
    assertion fail off CI while passing on a clean runner.
    """
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    with proxy_env():
        state = await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)
    validate_events = [e for e in events if e.phase == "validate"]
    assert any(e.status == "started" for e in validate_events)
    assert any(e.status == "completed" for e in validate_events)
    # Validation warnings should be stored in state for the report
    warning_events = [e for e in validate_events if e.status == "warning"]
    assert len(state.warnings) == len(warning_events)
    # Author names should be populated from the fixture exports
    assert len(state.author_names) > 0


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_rendered_markdown_warning_does_not_gate_the_migration(tmp_path: Path) -> None:
    """The GUI blocked on this warning and the engine never did, which is the
    real defect in #143. Pin the engine side so nobody closes the gap from the
    wrong end.

    Filters state.warnings by type rather than by length or position: the
    proxy_env note on test_run_migration_validates_exports records that an
    ambient proxy variable adds an unrelated preflight entry.

    The observable is state.current_phase (state.py:102, set at engine.py:690
    and again at :525 once the phase loop returns). state.completed_phases does
    not exist. An engine that stopped at the warning would leave it "".

    Killing: a gate added to the engine after engine.py:401, or one added to
    validate_export that raises instead of returning a warning row."""
    export_dir = tmp_path / "exports"
    export_dir.mkdir()
    shutil.copy(FIXTURES_DIR / "markdown_rendered.json", export_dir / "rendered.json")

    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, export_dir=export_dir)
    state = await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)

    types = [w.get("type") for w in state.warnings]
    assert "rendered_markdown" in types
    # The run reached the phase loop and came out the far side.
    assert state.current_phase != ""
    assert any(e.phase == "connect" and e.status == "started" for e in events)


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_emits_phase_events(tmp_path: Path) -> None:
    """Engine emits started/completed for each injected phase."""
    events: list[MigrationEvent] = []
    called: list[str] = []

    async def mock_phase(
        config: FerryConfig,
        state: MigrationState,
        exports: list,
        emit: EventCallback,
    ) -> None:
        called.append("connect")

    config = _make_config(tmp_path)
    overrides = {**_NOOP_OVERRIDES, "connect": mock_phase}
    await run_migration(config, events.append, phase_overrides=overrides)
    assert "connect" in called
    connect_events = [e for e in events if e.phase == "connect"]
    assert any(e.status == "started" for e in connect_events)
    assert any(e.status == "completed" for e in connect_events)


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_phases_called_in_order(tmp_path: Path) -> None:
    """Mock phases are called in the correct order."""
    call_order: list[str] = []

    def make_phase(name: str):
        async def fn(
            config: FerryConfig,
            state: MigrationState,
            exports: list,
            emit: EventCallback,
        ) -> None:
            call_order.append(name)

        return fn

    phase_names = ["connect", "server", "roles", "categories", "channels"]
    overrides = {name: make_phase(name) for name in phase_names}

    config = _make_config(tmp_path)
    await run_migration(config, lambda e: None, phase_overrides=overrides)
    assert call_order == phase_names


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_skip_messages(tmp_path: Path) -> None:
    """skip_messages config flag skips the messages phase."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, skip_messages=True)
    await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)
    msg_events = [e for e in events if e.phase == "messages"]
    assert any(e.status == "skipped" for e in msg_events)


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_skip_emoji(tmp_path: Path) -> None:
    """skip_emoji config flag skips the emoji phase."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, skip_emoji=True)
    await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)
    emoji_events = [e for e in events if e.phase == "emoji"]
    assert any(e.status == "skipped" for e in emoji_events)


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_skip_reactions(tmp_path: Path) -> None:
    """skip_reactions config flag skips the reactions phase."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, skip_reactions=True)
    await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)
    reaction_events = [e for e in events if e.phase == "reactions"]
    assert any(e.status == "skipped" for e in reaction_events)


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_saves_state(tmp_path: Path) -> None:
    """State file exists after migration completes."""
    config = _make_config(tmp_path)
    await run_migration(config, lambda e: None, phase_overrides=_NOOP_OVERRIDES)
    assert (tmp_path / "state.json").exists()


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_resume_skips_completed(tmp_path: Path) -> None:
    """On resume, phases before current_phase are skipped."""
    from discord_ferry.state import save_state

    # Save state with current_phase = "channels"
    prior_state = MigrationState(current_phase="channels", started_at="2024-01-01T00:00:00+00:00")
    save_state(prior_state, tmp_path)

    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, resume=True)
    await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)

    # connect, server, roles, categories should all be skipped
    for phase in ["connect", "server", "roles", "categories"]:
        phase_events = [e for e in events if e.phase == phase]
        assert any(e.status == "skipped" for e in phase_events), f"{phase} should be skipped"


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_resume_after_validate_does_not_crash(tmp_path: Path) -> None:
    """Resume must not crash when current_phase is a terminal value outside PHASE_ORDER.

    Regression: run_migration persists current_phase="validate_migration" when
    validate_after is set and a stoat_server_id exists. A later --resume then called
    PHASE_ORDER.index("validate_migration") -> ValueError before any phase ran. A
    terminal phase means the whole pipeline already completed, so every runnable phase
    should be skipped rather than crashing.
    """
    from discord_ferry.state import save_state

    prior_state = MigrationState(
        current_phase="validate_migration", started_at="2024-01-01T00:00:00+00:00"
    )
    save_state(prior_state, tmp_path)

    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, resume=True)
    # Must not raise ValueError("'validate_migration' is not in list").
    await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)

    # Terminal current_phase => all runnable pipeline phases are already complete.
    for phase in ["connect", "server", "roles", "categories", "channels", "messages"]:
        phase_events = [e for e in events if e.phase == phase]
        assert any(e.status == "skipped" for e in phase_events), f"{phase} should be skipped"


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_phase_error(tmp_path: Path) -> None:
    """Engine catches phase exceptions and raises MigrationError."""
    from discord_ferry.errors import MigrationError

    async def failing_phase(
        config: FerryConfig,
        state: MigrationState,
        exports: list,
        emit: EventCallback,
    ) -> None:
        raise RuntimeError("Something broke")

    config = _make_config(tmp_path)
    overrides = {**_NOOP_OVERRIDES, "connect": failing_phase}
    with pytest.raises(MigrationError, match="connect"):
        await run_migration(config, lambda e: None, phase_overrides=overrides)


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_phase_error_recorded_in_state(tmp_path: Path) -> None:
    """Phase errors are recorded in state.errors before raising."""
    from discord_ferry.errors import MigrationError

    captured_state: list[MigrationState] = []

    async def failing_phase(
        config: FerryConfig,
        state: MigrationState,
        exports: list,
        emit: EventCallback,
    ) -> None:
        captured_state.append(state)
        raise RuntimeError("boom")

    config = _make_config(tmp_path)
    overrides = {**_NOOP_OVERRIDES, "connect": failing_phase}
    with pytest.raises(MigrationError):
        await run_migration(config, lambda e: None, phase_overrides=overrides)

    assert len(captured_state) == 1
    state = captured_state[0]
    assert any(e["phase"] == "connect" for e in state.errors)


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_builds_author_names(tmp_path: Path) -> None:
    """Author names are populated from export data, preferring nickname."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)
    # simple_channel.json has alice (id 400000000000000001) with nickname "Alice"
    assert "400000000000000001" in state.author_names
    assert state.author_names["400000000000000001"] == "Alice"


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_report_generated(tmp_path: Path) -> None:
    """Report file exists after migration."""
    config = _make_config(tmp_path)
    await run_migration(config, lambda e: None, phase_overrides=_NOOP_OVERRIDES)
    assert (tmp_path / "migration_report.json").exists()


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_report_events_emitted(tmp_path: Path) -> None:
    """Engine emits started and completed events for the report phase."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)
    report_events = [e for e in events if e.phase == "report"]
    assert any(e.status == "started" for e in report_events)
    assert any(e.status == "completed" for e in report_events)


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_returns_migration_state(tmp_path: Path) -> None:
    """run_migration returns a MigrationState instance."""
    config = _make_config(tmp_path)
    result = await run_migration(config, lambda e: None, phase_overrides=_NOOP_OVERRIDES)
    assert isinstance(result, MigrationState)


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_creates_output_dir(tmp_path: Path) -> None:
    """Engine creates the output directory if it doesn't exist."""
    nested_output = tmp_path / "deep" / "nested" / "output"
    config = _make_config(tmp_path, output_dir=nested_output)
    await run_migration(config, lambda e: None, phase_overrides=_NOOP_OVERRIDES)
    assert nested_output.exists()


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_state_has_timestamps(tmp_path: Path) -> None:
    """Completed state has non-empty started_at and completed_at."""
    config = _make_config(tmp_path)
    state = await run_migration(config, lambda e: None, phase_overrides=_NOOP_OVERRIDES)
    assert state.started_at != ""
    assert state.completed_at != ""


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_unimplemented_phases_skipped(tmp_path: Path) -> None:
    """Phases without implementations emit a 'Not yet implemented' skipped event."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)
    skipped_events = [
        e for e in events if e.status == "skipped" and "Not yet implemented" in e.message
    ]
    skipped_phases = {e.phase for e in skipped_events}
    # Phases with overrides or defaults run normally; only truly unimplemented ones are skipped
    implemented_phases = set(_NOOP_OVERRIDES.keys())
    runnable = [p for p in PHASE_ORDER if p not in ("export", "validate", "report")]
    for phase in runnable:
        if phase in implemented_phases:
            continue
        assert phase in skipped_phases, f"{phase} should be skipped when unimplemented"


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_validate_total_in_event(tmp_path: Path) -> None:
    """The validate completed event carries the total message count."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)
    completed = next((e for e in events if e.phase == "validate" and e.status == "completed"), None)
    assert completed is not None
    assert completed.total > 0


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_sets_source_messages_total(tmp_path: Path) -> None:
    """source_messages_total is set from the parsed exports on a fresh run."""
    from discord_ferry.parser.dce_parser import parse_export_directory

    config = _make_config(tmp_path)
    expected = sum(
        e.message_count for e in parse_export_directory(config.export_dir, metadata_only=True)
    )
    state = await run_migration(config, lambda e: None, phase_overrides=_NOOP_OVERRIDES)
    assert expected > 0
    assert state.source_messages_total == expected


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_resume_repopulates_source_messages_total(tmp_path: Path) -> None:
    """A resume run re-derives source_messages_total even though MESSAGES is skipped."""
    from discord_ferry.state import load_state, save_state

    prior = MigrationState()
    prior.current_phase = "report"
    prior.source_messages_total = 0  # legacy/never-set
    save_state(prior, tmp_path)

    config = _make_config(tmp_path, resume=True)
    state = await run_migration(config, lambda e: None, phase_overrides=_NOOP_OVERRIDES)
    assert state.source_messages_total > 0
    _ = load_state  # silence unused import if not needed


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_source_messages_total_post_filter(tmp_path: Path) -> None:
    """source_messages_total reflects only exports that survive the thread filter (R1 guard).

    Fixtures have two thread exports (msg_count=1 and msg_count=2) and four non-thread
    exports. Setting min_thread_messages=5 filters both threads, so the post-filter total
    must be strictly less than the unfiltered total.
    """
    from discord_ferry.parser.dce_parser import parse_export_directory

    all_exports = parse_export_directory(FIXTURES_DIR, metadata_only=True)
    unfiltered_total = sum(e.message_count for e in all_exports)
    # min_thread_messages=5 filters threads with msg_count < 5 (both thread fixtures)
    post_filter_total = sum(
        e.message_count for e in all_exports if not (e.is_thread and e.message_count < 5)
    )
    assert post_filter_total < unfiltered_total, "fixture sanity: filter must actually remove msgs"

    config = _make_config(tmp_path, min_thread_messages=5)
    state = await run_migration(config, lambda e: None, phase_overrides=_NOOP_OVERRIDES)
    assert state.source_messages_total == post_filter_total


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_default_connect_phase(tmp_path: Path) -> None:
    """Connect phase runs by default when no override is provided (uses _DEFAULT_PHASES)."""
    from aioresponses import aioresponses

    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)

    # Override structure phases with noops so only connect uses _DEFAULT_PHASES
    structure_noops: dict[str, PhaseFunction] = {
        "server": _noop_phase,
        "roles": _noop_phase,
        "categories": _noop_phase,
        "channels": _noop_phase,
    }

    with aioresponses() as m:
        m.get(
            f"{config.stoat_url}/",
            payload={
                "stoat": "0.8.5",
                "features": {"autumn": {"enabled": True, "url": "https://autumn.test"}},
            },
            repeat=True,
        )
        m.get(
            f"{config.stoat_url}/users/@me",
            payload={"_id": "user123", "username": "ferry"},
        )
        state = await run_migration(config, events.append, phase_overrides=structure_noops)

    assert state.autumn_url == "https://autumn.test"
    connect_events = [e for e in events if e.phase == "connect"]
    assert any(e.status == "started" for e in connect_events)
    assert any(e.status == "completed" for e in connect_events)


async def test_export_phase_in_phase_order() -> None:
    """PHASE_ORDER starts with 'export'."""
    assert PHASE_ORDER[0] == "export"


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_export_skipped_in_offline_mode(tmp_path: Path) -> None:
    """When skip_export is True, the export phase is skipped."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, skip_export=True)
    await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)
    export_events = [e for e in events if e.phase == "export"]
    assert any(e.status == "skipped" for e in export_events)


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_export_does_not_probe_for_external_dotnet(tmp_path: Path) -> None:
    """The self-contained DCE archive runs without an external runtime gate."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, skip_export=False, discord_token="discord-token")

    with (
        patch("discord_ferry.core.engine.validate_discord_token", new=AsyncMock()),
        patch(
            "discord_ferry.exporter.detect_dotnet",
            side_effect=AssertionError("runtime probe must not run"),
        ),
        patch("discord_ferry.core.engine.get_dce_path", return_value=tmp_path / "dce"),
        patch("discord_ferry.core.engine.run_dce_export", new=AsyncMock()) as run_dce,
    ):
        await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)

    run_dce.assert_awaited_once()
    assert any(event.phase == "export" and event.status == "completed" for event in events)


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_partial_dce_failure_is_recorded_in_migration_report(
    tmp_path: Path, proxy_env: Any
) -> None:
    """A DCE partial failure must reach both the user event stream and report."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, skip_export=False, discord_token="discord-token")

    async def emit_partial_failure(
        _config: FerryConfig, _dce_path: Path, emit: EventCallback
    ) -> Path:
        emit(
            MigrationEvent(
                phase="export",
                status="error",
                message=(
                    "DCE failed to export Discord Ferry Test / restricted: "
                    "forbidden (discord-token)."
                ),
                channel_name="Discord Ferry Test / restricted",
                detail={"dce_channel_failure": True},
            )
        )
        return _config.export_dir

    with (
        proxy_env(),
        patch("discord_ferry.core.engine.validate_discord_token", new=AsyncMock()),
        patch("discord_ferry.core.engine.get_dce_path", return_value=tmp_path / "dce"),
        patch("discord_ferry.core.engine.run_dce_export", new=emit_partial_failure),
    ):
        state = await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)

    warnings = [warning for warning in state.warnings if warning["type"] == "dce_channel_failed"]
    assert len(warnings) == 1
    warning = warnings[0]
    assert warning["phase"] == "export"
    assert warning["channel_name"] == "Discord Ferry Test / restricted"
    assert "forbidden" in warning["message"]
    assert "discord-token" not in warning["message"]
    assert "****" in warning["message"]
    report = json.loads((tmp_path / "migration_report.json").read_text())
    assert report["warnings"] == state.warnings
    assert "discord-token" not in json.dumps(report)
    assert any(event.status == "error" and "restricted" in event.message for event in events)


_DISCORD_API = "https://discord.com/api/v10"

_MOCK_ROLES = [
    {
        "id": "111111111111111111",  # @everyone role (id == guild_id)
        "name": "@everyone",
        "permissions": "1024",
        "position": 0,
        "color": 0,
        "hoist": False,
        "managed": False,
    },
    {
        "id": "222222222222222222",
        "name": "Moderator",
        "permissions": "2048",
        "position": 1,
        "color": 0xFF0000,
        "hoist": True,
        "managed": False,
    },
]

_MOCK_CHANNELS = [
    {
        "id": "333333333333333333",
        "name": "general",
        "type": 0,
        "nsfw": False,
        "permission_overwrites": [],
    },
    {
        "id": "444444444444444444",
        "name": "nsfw-channel",
        "type": 0,
        "nsfw": True,
        "permission_overwrites": [
            {"id": "222222222222222222", "type": 0, "allow": "0", "deny": "1024"},
        ],
    },
]

_GUILD_ID = "111111111111111111"


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_discord_metadata_fetched_when_token_provided(tmp_path: Path) -> None:
    """When discord_token and discord_server_id are set, metadata is fetched and saved."""
    from aioresponses import aioresponses

    events: list[MigrationEvent] = []
    config = _make_config(
        tmp_path,
        discord_token="test-discord-token",
        discord_server_id=_GUILD_ID,
    )

    with aioresponses() as m:
        m.get(
            f"{_DISCORD_API}/guilds/{_GUILD_ID}",
            payload={"id": _GUILD_ID, "name": "Test", "banner": None},
        )
        m.get(
            f"{_DISCORD_API}/guilds/{_GUILD_ID}/roles",
            payload=_MOCK_ROLES,
        )
        m.get(
            f"{_DISCORD_API}/guilds/{_GUILD_ID}/channels",
            payload=_MOCK_CHANNELS,
        )
        await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)

    assert (tmp_path / "discord_metadata.json").exists()
    export_events = [e for e in events if e.phase == "export"]
    assert any("metadata" in e.message.lower() for e in export_events if e.status == "progress")


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_discord_metadata_skipped_when_no_token(tmp_path: Path) -> None:
    """When discord_token is not set, no Discord API calls are made."""
    from aioresponses import aioresponses

    events: list[MigrationEvent] = []
    # _make_config defaults have no discord_token
    config = _make_config(tmp_path)

    with aioresponses() as m:
        await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)
        request_urls = [str(url) for _, url in m.requests]
        assert request_urls.count(f"{config.stoat_url}/") == 1
        assert not [url for url in request_urls if url.startswith(_DISCORD_API)]

    assert not (tmp_path / "discord_metadata.json").exists()
    export_events = [e for e in events if e.phase == "export"]
    assert any("No Discord token" in e.message for e in export_events if e.status == "warning")


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_discord_metadata_cached_on_resume(tmp_path: Path) -> None:
    """On resume with existing metadata, no Discord API calls are made."""
    from aioresponses import aioresponses

    from discord_ferry.discord.metadata import (
        ChannelMeta,
        DiscordMetadata,
        PermissionPair,
        save_discord_metadata,
    )
    from discord_ferry.state import save_state

    # Pre-create state.json (required for resume=True) and metadata file
    prior_state = MigrationState(started_at="2024-01-01T00:00:00+00:00")
    save_state(prior_state, tmp_path)

    existing_meta = DiscordMetadata(
        guild_id=_GUILD_ID,
        fetched_at="2024-01-01T00:00:00+00:00",
        server_default_permissions=1024,
        role_permissions={"222222222222222222": PermissionPair(allow=2048, deny=0)},
        channel_metadata={"333333333333333333": ChannelMeta(nsfw=False, position=0)},
    )
    save_discord_metadata(existing_meta, tmp_path)

    events: list[MigrationEvent] = []
    config = _make_config(
        tmp_path,
        discord_token="test-discord-token",
        discord_server_id=_GUILD_ID,
        resume=True,
    )

    with aioresponses() as m:
        await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)
        request_urls = [str(url) for _, url in m.requests]
        assert request_urls.count(f"{config.stoat_url}/") == 1
        assert not [url for url in request_urls if url.startswith(_DISCORD_API)]

    export_events = [e for e in events if e.phase == "export"]
    assert any("cached" in e.message.lower() for e in export_events if e.status == "progress")
    saved = json.loads((tmp_path / "discord_metadata.json").read_text(encoding="utf-8"))
    assert saved["channel_metadata"]["333333333333333333"]["position"] == 0


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_resume_reuses_guild_emoji_catalog_without_source_requests(tmp_path: Path) -> None:
    from discord_ferry.discord.metadata import (
        DiscordMetadata,
        GuildEmojiMeta,
        save_discord_metadata,
    )
    from discord_ferry.state import save_state

    export_dir = tmp_path / "exports"
    export_dir.mkdir()
    export = json.loads((FIXTURES_DIR / "simple_channel.json").read_text())
    export["messages"] = []
    export["messageCount"] = 0
    (export_dir / "channel.json").write_text(json.dumps(export))
    emoji_id = "444444444444444444"
    prior = MigrationState(started_at="2024-01-01T00:00:00+00:00")
    prior.emoji_map[emoji_id] = "existing-emoji"
    save_state(prior, tmp_path)
    save_discord_metadata(
        DiscordMetadata(
            _GUILD_ID,
            "2024-01-01T00:00:00+00:00",
            1024,
            {},
            {},
            guild_emojis=(GuildEmojiMeta(emoji_id, "cached-catalog", False, True),),
        ),
        tmp_path,
    )
    config = _make_config(
        tmp_path,
        export_dir=export_dir,
        discord_token="test-discord-token",
        discord_server_id=_GUILD_ID,
        resume=True,
    )
    events: list[MigrationEvent] = []
    overrides = {name: phase for name, phase in _NOOP_OVERRIDES.items() if name != "emoji"}
    with aioresponses() as mocked:
        state = await run_migration(config, events.append, phase_overrides=overrides)
        request_urls = [str(url) for _, url in mocked.requests]
    assert not any(url.startswith(_DISCORD_API) for url in request_urls)
    assert not any(url.startswith("https://cdn.discordapp.com/") for url in request_urls)
    assert all(url == f"{config.stoat_url}/" for url in request_urls)
    assert state.emoji_map == {emoji_id: "existing-emoji"}
    assert any(
        event.phase == "emoji" and "Skipping :cached-catalog: (already migrated)" in event.message
        for event in events
    )
    saved = json.loads((tmp_path / "discord_metadata.json").read_text())
    assert saved["guild_emojis"][0]["id"] == emoji_id


# Fixture guild ids: simple_channel.json and friends are 111111111111111111, the
# "Discord Ferry Test" exports are 1505988963628879902. This one is in neither.
_OTHER_GUILD_ID = "999999999999999999"


def _write_resume_cache(tmp_path: Path, guild_id: str, /, **overrides: Any) -> None:
    """A resumable output dir: state.json plus a cached discord_metadata.json."""
    from discord_ferry.discord.metadata import DiscordMetadata, save_discord_metadata
    from discord_ferry.state import save_state

    save_state(MigrationState(started_at="2024-01-01T00:00:00+00:00"), tmp_path)
    fields: dict[str, Any] = {
        "guild_id": guild_id,
        "fetched_at": "2024-01-01T00:00:00+00:00",
        "server_default_permissions": 1024,
        "role_permissions": {},
        "channel_metadata": {},
    }
    fields.update(overrides)
    save_discord_metadata(DiscordMetadata(**fields), tmp_path)


def _cached_events(events: list[MigrationEvent]) -> list[MigrationEvent]:
    return [e for e in events if e.message == "Using cached Discord metadata (resume)"]


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_resume_uses_cached_metadata_for_this_export(tmp_path: Path) -> None:
    """The cache is announced and no Discord metadata is fetched."""
    from aioresponses import aioresponses

    _write_resume_cache(tmp_path, _GUILD_ID)
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, discord_token="t", discord_server_id=_GUILD_ID, resume=True)
    with aioresponses() as m:
        await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)
        request_urls = [str(url) for _, url in m.requests]
        assert request_urls.count(f"{config.stoat_url}/") == 1
        assert not [url for url in request_urls if url.startswith(_DISCORD_API)]
    assert len(_cached_events(events)) == 1


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_resume_without_a_token_still_accepts_a_matching_cache(tmp_path: Path) -> None:
    _write_resume_cache(tmp_path, _GUILD_ID)
    config = _make_config(tmp_path, discord_token=None, discord_server_id=None, resume=True)
    await run_migration(config, [].append, phase_overrides=_NOOP_OVERRIDES)


async def test_resume_rejects_a_cache_from_a_different_guild_than_the_export(
    tmp_path: Path,
) -> None:
    """The configured server matches the cache, but the export is another guild."""
    from aioresponses import aioresponses

    _write_resume_cache(tmp_path, _OTHER_GUILD_ID)
    config = _make_config(
        tmp_path, discord_token="t", discord_server_id=_OTHER_GUILD_ID, resume=True
    )
    with aioresponses() as m:
        with pytest.raises(MigrationError, match="belongs to Discord server 999999999999999999"):
            await run_migration(config, [].append, phase_overrides=_NOOP_OVERRIDES)
        assert len(m.requests) == 0


async def test_resume_rejects_a_cache_from_a_different_guild_than_the_configured_one(
    tmp_path: Path,
) -> None:
    """Rejected before the cache is announced or used."""
    _write_resume_cache(tmp_path, _GUILD_ID)
    events: list[MigrationEvent] = []
    config = _make_config(
        tmp_path, discord_token="t", discord_server_id=_OTHER_GUILD_ID, resume=True
    )
    with pytest.raises(MigrationError, match="configured server is 999999999999999999"):
        await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)
    assert _cached_events(events) == []


async def test_resume_rejects_a_mismatched_cache_even_without_a_token(tmp_path: Path) -> None:
    """Structure still reads the file with no token, so the check cannot need one."""
    _write_resume_cache(tmp_path, _OTHER_GUILD_ID)
    config = _make_config(tmp_path, discord_token=None, discord_server_id=None, resume=True)
    with pytest.raises(MigrationError, match="belongs to Discord server"):
        await run_migration(config, [].append, phase_overrides=_NOOP_OVERRIDES)


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("guild_id", "not-a-guild", "not a Discord id"),
        ("server_default_permissions", True, "non-negative whole number"),
        ("server_default_permissions", -1, "non-negative whole number"),
    ],
    ids=["malformed-guild-id", "bool-permission", "negative-permission"],
)
async def test_resume_rejects_malformed_cached_metadata(
    tmp_path: Path, field: str, value: object, expected: str
) -> None:
    _write_resume_cache(tmp_path, _GUILD_ID, **{field: value})
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, discord_token="t", discord_server_id=None, resume=True)
    with pytest.raises(MigrationError, match=expected):
        await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)
    assert _cached_events(events) == []


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_a_fresh_run_replaces_an_invalid_cache_instead_of_rejecting_it(
    tmp_path: Path,
) -> None:
    """Only a resume reuses the file, so an unusable one must not block a fresh fetch."""
    from aioresponses import aioresponses

    from discord_ferry.discord.metadata import load_discord_metadata_for_resume

    _write_resume_cache(tmp_path, "not-a-guild", server_default_permissions=-1)
    config = _make_config(tmp_path, discord_token="t", discord_server_id=_GUILD_ID)
    with aioresponses() as m:
        m.get(f"{_DISCORD_API}/guilds/{_GUILD_ID}", payload={"id": _GUILD_ID})
        m.get(f"{_DISCORD_API}/guilds/{_GUILD_ID}/roles", payload=_MOCK_ROLES)
        m.get(f"{_DISCORD_API}/guilds/{_GUILD_ID}/channels", payload=_MOCK_CHANNELS)
        await run_migration(config, [].append, phase_overrides=_NOOP_OVERRIDES)
    refreshed = load_discord_metadata_for_resume(tmp_path)
    assert refreshed is not None
    assert refreshed.guild_id == _GUILD_ID


def _warnings_of(state: MigrationState, kind: str) -> list[dict[str, str]]:
    return [w for w in state.warnings if w.get("type") == kind]


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_a_fresh_run_without_a_token_ignores_another_guilds_cache(tmp_path: Path) -> None:
    """The stale file is never applied, and one warning names it."""
    _write_resume_cache(tmp_path, _OTHER_GUILD_ID)
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, discord_token=None, discord_server_id=None)
    state = await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)

    ignored = _warnings_of(state, "discord_metadata_ignored")
    assert len(ignored) == 1
    assert ignored[0]["phase"] == "export"
    assert "discord_metadata.json" in ignored[0]["message"]
    assert _OTHER_GUILD_ID in ignored[0]["message"]
    assert sum(1 for e in events if e.status == "warning" and "Ignoring cached" in e.message) == 1


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_a_fresh_run_survives_a_corrupt_cache_in_the_review_step(tmp_path: Path) -> None:
    """The review step used to read the file raw and crash on bad JSON."""
    (tmp_path / "discord_metadata.json").write_text("{not json")
    config = _make_config(tmp_path, discord_token=None, discord_server_id=None)
    state = await run_migration(config, [].append, phase_overrides=_NOOP_OVERRIDES)
    assert len(_warnings_of(state, "discord_metadata_ignored")) == 1


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_a_fresh_run_still_fetches_and_overwrites_the_file_with_a_token(
    tmp_path: Path,
) -> None:
    from aioresponses import aioresponses

    from discord_ferry.discord.metadata import load_discord_metadata

    _write_resume_cache(tmp_path, _OTHER_GUILD_ID)
    config = _make_config(tmp_path, discord_token="t", discord_server_id=_GUILD_ID)
    with aioresponses() as m:
        m.get(f"{_DISCORD_API}/guilds/{_GUILD_ID}", payload={"id": _GUILD_ID})
        m.get(f"{_DISCORD_API}/guilds/{_GUILD_ID}/roles", payload=_MOCK_ROLES)
        m.get(f"{_DISCORD_API}/guilds/{_GUILD_ID}/channels", payload=_MOCK_CHANNELS)
        state = await run_migration(config, [].append, phase_overrides=_NOOP_OVERRIDES)
    refreshed = load_discord_metadata(tmp_path)
    assert refreshed is not None
    assert refreshed.guild_id == _GUILD_ID
    assert _warnings_of(state, "discord_metadata_ignored") == []


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_unknown_permission_bits_are_reported_once_per_run(tmp_path: Path) -> None:
    from discord_ferry.discord.metadata import PermissionPair

    _write_resume_cache(
        tmp_path,
        _GUILD_ID,
        server_default_permissions=(1 << 22) | (1 << 41),
        role_permissions={"222222222222222222": PermissionPair(allow=1 << 55, deny=1 << 5)},
    )
    config = _make_config(tmp_path, discord_token=None, discord_server_id=None)
    state = await run_migration(config, [].append, phase_overrides=_NOOP_OVERRIDES)
    assert len(_warnings_of(state, "discord_metadata_unknown_bits")) == 1
    assert _warnings_of(state, "discord_metadata_ignored") == []


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_a_valid_cache_with_only_defined_bits_raises_no_metadata_warning(
    tmp_path: Path,
) -> None:
    _write_resume_cache(tmp_path, _GUILD_ID, server_default_permissions=1 << 22)
    config = _make_config(tmp_path, discord_token=None, discord_server_id=None)
    state = await run_migration(config, [].append, phase_overrides=_NOOP_OVERRIDES)
    assert [w for w in state.warnings if w.get("type", "").startswith("discord_metadata")] == []


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_no_discord_token_emits_warning(tmp_path: Path) -> None:
    """When discord_token is absent, engine emits status='warning' about permissions."""
    config = _make_config(tmp_path, discord_token=None, discord_server_id=None)
    events: list[MigrationEvent] = []
    await run_migration(config, events.append, _NOOP_OVERRIDES)

    assert [
        (e.phase, e.status, e.message)
        for e in events
        if e.phase == "export" and e.status == "warning"
    ] == [
        (
            "export",
            "warning",
            "No Discord token. Ferry uses the permission details saved for this server. "
            "If there are none, a real migration stops before it creates anything on Stoat.",
        )
    ]


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_discord_token_present_no_permission_warning(tmp_path: Path) -> None:
    """When discord_token IS set, no permission warning emitted."""
    from aioresponses import aioresponses

    config = _make_config(
        tmp_path,
        discord_token="fake-token",
        discord_server_id="fake-server",
    )
    events: list[MigrationEvent] = []

    with aioresponses() as m:
        m.get(
            f"{_DISCORD_API}/guilds/fake-server/roles",
            payload=_MOCK_ROLES,
        )
        m.get(
            f"{_DISCORD_API}/guilds/fake-server/channels",
            payload=_MOCK_CHANNELS,
        )
        await run_migration(config, events.append, _NOOP_OVERRIDES)

    warning_events = [
        e
        for e in events
        if e.status == "warning"
        and "permission" in e.message.lower()
        and "private" in e.message.lower()
    ]
    assert len(warning_events) == 0, "Should not warn about permissions when token is present"


def test_emoji_phase_before_messages() -> None:
    """Emoji phase must run before messages for content transforms."""
    assert PHASE_ORDER.index("emoji") < PHASE_ORDER.index("messages")


def test_avatars_phase_in_phase_order() -> None:
    """Avatars phase positioned between emoji and messages."""
    assert "avatars" in PHASE_ORDER
    assert PHASE_ORDER.index("emoji") < PHASE_ORDER.index("avatars")
    assert PHASE_ORDER.index("avatars") < PHASE_ORDER.index("messages")


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_skip_avatars(tmp_path: Path) -> None:
    """skip_avatars config flag skips the avatars phase."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, skip_avatars=True)
    await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)
    avatar_events = [e for e in events if e.phase == "avatars"]
    assert any(e.status == "skipped" for e in avatar_events)


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_avatars_phase_runs_when_not_skipped(tmp_path: Path) -> None:
    """Avatars phase runs and emits started/completed events."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)
    avatar_events = [e for e in events if e.phase == "avatars"]
    assert any(e.status == "started" for e in avatar_events)
    assert any(e.status == "completed" for e in avatar_events)


_PICTURE_HASH = "4551a51a7078abcdef0123456789abcd"
_DISCORD_USERS = "https://discord.com/api/v10/users"


def _export_by(*author_ids: str) -> DCEExport:
    """One export holding one message per author, for the real avatars phase."""
    return DCEExport(
        guild=DCEGuild(id="g1", name="Test"),
        channel=DCEChannel(id="c1", type=0, name="general"),
        messages=[
            DCEMessage(
                id=f"m{author_id}",
                type="Default",
                timestamp="2024-01-01T00:00:00Z",
                content="hi",
                author=DCEAuthor(id=author_id, name=f"Author {author_id}"),
            )
            for author_id in author_ids
        ],
    )


def _real_avatars_phase(source: DCEExport) -> PhaseFunction:
    """The real avatars phase, reading this export instead of the engine's fixture exports."""

    async def phase(
        config: FerryConfig, state: MigrationState, exports: list, emit: EventCallback
    ) -> None:
        await run_avatars(config, state, [source], emit)

    return phase


def _looked_up(mock: aioresponses) -> list[str]:
    """Author ids Discord was asked about. The engine also makes its own calls to Stoat."""
    return sorted(
        url.path.rsplit("/", 1)[1] for (_method, url) in mock.requests if url.host == "discord.com"
    )


def _mock_picture_lookups(mock: aioresponses, *author_ids: str) -> None:
    for author_id in author_ids:
        mock.get(
            f"{_DISCORD_USERS}/{author_id}", payload={"id": author_id, "avatar": _PICTURE_HASH}
        )


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_resume_inside_the_avatars_phase_asks_only_for_token_dependent_authors(
    tmp_path: Path,
) -> None:
    """SC-5.2 through the engine: current_phase 'avatars' re-runs the phase."""
    from discord_ferry.state import save_state

    link = f"https://cdn.discordapp.com/avatars/1/{_PICTURE_HASH}.png"
    prior = MigrationState(
        current_phase="avatars",
        started_at="2024-01-01T00:00:00+00:00",
        author_avatar_links={"1": link},
        author_avatar_reasons={"2": "no_picture", "3": "token_rejected", "4": "no_discord_token"},
    )
    save_state(prior, tmp_path)
    config = _make_config(tmp_path, resume=True, discord_token="Bot resume-token")
    overrides = {**_NOOP_OVERRIDES, "avatars": _real_avatars_phase(_export_by("1", "2", "3", "4"))}

    with aioresponses() as mock:
        _mock_picture_lookups(mock, "3", "4")
        state = await run_migration(config, lambda e: None, phase_overrides=overrides)
        asked = _looked_up(mock)

    assert asked == ["3", "4"]
    assert state.author_avatar_links["1"] == link
    assert state.author_avatar_reasons == {"2": "no_picture"}
    assert set(state.author_avatar_links) == {"1", "3", "4"}


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_resume_after_messages_started_does_not_rerun_the_avatars_phase(
    tmp_path: Path,
) -> None:
    """SC-5.3: past the avatars phase, a token-dependent reason stands for the run."""
    from discord_ferry.state import save_state

    prior = MigrationState(
        current_phase="messages",
        started_at="2024-01-01T00:00:00+00:00",
        author_avatar_reasons={"5": "token_rejected"},
    )
    save_state(prior, tmp_path)
    config = _make_config(tmp_path, resume=True, discord_token="Bot working-token")
    events: list[MigrationEvent] = []
    overrides = {**_NOOP_OVERRIDES, "avatars": _real_avatars_phase(_export_by("5"))}

    with aioresponses() as mock:
        _mock_picture_lookups(mock, "5")
        state = await run_migration(config, events.append, phase_overrides=overrides)
        assert _looked_up(mock) == []

    assert any(e.phase == "avatars" and e.status == "skipped" for e in events)
    assert state.author_avatar_reasons == {"5": "token_rejected"}
    assert state.author_avatar_links == {}


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_an_interrupted_avatars_phase_resumes_to_the_same_maps_as_a_clean_run(
    tmp_path: Path,
) -> None:
    """SC-I3: crash before the fourth lookup, resume, and compare with an uninterrupted run."""
    from discord_ferry.discord import client as discord_client
    from discord_ferry.migrator import avatars as avatars_module

    author_ids = ["701", "702", "703", "704", "705"]
    overrides = {**_NOOP_OVERRIDES, "avatars": _real_avatars_phase(_export_by(*author_ids))}
    real_fetch_user = discord_client.fetch_user

    clean_dir = tmp_path / "clean"
    clean_dir.mkdir()
    with aioresponses() as mock:
        _mock_picture_lookups(mock, *author_ids)
        clean = await run_migration(
            _make_config(clean_dir, discord_token="Bot clean-token"),
            lambda e: None,
            phase_overrides=overrides,
        )

    interrupted_dir = tmp_path / "interrupted"
    interrupted_dir.mkdir()
    lookups: list[str] = []
    interrupt = True

    async def fetch_then_crash(session: Any, token: str, user_id: str) -> dict[str, Any]:
        if interrupt and len(lookups) == 3:
            raise RuntimeError("the process died here")
        lookups.append(user_id)
        return await real_fetch_user(session, token, user_id)

    with (
        aioresponses() as mock,
        patch.object(avatars_module, "fetch_user", fetch_then_crash),
    ):
        _mock_picture_lookups(mock, *author_ids[:3])
        with pytest.raises(MigrationError, match="avatars"):
            await run_migration(
                _make_config(interrupted_dir, discord_token="Bot interrupted-token"),
                lambda e: None,
                phase_overrides=overrides,
            )
        assert load_state(interrupted_dir).current_phase == "avatars"
        assert lookups == author_ids[:3]

        interrupt = False
        _mock_picture_lookups(mock, *author_ids[3:])
        resumed = await run_migration(
            _make_config(interrupted_dir, discord_token="Bot interrupted-token", resume=True),
            lambda e: None,
            phase_overrides=overrides,
        )

    assert lookups == author_ids  # five lookups across both runs, none repeated
    assert resumed.author_avatar_links == clean.author_avatar_links
    assert resumed.author_avatar_reasons == clean.author_avatar_reasons
    assert len(resumed.author_avatar_links) == 5


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_skip_avatars_makes_no_lookup_and_sets_no_picture(tmp_path: Path) -> None:
    """SC-1.3: skip_avatars means no pictures at all, so Discord is never asked."""
    avatars = AsyncMock()
    config = _make_config(tmp_path, skip_avatars=True, discord_token="Bot skip-token")
    events: list[MigrationEvent] = []

    with aioresponses() as mock:
        _mock_picture_lookups(mock, "1")
        state = await run_migration(
            config, events.append, phase_overrides={**_NOOP_OVERRIDES, "avatars": avatars}
        )
        assert _looked_up(mock) == []

    avatars.assert_not_awaited()
    assert any(e.phase == "avatars" and e.status == "skipped" for e in events)
    assert state.author_avatar_links == {}
    assert state.author_avatar_reasons == {}


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_a_dry_run_looks_up_pictures_and_writes_nothing_to_stoat(tmp_path: Path) -> None:
    """SC-2.14: the dry run keeps the links for the report and sends no message."""
    messages = engine_module._DEFAULT_PHASES["messages"]
    config = _make_config(tmp_path, dry_run=True, discord_token="Bot dry-token")
    overrides = {
        **_NOOP_OVERRIDES,
        "avatars": _real_avatars_phase(_export_by("11")),
        "messages": messages,
    }

    with aioresponses() as mock:
        _mock_picture_lookups(mock, "11")
        state = await run_migration(config, lambda e: None, phase_overrides=overrides)
        looked_up = _looked_up(mock)
        writes = [
            (method, str(url))
            for (method, url) in mock.requests
            if url.host != "discord.com" and method != "GET"
        ]

    assert looked_up == ["11"]
    assert writes == []
    assert state.is_dry_run is True
    assert state.author_avatar_links == {
        "11": f"https://cdn.discordapp.com/avatars/11/{_PICTURE_HASH}.png"
    }


def test_phase_order_contains_expected_phases() -> None:
    """Verify all expected phases are present in PHASE_ORDER."""
    expected = {
        "export",
        "validate",
        "connect",
        "server",
        "roles",
        "categories",
        "channels",
        "emoji",
        "avatars",
        "messages",
        "reactions",
        "pins",
        "report",
    }
    assert expected.issubset(set(PHASE_ORDER))


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_discord_metadata_fetch_runs_with_skip_export(tmp_path: Path) -> None:
    """Discord metadata fetch runs even when skip_export=True."""
    from aioresponses import aioresponses

    events: list[MigrationEvent] = []
    config = _make_config(
        tmp_path,
        skip_export=True,
        discord_token="test-discord-token",
        discord_server_id=_GUILD_ID,
    )

    with aioresponses() as m:
        m.get(
            f"{_DISCORD_API}/guilds/{_GUILD_ID}",
            payload={"id": _GUILD_ID, "name": "Test", "banner": None},
        )
        m.get(
            f"{_DISCORD_API}/guilds/{_GUILD_ID}/roles",
            payload=_MOCK_ROLES,
        )
        m.get(
            f"{_DISCORD_API}/guilds/{_GUILD_ID}/channels",
            payload=_MOCK_CHANNELS,
        )
        await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)

    assert (tmp_path / "discord_metadata.json").exists()
    export_events = [e for e in events if e.phase == "export"]
    assert any(e.status == "skipped" for e in export_events)
    assert any("metadata" in e.message.lower() for e in export_events if e.status == "progress")


# ---------------------------------------------------------------------------
# Review event includes reaction_mode
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_review_shows_reaction_mode(tmp_path: Path) -> None:
    """Pre-creation review event detail includes reaction_mode from config."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, reaction_mode="native")
    await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)

    review_events = [e for e in events if e.phase == "review" and e.status == "confirm"]
    assert len(review_events) == 1
    detail = review_events[0].detail
    assert detail is not None
    assert detail["reaction_mode"] == "native"


# ---------------------------------------------------------------------------
# run_retry_failed
# ---------------------------------------------------------------------------

BASE_URL = "https://stoat.test"
AUTUMN_URL = "https://autumn.test"
TOKEN = "test-token"


def _make_retry_config(tmp_path: Path, **overrides: Any) -> FerryConfig:
    """Config suitable for retry tests (no export skip, rate limits off)."""
    export_dir = tmp_path / "exports"
    export_dir.mkdir(exist_ok=True)
    defaults: dict[str, Any] = {
        "export_dir": export_dir,
        "stoat_url": BASE_URL,
        "token": TOKEN,
        "output_dir": tmp_path / "output",
        "message_rate_limit": 0.0,
        "upload_delay": 0.0,
    }
    defaults.update(overrides)
    return FerryConfig(**defaults)


def _write_dce_json(export_dir: Path, channel_id: str, messages: list[dict[str, Any]]) -> Path:
    """Write a minimal valid DCE JSON file and return its path."""
    data = {
        "guild": {"id": "guild1", "name": "Test Guild", "iconUrl": ""},
        "channel": {
            "id": channel_id,
            "type": 0,
            "name": f"channel-{channel_id}",
            "categoryId": "",
            "category": "",
            "topic": "",
        },
        "dateRange": {"after": None, "before": None},
        "exportedAt": "2024-01-01T00:00:00+00:00",
        "messageCount": len(messages),
        "messages": messages,
    }
    path = export_dir / f"Test - channel-{channel_id} [{channel_id}].json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _dce_msg_dict(msg_id: str, content: str = "hello") -> dict[str, Any]:
    """Build a minimal DCE message JSON dict."""
    return {
        "id": msg_id,
        "type": "Default",
        "timestamp": "2024-01-15T12:00:00+00:00",
        "timestampEdited": None,
        "callEndedTimestamp": None,
        "isPinned": False,
        "content": content,
        "author": {
            "id": "auth1",
            "name": "alice",
            "discriminator": "0000",
            "nickname": "Alice",
            "color": None,
            "isBot": False,
            "roles": [],
            "avatarUrl": "",
        },
        "attachments": [],
        "embeds": [],
        "stickers": [],
        "reactions": [],
        "mentions": [],
    }


async def test_run_migration_stops_cleanly_for_a_malformed_streamed_message(tmp_path: Path) -> None:
    """The validation phase exposes the damaged file through ExportError."""
    export_dir = tmp_path / "exports"
    export_dir.mkdir()
    message = _dce_msg_dict("message-1")
    del message["author"]
    _write_dce_json(export_dir, "channel-1", [message])

    with pytest.raises(ExportError, match="channel-channel-1"):
        await run_migration(
            _make_config(tmp_path, export_dir=export_dir),
            lambda _event: None,
            phase_overrides=_NOOP_OVERRIDES,
        )


async def test_duplicate_channel_ids_stop_before_the_message_phase(tmp_path: Path) -> None:
    export_dir = tmp_path / "exports"
    export_dir.mkdir()
    first = _write_dce_json(export_dir, "same-channel", [_dce_msg_dict("message-1")])
    second = export_dir / "Test renamed - same-channel [same-channel].json"
    second.write_bytes(first.read_bytes())
    message_phase_called = False

    async def message_phase(
        config: FerryConfig,
        state: MigrationState,
        exports: list,
        emit: EventCallback,
    ) -> None:
        nonlocal message_phase_called
        message_phase_called = True

    overrides = {**_NOOP_OVERRIDES, "messages": message_phase}

    with pytest.raises(ExportError) as caught:
        await run_migration(
            _make_config(tmp_path, export_dir=export_dir),
            lambda _event: None,
            phase_overrides=overrides,
        )

    assert first.name in str(caught.value)
    assert second.name in str(caught.value)
    assert message_phase_called is False


def _make_exports_from_dir(export_dir: Path) -> list[DCEExport]:
    """Parse all JSON files in export_dir into DCEExport objects with json_path set."""
    from discord_ferry.parser.dce_parser import parse_export_directory

    return parse_export_directory(export_dir, metadata_only=True)


async def test_retry_failed_empty_list(tmp_path: Path) -> None:
    """Empty failed_messages completes immediately."""
    config = _make_retry_config(tmp_path)
    state = MigrationState()
    events: list[MigrationEvent] = []
    await run_retry_failed(config, state, [], events.append)
    assert any("No failed messages" in e.message for e in events)
    assert any(e.status == "completed" for e in events)


async def test_retry_failed_missing_export_dir(tmp_path: Path) -> None:
    """Missing export directory aborts with error event."""
    config = _make_retry_config(tmp_path, export_dir=tmp_path / "nonexistent")
    state = MigrationState(
        failed_messages=[FailedMessage(discord_msg_id="m1", stoat_channel_id="ch1", error="fail")]
    )
    events: list[MigrationEvent] = []
    await run_retry_failed(config, state, [], events.append)
    assert any("export directory not found" in e.message for e in events)
    assert len(state.failed_messages) == 1  # Unchanged


@pytest.mark.usefixtures("retry_permission_unit_boundary")
async def test_retry_failed_populates_the_token_store(tmp_path: Path) -> None:
    """run_retry_failed must build the token store, as both its siblings do.

    ``_ensure_token_store`` is called by ``run_migration`` and ``run_rollback``
    and by nothing else. Without it ``config.token_store`` stays None for the
    whole run, and ``_process_message``'s handler calls
    ``safe_sanitize(config.token_store, str(exc))``, which is an identity no-op
    with a None store. A Stoat token in an exception therefore reaches
    ``state.failed_messages`` and, through it, report.json unredacted.

    The defect was latent only because no command could reach this coroutine.
    ``ferry retry`` makes it reachable, so this is that command's precondition.

    ASSERTS THE CALL AND ITS EFFECT, never that a token is absent from a
    message. An absence assertion passes against a token that simply never
    appeared in that string, and this project shipped unredacted Stoat tokens
    for two releases behind exactly that shape.
    """
    config = _make_retry_config(tmp_path)
    config.output_dir.mkdir(parents=True, exist_ok=True)
    config.token_store = None

    _write_dce_json(config.export_dir, "ch1", [_dce_msg_dict("100000000000000001")])
    exports = _make_exports_from_dir(config.export_dir)

    state = MigrationState(
        channel_map={"800000000000000001": "01JSTOATCHN000000000OLD"},
        autumn_url=AUTUMN_URL,
        failed_messages=[
            FailedMessage(
                discord_msg_id="100000000000000001",
                stoat_channel_id="01JSTOATCHN000000000OLD",
                error="timeout",
            )
        ],
    )

    calls: list[str] = []
    real = engine_module._ensure_token_store

    def _spy(cfg: FerryConfig) -> None:
        calls.append("ensure_token_store")
        real(cfg)

    with (
        patch.object(engine_module, "_ensure_token_store", _spy),
        aioresponses() as m,
    ):
        m.post(
            f"{BASE_URL}/channels/01JSTOATCHN000000000OLD/messages",
            payload={"_id": "01JSTOATMSG0000000000AA"},
        )
        await run_retry_failed(config, state, exports, lambda _e: None)

    assert calls == ["ensure_token_store"], (
        "run_retry_failed did not call _ensure_token_store, so every safe_sanitize "
        "on this path is an identity no-op"
    )
    assert config.token_store is not None, "the call left token_store unset"


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("retry_permission_unit_boundary")
async def test_retry_failed_success_removes_from_list(tmp_path: Path) -> None:
    """Successfully retried message is removed from failed_messages."""
    config = _make_retry_config(tmp_path)
    config.output_dir.mkdir(parents=True, exist_ok=True)

    # Write a DCE export with the message we want to retry
    _write_dce_json(config.export_dir, "ch1", [_dce_msg_dict("msg_retry", "retry me")])

    exports = _make_exports_from_dir(config.export_dir)

    state = MigrationState(
        channel_map={"ch1": "01J5T013913344331853682639"},
        autumn_url=AUTUMN_URL,
        failed_messages=[
            FailedMessage(
                discord_msg_id="msg_retry",
                stoat_channel_id="01J5T013913344331853682639",
                error="timeout",
            )
        ],
    )

    events: list[MigrationEvent] = []
    await seed_rejected_messages(config, state, exports)
    with aioresponses() as m:
        m.get(f"{BASE_URL}/", payload={"features": {}})
        m.post(
            f"{BASE_URL}/channels/01J5T013913344331853682639/messages",
            payload={"_id": "01J5T011312040827099375552"},
        )
        await run_retry_failed(config, state, exports, events.append)

    assert len(state.failed_messages) == 0
    assert "msg_retry" in state.message_map
    assert any("1 succeeded" in e.message for e in events)


@pytest.mark.usefixtures("retry_permission_unit_boundary")
async def test_retry_failed_passes_export_name_to_message_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A selected retry keeps the exported channel name for a slowmode notice."""
    config = _make_retry_config(tmp_path)
    config.output_dir.mkdir()
    _write_dce_json(config.export_dir, "ch1", [_dce_msg_dict("msg_retry", "retry me")])
    exports = _make_exports_from_dir(config.export_dir)
    state = MigrationState(
        channel_map={"ch1": "01J5T013913344331853682639"},
        failed_messages=[
            FailedMessage(
                discord_msg_id="msg_retry",
                stoat_channel_id="01J5T013913344331853682639",
                error="timeout",
            )
        ],
    )
    process = AsyncMock(return_value=True)
    monkeypatch.setattr(engine_module, "_process_message", process)

    await run_retry_failed(config, state, exports, lambda _event: None, _upload_limits_ready=True)

    assert process.await_args.kwargs["source_channel_name"] == "channel-ch1"


@pytest.mark.usefixtures("retry_permission_unit_boundary")
async def test_retry_failed_still_failing_increments_count(tmp_path: Path) -> None:
    """A message that fails again increments retry_count and stays in the list."""
    config = _make_retry_config(tmp_path)
    config.output_dir.mkdir(parents=True, exist_ok=True)

    _write_dce_json(config.export_dir, "ch1", [_dce_msg_dict("msg_fail")])
    exports = _make_exports_from_dir(config.export_dir)

    state = MigrationState(
        channel_map={"ch1": "stoat_ch1"},
        autumn_url=AUTUMN_URL,
        failed_messages=[
            FailedMessage(discord_msg_id="msg_fail", stoat_channel_id="stoat_ch1", error="err")
        ],
    )

    events: list[MigrationEvent] = []

    async def always_fail(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("still broken")

    with patch("discord_ferry.core.engine._process_message", side_effect=always_fail):
        await run_retry_failed(config, state, exports, events.append)

    assert len(state.failed_messages) == 1
    assert state.failed_messages[0].retry_count == 1
    assert any("0 succeeded" in e.message and "1 still failed" in e.message for e in events)


@pytest.mark.usefixtures("retry_permission_unit_boundary")
async def test_retry_failed_message_not_found_in_exports(tmp_path: Path) -> None:
    """A message ID not found in any export emits a warning and is not removed."""
    config = _make_retry_config(tmp_path)
    config.output_dir.mkdir(parents=True, exist_ok=True)

    # Write an export with a DIFFERENT message ID
    _write_dce_json(config.export_dir, "ch1", [_dce_msg_dict("other_msg")])
    exports = _make_exports_from_dir(config.export_dir)

    state = MigrationState(
        channel_map={"ch1": "stoat_ch1"},
        autumn_url=AUTUMN_URL,
        failed_messages=[
            FailedMessage(
                discord_msg_id="missing_msg", stoat_channel_id="stoat_ch1", error="timeout"
            )
        ],
    )

    events: list[MigrationEvent] = []
    with aioresponses():
        await run_retry_failed(config, state, exports, events.append)

    assert len(state.failed_messages) == 1  # Not removed
    assert any("not found in exports" in e.message for e in events)


@pytest.mark.usefixtures("retry_permission_unit_boundary")
async def test_retry_failed_saves_state(tmp_path: Path) -> None:
    """State is saved after retry completes."""
    config = _make_retry_config(tmp_path)
    config.output_dir.mkdir(parents=True, exist_ok=True)

    _write_dce_json(config.export_dir, "ch1", [_dce_msg_dict("msg_save")])
    exports = _make_exports_from_dir(config.export_dir)

    state = MigrationState(
        channel_map={"ch1": "stoat_ch1"},
        autumn_url=AUTUMN_URL,
        failed_messages=[
            FailedMessage(discord_msg_id="msg_save", stoat_channel_id="stoat_ch1", error="err")
        ],
    )

    events: list[MigrationEvent] = []
    with aioresponses() as m:
        m.post(
            f"{BASE_URL}/channels/stoat_ch1/messages",
            payload={"_id": "stoat_saved"},
        )
        await run_retry_failed(config, state, exports, events.append)

    assert (config.output_dir / "state.json").exists()


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("retry_permission_unit_boundary")
async def test_retry_failed_mixed_results(tmp_path: Path) -> None:
    """Retry with one success and one not-found gives correct counts."""
    config = _make_retry_config(tmp_path)
    config.output_dir.mkdir(parents=True, exist_ok=True)

    # Only msg_ok exists in the export
    _write_dce_json(config.export_dir, "ch1", [_dce_msg_dict("msg_ok")])
    exports = _make_exports_from_dir(config.export_dir)

    state = MigrationState(
        channel_map={"ch1": "01J5T013913344331853682639"},
        autumn_url=AUTUMN_URL,
        failed_messages=[
            FailedMessage(
                discord_msg_id="msg_ok", stoat_channel_id="01J5T013913344331853682639", error="e"
            ),
            FailedMessage(
                discord_msg_id="msg_gone", stoat_channel_id="01J5T013913344331853682639", error="e"
            ),
        ],
    )

    events: list[MigrationEvent] = []
    await seed_rejected_messages(config, state, exports)
    with aioresponses() as m:
        m.get(f"{BASE_URL}/", payload={"features": {}})
        m.post(
            f"{BASE_URL}/channels/01J5T013913344331853682639/messages",
            payload={"_id": "01J5T009296950391681521246"},
        )
        await run_retry_failed(config, state, exports, events.append)

    # msg_ok succeeded → removed; msg_gone not found → still in list
    assert len(state.failed_messages) == 1
    assert state.failed_messages[0].discord_msg_id == "msg_gone"
    assert any("1 succeeded" in e.message and "1 still failed" in e.message for e in events)


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("retry_permission_unit_boundary")
async def test_retry_failed_deterministic_failure_terminates(tmp_path: Path) -> None:
    """SC-1: a deterministically-failing retry TERMINATES (no mutate-during-iteration hang)
    via the REAL _process_message append path; the message stays failed with retry_count+1.

    M2: patch api_send_message (one level BELOW _process_message), NOT _process_message — so
    the real append to state.failed_messages happens. The pre-fix code (silent return + a
    live-list loop) hangs forever; asyncio.wait_for turns that into a TimeoutError.
    """
    config = _make_retry_config(tmp_path)
    config.output_dir.mkdir(parents=True, exist_ok=True)
    _write_dce_json(config.export_dir, "ch1", [_dce_msg_dict("msg_fail")])
    exports = _make_exports_from_dir(config.export_dir)
    state = MigrationState(
        channel_map={"ch1": "01J5T013913344331853682639"},
        autumn_url=AUTUMN_URL,
        failed_messages=[
            FailedMessage(
                discord_msg_id="msg_fail",
                stoat_channel_id="01J5T013913344331853682639",
                error="err",
            )
        ],
    )

    await seed_rejected_messages(config, state, exports)
    send_calls = 0

    async def always_fail_send(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal send_calls
        send_calls += 1
        # Yield + throttle: a true await suspension lets asyncio.wait_for enforce its
        # timeout (a synchronous raise would never yield, so a regression would hang
        # UNBOUNDED instead of timing out); the small sleep bounds a regression's growth.
        await asyncio.sleep(0.01)
        raise RuntimeError("still broken")

    events: list[MigrationEvent] = []
    with (
        aioresponses() as http,
        patch("discord_ferry.migrator.messages.api_send_message", always_fail_send),
    ):
        http.get(f"{BASE_URL}/", payload={"features": {}})
        await asyncio.wait_for(run_retry_failed(config, state, exports, events.append), timeout=5.0)

    assert send_calls == 1
    assert len(state.failed_messages) == 1
    assert state.failed_messages[0].discord_msg_id == "msg_fail"
    assert state.failed_messages[0].retry_count == 1
    assert any("0 succeeded" in e.message and "1 still failed" in e.message for e in events)


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("retry_permission_unit_boundary")
async def test_retry_failed_mixed_with_real_failure_terminates(tmp_path: Path) -> None:
    """SC-4: success + real re-failure + not-found, all under a timeout (no hang).

    Uses the real _process_message append path (patches api_send_message) for the failing
    channel so the snapshot-iteration fix is genuinely exercised.
    """
    config = _make_retry_config(tmp_path)
    config.output_dir.mkdir(parents=True, exist_ok=True)
    _write_dce_json(config.export_dir, "ch_ok", [_dce_msg_dict("msg_ok")])
    _write_dce_json(config.export_dir, "ch_fail", [_dce_msg_dict("msg_fail")])
    exports = _make_exports_from_dir(config.export_dir)
    state = MigrationState(
        channel_map={
            "ch_ok": "01J5T004638710821666785252",
            "ch_fail": "01J5T002218886552333812741",
        },
        autumn_url=AUTUMN_URL,
        failed_messages=[
            FailedMessage(
                discord_msg_id="msg_ok", stoat_channel_id="01J5T004638710821666785252", error="e"
            ),
            FailedMessage(
                discord_msg_id="msg_fail", stoat_channel_id="01J5T002218886552333812741", error="e"
            ),
            FailedMessage(
                discord_msg_id="msg_gone", stoat_channel_id="01J5T004638710821666785252", error="e"
            ),
        ],
    )

    await seed_rejected_messages(config, state, exports)
    call = 0

    async def send(
        session: Any, stoat_url: Any, token: Any, channel_id: Any, **kwargs: Any
    ) -> dict[str, Any]:
        nonlocal call
        call += 1
        await asyncio.sleep(0.01)  # yield so wait_for can bound a regression
        if channel_id == "01J5T002218886552333812741":
            raise RuntimeError("still broken")
        return {"_id": _valid_send_id(f"ok_{call}")}

    events: list[MigrationEvent] = []
    with aioresponses() as http, patch("discord_ferry.migrator.messages.api_send_message", send):
        http.get(f"{BASE_URL}/", payload={"features": {}})
        await asyncio.wait_for(run_retry_failed(config, state, exports, events.append), timeout=5.0)

    assert call == 2
    ids = {fm.discord_msg_id for fm in state.failed_messages}
    assert ids == {"msg_fail", "msg_gone"}
    assert "msg_ok" in state.message_map
    assert any("1 succeeded" in e.message and "2 still failed" in e.message for e in events)


# ---------------------------------------------------------------------------
# Post-migration validation (#268: redirected to run_check)
# ---------------------------------------------------------------------------

STOAT_URL = "https://api.test"
STOAT_SERVER_ID = "01J5T000000000000000009000"


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_validation_calls_run_check(tmp_path: Path) -> None:
    """validate_after=True calls run_check and stores results."""
    events: list[MigrationEvent] = []

    async def set_server_id(
        config: FerryConfig,
        state: MigrationState,
        exports: list,
        emit: EventCallback,
    ) -> None:
        state.stoat_server_id = STOAT_SERVER_ID
        state.channel_map = {"111": "01J5T000000000000000000001"}
        state.role_map = {"222": "01J5T000000000000000000002"}

    config = _make_config(tmp_path, validate_after=True)
    overrides = {**_NOOP_OVERRIDES, "connect": set_server_id}

    mock_report = CheckReport()
    mock_report.add(
        name="general",
        status="ok",
        kind="channel_present",
        detail="found",
    )

    with patch(
        "discord_ferry.migrator.verify.run_check",
        new_callable=AsyncMock,
        return_value=mock_report,
    ) as mock_check:
        state = await run_migration(config, events.append, phase_overrides=overrides)
        mock_check.assert_called_once()

    val_events = [e for e in events if e.phase == "validate_migration"]
    assert any(e.status == "started" for e in val_events)
    assert any(e.status == "completed" for e in val_events)
    assert state.validation_results["schema_version"] == 2
    assert state.validation_results["has_failures"] is False
    assert len(state.validation_results["results"]) == 1
    assert state.validation_results["counts"]["ok"] == 1
    saved = load_state(tmp_path)
    assert saved.validation_results["schema_version"] == 2
    validation_completed = next(
        index
        for index, event in enumerate(events)
        if event.phase == "validate_migration" and event.status == "completed"
    )
    report_completed = next(
        index
        for index, event in enumerate(events)
        if event.phase == "report" and event.status == "completed"
    )
    assert validation_completed < report_completed
    written_report = json.loads((tmp_path / "migration_report.json").read_text(encoding="utf-8"))
    assert written_report["validation"] == state.validation_results


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_validation_cancellation_skips_report_publication(tmp_path: Path) -> None:
    """Cancel during validation returns without publishing a completed report."""
    cancel = asyncio.Event()
    events: list[MigrationEvent] = []

    async def set_server_id(
        config: FerryConfig,
        state: MigrationState,
        exports: list,
        emit: EventCallback,
    ) -> None:
        state.stoat_server_id = STOAT_SERVER_ID

    mock_report = CheckReport()
    mock_report.add(
        name="general",
        status="ok",
        kind="channel_present",
        detail="found",
    )

    async def cancel_during_check(*args: object) -> CheckReport:
        cancel.set()
        return mock_report

    config = _make_config(tmp_path, validate_after=True, cancel_event=cancel)
    overrides = {**_NOOP_OVERRIDES, "connect": set_server_id}

    with patch("discord_ferry.migrator.verify.run_check", side_effect=cancel_during_check):
        state = await run_migration(config, events.append, phase_overrides=overrides)

    assert state.validation_results["has_failures"] is False
    assert not any(event.phase == "report" and event.status == "completed" for event in events)
    assert not (tmp_path / "migration_report.json").exists()


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_validation_reports_failures(tmp_path: Path) -> None:
    """run_check failures produce a warning event and has_failures=True."""
    events: list[MigrationEvent] = []

    async def set_server_id(
        config: FerryConfig,
        state: MigrationState,
        exports: list,
        emit: EventCallback,
    ) -> None:
        state.stoat_server_id = STOAT_SERVER_ID

    config = _make_config(tmp_path, validate_after=True)
    overrides = {**_NOOP_OVERRIDES, "connect": set_server_id}

    mock_report = CheckReport()
    mock_report.add(
        name="missing-ch",
        status="fail",
        kind="channel_missing",
        detail="not found on server",
    )

    with patch(
        "discord_ferry.migrator.verify.run_check",
        new_callable=AsyncMock,
        return_value=mock_report,
    ):
        state = await run_migration(config, events.append, phase_overrides=overrides)

    val_events = [e for e in events if e.phase == "validate_migration"]
    assert [(e.status, e.message) for e in val_events if e.status == "warning"] == [
        ("warning", "Validation found issues: 1 failing, 0 warned, 0 ok.")
    ]
    assert state.validation_results["has_failures"] is True


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_validation_skipped_when_disabled(tmp_path: Path) -> None:
    """No validation events when validate_after is False."""
    events: list[MigrationEvent] = []

    async def set_server_id(
        config: FerryConfig,
        state: MigrationState,
        exports: list,
        emit: EventCallback,
    ) -> None:
        state.stoat_server_id = STOAT_SERVER_ID

    config = _make_config(tmp_path, validate_after=False)
    overrides = {**_NOOP_OVERRIDES, "connect": set_server_id}

    await run_migration(config, events.append, phase_overrides=overrides)

    val_events = [e for e in events if e.phase == "validate_migration"]
    assert len(val_events) == 0


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_validation_skips_dry_run(tmp_path: Path) -> None:
    """Dry-run state skips validation with a warning."""
    events: list[MigrationEvent] = []

    async def set_dry_run(
        config: FerryConfig,
        state: MigrationState,
        exports: list,
        emit: EventCallback,
    ) -> None:
        state.stoat_server_id = "dry-server-abc"
        state.is_dry_run = True

    config = _make_config(tmp_path, validate_after=True)
    overrides = {**_NOOP_OVERRIDES, "connect": set_dry_run}

    with patch(
        "discord_ferry.migrator.verify.run_check",
        new_callable=AsyncMock,
    ) as run_check:
        await run_migration(config, events.append, phase_overrides=overrides)

    val_events = [e for e in events if e.phase == "validate_migration"]
    run_check.assert_not_awaited()
    assert [(e.status, e.message) for e in val_events if e.status == "warning"] == [
        ("warning", "Validation skipped: dry-run state has no real server to verify.")
    ]


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_validation_handles_api_failure(tmp_path: Path) -> None:
    """API failure during run_check emits a warning, doesn't crash."""
    events: list[MigrationEvent] = []

    async def set_server_id(
        config: FerryConfig,
        state: MigrationState,
        exports: list,
        emit: EventCallback,
    ) -> None:
        state.stoat_server_id = STOAT_SERVER_ID

    config = _make_config(tmp_path, validate_after=True)
    overrides = {**_NOOP_OVERRIDES, "connect": set_server_id}

    with patch(
        "discord_ferry.migrator.verify.run_check",
        new_callable=AsyncMock,
        side_effect=Exception("API timeout"),
    ):
        state = await run_migration(config, events.append, phase_overrides=overrides)

    val_events = [e for e in events if e.phase == "validate_migration"]
    assert [(e.status, e.message) for e in val_events if e.status == "warning"] == [
        ("warning", "Validation failed: API timeout")
    ]
    assert state.completed_at != ""


# ---------------------------------------------------------------------------
# S6: Thread filtering by minimum message count
# ---------------------------------------------------------------------------


def _write_thread_json(
    export_dir: Path,
    *,
    parent_channel: str = "general",
    thread_name: str = "my-thread",
    thread_id: str = "900000000000000001",
    message_count: int = 3,
) -> Path:
    """Write a DCE JSON file with a three-segment (thread) filename."""
    msgs = [_dce_msg_dict(f"m{i}") for i in range(message_count)]
    data = {
        "guild": {"id": "guild1", "name": "Test Guild", "iconUrl": ""},
        "channel": {
            "id": thread_id,
            "type": 11,
            "name": thread_name,
            "categoryId": "",
            "category": "",
            "topic": "",
        },
        "dateRange": {"after": None, "before": None},
        "exportedAt": "2024-01-01T00:00:00+00:00",
        "messageCount": message_count,
        "messages": msgs,
    }
    # Three-segment filename triggers is_thread=True in the parser
    path = export_dir / f"Test Guild - {parent_channel} - {thread_name} [{thread_id}].json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _write_channel_json(
    export_dir: Path,
    *,
    channel_name: str = "general",
    channel_id: str = "800000000000000001",
    message_count: int = 10,
) -> Path:
    """Write a DCE JSON file with a two-segment (regular channel) filename."""
    msgs = [_dce_msg_dict(f"m{i}") for i in range(message_count)]
    data = {
        "guild": {"id": "guild1", "name": "Test Guild", "iconUrl": ""},
        "channel": {
            "id": channel_id,
            "type": 0,
            "name": channel_name,
            "categoryId": "",
            "category": "",
            "topic": "",
        },
        "dateRange": {"after": None, "before": None},
        "exportedAt": "2024-01-01T00:00:00+00:00",
        "messageCount": message_count,
        "messages": msgs,
    }
    path = export_dir / f"Test Guild - {channel_name} [{channel_id}].json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_thread_below_threshold_excluded(tmp_path: Path) -> None:
    """Thread with fewer messages than threshold is excluded from exports."""
    export_dir = tmp_path / "exports"
    export_dir.mkdir()
    output_dir = tmp_path / "output"

    _write_channel_json(
        export_dir, channel_name="general", channel_id="800000000000000001", message_count=20
    )
    _write_thread_json(
        export_dir,
        parent_channel="general",
        thread_name="small-thread",
        thread_id="900000000000000001",
        message_count=3,
    )

    events: list[MigrationEvent] = []
    config = _make_config(
        output_dir,
        export_dir=export_dir,
        min_thread_messages=5,
    )
    await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)

    # The review event should show the thread was filtered
    review_events = [e for e in events if e.phase == "review" and e.status == "confirm"]
    assert len(review_events) == 1
    detail = review_events[0].detail
    assert detail is not None
    assert detail["threads_filtered"] == 1

    # Filtered thread warning event should be emitted
    filter_warnings = [
        e
        for e in events
        if e.phase == "validate" and e.status == "warning" and "filtered out" in e.message
    ]
    assert len(filter_warnings) == 1
    assert "small-thread" in filter_warnings[0].message


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_regular_channel_never_filtered(tmp_path: Path) -> None:
    """Regular channels are never filtered regardless of message count or threshold."""
    export_dir = tmp_path / "exports"
    export_dir.mkdir()
    output_dir = tmp_path / "output"

    # Regular channel with only 1 message — should NOT be filtered even with high threshold
    _write_channel_json(
        export_dir, channel_name="quiet", channel_id="800000000000000002", message_count=1
    )

    events: list[MigrationEvent] = []
    config = _make_config(
        output_dir,
        export_dir=export_dir,
        min_thread_messages=100,
    )
    await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)

    # No thread filtering warnings
    filter_warnings = [
        e
        for e in events
        if e.phase == "validate" and e.status == "warning" and "filtered out" in e.message
    ]
    assert len(filter_warnings) == 0

    # Review shows 0 threads filtered
    review_events = [e for e in events if e.phase == "review" and e.status == "confirm"]
    assert len(review_events) == 1
    assert review_events[0].detail is not None
    assert review_events[0].detail["threads_filtered"] == 0


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_min_thread_messages_zero_includes_all(tmp_path: Path) -> None:
    """Default min_thread_messages=0 includes all threads regardless of message count."""
    export_dir = tmp_path / "exports"
    export_dir.mkdir()
    output_dir = tmp_path / "output"

    _write_channel_json(
        export_dir, channel_name="general", channel_id="800000000000000003", message_count=10
    )
    _write_thread_json(
        export_dir,
        parent_channel="general",
        thread_name="tiny-thread",
        thread_id="900000000000000002",
        message_count=1,
    )

    events: list[MigrationEvent] = []
    config = _make_config(
        output_dir,
        export_dir=export_dir,
        min_thread_messages=0,
    )
    await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)

    # No filtering warnings
    filter_warnings = [
        e
        for e in events
        if e.phase == "validate" and e.status == "warning" and "filtered out" in e.message
    ]
    assert len(filter_warnings) == 0

    # Review should show the thread is present (thread_count >= 1)
    review_events = [e for e in events if e.phase == "review" and e.status == "confirm"]
    assert len(review_events) == 1
    assert review_events[0].detail is not None
    assert review_events[0].detail["threads"] >= 1
    assert review_events[0].detail["threads_filtered"] == 0


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_filtered_threads_logged_to_warnings(tmp_path: Path) -> None:
    """Filtered threads are recorded in state.warnings with the correct structure."""
    export_dir = tmp_path / "exports"
    export_dir.mkdir()
    output_dir = tmp_path / "output"

    _write_channel_json(
        export_dir, channel_name="general", channel_id="800000000000000004", message_count=10
    )
    _write_thread_json(
        export_dir,
        parent_channel="general",
        thread_name="low-activity",
        thread_id="900000000000000003",
        message_count=2,
    )

    events: list[MigrationEvent] = []
    config = _make_config(
        output_dir,
        export_dir=export_dir,
        min_thread_messages=5,
    )
    state = await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)

    # Find the thread_filtered warning in state
    thread_warnings = [w for w in state.warnings if w.get("type") == "thread_filtered"]
    assert len(thread_warnings) == 1
    w = thread_warnings[0]
    assert w["phase"] == "validate"
    assert "low-activity" in w["message"]
    assert "2 messages" in w["message"]
    assert "< 5 threshold" in w["message"]


# ---------------------------------------------------------------------------
# Semaphore initialization
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_semaphore_initialized_during_migration(tmp_path: Path) -> None:
    """run_migration calls init_request_semaphore with max_concurrent_requests."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, max_concurrent_requests=7)

    with patch("discord_ferry.core.engine.init_request_semaphore") as mock_init:
        await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)

    mock_init.assert_called_once_with(7)


# ---------------------------------------------------------------------------
# S15: Forum index rebuild in REPORT phase
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("failure", ["response", "pin"])
@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("forum_permission_unit_boundary")
async def test_report_index_delivery_recovery_and_later_edit(tmp_path: Path, failure: str) -> None:
    """Reload a lost create or failed pin, recover its identifier, then edit it."""
    from discord_ferry.state import save_state

    class Interrupted(BaseException):
        pass

    index_channel = valid_stoat_id(2100)
    post_channel = valid_stoat_id(2101)
    source = "900000000000000001"
    forum = "forum-Ideas & help 🌱"
    state = MigrationState(
        stoat_server_id=valid_stoat_id(900),
        channel_map={f"forum-index-{forum}": index_channel, source: post_channel},
        forum_category_names={forum: "Ideas & help 🌱"},
        forum_channel_members={forum: [source]},
        channel_message_counts={source: 3},
    )
    config = FerryConfig(
        export_dir=tmp_path,
        output_dir=tmp_path,
        stoat_url="https://api.test",
        token="tok",
        upload_delay=0,
    )
    records: list[dict[str, str]] = []
    edits: list[str] = []
    pins: list[str] = []

    def create(url, **kwargs):
        row = {
            "_id": valid_stoat_id(2200 + len(records)),
            "channel": index_channel,
            "nonce": kwargs["headers"]["Idempotency-Key"],
            "content": kwargs["json"]["content"],
        }
        records.append(row)
        if failure == "response" and len(records) == 1:
            raise Interrupted("index created before process interruption")
        return CallbackResult(payload=row)

    url = f"https://api.test/channels/{index_channel}/messages"
    with aioresponses() as http:
        http.post(url, callback=create, repeat=True)
        if failure == "pin":
            http.post(
                f"{url}/{valid_stoat_id(2200)}/pin",
                status=403,
                payload={"type": "MissingPermission"},
            )
            await engine_module._rebuild_forum_indexes(config, state, lambda event: None)
        else:
            with pytest.raises(Interrupted):
                await engine_module._rebuild_forum_indexes(config, state, lambda event: None)
    assert len(records) == 1
    save_state(state, tmp_path)
    state = load_state(tmp_path)
    state.channel_message_counts[source] = 7

    def edit(url, **kwargs):
        edits.append(kwargs["json"]["content"])
        return CallbackResult(payload={})

    def pin(url, **kwargs):
        pins.append(url.path.split("/")[-2])
        return CallbackResult(payload={})

    with aioresponses() as http:
        http.get(f"{url}?limit=100&sort=Latest", payload=list(reversed(records)))
        http.post(url, callback=create, repeat=True)
        http.patch(f"{url}/{records[0]['_id']}", callback=edit, repeat=True)
        http.post(f"{url}/{records[0]['_id']}/pin", callback=pin, repeat=True)
        await engine_module._rebuild_forum_indexes(config, state, lambda event: None)
    assert len(records) == 1
    assert state.forum_index_message_ids[forum] == records[0]["_id"]
    assert pins == [records[0]["_id"]]
    assert len(edits) == 1
    assert "7 messages migrated" in edits[0]
    save_state(state, tmp_path)
    state = load_state(tmp_path)
    source_id = hashlib.sha256(forum.encode()).hexdigest()
    ref = delivery_module.DeliveryRef(source_id, source_id, index_channel, "forum_index")
    assert delivery_module.read_delivery_receipt(state, tmp_path, ref) is None
    state.channel_message_counts[source] = 8
    with aioresponses() as http:
        http.patch(f"{url}/{records[0]['_id']}", callback=edit)
        await engine_module._rebuild_forum_indexes(config, state, lambda event: None)
        assert [method for method, _ in http.requests] == ["PATCH"]
    assert len(edits) == 2
    assert "8 messages migrated" in edits[-1]


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_forum_index_rebuild_called_when_forum_members_set(tmp_path: Path) -> None:
    """_rebuild_forum_indexes is invoked during REPORT when forum_channel_members is non-empty."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, dry_run=False)

    with patch("discord_ferry.core.engine._rebuild_forum_indexes") as mock_rebuild:

        async def _channels_with_forum(
            config: FerryConfig,
            state: MigrationState,
            exports: list[Any],
            emit: EventCallback,
        ) -> None:
            state.forum_channel_members["forum-posts"] = ["ch1"]
            state.forum_category_names["forum-posts"] = "Posts"
            state.channel_map["ch1"] = "stoat-ch1"
            state.channel_map["forum-index-forum-posts"] = "stoat-idx-1"

        overrides = dict(_NOOP_OVERRIDES)
        overrides["channels"] = _channels_with_forum
        await run_migration(config, events.append, phase_overrides=overrides)

    mock_rebuild.assert_called_once()


@pytest.mark.parametrize("family", ["ordinary", "merged"])
@pytest.mark.parametrize("refail", [False, True])
@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("retry_permission_unit_boundary")
async def test_retry_delivery_uses_recorded_source_and_family(
    tmp_path: Path, family: str, refail: bool
) -> None:
    """Retry the recorded source and only rejected parts despite a colliding identifier."""
    from discord_ferry.errors import MessageSendFailure
    from discord_ferry.state import save_state

    config = _make_config(tmp_path, export_dir=tmp_path, message_rate_limit=0.0)
    destination = valid_stoat_id(2500)
    state = MigrationState(
        stoat_server_id=valid_stoat_id(900),
        channel_map={"100": destination, "300": valid_stoat_id(2501)},
        channel_high_water={"100": "1000", "200": "1000"},
    )
    parent = _export_for("100", name="general")
    selected = parent if family == "ordinary" else _export_for("200", name="thread")
    if family == "merged":
        selected.is_thread = True
        selected.parent_channel_name = "general"
    body = "selected ordinary body" if family == "ordinary" else "selected merged body " * 120
    selected.messages.append(_text_msg("50", body, "2024-01-15T12:00:00+00:00"))
    other = _export_for("300", name="other")
    other.messages.append(_text_msg("50", "wrong colliding body", "2024-01-15T12:00:00+00:00"))
    exports = [parent, selected, other] if family == "merged" else [selected, other]
    expected = messages_module._split_message(
        messages_module._build_content(selected.messages[0], state)
    )
    assert len(expected) == (1 if family == "ordinary" else 2)
    records: list[dict[str, str]] = []
    cached: set[str] = set()
    rejected = 0

    async def create(url, **kwargs):
        nonlocal rejected
        await asyncio.sleep(0)
        key = kwargs["headers"]["Idempotency-Key"]
        content = kwargs["json"]["content"]
        if key in cached:
            return CallbackResult(status=409, payload={"type": "DuplicateNonce"})
        cached.add(key)
        if content == expected[-1] and rejected < (2 if refail else 1):
            rejected += 1
            return CallbackResult(
                status=403, payload={"type": "MissingPermission", "permission": "SendMessage"}
            )
        row = {
            "_id": valid_stoat_id(2600 + len(records)),
            "channel": destination,
            "nonce": key,
            "content": content,
        }
        records.append(row)
        return CallbackResult(payload=row)

    url = f"{config.stoat_url}/channels/{destination}/messages"
    with aioresponses() as http:
        http.post(url, callback=create, repeat=True)
        http.get(f"{url}?limit=100&sort=Latest", payload=[], repeat=True)
        http.get(f"{config.stoat_url}/", payload={"features": {}}, repeat=True)
        async with aiohttp.ClientSession() as session:
            if family == "ordinary":
                with pytest.raises(MessageSendFailure):
                    await messages_module._process_message(
                        msg=selected.messages[0],
                        stoat_channel_id=destination,
                        config=config,
                        state=state,
                        session=session,
                        on_event=lambda event: None,
                        export_channel_id=selected.channel.id,
                    )
            else:
                resolved = await messages_module._process_merged_message(
                    export=selected,
                    msg=selected.messages[0],
                    stoat_channel_id=destination,
                    config=config,
                    state=state,
                    session=session,
                    on_event=lambda event: None,
                )
                assert not resolved
        assert len(state.failed_messages) == 1
        ref = state.failed_messages[0].delivery_ref
        assert ref is not None
        assert ref.source_channel_id == selected.channel.id
        assert ref.family == family
        save_state(state, tmp_path)
        state = load_state(tmp_path)
        await asyncio.wait_for(run_retry_failed(config, state, exports, lambda event: None), 5)
        if refail:
            assert len(state.failed_messages) == 1
            assert state.failed_messages[0].retry_count == 1
            assert state.failed_messages[0].delivery_ref == ref
            state = load_state(tmp_path)
            await asyncio.wait_for(run_retry_failed(config, state, exports, lambda event: None), 5)
    assert not state.failed_messages
    assert [row["content"] for row in records] == expected
    assert state.channel_high_water == {"100": "1000", "200": "1000"}
    if family == "ordinary":
        assert state.message_map["50"] == records[0]["_id"]
        assert state.channel_message_counts["100"] == 1
    else:
        assert "50" not in state.message_map


@pytest.mark.parametrize("case", ["positive", "missing", "ambiguous_source", "missing_receipt"])
@pytest.mark.usefixtures("retry_permission_unit_boundary")
async def test_retry_legacy_delivery_requires_existing_evidence(tmp_path: Path, case: str) -> None:
    """Old failure text and missing receipts never authorize a fresh message."""
    from discord_ferry.state import DeliveryRef, ensure_delivery_namespace

    config = _make_config(tmp_path, export_dir=tmp_path, message_rate_limit=0.0)
    destination = valid_stoat_id(2700)
    export = _export_for("100")
    export.messages.append(_text_msg("50", "legacy recovered body", "2024-01-15T12:00:00+00:00"))
    state = MigrationState(
        stoat_server_id=valid_stoat_id(900),
        channel_map={"100": destination},
        failed_messages=[
            FailedMessage("50", destination, "403 MissingPermission in old error text")
        ],
    )
    exports = [export]
    if case == "ambiguous_source":
        other = _export_for("200")
        other.messages.append(_text_msg("50", "other source body", "2024-01-15T12:00:00+00:00"))
        exports.append(other)
        state.channel_map["200"] = destination
    if case == "missing_receipt":
        state.failed_messages[0].delivery_ref = DeliveryRef("100", "50", destination, "ordinary")
        ensure_delivery_namespace(state, tmp_path, config.stoat_url)
    posted = []

    def create(url, **kwargs):
        posted.append(kwargs["json"]["content"])
        return CallbackResult(payload={"_id": valid_stoat_id(2702)})

    rows = (
        [
            {
                "_id": valid_stoat_id(2701),
                "channel": destination,
                "nonce": "ferry-50",
                "content": messages_module._build_content(export.messages[0], state),
                "attachments": [{"_id": "legacy_original_media"}],
                "embeds": [{"type": "Text", "media": {"_id": "legacy_embed_media"}}],
            }
        ]
        if case == "positive"
        else []
    )
    url = f"{config.stoat_url}/channels/{destination}/messages"
    with aioresponses() as http:
        http.get(f"{config.stoat_url}/", payload={"features": {}}, repeat=True)
        http.get(f"{url}?limit=100&sort=Latest", payload=rows, repeat=True)
        http.post(url, callback=create, repeat=True)
        await asyncio.wait_for(run_retry_failed(config, state, exports, lambda event: None), 5)
    assert posted == []
    if case == "positive":
        assert not state.failed_messages
        assert state.message_map["50"] == valid_stoat_id(2701)
        assert state.channel_message_counts["100"] == 1
        assert state.referenced_autumn_ids == {"legacy_original_media", "legacy_embed_media"}
    else:
        assert len(state.failed_messages) == 1
        assert not state.message_map
        if case != "missing_receipt":
            assert state.failed_messages[0].delivery_ref is None
        assert not list((tmp_path / "delivery-receipts").rglob("*.json"))


@pytest.mark.parametrize("family", ["ordinary", "merged"])
@pytest.mark.parametrize("found", [False, True])
@pytest.mark.usefixtures("publication_permission_collaborator")
async def test_incremental_legacy_delivery_requires_history(
    tmp_path: Path, family: str, found: bool
) -> None:
    """Incremental selection recovers legacy evidence without guessing a new attempt."""
    destination = valid_stoat_id(2800)
    source = "100" if family == "ordinary" else "200"
    config = _make_config(
        tmp_path,
        export_dir=tmp_path,
        incremental=True,
        message_rate_limit=0.0,
        thread_strategy="flatten" if family == "ordinary" else "merge",
    )
    state = MigrationState(
        stoat_server_id=valid_stoat_id(900),
        channel_map={"100": destination},
        channel_high_water={source: "100"},
        failed_messages=[FailedMessage("50", destination, "old failure without disposition")],
    )
    parent = _export_for("100", name="general")
    selected = parent if family == "ordinary" else _export_for("200", name="thread")
    selected.is_thread = family == "merged"
    selected.parent_channel_name = "general" if family == "merged" else ""
    selected.messages.extend(
        [
            _text_msg("50", "legacy selected body", "2024-01-15T12:00:00+00:00"),
            _text_msg("100", "already passed source", "2024-01-15T12:01:00+00:00"),
        ]
    )
    selected.message_count = 2
    posted = []

    def create(url, **kwargs):
        posted.append(kwargs["json"]["content"])
        return CallbackResult(payload={"_id": valid_stoat_id(2802)})

    nonce = "ferry-50" if family == "ordinary" else "ferry-merge-50"
    rows = (
        [
            {
                "_id": valid_stoat_id(2801),
                "channel": destination,
                "nonce": nonce,
                "content": messages_module._build_content(selected.messages[0], state),
            }
        ]
        if found
        else []
    )
    url = f"{config.stoat_url}/channels/{destination}/messages"
    with aioresponses() as http:
        http.get(f"{url}?limit=100&sort=Latest", payload=rows, repeat=True)
        http.post(url, callback=create, repeat=True)
        await messages_module.run_messages(
            config,
            state,
            [parent, selected] if family == "merged" else [selected],
            lambda event: None,
        )
    assert posted == []
    assert state.channel_high_water[source] == "100"
    assert len(state.failed_messages) == (0 if found else 1)
    if not found:
        assert state.failed_messages[0].delivery_ref is None
    if family == "ordinary" and found:
        assert state.message_map["50"] == valid_stoat_id(2801)
    elif family == "merged":
        assert "50" not in state.message_map


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("retry_permission_unit_boundary")
async def test_retry_merged_delivery_preserves_skipped_source_types(tmp_path: Path) -> None:
    """Explicit retry cannot bypass the merge loop's source-type exclusion."""
    config = _make_config(tmp_path, export_dir=tmp_path, message_rate_limit=0.0)
    destination = valid_stoat_id(2900)
    state = MigrationState(stoat_server_id=valid_stoat_id(900), channel_map={"100": destination})
    parent = _export_for("100", name="general")
    thread = _export_for("200", name="thread")
    thread.is_thread = True
    thread.parent_channel_name = "general"
    msg = _text_msg("50", "source body", "2024-01-15T12:00:00+00:00")
    thread.messages.append(msg)
    url = f"{config.stoat_url}/channels/{destination}/messages"
    with aioresponses() as http:
        http.post(
            url, status=403, payload={"type": "MissingPermission", "permission": "SendMessage"}
        )
        async with aiohttp.ClientSession() as session:
            assert not await messages_module._process_merged_message(
                export=thread,
                msg=msg,
                stoat_channel_id=destination,
                config=config,
                state=state,
                session=session,
                on_event=lambda event: None,
            )
    msg.type = "ThreadCreated"
    posted = []

    def create(url, **kwargs):
        posted.append(kwargs["json"]["content"])
        return CallbackResult(payload={"_id": valid_stoat_id(2901)})

    with aioresponses() as http:
        http.get(f"{config.stoat_url}/", payload={"features": {}})
        http.post(url, callback=create)
        await run_retry_failed(config, state, [parent, thread], lambda event: None)
    assert posted == []
    assert len(state.failed_messages) == 1
    assert state.failed_messages[0].retry_count == 1


@pytest.mark.usefixtures("retry_permission_unit_boundary")
async def test_retry_delivery_duplicate_source_scan_keeps_bounded_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ambiguity needs two candidates, not every duplicate in a streamed export."""
    import weakref

    destination = valid_stoat_id(2950)
    config = _make_config(tmp_path, export_dir=tmp_path)
    state = MigrationState(
        channel_map={"100": destination},
        failed_messages=[FailedMessage("50", destination, "old failure")],
    )
    export = _export_for("100")
    export.json_path = tmp_path / "source.json"
    observed = []

    def messages(path):
        for index in range(50):
            msg = _text_msg("50", f"duplicate body {index}", "2024-01-15T12:00:00+00:00")
            observed.append(weakref.ref(msg))
            yield msg
            assert sum(reference() is not None for reference in observed) <= 3, (
                "Retry scan retained an unbounded set of duplicate source messages"
            )

    monkeypatch.setattr(engine_module, "stream_messages", messages)
    with aioresponses() as http:
        http.get(f"{config.stoat_url}/", payload={"features": {}})
        await run_retry_failed(config, state, [export], lambda event: None)
        assert all(method == "GET" for method, _ in http.requests)
    assert len(observed) == 50
    assert len(state.failed_messages) == 1
    assert not state.message_map


@pytest.mark.parametrize("family", ["ordinary", "merged"])
@pytest.mark.parametrize("outcome", ["verified", "partial", "unresolved"])
@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("retry_permission_unit_boundary")
async def test_retry_delivery_outcome_counts_selected_source(
    tmp_path: Path, family: str, outcome: str
) -> None:
    destination = valid_stoat_id(3750)
    source = "100" if family == "ordinary" else "200"
    export = _export_for(source)
    export.is_thread = family == "merged"
    export.parent_channel_name = "general" if family == "merged" else ""
    export.messages.append(
        _text_msg(
            "20",
            "source " + "p" * 2500 if outcome == "partial" else "source",
            "2024-01-15T12:00:00+00:00",
        )
    )
    exports = [export] if family == "ordinary" else [_export_for("100", name="general"), export]
    config = _make_config(tmp_path, export_dir=tmp_path, message_rate_limit=0.0)
    state = MigrationState(
        channel_map={"100": destination},
        failed_messages=[FailedMessage("20", destination, "original failure")],
    )
    await seed_rejected_messages(config, state, exports, family=family)
    events: list[MigrationEvent] = []

    def create(url, **kwargs):
        content = kwargs["json"]["content"]
        if outcome == "unresolved" or (outcome == "partial" and content.startswith("[continued")):
            return CallbackResult(
                status=403, payload={"type": "MissingPermission", "permission": "SendMessage"}
            )
        return CallbackResult(payload={"_id": valid_stoat_id(3751)})

    with aioresponses() as http:
        http.post(f"https://api.test/channels/{destination}/messages", callback=create, repeat=True)
        await run_retry_failed(config, state, exports, events.append, _upload_limits_ready=True)
    completed = next(
        event for event in events if event.phase == "retry" and event.status == "completed"
    )
    expected = {"verified": 0, "partial": 0, "unresolved": 0}
    expected[outcome] = 1
    assert completed.detail is not None
    assert completed.detail["delivery"] == expected
    assert len(state.failed_messages) == (0 if outcome == "verified" else 1)


@pytest.mark.parametrize("partial_then_drained", [False, True])
@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_delivery_outcome_counts_real_tail_and_retry_drain(
    tmp_path: Path, partial_then_drained: bool
) -> None:
    config = _make_repair_config(tmp_path)
    destination = valid_stoat_id(3780)
    state = MigrationState(
        stoat_server_id=R_SERVER,
        channel_map={R_D_CHANNEL: destination},
        created_channel_names={R_D_CHANNEL: "general"},
        channel_high_water={R_D_CHANNEL: "20"},
        failed_messages=[FailedMessage("20", destination, "old failure")],
    )
    export = _export_for(R_D_CHANNEL)
    export.messages.append(
        _text_msg(
            "20",
            "tail body " + "p" * 2500 if partial_then_drained else "tail body",
            "2024-01-15T12:00:00+00:00",
        )
    )
    report = CheckReport()
    report.add(
        name=f"tail:{R_D_CHANNEL}",
        status="fail",
        kind="tail_absent",
        detail="confirmed missing",
        discord_id=R_D_CHANNEL,
        stoat_id=destination,
    )
    events: list[MigrationEvent] = []
    rejected = False
    posts = []

    def create(url, **kwargs):
        nonlocal rejected
        content = kwargs["json"]["content"]
        if partial_then_drained and content.startswith("[continued") and not rejected:
            rejected = True
            return CallbackResult(
                status=403, payload={"type": "MissingPermission", "permission": "SendMessage"}
            )
        posts.append(content)
        return CallbackResult(payload={"_id": valid_stoat_id(3780 + len(posts))})

    with (
        patch("discord_ferry.migrator.verify.run_check", new=AsyncMock(return_value=report)),
        aioresponses() as http,
    ):
        _register_repair_server_reads(http, _server_with_channels(), repeat=True)
        http.get(f"{BASE_URL}/", payload={"features": {}}, repeat=True)
        http.post(
            f"{BASE_URL}/channels/{destination}/messages",
            callback=create,
            repeat=True,
        )
        http.get(
            f"{BASE_URL}/channels/{destination}/messages?limit=100&sort=Latest",
            payload=[],
            repeat=True,
        )
        outcome = await run_repair(config, state, [export], events.append)
    assert not state.failed_messages
    completed_events = [
        event for event in events if event.phase == "repair" and event.status == "completed"
    ]
    assert len(completed_events) == 1
    completed = completed_events[0]
    assert completed.detail is not None
    assert completed.detail["delivery"] == {"verified": 1, "partial": 0, "unresolved": 0}
    assert len(outcome.restored_tails) == (0 if partial_then_drained else 1)
    expected_parts = messages_module._split_message(
        messages_module._build_content(export.messages[0], state)
    )
    assert sorted(posts) == sorted(expected_parts)


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
@pytest.mark.usefixtures("publication_permission_collaborator")
async def test_engine_delivery_outcome_preserves_visited_progress(tmp_path: Path) -> None:
    export_dir = tmp_path / "exports"
    export_dir.mkdir()
    messages = [
        _dce_msg_dict("10", "verified-body"),
        _dce_msg_dict("20", "partial-body " + "p" * 2500),
        _dce_msg_dict("30", "unresolved-body"),
    ]
    for message in messages:
        message["author"]["id"] = "900000000000000004"
    _write_dce_json(export_dir, "100", messages)
    destination = valid_stoat_id(3700)
    records: list[str] = []
    events: list[MigrationEvent] = []

    async def channels(config, state, exports, emit):
        state.stoat_server_id = valid_stoat_id(900)
        state.channel_map["100"] = destination

    def create(url, **kwargs):
        content = kwargs["json"]["content"]
        if "unresolved-body" in content or content.startswith("[continued"):
            return CallbackResult(
                status=403, payload={"type": "MissingPermission", "permission": "SendMessage"}
            )
        records.append(content)
        return CallbackResult(payload={"_id": valid_stoat_id(3710 + len(records))})

    with aioresponses() as http:
        http.get("https://api.test/", payload={"features": {}}, repeat=True)
        http.post(f"https://api.test/channels/{destination}/messages", callback=create, repeat=True)
        state = await run_migration(
            _make_config(
                tmp_path,
                export_dir=export_dir,
                message_rate_limit=0.0,
                create_invite=False,
                validate_after=False,
            ),
            events.append,
            phase_overrides={
                **_NOOP_OVERRIDES,
                "channels": channels,
                "messages": messages_module.run_messages,
            },
        )
    completed = next(
        event for event in events if event.phase == "messages" and event.status == "completed"
    )
    assert completed.detail is not None
    assert completed.detail["delivery"] == {"verified": 1, "partial": 1, "unresolved": 1}
    assert len(records) == 2
    assert len(state.failed_messages) == 2
    visited = [event for event in events if event.phase == "messages" and event.total > 0]
    assert visited[-1].current == visited[-1].total == 3


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
@pytest.mark.usefixtures("publication_permission_collaborator")
async def test_incremental_engine_delivery_carries_rejection_and_namespace(tmp_path: Path) -> None:
    """Real engine initialization carries a rejection, then unchanged incremental posts nothing."""
    export_dir = tmp_path / "exports"
    export_dir.mkdir()
    destination = valid_stoat_id(3000)
    records: list[dict[str, str]] = []
    cached: set[str] = set()
    rejected = False

    def source_message(message_id, body):
        message = _dce_msg_dict(message_id, body)
        message["author"]["id"] = "900000000000000004"
        return message

    original = [source_message("50", "rejected body"), source_message("100", "later body")]
    _write_dce_json(export_dir, "100", original)

    async def channels(config, state, exports, emit):
        state.stoat_server_id = valid_stoat_id(900)
        state.channel_map["100"] = destination

    overrides = {**_NOOP_OVERRIDES, "channels": channels, "messages": messages_module.run_messages}

    def create(url, **kwargs):
        nonlocal rejected
        key = kwargs["headers"]["Idempotency-Key"]
        content = kwargs["json"]["content"]
        if key in cached:
            return CallbackResult(status=409, payload={"type": "DuplicateNonce"})
        cached.add(key)
        if "rejected body" in content and not rejected:
            rejected = True
            return CallbackResult(
                status=403, payload={"type": "MissingPermission", "permission": "SendMessage"}
            )
        row = {
            "_id": valid_stoat_id(3100 + len(records)),
            "channel": destination,
            "nonce": key,
            "content": content,
        }
        records.append(row)
        return CallbackResult(payload=row)

    with aioresponses() as http:
        http.get("https://api.test/", payload={"features": {}}, repeat=True)
        http.post(f"https://api.test/channels/{destination}/messages", callback=create, repeat=True)
        config = _make_config(
            tmp_path,
            export_dir=export_dir,
            message_rate_limit=0.0,
            create_invite=False,
            validate_after=False,
        )
        first = await run_migration(config, lambda event: None, phase_overrides=overrides)
        assert len(first.failed_messages) == 1
        assert first.failed_messages[0].delivery_ref is not None
        namespace = first.delivery_namespace
        first_id = first.message_map["100"]
        _write_dce_json(export_dir, "100", [*original, source_message("150", "new body")])
        incremental = dataclasses.replace(config, incremental=True)
        second = await run_migration(incremental, lambda event: None, phase_overrides=overrides)
        assert not second.failed_messages
        assert second.delivery_namespace == namespace
        assert second.message_map["100"] == first_id
        assert set(second.message_map) == {"50", "100", "150"}
        assert second.channel_message_counts["100"] == 3
        assert len(records) == 3
        cached.clear()
        third = await run_migration(incremental, lambda event: None, phase_overrides=overrides)
    assert third.delivery_namespace == namespace
    assert not third.failed_messages
    assert third.channel_message_counts["100"] == 3
    assert len(records) == 3
    assert not cached


@pytest.mark.parametrize("family", ["ordinary", "merged"])
@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("retry_permission_unit_boundary")
async def test_retry_delivery_checkpoint_removes_resolved_failure_before_retirement(
    tmp_path: Path, family: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A successful mid-channel checkpoint cannot leave a failure whose receipt it retired."""
    from discord_ferry.state import save_state

    class Interrupted(BaseException):
        pass

    destination = valid_stoat_id(3200)
    source = "100" if family == "ordinary" else "200"
    config = _make_config(
        tmp_path,
        export_dir=tmp_path,
        incremental=True,
        checkpoint_interval=1,
        message_rate_limit=0.0,
    )
    export = _export_for(source, name="general" if family == "ordinary" else "thread")
    export.is_thread = family == "merged"
    export.parent_channel_name = "general" if family == "merged" else ""
    export.messages.extend(
        [
            _text_msg("20", "corrected body", "2024-01-15T12:00:00+00:00"),
            _text_msg("30", "later body", "2024-01-15T12:01:00+00:00"),
        ]
    )
    state = MigrationState(
        stoat_server_id=valid_stoat_id(900),
        channel_map={"100": destination},
        channel_high_water={source: "10"},
        failed_messages=[FailedMessage("20", destination, "old failure")],
    )
    await seed_rejected_messages(config, state, [export], family=family)
    ref = state.failed_messages[0].delivery_ref
    assert ref is not None
    unrelated = [
        FailedMessage(
            "20",
            destination,
            "other source",
            delivery_ref=dataclasses.replace(ref, source_channel_id="999"),
        ),
        FailedMessage(
            "20",
            destination,
            "other family",
            delivery_ref=dataclasses.replace(
                ref, family="merged" if family == "ordinary" else "ordinary"
            ),
        ),
        FailedMessage(
            "20",
            valid_stoat_id(3202),
            "other destination",
            delivery_ref=dataclasses.replace(ref, destination_channel_id=valid_stoat_id(3202)),
        ),
    ]
    state.failed_messages.extend(unrelated)

    async def create(url, **kwargs):
        if family == "merged":
            await asyncio.sleep(5.01)  # Exercise the existing real five-second checkpoint floor.
        return CallbackResult(payload={"_id": valid_stoat_id(3201)})

    with aioresponses() as http:
        http.post(f"{config.stoat_url}/channels/{destination}/messages", callback=create)
        if family == "ordinary":
            result = messages_module.ChannelResult(channel_id=source)
            async with aiohttp.ClientSession() as session:
                assert await messages_module._process_message(
                    msg=export.messages[0],
                    stoat_channel_id=destination,
                    config=config,
                    state=state,
                    session=session,
                    on_event=lambda event: None,
                    channel_result=result,
                    export_channel_id=source,
                    retry_failure=state.failed_messages[0],
                    allow_rejected_retry=True,
                )
            messages_module._merge_channel_result(state, result)
            save_state(state, tmp_path)
        else:

            def checkpoint_then_interrupt(current, output_dir):
                save_state(current, output_dir)
                raise Interrupted("process stopped after durable mid-thread checkpoint")

            monkeypatch.setattr(messages_module, "save_state", checkpoint_then_interrupt)
            with pytest.raises(Interrupted):
                await messages_module._merge_threads(
                    [export], config, state, lambda event: None, {"general": destination}
                )
    resumed = load_state(tmp_path)
    assert delivery_module.read_delivery_receipt(resumed, tmp_path, ref) is None
    if family == "merged":
        assert resumed.channel_message_offsets[source] == "20"
    assert resumed.failed_messages == unrelated


async def test_forum_index_rebuild_skipped_when_dry_run(tmp_path: Path) -> None:
    """_rebuild_forum_indexes is NOT called in dry_run mode."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, dry_run=True, skip_threads=True)

    with patch("discord_ferry.core.engine._rebuild_forum_indexes") as mock_rebuild:

        async def _channels_with_forum(
            config: FerryConfig,
            state: MigrationState,
            exports: list[Any],
            emit: EventCallback,
        ) -> None:
            state.forum_channel_members["forum-posts"] = ["ch1"]

        overrides = dict(_NOOP_OVERRIDES)
        overrides["channels"] = _channels_with_forum
        await run_migration(config, events.append, phase_overrides=overrides)

    mock_rebuild.assert_not_called()


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("forum_permission_unit_boundary")
async def test_forum_index_rebuild_uses_actual_message_counts(tmp_path: Path) -> None:
    """_rebuild_forum_indexes uses state.channel_message_counts for per-post counts."""
    from discord_ferry.core.engine import _rebuild_forum_indexes

    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(
        stoat_server_id="stoat-srv",
        forum_channel_members={"forum-news": ["disc-ch1", "disc-ch2"]},
        forum_category_names={"forum-news": "News"},
        channel_map={
            "disc-ch1": "stoat-ch1",
            "disc-ch2": "stoat-ch2",
            "forum-index-forum-news": "01J5T000000000000000002300",
        },
        channel_message_counts={"disc-ch1": 42, "disc-ch2": 7},
    )

    with aioresponses() as mock:
        mock.post(
            "https://api.test/channels/01J5T000000000000000002300/messages",
            payload={"_id": "01J5T000000000000000002301"},
        )
        mock.post(
            "https://api.test/channels/01J5T000000000000000002300/messages/01J5T000000000000000002301/pin",
            payload={},
        )
        import aiohttp

        async with aiohttp.ClientSession() as session:
            config.session = session
            await _rebuild_forum_indexes(config, state, events.append)

    sent_content = [
        e.message for e in events if e.phase == "report" and "Rebuilt" in (e.message or "")
    ]
    assert len(sent_content) == 1
    assert "News" in sent_content[0]


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("forum_permission_unit_boundary")
async def test_rebuild_one_forum_index_matches_loop(tmp_path: Path) -> None:
    """SC-3 helper parity: the per-forum helper sends and pins the index and records its id."""
    from discord_ferry.core.engine import _rebuild_one_forum_index

    config = _make_config(tmp_path)
    state = MigrationState(
        stoat_server_id="stoat-srv",
        forum_channel_members={"forum-news": ["d1"]},
        forum_category_names={"forum-news": "News"},
        channel_map={"d1": "s1", "forum-index-forum-news": "01J5T000000000000000002300"},
        channel_message_counts={"d1": 3},
    )
    with aioresponses() as mock:
        mock.post(
            "https://api.test/channels/01J5T000000000000000002300/messages",
            payload={"_id": "01J5T000000000000000002302"},
        )
        mock.post(
            "https://api.test/channels/01J5T000000000000000002300/messages/01J5T000000000000000002302/pin",
            payload={},
        )
        async with aiohttp.ClientSession() as session:
            await _rebuild_one_forum_index(session, config, state, "forum-news", lambda e: None)
    assert state.forum_index_message_ids["forum-news"] == "01J5T000000000000000002302"


@pytest.mark.usefixtures("forum_permission_unit_boundary")
@pytest.mark.parametrize(("force_new", "phase"), [(False, "report"), (True, "repair")])
async def test_forum_index_slowmode_wait_reports_rebuild_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded_sleeps: list[float],
    force_new: bool,
    phase: str,
) -> None:
    """Both rebuilt forum-index sends report the phase and index-channel name."""
    from discord_ferry.migrator.delivery import DeliveryResult
    from discord_ferry.state import DeliveryToken

    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, upload_delay=0)
    index_id = "01J5T000000000000000002300"
    message_id = "01J5T000000000000000002301"
    state = MigrationState(
        stoat_server_id="stoat-srv",
        forum_channel_members={"forum-news": ["d1"]},
        forum_category_names={"forum-news": "News"},
        channel_map={"d1": "s1", "forum-index-forum-news": index_id},
        channel_message_counts={"d1": 3},
    )

    async def deliver_index(*, on_slowmode_wait, **_kwargs):
        await on_slowmode_wait(29)
        return DeliveryResult(
            message_id,
            (),
            DeliveryToken("2" * 64, "3" * 64),
            True,
            False,
        )

    monkeypatch.setattr(engine_module, "deliver_part", deliver_index)
    with aioresponses() as remote:
        remote.post(f"{config.stoat_url}/channels/{index_id}/messages/{message_id}/pin", payload={})
        async with aiohttp.ClientSession() as session:
            await engine_module._rebuild_one_forum_index(
                session,
                config,
                state,
                "forum-news",
                events.append,
                phase=phase,
                force_new=force_new,
            )

    assert [
        (event.phase, event.status, event.channel_name, event.detail)
        for event in events
        if event.status == "notice"
    ] == [
        (
            phase,
            "notice",
            "News-index",
            {"kind": "slowmode_wait", "retry_after_seconds": 29},
        )
    ]
    # The handler still waits the 29 s it reported, now against a recorded sleep.
    assert 29 in recorded_sleeps


@pytest.mark.usefixtures("forum_permission_unit_boundary")
async def test_rebuild_one_forum_index_zero_posts_no_keyerror(tmp_path: Path) -> None:
    """SC-I3: a forum with no forum_channel_members entry rebuilds to the no-posts body."""
    from discord_ferry.core.engine import _rebuild_one_forum_index

    config = _make_config(tmp_path)
    state = MigrationState(
        stoat_server_id="stoat-srv",
        forum_category_names={"forum-empty": "Empty"},
        channel_map={"forum-index-forum-empty": "idx"},
        forum_index_message_ids={"forum-empty": "old-msg"},
    )
    with aioresponses() as mock:
        mock.patch("https://api.test/channels/idx/messages/old-msg", payload={})
        async with aiohttp.ClientSession() as session:
            # forum_channel_members has no "forum-empty" key: a subscript would KeyError.
            await _rebuild_one_forum_index(session, config, state, "forum-empty", lambda e: None)


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("forum_permission_unit_boundary")
async def test_rebuild_conflict_without_history_stays_unresolved(tmp_path: Path) -> None:
    """A bare conflict cannot establish index presence or authorize a replacement."""
    from discord_ferry.core.engine import _rebuild_one_forum_index

    config = _make_config(tmp_path)
    state = MigrationState(
        stoat_server_id="s",
        forum_channel_members={"f": ["d1"]},
        forum_category_names={"f": "F"},
        channel_map={"d1": "s1", "forum-index-f": "01J5T000000000000000002300"},
    )
    with aioresponses() as mock:
        mock.post(
            "https://api.test/channels/01J5T000000000000000002300/messages",
            status=409,
            payload={"type": "DuplicateNonce", "location": "x:1:1"},
        )
        mock.get(
            "https://api.test/channels/01J5T000000000000000002300/messages?limit=100&sort=Latest",
            payload=[],
        )
        async with aiohttp.ClientSession() as session:
            await _rebuild_one_forum_index(session, config, state, "f", lambda e: None)
    assert not state.forum_index_present_unknown_id
    assert "f" not in state.forum_index_message_ids
    source_id = hashlib.sha256(b"f").hexdigest()
    ref = delivery_module.DeliveryRef(
        source_id, source_id, "01J5T000000000000000002300", "forum_index"
    )
    receipt = delivery_module.read_delivery_receipt(state, tmp_path, ref)
    assert receipt is not None
    assert receipt.parts[0].status == "uncertain"


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("forum_permission_unit_boundary")
async def test_rebuild_recovers_id_from_unique_nonce_history(tmp_path: Path) -> None:
    """A new-format conflict resolves through exact nonce history, then edits and pins."""
    from discord_ferry.core.engine import _rebuild_one_forum_index

    config = _make_config(tmp_path)
    state = MigrationState(
        stoat_server_id="s",
        forum_channel_members={"f": ["d1"]},
        forum_category_names={"f": "F"},
        channel_map={"d1": "s1", "forum-index-f": "01J5T000000000000000002300"},
    )
    source_id = hashlib.sha256(b"f").hexdigest()
    ref = delivery_module.DeliveryRef(
        source_id, source_id, "01J5T000000000000000002300", "forum_index"
    )

    def history(*args, **kwargs):
        return CallbackResult(
            payload=[
                {
                    "_id": "01J5T000000000000000002303",
                    "channel": ref.destination_channel_id,
                    "nonce": delivery_module.delivery_key(state.delivery_namespace, ref, 0, 0),
                }
            ]
        )

    with aioresponses() as mock:
        mock.post(
            "https://api.test/channels/01J5T000000000000000002300/messages",
            status=409,
            payload={"type": "DuplicateNonce", "location": "x:1:1"},
        )
        mock.get(
            "https://api.test/channels/01J5T000000000000000002300/messages?limit=100&sort=Latest",
            callback=history,
        )
        mock.patch(
            "https://api.test/channels/01J5T000000000000000002300/messages/01J5T000000000000000002303",
            payload={},
        )
        mock.post(
            "https://api.test/channels/01J5T000000000000000002300/messages/01J5T000000000000000002303/pin",
            payload={},
        )
        async with aiohttp.ClientSession() as session:
            await _rebuild_one_forum_index(session, config, state, "f", lambda e: None)
    assert state.forum_index_message_ids["f"] == "01J5T000000000000000002303"
    assert "f" not in state.forum_index_present_unknown_id


@pytest.mark.usefixtures("forum_permission_unit_boundary")
async def test_rebuild_skips_marked_forum(tmp_path: Path) -> None:
    """A marked forum with no recoverable pinned message skips and warns."""
    from discord_ferry.core.engine import _rebuild_one_forum_index

    config = _make_config(tmp_path)
    events: list[MigrationEvent] = []
    state = MigrationState(
        stoat_server_id="s",
        forum_channel_members={"f": ["d1"]},
        forum_category_names={"f": "F"},
        channel_map={"forum-index-f": "idx"},
        forum_index_present_unknown_id={"f"},
    )
    with aioresponses() as mock:
        mock.post("https://api.test/channels/idx/search", payload=[])
        async with aiohttp.ClientSession() as session:
            await _rebuild_one_forum_index(session, config, state, "f", events.append)
    assert [(e.phase, e.status, e.message) for e in events] == [
        (
            "report",
            "warning",
            "Forum index for 'F' exists but its message id is unknown; "
            "its counts were not refreshed.",
        )
    ]
    assert state.forum_index_present_unknown_id == {"f"}


@pytest.mark.usefixtures("forum_permission_unit_boundary")
async def test_rebuild_recovers_id_from_marked_forum(tmp_path: Path) -> None:
    """A marked forum recovers the id from pinned messages on a subsequent run (#561)."""
    from discord_ferry.core.engine import _rebuild_one_forum_index

    config = _make_config(tmp_path)
    state = MigrationState(
        stoat_server_id="s",
        forum_channel_members={"f": ["d1"]},
        forum_category_names={"f": "F"},
        channel_map={"d1": "s1", "forum-index-f": "idx"},
        forum_index_present_unknown_id={"f"},
    )
    with aioresponses() as mock:
        mock.post(
            "https://api.test/channels/idx/search",
            payload=[{"_id": "recovered", "content": "**Forum: F** old content"}],
        )
        mock.patch("https://api.test/channels/idx/messages/recovered", payload={})
        async with aiohttp.ClientSession() as session:
            await _rebuild_one_forum_index(session, config, state, "f", lambda e: None)
    assert state.forum_index_message_ids["f"] == "recovered"
    assert "f" not in state.forum_index_present_unknown_id


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("forum_permission_unit_boundary")
async def test_rebuild_success_never_leaves_forum_in_both(tmp_path: Path) -> None:
    """SC-1.5: after a successful send, the id map and the marker set stay disjoint."""
    from discord_ferry.core.engine import _rebuild_one_forum_index

    config = _make_config(tmp_path)
    state = MigrationState(
        stoat_server_id="s",
        forum_channel_members={"f": ["d1"]},
        forum_category_names={"f": "F"},
        channel_map={"d1": "s1", "forum-index-f": "01J5T000000000000000002300"},
    )
    with aioresponses() as mock:
        mock.post(
            "https://api.test/channels/01J5T000000000000000002300/messages",
            payload={"_id": "01J5T000000000000000002304"},
        )
        mock.post(
            "https://api.test/channels/01J5T000000000000000002300/messages/01J5T000000000000000002304/pin",
            payload={},
        )
        async with aiohttp.ClientSession() as session:
            await _rebuild_one_forum_index(session, config, state, "f", lambda e: None)
    assert state.forum_index_message_ids["f"] == "01J5T000000000000000002304"
    assert set(state.forum_index_message_ids) & state.forum_index_present_unknown_id == set()


# ---------------------------------------------------------------------------
# S16: Orphan Autumn upload cleanup
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_cleanup_orphans_logs_unreferenced_uploads(tmp_path: Path) -> None:
    """When cleanup_orphans=True, unreferenced uploads are added to state.warnings."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, cleanup_orphans=True, dry_run=False)

    async def _messages_with_orphans(
        config: FerryConfig,
        state: MigrationState,
        exports: list[Any],
        emit: EventCallback,
    ) -> None:
        state.autumn_uploads = {"aut1": "att1", "aut2": "att2", "aut3": "att3"}
        state.referenced_autumn_ids = {"aut1"}  # aut2 and aut3 are orphans

    overrides = dict(_NOOP_OVERRIDES)
    overrides["messages"] = _messages_with_orphans
    state = await run_migration(config, events.append, phase_overrides=overrides)

    orphan_warnings = [w for w in state.warnings if w.get("type") == "orphan_detected"]
    assert len(orphan_warnings) == 2
    orphan_ids = {w["message"].split(": ")[-1] for w in orphan_warnings}
    assert orphan_ids == {"aut2", "aut3"}


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_cleanup_orphans_skipped_when_flag_false(tmp_path: Path) -> None:
    """When cleanup_orphans=False (default), no orphan warnings are emitted."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, cleanup_orphans=False)

    async def _messages_with_orphans(
        config: FerryConfig,
        state: MigrationState,
        exports: list[Any],
        emit: EventCallback,
    ) -> None:
        state.autumn_uploads = {"aut1": "att1"}
        state.referenced_autumn_ids = set()

    overrides = dict(_NOOP_OVERRIDES)
    overrides["messages"] = _messages_with_orphans
    state = await run_migration(config, events.append, phase_overrides=overrides)

    orphan_warnings = [w for w in state.warnings if w.get("type") == "orphan_detected"]
    assert len(orphan_warnings) == 0


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_cleanup_orphans_emits_cleanup_event(tmp_path: Path) -> None:
    """cleanup_orphans emits a 'cleanup' phase event with orphan count."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, cleanup_orphans=True, dry_run=False)

    async def _messages_with_orphans(
        config: FerryConfig,
        state: MigrationState,
        exports: list[Any],
        emit: EventCallback,
    ) -> None:
        state.autumn_uploads = {"aut1": "att1", "aut2": "att2"}
        state.referenced_autumn_ids = set()

    overrides = dict(_NOOP_OVERRIDES)
    overrides["messages"] = _messages_with_orphans
    await run_migration(config, events.append, phase_overrides=overrides)

    cleanup_events = [e for e in events if e.phase == "cleanup"]
    assert len(cleanup_events) == 1
    assert "2" in cleanup_events[0].message


# ---------------------------------------------------------------------------
# S17: Migration lock
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_migration_lock_acquired_on_existing_server(tmp_path: Path) -> None:
    """Lock is acquired (api_edit_server called) when server_id is provided."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, server_id="srv-001", dry_run=False)

    with (
        patch("discord_ferry.core.engine.api_fetch_server") as mock_fetch,
        patch("discord_ferry.core.engine.api_edit_server") as mock_edit,
    ):
        mock_fetch.return_value = {"_id": "srv-001", "description": ""}
        await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)

    # api_edit_server should be called at least once to acquire the lock
    assert mock_edit.call_count >= 1


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_migration_lock_not_acquired_without_server_id(tmp_path: Path) -> None:
    """Lock is NOT acquired when no server_id is configured."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, server_id=None, dry_run=False)

    with patch("discord_ferry.core.engine.api_edit_server") as mock_edit:
        await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)

    # api_edit_server should not be called for lock purposes (no server_id)
    mock_edit.assert_not_called()


async def test_migration_lock_raises_on_active_lock(tmp_path: Path) -> None:
    """MigrationError raised when a live lock is found and force_unlock=False."""
    import time

    import aiohttp

    from discord_ferry.core.engine import _acquire_migration_lock
    from discord_ferry.errors import MigrationError

    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, server_id="srv-001", force_unlock=False)
    state = MigrationState()

    fresh_ts = int(time.time()) - 60  # lock from 60 seconds ago (< 24h)
    lock_desc = f"[FERRY_LOCK:{fresh_ts}:other-host]"

    with aioresponses() as mock:
        mock.get(
            "https://api.test/servers/srv-001",
            payload={"_id": "srv-001", "description": lock_desc},
        )
        async with aiohttp.ClientSession() as session:
            with pytest.raises(MigrationError, match="Another migration is in progress"):
                await _acquire_migration_lock(config, state, session, events.append)


async def test_migration_lock_overrides_expired_lock(tmp_path: Path) -> None:
    """Expired lock (>24h) is overridden with a warning."""
    import time

    import aiohttp

    from discord_ferry.core.engine import _acquire_migration_lock

    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, server_id="srv-001", force_unlock=False)
    state = MigrationState()

    old_ts = int(time.time()) - (25 * 3600)  # lock from 25 hours ago
    lock_desc = f"[FERRY_LOCK:{old_ts}:old-host]"

    with aioresponses() as mock:
        mock.get(
            "https://api.test/servers/srv-001",
            payload={"_id": "srv-001", "description": lock_desc},
        )
        mock.patch(
            "https://api.test/servers/srv-001",
            payload={"_id": "srv-001"},
        )
        async with aiohttp.ClientSession() as session:
            result = await _acquire_migration_lock(config, state, session, events.append)

    assert result is True
    lock_warnings = [w for w in state.warnings if w.get("type") == "lock_expired"]
    assert len(lock_warnings) == 1


# ---------------------------------------------------------------------------
# Post-migration invite generation (T8)
# ---------------------------------------------------------------------------

from discord_ferry.core.engine import _generate_invite, _select_invite_channel  # noqa: E402


def _text_channel_export(channel_id: str, ch_type: int = 0, is_thread: bool = False) -> DCEExport:
    return DCEExport(
        guild=DCEGuild(id="g", name="G"),
        channel=DCEChannel(id=channel_id, type=ch_type, name=f"c-{channel_id}"),
        messages=[],
        message_count=0,
        is_thread=is_thread,
    )


def _exports_with_text_channel(channel_id: str) -> list[DCEExport]:
    return [_text_channel_export(channel_id, ch_type=0)]


def _exports_voice_and_forum(voice_id: str, forum_id: str) -> list[DCEExport]:
    return [
        _text_channel_export(voice_id, ch_type=2),
        _text_channel_export(forum_id, ch_type=15),
    ]


def _exports_voice_only(voice_id: str) -> list[DCEExport]:
    return [_text_channel_export(voice_id, ch_type=2)]


async def test_generate_invite_happy(tmp_path: Path) -> None:
    config = _make_config(tmp_path, create_invite=True)
    state = MigrationState(stoat_server_id="srv1", channel_map={"d_ch": "s_ch"})
    exports = _exports_with_text_channel("d_ch")
    with aioresponses() as m:
        m.get("https://api.test/", payload={"app": "https://app.test", "features": {}})
        m.post("https://api.test/channels/s_ch/invites", payload={"_id": "inv_X"})
        await _generate_invite(config, state, exports, lambda _e: None)
    assert state.invite_code == "inv_X"
    assert state.invite_url == "https://app.test/invite/inv_X"


async def test_generate_invite_bare_code_when_no_app(tmp_path: Path) -> None:
    config = _make_config(tmp_path, create_invite=True)
    state = MigrationState(stoat_server_id="srv1", channel_map={"d_ch": "s_ch"})
    exports = _exports_with_text_channel("d_ch")
    with aioresponses() as m:
        m.get("https://api.test/", payload={"features": {}})  # no "app"
        m.post("https://api.test/channels/s_ch/invites", payload={"_id": "inv_Y"})
        await _generate_invite(config, state, exports, lambda _e: None)
    assert state.invite_code == "inv_Y"
    assert state.invite_url == ""


async def test_generate_invite_idempotent(tmp_path: Path) -> None:
    """An already-populated invite_code → no POST (SC-15). The internal guard
    short-circuits, so no aioresponses mock is registered (a POST would raise)."""
    config = _make_config(tmp_path, create_invite=True)
    state = MigrationState(
        stoat_server_id="srv1", channel_map={"d_ch": "s_ch"}, invite_code="inv_done"
    )
    exports = _exports_with_text_channel("d_ch")
    with aioresponses():
        # No invite mock registered — if a POST fires, aioresponses raises.
        await _generate_invite(config, state, exports, lambda _e: None)
    assert state.invite_code == "inv_done"


async def test_generate_invite_failure_non_fatal(tmp_path: Path) -> None:
    config = _make_config(tmp_path, create_invite=True)
    state = MigrationState(stoat_server_id="srv1", channel_map={"d_ch": "s_ch"})
    exports = _exports_with_text_channel("d_ch")
    with aioresponses() as m:
        m.get("https://api.test/", payload={"app": "https://app.test"})
        m.post("https://api.test/channels/s_ch/invites", status=500, repeat=True)
        await _generate_invite(config, state, exports, lambda _e: None)  # must not raise
    assert state.invite_code == ""
    assert any(w.get("type") == "invite_failed" for w in state.warnings)


def test_select_invite_channel_prefers_forum_over_voice(tmp_path: Path) -> None:
    config = _make_config(tmp_path)
    state = MigrationState(channel_map={"d_voice": "s_voice", "d_forum": "s_forum"})
    exports = _exports_voice_and_forum("d_voice", "d_forum")
    assert _select_invite_channel(config, state, exports) == "s_forum"


def test_select_invite_channel_none_when_only_voice(tmp_path: Path) -> None:
    config = _make_config(tmp_path)
    state = MigrationState(channel_map={"d_voice": "s_voice"})
    exports = _exports_voice_only("d_voice")
    assert _select_invite_channel(config, state, exports) is None


def test_select_invite_channel_none_when_only_stage(tmp_path: Path) -> None:
    """#1204: a stage channel (type 13) is a Voice channel on Stoat, so no invite goes to it."""
    config = _make_config(tmp_path)
    state = MigrationState(channel_map={"d_stage": "s_stage"})
    exports = [_text_channel_export("d_stage", ch_type=13)]
    assert _select_invite_channel(config, state, exports) is None


# ---------------------------------------------------------------------------
# Batch 2 — S1: migration-lock marker plumbing (engine _acquire/_release)
# ---------------------------------------------------------------------------


async def test_acquire_raises_on_live_lock_marker(tmp_path: Path) -> None:
    """S1 SC-4: a live (unexpired) lock marker blocks a concurrent acquire."""
    from discord_ferry.core.engine import _acquire_migration_lock
    from discord_ferry.errors import MigrationError

    config = _make_config(tmp_path, server_id="srv1")
    state = MigrationState()
    with aioresponses() as m:
        # ts far in the future -> age < expiry -> treated as a live lock.
        m.get(
            "https://api.test/servers/srv1",
            payload={"_id": "srv1", "description": "x [FERRY_LOCK:9999999999:host]"},
        )
        async with aiohttp.ClientSession() as session:
            with pytest.raises(MigrationError, match="Another migration is in progress"):
                await _acquire_migration_lock(config, state, session, lambda e: None)


async def test_acquire_sets_and_release_clears_lock_marker(tmp_path: Path) -> None:
    """S1 SC-5: _acquire stashes the marker in state; _release clears it."""
    from discord_ferry.core.engine import _acquire_migration_lock, _release_migration_lock

    config = _make_config(tmp_path, server_id="srv1")
    state = MigrationState()
    with aioresponses() as m:
        m.get(
            "https://api.test/servers/srv1", payload={"_id": "srv1", "description": ""}, repeat=True
        )
        m.patch("https://api.test/servers/srv1", payload={}, repeat=True)
        async with aiohttp.ClientSession() as session:
            acquired = await _acquire_migration_lock(config, state, session, lambda e: None)
            assert acquired is True
            assert state.migration_lock_marker.startswith("[FERRY_LOCK:")
            await _release_migration_lock(config, state, session, lambda e: None)
            assert state.migration_lock_marker == ""


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_messages_cancel_clean_path(tmp_path: Path) -> None:
    """SC-10: a CancelledError from the messages phase takes the engine's clean-cancel path
    (skipped event 'Cancelled during messages'), NOT phase_failed, and run_migration returns."""

    async def cancelling_messages(
        config: FerryConfig, state: MigrationState, exports: list, emit: EventCallback
    ) -> None:
        raise asyncio.CancelledError("Migration cancelled by user")

    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    overrides = {**_NOOP_OVERRIDES, "messages": cancelling_messages}
    # Must NOT raise — the engine handles CancelledError cleanly and returns.
    await run_migration(config, events.append, phase_overrides=overrides)

    msg_events = [e for e in events if e.phase == "messages"]
    assert any(e.status == "skipped" and "Cancelled" in e.message for e in msg_events)
    assert not any(e.status == "error" for e in msg_events)


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_run_migration_messages_crash_keeps_phase_for_resume(tmp_path: Path) -> None:
    """SC-11 (engine): a non-cancel messages-phase crash → MigrationError, with current_phase
    persisted as 'messages' so --resume re-runs it."""
    from discord_ferry.errors import MigrationError
    from discord_ferry.state import load_state

    async def crashing_messages(
        config: FerryConfig, state: MigrationState, exports: list, emit: EventCallback
    ) -> None:
        raise RuntimeError("channel worker boom")

    config = _make_config(tmp_path)
    overrides = {**_NOOP_OVERRIDES, "messages": crashing_messages}
    with pytest.raises(MigrationError, match="messages"):
        await run_migration(config, lambda e: None, phase_overrides=overrides)

    saved = load_state(tmp_path)
    assert saved.current_phase == "messages"


# ---------------------------------------------------------------------------
# Batch 10 / S1 — engine exception-sanitization sweep (_safe)
# ---------------------------------------------------------------------------


async def test_rollback_event_message_redacts_token(tmp_path: Path) -> None:
    """SC-1: an emitted rollback-delete event message redacts a token in the exc."""
    from discord_ferry.core.engine import _delete_one_channel
    from discord_ferry.core.security import SecureTokenStore
    from discord_ferry.errors import MigrationError
    from discord_ferry.state import RollbackProgress

    config = _make_config(tmp_path, token_store=SecureTokenStore({"stoat": "SEKRET-TOKEN-abcd"}))
    state = MigrationState()
    state.rollback_progress = RollbackProgress()
    events: list[MigrationEvent] = []
    sem = asyncio.BoundedSemaphore(1)

    async def _boom(*args: object, **kwargs: object) -> None:
        raise MigrationError("HTTP 500 at https://h/x?token=SEKRET-TOKEN-abcd")

    with patch("discord_ferry.core.engine.api_delete_channel", _boom):
        async with aiohttp.ClientSession() as session:
            await _delete_one_channel("42", sem, config, state, session, events.append)

    messages = [e.message or "" for e in events]
    assert not any("SEKRET-TOKEN-abcd" in m for m in messages)
    assert any("****abcd" in m for m in messages)


async def test_rollback_failure_error_redacts_token(tmp_path: Path) -> None:
    """SC-2: the persisted RollbackFailure.error redacts the token (state.json-bound)."""
    from discord_ferry.core.engine import _delete_one_channel
    from discord_ferry.core.security import SecureTokenStore
    from discord_ferry.errors import MigrationError
    from discord_ferry.state import RollbackProgress

    config = _make_config(tmp_path, token_store=SecureTokenStore({"stoat": "SEKRET-TOKEN-abcd"}))
    state = MigrationState()
    state.rollback_progress = RollbackProgress()
    sem = asyncio.BoundedSemaphore(1)

    async def _boom(*args: object, **kwargs: object) -> None:
        raise MigrationError("token=SEKRET-TOKEN-abcd")

    with patch("discord_ferry.core.engine.api_delete_channel", _boom):
        async with aiohttp.ClientSession() as session:
            await _delete_one_channel("42", sem, config, state, session, lambda e: None)

    assert state.rollback_progress is not None
    error = state.rollback_progress.failures[0].error
    assert "SEKRET-TOKEN-abcd" not in error
    assert "****abcd" in error


async def test_rollback_event_message_none_store_unchanged(tmp_path: Path) -> None:
    """SC-3: with no token store, the message is byte-identical (None-safe no-op)."""
    from discord_ferry.core.engine import _delete_one_channel
    from discord_ferry.errors import MigrationError
    from discord_ferry.state import RollbackProgress

    config = _make_config(tmp_path)  # token_store defaults to None
    assert config.token_store is None
    state = MigrationState()
    state.rollback_progress = RollbackProgress()
    events: list[MigrationEvent] = []
    sem = asyncio.BoundedSemaphore(1)

    async def _boom(*args: object, **kwargs: object) -> None:
        raise MigrationError("plain failure detail")

    with patch("discord_ferry.core.engine.api_delete_channel", _boom):
        async with aiohttp.ClientSession() as session:
            await _delete_one_channel("42", sem, config, state, session, events.append)

    assert any(e.message == "Failed to delete channel 42: plain failure detail" for e in events)


async def test_rollback_success_message_not_sanitized(tmp_path: Path) -> None:
    """SC-4: a non-exception event message is NOT wrapped (negative control).

    The success-path "Deleted channel {id}" message is deliberately left unwrapped.
    A token whose value is a substring of that literal must NOT be redacted — proving
    the sweep did not over-wrap non-exception sites.
    """
    from discord_ferry.core.engine import _delete_one_channel
    from discord_ferry.core.security import SecureTokenStore
    from discord_ferry.state import RollbackProgress

    config = _make_config(tmp_path, token_store=SecureTokenStore({"x": "Deleted"}))
    state = MigrationState()
    state.rollback_progress = RollbackProgress()
    events: list[MigrationEvent] = []
    sem = asyncio.BoundedSemaphore(1)

    async def _ok(*args: object, **kwargs: object) -> None:
        return None

    with patch("discord_ferry.core.engine.api_delete_channel", _ok):
        async with aiohttp.ClientSession() as session:
            await _delete_one_channel("42", sem, config, state, session, events.append)

    assert any(e.message == "Deleted channel 42" for e in events)


def test_ensure_token_store_populates_and_redacts(tmp_path: Path) -> None:
    """_ensure_token_store sets a store that redacts the configured token."""
    from discord_ferry.core.engine import _ensure_token_store

    config = _make_config(tmp_path, token="SEKRET-TOKEN-abcd")
    assert config.token_store is None
    _ensure_token_store(config)
    assert config.token_store is not None
    assert "SEKRET-TOKEN-abcd" not in config.token_store.sanitize("a SEKRET-TOKEN-abcd b")


def test_ensure_token_store_idempotent(tmp_path: Path) -> None:
    """_ensure_token_store does not replace an already-set store."""
    from discord_ferry.core.engine import _ensure_token_store
    from discord_ferry.core.security import SecureTokenStore

    existing = SecureTokenStore({"stoat": "other"})
    config = _make_config(tmp_path, token="SEKRET", token_store=existing)
    _ensure_token_store(config)
    assert config.token_store is existing  # unchanged


async def test_run_rollback_initializes_token_store(tmp_path: Path) -> None:
    """Ship-review fix: run_rollback wires config.token_store so rollback _safe works.

    The store is populated BEFORE input validation, so even an early validation failure
    leaves a populated store — proving the rollback path is no longer redaction-inert.
    """
    from discord_ferry.core.engine import run_rollback
    from discord_ferry.errors import MigrationError

    config = _make_config(tmp_path, token="SEKRET-TOKEN-abcd")
    assert config.token_store is None
    state = MigrationState()  # no stoat_server_id + config has no server_id → validate raises

    with pytest.raises(MigrationError):
        await run_rollback(config, state, [], lambda e: None)

    assert config.token_store is not None
    assert "SEKRET-TOKEN-abcd" not in config.token_store.sanitize("x SEKRET-TOKEN-abcd y")


async def test_preflight_emits_and_persists_a_proxy_notice(
    tmp_path: Path, proxy_env: Any, os_proxy: Any
) -> None:
    """SC-135-40. Killing: emitting an event and never appending, so report.json,
    the artefact users are asked to attach to bug reports, omits the cause."""
    events: list[MigrationEvent] = []
    with os_proxy({}), proxy_env(ALL_PROXY="socks5://sock:1080"):
        state = await run_migration(
            _make_config(tmp_path, dry_run=True, skip_threads=True),
            events.append,
            phase_overrides=_NOOP_OVERRIDES,
        )

    assert any(e.status == "notice" and e.phase == "preflight" for e in events)
    assert any(w.get("type", "").startswith("proxy_") for w in state.warnings)


# ---------------------------------------------------------------------------
# Duplicate on the retry path (#107 batch 7, chunk #197, task #206)
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("retry_permission_unit_boundary")
async def test_retry_path_preserves_unresolved_duplicate(tmp_path: Path) -> None:
    """A cached key without a matching message remains a failure and terminates."""
    config = _make_retry_config(tmp_path)
    _write_dce_json(config.export_dir, "123", [_dce_msg_dict("456")])
    exports = _make_exports_from_dir(config.export_dir)
    destination = valid_stoat_id(1)
    state = MigrationState(
        channel_map={"123": destination},
        autumn_url=AUTUMN_URL,
        failed_messages=[
            FailedMessage(discord_msg_id="456", stoat_channel_id=destination, error="timeout")
        ],
    )
    events: list[MigrationEvent] = []
    with aioresponses() as http:
        http.get(f"{BASE_URL}/", payload={"features": {}})
        http.post(
            f"{BASE_URL}/channels/{destination}/messages",
            status=409,
            payload={"type": "DuplicateNonce"},
        )
        http.get(
            f"{BASE_URL}/channels/{destination}/messages?limit=100&sort=Latest",
            payload=[],
            repeat=True,
        )
        await asyncio.wait_for(run_retry_failed(config, state, exports, events.append), timeout=5)
    assert len(state.failed_messages) == 1
    assert state.failed_messages[0].discord_msg_id == "456"
    assert state.failed_messages[0].retry_count == 1
    assert not state.message_map
    assert not state.pending_pins
    assert any(
        "0 succeeded" in event.message and "1 still failed" in event.message for event in events
    )


@pytest.mark.usefixtures("forum_permission_unit_boundary")
@pytest.mark.usefixtures("publication_permission_collaborator")
async def test_unresolved_index_conflict_writes_no_false_state_entry(tmp_path: Path) -> None:
    """No history match means no saved index identifier, pin, or success event."""
    from discord_ferry.core.engine import _rebuild_forum_indexes

    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(
        stoat_server_id="stoat-srv",
        forum_channel_members={"forum-news": ["disc-ch1"]},
        forum_category_names={"forum-news": "News"},
        channel_map={
            "disc-ch1": "stoat-ch1",
            "forum-index-forum-news": "01J5T000000000000000002400",
        },
        channel_message_counts={"disc-ch1": 42},
    )

    pins: list[str] = []

    with aioresponses() as mock:
        mock.post(
            "https://api.test/channels/01J5T000000000000000002400/messages",
            status=409,
            payload={"type": "DuplicateNonce", "location": "crates/x/src/lib.rs:1:1"},
        )
        mock.get(
            "https://api.test/channels/01J5T000000000000000002400/messages?limit=100&sort=Latest",
            payload=[],
        )
        # Registered so a stray pin is recorded rather than erroring out.
        mock.post(
            "https://api.test/channels/01J5T000000000000000002400/messages/01J5T000000000000000002401/pin",
            payload={},
            callback=lambda url, **kwargs: pins.append(str(url)),  # type: ignore[misc]
        )
        import aiohttp

        async with aiohttp.ClientSession() as session:
            config.session = session
            await _rebuild_forum_indexes(config, state, events.append)

        assert any(
            method == "POST" and url.path.endswith("/messages") for method, url in mock.requests
        )
        assert any(
            method == "GET" and url.query.get("limit") == "100" for method, url in mock.requests
        )

    assert pins == [], "a pin was attempted against an id that was never returned"
    assert not state.forum_index_message_ids, (
        "an index message id was recorded for a message whose id Stoat never returned; "
        "this persists into state.json and drives an edit against a nonexistent id "
        f"on the next run. got: {state.forum_index_message_ids}"
    )
    assert any(warning["type"] == "forum_index_rebuild_failed" for warning in state.warnings)
    assert not state.forum_index_present_unknown_id
    assert not any("Rebuilt forum index" in event.message for event in events)


# ---------------------------------------------------------------------------
# thread_strategy is recorded on every state path (#286, SC-1.3 to SC-1.7)
# ---------------------------------------------------------------------------
#
# run_migration resolves state four ways and they all rejoin before the proxy
# preflight loop. The assignment sits at that rejoin point rather than in any
# branch, so a fifth path added later inherits it. Each path gets its own test
# because the natural implementation, setting it beside `state = MigrationState()`,
# covers the fresh path and passes every test of it.


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_a_fresh_run_records_the_thread_strategy(tmp_path: Path) -> None:
    """SC-1.3. Neither --resume nor --incremental."""
    config = _make_config(tmp_path, thread_strategy="merge")
    state = await run_migration(config, lambda _e: None, phase_overrides=_NOOP_OVERRIDES)
    assert state.thread_strategy == "merge"


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_a_resume_records_the_thread_strategy(tmp_path: Path) -> None:
    """SC-1.4. The mutant this kills is the natural implementation.

    Placing the assignment beside `state = MigrationState()` covers the fresh
    path, and every test of that path passes. Only a resume sees the omission,
    because --resume calls load_state and never constructs. A resumed migration
    would then keep the vague unverifiable wording forever.
    """
    from discord_ferry.state import save_state

    prior = MigrationState(current_phase="channels", started_at="2024-01-01T00:00:00+00:00")
    save_state(prior, tmp_path)

    config = _make_config(tmp_path, resume=True, thread_strategy="archive")
    state = await run_migration(config, lambda _e: None, phase_overrides=_NOOP_OVERRIDES)
    assert state.thread_strategy == "archive"


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_an_incremental_with_a_prior_records_the_thread_strategy(tmp_path: Path) -> None:
    """SC-1.5. The carry-over branch constructs, then copies fields forward.

    The strategy is NOT among them: it describes this run, not the prior one.
    """
    from discord_ferry.state import save_state

    prior = MigrationState(
        channel_map={"100": "01J5T000000000000000000001"},
        thread_strategy="flatten",
    )
    save_state(prior, tmp_path)

    config = _make_config(tmp_path, incremental=True, thread_strategy="merge")
    state = await run_migration(config, lambda _e: None, phase_overrides=_NOOP_OVERRIDES)
    assert state.thread_strategy == "merge"


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_an_incremental_carries_default_channel_ids(tmp_path: Path) -> None:
    """#1203 SC-2.6. A pending default-channel deletion survives into the next run."""
    from discord_ferry.state import save_state

    prior = MigrationState(
        channel_map={"100": valid_stoat_id(2)},
        default_channel_ids=[valid_stoat_id(1)],
    )
    save_state(prior, tmp_path)

    config = _make_config(tmp_path, incremental=True)
    state = await run_migration(config, lambda _e: None, phase_overrides=_NOOP_OVERRIDES)
    assert state.default_channel_ids == [valid_stoat_id(1)]


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_an_incremental_with_no_prior_records_the_thread_strategy(tmp_path: Path) -> None:
    """SC-1.6. The fallback branch, which constructs fresh and warns."""
    config = _make_config(tmp_path, incremental=True, thread_strategy="archive")
    events: list[MigrationEvent] = []
    state = await run_migration(config, events.append, phase_overrides=_NOOP_OVERRIDES)
    assert state.thread_strategy == "archive"
    assert any("no prior state" in e.message for e in events)


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_a_resume_records_the_resuming_runs_strategy(tmp_path: Path) -> None:
    """SC-1.7. The field describes the MOST RECENT run, deliberately.

    A resume under a different --thread-strategy than the original therefore
    describes the resuming run while most of the content was migrated under the
    first. This spec makes that mismatch legible for the first time; it does not
    create it. verify.py's wording must not overclaim on the strength of it.
    """
    from discord_ferry.state import save_state

    prior = MigrationState(
        current_phase="channels",
        started_at="2024-01-01T00:00:00+00:00",
        thread_strategy="flatten",
    )
    save_state(prior, tmp_path)

    config = _make_config(tmp_path, resume=True, thread_strategy="merge")
    state = await run_migration(config, lambda _e: None, phase_overrides=_NOOP_OVERRIDES)
    assert state.thread_strategy == "merge"


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_incremental_carries_the_recorded_names(tmp_path: Path) -> None:
    """SC-5.7. Omitting these two carries degrades rename detection to silence.

    A carried channel SKIPS creation entirely: run_channels snapshots
    pre_existing_channel_ids before its create loop and reuses the mapped id
    without calling the API, and roles do the same through
    pre_existing_role_ids. So nothing re-records a name on an incremental run.

    Without the carry, every incremental run ends with an empty name map, and
    ferry check then reports ok for a renamed channel. No existing test sees it,
    which is why this one drives the ids and the names as distinct literals.
    """
    from discord_ferry.state import save_state

    prior = MigrationState(
        channel_map={"100": "01J5T000000000000000000001"},
        created_channel_names={"100": "general"},
        role_map={"110": "01J5T000000000000000000003"},
        created_role_names={"110": "mods"},
        emoji_map={"120": "01JAUTUMNEMOJI00000000A"},
        created_emoji_names={"120": "party"},
    )
    save_state(prior, tmp_path)

    config = _make_config(tmp_path, incremental=True)
    state = await run_migration(config, lambda _e: None, phase_overrides=_NOOP_OVERRIDES)

    assert state.created_channel_names == {"100": "general"}
    assert state.created_role_names == {"110": "mods"}
    assert state.created_emoji_names == {"120": "party"}


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_incremental_carries_forum_key_forums(tmp_path: Path) -> None:
    """#1640 SC-0.3: a dropped owner map would make the next run read a plain key as pre-change."""
    from discord_ferry.state import save_state

    prior = MigrationState(
        channel_map={"100": "01J5T000000000000000000001"},
        forum_key_forums={"forum-Ideas": ["300"], "forum-Ideas~301": ["301"]},
    )
    save_state(prior, tmp_path)

    config = _make_config(tmp_path, incremental=True)
    state = await run_migration(config, lambda _e: None, phase_overrides=_NOOP_OVERRIDES)

    assert state.forum_key_forums == {"forum-Ideas": ["300"], "forum-Ideas~301": ["301"]}
    assert state.forum_key_forums["forum-Ideas"] is not prior.forum_key_forums["forum-Ideas"]


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_incremental_carries_role_colour_outcomes(tmp_path: Path) -> None:
    """SC-I3 (#1247): a finalized role is not edited again, so its outcome has to survive."""
    from discord_ferry.state import save_state

    prior = MigrationState(
        role_map={"1": "01J5T000000000000000000003"},
        roles_finalized={"1"},
        role_colour_outcomes={"1": "gradient"},
    )
    save_state(prior, tmp_path)

    config = _make_config(tmp_path, incremental=True)
    state = await run_migration(config, lambda _e: None, phase_overrides=_NOOP_OVERRIDES)

    assert state.role_colour_outcomes == {"1": "gradient"}


# ---------------------------------------------------------------------------
# Predicate 2: nothing dropped by the carry-over (#288, SC-5.6 to SC-5.11)
# ---------------------------------------------------------------------------


def assert_nothing_dropped(prior: MigrationState, carried: MigrationState) -> None:
    """Every name the PRIOR state held is still held, and still equal.

    NOT a completeness check, and the difference was measured on a prototype
    rather than reasoned about. A completeness predicate over the carried state
    alone cannot tell a dropped carry-over from a legitimate pre-2.17.0 upgrade:
    both leave channel_map populated and created_channel_names empty, which is
    byte-identical. Only taking the prior as an input separates them. Applying
    completeness here would report incomplete on a correct run, which is a false
    alarm against every existing user's first upgrade.

    The `key in carried.channel_map` filter is UNREACHABLE today, because the
    carry-over copies channel_map wholesale, so every prior key is present. It is
    defensive against a future carry-over that selects rather than copies. Do not
    delete it as a dead branch: a surviving mutant is not always a delete
    instruction. test_the_carried_map_filter_is_unreachable_today pins it.
    """
    for key, name in prior.created_channel_names.items():
        if key in carried.channel_map:
            assert carried.created_channel_names.get(key) == name, (
                f"channel {key}: prior recorded {name!r}, carried has "
                f"{carried.created_channel_names.get(key)!r}"
            )
    for key, name in prior.created_role_names.items():
        if key in carried.role_map:
            assert carried.created_role_names.get(key) == name, (
                f"role {key}: prior recorded {name!r}, carried has "
                f"{carried.created_role_names.get(key)!r}"
            )
    for key, name in prior.created_emoji_names.items():
        if key in carried.emoji_map:
            assert carried.created_emoji_names.get(key) == name, (
                f"emoji {key}: prior recorded {name!r}, carried has "
                f"{carried.created_emoji_names.get(key)!r}"
            )


async def _incremental_from(tmp_path: Path, prior: MigrationState) -> MigrationState:
    """Save *prior*, then run an --incremental migration against it."""
    from discord_ferry.state import save_state

    save_state(prior, tmp_path)
    config = _make_config(tmp_path, incremental=True)
    return await run_migration(config, lambda _e: None, phase_overrides=_NOOP_OVERRIDES)


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_a_2_17_prior_is_carried_intact(tmp_path: Path) -> None:
    """SC-5.6. The ordinary case: names recorded, names carried."""
    prior = MigrationState(
        channel_map={"100": "01J5T000000000000000000001"},
        created_channel_names={"100": "general"},
    )
    state = await _incremental_from(tmp_path, prior)
    assert_nothing_dropped(prior, state)
    assert state.created_channel_names == {"100": "general"}


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_an_incremental_from_a_pre_2_17_state_is_not_flagged(tmp_path: Path) -> None:
    """SC-5.8. THE mandatory discriminator, and the reason there are two predicates.

    A 2.16.1 state has channel_map entries and no names, because the fields did
    not exist. That is byte-identical to a carry-over that DROPPED the names, and
    a completeness predicate cannot separate them: it reports incomplete here,
    which is a false alarm on a completely correct run.

    Measured on the prototype at docs/plans/designs, which is gitignored: the
    completeness predicate is wrong on 2 of 8 cases and this is one of them.
    Applying it to an incremental state ships a spurious failure against every
    existing user's first upgrade, while the suite looks thorough.

    DO NOT DELETE THIS TEST, and do not "simplify" the two predicates into one.
    """
    prior = MigrationState(channel_map={"100": "01J5T000000000000000000001"})
    state = await _incremental_from(tmp_path, prior)

    assert_nothing_dropped(prior, state)  # passes: no names recorded, no obligation
    assert state.channel_map == {"100": "01J5T000000000000000000001"}
    assert state.created_channel_names == {}


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_a_mixed_carried_and_nameless_prior_is_not_flagged(tmp_path: Path) -> None:
    """SC-5.9. Half a pre-2.17.0 prior, half recorded under 2.17.0.

    The carried nameless entry imposes no obligation and the recorded one is
    honoured. The completeness predicate is wrong here too, which is the second
    of its two measured failures.
    """
    prior = MigrationState(
        channel_map={
            "100": "01J5T000000000000000000001",  # from the old run, no name
            "101": "01J5T000000000000000000002",  # recorded under 2.17.0
        },
        created_channel_names={"101": "announcements"},
    )
    state = await _incremental_from(tmp_path, prior)

    assert_nothing_dropped(prior, state)
    assert state.created_channel_names == {"101": "announcements"}


def test_the_carried_map_filter_is_unreachable_today() -> None:
    """SC-5.10. Diagnosis, not deletion.

    The `key in carried.channel_map` filter has no input that reaches it today,
    because the carry-over copies channel_map wholesale, so every prior key
    survives. This drives the filter directly to prove it functions, and records
    that nothing in production reaches it, so a later reader sees a diagnosed
    defensive branch rather than an uncovered one to delete.
    """
    prior = MigrationState(
        channel_map={"100": "01J5T000000000000000000001"},
        created_channel_names={"100": "general"},
    )
    carried = MigrationState()  # a carry-over that brought nothing forward
    assert_nothing_dropped(prior, carried)  # the filter excludes the absent key


def test_completeness_is_deliberately_not_applied_to_an_incremental_state() -> None:
    """SC-5.11. The omission is a decision, recorded so it is not "fixed".

    assert_names_complete lives in tests/test_structure.py and is applied after a
    FRESH structure run only. It must not be imported here. Applying it to an
    incremental state was measured to raise a false alarm on a legitimate
    pre-2.17.0 upgrade, which is what SC-5.8 above pins.

    This asserts the separation itself: the completeness helper is not reachable
    from this module.
    """
    import tests.test_engine as this_module

    assert not hasattr(this_module, "assert_names_complete"), (
        "assert_names_complete belongs to the fresh-run guard in "
        "tests/test_structure.py. Applying it to an incremental state reports a "
        "false alarm on a legitimate pre-2.17.0 upgrade. See SC-5.8."
    )


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_an_invalid_thread_strategy_is_recorded_as_the_effective_one(
    tmp_path: Path,
) -> None:
    """The recorded strategy must describe what RAN, not what was asked for.

    run_messages falls back to "flatten" for any value outside
    _THREAD_STRATEGIES. Recording config.thread_strategy raw would let state.json
    name a strategy the run never used, and ferry check would then report that as
    the cause of an unverifiable result, which is the exact failure this field
    exists to prevent.

    The CLI cannot reach this, because click.Choice validates there. The GUI
    reads its value back from a storage file it does not re-validate, and a
    programmatic FerryConfig is unconstrained. Found by the chunk 1 review.
    """
    config = _make_config(tmp_path, thread_strategy="not-a-strategy")
    state = await run_migration(config, lambda _e: None, phase_overrides=_NOOP_OVERRIDES)
    assert state.thread_strategy == "flatten"


# ---------------------------------------------------------------------------
# run_repair (#107 batch 10, chunk #314)
# ---------------------------------------------------------------------------

R_SERVER = "01JSTOATSRV000000000AAA"
R_D_CHANNEL = "800000000000000001"
R_S_CHANNEL = valid_stoat_id(9501)


def _make_repair_config(tmp_path: Path, **overrides: Any) -> FerryConfig:
    """Config for repair tests, mirroring _make_retry_config above.

    Kept as its own helper rather than reusing the retry one, because repair
    reads output_dir for state and export_dir for content, and a test that
    conflated them would pass for the wrong reason.
    """
    export_dir = tmp_path / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    output_dir = tmp_path / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    defaults: dict[str, Any] = {
        "export_dir": export_dir,
        "stoat_url": BASE_URL,
        "token": TOKEN,
        "output_dir": output_dir,
        "message_rate_limit": 0.0,
        "upload_delay": 0.0,
    }
    defaults.update(overrides)
    return FerryConfig(**defaults)


async def test_repair_recreated_animated_emoji_has_no_animation_loss_warning(
    tmp_path: Path,
) -> None:
    """Stoat preserves GIF emoji animation when repair recreates the emoji."""
    config = _make_repair_config(tmp_path)
    (config.export_dir / "dance.gif").write_bytes(b"GIF89a")
    message = DCEMessage(
        id="message1",
        type="Default",
        timestamp="2026-10-11T00:00:00Z",
        content="<a:dance:123>",
        author=DCEAuthor(id="author1", name="Author"),
        inline_emojis=[DCEEmoji(id="123", name="dance", is_animated=True, image_url="dance.gif")],
    )
    export = DCEExport(
        guild=DCEGuild(id="guild1", name="Guild"),
        channel=DCEChannel(id="channel1", type=0, name="general"),
        messages=[message],
    )
    state = MigrationState(stoat_server_id="server1")
    outcome = RepairOutcome()
    events: list[MigrationEvent] = []
    missing = CheckResult(
        name="dance",
        status="fail",
        kind="emoji_missing",
        detail="missing",
        discord_id="123",
        stoat_id="old-emoji",
    )

    with (
        patch(
            "discord_ferry.core.engine.upload_and_create_emoji",
            AsyncMock(return_value=("new-emoji", "dance")),
        ),
        patch(
            "discord_ferry.core.engine._rewrite_emoji_references",
            AsyncMock(return_value=(0, 0, 0)),
        ),
    ):
        await engine_module._run_emoji_repair_pass(
            AsyncMock(), config, state, [missing], [export], outcome, events.append
        )

    assert state.emoji_map == {"123": "new-emoji"}
    assert not any(w.get("type") == "animated_emoji" for w in state.warnings)
    assert not any(event.status == "warning" for event in events)


async def test_repair_refuses_a_rolled_back_state_without_a_single_request(
    tmp_path: Path,
) -> None:
    """The most damaging thing this batch could get wrong.

    Rollback NEVER mutates the id maps, deliberately, to preserve the
    migration's audit trail (see RollbackProgress' docstring in state.py). So
    `ferry check` run on a rolled-back state reports channel_missing for EVERY
    channel it mapped, and a repair acting on that report would rebuild a server
    the user deliberately destroyed.

    rollback_progress is set once, at the start of run_rollback, is checkpointed
    on both success and failure, and is never cleared. Refusing whenever it is
    not None therefore also covers a rollback that failed at its very first
    delete, which is the conservative and correct reading.

    ASSERTS ZERO HTTP REQUESTS, not that an error was printed. A repair that
    fetched the server and then refused would pass a message-only assertion
    while having already spent the request that tells an operator it ran.
    """
    from discord_ferry.state import RollbackProgress

    config = _make_repair_config(tmp_path)
    state = MigrationState(
        stoat_server_id=R_SERVER,
        channel_map={R_D_CHANNEL: R_S_CHANNEL},
        rollback_progress=RollbackProgress(started_at="2026-08-13T00:00:00+00:00"),
    )
    events: list[MigrationEvent] = []

    with aioresponses() as m:
        await run_repair(config, state, [], events.append)
        assert not m.requests, (
            f"repair made {len(m.requests)} request(s) against a rolled-back state"
        )

    assert any(e.status == "error" for e in events), "the refusal was not reported"
    assert any("rollback" in e.message.lower() for e in events)


async def test_repair_runs_the_check_when_the_state_was_never_rolled_back(
    tmp_path: Path,
) -> None:
    """The other half of the guard, so the refusal cannot be unconditional.

    Without this, a run_repair that refused everything would pass the test
    above and look correct. The guard has to let an ordinary state through.
    """
    config = _make_repair_config(tmp_path)
    state = MigrationState(stoat_server_id=R_SERVER, channel_map={R_D_CHANNEL: R_S_CHANNEL})
    events: list[MigrationEvent] = []
    seen: dict[str, Any] = {}

    async def _fake_check(stoat_url: str, token: str, st: Any, on_event: Any, **_kw: Any) -> Any:
        seen["called"] = True
        return CheckReport()

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
        aioresponses() as m,
    ):
        m.get(
            f"{BASE_URL}/servers/{R_SERVER}",
            payload={"id": R_SERVER, "default_permissions": 0},
            repeat=True,
        )
        await run_repair(config, state, [], events.append)

    assert seen.get("called"), "repair refused a state that was never rolled back"


async def test_run_repair_returns_a_repair_outcome(tmp_path: Path) -> None:
    """#308. A clean run returns a RepairOutcome, not None, on the normal path."""
    config = _make_repair_config(tmp_path)
    state = MigrationState(stoat_server_id=R_SERVER, channel_map={R_D_CHANNEL: R_S_CHANNEL})

    async def _fake_check(*_a: Any, **_k: Any) -> Any:
        return CheckReport()

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
        aioresponses() as m,
    ):
        m.get(
            f"{BASE_URL}/servers/{R_SERVER}",
            payload={"id": R_SERVER, "default_permissions": 0},
            repeat=True,
        )
        outcome = await run_repair(config, state, [], lambda _e: None)

    assert isinstance(outcome, RepairOutcome)
    assert outcome.dry_run is False


async def test_run_repair_rollback_refusal_returns_empty_outcome(tmp_path: Path) -> None:
    """#308. The rollback-refusal early return still hands back a valid, empty outcome."""
    from discord_ferry.state import RollbackProgress

    config = _make_repair_config(tmp_path)
    state = MigrationState(
        stoat_server_id=R_SERVER,
        channel_map={R_D_CHANNEL: R_S_CHANNEL},
        rollback_progress=RollbackProgress(started_at="2026-08-13T00:00:00+00:00"),
    )

    with aioresponses() as m:
        outcome = await run_repair(config, state, [], lambda _e: None)
        assert not m.requests, "refusal path must make no request"

    assert isinstance(outcome, RepairOutcome)
    assert outcome.recreated_channels == []
    assert outcome.declined == []


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_run_repair_records_recreated_entities(tmp_path: Path) -> None:
    """#308. Each recreation is recorded with its discord id, new stoat id and name."""
    config = _make_repair_config(tmp_path)
    d_ch, d_role, d_cat = "d-ch-1", "d-role-1", "d-cat-1"
    state = MigrationState(stoat_server_id=R_SERVER)
    state.channel_map[d_ch] = "01JSTOATCHNOLD"
    state.role_map[d_role] = "01JSTOATROLEOLD"
    state.category_map[d_cat] = "01JSTOATCATOLD"
    state.created_channel_names[d_ch] = "general"
    state.created_role_names[d_role] = "mods"
    state.category_names[d_cat] = "Text Channels"

    report = CheckReport()
    report.add(
        name="general",
        status="fail",
        kind="channel_missing",
        detail="x",
        discord_id=d_ch,
        stoat_id="01JSTOATCHNOLD",
    )
    report.add(
        name="mods",
        status="fail",
        kind="role_missing",
        detail="x",
        discord_id=d_role,
        stoat_id="01JSTOATROLEOLD",
    )
    report.add(
        name="Text Channels",
        status="fail",
        kind="category_missing",
        detail="x",
        discord_id=d_cat,
        stoat_id="01JSTOATCATOLD",
    )

    async def _fake_check(*_a: Any, **_k: Any) -> CheckReport:
        return report

    async def _fake_view(*_a: Any, **_k: Any) -> ServerReadView:
        return ServerReadView(R_SERVER, frozenset(), {}, {}, [])

    async def _fake_ch(sess: Any, cfg: Any, st: Any, result: Any, *_a: Any, **_k: Any) -> bool:
        st.channel_map[result.discord_id] = "01JSTOATCHNNEW"
        return True

    async def _fake_role(sess: Any, cfg: Any, st: Any, result: Any, *_a: Any, **_k: Any) -> bool:
        st.role_map[result.discord_id] = "01JSTOATROLENEW"
        return True

    async def _fake_cat(sess: Any, cfg: Any, st: Any, result: Any, *_a: Any, **_k: Any) -> bool:
        st.category_map[result.discord_id] = "01JSTOATCATNEW"
        return True

    async def _fake_resend(*_a: Any, **_k: Any) -> int:
        return 3

    async def _fake_reattach(*_a: Any, **_k: Any) -> None:
        return None

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
        patch.object(engine_module, "_live_server_view", _fake_view),
        patch.object(engine_module, "_initialize_upload_limits", new=AsyncMock()),
        patch.object(
            engine_module,
            "api_fetch_server",
            new=AsyncMock(return_value={"default_permissions": 0}),
        ),
        patch.object(engine_module, "load_bound_discord_metadata", lambda *a, **k: None),
        patch.object(engine_module, "_recreate_channel", _fake_ch),
        patch.object(engine_module, "_recreate_role", _fake_role),
        patch.object(engine_module, "_recreate_category", _fake_cat),
        patch.object(engine_module, "_resend_channel", _fake_resend),
        patch.object(engine_module, "_reattach_to_category", _fake_reattach),
        patch.object(engine_module, "save_state", lambda *a, **k: None),
    ):
        outcome = await run_repair(config, state, [_export_for(d_ch)], lambda _e: None)

    assert len(outcome.recreated_channels) == 1
    ch = outcome.recreated_channels[0]
    assert ch["discord_id"] == d_ch
    assert ch["stoat_id"] == "01JSTOATCHNNEW"
    assert ch["name"] == "general"
    assert ch["resent_count"] == 3
    assert len(outcome.recreated_roles) == 1
    assert outcome.recreated_roles[0]["stoat_id"] == "01JSTOATROLENEW"
    assert len(outcome.recreated_categories) == 1
    assert outcome.recreated_categories[0]["stoat_id"] == "01JSTOATCATNEW"
    assert outcome.recreated_categories[0]["title"] == "Text Channels"


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_run_repair_records_dead_letter_and_scoped_declined(tmp_path: Path) -> None:
    """#308. dead_letter counts the drain; declined excludes legacy non-repair warnings."""
    config = _make_repair_config(tmp_path)
    state = MigrationState(stoat_server_id=R_SERVER, channel_map={R_D_CHANNEL: R_S_CHANNEL})
    # A legacy warning from the original migration, present before this run starts.
    state.warnings.append({"phase": "structure", "type": "proxy_notice", "message": "legacy"})
    state.failed_messages = [
        FailedMessage(discord_msg_id="m1", stoat_channel_id="c1", error="boom"),
        FailedMessage(discord_msg_id="m2", stoat_channel_id="c2", error="boom"),
    ]
    # A forum-index whose forum category is itself gone: run_repair recreates the
    # index (#311) but has nowhere to attach it, so it declines with a repair-phase
    # warning appended this run (forum_index_category_missing).
    report = _report_with("channel_missing", "fail", discord_id="forum-index-800000000000000009")

    async def _fake_check(*_a: Any, **_k: Any) -> CheckReport:
        return report

    async def _fake_retry(
        cfg: Any,
        st: Any,
        exports: Any,
        on_event: Any,
        *,
        _upload_limits_ready: bool,
        _delivery_outcomes: messages_module.DeliveryOutcomes,
    ) -> None:
        assert _upload_limits_ready is True
        assert isinstance(_delivery_outcomes, messages_module.DeliveryOutcomes)
        st.failed_messages = [st.failed_messages[0]]  # one now succeeds

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
        patch.object(engine_module, "run_retry_failed", _fake_retry),
        patch.object(
            engine_module,
            "_live_server_view",
            new=AsyncMock(return_value=ServerReadView(R_SERVER, frozenset(), {}, {}, [])),
        ),
        patch.object(engine_module, "save_state", lambda *a, **k: None),
    ):
        outcome = await run_repair(config, state, [], lambda _e: None)

    assert outcome.dead_letter == {"drained": 1, "remaining": 1}
    assert any(d["type"] == "forum_index_category_missing" for d in outcome.declined)
    assert all(d["type"] != "proxy_notice" for d in outcome.declined), (
        "the legacy non-repair warning leaked into the repair outcome"
    )
    assert outcome.failed_messages == [{"discord_msg_id": "m1", "stoat_channel_id": "c1"}]


async def test_repair_populates_the_token_store_and_the_semaphore(tmp_path: Path) -> None:
    """Both asserted as CALLS, for the reason recorded on the retry path.

    A test asserting a token is absent from some string passes against a token
    that simply never appeared in it.
    """
    config = _make_repair_config(tmp_path)
    config.token_store = None
    state = MigrationState(stoat_server_id=R_SERVER)
    order: list[str] = []

    real_store = engine_module._ensure_token_store

    def _spy_store(cfg: FerryConfig) -> None:
        order.append("token_store")
        real_store(cfg)

    async def _fake_check(*_a: Any, **_k: Any) -> Any:
        order.append("check")
        return CheckReport()

    with (
        patch.object(engine_module, "_ensure_token_store", _spy_store),
        patch.object(
            engine_module,
            "init_request_semaphore",
            lambda *_a: order.append("semaphore"),
        ),
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
    ):
        await run_repair(config, state, [], lambda _e: None)

    assert "token_store" in order, "repair never built the token store"
    assert "semaphore" in order, "repair never initialised the request semaphore"
    assert order.index("token_store") < order.index("check")
    assert order.index("semaphore") < order.index("check")
    assert config.token_store is not None


def _report_with(kind: str, status: str, *, discord_id: str = R_D_CHANNEL) -> CheckReport:
    """A one-result CheckReport, for driving the partition."""
    report = CheckReport()
    report.add(
        name=f"channel:{discord_id}",
        status=status,  # type: ignore[arg-type]
        kind=kind,
        detail="fixture",
        discord_id=discord_id,
        stoat_id=R_S_CHANNEL,
    )
    return report


@pytest.mark.parametrize("status", ["ok", "warn", "unverifiable"])
@pytest.mark.parametrize(
    "kind",
    sorted(
        engine_module._REPAIRABLE_STRUCTURE
        | engine_module._REPAIRABLE_EMOJI
        | engine_module._REPAIRABLE_TAIL
    ),
)
@pytest.mark.parametrize("discord_id", [R_D_CHANNEL, "forum-index-d-forum"])
async def test_nonfail_repairable_kind_is_skipped(
    tmp_path: Path, status: str, kind: str, discord_id: str
) -> None:
    config = _make_repair_config(tmp_path, dry_run=True)
    state = MigrationState(stoat_server_id=R_SERVER)
    report = _report_with(kind, status, discord_id=discord_id)
    events: list[MigrationEvent] = []
    with patch("discord_ferry.migrator.verify.run_check", new=AsyncMock(return_value=report)):
        outcome = await run_repair(config, state, [], events.append)
    assert _partition_counts(events) == (0, 0)
    assert outcome.recreated_emoji == []
    assert any("0 missing emoji, 0 forum indexes" in e.message for e in events)


@pytest.mark.parametrize("kind", ["role_missing", "category_missing", "channel_missing"])
async def test_reappeared_structure_is_not_recreated(tmp_path: Path, kind: str) -> None:
    identity = "s-reappeared"
    config = _make_repair_config(tmp_path)
    state = MigrationState(stoat_server_id=R_SERVER)
    report = _report_with(kind, "fail")
    report.results[0].stoat_id = identity
    plain: dict[str, Any] = {"_id": R_SERVER, "channels": [], "roles": {}, "categories": []}
    if kind == "role_missing":
        state.role_map = {R_D_CHANNEL: identity}
        plain["roles"] = {identity: {"name": "kept"}}
    elif kind == "category_missing":
        state.category_map = {R_D_CHANNEL: identity}
        plain["categories"] = [{"id": identity, "title": "kept", "channels": []}]
    else:
        state.channel_map = {R_D_CHANNEL: identity}
        plain["channels"] = [identity]
    before = dataclasses.asdict(state)
    create = AsyncMock(return_value=False)
    with (
        patch("discord_ferry.migrator.verify.run_check", new=AsyncMock(return_value=report)),
        patch.object(engine_module, "_initialize_upload_limits", new=AsyncMock()),
        patch.object(engine_module, "_recreate_role", new=create),
        patch.object(engine_module, "_recreate_category", new=create),
        patch.object(engine_module, "_recreate_channel", new=create),
        aioresponses() as mock,
    ):
        mock.get(f"{BASE_URL}/servers/{R_SERVER}", payload=plain, repeat=True)
        mock.get(
            f"{BASE_URL}/servers/{R_SERVER}?include_channels=true",
            payload={**plain, "channels": []},
            repeat=True,
        )
        outcome = await run_repair(config, state, [], lambda event: None)
    create.assert_not_awaited()
    assert state.channel_map == before["channel_map"]
    assert state.role_map == before["role_map"]
    assert state.category_map == before["category_map"]
    assert (
        outcome.recreated_channels == outcome.recreated_roles == outcome.recreated_categories == []
    )


async def test_category_recreation_updates_working_copy(tmp_path: Path) -> None:
    state = MigrationState(
        stoat_server_id=R_SERVER,
        category_map={"d-a": "s-a", "d-b": "s-b"},
        category_names={"d-a": "A", "d-b": "B"},
    )
    live = [{"id": "s-kept", "title": "Kept", "channels": ["s-channel"]}]
    writes = AsyncMock()
    config = _make_repair_config(tmp_path)
    with patch.object(engine_module, "api_upsert_categories", new=writes):
        for discord_id in ("d-a", "d-b"):
            result = CheckResult(
                name="category",
                status="fail",
                kind="category_missing",
                detail="fixture",
                discord_id=discord_id,
                stoat_id=state.category_map[discord_id],
            )
            await engine_module._recreate_category(
                object(), config, state, result, live, lambda e: None
            )
    assert [c["id"] for c in live] == ["s-kept", "s-a", "s-b"]
    assert writes.await_args.args[4] == live
    assert live[0]["channels"] == ["s-channel"]


async def test_category_write_failure_does_not_advance_working_copy(tmp_path: Path) -> None:
    state = MigrationState(
        stoat_server_id=R_SERVER, category_map={"d-a": "s-a"}, category_names={"d-a": "A"}
    )
    live = [{"id": "s-kept", "title": "Kept", "channels": ["s-channel"]}]
    before = json.loads(json.dumps(live))
    result = CheckResult(
        name="category",
        status="fail",
        kind="category_missing",
        detail="",
        discord_id="d-a",
        stoat_id="s-a",
    )
    with (
        patch.object(
            engine_module,
            "api_upsert_categories",
            new=AsyncMock(side_effect=MigrationError("write failed")),
        ),
        pytest.raises(MigrationError, match="write failed"),
    ):
        await engine_module._recreate_category(
            object(), _make_repair_config(tmp_path), state, result, live, lambda e: None
        )
    assert live == before
    assert state.category_map == {"d-a": "s-a"}


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_category_repair_resume_matches_uninterrupted_run(tmp_path: Path) -> None:
    server = "01M4T13BVE9P80WR51EWTAWMKQ"

    async def run_case(interrupted: bool) -> list[dict[str, Any]]:
        config = _make_repair_config(tmp_path / str(interrupted))
        state = MigrationState(
            stoat_server_id="01M4T13BVE9P80WR51EWTAWMKQ",
            channel_map={"800000000000000001": "01M4T13BVED8EKJ4KAHZ7HJDKT"},
            category_map={"800000000000000002": "s-a", "800000000000000003": "s-b"},
            category_names={"800000000000000002": "A", "800000000000000003": "B"},
            channel_categories={"800000000000000001": "800000000000000002"},
        )
        remote = [{"id": "s-kept", "title": "Kept", "channels": ["01M4T13BVED8EKJ4KAHZ7HJDKT"]}]
        writes: list[list[dict[str, Any]]] = []

        def read(url: Any, **kwargs: Any) -> CallbackResult:
            channels: list[Any] = ["01M4T13BVED8EKJ4KAHZ7HJDKT"]
            if url.query.get("include_channels") == "true":
                channels = [{"_id": "01M4T13BVED8EKJ4KAHZ7HJDKT", "name": "Kept"}]
            return CallbackResult(
                payload={
                    "_id": "01M4T13BVE9P80WR51EWTAWMKQ",
                    "channels": channels,
                    "roles": {},
                    "categories": remote,
                    "default_permissions": FERRY_MIN_PERMISSIONS,
                }
            )

        async def write(*args: Any) -> None:
            if interrupted and len(writes) == 1:
                raise MigrationError("interrupted before second category write")
            replacement = json.loads(json.dumps(args[4]))
            writes.append(replacement)
            remote[:] = replacement

        with (
            patch.object(engine_module, "api_upsert_categories", new=write),
            patch.object(engine_module, "_initialize_upload_limits", new=AsyncMock()),
            aioresponses() as mock,
        ):
            mock.get(f"{BASE_URL}/servers/{server}", callback=read, repeat=True)
            mock.get(
                f"{BASE_URL}/servers/{server}?include_channels=true",
                callback=read,
                repeat=True,
            )
            mock.get(f"{BASE_URL}/servers/{server}/emojis", payload=[], repeat=True)
            mock.get(
                f"{BASE_URL}/channels/01M4T13BVED8EKJ4KAHZ7HJDKT/messages?limit=100&sort=Latest",
                payload=[],
                repeat=True,
            )
            if interrupted:
                with pytest.raises(MigrationError, match="interrupted"):
                    await run_repair(config, state, [], lambda event: None)
                assert [category["id"] for category in remote] == ["s-kept", "s-a"]
                state = load_state(config.output_dir)
                assert state.category_map == {
                    "800000000000000002": "s-a",
                    "800000000000000003": "s-b",
                }
                assert state.channel_categories == {"800000000000000001": "800000000000000002"}
                interrupted = False
                outcome = await run_repair(config, state, [], lambda event: None)
                assert [row["discord_id"] for row in outcome.recreated_categories] == [
                    "800000000000000003"
                ]
            else:
                await run_repair(config, state, [], lambda event: None)
        assert len(writes) == 2
        return remote

    expected = [
        {"id": "s-kept", "title": "Kept", "channels": ["01M4T13BVED8EKJ4KAHZ7HJDKT"]},
        {"id": "s-a", "title": "A", "channels": ["01M4T13BVED8EKJ4KAHZ7HJDKT"]},
        {"id": "s-b", "title": "B", "channels": []},
    ]
    assert await run_case(False) == expected
    assert await run_case(True) == expected


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_preserves_the_original_category_evidence(tmp_path: Path) -> None:
    config = _make_repair_config(tmp_path)
    state = MigrationState(
        stoat_server_id=R_SERVER,
        category_map={"d-missing": "s-missing"},
        category_names={"d-missing": "Missing"},
    )
    categories = [{"id": "s-kept", "title": "Kept", "channels": ["s-other"]}]
    before = json.loads(json.dumps(categories))
    view = ServerReadView(
        R_SERVER,
        frozenset({"s-other"}),
        {"s-other": {"_id": "s-other", "name": "Other"}},
        {},
        categories,
    )
    report = _report_with("category_missing", "fail", discord_id="d-missing")
    report.results[0].stoat_id = "s-missing"
    writes = AsyncMock()
    with (
        patch("discord_ferry.migrator.verify.run_check", new=AsyncMock(return_value=report)),
        patch.object(engine_module, "_initialize_upload_limits", new=AsyncMock()),
        patch.object(engine_module, "_live_server_view", new=AsyncMock(return_value=view)),
        patch.object(engine_module, "api_upsert_categories", new=writes),
        patch.object(
            engine_module,
            "api_fetch_server",
            new=AsyncMock(return_value={"default_permissions": FERRY_MIN_PERMISSIONS}),
        ),
    ):
        outcome = await run_repair(config, state, [], lambda event: None)
    assert len(outcome.recreated_categories) == 1
    assert [c["id"] for c in writes.await_args.args[4]] == ["s-kept", "s-missing"]
    assert view.categories == before


@pytest.mark.parametrize("stage", ["initial", "fresh"])
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_invalid_server_read_stops_repair_writes(tmp_path: Path, stage: str) -> None:
    config = _make_repair_config(tmp_path)
    state = MigrationState(
        stoat_server_id=R_SERVER,
        role_map={"d-role": "s-old-role"},
        created_role_names={"d-role": "Kept"},
    )
    state.pending_emoji_rewrites = {"d-emoji": {"old": "s-old", "new": "s-new", "server": R_SERVER}}
    before = dataclasses.asdict(state)
    report = _report_with("role_missing", "fail", discord_id="d-role")
    report.results[0].stoat_id = "s-old-role"
    role_create = AsyncMock(return_value=True)
    emoji_pass = AsyncMock()
    with (
        contextlib.ExitStack() as stack,
        aioresponses() as mock,
    ):
        stack.enter_context(
            patch.object(engine_module, "_initialize_upload_limits", new=AsyncMock())
        )
        stack.enter_context(patch.object(engine_module, "_recreate_role", new=role_create))
        stack.enter_context(patch.object(engine_module, "_run_emoji_repair_pass", new=emoji_pass))
        if stage == "fresh":
            stack.enter_context(
                patch("discord_ferry.migrator.verify.run_check", new=AsyncMock(return_value=report))
            )
        plain = {"_id": R_SERVER, "channels": [], "roles": {}}
        mock.get(f"{BASE_URL}/servers/{R_SERVER}", payload=plain, repeat=True)
        mock.get(
            f"{BASE_URL}/servers/{R_SERVER}?include_channels=true",
            payload={**plain, "categories": None},
        )
        with pytest.raises(MigrationError, match="Invalid response field categories"):
            await run_repair(config, state, [], lambda event: None)
    role_create.assert_not_awaited()
    if stage == "initial":
        emoji_pass.assert_not_awaited()
    assert state.role_map == before["role_map"]
    assert state.pending_emoji_rewrites == before["pending_emoji_rewrites"]
    assert all(method == "GET" for method, url in mock.requests)


@pytest.mark.usefixtures("publication_permission_collaborator")
async def test_raw_healthy_repair_makes_zero_server_writes(tmp_path: Path) -> None:
    from discord_ferry.migrator.verify import run_check

    capture = FIXTURES_DIR / "stoat_0_15_7"
    server = "01M4T13BVE9P80WR51EWTAWMKQ"
    state = MigrationState(
        stoat_server_id=server,
        channel_map={
            "800000000000000002": "01M4T13BVED8EKJ4KAHZ7HJDKT",
            "800000000000000003": "01M4T13BVTR4JFT1QM7QN1GFSG",
        },
        role_map={"800000000000000004": "01M4T13BVX18ECH3D281K6NGAC"},
        category_map={
            "800000000000000005": "fixture-visible",
            "800000000000000006": "fixture-hidden",
        },
        category_names={
            "800000000000000005": "Visible category",
            "800000000000000006": "Hidden category",
        },
        channel_categories={
            "800000000000000002": "800000000000000005",
            "800000000000000003": "800000000000000006",
        },
        message_map={"100000000000000001": "00000000000000000000000000"},
        channel_high_water={"800000000000000002": "100000000000000001"},
        channel_message_counts={"800000000000000002": 1},
        completed_channel_ids={"800000000000000002", "800000000000000003"},
    )
    before = dataclasses.asdict(state)
    with aioresponses() as mock:
        mock.get(
            f"{BASE_URL}/servers/{server}",
            body=(capture / "owner-plain.json").read_bytes(),
            repeat=True,
        )
        mock.get(
            f"{BASE_URL}/servers/{server}?include_channels=true",
            body=(capture / "owner-expanded.json").read_bytes(),
            repeat=True,
        )
        mock.get(f"{BASE_URL}/servers/{server}/emojis", payload=[], repeat=True)
        mock.get(f"{BASE_URL}/", payload={}, repeat=True)
        for channel in ("01M4T13BVED8EKJ4KAHZ7HJDKT", "01M4T13BVTR4JFT1QM7QN1GFSG"):
            mock.get(
                f"{BASE_URL}/channels/{channel}/messages?limit=100&sort=Latest",
                payload=[{"_id": "00000000000000000000000000"}]
                if channel.endswith("HJDKT")
                else [],
                repeat=True,
            )
        check = await run_check(BASE_URL, TOKEN, state, lambda event: None)
        assert check.counts() == {"ok": 7, "warn": 0, "fail": 0, "unverifiable": 1}
        assert [result.kind for result in check.results if result.status == "unverifiable"] == [
            "permission_unverified"
        ]
        config = _make_repair_config(tmp_path, incremental=True)
        for _ in range(2):
            outcome = await run_repair(config, state, [], lambda event: None)
            state = load_state(config.output_dir)
        export = DCEExport(
            guild=DCEGuild(id="d-guild", name="Fixture"),
            channel=DCEChannel(id="800000000000000002", type=0, name="Visible"),
            messages=[
                DCEMessage(
                    id="100000000000000001",
                    type="Default",
                    timestamp="2026-10-13T00:00:00Z",
                    content="Already copied",
                    author=DCEAuthor(id="d-author", name="Fixture"),
                )
            ],
            message_count=1,
        )
        await messages_module.run_messages(config, state, [export], lambda event: None)
        assert all(method == "GET" for method, url in mock.requests)
    assert (
        outcome.recreated_channels == outcome.recreated_roles == outcome.recreated_categories == []
    )
    assert state.channel_map == before["channel_map"]
    assert state.role_map == before["role_map"]
    assert state.category_map == before["category_map"]
    assert state.message_map == before["message_map"]
    assert state.channel_high_water == before["channel_high_water"]
    assert state.channel_categories == before["channel_categories"]
    assert state.completed_channel_ids == before["completed_channel_ids"]


def _partition_counts(events: list[MigrationEvent]) -> tuple[int, int]:
    """Read the (structure, tail) work counts out of run_repair's own event.

    Without this the request-count assertions below are INERT until a later
    chunk gives repair something to send: a mis-partition changes which lists
    fill, and with nothing consuming those lists yet no request happens either
    way. Measured, not assumed: swapping the `kind` test for a `status` one, and
    widening the tail set, both survived until these counts were asserted.
    """
    for event in reversed(events):
        match = re.search(r"(\d+) entities to recreate, (\d+) channels", event.message)
        if match:
            return int(match.group(1)), int(match.group(2))
    raise AssertionError(f"run_repair emitted no partition summary: {[e.message for e in events]}")


async def _repair_with_report(
    tmp_path: Path, report: CheckReport
) -> tuple[Any, list[Any], list[MigrationEvent]]:
    """Drive run_repair against a fixed report and hand back the request log."""
    config = _make_repair_config(tmp_path)
    state = MigrationState(stoat_server_id=R_SERVER, channel_map={R_D_CHANNEL: R_S_CHANNEL})
    events: list[MigrationEvent] = []

    async def _fake_check(*_a: Any, **_k: Any) -> CheckReport:
        return report

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
        aioresponses() as m,
    ):
        m.get(f"{BASE_URL}/", payload={})
        # The #957 convergence check spends another GET on every non-dry repair;
        # a stored default of 0 with no metadata makes it a no-op.
        m.get(
            f"{BASE_URL}/servers/{R_SERVER}",
            payload={"id": R_SERVER, "default_permissions": 0},
            repeat=True,
        )
        await run_repair(config, state, [], events.append)
        requests = list(m.requests)
    return state, requests, events


def _assert_repair_baseline_requests(requests: list[Any]) -> None:
    """Assert the limit discovery and convergence reads, with no repair request."""
    request_urls = [str(url) for _, url in requests]
    assert request_urls.count(f"{BASE_URL}/") == 1
    assert request_urls.count(f"{BASE_URL}/servers/{R_SERVER}") == 1
    assert len(requests) == 2, f"repair sent more than its two baseline GETs: {requests}"


@pytest.mark.parametrize(
    "kind",
    [
        "check_error",
        "tail_not_recorded",
        "tail_window_exhausted",
        "channel_not_visible",
        "category_title_unknown",
    ],
)
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_never_acts_on_an_unverifiable_result(tmp_path: Path, kind: str) -> None:
    """The check could not look, so there is nothing to act on.

    Acting anyway is guessing at a live server. Asserts the REQUEST COUNT: an
    assertion that the report is unchanged would pass against a repair that
    sent something and then failed.
    """
    _, requests, events = await _repair_with_report(tmp_path, _report_with(kind, "unverifiable"))
    _assert_repair_baseline_requests(requests)
    assert [r for r in requests if "include_channels" in str(r[1])] == [], (
        f"repair acted on an unverifiable {kind}"
    )
    assert _partition_counts(events) == (0, 0), f"an unverifiable {kind} entered the work lists"


@pytest.mark.parametrize("kind", ["channel_renamed", "role_renamed", "category_title_mismatch"])
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_never_acts_on_a_warn_result(tmp_path: Path, kind: str) -> None:
    """A rename almost always means the operator renamed it on purpose.

    A user who asked to fix failures did not ask to have their own edits
    overruled, which is why warn is excluded and fail is not.
    """
    _, requests, events = await _repair_with_report(tmp_path, _report_with(kind, "warn"))
    _assert_repair_baseline_requests(requests)
    assert [r for r in requests if "include_channels" in str(r[1])] == [], (
        f"repair acted on a warn: {kind}"
    )
    assert _partition_counts(events) == (0, 0), f"a warn {kind} entered the work lists"


@pytest.mark.parametrize(
    "kind",
    [
        "tail_present",
        "channel_empty",
        "nothing_expected",
        "tail_not_recorded",
        "tail_window_exhausted",
    ],
)
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_never_acts_on_a_non_actionable_tail_kind(tmp_path: Path, kind: str) -> None:
    """Only tail_absent and tail_and_after_absent are repairable tails."""
    status = "fail" if kind == "channel_empty" else "ok"
    _, requests, events = await _repair_with_report(tmp_path, _report_with(kind, status))
    _assert_repair_baseline_requests(requests)
    assert [r for r in requests if "include_channels" in str(r[1])] == [], (
        f"repair acted on a non-actionable tail kind: {kind}"
    )
    assert _partition_counts(events) == (0, 0), f"{kind} entered the work lists"


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_recreates_a_missing_forum_index_channel(tmp_path: Path) -> None:
    """#311. No longer a deliberate exclusion: a deleted forum index is recreated.

    The forum index is stored under a SYNTHETIC `channel_map["forum-index-{key}"]`,
    so the check reports a deleted one as channel_missing like any channel. It now
    routes into the forum-index recreation path (its own session block, which runs
    even when structure_work is empty) rather than being declined.
    """
    forum_key = "forum-index-800000000000000009"
    report = _report_with("channel_missing", "fail", discord_id=forum_key)
    config = _make_repair_config(tmp_path)
    state = MigrationState(stoat_server_id=R_SERVER, channel_map={R_D_CHANNEL: R_S_CHANNEL})
    events: list[MigrationEvent] = []
    with (
        patch("discord_ferry.migrator.verify.run_check", new=AsyncMock(return_value=report)),
        patch.object(
            engine_module,
            "_live_server_view",
            new=AsyncMock(return_value=ServerReadView(R_SERVER, frozenset(), {}, {}, [])),
        ),
        patch.object(
            engine_module, "_recreate_forum_index", new=AsyncMock(return_value=True)
        ) as recreate,
    ):
        await run_repair(config, state, [], events.append)

    recreate.assert_awaited_once()
    assert not any(w.get("type") == "forum_index_not_repairable" for w in state.warnings), (
        "the forum index was declined instead of recreated"
    )


async def _repair_recording_saves(
    tmp_path: Path, report: CheckReport, **config_overrides: Any
) -> tuple[list[Any], list[Any], list[MigrationEvent]]:
    """Drive run_repair and record every save_state call and HTTP request."""
    config = _make_repair_config(tmp_path, **config_overrides)
    state = MigrationState(stoat_server_id=R_SERVER, channel_map={R_D_CHANNEL: R_S_CHANNEL})
    events: list[MigrationEvent] = []
    saves: list[Any] = []

    async def _fake_check(*_a: Any, **_k: Any) -> CheckReport:
        return report

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
        patch.object(engine_module, "save_state", lambda *a, **k: saves.append(a)),
        aioresponses() as m,
    ):
        # The collision fetch fires whenever the partition found structure work.
        # Registered with repeat so a report with none simply never uses it, which
        # is what test_repair_fetches_the_collision_set_only_when_recreating then
        # asserts by counting.
        _register_repair_server_reads(m, _server_with_channels("general"), repeat=True)
        await run_repair(config, state, [], events.append)
        requests = list(m.requests)
    return saves, requests, events


async def test_repair_dry_run_never_calls_save_state_at_all(tmp_path: Path) -> None:
    """Not "called with no changes". NEVER CALLED.

    run_check raises outright on a dry-run STATE, because a dry run fills the id
    maps with `dry-` sentinels naming entities nobody created. So a repair that
    wrote sentinels into a real state file would make that state permanently
    uncheckable, which is the exact opposite of what this tool is for.

    Paired with the non-dry-run test below, which is what stops this one being
    inert: an implementation that never saved at all would satisfy this
    assertion and look correct.
    """
    saves, requests, _ = await _repair_recording_saves(
        tmp_path, _report_with("channel_missing", "fail"), dry_run=True
    )
    assert saves == [], "a dry run wrote state"
    assert requests == [], "a dry run made a write request"


async def test_repair_saves_state_when_not_a_dry_run(tmp_path: Path) -> None:
    """The other half, so the dry-run assertion above can actually fail.

    Without this, `save_state` removed entirely would pass the dry-run test.

    Deliberately not an exact count. Repair saves after EACH recreation as well
    as at the end, for the reason run_roles already saves mid-loop: a hard kill
    between a create and the save leaves the id map naming the entity that is
    gone, so the next run's check reports it missing again and repair creates a
    SECOND one. Asserting a number here would make that durability property look
    like a regression the next time it changes.
    """
    saves, _, _ = await _repair_recording_saves(tmp_path, _report_with("channel_missing", "fail"))
    assert saves, "a real run wrote no state at all"


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_an_interrupted_repair_keeps_what_it_already_recreated(tmp_path: Path) -> None:
    """The finding the chunk 4 review produced, and the reason for the per-entity save.

    Two channels need recreating and the second create fails. Without a save
    between them, the first channel's new id is lost: state still names the
    deleted one, the next run's check reports it missing again, and repair
    creates a duplicate. run_roles saves mid-loop for exactly this reason and
    says so in its own comment.
    """
    second = "800000000000000002"
    config = _make_repair_config(tmp_path)
    state = MigrationState(
        stoat_server_id=R_SERVER,
        channel_map={R_D_CHANNEL: R_S_CHANNEL, second: "01JSTOATCHN0000000002ND"},
        created_channel_names={R_D_CHANNEL: "general", second: "random"},
    )
    saved_ids: list[str] = []

    report = CheckReport()
    for did, sid in ((R_D_CHANNEL, R_S_CHANNEL), (second, "01JSTOATCHN0000000002ND")):
        report.add(
            name=f"channel:{did}",
            status="fail",
            kind="channel_missing",
            detail="fixture",
            discord_id=did,
            stoat_id=sid,
        )

    async def _fake_check(*_a: Any, **_k: Any) -> CheckReport:
        return report

    def _record_save(st: MigrationState, _out: Path) -> None:
        saved_ids.append(st.channel_map[R_D_CHANNEL])

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
        patch.object(engine_module, "save_state", _record_save),
        aioresponses() as m,
    ):
        _register_repair_server_reads(m, _server_with_channels(), repeat=True)
        m.post(
            f"{BASE_URL}/servers/{R_SERVER}/channels",
            payload={"_id": "01J5T000000000000000009500", "name": "general"},
        )
        m.post(f"{BASE_URL}/servers/{R_SERVER}/channels", status=500)
        with contextlib.suppress(Exception):
            await run_repair(
                config,
                state,
                [_export_for(R_D_CHANNEL), _export_for(second, name="random")],
                lambda _e: None,
            )

    assert "01J5T000000000000000009500" in saved_ids, (
        "the first recreation was never persisted, so an interruption after it would "
        "leave state naming the deleted channel and the next run would duplicate it"
    )


async def test_repair_dry_run_says_what_it_would_have_done(tmp_path: Path) -> None:
    """A dry run that reports nothing is indistinguishable from a broken one."""
    _, _, events = await _repair_recording_saves(
        tmp_path, _report_with("channel_missing", "fail"), dry_run=True
    )
    assert any("dry run" in e.message.lower() for e in events), (
        f"the dry run never said it was one: {[e.message for e in events]}"
    )
    assert _partition_counts(events) == (1, 0), "the dry run did not report the work it found"


async def test_repair_does_not_swallow_a_check_error(tmp_path: Path) -> None:
    """CheckError propagates to the shell, which turns it into an exit code.

    run_check raises it on a dry-run state and on a state recording no server.
    Catching it here would leave the operator with a repair that reported
    success against a state it never managed to read.
    """
    config = _make_repair_config(tmp_path)
    state = MigrationState(stoat_server_id=R_SERVER)

    async def _raises(*_a: Any, **_k: Any) -> CheckReport:
        raise CheckError("cannot check this migration")

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_raises),
        pytest.raises(CheckError),
    ):
        await run_repair(config, state, [], lambda _e: None)


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_rebuilds_a_forum_index_whose_tail_is_missing(tmp_path: Path) -> None:
    """#311. A forum index whose channel survives but message is gone now rebuilds.

    The tail of a forum index channel IS the index message. It routes into the
    forum-index REBUILD path (no channel create, just the shared rebuild helper),
    not into the generic tail work and not into a decline.
    """
    report = CheckReport()
    report.add(
        name="tail:forum-index-800000000000000009",
        status="fail",
        kind="tail_absent",
        detail="fixture",
        discord_id="forum-index-800000000000000009",
        stoat_id="01JSTOATCHN000000000IDX",
    )
    config = _make_repair_config(tmp_path)
    state = MigrationState(stoat_server_id=R_SERVER, channel_map={R_D_CHANNEL: R_S_CHANNEL})
    events: list[MigrationEvent] = []
    with (
        patch("discord_ferry.migrator.verify.run_check", new=AsyncMock(return_value=report)),
        patch.object(engine_module, "_rebuild_one_forum_index", new=AsyncMock()) as rebuild,
    ):
        await run_repair(config, state, [], events.append)

    assert _partition_counts(events) == (0, 0), "a forum index entered the generic tail work"
    rebuild.assert_awaited_once()
    assert rebuild.await_args.args[3] == "800000000000000009", "wrong forum key rebuilt"
    assert not any(w.get("type") == "forum_index_not_repairable" for w in state.warnings)


async def test_repair_dry_run_does_not_mutate_state_warnings(tmp_path: Path) -> None:
    """A preview that changes state is not a preview.

    The forum index notice reaches the operator as an EVENT either way, so a dry
    run loses no information by leaving state.warnings alone. Without this, a
    dry run appended a warning it then never saved, which is a record nobody
    asked for and nobody would ever see.
    """
    report = CheckReport()
    report.add(
        name="channel:forum-index-800000000000000009",
        status="fail",
        kind="channel_missing",
        detail="fixture",
        discord_id="forum-index-800000000000000009",
        stoat_id="01JSTOATCHN000000000IDX",
    )
    config = _make_repair_config(tmp_path, dry_run=True)
    state = MigrationState(stoat_server_id=R_SERVER)
    events: list[MigrationEvent] = []

    async def _fake_check(*_a: Any, **_k: Any) -> CheckReport:
        return report

    with patch("discord_ferry.migrator.verify.run_check", new=_fake_check):
        await run_repair(config, state, [], events.append)

    assert state.warnings == [], f"a dry run mutated state.warnings: {state.warnings}"
    assert any("forum index" in e.message.lower() for e in events), (
        "the dry run hid the exclusion instead of reporting it"
    )


def _register_repair_server_reads(
    mock: aioresponses,
    payload: dict[str, Any],
    *,
    repeat: bool = False,
    plain_overrides: dict[str, Any] | None = None,
) -> None:
    """Register two flat reads from explicit plain/visible fixture evidence."""
    plain = {"default_permissions": 0, **(plain_overrides or {}), **payload["plain"]}
    mock.get(f"{BASE_URL}/servers/{R_SERVER}", payload=plain, repeat=True)
    mock.get(
        f"{BASE_URL}/servers/{R_SERVER}?include_channels=true",
        payload={**plain, "channels": payload["channels"]},
        repeat=repeat,
    )


def _server_with_channels(*names: str) -> dict[str, Any]:
    """Plain membership and visible objects for two separate read responses.

    Stoat ids stay visibly different from the names, so a test cannot pass by
    comparing a value with itself.
    """
    ids = [f"01JSTOATCHN00000000{i:04d}" for i in range(len(names))]
    return {
        "plain": {"_id": R_SERVER, "channels": ids},
        "channels": [{"_id": cid, "name": n} for cid, n in zip(ids, names, strict=True)],
    }


async def test_the_collision_set_comes_from_the_live_server(tmp_path: Path) -> None:
    """The names currently on the server, not the names the export would produce.

    A channel originally created as `general-1`, whose collision partner has
    since been deleted, should come back as `general`. Building the set from the
    export would carry the migration's input into a context where it is wrong.
    """
    config = _make_repair_config(tmp_path)
    state = MigrationState(stoat_server_id=R_SERVER)
    with aioresponses() as m:
        _register_repair_server_reads(m, _server_with_channels("general", "announcements"))
        async with aiohttp.ClientSession() as session:
            view = await engine_module._live_server_view(session, config, state)
            names = view.channel_names
    assert names == {"general", "announcements"}


async def test_the_collision_set_skips_an_unreadable_name(tmp_path: Path) -> None:
    """An unreadable name contributes nothing rather than None.

    The payload is dict[str, Any], so mypy cannot catch a missing or non-string
    name. An unreadable entry must be skipped, not coerced: a None in a set[str]
    would blow up make_unique_channel_name later, far from the cause.
    """
    config = _make_repair_config(tmp_path)
    state = MigrationState(stoat_server_id=R_SERVER)
    payload = {
        "plain": {
            "_id": R_SERVER,
            "channels": [
                "01JSTOATCHN000000000AAA",
                "01JSTOATCHN000000000BBB",
                "01JSTOATCHN000000000CCC",
            ],
        },
        "channels": [
            {"_id": "01JSTOATCHN000000000AAA", "name": "general"},
            {"_id": "01JSTOATCHN000000000BBB"},  # no name key at all
            {"_id": "01JSTOATCHN000000000CCC", "name": None},  # explicit null
        ],
    }
    with aioresponses() as m:
        _register_repair_server_reads(m, payload)
        async with aiohttp.ClientSession() as session:
            view = await engine_module._live_server_view(session, config, state)
            names = view.channel_names
    assert names == {"general"}


async def test_repair_fetches_the_collision_set_only_when_recreating(tmp_path: Path) -> None:
    """No structure work, no recreation request on the /servers bucket.

    The #957 convergence check still spends its single GET here; that is the
    documented exception.

    Paired with the test below, which is what stops this one passing against a
    repair that never fetches at all.
    """
    _, requests, _ = await _repair_recording_saves(tmp_path, _report_with("tail_absent", "fail"))
    fetches = [k for k in requests if "include_channels" in str(k[1])]
    assert fetches == [], "repair fetched the collision set with nothing to recreate"


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_fetches_the_collision_set_when_there_is_work(tmp_path: Path) -> None:
    """The other half, so the assertion above can fail."""
    config = _make_repair_config(tmp_path)
    state = MigrationState(stoat_server_id=R_SERVER)
    events: list[MigrationEvent] = []

    async def _fake_check(*_a: Any, **_k: Any) -> CheckReport:
        return _report_with("channel_missing", "fail")

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
        patch.object(engine_module, "save_state", lambda *a, **k: None),
        aioresponses() as m,
    ):
        _register_repair_server_reads(m, _server_with_channels("general"))
        await run_repair(config, state, [], events.append)

    assert any("names already on the server" in e.message for e in events), (
        f"repair never fetched the collision set: {[e.message for e in events]}"
    )


D_ROLE = "900000000000000001"
S_ROLE_OLD = "01JSTOATROL000000000OLD"
S_ROLE_NEW = "01JSTOATROL000000000NEW"


async def _repair_recreating_role(
    tmp_path: Path,
    *,
    recorded_name: str | None = "moderator",
    create_payload: dict[str, Any] | None = None,
    role_meta: Any = None,
    metadata_present: bool = False,
    capture_edits: list[dict[str, object]] | None = None,
    autumn_upload_status: int = 200,
) -> tuple[MigrationState, list[Any], list[MigrationEvent]]:
    """Drive run_repair against one role_missing result.

    ``role_meta`` (a RoleMeta) writes a discord_metadata.json carrying it under
    D_ROLE, so repair restores the role's attributes. ``metadata_present`` writes
    a metadata file with NO RoleMeta for the role (the "role absent from
    role_metadata" case). ``capture_edits`` collects every role-edit PATCH body.
    """
    from discord_ferry.discord.metadata import (
        DiscordMetadata,
        save_discord_metadata,
    )

    config = _make_repair_config(tmp_path)
    state = MigrationState(
        stoat_server_id=R_SERVER, role_map={D_ROLE: S_ROLE_OLD}, autumn_url=AUTUMN_URL
    )
    if recorded_name is not None:
        state.created_role_names[D_ROLE] = recorded_name

    if role_meta is not None or metadata_present:
        meta = DiscordMetadata(
            guild_id=_GUILD_ID,
            fetched_at="t",
            server_default_permissions=0,
            role_permissions={},
            channel_metadata={},
            role_metadata={D_ROLE: role_meta} if role_meta is not None else {},
        )
        save_discord_metadata(meta, config.output_dir)

    events: list[MigrationEvent] = []

    report = CheckReport()
    report.add(
        name=f"role:{D_ROLE}",
        status="fail",
        kind="role_missing",
        detail="fixture",
        discord_id=D_ROLE,
        stoat_id=S_ROLE_OLD,
    )

    async def _fake_check(*_a: Any, **_k: Any) -> CheckReport:
        return report

    def _capture_patch(url: object, **kwargs: Any) -> None:
        if capture_edits is not None:
            capture_edits.append(kwargs.get("json", {}))

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
        patch.object(engine_module, "save_state", lambda *a, **k: None),
        patch(
            "discord_ferry.migrator.structure.download_role_icon",
            new=AsyncMock(
                return_value=bytes.fromhex(
                    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
                    "0000000d49444154789c6360606060000000050001a5f645400000000049454e44ae426082"
                )
            ),
        ),
        aioresponses() as m,
    ):
        _register_repair_server_reads(m, _server_with_channels("general"), repeat=True)
        m.post(
            f"{BASE_URL}/servers/{R_SERVER}/roles",
            payload=create_payload if create_payload is not None else {"id": S_ROLE_NEW},
        )
        m.patch(
            f"{BASE_URL}/servers/{R_SERVER}/roles/{S_ROLE_NEW}",
            payload={},
            repeat=True,
            callback=_capture_patch,  # type: ignore[arg-type]
        )
        m.post(f"{AUTUMN_URL}/icons", payload={"id": "autumn-icon-id"}, status=autumn_upload_status)
        await run_repair(config, state, [], events.append)
        requests = list(m.requests)
    return state, requests, events


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_recreates_a_missing_role_and_records_its_new_id(tmp_path: Path) -> None:
    """role_map moves to the new Stoat id under the UNCHANGED Discord key."""
    state, _, _ = await _repair_recreating_role(tmp_path)
    assert state.role_map[D_ROLE] == S_ROLE_NEW, (
        f"role_map still names the deleted role: {state.role_map}"
    )
    assert D_ROLE in state.role_map, "the Discord key changed, which it must never do"


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_recreated_role_records_the_name_from_the_response(tmp_path: Path) -> None:
    """The RESPONSE, not the local variable, per the rule 2.17.0 established.

    api_create_role answers with `id`, while api_create_channel answers with
    `_id`. The five create routes disagree by design and a pass that makes them
    consistent breaks two of the three. This drives a response whose name
    DIFFERS from what was sent, because in every other case the two are equal
    and nothing distinguishes recording one from the other.
    """
    state, _, _ = await _repair_recreating_role(
        tmp_path, create_payload={"id": S_ROLE_NEW, "name": "moderator-renamed-by-server"}
    )
    assert state.created_role_names[D_ROLE] == "moderator-renamed-by-server", (
        "the recorded name came from the local variable, not the create response"
    )


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_declines_a_role_it_has_no_recorded_name_for(tmp_path: Path) -> None:
    """A KNOWN LIMIT for a state written before 2.17.0, not a missing feature.

    The name to recreate a role under is the one Ferry SENT, which lives in
    created_role_names. A migration run before 2.17.0 recorded none, and there
    is nothing to reconstruct it from: the Discord name is not in state, and
    inventing one would produce a role that silently differs from what the
    server lost. So repair declines and says so.

    Asserts ZERO create requests, not merely that role_map is unchanged: a
    repair that created a role and then failed to record it would pass the
    weaker assertion while leaving an orphan on the server.
    """
    state, requests, _ = await _repair_recreating_role(tmp_path, recorded_name=None)
    creates = [k for k in requests if str(k[1]).endswith("/roles")]
    assert creates == [], "repair created a role it could not name correctly"
    assert state.role_map[D_ROLE] == S_ROLE_OLD, "role_map moved without a creation"
    assert any(
        w.get("type") == "no_recorded_name" and w.get("phase") == "repair" for w in state.warnings
    ), f"no warning explains why the role was skipped: {state.warnings}"


def _export_for(
    channel_id: str, *, name: str = "general", ch_type: int = 0, topic: str = ""
) -> Any:
    """One DCEExport carrying a channel's identity, with no messages."""
    return DCEExport(
        guild=DCEGuild(id="900000000000000009", name="Guild", icon_url=""),
        channel=DCEChannel(id=channel_id, type=ch_type, name=name, topic=topic),
        messages=[],
    )


async def _repair_recreating_channel(
    tmp_path: Path,
    *,
    recorded_name: str | None = "general-1",
    exports: list[Any] | None = None,
    live_names: tuple[str, ...] = (),
    create_payload: dict[str, Any] | None = None,
) -> tuple[MigrationState, list[Any], list[MigrationEvent]]:
    """Drive run_repair against one channel_missing result."""
    config = _make_repair_config(tmp_path)
    state = MigrationState(stoat_server_id=R_SERVER, channel_map={R_D_CHANNEL: R_S_CHANNEL})
    if recorded_name is not None:
        state.created_channel_names[R_D_CHANNEL] = recorded_name
    events: list[MigrationEvent] = []

    async def _fake_check(*_a: Any, **_k: Any) -> CheckReport:
        return _report_with("channel_missing", "fail")

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
        patch.object(engine_module, "save_state", lambda *a, **k: None),
        aioresponses() as m,
    ):
        _register_repair_server_reads(m, _server_with_channels(*live_names), repeat=True)
        m.post(
            f"{BASE_URL}/servers/{R_SERVER}/channels",
            payload=create_payload
            if create_payload is not None
            else {"_id": "01J5T000000000000000009500", "name": "general"},
        )
        await run_repair(
            config,
            state,
            exports if exports is not None else [_export_for(R_D_CHANNEL)],
            events.append,
        )
        sent = _created_channel_body(m)
    return state, sent, events


def _created_channel_body(mock: aioresponses) -> dict[str, Any] | None:
    """The JSON body of the channel-create POST, or None if none was made.

    aioresponses keys its request log by (method, URL), so the body has to be
    read out of the call record rather than by indexing the key list.
    """
    for (method, url), calls in mock.requests.items():
        if method == "POST" and str(url).endswith("/channels"):
            body = calls[0].kwargs.get("json")
            return body if isinstance(body, dict) else None
    return None


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_recreates_a_missing_channel_and_records_its_new_id(
    tmp_path: Path,
) -> None:
    """channel_map moves to the new Stoat id under the UNCHANGED Discord key."""
    state, _, _ = await _repair_recreating_channel(tmp_path)
    assert state.channel_map[R_D_CHANNEL] == "01J5T000000000000000009500"
    assert state.created_channel_names[R_D_CHANNEL] == "general"


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_recreated_channel_drops_a_suffix_its_partner_no_longer_needs(
    tmp_path: Path,
) -> None:
    """The whole reason the collision set comes from the live server.

    The channel was originally created as `general-1`, because a `general`
    already existed at migration time. That partner has since been deleted, so
    the live set does not contain `general` and the recreation should take the
    unsuffixed name. Building the set from the export would carry the
    migration's input into a context where it is wrong and keep the -1 forever.
    """
    _, sent, _ = await _repair_recreating_channel(
        tmp_path, recorded_name="general-1", live_names=("announcements",)
    )
    assert sent is not None, "no channel was created"
    assert sent["name"] == "general-1", (
        "repair renamed a channel it was asked to restore; the recorded name is what "
        "Ferry sent and must be reused verbatim when the live server has no conflict"
    )


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_recreated_channel_avoids_a_name_the_server_now_holds(tmp_path: Path) -> None:
    """A name taken since the migration must not be reused.

    Stoat would accept the duplicate, and the operator would end up with two
    channels of the same name and no way to tell them apart in the client.
    """
    _, sent, _ = await _repair_recreating_channel(
        tmp_path, recorded_name="general", live_names=("general",)
    )
    assert sent is not None, "no channel was created"
    assert sent["name"] != "general", "repair reused a name the server already holds"
    assert sent["name"].startswith("general-"), f"unexpected disambiguation: {sent['name']}"


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_recreated_voice_channel_is_recreated_as_voice(tmp_path: Path) -> None:
    """The type comes from the export, because state records none.

    A voice channel restored as text is a different channel: nobody can join it.
    Discord type 2 is the only one that maps to a Stoat Voice channel.
    """
    _, sent, _ = await _repair_recreating_channel(
        tmp_path, exports=[_export_for(R_D_CHANNEL, name="Lounge", ch_type=2)]
    )
    assert sent is not None, "no channel was created"
    assert sent.get("type") == "Voice", f"a voice channel was recreated as {sent.get('type')}"


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_truncates_a_long_channel_topic(tmp_path: Path) -> None:
    """A topic longer than 1024 chars is truncated before reaching the Stoat API."""
    long_topic = "t" * 2000
    _, sent, _ = await _repair_recreating_channel(
        tmp_path, exports=[_export_for(R_D_CHANNEL, topic=long_topic)]
    )
    assert sent is not None, "no channel was created"
    desc = sent.get("description")
    assert desc is not None, "description was not sent"
    assert len(desc) == 1024


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_declines_a_channel_missing_from_the_export(tmp_path: Path) -> None:
    """A KNOWN LIMIT, not a missing feature.

    The channel type lives only in the export, and a channel restored as the
    wrong type is a different channel. If the operator points repair at a
    narrower export than the migration used, repair declines that channel and
    says so rather than guessing Text.
    """
    state, sent, _ = await _repair_recreating_channel(tmp_path, exports=[])
    assert sent is None, "repair created a channel it could not type correctly"
    assert state.channel_map[R_D_CHANNEL] == R_S_CHANNEL
    assert any(w.get("type") == "not_in_export" for w in state.warnings), state.warnings


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_the_collision_set_is_not_built_from_the_export(tmp_path: Path) -> None:
    """The case that separates the live set from an export-derived one.

    Added because a mutant building the set from the exports SURVIVED the other
    channel tests. In each of those, both implementations happened to return the
    same name, so nothing distinguished them: the fixture could not tell the
    design decision from its opposite.

    This one can. The channel being recreated is itself named in the exports, so
    its own name is always in an exports-derived set, which would force a suffix
    onto EVERY recreated channel. The live server holds no such name, so the
    correct set is empty and the name is reused verbatim.
    """
    _, sent, _ = await _repair_recreating_channel(
        tmp_path,
        recorded_name="general",
        live_names=(),  # the server holds nothing
        exports=[_export_for(R_D_CHANNEL, name="general")],  # the exports hold itself
    )
    assert sent is not None, "no channel was created"
    assert sent["name"] == "general", (
        "the collision set came from the exports, so the channel collided with its own "
        "entry there and took a suffix it does not need"
    )


def _write_discord_metadata(
    output_dir: Path,
    *,
    channel_id: str = R_D_CHANNEL,
    role_id: str = D_ROLE,
    with_channel_override: bool = True,
    server_default: int = 4_194_304,
    default_allow: int = 1_048_576,
    role_allow: int = 2_097_152,
) -> None:
    """Write a real discord_metadata.json, round-tripped through the codec.

    Built from the dataclasses and serialised with the module's own writer, so a
    field renamed upstream breaks this fixture loudly rather than leaving it
    silently describing a shape the loader no longer reads.
    """
    from discord_ferry.discord.metadata import (
        ChannelMeta,
        DiscordMetadata,
        PermissionPair,
        RoleOverride,
        _meta_to_dict,
    )

    channel_meta = ChannelMeta(
        nsfw=False,
        default_override=PermissionPair(allow=default_allow, deny=0)
        if with_channel_override
        else None,
        role_overrides=[RoleOverride(discord_role_id=role_id, allow=role_allow, deny=8)]
        if with_channel_override
        else [],
    )
    meta = DiscordMetadata(
        guild_id="900000000000000009",
        fetched_at="2026-08-13T00:00:00+00:00",
        server_default_permissions=server_default,
        role_permissions={role_id: PermissionPair(allow=4_194_304, deny=16)},
        channel_metadata={channel_id: channel_meta},
    )
    (output_dir / "discord_metadata.json").write_text(
        json.dumps(_meta_to_dict(meta)), encoding="utf-8"
    )


def _permission_calls(mock: aioresponses) -> list[str]:
    """Every permission URL the run touched, in order."""
    return [
        str(url) for (_method, url), _calls in mock.requests.items() if "/permissions/" in str(url)
    ]


def _permission_bodies(mock: aioresponses) -> dict[str, Any]:
    """The JSON body of the first request to each permission URL the run touched."""
    return {
        str(url): calls[0].kwargs.get("json")
        for (_method, url), calls in mock.requests.items()
        if "/permissions/" in str(url)
    }


async def _repair_with_metadata(
    tmp_path: Path,
    report: CheckReport,
    *,
    write_metadata: bool = True,
    bodies_out: dict[str, Any] | None = None,
    export_guild_id: str | None = None,
    outcomes_out: list[RepairOutcome] | None = None,
) -> tuple[MigrationState, list[str], list[MigrationEvent]]:
    config = _make_repair_config(tmp_path)
    repair_export = _export_for(R_D_CHANNEL)
    if export_guild_id is not None:
        repair_export = dataclasses.replace(
            repair_export, guild=DCEGuild(id=export_guild_id, name="Other")
        )
    if write_metadata:
        _write_discord_metadata(config.output_dir)
    state = MigrationState(
        stoat_server_id=R_SERVER,
        channel_map={R_D_CHANNEL: R_S_CHANNEL},
        role_map={D_ROLE: S_ROLE_OLD},
        created_channel_names={R_D_CHANNEL: "general"},
        created_role_names={D_ROLE: "moderator"},
    )
    events: list[MigrationEvent] = []

    async def _fake_check(*_a: Any, **_k: Any) -> CheckReport:
        return report

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
        patch.object(engine_module, "save_state", lambda *a, **k: None),
        aioresponses() as m,
    ):
        _register_repair_server_reads(
            m,
            _server_with_channels(),
            repeat=True,
            plain_overrides={
                "id": R_SERVER,
                "default_permissions": 4_194_304 | FERRY_MIN_PERMISSIONS | (1 << 34),
            },
        )
        # The #957 convergence check fetches the bare server document on every
        # non-dry repair. An owner-edited default (floor plus an extra bit) must
        # produce the manual-review warning and no write, so this test cannot
        # pass by way of a failed fetch.

        m.post(
            f"{BASE_URL}/servers/{R_SERVER}/channels",
            payload={"_id": "01J5T000000000000000009500", "name": "general"},
        )
        m.post(f"{BASE_URL}/servers/{R_SERVER}/roles", payload={"id": S_ROLE_NEW})
        m.put(re.compile(r".*/permissions/.*"), payload={}, repeat=True)
        try:
            outcome = await run_repair(config, state, [repair_export], events.append)
            if outcomes_out is not None:
                outcomes_out.append(outcome)
        finally:
            urls = _permission_calls(m)
            if bodies_out is not None:
                bodies_out.update(_permission_bodies(m))
    return state, urls, events


async def test_repair_ignores_another_servers_metadata_file(tmp_path: Path) -> None:
    """#971 review: repair bound the file to the configured server only, which repair
    configs leave unset, so another server's overrides reached a recreated channel."""
    outcomes: list[RepairOutcome] = []
    state, urls, _ = await _repair_with_metadata(
        tmp_path,
        _report_with("channel_missing", "fail"),
        export_guild_id="555555555555555555",
        outcomes_out=outcomes,
    )
    assert urls == [], f"another server's permissions were applied: {urls}"
    assert outcomes[0].permissions.reason == "unverified"
    assert outcomes[0].permissions.effects == "none_confirmed"
    assert state.channel_map[R_D_CHANNEL] == R_S_CHANNEL


async def test_a_recreated_channel_refuses_unbound_recorded_overrides(tmp_path: Path) -> None:
    bodies: dict[str, Any] = {}
    outcomes: list[RepairOutcome] = []
    await _repair_with_metadata(
        tmp_path,
        _report_with("channel_missing", "fail"),
        bodies_out=bodies,
        outcomes_out=outcomes,
    )
    assert outcomes[0].permissions.reason == "unverified"
    assert outcomes[0].permissions.effects == "none_confirmed"
    assert bodies == {}, "Legacy translated cells must not authorize a channel permission PUT"


async def test_repair_refuses_inflated_legacy_cells_without_a_bound_plan(tmp_path: Path) -> None:
    output_dir = tmp_path / "output"
    output_dir.mkdir(parents=True)
    _write_discord_metadata(output_dir, default_allow=0x3FF00CDF, role_allow=0x3FF00CDF)
    before = (output_dir / "discord_metadata.json").read_bytes()
    bodies: dict[str, Any] = {}
    outcomes: list[RepairOutcome] = []
    await _repair_with_metadata(
        tmp_path,
        _report_with("channel_missing", "fail"),
        write_metadata=False,
        bodies_out=bodies,
        outcomes_out=outcomes,
    )
    assert outcomes[0].permissions.reason == "unverified"
    assert outcomes[0].permissions.effects == "none_confirmed"
    assert bodies == {}
    assert (output_dir / "discord_metadata.json").read_bytes() == before


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_never_reapplies_the_server_default_mask(tmp_path: Path) -> None:
    """SC-4.6, and the highest-consequence assertion in this chunk.

    The roles phase restores the translated Discord @everyone mask onto the
    SERVER'S DEFAULT ROLE, which every member holds (#957 removed the floor
    merge from that write). It is server-wide and tied to no single recreated
    entity, and it sits AFTER the per-role loop in run_roles, which is why
    chunk 1 extracted only the loop body. Re-firing a floor merge during a
    one-role repair would re-impose authority on every member on a server
    whose defaults may have changed since the migration: the class of defect
    batch 5 of #107 existed to fix, extended by #957 to the floor itself.

    Asserted by URL and as a count of ZERO, not by inspecting output.
    """
    report = CheckReport()
    report.add(
        name=f"role:{D_ROLE}",
        status="fail",
        kind="role_missing",
        detail="fixture",
        discord_id=D_ROLE,
        stoat_id=S_ROLE_OLD,
    )
    role_writer = AsyncMock()
    with patch.object(engine_module, "apply_role_permissions", role_writer):
        state, urls, _ = await _repair_with_metadata(tmp_path, report)
    server_default = [u for u in urls if u.endswith(f"/servers/{R_SERVER}/permissions/default")]
    assert server_default == [], (
        f"repair re-applied the server default mask, which every member holds: {server_default}"
    )
    assert [w for w in state.warnings if w.get("type") == "server_default_manual"], (
        "an owner-edited default must warn for manual review, not fail silently"
    )
    # This unit isolates the per-role decision so the real shared-default check
    # must run. Bound writes and typed refusals retain separate real coverage.
    role_writer.assert_awaited_once()
    assert role_writer.await_args.args[3] == S_ROLE_NEW
    assert role_writer.await_args.args[4].allow == 4_194_304
    assert role_writer.await_args.kwargs == {"phase": "repair"}
    assert state.role_map[D_ROLE] == S_ROLE_NEW


async def test_repair_preserves_shared_writer_refusal_as_a_repair_error(tmp_path: Path) -> None:
    config = _make_repair_config(tmp_path)
    _write_discord_metadata(config.output_dir)
    state = MigrationState(
        stoat_server_id=R_SERVER,
        channel_map={R_D_CHANNEL: R_S_CHANNEL},
        created_channel_names={R_D_CHANNEL: "general"},
    )
    events: list[MigrationEvent] = []

    async def check(*_args: Any, **_kwargs: Any) -> CheckReport:
        return _report_with("channel_missing", "fail")

    with (
        patch("discord_ferry.migrator.verify.run_check", new=check),
        patch.object(engine_module, "save_state", lambda *a, **k: None),
        aioresponses() as mocked,
    ):
        _register_repair_server_reads(mocked, _server_with_channels(), repeat=True)
        mocked.post(
            f"{BASE_URL}/servers/{R_SERVER}/channels",
            payload={"_id": "01J5T000000000000000009500", "name": "general"},
        )
        mocked.put(re.compile(r".*/permissions/.*"), status=403, repeat=True)
        outcome = await run_repair(config, state, [_export_for(R_D_CHANNEL)], events.append)
        assert _permission_calls(mocked) == []
        assert all(method == "GET" for method, _ in mocked.requests)
    assert outcome.permissions.reason == "unverified"
    assert outcome.permissions.effects == "none_confirmed"
    assert any(
        event.phase == "repair" and event.detail == {"permissions": outcome.permissions}
        for event in events
    )
    assert not any(event.status == "completed" for event in events)
    assert state.channel_map[R_D_CHANNEL] == R_S_CHANNEL
    assert not state.failed_messages


async def test_repair_refuses_missing_metadata_before_recreation(tmp_path: Path) -> None:
    """Missing evidence stops the whole repair before any entity is recreated."""
    outcomes: list[RepairOutcome] = []
    state, urls, _ = await _repair_with_metadata(
        tmp_path,
        _report_with("channel_missing", "fail"),
        write_metadata=False,
        outcomes_out=outcomes,
    )
    assert urls == [], f"permissions were applied with no metadata to apply: {urls}"
    assert outcomes[0].permissions.reason == "unverified"
    assert outcomes[0].permissions.effects == "none_confirmed"
    assert not outcomes[0].recreated_channels
    assert state.channel_map[R_D_CHANNEL] == R_S_CHANNEL


D_CAT = "700000000000000001"
S_CAT_OLD = "01JSTOATCAT000000000OLD"


async def _repair_recreating_category(
    tmp_path: Path,
    *,
    live_categories: list[dict[str, Any]] | None = None,
    title: str | None = "Announcements",
) -> tuple[MigrationState, dict[str, Any] | None, list[MigrationEvent]]:
    """Drive run_repair against one category_missing result."""
    config = _make_repair_config(tmp_path)
    state = MigrationState(
        stoat_server_id=R_SERVER,
        channel_map={R_D_CHANNEL: R_S_CHANNEL, "800000000000000002": "01JSTOATCHN0000000002ND"},
        channel_categories={R_D_CHANNEL: D_CAT, "800000000000000002": "other-category"},
        category_map={D_CAT: S_CAT_OLD},
    )
    if title is not None:
        state.category_names[D_CAT] = title
    events: list[MigrationEvent] = []

    report = CheckReport()
    report.add(
        name=f"category:{D_CAT}",
        status="fail",
        kind="category_missing",
        detail="fixture",
        discord_id=D_CAT,
        stoat_id=S_CAT_OLD,
    )

    async def _fake_check(*_a: Any, **_k: Any) -> CheckReport:
        return report

    payload = _server_with_channels("general")
    if live_categories is not None:
        payload["plain"]["categories"] = live_categories  # type: ignore[index]

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
        patch.object(engine_module, "save_state", lambda *a, **k: None),
        aioresponses() as m,
    ):
        _register_repair_server_reads(m, payload, repeat=True)
        m.patch(f"{BASE_URL}/servers/{R_SERVER}", payload={})
        await run_repair(config, state, [], events.append)
        sent: dict[str, Any] | None = None
        for (method, url), calls in m.requests.items():
            if method == "PATCH" and str(url).endswith(f"/servers/{R_SERVER}"):
                body = calls[0].kwargs.get("json")
                sent = body if isinstance(body, dict) else None
    return state, sent, events


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_recreated_category_carries_its_channels(tmp_path: Path) -> None:
    """An empty category is a recreation that restores nothing.

    A Stoat category carries its channel list, so the PATCH has to rebuild it
    from channel_categories, which records discord_channel_id to
    discord_category_id for exactly this. Only the channels that belonged to
    THIS category, mapped through channel_map to ids the server knows.
    """
    _, sent, _ = await _repair_recreating_category(tmp_path)
    assert sent is not None, "no categories PATCH was sent"
    mine = [c for c in sent["categories"] if c["title"] == "Announcements"]
    assert mine, f"the recreated category is not in the PATCH: {sent}"
    assert mine[0]["channels"] == [R_S_CHANNEL], (
        f"the category was recreated with the wrong channels: {mine[0]}"
    )


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_recreating_one_category_does_not_delete_the_others(tmp_path: Path) -> None:
    """The destructive failure mode this whole helper is shaped around.

    api_upsert_categories sets the server's ENTIRE categories array. Sending
    only the recreated entry would delete every other category on the server,
    silently, as a side effect of restoring one. Two survivors are driven here
    and both must come back in the PATCH.
    """
    live = [
        {
            "id": "01JSTOATCAT000000000AAA",
            "title": "General",
            "channels": ["01JSTOATCHN000000000AAA"],
        },
        {"id": "01JSTOATCAT000000000BBB", "title": "Voice", "channels": []},
    ]
    _, sent, _ = await _repair_recreating_category(tmp_path, live_categories=live)
    assert sent is not None, "no categories PATCH was sent"
    titles = {c["title"] for c in sent["categories"]}
    assert {"General", "Voice"} <= titles, f"recreating one category deleted the others: {titles}"
    assert "Announcements" in titles


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_declines_a_category_it_has_no_recorded_title_for(tmp_path: Path) -> None:
    """The same known limit as the channel and role cases."""
    state, sent, _ = await _repair_recreating_category(tmp_path, title=None)
    assert sent is None, "repair PATCHed a category it could not title"
    assert any(w.get("type") == "no_recorded_name" for w in state.warnings), state.warnings


def _dce_msg(msg_id: str, timestamp: str = "2026-01-01T00:00:00+00:00") -> DCEMessage:
    """A minimal in-memory DCEMessage, for the non-streaming branch."""
    return DCEMessage(
        id=msg_id,
        type="Default",
        timestamp=timestamp,
        content="hello",
        author=DCEAuthor(id="700000000000000001", name="author", nickname="author"),
    )


def test_the_channel_scan_streams_from_disk_when_a_path_is_known(tmp_path: Path) -> None:
    """A large channel export is not held in memory to list its ids.

    run_retry_failed streams for the same reason. This asserts the path is
    actually used, by leaving export.messages EMPTY while the file on disk holds
    two messages: an implementation reading the in-memory list would return
    nothing and the assertion would fail.
    """
    export_dir = tmp_path / "exports"
    export_dir.mkdir()
    path = _write_dce_json(
        export_dir,
        "800000000000000001",
        [_dce_msg_dict("100000000000000001"), _dce_msg_dict("100000000000000002")],
    )
    export = DCEExport(
        guild=DCEGuild(id="900000000000000009", name="G", icon_url=""),
        channel=DCEChannel(id="800000000000000001", type=0, name="general"),
        messages=[],
        json_path=path,
    )
    assert engine_module._channel_message_ids(export) == [
        "100000000000000001",
        "100000000000000002",
    ]


def test_the_channel_scan_falls_back_to_messages_held_in_memory() -> None:
    """An export parsed with metadata_only=False carries its messages directly.

    Paired with the test above so neither branch can be deleted unnoticed.
    """
    export = DCEExport(
        guild=DCEGuild(id="900000000000000009", name="G", icon_url=""),
        channel=DCEChannel(id="800000000000000001", type=0, name="general"),
        messages=[_dce_msg("100000000000000003"), _dce_msg("100000000000000004")],
    )
    assert engine_module._channel_message_ids(export) == [
        "100000000000000003",
        "100000000000000004",
    ]


def test_the_channel_scan_is_empty_for_a_channel_with_no_messages() -> None:
    """The case SC-3.2 later depends on: an export that fills nothing back."""
    export = DCEExport(
        guild=DCEGuild(id="900000000000000009", name="G", icon_url=""),
        channel=DCEChannel(id="800000000000000001", type=0, name="general"),
        messages=[],
    )
    assert engine_module._channel_message_ids(export) == []


async def _repair_with_state(
    tmp_path: Path, state: MigrationState, exports: list[Any]
) -> tuple[MigrationState, list[MigrationEvent]]:
    """Recreate one channel against a caller-supplied state."""
    config = _make_repair_config(tmp_path)
    events: list[MigrationEvent] = []

    async def _fake_check(*_a: Any, **_k: Any) -> CheckReport:
        return _report_with("channel_missing", "fail")

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
        patch.object(engine_module, "save_state", lambda *a, **k: None),
        aioresponses() as m,
    ):
        _register_repair_server_reads(m, _server_with_channels(), repeat=True)
        m.post(
            f"{BASE_URL}/servers/{R_SERVER}/channels",
            payload={"_id": "01J5T000000000000000009500", "name": "general"},
        )
        m.post(
            re.compile(r".*/channels/01J5T000000000000000009500/messages"),
            status=400,
            body="intentional resend failure",
            repeat=True,
        )
        await run_repair(config, state, exports, events.append)
    return state, events


def _state_for_rewrite(**overrides: Any) -> MigrationState:
    """A state describing a channel that WAS migrated and is now deleted."""
    defaults: dict[str, Any] = {
        "stoat_server_id": R_SERVER,
        "channel_map": {R_D_CHANNEL: R_S_CHANNEL},
        "created_channel_names": {R_D_CHANNEL: "general"},
        "channel_high_water": {R_D_CHANNEL: "100000000000000009"},
        "channel_message_counts": {R_D_CHANNEL: 2},
        "channel_message_offsets": {R_D_CHANNEL: "100000000000000001"},
        "completed_channel_ids": {R_D_CHANNEL},
        "message_map": {
            "100000000000000001": "01JSTOATOLD0000000000BA",
            "100000000000000002": "01JSTOATOLD0000000000BB",
            "999000000000000009": "01JSTOATOTHER00000000CC",
        },
    }
    defaults.update(overrides)
    return MigrationState(**defaults)


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_recreated_channels_new_id_lands_under_the_unchanged_key(
    tmp_path: Path,
) -> None:
    """Only one map VALUE moves. No key changes anywhere."""
    state, _ = await _repair_with_state(tmp_path, _state_for_rewrite(), [_export_for(R_D_CHANNEL)])
    assert state.channel_map == {R_D_CHANNEL: "01J5T000000000000000009500"}


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_the_recreated_channels_stale_per_channel_state_is_cleared(
    tmp_path: Path, recorded_sleeps: list[float]
) -> None:
    """The four Discord-keyed entries that described the channel that is gone."""
    export = _export_for(R_D_CHANNEL)
    export.messages.extend([_dce_msg("100000000000000001"), _dce_msg("100000000000000002")])
    state, _ = await _repair_with_state(tmp_path, _state_for_rewrite(), [export])

    # The mark is CLEARED and then rewritten by the resend, so the observable
    # end state is the export's newest id rather than the stale one. Asserting
    # only that the key is absent would fail against correct behaviour, and
    # asserting nothing about it would pass against never clearing it: the
    # fixture's stale value is deliberately higher than anything in the export
    # so the two are distinguishable.
    assert state.channel_high_water[R_D_CHANNEL] == "100000000000000002", (
        "the stale high-water mark survived the recreation"
    )
    assert R_D_CHANNEL not in state.channel_message_counts
    assert R_D_CHANNEL not in state.channel_message_offsets
    assert R_D_CHANNEL not in state.completed_channel_ids


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_only_this_channels_message_map_entries_are_dropped(
    tmp_path: Path, recorded_sleeps: list[float]
) -> None:
    """The scan is channel-scoped, so another channel's entries survive.

    A message_map wiped wholesale would strand every reply reference in the
    migration, and nothing would report it: the map is consulted, never checked.
    """
    export = _export_for(R_D_CHANNEL)
    export.messages.extend([_dce_msg("100000000000000001"), _dce_msg("100000000000000002")])
    state, _ = await _repair_with_state(tmp_path, _state_for_rewrite(), [export])

    assert "100000000000000001" not in state.message_map
    assert "100000000000000002" not in state.message_map
    assert state.message_map.get("999000000000000009") == "01JSTOATOTHER00000000CC", (
        "another channel's message_map entry was dropped"
    )


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_stale_message_count_does_not_survive_a_repair_that_resends_nothing(
    tmp_path: Path,
) -> None:
    """SC-3.2. The ONLY test that can see the channel_message_counts clear.

    Clearing the count is observable ONLY when the resend puts nothing back. A
    successful resend repopulates it, and only a ZERO count changes any verdict:
    _classify_tail's "nothing expected" shortcut requires recorded_count == 0
    AND expected is None. With a stale count of 2 and the high-water mark gone,
    control falls past that shortcut to `if not window_ids`, which returns
    ("fail", "channel_empty"). A repair that did everything it could would then
    report as a failure.

    The runnable prototype measured this. Its first case set was all successful
    resends, and the mutant that skips the clear SURVIVED. This is the shape
    that kills it: an export holding NOTHING for this channel, which is what an
    operator gets by pointing repair at a narrower re-export.

    DO NOT weaken this to a successful resend. The clear then becomes
    unobservable and can be deleted without any test noticing.
    """
    state, _ = await _repair_with_state(tmp_path, _state_for_rewrite(), [_export_for(R_D_CHANNEL)])
    assert state.channel_message_counts.get(R_D_CHANNEL, 0) == 0, (
        "a stale non-zero count survived, so the next check reports channel_empty "
        "for a channel repair restored as far as it could"
    )


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_stale_high_water_mark_does_not_survive_a_repair_that_resends_nothing(
    tmp_path: Path,
) -> None:
    """The only test that can see the channel_high_water clear.

    A successful resend rewrites the high-water mark, so a clear that was skipped
    looks identical to one that ran. With nothing to resend, a skipped clear
    leaves the stale mark, which a later check reads as the expected tail.
    """
    state, _ = await _repair_with_state(tmp_path, _state_for_rewrite(), [_export_for(R_D_CHANNEL)])
    assert R_D_CHANNEL not in state.channel_high_water, (
        "a stale high-water mark survived a repair that resent nothing"
    )


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_the_offsets_clear_is_invisible_to_the_check_by_construction(
    tmp_path: Path,
) -> None:
    """SC-3.9. Pins a KNOWN LIMIT, not a missing check.

    The mutant that skips clearing channel_message_offsets SURVIVES the
    prototype, correctly: nothing in _classify_tail or _expected_tail reads that
    map, so no check verdict can observe the clear. It is not dead code, it
    serves a later --resume.

    So this asserts the STATE directly. Do not add an assertion that the check
    notices it, because none can.
    """
    state, _ = await _repair_with_state(tmp_path, _state_for_rewrite(), [_export_for(R_D_CHANNEL)])
    assert R_D_CHANNEL not in state.channel_message_offsets


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_queued_pins_and_reactions_for_the_deleted_channel_are_dropped(
    tmp_path: Path,
) -> None:
    """Entries naming the channel that is gone can never succeed.

    Both lists survive a finished migration when their phase left failures
    behind: run_pins ends with `state.pending_pins = remaining`, which keeps
    exactly the ones that did not land, and run_reactions does the same. A later
    --incremental would retry them against a channel that no longer exists and
    collect another failure.

    Repair did not create that situation, the deletion did, so this is a tidy-up
    rather than a fix. It belongs here because this function's job is dropping
    everything that described the channel that is gone.

    Another channel's queued work must survive, which is what stops this being a
    wholesale clear.
    """
    state = _state_for_rewrite()
    state.pending_pins = [
        (R_S_CHANNEL, "01JSTOATOLD0000000000BA"),
        ("01JSTOATCHN0000000OTHER", "01JSTOATOTHER00000000CC"),
    ]
    state.pending_reactions = [
        {"channel_id": R_S_CHANNEL, "message_id": "01JSTOATOLD0000000000BB", "emoji": "wave"},
        {"channel_id": "01JSTOATCHN0000000OTHER", "message_id": "x", "emoji": "wave"},
    ]

    state, _ = await _repair_with_state(tmp_path, state, [_export_for(R_D_CHANNEL)])

    assert state.pending_pins == [("01JSTOATCHN0000000OTHER", "01JSTOATOTHER00000000CC")], (
        f"the deleted channel's queued pins were not dropped: {state.pending_pins}"
    )
    assert [r["channel_id"] for r in state.pending_reactions] == ["01JSTOATCHN0000000OTHER"], (
        f"the deleted channel's queued reactions were not dropped: {state.pending_reactions}"
    )


async def _repair_resending(
    tmp_path: Path,
    *,
    exports: list[Any],
    msg_ids: list[str],
    fail_ids: tuple[str, ...] = (),
    thread_strategy: str = "flatten",
) -> tuple[MigrationState, list[str], list[MigrationEvent]]:
    """Recreate one channel and resend it, returning the message bodies sent."""
    config = _make_repair_config(tmp_path)
    state = MigrationState(
        stoat_server_id=R_SERVER,
        channel_map={R_D_CHANNEL: R_S_CHANNEL},
        created_channel_names={R_D_CHANNEL: "general"},
        channel_high_water={R_D_CHANNEL: "100000000000000009"},
        channel_message_counts={R_D_CHANNEL: len(msg_ids)},
        thread_strategy=thread_strategy,
    )
    events: list[MigrationEvent] = []
    bodies: list[str] = []

    async def _fake_check(*_a: Any, **_k: Any) -> CheckReport:
        return _report_with("channel_missing", "fail")

    async def _fake_send(*_a: Any, **kwargs: Any) -> dict[str, str]:
        content = str(kwargs.get("content", ""))
        bodies.append(content)
        return {"_id": valid_stoat_id(9600)}

    real_process = messages_module._process_message

    async def _process(*, msg: Any, **kw: Any) -> bool:
        if msg.id in fail_ids:
            raise MigrationError(f"send failed for {msg.id}")
        bodies.append(f"msg:{msg.id}")
        return True

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
        patch.object(engine_module, "save_state", lambda *a, **k: None),
        patch.object(messages_module, "api_send_message", _fake_send),
        patch.object(engine_module, "_process_message", _process),
        aioresponses() as m,
    ):
        assert real_process is not None
        _register_repair_server_reads(m, _server_with_channels(), repeat=True)
        m.post(
            f"{BASE_URL}/servers/{R_SERVER}/channels",
            payload={"_id": "01J5T000000000000000009500", "name": "general"},
        )
        await run_repair(config, state, exports, events.append)
    return state, bodies, events


def _thread_export(channel_id: str, *, parent: str, ch_type: int = 0) -> Any:
    export = _export_for(channel_id, name="a-thread", ch_type=ch_type)
    export.is_thread = True
    export.parent_channel_name = parent
    return export


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_recreated_thread_channel_gets_its_origin_header_back(
    tmp_path: Path,
) -> None:
    """The header lives in _process_single_channel, NOT in _process_message.

    The migration sends it gated on the channel being absent from
    channel_high_water. Repair clears that mark, so a loop over _process_message
    alone would drop a line the original migration sent and the restored thread
    would lose the note saying where it came from.
    """
    export = _thread_export(R_D_CHANNEL, parent="general")
    export.messages.append(_dce_msg("100000000000000001"))
    _, bodies, _ = await _repair_resending(
        tmp_path, exports=[export], msg_ids=["100000000000000001"]
    )
    assert "[Thread migrated from #general]" in bodies, (
        f"the origin header was not re-sent: {bodies}"
    )


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_recreated_forum_post_gets_the_forum_wording(tmp_path: Path) -> None:
    """Discord channel types 15 and 16 are forums, and say so."""
    export = _thread_export(R_D_CHANNEL, parent="ideas", ch_type=15)
    export.messages.append(_dce_msg("100000000000000001"))
    _, bodies, _ = await _repair_resending(
        tmp_path, exports=[export], msg_ids=["100000000000000001"]
    )
    assert "[Forum post migrated from #ideas]" in bodies, bodies


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_labels_a_forum_post_from_saved_discord_details(tmp_path: Path) -> None:
    """#1641: repair passes the forum ids from the saved Discord details to the resend.

    The state predates 3.6.4, so ``forum_channel_members`` is empty and the post is a
    plain type 11 thread. Only the metadata says its parent (``300``) is a forum.
    """
    from tests.forum_metadata import write_forum_metadata

    write_forum_metadata(tmp_path / "output", guild_id="900000000000000009", forum_id="300")
    post = _thread_export(R_D_CHANNEL, parent="ideas", ch_type=11)
    post.channel.category_id = "300"
    post.messages.append(_dce_msg("100000000000000001"))
    _, bodies, _ = await _repair_resending(tmp_path, exports=[post], msg_ids=["100000000000000001"])
    assert "[Forum post migrated from #ideas]" in bodies, bodies


async def test_an_ordinary_channel_gets_no_origin_header(tmp_path: Path) -> None:
    """The other half, so the header assertion above can fail."""
    export = _export_for(R_D_CHANNEL)
    export.messages.append(_dce_msg("100000000000000001"))
    _, bodies, _ = await _repair_resending(
        tmp_path, exports=[export], msg_ids=["100000000000000001"]
    )
    assert not any("migrated from" in b for b in bodies), (
        f"a header was sent for a channel that is not a thread: {bodies}"
    )


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_the_high_water_mark_covers_a_message_that_failed_to_send(
    tmp_path: Path,
) -> None:
    """The formula where the WRONG answer looks nicer, measured by the prototype.

    Three messages, the newest fails. Taking the max over successful sends only
    would name the second-newest, which did land, so the next check would find
    it and report ("ok", "tail_present") over a message that is genuinely
    missing: a false pass. Taking the max over every scanned id names the failed
    one, which resolves through no message_map entry, so the check reports
    ("unverifiable", "tail_not_recorded"). That is honest.

    Safe rather than a permanent hole only because the failure is durable in
    state.failed_messages and the #76 self-heal re-attempts any id found there
    even below the mark.
    """
    export = _export_for(R_D_CHANNEL)
    ids = ["100000000000000001", "100000000000000002", "100000000000000003"]
    export.messages.extend(_dce_msg(i) for i in ids)
    state, _, _ = await _repair_resending(
        tmp_path, exports=[export], msg_ids=ids, fail_ids=("100000000000000003",)
    )
    assert state.channel_high_water[R_D_CHANNEL] == "100000000000000003", (
        "the mark was taken over successful sends only, which reports a false pass "
        "over the message that did not land"
    )


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_non_numeric_message_id_does_not_break_the_mark(tmp_path: Path) -> None:
    """A system message can carry a non-snowflake id, and int() on it would abort."""
    export = _export_for(R_D_CHANNEL)
    ids = ["100000000000000001", "not-a-snowflake"]
    export.messages.extend(_dce_msg(i) for i in ids)
    state, _, _ = await _repair_resending(tmp_path, exports=[export], msg_ids=ids)
    assert state.channel_high_water[R_D_CHANNEL] == "100000000000000001"


async def test_resend_header_reports_slowmode_and_keeps_export_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded_sleeps: list[float]
) -> None:
    """A repair header reports its wait and ordinary resend keeps its source name."""
    from discord_ferry.migrator.delivery import DeliveryResult
    from discord_ferry.state import DeliveryToken

    channel_id = valid_stoat_id(9510)
    export = _export_for("100", name="forum-post", ch_type=15)
    export.is_thread = True
    export.parent_channel_name = "forum"
    export.messages = [_text_msg("20", "body", "2024-01-15T12:00:00+00:00")]
    config = _make_config(tmp_path, output_dir=tmp_path, upload_delay=0)
    state = MigrationState(channel_map={"100": channel_id})
    events: list[MigrationEvent] = []

    async def deliver_header(*, on_slowmode_wait=None, **_kwargs):
        assert on_slowmode_wait is not None
        await on_slowmode_wait(29)
        return DeliveryResult(
            valid_stoat_id(9511),
            (),
            DeliveryToken("4" * 64, "5" * 64),
            True,
            False,
        )

    process = AsyncMock(return_value=True)
    monkeypatch.setattr(engine_module, "deliver_part", deliver_header)
    monkeypatch.setattr(engine_module, "_process_message", process)

    async with aiohttp.ClientSession() as session:
        assert (
            await engine_module._resend_channel(session, config, state, export, events.append) == 1
        )

    assert process.await_args.kwargs["source_channel_name"] == "forum-post"
    assert [
        (event.phase, event.status, event.channel_name, event.detail)
        for event in events
        if event.status == "notice"
    ] == [
        (
            "repair",
            "notice",
            "forum-post",
            {"kind": "slowmode_wait", "retry_after_seconds": 29},
        )
    ]
    assert 29 in recorded_sleeps


async def test_repair_tail_passes_export_name_to_message_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A direct tail repair keeps its exported channel name for a slowmode notice."""
    channel_id = valid_stoat_id(9520)
    export = _export_for("100", name="restored-channel")
    export.messages = [_text_msg("20", "body", "2024-01-15T12:00:00+00:00")]
    config = _make_config(tmp_path, output_dir=tmp_path)
    state = MigrationState(channel_map={"100": channel_id}, channel_high_water={"100": "20"})
    process = AsyncMock(return_value=True)
    monkeypatch.setattr(engine_module, "_process_message", process)

    async with aiohttp.ClientSession() as session:
        assert await engine_module._repair_tail(
            session,
            config,
            state,
            CheckResult("tail:100", "fail", "tail_absent", "missing", "100", channel_id),
            [export],
            lambda _event: None,
        )

    assert process.await_args.kwargs["source_channel_name"] == "restored-channel"


R_NEW_CHANNEL = valid_stoat_id(9500)
R_THREAD_A = "800000000000000077"
R_THREAD_B = "800000000000000066"


def _text_msg(msg_id: str, content: str, timestamp: str) -> DCEMessage:
    """A message whose content is unique, so the send order can be read back."""
    return DCEMessage(
        id=msg_id,
        type="Default",
        timestamp=timestamp,
        content=content,
        author=DCEAuthor(id="700000000000000001", name="author", nickname="author"),
    )


def _merge_thread(
    channel_id: str,
    *,
    name: str,
    parent: str,
    messages: list[DCEMessage],
) -> Any:
    export = _export_for(channel_id, name=name)
    export.is_thread = True
    export.parent_channel_name = parent
    export.messages.extend(messages)
    export.message_count = len(messages)
    return export


async def _repair_merge_parent(
    tmp_path: Path,
    *,
    exports: list[Any],
    thread_strategy: str = "merge",
    dry_run: bool = False,
    merged_thread_ids: tuple[str, ...] = (),
    other_channels: dict[str, str] | None = None,
    fail_content: str | None = None,
    prior_failed: list[FailedMessage] | None = None,
) -> tuple[MigrationState, list[dict[str, str]], list[MigrationEvent]]:
    """Recreate R_D_CHANNEL under the given strategy with the REAL send paths.

    Unlike _repair_resending, neither _process_message nor _merge_threads is
    replaced: both run, and only the HTTP edge (api_send_message in each module)
    is recorded. That is what lets the test see the order, the target channel and
    the idempotency key of every send, and it is what makes an ordering bug
    visible: a stub of the send path cannot misorder anything.
    """
    config = _make_repair_config(tmp_path, dry_run=dry_run)
    channel_map = {R_D_CHANNEL: R_S_CHANNEL}
    channel_map.update(other_channels or {})
    state = MigrationState(
        stoat_server_id=R_SERVER,
        channel_map=channel_map,
        created_channel_names={R_D_CHANNEL: "general"},
        channel_high_water={
            R_D_CHANNEL: "100000000000000009",
            **{tid: "900000000000000001" for tid in merged_thread_ids},
        },
        thread_strategy=thread_strategy,
        failed_messages=list(prior_failed or []),
    )
    events: list[MigrationEvent] = []
    sends: list[dict[str, str]] = []

    async def _check(*_a: Any, **_k: Any) -> CheckReport:
        return _report_with("channel_missing", "fail")

    async def _record(
        _session: Any, _url: str, _token: str, channel_id: str, **kwargs: Any
    ) -> dict[str, str]:
        # Both paths prefix the original timestamp; the tests read the body.
        content = re.sub(r"^\*\[[^\]]*\]\* ", "", str(kwargs.get("content", "")))
        if fail_content is not None and content == fail_content:
            raise MigrationError("send failed")
        sends.append(
            {
                "channel": channel_id,
                "content": content,
                "key": str(kwargs.get("idempotency_key", "")),
            }
        )
        return {"_id": valid_stoat_id(9000 + len(sends))}

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_check),
        patch.object(engine_module, "save_state", lambda *a, **k: None),
        patch.object(messages_module, "save_state", lambda *a, **k: None),
        patch.object(messages_module, "api_send_message", _record),
        aioresponses() as m,
    ):
        m.get(re.compile(r".*/channels/.+/messages\?.*"), payload=[], repeat=True)
        _register_repair_server_reads(m, _server_with_channels(), repeat=True)
        m.post(
            f"{BASE_URL}/servers/{R_SERVER}/channels",
            payload={"_id": R_NEW_CHANNEL, "name": "general"},
        )
        await run_repair(config, state, exports, events.append)
    return state, sends, events


def _merge_fixture() -> list[Any]:
    """A parent with two messages and two threads, listed out of id order."""
    parent = _export_for(R_D_CHANNEL, name="general")
    parent.messages.extend(
        [
            _text_msg("100000000000000001", "parent-one", "2026-01-01T00:00:00+00:00"),
            _text_msg("100000000000000002", "parent-two", "2026-01-05T00:00:00+00:00"),
        ]
    )
    thread_a = _merge_thread(
        R_THREAD_A,
        name="thread-a",
        parent="general",
        messages=[
            _text_msg("900000000000000012", "a-two", "2026-01-04T00:00:00+00:00"),
            _text_msg("900000000000000011", "a-one", "2026-01-03T00:00:00+00:00"),
        ],
    )
    thread_b = _merge_thread(
        R_THREAD_B,
        name="thread-b",
        parent="general",
        messages=[_text_msg("900000000000000021", "b-one", "2026-01-02T00:00:00+00:00")],
    )
    # Listed with the higher thread id first, to show the merge orders by id.
    return [parent, thread_a, thread_b]


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_recreated_merge_parent_gets_its_thread_content_back_in_order(
    tmp_path: Path,
) -> None:
    """#310: parent messages first, then each thread behind its own separator.

    This is the order a normal migration produces. run_messages sends the
    parent's messages in the per-channel loop, then _merge_threads appends each
    thread (sorted by channel id) after a separator. Stoat orders by ULID on
    arrival, so the order sent IS the order the channel keeps.
    """
    state, sends, _ = await _repair_merge_parent(
        tmp_path,
        exports=_merge_fixture(),
        merged_thread_ids=(R_THREAD_A, R_THREAD_B),
    )
    assert [s["content"] for s in sends] == [
        "parent-one",
        "parent-two",
        "── Thread: thread-b (1 messages) ──",
        "b-one",
        "── Thread: thread-a (2 messages) ──",
        "a-one",
        "a-two",
    ], f"wrong content or order: {[s['content'] for s in sends]}"
    assert {s["channel"] for s in sends} == {R_NEW_CHANNEL}, (
        "something was sent to a channel other than the recreated one"
    )
    assert not [
        w for w in state.warnings if w.get("type") == "merge_thread_content_not_restored"
    ], f"a restored thread was still warned about: {state.warnings}"


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_salts_the_merge_idempotency_keys_with_the_new_channel(
    tmp_path: Path,
) -> None:
    """The existing replacement identity changes the opaque merged attempt key."""
    state, sends, _ = await _repair_merge_parent(
        tmp_path,
        exports=_merge_fixture(),
        merged_thread_ids=(R_THREAD_A, R_THREAD_B),
    )
    keys = [s["key"] for s in sends]
    base = delivery_module.DeliveryRef(R_THREAD_A, "900000000000000011", R_NEW_CHANNEL, "merged")
    generation = state.pending_delivery_replacements[delivery_module.delivery_receipt_id(base)]
    replacement = delivery_module.DeliveryRef(
        R_THREAD_A, "900000000000000011", R_NEW_CHANNEL, "merged", generation
    )
    base = dataclasses.replace(replacement, generation="base")
    assert delivery_module.delivery_key(state.delivery_namespace, replacement, 0, 0) in keys
    assert delivery_module.delivery_key(state.delivery_namespace, base, 0, 0) not in keys
    base_separator = dataclasses.replace(base, source_message_id=R_THREAD_A, family="separator")
    separator = dataclasses.replace(
        base_separator,
        generation=state.pending_delivery_replacements[
            delivery_module.delivery_receipt_id(base_separator)
        ],
    )
    base_separator = dataclasses.replace(separator, generation="base")
    assert delivery_module.delivery_key(state.delivery_namespace, separator, 0, 0) in keys
    assert delivery_module.delivery_key(state.delivery_namespace, base_separator, 0, 0) not in keys


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_the_origin_message_in_a_thread_is_not_sent_twice(tmp_path: Path) -> None:
    """The parent is resent FIRST, so the thread's duplicate of it is suppressed.

    A resolved thread starter can be the parent's origin message. `_merge_threads`
    drops it when the id is already in message_map, and that is true here only because
    the parent's resend ran before the merge. A repair that merged first would send it
    twice.
    """
    exports = _merge_fixture()
    exports[1].messages.append(
        _text_msg("100000000000000001", "parent-one", "2026-01-01T00:00:00+00:00")
    )
    exports[1].message_count = len(exports[1].messages)
    _, sends, _ = await _repair_merge_parent(
        tmp_path, exports=exports, merged_thread_ids=(R_THREAD_A, R_THREAD_B)
    )
    assert [s["content"] for s in sends].count("parent-one") == 1, (
        f"the origin message was sent more than once: {[s['content'] for s in sends]}"
    )


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_merge_repair_records_thread_messages_the_way_a_merge_does(
    tmp_path: Path,
) -> None:
    """A merge never writes message_map for thread messages, and repair matches.

    The parent's own messages are mapped by the existing resend. The thread
    messages are not, exactly as in a normal migration, so a carried-forward map
    is the same size either way. The thread's high-water mark is rewritten.
    """
    state, _, _ = await _repair_merge_parent(
        tmp_path,
        exports=_merge_fixture(),
        merged_thread_ids=(R_THREAD_A, R_THREAD_B),
    )
    assert "100000000000000001" in state.message_map
    assert "100000000000000002" in state.message_map
    assert not [m for m in state.message_map if m.startswith("9000000000000000")], (
        f"thread messages were mapped, which a normal merge never does: {state.message_map}"
    )
    assert state.channel_high_water[R_THREAD_A] == "900000000000000012"


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_thread_message_repair_delivers_leaves_the_failed_queue(
    tmp_path: Path,
) -> None:
    """Review of #310: repair delivered a previously failed thread message under a salted
    key but left its FailedMessage behind. Repair's own dead-letter drain then sent it
    again under a different key, and Stoat accepts both, so the message appeared twice."""
    state, sends, _ = await _repair_merge_parent(
        tmp_path,
        exports=_merge_fixture(),
        merged_thread_ids=(R_THREAD_A, R_THREAD_B),
        prior_failed=[FailedMessage("900000000000000011", R_S_CHANNEL, "timeout")],
    )
    a_one = [s for s in sends if s["content"] == "a-one"]
    assert len(a_one) == 1, f"the failed thread message was sent {len(a_one)} times: {a_one}"
    leftover = [f for f in state.failed_messages if f.discord_msg_id == "900000000000000011"]
    assert leftover == [], f"a delivered message is still queued for retry: {leftover}"


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_failed_thread_message_is_queued_against_the_new_channel(
    tmp_path: Path,
) -> None:
    """The retry drain sends to FailedMessage.stoat_channel_id, so it must be the new id."""
    state, sends, _ = await _repair_merge_parent(
        tmp_path,
        exports=_merge_fixture(),
        merged_thread_ids=(R_THREAD_A, R_THREAD_B),
        fail_content="a-one",
    )
    failed = [f for f in state.failed_messages if f.discord_msg_id == "900000000000000011"]
    assert len(failed) == 1 and failed[0].stoat_channel_id == R_NEW_CHANNEL, state.failed_messages
    assert "a-two" in [s["content"] for s in sends], "one failure stopped the rest of the thread"


async def test_a_dry_run_repair_sends_no_thread_content(tmp_path: Path) -> None:
    _, sends, events = await _repair_merge_parent(
        tmp_path,
        exports=_merge_fixture(),
        dry_run=True,
        merged_thread_ids=(R_THREAD_A, R_THREAD_B),
    )
    assert sends == [], f"a dry run sent: {sends}"
    assert any("DRY RUN" in e.message for e in events)


@pytest.mark.parametrize("strategy", ["flatten", "archive"])
@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_flatten_and_archive_repair_send_no_merged_thread_content(
    tmp_path: Path, strategy: str
) -> None:
    """Flatten gives threads their own channels and archive never sent content."""
    _, sends, _ = await _repair_merge_parent(
        tmp_path,
        exports=_merge_fixture(),
        thread_strategy=strategy,
        merged_thread_ids=(R_THREAD_A, R_THREAD_B),
    )
    assert [s["content"] for s in sends] == ["parent-one", "parent-two"], sends


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_thread_under_another_parent_is_left_alone(tmp_path: Path) -> None:
    """Only threads whose parent is the recreated channel are merged, by name."""
    other_id = "800000000000000002"
    other = _export_for(other_id, name="elsewhere")
    stray = _merge_thread(
        "800000000000000055",
        name="stray",
        parent="elsewhere",
        messages=[_text_msg("900000000000000031", "stray-one", "2026-01-06T00:00:00+00:00")],
    )
    state, sends, _ = await _repair_merge_parent(
        tmp_path,
        exports=[*_merge_fixture(), other, stray],
        merged_thread_ids=(R_THREAD_A, R_THREAD_B, "800000000000000055"),
        other_channels={other_id: "01JSTOATCHN0000000OTHER"},
    )
    assert "stray-one" not in [s["content"] for s in sends]
    assert not [
        w for w in state.warnings if w.get("type") == "merge_thread_content_not_restored"
    ], "a thread of a channel that was not recreated was warned about"


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_thread_with_no_record_of_a_merge_is_not_sent_and_is_named(
    tmp_path: Path,
) -> None:
    """--skip-threads and --min-thread-messages are not in state.

    A thread excluded that way was never merged, so sending it now would put
    content on the server that the operator chose to leave out. The only trace of
    a completed merge is the thread's own high-water mark, so a thread without
    one is not sent. It is named in a warning instead, so a state from an older
    version that never recorded the mark is not silently short.
    """
    state, sends, events = await _repair_merge_parent(
        tmp_path,
        exports=_merge_fixture(),
        merged_thread_ids=(R_THREAD_A,),
    )
    contents = [s["content"] for s in sends]
    assert "a-one" in contents and "b-one" not in contents, contents
    warning = [w for w in state.warnings if w.get("type") == "merge_thread_content_not_restored"]
    assert len(warning) == 1, state.warnings
    assert "thread-b" in warning[0]["message"] and "thread-a" not in warning[0]["message"], warning[
        0
    ]["message"]
    assert any("thread-b" in e.message for e in events if e.status == "warning")


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_an_error_escaping_the_merge_is_recorded_and_repair_carries_on(
    tmp_path: Path,
) -> None:
    """One channel's merge failing must not abort the repair of the rest."""

    async def _boom(*_a: Any, **_k: Any) -> None:
        raise MigrationError("merge exploded")

    with patch.object(engine_module, "_merge_threads", _boom):
        state, sends, _ = await _repair_merge_parent(
            tmp_path,
            exports=_merge_fixture(),
            merged_thread_ids=(R_THREAD_A, R_THREAD_B),
        )
    assert [s["content"] for s in sends] == ["parent-one", "parent-two"]
    warning = [w for w in state.warnings if w.get("type") == "merge_thread_content_not_restored"]
    assert len(warning) == 1 and "merge exploded" in warning[0]["message"], state.warnings


async def test_a_flatten_parent_gets_no_merge_warning(tmp_path: Path) -> None:
    """The other half. Under flatten each thread has its own channel and is fine."""
    parent = _export_for(R_D_CHANNEL, name="general")
    parent.messages.append(_dce_msg("100000000000000001"))
    thread = _thread_export("800000000000000077", parent="general")
    state, _, _ = await _repair_resending(
        tmp_path,
        exports=[parent, thread],
        msg_ids=["100000000000000001"],
        thread_strategy="flatten",
    )
    assert not [
        w for w in state.warnings if w.get("type") == "merge_thread_content_not_restored"
    ], "a flatten migration was warned about merged thread content"


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_resend_sends_in_timestamp_order_not_list_order(tmp_path: Path) -> None:
    """The case that separates sorted from as-listed, added after a survivor.

    A mutant dropping the sort SURVIVED every other resend test, because each
    fixture happened to append its messages already in order: both
    implementations produced the same sequence and nothing distinguished them.

    Order is not cosmetic here. Stoat assigns its own ULIDs on arrival, so send
    order becomes channel order permanently, and a channel restored backwards
    reads backwards forever. _process_single_channel sorts for the same reason,
    and this mirrors it.
    """
    export = _export_for(R_D_CHANNEL)
    export.messages.extend(
        [
            _dce_msg("100000000000000003", "2026-01-03T00:00:00+00:00"),
            _dce_msg("100000000000000001", "2026-01-01T00:00:00+00:00"),
            _dce_msg("100000000000000002", "2026-01-02T00:00:00+00:00"),
        ]
    )
    _, bodies, _ = await _repair_resending(
        tmp_path,
        exports=[export],
        msg_ids=["100000000000000001", "100000000000000002", "100000000000000003"],
    )
    sent = [b for b in bodies if b.startswith("msg:")]
    assert sent == [
        "msg:100000000000000001",
        "msg:100000000000000002",
        "msg:100000000000000003",
    ], f"the resend followed list order rather than timestamp order: {sent}"


@pytest.mark.usefixtures("publication_permission_collaborator")
async def test_unsalted_migration_reuses_base_delivery_without_reposting(tmp_path: Path) -> None:
    """An ordinary send with no repair salt keeps its base identity on recovery."""
    config = _make_config(tmp_path, message_rate_limit=0.0)
    destination = valid_stoat_id(1)
    state = MigrationState(channel_map={"123": destination})
    source = DCEMessage(
        id="456",
        type="Default",
        timestamp="2026-10-17T00:00:00Z",
        content="one",
        author=DCEAuthor(id="789", name="Author"),
    )
    keys = []

    async def send(*args, **kwargs):
        keys.append(kwargs["idempotency_key"])
        return {"_id": valid_stoat_id(7)}

    async with aiohttp.ClientSession() as session:
        with patch.object(messages_module, "api_send_message", send):
            for _ in range(2):
                await messages_module._process_message(
                    msg=source,
                    stoat_channel_id=destination,
                    config=config,
                    state=state,
                    session=session,
                    on_event=lambda event: None,
                    export_channel_id="123",
                )
    ref = delivery_module.DeliveryRef("123", "456", destination, "ordinary")
    assert keys == [delivery_module.delivery_key(state.delivery_namespace, ref, 0, 0)]
    assert state.message_map == {"456": valid_stoat_id(7)}
    assert state.channel_message_counts == {"123": 1}


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_resend_passes_persisted_replacement_identity(
    tmp_path: Path,
) -> None:
    """Recreation passes a saved generation bound to the new destination."""
    export = _export_for(R_D_CHANNEL)
    export.messages.append(_dce_msg("100000000000000001"))
    seen: list[Any] = []

    config = _make_repair_config(tmp_path)
    state = MigrationState(
        stoat_server_id=R_SERVER,
        channel_map={R_D_CHANNEL: R_S_CHANNEL},
        created_channel_names={R_D_CHANNEL: "general"},
    )

    async def _fake_check(*_a: Any, **_k: Any) -> CheckReport:
        return _report_with("channel_missing", "fail")

    async def _capture(*, msg: Any, **kwargs: Any) -> bool:
        seen.append(kwargs["delivery_ref"])
        return True

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
        patch.object(engine_module, "save_state", lambda *a, **k: None),
        patch.object(engine_module, "_process_message", _capture),
        aioresponses() as m,
    ):
        _register_repair_server_reads(m, _server_with_channels(), repeat=True)
        m.post(
            f"{BASE_URL}/servers/{R_SERVER}/channels",
            payload={"_id": "01J5T000000000000000009500", "name": "general"},
        )
        await run_repair(config, state, [export], lambda _e: None)

    assert len(seen) == 1
    ref = seen[0]
    assert ref.destination_channel_id == valid_stoat_id(9500)
    assert ref.generation in state.pending_delivery_replacements.values()
    assert ref.generation != "base"


@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_origin_header_uses_persisted_replacement_identity(tmp_path: Path) -> None:
    """The header uses its own saved generation and current destination."""
    export = _thread_export(R_D_CHANNEL, parent="general")
    export.messages.append(_dce_msg("100000000000000001"))
    keys: list[str] = []

    async def _fake_send(*_a: Any, **kwargs: Any) -> dict[str, str]:
        keys.append(str(kwargs.get("idempotency_key", "")))
        return {"_id": valid_stoat_id(9601)}

    config = _make_repair_config(tmp_path)
    state = MigrationState(
        stoat_server_id=R_SERVER,
        channel_map={R_D_CHANNEL: R_S_CHANNEL},
        created_channel_names={R_D_CHANNEL: "general"},
    )

    async def _fake_check(*_a: Any, **_k: Any) -> CheckReport:
        return _report_with("channel_missing", "fail")

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
        patch.object(engine_module, "save_state", lambda *a, **k: None),
        patch.object(messages_module, "api_send_message", _fake_send),
        patch.object(engine_module, "_process_message", _noop_process),
        aioresponses() as m,
    ):
        _register_repair_server_reads(m, _server_with_channels(), repeat=True)
        m.post(
            f"{BASE_URL}/servers/{R_SERVER}/channels",
            payload={"_id": "01J5T000000000000000009500", "name": "general"},
        )
        await run_repair(config, state, [export], lambda _e: None)

    base = delivery_module.DeliveryRef(R_D_CHANNEL, R_D_CHANNEL, valid_stoat_id(9500), "header")
    ref = dataclasses.replace(
        base,
        generation=state.pending_delivery_replacements[delivery_module.delivery_receipt_id(base)],
    )
    assert keys == [delivery_module.delivery_key(state.delivery_namespace, ref, 0, 0)]


async def _noop_process(**_kw: Any) -> None:
    """A _process_message stand-in that sends nothing."""
    return None


def test_repair_generation_is_saved_and_reused(tmp_path: Path) -> None:
    from discord_ferry.state import DeliveryRef, ensure_delivery_namespace

    begin = getattr(engine_module, "begin_delivery_replacement", None)
    assert callable(begin), "Authorized repair needs a persisted replacement identity"
    state = MigrationState(channel_map={"123": valid_stoat_id(1)})
    ensure_delivery_namespace(state, tmp_path, BASE_URL)
    base = DeliveryRef("123", "456", valid_stoat_id(1), "ordinary")
    first = begin(state, tmp_path, base)
    second = begin(load_state(tmp_path), tmp_path, base)
    assert re.fullmatch("[0-9a-f]{32}", first.generation)
    assert first == second


@pytest.mark.usefixtures("publication_permission_collaborator")
async def test_repair_tail_generation_recovers_interruption_and_repeated_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from discord_ferry.state import save_state

    class Interrupted(BaseException):
        pass

    channel = valid_stoat_id(3300)
    old_id = valid_stoat_id(3301)
    config = _make_config(tmp_path, export_dir=tmp_path, message_rate_limit=0.0)
    export = _export_for("100")
    export.messages.append(_text_msg("20", "tail", "2024-01-15T12:00:00+00:00"))
    state = MigrationState(
        channel_map={"100": channel},
        message_map={"20": old_id},
        channel_high_water={"100": "20"},
    )
    save_state(state, tmp_path)
    finding = CheckResult(
        name="tail:100",
        status="fail",
        kind="tail_absent",
        detail="confirmed missing",
        discord_id="100",
        stoat_id=channel,
    )
    keys: list[str] = []

    async def create(url, **kwargs):
        persisted = load_state(tmp_path)
        assert persisted.pending_delivery_replacements, "Replacement intent must precede POST"
        keys.append(kwargs["headers"]["Idempotency-Key"])
        return CallbackResult(payload={"_id": valid_stoat_id(3301 + len(keys))})

    def interrupt(*args, **kwargs):
        raise Interrupted("replacement acknowledged before bookkeeping checkpoint")

    with aioresponses() as http:
        http.post(f"{config.stoat_url}/channels/{channel}/messages", callback=create, repeat=True)
        async with aiohttp.ClientSession() as session:
            with monkeypatch.context() as patcher:
                patcher.setattr(messages_module, "consume_delivery", interrupt)
                with pytest.raises(Interrupted):
                    await engine_module._repair_tail(
                        session, config, state, finding, [export], lambda event: None
                    )
                    pytest.fail(f"Repair returned before interruption: {state.errors}")
            restarted = load_state(tmp_path)
            assert restarted.message_map["20"] == old_id
            assert await engine_module._repair_tail(
                session, config, restarted, finding, [export], lambda event: None
            )
            assert len(keys) == 1
            assert restarted.message_map["20"] == valid_stoat_id(3302)
            save_state(restarted, tmp_path)
            completed = load_state(tmp_path)
            assert not completed.pending_delivery_replacements
            # The replacement is now deleted remotely and the existing check
            # authorizes another repair of the same logical source.
            assert await engine_module._repair_tail(
                session, config, completed, finding, [export], lambda event: None
            )
            save_state(completed, tmp_path)
    assert len(keys) == len(set(keys)) == 2
    assert completed.channel_high_water == {"100": "20"}
    assert completed.message_map["20"] == valid_stoat_id(3303)
    assert not completed.failed_messages


def test_repair_generation_save_failure_cannot_authorize_later_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from discord_ferry.errors import StateError
    from discord_ferry.state import DeliveryRef, ensure_delivery_namespace

    state = MigrationState()
    ensure_delivery_namespace(state, tmp_path, BASE_URL)
    ref = DeliveryRef("100", "20", valid_stoat_id(3350), "ordinary")

    def failed_save(*args, **kwargs):
        raise StateError("checkpoint unavailable")

    with monkeypatch.context() as patcher:
        patcher.setattr(engine_module, "save_state", failed_save)
        with pytest.raises(StateError, match="checkpoint unavailable"):
            engine_module.begin_delivery_replacement(state, tmp_path, ref)
    replacement = engine_module.begin_delivery_replacement(state, tmp_path, ref)
    assert replacement.generation in load_state(tmp_path).pending_delivery_replacements.values()


@pytest.mark.parametrize("family", ["header", "forum_index"])
@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("forum_permission_unit_boundary")
async def test_repair_generated_receipt_replacement_recovery(
    tmp_path: Path, family: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Interrupted(BaseException):
        pass

    destination = valid_stoat_id(3400)
    config = _make_config(tmp_path, message_rate_limit=0.0, upload_delay=0.0)
    export = _export_for("100")
    export.is_thread = True
    export.parent_channel_name = "general"
    export.messages.append(_text_msg("20", "body", "2024-01-15T12:00:00+00:00"))
    state = MigrationState(channel_map={"100": destination, "forum-index-news": destination})
    posts: list[str] = []

    async def create(url, **kwargs):
        assert load_state(tmp_path).pending_delivery_replacements
        posts.append(kwargs["json"]["content"])
        return CallbackResult(payload={"_id": valid_stoat_id(3400 + len(posts))})

    def interrupt(*args, **kwargs):
        raise Interrupted("generated replacement acknowledged before checkpoint")

    async def repair(session, current):
        if family == "header":
            return await engine_module._resend_channel(
                session, config, current, export, lambda event: None
            )
        return await engine_module._rebuild_one_forum_index(
            session,
            config,
            current,
            "news",
            lambda event: None,
            phase="repair",
            force_new=True,
        )

    with aioresponses() as http:
        http.post(
            f"{config.stoat_url}/channels/{destination}/messages", callback=create, repeat=True
        )
        http.post(
            re.compile(r"https://api.test/channels/.+/messages/.+/pin"), payload={}, repeat=True
        )
        http.patch(re.compile(r"https://api.test/channels/.+/messages/.+"), payload={}, repeat=True)
        async with aiohttp.ClientSession() as session:
            with monkeypatch.context() as patcher:
                patcher.setattr(engine_module, "consume_delivery", interrupt)
                with pytest.raises(Interrupted):
                    await repair(session, state)
            restarted = load_state(tmp_path)
            await repair(session, restarted)
            from discord_ferry.state import save_state

            save_state(restarted, tmp_path)
    assert len(posts) == (2 if family == "header" else 1)
    assert not load_state(tmp_path).pending_delivery_replacements
    if family == "header":
        assert restarted.channel_high_water["100"] == "20"
    else:
        assert restarted.forum_index_message_ids["news"] == valid_stoat_id(3401)


@pytest.mark.usefixtures("publication_permission_collaborator")
async def test_repair_merged_receipt_replacement_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Interrupted(BaseException):
        pass

    destination = valid_stoat_id(3450)
    config = _make_config(tmp_path, message_rate_limit=0.0)
    parent = _export_for("100", name="general")
    thread = _export_for("200", name="thread")
    thread.is_thread = True
    thread.parent_channel_name = "general"
    thread.messages.append(_text_msg("20", "body", "2024-01-15T12:00:00+00:00"))
    state = MigrationState(channel_map={"100": destination}, channel_high_water={"200": "20"})
    posts: list[str] = []

    async def create(url, **kwargs):
        assert load_state(tmp_path).pending_delivery_replacements
        posts.append(kwargs["json"]["content"])
        return CallbackResult(payload={"_id": valid_stoat_id(3450 + len(posts))})

    def interrupt(*args, **kwargs):
        raise Interrupted("merged replacement acknowledged before checkpoint")

    with aioresponses() as http:
        http.post(
            f"{config.stoat_url}/channels/{destination}/messages", callback=create, repeat=True
        )
        with monkeypatch.context() as patcher:
            patcher.setattr(messages_module, "consume_delivery", interrupt)
            with pytest.raises(Interrupted):
                await engine_module._restore_merged_threads(
                    config, state, parent, [parent, thread], lambda event: None
                )
        restarted = load_state(tmp_path)
        assert (
            await engine_module._restore_merged_threads(
                config, restarted, parent, [parent, thread], lambda event: None
            )
            == 1
        )
    assert len(posts) == 2  # One separator and one merged message.
    assert not load_state(tmp_path).pending_delivery_replacements
    assert not restarted.message_map
    assert restarted.channel_high_water["200"] == "20"


@pytest.mark.usefixtures("publication_permission_collaborator")
async def test_repair_merged_generation_checkpoint_keeps_completed_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Interrupted(BaseException):
        pass

    destination = valid_stoat_id(3470)
    config = _make_config(tmp_path, message_rate_limit=0.0)
    parent = _export_for("100", name="general")
    thread = _export_for("200", name="thread")
    thread.is_thread = True
    thread.parent_channel_name = "general"
    thread.messages.extend(
        [
            _text_msg("20", "first", "2024-01-15T12:00:00+00:00"),
            _text_msg("30", "second", "2024-01-15T12:01:00+00:00"),
        ]
    )
    state = MigrationState(channel_map={"100": destination}, channel_high_water={"200": "30"})
    posts: list[str] = []

    async def create(url, **kwargs):
        content = kwargs["json"]["content"]
        if content.endswith("second") and "second" not in posts:
            posts.append("second")
            raise Interrupted("next intent saved after completed first message")
        posts.append(content)
        return CallbackResult(payload={"_id": valid_stoat_id(3470 + len(posts))})

    with aioresponses() as http:
        http.post(
            f"{config.stoat_url}/channels/{destination}/messages", callback=create, repeat=True
        )
        # The interrupted second request has no history match. The restart must
        # preserve that uncertainty, without duplicating its completed prefix.
        http.get(re.compile(r"https://api.test/channels/.+/messages\?.*"), payload=[], repeat=True)
        with pytest.raises(Interrupted):
            await engine_module._restore_merged_threads(
                config, state, parent, [parent, thread], lambda event: None
            )
        restarted = load_state(tmp_path)
        await engine_module._restore_merged_threads(
            config, restarted, parent, [parent, thread], lambda event: None
        )
    assert len([content for content in posts if content.endswith("first")]) == 1
    assert len([content for content in posts if content.endswith("second")]) == 1
    assert len(restarted.failed_messages) == 1


def test_repair_remaps_failure_reference_without_reusing_old_ack(tmp_path: Path) -> None:
    from discord_ferry.state import DeliveryRef, ensure_delivery_namespace, save_state

    old, new = valid_stoat_id(3500), valid_stoat_id(3501)
    ref = DeliveryRef("100", "20", old, "ordinary")
    state = MigrationState(
        channel_map={"100": new},
        failed_messages=[FailedMessage("20", old, "failed", delivery_ref=ref)],
    )
    ensure_delivery_namespace(state, tmp_path, BASE_URL)
    engine_module._clear_channel_state(state, "100", ["20"], old, new)
    save_state(state, tmp_path)
    resumed = load_state(tmp_path)
    assert resumed.failed_messages[0].delivery_ref == dataclasses.replace(
        ref, destination_channel_id=new, generation="base"
    )


async def _repair_tail_run(
    tmp_path: Path,
    *,
    kind: str = "tail_absent",
    high_water: str | None = "100000000000000002",
    export_ids: tuple[str, ...] = ("100000000000000001", "100000000000000002"),
    fail: bool = False,
) -> tuple[MigrationState, list[dict[str, Any]], list[MigrationEvent]]:
    """Drive one tail repair against a channel that is PRESENT."""
    config = _make_repair_config(tmp_path)
    state = MigrationState(
        stoat_server_id=R_SERVER,
        channel_map={R_D_CHANNEL: R_S_CHANNEL},
        created_channel_names={R_D_CHANNEL: "general"},
    )
    if high_water is not None:
        state.channel_high_water[R_D_CHANNEL] = high_water
    events: list[MigrationEvent] = []
    calls: list[dict[str, Any]] = []

    export = _export_for(R_D_CHANNEL)
    export.messages.extend(_dce_msg(i) for i in export_ids)

    report = CheckReport()
    report.add(
        name=f"tail:{R_D_CHANNEL}",
        status="fail",
        kind=kind,
        detail="fixture",
        discord_id=R_D_CHANNEL,
        stoat_id=R_S_CHANNEL,
    )

    async def _fake_check(*_a: Any, **_k: Any) -> CheckReport:
        return report

    async def _capture(*, msg: Any, **kw: Any) -> bool:
        calls.append(
            {
                "id": msg.id,
                "channel": kw.get("stoat_channel_id"),
                "ref": kw.get("delivery_ref"),
            }
        )
        if fail:
            raise MigrationError("send refused")
        return True

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
        patch.object(engine_module, "save_state", lambda *a, **k: None),
        patch.object(engine_module, "_process_message", _capture),
        aioresponses() as m,
    ):
        _register_repair_server_reads(m, _server_with_channels(), repeat=True)
        await run_repair(config, state, [export], events.append)
    return state, calls, events


@pytest.mark.parametrize("kind", ["tail_absent", "tail_and_after_absent"])
@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_lost_tail_is_re_sent(tmp_path: Path, kind: str) -> None:
    """Both repairable tail kinds resolve to the same one message.

    tail_absent means the recorded last message is gone while its neighbours
    survive. tail_and_after_absent means everything from it onward is gone, and
    since the mark IS the newest thing Ferry recorded there is nothing after it
    in Ferry's record either.
    """
    _, calls, _ = await _repair_tail_run(tmp_path, kind=kind)
    assert [c["id"] for c in calls] == ["100000000000000002"], (
        f"the wrong message, or none, was re-sent: {calls}"
    )
    assert calls[0]["channel"] == R_S_CHANNEL, "it went to the wrong channel"


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_tail_repair_passes_persisted_replacement_identity(tmp_path: Path) -> None:
    """Same-channel replacement cannot reuse an earlier delivery acknowledgement."""
    state, calls, _ = await _repair_tail_run(tmp_path)
    ref = calls[0]["ref"]
    assert ref.destination_channel_id == R_S_CHANNEL
    assert ref.generation != "base"
    assert ref.generation in state.pending_delivery_replacements.values()


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_tail_repair_declines_a_message_the_export_lacks(tmp_path: Path) -> None:
    """A narrower re-export than the migration used cannot restore it.

    Asserts ZERO sends, not merely a warning: a repair that sent the wrong
    message and then warned would pass a message-only assertion.
    """
    state, calls, _ = await _repair_tail_run(tmp_path, export_ids=("100000000000000001",))
    assert calls == [], f"repair sent something it could not identify: {calls}"
    assert any(w.get("type") == "not_in_export" for w in state.warnings), state.warnings


async def test_a_tail_repair_leaves_the_mark_exactly_where_it_was(tmp_path: Path) -> None:
    """A tail repair needs NO high-water formula, and that is worth pinning.

    The plan asked for one: "the greater of the existing mark and the highest id
    this repair touched". Writing it revealed there is nothing to compare. The
    message a tail repair sends is READ OUT of channel_high_water, and nothing
    between the read and the write touches that map, so any comparison compares
    a value with itself.

    A mutant replacing the comparison with an unconditional write SURVIVED,
    which is how the inertness surfaced. The guard is gone and this asserts the
    property that actually holds: the mark is untouched.

    _resend_channel is where a real formula is needed, because a recreation
    clears the mark first and has to rebuild it.
    """
    state, _, _ = await _repair_tail_run(
        tmp_path,
        high_water="100000000000000009",
        export_ids=("100000000000000009",),
    )
    assert state.channel_high_water[R_D_CHANNEL] == "100000000000000009"


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_failed_tail_repair_is_counted_as_unrestored(tmp_path: Path) -> None:
    """A repair that could not send must not report that it did."""
    _, _, events = await _repair_tail_run(tmp_path, fail=True)
    assert any("Restored 0 of 1" in e.message for e in events), (
        f"a failed tail repair was reported as restored: {[e.message for e in events]}"
    )


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_drains_the_dead_letter_queue(tmp_path: Path) -> None:
    """Whatever the two passes left failed, plus anything already queued.

    run_retry_failed is reused rather than reimplemented, so this asserts the
    CALL and the arguments it received, not that a message happened to send.
    """
    config = _make_repair_config(tmp_path)
    state = MigrationState(
        stoat_server_id=R_SERVER,
        channel_map={R_D_CHANNEL: R_S_CHANNEL},
        failed_messages=[
            FailedMessage(
                discord_msg_id="100000000000000001",
                stoat_channel_id=R_S_CHANNEL,
                error="timeout",
            )
        ],
    )
    seen: dict[str, Any] = {}

    async def _fake_check(*_a: Any, **_k: Any) -> CheckReport:
        return CheckReport()

    async def _fake_retry(
        cfg: Any,
        st: Any,
        exps: Any,
        _on: Any,
        *,
        _upload_limits_ready: bool,
        _delivery_outcomes: messages_module.DeliveryOutcomes,
    ) -> None:
        seen["exports"] = exps
        assert isinstance(_delivery_outcomes, messages_module.DeliveryOutcomes)
        seen["queued"] = len(st.failed_messages)
        seen["upload_limits_ready"] = _upload_limits_ready

    export = _export_for(R_D_CHANNEL)
    with (
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
        patch.object(engine_module, "save_state", lambda *a, **k: None),
        patch.object(engine_module, "run_retry_failed", _fake_retry),
        aioresponses(),
    ):
        await run_repair(config, state, [export], lambda _e: None)

    assert seen.get("queued") == 1, "repair never drained the dead-letter queue"
    assert seen["exports"] == [export], "the drain was given the wrong exports"
    assert seen["upload_limits_ready"] is True


async def test_repair_skips_the_drain_when_nothing_is_queued(tmp_path: Path) -> None:
    """The other half, so the assertion above can fail."""
    config = _make_repair_config(tmp_path)
    state = MigrationState(stoat_server_id=R_SERVER, channel_map={R_D_CHANNEL: R_S_CHANNEL})
    called: list[str] = []

    async def _fake_check(*_a: Any, **_k: Any) -> CheckReport:
        return CheckReport()

    async def _fake_retry(*_a: Any, **_k: Any) -> None:
        called.append("retry")

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
        patch.object(engine_module, "save_state", lambda *a, **k: None),
        patch.object(engine_module, "run_retry_failed", _fake_retry),
        aioresponses(),
    ):
        await run_repair(config, state, [], lambda _e: None)

    assert called == [], "repair ran the drain with an empty queue"


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_recreated_channels_backlog_is_pointed_at_the_new_channel(
    tmp_path: Path,
) -> None:
    """Otherwise a recreated channel can never clear its dead-letter queue.

    FailedMessage.stoat_channel_id is recorded at migration time, against the id
    that has since been deleted, and run_retry_failed sends to exactly that
    field. Without the remap the drain posts every backlogged message of a
    recreated channel to a dead id and collects a 404: the repair would recreate
    the channel, restore its export, and still leave the backlog stuck forever.

    Another channel's queued failure must keep its own target, which is what
    stops this being a wholesale rewrite.
    """
    state = _state_for_rewrite()
    state.failed_messages = [
        FailedMessage(
            discord_msg_id="100000000000000001",
            stoat_channel_id=R_S_CHANNEL,
            error="timeout",
        ),
        FailedMessage(
            discord_msg_id="999000000000000009",
            stoat_channel_id="01JSTOATCHN0000000OTHER",
            error="timeout",
        ),
    ]

    state, _ = await _repair_with_state(tmp_path, state, [_export_for(R_D_CHANNEL)])

    targets = {fm.discord_msg_id: fm.stoat_channel_id for fm in state.failed_messages}
    assert targets["100000000000000001"] == "01J5T000000000000000009500", (
        "the backlog still points at the deleted channel, so the drain would 404"
    )
    assert targets["999000000000000009"] == "01JSTOATCHN0000000OTHER", (
        "another channel's queued failure was retargeted"
    )


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_resent_message_is_dropped_from_the_dead_letter_queue(
    tmp_path: Path,
) -> None:
    """Otherwise repair sends it twice and Stoat keeps both.

    A message can be in the export of a recreated channel AND in
    failed_messages, because it failed during the original migration. The resend
    sends every message the export holds, including that one, and nothing
    removed it from the queue, so the drain sent it again.

    The idempotency keys do not save it: the resend salts with the new channel
    id while the drain does not, so Stoat sees two distinct nonces and accepts
    both. The user gets a duplicate.

    _merge_threads reconciles the same way and for the same reason, dropping
    from the queue anything that succeeded this run.
    """
    state = _state_for_rewrite()
    state.failed_messages = [
        FailedMessage(
            discord_msg_id="100000000000000001",
            stoat_channel_id=R_S_CHANNEL,
            error="timeout",
        ),
        FailedMessage(
            discord_msg_id="999000000000000009",
            stoat_channel_id="01JSTOATCHN0000000OTHER",
            error="timeout",
        ),
    ]
    export = _export_for(R_D_CHANNEL)
    export.messages.append(_dce_msg("100000000000000001"))

    drained: list[str] = []

    async def _fake_retry(
        _cfg: Any,
        st: Any,
        _exports: Any,
        _on: Any,
        *,
        _upload_limits_ready: bool,
        _delivery_outcomes: messages_module.DeliveryOutcomes,
    ) -> None:
        assert _upload_limits_ready is True
        assert isinstance(_delivery_outcomes, messages_module.DeliveryOutcomes)
        drained.extend(fm.discord_msg_id for fm in st.failed_messages)

    async def _sends_fine(**_kw: Any) -> bool:
        return True

    with (
        patch.object(engine_module, "run_retry_failed", _fake_retry),
        patch.object(engine_module, "_process_message", _sends_fine),
    ):
        state, _ = await _repair_with_state(tmp_path, state, [export])

    assert "100000000000000001" not in drained, (
        "the drain re-sent a message the resend had already delivered, so it lands twice"
    )
    assert "999000000000000009" in drained, (
        "another channel's queued failure was dropped without being sent"
    )


async def _repair_with_live_categories(
    tmp_path: Path,
    *,
    live_categories: list[dict[str, Any]],
    channel_categories: dict[str, str],
    category_map: dict[str, str],
    ch_meta_slowmode: int = 0,
    ch_meta_user_limit: int = 0,
) -> tuple[MigrationState, list[dict[str, Any]], list[Any]]:
    """Recreate one channel and hand back every categories PATCH and edit sent."""
    config = _make_repair_config(tmp_path)
    _write_discord_metadata(config.output_dir)
    if ch_meta_slowmode or ch_meta_user_limit:
        from discord_ferry.discord.metadata import (
            ChannelMeta,
            DiscordMetadata,
            PermissionPair,
            _meta_to_dict,
        )

        meta = DiscordMetadata(
            guild_id="900000000000000009",
            fetched_at="2026-08-13T00:00:00+00:00",
            server_default_permissions=0,
            role_permissions={},
            channel_metadata={
                R_D_CHANNEL: ChannelMeta(
                    nsfw=False,
                    default_override=PermissionPair(allow=1, deny=0),
                    slowmode=ch_meta_slowmode,
                    user_limit=ch_meta_user_limit,
                )
            },
        )
        (config.output_dir / "discord_metadata.json").write_text(
            json.dumps(_meta_to_dict(meta)), encoding="utf-8"
        )

    state = MigrationState(
        stoat_server_id=R_SERVER,
        channel_map={R_D_CHANNEL: R_S_CHANNEL},
        created_channel_names={R_D_CHANNEL: "general"},
        channel_categories=channel_categories,
        category_map=category_map,
    )
    patches: list[dict[str, Any]] = []
    edits: list[Any] = []

    async def _fake_check(*_a: Any, **_k: Any) -> CheckReport:
        return _report_with("channel_missing", "fail")

    payload = _server_with_channels("other")
    payload["plain"]["categories"] = live_categories  # type: ignore[index]

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
        patch.object(engine_module, "save_state", lambda *a, **k: None),
        patch.object(engine_module, "_process_message", _noop_process),
        patch.object(
            engine_module, "apply_channel_permissions", new_callable=AsyncMock
        ) as permission_writer,
        aioresponses() as m,
    ):
        _register_repair_server_reads(m, payload, repeat=True)
        m.post(
            f"{BASE_URL}/servers/{R_SERVER}/channels",
            payload={"_id": "01J5T000000000000000009500", "name": "general"},
        )
        m.patch(f"{BASE_URL}/servers/{R_SERVER}", payload={}, repeat=True)
        m.patch(re.compile(r".*/channels/.*"), payload={}, repeat=True)
        m.put(re.compile(r".*/permissions/.*"), payload={}, repeat=True)
        await run_repair(config, state, [_export_for(R_D_CHANNEL)], lambda _e: None)
        # This helper's subjects are category membership and channel attributes.
        permission_writer.assert_awaited_once()
        assert permission_writer.await_args.kwargs["phase"] == "repair"
        for (method, url), calls in m.requests.items():
            if method == "PATCH" and str(url).endswith(f"/servers/{R_SERVER}"):
                body = calls[0].kwargs.get("json")
                if isinstance(body, dict):
                    patches.append(body)
            elif method == "PATCH" and "/channels/" in str(url):
                edits.append(calls[0].kwargs.get("json"))
    return state, patches, edits


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_recreated_channel_goes_back_into_its_category(tmp_path: Path) -> None:
    """Found by the whole-branch review, and invisible to every chunk review.

    Category membership on Stoat lives ONLY in the server's categories array, so
    a channel made with api_create_channel sits outside every category until
    that array names it. run_channels does this with an end-of-phase upsert; a
    recreation has no phase behind it.

    Without this a repaired channel comes back bare, outside the category it was
    in, permanently, with nothing said about it. That is a visible structural
    change the operator did not ask for, on the primary path this release
    exists to serve.
    """
    live = [
        {
            "id": "01JSTOATCAT000000000AAA",
            "title": "General",
            "channels": ["01JSTOATCHN0000000OTHER"],
        }
    ]
    _, patches, _ = await _repair_with_live_categories(
        tmp_path,
        live_categories=live,
        channel_categories={R_D_CHANNEL: "700000000000000001"},
        category_map={"700000000000000001": "01JSTOATCAT000000000AAA"},
    )
    assert patches, "no categories PATCH was sent, so the channel is outside every category"
    cats = patches[-1]["categories"]
    mine = next(c for c in cats if c["id"] == "01JSTOATCAT000000000AAA")
    assert "01J5T000000000000000009500" in mine["channels"], (
        f"the recreated channel was not put back in its category: {mine}"
    )
    assert "01JSTOATCHN0000000OTHER" in mine["channels"], (
        "re-attaching evicted the category's other channel"
    )


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_channel_with_no_category_sends_no_patch(tmp_path: Path) -> None:
    """The other half, so the assertion above cannot be met by patching always."""
    _, patches, _ = await _repair_with_live_categories(
        tmp_path,
        live_categories=[{"id": "01JSTOATCAT000000000AAA", "title": "General", "channels": []}],
        channel_categories={},
        category_map={},
    )
    assert patches == [], f"a category PATCH was sent for a channel in no category: {patches}"


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_recreated_channel_gets_its_slowmode_back(tmp_path: Path) -> None:
    """run_channels sets slowmode with api_edit_channel after the permission pass.

    A recreation that skipped it comes back with slowmode off, which is a silent
    change to how the channel BEHAVES rather than how it looks.
    """
    _, _, edits = await _repair_with_live_categories(
        tmp_path,
        live_categories=[],
        channel_categories={},
        category_map={},
        ch_meta_slowmode=30,
    )
    assert any(e and e.get("slowmode") == 30 for e in edits), f"slowmode was not restored: {edits}"


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_recreated_voice_channel_gets_its_user_limit_back(tmp_path: Path) -> None:
    """Repair sends Stoat's nested voice.max_users field for a voice user limit."""
    _, _, edits = await _repair_with_live_categories(
        tmp_path,
        live_categories=[],
        channel_categories={},
        category_map={},
        ch_meta_user_limit=7,
    )
    assert {"voice": {"max_users": 7}} in edits, f"voice user limit was not restored: {edits}"
    assert not any(e and "user_limit" in e for e in edits), (
        f"repair sent the unsupported user_limit field: {edits}"
    )


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_recreated_channel_with_no_attributes_sends_no_edit(tmp_path: Path) -> None:
    """The other half again: no attributes means no request."""
    _, _, edits = await _repair_with_live_categories(
        tmp_path, live_categories=[], channel_categories={}, category_map={}
    )
    assert edits == [], f"an edit was sent for a channel with nothing to set: {edits}"


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_a_recreated_role_says_its_attributes_are_not_restored(tmp_path: Path) -> None:
    """A DECLINE when there is no Discord metadata to restore from.

    Colour, hoist and icon live in Discord metadata. With no metadata file, repair
    has no source for them, so it declines and says so rather than leaving a role
    that looks restored and is uncoloured. Rank is restored only by an
    --incremental re-run either way (see #344).
    """
    state, _, _ = await _repair_recreating_role(tmp_path)  # no metadata
    assert any(
        w.get("type") == "role_attributes_not_restored" and "#344" in w["message"]
        for w in state.warnings
    ), f"the role attribute decline was not recorded: {state.warnings}"


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_restores_colour_and_hoist_when_metadata_present(tmp_path: Path) -> None:
    """With a RoleMeta, repair restores colour and hoist and does NOT decline."""
    from discord_ferry.discord.metadata import RoleMeta

    edits: list[dict[str, object]] = []
    state, _, _ = await _repair_recreating_role(
        tmp_path,
        role_meta=RoleMeta(hoist=True, color="#3498db", name="moderator"),
        capture_edits=edits,
    )
    assert any(e.get("colour") == "#3498db" for e in edits), edits
    assert any(e.get("hoist") is True for e in edits), edits
    assert not any(w.get("type") == "role_attributes_not_restored" for w in state.warnings), (
        state.warnings
    )


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_sets_the_same_gradient_as_a_migration(tmp_path: Path) -> None:
    """SC-6.7 (#1247): repair sends the colour a migration sends for the same RoleMeta."""
    from discord_ferry.discord.metadata import RoleMeta

    edits: list[dict[str, object]] = []
    state, _, _ = await _repair_recreating_role(
        tmp_path,
        role_meta=RoleMeta(color="#112233", secondary_color="#445566", name="moderator"),
        capture_edits=edits,
    )
    assert [e["colour"] for e in edits if "colour" in e] == [
        "linear-gradient(90deg, #112233, #445566)"
    ]
    assert state.role_colour_outcomes == {D_ROLE: "gradient"}


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_restores_icon_when_metadata_has_hash(tmp_path: Path) -> None:
    """A RoleMeta with an icon_hash drives a re-download, an Autumn upload, and an icon edit."""
    from discord_ferry.discord.metadata import RoleMeta

    edits: list[dict[str, object]] = []
    state, requests, _ = await _repair_recreating_role(
        tmp_path,
        role_meta=RoleMeta(icon_hash="abc", name="moderator"),
        capture_edits=edits,
    )
    assert any("/icons" in str(k[1]) for k in requests), requests
    assert any(e.get("icon") == "autumn-icon-id" for e in edits), edits
    assert not any(w.get("type") == "role_attributes_not_restored" for w in state.warnings), (
        state.warnings
    )


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_skips_an_emoji_role_icon(tmp_path: Path) -> None:
    """An emoji icon (unicode_emoji, no icon_hash) is skipped, tagged phase=repair."""
    from discord_ferry.discord.metadata import RoleMeta

    state, requests, _ = await _repair_recreating_role(
        tmp_path,
        role_meta=RoleMeta(unicode_emoji="\U0001f600", name="moderator"),
    )
    assert any(
        w.get("type") == "role_icon_skipped" and w.get("phase") == "repair" for w in state.warnings
    ), state.warnings
    assert not any("/icons" in str(k[1]) for k in requests), requests


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_declines_when_role_absent_from_metadata(tmp_path: Path) -> None:
    """Metadata present, but no RoleMeta for this role: still declined, no attribute edit."""
    state, requests, _ = await _repair_recreating_role(tmp_path, metadata_present=True)
    assert any(w.get("type") == "role_attributes_not_restored" for w in state.warnings), (
        state.warnings
    )
    assert not any(
        k[0] == "PATCH" and str(k[1]).endswith(f"/roles/{S_ROLE_NEW}") for k in requests
    ), requests


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_re_attaching_removes_the_dead_channel_id(tmp_path: Path) -> None:
    """Both ids can be present, and leaving the dead one is a category that lies.

    Found by reading the diff at ship time rather than by a review. If the
    CATEGORY is recreated earlier in the same run, _recreate_category builds its
    channel list from channel_map, which still holds the OLD id for a channel
    not yet recreated. The later re-attach appends the new id, so without a
    removal the category names both: one live channel and one that does not
    exist.
    """
    live = [
        {
            "id": "01JSTOATCAT000000000AAA",
            "title": "General",
            # The dead id, as _recreate_category would have left it.
            "channels": [R_S_CHANNEL, "01JSTOATCHN0000000OTHER"],
        }
    ]
    _, patches, _ = await _repair_with_live_categories(
        tmp_path,
        live_categories=live,
        channel_categories={R_D_CHANNEL: "700000000000000001"},
        category_map={"700000000000000001": "01JSTOATCAT000000000AAA"},
    )
    assert patches, "no categories PATCH was sent"
    mine = next(c for c in patches[-1]["categories"] if c["id"] == "01JSTOATCAT000000000AAA")
    assert R_S_CHANNEL not in mine["channels"], (
        f"the category still names the deleted channel: {mine['channels']}"
    )
    assert "01J5T000000000000000009500" in mine["channels"]
    assert "01JSTOATCHN0000000OTHER" in mine["channels"], "an unrelated channel was evicted"


# ---------------------------------------------------------------------------
# run_build — the shared build sequence (#491)
# ---------------------------------------------------------------------------


async def test_run_build_returns_server_id_and_emits_progress() -> None:
    """The happy path returns the created server id and emits a started event."""
    from discord_ferry.blueprint import BlueprintRole, ServerBlueprint
    from discord_ferry.core.engine import run_build

    bp = ServerBlueprint(name="S", roles=[BlueprintRole(name="A", rank=1)])
    events: list[MigrationEvent] = []
    with (
        patch("discord_ferry.core.engine.api_create_server", AsyncMock(return_value="srv")),
        patch("discord_ferry.core.engine.api_create_role", AsyncMock(return_value={"id": "r-a"})),
        patch("discord_ferry.core.engine.api_edit_role_ranks", AsyncMock(return_value={})),
        patch("discord_ferry.core.engine.new_session", lambda: AsyncMock()),
    ):
        server_id = await run_build("http://x", "t", bp, events.append)

    assert server_id == "srv"
    assert any(e.status == "started" for e in events)
    assert any("Created role 'A'" in e.message for e in events)


async def test_run_build_truncates_server_role_and_channel_names() -> None:
    """BUILD sends only names that meet Stoat's 32-character limit (#1182)."""
    from discord_ferry.blueprint import BlueprintChannel, BlueprintRole, ServerBlueprint
    from discord_ferry.core.engine import run_build

    long_server = "s" * 33
    long_role = "r" * 33
    long_channel = "c" * 33
    bp = ServerBlueprint(
        name=long_server,
        roles=[BlueprintRole(name=long_role)],
        uncategorized_channels=[BlueprintChannel(name=long_channel)],
    )
    create_server = AsyncMock(return_value="srv")
    create_role = AsyncMock(return_value={"id": "role"})
    create_channel = AsyncMock(return_value={"_id": "channel"})
    with (
        patch("discord_ferry.core.engine.api_create_server", create_server),
        patch("discord_ferry.core.engine.api_create_role", create_role),
        patch("discord_ferry.core.engine.api_create_channel", create_channel),
        patch("discord_ferry.core.engine.new_session", lambda: AsyncMock()),
    ):
        await run_build("http://x", "t", bp, lambda event: None)

    assert create_server.await_args.args[3] == long_server[:32]
    assert create_role.await_args.args[4] == long_role[:32]
    assert create_channel.await_args.kwargs["name"] == long_channel[:32]


def _create_server_reporting(general: str) -> AsyncMock:
    async def create(*args: object, default_channels: list[str] | None = None, **kw: object) -> str:
        if default_channels is not None:
            default_channels.append(general)
        return "srv"

    return AsyncMock(side_effect=create)


async def test_run_build_deletes_the_default_channel_and_keeps_general() -> None:
    """#1203 SC-3.1. Only the reported id is deleted; the layout's "general" is built."""
    from discord_ferry.blueprint import BlueprintChannel, ServerBlueprint
    from discord_ferry.core.engine import run_build

    bp = ServerBlueprint(name="S", uncategorized_channels=[BlueprintChannel(name="general")])
    create_channel = AsyncMock(return_value={"_id": "made"})
    delete_channel = AsyncMock(return_value=None)
    with (
        patch(
            "discord_ferry.core.engine.api_create_server",
            _create_server_reporting(valid_stoat_id(1)),
        ),
        patch("discord_ferry.core.engine.api_create_channel", create_channel),
        patch("discord_ferry.core.engine.api_delete_channel", delete_channel),
        patch("discord_ferry.core.engine.new_session", lambda: AsyncMock()),
    ):
        await run_build("http://x", "t", bp, lambda event: None)

    assert [c.args[3] for c in delete_channel.await_args_list] == [valid_stoat_id(1)]
    assert create_channel.await_args.kwargs["name"] == "general"


async def test_run_build_failed_default_delete_only_warns() -> None:
    """#1203 SC-3.2. The build has no state file, so a failure is one warning."""
    from discord_ferry.blueprint import ServerBlueprint
    from discord_ferry.core.engine import run_build

    events: list[MigrationEvent] = []
    with (
        patch(
            "discord_ferry.core.engine.api_create_server",
            _create_server_reporting(valid_stoat_id(1)),
        ),
        patch(
            "discord_ferry.core.engine.api_delete_channel",
            AsyncMock(side_effect=MigrationError("API error 403: MissingPermission")),
        ),
        patch("discord_ferry.core.engine.new_session", lambda: AsyncMock()),
    ):
        assert await run_build("http://x", "t", ServerBlueprint(name="S"), events.append) == "srv"

    warnings = [e for e in events if e.status == "warning"]
    assert len(warnings) == 1
    assert valid_stoat_id(1) in warnings[0].message
    assert "MissingPermission" not in warnings[0].message


async def test_run_build_role_ordering_failure_is_a_warning_not_a_raise() -> None:
    """A role-ordering MigrationError surfaces as a warning event; the build still returns."""
    from discord_ferry.blueprint import BlueprintRole, ServerBlueprint
    from discord_ferry.core.engine import run_build

    bp = ServerBlueprint(name="S", roles=[BlueprintRole(name="A", rank=2)])
    events: list[MigrationEvent] = []
    with (
        patch("discord_ferry.core.engine.api_create_server", AsyncMock(return_value="srv")),
        patch("discord_ferry.core.engine.api_create_role", AsyncMock(return_value={"id": "r-a"})),
        patch(
            "discord_ferry.core.engine.api_edit_role_ranks",
            AsyncMock(side_effect=MigrationError("ordering failed")),
        ),
        patch("discord_ferry.core.engine.new_session", lambda: AsyncMock()),
    ):
        server_id = await run_build("http://x", "t", bp, events.append)

    assert server_id == "srv"  # did not abort
    warnings = [e for e in events if e.status == "warning"]
    assert warnings and "ordering failed" in warnings[0].message


async def test_run_build_non_voice_channel_failure_propagates() -> None:
    """A non-voice channel create failure aborts the build with the MigrationError."""
    from discord_ferry.blueprint import BlueprintChannel, ServerBlueprint
    from discord_ferry.core.engine import run_build

    bp = ServerBlueprint(
        name="S", uncategorized_channels=[BlueprintChannel(name="TC", type="Text")]
    )
    with (
        patch("discord_ferry.core.engine.api_create_server", AsyncMock(return_value="srv")),
        patch(
            "discord_ferry.core.engine.api_create_channel",
            AsyncMock(side_effect=MigrationError("boom")),
        ),
        patch("discord_ferry.core.engine.new_session", lambda: AsyncMock()),
        pytest.raises(MigrationError),
    ):
        await run_build("http://x", "t", bp, lambda _e: None)


# ---------------------------------------------------------------------------
# Chunk 2 (#1050): repair convergence for the pre-fix server default (#957)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("categorized", [False, True])
@pytest.mark.parametrize(
    "channel_type, cap",
    [
        ("Voice", -1),
        ("Voice", True),
        ("Voice", "bad-cap-marker"),
        ("Voice", 1.5),
        ("Voice", None),
        ("Text", 5),
    ],
)
async def test_run_build_bad_cap_before_side_effects(
    categorized: bool,
    channel_type: str,
    cap: object,
) -> None:
    from discord_ferry.blueprint import BlueprintCategory, BlueprintChannel, ServerBlueprint

    ch = BlueprintChannel(name="invalid", type=channel_type)
    ch.user_limit = cap  # type: ignore[assignment]  # Mutable runtime input can be malformed.
    channels = [BlueprintChannel(name="valid"), ch]
    bp = ServerBlueprint(
        name="S",
        categories=[BlueprintCategory(name="V", channels=channels)] if categorized else [],
        uncategorized_channels=[] if categorized else channels,
    )
    create_server = AsyncMock(return_value="srv")
    with (
        patch.object(engine_module, "api_create_server", create_server),
        patch.object(engine_module, "api_create_channel", AsyncMock(return_value={"_id": "ch"})),
        patch.object(engine_module, "api_upsert_categories", AsyncMock()),
        patch.object(engine_module, "new_session", return_value=AsyncMock()) as factory,
        pytest.raises(MigrationError, match="user_limit") as error,
    ):
        await engine_module.run_build("https://api.test", "t", bp, lambda event: None)
    create_server.assert_not_awaited()
    factory.assert_not_called()
    assert "bad-cap-marker" not in str(error.value)


@pytest.mark.parametrize("categorized", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
async def test_run_build_voice_cap_body(categorized: bool, fallback: bool) -> None:
    from discord_ferry.blueprint import BlueprintCategory, BlueprintChannel, ServerBlueprint

    ch = BlueprintChannel(name="voice", type="Voice", user_limit=5)
    bp = ServerBlueprint(
        name="S",
        categories=[BlueprintCategory(name="V", channels=[ch])] if categorized else [],
        uncategorized_channels=[] if categorized else [ch],
    )
    events: list[MigrationEvent] = []
    with (
        aioresponses() as requests,
        patch.object(engine_module, "api_create_server", AsyncMock(return_value="srv")),
        patch.object(engine_module, "api_upsert_categories", AsyncMock()),
    ):
        if fallback:
            requests.post("https://api.test/servers/srv/channels", status=400)
        requests.post("https://api.test/servers/srv/channels", payload={"_id": "voice"})
        async with aiohttp.ClientSession() as session:
            await engine_module.run_build(
                "https://api.test", "t", bp, events.append, session=session
            )
        calls = [call for batch in requests.requests.values() for call in batch]
    assert calls[0].kwargs["json"]["voice"] == {"max_users": 5}
    assert len(calls) == (2 if fallback else 1)
    if fallback:
        assert calls[1].kwargs["json"]["type"] == "Text"
        assert "voice" not in calls[1].kwargs["json"]
        assert any(event.status == "warning" for event in events)


async def _repair_with_server_default(
    tmp_path: Path,
    *,
    stored: object,
    mask: int | None = 4_194_304,
    write_metadata: bool = True,
    server_status: int = 200,
    put_status: int = 200,
    dry_run: bool = False,
    runtime: Any = None,
    planned: int | None = None,
    observed: int | None = None,
) -> tuple[MigrationState, list[str], list[dict], list[MigrationEvent]]:
    if runtime is not None:
        runtime.plan.target_layout.planned_server_default = planned
        runtime.plan.target_layout.server_default = observed
    config = _make_repair_config(tmp_path, dry_run=dry_run)
    if write_metadata:
        _write_discord_metadata(config.output_dir, server_default=mask or 0)
    state = MigrationState(stoat_server_id=R_SERVER)
    events: list[MigrationEvent] = []
    put_bodies: list[dict] = []
    server_urls: list[str] = []

    async def _fake_check(*_a: Any, **_k: Any) -> CheckReport:
        return CheckReport()

    with (
        patch("discord_ferry.migrator.verify.run_check", new=_fake_check),
        patch.object(engine_module, "save_state", lambda *a, **k: None),
        aioresponses() as m,
    ):
        payload: dict[str, object] = {"id": R_SERVER}
        if stored is not None:
            payload["default_permissions"] = stored
        m.get(f"{BASE_URL}/servers/{R_SERVER}", payload=payload, status=server_status)
        m.put(
            f"{BASE_URL}/servers/{R_SERVER}/permissions/default",
            payload={},
            status=put_status,
            callback=lambda url, **kw: put_bodies.append(kw.get("json", {})),
        )
        await run_repair(config, state, [], events.append)
        for (method, url), _calls in m.requests.items():
            if method == "GET" and str(url).endswith(f"/servers/{R_SERVER}"):
                server_urls.append(str(url))
    return state, server_urls, put_bodies, events


def _warnings_of(state: MigrationState, *types: str) -> list[dict]:
    return [w for w in state.warnings if w.get("type") in types]


async def test_repair_convergence_resets_exact_prefix_default(
    tmp_path: Path, repair_permission_unit_boundary
) -> None:
    mask = 4_194_304
    state, gets, puts, _ = await _repair_with_server_default(
        tmp_path,
        stored=mask | FERRY_MIN_PERMISSIONS,
        mask=mask,
        runtime=repair_permission_unit_boundary,
        planned=mask,
        observed=mask | FERRY_MIN_PERMISSIONS,
    )
    assert puts == [{"permissions": mask}]
    assert len(_warnings_of(state, "server_default_reset")) == 1
    assert len(gets) == 1


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_convergence_noop_when_stored_equals_mask(tmp_path: Path) -> None:
    mask = 4_194_304
    state, gets, puts, _ = await _repair_with_server_default(tmp_path, stored=mask, mask=mask)
    assert len(gets) == 1
    assert puts == []
    assert _warnings_of(state, "server_default_reset", "server_default_manual") == []


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_convergence_noop_for_administrator_mask(tmp_path: Path) -> None:
    from discord_ferry.discord.permissions import translate_permissions

    mask = translate_permissions(1 << 3)
    state, gets, puts, _ = await _repair_with_server_default(tmp_path, stored=mask, mask=mask)
    assert len(gets) == 1
    assert puts == []
    assert _warnings_of(state, "server_default_reset", "server_default_manual") == []


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_convergence_warns_on_owner_edited_default(tmp_path: Path) -> None:
    mask = 4_194_304
    state, _, puts, _ = await _repair_with_server_default(
        tmp_path, stored=mask | FERRY_MIN_PERMISSIONS | (1 << 34), mask=mask
    )
    assert puts == []
    assert len(_warnings_of(state, "server_default_manual")) == 1


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_convergence_warns_without_metadata(tmp_path: Path) -> None:
    state, _, puts, _ = await _repair_with_server_default(
        tmp_path, stored=FERRY_MIN_PERMISSIONS, write_metadata=False
    )
    assert puts == []
    assert len(_warnings_of(state, "server_default_manual")) == 1


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_convergence_ignores_stock_default(tmp_path: Path) -> None:
    state, gets, puts, _ = await _repair_with_server_default(
        tmp_path, stored=1_048_576, mask=4_194_304
    )
    assert len(gets) == 1
    assert puts == []
    assert _warnings_of(state, "server_default_reset", "server_default_manual") == []


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_convergence_fetch_failure_nonfatal(tmp_path: Path) -> None:
    state, _, puts, _ = await _repair_with_server_default(
        tmp_path, stored=4_194_304, server_status=500
    )
    assert puts == []
    assert len(_warnings_of(state, "server_default_check_failed")) == 1


async def test_repair_convergence_put_failure_nonfatal(
    tmp_path: Path, repair_permission_unit_boundary
) -> None:
    mask = 4_194_304
    state, _, puts, _ = await _repair_with_server_default(
        tmp_path,
        stored=mask | FERRY_MIN_PERMISSIONS,
        mask=mask,
        put_status=500,
        runtime=repair_permission_unit_boundary,
        planned=mask,
        observed=mask | FERRY_MIN_PERMISSIONS,
    )
    assert len(_warnings_of(state, "server_default_check_failed")) == 1


@pytest.mark.parametrize(
    ("version", "everyone", "stored", "expected"),
    [
        ("0.15.7", 0, 77014766592, 0),
        ("0.16.2", 0, 2276038022144, 0),
        ("0.16.2", 0, 77014766592, None),
        ("0.17.0", 0, 2276038022144, 0),
        ("0.17.0", 0, 77014766592, None),
        ("0.15.7", 0, FERRY_MIN_PERMISSIONS, 0),
        ("0.15.7", 0, 0, None),
        ("0.15.7", 0, 77014766592 | (1 << 34), None),
        ("0.15.7", 1 << 11, "mask|floor", "mask"),
        ("0.15.7", 1 << 11, 77014766592, None),
    ],
)
async def test_repair_plan_marks_only_ferry_caused_defaults(
    tmp_path, version, everyone, stored, expected
):
    from discord_ferry.discord.permissions import translate_permissions

    mask = translate_permissions(everyone)
    config, exports, state, server, channel = _explicit_channel_repair_case(
        tmp_path, everyone=everyone
    )
    server["default_permissions"] = (
        mask | FERRY_MIN_PERMISSIONS if stored == "mask|floor" else stored
    )
    with aioresponses() as remote:
        _register_explicit_repair_reads(remote, config, server, channel, version=version)
        async with aiohttp.ClientSession() as session:
            runtime = await engine_module._prepare_permission_operation(
                config, state, exports, session, mode="repair"
            )
        assert all(method == "GET" for method, _ in remote.requests)
    assert not runtime.stopped
    assert runtime.plan.target_layout.planned_server_default == (
        mask if expected == "mask" else expected
    )


async def test_repair_convergence_resets_stock_default_for_zero_mask(
    tmp_path: Path, repair_permission_unit_boundary
) -> None:
    runtime = repair_permission_unit_boundary
    state, _, puts, _ = await _repair_with_server_default(
        tmp_path, stored=77014766592, mask=0, runtime=runtime, planned=0, observed=77014766592
    )
    assert puts == [{"permissions": 0}]
    runtime.authorize_default_write.assert_called_once_with(0)
    runtime.note_write_confirmed.assert_called()
    resets = _warnings_of(state, "server_default_reset")
    assert len(resets) == 1 and "#1174" in resets[0]["message"]
    assert _warnings_of(state, "server_default_manual") == []


async def test_repair_convergence_resets_floor_for_zero_mask(
    tmp_path: Path, repair_permission_unit_boundary
) -> None:
    state, _, puts, _ = await _repair_with_server_default(
        tmp_path,
        stored=FERRY_MIN_PERMISSIONS,
        mask=0,
        runtime=repair_permission_unit_boundary,
        planned=0,
        observed=FERRY_MIN_PERMISSIONS,
    )
    assert puts == [{"permissions": 0}]
    resets = _warnings_of(state, "server_default_reset")
    assert len(resets) == 1 and "#957" in resets[0]["message"]
    assert _warnings_of(state, "server_default_manual") == []


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_convergence_noop_for_converged_zero(tmp_path: Path) -> None:
    state, _, puts, _ = await _repair_with_server_default(tmp_path, stored=0, mask=0)
    assert puts == []
    assert _warnings_of(state, "server_default_reset", "server_default_manual") == []


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_convergence_warns_on_other_value_for_zero_mask(tmp_path: Path) -> None:
    state, _, puts, _ = await _repair_with_server_default(
        tmp_path, stored=77014766592 | (1 << 34), mask=0
    )
    assert puts == []
    assert len(_warnings_of(state, "server_default_manual")) == 1


async def test_repair_convergence_skips_write_when_value_moved(
    tmp_path: Path, repair_permission_unit_boundary
) -> None:
    state, _, puts, _ = await _repair_with_server_default(
        tmp_path,
        stored=77014766592 | (1 << 34),
        mask=0,
        runtime=repair_permission_unit_boundary,
        planned=0,
        observed=77014766592,
    )
    assert puts == []
    assert len(_warnings_of(state, "server_default_manual")) == 1


async def test_repair_convergence_zero_mask_put_failure_nonfatal(
    tmp_path: Path, repair_permission_unit_boundary
) -> None:
    state, _, _, _ = await _repair_with_server_default(
        tmp_path,
        stored=77014766592,
        mask=0,
        runtime=repair_permission_unit_boundary,
        planned=0,
        observed=77014766592,
        put_status=500,
    )
    assert len(_warnings_of(state, "server_default_check_failed")) == 1
    assert _warnings_of(state, "server_default_reset") == []


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_convergence_silent_without_metadata_for_stock_default(
    tmp_path: Path,
) -> None:
    state, _, puts, _ = await _repair_with_server_default(
        tmp_path, stored=77014766592, write_metadata=False
    )
    assert puts == []
    assert _warnings_of(state, "server_default_reset", "server_default_manual") == []


async def test_repair_resets_stock_default_end_to_end(tmp_path, monkeypatch):
    config, exports, state, server, channel = _explicit_channel_repair_case(tmp_path, everyone=0)
    server["default_permissions"] = 77014766592
    monkeypatch.setattr(
        "discord_ferry.migrator.verify.run_check", AsyncMock(return_value=CheckReport())
    )
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", AsyncMock())
    monkeypatch.setattr(engine_module, "_repair_duplicate_forum_indexes", AsyncMock())
    bodies = []

    def write_default(url, **kwargs):
        bodies.append(kwargs.get("json", {}))
        server["default_permissions"] = kwargs["json"]["permissions"]
        return CallbackResult(payload={})

    base = f"{config.stoat_url}/servers/{server['_id']}"
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
        remote.get(base, callback=lambda url, **kw: CallbackResult(payload=server), repeat=True)
        remote.get(
            f"{base}?include_channels=true",
            callback=lambda url, **kw: CallbackResult(payload={**server, "channels": [channel]}),
            repeat=True,
        )
        remote.get(f"{config.stoat_url}/channels/{channel['_id']}", payload=channel, repeat=True)
        remote.put(f"{base}/permissions/default", callback=write_default)
        await run_repair(config, state, exports, lambda event: None)
    assert bodies == [{"permissions": 0}]
    assert server["default_permissions"] == 0
    resets = _warnings_of(state, "server_default_reset")
    assert len(resets) == 1 and "#1174" in resets[0]["message"]


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_convergence_non_integer_stored(tmp_path: Path) -> None:
    state, _, puts, _ = await _repair_with_server_default(tmp_path, stored="1022361624")
    assert puts == []
    assert len(_warnings_of(state, "server_default_check_failed")) == 1


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_repair_convergence_structure_free_single_get(tmp_path: Path) -> None:
    state, gets, _, _ = await _repair_with_server_default(tmp_path, stored=4_194_304)
    assert len(gets) == 1
    assert _warnings_of(state, "server_default_check_failed") == []


async def test_repair_convergence_skips_dry_run(tmp_path: Path) -> None:
    state, gets, puts, _ = await _repair_with_server_default(
        tmp_path, stored=4_194_304 | FERRY_MIN_PERMISSIONS, dry_run=True
    )
    assert gets == []
    assert puts == []
    assert state.warnings == []


def _permission_stop(stage="preflight", reason="unverified", effects="none_confirmed"):
    from discord_ferry import errors
    from discord_ferry.core.permissions import PermissionOutcome

    error_type = getattr(errors, "PermissionSafetyError", None)
    assert error_type is not None, "Permission safety stops need a typed operation boundary"
    outcome = PermissionOutcome(stage, reason, effects, ())
    error = error_type(outcome)
    assert isinstance(error, MigrationError)
    assert error.outcome is outcome
    return error


def test_permission_stop_keeps_original_outcome() -> None:
    error = _permission_stop("application", "interrupted", "changes_possible")
    assert error.outcome.stage == "application"
    assert error.outcome.reason == "interrupted"
    assert error.outcome.effects == "changes_possible"


@pytest.mark.parametrize(
    ("stage", "reason", "effects"),
    [
        ("preflight", "unsupported", "none_confirmed"),
        ("preflight", "unverified", "none_confirmed"),
        ("application", "write_rejected", "changes_confirmed"),
        ("application", "write_uncertain", "changes_possible"),
        ("recheck", "readback_mismatch", "changes_confirmed"),
        ("application", "interrupted", "changes_possible"),
    ],
)
async def test_permission_stop_escapes_phase_without_success(
    tmp_path: Path, stage: str, reason: str, effects: str
) -> None:
    error = _permission_stop(stage, reason, effects)
    config = _make_config(tmp_path)
    state = MigrationState()
    events: list[MigrationEvent] = []

    async def stopped(cfg, current, exports, emit):
        current.channel_map["800000000000000001"] = valid_stoat_id(8101)
        raise error

    following = AsyncMock()
    with pytest.raises(type(error)) as caught:
        await engine_module._run_phases(
            config,
            state,
            [],
            events.append,
            ["channels", "messages"],
            {"channels": stopped, "messages": following},
        )

    assert caught.value is error
    assert load_state(tmp_path).channel_map == state.channel_map
    assert load_state(tmp_path).current_phase == "channels"
    assert not state.failed_messages
    assert not state.errors
    following.assert_not_awaited()
    failures = [event for event in events if event.status == "error"]
    assert len(failures) == 1
    assert failures[0].detail == {"permissions": error.outcome}
    assert not any(event.status == "completed" for event in events)


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_permission_stop_in_migration_skips_report_and_clears_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = _permission_stop("application", "write_rejected", "changes_confirmed")
    config = _make_config(tmp_path, create_invite=True)
    events: list[MigrationEvent] = []

    async def stopped(cfg, state, exports, emit):
        state.role_map["800000000000000002"] = valid_stoat_id(8102)
        raise error

    report = Mock()
    invite = AsyncMock()
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", AsyncMock())
    monkeypatch.setattr(engine_module, "generate_report", report)
    monkeypatch.setattr(engine_module, "_generate_invite", invite)
    with pytest.raises(type(error)) as caught:
        await run_migration(
            config, events.append, phase_overrides={**_NOOP_OVERRIDES, "channels": stopped}
        )
    assert caught.value is error
    assert load_state(tmp_path).role_map == {"800000000000000002": valid_stoat_id(8102)}
    assert load_state(tmp_path).completed_at == ""
    assert config.session is None
    report.assert_not_called()
    invite.assert_not_awaited()
    assert not any(event.phase == "report" for event in events)


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_permission_stop_in_report_saves_ids_without_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = _permission_stop("recheck", "readback_mismatch", "changes_possible")
    config = _make_config(tmp_path, create_invite=True)
    events: list[MigrationEvent] = []

    async def channels(cfg, state, exports, emit):
        state.forum_channel_members["forum"] = ["800000000000000001"]

    async def stopped(cfg, state, emit):
        state.forum_index_message_ids["forum"] = valid_stoat_id(8103)
        raise error

    report = Mock()
    invite = AsyncMock()
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", AsyncMock())
    monkeypatch.setattr(engine_module, "_rebuild_forum_indexes", stopped)
    monkeypatch.setattr(engine_module, "generate_report", report)
    monkeypatch.setattr(engine_module, "_generate_invite", invite)
    with pytest.raises(type(error)) as caught:
        await run_migration(
            config, events.append, phase_overrides={**_NOOP_OVERRIDES, "channels": channels}
        )
    assert caught.value is error
    saved = load_state(tmp_path)
    assert saved.forum_index_message_ids == {"forum": valid_stoat_id(8103)}
    assert saved.completed_at == ""
    assert any(
        event.phase == "report" and event.detail == {"permissions": error.outcome}
        for event in events
    )
    assert not any(event.phase == "report" and event.status == "completed" for event in events)
    report.assert_not_called()
    invite.assert_not_awaited()


@pytest.mark.usefixtures("retry_permission_unit_boundary")
async def test_permission_stop_in_retry_does_not_become_a_failed_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = _permission_stop("recheck", "unverified", "changes_possible")
    config = _make_retry_config(tmp_path)
    config.output_dir.mkdir(parents=True)
    _write_dce_json(
        config.export_dir, "800000000000000001", [_dce_msg_dict("101"), _dce_msg_dict("102")]
    )
    exports = _make_exports_from_dir(config.export_dir)
    channel_id = valid_stoat_id(8104)
    state = MigrationState(
        channel_map={"800000000000000001": channel_id},
        failed_messages=[
            FailedMessage(discord_msg_id=mid, stoat_channel_id=channel_id, error="original")
            for mid in ("101", "102")
        ],
    )
    before = list(state.failed_messages)
    events: list[MigrationEvent] = []
    processor = AsyncMock(side_effect=error)
    monkeypatch.setattr(engine_module, "_process_message", processor)
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", AsyncMock())
    with pytest.raises(type(error)) as caught:
        await run_retry_failed(config, state, exports, events.append)
    assert caught.value is error
    assert state.failed_messages == before
    assert load_state(config.output_dir).failed_messages == before
    assert processor.await_count == 1
    assert config.session is None
    assert any(event.detail == {"permissions": error.outcome} for event in events)
    assert not any(event.status == "completed" for event in events)


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_permission_stop_in_repair_is_saved_and_not_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from discord_ferry.migrator import verify

    error = _permission_stop("application", "write_uncertain", "changes_possible")
    config = _make_repair_config(tmp_path)
    state = MigrationState(
        stoat_server_id=valid_stoat_id(8105), channel_map={R_D_CHANNEL: R_S_CHANNEL}
    )
    events: list[MigrationEvent] = []

    async def stopped(*args, **kwargs):
        state.channel_map["800000000000000001"] = valid_stoat_id(8106)
        raise error

    monkeypatch.setattr(
        verify, "run_check", AsyncMock(return_value=_report_with("channel_missing", "fail"))
    )
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", AsyncMock())
    monkeypatch.setattr(
        engine_module,
        "_live_server_view",
        AsyncMock(return_value=ServerReadView(state.stoat_server_id, frozenset(), {}, {}, [])),
    )
    monkeypatch.setattr(engine_module, "_recreate_channel", stopped)
    outcome = await run_repair(config, state, [], events.append)
    assert outcome.permissions is error.outcome
    assert load_state(config.output_dir).channel_map == state.channel_map
    assert not state.failed_messages
    assert any(event.detail == {"permissions": error.outcome} for event in events)
    assert not any(event.status == "completed" for event in events)


@pytest.mark.parametrize("acquired", [False, True])
@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_permission_stop_preserves_error_when_owned_lock_cleanup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, acquired: bool
) -> None:
    error = _permission_stop("application", "interrupted", "changes_possible")
    config = _make_config(tmp_path, server_id=valid_stoat_id(8107))
    events: list[MigrationEvent] = []

    async def stopped(*args, **kwargs):
        raise error

    release = AsyncMock(wraps=engine_module._release_migration_lock)
    monkeypatch.setattr(engine_module, "_acquire_migration_lock", AsyncMock(return_value=acquired))
    monkeypatch.setattr(engine_module, "_release_migration_lock", release)
    monkeypatch.setattr(
        engine_module, "api_fetch_server", AsyncMock(side_effect=RuntimeError("cleanup failed"))
    )
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", AsyncMock())
    with pytest.raises(type(error)) as caught:
        await run_migration(
            config, events.append, phase_overrides={**_NOOP_OVERRIDES, "channels": stopped}
        )
    assert caught.value is error
    assert release.await_count == int(acquired)
    assert any("Could not release migration lock" in event.message for event in events) is acquired
    assert not any(event.phase == "report" for event in events)


@pytest.mark.parametrize("operation", ["tail", "resend", "merged_threads"])
async def test_permission_stop_escapes_repair_message_catches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    error = _permission_stop("recheck", "unverified", "none_confirmed")
    config = _make_repair_config(tmp_path)
    export = _export_for(R_D_CHANNEL)
    export.messages = [
        DCEMessage(
            id="101",
            type="Default",
            timestamp="2026-10-19T00:00:00Z",
            content="synthetic",
            author=DCEAuthor(id="800000000000000003", name="Synthetic"),
        )
    ]
    state = MigrationState(
        channel_map={R_D_CHANNEL: R_S_CHANNEL}, channel_high_water={R_D_CHANNEL: "101"}
    )
    processor = AsyncMock(side_effect=error)
    monkeypatch.setattr(engine_module, "_process_message", processor)
    monkeypatch.setattr(engine_module, "_merge_threads", processor)
    events: list[MigrationEvent] = []
    with pytest.raises(type(error)) as caught:
        if operation == "tail":
            await engine_module._repair_tail(
                AsyncMock(),
                config,
                state,
                _report_with("tail_absent", "fail").results[0],
                [export],
                events.append,
            )
        elif operation == "resend":
            await engine_module._resend_channel(AsyncMock(), config, state, export, events.append)
        else:
            thread = _export_for("800000000000000004", name="thread")
            thread.is_thread = True
            thread.parent_channel_name = export.channel.name
            state.channel_high_water[thread.channel.id] = "102"
            await engine_module._restore_merged_threads(
                config, state, export, [export, thread], events.append
            )
    assert caught.value is error
    assert processor.await_count == 1
    assert not state.failed_messages
    assert not any(event.status == "completed" for event in events)


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_permission_stop_escapes_final_validation_warning_catch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from discord_ferry.migrator import verify

    error = _permission_stop("recheck", "unverified", "changes_confirmed")
    config = _make_config(tmp_path, validate_after=True)
    events: list[MigrationEvent] = []

    async def channel_phase(cfg, state, exports, emit):
        state.stoat_server_id = valid_stoat_id(8108)

    report = Mock()
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", AsyncMock())
    monkeypatch.setattr(engine_module, "generate_report", report)
    monkeypatch.setattr(verify, "run_check", AsyncMock(side_effect=error))
    with pytest.raises(type(error)) as caught:
        await run_migration(
            config,
            events.append,
            phase_overrides={**_NOOP_OVERRIDES, "channels": channel_phase},
        )
    assert caught.value is error
    assert load_state(tmp_path).completed_at == ""
    assert any(
        event.phase == "validate_migration" and event.detail == {"permissions": error.outcome}
        for event in events
    )
    report.assert_not_called()


@pytest.mark.usefixtures("repair_permission_unit_boundary")
async def test_permission_stop_escapes_repair_convergence_warning_catch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from discord_ferry.migrator import verify

    error = _permission_stop("application", "write_rejected", "changes_confirmed")
    config = _make_repair_config(tmp_path)
    state = MigrationState(stoat_server_id=valid_stoat_id(8109))
    events: list[MigrationEvent] = []
    monkeypatch.setattr(verify, "run_check", AsyncMock(return_value=CheckReport()))
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", AsyncMock())
    monkeypatch.setattr(engine_module, "api_fetch_server", AsyncMock(side_effect=error))
    outcome = await run_repair(config, state, [], events.append)
    assert outcome.permissions is error.outcome
    assert load_state(config.output_dir).stoat_server_id == state.stoat_server_id
    assert any(event.detail == {"permissions": error.outcome} for event in events)
    assert not any(event.status == "completed" for event in events)


@pytest.mark.parametrize("kind", ["category", "emoji", "emoji_resume"])
async def test_explicit_channel_repair_keeps_non_permission_effects_on_later_stop(
    tmp_path, monkeypatch, kind
):
    from discord_ferry.parser.models import DCEReaction

    config, exports, state, server, channel = _explicit_channel_repair_case(tmp_path)
    channel["role_permissions"][state.role_map["112"]] = {"a": 0, "d": 1 << 27}
    entity_id = valid_stoat_id(29108)
    state.category_map["777"] = entity_id
    state.category_names["777"] = "category"
    report = CheckReport()
    if kind != "emoji_resume":
        report.add(
            name=f"{kind}:777",
            status="fail",
            kind=f"{kind}_missing",
            detail="missing",
            discord_id="777",
            stoat_id=entity_id,
        )
    if kind != "category":
        state.emoji_map["777"] = entity_id
        (tmp_path / "synthetic.png").write_bytes(b"synthetic")
        exports[0].messages = [
            DCEMessage(
                id="101",
                type="Default",
                timestamp="2026-10-20T00:00:00Z",
                content="<:synthetic:777>",
                author=DCEAuthor(id="114", name="Synthetic"),
                reactions=[
                    DCEReaction(
                        emoji=DCEEmoji(id="777", name="synthetic", image_url="synthetic.png"),
                        count=1,
                    )
                ],
            )
        ]
    monkeypatch.setattr("discord_ferry.migrator.verify.run_check", AsyncMock(return_value=report))
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", AsyncMock())
    monkeypatch.setattr(
        engine_module,
        "upload_and_create_emoji",
        AsyncMock(return_value=(valid_stoat_id(29109), "synthetic")),
    )
    if kind == "emoji_resume":
        new_id = valid_stoat_id(29109)
        state.emoji_map["777"] = new_id
        state.pending_emoji_rewrites["777"] = {"old": entity_id, "new": new_id}
        state.message_map["101"] = valid_stoat_id(29110)
        monkeypatch.setattr(engine_module, "api_edit_message", AsyncMock(return_value={}))
    else:
        monkeypatch.setattr(
            engine_module, "_rewrite_emoji_references", AsyncMock(return_value=(0, 0, 0))
        )

    async def stop(*args, **kwargs):
        raise state.permission_runtime.stop("readback_mismatch", stage="recheck")

    monkeypatch.setattr(engine_module, "_repair_duplicate_forum_indexes", stop)
    with aioresponses() as remote:
        _register_explicit_repair_reads(remote, config, server, channel)
        remote.patch(f"{config.stoat_url}/servers/{server['_id']}", payload={})
        outcome = await run_repair(config, state, exports, lambda event: None)
    assert outcome.permissions.reason == "readback_mismatch"
    assert outcome.permissions.effects == "changes_confirmed"
    assert outcome.recreated_categories if kind == "category" else outcome.recreated_emoji


@pytest.mark.parametrize("nested", [False, True])
async def test_recovery_retry_requires_operation_before_limits_or_content(
    tmp_path, monkeypatch, nested
):
    from discord_ferry.errors import PermissionSafetyError

    config = _make_retry_config(tmp_path)
    export = _export_for(R_D_CHANNEL)
    export.messages = [_dce_msg("101")]
    state = MigrationState(
        channel_map={R_D_CHANNEL: R_S_CHANNEL},
        failed_messages=[
            FailedMessage(discord_msg_id="101", stoat_channel_id=R_S_CHANNEL, error="old")
        ],
    )
    limits = AsyncMock()
    processor = AsyncMock(return_value=True)
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", limits)
    monkeypatch.setattr(engine_module, "_process_message", processor)
    events = []
    with pytest.raises(PermissionSafetyError):
        await run_retry_failed(
            config,
            state,
            [export],
            events.append,
            _delivery_outcomes=messages_module.DeliveryOutcomes() if nested else None,
        )
    limits.assert_not_awaited()
    processor.assert_not_awaited()
    assert len(state.failed_messages) == 1
    assert not any(event.status == "completed" for event in events)


async def test_recovery_empty_retry_drops_stale_authority_without_preflight(tmp_path, monkeypatch):
    from discord_ferry.core.permissions import PermissionRuntime

    config = _make_retry_config(tmp_path)
    state = MigrationState(permission_runtime=PermissionRuntime())
    prepare = AsyncMock()
    monkeypatch.setattr(engine_module, "_prepare_permission_operation", prepare)
    await run_retry_failed(config, state, [], lambda event: None)
    assert state.permission_runtime is None
    prepare.assert_not_awaited()


async def test_recovery_retry_dry_run_preserves_queue_without_requests(tmp_path, monkeypatch):
    config = _make_retry_config(tmp_path, dry_run=True)
    state = MigrationState(
        failed_messages=[
            FailedMessage(discord_msg_id="101", stoat_channel_id=R_S_CHANNEL, error="old")
        ]
    )
    prepare, process = AsyncMock(), AsyncMock()
    monkeypatch.setattr(engine_module, "_prepare_permission_operation", prepare)
    monkeypatch.setattr(engine_module, "_process_message", process)
    events = []
    with aioresponses() as remote:
        await run_retry_failed(config, state, [], events.append)
        assert not remote.requests
    prepare.assert_not_awaited()
    process.assert_not_awaited()
    assert len(state.failed_messages) == 1 and state.permission_runtime is None
    assert any("[DRY RUN]" in event.message for event in events)


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("changed", [False, True])
async def test_recovery_retry_actual_preflight_and_batch_proof_before_each_send(
    tmp_path, monkeypatch, nested, changed
):
    from discord_ferry.errors import PermissionSafetyError

    config, exports, state, server, channel = _explicit_channel_repair_case(tmp_path)
    role = state.role_map["112"]
    server["roles"][role]["permissions"] = {"a": server["default_permissions"], "d": 0}
    channel["role_permissions"] = {}
    exports[0].messages = [
        DCEMessage(
            id=mid,
            type="Default",
            timestamp="2026-10-20T00:00:00Z",
            content="synthetic",
            author=DCEAuthor(id="114", name="Synthetic"),
        )
        for mid in ("101", "102")
    ]
    state.failed_messages = [
        FailedMessage(discord_msg_id=mid, stoat_channel_id=channel["_id"], error="old")
        for mid in ("101", "102")
    ]
    from discord_ferry.migrator.verify import verify_permission_channel

    # Arrange an earlier real rejection only after actual preflight/readback.
    # This creates retry receipts, never permission readiness by assignment.
    with aioresponses() as setup_remote:
        _register_explicit_repair_reads(setup_remote, config, server, channel)
        async with aiohttp.ClientSession() as setup_session:
            state.permission_runtime = await engine_module._prepare_permission_operation(
                config, state, exports, setup_session, mode="repair"
            )
            await verify_permission_channel(setup_session, config, state, channel["_id"])
    await seed_rejected_messages(config, state, exports)
    state.permission_runtime = None
    limits = AsyncMock()
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", limits)
    reads, sends = [], []

    def read_channel(url, **kwargs):
        reads.append("read")
        value = channel
        if changed and len(reads) > 1:
            value = {**channel, "default_permissions": {"a": 0, "d": 1 << 20}}
        return CallbackResult(status=200, payload=value)

    def send(url, **kwargs):
        state.permission_runtime.require(channel["_id"])
        sends.append(kwargs["json"])
        return CallbackResult(status=200, payload={"_id": valid_stoat_id(29310 + len(sends))})

    events = []
    async with aiohttp.ClientSession() as session:
        config.session = session
        with aioresponses() as remote:
            remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
            remote.get(f"{config.stoat_url}/servers/{server['_id']}", payload=server, repeat=True)
            remote.get(
                f"{config.stoat_url}/channels/{channel['_id']}", callback=read_channel, repeat=True
            )
            remote.get(
                f"{config.stoat_url}/servers/{server['_id']}?include_channels=true",
                payload={**server, "channels": [channel]},
                repeat=True,
            )
            remote.post(
                f"{config.stoat_url}/channels/{channel['_id']}/messages", callback=send, repeat=True
            )
            operation = None
            if nested:
                operation = await engine_module._prepare_permission_operation(
                    config, state, exports, session, mode="repair"
                )
                state.permission_runtime = operation
                prepare = AsyncMock(side_effect=AssertionError("Nested retry must share repair"))
                monkeypatch.setattr(engine_module, "_prepare_permission_operation", prepare)
            kwargs = {"_delivery_outcomes": messages_module.DeliveryOutcomes()} if nested else {}
            if changed:
                with pytest.raises(PermissionSafetyError) as caught:
                    await run_retry_failed(config, state, exports, events.append, **kwargs)
                assert caught.value.outcome.reason == "readback_mismatch"
                assert len(state.failed_messages) == 2 and not sends
                assert not any(event.status == "completed" for event in events)
            else:
                await run_retry_failed(config, state, exports, events.append, **kwargs)
                assert len(sends) == 2 and not state.failed_messages
                assert state.permission_runtime.outcome.verified
            assert config.session is session and not session.closed
            if nested:
                assert state.permission_runtime is operation
                prepare.assert_not_awaited()
    assert len(reads) == 2


@pytest.mark.parametrize("failure", ["transport", "permission", "cancel"])
async def test_recovery_retry_restores_borrowed_session_on_every_exit(
    tmp_path, monkeypatch, failure
):
    original, borrowed = AsyncMock(), AsyncMock()
    config = _make_retry_config(tmp_path, session=original)
    error = (
        _permission_stop("preflight", "unverified", "none_confirmed")
        if failure == "permission"
        else asyncio.CancelledError()
        if failure == "cancel"
        else RuntimeError("transport")
    )

    async def interrupted(*args, **kwargs):
        config.session = borrowed
        raise error

    monkeypatch.setattr(engine_module, "_run_retry_failed", interrupted)
    with pytest.raises(type(error)):
        await run_retry_failed(config, MigrationState(), [], lambda event: None)
    assert config.session is original
    original.close.assert_not_awaited()
    borrowed.close.assert_not_awaited()


async def test_recovery_backfill_wrapper_refuses_without_source_before_writer(
    tmp_path, monkeypatch
):
    from discord_ferry.errors import PermissionSafetyError

    write = AsyncMock()
    monkeypatch.setattr(engine_module, "_run_role_backfill_structure", write, raising=False)
    operation = getattr(engine_module, "run_permission_role_backfill", None)
    assert callable(operation), "Standalone backfill needs the shared engine preflight boundary"
    with pytest.raises(PermissionSafetyError):
        await operation(_make_retry_config(tmp_path), MigrationState(), [], lambda event: None)
    write.assert_not_awaited()


def _recovery_backfill_case(tmp_path):
    config, exports, meta = _permission_preflight_case(
        tmp_path,
        everyone=(1 << 10) | (1 << 11),
        ordinary=(("112", 0, 1), ("113", 0, 2)),
    )
    server_id, native, first, second, channel_id = (valid_stoat_id(n) for n in range(29300, 29305))
    state = MigrationState(
        stoat_server_id=server_id,
        role_map={"112": first, "113": second},
        channel_map={"222": channel_id},
    )
    server = {
        "_id": server_id,
        "channels": [channel_id],
        "default_permissions": meta.server_default_permissions,
        "roles": {
            role: {"_id": role, "rank": rank, "permissions": {"a": 1 << 12, "d": 0}}
            for rank, role in enumerate((native, first, second))
        },
    }
    channel = {
        "_id": channel_id,
        "server": server_id,
        "channel_type": "TextChannel",
        "default_permissions": {"a": 0, "d": 0},
        "role_permissions": {},
    }
    return config, exports, state, server, channel


async def test_recovery_backfill_preflight_projects_existing_order_without_grant_changes(tmp_path):
    from discord_ferry.core.permissions import PermissionCell

    config, exports, state, server, channel = _recovery_backfill_case(tmp_path)
    first, second = state.role_map["112"], state.role_map["113"]
    native = next(role for role in server["roles"] if role not in state.role_map.values())
    with aioresponses() as remote:
        _register_explicit_repair_reads(remote, config, server, channel)
        async with aiohttp.ClientSession() as session:
            runtime = await engine_module._prepare_permission_operation(
                config, state, exports, session, mode="backfill"
            )
        assert all(method == "GET" for method, _ in remote.requests)
    layout = runtime.plan.target_layout
    assert {role.source_id: role.rank for role in layout.planned_role_updates} == {
        "112": 2,
        "113": 1,
    }
    assert all(
        role.permissions == PermissionCell(1 << 12, 0) for role in layout.planned_role_updates
    )
    assert layout.planned_role_facts == () and layout.planned_server_default is None
    assert {role.id: role.rank for role in layout.roles} == {native: 0, first: 1, second: 2}
    assert state.role_map == {"112": first, "113": second}


async def test_recovery_backfill_never_proposes_unowned_role_creation(tmp_path):
    from discord_ferry.errors import PermissionSafetyError

    config, exports, state, server, channel = _recovery_backfill_case(tmp_path)
    state.role_map.pop("113")
    with aioresponses() as remote:
        _register_explicit_repair_reads(remote, config, server, channel)
        async with aiohttp.ClientSession() as session:
            with pytest.raises(PermissionSafetyError) as caught:
                await engine_module._prepare_permission_operation(
                    config, state, exports, session, mode="backfill"
                )
        assert all(method == "GET" for method, _ in remote.requests)
    assert caught.value.outcome.reason == "unverified"
    assert caught.value.outcome.effects == "none_confirmed"


@pytest.mark.parametrize("failure", [None, "rejected", "stale"])
async def test_recovery_backfill_actual_order_writer_and_fresh_readback(tmp_path, failure):
    from copy import deepcopy

    from discord_ferry.errors import PermissionSafetyError

    config, exports, state, server, channel = _recovery_backfill_case(tmp_path)
    native = next(role for role in server["roles"] if role not in state.role_map.values())
    expected = [native, state.role_map["113"], state.role_map["112"]]
    writes = []

    def order(url, **kwargs):
        writes.append(kwargs["json"])
        assert kwargs["json"] == {"ranks": expected}
        assert not state.permission_runtime.ready
        if failure == "rejected":
            return CallbackResult(status=403, payload={"type": "MissingPermission"})
        if failure != "stale":
            for rank, role in enumerate(expected):
                server["roles"][role]["rank"] = rank
        return CallbackResult(status=200, payload={})

    events = []
    async with aiohttp.ClientSession() as session:
        config.session = session
        with aioresponses() as remote:
            remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
            remote.get(
                f"{config.stoat_url}/servers/{server['_id']}",
                callback=lambda url, **kwargs: CallbackResult(payload=deepcopy(server)),
                repeat=True,
            )
            remote.get(
                f"{config.stoat_url}/channels/{channel['_id']}", payload=channel, repeat=True
            )
            remote.patch(f"{config.stoat_url}/servers/{server['_id']}/roles/ranks", callback=order)
            if failure:
                with pytest.raises(PermissionSafetyError) as caught:
                    await engine_module.run_permission_role_backfill(
                        config, state, exports, events.append
                    )
                assert caught.value.outcome.reason == (
                    "write_uncertain" if failure == "rejected" else "readback_mismatch"
                )
                assert not state.permission_runtime.ready
            else:
                await engine_module.run_permission_role_backfill(
                    config, state, exports, events.append
                )
                assert state.permission_runtime.outcome.verified
            assert config.session is session and not session.closed
            assert all(
                method == "GET" or url.path.endswith("/roles/ranks")
                for method, url in remote.requests
            )
    assert writes == [{"ranks": expected}]
    assert server["roles"][native]["rank"] == 0
    assert all(role["permissions"] == {"a": 1 << 12, "d": 0} for role in server["roles"].values())


async def test_recovery_backfill_unsupported_scope_makes_zero_writes(tmp_path):
    from discord_ferry.errors import PermissionSafetyError

    config, exports, meta = _permission_preflight_case(tmp_path, unsupported_source="222")
    server_id, role_id, channel_id = (valid_stoat_id(n) for n in range(29340, 29343))
    state = MigrationState(
        stoat_server_id=server_id, role_map={"112": role_id}, channel_map={"222": channel_id}
    )
    server = {
        "_id": server_id,
        "channels": [channel_id],
        "default_permissions": 0,
        "roles": {
            role_id: {
                "_id": role_id,
                "rank": 0,
                "permissions": {"a": meta.role_permissions["112"].allow, "d": 0},
            }
        },
    }
    channel = {
        "_id": channel_id,
        "server": server_id,
        "channel_type": "TextChannel",
        "default_permissions": {"a": 0, "d": 0},
        "role_permissions": {},
    }
    with aioresponses() as remote:
        _register_explicit_repair_reads(remote, config, server, channel)
        with pytest.raises(PermissionSafetyError) as caught:
            await engine_module.run_permission_role_backfill(
                config, state, exports, lambda event: None
            )
        assert all(method == "GET" for method, _ in remote.requests)
    assert caught.value.outcome.reason == "unsupported"


async def test_recovery_backfill_dry_run_needs_no_target_authority(tmp_path):
    config = _make_retry_config(tmp_path, dry_run=True)
    state = MigrationState()
    events = []
    with aioresponses() as remote:
        await engine_module.run_permission_role_backfill(config, state, [], events.append)
        assert not remote.requests
    assert state.permission_runtime is None
    assert any("[DRY RUN]" in event.message for event in events)


def _forum_lifecycle_recreation_case(tmp_path, *, needs_overwrite=False):
    from tests.test_delivery import permission_dispatch_context

    config, state, exports, server, channels = permission_dispatch_context(
        tmp_path, forum=True, source_ids=("333",) if needs_overwrite else ("222", "333")
    )
    if needs_overwrite:
        _, exports, meta = _permission_preflight_case(
            tmp_path, everyone=(1 << 10) | (1 << 11), forum=True, mixed=True, source_ids=("333",)
        )
        server["default_permissions"] = meta.server_default_permissions
        channels[state.channel_map["333"]]["role_permissions"] = {
            state.role_map["112"]: {"a": 0, "d": 1 << 20}
        }
    group = "forum-Ideas & help"
    source = "forum-index-" + group
    old = state.channel_map[source]
    category = valid_stoat_id(29420)
    state.created_channel_names[source] = "forum-index"
    state.category_map[group] = category
    server["channels"].remove(old)
    channels.pop(old)
    server["categories"] = [
        {"id": category, "title": "Ideas & help", "channels": list(server["channels"])}
    ]
    return config, state, exports, server, channels, source, old


def _register_forum_lifecycle_recreation_reads(remote, config, state, server, channels):
    from copy import deepcopy

    from tests.test_delivery import register_permission_dispatch_reads

    register_permission_dispatch_reads(remote, config, state, server, channels)
    remote.get(
        f"{config.stoat_url}/servers/{state.stoat_server_id}?include_channels=true",
        callback=lambda url, **kwargs: CallbackResult(
            payload={
                **deepcopy(server),
                "channels": [deepcopy(channels[target]) for target in server["channels"]],
            }
        ),
        repeat=True,
    )


async def test_forum_lifecycle_recreation_preflight_keeps_confirmed_absence_separate(tmp_path):
    config, state, exports, server, channels, source, old = _forum_lifecycle_recreation_case(
        tmp_path
    )
    with aioresponses() as remote:
        _register_forum_lifecycle_recreation_reads(remote, config, state, server, channels)
        async with aiohttp.ClientSession() as session:
            runtime = await engine_module._prepare_permission_operation(
                config, state, exports, session, mode="repair"
            )
        assert all(method == "GET" for method, _ in remote.requests)
    assert dict(runtime.plan.target_layout.planned_channels)[source] is None
    assert old not in {channel.id for channel in runtime.plan.target_layout.channels}
    assert next(
        channel for channel in runtime.plan.channels if channel.source_key == source
    ).source_ids == frozenset({"222", "333"})
    assert state.channel_map[source] == old and not runtime.ready


@pytest.mark.parametrize("failure", [None, "reject", "readback"])
@pytest.mark.parametrize("public", [False, True])
async def test_forum_lifecycle_recreation_saves_binds_and_proves_before_content(
    tmp_path, monkeypatch, failure, public
):
    from copy import deepcopy

    from discord_ferry.errors import PermissionSafetyError

    config, state, exports, server, channels, source, old = _forum_lifecycle_recreation_case(
        tmp_path, needs_overwrite=True
    )
    group = source.removeprefix("forum-index-")
    new, message = valid_stoat_id(29410), valid_stoat_id(29411)
    state.forum_index_message_ids[group] = valid_stoat_id(29412)
    result = CheckResult(
        name="channel:" + source,
        status="fail",
        detail="missing",
        kind="channel_missing",
        discord_id=source,
        stoat_id=old,
    )
    if public:
        report = CheckReport()
        report.results.append(result)
        monkeypatch.setattr(
            "discord_ferry.migrator.verify.run_check", AsyncMock(return_value=report)
        )
        monkeypatch.setattr(engine_module, "_initialize_upload_limits", AsyncMock())
        monkeypatch.setattr(engine_module, "_repair_duplicate_forum_indexes", AsyncMock())
    permissions, content, attachments = [], [], []

    def create(url, **kwargs):
        server["channels"].append(new)
        channels[new] = {
            "_id": new,
            "server": server["_id"],
            "name": "forum-index",
            "channel_type": "TextChannel",
            "default_permissions": {"a": 0, "d": 0},
            "role_permissions": {},
        }
        return CallbackResult(status=200, payload={"_id": new, "name": "forum-index"})

    def permission(url, **kwargs):
        assert load_state(config.output_dir).channel_map[source] == new
        assert state.permission_runtime.channel_plan(new).source_key == source
        permissions.append(str(url))
        if failure == "reject":
            return CallbackResult(status=403, payload={"type": "MissingPermission"})
        if failure != "readback":
            value = kwargs["json"]["permissions"]
            cell = {"a": value["allow"], "d": value["deny"]}
            target = url.path.rsplit("/", 1)[-1]
            if target == "default":
                channels[new]["default_permissions"] = cell
            else:
                channels[new]["role_permissions"][target] = cell
        return CallbackResult(status=200, payload={})

    def attach(url, **kwargs):
        attachments.append(new in state.permission_runtime.ready)
        server["categories"] = deepcopy(kwargs["json"]["categories"])
        return CallbackResult(status=200, payload={})

    def send(url, **kwargs):
        content.append(new in state.permission_runtime.ready)
        return CallbackResult(status=200, payload={"_id": message})

    with aioresponses() as remote:
        _register_forum_lifecycle_recreation_reads(remote, config, state, server, channels)
        remote.post(f"{config.stoat_url}/servers/{server['_id']}/channels", callback=create)
        remote.get(
            f"{config.stoat_url}/channels/{new}",
            callback=lambda url, **kw: CallbackResult(payload=deepcopy(channels[new])),
            repeat=True,
        )
        remote.put(f"{config.stoat_url}/channels/{new}/permissions/default", callback=permission)
        remote.put(
            f"{config.stoat_url}/channels/{new}/permissions/{state.role_map['112']}",
            callback=permission,
        )
        remote.patch(f"{config.stoat_url}/servers/{server['_id']}", callback=attach)
        remote.post(f"{config.stoat_url}/channels/{new}/messages", callback=send)
        remote.post(f"{config.stoat_url}/channels/{new}/messages/{message}/pin", payload={})
        async with aiohttp.ClientSession() as session:
            categories = deepcopy(server["categories"])
            if public:
                events = []
                outcome = await run_repair(config, state, exports, events.append, session=session)
                assert len(outcome.recreated_channels) == 1
                assert outcome.recreated_channels[0]["stoat_id"] == new
                if failure:
                    assert outcome.permissions.reason == (
                        "write_uncertain" if failure == "reject" else "readback_mismatch"
                    )
                    assert not content and not attachments
                    assert not any(event.status == "completed" for event in events)
                else:
                    assert outcome.permissions.verified
                    assert content == attachments == [True]
                    assert state.forum_index_message_ids[group] == message
            else:
                state.permission_runtime = await engine_module._prepare_permission_operation(
                    config, state, exports, session, mode="repair"
                )
            if failure and not public:
                with pytest.raises(PermissionSafetyError) as caught:
                    await engine_module._recreate_forum_index(
                        session, config, state, result, set(), categories, lambda event: None
                    )
                assert caught.value.outcome.reason == (
                    "write_uncertain" if failure == "reject" else "readback_mismatch"
                )
                assert not content and not attachments
            elif not public:
                assert await engine_module._recreate_forum_index(
                    session, config, state, result, set(), categories, lambda event: None
                )
                assert content == attachments == [True]
                assert state.forum_index_message_ids[group] == message
                assert categories[0]["channels"][0] == new
    assert permissions and state.channel_map[source] == new
    assert load_state(config.output_dir).channel_map[source] == new


async def test_forum_lifecycle_mixed_recreated_index_scope_stops_before_writes(tmp_path):
    from discord_ferry.errors import PermissionSafetyError

    config, state, _, server, channels, source, old = _forum_lifecycle_recreation_case(tmp_path)
    _, exports, meta = _permission_preflight_case(
        tmp_path,
        everyone=(1 << 10) | (1 << 11),
        forum=True,
        mixed=True,
    )
    server["default_permissions"] = meta.server_default_permissions
    channels[state.channel_map["333"]]["role_permissions"] = {
        state.role_map["112"]: {"a": 0, "d": 1 << 20}
    }
    with aioresponses() as remote:
        _register_forum_lifecycle_recreation_reads(remote, config, state, server, channels)
        async with aiohttp.ClientSession() as session:
            with pytest.raises(PermissionSafetyError) as caught:
                await engine_module._prepare_permission_operation(
                    config, state, exports, session, mode="repair"
                )
        assert all(method == "GET" for method, _ in remote.requests)
    assert caught.value.outcome.reason == "unsupported"
    assert state.channel_map[source] == old


async def test_forum_lifecycle_read_only_recovery_does_not_install_authority(tmp_path, monkeypatch):
    state = MigrationState()
    edit = AsyncMock()
    monkeypatch.setattr(engine_module, "api_search_pinned_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(engine_module, "api_edit_message", edit)
    async with aiohttp.ClientSession() as session:
        result = await engine_module._recover_forum_index_id(
            session,
            _make_repair_config(tmp_path),
            valid_stoat_id(29430),
            "empty",
            "synthetic",
            state=state,
        )
    assert result == "" and state.permission_runtime is None
    edit.assert_not_awaited()


async def test_forum_lifecycle_recreation_refuses_a_carried_index_before_create(tmp_path):
    from discord_ferry.errors import PermissionSafetyError
    from tests.test_delivery import permission_dispatch_context, register_permission_dispatch_reads

    config, state, exports, server, channels = permission_dispatch_context(
        tmp_path, forum=True, source_ids=("222",)
    )
    group = "forum-Ideas & help"
    source = "forum-index-" + group
    target, category = state.channel_map[source], valid_stoat_id(29431)
    state.category_map[group] = category
    state.created_channel_names[source] = "index"
    categories = [{"id": category, "title": "Ideas & help", "channels": [target]}]
    server["categories"] = categories
    result = CheckResult(
        name="index",
        status="fail",
        kind="channel_missing",
        detail="stale classification",
        discord_id=source,
        stoat_id=target,
    )
    with aioresponses() as remote:
        register_permission_dispatch_reads(remote, config, state, server, channels)
        async with aiohttp.ClientSession() as session:
            state.permission_runtime = await engine_module._prepare_permission_operation(
                config, state, exports, session, mode="migration"
            )
            with pytest.raises(PermissionSafetyError) as caught:
                await engine_module._recreate_forum_index(
                    session, config, state, result, set(), categories, lambda event: None
                )
        assert all(method == "GET" for method, _ in remote.requests)
    assert caught.value.outcome.effects == "none_confirmed"
    assert state.channel_map[source] == target


@pytest.mark.parametrize("result", ["ack", "rejected", "stopped", "dry_run"])
async def test_forum_lifecycle_cleanup_retains_actual_destination_effects(tmp_path, result):
    from discord_ferry.errors import PermissionSafetyError
    from tests.test_delivery import permission_dispatch_context, register_permission_dispatch_reads

    config, state, exports, server, channels = permission_dispatch_context(
        tmp_path, forum=True, source_ids=("222",)
    )
    config = dataclasses.replace(config, dry_run=result == "dry_run")
    group = "forum-Ideas & help"
    target = state.channel_map["forum-index-" + group]
    kept, duplicate, author = (valid_stoat_id(number) for number in (29440, 29441, 29442))
    state.forum_index_message_ids[group] = kept
    pinned = [
        {
            "_id": identity,
            "author": author,
            "masquerade": {"name": "Discord Ferry"},
            "content": "**Forum: Ideas & help** synthetic",
        }
        for identity in (kept, duplicate)
    ]
    outcome = RepairOutcome()
    with aioresponses() as remote:
        register_permission_dispatch_reads(remote, config, state, server, channels)
        remote.get(f"{config.stoat_url}/users/@me", payload={"_id": author})
        remote.post(f"{config.stoat_url}/channels/{target}/search", payload=pinned)
        remote.delete(
            f"{config.stoat_url}/channels/{target}/messages/{duplicate}",
            status=403 if result == "rejected" else 204,
        )
        async with aiohttp.ClientSession() as session:
            state.permission_runtime = await engine_module._prepare_permission_operation(
                config, state, exports, session, mode="migration"
            )
            if result == "stopped":
                original = state.permission_runtime.stop("readback_mismatch", stage="recheck")
                with pytest.raises(PermissionSafetyError) as caught:
                    await engine_module._remove_duplicate_forum_indexes(
                        session, config, state, outcome, lambda event: None
                    )
                assert caught.value is original
            else:
                await engine_module._remove_duplicate_forum_indexes(
                    session, config, state, outcome, lambda event: None
                )
        assert sum(method == "DELETE" for method, _ in remote.requests) == int(
            result in {"ack", "rejected"}
        )
    if result == "ack":
        assert outcome.removed_duplicate_indexes[0]["removed"] is True
    elif result == "dry_run":
        assert outcome.removed_duplicate_indexes[0]["removed"] is False
    else:
        assert not outcome.removed_duplicate_indexes
    stopped = state.permission_runtime.stop("readback_mismatch", stage="recheck")
    assert (
        stopped.outcome.effects
        == {
            "ack": "changes_confirmed",
            "rejected": "changes_possible",
            "stopped": "none_confirmed",
            "dry_run": "none_confirmed",
        }[result]
    )


@pytest.mark.parametrize("operation", ["rebuild", "recover"])
async def test_forum_lifecycle_missing_authority_never_edits(tmp_path, monkeypatch, operation):
    from discord_ferry.errors import PermissionSafetyError

    config = _make_repair_config(tmp_path)
    index, message = valid_stoat_id(29400), valid_stoat_id(29401)
    state = MigrationState(
        channel_map={"forum-index-forum-example": index},
        forum_channel_members={"forum-example": ["222"]},
        forum_index_message_ids={"forum-example": message},
    )
    edit = AsyncMock(return_value={})
    monkeypatch.setattr(engine_module, "api_edit_message", edit)
    monkeypatch.setattr(
        engine_module,
        "api_search_pinned_messages",
        AsyncMock(return_value=[{"_id": message, "content": "**Forum: example** old"}]),
    )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(PermissionSafetyError):
            if operation == "rebuild":
                await engine_module._rebuild_one_forum_index(
                    session, config, state, "forum-example", lambda event: None
                )
            else:
                await engine_module._recover_forum_index_id(
                    session, config, index, "example", "synthetic", state=state
                )
    edit.assert_not_awaited()


@pytest.mark.parametrize("operation", ["existing", "recovered"])
@pytest.mark.parametrize("changed", [False, True])
async def test_forum_lifecycle_batch_readback_precedes_direct_edits(tmp_path, operation, changed):
    from discord_ferry.errors import PermissionSafetyError
    from tests.test_delivery import permission_dispatch_context, register_permission_dispatch_reads

    config, state, exports, server, channels = permission_dispatch_context(
        tmp_path, forum=True, source_ids=("222", "333")
    )
    group = "forum-Ideas & help"
    index = state.channel_map["forum-index-" + group]
    message = valid_stoat_id(29402)
    if operation == "existing":
        state.forum_index_message_ids[group] = message
    else:
        state.forum_index_present_unknown_id.add(group)
    edits = []

    def edit(url, **kwargs):
        edits.append(index in state.permission_runtime.ready)
        return CallbackResult(status=200, payload={})

    with aioresponses() as remote:
        register_permission_dispatch_reads(remote, config, state, server, channels)
        remote.patch(f"{config.stoat_url}/channels/{index}/messages/{message}", callback=edit)
        remote.post(
            f"{config.stoat_url}/channels/{index}/search",
            payload=[{"_id": message, "content": "**Forum: Ideas & help** old"}],
        )
        async with aiohttp.ClientSession() as session:
            state.permission_runtime = await engine_module._prepare_permission_operation(
                config, state, exports, session, mode="migration"
            )
            assert not state.permission_runtime.ready
            if changed:
                channels[index]["role_permissions"] = {
                    state.role_map["112"]: {"a": 0, "d": 1 << 20}
                }
                with pytest.raises(PermissionSafetyError) as caught:
                    await engine_module._rebuild_one_forum_index(
                        session, config, state, group, lambda event: None
                    )
                assert caught.value.outcome.reason == "readback_mismatch"
                assert not edits
            else:
                await engine_module._rebuild_one_forum_index(
                    session, config, state, group, lambda event: None
                )
                assert edits == [True]
                assert state.forum_index_message_ids[group] == message
                assert group not in state.forum_index_present_unknown_id
            assert not any(method == "PUT" for method, _ in remote.requests)


async def test_forum_lifecycle_invalidated_proof_stops_pin_after_acknowledgement(tmp_path):
    from discord_ferry.errors import PermissionSafetyError
    from discord_ferry.migrator.verify import verify_permission_channel
    from tests.test_delivery import permission_dispatch_context, register_permission_dispatch_reads

    config, state, exports, server, channels = permission_dispatch_context(
        tmp_path, forum=True, source_ids=("222",)
    )
    group = "forum-Ideas & help"
    index = state.channel_map["forum-index-" + group]
    message = valid_stoat_id(29403)
    posts, pins = [], []

    def send(url, **kwargs):
        posts.append(index in state.permission_runtime.ready)
        state.permission_runtime.invalidate_channel(index)
        return CallbackResult(status=200, payload={"_id": message})

    def pin(url, **kwargs):
        pins.append("pin")
        return CallbackResult(status=200, payload={})

    with aioresponses() as remote:
        register_permission_dispatch_reads(remote, config, state, server, channels)
        remote.post(f"{config.stoat_url}/channels/{index}/messages", callback=send)
        remote.post(f"{config.stoat_url}/channels/{index}/messages/{message}/pin", callback=pin)
        async with aiohttp.ClientSession() as session:
            state.permission_runtime = await engine_module._prepare_permission_operation(
                config, state, exports, session, mode="migration"
            )
            await verify_permission_channel(session, config, state, index)
            with pytest.raises(PermissionSafetyError) as caught:
                await engine_module._rebuild_one_forum_index(
                    session, config, state, group, lambda event: None
                )
    assert posts == [True] and not pins
    assert caught.value.outcome.effects == "changes_confirmed"
    assert state.forum_index_message_ids[group] == message


def _dependent_role_repair_case(tmp_path, *, role_count=1):
    config, exports, meta = _permission_preflight_case(
        tmp_path,
        everyone=(1 << 10) | (1 << 11),
        mixed=True,
        source_ids=("333",),
        ordinary=(("112", (1 << 10) | (1 << 11), 1), ("113", (1 << 10) | (1 << 11), 2))
        if role_count == 2
        else None,
    )
    config = dataclasses.replace(config, upload_delay=0, message_rate_limit=0)
    server_id, old_role, native_role, channel_id = (valid_stoat_id(n) for n in range(29200, 29204))
    state = MigrationState(
        stoat_server_id=server_id,
        role_map={"112": old_role},
        channel_map={"333": channel_id},
        created_role_names={"112": "ordinary"},
        created_channel_names={"333": "selected"},
        roles_finalized={"112"},
        channel_high_water={"333": "101"},
        message_map={"101": valid_stoat_id(29204)},
    )
    if role_count == 2:
        state.role_map["113"] = valid_stoat_id(29208)
        state.created_role_names["113"] = "second"
    server = {
        "_id": server_id,
        "channels": [channel_id],
        "default_permissions": meta.server_default_permissions,
        "roles": {native_role: {"_id": native_role, "rank": 0, "permissions": {"a": 0, "d": 0}}},
    }
    channel = {
        "_id": channel_id,
        "name": "selected",
        "channel_type": "TextChannel",
        "server": server_id,
        "default_permissions": {"a": 1 << 12, "d": 0},
        "role_permissions": {old_role: {"a": 0, "d": 1 << 20}, native_role: {"a": 1 << 12, "d": 0}},
    }
    exports[0].messages = [
        DCEMessage(
            id="101",
            type="Default",
            timestamp="2026-10-20T00:00:00Z",
            content="synthetic",
            author=DCEAuthor(id="114", name="Synthetic"),
        )
    ]
    return config, exports, state, server, channel


async def test_dependent_role_repair_preflight_keeps_actual_absence_separate(tmp_path):
    config, exports, state, server, channel = _dependent_role_repair_case(tmp_path)
    old_role = state.role_map["112"]
    with aioresponses() as remote:
        _register_explicit_repair_reads(remote, config, server, channel)
        async with aiohttp.ClientSession() as session:
            runtime = await engine_module._prepare_permission_operation(
                config, state, exports, session, mode="repair"
            )
        assert all(method == "GET" for method, _ in remote.requests)
    assert not runtime.ready and not runtime.outcome.verified
    layout = runtime.plan.target_layout
    assert dict(layout.planned_roles) == {"112": None}
    assert len(layout.planned_role_facts) == 1
    assert layout.planned_role_facts[0].source_id == "112"
    assert layout.planned_role_facts[0].rank == 1
    assert old_role not in {role.id for role in layout.roles}
    assert state.role_map == {"112": old_role}
    assert not layout.planned_role_updates


async def test_dependent_role_repair_requires_bound_authority(tmp_path):
    from discord_ferry.errors import PermissionSafetyError

    operation = getattr(engine_module, "_repair_dependent_channel_permissions", None)
    assert callable(operation), "Dependent role repair needs its existing-engine owner"
    with pytest.raises(PermissionSafetyError):
        await operation(AsyncMock(), _make_repair_config(tmp_path), MigrationState(), "112")


@pytest.mark.parametrize("failure", [None, "role_rejected", "role_readback", "channel_readback"])
@pytest.mark.parametrize("with_emoji", [False, True])
@pytest.mark.parametrize("role_count", [1, 2])
async def test_dependent_role_repair_rebinds_and_proves_before_content(
    tmp_path, monkeypatch, failure, with_emoji, role_count
):
    from discord_ferry.parser.models import DCEReaction

    config, exports, state, server, channel = _dependent_role_repair_case(
        tmp_path, role_count=role_count
    )
    old_role = state.role_map["112"]
    native_role = next(iter(server["roles"]))
    new_role = valid_stoat_id(29205)
    report = CheckReport()
    report.add(
        name="role:112",
        status="fail",
        kind="role_missing",
        detail="missing",
        discord_id="112",
        stoat_id=old_role,
    )
    report.add(
        name="channel:333",
        status="fail",
        kind="tail_absent",
        detail="missing",
        discord_id="333",
        stoat_id=channel["_id"],
    )
    if role_count == 2:
        report.add(
            name="role:113",
            status="fail",
            kind="role_missing",
            detail="missing",
            discord_id="113",
            stoat_id=state.role_map["113"],
        )
    monkeypatch.setattr("discord_ferry.migrator.verify.run_check", AsyncMock(return_value=report))
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", AsyncMock())
    monkeypatch.setattr(engine_module, "_repair_duplicate_forum_indexes", AsyncMock())
    scopes = _record_permission_writer_scope(monkeypatch)
    order = []
    if with_emoji:
        old_emoji, new_emoji = valid_stoat_id(29206), valid_stoat_id(29207)
        state.emoji_map["777"] = old_emoji
        (tmp_path / "role-repair-emoji.png").write_bytes(b"synthetic")
        exports[0].messages[0].content = "<@&112> <:synthetic:777>"
        report.add(
            name="emoji:777",
            status="fail",
            kind="emoji_missing",
            detail="missing",
            discord_id="777",
            stoat_id=old_emoji,
        )
        # The existing emoji collector accepts this export's inline image reference.
        exports[0].messages[0].reactions = [
            DCEReaction(
                emoji=DCEEmoji(id="777", name="synthetic", image_url="role-repair-emoji.png"),
                count=1,
            )
        ]
        monkeypatch.setattr(
            engine_module,
            "upload_and_create_emoji",
            AsyncMock(return_value=(new_emoji, "synthetic")),
        )

        async def emoji_edit(*args, **kwargs):
            state.permission_runtime.require(channel["_id"])
            assert old_role in kwargs["content"]
            assert new_role not in kwargs["content"]
            assert new_emoji in kwargs["content"]
            order.append("emoji_edit")
            return {}

        monkeypatch.setattr(engine_module, "api_edit_message", emoji_edit)

    def server_read(url, **kwargs):
        return CallbackResult(payload=server)

    def view_read(url, **kwargs):
        return CallbackResult(payload={**server, "channels": [channel]})

    def channel_read(url, **kwargs):
        return CallbackResult(payload=channel)

    def create_role(url, **kwargs):
        order.append("create_role")
        role_id = valid_stoat_id(29209) if kwargs["json"]["name"] == "second" else new_role
        server["roles"][role_id] = {
            "_id": role_id,
            "rank": len(server["roles"]),
            "permissions": {"a": 0, "d": 0},
        }
        return CallbackResult(payload={"id": role_id, "name": kwargs["json"]["name"]})

    def role_permissions(url, **kwargs):
        order.append("role_permissions")
        if failure == "role_rejected":
            return CallbackResult(status=403, payload={"type": "Forbidden"})
        if failure != "role_readback":
            pair = kwargs["json"]["permissions"]
            role_id = str(url).rsplit("/", 1)[1]
            server["roles"][role_id]["permissions"] = {"a": pair["allow"], "d": pair["deny"]}
        return CallbackResult(payload={})

    def channel_permissions(url, **kwargs):
        order.append("channel_permissions")
        if failure != "channel_readback":
            pair = kwargs["json"]["permissions"]
            cell = {"a": pair["allow"], "d": pair["deny"]}
            if str(url).endswith("/default"):
                channel["default_permissions"] = cell
            else:
                channel["role_permissions"][str(url).rsplit("/", 1)[1]] = cell
        return CallbackResult(payload={})

    async def content(**kwargs):
        state.permission_runtime.require(channel["_id"])
        assert state.role_map["112"] == new_role
        order.append("content")
        return True

    monkeypatch.setattr(engine_module, "_process_message", content)
    events = []
    with aioresponses() as remote:
        remote.get(f"{config.stoat_url}/", payload={"revolt": "0.15.7"}, repeat=True)
        remote.get(f"{config.stoat_url}/servers/{server['_id']}", callback=server_read, repeat=True)
        remote.get(
            f"{config.stoat_url}/servers/{server['_id']}?include_channels=true",
            callback=view_read,
            repeat=True,
        )
        remote.get(
            f"{config.stoat_url}/channels/{channel['_id']}", callback=channel_read, repeat=True
        )
        remote.post(
            f"{config.stoat_url}/servers/{server['_id']}/roles", callback=create_role, repeat=True
        )
        remote.patch(
            f"{config.stoat_url}/servers/{server['_id']}/roles/{new_role}", payload={}, repeat=True
        )
        remote.put(
            re.compile(
                f"{config.stoat_url}/servers/{server['_id']}/permissions/(?:{new_role}|{valid_stoat_id(29209)})"
            ),
            callback=role_permissions,
            repeat=True,
        )
        remote.patch(
            f"{config.stoat_url}/servers/{server['_id']}/roles/{valid_stoat_id(29209)}",
            payload={},
            repeat=True,
        )
        remote.put(
            re.compile(r".*/channels/.*/permissions/.*"), callback=channel_permissions, repeat=True
        )
        outcome = await run_repair(config, state, exports, events.append)
        assert not any(
            "/permissions/default" in str(url) and "/servers/" in str(url)
            for _, url in remote.requests
        )
        assert not any(str(url).endswith("/roles/ranks") for _, url in remote.requests)
    assert state.role_map["112"] == new_role
    assert outcome.recreated_roles[0]["stoat_id"] == new_role
    assert len(outcome.recreated_roles) == role_count
    if role_count == 2:
        assert state.role_map["113"] == valid_stoat_id(29209)
        assert order[:2] == ["create_role", "create_role"]
    assert outcome.permissions.verified is (failure is None)
    assert channel["role_permissions"][old_role] == {"a": 0, "d": 1 << 20}
    assert channel["role_permissions"][native_role] == {"a": 1 << 12, "d": 0}
    if failure is None:
        assert (
            order.index("create_role")
            < order.index("role_permissions")
            < order.index("channel_permissions")
            < order.index("content")
        )
        assert outcome.restored_tails
        if with_emoji:
            assert (
                order.index("channel_permissions")
                < order.index("emoji_edit")
                < order.index("content")
            )
            assert outcome.recreated_emoji[0]["messages_rewritten"] == 1
    else:
        assert "content" not in order
        assert "emoji_edit" not in order
        assert not any(event.status == "completed" for event in events)
        assert outcome.permissions.reason == (
            "write_uncertain" if failure == "role_rejected" else "readback_mismatch"
        )
    # These channels already exist and may hold messages.
    assert not any(scopes)
    assert scopes or failure in {"role_rejected", "role_readback"}


@pytest.mark.parametrize("entity", ["role", "channel"])
async def test_dependent_role_repair_requires_selected_owners_for_every_proposal(
    tmp_path, monkeypatch, entity
):
    if entity == "role":
        config, exports, state, server, channel = _dependent_role_repair_case(tmp_path)
    else:
        config, exports, state, server, channel = _explicit_channel_repair_case(
            tmp_path, missing=True
        )
    monkeypatch.setattr(
        "discord_ferry.migrator.verify.run_check", AsyncMock(return_value=CheckReport())
    )
    limits, cleanup = AsyncMock(), AsyncMock()
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", limits)
    monkeypatch.setattr(engine_module, "_repair_duplicate_forum_indexes", cleanup)
    with aioresponses() as remote:
        _register_explicit_repair_reads(
            remote, config, server, channel, missing=entity == "channel"
        )
        outcome = await run_repair(config, state, exports, lambda event: None)
        assert all(method == "GET" for method, _ in remote.requests)
    assert outcome.permissions.reason == "unverified"
    assert outcome.permissions.stage == "preflight"
    assert outcome.permissions.effects == "none_confirmed"
    limits.assert_not_awaited()
    cleanup.assert_not_awaited()


@pytest.mark.parametrize("mode", ["migration", "retry", "backfill"])
async def test_dependent_role_repair_does_not_allow_implicit_recreation(tmp_path, mode):
    from discord_ferry.errors import PermissionSafetyError

    config, exports, state, server, channel = _dependent_role_repair_case(tmp_path)
    with aioresponses() as remote:
        _register_explicit_repair_reads(remote, config, server, channel)
        async with aiohttp.ClientSession() as session:
            with pytest.raises(PermissionSafetyError) as caught:
                await engine_module._prepare_permission_operation(
                    config, state, exports, session, mode=mode
                )
        assert all(method == "GET" for method, _ in remote.requests)
    assert caught.value.outcome.effects == "none_confirmed"
    assert caught.value.outcome.reason == "unverified"


@pytest.mark.parametrize("change", ["missing_name", "capacity", "priority_collision"])
async def test_dependent_role_repair_refuses_unowned_or_impossible_creation(tmp_path, change):
    from discord_ferry.errors import PermissionSafetyError

    config, exports, state, server, channel = _dependent_role_repair_case(tmp_path)
    if change == "missing_name":
        state.created_role_names.clear()
    if change == "priority_collision":
        next(iter(server["roles"].values()))["rank"] = 1
    before = dataclasses.asdict(state)
    with aioresponses() as remote:
        if change == "capacity":
            remote.get(
                f"{config.stoat_url}/",
                payload={
                    "revolt": "0.15.7",
                    "features": {"limits": {"global": {"server_roles": 1}}},
                },
                repeat=True,
            )
        _register_explicit_repair_reads(remote, config, server, channel)
        async with aiohttp.ClientSession() as session:
            with pytest.raises(PermissionSafetyError) as caught:
                await engine_module._prepare_permission_operation(
                    config, state, exports, session, mode="repair"
                )
        assert all(method == "GET" for method, _ in remote.requests)
    assert caught.value.outcome.reason == "unverified"
    assert caught.value.outcome.effects == "none_confirmed"
    assert dataclasses.asdict(state) == before


async def test_dependent_role_repair_does_not_complete_a_declined_channel_proposal(
    tmp_path, monkeypatch
):
    config, exports, state, server, channel = _explicit_channel_repair_case(tmp_path, missing=True)
    report = CheckReport()
    report.add(
        name="channel:222",
        status="fail",
        kind="channel_missing",
        detail="missing",
        discord_id="222",
        stoat_id=channel["_id"],
    )
    monkeypatch.setattr("discord_ferry.migrator.verify.run_check", AsyncMock(return_value=report))
    monkeypatch.setattr(engine_module, "_initialize_upload_limits", AsyncMock())
    monkeypatch.setattr(engine_module, "_recreate_channel", AsyncMock(return_value=False))
    monkeypatch.setattr(engine_module, "_repair_duplicate_forum_indexes", AsyncMock())
    events = []
    with aioresponses() as remote:
        _register_explicit_repair_reads(remote, config, server, channel, missing=True)
        outcome = await run_repair(config, state, exports, events.append)
        assert all(method == "GET" for method, _ in remote.requests)
    assert not outcome.permissions.verified
    assert outcome.permissions.reason == "unverified"
    assert not any(event.status == "completed" for event in events)


# --- #1201: the migration lock never pushes the description past Stoat's cap ---

_LOCK_HOST = "h"  # marker "[FERRY_LOCK:<10 digits>:h]" is 25 chars; with the space, 26
_LOCK_FIT = 1024 - 26


@pytest.mark.parametrize("unit", ["a", "\N{CRAB}"])
async def test_lock_written_at_exact_cap(tmp_path: Path, unit: str) -> None:
    """SC-2.1, SC-2.3: the longest description that fits is locked at exactly 1024."""
    import aiohttp

    from discord_ferry.core.engine import _acquire_migration_lock

    config = _make_config(tmp_path, server_id="srv-001")
    with (
        patch("discord_ferry.core.engine.socket.gethostname", return_value=_LOCK_HOST),
        patch(
            "discord_ferry.core.engine.api_fetch_server",
            return_value={"description": unit * _LOCK_FIT},
        ),
        patch("discord_ferry.core.engine.api_edit_server") as mock_edit,
    ):
        async with aiohttp.ClientSession() as session:
            acquired = await _acquire_migration_lock(
                config, MigrationState(), session, lambda e: None
            )
    assert acquired is True
    assert len(mock_edit.call_args.kwargs["description"]) == 1024


@pytest.mark.parametrize("unit", ["a", "\N{CRAB}"])
async def test_lock_not_written_one_over_cap(tmp_path: Path, unit: str) -> None:
    """SC-2.2, SC-2.3: one character more writes nothing and names the limit."""
    import aiohttp

    from discord_ferry.core.engine import _acquire_migration_lock

    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, server_id="srv-001")
    with (
        patch("discord_ferry.core.engine.socket.gethostname", return_value=_LOCK_HOST),
        patch(
            "discord_ferry.core.engine.api_fetch_server",
            return_value={"description": unit * (_LOCK_FIT + 1)},
        ),
        patch("discord_ferry.core.engine.api_edit_server") as mock_edit,
    ):
        async with aiohttp.ClientSession() as session:
            acquired = await _acquire_migration_lock(
                config, MigrationState(), session, events.append
            )
    assert acquired is False
    mock_edit.assert_not_called()
    # The message names the limit and never echoes the owner's description text.
    assert any("1024" in e.message and unit * 20 not in e.message for e in events)


async def test_expired_marker_stripped_before_cap_check(tmp_path: Path) -> None:
    """SC-2.4: an expired marker does not count against the cap."""
    import aiohttp

    from discord_ferry.core.engine import _acquire_migration_lock

    old = "[FERRY_LOCK:1000000000:old-host]"
    config = _make_config(tmp_path, server_id="srv-001")
    with (
        patch("discord_ferry.core.engine.socket.gethostname", return_value=_LOCK_HOST),
        patch(
            "discord_ferry.core.engine.api_fetch_server",
            return_value={"description": "a" * _LOCK_FIT + " " + old},
        ),
        patch("discord_ferry.core.engine.api_edit_server") as mock_edit,
    ):
        async with aiohttp.ClientSession() as session:
            acquired = await _acquire_migration_lock(
                config, MigrationState(), session, lambda e: None
            )
    assert acquired is True
    assert len(mock_edit.call_args.kwargs["description"]) == 1024


# --- #983: a migration stops when it cannot take its server lock ---


def _lock_fail(exc_text: str = "boom") -> AsyncMock:
    return AsyncMock(side_effect=MigrationError(exc_text))


_LOCK_FAILURES = [
    pytest.param(_lock_fail(), AsyncMock(), "Could not fetch server for lock check", id="read"),
    pytest.param(
        AsyncMock(return_value={"description": "Hi"}),
        _lock_fail(),
        "Could not acquire migration lock",
        id="write",
    ),
    pytest.param(
        AsyncMock(return_value={"description": "a" * 1000}),
        AsyncMock(),
        "too long to add the migration lock",
        id="over-cap",
    ),
]


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
@pytest.mark.parametrize(("fetch", "edit", "cause"), _LOCK_FAILURES)
async def test_lock_failure_stops_migration(
    tmp_path: Path, fetch: AsyncMock, edit: AsyncMock, cause: str
) -> None:
    """SC-1.1 to SC-1.4, SC-2.2: stop before any phase, name the way out, no release."""
    ran: list[str] = []

    def _recorder(name: str) -> PhaseFunction:
        async def _phase(*_a: object, **_k: object) -> None:
            ran.append(name)

        return _phase

    overrides = {name: _recorder(name) for name in _NOOP_OVERRIDES}
    config = _make_config(tmp_path, server_id="srv-001", dry_run=False)
    with (
        patch("discord_ferry.core.engine.socket.gethostname", return_value="h"),
        patch("discord_ferry.core.engine.api_fetch_server", fetch),
        patch("discord_ferry.core.engine.api_edit_server", edit),
        patch("discord_ferry.core.engine._release_migration_lock") as release,
        pytest.raises(MigrationError, match=cause) as caught,
    ):
        await run_migration(config, lambda e: None, phase_overrides=overrides)
    assert "--force-unlock" in str(caught.value)
    assert "test-token" not in str(caught.value)
    assert ran == []
    release.assert_not_called()


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
@pytest.mark.parametrize(("fetch", "edit", "cause"), _LOCK_FAILURES)
async def test_lock_failure_with_force_unlock_continues(
    tmp_path: Path, fetch: AsyncMock, edit: AsyncMock, cause: str
) -> None:
    """SC-3.1: with the override each failure continues with exactly one warning."""
    config = _make_config(tmp_path, server_id="srv-001", dry_run=False, force_unlock=True)
    with (
        patch("discord_ferry.core.engine.socket.gethostname", return_value="h"),
        patch("discord_ferry.core.engine.api_fetch_server", fetch),
        patch("discord_ferry.core.engine.api_edit_server", edit),
    ):
        state = await run_migration(config, lambda e: None, phase_overrides=_NOOP_OVERRIDES)
    hits = [w for w in state.warnings if w.get("type") == "lock_unavailable"]
    assert len(hits) == 1
    assert hits[0]["phase"] == "connect"
    assert cause in hits[0]["message"]


def test_lock_unavailable_warning_is_not_duplicated_on_resume(tmp_path: Path) -> None:
    """#1676: a resumed forced run adds no second identical entry, but still warns on screen."""
    from discord_ferry.core.engine import _lock_unavailable

    config = _make_config(tmp_path, server_id="srv-001", dry_run=False, force_unlock=True)
    state = MigrationState()
    events: list[MigrationEvent] = []
    for cause in ("Could not read the server.", "Could not read the server.", "Other cause."):
        _lock_unavailable(config, state, events.append, stop_on_failure=True, cause=cause)
    hits = [w for w in state.warnings if w.get("type") == "lock_unavailable"]
    assert [w["message"] for w in hits] == [
        "Could not read the server. Continuing without a migration lock.",
        "Other cause. Continuing without a migration lock.",
    ]
    assert len(events) == 3
    assert all(e.status == "warning" for e in events)


def test_lock_unavailable_warning_matches_after_save_and_load(tmp_path: Path) -> None:
    """#1676: a secret masked only when state.json is written must not defeat the check.

    The proxy password lives in the process-wide registry, which ``save_state`` applies
    and ``_safe`` does not, so the saved message and the rebuilt one must be compared in
    the same masked form.
    """
    from discord_ferry.core.engine import _lock_unavailable
    from discord_ferry.core.security import register_secret
    from discord_ferry.state import load_state, save_state

    register_secret("proxy_password", "hunter2-proxy-pw")
    config = _make_config(tmp_path, server_id="srv-001", dry_run=False, force_unlock=True)
    cause = "Could not acquire migration lock: proxy http://u:hunter2-proxy-pw@p:3128 refused"
    state = MigrationState()
    _lock_unavailable(config, state, lambda _e: None, stop_on_failure=True, cause=cause)
    save_state(state, tmp_path)
    resumed = load_state(tmp_path)
    _lock_unavailable(config, resumed, lambda _e: None, stop_on_failure=True, cause=cause)
    hits = [w for w in resumed.warnings if w.get("type") == "lock_unavailable"]
    assert len(hits) == 1
    assert "hunter2-proxy-pw" not in hits[0]["message"]


async def test_write_that_landed_counts_as_acquired(tmp_path: Path) -> None:
    """SC-3.2: a write whose response was lost but which stored the marker is a lock."""
    import aiohttp

    from discord_ferry.core.engine import _acquire_migration_lock

    state = MigrationState()
    config = _make_config(tmp_path, server_id="srv-001")
    written: dict[str, str] = {}

    async def edit(*_a: object, description: str, **_k: object) -> None:
        written["d"] = description
        raise MigrationError("response lost")

    async def fetch(*_a: object, **_k: object) -> dict[str, str]:
        return {"description": written.get("d", "Hi")}

    with (
        patch("discord_ferry.core.engine.api_fetch_server", side_effect=fetch),
        patch("discord_ferry.core.engine.api_edit_server", side_effect=edit),
    ):
        async with aiohttp.ClientSession() as session:
            ok = await _acquire_migration_lock(
                config, state, session, lambda e: None, stop_on_failure=True
            )
    assert ok is True
    assert state.migration_lock_marker
    assert state.migration_lock_marker in written["d"]


async def test_read_back_failure_still_stops(tmp_path: Path) -> None:
    """SC-1.8: if the read-back also fails, the write failure stops the run."""
    import aiohttp

    from discord_ferry.core.engine import _acquire_migration_lock

    fetch = AsyncMock(side_effect=[{"description": "Hi"}, MigrationError("down")])
    config = _make_config(tmp_path, server_id="srv-001")
    state = MigrationState()
    with (
        patch("discord_ferry.core.engine.api_fetch_server", fetch),
        patch("discord_ferry.core.engine.api_edit_server", _lock_fail()),
        pytest.raises(MigrationError, match="Could not acquire migration lock"),
    ):
        async with aiohttp.ClientSession() as session:
            await _acquire_migration_lock(
                config, state, session, lambda e: None, stop_on_failure=True
            )
    assert state.migration_lock_marker == ""


async def test_rollback_lock_failure_message_unchanged(tmp_path: Path) -> None:
    """SC-1.7: without stop_on_failure the helper behaves exactly as before."""
    import aiohttp

    from discord_ferry.core.engine import _acquire_migration_lock

    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, server_id="srv-001")
    state = MigrationState()
    with (
        patch(
            "discord_ferry.core.engine.api_fetch_server",
            AsyncMock(return_value={"description": "Hi"}),
        ),
        patch("discord_ferry.core.engine.api_edit_server", _lock_fail("500")),
    ):
        async with aiohttp.ClientSession() as session:
            assert await _acquire_migration_lock(config, state, session, events.append) is False
    assert [e.message for e in events] == ["Could not acquire migration lock: 500"]
    assert state.warnings == []


@pytest.mark.parametrize("force_unlock", [False, True])
async def test_live_lock_unchanged_with_stop_on_failure(tmp_path: Path, force_unlock: bool) -> None:
    """SC-3.3: a live lock stops without the override and is replaced with it."""
    import time

    import aiohttp

    from discord_ferry.core.engine import _acquire_migration_lock

    live = f"[FERRY_LOCK:{int(time.time()) - 60}:other-host]"
    config = _make_config(tmp_path, server_id="srv-001", force_unlock=force_unlock)
    with (
        patch(
            "discord_ferry.core.engine.api_fetch_server",
            AsyncMock(return_value={"description": live}),
        ),
        patch("discord_ferry.core.engine.api_edit_server") as mock_edit,
    ):
        async with aiohttp.ClientSession() as session:
            if force_unlock:
                assert await _acquire_migration_lock(
                    config, MigrationState(), session, lambda e: None, stop_on_failure=True
                )
                assert live not in mock_edit.call_args.kwargs["description"]
            else:
                with pytest.raises(MigrationError, match="Another migration is in progress"):
                    await _acquire_migration_lock(
                        config, MigrationState(), session, lambda e: None, stop_on_failure=True
                    )


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_incremental_lock_stop_leaves_saved_state_unchanged(tmp_path: Path) -> None:
    """SC-I3: an incremental run that cannot take the lock does not touch state.json."""
    from discord_ferry import state as state_module
    from tests.stoat_ids import stoat_id

    prior = MigrationState()
    state_module.ensure_delivery_namespace(prior, tmp_path, "https://api.test")
    prior.stoat_server_id = stoat_id(1)
    state_module.save_state(prior, tmp_path)
    before = (tmp_path / "state.json").read_bytes()

    config = _make_config(tmp_path, server_id=stoat_id(1), dry_run=False, incremental=True)
    with (
        patch("discord_ferry.core.engine._initialize_upload_limits", new_callable=AsyncMock),
        patch(
            "discord_ferry.core.engine.api_fetch_server",
            AsyncMock(return_value={"description": "Hi"}),
        ),
        patch("discord_ferry.core.engine.api_edit_server", _lock_fail()),
        pytest.raises(MigrationError, match="Could not acquire migration lock"),
    ):
        await run_migration(config, lambda e: None, phase_overrides=_NOOP_OVERRIDES)
    assert (tmp_path / "state.json").read_bytes() == before


# --- #1653: refuse saved progress reused against a different server ---


def _saved_progress(tmp_path: Path, server_id: str, **fields: object) -> bytes:
    from discord_ferry.state import save_state

    state = MigrationState(stoat_server_id=server_id, **fields)  # type: ignore[arg-type]
    save_state(state, tmp_path)
    return (tmp_path / "state.json").read_bytes()


@pytest.mark.parametrize("mode", ["incremental", "resume"])
@pytest.mark.parametrize("dry_run", [False, True])
async def test_mismatched_server_reuse_refused_before_any_write(
    tmp_path: Path, mode: str, dry_run: bool
) -> None:
    """SC-1.1, SC-1.2, SC-1.4, SC-2.1, SC-3.5."""
    saved, requested = valid_stoat_id(5), valid_stoat_id(9)
    extra: dict[str, object] = {"current_phase": "messages"} if mode == "resume" else {}
    before = _saved_progress(tmp_path, saved, **extra)
    fetch, edit, delete = AsyncMock(), AsyncMock(), AsyncMock()
    ran: list[str] = []

    async def _phase(*_a: object, **_k: object) -> None:
        ran.append("phase")

    config = _make_config(tmp_path, server_id=requested, dry_run=dry_run, **{mode: True})
    with (
        patch("discord_ferry.core.engine.api_fetch_server", fetch),
        patch("discord_ferry.core.engine.api_edit_server", edit),
        patch("discord_ferry.migrator.structure.api_delete_channel", delete),
        pytest.raises(MigrationError) as caught,
    ):
        await run_migration(
            config, lambda e: None, phase_overrides={n: _phase for n in _NOOP_OVERRIDES}
        )
    text = str(caught.value)
    assert saved in text
    assert requested in text
    assert "--server-id" in text
    assert "new output folder" in text
    assert "test-token" not in text
    assert ran == []
    for mock in (fetch, edit, delete):
        mock.assert_not_awaited()
    assert (tmp_path / "state.json").read_bytes() == before


async def test_1653_reproduction_sends_no_delete(tmp_path: Path) -> None:
    """SC-1.3: saved progress from server A, --server-id B, no DELETE reaches Stoat."""
    _saved_progress(tmp_path, valid_stoat_id(5), default_channel_ids=[valid_stoat_id(1)])
    config = _make_config(tmp_path, server_id=valid_stoat_id(9), incremental=True)
    with (
        aioresponses() as m,
        pytest.raises(MigrationError, match="belongs to Stoat server"),
    ):
        await run_migration(config, lambda e: None, phase_overrides=_NOOP_OVERRIDES)
    assert [u for (meth, u) in m.requests if meth == "DELETE"] == []


async def test_v1_progress_only_writes_its_local_backup(tmp_path: Path) -> None:
    """SC-2.2: oldest-format progress leaves only its local safety copy behind."""
    raw = {
        "version": 1,
        "stoat_server_id": valid_stoat_id(5),
        "last_completed_channel": "",
    }
    (tmp_path / "state.json").write_text(json.dumps(raw), encoding="utf-8")
    before = (tmp_path / "state.json").read_bytes()
    config = _make_config(tmp_path, server_id=valid_stoat_id(9), incremental=True)
    with pytest.raises(MigrationError, match="belongs to Stoat server"):
        await run_migration(config, lambda e: None, phase_overrides=_NOOP_OVERRIDES)
    assert (tmp_path / "state.json").read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json", "state.json.v1.bak"]


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
@pytest.mark.parametrize("case", ["omitted", "equal", "saved-empty", "fresh-run"])
async def test_matching_or_fresh_runs_are_not_refused(tmp_path: Path, case: str) -> None:
    """SC-3.1 to SC-3.4: only a real mismatch is refused."""
    saved = "" if case == "saved-empty" else valid_stoat_id(5)
    _saved_progress(tmp_path, saved)
    server_id = {"omitted": None, "equal": valid_stoat_id(5)}.get(case, valid_stoat_id(9))
    flags: dict[str, object] = {} if case == "fresh-run" else {"incremental": True}
    config = _make_config(tmp_path, server_id=server_id, dry_run=True, **flags)
    await run_migration(config, lambda e: None, phase_overrides=_NOOP_OVERRIDES)


async def test_padded_server_id_is_a_mismatch_shown_verbatim(tmp_path: Path) -> None:
    """SC-3.6: exact string match; the requested value is shown as given."""
    _saved_progress(tmp_path, valid_stoat_id(5))
    padded = valid_stoat_id(5) + " "
    config = _make_config(tmp_path, server_id=padded, incremental=True)
    with pytest.raises(MigrationError) as caught:
        await run_migration(config, lambda e: None, phase_overrides=_NOOP_OVERRIDES)
    assert f"'{padded}'" in str(caught.value)


# ---------------------------------------------------------------------------
# #1677: release removes only this run's own lock marker
# ---------------------------------------------------------------------------

_OWN_LOCK = "[FERRY_LOCK:1700000200:me]"
_OTHER_LOCK = "[FERRY_LOCK:1700000100:other]"


async def _run_release(
    tmp_path: Path, description: str, own_marker: str
) -> tuple[list[str], list[MigrationEvent], MigrationState]:
    """Run _release_migration_lock; return the PATCHed descriptions, events and state."""
    from discord_ferry.core.engine import _release_migration_lock

    config = _make_config(tmp_path, server_id="srv1")
    state = MigrationState()
    state.migration_lock_marker = own_marker
    events: list[MigrationEvent] = []
    with aioresponses() as m:
        m.get(
            "https://api.test/servers/srv1",
            payload={"_id": "srv1", "description": description},
        )
        m.patch("https://api.test/servers/srv1", payload={}, repeat=True)
        async with aiohttp.ClientSession() as session:
            await _release_migration_lock(config, state, session, events.append)
        patched: list[str] = []
        for (method, _url), calls in m.requests.items():
            if method == "PATCH":
                for call in calls:
                    patched.append(call.kwargs["json"]["description"])
    return patched, events, state


async def test_release_removes_own_marker_not_the_other_runs(tmp_path: Path) -> None:
    """#1677: with two markers, only this run's own is removed."""
    patched, _events, state = await _run_release(tmp_path, f"{_OTHER_LOCK} {_OWN_LOCK}", _OWN_LOCK)
    assert patched == [_OTHER_LOCK]
    assert state.migration_lock_marker == ""


async def test_release_removes_own_marker_when_it_comes_first(tmp_path: Path) -> None:
    patched, _events, _state = await _run_release(tmp_path, f"{_OWN_LOCK} {_OTHER_LOCK}", _OWN_LOCK)
    assert patched == [_OTHER_LOCK]


async def test_release_own_marker_absent_sends_no_edit_and_warns(tmp_path: Path) -> None:
    patched, events, state = await _run_release(tmp_path, _OTHER_LOCK, _OWN_LOCK)
    assert patched == []
    assert any(
        e.phase == "connect" and e.status == "warning" and "not found" in e.message for e in events
    )
    assert state.migration_lock_marker == ""


async def test_release_empty_state_marker_sends_no_edit(tmp_path: Path) -> None:
    patched, events, _state = await _run_release(tmp_path, _OTHER_LOCK, "")
    assert patched == []
    assert any(e.status == "warning" and "not found" in e.message for e in events)


async def test_release_own_marker_is_whole_description(tmp_path: Path) -> None:
    patched, _events, _state = await _run_release(tmp_path, _OWN_LOCK, _OWN_LOCK)
    assert patched == [""]


async def test_release_keeps_user_text_with_single_spacing(tmp_path: Path) -> None:
    patched, _events, _state = await _run_release(tmp_path, f"before {_OWN_LOCK} after", _OWN_LOCK)
    assert patched == ["before after"]


# ---------------------------------------------------------------------------
# Join-notice channel (#1249): resume
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_a_resume_after_a_crash_between_the_join_edit_and_the_save_edits_nothing_again(
    tmp_path: Path,
) -> None:
    """SC-I2: the resumed channels phase reads the server and finds its own edit.

    The first run edits the server and is killed before the state is saved, so state.json
    still says the channels phase was running. The resume reads our channel back and sends
    no second PATCH. The phase override calls the real _apply_join_notice, because the real
    channels phase needs a permission operation that this unit does not set up.
    """
    from discord_ferry.discord.metadata import load_discord_metadata
    from discord_ferry.migrator.api import get_session
    from discord_ferry.migrator.structure import _apply_join_notice
    from discord_ferry.state import save_state

    server_id, mapped = valid_stoat_id(9000), valid_stoat_id(100)
    meta = DiscordMetadata(
        _GUILD_ID, "2024-01-01T00:00:00+00:00", 0, {}, {}, system_channel_id="100"
    )
    save_discord_metadata(meta, tmp_path)
    save_state(
        MigrationState(
            current_phase="channels",
            started_at="2024-01-01T00:00:00+00:00",
            stoat_server_id=server_id,
            channel_map={"100": mapped},
        ),
        tmp_path,
    )
    config = _make_config(
        tmp_path, discord_token="test-discord-token", discord_server_id=_GUILD_ID, resume=True
    )
    server_url = f"{config.stoat_url}/servers/{server_id}"

    async def channels(
        config: FerryConfig, state: MigrationState, exports: list[Any], emit: EventCallback
    ) -> None:
        async with get_session(config) as session:
            await _apply_join_notice(
                config, state, session, load_discord_metadata(config.output_dir), emit
            )

    with aioresponses() as m:
        # First run: no join channel yet, the edit goes through, the process dies.
        m.get(server_url, payload={"_id": server_id})
        m.patch(server_url, payload={"_id": server_id})
        crashed = MigrationState(stoat_server_id=server_id, channel_map={"100": mapped})
        async with aiohttp.ClientSession() as session:
            await _apply_join_notice(config, crashed, session, meta, lambda event: None)
        assert crashed.join_notice_outcome == "set"

        # The resume: the server now names our channel.
        m.get(
            server_url,
            payload={"_id": server_id, "system_messages": {"user_joined": mapped}},
        )
        state = await run_migration(
            config, lambda event: None, phase_overrides={**_NOOP_OVERRIDES, "channels": channels}
        )
        patches = sum(len(calls) for key, calls in m.requests.items() if key[0] == "PATCH")

    assert state.join_notice_outcome == "set"
    assert patches == 1


@pytest.mark.usefixtures("migration_preflight_unit_boundary")
async def test_a_resume_past_channels_keeps_the_saved_join_notice_outcome(tmp_path: Path) -> None:
    """SC-I3: channels is skipped, the server is not touched, the report still says set."""
    from discord_ferry.state import JOIN_NOTICE_WORDING, save_state

    save_state(
        MigrationState(
            current_phase="messages",
            started_at="2024-01-01T00:00:00+00:00",
            join_notice_outcome="set",
        ),
        tmp_path,
    )
    config = _make_config(tmp_path, resume=True)

    with aioresponses() as m:
        state = await run_migration(config, lambda event: None, phase_overrides=_NOOP_OVERRIDES)
        server_requests = [key for key in m.requests if "/servers/" in str(key[1])]

    assert server_requests == []
    assert state.join_notice_outcome == "set"
    report = json.loads((tmp_path / "migration_report.json").read_text(encoding="utf-8"))
    assert report["join_notice"] == "set"
    markdown = (tmp_path / "migration_report.md").read_text(encoding="utf-8")
    assert JOIN_NOTICE_WORDING["set"] in markdown
