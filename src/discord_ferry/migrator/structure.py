"""Phases 3-6: SERVER, ROLES, CATEGORIES, CHANNELS migration."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import tempfile
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp

from discord_ferry.core.atomicio import (
    ensure_output_subdir,
    replace_with_retry,
    write_bytes_no_follow,
)
from discord_ferry.core.events import MigrationEvent
from discord_ferry.core.http import proxy_hint, read_bounded, tls_hint
from discord_ferry.core.permissions import (
    PermissionCell,
    PermissionOutcome,
    PermissionRuntime,
    require_permission_runtime,
)
from discord_ferry.discord.client import download_role_icon
from discord_ferry.discord.metadata import (
    ChannelMeta,
    DiscordMetadata,
    PermissionPair,
    RoleMeta,
    forum_group_key,
    forum_key_table,
    forum_parent_ids,
    load_bound_discord_metadata,
)
from discord_ferry.discord.models import normalize_channel_position
from discord_ferry.errors import (
    AutumnUploadError,
    MigrationError,
    PermissionSafetyError,
    StoatRefusedError,
)
from discord_ferry.migrator.api import (
    SERVER_DESCRIPTION_MAX_CHARS,
    api_create_channel,
    api_create_role,
    api_create_server,
    api_delete_channel,
    api_edit_channel,
    api_edit_role,
    api_edit_role_ranks,
    api_edit_server,
    api_fetch_channel,
    api_fetch_root,
    api_fetch_server,
    api_pin_message,
    api_set_channel_default_permissions,
    api_set_channel_role_permissions,
    api_set_role_permissions,
    api_set_server_default_permissions,
    api_upsert_categories,
    get_session,
)
from discord_ferry.migrator.delivery import deliver_part, slowmode_wait_handler
from discord_ferry.migrator.role_colours import build_role_gradient, is_valid_stoat_colour
from discord_ferry.migrator.sanitize import truncate_name
from discord_ferry.migrator.verify import read_permission_context, verify_permission_channel
from discord_ferry.parser.dce_parser import stream_messages
from discord_ferry.parser.media_paths import contained_media_path
from discord_ferry.parser.models import DCERole
from discord_ferry.state import (
    JOIN_NOTICE_WORDING,
    DeliveryRef,
    consume_delivery,
    read_delivery_receipt,
    save_state,
)
from discord_ferry.uploader.autumn import TAG_SIZE_LIMITS, upload_to_autumn, upload_with_cache

if TYPE_CHECKING:
    from discord_ferry.config import FerryConfig
    from discord_ferry.core.events import EventCallback
    from discord_ferry.core.permissions import (
        ChannelPermissionPlan,
        PermissionStage,
        TargetChannel,
    )
    from discord_ferry.parser.models import DCEChannel, DCEExport
    from discord_ferry.state import JoinNoticeCode, MigrationState

logger = logging.getLogger(__name__)

# Minimum permissions for the Ferry account to operate:
# ManageRole(3), ManageCustomisation(4), ViewChannel(20), ReadMessageHistory(21),
# SendMessage(22), ManageMessages(23), SendEmbeds(26), UploadFiles(27), Masquerade(28), React(29)
FERRY_MIN_PERMISSIONS = (
    8  # ManageRole (3)
    | 16  # ManageCustomisation (4)
    | 1_048_576  # ViewChannel (20)
    | 2_097_152  # ReadMessageHistory (21)
    | 4_194_304  # SendMessage (22)
    | 8_388_608  # ManageMessages (23)
    | 67_108_864  # SendEmbeds (26)
    | 134_217_728  # UploadFiles (27)
    | 268_435_456  # Masquerade (28)
    | 536_870_912  # React (29)
)  # == 1_022_361_624


def make_unique_channel_name(name: str, existing_names: set[str]) -> str:
    """Return a name unique within ``existing_names``, truncating to 32 chars.

    Args:
        name: Desired channel name.
        existing_names: Set of already-used names. Updated in place with the returned name.

    Returns:
        A name that is not already in ``existing_names`` (at most 32 chars).
    """
    base = name[:32]
    if base not in existing_names:
        existing_names.add(base)
        return base
    # Reserve space for the suffix (e.g. "-1", "-99")
    counter = 1
    while True:
        suffix = f"-{counter}"
        candidate = f"{name[: 32 - len(suffix)]}{suffix}"
        if candidate not in existing_names:
            existing_names.add(candidate)
            return candidate
        counter += 1


def _generate_category_id() -> str:
    """Generate a unique category ID (1-32 char string)."""
    return uuid.uuid4().hex[:26]


def _stoat_channel_type(channel_type: int) -> str:
    """Map a Discord channel type int to a Stoat channel type string.

    Discord type 2 (voice) and type 13 (stage) map to a Stoat Voice channel;
    everything else (text, announcement, threads, forum, media) maps to a
    Stoat Text channel.
    """
    match channel_type:
        case 2 | 13:
            return "Voice"
        case _:
            return "Text"


def _ordered_category_channels(
    channels: list[str],
    metadata: dict[str, ChannelMeta],
    inverse_channel_map: dict[str, str],
    thread_ids: set[str],
) -> list[str]:
    ordinary: list[tuple[int, int, str]] = []
    slots: list[int] = []
    for index, stoat_id in enumerate(channels):
        discord_id = inverse_channel_map.get(stoat_id)
        if discord_id is None:
            return channels
        if discord_id in thread_ids:
            continue
        cm = metadata.get(discord_id)
        position = normalize_channel_position(cm.position) if cm else None
        if position is None or not discord_id.isascii() or not discord_id.isdecimal():
            return channels
        slots.append(index)
        ordinary.append((position, int(discord_id), stoat_id))
    result = list(channels)
    for index, entry in zip(slots, sorted(ordinary), strict=True):
        result[index] = entry[2]
    return result


async def _download_banner(
    session: aiohttp.ClientSession,
    url: str,
    dest: Path,
) -> str | None:
    """Download a banner to ``dest``. Return ``None`` on success, else the failure message.

    The body is read in full, within the Autumn banner limit, before ``dest`` is
    touched, then swapped in with ``Path.replace``. An oversize body, a failed
    status or a dropped connection therefore leaves any earlier banner intact
    and no temp file behind. ``replace``, not ``rename``: rename refuses an
    existing destination on Windows.
    """
    limit = TAG_SIZE_LIMITS["banners"]
    # No Authorization header: Discord's image server serves banners without a
    # token, so none is sent. No redirects either: the CDN answers directly, and
    # a 3xx would send this request to a host Ferry never chose.
    async with session.get(url, allow_redirects=False) as resp:
        if resp.status != 200:
            return f"Banner download returned status {resp.status}"
        data = await read_bounded(resp, limit)
    if data is None:
        return f"Banner is larger than the {limit} byte limit"
    # A random name created exclusively (O_EXCL, mode 0600), so a link planted in a
    # shared output folder at a guessable name is never followed (#960).
    descriptor, tmp_name = tempfile.mkstemp(
        dir=dest.parent, prefix=f".{dest.name}.", suffix=".part"
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
        replace_with_retry(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return None


def _server_permission_runtime(config: FerryConfig, state: MigrationState) -> PermissionRuntime:
    """Validate the existing operation before its server identity can be bound."""
    runtime = state.permission_runtime
    if not isinstance(runtime, PermissionRuntime):
        raise PermissionSafetyError(
            PermissionOutcome("application", "unverified", "none_confirmed")
        )
    plan = runtime.plan
    if plan is None or plan.target_layout.service.rstrip("/") != config.stoat_url.rstrip("/"):
        raise runtime.stop("unverified", stage="application")
    runtime.bind(plan)
    return runtime


# The non-retryable form _api_request raises for a 4xx answer. 404 never reaches the
# caller of api_delete_channel (it counts as success), so a match is a definite refusal.
_DEFINITE_REFUSAL = re.compile(r"API error 4\d\d:")


async def _remove_default_channels(
    session: aiohttp.ClientSession,
    config: FerryConfig,
    state: MigrationState,
    runtime: PermissionRuntime,
    *,
    retry: bool = False,
) -> None:
    """Delete the channels Stoat created with the server (#1203).

    On a retry (a later run), each channel is read first: one already gone is
    forgotten, and one with messages since creation is kept and reported.

    Only ids this state saved from its own create response are here, so a channel a
    person made, or one Ferry migrated, is never a candidate. A definite refusal warns
    and keeps the id for the next run. An uncertain outcome stops the run.
    """
    for channel_id in list(state.default_channel_ids):
        if retry:
            try:
                channel: object = await api_fetch_channel(
                    session, config.stoat_url, config.token, channel_id
                )
            except MigrationError as exc:
                if str(exc).startswith("API error 404:"):
                    state.default_channel_ids.remove(channel_id)
                    save_state(state, config.output_dir)
                continue  # Any other read failure: keep the id, delete nothing.
            if not isinstance(channel, dict):
                continue
            if channel.get("last_message_id"):
                state.default_channel_ids.remove(channel_id)
                state.warnings.append(
                    {
                        "phase": "server",
                        "type": "default_channel_kept",
                        "message": (
                            f"Stoat's default channel {channel_id} has messages now, "
                            "so it was left in place."
                        ),
                    }
                )
                save_state(state, config.output_dir)
                continue
        runtime.note_write()
        try:
            await api_delete_channel(session, config.stoat_url, config.token, channel_id)
        except MigrationError as exc:
            if not _DEFINITE_REFUSAL.match(str(exc)):
                raise runtime.stop("write_uncertain", stage="application") from exc
            runtime.note_write_rejected()
            state.warnings.append(
                {
                    "phase": "server",
                    "type": "default_channel_delete_failed",
                    "message": (
                        f"Could not delete Stoat's default channel {channel_id}; "
                        "it will be retried on the next run."
                    ),
                }
            )
            continue
        runtime.note_write_confirmed()
        state.default_channel_ids.remove(channel_id)
        save_state(state, config.output_dir)


async def run_server(
    config: FerryConfig,
    state: MigrationState,
    exports: list[DCEExport],
    on_event: EventCallback,
) -> None:
    """Phase 3 — Create or attach to a Stoat server and apply the guild icon.

    Args:
        config: Ferry configuration.
        state: Migration state; ``stoat_server_id`` will be set.
        exports: Parsed DCE exports used to read guild name and icon.
        on_event: Event callback for progress reporting.

    Raises:
        MigrationError: If the existing server cannot be fetched or server creation fails.
    """
    if config.dry_run:
        state.stoat_server_id = f"dry-server-{exports[0].guild.id}" if exports else "dry-server"
        on_event(
            MigrationEvent(
                phase="server",
                status="completed",
                message=f"[DRY RUN] Server: {state.stoat_server_id}",
            )
        )
        return

    runtime = _server_permission_runtime(config, state)
    async with get_session(config) as session:
        discord_meta = load_bound_discord_metadata(config, exports)

        # Reuse an explicit --server-id OR a server_id carried from a prior
        # incremental run (FerryConfig is frozen, so reuse is resolved here).
        effective_server_id = config.server_id or state.stoat_server_id
        if effective_server_id:
            # Verify it still exists. api_fetch_server raises MigrationError on 404.
            try:
                await api_fetch_server(session, config.stoat_url, config.token, effective_server_id)
            except MigrationError as exc:
                raise MigrationError(
                    f"Prior Stoat server '{effective_server_id}' was not found "
                    f"({exc}). It may have been deleted; start a fresh migration "
                    f"(omit --incremental)."
                ) from exc
            state.stoat_server_id = effective_server_id
            runtime.bind_server(effective_server_id)
            require_permission_runtime(state, service=config.stoat_url)
            on_event(
                MigrationEvent(
                    phase="server",
                    status="progress",
                    message=f"Using existing server {effective_server_id}",
                )
            )
            if state.default_channel_ids:
                await _remove_default_channels(session, config, state, runtime, retry=True)
        else:
            # Determine name from config or first export's guild name.
            name: str
            if config.server_name:
                name = config.server_name
            elif exports:
                name = exports[0].guild.name
            else:
                name = "Ferry Server"

            runtime.note_write()
            defaults: list[str] = []
            state.stoat_server_id = await api_create_server(
                session,
                config.stoat_url,
                config.token,
                truncate_name(name),
                nsfw=discord_meta.guild_nsfw if discord_meta else None,
                default_channels=defaults,
            )
            runtime.note_write_confirmed()
            # Saved with the server id by the save below, before any delete, so an
            # interrupted run leaves them recorded for the next one (#1203).
            state.default_channel_ids = defaults
            # S2: persist immediately so a kill before the post-phase save still records the
            # server id — on --resume the reuse branch fires instead of creating a duplicate.
            save_state(state, config.output_dir)
            runtime.bind_server(state.stoat_server_id)
            require_permission_runtime(state, service=config.stoat_url)
            on_event(
                MigrationEvent(
                    phase="server",
                    status="progress",
                    message=f"Created server '{name}' ({state.stoat_server_id})",
                )
            )
            await _remove_default_channels(session, config, state, runtime)

        # Upload and apply guild icon if available.
        if exports:
            icon_url = exports[0].guild.icon_url
            if icon_url:
                # The guild name is export text, like the icon spelling below: repr-escape
                # and bound it so no control character reaches migration_report.md (#1080).
                guild_name = repr(exports[0].guild.name)[:120]
                icon_path: Path | None = None
                if icon_url.startswith(("http://", "https://")):
                    # A remote spelling is not a local file. contained_media_path would
                    # join it to <export_dir>/https:/... and is_media_escape calls that
                    # contained, so an is_file gate alone would tell the operator that a
                    # file is missing which was never in the export.
                    pass
                else:
                    icon_path = contained_media_path(config.export_dir, icon_url)
                    if icon_path is None:
                        state.warnings.append(
                            {
                                "phase": "server",
                                "type": "unsafe_media_path",
                                "message": (
                                    f"Guild icon path for server {guild_name} failed the "
                                    f"export-root containment check: {repr(icon_url)[:120]}"
                                    "; skipped. Re-export with media attached, or set the "
                                    "icon in Stoat server settings."
                                ),
                            }
                        )
                        on_event(
                            MigrationEvent(
                                phase="server",
                                status="warning",
                                message=(
                                    f"Guild icon path for server {guild_name} failed the "
                                    "export-root containment check; skipped"
                                ),
                            )
                        )
                    elif not icon_path.is_file():
                        state.warnings.append(
                            {
                                "phase": "server",
                                "type": "icon_file_missing",
                                "message": (
                                    f"Guild icon file for server {guild_name} is not present "
                                    f"in the export ({repr(icon_url)[:120]}), so no icon was "
                                    "applied. The export is incomplete. Re-export with media "
                                    "attached, or set the icon in Stoat server settings."
                                ),
                            }
                        )
                        on_event(
                            MigrationEvent(
                                phase="server",
                                status="warning",
                                message=(
                                    f"Guild icon file for server {guild_name} is missing "
                                    "from the export; no icon applied"
                                ),
                            )
                        )
                        icon_path = None
                if icon_path is not None:
                    try:
                        icon_id = await upload_with_cache(
                            session,
                            state.autumn_url,
                            "icons",
                            icon_path,
                            config.token,
                            state.upload_cache,
                            config.upload_delay,
                            skip_cache=True,
                        )
                        await api_edit_server(
                            session,
                            config.stoat_url,
                            config.token,
                            state.stoat_server_id,
                            icon=icon_id,
                        )
                        on_event(
                            MigrationEvent(
                                phase="server",
                                status="progress",
                                message="Applied server icon",
                            )
                        )
                    except Exception as exc:  # noqa: BLE001
                        state.warnings.append(
                            {
                                "phase": "server",
                                "type": "icon_upload_failed",
                                "message": f"Icon upload failed: {exc}",
                            }
                        )
                        on_event(
                            MigrationEvent(
                                phase="server",
                                status="warning",
                                message=f"Icon upload failed, continuing: {exc}",
                            )
                        )

        # Upload and apply server banner if available from Discord metadata.
        if discord_meta and discord_meta.banner_hash:
            guild_id = discord_meta.guild_id
            banner_url = (
                f"https://cdn.discordapp.com/banners/{guild_id}/"
                f"{discord_meta.banner_hash}.png?size=1024"
            )
            try:
                banner_dir = config.output_dir / "banners"
                ensure_output_subdir(banner_dir, config.output_dir)
                banner_path = banner_dir / f"{guild_id}.png"
                failure = await _download_banner(session, banner_url, banner_path)
                if failure is None:
                    banner_id = await upload_with_cache(
                        session,
                        state.autumn_url,
                        "banners",
                        banner_path,
                        config.token,
                        state.upload_cache,
                        config.upload_delay,
                        skip_cache=True,
                    )
                    await api_edit_server(
                        session,
                        config.stoat_url,
                        config.token,
                        state.stoat_server_id,
                        banner=banner_id,
                    )
                    on_event(
                        MigrationEvent(
                            phase="server",
                            status="progress",
                            message="Applied server banner",
                        )
                    )
                else:
                    state.warnings.append(
                        {
                            "phase": "server",
                            "type": "banner_download_failed",
                            "message": failure,
                        }
                    )
            except Exception as exc:  # noqa: BLE001
                state.warnings.append(
                    {
                        "phase": "server",
                        "type": "banner_upload_failed",
                        "message": f"Banner migration failed: {exc}",
                    }
                )

        # Stoat's edit route ignores NSFW. New servers get it in the create body;
        # an existing target cannot be changed, so make that lost fidelity visible.
        if discord_meta is not None:
            server_kwargs: dict[str, Any] = {}
            if discord_meta.guild_description:
                description = discord_meta.guild_description
                marker = state.migration_lock_marker
                if marker and len(description) + 1 + len(marker) > SERVER_DESCRIPTION_MAX_CHARS:
                    # Applying the description would drop the advisory lock mid-run,
                    # so keep the locked description and say what was not migrated.
                    state.warnings.append(
                        {
                            "phase": "server",
                            "type": "server_description_not_migrated",
                            "message": (
                                f"The Discord server description ({len(description)} "
                                "characters) is too long to apply alongside the migration "
                                f"lock (Stoat allows {SERVER_DESCRIPTION_MAX_CHARS} in "
                                "total), so the existing description was kept."
                            ),
                        }
                    )
                else:
                    # Preserve the advisory-lock marker the engine wrote (else this PATCH wipes it).
                    if marker:
                        description = f"{description} {marker}"
                    server_kwargs["description"] = description
            if effective_server_id and discord_meta.guild_nsfw:
                state.warnings.append(
                    {
                        "phase": "server",
                        "type": "server_nsfw_not_migrated",
                        "message": (
                            "NSFW cannot be applied to an existing Stoat server; "
                            "create a new destination server to preserve it."
                        ),
                    }
                )
            if server_kwargs:
                try:
                    await api_edit_server(
                        session,
                        config.stoat_url,
                        config.token,
                        state.stoat_server_id,
                        **server_kwargs,
                    )
                except Exception as exc:  # noqa: BLE001
                    state.warnings.append(
                        {
                            "phase": "server",
                            "type": "server_meta_failed",
                            "message": f"Failed to set server description: {exc}",
                        }
                    )
        else:
            on_event(
                MigrationEvent(
                    phase="server",
                    status="warning",
                    message="Server description/NSFW not migrated (discord_token required).",
                )
            )
            state.warnings.append(
                {
                    "phase": "server",
                    "type": "server_meta_skipped",
                    "message": "Server description/NSFW skipped: Discord metadata unavailable.",
                }
            )


async def _resolve_role_icon(
    session: aiohttp.ClientSession,
    config: FerryConfig,
    state: MigrationState,
    role_name: str,
    role_id: str,
    icon_hash: str,
    *,
    phase: str = "roles",
) -> str | None:
    """Download a role icon, upload to Autumn, return the attachment id or None.

    ``phase`` tags the two failure warnings so a repair caller's failures land in
    the ``phase == "repair"`` declined set rather than under ``"roles"``. The
    default keeps the migration call site on ``"roles"``.

    Token-safe: an AutumnUploadError (which may carry the HTTP body) is never
    interpolated into a warning. The temp file is always cleaned up.
    """
    icon_bytes = await download_role_icon(session, role_id, icon_hash)
    if icon_bytes is None:
        state.warnings.append(
            {
                "phase": phase,
                "type": "role_icon_download_failed",
                "message": f"Role icon download failed for role '{role_name}'.",
            }
        )
        return None
    icon_dir = config.output_dir / "role-icons"
    temp_path = icon_dir / f"{role_id}.png"
    try:
        # Inside the try so a planted link as ``role-icons`` degrades to the same
        # warning as any other failed write (#960).
        ensure_output_subdir(icon_dir, config.output_dir)
        write_bytes_no_follow(temp_path, icon_bytes)
        icon_id = await upload_to_autumn(
            session, state.autumn_url, "icons", temp_path, config.token
        )
        state.native_fidelity_counts["role_icons"] = (
            state.native_fidelity_counts.get("role_icons", 0) + 1
        )
        return icon_id
    except (AutumnUploadError, OSError, aiohttp.ClientError) as exc:
        # Fixed template rather than str(exc). The reason recorded here for four
        # releases, that the Autumn body may echo x-session-token, was never verified
        # and is false. Autumn serialises only the error variant name plus max_size on
        # one variant (stoatchat/stoatchat v0.15.7,
        # crates/core/result/src/lib.rs), and Stoat only
        # error_type and a compile-time file:line:column (stoatchat/stoatchat,
        # crates/core/result/src/lib.rs). Neither echoes a request header.
        #
        # The template is still correct, for a different reason: an aiohttp connection
        # error can carry proxy credentials, which are registered secrets. The general
        # backstop for that now lives at the serialisation writers rather than here.
        # Issue #140, ADR-014.
        #
        # tls_hint and proxy_hint are the two safe additions: each emits a host,
        # a port and fixed text, never the exception it inspected. Without them
        # this is the only Autumn failure that reaches the user with no cause.
        #
        # Proxy first and never both, for the reason in api.py. No permanence
        # gate: this handler already degrades to a warning either way, so there
        # is no retry for a gate to preserve.
        hint = proxy_hint(exc, target=state.autumn_url) or tls_hint(exc) or ""
        state.warnings.append(
            {
                "phase": phase,
                "type": "role_icon_upload_failed",
                "message": f"Role icon upload failed for role '{role_name}'.{hint}",
            }
        )
        return None
    finally:
        temp_path.unlink(missing_ok=True)


def _role_from_metadata(role_id: str, rm: RoleMeta) -> DCERole:
    """Build a DCERole from live Discord metadata (for roles absent from the export).

    Lives here (not in parser/models) so parser/ never imports discord/metadata.
    """
    return DCERole(id=role_id, name=rm.name, color=rm.color or None, position=rm.position)


async def _set_gradient_colour(
    session: aiohttp.ClientSession,
    config: FerryConfig,
    state: MigrationState,
    stoat_role_id: str,
    role: DCERole,
    flat: str,
    gradient: str,
    *,
    phase: str,
) -> None:
    """Send a role's gradient colour, and its flat colour when Stoat refuses the gradient.

    Only a definite refusal (``StoatRefusedError``), or a string that fails Ferry's own copy
    of Stoat's rule, falls back to the flat colour. Any other ``MigrationError`` (network,
    retries, circuit breaker, unreadable reply) propagates to the caller, which records
    ``role_colour_failed`` and sends nothing more, so a transient failure is never reported
    as a refusal. A failure of the flat edit propagates the same way. The warning holds fixed
    wording and the role name, never the reply text (#1247).
    """
    refused = not is_valid_stoat_colour(gradient)
    if not refused:
        try:
            await api_edit_role(
                session,
                config.stoat_url,
                config.token,
                state.stoat_server_id,
                stoat_role_id,
                colour=gradient,
            )
        except StoatRefusedError:
            refused = True
    if not refused:
        state.role_colour_outcomes[role.id] = "gradient"
        return
    await api_edit_role(
        session,
        config.stoat_url,
        config.token,
        state.stoat_server_id,
        stoat_role_id,
        colour=flat,
    )
    # Only after the flat edit landed: the warning says the flat colour was sent, and the
    # report counts this role as coloured. A failed flat edit propagates to the caller's
    # role_colour_failed and leaves no outcome, so the report never counts an uncoloured role.
    state.warnings.append(
        {
            "phase": phase,
            "type": "role_gradient_refused",
            "message": (
                f"Stoat refused the gradient colour for role '{role.name}'. "
                "The flat colour was sent instead."
            ),
        }
    )
    state.role_colour_outcomes[role.id] = "gradient_refused"


async def apply_role_attributes(
    session: aiohttp.ClientSession,
    config: FerryConfig,
    state: MigrationState,
    stoat_role_id: str,
    role: DCERole,
    rm: RoleMeta | None,
    *,
    phase: str,
) -> None:
    """Set ONE role's colour, hoist and icon. Shared by run_roles and repair.

    Colour comes from ``role.color``, or a gradient built from it and the secondary
    and tertiary colours in ``rm`` (#1247); hoist and icon from ``rm`` (Discord
    metadata). Every warning is tagged with ``phase`` so the repair --json
    declined set can see failures that happen during a repair. Rank is not set
    here: the per-role PATCH discards it, and ordering lives in
    ``_apply_role_ordering``.
    """
    if role.color:
        color_str = role.color.lstrip("#")
        try:
            int(color_str, 16)
            gradient = (
                build_role_gradient(f"#{color_str}", rm.secondary_color, rm.tertiary_color)
                if rm is not None
                else None
            )
            if gradient is None:
                await api_edit_role(
                    session,
                    config.stoat_url,
                    config.token,
                    state.stoat_server_id,
                    stoat_role_id,
                    colour=f"#{color_str}",
                )
            else:
                await _set_gradient_colour(
                    session,
                    config,
                    state,
                    stoat_role_id,
                    role,
                    f"#{color_str}",
                    gradient,
                    phase=phase,
                )
        except (ValueError, MigrationError) as exc:
            # The role has no colour from this run, so an outcome a previous, interrupted run
            # recorded for it no longer holds (#1247).
            state.role_colour_outcomes.pop(role.id, None)
            state.warnings.append(
                {
                    "phase": phase,
                    "type": "role_colour_failed",
                    "message": f"Failed to set colour for role '{role.name}': {exc}",
                }
            )
    edit_kwargs: dict[str, Any] = {}
    if rm is not None:
        edit_kwargs["hoist"] = rm.hoist
        if rm.icon_hash:
            icon_id = await _resolve_role_icon(
                session, config, state, role.name, role.id, rm.icon_hash, phase=phase
            )
            if icon_id is not None:
                edit_kwargs["icon"] = icon_id
        elif rm.unicode_emoji:
            state.warnings.append(
                {
                    "phase": phase,
                    "type": "role_icon_skipped",
                    "message": (f"Role '{role.name}' has an emoji icon (not migratable to Stoat)."),
                }
            )
    if not edit_kwargs:
        return
    try:
        await api_edit_role(
            session,
            config.stoat_url,
            config.token,
            state.stoat_server_id,
            stoat_role_id,
            **edit_kwargs,
        )
    except Exception as exc:  # noqa: BLE001
        state.warnings.append(
            {
                "phase": phase,
                "type": "role_attributes_failed",
                "message": (f"Failed to set attributes for role '{role.name}': {exc}"),
            }
        )


async def apply_role_permissions(
    session: aiohttp.ClientSession,
    config: FerryConfig,
    state: MigrationState,
    stoat_role_id: str,
    role_perms: PermissionPair | None,
    label: str,
    *,
    phase: str,
) -> None:
    """Retain the existing one-role payload and revoke dependent proof before writes.

    Server defaults and the migration account's floor retain their separate owners.
    Finalization and map guards remain caller policy. ADR-045 requires a typed
    terminal stop when this existing permission mutation cannot be confirmed.
    """
    if not role_perms or config.dry_run:
        return
    runtime = require_permission_runtime(state, service=config.stoat_url)
    runtime.authorize_role_write(stoat_role_id, role_perms.allow, role_perms.deny)
    runtime.note_write()
    try:
        await api_set_role_permissions(
            session,
            config.stoat_url,
            config.token,
            state.stoat_server_id,
            stoat_role_id,
            allow=role_perms.allow,
            deny=role_perms.deny,
        )
    except asyncio.CancelledError:
        runtime.stop("interrupted", stage="application")
        raise
    except PermissionSafetyError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise runtime.stop("write_uncertain", stage="application") from exc
    runtime.note_write_confirmed()
    require_permission_runtime(state, service=config.stoat_url)


async def _apply_server_default_permissions(
    session: aiohttp.ClientSession,
    config: FerryConfig,
    state: MigrationState,
    permissions: int,
) -> None:
    """Keep the existing server-default choice and revoke its dependent proofs."""
    if config.dry_run:
        return
    runtime = require_permission_runtime(state, service=config.stoat_url)
    runtime.authorize_default_write(permissions)
    runtime.note_write()
    try:
        await api_set_server_default_permissions(
            session,
            config.stoat_url,
            config.token,
            state.stoat_server_id,
            permissions=permissions,
        )
    except asyncio.CancelledError:
        runtime.stop("interrupted", stage="application")
        raise
    except PermissionSafetyError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise runtime.stop("write_uncertain", stage="application") from exc
    runtime.note_write_confirmed()
    require_permission_runtime(state, service=config.stoat_url)


async def _apply_role_ordering(
    session: aiohttp.ClientSession,
    config: FerryConfig,
    state: MigrationState,
    roles: list[DCERole],
    on_event: EventCallback,
) -> None:
    """Apply Discord role hierarchy to the Stoat server in one call.

    Stoat's per-role PATCH accepts ``rank`` and discards it: the upstream
    ``roles_edit`` handler destructures ``DataEditRole`` with a rest pattern that
    does not bind the field. ``edit_role_ranks`` is the only route that sets
    ordering, and it assigns each role a rank equal to its INDEX in the submitted
    list, so index 0 is the top. Discord's ``position`` runs the other way, which
    is why the sort is descending.

    The route rejects any list that does not name every role on the server, so the
    list comes from a read-back rather than from ``role_map``.

    Only roles Ferry knows about move. Every other role keeps its exact index,
    which leaves a ``--server-id`` target's own hierarchy alone and keeps the
    upstream elevation check quiet for roles the caller may not outrank.

    Args:
        session: An active aiohttp ClientSession.
        config: Ferry configuration.
        state: Migration state; ``role_map`` supplies the roles Ferry created.
        roles: The DCE roles this phase handled, carrying Discord ``position``.
        on_event: Event callback for progress reporting.
    """
    # Fewer than two known roles cannot produce a permutation: the single role
    # would be written back into the slot it already occupies. Guarding here
    # rather than after the read-back saves BOTH requests, and both land in the
    # `servers` bucket, which is the tightest in the run at 5 per 10 seconds.
    if len(state.role_map) < 2 or config.dry_run:
        return
    runtime = require_permission_runtime(state, service=config.stoat_url)
    runtime.invalidate_layout()
    try:
        server = await api_fetch_server(
            session, config.stoat_url, config.token, state.stoat_server_id
        )
    except asyncio.CancelledError:
        runtime.stop("interrupted", stage="recheck")
        raise
    except PermissionSafetyError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise runtime.stop("unverified", stage="recheck") from exc
    # Upstream omits `roles` entirely when the map is empty, so this cannot be a
    # plain subscript.
    server_roles: dict[str, Any] = server.get("roles") or {}
    if len(server_roles) < 2:
        return

    # The server's present arrangement. The id breaks a rank tie so the base order
    # is deterministic even if the server holds duplicate ranks.
    current_order = sorted(server_roles, key=lambda rid: (server_roles[rid].get("rank", 0), rid))
    on_server = set(current_order)

    # Ferry-known roles that are actually present, highest Discord position first.
    # Negate the position rather than reversing: `reverse=True` would flip the id
    # tie-break to descending too, which is what structure.py's truncation sort does
    # and what the attributes pass does not.
    known = [
        (r.position, r.id, state.role_map[r.id])
        for r in roles
        if r.id in state.role_map and state.role_map[r.id] in on_server
    ]
    known.sort(key=lambda item: (-item[0], item[1]))
    ordered_known = [stoat_id for _, _, stoat_id in known]
    if not ordered_known:
        return

    known_ids = set(ordered_known)
    slots = [i for i, rid in enumerate(current_order) if rid in known_ids]
    new_order = list(current_order)
    # strict=True on purpose: both lists derive from `known_ids`, so a length
    # mismatch is a logic error here. Raising beats sending a truncated list that
    # the server rejects with an InvalidOperation naming nothing useful.
    for slot, stoat_id in zip(slots, ordered_known, strict=True):
        new_order[slot] = stoat_id

    if new_order == current_order:
        # The server already holds this order. Measured, not assumed: a single
        # known role always permutes to itself, and an --incremental re-run over
        # an unchanged export reproduces the order it applied last time. Sending
        # it again spends a request in the tightest bucket to change nothing.
        return

    runtime.authorize_role_order(tuple(new_order))
    runtime.note_write()
    try:
        await api_edit_role_ranks(
            session, config.stoat_url, config.token, state.stoat_server_id, new_order
        )
    except asyncio.CancelledError:
        runtime.stop("interrupted", stage="application")
        raise
    except PermissionSafetyError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise runtime.stop("write_uncertain", stage="application") from exc
    runtime.note_write_confirmed()
    require_permission_runtime(state, service=config.stoat_url)

    on_event(
        MigrationEvent(
            phase="roles",
            status="progress",
            message=f"Applied role ordering to {len(new_order)} roles",
        )
    )


def _collect_roles_to_order(
    config: FerryConfig,
    exports: list[DCEExport],
) -> tuple[list[DCERole], set[str], DiscordMetadata | None]:
    """Collect the roles to create and order, unioned with live discord_metadata.

    A pure extraction of the collection-and-union block of ``run_roles``: it makes
    no API call and mutates no state. The cap-truncation that used to follow this
    block stays in ``run_roles`` (create-path bookkeeping), re-guarded by the
    returned ``discord_metadata``. ``run_role_backfill`` shares this exact list so
    it orders by what the migration built. #388.

    Returns ``(roles, export_role_ids, discord_metadata)``. ``export_role_ids`` is
    the provenance set ``run_roles`` uses to credit recovered structural roles.
    """
    # Determine the @everyone role ID (same as guild ID) to skip it.
    guild_id = exports[0].guild.id if exports else ""

    # Collect unique roles by ID across all exports and messages.
    seen_ids: set[str] = set()
    unique_roles: list[DCERole] = []
    for export in exports:
        msg_iter = (
            stream_messages(export.json_path)
            if export.json_path is not None
            else iter(export.messages)
        )
        for msg in msg_iter:
            for role in msg.author.roles:
                if role.id not in seen_ids:
                    seen_ids.add(role.id)
                    unique_roles.append(role)

    # Filter out the @everyone role.
    roles_to_create = [r for r in unique_roles if r.id != guild_id]

    # Classify provenance before the live-role union: any role created this run
    # whose id is NOT in this set came from live-only discovery (a "structural"
    # role absent from the export because no member posted it).
    export_role_ids = {r.id for r in unique_roles}

    # Live role discovery: union the export-derived roles with the full live role
    # list (already captured in discord_metadata.role_metadata, which enumerates
    # every non-managed, non-@everyone role). Live wins on name/color/position.
    discord_metadata = load_bound_discord_metadata(config, exports)
    if discord_metadata is not None:
        # Exported authors carry every role they hold, so a bot's or a booster's message
        # brings a role that Discord manages. Stoat never receives those.
        source = discord_metadata.permission_source
        managed = {role.id for role in source.roles if role.managed} if source else set()
        merged_roles: dict[str, DCERole] = {r.id: r for r in roles_to_create if r.id not in managed}
        for role_id, live_rm in discord_metadata.role_metadata.items():
            merged_roles[role_id] = _role_from_metadata(role_id, live_rm)
        roles_to_create = list(merged_roles.values())

    return roles_to_create, export_role_ids, discord_metadata


async def run_role_backfill(
    config: FerryConfig,
    state: MigrationState,
    exports: list[DCEExport],
    on_event: EventCallback,
) -> None:
    """Re-apply Discord role ordering to a server migrated before #380.

    Orders by the same roles list ``run_roles`` builds, via
    ``_collect_roles_to_order``, then reuses ``_apply_role_ordering``. It creates
    nothing and touches no role attribute. ``_apply_role_ordering`` already
    returns early when the order is correct or fewer than two known roles are
    present. A missing or mismatched bound plan, permission-write failure or
    uncertain result propagates as a typed terminal stop, never a warning-only
    completion. This function adds no rank policy or separate writer. #388.
    """
    roles, _export_role_ids, _discord_metadata = _collect_roles_to_order(config, exports)
    if config.dry_run:
        # Report the existing backfill intent without reading or writing target
        # ranks. The shared ordering owner also guards dry-run callers.
        on_event(
            MigrationEvent(
                phase="roles",
                status="progress",
                message=f"[DRY RUN] Would re-apply role ordering to {len(roles)} roles",
            )
        )
        return
    require_permission_runtime(state, service=config.stoat_url)
    async with get_session(config) as session:
        await _apply_role_ordering(session, config, state, roles, on_event)


async def run_roles(
    config: FerryConfig,
    state: MigrationState,
    exports: list[DCEExport],
    on_event: EventCallback,
) -> None:
    """Phase 4 — Create server roles and map Discord role IDs to Stoat role IDs.

    Args:
        config: Ferry configuration.
        state: Migration state; ``role_map`` will be populated.
        exports: Parsed DCE exports; roles are extracted from message authors.
        on_event: Event callback for progress reporting.

    Raises:
        MigrationError: If any API call fails unrecoverably.
    """
    # Collect the roles to create and order. The helper is a pure collection and
    # union: it makes no API call and mutates no state. See _collect_roles_to_order.
    roles_to_create, export_role_ids, discord_metadata = _collect_roles_to_order(config, exports)

    # Role cap, scoped to the union path exactly as before. The guard must stay:
    # api_fetch_root is a request the export-only path never makes.
    if discord_metadata is not None:
        # Role cap: read the live server_roles limit (best-effort; 200 fallback).
        # The union can exceed Stoat's cap, so pre-flight truncate by lowest
        # (position, id) and keep the top-N. Scoped to the union path only.
        async with get_session(config) as _root_session:
            root = await api_fetch_root(_root_session, config.stoat_url)
        role_limit = (
            root.get("features", {}).get("limits", {}).get("global", {}).get("server_roles", 200)
        )
        # Order the union position-desc so that (a) pre-flight truncation keeps the
        # highest-priority roles and (b) the per-instance TooManyRoles backstop, if
        # it fires, drops the least-important roles first. Scoped to the union path;
        # the export-only create order is left byte-for-byte unchanged.
        roles_to_create.sort(key=lambda r: (r.position, r.id), reverse=True)
        if len(roles_to_create) > role_limit:
            dropped = len(roles_to_create) - role_limit
            roles_to_create = roles_to_create[:role_limit]
            state.warnings.append(
                {
                    "phase": "roles",
                    "type": "role_limit_exceeded",
                    "message": (
                        f"Server role limit ({role_limit}) exceeded; "
                        f"skipped {dropped} lowest-priority role(s)."
                    ),
                }
            )

    # Incremental: capture which roles already exist BEFORE the creation loop
    # populates role_map, so the create/attributes/perms passes can skip them.
    pre_existing_role_ids = set(state.role_map)

    if config.dry_run:
        for role in roles_to_create:
            state.role_map[role.id] = f"dry-role-{role.id}"
        on_event(
            MigrationEvent(
                phase="roles",
                status="completed",
                message=f"[DRY RUN] Mapped {len(roles_to_create)} roles",
            )
        )
        return

    runtime = require_permission_runtime(state, service=config.stoat_url)
    async with get_session(config) as session:
        for idx, role in enumerate(roles_to_create, start=1):
            if role.id in pre_existing_role_ids:
                continue
            try:
                runtime.note_write()
                result = await api_create_role(
                    session,
                    config.stoat_url,
                    config.token,
                    state.stoat_server_id,
                    truncate_name(role.name),
                )
            except MigrationError as exc:
                if "TooManyRoles" in str(exc) or "too many" in str(exc).lower():
                    state.warnings.append(
                        {
                            "phase": "roles",
                            "type": "role_limit_exceeded",
                            "message": (
                                f"Stoat role limit reached at '{role.name}'; "
                                "remaining roles skipped."
                            ),
                        }
                    )
                    break
                raise
            stoat_role_id: str = result["id"]
            runtime.note_write_confirmed()
            state.role_map[role.id] = stoat_role_id
            # Beside the id write, and from the RESPONSE, matching the channel
            # site. The fallback repeats truncate_name because that is the value
            # actually sent: recording role.name would report a rename for every
            # role whose Discord name exceeds the cap.
            state.created_role_names[role.id] = result.get("name") or truncate_name(role.name)
            save_state(state, config.output_dir)
            runtime.bind_role(role.id, stoat_role_id)

            # Credit recovered structural roles: created THIS run (the
            # pre_existing_role_ids guard above already excludes prior-run roles)
            # and absent from the export-derived set, i.e. live-only discovery.
            if role.id not in export_role_ids:
                state.native_fidelity_counts["structural_roles"] = (
                    state.native_fidelity_counts.get("structural_roles", 0) + 1
                )

            on_event(
                MigrationEvent(
                    phase="roles",
                    status="progress",
                    message=f"Created role '{role.name}'",
                    current=idx,
                    total=len(roles_to_create),
                )
            )

    # Second pass: set role attributes (colour, hoist, icon). Colour is a separate
    # api_edit_role call so a parse failure does not block hoist/icon. Rank is NOT
    # set here: the upstream roles_edit handler drops DataEditRole.rank through a
    # rest pattern, so it was accepted with a 200 and never persisted. Ordering
    # lives in _apply_role_ordering.
    discord_metadata = load_bound_discord_metadata(config, exports)
    role_meta = discord_metadata.role_metadata if discord_metadata else {}
    # The sort no longer decides anything the server sees, but deterministic iteration
    # keeps this pass's request order stable across runs.
    attribute_roles = sorted(roles_to_create, key=lambda r: (r.position, r.id))
    async with get_session(config) as session:
        for role in attribute_roles:
            # S3: gate on roles_finalized (not pre_existing) so resume finalizes created-but-
            # unfinished roles; --incremental skips prior-completed (finalized) roles.
            if role.id in state.roles_finalized:
                continue
            attribute_role_id = state.role_map.get(role.id)
            if not attribute_role_id:
                continue
            await apply_role_attributes(
                session,
                config,
                state,
                attribute_role_id,
                role,
                role_meta.get(role.id),
                phase="roles",
            )
    if discord_metadata is None:
        on_event(
            MigrationEvent(
                phase="roles",
                status="warning",
                message="Role hoist not migrated (no Discord metadata; discord_token required).",
            )
        )
        state.warnings.append(
            {
                "phase": "roles",
                "type": "hoist_skipped",
                "message": "Role hoist skipped: Discord metadata unavailable.",
            }
        )
        state.warnings.append(
            {
                "phase": "roles",
                "type": "role_icon_skipped",
                "message": "Role icons skipped: Discord metadata unavailable.",
            }
        )

    # Third pass: apply translated permissions from Discord metadata (reuse the load).
    if discord_metadata and not config.dry_run:
        async with get_session(config) as session:
            for role in roles_to_create:
                # S3: gate on roles_finalized (not pre_existing) — see attributes pass above.
                if role.id in state.roles_finalized:
                    continue
                stoat_role_id_or_none = state.role_map.get(role.id)
                if not stoat_role_id_or_none:
                    continue
                stoat_role_id = stoat_role_id_or_none
                await apply_role_permissions(
                    session,
                    config,
                    state,
                    stoat_role_id,
                    discord_metadata.role_permissions.get(role.id),
                    role.name,
                    phase="roles",
                )

            # Apply @everyone server default permissions exactly as the source
            # had them, including 0: skipping 0 left Stoat's stock default (#1174).
            # The migration floor is not merged here (#957).
            await _apply_server_default_permissions(
                session, config, state, discord_metadata.server_default_permissions
            )

    # Ordering is the last thing the phase does: the ranks route rejects any list
    # that does not name every role on the server, so it cannot run until every
    # create has landed. It opens its own session on purpose. The permissions pass
    # above is nested inside `if discord_metadata and not config.dry_run`, so
    # reusing that block would skip ordering on every run without a discord_token.
    # Dry run never reaches here: run_roles returns right after the create loop.
    async with get_session(config) as session:
        await _apply_role_ordering(session, config, state, roles_to_create, on_event)

    # S3: mark every mapped role finalized (regardless of whether the metadata-gated perms pass
    # ran) so --incremental skips re-editing; a crash before here leaves them un-finalized and
    # resume re-runs attrs+perms idempotently. Unmapped roles (e.g. after a TooManyRoles break)
    # are excluded by the `in state.role_map` filter.
    state.roles_finalized.update(r.id for r in roles_to_create if r.id in state.role_map)
    save_state(state, config.output_dir)

    on_event(
        MigrationEvent(
            phase="roles",
            status="progress",
            message=f"Created {len(roles_to_create)} roles",
        )
    )


async def run_categories(
    config: FerryConfig,
    state: MigrationState,
    exports: list[DCEExport],
    on_event: EventCallback,
) -> None:
    """Phase 5 — Create server categories and map Discord category IDs to Stoat category IDs.

    Args:
        config: Ferry configuration.
        state: Migration state; ``category_map`` will be populated.
        exports: Parsed DCE exports; category metadata is read from channel info.
        on_event: Event callback for progress reporting.

    Raises:
        MigrationError: If any API call fails unrecoverably.
    """
    # Collect unique categories (id -> name), skipping entries with empty IDs.
    seen_cat_ids: set[str] = set()
    unique_categories: list[tuple[str, str]] = []  # (discord_cat_id, category_name)
    for export in exports:
        # DiscordChatExporter uses categoryId for a thread's parent channel.
        # It is not a server category and must never enter the Stoat category map.
        if export.is_thread:
            continue
        cat_id = export.channel.category_id
        cat_name = export.channel.category
        if cat_id and cat_id not in seen_cat_ids:
            seen_cat_ids.add(cat_id)
            unique_categories.append((cat_id, cat_name))

    # Snapshot already-mapped categories BEFORE mutation so incremental re-runs
    # reuse carried Stoat IDs and can detect whether anything is genuinely new.
    pre_existing_category_ids = set(state.category_map)

    if config.dry_run:
        for discord_cat_id, _cat_name in unique_categories:
            state.category_map[discord_cat_id] = f"dry-cat-{discord_cat_id}"
        on_event(
            MigrationEvent(
                phase="categories",
                status="completed",
                message=f"[DRY RUN] Mapped {len(unique_categories)} categories",
            )
        )
        return

    async with get_session(config) as session:
        stoat_categories: list[dict[str, Any]] = []
        for idx, (discord_cat_id, cat_name) in enumerate(unique_categories, start=1):
            stoat_cat_id = state.category_map.get(discord_cat_id) or _generate_category_id()
            state.category_map[discord_cat_id] = stoat_cat_id
            state.category_names[discord_cat_id] = cat_name
            stoat_categories.append(
                {
                    "id": stoat_cat_id,
                    "title": truncate_name(cat_name),
                    "channels": [],
                }
            )

            on_event(
                MigrationEvent(
                    phase="categories",
                    status="progress",
                    message=f"Created category '{cat_name}'",
                    current=idx,
                    total=len(unique_categories),
                )
            )

        # Suppress this transient upsert when no category is genuinely new: it
        # would set empty channels arrays and orphan carried channels until the
        # CHANNELS phase re-PATCHes. run_channels owns the authoritative upsert.
        # Batch 7 S2: ALSO suppress in incremental mode — even a genuinely-new category
        # here would full-replace away carried-only categories (built from this run's
        # partial export). run_channels enumerates the FULL category_map, so it is the
        # single authoritative (non-destructive) upsert in incremental runs.
        any_new_category = any(cid not in pre_existing_category_ids for cid, _ in unique_categories)
        if stoat_categories and any_new_category and not config.incremental:
            await api_upsert_categories(
                session,
                config.stoat_url,
                config.token,
                state.stoat_server_id,
                stoat_categories,
            )

    on_event(
        MigrationEvent(
            phase="categories",
            status="progress",
            message=f"Created {len(unique_categories)} categories",
        )
    )


def _ordered_permission_writes(
    current: TargetChannel, proposal: ChannelPermissionPlan
) -> list[tuple[str | None, PermissionCell]]:
    """Order one channel's writes so no moment is more open than before or after.

    The first pass keeps only what the old and new cells both allow and adds every
    new deny. The second pass writes the final cells, which can then only open
    access. Writing one final cell at a time could show a private channel that
    already holds messages, for example when a deny moves from the default to a role.
    """
    assert current.default is not None and proposal.default is not None
    before: dict[str | None, PermissionCell] = {None: current.default, **dict(current.roles or ())}
    after: list[tuple[str | None, PermissionCell]] = [(None, proposal.default), *proposal.roles]
    tighten: list[tuple[str | None, PermissionCell]] = []
    widen: list[tuple[str | None, PermissionCell]] = []
    for role_id, new in after:
        old = before.get(role_id, PermissionCell(0, 0))
        narrow = PermissionCell(old.allow & new.allow, old.deny | new.deny)
        if narrow != old:
            tighten.append((role_id, narrow))
        if new != narrow:
            widen.append((role_id, new))
    return tighten + widen


async def apply_channel_permissions(
    session: aiohttp.ClientSession,
    config: FerryConfig,
    state: MigrationState,
    stoat_channel_id: str,
    ch_meta: ChannelMeta | None,
    label: str,
    *,
    phase: str,
    new_channel: bool = False,
) -> None:
    """Apply the bound calculated plan, then establish authority from fresh readback.

    The public arguments remain compatible with existing structure/repair callers.
    Translated legacy metadata never supplies target payloads here. The compiler
    consumes validated raw source facts, where administrator overwrite bits grant
    nothing. Calculated target cells and preserved native grants are not source
    overwrites and must never pass through inflated-source cleanup.

    Only a caller that created the channel just now may pass ``new_channel``. An
    empty channel has nothing to expose, so it takes one write per cell. Any other
    channel may hold messages and takes the ordered writes, up to two per cell.
    """
    if config.dry_run:
        return
    runtime = require_permission_runtime(state)
    runtime.channel_plan(stoat_channel_id)
    runtime.invalidate_channel(stoat_channel_id)
    stage: PermissionStage = "application"
    try:
        observed = await read_permission_context(session, config, state, (stoat_channel_id,))
        proposal = runtime.application_plan(stoat_channel_id, observed)
        if proposal is None:
            runtime.verify(stoat_channel_id, observed, stage="application")
            return
        assert proposal.default is not None
        cells: list[tuple[str | None, PermissionCell]]
        if new_channel:
            cells = [(None, proposal.default), *proposal.roles]
        else:
            current = next(c for c in observed.layout.channels if c.id == stoat_channel_id)
            cells = _ordered_permission_writes(current, proposal)
        if any(mask >= 1 << 64 for _, cell in cells for mask in (cell.allow, cell.deny)):
            raise runtime.stop("unsupported", stage="application")
        # PUT uses Override's u64 fields; GET uses OverrideField's signed i64 cells.
        for role_id, cell in cells:
            runtime.note_write()
            if role_id is None:
                await api_set_channel_default_permissions(
                    session,
                    config.stoat_url,
                    config.token,
                    stoat_channel_id,
                    allow=cell.allow,
                    deny=cell.deny,
                )
            else:
                await api_set_channel_role_permissions(
                    session,
                    config.stoat_url,
                    config.token,
                    stoat_channel_id,
                    role_id,
                    allow=cell.allow,
                    deny=cell.deny,
                )
            runtime.note_write_confirmed()
            await asyncio.sleep(config.upload_delay)
        stage = "recheck"
        await verify_permission_channel(session, config, state, stoat_channel_id)
    except asyncio.CancelledError:
        runtime.stop("interrupted", stage=stage)
        raise
    except PermissionSafetyError:
        raise
    except Exception as exc:  # noqa: BLE001
        # The existing transport does not expose a typed rejection receipt. A
        # dispatched request can have taken effect even if its reply was lost.
        raise runtime.stop(
            "unverified" if stage == "recheck" else "write_uncertain", stage=stage
        ) from exc


_FORUM_TITLE_MAX = 32  # Stoat's category title cap, the length truncate_name applies


def _forum_category_titles(
    forum_categories: dict[str, str],
    forum_key_owner: dict[str, str],
    category_names: dict[str, str],
    category_map: dict[str, str],
) -> dict[str, str]:
    """Display name for each forum category this run touches (#1640).

    A carried key keeps the name it was saved with, so a later run never renames it.
    A new plain key keeps the forum's name, as before. A new suffixed key (a second
    forum of the same name) gets "<name> (2)", "(3)" in forum-id order, unique among
    the saved category names and this run's names, with the name trimmed so the
    suffix survives the 32-character cap.
    """
    taken = {truncate_name(title) for title in category_names.values()}
    titles: dict[str, str] = {}
    suffixed: list[str] = []
    for key, name in forum_categories.items():
        if category_map.get(key):
            titles[key] = category_names.get(key, name)
        elif key == f"forum-{name}":
            titles[key] = name
            taken.add(truncate_name(name))
        else:
            suffixed.append(key)
    for key in sorted(
        suffixed,
        key=lambda k: (len(forum_key_owner.get(k, "")), forum_key_owner.get(k, ""), k),
    ):
        name = forum_categories[key]
        number = 2
        while True:
            suffix = f" ({number})"
            candidate = truncate_name(name, _FORUM_TITLE_MAX - len(suffix)) + suffix
            if truncate_name(candidate) not in taken:
                break
            number += 1
        titles[key] = candidate
        taken.add(truncate_name(candidate))
    return {key: titles[key] for key in forum_categories}


# Discord's SUPPRESS_JOIN_NOTIFICATIONS system channel flag, `1 << 0` (discord-api-docs
# developers/resources/guild.mdx, commit 62ab2d5). When it is set, Discord posts no join notice.
_SUPPRESS_JOIN_NOTIFICATIONS = 1 << 0


def _decide_join_notice(
    config: FerryConfig, state: MigrationState, discord_metadata: DiscordMetadata | None
) -> JoinNoticeCode | None:
    """Decide the join-notice outcome that needs no Stoat request (#1249).

    Returns the outcome code for the first rule that applies, in this order: no Discord token,
    no usable Discord metadata, no recorded system channel, no system channel on Discord, join
    notices suppressed on Discord, system channel not migrated, then a dry run (``would_set``).
    Returns None when the system channel is mapped and a real run has to read the Stoat server.
    Nothing here reads or sends anything.
    """
    if not config.discord_token:
        return "no_discord_token"
    if discord_metadata is None:
        return "no_discord_metadata"
    system_channel_id = discord_metadata.system_channel_id
    if system_channel_id is None:
        return "not_recorded"
    if not system_channel_id:
        return "none_on_discord"
    if discord_metadata.system_channel_flags & _SUPPRESS_JOIN_NOTIFICATIONS:
        return "suppressed_on_discord"
    if system_channel_id not in state.channel_map:
        return "channel_not_migrated"
    if config.dry_run:
        return "would_set"
    return None


async def _write_join_notice(
    config: FerryConfig,
    state: MigrationState,
    session: aiohttp.ClientSession,
    stoat_channel_id: str,
) -> JoinNoticeCode:
    """Read the Stoat server, then set its join channel unless it already has one (#1249).

    Returns ``set`` when the server already names ``stoat_channel_id`` or the edit went through,
    ``kept_existing`` when it names another channel, and ``edit_failed`` when the read or the
    edit raised ``MigrationError`` or ``TimeoutError`` (a plain ``TimeoutError`` escapes the
    request helper's retry loop) or the read was not a JSON object. Stoat's error text is not
    kept.
    """
    try:
        fetched = await api_fetch_server(
            session, config.stoat_url, config.token, state.stoat_server_id
        )
        # _api_request can return other JSON shapes despite its dict annotation.
        server: object = fetched
        if not isinstance(server, dict):
            return "edit_failed"
        notices: object = server.get("system_messages")
        current: dict[str, Any] = notices if isinstance(notices, dict) else {}
        user_joined = current.get("user_joined")
        if user_joined == stoat_channel_id:
            return "set"
        if user_joined not in (None, ""):
            return "kept_existing"
        # PATCH replaces the whole object, so send the other three back as the server has
        # them. An absent key stays absent: it is never sent as null.
        body: dict[str, str] = {"user_joined": stoat_channel_id}
        for key in ("user_left", "user_kicked", "user_banned"):
            value = current.get(key)
            if isinstance(value, str) and value:
                body[key] = value
        await api_edit_server(
            session, config.stoat_url, config.token, state.stoat_server_id, system_messages=body
        )
    except (MigrationError, TimeoutError):
        return "edit_failed"
    return "set"


def _record_join_notice(
    state: MigrationState, code: JoinNoticeCode, on_event: EventCallback
) -> None:
    """Save the outcome, report it in its fixed wording, and warn once when the edit failed."""
    state.join_notice_outcome = code
    failed = code == "edit_failed"
    on_event(
        MigrationEvent(
            phase="channels",
            status="warning" if failed else "progress",
            message=JOIN_NOTICE_WORDING[code],
        )
    )
    if failed:
        state.warnings.append(
            {
                "phase": "channels",
                "type": "join_notice",
                "message": JOIN_NOTICE_WORDING[code],
            }
        )


async def _apply_join_notice(
    config: FerryConfig,
    state: MigrationState,
    session: aiohttp.ClientSession | None,
    discord_metadata: DiscordMetadata | None,
    on_event: EventCallback,
) -> None:
    """Decide and record the join-notice outcome, sending at most one server edit (#1249).

    ``session`` is None only in a dry run, which never reaches the Stoat request.
    """
    code = _decide_join_notice(config, state, discord_metadata)
    if code is None:
        # Only a real run gets here, and it has a session and a mapped system channel.
        assert session is not None
        assert discord_metadata is not None
        assert discord_metadata.system_channel_id
        code = await _write_join_notice(
            config, state, session, state.channel_map[discord_metadata.system_channel_id]
        )
    _record_join_notice(state, code, on_event)


async def run_channels(
    config: FerryConfig,
    state: MigrationState,
    exports: list[DCEExport],
    on_event: EventCallback,
) -> None:
    """Phase 6 — Create channels, handle thread flattening, and assign channels to categories.

    Args:
        config: Ferry configuration.
        state: Migration state; ``channel_map`` will be populated.
        exports: Parsed DCE exports; channel metadata drives creation.
        on_event: Event callback for progress reporting.

    Raises:
        MigrationError: If any API call fails unrecoverably.
    """
    discord_metadata = load_bound_discord_metadata(config, exports)
    forum_ids = forum_parent_ids(discord_metadata)
    # One table per phase, so every forum gets the same key at every site (#1640).
    forum_table = forum_key_table(discord_metadata, state, exports)

    # Snapshot already-mapped channels BEFORE the dedup scan so incremental
    # re-runs reuse carried Stoat IDs (no re-create) and the truncation budget
    # can exclude carried channels.
    pre_existing_channel_ids = set(state.channel_map)

    # Deduplicate exports by channel ID and skip category channels (type 4).
    seen_channel_ids: set[str] = set()
    # Keep public-thread proof beside its child identity until create confirms.
    channels_to_create: list[tuple[DCEChannel, str | None, str, str, bool, str | None, bool]] = []
    existing_names: set[str] = set()
    # Forum categories: forum_cat_key -> forum display name (created lazily).
    forum_categories: dict[str, str] = {}
    # forum_cat_key -> id of the first real forum that posted under it this run.
    forum_key_owner: dict[str, str] = {}

    for export in exports:
        channel: DCEChannel = export.channel

        # Skip category channels — handled in Phase 5.
        if channel.type == 4:
            continue

        # Skip thread/forum exports when skip_threads is enabled.
        if config.skip_threads and export.is_thread:
            continue

        # In merge/archive mode, threads are NOT created as channels.
        if export.is_thread and config.thread_strategy in ("merge", "archive"):
            continue

        # Skip already-seen channel IDs (deduplicate).
        if channel.id in seen_channel_ids:
            continue
        seen_channel_ids.add(channel.id)

        # Map Discord channel type to Stoat type string.
        stoat_type: str | None = _stoat_channel_type(channel.type)

        # Build channel name; prefix with parent name for threads.
        ch_name = channel.name
        if export.is_thread and export.parent_channel_name:
            if config.thread_strategy == "flatten":
                # Add tree branch prefix for visual thread hierarchy.
                ch_name = f"\u251c\u2500 {ch_name}"
            else:
                ch_name = f"{export.parent_channel_name}-{ch_name}"

        unique_name = make_unique_channel_name(ch_name, existing_names)

        # For forum/media channel threads (type 15/16), use a dedicated forum
        # category keyed by parent name instead of the original Discord category.
        effective_cat_id = channel.category_id
        forum_cat_key = forum_group_key(export, forum_ids, forum_table, state.channel_categories)
        if forum_cat_key is not None:
            if forum_cat_key not in forum_categories:
                forum_categories[forum_cat_key] = export.parent_channel_name
            if channel.category_id in forum_ids:
                forum_key_owner.setdefault(forum_cat_key, channel.category_id)
            effective_cat_id = forum_cat_key

        approved_parent_id: str | None = None
        parent_nsfw = False
        if channel.type in {10, 11} and discord_metadata and discord_metadata.permission_source:
            source_channels = {
                item.id: item for item in discord_metadata.permission_source.channels
            }
            source_child = source_channels.get(channel.id)
            if source_child is not None and source_child.parent_id is not None:
                source_parent = source_channels.get(source_child.parent_id)
                if source_parent is not None and source_parent.nsfw is not None:
                    approved_parent_id = source_child.parent_id
                    parent_nsfw = source_parent.nsfw

        channels_to_create.append(
            (
                channel,
                stoat_type,
                unique_name,
                effective_cat_id,
                export.is_thread,
                approved_parent_id,
                parent_nsfw,
            )
        )

    # Display names are fixed here so the category, its index channel and the title
    # in the category PATCH all read the same name (#1640).
    forum_categories = _forum_category_titles(
        forum_categories, forum_key_owner, state.category_names, state.category_map
    )

    # Reserve channel slots for forum index channels (one per forum category).
    index_channel_slots = len(forum_categories) if forum_categories else 0

    # Incremental: carried channels (already in channel_map) are never re-created
    # and never dropped. Only NEW channels are subject to the truncation budget.
    carried_candidates = [t for t in channels_to_create if t[0].id in pre_existing_channel_ids]
    new_candidates = [t for t in channels_to_create if t[0].id not in pre_existing_channel_ids]
    new_budget = max(0, config.max_channels - index_channel_slots - len(carried_candidates))

    if len(new_candidates) > new_budget:
        overflow = len(new_candidates) - new_budget
        # Sort: main channels first (False < True), then threads by message_count
        # descending so higher-traffic threads survive truncation.
        export_by_ch = {exp.channel.id: exp for exp in exports}
        new_candidates.sort(
            key=lambda t: (
                t[4],  # is_thread: False (main) before True (thread)
                -(export_by_ch[t[0].id].message_count if t[0].id in export_by_ch else 0),
            )
        )
        dropped = new_candidates[new_budget:]
        new_candidates = new_candidates[:new_budget]
        dropped_names = [entry[2] for entry in dropped]
        on_event(
            MigrationEvent(
                phase="channels",
                status="warning",
                message=(
                    f"Total channels ({len(carried_candidates) + new_budget + overflow}) "
                    f"exceeds Stoat limit of {config.max_channels}. "
                    f"Dropped {overflow} channel(s): "
                    f"{', '.join(dropped_names[:10])}"
                    f"{'...' if len(dropped_names) > 10 else ''}"
                ),
            )
        )
        state.warnings.append(
            {
                "phase": "channels",
                "type": "channel_limit",
                "message": (
                    f"Dropped {overflow} channel(s) exceeding {config.max_channels} limit: "
                    f"{', '.join(dropped_names)}"
                ),
            }
        )

    channels_to_create = carried_candidates + new_candidates

    # Create forum-derived categories (before dry_run check so they get mapped).
    if forum_categories and not config.dry_run:
        for forum_key, forum_name in forum_categories.items():
            # Incremental: reuse the carried Stoat category id (no new id) so the
            # forum category and its channels are not orphaned on re-run.
            is_new_key = not state.category_map.get(forum_key)
            stoat_forum_id = state.category_map.get(forum_key) or _generate_category_id()
            state.category_map[forum_key] = stoat_forum_id
            if is_new_key:
                state.category_names[forum_key] = forum_name
                state.forum_category_names[forum_key] = forum_name  # S15: for REPORT rebuild
            owner_id = forum_key_owner.get(forum_key)
            if is_new_key and owner_id is not None:
                # Same step as the category_map write, before any channel is filed, so a
                # crash cannot leave a plain key whose owner nobody recorded (#1640).
                state.forum_key_forums[forum_key] = [owner_id]
            on_event(
                MigrationEvent(
                    phase="channels",
                    status="progress",
                    message=f"Created forum category '{forum_name}'",
                )
            )
    elif forum_categories and config.dry_run:
        for forum_key, forum_name in forum_categories.items():
            if not state.category_map.get(forum_key):
                state.forum_category_names[forum_key] = forum_name  # S15: for REPORT rebuild
            state.category_map[forum_key] = f"dry-cat-{forum_key}"

    if config.dry_run:
        for (
            channel,
            _stoat_type,
            _unique_name,
            _discord_cat_id,
            _is_thread,
            _parent,
            _nsfw,
        ) in channels_to_create:
            state.channel_map[channel.id] = f"dry-ch-{channel.id}"
        # No session in a dry run: the decision stops at would_set, before any Stoat request.
        await _apply_join_notice(config, state, None, discord_metadata, on_event)
        on_event(
            MigrationEvent(
                phase="channels",
                status="completed",
                message=f"[DRY RUN] Mapped {len(channels_to_create)} channels",
            )
        )
        return

    runtime = require_permission_runtime(state, service=config.stoat_url)
    # stoat_category_id -> list of stoat_channel_ids (built during creation).
    category_channels: dict[str, list[str]] = {}
    # Build an export lookup so we can retrieve message_count for forum posts.
    export_by_channel: dict[str, DCEExport] = {exp.channel.id: exp for exp in exports}
    # forum_cat_key -> list of (stoat_channel_id, unique_name, message_count)
    forum_channel_info: dict[str, list[tuple[str, str, int]]] = {}

    async with get_session(config) as session:
        for idx, (
            channel,
            stoat_type,
            unique_name,
            discord_cat_id,
            _is_thread,
            approved_parent_id,
            parent_nsfw,
        ) in enumerate(channels_to_create, start=1):
            ch: DCEChannel = channel
            description = ch.topic[:1024] if ch.topic else None

            ch_meta = discord_metadata.channel_metadata.get(ch.id) if discord_metadata else None
            nsfw = (
                parent_nsfw
                if approved_parent_id is not None
                else ch_meta.nsfw
                if ch_meta
                else False
            )

            stoat_channel_id: str
            if approved_parent_id is not None:
                recorded_parent = state.thread_parent_ids.get(ch.id)
                if recorded_parent is None:
                    state.thread_parent_ids[ch.id] = approved_parent_id
                    save_state(state, config.output_dir)
                elif recorded_parent != approved_parent_id:
                    raise runtime.stop("unverified", stage="application")
            if ch.id in pre_existing_channel_ids:
                # Incremental: reuse the carried Stoat channel id — no create, no
                # permission overrides, no slowmode/voice attrs (all applied on
                # the original run).
                stoat_channel_id = state.channel_map[ch.id]
                await verify_permission_channel(session, config, state, stoat_channel_id)
                created_as_voice = False
            else:
                created_as_voice = stoat_type == "Voice"
                try:
                    runtime.note_write()
                    result = await api_create_channel(
                        session,
                        config.stoat_url,
                        config.token,
                        state.stoat_server_id,
                        name=unique_name,
                        channel_type=stoat_type,
                        description=description,
                        nsfw=nsfw,
                        user_limit=(
                            ch_meta.user_limit
                            if stoat_type == "Voice" and ch_meta is not None
                            else None
                        ),
                    )
                    stoat_channel_id = result["_id"]
                except MigrationError as exc:
                    if stoat_type == "Voice":
                        created_as_voice = False
                        # Voice creation depends on the target instance. Retry a failure as text.
                        state.warnings.append(
                            {
                                "phase": "channels",
                                "type": "voice_channel_bug",
                                "message": (
                                    f"Voice channel '{unique_name}' failed, retrying as text: {exc}"
                                ),
                            }
                        )
                        on_event(
                            MigrationEvent(
                                phase="channels",
                                status="warning",
                                message=f"Voice channel '{unique_name}' failed, retrying as text",
                            )
                        )
                        runtime.note_write()
                        result = await api_create_channel(
                            session,
                            config.stoat_url,
                            config.token,
                            state.stoat_server_id,
                            name=unique_name,
                            channel_type="Text",
                            description=description,
                            nsfw=nsfw,
                        )
                        stoat_channel_id = result["_id"]
                    else:
                        raise

                state.channel_map[ch.id] = stoat_channel_id
                runtime.note_write_confirmed()
                # Beside the id write, and OUTSIDE the try, deliberately. The
                # voice-to-text retry above reassigns `result` inside its except
                # block, so `result` here is whichever attempt succeeded. A name
                # recorded next to the first `result["_id"]` read would never run
                # on the retry path, because the exception jumps past it, and
                # every voice channel would end up with no recorded name.
                #
                # From the RESPONSE rather than from unique_name: this records
                # what the server stored, so any normalisation upstream cannot
                # show up later as a rename nobody made. The fallback covers a
                # response that omits the key.
                #
                # `or` rather than `.get("name", unique_name)`, and a review
                # proposed the swap. Measured across the four response shapes:
                # they differ only on an empty-string name, which Stoat's 1-to-32
                # create validation makes unreachable, and `.get` with a default
                # returns None on an explicit `"name": null`, putting None into a
                # dict[str, str]. `or` is the safer of the two here. The same
                # applies to the role and forum index sites below.
                state.created_channel_names[ch.id] = result.get("name") or unique_name
                save_state(state, config.output_dir)
                runtime.bind_channel(ch.id, stoat_channel_id)
                if created_as_voice and ch_meta is not None and ch_meta.user_limit > 0:
                    state.native_fidelity_counts["user_limit"] = (
                        state.native_fidelity_counts.get("user_limit", 0) + 1
                    )

                # Apply channel permission overrides from Discord metadata.
                await apply_channel_permissions(
                    session,
                    config,
                    state,
                    stoat_channel_id,
                    ch_meta,
                    unique_name,
                    phase="channels",
                    new_channel=True,
                )

                # Slowmode still requires an edit; the Voice cap was sent at creation.
                if ch_meta is not None:
                    edit_kwargs: dict[str, Any] = {}
                    if ch_meta.slowmode > 0:
                        if ch_meta.slowmode > 21600:
                            state.warnings.append(
                                {
                                    "phase": "channels",
                                    "type": "slowmode_clamped",
                                    "message": (
                                        f"Slowmode for '{unique_name}' clamped to 21600s "
                                        f"(was {ch_meta.slowmode})."
                                    ),
                                }
                            )
                        edit_kwargs["slowmode"] = min(ch_meta.slowmode, 21600)
                    if edit_kwargs:
                        try:
                            await api_edit_channel(
                                session,
                                config.stoat_url,
                                config.token,
                                stoat_channel_id,
                                **edit_kwargs,
                            )
                            if "slowmode" in edit_kwargs:
                                state.native_fidelity_counts["slowmode"] = (
                                    state.native_fidelity_counts.get("slowmode", 0) + 1
                                )
                        except Exception as exc:  # noqa: BLE001
                            state.warnings.append(
                                {
                                    "phase": "channels",
                                    "type": "channel_attributes_failed",
                                    "message": (
                                        f"Failed to set attributes for channel "
                                        f"'{unique_name}': {exc}"
                                    ),
                                }
                            )

            # Forum tracking + category membership run for BOTH carried and new
            # channels so the authoritative upsert never orphans a carried channel.
            if discord_cat_id.startswith("forum-"):
                exp = export_by_channel.get(ch.id)
                msg_count = exp.message_count if exp else 0
                forum_channel_info.setdefault(discord_cat_id, []).append(
                    (stoat_channel_id, unique_name, msg_count)
                )
                # S15: Track discord channel membership for REPORT phase rebuild.
                # Guard against double-append on incremental re-runs.
                if ch.id not in state.forum_channel_members.get(discord_cat_id, []):
                    state.forum_channel_members.setdefault(discord_cat_id, []).append(ch.id)
                # Record a further real forum under a merged key, but only on an entry
                # the category creation already wrote. Creating an entry here would give
                # a pre-change merged key a single "owner" and split it on the next run.
                recorded_forums = state.forum_key_forums.get(discord_cat_id)
                post_forum_id = exp.channel.category_id if exp else ""
                if (
                    recorded_forums is not None
                    and post_forum_id in forum_ids
                    and post_forum_id not in recorded_forums
                ):
                    recorded_forums.append(post_forum_id)

            # Persist the effective Discord category for this channel (the forum
            # key for forum channels). Runs for BOTH carried and new channels so a
            # future incremental re-run can re-attach carried channels to the
            # CORRECT category — exact even with multiple carried-only categories.
            if discord_cat_id:
                state.channel_categories[ch.id] = discord_cat_id

            # Track which Stoat category this channel belongs to.
            if discord_cat_id and discord_cat_id in state.category_map:
                stoat_cat_id = state.category_map[discord_cat_id]
                category_channels.setdefault(stoat_cat_id, []).append(stoat_channel_id)

            save_state(state, config.output_dir)

            on_event(
                MigrationEvent(
                    phase="channels",
                    status="progress",
                    message=f"Created channel '{unique_name}'",
                    current=idx,
                    total=len(channels_to_create),
                )
            )

        # Create forum index channels — one per forum category.
        for forum_key, forum_name in forum_categories.items():
            forum_cat_stoat_id = state.category_map.get(forum_key)
            if not forum_cat_stoat_id:
                continue

            index_key = f"forum-index-{forum_key}"
            try:
                # Forum keys contain display names, so use a fixed structural
                # digest in receipts, including for names with spaces or Unicode.
                source_id = hashlib.sha256(forum_key.encode()).hexdigest()
                index_channel_id = state.channel_map.get(index_key, "")
                if index_key in pre_existing_channel_ids:
                    await verify_permission_channel(session, config, state, index_channel_id)
                    ref = DeliveryRef(source_id, source_id, index_channel_id, "forum_index")
                    pending = (
                        read_delivery_receipt(state, config.output_dir, ref)
                        if state.delivery_namespace
                        else None
                    )
                    if pending is None:
                        # Keep ordinary carried and legacy unknown-id selection.
                        category_channels.setdefault(forum_cat_stoat_id, []).insert(
                            0, index_channel_id
                        )
                        continue
                    index_name = state.created_channel_names.get(
                        index_key, f"{forum_name}-index"[:32]
                    )
                else:
                    index_name = make_unique_channel_name(f"{forum_name}-index", existing_names)
                    runtime.note_write()
                    idx_result = await api_create_channel(
                        session,
                        config.stoat_url,
                        config.token,
                        state.stoat_server_id,
                        name=index_name,
                        channel_type="Text",
                    )
                    index_channel_id = idx_result["_id"]
                    runtime.note_write_confirmed()
                    index_name = idx_result.get("name") or index_name
                    ref = DeliveryRef(source_id, source_id, index_channel_id, "forum_index")

                # The existing structure owner saves destination wiring before
                # message dispatch. A restart then recovers in that same channel.
                category_channels.setdefault(forum_cat_stoat_id, []).insert(0, index_channel_id)
                state.channel_map[index_key] = index_channel_id
                state.created_channel_names[index_key] = index_name
                save_state(state, config.output_dir)
                if index_key not in pre_existing_channel_ids:
                    runtime.bind_channel(index_key, index_channel_id)
                    await asyncio.sleep(config.upload_delay)
                    await apply_channel_permissions(
                        session,
                        config,
                        state,
                        index_channel_id,
                        None,
                        index_name,
                        phase="channels",
                        new_channel=True,
                    )
                    await verify_permission_channel(session, config, state, index_channel_id)
                runtime.require(index_channel_id)

                # Build the index message content (max 2000 chars).
                posts = forum_channel_info.get(forum_key, [])
                if posts:
                    lines = [f"**Forum: {forum_name}**\n"]
                    for post_ch_id, _post_name, post_count in posts:
                        # Posted into the server, not an operator message (#1139).
                        lines.append(f"- <#{post_ch_id}> — {post_count} messages")
                    content = "\n".join(lines)
                    # Truncate to fit Stoat's 2000-char message limit.
                    if len(content) > 2000:
                        while lines and len("\n".join(lines)) > 1950:
                            lines.pop()
                        remaining = len(posts) - (len(lines) - 1)
                        lines.append(f"\n*...and {remaining} more posts*")
                        content = "\n".join(lines)
                else:
                    content = "No posts migrated."

                delivery = await deliver_part(
                    session=session,
                    config=config,
                    state=state,
                    ref=ref,
                    part_index=0,
                    part_count=1,
                    render_digest=hashlib.sha256(content.encode()).hexdigest(),
                    content=content,
                    masquerade={"name": "Discord Ferry"},
                    allow_rejected_retry=config.incremental,
                    on_slowmode_wait=slowmode_wait_handler(
                        config, on_event, phase="channels", channel_name=index_name
                    ),
                )
                index_msg_id = delivery.message_id
                await asyncio.sleep(config.upload_delay)

                if index_msg_id:
                    runtime.require(index_channel_id)
                    await api_pin_message(
                        session,
                        config.stoat_url,
                        config.token,
                        index_channel_id,
                        index_msg_id,
                    )
                    await asyncio.sleep(config.upload_delay)

                if index_msg_id:
                    # Record the id beside the channel wiring so the REPORT-phase rebuild
                    # edits this message instead of posting and pinning a second index
                    # (#560). A real id supersedes any carried mark; keep the two disjoint.
                    state.forum_index_message_ids[forum_key] = index_msg_id
                    state.forum_index_present_unknown_id.discard(forum_key)
                consume_delivery(state, delivery.token, index_msg_id)
                save_state(state, config.output_dir)

                on_event(
                    MigrationEvent(
                        phase="channels",
                        status="progress",
                        message=f"Created forum index for '{forum_name}'",
                    )
                )
            except PermissionSafetyError:
                raise
            except Exception as exc:  # noqa: BLE001
                state.warnings.append(
                    {
                        "phase": "channels",
                        "type": "forum_index_failed",
                        "message": (f"Failed to create forum index for '{forum_name}': {exc}"),
                    }
                )
                on_event(
                    MigrationEvent(
                        phase="channels",
                        status="warning",
                        message=f"Forum index for '{forum_name}' failed: {exc}",
                    )
                )

        # Assign channels to categories via a single PATCH.
        # This replaces the categories array set by run_categories(). The upsert is
        # full-replace, so it must enumerate EVERY category in state.category_map
        # (carried + new) — a carried-only category absent from this run's (partial)
        # export would otherwise be dropped and its channels orphaned (I-NEW-2).
        if category_channels:
            cat_titles: dict[str, str] = {}
            for export in exports:
                cat_id = export.channel.category_id
                if cat_id and cat_id in state.category_map:
                    cat_titles[state.category_map[cat_id]] = truncate_name(export.channel.category)
            # Add forum category titles.
            for forum_key, forum_name in forum_categories.items():
                stoat_forum_cat_id = state.category_map.get(forum_key)
                if stoat_forum_cat_id:
                    cat_titles[stoat_forum_cat_id] = truncate_name(forum_name)

            # Backfill titles for every carried category not seen in this export,
            # sourced from state.category_names (I-NEW-2). Without this a carried-only
            # category would have no title in the full-replace payload.
            for discord_cat_id, stoat_cat_id in state.category_map.items():
                if stoat_cat_id not in cat_titles:
                    cat_titles[stoat_cat_id] = truncate_name(
                        state.category_names.get(discord_cat_id, "Category")
                    )

            # Re-attach carried channels that this run did not place into any
            # category (their category is absent from a partial re-export) so the
            # full-replace upsert does not orphan them. Seed EXACTLY from the
            # persisted channel->category map: each carried channel goes back under
            # its own recorded category, which is correct for ANY number of
            # simultaneously carried-only categories (no cross-contamination). The
            # ``not in`` guard dedups against channels already placed this run.
            for discord_ch_id, discord_cat_id in state.channel_categories.items():
                stoat_cat = state.category_map.get(discord_cat_id)
                stoat_ch = state.channel_map.get(discord_ch_id)
                if stoat_cat and stoat_ch and stoat_ch not in category_channels.get(stoat_cat, []):
                    category_channels.setdefault(stoat_cat, []).append(stoat_ch)

            if discord_metadata is not None:
                inverse_channels = {target: source for source, target in state.channel_map.items()}
                inverse_categories = {
                    target: source for source, target in state.category_map.items()
                }
                thread_ids = {export.channel.id for export in exports if export.is_thread}
                for category_id, members in category_channels.items():
                    source_category = inverse_categories.get(category_id)
                    if source_category is None or source_category.startswith("forum-"):
                        continue
                    category_channels[category_id] = _ordered_category_channels(
                        members,
                        discord_metadata.channel_metadata,
                        inverse_channels,
                        thread_ids,
                    )

            # Build the full categories array.
            all_categories: list[dict[str, Any]] = []
            for stoat_cat_id, title in cat_titles.items():
                all_categories.append(
                    {
                        "id": stoat_cat_id,
                        "title": title,
                        "channels": category_channels.get(stoat_cat_id, []),
                    }
                )

            # Order categories by Discord position (S3). Known position ties use
            # numeric Discord IDs. Categories without usable positions keep the
            # stable title fallback, including forum-derived categories.
            positions = discord_metadata.category_positions if discord_metadata else {}
            inverse_category_map = {v: k for k, v in state.category_map.items()}
            position_sentinel = 1_000_000

            def _category_sort_key(entry: dict[str, Any]) -> tuple[int, int, int, str]:
                discord_cat_id = inverse_category_map.get(str(entry["id"]), "")
                pos = normalize_channel_position(positions.get(discord_cat_id))
                if pos is not None and discord_cat_id.isascii() and discord_cat_id.isdecimal():
                    return (pos, 0, int(discord_cat_id), "")
                return (
                    pos if pos is not None else position_sentinel,
                    1,
                    0,
                    str(entry["title"]),
                )

            all_categories.sort(key=_category_sort_key)

            await api_upsert_categories(
                session,
                config.stoat_url,
                config.token,
                state.stoat_server_id,
                all_categories,
            )

        # The join-notice channel (#1249). Outside the category block, so a server whose
        # channels have no categories is still decided, and inside the session, which a
        # server edit needs.
        await _apply_join_notice(config, state, session, discord_metadata, on_event)

    # S5: graceful-degrade — slowmode/user_limit need Discord metadata.
    if discord_metadata is None:
        on_event(
            MigrationEvent(
                phase="channels",
                status="warning",
                message=(
                    "Slowmode / voice user-limit not migrated "
                    "(no Discord metadata; discord_token required)."
                ),
            )
        )
        state.warnings.append(
            {
                "phase": "channels",
                "type": "slowmode_skipped",
                "message": "Slowmode skipped: Discord metadata unavailable.",
            }
        )
        state.warnings.append(
            {
                "phase": "channels",
                "type": "user_limit_skipped",
                "message": "Voice user-limit skipped: Discord metadata unavailable.",
            }
        )

    on_event(
        MigrationEvent(
            phase="channels",
            status="progress",
            message=f"Created {len(channels_to_create)} channels",
        )
    )
