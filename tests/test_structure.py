"""Tests for structure phases: SERVER (3), ROLES (4), CATEGORIES (5), CHANNELS (6)."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import os
import re
import ssl
import sys
from typing import IO, TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from aioresponses import CallbackResult, aioresponses

from discord_ferry.config import FerryConfig
from discord_ferry.discord import fetch_and_translate_guild_metadata
from discord_ferry.discord.metadata import (
    ChannelMeta,
    DiscordMetadata,
    PermissionPair,
    RoleMeta,
    RoleOverride,
    load_bound_discord_metadata,
    load_discord_metadata_for_resume,
    save_discord_metadata,
)
from discord_ferry.discord.permissions import ALL_STOAT_PERMISSIONS
from discord_ferry.errors import AutumnUploadError, MigrationError, PermissionSafetyError
from discord_ferry.migrator import structure as structure_module
from discord_ferry.migrator.structure import (
    FERRY_MIN_PERMISSIONS,
    _apply_role_ordering,
    _download_banner,
    _ordered_category_channels,
    _resolve_role_icon,
    get_session,
    make_unique_channel_name,
    run_categories,
    run_channels,
    run_role_backfill,
    run_roles,
    run_server,
)
from discord_ferry.parser.models import (
    DCEAuthor,
    DCEChannel,
    DCEExport,
    DCEGuild,
    DCEMessage,
    DCERole,
)
from discord_ferry.state import (
    JOIN_NOTICE_WORDING,
    DeliveryRef,
    MigrationState,
    load_state,
    read_delivery_receipt,
)
from discord_ferry.state import save_state as save_state_real
from tests.local_cdn import ENDLESS_LIMIT, RewritingSession, local_cdn
from tests.stoat_ids import stoat_id
from tests.test_delivery import (
    publication_permission_collaborator as publication_permission_collaborator,
)
from tests.test_engine import forum_permission_unit_boundary as forum_permission_unit_boundary

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from discord_ferry.core.events import MigrationEvent

STOAT_URL = "https://api.test"
AUTUMN_URL = "https://autumn.test"
_VALID_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360606060000000050001a5f645400000000049454e44ae426082"
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# A run with metadata writes the @everyone default even when it is 0 (#1174).
_DEFAULT_PERMISSIONS_URL = re.compile(r".*/servers/[^/]+/permissions/default$")


@pytest.fixture
def structure_binding_collaborator(monkeypatch):
    """Isolate selected phase units from operation binding and access proof.

    These units retain their layout, transport, checkpoint and attribute checks.
    They do not test creation binding or claim permission authority. Real
    lifecycle and writer tests do not select this fixture. A supplied real
    runtime always uses the real collaborators, including rank-unit setup.
    """
    from discord_ferry.core.permissions import PermissionRuntime

    runtime = MagicMock(spec=PermissionRuntime)
    original_require = structure_module.require_permission_runtime
    original_server = structure_module._server_permission_runtime
    original_verify = structure_module.verify_permission_channel

    def require(state, **kwargs):
        if state.permission_runtime is not None:
            return original_require(state, **kwargs)
        return runtime

    def server(config, state):
        if state.permission_runtime is not None:
            return original_server(config, state)
        return runtime

    async def verify(session, config, state, target):
        if state.permission_runtime is not None:
            return await original_verify(session, config, state, target)
        return None

    require_call = MagicMock(side_effect=require)
    server_call = MagicMock(side_effect=server)
    monkeypatch.setattr(structure_module, "require_permission_runtime", require_call)
    monkeypatch.setattr(structure_module, "_server_permission_runtime", server_call)
    monkeypatch.setattr(
        structure_module, "verify_permission_channel", AsyncMock(side_effect=verify)
    )
    yield runtime
    assert require_call.call_count + server_call.call_count > 0


@pytest.fixture
def channel_attributes_only(monkeypatch):
    """Isolate layout/attribute tests from the separately tested permission writer."""
    writer = AsyncMock()
    monkeypatch.setattr(structure_module, "apply_channel_permissions", writer)
    yield writer
    writer.assert_awaited()


@pytest.fixture
def role_ordering_only(monkeypatch):
    """Keep identity/attribute unit checks separate from the real rank owner."""
    ordering = AsyncMock()
    monkeypatch.setattr(structure_module, "_apply_role_ordering", ordering)
    yield ordering
    ordering.assert_awaited()


@pytest.fixture
def role_permission_collaborator(monkeypatch):
    """Isolate non-permission outcomes and assert the phase calls its writer."""
    writer = AsyncMock()
    monkeypatch.setattr(structure_module, "apply_role_permissions", writer)
    yield writer
    writer.assert_awaited()


def _bind_rank_operation(state, observed_ranks, final_order, *, valid=True):
    """Compile explicit phase-unit source/target facts, without granting readiness."""
    from discord_ferry.core import permissions as p

    bindings = tuple((sid, rid) for sid, rid in state.role_map.items() if sid != "111")
    source = p.PermissionSourceEvidence(
        "111",
        "discord-to-stoat-v1",
        tuple(
            p.SourceRole(sid, 0, index, False, frozenset({"permissions", "position", "managed"}))
            for index, sid in enumerate(("111", *(sid for sid, _ in bindings)))
        ),
        (p.SourceChannel("222", 0, (), 0, frozenset({"type", "permission_overwrites"})),),
        frozenset({"222"}),
        "explicit-zero-grant-rank-unit-source",
    )
    layout = p.TargetLayout(
        service=STOAT_URL,
        server_id=state.stoat_server_id,
        server_default=0,
        roles=tuple(
            p.TargetRole(rid, p.PermissionCell(0, 0), rank) for rid, rank in observed_ranks.items()
        ),
        planned_roles=bindings,
        planned_channels=(("222", None),),
        planned_role_updates=tuple(
            p.PlannedRole(sid, p.PermissionCell(0, 0), final_order.index(rid))
            for sid, rid in bindings
            if rid in observed_ranks and rid in final_order
        ),
        fingerprint="explicit-observed-rank-unit-context",
    )
    plan = p.compile_permission_plan(source, layout)
    assert bool(plan.problems) is not valid, plan.problems
    state.permission_runtime = p.PermissionRuntime(plan)
    assert not state.permission_runtime.ready


@pytest.fixture
def ordering_context(monkeypatch):
    """Supply real bound authority at a phase-unit boundary, not engine preflight.

    Tests provide the actual mocked backend's before facts and desired order.
    This covers ordering orchestration after creation, not top-level operation
    preflight or creation-time binding, which have separate planned integration.
    """
    original = structure_module._apply_role_ordering
    selected = {}

    def select(observed_ranks, final_order):
        selected["before"], selected["after"] = observed_ranks, final_order

    async def bound_order(session, config, state, roles, emit):
        assert selected, "The ordering fixture needs explicit actual-before facts"
        _bind_rank_operation(state, selected["before"], selected["after"])
        await original(session, config, state, roles, emit)

    boundary = AsyncMock(wraps=bound_order)
    monkeypatch.setattr(structure_module, "_apply_role_ordering", boundary)
    yield select
    boundary.assert_awaited()


def test_missing_runtime_does_not_authorize_a_writer() -> None:
    from discord_ferry.core import permissions
    from discord_ferry.errors import PermissionSafetyError

    require_runtime = getattr(permissions, "require_permission_runtime", None)
    assert callable(require_runtime), "Shared writers require bound operation authority"
    with pytest.raises(PermissionSafetyError) as caught:
        require_runtime(MigrationState())
    assert caught.value.outcome.reason == "unverified"
    assert caught.value.outcome.effects == "none_confirmed"


def _bound_role_phase_setup(tmp_path, *, everyone_raw=0, role_raw=0, hoist=False, server_default=0):
    """Resume one observed role before channel creation, with validated source facts."""
    from discord_ferry.core import permissions as p
    from discord_ferry.discord import client
    from discord_ferry.discord.metadata import capture_permission_source, validate_permission_source
    from discord_ferry.discord.permissions import translate_permissions

    server, role = (f"01J5T{i:021d}" for i in (20001, 20002))
    source = capture_permission_source(
        "111",
        [
            client._parse_role(
                {
                    "id": sid,
                    "name": sid,
                    "permissions": str(raw),
                    "position": position,
                    "managed": False,
                }
            )
            for sid, raw, position in (("111", everyone_raw, 0), ("112", role_raw, 1))
        ],
        [
            client._parse_channel(
                {"id": "222", "name": "selected", "type": 0, "permission_overwrites": []}
            )
        ],
    )
    default, grants = translate_permissions(everyone_raw), translate_permissions(role_raw)
    meta = DiscordMetadata(
        "111",
        "2026-10-20T00:00:00+00:00",
        default,
        {"112": PermissionPair(grants, 0)},
        {"222": ChannelMeta(False)},
        role_metadata={"112": RoleMeta(name="Mod", hoist=True, position=1)} if hoist else {},
        permission_source=source,
    )
    assert not validate_permission_source(meta, frozenset({"222"}))
    save_discord_metadata(meta, tmp_path)
    layout = p.TargetLayout(
        service=STOAT_URL,
        server_id=server,
        server_default=server_default,
        roles=(p.TargetRole(role, p.PermissionCell(0, 0), 0),),
        planned_roles=(("112", role),),
        planned_channels=(("222", None),),
        planned_role_updates=(p.PlannedRole("112", p.PermissionCell(grants, 0), 0),),
        planned_server_default=default,
        fingerprint="actual-unfinished-role-before-channel-creation",
    )
    plan = p.compile_permission_plan(source, layout)
    assert not plan.problems, plan.problems
    state = MigrationState(
        stoat_server_id=server, role_map={"112": role}, permission_runtime=p.PermissionRuntime(plan)
    )
    exports = [
        _make_export(
            guild_id="111",
            channel_id="222",
            category_id="",
            messages=[_make_message("1001", roles=[DCERole("112", "Mod", position=1)])],
        )
    ]
    return _make_config(tmp_path, upload_delay=0), state, exports, meta


@pytest.mark.parametrize(
    ("bad_index_readback", "invalidate_after_send", "interrupt_index_creation"),
    [(False, False, False), (True, False, False), (False, True, False), (False, False, True)],
)
async def test_created_identities_are_read_back_before_initial_index_content(
    tmp_path, bad_index_readback, invalidate_after_send, interrupt_index_creation
):
    from copy import deepcopy

    from discord_ferry.core.permissions import backend_creation_default
    from discord_ferry.errors import PermissionSafetyError
    from tests.stoat_ids import stoat_id
    from tests.test_engine import _permission_preflight_case, _permission_preflight_operation

    # A role deny on both forums gives the index a real override, so a dropped write is
    # visible. A stock server default used to supply one by accident (#1174).
    config, exports, _ = _permission_preflight_case(tmp_path, forum=True, role_deny=1 << 11)
    config.upload_delay = 0
    server_id, role_id, first_id, second_id, index_id, message_id = (
        stoat_id(n) for n in range(29300, 29306)
    )
    index_key = "forum-index-forum-Ideas & help"
    state = MigrationState()
    server = {
        "_id": server_id,
        "channels": [],
        "default_permissions": backend_creation_default("0.15.7"),
        "roles": {},
    }
    channels = {}
    created, permission_writes, sent, pinned = [], [], [], []
    content_authority = []
    original_sleep = asyncio.sleep

    async def interrupt_after_index_receipt(delay):
        if len(created) == 3:
            raise asyncio.CancelledError
        await original_sleep(delay)

    def create_role(url, **kwargs):
        server["roles"][role_id] = {
            "_id": role_id,
            "rank": 0,
            "permissions": {"a": 0, "d": 0},
        }
        return CallbackResult(payload={"id": role_id, "name": kwargs["json"]["name"]})

    def write_role(url, **kwargs):
        pair = kwargs["json"]["permissions"]
        server["roles"][role_id]["permissions"] = {"a": pair["allow"], "d": pair["deny"]}
        return CallbackResult(payload={})

    def create_channel(url, **kwargs):
        target = (first_id, second_id, index_id)[len(created)]
        created.append(target)
        server["channels"].append(target)
        channels[target] = {
            "_id": target,
            "server": server_id,
            "channel_type": "TextChannel",
            "name": kwargs["json"]["name"],
            "default_permissions": {"a": 0, "d": 0},
            "role_permissions": {},
        }
        return CallbackResult(payload=deepcopy(channels[target]))

    def write_channel(url, **kwargs):
        _, target, _, key = url.path.strip("/").split("/")
        pair = kwargs["json"]["permissions"]
        permission_writes.append((target, key))
        if not (bad_index_readback and target == index_id):
            wire = {"a": pair["allow"], "d": pair["deny"]}
            if key == "default":
                channels[target]["default_permissions"] = wire
            else:
                channels[target]["role_permissions"][key] = wire
        return CallbackResult(payload={})

    def send_index(url, **kwargs):
        content_authority.append(index_id in runtime.ready and not runtime.stopped)
        sent.append(kwargs["json"]["content"])
        if invalidate_after_send:
            runtime.invalidate_channel(index_id)
        return CallbackResult(payload={"_id": message_id})

    def pin_index(url, **kwargs):
        content_authority.append(index_id in runtime.ready and not runtime.stopped)
        pinned.append(message_id)
        return CallbackResult(payload={})

    def write_default(url, **kwargs):
        server["default_permissions"] = kwargs["json"]["permissions"]
        return CallbackResult(payload={})

    with aioresponses() as remote:
        remote.put(f"{STOAT_URL}/servers/{server_id}/permissions/default", callback=write_default)
        remote.get(f"{STOAT_URL}/", payload={"revolt": "0.15.7"}, repeat=True)
        remote.post(
            f"{STOAT_URL}/servers/create", payload={"server": {"_id": server_id}, "channels": []}
        )
        remote.get(
            f"{STOAT_URL}/servers/{server_id}",
            callback=lambda url, **kwargs: CallbackResult(payload=deepcopy(server)),
            repeat=True,
        )
        remote.post(f"{STOAT_URL}/servers/{server_id}/roles", callback=create_role)
        remote.patch(f"{STOAT_URL}/servers/{server_id}/roles/{role_id}", payload={}, repeat=True)
        remote.put(f"{STOAT_URL}/servers/{server_id}/permissions/{role_id}", callback=write_role)
        remote.post(
            f"{STOAT_URL}/servers/{server_id}/channels", callback=create_channel, repeat=True
        )
        remote.patch(f"{STOAT_URL}/servers/{server_id}", payload={}, repeat=True)
        for target in (first_id, second_id, index_id):
            remote.get(
                f"{STOAT_URL}/channels/{target}",
                callback=lambda url, target=target, **kwargs: CallbackResult(
                    payload=deepcopy(channels[target])
                ),
                repeat=True,
            )
            for key in ("default", role_id):
                remote.put(
                    f"{STOAT_URL}/channels/{target}/permissions/{key}",
                    callback=write_channel,
                    repeat=True,
                )
        remote.post(f"{STOAT_URL}/channels/{index_id}/messages", callback=send_index, repeat=True)
        remote.post(
            f"{STOAT_URL}/channels/{index_id}/messages/{message_id}/pin",
            callback=pin_index,
            repeat=True,
        )
        async with aiohttp.ClientSession() as session:
            runtime = await _permission_preflight_operation()(
                config, state, exports, session, mode="migration"
            )
            assert not runtime.ready
            assert all(method == "GET" for method, _ in remote.requests)
            state.permission_runtime = runtime
            config.session = session
            try:
                await run_server(config, state, exports, lambda event: None)
                await run_roles(config, state, exports, lambda event: None)
                assert not runtime.ready
                if interrupt_index_creation:
                    with (
                        patch(
                            "discord_ferry.migrator.structure.asyncio.sleep",
                            new=interrupt_after_index_receipt,
                        ),
                        pytest.raises(asyncio.CancelledError),
                    ):
                        await run_channels(config, state, exports, lambda event: None)
                    assert state.channel_map.get(index_key) == index_id
                    assert load_state(config.output_dir).channel_map.get(index_key) == index_id
                    assert not sent and not pinned
                    assert index_id not in runtime.ready
                elif bad_index_readback or invalidate_after_send:
                    with pytest.raises(PermissionSafetyError) as caught:
                        await run_channels(config, state, exports, lambda event: None)
                    assert caught.value.outcome.reason == (
                        "readback_mismatch" if bad_index_readback else "unverified"
                    )
                    assert caught.value.outcome.effects == "changes_confirmed"
                    assert bool(sent) is invalidate_after_send
                    assert not pinned
                    assert not [url for method, url in remote.requests if str(url).endswith("/pin")]
                    assert index_id not in runtime.ready
                else:
                    await run_channels(config, state, exports, lambda event: None)
                    assert len(sent) == 1 and pinned == [message_id]
                    assert index_id in runtime.ready
                    # Reuse must prove carried cells without a corrective PUT.
                    writes_before, creates_before = list(permission_writes), list(created)
                    state.current_phase = "messages"
                    config.resume = True
                    runtime = await _permission_preflight_operation()(
                        config, state, exports, session, mode="migration"
                    )
                    state.permission_runtime = runtime
                    assert not runtime.ready
                    await run_channels(config, state, exports, lambda event: None)
                    assert {first_id, second_id, index_id} <= runtime.ready.keys()
                    assert permission_writes == writes_before and created == creates_before
                    assert len(sent) == 1 and pinned == [message_id]
            finally:
                config.session = None
    assert all(content_authority)
    assert state.channel_map[index_key] == index_id
    assert load_state(config.output_dir).channel_map[index_key] == index_id
    assert state.role_map == {"112": role_id}
    assert state.stoat_server_id == server_id


@pytest.mark.parametrize("invalid", ["missing", "different_service", "changed_plan"])
async def test_server_binding_refuses_invalid_operation_before_any_write(tmp_path, invalid):
    from dataclasses import replace

    from discord_ferry.errors import PermissionSafetyError
    from tests.test_engine import _permission_preflight_case, _permission_preflight_operation

    config, exports, _ = _permission_preflight_case(tmp_path)
    state = MigrationState()
    with aioresponses() as remote:
        remote.get(f"{STOAT_URL}/", payload={"revolt": "0.15.7"}, repeat=True)
        async with aiohttp.ClientSession() as session:
            runtime = await _permission_preflight_operation()(
                config, state, exports, session, mode="migration"
            )
            state.permission_runtime = runtime
            if invalid == "missing":
                state.permission_runtime = None
            elif invalid == "different_service":
                config.stoat_url += "/another-service"
            else:
                runtime.plan = replace(runtime.plan, source_fingerprint="changed-after-preflight")
            before = list(remote.requests)
            config.session = session
            try:
                with pytest.raises(PermissionSafetyError) as caught:
                    await run_server(config, state, exports, lambda event: None)
            finally:
                config.session = None
            assert caught.value.outcome.reason == "unverified"
            assert caught.value.outcome.effects == "none_confirmed"
            assert list(remote.requests) == before
    assert state.stoat_server_id == "" and not state.role_map and not state.channel_map


@pytest.mark.parametrize("metadata", [None, ChannelMeta(False)])
async def test_channel_writer_refuses_missing_runtime_before_any_request(tmp_path, metadata):
    from discord_ferry.errors import PermissionSafetyError

    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    with aioresponses() as mocked, pytest.raises(PermissionSafetyError):
        async with aiohttp.ClientSession() as session:
            await structure_module.apply_channel_permissions(
                session, config, state, "target-channel", metadata, "selected", phase="channels"
            )
    assert not mocked.requests
    assert state.permission_runtime is None


def _permission_writer_case(native=1 << 45, source_pair=(0, 1 << 11), captured_source=None):
    from discord_ferry.core import permissions as p
    from discord_ferry.discord.permissions import translate_permissions
    from tests.test_core_permissions import source_evidence

    server_id, channel_id, role_id, inactive_id = (
        f"01J5T{value:021d}" for value in (10001, 10002, 10003, 10004)
    )
    source = captured_source or source_evidence(
        ((1 << 10) | (1 << 11), (1 << 10) | (1 << 11)), (source_pair,)
    )
    wire_native = native if native < 1 << 63 else native - (1 << 64)
    server = {
        "_id": server_id,
        "channels": [channel_id],
        "default_permissions": translate_permissions(source.roles[0].permissions),
        "roles": {
            role_id: {
                "_id": role_id,
                "permissions": {"a": translate_permissions(source.roles[1].permissions), "d": 0},
                "rank": 0,
            }
        },
    }
    remote = {
        "_id": channel_id,
        "server": server_id,
        "channel_type": "TextChannel",
        "default_permissions": {"a": wire_native, "d": 0},
        "role_permissions": {
            role_id: {"a": 0, "d": wire_native},
            inactive_id: {"a": 1 << 22, "d": wire_native},
        },
    }
    layout = p.TargetLayout(
        service=STOAT_URL,
        server_id=server_id,
        server_default=server["default_permissions"],
        roles=(
            p.TargetRole(
                role_id, p.PermissionCell(server["roles"][role_id]["permissions"]["a"], 0), 0
            ),
        ),
        channels=(
            p.TargetChannel(
                channel_id,
                p.PermissionCell(native, 0),
                (
                    (role_id, p.PermissionCell(0, native)),
                    (inactive_id, p.PermissionCell(1 << 22, native)),
                ),
            ),
        ),
        planned_roles=(("112", role_id),),
        planned_channels=(("222", channel_id),),
        fingerprint="captured-before-application",
    )
    plan = p.compile_permission_plan(source, layout)
    assert not plan.problems
    state = MigrationState(
        stoat_server_id=server_id,
        role_map={"112": role_id},
        channel_map={"222": channel_id},
        permission_runtime=p.PermissionRuntime(plan),
    )
    return state, plan, server, remote, role_id, inactive_id


async def _exercise_calculated_writer(
    tmp_path,
    mode="apply",
    native=1 << 45,
    metadata=None,
    source_pair=(0, 1 << 11),
    captured_source=None,
    equivalent=False,
):
    from discord_ferry.errors import PermissionSafetyError

    state, plan, server, remote, role_id, inactive_id = _permission_writer_case(
        native, source_pair, captured_source
    )
    runtime = state.permission_runtime
    target = remote["_id"]
    config = _make_config(tmp_path, upload_delay=0)
    order, bodies = [], []

    def read_server(_url, **_kwargs):
        order.append("server-read")
        return CallbackResult(payload=server)

    def read_channel(_url, **_kwargs):
        order.append("channel-read")
        if mode == "cancel-readback" and bodies:
            raise asyncio.CancelledError()
        if mode == "unexpected-readback" and bodies:
            raise RuntimeError("synthetic readback failure")
        return CallbackResult(payload=remote)

    def write_cell(url, **kwargs):
        assert not runtime.ready, "A successful PUT must not grant channel authority"
        role = str(url).rsplit("/", 1)[1]
        order.append("write-" + role)
        bodies.append((role, kwargs["json"]["permissions"]))
        assert all(0 <= mask < (1 << 64) for mask in bodies[-1][1].values())
        if mode == "cancelled":
            raise asyncio.CancelledError()
        if mode == "default-failure" and role == "default":
            return CallbackResult(status=403, payload={"type": "Forbidden"})
        if mode == "role-failure" and role != "default":
            return CallbackResult(status=403, payload={"type": "Forbidden"})
        if mode != "ignored":
            pair = kwargs["json"]["permissions"]
            # Pinned From<Override> for OverrideField casts request u64 to reply i64.
            stored = {
                key: mask if mask < 1 << 63 else mask - (1 << 64) for key, mask in pair.items()
            }
            if role == "default":
                remote["default_permissions"] = {"a": stored["allow"], "d": stored["deny"]}
            else:
                remote["role_permissions"][role] = {"a": stored["allow"], "d": stored["deny"]}
        if mode == "changed-role":
            server["roles"][role_id]["rank"] = 1
        if mode == "malformed-readback" and role != "default":
            remote["default_permissions"] = None
        return CallbackResult(payload={})

    with aioresponses() as mocked:
        mocked.get(
            f"{STOAT_URL}/servers/{state.stoat_server_id}", callback=read_server, repeat=True
        )
        mocked.get(f"{STOAT_URL}/channels/{target}", callback=read_channel, repeat=True)
        for role in ("default", role_id):
            mocked.put(
                f"{STOAT_URL}/channels/{target}/permissions/{role}",
                callback=write_cell,
                repeat=True,
            )
        async with aiohttp.ClientSession() as session:
            if mode == "apply":
                await structure_module.apply_channel_permissions(
                    session,
                    config,
                    state,
                    target,
                    metadata,
                    "selected",
                    phase="channels",
                    new_channel=True,
                )
                proof = runtime.require(target)
                assert proof.layout.channels[0].id == target
                if equivalent:
                    remote["role_permissions"][role_id]["a"] &= ~(1 << 20)
                applied_count = len(bodies)
                await structure_module.apply_channel_permissions(
                    session,
                    config,
                    state,
                    target,
                    metadata,
                    "selected",
                    phase="channels",
                    new_channel=True,
                )
                assert len(bodies) == applied_count, "Matching access needs no corrective PUT"
                assert runtime.require(target) is not proof, "Readback must still be fresh"
            else:
                expected = (
                    asyncio.CancelledError
                    if mode in {"cancelled", "cancel-readback"}
                    else PermissionSafetyError
                )
                with pytest.raises(expected):
                    await structure_module.apply_channel_permissions(
                        session,
                        config,
                        state,
                        target,
                        metadata,
                        "selected",
                        phase="channels",
                        new_channel=True,
                    )
                assert runtime.stopped and not runtime.ready
    assert bodies
    assert order[:3] == ["server-read", "channel-read", "server-read"]
    if mode == "apply":
        assert order[-3:] == ["server-read", "channel-read", "server-read"]
        proposal = plan.channels[0]

        assert bodies == [
            (
                "default",
                {"allow": proposal.default.allow, "deny": proposal.default.deny},
            ),
            (
                role_id,
                {
                    "allow": proposal.roles[0][1].allow,
                    "deny": proposal.roles[0][1].deny,
                },
            ),
        ]
        assert remote["default_permissions"]["a"] & native
        assert remote["role_permissions"][role_id]["d"] & native
        assert runtime.effects == "changes_confirmed"
        # Independent pinned target order for both memberships, not compiler output.
        for member in (False, True):
            default = remote["default_permissions"]
            value = (server["default_permissions"] | (default["a"] & ((1 << 64) - 1))) & ~(
                default["d"] & ((1 << 64) - 1)
            )
            if member:
                value |= server["roles"][role_id]["permissions"]["a"]
                cell = remote["role_permissions"][role_id]
                value = (value | (cell["a"] & ((1 << 64) - 1))) & ~(cell["d"] & ((1 << 64) - 1))
            assert value & (1 << 20), "Source channel remains visible"
            assert not value & (1 << 22), "Server grants must not reopen source-denied posting"
    else:
        if mode in {"cancelled", "role-failure", "default-failure"}:
            assert runtime.effects == "changes_possible"
            assert runtime.outcome.stage == "application"
        else:
            assert runtime.effects == "changes_confirmed"
            assert runtime.outcome.stage == "recheck"
        expected_reason = {
            "ignored": "readback_mismatch",
            "changed-role": "readback_mismatch",
            "malformed-readback": "unverified",
            "unexpected-readback": "unverified",
            "role-failure": "write_uncertain",
            "default-failure": "write_uncertain",
            "cancelled": "interrupted",
            "cancel-readback": "interrupted",
        }[mode]
        assert runtime.outcome.reason == expected_reason
        if mode in {"cancelled", "default-failure"}:
            assert len(bodies) == 1
        else:
            assert len(bodies) == 2
    assert remote["role_permissions"][inactive_id] == {
        "a": 1 << 22,
        "d": native if native < 1 << 63 else native - (1 << 64),
    }
    assert state.channel_map == {"222": target}
    assert not state.warnings
    return state, plan, remote, order, bodies


@pytest.mark.parametrize(
    "mode",
    [
        "apply",
        "ignored",
        "role-failure",
        "default-failure",
        "cancelled",
        "changed-role",
        "malformed-readback",
        "cancel-readback",
        "unexpected-readback",
    ],
)
@pytest.mark.parametrize("native", [1 << 45, 1 << 63])
async def test_channel_writer_uses_calculated_cells_and_actual_readback(tmp_path, mode, native):
    await _exercise_calculated_writer(tmp_path, mode, native)


async def test_calculated_writer_accepts_equivalent_noncanonical_cells_without_rewriting(tmp_path):
    _, _, remote, _, bodies = await _exercise_calculated_writer(tmp_path, equivalent=True)
    role_id = bodies[1][0]
    assert not remote["role_permissions"][role_id]["a"] & (1 << 20)
    assert len(bodies) == 2


@pytest.mark.parametrize("scope", ["default", "role"])
async def test_unrepresentable_calculated_payload_stops_before_the_first_put(tmp_path, scope):
    from dataclasses import replace

    from discord_ferry.core import permissions as p
    from discord_ferry.errors import PermissionSafetyError

    state, plan, server, remote, _, _ = _permission_writer_case()
    channel = plan.channels[0]
    if scope == "default":
        channel = replace(channel, default=p.PermissionCell(channel.default.allow | (1 << 64), 0))
    else:
        source_id, cell = channel.roles[0]
        channel = replace(
            channel, roles=((source_id, p.PermissionCell(cell.allow | (1 << 64), cell.deny)),)
        )
    state.permission_runtime = p.PermissionRuntime(replace(plan, channels=(channel,)))
    with aioresponses() as mocked, pytest.raises(PermissionSafetyError) as caught:
        mocked.get(f"{STOAT_URL}/servers/{state.stoat_server_id}", payload=server, repeat=True)
        mocked.get(f"{STOAT_URL}/channels/{remote['_id']}", payload=remote, repeat=True)
        async with aiohttp.ClientSession() as session:
            await structure_module.apply_channel_permissions(
                session,
                _make_config(tmp_path),
                state,
                remote["_id"],
                None,
                "selected",
                phase="channels",
            )
    assert caught.value.outcome.reason == "unsupported"
    assert caught.value.outcome.effects == "none_confirmed"
    assert all(method == "GET" for method, _ in mocked.requests)
    assert state.permission_runtime.stopped and not state.permission_runtime.ready


@pytest.mark.parametrize("change", ["default", "inactive", "rank", "grant", "missing"])
async def test_channel_writer_refuses_changed_or_missing_preserved_context_before_put(
    tmp_path, change
):
    from discord_ferry.errors import PermissionSafetyError

    state, _, server, remote, role_id, inactive_id = _permission_writer_case()
    if change == "default":
        remote["default_permissions"]["a"] |= 1 << 46
    elif change == "inactive":
        remote["role_permissions"].pop(inactive_id)
    elif change == "rank":
        server["roles"][role_id]["rank"] += 1
    elif change == "grant":
        server["roles"][role_id]["permissions"]["a"] ^= 1 << 22
    else:
        remote["default_permissions"] = None
    with aioresponses() as mocked, pytest.raises(PermissionSafetyError) as caught:
        mocked.get(f"{STOAT_URL}/servers/{state.stoat_server_id}", payload=server, repeat=True)
        mocked.get(f"{STOAT_URL}/channels/{remote['_id']}", payload=remote, repeat=True)
        async with aiohttp.ClientSession() as session:
            await structure_module.apply_channel_permissions(
                session,
                _make_config(tmp_path),
                state,
                remote["_id"],
                None,
                "selected",
                phase="channels",
            )
    assert all(method == "GET" for method, _ in mocked.requests)
    assert caught.value.outcome.reason in {"readback_mismatch", "unverified"}
    assert caught.value.outcome.effects == "none_confirmed"
    assert state.permission_runtime.stopped and not state.permission_runtime.ready


async def _assert_unbound_legacy_writer_refuses(tmp_path, metadata):
    from discord_ferry.errors import PermissionSafetyError

    state, _, _, remote, _, _ = _permission_writer_case()
    state.permission_runtime = None
    save_discord_metadata(DiscordMetadata("111", "legacy", 0, {}, {"222": metadata}), tmp_path)
    before = (tmp_path / "discord_metadata.json").read_bytes()
    with aioresponses() as mocked:
        async with aiohttp.ClientSession() as session:
            with pytest.raises(PermissionSafetyError) as caught:
                await structure_module.apply_channel_permissions(
                    session,
                    _make_config(tmp_path),
                    state,
                    remote["_id"],
                    metadata,
                    "legacy",
                    phase="channels",
                )
        assert not mocked.requests
    assert caught.value.outcome.reason == "unverified"
    assert caught.value.outcome.effects == "none_confirmed"
    assert (tmp_path / "discord_metadata.json").read_bytes() == before
    assert state.channel_map == {"222": remote["_id"]}
    assert not state.warnings


@pytest.mark.parametrize("owner", ["role", "default", "rank"])
async def test_dependent_permission_writer_refuses_without_operation_authority(
    tmp_path, monkeypatch, owner
):
    from discord_ferry.errors import PermissionSafetyError

    setter = AsyncMock(return_value={})
    reader = AsyncMock(return_value={"roles": {"one": {"rank": 0}, "two": {"rank": 1}}})
    monkeypatch.setattr(structure_module, "api_set_role_permissions", setter)
    monkeypatch.setattr(structure_module, "api_set_server_default_permissions", setter)
    monkeypatch.setattr(structure_module, "api_edit_role_ranks", setter)
    monkeypatch.setattr(structure_module, "api_fetch_server", reader)
    state = MigrationState(stoat_server_id="server", role_map={"112": "one", "113": "two"})
    with pytest.raises(PermissionSafetyError):
        if owner == "role":
            await structure_module.apply_role_permissions(
                None,
                _make_config(tmp_path),
                state,
                "one",
                PermissionPair(1, 0),
                "ordinary",
                phase="roles",
            )
        elif owner == "default":
            operation = getattr(structure_module, "_apply_server_default_permissions", None)
            assert callable(operation), (
                "The existing server-default writer needs its shared boundary"
            )
            await operation(None, _make_config(tmp_path), state, 1)
        else:
            await _apply_role_ordering(
                None,
                _make_config(tmp_path),
                state,
                [DCERole("112", "first", position=1), DCERole("113", "second", position=2)],
                lambda event: None,
            )
    setter.assert_not_awaited()
    reader.assert_not_awaited()


async def _dependent_permission_state(tmp_path, *, planned_order=False):
    from dataclasses import replace

    from discord_ferry.core import permissions as p
    from discord_ferry.discord import client
    from discord_ferry.discord.metadata import capture_permission_source
    from discord_ferry.migrator.verify import verify_permission_channel

    server_id, first_role, second_role, first_channel, second_channel = (
        f"01J5T{value:021d}" for value in range(12001, 12006)
    )
    raw_grants = (1 << 10) | (1 << 11)
    grants, view, send = (1 << 20) | (1 << 22), 1 << 20, 1 << 22
    source = capture_permission_source(
        "111",
        [
            client._parse_role(
                {
                    "id": sid,
                    "name": sid,
                    "permissions": str(raw_grants),
                    "position": index,
                    "managed": False,
                }
            )
            for index, sid in enumerate(("111", "112", "113"))
        ],
        [
            client._parse_channel(
                {
                    "id": sid,
                    "name": sid,
                    "type": 0,
                    "permission_overwrites": [
                        {"id": "111", "type": 0, "allow": "0", "deny": str(1 << 11)}
                    ],
                }
            )
            for sid in ("222", "223")
        ],
    )
    targets = (first_role, second_role)
    channel_ids = (first_channel, second_channel)
    layout = p.TargetLayout(
        service=STOAT_URL,
        server_id=server_id,
        server_default=grants,
        roles=tuple(
            p.TargetRole(rid, p.PermissionCell(grants, 0), rank) for rank, rid in enumerate(targets)
        ),
        channels=tuple(
            p.TargetChannel(
                cid,
                p.PermissionCell(view, send),
                tuple((rid, p.PermissionCell(0, send)) for rid in targets),
            )
            for cid in channel_ids
        ),
        planned_roles=tuple(zip(("112", "113"), targets, strict=True)),
        planned_channels=tuple(zip(("222", "223"), channel_ids, strict=True)),
        fingerprint="observed-before-dependent-write",
    )
    if planned_order:
        layout = replace(
            layout,
            planned_role_updates=(
                p.PlannedRole("112", p.PermissionCell(grants, 0), 1),
                p.PlannedRole("113", p.PermissionCell(grants, 0), 0),
            ),
        )
    plan = p.compile_permission_plan(source, layout)
    assert not plan.problems
    state = MigrationState(
        stoat_server_id=server_id,
        role_map=dict(layout.planned_roles),
        channel_map=dict(layout.planned_channels),
        permission_runtime=p.PermissionRuntime(plan),
    )
    server = {
        "_id": server_id,
        "default_permissions": grants,
        "channels": list(channel_ids),
        "roles": {
            rid: {"_id": rid, "permissions": {"a": grants, "d": 0}, "rank": rank}
            for rank, rid in enumerate(targets)
        },
    }
    if planned_order:
        # A fresh operation cannot be ready before its expected rank changes.
        # Genuine-proof invalidation for matching rank payloads is covered by
        # test_bound_owner_payload_revokes_real_proof_without_inventing_effects.
        assert not state.permission_runtime.ready
        return state, server
    channels = {
        cid: {
            "_id": cid,
            "server": server_id,
            "channel_type": "TextChannel",
            "default_permissions": {"a": view, "d": send},
            "role_permissions": {rid: {"a": 0, "d": send} for rid in targets},
        }
        for cid in channel_ids
    }
    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/servers/{server_id}", payload=server, repeat=True)
        for cid in channel_ids:
            mocked.get(f"{STOAT_URL}/channels/{cid}", payload=channels[cid], repeat=True)
        async with aiohttp.ClientSession() as session:
            for cid in channel_ids:
                await verify_permission_channel(session, _make_config(tmp_path), state, cid)
    assert state.permission_runtime.outcome.verified
    assert set(state.permission_runtime.ready) == set(channel_ids)
    return state, server


@pytest.mark.parametrize("owner", ["role", "default", "rank"])
async def test_dependent_permission_writer_refuses_unplanned_payload_before_dispatch(
    tmp_path, owner
):
    from discord_ferry.errors import PermissionSafetyError

    state, server = await _dependent_permission_state(tmp_path)
    runtime = state.permission_runtime
    first_role = state.role_map["112"]
    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/servers/{state.stoat_server_id}", payload=server)
        mocked.put(
            f"{STOAT_URL}/servers/{state.stoat_server_id}/permissions/{first_role}", payload={}
        )
        mocked.put(f"{STOAT_URL}/servers/{state.stoat_server_id}/permissions/default", payload={})
        mocked.patch(f"{STOAT_URL}/servers/{state.stoat_server_id}/roles/ranks", payload={})
        async with aiohttp.ClientSession() as session:
            with pytest.raises(PermissionSafetyError) as stopped:
                if owner == "role":
                    await structure_module.apply_role_permissions(
                        session,
                        _make_config(tmp_path),
                        state,
                        first_role,
                        PermissionPair(0, 0),
                        "first",
                        phase="roles",
                    )
                elif owner == "default":
                    await structure_module._apply_server_default_permissions(
                        session, _make_config(tmp_path), state, 0
                    )
                else:
                    await structure_module._apply_role_ordering(
                        session,
                        _make_config(tmp_path),
                        state,
                        [DCERole("112", "first", position=1), DCERole("113", "second", position=2)],
                        lambda event: None,
                    )
        assert not [method for method, _ in mocked.requests if method in {"PUT", "PATCH"}]
    assert stopped.value.outcome.stage == "application"
    assert stopped.value.outcome.effects == "none_confirmed"
    assert not runtime.ready and runtime.stopped


@pytest.mark.parametrize("owner", ["role", "default", "rank"])
@pytest.mark.parametrize("change", ["server", "service"])
async def test_dependent_permission_writer_refuses_changed_destination_before_requests(
    tmp_path, owner, change
):
    from discord_ferry.errors import PermissionSafetyError

    state, _ = await _dependent_permission_state(tmp_path, planned_order=owner == "rank")
    config = _make_config(tmp_path)
    if change == "server":
        state.stoat_server_id = "01J5T000000000000000099999"
    else:
        config = _make_config(tmp_path, stoat_url="https://other-target.test")
    role_id = state.role_map["112"]
    grants = (1 << 20) | (1 << 22)
    with aioresponses() as mocked:
        async with aiohttp.ClientSession() as session:
            with pytest.raises(PermissionSafetyError) as caught:
                if owner == "role":
                    await structure_module.apply_role_permissions(
                        session,
                        config,
                        state,
                        role_id,
                        PermissionPair(grants, 0),
                        "role",
                        phase="roles",
                    )
                elif owner == "default":
                    await structure_module._apply_server_default_permissions(
                        session, config, state, grants
                    )
                else:
                    await structure_module._apply_role_ordering(
                        session,
                        config,
                        state,
                        [DCERole("112", "A", position=1), DCERole("113", "B", position=2)],
                        lambda event: None,
                    )
        assert not mocked.requests
    assert caught.value.outcome.effects == "none_confirmed"
    assert caught.value.outcome.stage == "application"


@pytest.mark.parametrize("owner", ["role", "default", "rank"])
@pytest.mark.parametrize("result", ["accepted", "rejected", "cancelled", "unexpected"])
async def test_dependent_permission_mutations_revoke_authority_before_dispatch(
    tmp_path, owner, result
):
    from discord_ferry.errors import PermissionSafetyError

    state, server = await _dependent_permission_state(tmp_path, planned_order=owner == "rank")
    runtime = state.permission_runtime
    config = _make_config(tmp_path, upload_delay=0)
    first_role, second_role = state.role_map.values()
    bodies = []

    def mutation(_url, **kwargs):
        assert not runtime.ready, "A dependent proof survived until permission dispatch"
        assert runtime.effects == "changes_possible"
        bodies.append(kwargs["json"])
        if result == "cancelled":
            raise asyncio.CancelledError()
        if result == "unexpected":
            raise RuntimeError("synthetic mutation failure")
        return CallbackResult(status=403 if result == "rejected" else 200, payload={})

    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/servers/{state.stoat_server_id}", payload=server, repeat=True)
        mocked.put(
            f"{STOAT_URL}/servers/{state.stoat_server_id}/permissions/{first_role}",
            callback=mutation,
        )
        mocked.put(
            f"{STOAT_URL}/servers/{state.stoat_server_id}/permissions/default", callback=mutation
        )
        mocked.patch(f"{STOAT_URL}/servers/{state.stoat_server_id}/roles/ranks", callback=mutation)
        async with aiohttp.ClientSession() as session:

            async def apply():
                if owner == "role":
                    await structure_module.apply_role_permissions(
                        session,
                        config,
                        state,
                        first_role,
                        PermissionPair(server["default_permissions"], 0),
                        "first",
                        phase="roles",
                    )
                elif owner == "default":
                    operation = getattr(structure_module, "_apply_server_default_permissions", None)
                    assert callable(operation), "Server-default authority boundary is missing"
                    await operation(session, config, state, server["default_permissions"])
                else:
                    await _apply_role_ordering(
                        session,
                        config,
                        state,
                        [DCERole("112", "first", position=1), DCERole("113", "second", position=2)],
                        lambda event: None,
                    )

            if result == "accepted":
                await apply()
            else:
                expected = (
                    asyncio.CancelledError if result == "cancelled" else PermissionSafetyError
                )
                with pytest.raises(expected):
                    await apply()
    assert len(bodies) == 1
    expected_payload = (
        {"ranks": [second_role, first_role]}
        if owner == "rank"
        else {
            "permissions": server["default_permissions"]
            if owner == "default"
            else {"allow": server["default_permissions"], "deny": 0}
        }
    )
    assert bodies[0] == expected_payload
    assert not runtime.ready and not runtime.outcome.verified
    assert not state.warnings
    if result == "accepted":
        assert not runtime.stopped and runtime.effects == "changes_confirmed"
    else:
        assert runtime.stopped and runtime.effects == "changes_possible"
        assert runtime.outcome.reason == (
            "interrupted" if result == "cancelled" else "write_uncertain"
        )


@pytest.mark.parametrize("owner", ["role", "default", "rank"])
async def test_shared_terminal_stop_during_mutation_remains_primary(tmp_path, owner):
    from discord_ferry.errors import PermissionSafetyError

    state, server = await _dependent_permission_state(tmp_path, planned_order=owner == "rank")
    runtime = state.permission_runtime
    config = _make_config(tmp_path, upload_delay=0)
    first_role = next(iter(state.role_map.values()))
    errors = []

    def accepted_after_stop(_url, **_kwargs):
        errors.append(runtime.stop("unverified", stage="recheck"))
        return CallbackResult(payload={})

    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/servers/{state.stoat_server_id}", payload=server, repeat=True)
        mocked.put(
            f"{STOAT_URL}/servers/{state.stoat_server_id}/permissions/{first_role}",
            callback=accepted_after_stop,
        )
        mocked.put(
            f"{STOAT_URL}/servers/{state.stoat_server_id}/permissions/default",
            callback=accepted_after_stop,
        )
        mocked.patch(
            f"{STOAT_URL}/servers/{state.stoat_server_id}/roles/ranks", callback=accepted_after_stop
        )
        async with aiohttp.ClientSession() as session:
            for _attempt in range(2):
                with pytest.raises(PermissionSafetyError) as caught:
                    if owner == "role":
                        await structure_module.apply_role_permissions(
                            session,
                            config,
                            state,
                            first_role,
                            PermissionPair(server["default_permissions"], 0),
                            "first",
                            phase="roles",
                        )
                    elif owner == "default":
                        await structure_module._apply_server_default_permissions(
                            session, config, state, server["default_permissions"]
                        )
                    else:
                        await _apply_role_ordering(
                            session,
                            config,
                            state,
                            [
                                DCERole("112", "first", position=1),
                                DCERole("113", "second", position=2),
                            ],
                            lambda event: None,
                        )
                assert caught.value is errors[0]
    assert len(errors) == 1
    assert not runtime.ready and runtime.effects == "changes_possible"
    assert runtime.outcome is errors[0].outcome


@pytest.mark.parametrize("failure", ["rejected", "cancelled", "unexpected"])
async def test_rank_context_failure_clears_authority_before_any_write(tmp_path, failure):
    from discord_ferry.errors import PermissionSafetyError

    state, _ = await _dependent_permission_state(tmp_path)
    runtime = state.permission_runtime
    with aioresponses() as mocked:
        url = f"{STOAT_URL}/servers/{state.stoat_server_id}"
        if failure == "rejected":
            mocked.get(url, status=403, payload={"type": "Forbidden"})
        else:
            error = (
                asyncio.CancelledError()
                if failure == "cancelled"
                else RuntimeError("synthetic read failure")
            )
            mocked.get(url, exception=error)
        async with aiohttp.ClientSession() as session:
            expected = asyncio.CancelledError if failure == "cancelled" else PermissionSafetyError
            with pytest.raises(expected):
                await _apply_role_ordering(
                    session,
                    _make_config(tmp_path),
                    state,
                    [DCERole("112", "first", position=1), DCERole("113", "second", position=2)],
                    lambda event: None,
                )
    assert all(method == "GET" for method, _ in mocked.requests)
    assert runtime.stopped and not runtime.ready
    assert runtime.outcome.stage == "recheck"
    assert runtime.outcome.effects == "none_confirmed"
    assert not state.warnings


@pytest.mark.parametrize("owner", ["role", "default", "rank"])
async def test_dependent_permission_preview_dispatches_no_mutation(tmp_path, monkeypatch, owner):
    state, server = await _dependent_permission_state(tmp_path)
    runtime = state.permission_runtime
    config = _make_config(tmp_path, dry_run=True)
    setter = AsyncMock(return_value={})
    reader = AsyncMock(return_value=server)
    monkeypatch.setattr(structure_module, "api_set_role_permissions", setter)
    monkeypatch.setattr(structure_module, "api_set_server_default_permissions", setter)
    monkeypatch.setattr(structure_module, "api_edit_role_ranks", setter)
    monkeypatch.setattr(structure_module, "api_fetch_server", reader)
    if owner == "role":
        await structure_module.apply_role_permissions(
            None,
            config,
            state,
            next(iter(state.role_map.values())),
            PermissionPair(server["default_permissions"], 0),
            "first",
            phase="roles",
        )
    elif owner == "default":
        await structure_module._apply_server_default_permissions(
            None, config, state, server["default_permissions"]
        )
    else:
        await _apply_role_ordering(
            None,
            config,
            state,
            [DCERole("112", "first", position=1), DCERole("113", "second", position=2)],
            lambda event: None,
        )
    setter.assert_not_awaited()
    reader.assert_not_awaited()
    assert runtime.effects == "none_confirmed"


def _make_config(tmp_path: Path, **overrides: object) -> FerryConfig:
    defaults: dict[str, object] = {
        "export_dir": tmp_path,
        "stoat_url": STOAT_URL,
        "token": "tok",
        "output_dir": tmp_path,
    }
    defaults.update(overrides)
    return FerryConfig(**defaults)  # type: ignore[arg-type]


def _make_author(
    author_id: str = "u1",
    roles: list[DCERole] | None = None,
) -> DCEAuthor:
    return DCEAuthor(id=author_id, name="User", roles=roles or [])


def _make_message(
    msg_id: str = "m1",
    roles: list[DCERole] | None = None,
) -> DCEMessage:
    return DCEMessage(
        id=msg_id,
        type="Default",
        timestamp="2024-01-01T00:00:00Z",
        content="hello",
        author=_make_author(roles=roles),
    )


def _make_export(
    guild_id: str = "111",
    guild_name: str = "Test",
    guild_icon_url: str = "",
    channel_id: str = "222",
    channel_name: str = "general",
    channel_type: int = 0,
    category_id: str = "cat1",
    category: str = "General",
    is_thread: bool = False,
    parent_channel_name: str = "",
    messages: list[DCEMessage] | None = None,
    message_count: int = 0,
) -> DCEExport:
    guild = DCEGuild(id=guild_id, name=guild_name, icon_url=guild_icon_url)
    channel = DCEChannel(
        id=channel_id,
        type=channel_type,
        name=channel_name,
        category_id=category_id,
        category=category,
    )
    return DCEExport(
        guild=guild,
        channel=channel,
        messages=messages or [],
        message_count=message_count,
        is_thread=is_thread,
        parent_channel_name=parent_channel_name,
    )


def _collect_events(events: list[MigrationEvent]) -> list[str]:
    return [e.message for e in events]


# ---------------------------------------------------------------------------
# Phase 3: SERVER
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_creates_server(tmp_path: Path) -> None:
    """SERVER phase creates a new server and stores the ID in state."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState()
    exports = [_make_export()]

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/create",
            payload={"server": {"_id": "srv1", "name": "Test"}, "channels": []},
        )
        m.patch(f"{STOAT_URL}/servers/srv1", payload={}, repeat=True)

        await run_server(config, state, exports, events.append)

    assert state.stoat_server_id == "srv1"
    messages = _collect_events(events)
    assert any("srv1" in msg for msg in messages)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_creates_with_description_and_nsfw(tmp_path: Path) -> None:
    """SERVER sends metadata Stoat accepts in the initial create request."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState()
    exports = [_make_export()]

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        guild_description="A cosy server",
        guild_nsfw=True,
    )
    save_discord_metadata(meta, tmp_path)

    create_bodies: list[dict[str, object]] = []
    patch_bodies: list[dict[str, object]] = []

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/create",
            payload={"server": {"_id": "srv1", "name": "Test"}, "channels": []},
            callback=lambda url, **kwargs: create_bodies.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )
        m.patch(
            f"{STOAT_URL}/servers/srv1",
            payload={},
            repeat=True,
            callback=lambda url, **kwargs: patch_bodies.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )

        await run_server(config, state, exports, events.append)

    assert create_bodies == [{"name": "Test", "nsfw": True}]
    assert any(b.get("description") == "A cosy server" for b in patch_bodies)
    assert all("nsfw" not in body for body in patch_bodies)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_omits_empty_description(tmp_path: Path) -> None:
    """SERVER does not send an empty description."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState()
    exports = [_make_export()]

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        guild_description="",
        guild_nsfw=False,
    )
    save_discord_metadata(meta, tmp_path)

    patch_bodies: list[dict[str, object]] = []

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/create",
            payload={"server": {"_id": "srv1", "name": "Test"}, "channels": []},
        )
        m.patch(
            f"{STOAT_URL}/servers/srv1",
            payload={},
            repeat=True,
            callback=lambda url, **kwargs: patch_bodies.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )

        await run_server(config, state, exports, events.append)

    assert all("description" not in b for b in patch_bodies)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_meta_skipped_without_metadata(tmp_path: Path) -> None:
    """SERVER warns when no Discord metadata is available for description/NSFW."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState()
    exports = [_make_export()]

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/create",
            payload={"server": {"_id": "srv1", "name": "Test"}, "channels": []},
        )
        m.patch(f"{STOAT_URL}/servers/srv1", payload={}, repeat=True)

        await run_server(config, state, exports, events.append)

    assert any(w.get("type") == "server_meta_skipped" for w in state.warnings)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_uses_existing_server(tmp_path: Path) -> None:
    """SERVER phase uses config.server_id when set, no POST to create."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, server_id="existing-srv")
    state = MigrationState()
    exports = [_make_export()]

    with aioresponses() as m:
        m.get(f"{STOAT_URL}/servers/existing-srv", payload={"_id": "existing-srv"})
        m.patch(f"{STOAT_URL}/servers/existing-srv", payload={}, repeat=True)

        await run_server(config, state, exports, events.append)

    assert state.stoat_server_id == "existing-srv"
    messages = _collect_events(events)
    assert any("existing-srv" in msg for msg in messages)
    assert _deletes(m) == []


_SRV = stoat_id(5)
_GENERAL = stoat_id(1)


def _create_with_general(m: aioresponses) -> None:
    m.post(
        f"{STOAT_URL}/servers/create",
        payload={"server": {"_id": _SRV, "name": "Test"}, "channels": [{"_id": _GENERAL}]},
    )
    m.patch(f"{STOAT_URL}/servers/{_SRV}", payload={}, repeat=True)


def _deletes(m: aioresponses) -> list[str]:
    return [str(url) for (method, url) in m.requests if method == "DELETE"]


async def test_run_server_deletes_the_default_channel(
    tmp_path: Path, structure_binding_collaborator: MagicMock
) -> None:
    """#1203 SC-1.3, SC-1.6, SC-2.1. Saved first, deleted once, then cleared."""
    seen_on_disk: list[list[str]] = []

    def on_delete(url: object, **kwargs: object) -> CallbackResult:
        raw = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
        seen_on_disk.append(raw["default_channel_ids"])
        return CallbackResult(status=204)

    state = MigrationState()
    with aioresponses() as m:
        _create_with_general(m)
        m.delete(f"{STOAT_URL}/channels/{_GENERAL}", callback=on_delete)
        await run_server(_make_config(tmp_path), state, [_make_export()], lambda e: None)

    assert _deletes(m) == [f"{STOAT_URL}/channels/{_GENERAL}"]
    assert seen_on_disk == [[_GENERAL]]
    assert state.default_channel_ids == []
    assert load_state(tmp_path).default_channel_ids == []
    structure_binding_collaborator.note_write_confirmed.assert_called()


async def test_run_server_refused_default_delete_warns(
    tmp_path: Path, structure_binding_collaborator: MagicMock
) -> None:
    """#1203 SC-4.1. A 403 is a definite refusal: warn, keep the id, continue."""
    state = MigrationState()
    with aioresponses() as m:
        _create_with_general(m)
        m.delete(
            f"{STOAT_URL}/channels/{_GENERAL}", status=403, payload={"type": "MissingPermission"}
        )
        await run_server(_make_config(tmp_path), state, [_make_export()], lambda e: None)

    assert state.default_channel_ids == [_GENERAL]
    kinds = [w for w in state.warnings if w["type"] == "default_channel_delete_failed"]
    assert len(kinds) == 1
    assert _GENERAL in kinds[0]["message"]
    assert "MissingPermission" not in kinds[0]["message"]
    structure_binding_collaborator.note_write_rejected.assert_called_once()


@pytest.mark.parametrize("failure", ["status", "network"])
async def test_run_server_uncertain_default_delete_stops(
    tmp_path: Path,
    structure_binding_collaborator: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    """#1203 SC-4.2. A 500 or a dropped connection is uncertain: stop, keep the id."""
    monkeypatch.setattr("discord_ferry.migrator.api.asyncio.sleep", AsyncMock())
    structure_binding_collaborator.stop.return_value = PermissionSafetyError(
        MagicMock(reason="write_uncertain", stage="application", effects="changes_possible")
    )
    state = MigrationState()
    with aioresponses() as m:
        _create_with_general(m)
        url = f"{STOAT_URL}/channels/{_GENERAL}"
        if failure == "status":
            m.delete(url, status=500, repeat=True)
        else:
            m.delete(url, exception=aiohttp.ClientConnectionError(), repeat=True)
        with pytest.raises(PermissionSafetyError):
            await run_server(_make_config(tmp_path), state, [_make_export()], lambda e: None)

    structure_binding_collaborator.stop.assert_called_once_with(
        "write_uncertain", stage="application"
    )
    assert load_state(tmp_path).default_channel_ids == [_GENERAL]


async def test_run_server_dry_run_deletes_nothing(tmp_path: Path) -> None:
    """#1203 SC-1.5. A dry run returns before the permission runtime, so no binding fixture."""
    state = MigrationState()
    with aioresponses() as m:
        await run_server(
            _make_config(tmp_path, dry_run=True), state, [_make_export()], lambda e: None
        )
    assert m.requests == {}
    assert state.default_channel_ids == []


def _reuse(m: aioresponses, channel: dict[str, object] | None) -> None:
    m.get(f"{STOAT_URL}/servers/{_SRV}", payload={"_id": _SRV, "name": "Test"}, repeat=True)
    m.patch(f"{STOAT_URL}/servers/{_SRV}", payload={}, repeat=True)
    url = f"{STOAT_URL}/channels/{_GENERAL}"
    if channel is None:
        m.get(url, status=404, payload={"type": "NotFound"})
    else:
        m.get(url, payload=channel)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_retries_a_saved_default_channel(tmp_path: Path) -> None:
    """#1203 SC-2.2. Deleted on the next run, then never touched again."""
    state = MigrationState(stoat_server_id=_SRV, default_channel_ids=[_GENERAL])
    with aioresponses() as m:
        _reuse(m, {"_id": _GENERAL, "channel_type": "TextChannel"})
        m.delete(f"{STOAT_URL}/channels/{_GENERAL}", status=204)
        await run_server(_make_config(tmp_path), state, [_make_export()], lambda e: None)
    assert _deletes(m) == [f"{STOAT_URL}/channels/{_GENERAL}"]
    assert state.default_channel_ids == []

    with aioresponses() as again:
        _reuse(again, {"_id": _GENERAL})
        await run_server(_make_config(tmp_path), state, [_make_export()], lambda e: None)
    assert not [u for (_meth, u) in again.requests if "/channels/" in str(u)]


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_saved_default_channel_already_gone(tmp_path: Path) -> None:
    """#1203 SC-2.3. A 404 on the read clears the id with no delete and no warning."""
    state = MigrationState(stoat_server_id=_SRV, default_channel_ids=[_GENERAL])
    with aioresponses() as m:
        _reuse(m, None)
        await run_server(_make_config(tmp_path), state, [_make_export()], lambda e: None)
    assert _deletes(m) == []
    assert state.default_channel_ids == []
    assert not [w for w in state.warnings if "default_channel" in w["type"]]


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_keeps_a_used_default_channel(tmp_path: Path) -> None:
    """#1203 SC-2.4. A channel with messages now is left in place, and said so."""
    state = MigrationState(stoat_server_id=_SRV, default_channel_ids=[_GENERAL])
    with aioresponses() as m:
        _reuse(m, {"_id": _GENERAL, "last_message_id": stoat_id(9)})
        await run_server(_make_config(tmp_path), state, [_make_export()], lambda e: None)
    assert _deletes(m) == []
    assert state.default_channel_ids == []
    kept = [w for w in state.warnings if w["type"] == "default_channel_kept"]
    assert len(kept) == 1
    assert _GENERAL in kept[0]["message"]


async def test_run_server_interrupted_delete_completes_next_run(
    tmp_path: Path, structure_binding_collaborator: MagicMock
) -> None:
    """#1203 SC-I1. Stop on an uncertain delete, rerun from the saved state, same end."""
    structure_binding_collaborator.stop.return_value = PermissionSafetyError(
        MagicMock(reason="write_uncertain", stage="application", effects="changes_possible")
    )
    with aioresponses() as m:
        _create_with_general(m)
        m.delete(f"{STOAT_URL}/channels/{_GENERAL}", status=500)
        with pytest.raises(PermissionSafetyError):
            await run_server(
                _make_config(tmp_path), MigrationState(), [_make_export()], lambda e: None
            )

    resumed = load_state(tmp_path)
    assert resumed.default_channel_ids == [_GENERAL]
    with aioresponses() as m2:
        _reuse(m2, {"_id": _GENERAL})
        m2.delete(f"{STOAT_URL}/channels/{_GENERAL}", status=204)
        await run_server(_make_config(tmp_path), resumed, [_make_export()], lambda e: None)
    assert _deletes(m2) == [f"{STOAT_URL}/channels/{_GENERAL}"]
    assert resumed.default_channel_ids == []


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_warns_nsfw_cannot_apply_to_existing_server(tmp_path: Path) -> None:
    """SERVER warns when Stoat cannot apply NSFW to a reused server (#1168)."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, server_id="existing-srv")
    state = MigrationState()
    exports = [_make_export()]
    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        guild_nsfw=True,
    )
    save_discord_metadata(meta, tmp_path)
    patch_bodies: list[dict[str, object]] = []

    with aioresponses() as m:
        m.get(f"{STOAT_URL}/servers/existing-srv", payload={"_id": "existing-srv"})
        m.patch(
            f"{STOAT_URL}/servers/existing-srv",
            payload={},
            repeat=True,
            callback=lambda url, **kwargs: patch_bodies.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )

        await run_server(config, state, exports, events.append)

    assert any(w.get("type") == "server_nsfw_not_migrated" for w in state.warnings)
    assert all("nsfw" not in body for body in patch_bodies)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_truncates_long_guild_name(tmp_path: Path) -> None:
    """SERVER keeps an overlong guild name within Stoat's 32-character limit (#1182)."""
    config = _make_config(tmp_path)
    state = MigrationState()
    long_name = "s" * 33
    bodies: list[dict[str, object]] = []

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/create",
            payload={"server": {"_id": "srv1", "name": long_name[:32]}, "channels": []},
            callback=lambda url, **kwargs: bodies.append(kwargs.get("json", {})),  # type: ignore[misc]
        )
        m.patch(f"{STOAT_URL}/servers/srv1", payload={}, repeat=True)

        await run_server(config, state, [_make_export(guild_name=long_name)], lambda event: None)

    assert bodies[0]["name"] == long_name[:32]


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_uploads_icon(tmp_path: Path) -> None:
    """SERVER phase uploads the guild icon and applies it to the server.

    The icon is addressed relative to the export root, which is how every DCE
    export spells it. The assertions name the success event and require no
    warnings, because asserting only that some event mentions "icon" is also
    satisfied by a containment warning, and so this test passed while the icon
    was being rejected and nothing was uploaded.
    """
    events: list[MigrationEvent] = []
    icon_file = tmp_path / "media" / "icon.png"
    icon_file.parent.mkdir(parents=True)
    icon_file.write_bytes(_VALID_PNG)

    config = _make_config(tmp_path)
    state = MigrationState(autumn_url=AUTUMN_URL)
    exports = [_make_export(guild_icon_url="media/icon.png")]

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/create",
            payload={"server": {"_id": "srv1", "name": "Test"}, "channels": []},
        )
        m.post(f"{AUTUMN_URL}/icons", payload={"id": "icon-autumn-id"})
        m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"}, repeat=True)

        await run_server(config, state, exports, events.append)

    assert state.stoat_server_id == "srv1"
    assert _icon_warnings(state) == [], f"the icon was rejected: {_icon_warnings(state)}"
    assert any(e.message == "Applied server icon" for e in events)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_icon_upload_failure_is_non_fatal(tmp_path: Path) -> None:
    """SERVER phase logs a warning and continues if the icon upload fails."""
    events: list[MigrationEvent] = []
    icon_file = tmp_path / "media" / "icon.png"
    icon_file.parent.mkdir(parents=True)
    icon_file.write_bytes(_VALID_PNG)

    config = _make_config(tmp_path)
    state = MigrationState(autumn_url=AUTUMN_URL)
    exports = [_make_export(guild_icon_url="media/icon.png")]

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/create",
            payload={"server": {"_id": "srv1", "name": "Test"}, "channels": []},
        )
        m.post(f"{AUTUMN_URL}/icons", status=500)  # Autumn failure
        m.patch(f"{STOAT_URL}/servers/srv1", payload={}, repeat=True)

        # Should NOT raise — icon failure is non-fatal.
        await run_server(config, state, exports, events.append)

    assert state.stoat_server_id == "srv1"
    types = [w["type"] for w in state.warnings]
    assert "icon_upload_failed" in types, f"expected an upload failure, got {types}"
    assert "unsafe_media_path" not in types
    assert "icon_file_missing" not in types


def _mock_server_create_and_edit(m: aioresponses, *, icons: bool = False) -> None:
    """Register the server phase endpoints. The icons tag is opt-in.

    Leaving the Autumn icons endpoint unregistered is what makes "no upload was
    attempted" observable: an attempt would fail against an unmatched URL and
    surface as icon_upload_failed, so asserting that type is absent proves the
    upload never happened rather than merely that it did not succeed.
    """
    m.post(
        f"{STOAT_URL}/servers/create",
        payload={"server": {"_id": "srv1", "name": "Test"}, "channels": []},
    )
    if icons:
        m.post(f"{AUTUMN_URL}/icons", payload={"id": "icon-autumn-id"})
    m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"}, repeat=True)


def _icon_setup(
    tmp_path: Path, icon_url: str
) -> tuple[FerryConfig, MigrationState, list[DCEExport]]:
    config = _make_config(tmp_path)
    state = MigrationState(autumn_url=AUTUMN_URL)
    exports = [_make_export(guild_icon_url=icon_url)]
    return config, state, exports


_ICON_WARNING_TYPES = frozenset({"unsafe_media_path", "icon_file_missing", "icon_upload_failed"})


def _icon_warnings(state: MigrationState) -> list[dict[str, str]]:
    """Only the warnings that concern the guild icon.

    The server phase also appends server_meta_skipped when Discord metadata is
    absent, which these tests do not provide, so asserting on state.warnings
    directly fails on a warning that has nothing to do with the icon.
    """
    return [w for w in state.warnings if w["type"] in _ICON_WARNING_TYPES]


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_absolute_icon_path_is_rejected(tmp_path: Path) -> None:
    """An absolute iconUrl is refused even when the file exists (#1041, SC-1.2)."""
    events: list[MigrationEvent] = []
    outside = tmp_path.parent / "outside-icon.png"
    outside.write_bytes(b"OUTSIDE-MARKER")
    config, state, exports = _icon_setup(tmp_path, str(outside))

    with aioresponses() as m:
        _mock_server_create_and_edit(m)
        await run_server(config, state, exports, events.append)

    types = [w["type"] for w in state.warnings]
    assert "unsafe_media_path" in types
    assert "icon_upload_failed" not in types, "an upload was attempted"
    assert not any(e.message == "Applied server icon" for e in events)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_traversal_icon_path_is_rejected(tmp_path: Path) -> None:
    """A ../ iconUrl is refused even when it resolves to a real file (#1041, SC-1.3)."""
    events: list[MigrationEvent] = []
    outside = tmp_path.parent / "outside-icon.png"
    outside.write_bytes(b"OUTSIDE-MARKER")
    config, state, exports = _icon_setup(tmp_path, "../outside-icon.png")

    with aioresponses() as m:
        _mock_server_create_and_edit(m)
        await run_server(config, state, exports, events.append)

    types = [w["type"] for w in state.warnings]
    assert "unsafe_media_path" in types
    assert "icon_upload_failed" not in types, "an upload was attempted"
    assert not any(e.message == "Applied server icon" for e in events)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_symlinked_icon_escaping_root_is_rejected(
    tmp_path: Path,
) -> None:
    """A symlink inside the export that points outside is refused (#1041, SC-1.4)."""
    events: list[MigrationEvent] = []
    outside = tmp_path.parent / "outside-icon.png"
    outside.write_bytes(b"OUTSIDE-MARKER")
    media = tmp_path / "media"
    media.mkdir()
    (media / "icon.png").symlink_to(outside)
    config, state, exports = _icon_setup(tmp_path, "media/icon.png")

    with aioresponses() as m:
        _mock_server_create_and_edit(m)
        await run_server(config, state, exports, events.append)

    types = [w["type"] for w in state.warnings]
    assert "unsafe_media_path" in types
    assert "icon_upload_failed" not in types, "an upload was attempted"


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_missing_icon_file_warns_icon_file_missing(
    tmp_path: Path,
) -> None:
    """A named icon that is absent warns instead of being skipped (#1041, SC-3.2)."""
    events: list[MigrationEvent] = []
    config, state, exports = _icon_setup(tmp_path, "media/icon.png")

    with aioresponses() as m:
        _mock_server_create_and_edit(m)
        await run_server(config, state, exports, events.append)

    warns = [w for w in state.warnings if w["type"] == "icon_file_missing"]
    assert len(warns) == 1
    assert warns[0]["phase"] == "server"
    assert "media/icon.png" in warns[0]["message"]
    assert "Stoat server settings" in warns[0]["message"]
    assert "icon_upload_failed" not in [w["type"] for w in state.warnings]


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_icon_directory_warns_and_does_not_upload(
    tmp_path: Path,
) -> None:
    """A directory where the icon should be warns and never uploads (#1041, SC-3.3)."""
    events: list[MigrationEvent] = []
    (tmp_path / "media" / "icon.png").mkdir(parents=True)
    config, state, exports = _icon_setup(tmp_path, "media/icon.png")

    with aioresponses() as m:
        _mock_server_create_and_edit(m)
        await run_server(config, state, exports, events.append)

    types = [w["type"] for w in state.warnings]
    assert "icon_file_missing" in types
    assert "icon_upload_failed" not in types, "a directory reached the uploader"


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_remote_icon_url_is_skipped_without_a_missing_warning(
    tmp_path: Path,
) -> None:
    """A remote spelling is not a local file and is not reported missing (#1041, SC-3.5).

    contained_media_path joins a remote spelling to <root>/https:/... and
    is_media_escape calls that contained, so an is_file gate alone would tell the
    operator a file is missing that was never in the export.
    """
    events: list[MigrationEvent] = []
    config, state, exports = _icon_setup(tmp_path, "https://example.com/icon.png")

    with aioresponses() as m:
        _mock_server_create_and_edit(m)
        await run_server(config, state, exports, events.append)

    types = [w["type"] for w in state.warnings]
    assert "icon_file_missing" not in types
    assert "unsafe_media_path" not in types
    assert "icon_upload_failed" not in types
    assert not any(e.message == "Applied server icon" for e in events)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_empty_icon_url_warns_nothing(tmp_path: Path) -> None:
    """An export with no icon is not reported as defective (#1041, SC-3.1)."""
    events: list[MigrationEvent] = []
    config, state, exports = _icon_setup(tmp_path, "")

    with aioresponses() as m:
        _mock_server_create_and_edit(m)
        await run_server(config, state, exports, events.append)

    assert _icon_warnings(state) == []


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_icon_warning_bounds_a_hostile_spelling(
    tmp_path: Path,
) -> None:
    """The raw spelling is repr-escaped and length-bounded (#1041, SC-2.4).

    migration_report.md applies secret masking only and strips no control
    characters, so the escaping has to happen where the message is written.
    """
    events: list[MigrationEvent] = []
    hostile = "../" + "\x1b[31m" + "[bold]" + "x" * 4000 + "\n"
    config, state, exports = _icon_setup(tmp_path, hostile)

    with aioresponses() as m:
        _mock_server_create_and_edit(m)
        await run_server(config, state, exports, events.append)

    warns = [w for w in state.warnings if w["type"] == "unsafe_media_path"]
    assert len(warns) == 1
    message = warns[0]["message"]
    assert "\x1b" not in message, "a raw escape byte reached the warning"
    assert "\n" not in message, "a raw newline reached the warning"
    assert len(message) < 400, "an unbounded iconUrl inflated the warning"
    assert "tok" not in message, "the token leaked into the warning"
    assert "\u2014" not in message, "an em dash reached the warning"


_HOSTILE_GUILD_NAMES = {
    "newline": "Evil\nGuild",
    "ansi": "Evil\x1b[31mGuild",
    "nul": "Evil\x00Guild",
    "c0_bell_and_carriage_return": "Evil\x07\rGuild",
    "rich_markup": "[bold red]x[/]",
}


@pytest.mark.parametrize("label", sorted(_HOSTILE_GUILD_NAMES))
@pytest.mark.parametrize("case", ["unsafe_media_path", "icon_file_missing"])
@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_icon_warning_escapes_a_hostile_guild_name(
    tmp_path: Path, case: str, label: str
) -> None:
    """The export guild name is repr-escaped and bounded in the icon warnings (#1080).

    migration_report.md applies secret masking only and strips no control
    characters, so a guild name with a newline or an escape byte has to be
    escaped where the message is built. The same text reaches the event stream.
    """
    guild_name = _HOSTILE_GUILD_NAMES[label]
    icon_url = "../outside-icon.png" if case == "unsafe_media_path" else "media/icon.png"
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(autumn_url=AUTUMN_URL)
    exports = [_make_export(guild_name=guild_name, guild_icon_url=icon_url)]

    with aioresponses() as m:
        _mock_server_create_and_edit(m)
        await run_server(config, state, exports, events.append)

    warns = [w for w in state.warnings if w["type"] == case]
    assert len(warns) == 1
    icon_events = [e.message for e in events if e.status == "warning" and "Guild icon" in e.message]
    assert len(icon_events) == 1
    texts = [warns[0]["message"], *icon_events]
    for text in texts:
        assert not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text), (
            f"a raw control character reached the text: {text!r}"
        )
        assert repr(guild_name) in text, "the name is not shown in its escaped spelling"


@pytest.mark.parametrize("case", ["unsafe_media_path", "icon_file_missing"])
@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_icon_warning_bounds_a_long_guild_name(tmp_path: Path, case: str) -> None:
    """An unbounded guild name does not inflate the icon warning (#1080)."""
    icon_url = "../outside-icon.png" if case == "unsafe_media_path" else "media/icon.png"
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(autumn_url=AUTUMN_URL)
    exports = [_make_export(guild_name="G" * 5000, guild_icon_url=icon_url)]

    with aioresponses() as m:
        _mock_server_create_and_edit(m)
        await run_server(config, state, exports, events.append)

    warns = [w for w in state.warnings if w["type"] == case]
    assert len(warns) == 1
    assert len(warns[0]["message"]) < 500, "an unbounded guild name inflated the warning"
    assert all(len(e.message) < 500 for e in events if e.status == "warning")


@pytest.mark.parametrize("case", ["unsafe_media_path", "icon_file_missing"])
@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_icon_warning_keeps_an_ordinary_guild_name(
    tmp_path: Path, case: str
) -> None:
    """An ordinary guild name still appears, unchanged, in the icon warnings (#1080)."""
    icon_url = "../outside-icon.png" if case == "unsafe_media_path" else "media/icon.png"
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(autumn_url=AUTUMN_URL)
    exports = [_make_export(guild_name="Cafe Nordscope", guild_icon_url=icon_url)]

    with aioresponses() as m:
        _mock_server_create_and_edit(m)
        await run_server(config, state, exports, events.append)

    warns = [w for w in state.warnings if w["type"] == case]
    assert len(warns) == 1
    assert "Cafe Nordscope" in warns[0]["message"]
    assert any("Cafe Nordscope" in e.message for e in events if e.status == "warning")


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_icon_uploads_from_a_foreign_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The icon resolves against export_dir, not the process cwd (#1041, SC-1.5).

    This is the regression that stayed invisible. Pre-fix source resolved the
    relative spelling against the cwd, so a real export uploaded its icon only
    when ferry happened to run from inside the export folder.
    """
    events: list[MigrationEvent] = []
    icon_file = tmp_path / "media" / "icon.png"
    icon_file.parent.mkdir(parents=True)
    icon_file.write_bytes(_VALID_PNG)
    elsewhere = tmp_path.parent / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    config, state, exports = _icon_setup(tmp_path, "media/icon.png")

    with aioresponses() as m:
        _mock_server_create_and_edit(m, icons=True)
        await run_server(config, state, exports, events.append)

    assert _icon_warnings(state) == [], f"the icon was rejected: {_icon_warnings(state)}"
    assert any(e.message == "Applied server icon" for e in events)


# ---------------------------------------------------------------------------
# Phase 4: ROLES
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_creates_roles(role_ordering_only, tmp_path: Path) -> None:
    """ROLES phase creates roles found in message authors."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    role_a = DCERole(id="r1", name="Admin")
    role_b = DCERole(id="r2", name="Mod")
    msg1 = _make_message("m1", roles=[role_a])
    msg2 = _make_message("m2", roles=[role_b])
    exports = [_make_export(messages=[msg1, msg2])]

    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Admin"})
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r2", "name": "Mod"})
        m.get(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1", "roles": {}})

        await run_roles(config, state, exports, events.append)

    assert state.role_map == {"r1": "stoat-r1", "r2": "stoat-r2"}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_deduplicates(tmp_path: Path) -> None:
    """ROLES phase creates each unique role only once even if it appears in multiple messages."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    role = DCERole(id="r1", name="Admin")
    msg1 = _make_message("m1", roles=[role])
    msg2 = _make_message("m2", roles=[role])
    exports = [_make_export(messages=[msg1, msg2])]

    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Admin"})

        await run_roles(config, state, exports, events.append)

    assert len(state.role_map) == 1
    assert state.role_map["r1"] == "stoat-r1"


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_colour_conversion(tmp_path: Path) -> None:
    """ROLES phase sends a CSS string for role colour (British spelling)."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    role = DCERole(id="r1", name="Admin", color="#FF5733")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]

    patch_body: dict[str, object] = {}

    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Admin"})
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/stoat-r1",
            payload={},
            callback=lambda url, **kwargs: patch_body.update(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )

        await run_roles(config, state, exports, events.append)

    assert patch_body.get("colour") == "#FF5733"


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_skips_everyone(tmp_path: Path) -> None:
    """ROLES phase skips the @everyone role (role ID equals guild ID)."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    # Role ID matches guild ID — should be skipped.
    everyone = DCERole(id="111", name="@everyone")
    exports = [_make_export(guild_id="111", messages=[_make_message("m1", roles=[everyone])])]

    with aioresponses():
        # No POST expected — if one fires aioresponses will raise.
        await run_roles(config, state, exports, events.append)

    assert state.role_map == {}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_applies_hoist_when_metadata_present(tmp_path: Path) -> None:
    """ROLES sends hoist even for a role with no colour and position 0."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    role = DCERole(id="r1", name="Mods")  # no colour, position defaults to 0
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        role_metadata={"r1": RoleMeta(hoist=True, position=0)},
    )
    save_discord_metadata(meta, tmp_path)

    patch_bodies: list[dict[str, object]] = []

    with aioresponses() as m:
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Mods"})
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/stoat-r1",
            payload={},
            repeat=True,
            callback=lambda url, **kwargs: patch_bodies.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )
        m.put(f"{STOAT_URL}/servers/srv1/permissions/stoat-r1", payload={}, repeat=True)

        await run_roles(config, state, exports, events.append)

    assert any(body.get("hoist") is True for body in patch_bodies)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_hoist_skipped_without_metadata(tmp_path: Path) -> None:
    """ROLES emits a hoist-skipped warning when no Discord metadata is present."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    role = DCERole(id="r1", name="Mods")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]

    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Mods"})

        await run_roles(config, state, exports, events.append)

    assert any(w.get("type") == "hoist_skipped" for w in state.warnings)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_batch2_fields_skip_without_metadata(channel_attributes_only, tmp_path: Path) -> None:
    """S5 graceful-degrade: channels + roles emit batch-2 skip warnings without metadata.

    With no discord_metadata.json present, run_channels and run_roles must complete
    (populating channel_map/role_map) and emit one-time skip warnings for the batch-2
    fields: slowmode_skipped, user_limit_skipped (channels) and role_icon_skipped (roles).
    """
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    role = DCERole(id="r1", name="Mods")
    exports = [
        _make_export(
            channel_id="ch1",
            channel_name="general",
            category_id="",
            messages=[_make_message("m1", roles=[role])],
        )
    ]

    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Mods"})
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "stoat-ch1", "name": "general"},
        )

        await run_roles(config, state, exports, events.append)
        await run_channels(config, state, exports, events.append)

    # Migration completed: maps populated.
    assert state.role_map.get("r1") == "stoat-r1"
    assert state.channel_map.get("ch1") == "stoat-ch1"

    warning_types = [w.get("type") for w in state.warnings]
    assert "role_icon_skipped" in warning_types
    assert "slowmode_skipped" in warning_types
    assert "user_limit_skipped" in warning_types
    # v2.3.0 hoist_skipped still fires alongside the new role_icon_skipped.
    assert "hoist_skipped" in warning_types
    # One-time warnings, not per-item.
    assert warning_types.count("slowmode_skipped") == 1
    assert warning_types.count("user_limit_skipped") == 1
    assert warning_types.count("role_icon_skipped") == 1


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_image_icon_uploaded_and_folded(tmp_path: Path) -> None:
    """ROLES downloads an image role icon, uploads to Autumn, folds icon into edit."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1", autumn_url=AUTUMN_URL)

    role = DCERole(id="r1", name="VIP")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        role_metadata={"r1": RoleMeta(hoist=True, position=0, icon_hash="abc")},
    )
    save_discord_metadata(meta, tmp_path)

    patch_bodies: list[dict[str, object]] = []

    with (
        aioresponses() as m,
        patch(
            "discord_ferry.migrator.structure.download_role_icon",
            new=AsyncMock(return_value=b"PNGDATA"),
        ),
        patch(
            "discord_ferry.migrator.structure.upload_to_autumn",
            new=AsyncMock(return_value="autumn-id"),
        ),
    ):
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "VIP"})
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/stoat-r1",
            payload={},
            repeat=True,
            callback=lambda url, **kwargs: patch_bodies.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )
        m.put(f"{STOAT_URL}/servers/srv1/permissions/stoat-r1", payload={}, repeat=True)

        await run_roles(config, state, exports, events.append)

    assert any(body.get("icon") == "autumn-id" for body in patch_bodies)
    assert state.native_fidelity_counts.get("role_icons") == 1


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_emoji_icon_skipped_with_warning(tmp_path: Path) -> None:
    """ROLES skips an emoji-only role icon with a warning and no icon kwarg."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1", autumn_url=AUTUMN_URL)

    role = DCERole(id="r1", name="Fire")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        role_metadata={"r1": RoleMeta(hoist=False, position=0, unicode_emoji="🔥")},
    )
    save_discord_metadata(meta, tmp_path)

    patch_bodies: list[dict[str, object]] = []

    with (
        aioresponses() as m,
        patch(
            "discord_ferry.migrator.structure.download_role_icon",
            new=AsyncMock(return_value=b"PNGDATA"),
        ) as mock_download,
    ):
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Fire"})
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/stoat-r1",
            payload={},
            repeat=True,
            callback=lambda url, **kwargs: patch_bodies.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )
        m.put(f"{STOAT_URL}/servers/srv1/permissions/stoat-r1", payload={}, repeat=True)

        await run_roles(config, state, exports, events.append)

    assert any(w.get("type") == "role_icon_skipped" for w in state.warnings)
    assert all("icon" not in body for body in patch_bodies)
    mock_download.assert_not_called()


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_icon_upload_error_is_token_safe(tmp_path: Path) -> None:
    """A failed icon upload never leaks the HTTP body and preserves hoist/rank."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1", autumn_url=AUTUMN_URL)

    role = DCERole(id="r1", name="VIP", position=3)
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        role_metadata={"r1": RoleMeta(hoist=True, position=0, icon_hash="abc")},
    )
    save_discord_metadata(meta, tmp_path)

    patch_bodies: list[dict[str, object]] = []
    upload_error = AutumnUploadError("Upload failed with status 500: x-session-token=SECRET")

    with (
        aioresponses() as m,
        patch(
            "discord_ferry.migrator.structure.download_role_icon",
            new=AsyncMock(return_value=b"PNGDATA"),
        ),
        patch(
            "discord_ferry.migrator.structure.upload_to_autumn",
            new=AsyncMock(side_effect=upload_error),
        ),
    ):
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "VIP"})
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/stoat-r1",
            payload={},
            repeat=True,
            callback=lambda url, **kwargs: patch_bodies.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )
        m.put(f"{STOAT_URL}/servers/srv1/permissions/stoat-r1", payload={}, repeat=True)

        await run_roles(config, state, exports, events.append)

    for w in state.warnings:
        msg = str(w.get("message", ""))
        assert "SECRET" not in msg
        assert "x-session-token" not in msg
    # The role still receives hoist despite the failed icon; no icon kwarg leaks.
    assert any(body.get("hoist") is True for body in patch_bodies)
    assert all("icon" not in body for body in patch_bodies)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_a_server_disconnect_degrades_rather_than_aborting(tmp_path: Path) -> None:
    """SC-135-35. Killing: forgetting to widen structure.py:403.

    Aimed at ServerDisconnectedError, NOT a proxy 403. Task 7 already converts a
    proxy 403 into AutumnUploadError at autumn.py, which :403 catches, so a
    proxy-403 test passes without the widening and grades nothing.

    Reachable: ServerDisconnectedError -> ServerConnectionError ->
    ClientConnectionError -> ClientError, with no OSError, so
    (AutumnUploadError, OSError) misses it and it aborts the roles phase.
    """
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1", autumn_url=AUTUMN_URL)
    role = DCERole(id="r1", name="Mods")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]
    save_discord_metadata(
        DiscordMetadata(
            guild_id="111",
            fetched_at="t",
            server_default_permissions=0,
            role_permissions={},
            channel_metadata={},
            role_metadata={"r1": RoleMeta(hoist=True, position=0, icon_hash="abc123")},
        ),
        tmp_path,
    )
    with (
        aioresponses() as m,
        patch(
            "discord_ferry.migrator.structure.download_role_icon",
            new=AsyncMock(return_value=_VALID_PNG),
        ),
    ):
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Mods"})
        m.post(f"{AUTUMN_URL}/icons", exception=aiohttp.ServerDisconnectedError(), repeat=True)
        m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-r1", payload={}, repeat=True)
        m.put(f"{STOAT_URL}/servers/srv1/permissions/stoat-r1", payload={}, repeat=True)
        await run_roles(config, state, exports, events.append)  # must NOT raise

    assert any(w.get("type") == "role_icon_upload_failed" for w in state.warnings)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_truncates_long_name(tmp_path: Path) -> None:
    """ROLES phase truncates role names exceeding 32 characters."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    long_name = "a" * 50
    role = DCERole(id="r1", name=long_name)
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]

    created_names: list[str] = []

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/roles",
            payload={"id": "stoat-r1", "name": long_name[:32]},
            callback=lambda url, **kwargs: created_names.append(  # type: ignore[misc]
                (kwargs.get("json") or {}).get("name", "")
            ),
        )

        await run_roles(config, state, exports, events.append)

    assert len(created_names) == 1
    assert len(created_names[0]) == 32


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_colour_without_hash(tmp_path: Path) -> None:
    """ROLES phase handles colour strings without a leading '#'."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    role = DCERole(id="r1", name="Admin", color="FF5733")  # no leading #
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]

    patch_body: dict[str, object] = {}

    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Admin"})
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/stoat-r1",
            payload={},
            callback=lambda url, **kwargs: patch_body.update(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )

        await run_roles(config, state, exports, events.append)

    assert patch_body.get("colour") == "#FF5733"


# ---------------------------------------------------------------------------
# Phase 4: ROLES — live role discovery (union sourcing)
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_live_only_role_is_created(role_ordering_only, tmp_path: Path) -> None:
    """A live role absent from every export author is still created via the union."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    # Export author posts under r1 only; r2 exists live but nobody posted under it.
    role_a = DCERole(id="r1", name="Admin")
    exports = [_make_export(messages=[_make_message("m1", roles=[role_a])])]

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        role_metadata={
            "r1": RoleMeta(name="Admin", position=0),
            "r2": RoleMeta(name="LiveOnly", position=1),
        },
    )
    save_discord_metadata(meta, tmp_path)

    created_names: list[str] = []

    with aioresponses() as m:
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        m.post(
            f"{STOAT_URL}/servers/srv1/roles",
            payload={"id": "stoat-r1", "name": "Admin"},
            callback=lambda url, **kwargs: created_names.append(  # type: ignore[misc]
                kwargs.get("json", {}).get("name", "")
            ),
        )
        m.post(
            f"{STOAT_URL}/servers/srv1/roles",
            payload={"id": "stoat-r2", "name": "LiveOnly"},
            callback=lambda url, **kwargs: created_names.append(  # type: ignore[misc]
                kwargs.get("json", {}).get("name", "")
            ),
        )
        m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-r1", payload={}, repeat=True)
        m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-r2", payload={}, repeat=True)
        m.get(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1", "roles": {}})

        await run_roles(config, state, exports, events.append)

    assert "LiveOnly" in created_names
    # The union creates roles position-desc, so the FIFO mock id pairing is not
    # insertion-ordered; assert the live-only role is mapped to a created id.
    assert "r2" in state.role_map
    assert state.role_map["r2"] in {"stoat-r1", "stoat-r2"}
    assert set(state.role_map) == {"r1", "r2"}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_overlap_role_uses_live_name_color(tmp_path: Path) -> None:
    """A role in both export and live metadata uses the LIVE name/colour."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    # Export carries the stale name/no colour; live metadata wins.
    role = DCERole(id="r1", name="OldName")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        role_metadata={"r1": RoleMeta(name="NewName", color="#00ff00", position=0)},
    )
    save_discord_metadata(meta, tmp_path)

    created_names: list[str] = []
    patch_bodies: list[dict[str, object]] = []

    with aioresponses() as m:
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        m.post(
            f"{STOAT_URL}/servers/srv1/roles",
            payload={"id": "stoat-r1", "name": "NewName"},
            callback=lambda url, **kwargs: created_names.append(  # type: ignore[misc]
                kwargs.get("json", {}).get("name", "")
            ),
        )
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/stoat-r1",
            payload={},
            repeat=True,
            callback=lambda url, **kwargs: patch_bodies.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )

        await run_roles(config, state, exports, events.append)

    assert created_names == ["NewName"]
    assert any(body.get("colour") == "#00ff00" for body in patch_bodies)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_managed_role_not_created(tmp_path: Path) -> None:
    """A managed role (excluded at capture, absent from role_metadata) is not created."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    role = DCERole(id="r1", name="Admin")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]

    # role_metadata enumerates only non-managed roles; the managed "rbot" is absent.
    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        role_metadata={"r1": RoleMeta(name="Admin", position=0)},
    )
    save_discord_metadata(meta, tmp_path)

    created_ids: list[str] = []

    def _capture(url: object, **kwargs: object) -> None:
        name = kwargs.get("json", {}).get("name", "")  # type: ignore[union-attr]
        created_ids.append(name)

    with aioresponses() as m:
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        m.post(
            f"{STOAT_URL}/servers/srv1/roles",
            payload={"id": "stoat-r1", "name": "Admin"},
            callback=_capture,
        )
        m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-r1", payload={}, repeat=True)

        await run_roles(config, state, exports, events.append)

    assert created_ids == ["Admin"]
    assert state.role_map == {"r1": "stoat-r1"}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_structural_roles_counted_for_live_only(role_ordering_only, tmp_path: Path) -> None:
    """A live-only role (in role_metadata, absent from the export) increments
    native_fidelity_counts['structural_roles']; an overlap role does not."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    # r1 appears in the export (overlap); r2 is live-only (no member posted it).
    role = DCERole(id="r1", name="Member")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        role_metadata={
            "r1": RoleMeta(name="Member", position=1),
            "r2": RoleMeta(name="Ghost", position=0),
        },
    )
    save_discord_metadata(meta, tmp_path)

    with aioresponses() as m:
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        m.post(
            f"{STOAT_URL}/servers/srv1/roles",
            payload={"id": "stoat-r1", "name": "Member"},
        )
        m.post(
            f"{STOAT_URL}/servers/srv1/roles",
            payload={"id": "stoat-r2", "name": "Ghost"},
        )
        m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-r1", payload={}, repeat=True)
        m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-r2", payload={}, repeat=True)
        m.get(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1", "roles": {}})

        await run_roles(config, state, exports, events.append)

    # Both roles created; only the live-only r2 counts as structural.
    assert set(state.role_map) == {"r1", "r2"}
    assert state.native_fidelity_counts.get("structural_roles") == 1


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_structural_roles_zero_when_all_overlap(tmp_path: Path) -> None:
    """When every created role also appears in the export, no structural-role
    credit is recorded."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    role = DCERole(id="r1", name="Member")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        role_metadata={"r1": RoleMeta(name="Member", position=0)},
    )
    save_discord_metadata(meta, tmp_path)

    with aioresponses() as m:
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        m.post(
            f"{STOAT_URL}/servers/srv1/roles",
            payload={"id": "stoat-r1", "name": "Member"},
        )
        m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-r1", payload={}, repeat=True)

        await run_roles(config, state, exports, events.append)

    assert state.role_map == {"r1": "stoat-r1"}
    assert state.native_fidelity_counts.get("structural_roles") is None


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_no_token_fallback_unchanged(role_ordering_only, tmp_path: Path) -> None:
    """With no discord_metadata.json, the created set equals the export-derived set."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    role_a = DCERole(id="r1", name="Admin")
    role_b = DCERole(id="r2", name="Mod")
    exports = [
        _make_export(
            messages=[
                _make_message("m1", roles=[role_a]),
                _make_message("m2", roles=[role_b]),
            ]
        )
    ]

    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Admin"})
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r2", "name": "Mod"})
        m.get(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1", "roles": {}})

        await run_roles(config, state, exports, events.append)

    # Exactly the two export-derived roles, no live union.
    assert state.role_map == {"r1": "stoat-r1", "r2": "stoat-r2"}


# ---------------------------------------------------------------------------
# Phase 5: CATEGORIES
# ---------------------------------------------------------------------------


async def test_run_categories_creates_categories(tmp_path: Path) -> None:
    """CATEGORIES phase creates all unique categories found across exports."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    exports = [
        _make_export(channel_id="ch1", category_id="cat1", category="General"),
        _make_export(channel_id="ch2", category_id="cat2", category="Off-Topic"),
    ]

    patch_bodies: list[dict[str, object]] = []

    with aioresponses() as m:
        m.patch(
            f"{STOAT_URL}/servers/srv1",
            payload={"_id": "srv1", "categories": []},
            callback=lambda url, **kwargs: patch_bodies.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )

        await run_categories(config, state, exports, events.append)

    # Both Discord category IDs should be mapped to generated Stoat IDs.
    assert len(state.category_map) == 2
    assert "cat1" in state.category_map
    assert "cat2" in state.category_map
    # The PATCH body should contain exactly 2 categories.
    assert len(patch_bodies) == 1
    categories = patch_bodies[0].get("categories", [])
    assert len(categories) == 2  # type: ignore[arg-type]
    titles = {c["title"] for c in categories}  # type: ignore[union-attr]
    assert titles == {"General", "Off-Topic"}


async def test_run_categories_deduplicates(tmp_path: Path) -> None:
    """CATEGORIES phase creates each category only once even if multiple channels share it."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    exports = [
        _make_export(channel_id="ch1", category_id="cat1", category="General"),
        _make_export(channel_id="ch2", category_id="cat1", category="General"),
    ]

    patch_bodies: list[dict[str, object]] = []

    with aioresponses() as m:
        m.patch(
            f"{STOAT_URL}/servers/srv1",
            payload={"_id": "srv1", "categories": []},
            callback=lambda url, **kwargs: patch_bodies.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )

        await run_categories(config, state, exports, events.append)

    assert len(state.category_map) == 1
    assert "cat1" in state.category_map
    # The PATCH body should contain exactly 1 category.
    assert len(patch_bodies) == 1
    categories = patch_bodies[0].get("categories", [])
    assert len(categories) == 1  # type: ignore[arg-type]


async def test_run_categories_skips_empty(tmp_path: Path) -> None:
    """CATEGORIES phase skips exports with an empty category_id."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    exports = [_make_export(channel_id="ch1", category_id="", category="")]

    with aioresponses():
        # No POST expected.
        await run_categories(config, state, exports, events.append)

    assert state.category_map == {}


async def test_run_categories_skips_a_thread_parent_as_a_category(tmp_path: Path) -> None:
    """A thread's categoryId names its parent channel, not a Discord category."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    exports = [
        _make_export(channel_id="ch1", category_id="cat1", category="General"),
        _make_export(
            channel_id="thread1",
            category_id="ch1",
            category="general",
            is_thread=True,
            parent_channel_name="general",
        ),
    ]

    with aioresponses() as m:
        m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1", "categories": []})
        await run_categories(config, state, exports, events.append)

    assert set(state.category_map) == {"cat1"}
    assert state.category_names == {"cat1": "General"}


# ---------------------------------------------------------------------------
# Phase 6: CHANNELS
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_creates_channels(channel_attributes_only, tmp_path: Path) -> None:
    """CHANNELS phase creates channels and populates channel_map."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    exports = [_make_export(channel_id="ch1", channel_name="general", category_id="")]

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "stoat-ch1", "name": "general"},
        )

        await run_channels(config, state, exports, events.append)

    assert state.channel_map == {"ch1": "stoat-ch1"}
    messages = _collect_events(events)
    assert any("general" in msg for msg in messages)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_assigns_to_categories(channel_attributes_only, tmp_path: Path) -> None:
    """CHANNELS phase PATCHes the server with categories containing the stoat channel IDs."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    # Pre-populate category_map as if run_categories already ran.
    state = MigrationState(stoat_server_id="srv1", category_map={"cat1": "test-cat-id-1"})

    exports = [
        _make_export(
            channel_id="ch1", channel_name="general", category_id="cat1", category="General"
        )
    ]

    patch_body: dict[str, object] = {}

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "stoat-ch1", "name": "general"},
        )
        m.patch(
            f"{STOAT_URL}/servers/srv1",
            payload={"_id": "srv1"},
            callback=lambda url, **kwargs: patch_body.update(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )

        await run_channels(config, state, exports, events.append)

    assert state.channel_map["ch1"] == "stoat-ch1"
    # Verify the categories array contains our channel.
    categories = patch_body.get("categories", [])
    assert len(categories) == 1  # type: ignore[arg-type]
    cat = categories[0]  # type: ignore[index]
    assert cat["id"] == "test-cat-id-1"
    assert cat["title"] == "General"
    assert cat["channels"] == ["stoat-ch1"]


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_thread_flattening(channel_attributes_only, tmp_path: Path) -> None:
    """CHANNELS phase adds ├─ prefix to thread channel names in flatten mode."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    save_discord_metadata(
        DiscordMetadata(
            guild_id="111",
            fetched_at="t",
            server_default_permissions=0,
            role_permissions={},
            channel_metadata={"th1": ChannelMeta(nsfw=False, position=0)},
        ),
        tmp_path,
    )

    exports = [
        _make_export(
            channel_id="th1",
            channel_name="my-thread",
            is_thread=True,
            parent_channel_name="general",
            category_id="",
        )
    ]

    created_names: list[str] = []

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "stoat-th1", "name": "\u251c\u2500 my-thread"},
            callback=lambda url, **kwargs: created_names.append(  # type: ignore[misc]
                (kwargs.get("json") or {}).get("name", "")
            ),
        )

        await run_channels(config, state, exports, events.append)

    assert state.channel_map["th1"] == "stoat-th1"
    assert created_names[0] == "\u251c\u2500 my-thread"


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_skips_category_type(tmp_path: Path) -> None:
    """CHANNELS phase skips exports whose channel type is 4 (category)."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    exports = [_make_export(channel_id="cat-ch", channel_type=4)]

    with aioresponses():
        # No POST expected.
        await run_channels(config, state, exports, events.append)

    assert state.channel_map == {}


def _category_titles_from_patch(bodies: list[dict[str, object]]) -> list[str]:
    """Extract category titles, in order, from the last categories PATCH body."""
    cats = bodies[-1].get("categories", []) if bodies else []
    return [str(c.get("title", "")) for c in cats]  # type: ignore[union-attr]


@pytest.mark.parametrize("missing", [False, True])
def test_category_positions_require_complete_metadata(missing: bool) -> None:
    metadata = {
        "10": ChannelMeta(nsfw=False, position=1),
        "2": ChannelMeta(nsfw=False, position=1),
        "30": ChannelMeta(nsfw=False, position=None if missing else 0),
    }
    original = ["s10", "thread", "s2", "s30"]
    inverse = {"s10": "10", "s2": "2", "s30": "30", "thread": "40"}
    result = _ordered_category_channels(original, metadata, inverse, {"40"})
    assert result == (original if missing else ["s30", "thread", "s2", "s10"])
    assert original == ["s10", "thread", "s2", "s30"]


@pytest.mark.parametrize(
    ("channels", "metadata", "inverse"),
    [
        ([], {}, {}),
        (["s10"], {}, {"s10": "10"}),
        (["s10"], {"10": ChannelMeta(nsfw=False, position=0)}, {}),
        (["s10"], {"not-a-number": ChannelMeta(nsfw=False, position=0)}, {"s10": "not-a-number"}),
    ],
)
def test_category_position_fallback_preserves_input(
    channels: list[str], metadata: dict[str, ChannelMeta], inverse: dict[str, str]
) -> None:
    original = list(channels)
    result = _ordered_category_channels(channels, metadata, inverse, set())
    assert result == original
    assert channels == original


@pytest.mark.parametrize("value", [None, -1, 1.5, True, False, "2", [], {}])
def test_malformed_saved_position_preserves_category_order(tmp_path: Path, value: object) -> None:
    raw = {
        "guild_id": "111",
        "fetched_at": "t",
        "server_default_permissions": 0,
        "role_permissions": {},
        "channel_metadata": {"10": {"nsfw": False, "position": value}},
    }
    (tmp_path / "discord_metadata.json").write_text(json.dumps(raw))
    meta = load_discord_metadata_for_resume(tmp_path, configured_guild_id="111")
    assert meta is not None
    original = ["s10"]
    assert (
        _ordered_category_channels(original, meta.channel_metadata, {"s10": "10"}, set())
        == original
    )
    assert original == ["s10"]


@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_final_layout_uses_carried_positions(tmp_path: Path, missing: bool) -> None:
    state = MigrationState(
        stoat_server_id="srv1",
        category_map={"100": "cat", "200": "carried-cat"},
        category_names={"100": "General", "200": "Carried"},
        channel_map={"10": "s10", "2": "s2", "30": "s30", "50": "s50"},
        channel_categories={"10": "100", "2": "100", "30": "100", "50": "200"},
    )
    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={
            "10": ChannelMeta(nsfw=False, position=1),
            "2": ChannelMeta(nsfw=False, position=1),
            "30": ChannelMeta(nsfw=False, position=None if missing else 0),
            "50": ChannelMeta(nsfw=False, position=0),
        },
    )
    save_discord_metadata(meta, tmp_path)
    exports = [_make_export(channel_id="10", category_id="100")]
    update = AsyncMock(return_value={})
    with (
        aioresponses() as requests,
        patch.object(structure_module, "api_upsert_categories", update),
    ):
        await run_channels(_make_config(tmp_path, incremental=True), state, exports, [].append)
    assert not requests.requests
    update.assert_awaited_once()
    assert update.await_args is not None
    categories = update.await_args.args[4]
    by_id = {entry["id"]: entry["channels"] for entry in categories}
    assert by_id["cat"] == (["s10", "s2", "s30"] if missing else ["s30", "s2", "s10"])
    assert by_id["carried-cat"] == ["s50"]
    assert state.channel_map == {"10": "s10", "2": "s2", "30": "s30", "50": "s50"}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_final_layout_retry_reuses_saved_channels(tmp_path: Path) -> None:
    state = MigrationState(
        stoat_server_id="01J5T000000000000000009000",
        category_map={"100": "cat"},
        category_names={"100": "General"},
        channel_map={
            "10": "01J5T000000000000000000501",
            "2": "01J5T000000000000000000502",
        },
        channel_categories={"10": "100", "2": "100"},
    )
    save_discord_metadata(
        DiscordMetadata(
            guild_id="111",
            fetched_at="t",
            server_default_permissions=0,
            role_permissions={},
            channel_metadata={
                "10": ChannelMeta(nsfw=False, position=1),
                "2": ChannelMeta(nsfw=False, position=0),
            },
        ),
        tmp_path,
    )
    exports = [_make_export(channel_id="10", category_id="100")]
    attempted: list[list[dict[str, object]]] = []

    async def update(*args: object) -> dict[str, object]:
        attempted.append(args[4])  # type: ignore[arg-type]
        if len(attempted) == 1:
            raise MigrationError("update failed")
        return {}

    config = _make_config(tmp_path, incremental=True)
    with (
        aioresponses() as requests,
        patch.object(structure_module, "api_upsert_categories", update),
    ):
        with pytest.raises(MigrationError, match="update failed"):
            await run_channels(config, state, exports, [].append)
        resumed = load_state(tmp_path)
        await run_channels(config, resumed, exports, [].append)
    assert not requests.requests
    assert attempted[0] == attempted[1]
    assert attempted[1][0]["channels"] == [
        "01J5T000000000000000000502",
        "01J5T000000000000000000501",
    ]


@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_final_layout_orders_one_new_channel_with_carried_members(
    channel_attributes_only, tmp_path: Path, missing: bool
) -> None:
    state = MigrationState(
        stoat_server_id="srv1",
        category_map={"100": "cat"},
        category_names={"100": "General"},
        channel_map={"10": "s10", "2": "s2"},
        channel_categories={"10": "100", "2": "100"},
    )
    save_discord_metadata(
        DiscordMetadata(
            guild_id="111",
            fetched_at="t",
            server_default_permissions=0,
            role_permissions={},
            channel_metadata={
                "10": ChannelMeta(nsfw=False, position=2),
                "2": ChannelMeta(nsfw=False, position=None if missing else 1),
                "1": ChannelMeta(nsfw=False, position=0),
            },
        ),
        tmp_path,
    )
    exports = [
        _make_export(channel_id="10", category_id="100"),
        _make_export(channel_id="1", channel_name="new", category_id="100"),
    ]
    create = AsyncMock(return_value={"_id": "s1", "name": "new"})
    update = AsyncMock(return_value={})
    with (
        aioresponses() as requests,
        patch.object(structure_module, "api_create_channel", create),
        patch.object(structure_module, "api_upsert_categories", update),
    ):
        await run_channels(_make_config(tmp_path, incremental=True), state, exports, [].append)
    assert not requests.requests
    create.assert_awaited_once()
    assert update.await_args is not None
    assert update.await_args.args[4][0]["channels"] == (
        ["s10", "s1", "s2"] if missing else ["s1", "s2", "s10"]
    )


@pytest.mark.parametrize("with_metadata", [False, True])
@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_channel_selection_stays_in_export_order(
    channel_attributes_only, tmp_path: Path, with_metadata: bool
) -> None:
    state = MigrationState(stoat_server_id="srv1", category_map={"100": "cat"})
    if with_metadata:
        save_discord_metadata(
            DiscordMetadata(
                guild_id="111",
                fetched_at="t",
                server_default_permissions=0,
                role_permissions={},
                channel_metadata={
                    "1": ChannelMeta(nsfw=False, position=1),
                    "2": ChannelMeta(nsfw=False, position=0),
                    "3": ChannelMeta(nsfw=False, position=2),
                },
            ),
            tmp_path,
        )
    exports = [
        _make_export(channel_id="1", channel_name="a", category_id="100"),
        _make_export(channel_id="2", channel_name="b", category_id="100"),
        _make_export(channel_id="3", channel_name="c", category_id="100"),
    ]
    create = AsyncMock(side_effect=[{"_id": "s-a", "name": "a"}, {"_id": "s-b", "name": "b"}])
    update = AsyncMock(return_value={})
    with (
        aioresponses() as requests,
        patch.object(structure_module, "api_create_channel", create),
        patch.object(structure_module, "api_upsert_categories", update),
    ):
        await run_channels(_make_config(tmp_path, max_channels=2), state, exports, [].append)
    assert not requests.requests
    assert [call.kwargs["name"] for call in create.await_args_list] == ["a", "b"]
    assert [export.channel.name for export in exports] == ["a", "b", "c"]
    assert update.await_args is not None
    assert update.await_args.args[4][0]["channels"] == (
        ["s-b", "s-a"] if with_metadata else ["s-a", "s-b"]
    )


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_orders_categories_by_discord_position(
    channel_attributes_only, tmp_path: Path
) -> None:
    """CHANNELS orders the category upsert by Discord position (ascending)."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(
        stoat_server_id="srv1",
        category_map={"cat-A": "sc-A", "cat-B": "sc-B"},
    )

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        category_positions={"cat-A": 2, "cat-B": 0},
    )
    save_discord_metadata(meta, tmp_path)

    exports = [
        _make_export(channel_id="ch-a", channel_name="a", category_id="cat-A", category="Alpha"),
        _make_export(channel_id="ch-b", channel_name="b", category_id="cat-B", category="Bravo"),
    ]

    patch_bodies: list[dict[str, object]] = []

    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/channels", payload={"_id": "sc-cha", "name": "a"})
        m.post(f"{STOAT_URL}/servers/srv1/channels", payload={"_id": "sc-chb", "name": "b"})
        m.patch(
            f"{STOAT_URL}/servers/srv1",
            payload={},
            repeat=True,
            callback=lambda url, **kwargs: patch_bodies.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )

        await run_channels(config, state, exports, events.append)

    titles = _category_titles_from_patch(patch_bodies)
    assert titles == ["Bravo", "Alpha"]  # position 0 before position 2


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_category_without_position_sorts_last(
    channel_attributes_only, tmp_path: Path
) -> None:
    """A category with no captured Discord position sorts after positioned ones."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(
        stoat_server_id="srv1",
        category_map={"cat-A": "sc-A", "cat-Z": "sc-Z"},
    )

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        category_positions={"cat-A": 5},  # cat-Z absent → sentinel → last
    )
    save_discord_metadata(meta, tmp_path)

    exports = [
        _make_export(channel_id="ch-a", channel_name="a", category_id="cat-A", category="Alpha"),
        _make_export(channel_id="ch-z", channel_name="z", category_id="cat-Z", category="Zeta"),
    ]

    patch_bodies: list[dict[str, object]] = []

    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/channels", payload={"_id": "sc-cha", "name": "a"})
        m.post(f"{STOAT_URL}/servers/srv1/channels", payload={"_id": "sc-chz", "name": "z"})
        m.patch(
            f"{STOAT_URL}/servers/srv1",
            payload={},
            repeat=True,
            callback=lambda url, **kwargs: patch_bodies.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )

        await run_channels(config, state, exports, events.append)

    titles = _category_titles_from_patch(patch_bodies)
    assert titles == ["Alpha", "Zeta"]


@pytest.mark.parametrize(
    ("positions", "expected"),
    [
        ({"10": 1, "2": 1}, ["Zulu", "Alpha"]),
        ({}, ["Alpha", "Zulu"]),
        ({"2": 1}, ["Zulu", "Alpha"]),
        ({"2": 1_000_000}, ["Zulu", "Alpha"]),
    ],
)
@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_category_position_ties(
    tmp_path: Path, positions: dict[str, int], expected: list[str]
) -> None:
    state = MigrationState(
        stoat_server_id="srv1",
        category_map={"10": "c10", "2": "c2"},
        channel_map={"100": "s100", "200": "s200"},
    )
    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        category_positions=positions,
    )
    save_discord_metadata(meta, tmp_path)
    exports = [
        _make_export(channel_id="100", category_id="10", category="Alpha"),
        _make_export(channel_id="200", category_id="2", category="Zulu"),
    ]
    bodies: list[dict[str, object]] = []
    with aioresponses() as requests:
        requests.patch(
            f"{STOAT_URL}/servers/srv1",
            payload={},
            callback=lambda url, **kwargs: bodies.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )
        await run_channels(_make_config(tmp_path), state, exports, [].append)
    assert _category_titles_from_patch(bodies) == expected
    assert len(bodies) == 1


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_deduplicates_channel_ids(
    channel_attributes_only, tmp_path: Path
) -> None:
    """CHANNELS phase creates each channel only once even if the same ID appears twice."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    # Two exports sharing the same channel ID (thread + parent reference pattern).
    exports = [
        _make_export(channel_id="ch1", channel_name="general", category_id=""),
        _make_export(channel_id="ch1", channel_name="general", category_id=""),
    ]

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "stoat-ch1", "name": "general"},
        )

        await run_channels(config, state, exports, events.append)

    assert len(state.channel_map) == 1


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_channel_kill_and_resume_no_duplicates(
    channel_attributes_only, tmp_path: Path
) -> None:
    """A hard kill after channel 2 of 3 persists both mappings; resume creates only channel 3."""
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="01J5T000000000000000009000")
    exports = [
        _make_export(channel_id="811", channel_name="one", category_id=""),
        _make_export(channel_id="812", channel_name="two", category_id=""),
        _make_export(channel_id="813", channel_name="three", category_id=""),
    ]

    def kill_after_two(s: MigrationState, d: Path) -> None:
        save_state_real(s, d)
        if len(s.channel_map) == 2:
            raise KeyboardInterrupt

    with (
        aioresponses() as m,
        patch(
            "discord_ferry.migrator.structure.save_state",
            side_effect=kill_after_two,
        ),
    ):
        m.post(
            f"{STOAT_URL}/servers/01J5T000000000000000009000/channels",
            payload={"_id": "01J5T000000000000000000501", "name": "one"},
        )
        m.post(
            f"{STOAT_URL}/servers/01J5T000000000000000009000/channels",
            payload={"_id": "01J5T000000000000000000502", "name": "two"},
        )
        m.post(
            f"{STOAT_URL}/servers/01J5T000000000000000009000/channels",
            payload={"_id": "01J5T000000000000000000503", "name": "three"},
        )
        with contextlib.suppress(KeyboardInterrupt):
            await run_channels(config, state, exports, lambda e: None)

    loaded = load_state(tmp_path)
    assert len(loaded.channel_map) == 2
    assert loaded.channel_map == {
        "811": "01J5T000000000000000000501",
        "812": "01J5T000000000000000000502",
    }
    assert set(loaded.created_channel_names) == {"811", "812"}

    # Resume: only channel 3 should be created.
    resumed_state = loaded
    with aioresponses() as m2:
        m2.post(
            f"{STOAT_URL}/servers/01J5T000000000000000009000/channels",
            payload={"_id": "01J5T000000000000000000503", "name": "three"},
        )
        await run_channels(config, resumed_state, exports, lambda e: None)

    assert len(resumed_state.channel_map) == 3
    assert resumed_state.channel_map["813"] == "01J5T000000000000000000503"


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_voice_fallback_to_text(
    channel_attributes_only, structure_binding_collaborator, tmp_path: Path
) -> None:
    """CHANNELS phase retries a failed voice channel creation as text and warns."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    exports = [
        _make_export(
            channel_id="vc1",
            channel_name="voice-chat",
            channel_type=2,
            category_id="",
        )
    ]

    with aioresponses() as m:
        # First call (Voice) fails.
        m.post(f"{STOAT_URL}/servers/srv1/channels", status=400)
        # Second call (Text fallback) succeeds.
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "stoat-vc1", "name": "voice-chat"},
        )

        await run_channels(config, state, exports, events.append)

    assert state.channel_map["vc1"] == "stoat-vc1"
    assert structure_binding_collaborator.note_write.call_count == 2
    assert structure_binding_collaborator.note_write_confirmed.call_count == 1
    fallback_warnings = [
        event
        for event in events
        if event.phase == "channels"
        and event.status == "warning"
        and event.message == "Voice channel 'voice-chat' failed, retrying as text"
    ]
    assert len(fallback_warnings) == 1


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_passes_nsfw_flag(channel_attributes_only, tmp_path: Path) -> None:
    """CHANNELS phase passes nsfw=True from Discord metadata."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={
            "ch1": ChannelMeta(nsfw=True),
        },
    )
    save_discord_metadata(meta, tmp_path)

    exports = [_make_export(channel_id="ch1", channel_name="nsfw-ch", category_id="")]

    created_bodies: list[dict[str, object]] = []

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "stoat-ch1", "name": "nsfw-ch"},
            callback=lambda url, **kwargs: created_bodies.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )
        await run_channels(config, state, exports, events.append)

    assert len(created_bodies) == 1
    assert created_bodies[0].get("nsfw") is True


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_public_thread_records_parent_before_an_uncertain_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from discord_ferry.core import permissions as p

    child_id = "100000000000000011"
    parent_id = "100000000000000010"
    source = p.PermissionSourceEvidence(
        "111",
        "discord-to-stoat-v1",
        channels=(
            p.SourceChannel(
                parent_id,
                0,
                (),
                0,
                frozenset({"id", "type", "permission_overwrites", "nsfw"}),
                nsfw=True,
            ),
            p.SourceChannel(
                child_id,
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
                parent_id=parent_id,
                thread_archived=False,
                thread_locked=False,
            ),
        ),
        covered_channel_ids=frozenset({child_id, parent_id}),
    )
    save_discord_metadata(
        DiscordMetadata("111", "t", 0, {}, {}, permission_source=source), tmp_path
    )
    state = MigrationState(stoat_server_id="01J5T000000000000000009000")
    export = _make_export(
        channel_id=child_id,
        channel_type=11,
        category_id=parent_id,
        is_thread=True,
        parent_channel_name="parent",
    )

    async def uncertain_create(*_args: object, **_kwargs: object) -> dict[str, str]:
        raise MigrationError("connection ended after dispatch")

    monkeypatch.setattr(structure_module, "api_create_channel", uncertain_create)
    with pytest.raises(MigrationError, match="connection ended"):
        await run_channels(_make_config(tmp_path), state, [export], lambda _event: None)

    saved = load_state(tmp_path)
    assert saved.thread_parent_ids == {child_id: parent_id}
    assert saved.channel_map == {}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_truncates_long_topic(channel_attributes_only, tmp_path: Path) -> None:
    """A channel topic longer than 1024 chars is truncated before reaching Stoat."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    export = _make_export(channel_id="ch1", channel_name="chatty", category_id="")
    export.channel.topic = "x" * 2000

    created_bodies: list[dict[str, object]] = []

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "stoat-ch1", "name": "chatty"},
            callback=lambda url, **kwargs: created_bodies.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )
        await run_channels(config, state, [export], events.append)

    assert len(created_bodies) == 1
    desc = created_bodies[0].get("description")
    assert desc is not None
    assert len(desc) == 1024  # type: ignore[arg-type]


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_channel_slowmode_and_user_limit_applied(
    channel_attributes_only, tmp_path: Path
) -> None:
    """Slowmode needs an edit; a Voice cap is carried by creation."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={
            "txt1": ChannelMeta(nsfw=False, slowmode=30),
            "vc1": ChannelMeta(nsfw=False, user_limit=5),
        },
    )
    save_discord_metadata(meta, tmp_path)

    exports = [
        _make_export(channel_id="txt1", channel_name="slow-chat", category_id=""),
        _make_export(channel_id="vc1", channel_name="voice-chat", channel_type=2, category_id=""),
    ]

    edit_bodies: dict[str, dict[str, object]] = {}

    def _capture(url: object, **kwargs: object) -> None:
        channel_id = str(url).rsplit("/", 1)[-1]
        edit_bodies[channel_id] = kwargs.get("json", {})  # type: ignore[assignment]

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "stoat-txt1", "name": "slow-chat"},
        )
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "stoat-vc1", "name": "voice-chat"},
        )
        m.patch(
            f"{STOAT_URL}/channels/stoat-txt1",
            payload={"_id": "stoat-txt1"},
            callback=_capture,  # type: ignore[arg-type]
        )
        await run_channels(config, state, exports, events.append)
        posts = [
            call.kwargs["json"]
            for (method, _url), calls in m.requests.items()
            if method == "POST"
            for call in calls
        ]
        assert len(posts) == 2
        assert posts[1]["voice"] == {"max_users": 5}
        assert "voice" not in posts[0]
        assert [method for method, _url in m.requests].count("PATCH") == 1

    assert edit_bodies["stoat-txt1"].get("slowmode") == 30
    assert "voice" not in edit_bodies["stoat-txt1"]
    assert "stoat-vc1" not in edit_bodies
    assert state.native_fidelity_counts == {"slowmode": 1, "user_limit": 1}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_channel_slowmode_clamped_above_max(channel_attributes_only, tmp_path: Path) -> None:
    """Slowmode > 21600 is clamped to 21600 and a slowmode_clamped warning is logged."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={
            "txt1": ChannelMeta(nsfw=False, slowmode=30000),
        },
    )
    save_discord_metadata(meta, tmp_path)

    exports = [_make_export(channel_id="txt1", channel_name="slow-chat", category_id="")]

    edit_bodies: list[dict[str, object]] = []

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "stoat-txt1", "name": "slow-chat"},
        )
        m.patch(
            f"{STOAT_URL}/channels/stoat-txt1",
            payload={"_id": "stoat-txt1"},
            callback=lambda url, **kwargs: edit_bodies.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )
        await run_channels(config, state, exports, events.append)

    assert len(edit_bodies) == 1
    assert edit_bodies[0].get("slowmode") == 21600
    assert any(w.get("type") == "slowmode_clamped" for w in state.warnings)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_voice_cap_resume_does_not_recount_carried_channels(
    channel_attributes_only, tmp_path: Path
) -> None:
    exports = [
        _make_export(channel_id=ch, channel_name=ch, channel_type=2, category_id="")
        for ch in ("first", "second")
    ]
    save_discord_metadata(
        DiscordMetadata(
            guild_id="111",
            fetched_at="t",
            server_default_permissions=0,
            role_permissions={},
            channel_metadata={
                ch: ChannelMeta(nsfw=False, user_limit=5) for ch in ("first", "second")
            },
        ),
        tmp_path,
    )
    state = MigrationState(stoat_server_id="srv1")
    create = AsyncMock(side_effect=[{"_id": "s-first"}, asyncio.CancelledError()])
    with (
        patch.object(structure_module, "api_create_channel", create),
        patch.object(structure_module, "api_edit_channel", AsyncMock()) as edit,
        pytest.raises(asyncio.CancelledError),
    ):
        await run_channels(_make_config(tmp_path), state, exports, lambda event: None)
    assert state.channel_map == {"first": "s-first"}
    assert state.native_fidelity_counts == {"user_limit": 1}
    assert create.await_args_list[0].kwargs["user_limit"] == 5
    edit.assert_not_awaited()

    resumed_create = AsyncMock(return_value={"_id": "s-second"})
    with (
        patch.object(structure_module, "api_create_channel", resumed_create),
        patch.object(structure_module, "api_edit_channel", AsyncMock()) as edit,
    ):
        await run_channels(
            _make_config(tmp_path, incremental=True), state, exports, lambda event: None
        )
        assert state.native_fidelity_counts == {"user_limit": 2}
        resumed_create.assert_awaited_once()
        assert resumed_create.await_args.kwargs["name"] == "second"
        await run_channels(
            _make_config(tmp_path, incremental=True), state, exports, lambda event: None
        )
    assert resumed_create.await_count == 1
    assert state.native_fidelity_counts == {"user_limit": 2}
    edit.assert_not_awaited()


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_stage_channel_is_created_as_voice(channel_attributes_only, tmp_path: Path) -> None:
    """#1204: a Discord stage channel (type 13) is created as a Stoat Voice channel.

    Kills the implementation that leaves type 13 on the ``case _`` Text default
    (the create request would carry ``"type": "Text"``).
    """
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    exports = [
        _make_export(channel_id="stage1", channel_name="town-hall", channel_type=13, category_id="")
    ]

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "stoat-stage1", "name": "town-hall"},
        )
        await run_channels(config, state, exports, lambda event: None)
        posts = [
            call.kwargs["json"]
            for (method, _url), calls in m.requests.items()
            if method == "POST"
            for call in calls
        ]

    assert len(posts) == 1
    assert posts[0]["type"] == "Voice"
    assert state.channel_map["stage1"] == "stoat-stage1"


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_voice_fallback_skips_voice_patch(channel_attributes_only, tmp_path: Path) -> None:
    """A voice channel that falls back to text skips the voice PATCH.

    slowmode is still applied to the text-fallback channel.
    """
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={
            "vc1": ChannelMeta(nsfw=False, slowmode=15, user_limit=8),
        },
    )
    save_discord_metadata(meta, tmp_path)

    exports = [
        _make_export(channel_id="vc1", channel_name="voice-chat", channel_type=2, category_id="")
    ]

    edit_bodies: list[dict[str, object]] = []

    with aioresponses() as m:
        # First call (Voice) fails, then the channel falls back to Text.
        m.post(f"{STOAT_URL}/servers/srv1/channels", status=400)
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "stoat-vc1", "name": "voice-chat"},
        )
        m.patch(
            f"{STOAT_URL}/channels/stoat-vc1",
            payload={"_id": "stoat-vc1"},
            callback=lambda url, **kwargs: edit_bodies.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )
        await run_channels(config, state, exports, events.append)
        posts = [
            call.kwargs["json"]
            for (method, _url), calls in m.requests.items()
            if method == "POST"
            for call in calls
        ]
        assert posts[0]["voice"] == {"max_users": 8}
        assert posts[1]["type"] == "Text"
        assert "voice" not in posts[1]

    assert len(edit_bodies) == 1
    # created_as_voice is False, so the voice kwarg must be omitted.
    assert "voice" not in edit_bodies[0]
    # slowmode still applies to the text-fallback channel.
    assert edit_bodies[0].get("slowmode") == 15
    assert state.native_fidelity_counts == {"slowmode": 1}


async def test_calculated_writer_compensates_server_grants_without_a_source_role_overwrite(
    tmp_path,
):
    _, plan, _, _, bodies = await _exercise_calculated_writer(tmp_path)
    assert plan.channels[0].source_predicates
    assert bodies[1][1]["deny"] & (1 << 22)


async def test_calculated_writer_uses_bound_source_instead_of_a_saved_default(tmp_path):
    metadata = ChannelMeta(False, default_override=PermissionPair(ALL_STOAT_PERMISSIONS, 0))
    _, _, _, _, bodies = await _exercise_calculated_writer(tmp_path, metadata=metadata)
    assert bodies[0][1]["deny"] & (1 << 22)
    assert not bodies[0][1]["allow"] & (1 << 22)


async def test_calculated_writer_stops_on_a_rejected_role_write(tmp_path):
    state, _, _, order, bodies = await _exercise_calculated_writer(tmp_path, mode="role-failure")
    assert state.permission_runtime.stopped
    assert state.permission_runtime.outcome.reason == "write_uncertain"
    assert len(bodies) == 2
    assert order[-1].startswith("write-")


# ---------------------------------------------------------------------------
# #986: a saved overwrite inflated by the ADMINISTRATOR expansion
# ---------------------------------------------------------------------------

# Every "every permission" value Ferry has saved into an overwrite, measured
# 2026-10-08 from each commit that changed discord/permissions.py.
_INFLATED_ALLOWS = [
    pytest.param(0x3CF0001F, id="v2.6.14-and-earlier"),
    pytest.param(0x3FF00CDF, id="v2.6.15-to-v2.9"),
    pytest.param(0x1FFFFF03FDF, id="v2.10.0-on"),
]


def _save_overrides(tmp_path: Path, channel_metadata: dict[str, ChannelMeta]) -> None:
    """Save a discord_metadata.json holding only these channel overwrites."""
    save_discord_metadata(
        DiscordMetadata(
            guild_id="111",
            fetched_at="t",
            server_default_permissions=0,
            role_permissions={},
            channel_metadata=channel_metadata,
        ),
        tmp_path,
    )


def _recorder(bodies: list[object]) -> Callable[..., None]:
    """An aioresponses callback that records each request's JSON body."""

    def record(url: object, **kwargs: object) -> None:
        bodies.append(kwargs.get("json"))

    return record


def _inflated_warnings(state: MigrationState) -> list[dict[str, str]]:
    return [w for w in state.warnings if w.get("type") == "channel_override_admin_inflated"]


def _permission_urls(mock: aioresponses) -> list[str]:
    return [str(url) for (_method, url) in mock.requests if "/permissions/" in str(url)]


@pytest.mark.parametrize("inflated", _INFLATED_ALLOWS)
async def test_compiled_default_preserves_native_flags_that_source_cleanup_would_remove(
    tmp_path, inflated
):
    from discord_ferry.discord.permissions import ADMINISTRATOR_ONLY_BITS

    native = inflated & ADMINISTRATOR_ONLY_BITS
    assert native
    metadata = ChannelMeta(False, default_override=PermissionPair(inflated, 1 << 20))
    _, _, remote, _, bodies = await _exercise_calculated_writer(
        tmp_path, native=native, metadata=metadata
    )
    assert bodies[0][1]["allow"] & native == native
    assert remote["default_permissions"]["a"] & native == native


@pytest.mark.parametrize("inflated", _INFLATED_ALLOWS)
async def test_compiled_role_preserves_native_flags_that_source_cleanup_would_remove(
    tmp_path, inflated
):
    from discord_ferry.discord.permissions import ADMINISTRATOR_ONLY_BITS

    native = inflated & ADMINISTRATOR_ONLY_BITS
    assert native
    metadata = ChannelMeta(False, role_overrides=[RoleOverride("112", inflated, 1 << 22)])
    _, _, _, _, bodies = await _exercise_calculated_writer(
        tmp_path, native=native, metadata=metadata
    )
    assert bodies[1][1]["deny"] & native == native


async def test_unbound_legacy_default_and_role_cells_stop_without_permission_warnings(tmp_path):
    await _assert_unbound_legacy_writer_refuses(
        tmp_path,
        ChannelMeta(
            False,
            default_override=PermissionPair(0x1FFFFF03FDF, 0),
            role_overrides=[RoleOverride("112", 0x1FFFFF03FDF, 0)],
        ),
    )


async def test_run_roles_leaves_a_role_holding_every_permission_unchanged(tmp_path: Path) -> None:
    """Bound source administrator grants are never channel-inflation-cleaned."""
    config, state, exports, meta = _bound_role_phase_setup(tmp_path, role_raw=1 << 3)
    assert meta.role_permissions["112"].allow == ALL_STOAT_PERMISSIONS
    bodies = []
    with aioresponses() as mocked:
        mocked.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        mocked.get(f"{STOAT_URL}/", payload={})
        mocked.put(
            f"{STOAT_URL}/servers/{state.stoat_server_id}/permissions/{state.role_map['112']}",
            payload={},
            callback=_recorder(bodies),
        )
        await run_roles(config, state, exports, lambda event: None)
    assert bodies == [{"permissions": {"allow": ALL_STOAT_PERMISSIONS, "deny": 0}}]
    assert _inflated_warnings(state) == []
    assert state.roles_finalized == {"112"}
    assert not state.permission_runtime.ready


async def test_ordinary_legacy_overwrites_are_not_permission_authority(tmp_path):
    await _assert_unbound_legacy_writer_refuses(
        tmp_path, ChannelMeta(False, default_override=PermissionPair(0x1FFEFF00FDF, 0))
    )


async def test_unverified_legacy_overwrites_stop_before_a_permission_send(tmp_path):
    await _assert_unbound_legacy_writer_refuses(
        tmp_path, ChannelMeta(False, default_override=PermissionPair(0x3FF00CDF, 0))
    )


async def test_unmapped_legacy_role_cells_do_not_authorize_a_writer(tmp_path):
    await _assert_unbound_legacy_writer_refuses(
        tmp_path, ChannelMeta(False, role_overrides=[RoleOverride("discord-gone", 0x3FF00CDF, 0)])
    )


async def test_run_channels_dry_run_sends_and_warns_nothing(tmp_path: Path) -> None:
    """SC-2.9."""
    events: list[MigrationEvent] = []
    state = MigrationState(stoat_server_id="srv1")
    _save_overrides(
        tmp_path,
        {"ch1": ChannelMeta(nsfw=False, default_override=PermissionPair(0x3FF00CDF, 0))},
    )
    with aioresponses() as m:
        await run_channels(
            _make_config(tmp_path, dry_run=True),
            state,
            [_make_export(channel_id="ch1", category_id="")],
            events.append,
        )
        assert _permission_urls(m) == []
    assert _inflated_warnings(state) == []


async def test_fetched_administrator_overwrite_is_normalized_before_calculation(tmp_path):
    from discord_ferry.discord.metadata import validate_permission_source

    base = "https://discord.com/api/v10/guilds/111"
    grants = (1 << 10) | (1 << 11)
    roles = [
        {"id": rid, "name": name, "permissions": str(grants), "position": rank, "managed": False}
        for rid, name, rank in (("111", "everyone", 0), ("112", "ordinary", 1))
    ]
    channel = {
        "id": "222",
        "name": "selected",
        "type": 0,
        "permission_overwrites": [
            {"id": "111", "type": 0, "allow": str(1 << 3), "deny": str(1 << 11)}
        ],
    }
    with aioresponses() as mocked:
        mocked.get(base, payload={"id": "111", "name": "source"})
        mocked.get(base + "/roles", payload=roles)
        mocked.get(base + "/channels", payload=[channel])
        async with aiohttp.ClientSession() as session:
            meta = await fetch_and_translate_guild_metadata(session, "test-token", "111")
    assert not validate_permission_source(meta, frozenset({"222"}))
    assert meta.channel_metadata["222"].default_override == PermissionPair(0, 1 << 22)
    save_discord_metadata(meta, tmp_path)
    state, _, _, _, bodies = await _exercise_calculated_writer(
        tmp_path, metadata=meta.channel_metadata["222"], captured_source=meta.permission_source
    )
    assert not bodies[0][1]["allow"] & (1 << 22)
    assert bodies[1][1]["deny"] & (1 << 22)
    assert not state.warnings


async def test_a_carried_channel_is_not_sent_its_saved_overwrite_again(tmp_path: Path) -> None:
    """A carried channel without bound evidence stops without corrective writes."""
    from discord_ferry.errors import PermissionSafetyError

    events: list[MigrationEvent] = []
    state = MigrationState(stoat_server_id="srv1", channel_map={"ch1": "stoat-ch1"})
    _save_overrides(
        tmp_path,
        {"ch1": ChannelMeta(nsfw=False, default_override=PermissionPair(0x3FF00CDF, 0))},
    )
    with aioresponses() as m:
        with pytest.raises(PermissionSafetyError):
            await run_channels(
                _make_config(tmp_path, upload_delay=0.0),
                state,
                [_make_export(channel_id="ch1", category_id="")],
                events.append,
            )
        assert list(m.requests) == []
    assert _inflated_warnings(state) == []


# ---------------------------------------------------------------------------
# make_unique_channel_name
# ---------------------------------------------------------------------------


def test_make_unique_channel_name_no_collision() -> None:
    """Returns name as-is when no collision exists."""
    existing: set[str] = set()
    result = make_unique_channel_name("general", existing)
    assert result == "general"
    assert "general" in existing


def test_make_unique_channel_name_collision() -> None:
    """Appends counter suffix on collision."""
    existing: set[str] = {"general"}
    result = make_unique_channel_name("general", existing)
    assert result == "general-1"
    assert "general-1" in existing


def test_make_unique_channel_name_multiple_collisions() -> None:
    """Increments counter until a free slot is found."""
    existing: set[str] = {"general", "general-1", "general-2"}
    result = make_unique_channel_name("general", existing)
    assert result == "general-3"


def test_make_unique_channel_name_truncates() -> None:
    """Names longer than 32 characters are truncated."""
    long_name = "a" * 100
    existing: set[str] = set()
    result = make_unique_channel_name(long_name, existing)
    assert len(result) == 32
    assert result == "a" * 32


def test_make_unique_channel_name_truncated_collision() -> None:
    """Collision with suffix stays within 32 chars."""
    base = "a" * 32
    existing: set[str] = {base}
    long_name = "a" * 100  # truncates to same base
    result = make_unique_channel_name(long_name, existing)
    assert len(result) <= 32
    assert result == "a" * 30 + "-1"


# ---------------------------------------------------------------------------
# Bug 1: skip_threads in channels phase
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_never_sends_rank(tmp_path: Path) -> None:
    """SC-2.1. No per-role PATCH body carries ``rank``; the Stoat backend discards it.

    Replaces test_run_roles_sets_rank_from_position, which asserted that ``rank``
    appeared in a mocked request body. That assertion was true and useless: the
    upstream roles_edit handler destructures DataEditRole with a rest pattern that
    does not bind ``rank``, so the field was accepted with a 200 and never stored.
    Ordering now lives in _apply_role_ordering. See #380.
    """
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    role = DCERole(id="r1", name="Admin", position=3, color="#FF0000")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]

    bodies: list[dict[str, object]] = []

    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Admin"})
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/stoat-r1",
            payload={},
            repeat=True,
            callback=lambda url, **kwargs: bodies.append(kwargs.get("json", {})),  # type: ignore[misc]
        )
        m.get(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1", "roles": {}}, repeat=True)

        await run_roles(config, state, exports, events.append)

    # The colour PATCH proves the pass still runs, so "no rank" is not vacuous.
    assert bodies, "expected the colour PATCH, otherwise this test checks nothing"
    assert all("rank" not in b for b in bodies)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_position_only_role_sends_no_patch(tmp_path: Path) -> None:
    """SC-2.3. A role whose only attribute was rank now triggers no PATCH at all.

    With ``rank`` gone and no Discord metadata, edit_kwargs is empty and the
    ``if not edit_kwargs: continue`` guard skips the call entirely.
    """
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    role = DCERole(id="r1", name="Admin", position=3)
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]

    patched: list[str] = []

    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Admin"})
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/stoat-r1",
            payload={},
            repeat=True,
            callback=lambda url, **kwargs: patched.append("hit"),  # type: ignore[misc]
        )
        m.get(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1", "roles": {}}, repeat=True)

        await run_roles(config, state, exports, events.append)

    assert state.role_map["r1"] == "stoat-r1", "the role must still be created"
    assert patched == []


async def test_run_roles_applies_permissions(tmp_path: Path) -> None:
    """The real phase applies source-bound grants without replacing role identity."""
    config, state, exports, meta = _bound_role_phase_setup(
        tmp_path, everyone_raw=1 << 10, role_raw=1 << 11
    )
    role_id = state.role_map["112"]
    bodies = []
    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/", payload={})
        mocked.put(
            f"{STOAT_URL}/servers/{state.stoat_server_id}/permissions/{role_id}",
            payload={},
            callback=_recorder(bodies),
        )
        mocked.put(f"{STOAT_URL}/servers/{state.stoat_server_id}/permissions/default", payload={})
        await run_roles(config, state, exports, lambda event: None)
        assert not [method for method, _ in mocked.requests if method == "POST"]
    assert bodies == [{"permissions": {"allow": meta.role_permissions["112"].allow, "deny": 0}}]
    assert bodies[0]["permissions"]["allow"] == 1 << 22
    assert state.role_map["112"] == role_id and state.roles_finalized == {"112"}


async def test_run_roles_does_not_apply_another_guilds_permissions(tmp_path: Path) -> None:
    """A stale discord_metadata.json from a different server grants nothing here (#971)."""
    from discord_ferry.errors import PermissionSafetyError

    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    meta = DiscordMetadata(
        guild_id="999",
        fetched_at="t",
        server_default_permissions=4_194_304,
        role_permissions={"r1": PermissionPair(allow=4_194_304, deny=0)},
        channel_metadata={},
        role_metadata={"r1": RoleMeta(hoist=True, position=3, name="Other")},
    )
    save_discord_metadata(meta, tmp_path)

    role = DCERole(id="r1", name="Mod")
    exports = [_make_export(guild_id="111", messages=[_make_message("m1", roles=[role])])]

    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Mod"})
        m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-r1", payload={}, repeat=True)
        m.put(f"{STOAT_URL}/servers/srv1/permissions/stoat-r1", payload={}, repeat=True)
        m.put(f"{STOAT_URL}/servers/srv1/permissions/default", payload={}, repeat=True)
        with pytest.raises(PermissionSafetyError):
            await run_roles(config, state, exports, events.append)
        sent = [(method, str(url)) for (method, url) in m.requests]

    assert not sent
    patched = [kw for (method, _), calls in m.requests.items() if method == "PATCH" for kw in calls]
    assert not [c for c in patched if c.kwargs.get("json", {}).get("hoist")]


async def test_run_channels_does_not_apply_another_guilds_overrides(tmp_path: Path) -> None:
    """Channel overwrites from a different server are not sent to this one (#971)."""
    from discord_ferry.discord.metadata import ChannelMeta
    from discord_ferry.errors import PermissionSafetyError

    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    save_discord_metadata(
        DiscordMetadata(
            guild_id="999",
            fetched_at="t",
            server_default_permissions=0,
            role_permissions={},
            channel_metadata={"222": ChannelMeta(nsfw=True)},
        ),
        tmp_path,
    )
    exports = [_make_export(guild_id="111", channel_id="222")]

    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/channels", payload={"_id": "stoat-ch1"}, repeat=True)
        m.patch(f"{STOAT_URL}/channels/stoat-ch1", payload={}, repeat=True)
        m.patch(f"{STOAT_URL}/servers/srv1", payload={}, repeat=True)
        with pytest.raises(PermissionSafetyError):
            await run_channels(config, state, exports, [].append)
        bodies = [
            c.kwargs.get("json", {})
            for (method, _), calls in m.requests.items()
            if method == "POST"
            for c in calls
        ]

    assert not bodies
    assert not m.requests


def test_ferry_min_permissions_value_pinned() -> None:
    """SC-27: Ferry's operating floor is deliberately narrow.

    It is what the Ferry account needs to *perform* a migration, not a fidelity
    surface — so it grants no voice, mention or audit-log bits even though batch 5
    (#109) made those translatable. Widening it must be a deliberate, reviewed act
    rather than a side effect of extending the Discord→Stoat map.
    """
    assert FERRY_MIN_PERMISSIONS == 1_022_361_624
    for bit in (30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40):
        assert not FERRY_MIN_PERMISSIONS & (1 << bit), f"unexpected bit {bit} in Ferry's floor"


async def test_run_roles_applies_server_defaults(tmp_path: Path) -> None:
    """Apply the exact source-derived default, without the migration account floor."""
    config, state, exports, meta = _bound_role_phase_setup(tmp_path, everyone_raw=1 << 11)
    bodies = []
    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/", payload={})
        mocked.put(
            f"{STOAT_URL}/servers/{state.stoat_server_id}/permissions/{state.role_map['112']}",
            payload={},
        )
        mocked.put(
            f"{STOAT_URL}/servers/{state.stoat_server_id}/permissions/default",
            payload={},
            callback=_recorder(bodies),
        )
        await run_roles(config, state, exports, lambda event: None)
    assert bodies == [{"permissions": meta.server_default_permissions}]
    assert meta.server_default_permissions == 1 << 22
    assert not state.permission_runtime.ready


async def test_run_roles_administrator_mask_passes_through_unmerged(tmp_path: Path) -> None:
    """A validated source administrator default retains the existing translation."""
    config, state, exports, meta = _bound_role_phase_setup(tmp_path, everyone_raw=1 << 3)
    bodies = []
    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/", payload={})
        mocked.put(
            f"{STOAT_URL}/servers/{state.stoat_server_id}/permissions/{state.role_map['112']}",
            payload={},
        )
        mocked.put(
            f"{STOAT_URL}/servers/{state.stoat_server_id}/permissions/default",
            payload={},
            callback=_recorder(bodies),
        )
        await run_roles(config, state, exports, lambda event: None)
    assert meta.server_default_permissions == ALL_STOAT_PERMISSIONS
    assert bodies == [{"permissions": ALL_STOAT_PERMISSIONS}]


async def test_run_roles_writes_zero_server_default(tmp_path: Path) -> None:
    """A source everyone with no mapped bit replaces Stoat's stock default with 0 (#1174)."""
    config, state, exports, meta = _bound_role_phase_setup(
        tmp_path, everyone_raw=0, server_default=77014766592
    )
    bodies = []
    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/", payload={})
        mocked.put(
            f"{STOAT_URL}/servers/{state.stoat_server_id}/permissions/{state.role_map['112']}",
            payload={},
        )
        mocked.put(
            f"{STOAT_URL}/servers/{state.stoat_server_id}/permissions/default",
            payload={},
            callback=_recorder(bodies),
        )
        await run_roles(config, state, exports, lambda event: None)
    assert meta.server_default_permissions == 0
    assert bodies == [{"permissions": 0}]


async def test_run_roles_dry_run_sends_no_zero_default(tmp_path: Path) -> None:
    config, state, exports, _ = _bound_role_phase_setup(
        tmp_path, everyone_raw=0, server_default=77014766592
    )
    config = dataclasses.replace(config, dry_run=True)
    with aioresponses() as mocked:
        await run_roles(config, state, exports, lambda event: None)
        assert not any(str(url).endswith("/permissions/default") for _, url in mocked.requests)


async def test_run_roles_refuses_default_replaced_after_preflight(tmp_path: Path) -> None:
    """A metadata file rewritten to 0 after preflight cannot pass the bound plan."""
    from discord_ferry.errors import PermissionSafetyError

    config, state, exports, _ = _bound_role_phase_setup(tmp_path, everyone_raw=1 << 11)
    path = tmp_path / "discord_metadata.json"
    data = json.loads(path.read_text())
    data["server_default_permissions"] = 0
    path.write_text(json.dumps(data))
    bodies = []
    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/", payload={})
        mocked.put(
            f"{STOAT_URL}/servers/{state.stoat_server_id}/permissions/{state.role_map['112']}",
            payload={},
        )
        mocked.put(
            f"{STOAT_URL}/servers/{state.stoat_server_id}/permissions/default",
            payload={},
            callback=_recorder(bodies),
        )
        with pytest.raises(PermissionSafetyError):
            await run_roles(config, state, exports, lambda event: None)
    assert bodies == []


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_no_metadata_no_permissions(tmp_path: Path) -> None:
    """ROLES phase makes no permission PUT calls when discord_metadata.json is absent."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    # No discord_metadata.json created in tmp_path.
    role = DCERole(id="r1", name="Mod")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]

    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Mod"})
        # No PUT mocks registered — any unexpected PUT would raise.
        await run_roles(config, state, exports, events.append)

    assert state.role_map["r1"] == "stoat-r1"
    # No permission-related warnings since no metadata existed.
    perm_warnings = [w for w in state.warnings if "permissions" in w.get("type", "")]
    assert len(perm_warnings) == 0


async def test_run_roles_permission_failure_stops_before_finalization(tmp_path: Path) -> None:
    """A bound permission-write failure stops the real role phase, retaining its ID."""
    from discord_ferry.errors import PermissionSafetyError

    config, state, exports, _ = _bound_role_phase_setup(tmp_path, role_raw=1 << 11)
    original = dict(state.role_map)
    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/", payload={})
        mocked.put(
            f"{STOAT_URL}/servers/{state.stoat_server_id}/permissions/{state.role_map['112']}",
            status=403,
            payload={"type": "Forbidden"},
        )
        with pytest.raises(PermissionSafetyError) as caught:
            await run_roles(config, state, exports, lambda event: None)
    assert caught.value.outcome.reason == "write_uncertain"
    assert caught.value.outcome.effects == "changes_possible"
    assert state.role_map == original and state.roles_finalized == set()
    assert not state.permission_runtime.ready
    assert not [w for w in state.warnings if w.get("type") == "role_permissions_failed"]


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_skip_threads(channel_attributes_only, tmp_path: Path) -> None:
    """CHANNELS phase skips thread exports when config.skip_threads is True."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, skip_threads=True)
    state = MigrationState(stoat_server_id="srv1")

    exports = [
        _make_export(channel_id="ch1", channel_name="general", category_id=""),
        _make_export(
            channel_id="th1",
            channel_name="my-thread",
            is_thread=True,
            parent_channel_name="general",
            category_id="",
        ),
    ]

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "stoat-ch1", "name": "general"},
        )
        # Only one POST expected — thread should be skipped.
        await run_channels(config, state, exports, events.append)

    assert "ch1" in state.channel_map
    assert "th1" not in state.channel_map


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_skip_threads_false(channel_attributes_only, tmp_path: Path) -> None:
    """CHANNELS phase includes threads when skip_threads is False (default)."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, skip_threads=False)
    state = MigrationState(stoat_server_id="srv1")

    exports = [
        _make_export(
            channel_id="th1",
            channel_name="my-thread",
            is_thread=True,
            parent_channel_name="general",
            category_id="",
        ),
    ]

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "stoat-th1", "name": "general-my-thread"},
        )
        await run_channels(config, state, exports, events.append)

    assert "th1" in state.channel_map


# ---------------------------------------------------------------------------
# Bug 4: 200-channel limit truncation
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_forum_threads_get_dedicated_category(
    channel_attributes_only, tmp_path: Path
) -> None:
    """Forum thread exports (type 15) create a dedicated category named after the forum."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, upload_delay=0)
    state = MigrationState(stoat_server_id="srv1")

    # Forum thread export (type 15, is_thread=True, parent_channel_name="Questions")
    exports = [
        _make_export(
            channel_id="ft1",
            channel_name="how-to-install",
            channel_type=15,
            is_thread=True,
            parent_channel_name="Questions",
            category_id="cat1",
            category="General",
        ),
    ]

    patch_body: dict[str, object] = {}

    with aioresponses() as m:
        # Channel creation.
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "stoat-ft1", "name": "Questions-how-to-install"},
        )
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            status=400,
            body="intentional forum index failure",
        )
        # Category upsert via PATCH /servers/srv1.
        m.patch(
            f"{STOAT_URL}/servers/srv1",
            payload={"_id": "srv1"},
            repeat=True,
            callback=lambda url, **kwargs: patch_body.update(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )

        await run_channels(config, state, exports, events.append)

    assert state.channel_map["ft1"] == "stoat-ft1"
    # The forum category should be in category_map.
    assert "forum-Questions" in state.category_map
    messages = _collect_events(events)
    assert any("forum category" in msg.lower() for msg in messages)
    # Verify the PATCH body contains the forum category with the channel.
    categories = patch_body.get("categories", [])
    assert len(categories) == 1  # type: ignore[arg-type]
    assert categories[0]["title"] == "Questions"  # type: ignore[index]
    assert categories[0]["channels"] == ["stoat-ft1"]  # type: ignore[index]


def _parent_meta(parent_type: int):
    """#1217: bound metadata whose source holds the export's parent with this type."""
    from discord_ferry.discord import client
    from discord_ferry.discord.metadata import DiscordMetadata, capture_permission_source

    parent = client._parse_channel(
        {"id": "cat1", "name": "Questions", "type": parent_type, "guild_id": "111"}
    )
    return DiscordMetadata(
        "111", "now", 0, {}, {}, permission_source=capture_permission_source("111", [], [parent])
    )


def _real_shape_post():
    return _make_export(
        channel_id="ft1",
        channel_name="how-to-install",
        channel_type=11,
        is_thread=True,
        parent_channel_name="Questions",
        category_id="cat1",
        category="Questions",
    )


async def _route_once(config, state, monkeypatch, parent_type):
    monkeypatch.setattr(
        structure_module, "load_bound_discord_metadata", lambda *_a, **_k: _parent_meta(parent_type)
    )
    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/channels", payload={"_id": "stoat-ft1", "name": "x"})
        m.post(f"{STOAT_URL}/servers/srv1/channels", payload={"_id": "stoat-idx", "name": "idx"})
        m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"}, repeat=True)
        await run_channels(config, state, [_real_shape_post()], lambda _e: None)


@pytest.mark.usefixtures("structure_binding_collaborator")
@pytest.mark.parametrize(("parent_type", "is_forum"), [(15, True), (16, True), (0, False)])
async def test_run_channels_routes_real_shape_forum_posts(
    channel_attributes_only,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    parent_type: int,
    is_forum: bool,
) -> None:
    """#1217 SC-1.7 to SC-1.9: a type 11 post under a forum parent gets the forum category."""
    state = MigrationState(stoat_server_id="srv1")
    await _route_once(_make_config(tmp_path, upload_delay=0), state, monkeypatch, parent_type)
    if is_forum:
        assert state.forum_category_names == {"forum-Questions": "Questions"}
        assert state.channel_categories["ft1"] == "forum-Questions"
        assert state.forum_channel_members == {"forum-Questions": ["ft1"]}
        assert state.channel_map["forum-index-forum-Questions"] == "stoat-idx"
    else:
        assert state.forum_category_names == {}
        assert not any(key.startswith("forum-index-") for key in state.channel_map)
        assert state.forum_channel_members == {}


@pytest.mark.usefixtures("structure_binding_collaborator")
@pytest.mark.parametrize("rerun", ["incremental", "resume"])
async def test_run_channels_forum_rerun_creates_nothing_new(
    channel_attributes_only, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rerun: str
) -> None:
    """#1217 SC-2.1, SC-2.2: a re-run reuses the forum category, index and post channel."""
    state = MigrationState(stoat_server_id="srv1")
    await _route_once(_make_config(tmp_path, upload_delay=0), state, monkeypatch, 15)
    assert state.forum_category_names == {"forum-Questions": "Questions"}
    before = (
        dict(state.channel_map),
        dict(state.category_map),
        {key: list(value) for key, value in state.forum_channel_members.items()},
    )
    config = _make_config(tmp_path, upload_delay=0, **{rerun: True})
    with aioresponses() as m:
        m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"}, repeat=True)
        await run_channels(config, state, [_real_shape_post()], lambda _e: None)
    assert not any(method == "POST" for method, _ in m.requests)
    assert (
        dict(state.channel_map),
        dict(state.category_map),
        {key: list(value) for key, value in state.forum_channel_members.items()},
    ) == before


PLAIN_FORUM = "forum-Ideas & help"
SECOND_FORUM = "forum-Ideas & help~301"


def _forums_meta(*forum_ids: str):
    """#1640: bound metadata listing forums only, as a later run's metadata does."""
    from discord_ferry.discord import client
    from discord_ferry.discord.metadata import DiscordMetadata, capture_permission_source

    forums = [
        client._parse_channel({"id": fid, "name": "forum", "type": 15, "guild_id": "111"})
        for fid in forum_ids
    ]
    return DiscordMetadata(
        "111", "now", 0, {}, {}, permission_source=capture_permission_source("111", [], forums)
    )


def _forum_post(post_id: str, forum_id: str, name: str = "Ideas & help"):
    return _make_export(
        channel_id=post_id,
        channel_name=f"post-{post_id}",
        channel_type=11,
        is_thread=True,
        parent_channel_name=name,
        category_id=forum_id,
        category=name,
    )


def _bind_forums(monkeypatch: pytest.MonkeyPatch, *forum_ids: str) -> None:
    monkeypatch.setattr(
        structure_module, "load_bound_discord_metadata", lambda *_a, **_k: _forums_meta(*forum_ids)
    )


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_separates_two_same_named_forums(
    channel_attributes_only, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1640 SC-1.2 (keys, members, owners): two forums named alike get two of everything."""
    _bind_forums(monkeypatch, "300", "301")
    state = MigrationState(stoat_server_id="srv1")
    exports = [_forum_post("222", "300"), _forum_post("333", "301")]
    with aioresponses() as m:
        for target_id in ("stoat-222", "stoat-333", "stoat-idx1", "stoat-idx2"):
            m.post(f"{STOAT_URL}/servers/srv1/channels", payload={"_id": target_id, "name": "x"})
        m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"}, repeat=True)
        await run_channels(_make_config(tmp_path, upload_delay=0), state, exports, lambda _e: None)
    assert set(state.category_map) == {PLAIN_FORUM, SECOND_FORUM}
    assert {k for k in state.channel_map if k.startswith("forum-index-")} == {
        f"forum-index-{PLAIN_FORUM}",
        f"forum-index-{SECOND_FORUM}",
    }
    assert state.forum_channel_members == {PLAIN_FORUM: ["222"], SECOND_FORUM: ["333"]}
    assert state.channel_categories["222"] == PLAIN_FORUM
    assert state.channel_categories["333"] == SECOND_FORUM
    assert state.forum_key_forums == {PLAIN_FORUM: ["300"], SECOND_FORUM: ["301"]}
    assert state.category_names == {PLAIN_FORUM: "Ideas & help", SECOND_FORUM: "Ideas & help (2)"}
    assert state.forum_category_names == state.category_names


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_records_the_owner_before_the_first_channel_is_created(
    channel_attributes_only, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1640 SC-1.3: a crash after the categories exist leaves no plain key without an owner."""
    from discord_ferry.errors import MigrationError

    _bind_forums(monkeypatch, "300", "301")
    state = MigrationState(stoat_server_id="srv1")
    exports = [_forum_post("222", "300"), _forum_post("333", "301")]
    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/channels", status=400)
        with pytest.raises(MigrationError):
            await run_channels(
                _make_config(tmp_path, upload_delay=0), state, exports, lambda _e: None
            )
    assert state.forum_key_forums == {PLAIN_FORUM: ["300"], SECOND_FORUM: ["301"]}
    with aioresponses() as m:
        for target_id in ("stoat-222", "stoat-333", "stoat-idx1", "stoat-idx2"):
            m.post(f"{STOAT_URL}/servers/srv1/channels", payload={"_id": target_id, "name": "x"})
        m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"}, repeat=True)
        await run_channels(
            _make_config(tmp_path, upload_delay=0, resume=True), state, exports, lambda _e: None
        )
    assert state.channel_categories["333"] == SECOND_FORUM
    assert state.forum_channel_members == {PLAIN_FORUM: ["222"], SECOND_FORUM: ["333"]}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_keeps_a_pre_change_merged_state_merged(
    channel_attributes_only, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1640 SC-3.1: a plain key with no owner entry keeps taking both forums' new posts."""
    _bind_forums(monkeypatch, "300", "301")
    state = MigrationState(
        stoat_server_id="srv1",
        channel_map={
            "222": "stoat-222",
            "333": "stoat-333",
            f"forum-index-{PLAIN_FORUM}": "stoat-idx",
        },
        category_map={PLAIN_FORUM: "stoat-cat"},
        category_names={PLAIN_FORUM: "Ideas & help"},
        forum_category_names={PLAIN_FORUM: "Ideas & help"},
        forum_channel_members={PLAIN_FORUM: ["222", "333"]},
        channel_categories={"222": PLAIN_FORUM, "333": PLAIN_FORUM},
    )
    exports = [_forum_post("444", "300"), _forum_post("555", "301")]
    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/channels", payload={"_id": "stoat-444", "name": "x"})
        m.post(f"{STOAT_URL}/servers/srv1/channels", payload={"_id": "stoat-555", "name": "x"})
        m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"}, repeat=True)
        await run_channels(
            _make_config(tmp_path, upload_delay=0, incremental=True),
            state,
            exports,
            lambda _e: None,
        )
    posts = [
        call for (method, _url), calls in m.requests.items() if method == "POST" for call in calls
    ]
    assert len(posts) == 2  # two post channels, no category and no index
    assert set(state.category_map) == {PLAIN_FORUM}
    assert state.forum_channel_members == {PLAIN_FORUM: ["222", "333", "444", "555"]}
    assert state.forum_key_forums == {}  # nothing invented an owner for a merged key


async def test_run_channels_dry_run_writes_no_owner_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1640 SC-3.3: a dry run writes placeholders and leaves the owner map empty."""
    _bind_forums(monkeypatch, "300", "301")
    state = MigrationState(stoat_server_id="srv1")
    exports = [_forum_post("222", "300"), _forum_post("333", "301")]
    await run_channels(
        _make_config(tmp_path, upload_delay=0, dry_run=True), state, exports, lambda _e: None
    )
    assert state.category_map == {
        PLAIN_FORUM: f"dry-cat-{PLAIN_FORUM}",
        SECOND_FORUM: f"dry-cat-{SECOND_FORUM}",
    }
    assert state.forum_key_forums == {}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_files_a_later_second_forum_post_under_its_own_key(
    channel_attributes_only, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1640 SC-1.6: run 2 holds only forum 301's new post; the metadata lists forums only."""
    _bind_forums(monkeypatch, "300", "301")
    state = MigrationState(
        stoat_server_id="srv1",
        channel_map={"222": "stoat-222", f"forum-index-{PLAIN_FORUM}": "stoat-idx"},
        category_map={PLAIN_FORUM: "stoat-cat"},
        category_names={PLAIN_FORUM: "Ideas & help"},
        forum_category_names={PLAIN_FORUM: "Ideas & help"},
        forum_channel_members={PLAIN_FORUM: ["222"]},
        channel_categories={"222": PLAIN_FORUM},
        forum_key_forums={PLAIN_FORUM: ["300"]},
    )
    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/channels", payload={"_id": "stoat-444", "name": "x"})
        m.post(f"{STOAT_URL}/servers/srv1/channels", payload={"_id": "stoat-idx2", "name": "x"})
        m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"}, repeat=True)
        await run_channels(
            _make_config(tmp_path, upload_delay=0, incremental=True),
            state,
            [_forum_post("444", "301")],
            lambda _e: None,
        )
    assert state.channel_categories["444"] == SECOND_FORUM
    assert state.forum_channel_members == {PLAIN_FORUM: ["222"], SECOND_FORUM: ["444"]}
    assert state.forum_key_forums == {PLAIN_FORUM: ["300"], SECOND_FORUM: ["301"]}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_adds_a_forum_id_only_to_an_existing_entry(
    channel_attributes_only, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1640: a legacy export (no forum id) writes no id, and a keyless merged key gains none."""
    _bind_forums(monkeypatch, "300")
    state = MigrationState(stoat_server_id="srv1")
    legacy = _make_export(
        channel_id="9",
        channel_name="old-post",
        channel_type=15,
        is_thread=True,
        parent_channel_name="Questions",
        category_id="999",
    )
    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/channels", payload={"_id": "stoat-9", "name": "x"})
        m.post(f"{STOAT_URL}/servers/srv1/channels", payload={"_id": "stoat-idx", "name": "x"})
        m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"}, repeat=True)
        await run_channels(_make_config(tmp_path, upload_delay=0), state, [legacy], lambda _e: None)
    assert "forum-Questions" in state.category_map
    assert state.forum_key_forums == {}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_records_a_second_forum_under_a_merged_key(
    channel_attributes_only, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1640: a merged entry grows when another real forum's post is filed under its key."""
    _bind_forums(monkeypatch, "300", "301", "302")
    state = MigrationState(
        stoat_server_id="srv1",
        channel_map={"222": "stoat-222", f"forum-index-{PLAIN_FORUM}": "stoat-idx"},
        category_map={PLAIN_FORUM: "stoat-cat"},
        category_names={PLAIN_FORUM: "Ideas & help"},
        forum_category_names={PLAIN_FORUM: "Ideas & help"},
        forum_channel_members={PLAIN_FORUM: ["222"]},
        channel_categories={"222": PLAIN_FORUM},
        forum_key_forums={PLAIN_FORUM: ["300", "301"]},
    )
    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/channels", payload={"_id": "stoat-666", "name": "x"})
        m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"}, repeat=True)
        await run_channels(
            _make_config(tmp_path, upload_delay=0, incremental=True),
            state,
            [_forum_post("666", "302")],
            lambda _e: None,
        )
    assert state.channel_categories["666"] == PLAIN_FORUM
    assert state.forum_key_forums == {PLAIN_FORUM: ["300", "301", "302"]}


def test_forum_category_titles_suffix_only_a_new_key_that_is_not_the_plain_key() -> None:
    from discord_ferry.migrator.structure import _forum_category_titles

    titles = _forum_category_titles(
        {PLAIN_FORUM: "Ideas & help", SECOND_FORUM: "Ideas & help", "forum-Solo": "Solo"},
        {PLAIN_FORUM: "300", SECOND_FORUM: "301", "forum-Solo": "400"},
        category_names={},
        category_map={},
    )
    assert titles == {
        PLAIN_FORUM: "Ideas & help",
        SECOND_FORUM: "Ideas & help (2)",
        "forum-Solo": "Solo",
    }


def test_forum_category_titles_number_namesakes_in_forum_id_order() -> None:
    from discord_ferry.migrator.structure import _forum_category_titles

    keys = {"forum-Q": "Q", "forum-Q~302": "Q", "forum-Q~301": "Q"}
    owners = {"forum-Q": "300", "forum-Q~302": "302", "forum-Q~301": "301"}
    titles = _forum_category_titles(keys, owners, category_names={}, category_map={})
    assert titles == {"forum-Q": "Q", "forum-Q~302": "Q (3)", "forum-Q~301": "Q (2)"}


def test_forum_category_titles_skip_a_suffix_another_category_already_uses() -> None:
    from discord_ferry.migrator.structure import _forum_category_titles

    titles = _forum_category_titles(
        {SECOND_FORUM: "Ideas & help"},
        {SECOND_FORUM: "301"},
        category_names={"12": "Ideas & help (2)"},
        category_map={"12": "stoat-x"},
    )
    assert titles == {SECOND_FORUM: "Ideas & help (3)"}


def test_forum_category_titles_never_rename_a_carried_key() -> None:
    from discord_ferry.migrator.structure import _forum_category_titles

    titles = _forum_category_titles(
        {SECOND_FORUM: "Ideas & help"},
        {SECOND_FORUM: "301"},
        category_names={SECOND_FORUM: "Kept name"},
        category_map={SECOND_FORUM: "stoat-x"},
    )
    assert titles == {SECOND_FORUM: "Kept name"}


def test_forum_category_titles_stay_within_32_characters() -> None:
    """SC-1.7: the suffix is kept and the name is trimmed, measured with truncate_name."""
    from discord_ferry.migrator.sanitize import truncate_name
    from discord_ferry.migrator.structure import _forum_category_titles

    name = "N" * 32
    titles = _forum_category_titles(
        {"forum-" + name: name, "forum-" + name + "~301": name},
        {"forum-" + name: "300", "forum-" + name + "~301": "301"},
        category_names={},
        category_map={},
    )
    second = titles["forum-" + name + "~301"]
    assert second == "N" * 28 + " (2)"
    assert len(second) == 32 and truncate_name(second) == second
    assert titles["forum-" + name] == name


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_truncates_at_200(channel_attributes_only, tmp_path: Path) -> None:
    """CHANNELS phase truncates to 200 channels, dropping threads first."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    # Create 195 main channels + 10 threads = 205 total.
    exports = []
    for i in range(195):
        exports.append(
            _make_export(
                channel_id=f"ch{i}",
                channel_name=f"channel-{i}",
                category_id="",
            )
        )
    for i in range(10):
        exports.append(
            _make_export(
                channel_id=f"th{i}",
                channel_name=f"thread-{i}",
                is_thread=True,
                parent_channel_name="general",
                category_id="",
            )
        )

    with aioresponses() as m:
        # Mock 200 channel creation calls.
        for _ in range(200):
            m.post(
                f"{STOAT_URL}/servers/srv1/channels",
                payload={"_id": f"stoat-ch-{_}", "name": f"ch-{_}"},
            )
        await run_channels(config, state, exports, events.append)

    # Exactly 200 channels created.
    assert len(state.channel_map) == 200

    # All 195 main channels should be preserved.
    for i in range(195):
        assert f"ch{i}" in state.channel_map

    # Equal-traffic threads retain export order, so only the first five fit.
    assert {k for k in state.channel_map if k.startswith("th")} == {f"th{i}" for i in range(5)}

    dropped_names = ", ".join(f"├─ thread-{i}" for i in range(5, 10))
    limit_warnings = [w for w in state.warnings if w.get("type") == "channel_limit"]
    assert limit_warnings == [
        {
            "phase": "channels",
            "type": "channel_limit",
            "message": f"Dropped 5 channel(s) exceeding 200 limit: {dropped_names}",
        }
    ]
    warning_events = [e for e in events if e.status == "warning"]
    assert [(e.phase, e.message) for e in warning_events].count(
        (
            "channels",
            "Total channels (205) exceeds Stoat limit of 200. "
            f"Dropped 5 channel(s): {dropped_names}",
        )
    ) == 1


# ---------------------------------------------------------------------------
# SERVER banner migration (S7)
# ---------------------------------------------------------------------------

BANNER_CDN = "https://cdn.discordapp.com/banners"


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_banner_uploaded_and_applied(tmp_path: Path) -> None:
    """SERVER phase downloads Discord banner, uploads to Autumn, and applies to Stoat server."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(autumn_url=AUTUMN_URL)
    exports = [_make_export(guild_id="111")]

    # Save discord metadata with a banner hash.
    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        banner_hash="abc123banner",
    )
    save_discord_metadata(meta, tmp_path)

    patch_bodies: list[dict[str, object]] = []

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/create",
            payload={"server": {"_id": "srv1", "name": "Test"}, "channels": []},
        )
        # CDN banner download.
        m.get(
            f"{BANNER_CDN}/111/abc123banner.png?size=1024",
            body=_VALID_PNG,
        )
        # Autumn banner upload.
        m.post(f"{AUTUMN_URL}/banners", payload={"id": "autumn-banner-id"})
        # PATCH to apply banner.
        m.patch(
            f"{STOAT_URL}/servers/srv1",
            payload={"_id": "srv1"},
            repeat=True,
            callback=lambda url, **kwargs: patch_bodies.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )

        await run_server(config, state, exports, events.append)

    assert state.stoat_server_id == "srv1"
    messages = _collect_events(events)
    assert any("banner" in msg.lower() for msg in messages)
    # Verify PATCH was called with banner field.
    assert any(b.get("banner") == "autumn-banner-id" for b in patch_bodies)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_banner_download_fails_graceful(tmp_path: Path) -> None:
    """SERVER phase logs a warning when banner CDN download returns non-200."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(autumn_url=AUTUMN_URL)
    exports = [_make_export(guild_id="111")]

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        banner_hash="abc123banner",
    )
    save_discord_metadata(meta, tmp_path)

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/create",
            payload={"server": {"_id": "srv1", "name": "Test"}, "channels": []},
        )
        m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"}, repeat=True)
        # CDN returns 404.
        m.get(
            f"{BANNER_CDN}/111/abc123banner.png?size=1024",
            status=404,
        )

        await run_server(config, state, exports, events.append)

    assert state.stoat_server_id == "srv1"
    banner_warnings = [w for w in state.warnings if w.get("type") == "banner_download_failed"]
    assert len(banner_warnings) == 1
    assert "404" in banner_warnings[0]["message"]


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_no_banner_skipped(tmp_path: Path) -> None:
    """SERVER phase skips banner download when no banner hash in metadata."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(autumn_url=AUTUMN_URL)
    exports = [_make_export(guild_id="111")]

    # Save metadata without banner hash (empty string default).
    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
    )
    save_discord_metadata(meta, tmp_path)

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/create",
            payload={"server": {"_id": "srv1", "name": "Test"}, "channels": []},
        )
        m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"}, repeat=True)
        # No CDN mock — if banner download were attempted, aioresponses would raise.

        await run_server(config, state, exports, events.append)

    assert state.stoat_server_id == "srv1"
    messages = _collect_events(events)
    assert not any("banner" in msg.lower() for msg in messages)


# ---------------------------------------------------------------------------
# Forum index channel
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("structure_binding_collaborator")
@pytest.mark.usefixtures("publication_permission_collaborator")
async def test_forum_index_channel_created(channel_attributes_only, tmp_path: Path) -> None:
    """Forum category with 2 posts creates an index channel with a pinned message
    that includes channel references and message counts."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, upload_delay=0)
    state = MigrationState(stoat_server_id="srv1")
    save_discord_metadata(
        DiscordMetadata(
            guild_id="111",
            fetched_at="t",
            server_default_permissions=0,
            role_permissions={},
            channel_metadata={
                "fp1": ChannelMeta(nsfw=False, position=1),
                "fp2": ChannelMeta(nsfw=False, position=0),
            },
        ),
        tmp_path,
    )

    # Two forum thread exports from the same parent forum.
    exports = [
        _make_export(
            channel_id="fp1",
            channel_name="first-post",
            channel_type=15,
            is_thread=True,
            parent_channel_name="my-forum",
            category_id="cat1",
            category="General",
            message_count=42,
        ),
        _make_export(
            channel_id="fp2",
            channel_name="second-post",
            channel_type=15,
            is_thread=True,
            parent_channel_name="my-forum",
            category_id="cat1",
            category="General",
            message_count=7,
        ),
    ]

    sent_messages: list[dict[str, object]] = []
    category_bodies: list[dict[str, object]] = []

    with aioresponses() as m:
        # Channel creation for the two forum posts.
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "stoat-fp1", "name": "my-forum-first-post"},
        )
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "stoat-fp2", "name": "my-forum-second-post"},
        )
        # Index channel creation.
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "01J5T000000000000000002000", "name": "my-forum-index"},
        )
        # Send index message.
        m.post(
            f"{STOAT_URL}/channels/01J5T000000000000000002000/messages",
            payload={"_id": "01J5T000000000000000002001"},
            callback=lambda url, **kwargs: sent_messages.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )
        # Pin the index message.
        m.post(
            f"{STOAT_URL}/channels/01J5T000000000000000002000/messages/01J5T000000000000000002001/pin",
            payload={},
        )
        # Category PATCH.
        m.patch(
            f"{STOAT_URL}/servers/srv1",
            payload={"_id": "srv1"},
            repeat=True,
            callback=lambda url, **kwargs: category_bodies.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )

        await run_channels(config, state, exports, events.append)

    # Index channel mapped in state.
    assert "forum-index-forum-my-forum" in state.channel_map
    assert state.channel_map["forum-index-forum-my-forum"] == "01J5T000000000000000002000"
    forum_category = category_bodies[-1]["categories"][0]  # type: ignore[index]
    assert forum_category["channels"] == ["01J5T000000000000000002000", "stoat-fp1", "stoat-fp2"]

    # The sent message contains channel references and message counts.
    assert len(sent_messages) == 1
    content = sent_messages[0].get("content", "")
    assert isinstance(content, str)
    assert "stoat-fp1" in content  # channel reference <#...>
    assert "stoat-fp2" in content
    assert "42" in content
    assert "7" in content

    # Masquerade is Discord Ferry.
    masq = sent_messages[0].get("masquerade", {})
    assert masq.get("name") == "Discord Ferry"  # type: ignore[union-attr]


@pytest.mark.usefixtures("structure_binding_collaborator")
@pytest.mark.usefixtures("publication_permission_collaborator")
async def test_forum_index_empty_forum(channel_attributes_only, tmp_path: Path) -> None:
    """Forum category with 0 posts sends 'No posts migrated.' message."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, upload_delay=0)
    # Pre-populate a forum category that has no channels assigned to it.
    # This simulates the case where forum_categories was detected but all posts got dropped.
    state = MigrationState(
        stoat_server_id="srv1",
        category_map={"forum-empty-forum": "stoat-cat-empty"},
    )

    # We need at least one export for run_channels to do anything. Use a normal channel
    # so no forum posts land in the forum category.
    exports = [
        _make_export(
            channel_id="ch1",
            channel_name="general",
            category_id="",
            category="",
        ),
    ]

    # Monkey-patch: inject forum_categories after channel collection.
    # Actually, the empty forum case is when forum_categories has entries but
    # all corresponding posts got dropped by the channel limit. We need to test
    # the implementation handles the case where category_channels has no entries
    # for a forum category.
    # The simplest way: create a forum thread export that will be collected
    # into forum_categories, but simulate 0 message_count.
    exports = [
        _make_export(
            channel_id="fp1",
            channel_name="lonely-post",
            channel_type=15,
            is_thread=True,
            parent_channel_name="empty-forum",
            category_id="cat1",
            category="General",
            message_count=0,
        ),
    ]

    sent_messages: list[dict[str, object]] = []

    with aioresponses() as m:
        # Channel creation for the forum post.
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "stoat-fp1", "name": "empty-forum-lonely-post"},
        )
        # Index channel creation.
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "01J5T000000000000000002000", "name": "empty-forum-index"},
        )
        # Send index message.
        m.post(
            f"{STOAT_URL}/channels/01J5T000000000000000002000/messages",
            payload={"_id": "01J5T000000000000000002001"},
            callback=lambda url, **kwargs: sent_messages.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )
        # Pin.
        m.post(
            f"{STOAT_URL}/channels/01J5T000000000000000002000/messages/01J5T000000000000000002001/pin",
            payload={},
        )
        # Category PATCH.
        m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"}, repeat=True)

        await run_channels(config, state, exports, events.append)

    assert len(sent_messages) == 1
    content = sent_messages[0].get("content", "")
    assert isinstance(content, str)
    # Post with 0 messages should still appear (it exists), but test the content.
    assert "stoat-fp1" in content


async def test_forum_index_not_created_in_dry_run(tmp_path: Path) -> None:
    """dry_run=True does not create forum index channels."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, dry_run=True)
    state = MigrationState(stoat_server_id="dry-srv")

    exports = [
        _make_export(
            channel_id="fp1",
            channel_name="post1",
            channel_type=15,
            is_thread=True,
            parent_channel_name="my-forum",
            category_id="cat1",
            category="General",
            message_count=10,
        ),
    ]

    with aioresponses():
        # No mocks needed — dry_run should not make API calls.
        await run_channels(config, state, exports, events.append)

    # Dry-run should map the channel but NOT create a forum index.
    assert "fp1" in state.channel_map
    assert "forum-index-forum-my-forum" not in state.channel_map


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_forum_index_failure_nonfatal(channel_attributes_only, tmp_path: Path) -> None:
    """api_create_channel failure for forum index logs a warning but does not crash."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    exports = [
        _make_export(
            channel_id="fp1",
            channel_name="post1",
            channel_type=15,
            is_thread=True,
            parent_channel_name="my-forum",
            category_id="cat1",
            category="General",
            message_count=5,
        ),
    ]

    with aioresponses() as m:
        # Channel creation for the forum post succeeds.
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "stoat-fp1", "name": "my-forum-post1"},
        )
        # Index channel creation FAILS.
        m.post(f"{STOAT_URL}/servers/srv1/channels", status=500)
        # Category PATCH.
        m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"})

        # Should NOT raise.
        await run_channels(config, state, exports, events.append)

    # The forum post channel should still be mapped.
    assert state.channel_map["fp1"] == "stoat-fp1"
    # No index channel should be in the map.
    assert "forum-index-forum-my-forum" not in state.channel_map
    # Warning should be recorded.
    idx_warnings = [w for w in state.warnings if w.get("type") == "forum_index_failed"]
    assert len(idx_warnings) == 1


# ---------------------------------------------------------------------------
# Banner download sends no Discord token (#975)
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_banner_download_sends_no_auth_header_even_with_a_token(tmp_path: Path) -> None:
    """Discord's CDN needs no token, so the SERVER phase never sends one (#975)."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, discord_token="Bot mytoken123")
    state = MigrationState(autumn_url=AUTUMN_URL, stoat_server_id="srv1")
    exports = [_make_export(guild_id="111")]

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        banner_hash="testhash",
    )
    save_discord_metadata(meta, tmp_path)

    captured_headers: list[dict[str, str]] = []

    def _capture_get(url: str, **kwargs: object) -> None:
        headers = kwargs.get("headers") or {}
        captured_headers.append(dict(headers))  # type: ignore[arg-type]

    with aioresponses() as m:
        m.get(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"})
        m.get(
            f"{BANNER_CDN}/111/testhash.png?size=1024",
            body=_VALID_PNG,
            callback=_capture_get,
        )
        m.post(f"{AUTUMN_URL}/banners", payload={"id": "autumn-banner-id"})
        m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"}, repeat=True)

        await run_server(config, state, exports, events.append)

    assert captured_headers, "Banner CDN request was not made"
    assert "Authorization" not in captured_headers[0]


# ---------------------------------------------------------------------------
# Phase 4: ROLES — Stoat role-cap handling (Task 6)
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_role_cap_truncates_and_warns(role_ordering_only, tmp_path: Path) -> None:
    """When the union exceeds the live server_roles limit, only the top-N by
    position are created and a role_limit_exceeded warning names the dropped count."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    # Export author posts under r1 only; the live metadata supplies four roles
    # at distinct positions. The limit is 2, so the two highest positions win.
    role_a = DCERole(id="r1", name="Admin")
    exports = [_make_export(messages=[_make_message("m1", roles=[role_a])])]

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        role_metadata={
            "r1": RoleMeta(name="Admin", position=0),
            "r2": RoleMeta(name="Mod", position=1),
            "r3": RoleMeta(name="VIP", position=2),
            "r4": RoleMeta(name="Top", position=3),
        },
    )
    save_discord_metadata(meta, tmp_path)

    created_names: list[str] = []

    with aioresponses() as m:
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        m.get(
            f"{STOAT_URL}/",
            payload={"features": {"limits": {"global": {"server_roles": 2}}}},
        )
        m.post(
            f"{STOAT_URL}/servers/srv1/roles",
            payload={"id": "stoat-x", "name": "x"},
            repeat=True,
            callback=lambda url, **kwargs: created_names.append(  # type: ignore[misc]
                kwargs.get("json", {}).get("name", "")
            ),
        )
        m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-x", payload={}, repeat=True)
        m.get(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1", "roles": {}})

        await run_roles(config, state, exports, events.append)

    # Only the two highest-position roles are created.
    assert len(created_names) == 2
    assert set(created_names) == {"Top", "VIP"}

    warnings = [w for w in state.warnings if w.get("type") == "role_limit_exceeded"]
    assert warnings, "expected a role_limit_exceeded warning"
    assert "2" in warnings[0]["message"]  # dropped count of 2 (4 union - 2 limit)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_too_many_roles_backstop_non_fatal(tmp_path: Path) -> None:
    """If api_create_role raises a TooManyRoles MigrationError mid-loop, the phase
    does not crash and a role_limit_exceeded warning is recorded."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    role_a = DCERole(id="r1", name="Admin")
    exports = [_make_export(messages=[_make_message("m1", roles=[role_a])])]

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        role_metadata={
            "r1": RoleMeta(name="Admin", position=0),
            "r2": RoleMeta(name="Mod", position=1),
        },
    )
    save_discord_metadata(meta, tmp_path)

    call_count = {"n": 0}

    async def _fake_create_role(*_args: object, **_kwargs: object) -> dict[str, str]:
        call_count["n"] += 1
        if call_count["n"] == 1:
            return {"id": "stoat-r2", "name": "Mod"}
        raise MigrationError("Stoat API error 400: TooManyRoles")

    with (
        aioresponses() as m,
        patch(
            "discord_ferry.migrator.structure.api_create_role",
            side_effect=_fake_create_role,
        ),
    ):
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        # Live limit high enough that pre-flight truncation does NOT engage;
        # the backstop is what must fire.
        m.get(
            f"{STOAT_URL}/",
            payload={"features": {"limits": {"global": {"server_roles": 200}}}},
        )
        m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-r2", payload={}, repeat=True)

        # Must not raise.
        await run_roles(config, state, exports, events.append)

    warnings = [w for w in state.warnings if w.get("type") == "role_limit_exceeded"]
    assert warnings, "expected a role_limit_exceeded backstop warning"


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_resume_truncation_deterministic(role_ordering_only, tmp_path: Path) -> None:
    """Two runs over identical discord_metadata truncate to the same top-N set."""
    config = _make_config(tmp_path, upload_delay=0)

    role_a = DCERole(id="r1", name="Admin")
    exports = [_make_export(messages=[_make_message("m1", roles=[role_a])])]

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        role_metadata={
            "r1": RoleMeta(name="Admin", position=0),
            "r2": RoleMeta(name="Mod", position=1),
            "r3": RoleMeta(name="VIP", position=2),
            "r4": RoleMeta(name="Top", position=3),
        },
    )
    save_discord_metadata(meta, tmp_path)

    # Run twice over identical metadata; the truncated set must be stable.
    first = await _run_and_collect(config, exports)
    second = await _run_and_collect(config, exports)
    assert first == second
    assert first == {"Top", "VIP"}


async def _run_and_collect(config: FerryConfig, exports: list[DCEExport]) -> set[str]:
    events: list[MigrationEvent] = []
    state = MigrationState(stoat_server_id="srv1")
    created_names: list[str] = []
    with aioresponses() as m:
        m.get(
            f"{STOAT_URL}/",
            payload={"features": {"limits": {"global": {"server_roles": 2}}}},
        )
        m.post(
            f"{STOAT_URL}/servers/srv1/roles",
            payload={"id": "stoat-x", "name": "x"},
            repeat=True,
            callback=lambda url, **kwargs: created_names.append(  # type: ignore[misc]
                kwargs.get("json", {}).get("name", "")
            ),
        )
        m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-x", payload={}, repeat=True)
        m.put(
            f"{STOAT_URL}/servers/srv1/permissions/stoat-x",
            payload={},
            repeat=True,
        )
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        m.get(
            f"{STOAT_URL}/servers/srv1",
            payload={"_id": "srv1", "roles": {"stoat-x": {"rank": 0}}},
            repeat=True,
        )
        await run_roles(config, state, exports, events.append)
    return set(created_names)


# ---------------------------------------------------------------------------
# S4 — role-icon upload failure degrades (never aborts the roles phase)
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_icon_upload_failure_degrades(tmp_path: Path) -> None:
    """A non-JSON Autumn icon response skips the icon (token-safe warning); phase completes."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1", autumn_url=AUTUMN_URL)

    role = DCERole(id="r1", name="Mods")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        role_metadata={"r1": RoleMeta(hoist=True, position=0, icon_hash="abc123")},
    )
    save_discord_metadata(meta, tmp_path)

    patch_bodies: list[dict[str, object]] = []

    with (
        aioresponses() as m,
        patch(
            "discord_ferry.migrator.structure.download_role_icon",
            new=AsyncMock(return_value=_VALID_PNG),
        ),
    ):
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Mods"})
        # Non-JSON 200 from Autumn -> AutumnUploadError (post-S1) -> caught by the broadened guard.
        m.post(
            f"{AUTUMN_URL}/icons",
            status=200,
            body=b"<html>SENTINEL_BODY</html>",
            content_type="text/html",
            repeat=True,
        )
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/stoat-r1",
            payload={},
            repeat=True,
            callback=lambda url, **kwargs: patch_bodies.append(  # type: ignore[misc]
                kwargs.get("json", {})
            ),
        )
        m.put(f"{STOAT_URL}/servers/srv1/permissions/stoat-r1", payload={}, repeat=True)

        # Must NOT raise — degrade, not abort.
        await run_roles(config, state, exports, events.append)

    icon_warnings = [w for w in state.warnings if w.get("type") == "role_icon_upload_failed"]
    assert icon_warnings  # icon skipped with a warning
    assert any(b.get("hoist") is True for b in patch_bodies)  # rank/hoist still applied
    # SC-18 token-safety: the warning carries no response body and no token.
    for w in icon_warnings:
        assert "SENTINEL_BODY" not in w["message"]
        assert config.token not in w["message"]


async def test_resolve_role_icon_tags_failure_with_caller_phase(tmp_path: Path) -> None:
    """The phase arg decides which warning bucket an icon failure lands in.

    Repair's --json declined set filters phase == "repair"; without this the
    failure would sit only under "roles" and never surface there. Default keeps
    the migration path on "roles".
    """
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1", autumn_url=AUTUMN_URL)

    with (
        aioresponses() as m,
        patch(
            "discord_ferry.migrator.structure.download_role_icon",
            new=AsyncMock(return_value=_VALID_PNG),
        ),
    ):
        # Autumn upload fails, so _resolve_role_icon appends role_icon_upload_failed.
        m.post(f"{AUTUMN_URL}/icons", status=500, body=b"nope", repeat=True)
        async with get_session(config) as session:
            repair_result = await _resolve_role_icon(
                session, config, state, "moderator", "111", "abc", phase="repair"
            )
            default_result = await _resolve_role_icon(
                session, config, state, "moderator", "111", "abc"
            )

    assert repair_result is None
    assert default_result is None
    upload_failures = [w for w in state.warnings if w["type"] == "role_icon_upload_failed"]
    assert any(w["phase"] == "repair" for w in upload_failures), state.warnings
    assert any(w["phase"] == "roles" for w in upload_failures), state.warnings
    for w in upload_failures:
        assert config.token not in w["message"]


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_icon_oserror_degrades(tmp_path: Path) -> None:
    """An OSError writing the temp icon file degrades (warning) instead of aborting."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1", autumn_url=AUTUMN_URL)

    role = DCERole(id="r1", name="Mods")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        role_metadata={"r1": RoleMeta(hoist=True, position=0, icon_hash="abc123")},
    )
    save_discord_metadata(meta, tmp_path)  # written before the write_bytes patch

    with (
        aioresponses() as m,
        patch(
            "discord_ferry.migrator.structure.download_role_icon",
            new=AsyncMock(return_value=_VALID_PNG),
        ),
        patch(
            "discord_ferry.migrator.structure.write_bytes_no_follow",
            side_effect=OSError("disk full"),
        ),
    ):
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Mods"})
        m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-r1", payload={}, repeat=True)
        m.put(f"{STOAT_URL}/servers/srv1/permissions/stoat-r1", payload={}, repeat=True)

        # Must NOT raise — the OSError on temp-file write degrades to a warning.
        await run_roles(config, state, exports, events.append)

    assert any(w.get("type") == "role_icon_upload_failed" for w in state.warnings)


@pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX symlinks")
async def test_role_icon_link_planted_at_the_staging_path_is_not_written_through(
    tmp_path: Path,
) -> None:
    """#960: ``role-icons/<role id>.png`` is a guessable name, so a planted link must fail."""
    victim = tmp_path / "owner-only.txt"
    victim.write_text("secret", encoding="utf-8")
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1", autumn_url=AUTUMN_URL)
    (tmp_path / "role-icons").mkdir()
    (tmp_path / "role-icons" / "111.png").symlink_to(victim)

    with (
        aioresponses(),
        patch(
            "discord_ferry.migrator.structure.download_role_icon",
            new=AsyncMock(return_value=_VALID_PNG),
        ),
    ):
        async with get_session(config) as session:
            result = await _resolve_role_icon(session, config, state, "moderator", "111", "abc")

    assert result is None
    assert victim.read_text(encoding="utf-8") == "secret"
    assert [w["type"] for w in state.warnings] == ["role_icon_upload_failed"]


@pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX symlinks")
async def test_role_icon_folder_planted_as_a_link_is_refused(tmp_path: Path) -> None:
    """#960: ``role-icons`` itself can be a planted link to somewhere else."""
    outside = tmp_path / "outside"
    outside.mkdir()
    output = tmp_path / "output"
    output.mkdir()
    (output / "role-icons").symlink_to(outside, target_is_directory=True)
    config = _make_config(output)
    state = MigrationState(stoat_server_id="srv1", autumn_url=AUTUMN_URL)

    uploaded: list[Path] = []

    async def fake_upload(
        session: object, autumn_url: object, tag: object, path: Path, token: object
    ) -> str:
        # Reached only if the icon was written somewhere. The staging file is deleted
        # after the upload, so the folder alone would look clean afterwards.
        uploaded.append(path)
        return "icon-1"

    with (
        aioresponses(),
        patch(
            "discord_ferry.migrator.structure.download_role_icon",
            new=AsyncMock(return_value=_VALID_PNG),
        ),
        patch("discord_ferry.migrator.structure.upload_to_autumn", new=fake_upload),
    ):
        async with get_session(config) as session:
            result = await _resolve_role_icon(session, config, state, "moderator", "111", "abc")

    assert result is None
    assert uploaded == []
    assert list(outside.iterdir()) == []
    assert [w["type"] for w in state.warnings] == ["role_icon_upload_failed"]


async def test_role_icon_normal_write_reaches_the_upload(tmp_path: Path) -> None:
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1", autumn_url=AUTUMN_URL)
    seen: list[bytes] = []

    async def fake_upload(
        session: object, autumn_url: object, tag: object, path: Path, token: object
    ) -> str:
        seen.append(path.read_bytes())
        return "icon-1"

    with (
        aioresponses(),
        patch(
            "discord_ferry.migrator.structure.download_role_icon",
            new=AsyncMock(return_value=_VALID_PNG),
        ),
        patch("discord_ferry.migrator.structure.upload_to_autumn", new=fake_upload),
    ):
        async with get_session(config) as session:
            result = await _resolve_role_icon(session, config, state, "moderator", "111", "abc")

    assert result == "icon-1"
    assert seen == [_VALID_PNG]
    assert state.warnings == []
    assert not (tmp_path / "role-icons" / "111.png").exists()


# ---------------------------------------------------------------------------
# Batch 2 — S1: migration lock survives the SERVER phase
# ---------------------------------------------------------------------------


def _meta_with_description(desc: str = "Cosy") -> DiscordMetadata:
    return DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        guild_description=desc,
    )


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_lock_marker_preserved_in_server_description_patch(tmp_path: Path) -> None:
    """S1 SC-1: run_server folds the lock marker into the description PATCH (token-safe)."""
    config = _make_config(tmp_path, server_id="srv1", token="secret-token-xyz")
    state = MigrationState(
        stoat_server_id="srv1", migration_lock_marker="[FERRY_LOCK:9999999999:host]"
    )
    save_discord_metadata(_meta_with_description("Cosy"), tmp_path)
    bodies: list[dict[str, object]] = []
    with aioresponses() as m:
        m.get(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1", "name": "S"})
        m.patch(
            f"{STOAT_URL}/servers/srv1",
            payload={},
            repeat=True,
            callback=lambda url, **kw: bodies.append(kw.get("json", {})),  # type: ignore[misc]
        )
        await run_server(config, state, [_make_export()], lambda e: None)
    desc_bodies = [b for b in bodies if "description" in b]
    assert len(desc_bodies) == 1
    assert "Cosy" in desc_bodies[0]["description"]  # type: ignore[operator]
    assert "[FERRY_LOCK:9999999999:host]" in desc_bodies[0]["description"]  # type: ignore[operator]
    assert all("secret-token-xyz" not in w.get("message", "") for w in state.warnings)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_lock_marker_adds_no_extra_server_patch(tmp_path: Path) -> None:
    """S1 SC-2: the marker folds into the existing description PATCH — no extra PATCH."""
    config = _make_config(tmp_path, server_id="srv1")
    state = MigrationState(stoat_server_id="srv1", migration_lock_marker="[FERRY_LOCK:1:h]")
    save_discord_metadata(_meta_with_description("Cosy"), tmp_path)
    bodies: list[dict[str, object]] = []
    with aioresponses() as m:
        m.get(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1", "name": "S"})
        m.patch(
            f"{STOAT_URL}/servers/srv1",
            payload={},
            repeat=True,
            callback=lambda url, **kw: bodies.append(kw.get("json", {})),  # type: ignore[misc]
        )
        await run_server(config, state, [_make_export()], lambda e: None)
    # Exactly one description-bearing PATCH (the marker is folded in, not a separate call).
    assert len([b for b in bodies if "description" in b]) == 1
    # #957: the migration floor must never reach the shared server default.
    assert not any("default_permissions" in b for b in bodies)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_create_path_description_has_no_lock_marker(tmp_path: Path) -> None:
    """S1 SC-3: the create path has no lock (empty marker) → description PATCH carries no marker."""
    config = _make_config(tmp_path)  # no server_id -> create path
    state = MigrationState()  # migration_lock_marker == ""
    save_discord_metadata(_meta_with_description("Cosy"), tmp_path)
    bodies: list[dict[str, object]] = []
    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/create",
            payload={"server": {"_id": "new1", "name": "S"}, "channels": []},
        )
        m.patch(
            f"{STOAT_URL}/servers/new1",
            payload={},
            repeat=True,
            callback=lambda url, **kw: bodies.append(kw.get("json", {})),  # type: ignore[misc]
        )
        await run_server(config, state, [_make_export()], lambda e: None)
    desc_bodies = [b for b in bodies if "description" in b]
    assert desc_bodies and desc_bodies[0]["description"] == "Cosy"
    assert all("[FERRY_LOCK" not in str(b.get("description", "")) for b in bodies)


# ---------------------------------------------------------------------------
# Batch 2 — S2: persist stoat_server_id immediately after create (--resume)
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_server_id_persisted_right_after_create(tmp_path: Path) -> None:
    """S2 SC-6: save_state runs right after create, with stoat_server_id already set."""
    config = _make_config(tmp_path)
    state = MigrationState()
    recorded: list[str] = []
    with (
        aioresponses() as m,
        patch(
            "discord_ferry.migrator.structure.save_state",
            side_effect=lambda s, d: recorded.append(s.stoat_server_id),
        ),
    ):
        m.post(
            f"{STOAT_URL}/servers/create",
            payload={"server": {"_id": "new1", "name": "S"}, "channels": []},
        )
        m.patch(f"{STOAT_URL}/servers/new1", payload={}, repeat=True)
        await run_server(config, state, [_make_export()], lambda e: None)
    assert recorded and recorded[0] == "new1"  # persisted immediately after create


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_resume_after_create_reuses_server(tmp_path: Path) -> None:
    """S2 SC-7: a --resume from a kill-after-create state reuses the server (no second create)."""
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")  # persisted post-create state
    with aioresponses() as m:
        m.get(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1", "name": "S"})
        m.patch(f"{STOAT_URL}/servers/srv1", payload={}, repeat=True)
        # No /servers/create mock — aioresponses raises if create fires.
        await run_server(config, state, [_make_export()], lambda e: None)
    assert state.stoat_server_id == "srv1"


async def test_dry_run_server_unchanged(tmp_path: Path) -> None:
    """S2 SC-8: dry-run uses a placeholder id and makes no HTTP calls."""
    config = _make_config(tmp_path, dry_run=True)
    state = MigrationState()
    with aioresponses():  # any request would raise
        await run_server(config, state, [_make_export()], lambda e: None)
    assert state.stoat_server_id.startswith("dry-server")


# ---------------------------------------------------------------------------
# Batch 2 — S3: run_roles resume finalizes attributes + permissions
# ---------------------------------------------------------------------------


def _meta_with_role(role_id: str = "r1") -> DiscordMetadata:
    return DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={role_id: PermissionPair(allow=1, deny=0)},
        channel_metadata={},
        role_metadata={role_id: RoleMeta(hoist=True, position=2)},
    )


async def test_resume_finalizes_unfinalized_role(tmp_path: Path) -> None:
    """Resume applies real attributes and bound grants to the existing identity."""
    config, state, exports, _ = _bound_role_phase_setup(tmp_path, role_raw=1 << 11, hoist=True)
    role_id = state.role_map["112"]
    attrs, grants = [], []
    with aioresponses() as mocked:
        mocked.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        mocked.get(f"{STOAT_URL}/", payload={})
        mocked.patch(
            f"{STOAT_URL}/servers/{state.stoat_server_id}/roles/{role_id}",
            payload={},
            repeat=True,
            callback=_recorder(attrs),
        )
        mocked.put(
            f"{STOAT_URL}/servers/{state.stoat_server_id}/permissions/{role_id}",
            payload={},
            callback=_recorder(grants),
        )
        await run_roles(config, state, exports, lambda event: None)
        assert not [method for method, _ in mocked.requests if method == "POST"]
    assert any(body.get("hoist") is True for body in attrs)
    assert grants == [{"permissions": {"allow": 1 << 22, "deny": 0}}]
    assert state.role_map["112"] == role_id and state.roles_finalized == {"112"}
    assert not state.permission_runtime.ready


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_resume_does_not_recreate_mapped_role(
    role_permission_collaborator, tmp_path: Path
) -> None:
    """S3 SC-10: the create pass skips an already-mapped role (no duplicate api_create_role)."""
    config = _make_config(tmp_path)
    state = MigrationState(
        stoat_server_id="srv1", role_map={"r1": "stoat-r1"}, roles_finalized=set()
    )
    exports = [_make_export(messages=[_make_message("m1", roles=[DCERole(id="r1", name="Mods")])])]
    save_discord_metadata(_meta_with_role("r1"), tmp_path)
    creates: list[object] = []
    with aioresponses() as m:
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        m.post(
            f"{STOAT_URL}/servers/srv1/roles",
            payload={"id": "should-not-happen"},
            repeat=True,
            callback=lambda url, **kw: creates.append(url),  # type: ignore[misc]
        )
        m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-r1", payload={}, repeat=True)
        m.put(f"{STOAT_URL}/servers/srv1/permissions/stoat-r1", payload={}, repeat=True)
        await run_roles(config, state, exports, lambda e: None)
    assert creates == []  # no create POST fired


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_incremental_finalized_role_skips_attrs_and_perms(tmp_path: Path) -> None:
    """S3 SC-11: a finalized role is skipped by both attrs and perms passes (no HTTP)."""
    config = _make_config(tmp_path)
    state = MigrationState(
        stoat_server_id="srv1", role_map={"r1": "stoat-r1"}, roles_finalized={"r1"}
    )
    exports = [_make_export(messages=[_make_message("m1", roles=[DCERole(id="r1", name="Mods")])])]
    save_discord_metadata(_meta_with_role("r1"), tmp_path)
    with aioresponses() as m:  # Only the server default write; any role PATCH/PUT/POST raises
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        await run_roles(config, state, exports, lambda e: None)
    assert state.roles_finalized == {"r1"}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_resume_retries_colour_for_unfinalized_role(tmp_path: Path) -> None:
    """SC-1.2: a mapped-but-unfinalized role with colour gets its colour retried."""
    config = _make_config(tmp_path)
    state = MigrationState(
        stoat_server_id="srv1", role_map={"r1": "stoat-r1"}, roles_finalized=set()
    )
    role = DCERole(id="r1", name="Admin", color="#00FF00")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]
    patch_body: dict[str, object] = {}
    creates: list[object] = []
    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/roles",
            payload={"id": "should-not-happen"},
            repeat=True,
            callback=lambda url, **kw: creates.append(url),  # type: ignore[misc]
        )
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/stoat-r1",
            payload={},
            callback=lambda url, **kw: patch_body.update(kw.get("json", {})),  # type: ignore[misc]
        )
        await run_roles(config, state, exports, lambda e: None)
    assert creates == []
    assert patch_body.get("colour") == "#00FF00"
    assert "r1" in state.roles_finalized


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_colour_failure_produces_warning(tmp_path: Path) -> None:
    """SC-1.4: a failed colour PATCH records role_colour_failed and still finalizes."""
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    role = DCERole(id="r1", name="Admin", color="#FF5733")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]
    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Admin"})
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/stoat-r1",
            status=400,
            repeat=True,
        )
        m.put(f"{STOAT_URL}/servers/srv1/permissions/stoat-r1", payload={}, repeat=True)
        await run_roles(config, state, exports, lambda e: None)
    colour_warnings = [w for w in state.warnings if w["type"] == "role_colour_failed"]
    assert len(colour_warnings) == 1
    assert "Admin" in colour_warnings[0]["message"]
    assert "r1" in state.roles_finalized


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_colour_applied_without_discord_metadata(tmp_path: Path) -> None:
    """SC-1.6: a role with colour but no discord metadata gets colour applied."""
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    role = DCERole(id="r1", name="Admin", color="#0000FF")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]
    patch_body: dict[str, object] = {}
    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Admin"})
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/stoat-r1",
            payload={},
            callback=lambda url, **kw: patch_body.update(kw.get("json", {})),  # type: ignore[misc]
        )
        await run_roles(config, state, exports, lambda e: None)
    assert patch_body.get("colour") == "#0000FF"
    assert "r1" in state.roles_finalized


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_invalid_colour_does_not_block_hoist(
    role_permission_collaborator, tmp_path: Path
) -> None:
    """SC-1.7: a bad colour hex produces a warning but hoist still fires."""
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    role = DCERole(id="r1", name="Admin", color="not-hex")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]
    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={"r1": PermissionPair(allow=1, deny=0)},
        channel_metadata={},
        role_metadata={"r1": RoleMeta(hoist=True, position=2, color="not-hex")},
    )
    save_discord_metadata(meta, tmp_path)
    hoist_body: dict[str, object] = {}
    with aioresponses() as m:
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Admin"})
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/stoat-r1",
            payload={},
            repeat=True,
            callback=lambda url, **kw: hoist_body.update(kw.get("json", {})),  # type: ignore[misc]
        )
        m.put(f"{STOAT_URL}/servers/srv1/permissions/stoat-r1", payload={}, repeat=True)
        await run_roles(config, state, exports, lambda e: None)
    colour_warnings = [w for w in state.warnings if w["type"] == "role_colour_failed"]
    assert len(colour_warnings) == 1
    assert hoist_body.get("hoist") is True
    assert "r1" in state.roles_finalized


_GRADIENT = "linear-gradient(90deg, #112233, #445566)"


def _colour_meta(**role_meta: RoleMeta) -> DiscordMetadata:
    """Saved Discord metadata holding only role attributes, keyed by Discord role id."""
    return DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        role_metadata=dict(role_meta),
    )


def _gradient_role_meta(name: str = "Admin") -> RoleMeta:
    return RoleMeta(name=name, color="#112233", secondary_color="#445566")


def _colour_bodies(bodies: list[dict[str, object]]) -> list[object]:
    """The `colour` of every role PATCH that set one (the hoist PATCH is left out)."""
    return [body["colour"] for body in bodies if "colour" in body]


def _colour_warning_types(state: MigrationState) -> list[str]:
    return [
        w["type"]
        for w in state.warnings
        if w["type"] in {"role_colour_failed", "role_gradient_refused"}
    ]


async def _run_colour_roles(
    tmp_path: Path,
    replies: list[tuple[int, str]],
    *,
    role: DCERole,
    meta: DiscordMetadata | None = None,
    state: MigrationState | None = None,
) -> tuple[MigrationState, list[dict[str, object]]]:
    """Run the roles phase for role r1, already mapped to ``stoat-r1`` and not finalized.

    ``replies`` is a (status, body) pair per PATCH to that role, in order; the last pair
    repeats. Returns the state and every PATCH body sent. ``meta`` is saved first, or the
    metadata file already in ``tmp_path`` is used.
    """
    config = _make_config(tmp_path)
    state = state or MigrationState(stoat_server_id="srv1", role_map={"r1": "stoat-r1"})
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]
    if meta is not None:
        save_discord_metadata(meta, tmp_path)
    bodies: list[dict[str, object]] = []

    def reply_with(status: int, body: str):  # type: ignore[no-untyped-def]
        def callback(url, **kwargs):  # type: ignore[no-untyped-def]
            bodies.append(kwargs.get("json", {}))
            return CallbackResult(status=status, body=body)

        return callback

    with (
        aioresponses() as m,
        patch("discord_ferry.migrator.api.asyncio.sleep", new_callable=AsyncMock),
    ):
        m.get(f"{STOAT_URL}/", payload={}, repeat=True)
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        m.put(f"{STOAT_URL}/servers/srv1/permissions/stoat-r1", payload={}, repeat=True)
        for index, (status, body) in enumerate(replies):
            m.patch(
                f"{STOAT_URL}/servers/srv1/roles/stoat-r1",
                callback=reply_with(status, body),
                repeat=index == len(replies) - 1,
            )
        await run_roles(config, state, exports, lambda event: None)
    return state, bodies


_ADMIN = DCERole(id="r1", name="Admin", color="#112233")


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_a_gradient_role_is_sent_its_gradient(tmp_path: Path) -> None:
    """SC-6.1 (#1247)."""
    state, bodies = await _run_colour_roles(
        tmp_path, [(200, "{}")], role=_ADMIN, meta=_colour_meta(r1=_gradient_role_meta())
    )
    assert _colour_bodies(bodies) == [_GRADIENT]
    assert state.role_colour_outcomes == {"r1": "gradient"}
    assert _colour_warning_types(state) == []


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_a_refused_gradient_falls_back_to_the_flat_colour(tmp_path: Path) -> None:
    """SC-6.2 (#1247): one more edit sends the flat colour, one warning names the role."""
    state, bodies = await _run_colour_roles(
        tmp_path,
        [(422, '{"type":"InvalidOperation"}'), (200, "{}")],
        role=_ADMIN,
        meta=_colour_meta(r1=_gradient_role_meta()),
    )
    assert _colour_bodies(bodies) == [_GRADIENT, "#112233"]
    assert _colour_warning_types(state) == ["role_gradient_refused"]
    [warning] = [w for w in state.warnings if w["type"] == "role_gradient_refused"]
    assert warning["message"] == (
        "Stoat refused the gradient colour for role 'Admin'. The flat colour was sent instead."
    )
    assert state.role_colour_outcomes == {"r1": "gradient_refused"}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_a_transient_failure_is_not_called_a_refusal(tmp_path: Path) -> None:
    """SC-6.3 (#1247): three 502 replies end the gradient edit; no flat edit, no outcome."""
    state, bodies = await _run_colour_roles(
        tmp_path,
        [(502, "Bad Gateway")] * 3 + [(200, "{}")],
        role=_ADMIN,
        meta=_colour_meta(r1=_gradient_role_meta()),
    )
    assert "#112233" not in _colour_bodies(bodies)
    assert set(_colour_bodies(bodies)) == {_GRADIENT}
    assert _colour_warning_types(state) == ["role_colour_failed"]
    assert state.role_colour_outcomes == {}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_both_colour_edits_refused(tmp_path: Path) -> None:
    """SC-6.4 (#1247): the role ends uncoloured, so only the existing failure warning is
    recorded, and no outcome: the report must not count it as fallen back to flat."""
    state, bodies = await _run_colour_roles(
        tmp_path,
        [(422, "no gradient"), (422, "no flat"), (200, "{}")],
        role=_ADMIN,
        meta=_colour_meta(r1=_gradient_role_meta()),
    )
    assert _colour_bodies(bodies) == [_GRADIENT, "#112233"]
    assert _colour_warning_types(state) == ["role_colour_failed"]
    assert state.role_colour_outcomes == {}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_a_refused_gradient_then_a_failed_flat_edit_records_no_outcome(
    tmp_path: Path,
) -> None:
    """#1247 whole-change review: a refusal, then a flat edit that fails for another reason
    (three 502 replies), leaves the role uncoloured and records nothing as fallen back."""
    state, bodies = await _run_colour_roles(
        tmp_path,
        [(400, "no gradient")] + [(502, "Bad Gateway")] * 3 + [(200, "{}")],
        role=_ADMIN,
        meta=_colour_meta(r1=_gradient_role_meta()),
    )
    assert _colour_bodies(bodies)[:2] == [_GRADIENT, "#112233"]
    assert _colour_warning_types(state) == ["role_colour_failed"]
    assert state.role_colour_outcomes == {}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_a_resumed_role_whose_colour_now_fails_loses_its_old_outcome(
    tmp_path: Path,
) -> None:
    """#1247 whole-change review: an unfinished role carries an outcome from an interrupted
    run; when both edits now fail, that outcome is cleared, so the report cannot count it."""
    prior = MigrationState(
        stoat_server_id="srv1",
        role_map={"r1": "stoat-r1"},
        role_colour_outcomes={"r1": "gradient_refused"},
    )
    state, _ = await _run_colour_roles(
        tmp_path,
        [(422, "no gradient"), (422, "no flat"), (200, "{}")],
        role=_ADMIN,
        meta=_colour_meta(r1=_gradient_role_meta()),
        state=prior,
    )
    assert _colour_warning_types(state) == ["role_colour_failed"]
    assert state.role_colour_outcomes == {}


@pytest.mark.usefixtures("structure_binding_collaborator")
@pytest.mark.parametrize("with_metadata", [True, False])
async def test_a_flat_role_is_sent_what_3_9_2_sent(tmp_path: Path, with_metadata: bool) -> None:
    """SC-6.5 (#1247): a flat role, or a run with no Discord token, sends one `#rrggbb`."""
    meta = _colour_meta(r1=RoleMeta(name="Admin", color="#112233")) if with_metadata else None
    state, bodies = await _run_colour_roles(tmp_path, [(200, "{}")], role=_ADMIN, meta=meta)
    assert _colour_bodies(bodies) == ["#112233"]
    assert state.role_colour_outcomes == {}
    assert _colour_warning_types(state) == []


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_the_warning_holds_no_stoat_reply(tmp_path: Path) -> None:
    """SC-6.6 (#1247): the reply text never reaches a warning or the report."""
    from discord_ferry.reporter import generate_report

    state, _ = await _run_colour_roles(
        tmp_path,
        [(422, "SECRET-BODY-MARKER"), (200, "{}")],
        role=_ADMIN,
        meta=_colour_meta(r1=_gradient_role_meta()),
    )
    assert not any("SECRET-BODY-MARKER" in w["message"] for w in state.warnings)
    report = generate_report(_make_config(tmp_path), state, [_make_export()])
    assert "SECRET-BODY-MARKER" not in json.dumps(report)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_a_gradient_that_fails_the_rule_check_sends_the_flat_colour_directly(
    tmp_path: Path,
) -> None:
    """Design, fallback bullet 4: a built string Ferry's own check rejects is never sent.

    `#1_0` parses as an int (underscores are allowed by int()), so the colour block runs,
    but the built gradient contains `_`, which Stoat's rule does not accept.
    """
    state, bodies = await _run_colour_roles(
        tmp_path,
        [(200, "{}")],
        role=_ADMIN,
        meta=_colour_meta(r1=RoleMeta(name="Admin", color="#1_0", secondary_color="#445566")),
    )
    assert _colour_bodies(bodies) == ["#1_0"]
    assert _colour_warning_types(state) == ["role_gradient_refused"]
    assert state.role_colour_outcomes == {"r1": "gradient_refused"}


async def test_a_dry_run_sends_nothing_and_records_nothing(tmp_path: Path) -> None:
    """SC-6.9 (#1247): run_roles returns after mapping the roles, before any Stoat edit.

    With saved Discord metadata the phase first reads Stoat's root for the role limit, a
    read that predates #1247. The test pins that it is the ONLY request, so a gradient
    PATCH (or any other write) in a dry run fails here.
    """
    config = _make_config(tmp_path, dry_run=True)
    state = MigrationState(stoat_server_id="srv1")
    save_discord_metadata(_colour_meta(r1=_gradient_role_meta()), tmp_path)
    exports = [_make_export(messages=[_make_message("m1", roles=[_ADMIN])])]
    with aioresponses() as m:
        m.get(f"{STOAT_URL}/", payload={}, repeat=True)
        await run_roles(config, state, exports, lambda event: None)
        assert [method for method, _ in m.requests] == ["GET"]
    assert state.role_colour_outcomes == {}


@pytest.mark.usefixtures("structure_binding_collaborator", "role_permission_collaborator")
async def test_a_gradient_goes_from_discords_reply_to_the_stoat_edit(tmp_path: Path) -> None:
    """SC-I1 (#1247): fetch, save, load, then the roles phase."""
    base = "https://discord.com/api/v10/guilds/111"
    roles = [
        {"id": "111", "name": "@everyone", "permissions": "0", "position": 0, "managed": False},
        {
            "id": "r1",
            "name": "Admin",
            "permissions": "0",
            "position": 1,
            "color": 0x112233,
            "hoist": False,
            "managed": False,
            "colors": {
                "primary_color": 0x112233,
                "secondary_color": 0x445566,
                "tertiary_color": None,
            },
        },
    ]
    with aioresponses() as mocked:
        mocked.get(base, payload={"id": "111", "name": "source"})
        mocked.get(base + "/roles", payload=roles)
        mocked.get(base + "/channels", payload=[])
        async with aiohttp.ClientSession() as session:
            fetched = await fetch_and_translate_guild_metadata(session, "test-token", "111")
    save_discord_metadata(fetched, tmp_path)

    state, bodies = await _run_colour_roles(tmp_path, [(200, "{}")], role=_ADMIN)

    assert _colour_bodies(bodies) == [_GRADIENT]
    assert state.role_colour_outcomes == {"r1": "gradient"}


@pytest.mark.usefixtures("structure_binding_collaborator", "role_ordering_only")
async def test_a_resume_after_a_stop_edits_only_the_unfinished_role(tmp_path: Path) -> None:
    """SC-I2 (#1247): role r1 is finalized and not edited again; r2 is sent its gradient once."""
    config = _make_config(tmp_path)
    state = MigrationState(
        stoat_server_id="srv1",
        role_map={"r1": "stoat-r1", "r2": "stoat-r2"},
        roles_finalized={"r1"},
        role_colour_outcomes={"r1": "gradient"},
    )
    save_discord_metadata(
        _colour_meta(
            r1=_gradient_role_meta("A"),
            r2=RoleMeta(name="B", color="#778899", secondary_color="#112233"),
        ),
        tmp_path,
    )
    roles = [
        DCERole(id="r1", name="A", color="#112233"),
        DCERole(id="r2", name="B", color="#778899"),
    ]
    exports = [_make_export(messages=[_make_message("m1", roles=roles)])]
    bodies: list[dict[str, object]] = []
    with aioresponses() as m:
        m.get(f"{STOAT_URL}/", payload={}, repeat=True)
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        # Only role 2 is registered: an edit to role 1 would raise.
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/stoat-r2",
            payload={},
            repeat=True,
            callback=lambda url, **kw: bodies.append(kw.get("json", {})),  # type: ignore[misc]
        )
        await run_roles(config, state, exports, lambda event: None)
    assert _colour_bodies(bodies) == ["linear-gradient(90deg, #778899, #112233)"]
    assert state.role_colour_outcomes == {"r1": "gradient", "r2": "gradient"}


@pytest.mark.usefixtures("structure_binding_collaborator", "role_ordering_only")
async def test_an_incremental_pass_adds_to_the_earlier_outcomes(tmp_path: Path) -> None:
    """SC-I3 (#1247), the send half: a new role gets its gradient and r1 keeps its outcome."""
    config = _make_config(tmp_path)
    state = MigrationState(
        stoat_server_id="srv1",
        role_map={"r1": "stoat-r1"},
        roles_finalized={"r1"},
        role_colour_outcomes={"r1": "gradient"},
    )
    save_discord_metadata(
        _colour_meta(
            r1=_gradient_role_meta("A"),
            r2=RoleMeta(name="B", color="#778899", secondary_color="#112233"),
        ),
        tmp_path,
    )
    roles = [
        DCERole(id="r1", name="A", color="#112233"),
        DCERole(id="r2", name="B", color="#778899"),
    ]
    exports = [_make_export(messages=[_make_message("m1", roles=roles)])]
    bodies: list[dict[str, object]] = []
    with aioresponses() as m:
        m.get(f"{STOAT_URL}/", payload={}, repeat=True)
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r2", "name": "B"})
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/stoat-r2",
            payload={},
            repeat=True,
            callback=lambda url, **kw: bodies.append(kw.get("json", {})),  # type: ignore[misc]
        )
        await run_roles(config, state, exports, lambda event: None)
    assert _colour_bodies(bodies) == ["linear-gradient(90deg, #778899, #112233)"]
    assert state.role_colour_outcomes == {"r1": "gradient", "r2": "gradient"}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_mark_at_end_finalizes_without_metadata(tmp_path: Path) -> None:
    """S3 SC-12: a completed run finalizes created roles even with no Discord metadata."""
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    exports = [_make_export(messages=[_make_message("m1", roles=[DCERole(id="r1", name="Mods")])])]
    # No save_discord_metadata -> permissions pass skipped, attrs no-op (position 0).
    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1"}, repeat=True)
        await run_roles(config, state, exports, lambda e: None)
    assert "r1" in state.roles_finalized


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_completed_run_finalizes_all_created_roles(
    role_ordering_only, tmp_path: Path
) -> None:
    """S3 SC-13: a normal completed run finalizes every created role."""
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    roles = [DCERole(id="r1", name="A"), DCERole(id="r2", name="B")]
    exports = [_make_export(messages=[_make_message("m1", roles=roles)])]
    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1"})
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r2"})
        m.get(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1", "roles": {}})
        await run_roles(config, state, exports, lambda e: None)
    assert state.roles_finalized == {"r1", "r2"}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_mid_phase_save(role_ordering_only, tmp_path: Path) -> None:
    """S3 SC-14: the create loop persists after every role (hard-kill durability)."""
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    roles = [DCERole(id=f"r{i}", name=f"R{i}") for i in range(1, 3)]
    exports = [_make_export(messages=[_make_message("m1", roles=roles)])]
    with (
        aioresponses() as m,
        patch("discord_ferry.migrator.structure.save_state") as spy,
    ):
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-x"}, repeat=True)
        m.get(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1", "roles": {}})
        await run_roles(config, state, exports, lambda e: None)
    # One save per role (2) + one finalize-at-end save (1) = 3.
    assert spy.call_count == 3


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_role_kill_and_resume_no_duplicates(role_ordering_only, tmp_path: Path) -> None:
    """A hard kill after role 2 of 3 persists both mappings; resume creates only role 3."""
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="01J5T000000000000000009000")
    roles = [DCERole(id="821", name="A"), DCERole(id="822", name="B"), DCERole(id="823", name="C")]
    exports = [_make_export(messages=[_make_message("m1", roles=roles)])]

    call_count = 0

    def kill_after_two(s: MigrationState, d: Path) -> None:
        nonlocal call_count
        save_state_real(s, d)
        call_count += 1
        if call_count == 2:
            raise KeyboardInterrupt

    with (
        aioresponses() as m,
        patch(
            "discord_ferry.migrator.structure.save_state",
            side_effect=kill_after_two,
        ),
    ):
        m.post(
            f"{STOAT_URL}/servers/01J5T000000000000000009000/roles",
            payload={"id": "01J5T000000000000000000601", "name": "A"},
        )
        m.post(
            f"{STOAT_URL}/servers/01J5T000000000000000009000/roles",
            payload={"id": "01J5T000000000000000000602", "name": "B"},
        )
        m.post(
            f"{STOAT_URL}/servers/01J5T000000000000000009000/roles",
            payload={"id": "01J5T000000000000000000603", "name": "C"},
        )
        with contextlib.suppress(KeyboardInterrupt):
            await run_roles(config, state, exports, lambda e: None)

    loaded = load_state(tmp_path)
    assert len(loaded.role_map) == 2
    assert loaded.role_map == {
        "821": "01J5T000000000000000000601",
        "822": "01J5T000000000000000000602",
    }
    assert set(loaded.created_role_names) == {"821", "822"}

    # Resume: only role 3 should be created.
    resumed_state = loaded
    with aioresponses() as m2:
        m2.post(
            f"{STOAT_URL}/servers/01J5T000000000000000009000/roles",
            payload={"id": "01J5T000000000000000000603", "name": "C"},
        )
        m2.get(
            f"{STOAT_URL}/servers/01J5T000000000000000009000",
            payload={"_id": "01J5T000000000000000009000", "roles": {}},
        )
        await run_roles(config, resumed_state, exports, lambda e: None)

    assert len(resumed_state.role_map) == 3
    assert resumed_state.role_map["823"] == "01J5T000000000000000000603"


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_too_many_roles_break_leaves_unmapped_unfinalized(tmp_path: Path) -> None:
    """S3 SC-15: a TooManyRoles break leaves the unmapped role out of roles_finalized."""
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    roles = [DCERole(id="r1", name="A"), DCERole(id="r2", name="B")]
    exports = [_make_export(messages=[_make_message("m1", roles=roles)])]
    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1"})
        m.post(f"{STOAT_URL}/servers/srv1/roles", status=400, body=b'{"type":"TooManyRoles"}')
        await run_roles(config, state, exports, lambda e: None)
    assert "r1" in state.role_map and "r2" not in state.role_map
    assert "r1" in state.roles_finalized and "r2" not in state.roles_finalized


# ---------------------------------------------------------------------------
# #137 — the role-icon path discards the message, so it re-derives the hint
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_icon_certificate_failure_explains_itself(tmp_path: Path) -> None:
    """A certificate failure uploading a role icon names the host and the override.

    This handler throws `str(exc)` away on purpose, so the hint upload_to_autumn
    already put in the message never reaches the user — it has to be re-derived
    from the __cause__ chain here. Dropping the `tls_hint(exc)` call leaves the
    bare fixed template, which the last two assertions reject: that bare template
    is the unactionable dead end #137 was filed about.
    """
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1", autumn_url=AUTUMN_URL)

    role = DCERole(id="r1", name="Mods")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        role_metadata={"r1": RoleMeta(hoist=True, position=0, icon_hash="abc123")},
    )
    save_discord_metadata(meta, tmp_path)

    key = aiohttp.client_reqrep.ConnectionKey(
        "cdn.stoatusercontent.com", 443, True, True, None, None, None
    )
    cert_error = aiohttp.ClientConnectorCertificateError(
        key, ssl.SSLCertVerificationError("unable to get local issuer certificate")
    )

    with (
        aioresponses() as m,
        patch(
            "discord_ferry.migrator.structure.download_role_icon",
            new=AsyncMock(return_value=_VALID_PNG),
        ),
    ):
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Mods"})
        m.post(f"{AUTUMN_URL}/icons", exception=cert_error, repeat=True)
        m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-r1", payload={}, repeat=True)
        m.put(f"{STOAT_URL}/servers/srv1/permissions/stoat-r1", payload={}, repeat=True)

        # Must NOT raise — a certificate failure on an icon degrades like any other.
        await run_roles(config, state, exports, events.append)

    icon_warnings = [w for w in state.warnings if w.get("type") == "role_icon_upload_failed"]
    assert icon_warnings
    message = icon_warnings[0]["message"]
    assert "cdn.stoatusercontent.com" in message
    assert "SSL_CERT_FILE" in message


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_icon_warning_never_carries_the_response_body(tmp_path: Path) -> None:
    """The hint is the only thing added — the Autumn body still never appears.

    Uses a non-retryable error status so the AutumnUploadError raised carries the
    response body verbatim. The pre-existing token-safety test uses a non-JSON 200,
    whose exception text is a fixed template, so it cannot see this: appending
    `{exc}` beside the hint would leave that test green and this one red.
    """
    events: list[MigrationEvent] = []
    # A distinctive token: the module default is "tok", three characters that a
    # substring check would clear even if the body were interpolated verbatim.
    config = _make_config(tmp_path, token="stoat-session-token-SENTINEL")
    state = MigrationState(stoat_server_id="srv1", autumn_url=AUTUMN_URL)

    role = DCERole(id="r1", name="Mods")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        role_metadata={"r1": RoleMeta(hoist=True, position=0, icon_hash="abc123")},
    )
    save_discord_metadata(meta, tmp_path)

    with (
        aioresponses() as m,
        patch(
            "discord_ferry.migrator.structure.download_role_icon",
            new=AsyncMock(return_value=_VALID_PNG),
        ),
    ):
        m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Mods"})
        m.post(
            f"{AUTUMN_URL}/icons",
            status=400,
            body=f"x-session-token echoed: {config.token} SENTINEL_BODY",
            repeat=True,
        )
        m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-r1", payload={}, repeat=True)
        m.put(f"{STOAT_URL}/servers/srv1/permissions/stoat-r1", payload={}, repeat=True)

        await run_roles(config, state, exports, events.append)

    icon_warnings = [w for w in state.warnings if w.get("type") == "role_icon_upload_failed"]
    assert icon_warnings
    for w in icon_warnings:
        assert "SENTINEL_BODY" not in w["message"]
        assert config.token not in w["message"]


# ---------------------------------------------------------------------------
# #135 — a refusing proxy must name itself at structure.py:408
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_a_refused_proxy_names_the_proxy(
    tmp_path: Path, fake_proxy, proxy_env, os_proxy
) -> None:
    """SC-135-28. Killing: proxy_hint defined and never called at structure.py:408.

    This handler throws `str(exc)` away on purpose (the Autumn body may echo
    x-session-token), so the hint upload_to_autumn already put in the message
    never reaches the user and has to be re-derived from the __cause__ chain.
    The same shape as the certificate test above it.

    Only the Autumn host is passed through to the real connector; the Stoat
    calls stay mocked, so exactly one request meets the proxy.
    """
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1", autumn_url=AUTUMN_URL)

    role = DCERole(id="r1", name="Mods")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]
    save_discord_metadata(
        DiscordMetadata(
            guild_id="111",
            fetched_at="t",
            server_default_permissions=0,
            role_permissions={},
            channel_metadata={},
            role_metadata={"r1": RoleMeta(hoist=True, position=0, icon_hash="abc123")},
        ),
        tmp_path,
    )

    make, _ = fake_proxy
    server = await make(b"403 Forbidden")
    port = server.sockets[0].getsockname()[1]
    async with server:
        with (
            os_proxy({}),
            proxy_env(HTTPS_PROXY=f"http://127.0.0.1:{port}"),
            aioresponses(passthrough=[AUTUMN_URL]) as m,
            patch(
                "discord_ferry.migrator.structure.download_role_icon",
                new=AsyncMock(return_value=_VALID_PNG),
            ),
        ):
            m.put(_DEFAULT_PERMISSIONS_URL, payload={}, repeat=True)
            m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-r1", "name": "Mods"})
            m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-r1", payload={}, repeat=True)
            m.put(f"{STOAT_URL}/servers/srv1/permissions/stoat-r1", payload={}, repeat=True)
            # Must NOT raise — a proxy failure on an icon degrades like any other.
            await run_roles(config, state, exports, events.append)

    icon_warnings = [w for w in state.warnings if w.get("type") == "role_icon_upload_failed"]
    assert icon_warnings
    message = icon_warnings[0]["message"]
    assert "Role icon upload failed" in message
    assert f"The request to autumn.test went through the proxy at 127.0.0.1:{port}" in message
    assert "FERRY_DISABLE_PROXY" in message


@pytest.mark.usefixtures("structure_binding_collaborator")
@pytest.mark.usefixtures("publication_permission_collaborator")
async def test_forum_index_duplicate_skips_the_pin(channel_attributes_only, tmp_path: Path) -> None:
    """SC-2.6: a duplicate index send leaves no id, so there is nothing to pin.

    Driven through real HTTP so the whole stack runs, including api.py's
    DuplicateNonce branch. The channel wiring below the send uses index_channel_id,
    not the message id, so it must still happen.
    """
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, upload_delay=0)
    state = MigrationState(stoat_server_id="srv1")

    exports = [
        _make_export(
            channel_id="fp1",
            channel_name="first-post",
            channel_type=15,
            is_thread=True,
            parent_channel_name="my-forum",
            category_id="cat1",
            category="General",
            message_count=42,
        ),
    ]

    pins: list[str] = []

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "stoat-fp1", "name": "my-forum-first-post"},
        )
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "01J5T000000000000000002000", "name": "my-forum-index"},
        )
        # The index message send answers with a still-cached Idempotency-Key.
        m.post(
            f"{STOAT_URL}/channels/01J5T000000000000000002000/messages",
            status=409,
            payload={"type": "DuplicateNonce", "location": "crates/x/src/lib.rs:1:1"},
        )
        m.get(
            f"{STOAT_URL}/channels/01J5T000000000000000002000/messages?limit=100&sort=Latest",
            payload=[],
        )
        # Registered so a stray pin is recorded rather than erroring out.
        m.post(
            f"{STOAT_URL}/channels/01J5T000000000000000002000/messages/01J5T000000000000000002001/pin",
            payload={},
            callback=lambda url, **kwargs: pins.append(str(url)),  # type: ignore[misc]
        )
        m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"}, repeat=True)

        await run_channels(config, state, exports, events.append)

    assert pins == [], "a pin was attempted against a message id that was never returned"
    # The channel wiring does not depend on the message id and must still have run.
    assert state.channel_map["forum-index-forum-my-forum"] == "01J5T000000000000000002000"


def _forum_index_exports() -> list[DCEExport]:
    return [
        _make_export(
            channel_id="fp1",
            channel_name="first-post",
            channel_type=15,
            is_thread=True,
            parent_channel_name="my-forum",
            category_id="cat1",
            category="General",
            message_count=42,
        ),
    ]


def _register_forum_index_channels(m: aioresponses, index_send_status: int) -> None:
    """Register the two channel creates and the index send for one forum."""
    m.post(
        f"{STOAT_URL}/servers/srv1/channels",
        payload={"_id": "stoat-fp1", "name": "my-forum-first-post"},
    )
    m.post(
        f"{STOAT_URL}/servers/srv1/channels",
        payload={"_id": "01J5T000000000000000002000", "name": "my-forum-index"},
    )
    if index_send_status == 409:
        m.post(
            f"{STOAT_URL}/channels/01J5T000000000000000002000/messages",
            status=409,
            payload={"type": "DuplicateNonce", "location": "crates/x/src/lib.rs:1:1"},
        )
        m.get(
            f"{STOAT_URL}/channels/01J5T000000000000000002000/messages?limit=100&sort=Latest",
            payload=[],
        )
    else:
        m.post(
            f"{STOAT_URL}/channels/01J5T000000000000000002000/messages",
            payload={"_id": "01J5T000000000000000002001"},
        )
        m.post(
            f"{STOAT_URL}/channels/01J5T000000000000000002000/messages/01J5T000000000000000002001/pin",
            payload={},
        )
    m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"}, repeat=True)


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_forum_index_slowmode_wait_reports_channel_context(
    channel_attributes_only,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded_sleeps: list[float],
) -> None:
    """The initial forum index gives its typed cooldown the channels context."""
    from discord_ferry.migrator.delivery import DeliveryResult
    from discord_ferry.state import DeliveryToken

    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, upload_delay=0)
    state = MigrationState(stoat_server_id="srv1")

    async def deliver_index(*, on_slowmode_wait, **_kwargs):
        await on_slowmode_wait(29)
        return DeliveryResult(
            "01J5T000000000000000002001",
            (),
            DeliveryToken("0" * 64, "1" * 64),
            True,
            False,
        )

    monkeypatch.setattr(structure_module, "deliver_part", deliver_index)
    with aioresponses() as remote:
        _register_forum_index_channels(remote, 200)
        await run_channels(config, state, _forum_index_exports(), events.append)

    assert [
        (event.phase, event.status, event.channel_name, event.detail)
        for event in events
        if event.status == "notice"
    ] == [
        (
            "channels",
            "notice",
            "my-forum-index",
            {"kind": "slowmode_wait", "retry_after_seconds": 29},
        )
    ]
    assert 29 in recorded_sleeps


@pytest.mark.usefixtures("structure_binding_collaborator")
@pytest.mark.usefixtures("publication_permission_collaborator")
async def test_forum_index_create_conflict_remains_unresolved(
    channel_attributes_only, tmp_path: Path
) -> None:
    """A new-format conflict without a history match cannot mark an index present."""
    config = _make_config(tmp_path, upload_delay=0)
    state = MigrationState(stoat_server_id="srv1")

    with aioresponses() as m:
        _register_forum_index_channels(m, 409)
        await run_channels(config, state, _forum_index_exports(), [].append)

    assert not state.forum_index_present_unknown_id
    assert "forum-my-forum" not in state.forum_index_message_ids
    source_id = hashlib.sha256(b"forum-my-forum").hexdigest()
    ref = DeliveryRef(source_id, source_id, "01J5T000000000000000002000", "forum_index")
    receipt = read_delivery_receipt(state, tmp_path, ref)
    assert receipt is not None
    assert receipt.parts[0].status == "uncertain"
    assert [item["type"] for item in state.warnings if item["type"] == "forum_index_failed"] == [
        "forum_index_failed"
    ]


@pytest.mark.usefixtures("structure_binding_collaborator")
@pytest.mark.usefixtures("publication_permission_collaborator")
async def test_forum_index_create_success_does_not_mark_the_forum(
    channel_attributes_only, tmp_path: Path
) -> None:
    """#560: a normal create send leaves the marker set empty."""
    config = _make_config(tmp_path, upload_delay=0)
    state = MigrationState(stoat_server_id="srv1")

    with aioresponses() as m:
        _register_forum_index_channels(m, 200)
        await run_channels(config, state, _forum_index_exports(), [].append)

    assert state.forum_index_present_unknown_id == set()
    assert state.channel_map["forum-index-forum-my-forum"] == "01J5T000000000000000002000"


@pytest.mark.usefixtures("structure_binding_collaborator")
@pytest.mark.usefixtures("publication_permission_collaborator")
async def test_forum_index_create_success_records_the_message_id(
    channel_attributes_only, tmp_path: Path
) -> None:
    """#560: a successful create send records the index message id.

    Without it the REPORT-phase rebuild finds no id and posts a second, separately
    pinned index message next to this one.
    """
    config = _make_config(tmp_path, upload_delay=0)
    state = MigrationState(stoat_server_id="srv1")

    with aioresponses() as m:
        _register_forum_index_channels(m, 200)
        await run_channels(config, state, _forum_index_exports(), [].append)

    assert state.forum_index_message_ids == {"forum-my-forum": "01J5T000000000000000002001"}
    assert state.forum_index_present_unknown_id == set()


@pytest.mark.usefixtures("structure_binding_collaborator")
@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("forum_permission_unit_boundary")
async def test_report_rebuild_after_a_create_edits_the_created_message(
    channel_attributes_only, tmp_path: Path
) -> None:
    """#560: create then REPORT rebuild in one run edits one message and sends none.

    The distinguishing input is the rebuild's own requests: one PATCH to the id the
    create returned, and zero POSTs to the channel's messages route.
    """
    from discord_ferry.core.engine import _rebuild_forum_indexes

    config = _make_config(tmp_path, upload_delay=0)
    state = MigrationState(stoat_server_id="srv1")

    with aioresponses() as m:
        _register_forum_index_channels(m, 200)
        await run_channels(config, state, _forum_index_exports(), [].append)

    sends: list[str] = []
    edits: list[str] = []
    events: list[MigrationEvent] = []
    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/channels/01J5T000000000000000002000/messages",
            payload={"_id": "second-index"},
            callback=lambda url, **kwargs: sends.append(str(url)),  # type: ignore[misc]
            repeat=True,
        )
        m.post(
            f"{STOAT_URL}/channels/01J5T000000000000000002000/messages/second-index/pin", payload={}
        )
        m.patch(
            f"{STOAT_URL}/channels/01J5T000000000000000002000/messages/01J5T000000000000000002001",
            payload={},
            callback=lambda url, **kwargs: edits.append(str(url)),  # type: ignore[misc]
        )
        await _rebuild_forum_indexes(config, state, events.append)

    assert sends == [], "the rebuild posted a second index next to the created one"
    assert edits == [
        f"{STOAT_URL}/channels/01J5T000000000000000002000/messages/01J5T000000000000000002001"
    ]
    assert state.forum_index_message_ids == {"forum-my-forum": "01J5T000000000000000002001"}


@pytest.mark.usefixtures("structure_binding_collaborator")
@pytest.mark.usefixtures("publication_permission_collaborator")
async def test_forum_index_create_success_clears_a_stale_mark(
    channel_attributes_only, tmp_path: Path
) -> None:
    """#560: a carried mark does not survive a create that returned a real id."""
    config = _make_config(tmp_path, upload_delay=0)
    state = MigrationState(
        stoat_server_id="srv1", forum_index_present_unknown_id={"forum-my-forum"}
    )

    with aioresponses() as m:
        _register_forum_index_channels(m, 200)
        await run_channels(config, state, _forum_index_exports(), [].append)

    assert state.forum_index_present_unknown_id == set()


@pytest.mark.usefixtures("forum_permission_unit_boundary")
async def test_report_rebuild_legacy_unknown_index_posts_no_second_index(
    tmp_path: Path,
) -> None:
    """Carried legacy unknown-id evidence still selects pinned recovery, not creation."""
    from discord_ferry.core.engine import _rebuild_forum_indexes

    config = _make_config(tmp_path, upload_delay=0)
    state = MigrationState(
        stoat_server_id="srv1",
        channel_map={
            "forum-index-forum-my-forum": "01J5T000000000000000002000",
            "fp1": "stoat-fp1",
        },
        forum_category_names={"forum-my-forum": "my-forum"},
        forum_channel_members={"forum-my-forum": ["fp1"]},
        forum_index_present_unknown_id={"forum-my-forum"},
    )

    sends: list[str] = []
    events: list[MigrationEvent] = []
    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/channels/01J5T000000000000000002000/messages",
            payload={"_id": "second-index"},
            callback=lambda url, **kwargs: sends.append(str(url)),  # type: ignore[misc]
            repeat=True,
        )
        m.post(
            f"{STOAT_URL}/channels/01J5T000000000000000002000/messages/second-index/pin", payload={}
        )
        m.post(f"{STOAT_URL}/channels/01J5T000000000000000002000/search", payload=[])
        await _rebuild_forum_indexes(config, state, events.append)

    assert sends == [], "the rebuild posted a second index next to the one already on the server"
    assert state.forum_index_present_unknown_id == {"forum-my-forum"}
    assert [e.status for e in events] == ["warning"]


@pytest.mark.usefixtures("structure_binding_collaborator")
@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("forum_permission_unit_boundary")
async def test_report_index_delivery_recovery_keeps_uncertain_initial_create(
    channel_attributes_only,
    tmp_path: Path,
) -> None:
    """A report render change cannot authorize another POST for an uncertain initial index."""
    from aioresponses import CallbackResult

    from discord_ferry.core.engine import _rebuild_forum_indexes

    config = _make_config(tmp_path, upload_delay=0)
    state = MigrationState(stoat_server_id="srv1")
    with aioresponses() as http:
        _register_forum_index_channels(http, 409)
        await run_channels(config, state, _forum_index_exports(), lambda event: None)
    assert not state.forum_index_message_ids
    sends = []

    def create(url, **kwargs):
        sends.append(str(url))
        return CallbackResult(payload={"_id": "01J5T000000000000000002002"})

    url = f"{STOAT_URL}/channels/01J5T000000000000000002000/messages"
    with aioresponses() as http:
        http.get(f"{url}?limit=100&sort=Latest", payload=[])
        http.post(url, callback=create)
        http.post(f"{url}/01J5T000000000000000002002/pin", payload={})
        await _rebuild_forum_indexes(config, state, lambda event: None)
    assert sends == []
    assert not state.forum_index_message_ids
    assert not state.forum_index_present_unknown_id
    assert any(warning["type"] == "forum_index_rebuild_failed" for warning in state.warnings)


@pytest.mark.usefixtures("structure_binding_collaborator")
@pytest.mark.usefixtures("publication_permission_collaborator")
@pytest.mark.usefixtures("forum_permission_unit_boundary")
async def test_report_index_delivery_recovery_does_not_dispatch_prepared_render(
    channel_attributes_only, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shared session cannot send changed report content under an initial receipt hash."""
    from aioresponses import CallbackResult

    from discord_ferry.core.engine import _rebuild_forum_indexes
    from discord_ferry.errors import StateError
    from discord_ferry.migrator import delivery

    config = _make_config(tmp_path, upload_delay=0)
    state = MigrationState(stoat_server_id="srv1")
    writer = delivery.write_delivery_receipt
    interrupted = False

    def fail_before_dispatch(*args):
        nonlocal interrupted
        receipt = args[-1]
        if not interrupted and receipt.parts[0].status == "uncertain":
            interrupted = True
            raise StateError("receipt transition could not be saved")
        return writer(*args)

    monkeypatch.setattr(delivery, "write_delivery_receipt", fail_before_dispatch)
    sends = []

    def create(url, **kwargs):
        sends.append(kwargs["json"]["content"])
        return CallbackResult(payload={"_id": "01J5T000000000000000002002"})

    url = f"{STOAT_URL}/channels/01J5T000000000000000002000/messages"
    with aioresponses() as http:
        async with aiohttp.ClientSession() as session:
            config.session = session
            _register_forum_index_channels(http, 200)
            await run_channels(config, state, _forum_index_exports(), lambda event: None)
            assert interrupted
            # The saved initial part is prepared, and this same session still holds
            # its fresh-part capability. No send was authorized before the write fault.
            http.get(f"{url}?limit=100&sort=Latest", payload=[])
            http.post(url, callback=create)
            http.post(f"{url}/01J5T000000000000000002002/pin", payload={})
            await _rebuild_forum_indexes(config, state, lambda event: None)
            assert not [key for key in http.requests if key[0] == "POST" and str(key[1]) == url]
    assert sends == []
    assert not state.forum_index_message_ids


async def test_report_recover_only_cannot_rotate_a_rejected_render(tmp_path: Path) -> None:
    """Lookup-only recovery must not replace preserved identity even if retry is allowed."""
    from discord_ferry.errors import DeliveryUnresolvedError
    from discord_ferry.migrator import delivery
    from discord_ferry.state import (
        DeliveryPart,
        DeliveryReceipt,
        ensure_delivery_namespace,
        write_delivery_receipt,
    )

    config = _make_config(tmp_path)
    state = MigrationState()
    ensure_delivery_namespace(state, tmp_path, config.stoat_url)
    ref = DeliveryRef("source", "source", "01J5T000000000000000002000", "forum_index")
    key = delivery.delivery_key(state.delivery_namespace, ref, 0, 0)
    receipt = DeliveryReceipt(
        1,
        state.delivery_namespace,
        state.delivery_service_digest,
        ref,
        "a" * 64,
        [DeliveryPart(0, key, status="confirmed_rejected")],
    )
    write_delivery_receipt(state, tmp_path, receipt)
    with aioresponses() as http:
        http.get(
            f"{STOAT_URL}/channels/{ref.destination_channel_id}/messages?limit=100&sort=Latest",
            payload=[],
        )
        async with aiohttp.ClientSession() as session:
            with pytest.raises(DeliveryUnresolvedError):
                await delivery.deliver_part(
                    session=session,
                    config=config,
                    state=state,
                    ref=ref,
                    part_index=0,
                    part_count=1,
                    render_digest="b" * 64,
                    content="changed render",
                    allow_rejected_retry=True,
                    recover_only=True,
                )
        assert all(method == "GET" for method, _ in http.requests)
    assert read_delivery_receipt(state, tmp_path, ref) == receipt


# ---------------------------------------------------------------------------
# created_channel_names: the name Ferry SENT, from the create response (#289)
# ---------------------------------------------------------------------------
#
# Fixture rule for every test below: the Discord id, the Stoat id and the name
# are three distinct literals. Seeding any two from one value is what lets a
# rename test pass against a broken implementation.


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_records_the_created_name(
    channel_attributes_only, tmp_path: Path
) -> None:
    """SC-2.2. The ordinary case."""
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    exports = [_make_export(channel_id="d-100", channel_name="general", category_id="")]

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "01JSTOATCH00000000000AAA", "name": "general"},
        )
        await run_channels(config, state, exports, [].append)

    assert state.channel_map == {"d-100": "01JSTOATCH00000000000AAA"}
    assert state.created_channel_names == {"d-100": "general"}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_the_recorded_name_comes_from_the_response(
    channel_attributes_only, tmp_path: Path
) -> None:
    """SC-2.3. In every OTHER test the sent name and the returned name are equal.

    Only a response whose name differs from what Ferry sent can distinguish
    recording result["name"] from recording the local unique_name. Without this
    test both implementations pass the whole suite.

    Recording the response is what makes any server-side normalisation invisible
    to the rename check rather than a false positive on every affected channel.
    """
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    exports = [_make_export(channel_id="d-100", channel_name="general", category_id="")]

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "01JSTOATCH00000000000AAA", "name": "general-normalised"},
        )
        await run_channels(config, state, exports, [].append)

    assert state.created_channel_names == {"d-100": "general-normalised"}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_a_name_over_32_characters_records_the_truncated_value(
    channel_attributes_only, tmp_path: Path
) -> None:
    """SC-2.4. The truncation trap, and the reason this field is not the Discord name.

    make_unique_channel_name cuts to 32 characters. Recording ch.name would make
    ferry check report channel_renamed for every long channel on a server nobody
    edited, and it would only show on real data.
    """
    long_name = "this-channel-name-is-definitely-longer-than-thirty-two"
    truncated = long_name[:32]
    assert len(truncated) == 32
    assert truncated != long_name

    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    exports = [_make_export(channel_id="d-100", channel_name=long_name, category_id="")]

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "01JSTOATCH00000000000AAA", "name": truncated},
        )
        await run_channels(config, state, exports, [].append)

    assert state.created_channel_names == {"d-100": truncated}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_a_collision_pair_records_distinct_suffixed_names(
    channel_attributes_only, tmp_path: Path
) -> None:
    """SC-2.5. Two channels truncating to the same 32 characters.

    make_unique_channel_name appends "-1" to the second. Recording ch.name would
    record the same value twice and then report a rename for the suffixed one.
    """
    base = "a-very-long-channel-name-that-collides-here"
    first = base[:32]
    second = f"{base[: 32 - 2]}-1"

    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    exports = [
        _make_export(channel_id="d-100", channel_name=base, category_id=""),
        _make_export(channel_id="d-101", channel_name=base, category_id=""),
    ]

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "01JSTOATCH00000000000AAA", "name": first},
        )
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "01JSTOATCH00000000000BBB", "name": second},
        )
        await run_channels(config, state, exports, [].append)

    assert state.created_channel_names == {"d-100": first, "d-101": second}
    assert first != second


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_a_voice_retry_records_the_retrys_response(
    channel_attributes_only, tmp_path: Path
) -> None:
    """SC-2.6. The retry reassigns the response INSIDE an except block.

    A voice channel that fails is retried as text. The id-map write sits
    OUTSIDE the try, so `result` there is whichever attempt succeeded, and the
    name write belongs beside it.

    A name write placed next to the first response read never executes on this
    path, because the exception jumps past it, so that implementation records
    nothing at all for every voice channel. A test driving only the success path
    cannot see that, which is why the two responses carry different name
    literals here.
    """
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    exports = [
        _make_export(channel_id="d-100", channel_name="voice-room", category_id="", channel_type=2)
    ]

    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/channels", status=500, body="voice unsupported")
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "01JSTOATCH00000000000AAA", "name": "voice-room-as-text"},
        )
        await run_channels(config, state, exports, [].append)

    assert state.channel_map == {"d-100": "01JSTOATCH00000000000AAA"}
    assert state.created_channel_names == {"d-100": "voice-room-as-text"}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_the_forum_index_channel_records_its_name(
    channel_attributes_only, tmp_path: Path
) -> None:
    """SC-2.7. channel_map keys are not all Discord snowflakes.

    The forum index writer stores a synthetic `forum-index-{key}`, and its name
    goes through make_unique_channel_name like any other, so it truncates
    identically. Recording only at the main create site leaves every forum index
    channel nameless, and ferry check then reports ok for a renamed one.

    The name is keyed exactly as the id, so the check's lookup needs no special
    case for the synthetic key.
    """
    config = _make_config(tmp_path, upload_delay=0)
    state = MigrationState(stoat_server_id="srv1")
    exports = [
        _make_export(
            channel_id="d-100",
            channel_name="first-post",
            channel_type=15,
            is_thread=True,
            parent_channel_name="my-forum",
            category_id="cat1",
            category="General",
            message_count=42,
        ),
        _make_export(
            channel_id="d-101",
            channel_name="second-post",
            channel_type=15,
            is_thread=True,
            parent_channel_name="my-forum",
            category_id="cat1",
            category="General",
            message_count=7,
        ),
    ]

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "01JSTOATCH00000000000AAA", "name": "my-forum-first-post"},
        )
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "01JSTOATCH00000000000BBB", "name": "my-forum-second-post"},
        )
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "01JSTOATIX00000000000AAA", "name": "my-forum-index"},
        )
        m.post(f"{STOAT_URL}/channels/01JSTOATIX00000000000AAA/messages", payload={"_id": "m1"})
        m.post(f"{STOAT_URL}/channels/01JSTOATIX00000000000AAA/messages/m1/pin", payload={})
        m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"}, repeat=True)
        await run_channels(config, state, exports, [].append)

    index_key = "forum-index-forum-my-forum"
    assert state.channel_map[index_key] == "01JSTOATIX00000000000AAA"
    assert state.created_channel_names[index_key] == "my-forum-index"


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_records_the_created_name(tmp_path: Path) -> None:
    """SC-2.8. The role name Ferry sent, taken from the create response.

    Roles pass through truncate_name before the request, so recording role.name
    would report a rename for every role whose Discord name exceeds the cap,
    against a server nobody edited. The response is read for the same reason the
    channel site reads it: it is what the server stored.

    Note the id spelling. The role create response uses "id", while the channel
    one uses "_id". Both are read here so a fixture cannot pass by accident.
    """
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    role = DCERole(id="d-role-1", name="Moderators")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/roles",
            payload={"id": "01JSTOATRL0000000000AAA", "name": "Moderators"},
        )
        await run_roles(config, state, exports, [].append)

    assert state.role_map == {"d-role-1": "01JSTOATRL0000000000AAA"}
    assert state.created_role_names == {"d-role-1": "Moderators"}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_the_recorded_role_name_comes_from_the_response(tmp_path: Path) -> None:
    """SC-2.8, the discriminator half.

    In every other role test the sent and returned names are equal. Only a
    response whose name differs can tell recording result["name"] from recording
    truncate_name(role.name).
    """
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    role = DCERole(id="d-role-1", name="Moderators")
    exports = [_make_export(messages=[_make_message("m1", roles=[role])])]

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/roles",
            payload={"id": "01JSTOATRL0000000000AAA", "name": "moderators-normalised"},
        )
        await run_roles(config, state, exports, [].append)

    assert state.created_role_names == {"d-role-1": "moderators-normalised"}


# ---------------------------------------------------------------------------
# Predicate 1: completeness, after a FRESH structure run (#292)
# ---------------------------------------------------------------------------


def assert_names_complete(state: MigrationState) -> None:
    """Every non-sentinel id-map entry carries a recorded name.

    THE SENTINEL TEST READS THE MAP'S VALUE, not its key. A dry run writes
    "dry-ch-{id}" and "dry-role-{id}" as the VALUE while the key stays an
    ordinary Discord id, so a predicate filtering on the key sees a real channel
    and fails every dry run.

    Applied after a FRESH structure run ONLY. It is deliberately not applied to
    an incremental state, and that omission is a decision rather than an
    oversight: a runnable prototype measured it raising a false alarm on a
    legitimate pre-2.17.0 upgrade, where channel_map is carried and no name
    exists to carry. tests/test_engine.py::assert_nothing_dropped is the guard
    for that path, and the two must not be merged. See SC-5.8.
    """
    for key, value in state.channel_map.items():
        if not value.startswith("dry-ch-"):
            assert key in state.created_channel_names, (
                f"channel {key} has an id ({value}) but no recorded name. "
                "A create site wrote channel_map without writing created_channel_names."
            )
    for key, value in state.role_map.items():
        if not value.startswith("dry-role-"):
            assert key in state.created_role_names, (
                f"role {key} has an id ({value}) but no recorded name. "
                "A create site wrote role_map without writing created_role_names."
            )


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_a_fresh_structure_run_records_a_name_for_every_id(
    channel_attributes_only, tmp_path: Path
) -> None:
    """SC-2.10. Channels, a forum index and a role, all in one run.

    This is the guard that catches a create site added later by someone who
    never read the design. Removing any one of the three write sites fails it.
    """
    config = _make_config(tmp_path, upload_delay=0)
    state = MigrationState(stoat_server_id="srv1")
    role = DCERole(id="d-role-1", name="Moderators")
    exports = [
        _make_export(
            channel_id="d-100",
            channel_name="first-post",
            channel_type=15,
            is_thread=True,
            parent_channel_name="my-forum",
            category_id="cat1",
            category="General",
            message_count=42,
            messages=[_make_message("m1", roles=[role])],
        ),
        _make_export(
            channel_id="d-101",
            channel_name="second-post",
            channel_type=15,
            is_thread=True,
            parent_channel_name="my-forum",
            category_id="cat1",
            category="General",
            message_count=7,
        ),
    ]

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/roles",
            payload={"id": "01JSTOATRL0000000000AAA", "name": "Moderators"},
        )
        await run_roles(config, state, exports, [].append)

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "01JSTOATCH00000000000AAA", "name": "my-forum-first-post"},
        )
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "01JSTOATCH00000000000BBB", "name": "my-forum-second-post"},
        )
        m.post(
            f"{STOAT_URL}/servers/srv1/channels",
            payload={"_id": "01JSTOATIX00000000000AAA", "name": "my-forum-index"},
        )
        m.post(f"{STOAT_URL}/channels/01JSTOATIX00000000000AAA/messages", payload={"_id": "m1"})
        m.post(f"{STOAT_URL}/channels/01JSTOATIX00000000000AAA/messages/m1/pin", payload={})
        m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"}, repeat=True)
        await run_channels(config, state, exports, [].append)

    # Three channel ids and one role id, every one of them named.
    assert len(state.channel_map) == 3
    assert len(state.role_map) == 1
    assert_names_complete(state)


async def test_a_dry_run_records_no_names_and_still_passes_the_guard(tmp_path: Path) -> None:
    """SC-2.9 and SC-2.12 together.

    A dry run makes no request, so there is no response to record a name from,
    and both name maps stay empty. The guard must pass anyway.

    This is the test that kills a predicate filtering on the map's KEY: the keys
    here are ordinary Discord ids with no prefix, so a key-based sentinel test
    treats them as real channels and fails.
    """
    config = _make_config(tmp_path, dry_run=True)
    state = MigrationState(stoat_server_id="dry-server-111")
    role = DCERole(id="d-role-1", name="Moderators")
    exports = [
        _make_export(
            channel_id="d-100",
            channel_name="general",
            category_id="",
            messages=[_make_message("m1", roles=[role])],
        )
    ]

    await run_roles(config, state, exports, [].append)
    await run_channels(config, state, exports, [].append)

    assert state.channel_map == {"d-100": "dry-ch-d-100"}
    assert state.role_map == {"d-role-1": "dry-role-d-role-1"}
    assert state.created_channel_names == {}
    assert state.created_role_names == {}
    assert_names_complete(state)


# ---------------------------------------------------------------------------
# _apply_role_ordering (#380)
# ---------------------------------------------------------------------------


def _server_payload(ranks: dict[str, int]) -> dict[str, object]:
    """Build a GET /servers/{id} payload whose roles carry the given ranks."""
    return {
        "_id": "srv1",
        "default_permissions": 0,
        "channels": [],
        "roles": {
            rid: {"_id": rid, "name": rid, "rank": rank, "permissions": {"a": 0, "d": 0}}
            for rid, rank in ranks.items()
        },
    }


async def test_apply_role_ordering_sorts_position_descending(tmp_path: Path) -> None:
    """SC-3.4. Index 0 is the top of the hierarchy, so the highest Discord position leads.

    Upstream ``set_role_ordering`` assigns rank by enumeration index and
    ``ordered_roles()`` sorts ascending by rank, while Discord's ``position`` is
    higher-is-higher. An ascending sort here would produce the exact reverse and
    would still look like deliberate ordering on the server.
    """
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    state.role_map = {"low": "stoat-low", "mid": "stoat-mid", "high": "stoat-high"}
    roles = [
        DCERole(id="low", name="Low", position=1),
        DCERole(id="mid", name="Mid", position=5),
        DCERole(id="high", name="High", position=9),
    ]

    bodies: list[dict[str, object]] = []
    _bind_rank_operation(
        state,
        {"stoat-low": 0, "stoat-mid": 1, "stoat-high": 2},
        (
            "stoat-high",
            "stoat-mid",
            "stoat-low",
        ),
    )
    with aioresponses() as m:
        m.get(
            f"{STOAT_URL}/servers/srv1",
            payload=_server_payload({"stoat-low": 0, "stoat-mid": 1, "stoat-high": 2}),
        )
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/ranks",
            payload={"_id": "srv1"},
            callback=lambda url, **kwargs: bodies.append(kwargs.get("json", {})),  # type: ignore[misc]
        )
        async with aiohttp.ClientSession() as session:
            await _apply_role_ordering(session, config, state, roles, lambda e: None)

    assert bodies == [{"ranks": ["stoat-high", "stoat-mid", "stoat-low"]}]


async def test_apply_role_ordering_tie_breaks_on_ascending_id(tmp_path: Path) -> None:
    """SC-3.5. Equal positions order by ascending Discord id.

    This is the only case that distinguishes ``key=(-position, id)`` from
    ``key=(position, id)`` with ``reverse=True``, which would flip the id tie-break
    and yield "30" before "20". Replaces the coverage of the retired
    test_run_roles_rank_tie_break_is_deterministic, which asserted on PATCH-call
    order rather than on what the server was told.
    """
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    state.role_map = {"30": "stoat-30", "20": "stoat-20"}
    roles = [
        DCERole(id="30", name="Thirty", position=5),
        DCERole(id="20", name="Twenty", position=5),
    ]

    bodies: list[dict[str, object]] = []
    _bind_rank_operation(
        state,
        {"stoat-30": 0, "stoat-20": 1},
        (
            "stoat-20",
            "stoat-30",
        ),
    )
    with aioresponses() as m:
        m.get(
            f"{STOAT_URL}/servers/srv1",
            payload=_server_payload({"stoat-30": 0, "stoat-20": 1}),
        )
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/ranks",
            payload={"_id": "srv1"},
            callback=lambda url, **kwargs: bodies.append(kwargs.get("json", {})),  # type: ignore[misc]
        )
        async with aiohttp.ClientSession() as session:
            await _apply_role_ordering(session, config, state, roles, lambda e: None)

    assert bodies == [{"ranks": ["stoat-20", "stoat-30"]}]


async def test_apply_role_ordering_keeps_unknown_roles_at_their_index(tmp_path: Path) -> None:
    """SC-3.2 and SC-3.6. A role Ferry did not create stays exactly where it was.

    This is the whole point of the in-place permutation. It keeps a --server-id
    target's own hierarchy intact, and it is what keeps the upstream elevation
    check quiet for roles the caller may not outrank.
    """
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    state.role_map = {"a": "stoat-a", "b": "stoat-b"}
    roles = [
        DCERole(id="a", name="A", position=1),
        DCERole(id="b", name="B", position=9),
    ]

    bodies: list[dict[str, object]] = []
    _bind_rank_operation(
        state,
        {"stoat-a": 0, "stoat-manual": 1, "stoat-b": 2, "stoat-other": 3},
        (
            "stoat-b",
            "stoat-manual",
            "stoat-a",
            "stoat-other",
        ),
    )
    with aioresponses() as m:
        m.get(
            f"{STOAT_URL}/servers/srv1",
            payload=_server_payload(
                {"stoat-a": 0, "stoat-manual": 1, "stoat-b": 2, "stoat-other": 3}
            ),
        )
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/ranks",
            payload={"_id": "srv1"},
            callback=lambda url, **kwargs: bodies.append(kwargs.get("json", {})),  # type: ignore[misc]
        )
        async with aiohttp.ClientSession() as session:
            await _apply_role_ordering(session, config, state, roles, lambda e: None)

    # stoat-manual stays at index 1, stoat-other at index 3. The two Ferry roles
    # swap into the slots they already held, indices 0 and 2. The list also names
    # every role on the server, which the route requires.
    assert bodies == [{"ranks": ["stoat-b", "stoat-manual", "stoat-a", "stoat-other"]}]


async def test_apply_role_ordering_empty_role_map_makes_no_request(tmp_path: Path) -> None:
    """SC-3.8. The role_map guard runs before the read-back, so no route is touched.

    No routes are registered at all. aioresponses raises on an unregistered
    request, so this fails loudly if the guard is placed after the GET rather
    than before it.
    """
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")

    with aioresponses():
        async with aiohttp.ClientSession() as session:
            await _apply_role_ordering(session, config, state, [], lambda e: None)


async def test_apply_role_ordering_missing_roles_key_is_empty(tmp_path: Path) -> None:
    """SC-3.3. Upstream omits `roles` when the map is empty; that must not raise.

    The v0 Server model declares roles with
    skip_serializing_if = "HashMap::<String, Role>::is_empty".
    """
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    state.role_map = {"a": "stoat-a"}
    roles = [DCERole(id="a", name="A", position=1)]

    with aioresponses() as m:
        m.get(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"})
        async with aiohttp.ClientSession() as session:
            await _apply_role_ordering(session, config, state, roles, lambda e: None)


async def test_apply_role_ordering_one_known_role_makes_no_request(tmp_path: Path) -> None:
    """SC-3.8. A single known role cannot permute, so neither request is worth making.

    Measured during the chunk-2 review: with one Ferry role on a four-role server
    the submitted list came back byte-identical to the current order. Both the
    read-back and the ordering call land in the `servers` bucket, the tightest in
    the run, so the guard sits before the read-back. No routes are registered, and
    aioresponses raises on an unregistered request, so a guard placed after the
    GET fails this loudly.
    """
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    state.role_map = {"a": "stoat-a"}
    roles = [DCERole(id="a", name="A", position=1)]

    with aioresponses():
        async with aiohttp.ClientSession() as session:
            await _apply_role_ordering(session, config, state, roles, lambda e: None)


async def test_apply_role_ordering_refuses_incomplete_bound_inventory_before_requests(
    tmp_path: Path,
) -> None:
    """A mapped role absent from complete preflight evidence cannot authorize ordering."""
    from discord_ferry.errors import PermissionSafetyError

    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1", role_map={"a": "stoat-a", "b": "stoat-b"})
    _bind_rank_operation(state, {"stoat-a": 0}, ("stoat-a",), valid=False)
    with aioresponses() as mocked:
        async with aiohttp.ClientSession() as session:
            with pytest.raises(PermissionSafetyError):
                await _apply_role_ordering(
                    session,
                    config,
                    state,
                    [DCERole("a", "A", position=1), DCERole("b", "B", position=9)],
                    lambda event: None,
                )
        assert not mocked.requests
    assert not state.permission_runtime.ready


async def test_apply_role_ordering_skips_a_no_op_submission(tmp_path: Path) -> None:
    """SC-3.9. When the server already holds the target order, no ordering call is sent.

    This is the --incremental re-run case: the export has not changed, so the
    permutation reproduces what the previous run applied. No PATCH route is
    registered, so a redundant submission raises rather than passing quietly.
    """
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    state.role_map = {"a": "stoat-a", "b": "stoat-b"}
    roles = [
        DCERole(id="a", name="A", position=1),
        DCERole(id="b", name="B", position=9),
    ]

    gets: list[str] = []
    _bind_rank_operation(
        state,
        {"stoat-b": 0, "stoat-a": 1},
        (
            "stoat-b",
            "stoat-a",
        ),
    )
    with aioresponses() as m:
        # b outranks a and already sits first, which is exactly what the sort wants.
        m.get(
            f"{STOAT_URL}/servers/srv1",
            payload=_server_payload({"stoat-b": 0, "stoat-a": 1}),
            callback=lambda url, **kwargs: gets.append("hit"),  # type: ignore[misc]
        )
        async with aiohttp.ClientSession() as session:
            await _apply_role_ordering(session, config, state, roles, lambda e: None)

    assert gets == ["hit"]


async def test_run_roles_ordering_failure_stops_before_finalization(tmp_path: Path) -> None:
    """The real phase retains known identities and propagates an uncertain rank write."""
    from discord_ferry.errors import PermissionSafetyError

    config = _make_config(tmp_path, upload_delay=0)
    state = MigrationState(stoat_server_id="srv1", role_map={"a": "stoat-a", "b": "stoat-b"})
    _bind_rank_operation(state, {"stoat-a": 0, "stoat-b": 1}, ("stoat-b", "stoat-a"))
    exports = [
        _make_export(
            messages=[
                _make_message(
                    "m1", roles=[DCERole("a", "A", position=1), DCERole("b", "B", position=9)]
                )
            ]
        )
    ]
    with aioresponses() as mocked:
        mocked.get(
            f"{STOAT_URL}/servers/srv1", payload=_server_payload({"stoat-a": 0, "stoat-b": 1})
        )
        mocked.patch(
            f"{STOAT_URL}/servers/srv1/roles/ranks",
            exception=RuntimeError("synthetic rank transport failure"),
        )
        with pytest.raises(PermissionSafetyError) as caught:
            await run_roles(config, state, exports, lambda event: None)
    assert caught.value.outcome.reason == "write_uncertain"
    assert caught.value.outcome.effects == "changes_possible"
    assert state.role_map == {"a": "stoat-a", "b": "stoat-b"}
    assert state.roles_finalized == set() and not state.permission_runtime.ready
    assert not [w for w in state.warnings if w["type"].startswith("role_ordering")]


@pytest.mark.parametrize("err_type", ["NotElevated", "MissingPermission"])
async def test_run_roles_ordering_forbidden_stops(tmp_path: Path, err_type: str) -> None:
    """A rejected rank write cannot become warning-only completion."""
    from discord_ferry.errors import PermissionSafetyError

    config = _make_config(tmp_path, upload_delay=0)
    state = MigrationState(stoat_server_id="srv1", role_map={"a": "stoat-a", "b": "stoat-b"})
    _bind_rank_operation(state, {"stoat-a": 0, "stoat-b": 1}, ("stoat-b", "stoat-a"))
    exports = [
        _make_export(
            messages=[
                _make_message(
                    "m1", roles=[DCERole("a", "A", position=1), DCERole("b", "B", position=9)]
                )
            ]
        )
    ]
    with aioresponses() as mocked:
        mocked.get(
            f"{STOAT_URL}/servers/srv1", payload=_server_payload({"stoat-a": 0, "stoat-b": 1})
        )
        mocked.patch(
            f"{STOAT_URL}/servers/srv1/roles/ranks", status=403, payload={"type": err_type}
        )
        with pytest.raises(PermissionSafetyError) as caught:
            await run_roles(config, state, exports, lambda event: None)
    assert caught.value.outcome.stage == "application"
    assert caught.value.outcome.effects == "changes_possible"
    assert state.roles_finalized == set() and not state.permission_runtime.ready
    assert not [w for w in state.warnings if w["type"].startswith("role_ordering")]


async def test_run_roles_rank_read_failure_stops_without_a_write(tmp_path: Path) -> None:
    """A failed rank-context read stops the phase before permission mutation."""
    from discord_ferry.errors import PermissionSafetyError

    config = _make_config(tmp_path, upload_delay=0)
    state = MigrationState(stoat_server_id="srv1", role_map={"a": "stoat-a", "b": "stoat-b"})
    _bind_rank_operation(state, {"stoat-a": 0, "stoat-b": 1}, ("stoat-b", "stoat-a"))
    exports = [
        _make_export(
            messages=[
                _make_message(
                    "m1", roles=[DCERole("a", "A", position=1), DCERole("b", "B", position=9)]
                )
            ]
        )
    ]
    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/servers/srv1", status=403, payload={"type": "Forbidden"})
        with pytest.raises(PermissionSafetyError) as caught:
            await run_roles(config, state, exports, lambda event: None)
        assert not [method for method, _ in mocked.requests if method in {"PUT", "PATCH", "POST"}]
    assert caught.value.outcome.stage == "recheck"
    assert caught.value.outcome.effects == "none_confirmed"
    assert state.roles_finalized == set() and not state.permission_runtime.ready


async def test_run_roles_ordering_is_the_last_request(tmp_path: Path) -> None:
    """Real bound finalization writes permissions before its final rank request."""
    from discord_ferry.core import permissions as p
    from discord_ferry.discord import client
    from discord_ferry.discord.metadata import capture_permission_source, validate_permission_source

    server_id, role_a, role_b = (f"01J5T{i:021d}" for i in range(20101, 20104))
    view, send = 1 << 20, 1 << 22
    source = capture_permission_source(
        "111",
        [
            client._parse_role(
                {
                    "id": sid,
                    "name": sid,
                    "permissions": str(raw),
                    "position": position,
                    "managed": False,
                }
            )
            for sid, raw, position in (
                ("111", 1 << 10, 0),
                ("112", 1 << 11, 1),
                ("113", 1 << 11, 9),
            )
        ],
        [
            client._parse_channel(
                {"id": "222", "name": "selected", "type": 0, "permission_overwrites": []}
            )
        ],
    )
    meta = DiscordMetadata(
        "111",
        "2026-10-20T00:00:00+00:00",
        view,
        {"112": PermissionPair(send, 0), "113": PermissionPair(send, 0)},
        {"222": ChannelMeta(False)},
        permission_source=source,
    )
    assert not validate_permission_source(meta, frozenset({"222"}))
    save_discord_metadata(meta, tmp_path)
    layout = p.TargetLayout(
        service=STOAT_URL,
        server_id=server_id,
        server_default=0,
        roles=(
            p.TargetRole(role_a, p.PermissionCell(0, 0), 0),
            p.TargetRole(role_b, p.PermissionCell(0, 0), 1),
        ),
        planned_roles=(("112", role_a), ("113", role_b)),
        planned_channels=(("222", None),),
        planned_role_updates=(
            p.PlannedRole("112", p.PermissionCell(send, 0), 1),
            p.PlannedRole("113", p.PermissionCell(send, 0), 0),
        ),
        planned_server_default=view,
        fingerprint="observed-unfinished-roles-before-phase",
    )
    plan = p.compile_permission_plan(source, layout)
    assert not plan.problems
    state = MigrationState(
        stoat_server_id=server_id,
        role_map={"112": role_a, "113": role_b},
        permission_runtime=p.PermissionRuntime(plan),
    )
    exports = [
        _make_export(
            channel_id="222",
            category_id="",
            messages=[
                _make_message(
                    "1001", roles=[DCERole("112", "A", position=1), DCERole("113", "B", position=9)]
                )
            ],
        )
    ]
    server = {
        "_id": server_id,
        "default_permissions": 0,
        "channels": [],
        "roles": {
            rid: {"_id": rid, "rank": rank, "permissions": {"a": 0, "d": 0}}
            for rank, rid in enumerate((role_a, role_b))
        },
    }
    seen = []

    def role_write(url, **kwargs):
        rid = str(url).rsplit("/", 1)[1]
        pair = kwargs["json"]["permissions"]
        server["roles"][rid]["permissions"] = {"a": pair["allow"], "d": pair["deny"]}
        seen.append(rid)
        return CallbackResult(payload={})

    def default_write(_url, **kwargs):
        server["default_permissions"] = kwargs["json"]["permissions"]
        seen.append("default")
        return CallbackResult(payload={})

    def read_server(_url, **_kwargs):
        seen.append("read")
        return CallbackResult(payload=server)

    def rank_write(_url, **kwargs):
        for rank, rid in enumerate(kwargs["json"]["ranks"]):
            server["roles"][rid]["rank"] = rank
        seen.append("ranks")
        return CallbackResult(payload=server)

    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/", payload={})
        for rid in (role_a, role_b):
            mocked.put(f"{STOAT_URL}/servers/{server_id}/permissions/{rid}", callback=role_write)
        mocked.put(f"{STOAT_URL}/servers/{server_id}/permissions/default", callback=default_write)
        mocked.get(f"{STOAT_URL}/servers/{server_id}", callback=read_server)
        mocked.patch(f"{STOAT_URL}/servers/{server_id}/roles/ranks", callback=rank_write)
        await run_roles(_make_config(tmp_path, upload_delay=0), state, exports, lambda event: None)
        assert not [method for method, _ in mocked.requests if method == "POST"]
    assert set(seen[:2]) == {role_a, role_b}
    assert seen[2:] == ["default", "read", "ranks"]
    assert server["roles"][role_b]["rank"] == 0 and server["roles"][role_a]["rank"] == 1
    assert state.role_map == {"112": role_a, "113": role_b}
    assert state.roles_finalized == {"112", "113"} and not state.permission_runtime.ready


async def test_run_roles_dry_run_sends_no_ordering(tmp_path: Path) -> None:
    """SC-3.13. Dry run needs no guard of its own: run_roles returns before the session block."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, dry_run=True)
    state = MigrationState(stoat_server_id="srv1")
    roles = [
        DCERole(id="a", name="A", position=1),
        DCERole(id="b", name="B", position=9),
    ]
    exports = [_make_export(messages=[_make_message("m1", roles=roles)])]

    # No routes registered at all: aioresponses raises on any request.
    with aioresponses():
        await run_roles(config, state, exports, events.append)

    assert state.role_map == {"a": "dry-role-a", "b": "dry-role-b"}


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_export_only_path_never_fetches_root(
    role_ordering_only, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SC-I2. With no discord_metadata, run_roles must not call api_fetch_root.

    The cap-truncation lives inside ``if discord_metadata is not None:``. After
    ``_collect_roles_to_order`` is extracted, ``run_roles`` re-guards it. If the
    guard is lost, ``api_fetch_root`` fires on the export-only path, where today
    it never runs. #388.
    """
    from discord_ferry.migrator import structure as _structure

    def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("api_fetch_root must not run on the export-only path")

    monkeypatch.setattr(_structure, "api_fetch_root", _boom)

    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)  # no discord_metadata saved
    state = MigrationState(stoat_server_id="srv1")
    roles = [
        DCERole(id="a", name="A", position=1),
        DCERole(id="b", name="B", position=9),
    ]
    exports = [_make_export(messages=[_make_message("m1", roles=roles)])]

    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-a", "name": "A"})
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-b", "name": "B"})
        m.get(
            f"{STOAT_URL}/servers/srv1",
            payload=_server_payload({"stoat-a": 0, "stoat-b": 1}),
            repeat=True,
        )
        m.patch(f"{STOAT_URL}/servers/srv1/roles/ranks", payload={"_id": "srv1"}, repeat=True)
        m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-a", payload={}, repeat=True)
        m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-b", payload={}, repeat=True)
        await run_roles(config, state, exports, events.append)
    # Reaching here without the AssertionError means the guard held.


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_ordering_converges_on_a_second_run(
    ordering_context, tmp_path: Path
) -> None:
    """SC-3.12. A second pass reaches the same order and creates no duplicate roles.

    Idempotence comes from recomputing off a fresh read-back rather than from a
    guard flag, so the second run is driven against a server that already reflects
    the first run's ordering.
    """
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    roles = [
        DCERole(id="a", name="A", position=1),
        DCERole(id="b", name="B", position=9),
    ]
    exports = [_make_export(messages=[_make_message("m1", roles=roles)])]

    first: list[dict[str, object]] = []
    ordering_context({"stoat-a": 0, "stoat-b": 1}, ("stoat-b", "stoat-a"))
    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-a", "name": "A"})
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-b", "name": "B"})
        m.get(
            f"{STOAT_URL}/servers/srv1",
            payload=_server_payload({"stoat-a": 0, "stoat-b": 1}),
            repeat=True,
        )
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/ranks",
            payload={"_id": "srv1"},
            repeat=True,
            callback=lambda url, **kwargs: first.append(kwargs.get("json", {})),  # type: ignore[misc]
        )
        await run_roles(config, state, exports, events.append)

    ordering_context({"stoat-b": 0, "stoat-a": 1}, ("stoat-b", "stoat-a"))
    creates: list[str] = []
    second: list[dict[str, object]] = []
    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/roles",
            payload={"id": "unexpected", "name": "X"},
            repeat=True,
            callback=lambda url, **kwargs: creates.append("hit"),  # type: ignore[misc]
        )
        # The server now reflects the ordering the first run applied.
        m.get(
            f"{STOAT_URL}/servers/srv1",
            payload=_server_payload({"stoat-b": 0, "stoat-a": 1}),
            repeat=True,
        )
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/ranks",
            payload={"_id": "srv1"},
            repeat=True,
            callback=lambda url, **kwargs: second.append(kwargs.get("json", {})),  # type: ignore[misc]
        )
        await run_roles(config, state, exports, events.append)

    assert creates == [], "the second run must not recreate roles already in role_map"
    assert first == [{"ranks": ["stoat-b", "stoat-a"]}]
    # Sharper than "the same list again": the second run reads the server back,
    # sees the order it wants is already there, and sends nothing. Convergence
    # with one fewer request in the tightest bucket.
    assert second == []


async def test_apply_role_ordering_stops_on_a_stale_bound_role_map(tmp_path: Path) -> None:
    """A missing mapped identity needs the existing repair owner, not a partial rank write."""
    from discord_ferry.errors import PermissionSafetyError

    config = _make_config(tmp_path)
    state = MigrationState(
        stoat_server_id="srv1", role_map={"a": "stoat-a", "b": "stoat-b", "ghost": "stoat-ghost"}
    )
    _bind_rank_operation(state, {"stoat-a": 0, "stoat-b": 1}, ("stoat-b", "stoat-a"), valid=False)
    with aioresponses() as mocked:
        async with aiohttp.ClientSession() as session:
            with pytest.raises(PermissionSafetyError):
                await _apply_role_ordering(
                    session,
                    config,
                    state,
                    [
                        DCERole("a", "A", position=1),
                        DCERole("b", "B", position=9),
                        DCERole("ghost", "Ghost", position=10),
                    ],
                    lambda event: None,
                )
        assert not mocked.requests
    assert state.role_map["ghost"] == "stoat-ghost"
    assert not state.permission_runtime.ready


async def test_run_roles_retries_ordering_when_every_role_is_finalized(tmp_path: Path) -> None:
    """An --incremental run still fixes ordering, even with every role finalized.

    The ordering step is deliberately NOT gated by `roles_finalized`, unlike the
    attributes and permissions passes beside it. Ordering is a property of the
    whole server rather than of any one role, and gating it per-role would make a
    degraded ordering permanent: a run whose ordering was refused with a 403 marks
    its roles finalized anyway, so a gated step would never retry.

    This drives exactly that recovery. Every role is finalized, the server is in
    the wrong order, and the run must still correct it.
    """
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path, incremental=True)
    state = MigrationState(stoat_server_id="srv1")
    state.role_map = {"a": "stoat-a", "b": "stoat-b"}
    state.roles_finalized = {"a", "b"}
    roles = [
        DCERole(id="a", name="A", position=1),
        DCERole(id="b", name="B", position=9),
    ]
    exports = [_make_export(messages=[_make_message("m1", roles=roles)])]

    bodies: list[dict[str, object]] = []
    creates: list[str] = []
    _bind_rank_operation(
        state,
        {"stoat-a": 0, "stoat-b": 1},
        (
            "stoat-b",
            "stoat-a",
        ),
    )
    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/roles",
            payload={"id": "unexpected", "name": "X"},
            repeat=True,
            callback=lambda url, **kwargs: creates.append("hit"),  # type: ignore[misc]
        )
        # The server is in the WRONG order: a outranks b, but b has the higher
        # Discord position.
        m.get(
            f"{STOAT_URL}/servers/srv1",
            payload=_server_payload({"stoat-a": 0, "stoat-b": 1}),
            repeat=True,
        )
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/ranks",
            payload={"_id": "srv1"},
            repeat=True,
            callback=lambda url, **kwargs: bodies.append(kwargs.get("json", {})),  # type: ignore[misc]
        )

        await run_roles(config, state, exports, events.append)

    assert creates == [], "finalized roles must not be recreated"
    assert bodies == [{"ranks": ["stoat-b", "stoat-a"]}], (
        "ordering must still run for finalized roles, otherwise a degraded "
        "ordering could never be repaired by a later run"
    )


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_ordering_request_budget_is_one_read_and_one_write(
    ordering_context,
    tmp_path: Path,
) -> None:
    """SC-3.7. The ordering step costs one GET and one PATCH, and no more.

    Both land in the `servers` bucket, 5 requests per 10 seconds, which is the
    tightest in a migration and is shared with role creation. The earlier version
    of this coverage counted the PATCH and left the GET unasserted, so the half of
    the rate-limit claim that could regress was the half nobody watched. A step
    called once per role rather than once per phase fails here.
    """
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    roles = [
        DCERole(id="a", name="A", position=1),
        DCERole(id="b", name="B", position=9),
    ]
    exports = [_make_export(messages=[_make_message("m1", roles=roles)])]

    reads: list[str] = []
    writes: list[str] = []
    ordering_context({"stoat-a": 0, "stoat-b": 1}, ("stoat-b", "stoat-a"))
    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-a", "name": "A"})
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-b", "name": "B"})
        # Seeded opposite to the target order so the no-op guard does not fire and
        # the PATCH genuinely has work to do.
        m.get(
            f"{STOAT_URL}/servers/srv1",
            payload=_server_payload({"stoat-a": 0, "stoat-b": 1}),
            repeat=True,
            callback=lambda url, **kwargs: reads.append("read"),  # type: ignore[misc]
        )
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/ranks",
            payload={"_id": "srv1"},
            repeat=True,
            callback=lambda url, **kwargs: writes.append("write"),  # type: ignore[misc]
        )

        await run_roles(config, state, exports, events.append)

    assert reads == ["read"], f"expected exactly one read-back, got {len(reads)}"
    assert writes == ["write"], f"expected exactly one ordering call, got {len(writes)}"


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_incremental_adds_a_role_and_places_it_at_the_top(
    ordering_context,
    tmp_path: Path,
) -> None:
    """SC-I3. A role added on an --incremental run is ordered against the WHOLE server.

    First run creates two roles. The second sees an export carrying a third at the
    highest Discord position, with role_map and roles_finalized carried forward.
    Only the new role is created, and the submitted list names all three with the
    newcomer at index 0.

    This is what proves the step orders the whole server rather than only the roles
    this run happened to add, and that the `len(role_map) < 2` guard does not fire
    when the map is non-empty from a prior run.
    """
    events: list[MigrationEvent] = []
    state = MigrationState(stoat_server_id="srv1")

    first_roles = [
        DCERole(id="a", name="A", position=1),
        DCERole(id="b", name="B", position=5),
    ]
    first_exports = [_make_export(messages=[_make_message("m1", roles=first_roles)])]

    ordering_context({"stoat-a": 0, "stoat-b": 1}, ("stoat-b", "stoat-a"))
    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-a", "name": "A"})
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-b", "name": "B"})
        m.get(
            f"{STOAT_URL}/servers/srv1",
            payload=_server_payload({"stoat-a": 0, "stoat-b": 1}),
            repeat=True,
        )
        m.patch(f"{STOAT_URL}/servers/srv1/roles/ranks", payload={"_id": "srv1"}, repeat=True)
        await run_roles(_make_config(tmp_path), state, first_exports, events.append)

    assert state.role_map == {"a": "stoat-a", "b": "stoat-b"}
    carried_finalized = set(state.roles_finalized)
    assert carried_finalized == {"a", "b"}

    # Second pass: the export now also carries "c" at the highest position.
    second_roles = [
        DCERole(id="a", name="A", position=1),
        DCERole(id="b", name="B", position=5),
        DCERole(id="c", name="C", position=9),
    ]
    second_exports = [_make_export(messages=[_make_message("m2", roles=second_roles)])]

    # This rank-unit fixture supplies the next operation at its ordering boundary.
    # Previous transient authority cannot authorize a newly selected role.
    state.permission_runtime = None
    ordering_context({"stoat-b": 0, "stoat-a": 1, "stoat-c": 2}, ("stoat-c", "stoat-b", "stoat-a"))
    created: list[str] = []
    bodies: list[dict[str, object]] = []
    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/roles",
            payload={"id": "stoat-c", "name": "C"},
            repeat=True,
            callback=lambda url, **kwargs: created.append("create"),  # type: ignore[misc]
        )
        # The server reflects the order the first run applied, plus the new role at
        # the bottom, which is where Stoat puts a freshly created role.
        m.get(
            f"{STOAT_URL}/servers/srv1",
            payload=_server_payload({"stoat-b": 0, "stoat-a": 1, "stoat-c": 2}),
            repeat=True,
        )
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/ranks",
            payload={"_id": "srv1"},
            repeat=True,
            callback=lambda url, **kwargs: bodies.append(kwargs.get("json", {})),  # type: ignore[misc]
        )
        await run_roles(
            _make_config(tmp_path, incremental=True), state, second_exports, events.append
        )

    assert created == ["create"], "only the new role may be created on the second pass"
    assert state.role_map == {"a": "stoat-a", "b": "stoat-b", "c": "stoat-c"}
    # All three named, and the newcomer at position 9 leads.
    assert bodies == [{"ranks": ["stoat-c", "stoat-b", "stoat-a"]}]


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_roles_ordering_survives_an_interrupt_and_resume(
    ordering_context, tmp_path: Path
) -> None:
    """SC-I2. An interrupted run, resumed, submits the same order as an uninterrupted one.

    The first attempt fails in the colour step of the ATTRIBUTES pass, after both
    roles are created, so role_map is populated and roles_finalized is not. Colour,
    hoist and icon all live in the attributes pass, gated on roles_finalized.

    The resume then completes the phase, and its submitted ordering list must match
    what a single clean run produces from the same export.

    This is the case a guard flag on the ordering step would have broken: gating on
    roles_finalized, as one review suggested, would skip ordering on the resume and
    leave the hierarchy at whatever the interrupted run left behind.
    """
    events: list[MigrationEvent] = []
    roles = [
        DCERole(id="a", name="A", position=1),
        DCERole(id="b", name="B", position=9),
    ]
    exports = [_make_export(messages=[_make_message("m1", roles=roles)])]

    ordering_context({"stoat-a": 0, "stoat-b": 1}, ("stoat-b", "stoat-a"))
    # --- the uninterrupted baseline, in its own output dir ---
    clean_dir = tmp_path / "clean"
    clean_dir.mkdir()
    clean_state = MigrationState(stoat_server_id="srv1")
    clean_bodies: list[dict[str, object]] = []
    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-a", "name": "A"})
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-b", "name": "B"})
        m.get(
            f"{STOAT_URL}/servers/srv1",
            payload=_server_payload({"stoat-a": 0, "stoat-b": 1}),
            repeat=True,
        )
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/ranks",
            payload={"_id": "srv1"},
            repeat=True,
            callback=lambda url, **kwargs: clean_bodies.append(kwargs.get("json", {})),  # type: ignore[misc]
        )
        await run_roles(_make_config(clean_dir), clean_state, exports, events.append)

    # --- the interrupted attempt: roles created, then the attributes-pass colour PATCH kills it ---
    crash_dir = tmp_path / "crash"
    crash_dir.mkdir()
    crash_state = MigrationState(stoat_server_id="srv1")
    coloured = [
        DCERole(id="a", name="A", position=1, color="#FF0000"),
        DCERole(id="b", name="B", position=9, color="#00FF00"),
    ]
    crash_exports = [_make_export(messages=[_make_message("m1", roles=coloured)])]
    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-a", "name": "A"})
        m.post(f"{STOAT_URL}/servers/srv1/roles", payload={"id": "stoat-b", "name": "B"})
        # The attributes pass runs colour per role after the create loop finishes,
        # so both roles exist before any colour PATCH fires. The kill lands on
        # the SECOND role's colour PATCH so both are mapped but neither is
        # finalized, which is the state SC-I2 describes. RuntimeError is used
        # deliberately: the colour handler catches ValueError and MigrationError,
        # so neither would interrupt anything.
        m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-a", payload={}, repeat=True)
        m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-b", exception=RuntimeError("killed"))
        with contextlib.suppress(RuntimeError):
            await run_roles(_make_config(crash_dir), crash_state, crash_exports, events.append)

    # The interrupt left the roles mapped but NOT finalized, which is the state the
    # resume has to recover from.
    assert crash_state.role_map == {"a": "stoat-a", "b": "stoat-b"}
    assert crash_state.roles_finalized == set()

    # --- the resume ---
    resume_bodies: list[dict[str, object]] = []
    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/srv1/roles",
            payload={"id": "unexpected", "name": "X"},
            repeat=True,
        )
        m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-a", payload={}, repeat=True)
        m.patch(f"{STOAT_URL}/servers/srv1/roles/stoat-b", payload={}, repeat=True)
        m.get(
            f"{STOAT_URL}/servers/srv1",
            payload=_server_payload({"stoat-a": 0, "stoat-b": 1}),
            repeat=True,
        )
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/ranks",
            payload={"_id": "srv1"},
            repeat=True,
            callback=lambda url, **kwargs: resume_bodies.append(kwargs.get("json", {})),  # type: ignore[misc]
        )
        await run_roles(_make_config(crash_dir), crash_state, crash_exports, events.append)

    assert clean_bodies == [{"ranks": ["stoat-b", "stoat-a"]}]
    assert resume_bodies == clean_bodies, (
        "a resumed run must reach the same hierarchy as an uninterrupted one"
    )


# run_role_backfill (#388, #481)


def _backfill_meta(role_metadata: dict[str, RoleMeta]) -> DiscordMetadata:
    return DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        role_metadata=role_metadata,
    )


async def test_recovery_direct_backfill_requires_authority_even_for_one_role(
    tmp_path: Path,
) -> None:
    from discord_ferry.errors import PermissionSafetyError

    state = MigrationState(stoat_server_id="srv1", role_map={"r1": "s-r1"})
    with aioresponses() as remote:
        with pytest.raises(PermissionSafetyError):
            await run_role_backfill(_make_config(tmp_path), state, [], lambda event: None)
        assert not remote.requests


async def test_run_role_backfill_orders_live_only_roles(tmp_path: Path) -> None:
    """SC-2.1. A role present only in discord_metadata is placed, not dropped."""
    config = _make_config(tmp_path)
    save_discord_metadata(
        _backfill_meta(
            {"r1": RoleMeta(name="A", position=1), "r2": RoleMeta(name="B", position=9)}
        ),
        tmp_path,
    )
    state = MigrationState(stoat_server_id="srv1")
    state.role_map = {"r1": "s-r1", "r2": "s-r2"}
    # Export author posts under r1 only; r2 exists only in live metadata.
    export = _make_export(messages=[_make_message("m1", roles=[DCERole(id="r1", name="A")])])

    bodies: list[dict[str, object]] = []
    _bind_rank_operation(
        state,
        {"s-r1": 0, "s-r2": 1},
        (
            "s-r2",
            "s-r1",
        ),
    )
    with aioresponses() as m:
        m.get(f"{STOAT_URL}/servers/srv1", payload=_server_payload({"s-r1": 0, "s-r2": 1}))
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/ranks",
            payload={"_id": "srv1"},
            callback=lambda url, **kw: bodies.append(kw.get("json", {})),  # type: ignore[misc]
        )
        await run_role_backfill(config, state, [export], lambda e: None)

    assert bodies == [{"ranks": ["s-r2", "s-r1"]}]  # position desc, live-only r2 on top


async def test_run_role_backfill_export_only_orders_by_export_position(tmp_path: Path) -> None:
    """SC-2.2. With no discord_metadata, ordering uses export positions."""
    config = _make_config(tmp_path)  # no metadata saved
    state = MigrationState(stoat_server_id="srv1")
    state.role_map = {"a": "s-a", "b": "s-b"}
    export = _make_export(
        messages=[
            _make_message(
                "m1",
                roles=[
                    DCERole(id="a", name="A", position=1),
                    DCERole(id="b", name="B", position=9),
                ],
            )
        ]
    )

    bodies: list[dict[str, object]] = []
    _bind_rank_operation(
        state,
        {"s-a": 0, "s-b": 1},
        (
            "s-b",
            "s-a",
        ),
    )
    with aioresponses() as m:
        m.get(f"{STOAT_URL}/servers/srv1", payload=_server_payload({"s-a": 0, "s-b": 1}))
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/ranks",
            payload={"_id": "srv1"},
            callback=lambda url, **kw: bodies.append(kw.get("json", {})),  # type: ignore[misc]
        )
        await run_role_backfill(config, state, [export], lambda e: None)

    assert bodies == [{"ranks": ["s-b", "s-a"]}]  # b has the higher export position


async def test_run_role_backfill_never_orders_everyone(tmp_path: Path) -> None:
    """SC-2.3. @everyone (id == guild id) is excluded and keeps its slot."""
    config = _make_config(tmp_path)
    save_discord_metadata(
        _backfill_meta(
            {"r1": RoleMeta(name="A", position=1), "r2": RoleMeta(name="B", position=9)}
        ),
        tmp_path,
    )
    state = MigrationState(stoat_server_id="srv1")
    # role_map maps @everyone too, but the collector must exclude it from ordering.
    state.role_map = {"111": "s-everyone", "r1": "s-r1", "r2": "s-r2"}
    export = _make_export(
        guild_id="111",
        messages=[
            _make_message(
                "m1", roles=[DCERole(id="111", name="everyone"), DCERole(id="r1", name="A")]
            )
        ],
    )

    bodies: list[dict[str, object]] = []
    _bind_rank_operation(
        state,
        {"s-everyone": 0, "s-r1": 1, "s-r2": 2},
        (
            "s-everyone",
            "s-r2",
            "s-r1",
        ),
    )
    with aioresponses() as m:
        m.get(
            f"{STOAT_URL}/servers/srv1",
            payload=_server_payload({"s-everyone": 0, "s-r1": 1, "s-r2": 2}),
        )
        m.patch(
            f"{STOAT_URL}/servers/srv1/roles/ranks",
            payload={"_id": "srv1"},
            callback=lambda url, **kw: bodies.append(kw.get("json", {})),  # type: ignore[misc]
        )
        await run_role_backfill(config, state, [export], lambda e: None)

    # @everyone stays at index 0; only r1 and r2 are permuted below it.
    assert bodies == [{"ranks": ["s-everyone", "s-r2", "s-r1"]}]


async def test_run_role_backfill_is_idempotent(tmp_path: Path) -> None:
    """SC-3.1. A second run over an already-correct server sends no ranks write."""
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    state.role_map = {"a": "s-a", "b": "s-b"}
    export = _make_export(
        messages=[
            _make_message(
                "m1",
                roles=[
                    DCERole(id="a", name="A", position=9),
                    DCERole(id="b", name="B", position=1),
                ],
            )
        ]
    )

    patches = 0

    def _count(url: object, **kw: object) -> None:
        nonlocal patches
        patches += 1

    _bind_rank_operation(
        state,
        {"s-a": 0, "s-b": 1},
        (
            "s-a",
            "s-b",
        ),
    )
    with aioresponses() as m:
        # Already position-desc: s-a rank 0, s-b rank 1.
        m.get(
            f"{STOAT_URL}/servers/srv1", payload=_server_payload({"s-a": 0, "s-b": 1}), repeat=True
        )
        m.patch(f"{STOAT_URL}/servers/srv1/roles/ranks", payload={"_id": "srv1"}, callback=_count)
        await run_role_backfill(config, state, [export], lambda e: None)
        await run_role_backfill(config, state, [export], lambda e: None)

    assert patches == 0


async def test_run_role_backfill_single_known_role_makes_no_write(tmp_path: Path) -> None:
    """SC-3.2. Fewer than two known roles cannot permute, so no write is sent."""
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="srv1")
    state.role_map = {"a": "s-a"}
    export = _make_export(messages=[_make_message("m1", roles=[DCERole(id="a", name="A")])])
    _bind_rank_operation(state, {"s-a": 0}, ("s-a",))

    with aioresponses() as m:
        # No PATCH route registered: aioresponses raises if a write is attempted.
        m.get(f"{STOAT_URL}/servers/srv1", payload=_server_payload({"s-a": 0}), repeat=True)
        await run_role_backfill(config, state, [export], lambda e: None)


async def test_run_role_backfill_permission_refusal_stops(tmp_path: Path) -> None:
    """A real bound backfill refusal preserves the primary terminal stop on retry."""
    from discord_ferry.errors import PermissionSafetyError

    config = _make_config(tmp_path, upload_delay=0)
    state = MigrationState(stoat_server_id="srv1", role_map={"a": "s-a", "b": "s-b"})
    _bind_rank_operation(state, {"s-a": 0, "s-b": 1}, ("s-b", "s-a"))
    export = _make_export(
        messages=[
            _make_message(
                "m1", roles=[DCERole("a", "A", position=1), DCERole("b", "B", position=9)]
            )
        ]
    )
    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/servers/srv1", payload=_server_payload({"s-a": 0, "s-b": 1}))
        mocked.patch(
            f"{STOAT_URL}/servers/srv1/roles/ranks", status=403, payload={"type": "NotElevated"}
        )
        with pytest.raises(PermissionSafetyError) as first:
            await run_role_backfill(config, state, [export], lambda event: None)
        with pytest.raises(PermissionSafetyError) as second:
            await run_role_backfill(config, state, [export], lambda event: None)
        assert (
            sum(len(calls) for (method, _), calls in mocked.requests.items() if method == "PATCH")
            == 1
        )
    assert second.value is first.value and state.permission_runtime.outcome is first.value.outcome
    assert not state.permission_runtime.ready
    assert not [w for w in state.warnings if w["type"].startswith("role_ordering")]


async def test_run_role_backfill_rerun_does_not_grow_warnings(tmp_path: Path) -> None:
    """SC-I1. The backfill path carries no cap-truncation, so no warning grows."""
    config = _make_config(tmp_path)
    save_discord_metadata(
        _backfill_meta(
            {"r1": RoleMeta(name="A", position=1), "r2": RoleMeta(name="B", position=9)}
        ),
        tmp_path,
    )
    state = MigrationState(stoat_server_id="srv1")
    state.role_map = {"r1": "s-r1", "r2": "s-r2"}
    export = _make_export(messages=[_make_message("m1", roles=[DCERole(id="r1", name="A")])])

    _bind_rank_operation(
        state,
        {"s-r1": 0, "s-r2": 1},
        (
            "s-r2",
            "s-r1",
        ),
    )
    with aioresponses() as m:
        m.get(
            f"{STOAT_URL}/servers/srv1",
            payload=_server_payload({"s-r1": 0, "s-r2": 1}),
            repeat=True,
        )
        m.patch(f"{STOAT_URL}/servers/srv1/roles/ranks", payload={"_id": "srv1"}, repeat=True)
        await run_role_backfill(config, state, [export], lambda e: None)
        await run_role_backfill(config, state, [export], lambda e: None)

    assert [w for w in state.warnings if w["type"] == "role_limit_exceeded"] == []


async def test_run_role_backfill_dry_run_sends_no_ranks_write(tmp_path: Path) -> None:
    """SC-1.4 at the engine level. A dry run must send no ranks write.

    The read-back is registered so it succeeds; the failure this guards against is
    the PATCH landing anyway. A bare no-route test would pass for the wrong reason,
    because a failed read is swallowed into a warning and looks identical to a
    dry run that changed nothing.
    """
    config = _make_config(tmp_path, dry_run=True)
    state = MigrationState(stoat_server_id="srv1")
    state.role_map = {"a": "s-a", "b": "s-b"}
    export = _make_export(
        messages=[
            _make_message(
                "m1",
                roles=[
                    DCERole(id="a", name="A", position=1),
                    DCERole(id="b", name="B", position=9),
                ],
            )
        ]
    )

    patches = 0

    def _count(url: object, **kw: object) -> None:
        nonlocal patches
        patches += 1

    with aioresponses() as m:
        # The server is in the WRONG order, so a non-dry run would PATCH.
        m.get(
            f"{STOAT_URL}/servers/srv1", payload=_server_payload({"s-a": 0, "s-b": 1}), repeat=True
        )
        m.patch(f"{STOAT_URL}/servers/srv1/roles/ranks", payload={"_id": "srv1"}, callback=_count)
        await run_role_backfill(config, state, [export], lambda e: None)

    assert patches == 0, "a dry run must not write the role hierarchy"
    assert [w for w in state.warnings if w["type"].startswith("role_ordering")] == []


# ---------------------------------------------------------------------------
# Banner download is bounded and never damages a good file (#981)
# ---------------------------------------------------------------------------

BANNER_CAP = 6_000_000
GOOD_BANNER = b"\x89PNG-previous-good-banner"


async def _fetch_banner(tmp_path: Path, cdn_path: str) -> tuple[str | None, Path, object]:
    """Run _download_banner against the local server; seed a good previous file."""
    banner_dir = tmp_path / "banners"
    banner_dir.mkdir()
    dest = banner_dir / "111.png"
    dest.write_bytes(GOOD_BANNER)
    async with local_cdn() as cdn, aiohttp.ClientSession() as real:
        session = RewritingSession(real, cdn.url(cdn_path))
        failure = await asyncio.wait_for(
            _download_banner(session, "https://cdn.discordapp.com/b.png", dest),  # type: ignore[arg-type]
            timeout=10,
        )
        await asyncio.sleep(0.2)  # let the server notice a closed connection
        return failure, dest, (cdn, session)


def _only_the_banner_remains(dest: Path) -> bool:
    return sorted(p.name for p in dest.parent.iterdir()) == [dest.name]


async def test_banner_exactly_at_the_cap_replaces_the_file(tmp_path: Path) -> None:
    failure, dest, _ = await _fetch_banner(tmp_path, f"/chunked/{BANNER_CAP}")
    assert failure is None
    assert dest.stat().st_size == BANNER_CAP
    assert _only_the_banner_remains(dest)


async def test_banner_swap_goes_through_the_retrying_replace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#176: a held-open banner on Windows is retried, so the swap must use the helper."""
    calls: list[tuple[Path, Path]] = []
    real = structure_module.replace_with_retry

    def spy(source: Path, destination: Path) -> None:
        calls.append((source, destination))
        real(source, destination)

    monkeypatch.setattr(structure_module, "replace_with_retry", spy)
    failure, dest, _ = await _fetch_banner(tmp_path, "/body/10")
    assert failure is None
    assert [d for _, d in calls] == [dest]


@pytest.mark.parametrize("route", ["/body/{n}", "/chunked/{n}"])
async def test_banner_one_byte_over_the_cap_keeps_the_previous_file(
    tmp_path: Path, route: str
) -> None:
    failure, dest, _ = await _fetch_banner(tmp_path, route.format(n=BANNER_CAP + 1))
    assert failure is not None
    assert "limit" in failure
    assert dest.read_bytes() == GOOD_BANNER
    assert _only_the_banner_remains(dest)


async def test_banner_undeclared_oversize_stops_reading_and_keeps_the_previous_file(
    tmp_path: Path,
) -> None:
    failure, dest, (cdn, _) = await _fetch_banner(tmp_path, "/endless")  # type: ignore[misc]
    assert failure is not None
    assert cdn.sent < ENDLESS_LIMIT // 2, f"server sent {cdn.sent} bytes, the client kept reading"
    assert dest.read_bytes() == GOOD_BANNER
    assert _only_the_banner_remains(dest)


async def test_banner_declared_oversize_is_rejected_without_reading_the_body(
    tmp_path: Path,
) -> None:
    failure, dest, (cdn, _) = await _fetch_banner(tmp_path, "/lying/30000000")  # type: ignore[misc]
    assert failure is not None
    assert cdn.sent <= 2 * 65536
    assert dest.read_bytes() == GOOD_BANNER
    assert _only_the_banner_remains(dest)


async def test_banner_redirect_is_not_followed(tmp_path: Path) -> None:
    failure, dest, (cdn, _) = await _fetch_banner(tmp_path, "/redirect")  # type: ignore[misc]
    assert failure is not None
    assert "302" in failure
    assert cdn.target_hits == 0
    assert dest.read_bytes() == GOOD_BANNER


async def test_banner_mid_body_disconnect_keeps_the_previous_file(tmp_path: Path) -> None:
    with pytest.raises(aiohttp.ClientPayloadError):
        await _fetch_banner(tmp_path, "/cutoff/1000000")
    dest = tmp_path / "banners" / "111.png"
    assert dest.read_bytes() == GOOD_BANNER
    assert _only_the_banner_remains(dest)


async def test_banner_write_failure_keeps_the_previous_file_and_leaves_no_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A disk error half way through writing must not damage the good banner."""
    real_fdopen = os.fdopen

    class _HalfWriteThenFail:
        def __init__(self, handle: IO[bytes]) -> None:
            self._handle = handle

        def __enter__(self) -> _HalfWriteThenFail:
            return self

        def __exit__(self, *exc: object) -> None:
            self._handle.close()

        def write(self, data: bytes) -> int:
            self._handle.write(data[: len(data) // 2])
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fdopen", lambda *a, **k: _HalfWriteThenFail(real_fdopen(*a, **k)))
    with pytest.raises(OSError, match="No space left"):
        await _fetch_banner(tmp_path, "/body/1000")
    dest = tmp_path / "banners" / "111.png"
    monkeypatch.undo()
    assert dest.read_bytes() == GOOD_BANNER
    assert _only_the_banner_remains(dest)


@pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX symlinks")
async def test_banner_symlink_at_the_old_part_name_is_not_written_through(
    tmp_path: Path,
) -> None:
    """#960: the staging name used to be ``<banner>.part``, which anyone could plant a link at."""
    victim = tmp_path / "owner-only.txt"
    victim.write_text("secret", encoding="utf-8")
    banner_dir = tmp_path / "banners"
    banner_dir.mkdir()
    (banner_dir / "111.png.part").symlink_to(victim)
    dest = banner_dir / "111.png"
    async with local_cdn() as cdn, aiohttp.ClientSession() as real:
        session = RewritingSession(real, cdn.url("/body/1000"))
        failure = await asyncio.wait_for(
            _download_banner(session, "https://cdn.discordapp.com/b.png", dest),  # type: ignore[arg-type]
            timeout=10,
        )

    assert failure is None
    assert victim.read_text(encoding="utf-8") == "secret"
    assert dest.stat().st_size == 1000
    assert not dest.is_symlink()
    assert sorted(p.name for p in banner_dir.iterdir()) == ["111.png", "111.png.part"]


async def test_banner_download_requests_without_following_redirects(tmp_path: Path) -> None:
    _, _, (_, session) = await _fetch_banner(tmp_path, "/body/10")  # type: ignore[misc]
    assert session.calls[0]["allow_redirects"] is False


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_warns_and_skips_upload_for_an_oversize_banner(tmp_path: Path) -> None:
    """Declared Content-Length over the cap, through the real run_server path."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(autumn_url=AUTUMN_URL)
    exports = [_make_export(guild_id="111")]
    save_discord_metadata(
        DiscordMetadata(
            guild_id="111",
            fetched_at="t",
            server_default_permissions=0,
            role_permissions={},
            channel_metadata={},
            banner_hash="abc123banner",
        ),
        tmp_path,
    )
    banner = tmp_path / "banners" / "111.png"
    banner.parent.mkdir()
    banner.write_bytes(GOOD_BANNER)

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/create",
            payload={"server": {"_id": "srv1", "name": "Test"}, "channels": []},
        )
        m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"}, repeat=True)
        m.get(
            f"{BANNER_CDN}/111/abc123banner.png?size=1024",
            body=b"tiny",
            headers={"Content-Length": str(BANNER_CAP + 1)},
        )
        await run_server(config, state, exports, events.append)
        uploads = [k for k in m.requests if k[1].path == "/banners"]

    warnings = [w for w in state.warnings if w.get("type") == "banner_download_failed"]
    assert len(warnings) == 1
    assert uploads == []
    assert banner.read_bytes() == GOOD_BANNER


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_server_refuses_a_banners_folder_planted_as_a_link(tmp_path: Path) -> None:
    """#960 review: the banner folder went through a plain mkdir, so a planted
    ``banners`` link sent the download into another directory."""
    events: list[MigrationEvent] = []
    config = _make_config(tmp_path)
    state = MigrationState(autumn_url=AUTUMN_URL)
    exports = [_make_export(guild_id="111")]
    save_discord_metadata(
        DiscordMetadata(
            guild_id="111",
            fetched_at="t",
            server_default_permissions=0,
            role_permissions={},
            channel_metadata={},
            banner_hash="abc123banner",
        ),
        tmp_path,
    )
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (tmp_path / "banners").symlink_to(outside, target_is_directory=True)

    with aioresponses() as m:
        m.post(
            f"{STOAT_URL}/servers/create",
            payload={"server": {"_id": "srv1", "name": "Test"}, "channels": []},
        )
        m.patch(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1"}, repeat=True)
        m.get(f"{BANNER_CDN}/111/abc123banner.png?size=1024", body=GOOD_BANNER)
        await run_server(config, state, exports, events.append)
        uploads = [k for k in m.requests if k[1].path == "/banners"]

    assert list(outside.iterdir()) == []
    assert uploads == []
    assert [w["type"] for w in state.warnings if "banner" in w["type"]] == ["banner_upload_failed"]


_CAP_MARKER = "[FERRY_LOCK:9999999999:host]"  # 28 characters
_CAP_FIT = 1024 - 1 - len(_CAP_MARKER)


async def _description_bodies(
    tmp_path: Path, desc: str, marker: str
) -> tuple[list[dict[str, object]], MigrationState]:
    config = _make_config(tmp_path, server_id="srv1")
    state = MigrationState(stoat_server_id="srv1", migration_lock_marker=marker)
    save_discord_metadata(_meta_with_description(desc), tmp_path)
    bodies: list[dict[str, object]] = []
    with aioresponses() as m:
        m.get(f"{STOAT_URL}/servers/srv1", payload={"_id": "srv1", "name": "S"})
        m.patch(
            f"{STOAT_URL}/servers/srv1",
            payload={},
            repeat=True,
            callback=lambda url, **kw: bodies.append(kw.get("json", {})),  # type: ignore[misc]
        )
        await run_server(config, state, [_make_export()], lambda e: None)
    return [b for b in bodies if "description" in b], state


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_description_cap_applies_description_at_exact_limit(tmp_path: Path) -> None:
    """SC-2.6: a Discord description that fits beside the marker is applied at 1024."""
    bodies, state = await _description_bodies(tmp_path, "a" * _CAP_FIT, _CAP_MARKER)
    assert len(bodies) == 1
    sent = bodies[0]["description"]
    assert isinstance(sent, str)
    assert len(sent) == 1024
    assert sent.endswith(_CAP_MARKER)
    assert not [w for w in state.warnings if w.get("type") == "server_description_not_migrated"]


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_description_not_migrated_keeps_the_lock_one_over(tmp_path: Path) -> None:
    """SC-2.5: one character more keeps the locked description and warns once."""
    bodies, state = await _description_bodies(tmp_path, "a" * (_CAP_FIT + 1), _CAP_MARKER)
    assert bodies == []
    hits = [w for w in state.warnings if w.get("type") == "server_description_not_migrated"]
    assert len(hits) == 1
    assert hits[0]["phase"] == "server"
    assert "a" * 50 not in hits[0]["message"]


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_description_cap_skipped_without_a_marker(tmp_path: Path) -> None:
    """SC-2.7: with no lock marker the description is applied unchanged, as today."""
    bodies, state = await _description_bodies(tmp_path, "Cosy", "")
    assert [b["description"] for b in bodies] == ["Cosy"]
    assert not [w for w in state.warnings if w.get("type") == "server_description_not_migrated"]


# ---------------------------------------------------------------------------
# Join-notice channel (#1249)
# ---------------------------------------------------------------------------


def _join_meta(
    system_channel_id: str | None = "100", system_channel_flags: int = 0, guild_id: str = "111"
) -> DiscordMetadata:
    return DiscordMetadata(
        guild_id=guild_id,
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
        system_channel_id=system_channel_id,
        system_channel_flags=system_channel_flags,
    )


_JOIN_MAPPED = {"100": "S100"}


@pytest.mark.parametrize(
    ("token", "meta", "channel_map", "dry_run", "expected"),
    [
        pytest.param("tok", _join_meta(), _JOIN_MAPPED, False, None, id="needs-stoat"),
        pytest.param(None, _join_meta(), _JOIN_MAPPED, False, "no_discord_token", id="no-token"),
        pytest.param("", None, {}, False, "no_discord_token", id="empty-token-wins-over-meta"),
        pytest.param("tok", None, _JOIN_MAPPED, False, "no_discord_metadata", id="no-metadata"),
        pytest.param(
            "tok", _join_meta(None), _JOIN_MAPPED, False, "not_recorded", id="not-recorded"
        ),
        pytest.param(
            "tok", _join_meta(""), _JOIN_MAPPED, False, "none_on_discord", id="none-on-discord"
        ),
        pytest.param(
            "tok",
            _join_meta(system_channel_flags=1),
            _JOIN_MAPPED,
            False,
            "suppressed_on_discord",
            id="suppressed",
        ),
        pytest.param(
            "tok",
            _join_meta(system_channel_flags=0b101),
            _JOIN_MAPPED,
            False,
            "suppressed_on_discord",
            id="suppressed-with-other-bits",
        ),
        pytest.param(
            "tok",
            _join_meta(system_channel_flags=0b100),
            _JOIN_MAPPED,
            False,
            None,
            id="only-another-bit",
        ),
        pytest.param("tok", _join_meta(), {}, False, "channel_not_migrated", id="not-migrated"),
        pytest.param("tok", _join_meta(), _JOIN_MAPPED, True, "would_set", id="dry-run"),
        pytest.param(
            "tok",
            _join_meta(system_channel_flags=1),
            _JOIN_MAPPED,
            True,
            "suppressed_on_discord",
            id="dry-run-still-suppressed",
        ),
        pytest.param(
            "tok", _join_meta(), {}, True, "channel_not_migrated", id="dry-run-still-unmapped"
        ),
    ],
)
def test_join_notice_decision_without_stoat(
    tmp_path: Path,
    token: str | None,
    meta: DiscordMetadata | None,
    channel_map: dict[str, str],
    dry_run: bool,
    expected: str | None,
) -> None:
    """SC-1.1 to SC-1.7: every outcome that needs no Stoat request, and the one that does."""
    config = _make_config(tmp_path, discord_token=token, dry_run=dry_run)
    state = MigrationState(channel_map=dict(channel_map))

    outcome = structure_module._decide_join_notice(config, state, meta)

    assert outcome == expected
    if expected is not None:
        assert expected in JOIN_NOTICE_WORDING


def test_join_notice_decision_reads_no_usable_metadata_as_absent(tmp_path: Path) -> None:
    """SC-1.6: a missing file and another server's file both give no_discord_metadata."""
    exports = [_make_export(guild_id="111", channel_id="100")]
    config = _make_config(tmp_path, discord_token="tok")
    state = MigrationState(channel_map=dict(_JOIN_MAPPED))

    missing = load_bound_discord_metadata(config, exports)
    assert structure_module._decide_join_notice(config, state, missing) == "no_discord_metadata"

    save_discord_metadata(_join_meta(guild_id="999"), tmp_path)
    wrong_guild = load_bound_discord_metadata(config, exports)
    assert wrong_guild is None
    assert structure_module._decide_join_notice(config, state, wrong_guild) == "no_discord_metadata"


def test_join_notice_decision_with_metadata_from_an_older_ferry(tmp_path: Path) -> None:
    """SC-3.4 (decision half): a saved file without the keys decides not_recorded."""
    legacy = {
        "guild_id": "111",
        "fetched_at": "t",
        "server_default_permissions": 0,
        "role_permissions": {},
        "channel_metadata": {},
    }
    (tmp_path / "discord_metadata.json").write_text(json.dumps(legacy))
    config = _make_config(tmp_path, discord_token="tok")
    bound = load_bound_discord_metadata(config, [_make_export(guild_id="111")])

    outcome = structure_module._decide_join_notice(config, MigrationState(), bound)

    assert outcome == "not_recorded"


@pytest.mark.parametrize("bad_flags", ["1", [1], True])
def test_join_notice_decision_survives_hand_edited_flags(tmp_path: Path, bad_flags: object) -> None:
    """SC-3.5 (decision half): flags that are not a whole number load as 0 and never raise."""
    save_discord_metadata(_join_meta(), tmp_path)
    path = tmp_path / "discord_metadata.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["system_channel_flags"] = bad_flags
    path.write_text(json.dumps(raw))
    config = _make_config(tmp_path, discord_token="tok", dry_run=True)
    bound = load_bound_discord_metadata(config, [_make_export(guild_id="111")])

    outcome = structure_module._decide_join_notice(
        config, MigrationState(channel_map=dict(_JOIN_MAPPED)), bound
    )

    assert outcome == "would_set"


_JOIN_SERVER_URL = f"{STOAT_URL}/servers/srv1"


async def _apply_join(
    tmp_path: Path,
    *,
    meta: DiscordMetadata | None,
    server_reply: dict[str, object] | list[object] | None,
    patch_reply: dict[str, object] | None = None,
    channel_map: dict[str, str] | None = None,
    token: str | None = "tok",
    get_status: int = 200,
    get_exception: BaseException | None = None,
    patch_status: int = 200,
) -> tuple[MigrationState, list[MigrationEvent], list[dict[str, object]], list[tuple[str, str]]]:
    """Run _apply_join_notice against a mocked Stoat server.

    Returns the state, the events, every PATCH body, and every (method, url) the mock saw.
    """
    config = _make_config(tmp_path, discord_token=token)
    state = MigrationState(
        stoat_server_id="srv1",
        channel_map=dict(_JOIN_MAPPED if channel_map is None else channel_map),
    )
    events: list[MigrationEvent] = []
    bodies: list[dict[str, object]] = []
    with aioresponses() as m:
        if get_exception is not None:
            m.get(_JOIN_SERVER_URL, exception=get_exception)
        elif server_reply is not None:
            m.get(_JOIN_SERVER_URL, status=get_status, payload=server_reply)
        m.patch(
            _JOIN_SERVER_URL,
            status=patch_status,
            payload=patch_reply or {"_id": "srv1"},
            callback=lambda url, **kwargs: bodies.append(kwargs.get("json", {})),
        )
        async with aiohttp.ClientSession() as session:
            await structure_module._apply_join_notice(config, state, session, meta, events.append)
        seen = [(method, str(url)) for method, url in m.requests]
    return state, events, bodies, seen


async def test_join_notice_is_set_with_one_edit(tmp_path: Path) -> None:
    """SC-1.1: a mapped, unsuppressed system channel gives exactly one PATCH."""
    state, events, bodies, _ = await _apply_join(
        tmp_path, meta=_join_meta(), server_reply={"_id": "srv1"}
    )

    assert bodies == [{"system_messages": {"user_joined": "S100"}}]
    assert state.join_notice_outcome == "set"
    assert [e.message for e in events] == [JOIN_NOTICE_WORDING["set"]]
    assert state.warnings == []


@pytest.mark.parametrize(
    ("meta", "channel_map", "token", "expected"),
    [
        pytest.param(_join_meta(""), None, "tok", "none_on_discord", id="none-on-discord"),
        pytest.param(
            _join_meta(system_channel_flags=1),
            None,
            "tok",
            "suppressed_on_discord",
            id="suppressed",
        ),
        pytest.param(
            _join_meta(system_channel_flags=0b101),
            None,
            "tok",
            "suppressed_on_discord",
            id="suppressed-other-bits",
        ),
        pytest.param(_join_meta(), {}, "tok", "channel_not_migrated", id="not-migrated"),
        pytest.param(None, None, None, "no_discord_token", id="no-token"),
        pytest.param(None, None, "tok", "no_discord_metadata", id="no-metadata"),
        pytest.param(_join_meta(None), None, "tok", "not_recorded", id="not-recorded"),
    ],
)
async def test_join_notice_outcomes_that_send_nothing(
    tmp_path: Path,
    meta: DiscordMetadata | None,
    channel_map: dict[str, str] | None,
    token: str | None,
    expected: str,
) -> None:
    """SC-1.2 to SC-1.6: no read, no edit, the outcome and its fixed wording recorded."""
    state, events, bodies, seen = await _apply_join(
        tmp_path, meta=meta, server_reply=None, channel_map=channel_map, token=token
    )

    assert seen == []
    assert bodies == []
    assert state.join_notice_outcome == expected
    assert [e.message for e in events] == [JOIN_NOTICE_WORDING[expected]]


async def test_an_existing_different_join_channel_is_kept(tmp_path: Path) -> None:
    """SC-2.1: another channel in user_joined is never changed."""
    state, _, bodies, _ = await _apply_join(
        tmp_path,
        meta=_join_meta(),
        server_reply={"_id": "srv1", "system_messages": {"user_joined": "OTHER"}},
    )

    assert bodies == []
    assert state.join_notice_outcome == "kept_existing"


async def test_a_join_channel_that_is_already_ours_counts_as_set(tmp_path: Path) -> None:
    """SC-2.2: a second run, or a resume after the edit, makes no further change."""
    state, _, bodies, _ = await _apply_join(
        tmp_path,
        meta=_join_meta(),
        server_reply={"_id": "srv1", "system_messages": {"user_joined": "S100"}},
    )

    assert bodies == []
    assert state.join_notice_outcome == "set"


async def test_the_other_notice_channels_are_sent_back_unchanged(tmp_path: Path) -> None:
    """SC-2.3: user_left and user_banned come back as read, user_kicked is left out."""
    _, _, bodies, _ = await _apply_join(
        tmp_path,
        meta=_join_meta(),
        server_reply={"_id": "srv1", "system_messages": {"user_left": "L", "user_banned": "B"}},
    )

    assert bodies == [
        {"system_messages": {"user_joined": "S100", "user_left": "L", "user_banned": "B"}}
    ]
    assert "null" not in json.dumps(bodies)


@pytest.mark.parametrize(
    "server_reply",
    [
        pytest.param({"_id": "srv1"}, id="no-key"),
        pytest.param({"_id": "srv1", "system_messages": {}}, id="empty-object"),
        pytest.param(
            {"_id": "srv1", "system_messages": {"user_joined": None, "user_left": None}},
            id="explicit-nulls",
        ),
    ],
)
async def test_absent_notice_keys_are_never_sent_as_null(
    tmp_path: Path, server_reply: dict[str, object]
) -> None:
    """SC-2.4: only user_joined is sent, and the body holds no null."""
    _, _, bodies, _ = await _apply_join(tmp_path, meta=_join_meta(), server_reply=server_reply)

    assert bodies == [{"system_messages": {"user_joined": "S100"}}]
    assert "null" not in json.dumps(bodies)


def _assert_one_join_failure(state: MigrationState, events: list[MigrationEvent]) -> None:
    assert state.join_notice_outcome == "edit_failed"
    assert [(w["phase"], w["type"], w["message"]) for w in state.warnings] == [
        ("channels", "join_notice", JOIN_NOTICE_WORDING["edit_failed"])
    ]
    assert [(e.status, e.message) for e in events] == [
        ("warning", JOIN_NOTICE_WORDING["edit_failed"])
    ]


async def test_a_failed_read_is_reported_once_and_does_not_raise(
    tmp_path: Path, recorded_sleeps: list[float]
) -> None:
    """SC-4.1 (decision level): a read that keeps failing with 503 becomes edit_failed."""
    config = _make_config(tmp_path, discord_token="tok")
    state = MigrationState(stoat_server_id="srv1", channel_map=dict(_JOIN_MAPPED))
    events: list[MigrationEvent] = []
    with aioresponses() as m:
        m.get(_JOIN_SERVER_URL, status=503, repeat=True)
        async with aiohttp.ClientSession() as session:
            await structure_module._apply_join_notice(
                config, state, session, _join_meta(), events.append
            )
        assert not [key for key in m.requests if key[0] == "PATCH"]

    _assert_one_join_failure(state, events)
    assert recorded_sleeps  # the request helper retried before giving up


async def test_a_refused_edit_is_reported_without_stoat_error_text(tmp_path: Path) -> None:
    """SC-4.2 (decision level): a 403 from the edit becomes edit_failed and keeps no body."""
    state, events, _, _ = await _apply_join(
        tmp_path,
        meta=_join_meta(),
        server_reply={"_id": "srv1"},
        patch_reply={"type": "MissingPermission", "permission": "ManageServer"},
        patch_status=403,
    )

    _assert_one_join_failure(state, events)
    assert "MissingPermission" not in json.dumps(state.warnings)
    assert "ManageServer" not in json.dumps(state.warnings)


async def test_a_timeout_on_the_read_is_treated_like_any_failure(tmp_path: Path) -> None:
    """SC-4.3: a plain TimeoutError from the read does not escape."""
    state, events, bodies, _ = await _apply_join(
        tmp_path, meta=_join_meta(), server_reply=None, get_exception=TimeoutError()
    )

    assert bodies == []
    _assert_one_join_failure(state, events)


async def test_a_read_that_is_not_an_object_is_a_failure(tmp_path: Path) -> None:
    """SC-4.4: a JSON list from the read means no edit and edit_failed."""
    state, events, bodies, _ = await _apply_join(
        tmp_path, meta=_join_meta(), server_reply=["not", "a", "server"]
    )

    assert bodies == []
    _assert_one_join_failure(state, events)


@pytest.mark.parametrize(
    ("meta", "channel_map", "expected"),
    [
        pytest.param(
            _join_meta(system_channel_flags=1),
            {},
            "suppressed_on_discord",
            id="suppressed-unmapped",
        ),
        pytest.param(
            _join_meta("", system_channel_flags=1),
            _JOIN_MAPPED,
            "none_on_discord",
            id="none-and-suppressed",
        ),
    ],
)
def test_join_notice_rules_that_overlap_keep_the_design_order(
    tmp_path: Path, meta: DiscordMetadata, channel_map: dict[str, str], expected: str
) -> None:
    """When two rules both apply, the earlier one in the design wins (chunk 2 review gap)."""
    config = _make_config(tmp_path, discord_token="tok")
    state = MigrationState(channel_map=dict(channel_map))

    assert structure_module._decide_join_notice(config, state, meta) == expected


def _join_export() -> DCEExport:
    return _make_export(channel_id="100", channel_name="general", category_id="", category="")


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_sets_the_join_notice_for_a_server_without_categories(
    channel_attributes_only, tmp_path: Path
) -> None:
    """SC-1.8 and SC-4.7: decided and reported although there is no category block to run."""
    save_discord_metadata(_join_meta(), tmp_path)
    config = _make_config(tmp_path, discord_token="tok")
    state = MigrationState(stoat_server_id="srv1")
    events: list[MigrationEvent] = []
    bodies: list[dict[str, object]] = []

    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/channels", payload={"_id": "S100", "name": "general"})
        m.get(_JOIN_SERVER_URL, payload={"_id": "srv1"})
        m.patch(
            _JOIN_SERVER_URL,
            payload={},
            repeat=True,
            callback=lambda url, **kwargs: bodies.append(kwargs.get("json", {})),
        )
        await run_channels(config, state, [_join_export()], events.append)

    assert state.channel_map == {"100": "S100"}
    assert bodies == [{"system_messages": {"user_joined": "S100"}}]  # and no categories upsert
    assert state.join_notice_outcome == "set"
    announced = [e for e in events if e.message == JOIN_NOTICE_WORDING["set"]]
    assert [(e.phase, e.status) for e in announced] == [("channels", "progress")]


@pytest.mark.usefixtures("structure_binding_collaborator")
async def test_run_channels_sets_the_join_notice_after_the_category_upsert(
    channel_attributes_only, tmp_path: Path
) -> None:
    """The categories PATCH goes first, then the join channel, in the open session."""
    save_discord_metadata(_join_meta(), tmp_path)
    config = _make_config(tmp_path, discord_token="tok")
    state = MigrationState(stoat_server_id="srv1", category_map={"cat1": "test-cat-id-1"})
    exports = [
        _make_export(channel_id="100", channel_name="general", category_id="cat1", category="Main")
    ]
    bodies: list[dict[str, object]] = []

    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/channels", payload={"_id": "S100", "name": "general"})
        m.get(_JOIN_SERVER_URL, payload={"_id": "srv1"})
        m.patch(
            _JOIN_SERVER_URL,
            payload={},
            repeat=True,
            callback=lambda url, **kwargs: bodies.append(kwargs.get("json", {})),
        )
        await run_channels(config, state, exports, [].append)

    assert [sorted(body) for body in bodies] == [["categories"], ["system_messages"]]
    assert state.join_notice_outcome == "set"


@pytest.mark.parametrize(("flags", "expected"), [(0, "would_set"), (1, "suppressed_on_discord")])
async def test_a_dry_run_decides_the_join_notice_and_sends_nothing(
    tmp_path: Path, flags: int, expected: str
) -> None:
    """SC-1.7: every decision up to the Stoat read runs, and nothing reaches Stoat."""
    save_discord_metadata(_join_meta(system_channel_flags=flags), tmp_path)
    config = _make_config(tmp_path, discord_token="tok", dry_run=True)
    state = MigrationState(stoat_server_id="srv1")
    events: list[MigrationEvent] = []

    with aioresponses() as m:
        await run_channels(config, state, [_join_export()], events.append)
        assert not m.requests

    assert state.channel_map == {"100": "dry-ch-100"}
    assert state.join_notice_outcome == expected
    assert [e.message for e in events].count(JOIN_NOTICE_WORDING[expected]) == 1


@pytest.mark.usefixtures("structure_binding_collaborator")
@pytest.mark.parametrize("failure", ["read-503", "edit-403"])
async def test_a_failed_join_notice_warns_once_and_the_phase_completes(
    channel_attributes_only, tmp_path: Path, recorded_sleeps: list[float], failure: str
) -> None:
    """SC-4.1 and SC-4.2: the failure is one warning, with no Stoat text, and the phase ends."""
    save_discord_metadata(_join_meta(), tmp_path)
    config = _make_config(tmp_path, discord_token="tok")
    state = MigrationState(stoat_server_id="srv1")
    events: list[MigrationEvent] = []

    with aioresponses() as m:
        m.post(f"{STOAT_URL}/servers/srv1/channels", payload={"_id": "S100", "name": "general"})
        if failure == "read-503":
            m.get(_JOIN_SERVER_URL, status=503, repeat=True)
        else:
            m.get(_JOIN_SERVER_URL, payload={"_id": "srv1"})
            m.patch(_JOIN_SERVER_URL, status=403, payload={"type": "MissingPermission"})
        await run_channels(config, state, [_join_export()], events.append)

    assert state.channel_map == {"100": "S100"}  # the phase ran to its end
    assert any(e.message == "Created 1 channels" for e in events)
    assert state.join_notice_outcome == "edit_failed"
    assert [w for w in state.warnings if w["type"] == "join_notice"] == [
        {
            "phase": "channels",
            "type": "join_notice",
            "message": JOIN_NOTICE_WORDING["edit_failed"],
        }
    ]
    assert "MissingPermission" not in json.dumps(state.warnings)


_VIEW = 1 << 10  # Discord's View Channel bit


def _can_view(server, channel, held):
    """Apply Stoat's order independently: defaults, then role grants, then role overrides."""
    view = 1 << 20
    value = server["default_permissions"] | channel["default_permissions"]["a"]
    value &= ~channel["default_permissions"]["d"]
    for role_id in held:
        value |= server["roles"][role_id]["permissions"]["a"]
    for role_id in held:
        cell = channel["role_permissions"].get(role_id, {"a": 0, "d": 0})
        value = (value | cell["a"]) & ~cell["d"]
    return bool(value & view)


def _can_view_cells(server, final, held):
    cells = {rid: {"a": cell.allow, "d": cell.deny} for rid, cell in final.roles}
    default = {"a": final.default.allow, "d": final.default.deny}
    return _can_view(server, {"default_permissions": default, "role_permissions": cells}, held)


@pytest.mark.parametrize(
    ("source_default", "source_role", "old_default", "old_role", "server_view"),
    [
        # A hand-locked channel whose source hides it from one role only.
        pytest.param((0, 0), (0, _VIEW), (0, 1 << 20), None, True, id="deny-moves-to-role"),
        # No cells at all before: the access still changes, so order still matters.
        pytest.param((_VIEW, 0), (0, _VIEW), (0, 0), None, False, id="no-old-cells"),
        # The opposite move, which writing the role first would expose.
        pytest.param(
            (0, _VIEW), (_VIEW, 0), (0, 0), (0, 1 << 20), True, id="deny-moves-to-default"
        ),
    ],
)
@pytest.mark.parametrize("refused", [False, True])
async def test_channel_writer_never_opens_a_channel_between_writes(
    tmp_path, source_default, source_role, old_default, old_role, server_view, refused
):
    from copy import deepcopy

    from discord_ferry.core import permissions as p
    from discord_ferry.discord.permissions import translate_permissions
    from discord_ferry.errors import PermissionSafetyError
    from tests.test_core_permissions import source_evidence

    server_id, channel_id, role_id = (f"01J5T{value:021d}" for value in (10001, 10002, 10003))
    everyone = (_VIEW if server_view else 0) | (1 << 11)
    source = source_evidence((everyone, 0), (source_default, source_role))
    server = {
        "_id": server_id,
        "channels": [channel_id],
        "default_permissions": translate_permissions(everyone),
        "roles": {role_id: {"_id": role_id, "permissions": {"a": 0, "d": 0}, "rank": 0}},
    }
    old_roles = ((role_id, p.PermissionCell(*old_role)),) if old_role else ()
    remote = {
        "_id": channel_id,
        "server": server_id,
        "channel_type": "TextChannel",
        "default_permissions": {"a": old_default[0], "d": old_default[1]},
        "role_permissions": {rid: {"a": c.allow, "d": c.deny} for rid, c in old_roles},
    }
    plan = p.compile_permission_plan(
        source,
        p.TargetLayout(
            service=STOAT_URL,
            server_id=server_id,
            server_default=server["default_permissions"],
            roles=(p.TargetRole(role_id, p.PermissionCell(0, 0), 0),),
            channels=(p.TargetChannel(channel_id, p.PermissionCell(*old_default), old_roles),),
            planned_roles=(("112", role_id),),
            planned_channels=(("222", channel_id),),
            fingerprint="captured-before-application",
        ),
    )
    assert not plan.problems
    state = MigrationState(
        stoat_server_id=server_id,
        role_map={"112": role_id},
        channel_map={"222": channel_id},
        permission_runtime=p.PermissionRuntime(plan),
    )
    members = ((), (role_id,))
    final = state.permission_runtime.channel_plan(channel_id)
    attempts = []
    moments = [tuple(_can_view(server, remote, held) for held in members)]

    def write_cell(url, **kwargs):
        attempts.append(str(url))
        if refused and len(attempts) == 2:
            return CallbackResult(status=403, payload={"type": "Forbidden"})
        pair = kwargs["json"]["permissions"]
        cell = {"a": pair["allow"], "d": pair["deny"]}
        target = str(url).rsplit("/", 1)[1]
        if target == "default":
            remote["default_permissions"] = cell
        else:
            remote["role_permissions"][target] = cell
        moments.append(tuple(_can_view(server, remote, held) for held in members))
        return CallbackResult(payload={})

    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/servers/{server_id}", payload=server, repeat=True)
        mocked.get(
            f"{STOAT_URL}/channels/{channel_id}",
            callback=lambda _url, **_kwargs: CallbackResult(payload=deepcopy(remote)),
            repeat=True,
        )
        for target in ("default", role_id):
            mocked.put(
                f"{STOAT_URL}/channels/{channel_id}/permissions/{target}",
                callback=write_cell,
                repeat=True,
            )
        async with aiohttp.ClientSession() as session:
            write = structure_module.apply_channel_permissions(
                session,
                _make_config(tmp_path, upload_delay=0),
                state,
                channel_id,
                None,
                "selected",
                phase="repair",
            )
            if refused:
                with pytest.raises(PermissionSafetyError):
                    await write
            else:
                await write
    opened = [_can_view_cells(server, final, held) for held in members]
    if refused:
        assert len(attempts) == 2, "A refused write must stop the rest"
        assert state.permission_runtime.stopped and not state.permission_runtime.ready
    else:
        assert len(moments) >= 3, "The case must need several writes, or it proves nothing"
        assert list(moments[-1]) == opened
        assert moments[0] != moments[-1]
    for index in range(len(members)):
        allowed = moments[0][index] or opened[index]
        assert allowed or not any(moment[index] for moment in moments)


def test_permission_write_order_stays_within_old_and_new_access():
    """Replay random rewrites for holders of up to two roles against the pinned target order."""
    import random

    from discord_ferry.core import permissions as p

    rng = random.Random(1837)
    roles = ("first", "second")

    def cell():
        allow, deny = rng.randrange(8), rng.randrange(8)
        return p.PermissionCell(allow & ~deny, deny)

    def access(base, grants, cells, held):
        value = (base | cells[None].allow) & ~cells[None].deny
        for role in held:
            value |= grants[role]
        for role in held:
            value = (value | cells[role].allow) & ~cells[role].deny
        return value

    opened_by_old_order = 0
    for _ in range(3000):
        old, new = ({key: cell() for key in (None, *roles)} for _ in range(2))
        base, grants = rng.randrange(8), {role: rng.randrange(8) for role in roles}
        writes = structure_module._ordered_permission_writes(
            p.TargetChannel("c", old[None], tuple((r, old[r]) for r in roles)),
            p.ChannelPermissionPlan(
                "222", default=new[None], roles=tuple((r, new[r]) for r in roles)
            ),
        )
        assert len(writes) <= 2 * len(new)
        for order, strict in ((writes, True), (list(new.items()), False)):
            current = dict(old)
            for key, value in order:
                assert not strict or current[key] != value, "No write may repeat the current cell"
                current[key] = value
                for held in ((), ("first",), ("second",), roles):
                    limit = access(base, grants, old, held) | access(base, grants, new, held)
                    wider = access(base, grants, current, held) & ~limit
                    assert not (strict and wider)
                    opened_by_old_order += bool(wider)
            assert current == new
    assert opened_by_old_order, "The replay must be able to catch an unsafe order"


def test_a_role_that_discord_manages_is_not_created(tmp_path):
    """An export lists every role of an author, also Server Booster and a bot's own role."""
    from discord_ferry.core.engine import _permission_role_layout
    from discord_ferry.core.permissions import TargetLayout
    from discord_ferry.discord import client
    from discord_ferry.discord.metadata import capture_permission_source

    raw = [
        {"id": role_id, "name": name, "permissions": "0", "position": position, "managed": managed}
        for role_id, name, position, managed in (
            ("111", "@everyone", 0, False),
            ("112", "Staff", 1, False),
            ("113", "Server Booster", 2, True),
        )
    ]
    source = capture_permission_source("111", [client._parse_role(role) for role in raw], [])
    metadata = DiscordMetadata(
        guild_id="111",
        fetched_at="2027-01-01T00:00:00+00:00",
        server_default_permissions=0,
        role_permissions={"112": PermissionPair(0, 0)},
        channel_metadata={},
        role_metadata={"112": RoleMeta(name="Staff", position=1)},
        permission_source=source,
    )
    save_discord_metadata(metadata, tmp_path)
    author = DCEAuthor(
        id="9", name="Author", roles=[DCERole("112", "Staff"), DCERole("113", "Server Booster")]
    )
    message = DCEMessage(
        id="1", type="Default", timestamp="2027-01-01T00:00:00+00:00", content="Hi", author=author
    )
    exports = [DCEExport(DCEGuild("111", "Source"), DCEChannel("222", 0, "plain"), [message])]

    config = _make_config(tmp_path)

    # The check before the first write compares this list with Discord's own, and stopped here.
    layout = _permission_role_layout(
        config,
        MigrationState(),
        exports,
        TargetLayout(service="https://stoat.test"),
        change_roles=True,
        role_limit=200,
        source_fingerprint=source.fingerprint,
    )
    assert layout.planned_roles == (("112", None),)
    roles, _ids, _metadata = structure_module._collect_roles_to_order(config, exports)
    assert [role.id for role in roles] == ["112"]
