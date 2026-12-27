"""GUI entry point for Discord Ferry (primary interface)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import multiprocessing
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import webbrowser
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, NamedTuple
from urllib.parse import urlparse
from uuid import UUID

from nicegui import app, background_tasks, ui
from nicegui.client import ClientConnectionTimeout
from nicegui.storage import Storage

from discord_ferry import gui_tools  # noqa: F401 -- registers the /tools routes as a side effect
from discord_ferry.config import DCE_PARALLEL_MAX, DCE_PARALLEL_MIN, FerryConfig
from discord_ferry.core import entry
from discord_ferry.core.atomicio import atomic_write_text
from discord_ferry.core.engine import PHASE_ORDER, run_migration, run_rollback
from discord_ferry.core.http import format_proxy_notices, new_session
from discord_ferry.core.logging_setup import configure_logging
from discord_ferry.core.security import register_secret, sanitize_secrets
from discord_ferry.core.stoat_address import stoat_address_problem
from discord_ferry.discord import refresh_permission_metadata
from discord_ferry.discord.metadata import read_cached_metadata, validate_permission_source
from discord_ferry.errors import ExportError, MigrationError, PermissionSafetyError, StateError
from discord_ferry.feedback import FeedbackInterface
from discord_ferry.feedback_gui import (
    FeedbackGuiContext,
    gui_feedback_context,
    render_feedback_action,
)
from discord_ferry.gui_native import BrowserFallback, ScopedNativeLauncher
from discord_ferry.migrator.connection_check import CheckResult, check_connection
from discord_ferry.parser.dce_parser import (
    _ACKNOWLEDGEABLE_TYPES,
    acknowledgement_required,
    parse_export_directory,
    validate_export,
)
from discord_ferry.state import MigrationState, load_state

_HAS_WEBVIEW = False
try:
    import webview  # type: ignore[import-not-found,unused-ignore]

    _HAS_WEBVIEW = True
except ImportError:
    pass

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, MutableMapping, Sequence

    from discord_ferry.core.events import MigrationEvent
    from discord_ferry.parser.models import DCEExport

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_PHASE_LABELS: dict[str, str] = {
    "export": "Export",
    "validate": "Validate",
    "connect": "Connect",
    "server": "Server",
    "roles": "Roles",
    "categories": "Categories",
    "channels": "Channels",
    "emoji": "Emoji",
    "avatars": "Avatars",
    "messages": "Messages",
    "reactions": "Reactions",
    "pins": "Pins",
    "report": "Report",
}

_STATUS_COLOUR: dict[str, str] = {
    "pending": "grey",
    "started": "blue",
    "progress": "blue",
    "completed": "green",
    "skipped": "grey",
    "error": "red",
    "warning": "orange",
    "confirm": "amber",
}

_OFFICIAL_STOAT_URL = "https://api.stoat.chat"

_HEAD_HTML = (
    '<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:'
    'wght@400;500;600;700&display=swap" rel="stylesheet">'
    "<style>"
    "body { font-family: 'IBM Plex Sans', sans-serif; }"
    "@keyframes fadeIn { from { opacity: 0; transform: translateY(8px); }"
    " to { opacity: 1; transform: translateY(0); } }"
    ".fade-in { animation: fadeIn 0.4s ease-out; }"
    "</style>"
)

_STEP_LABELS: list[str] = ["Configure", "Export", "Validate", "Migrate", "Done"]

_GUI_DATA_DIR_NAME = ".discord-ferry"

# Browser pages are per client, but the migration engine belongs to this Ferry
# process. Keep one task reference here so a reload or second tab cannot launch
# another engine while the first is still sending.
_active_migration_task: asyncio.Task[Any] | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _gui_data_dir() -> Path:
    """Return Ferry's existing per-user data directory."""
    return Path.home() / _GUI_DATA_DIR_NAME


def _default_gui_output_dir() -> Path:
    """Return the GUI output default without relying on its launch directory."""
    return _gui_data_dir() / "ferry-output"


class _GuiStorageLayout(NamedTuple):
    """The shared root, selected namespace, and signing value for one GUI launch."""

    root: Path
    selected: Path
    secret: str


def _is_safe_gui_storage_directory(metadata: os.stat_result) -> bool:
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return stat.S_ISDIR(metadata.st_mode) and not (
        getattr(metadata, "st_file_attributes", 0) & reparse
    )


def _ensure_gui_storage_directory(path: Path) -> Path:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        try:
            parent_metadata = path.parent.lstat()
        except OSError as exc:
            raise _GuiStorageLockError("Ferry GUI storage directory is unsafe") from exc
        if not _is_safe_gui_storage_directory(parent_metadata):
            raise _GuiStorageLockError("Ferry GUI storage directory is unsafe") from None
        with contextlib.suppress(FileExistsError):
            path.mkdir(mode=0o700)
        try:
            metadata = path.lstat()
        except OSError as exc:
            raise _GuiStorageLockError("Ferry GUI storage directory is unsafe") from exc
    except OSError as exc:
        raise _GuiStorageLockError("Ferry GUI storage directory is unsafe") from exc
    if not _is_safe_gui_storage_directory(metadata):
        raise _GuiStorageLockError("Ferry GUI storage directory is unsafe")
    return path


def _configure_gui_storage() -> _GuiStorageLayout:
    """Select the owned GUI storage namespace and signing value for this launch."""
    data_dir = _ensure_gui_storage_directory(_gui_data_dir())
    root = _ensure_gui_storage_directory(data_dir / "nicegui")
    if "FERRY_STORAGE_SECRET" in os.environ:
        selected = root
        secret = os.environ["FERRY_STORAGE_SECRET"]
    else:
        selected = _ensure_gui_storage_directory(root / "default-session")
        secret = secrets.token_hex(32)
    Storage.path = selected
    return _GuiStorageLayout(root=root, selected=selected, secret=secret)


class _GuiStorageLockError(RuntimeError):
    """The configured GUI storage directory is already owned by Ferry."""


def _acquire_gui_storage_lock(storage_dir: Path) -> BinaryIO:
    lock_path = storage_dir / ".ferry-gui.lock"
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    os.chmod(lock_path, 0o600)
    handle = os.fdopen(descriptor, "r+b")
    try:
        handle.seek(0)
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise _GuiStorageLockError("Ferry GUI storage is already in use") from exc
    return handle


def _release_gui_storage_lock(handle: BinaryIO) -> None:
    try:
        handle.seek(0)
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def _ensure_gui_port_available() -> None:
    """Check the fixed GUI address immediately before startup without retaining it."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind((_HOST, _PORT))
    except OSError as exc:
        raise _GuiStorageLockError("Ferry GUI port is already in use") from exc


def _warn_gui_record(record_id: UUID, category: str) -> None:
    logger.warning("GUI storage record %s skipped: %s", record_id, category)


def _default_session_record_id(name: str) -> UUID | None:
    suffix = ".json.tmp" if name.endswith(".json.tmp") else ".json"
    if not name.startswith("storage-user-") or not name.endswith(suffix):
        return None
    try:
        record_id = UUID(name.removeprefix("storage-user-").removesuffix(suffix))
    except ValueError:
        return None
    if name not in {f"storage-user-{record_id}.json", f"storage-user-{record_id}.json.tmp"}:
        return None
    return record_id


def _record_identity(metadata: os.stat_result) -> tuple[int, int, int, int] | None:
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        return None
    return metadata.st_dev, metadata.st_ino, metadata.st_mode, metadata.st_nlink


def _cleanup_default_gui_storage(default_dir: Path) -> None:
    """Remove only stale, canonical NiceGUI records from Ferry's owned namespace."""
    try:
        directory_metadata = default_dir.lstat()
    except FileNotFoundError:
        return
    except OSError:
        logger.warning("GUI default-session cleanup skipped: directory")
        return
    if not _is_safe_gui_storage_directory(directory_metadata):
        logger.warning("GUI default-session cleanup skipped: directory")
        return
    if os.unlink in os.supports_dir_fd and os.stat in os.supports_dir_fd:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(default_dir, flags)
        except OSError:
            logger.warning("GUI default-session cleanup skipped: directory")
            return
        try:
            if not _is_safe_gui_storage_directory(os.fstat(descriptor)):
                logger.warning("GUI default-session cleanup skipped: directory")
                return
            try:
                names = os.listdir(descriptor)
            except OSError:
                logger.warning("GUI default-session cleanup skipped: directory")
                return
            for name in names:
                record_id = _default_session_record_id(name)
                if record_id is None:
                    continue
                try:
                    first = _record_identity(
                        os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                    )
                    if first is None:
                        _warn_gui_record(record_id, "metadata")
                        continue
                    current = _record_identity(
                        os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                    )
                    if current != first:
                        _warn_gui_record(record_id, "changed")
                        continue
                    os.unlink(name, dir_fd=descriptor)
                except OSError:
                    _warn_gui_record(record_id, "remove")
        finally:
            os.close(descriptor)
        return
    try:
        candidates = list(default_dir.iterdir())
    except OSError:
        logger.warning("GUI default-session cleanup skipped: directory")
        return
    for candidate in candidates:
        record_id = _default_session_record_id(candidate.name)
        if record_id is None:
            continue
        try:
            first = _record_identity(candidate.lstat())
            if first is None or not _is_safe_gui_storage_directory(default_dir.lstat()):
                _warn_gui_record(record_id, "metadata")
                continue
            if _record_identity(candidate.lstat()) != first:
                _warn_gui_record(record_id, "changed")
                continue
            candidate.unlink()
        except OSError:
            _warn_gui_record(record_id, "remove")


def _iter_historical_gui_records(storage_dir: Path) -> Iterable[tuple[UUID, Path]]:
    for record_path in storage_dir.iterdir():
        name = record_path.name
        if not name.startswith("storage-user-") or not name.endswith(".json"):
            continue
        raw_id = name.removeprefix("storage-user-").removesuffix(".json")
        try:
            record_id = UUID(raw_id)
        except ValueError:
            continue
        if name != f"storage-user-{record_id}.json":
            continue
        try:
            if not stat.S_ISREG(record_path.lstat().st_mode):
                _warn_gui_record(record_id, "metadata")
                continue
        except OSError:
            _warn_gui_record(record_id, "metadata")
            continue
        yield record_id, record_path


def _scrub_historical_gui_records(storage_dir: Path) -> None:
    for record_id, record_path in _iter_historical_gui_records(storage_dir):
        try:
            original = record_path.read_bytes()
            data = json.loads(original.decode("utf-8"))
            if not isinstance(data, dict):
                _warn_gui_record(record_id, "not-object")
                continue
            cleaned = dict(data)
            _clear_tokens(cleaned, _SESSION_TOKEN_KEYS)
            if cleaned == data:
                continue
            if (
                not stat.S_ISREG(record_path.lstat().st_mode)
                or record_path.read_bytes() != original
            ):
                _warn_gui_record(record_id, "changed")
                continue
            try:
                atomic_write_text(record_path, json.dumps(cleaned, indent=2))
            except OSError:
                _warn_gui_record(record_id, "replace")
        except (OSError, UnicodeDecodeError):
            _warn_gui_record(record_id, "read")
        except json.JSONDecodeError:
            _warn_gui_record(record_id, "json")


def _selected_output_dir(storage: Mapping[str, Any]) -> Path:
    """Use a completed migration's stored location, or the writable GUI default."""
    return Path(str(storage.get("output_dir") or _default_gui_output_dir()))


def _read_previous_state(output_dir: Path) -> tuple[MigrationState | None, str | None]:
    """Return (saved state, None), (None, why it cannot be used) or (None, None) if absent.

    A state the loader refuses must not read as "no previous migration": the page
    would then start fresh on its own and overwrite the file (#970 review).
    """
    if not (output_dir / "state.json").exists():
        return None, None
    try:
        return load_state(output_dir), None
    except FileNotFoundError:
        return None, None  # removed between the check and the read: absent, not unreadable
    except Exception as exc:  # noqa: BLE001 -- any unreadable state gets the same answer
        return None, sanitize_secrets(str(exc)) or type(exc).__name__


def _proxy_notice_lines() -> list[str]:
    """Proxy notices formatted for the GUI log panel.

    Module level so it is testable. `_run_export` is a nested closure inside a
    page function, so nothing inside it can be reached from a unit test, which
    is the same blind spot that let the one-click export ship dead for eleven
    releases.
    """
    return [f"[notice] {line}" for line in format_proxy_notices()]


class _ValidateStatus(NamedTuple):
    """Colour, chip text, and the reason acknowledgement is needed (or None).

    A NamedTuple because `text` and `reason` are both `str` and a positional
    tuple invites a swap between them.
    """

    colour: str
    text: str
    reason: str | None


def _validate_status(warnings: list[dict[str, str]]) -> _ValidateStatus:
    """Classify the validate screen's warnings ONCE.

    Module level so it is testable; the equivalent logic was inline in
    validate_page, which no unit test reached. Returns the reason rather than
    taking it, so the colour and the reason cannot be handed contradictory
    values.

    Red means exactly one thing on this screen now: acknowledgement required.
    Both early-exit blocks in validate_page return before the chip is created,
    so a hard parse error never reaches it.
    """
    reason = acknowledgement_required(warnings)
    if reason is not None:
        return _ValidateStatus("red", "Acknowledgement needed before migrating", reason)
    if warnings:
        return _ValidateStatus("amber", "Warnings present, review before migrating", None)
    return _ValidateStatus("green", "Export looks good", None)


def _open_path(path: Path) -> None:
    """Open a file in the OS default handler.

    Path-with-spaces invariant: all three branches handle paths containing
    spaces correctly because none invoke a shell. Do NOT "simplify" any branch
    into a string command (e.g. shell=True, or `cmd /c start ...` as a single
    string) — that re-introduces shell-parsing bugs for paths with spaces.
    """
    if sys.platform == "win32":
        os.startfile(path)  # Python 3.8+ accepts Path objects
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def _format_bytes(n: int | float) -> str:
    """Format a byte count as a human-readable string."""
    value = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if abs(value) < 1024:
            return f"{value:,.1f} {unit}"
        value /= 1024
    return f"{value:,.1f} TB"


# Session credentials that must never persist to app.storage.user on disk.
# Per security.md (GUI Storage): clear all token-like values when migration
# completes or errors. `stoat_url` is also stored at setup but is intentionally
# EXCLUDED here — it is an instance URL, not a credential.
_SESSION_TOKEN_KEYS: tuple[str, ...] = ("token", "discord_token")


def _clear_tokens(storage: MutableMapping[str, Any], keys: Iterable[str]) -> None:
    """Best-effort removal of session secret keys from GUI storage.

    Total and non-throwing: a missing key is a no-op (``storage.pop(k, None)``),
    so this is idempotent and safe on any path (dry-run, partially-populated
    storage, repeat calls). Cleanup ownership: a failed or cancelled export clears
    ``discord_token``; the terminal migration screen clears
    ``_SESSION_TOKEN_KEYS`` (both tokens).
    """
    for key in keys:
        storage.pop(key, None)


async def _run_permission_refresh(
    discord_token_input: ui.input,
    guild_id: str,
    exports: list[DCEExport],
    output_dir: Path,
) -> None:
    """Invoke the source metadata owner and clear this action's source credential."""
    token_now = str(discord_token_input.value or "").strip()
    tab = app.storage.tab
    try:
        if not token_now:
            raise MigrationError("Enter a source Discord token to refresh permission evidence")
        register_secret("discord", token_now)
        async with new_session() as session:
            await refresh_permission_metadata(session, token_now, guild_id, exports, output_dir)
    finally:
        token_now = ""
        _clear_tokens(tab, ("discord_token",))
        discord_token_input.set_value("")


def _stash_output_dir(storage: MutableMapping[str, Any], output_dir: Path) -> None:
    """Record a finished migration's output dir so a tool page defaults to it.

    Written to ``app.storage.user`` (which persists to disk); only the directory,
    never a token, is stored here. The check, repair and retry pages read it back
    via ``app.storage.user.get("output_dir", ...)``.
    """
    storage["output_dir"] = str(output_dir)


_EXPOSED_REACTION_MODES = ("text", "native", "skip")

# NiceGUI 3.x defaults `Client.connected()` to `timeout=None`, i.e. wait forever.
# A browser on the same machine connects in well under a second, so this only
# bites on a genuinely dead client -- but it must be bounded, or a client that
# never handshakes hangs the page silently (a second flavour of issue #123).
# Comfortably longer than the reconnect_timeout=10.0 passed to ui.run().
_CLIENT_CONNECT_TIMEOUT = 30.0


def _coerce_advanced_settings(storage: Mapping[str, Any]) -> dict[str, Any]:
    """Read the eight exposed settings from storage, defaulting and clamping.

    ``app.storage.user`` is disk-backed: a stale or hand-edited file can hold
    None / out-of-range / wrong-type values that the UI controls never produced,
    and ``ui.number`` yields float-or-None. Every value is normalised here so
    ``FerryConfig`` only ever sees engine-safe input (issue #99).
    """

    def _as_int(key: str, default: int, floor: int) -> int:
        raw = storage.get(key, default)
        try:
            value = int(raw) if raw is not None else default
        except (TypeError, ValueError):
            value = default
        return max(value, floor)

    def _as_dce_parallel() -> int:
        raw = storage.get("dce_parallel", DCE_PARALLEL_MIN)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return DCE_PARALLEL_MIN
        if isinstance(raw, float) and (not math.isfinite(raw) or not raw.is_integer()):
            return DCE_PARALLEL_MIN
        value = int(raw)
        if not DCE_PARALLEL_MIN <= value <= DCE_PARALLEL_MAX:
            return DCE_PARALLEL_MIN
        return value

    mode = str(storage.get("reaction_mode") or "text")
    if mode not in _EXPOSED_REACTION_MODES:
        mode = "text"
    return {
        "reaction_mode": mode,
        "min_thread_messages": _as_int("min_thread_messages", 0, 0),
        "checkpoint_interval": _as_int("checkpoint_interval", 50, 1),
        "max_concurrent_channels": _as_int("max_concurrent_channels", 3, 1),
        "max_concurrent_requests": _as_int("max_concurrent_requests", 5, 1),
        "dce_parallel": _as_dce_parallel(),
        "skip_avatars": bool(storage.get("skip_avatars", False)),
        "validate_after": bool(storage.get("validate_after", False)),
        "incremental": bool(storage.get("incremental", False)),
    }


def _resume_incremental_conflict(storage: Mapping[str, Any]) -> bool:
    """True when both resume and incremental are set, which the engine rejects.

    ``run_migration`` raises ``--resume and --incremental are mutually exclusive``
    (engine.py). The GUI catches it here so a stale-session user gets a clear
    message before any phase runs.
    """
    return bool(storage.get("resume")) and bool(storage.get("incremental"))


def _store_session_tokens(store: MutableMapping[str, Any], *, stoat: str, discord: str) -> None:
    """Write the two session tokens into ``store``.

    Production passes ``app.storage.tab`` (memory-only, never written to disk —
    see Batch 8 / F8b). The parameter is named ``store`` (not ``storage``) so the
    security source-inspection guard, which forbids token assignment via the
    disk-backed ``storage`` alias, cannot false-match this body.

    Registration happens here because this is the only place either token enters
    the GUI. ``cli.py`` registers at ``_build_config``; without the equivalent
    call the GUI had no redaction for the Stoat token at all. The Discord token
    is shaped distinctively enough for ``_DISCORD_TOKEN_RE`` to catch unregistered
    copies, but a Stoat token is an arbitrary string, so ``sanitize_secrets`` is
    the only thing that can mask it. Anything logged before this point, including
    a traceback carrying it, reached ``ferry.log`` in clear text -- the file the
    bug template asks users to attach to public issues.
    """
    register_secret("stoat", stoat)
    register_secret("discord", discord)
    store["token"] = stoat
    store["discord_token"] = discord


def _format_eta(total_messages: int, rate_limit: float) -> str:
    """Format an ETA string from message count and rate limit."""
    seconds = int(total_messages * rate_limit)
    hours, remainder = divmod(seconds, 3600)
    minutes = remainder // 60
    if hours > 0:
        return f"~{hours}h {minutes}m"
    return f"~{minutes}m"


def _msgs_per_hour(rate_limit: float) -> int:
    """Convert per-message delay in seconds to messages per hour."""
    if rate_limit <= 0:
        return 0
    return int(3600 / rate_limit)


def _phase_progress(phase: str) -> float | None:
    """Progress-bar fraction in (0, 1] for a pipeline phase, or None if it has no slot.

    Post-pipeline phases such as "validate_migration" are not in PHASE_ORDER and must
    not be passed to PHASE_ORDER.index() (which raises ValueError); callers skip the
    progress update when this returns None.
    """
    if phase not in PHASE_ORDER:
        return None
    return (PHASE_ORDER.index(phase) + 1) / len(PHASE_ORDER)


def _compute_summary(exports: list[DCEExport]) -> dict[str, int | str]:
    """Compute summary counts from a list of exports."""
    total_messages = sum(e.message_count for e in exports)
    total_attachments = sum(sum(len(m.attachments) for m in e.messages) for e in exports)
    total_attachment_bytes = sum(
        att.file_size_bytes
        for e in exports
        for m in e.messages
        for att in m.attachments
        if att.file_size_bytes
    )

    categories: set[str] = set()
    roles: set[str] = set()
    emoji_ids: set[str] = set()
    threads = 0

    for export in exports:
        if export.channel.category:
            categories.add(export.channel.category)
        if export.is_thread:
            threads += 1
        for msg in export.messages:
            for role in msg.author.roles:
                roles.add(role.id)
            for reaction in msg.reactions:
                if reaction.emoji.id:
                    emoji_ids.add(reaction.emoji.id)

    return {
        "channels": len(exports),
        "categories": len(categories),
        "roles": len(roles),
        "messages": total_messages,
        "attachments": total_attachments,
        "attachment_bytes": total_attachment_bytes,
        "custom_emoji": len(emoji_ids),
        "threads": threads,
    }


def _stoat_address_field_error(value: str) -> str | None:
    """Message under the Stoat address field: empty first, then the shared rule (#1807)."""
    if not value.strip():
        return "Enter your Stoat address"
    return stoat_address_problem(value.strip())


def _resolve_stoat_url(toggle_value: str, custom_url_value: str) -> str:
    """Return the Stoat API URL based on toggle state."""
    if (toggle_value or "official") == "official":
        return _OFFICIAL_STOAT_URL
    return custom_url_value.strip()


_CHECK_LABELS: dict[str, str] = {
    "stoat_address": "Stoat address",
    "stoat_token": "Stoat token",
    "stoat_server": "Server exists",
    "stoat_rights": "Your rights on the server",
    "stoat_description": "Room for the migration lock",
    "discord_token": "Discord token",
    "discord_server": "Discord server access",
}
_CHECK_ICONS: dict[str, tuple[str, str]] = {
    "passed": ("check_circle", "text-green-600"),
    "failed": ("cancel", "text-red-600"),
    "warning": ("warning", "text-amber-600"),
    "skipped": ("remove_circle_outline", "text-gray-400"),
}


def _render_check_results(container: ui.column, results: list[CheckResult]) -> None:
    """Replace the container's content with one line per check result (#1668)."""
    container.clear()
    with container:
        for result in results:
            icon, colour = _CHECK_ICONS[result.status]
            with ui.row().classes("items-center gap-2"):
                ui.icon(icon).classes(colour)
                # Widgets bypass the log redactor, so scrub at this sink as the tool pages do.
                text = sanitize_secrets(f"{_CHECK_LABELS[result.name]}: {result.reason}")
                ui.label(text).classes("text-sm")


_FOLDER_CHECK_PAUSE_SECONDS = 0.5
_UNREADABLE_EXPORT = re.compile(r"Could not parse '(.+?)' as a DCE export")

#: One connection check at a time across every open setup page in this process (#1668).
_CHECK_IN_FLIGHT = {"value": False}


def _export_folder_problem(folder: Path) -> str | None:
    """Say why a folder holds no usable DCE export, or None when it does (#1668).

    ``_detect_cached_exports`` only globs for ``*.json`` and accepts malformed
    files, so this parses the metadata instead.
    """
    if not folder.is_dir():
        return "This folder doesn't exist"
    try:
        exports = parse_export_directory(folder, metadata_only=True)
    except ExportError as exc:
        # A per-file failure carries the JSON library's text, which quotes the export's
        # own contents (private messages), so show only the file name. A folder-level
        # problem, such as two exports of one renamed channel, names files and the remedy,
        # so show it whole (#1807).
        if exc.__cause__ is None:
            return sanitize_secrets(str(exc))
        unreadable = _UNREADABLE_EXPORT.match(str(exc))
        if unreadable is not None:
            return sanitize_secrets(f"Could not read '{unreadable.group(1)}' as a Discord export")
        return "This folder has no usable Discord export"
    except Exception:  # noqa: BLE001 -- any other failure means no usable export
        return "This folder has no usable Discord export"
    return None if exports else "This folder has no usable Discord export"


def _detect_cached_exports(export_dir: Path) -> dict[str, int] | None:
    """Check for existing DCE JSON exports in a directory.

    Returns:
        Dict with 'file_count' and 'total_size' (bytes), or None if no exports found.
    """
    json_files = list(export_dir.glob("*.json"))
    if not json_files:
        return None
    total_size = sum(f.stat().st_size for f in json_files)
    return {"file_count": len(json_files), "total_size": total_size}


def _needs_discord_token(storage: Mapping[str, Any], exports: list[DCEExport]) -> bool:
    """True when the migration would stop without a Discord token (#1837).

    The engine reads thread facts live, and creates no channel without saved permission
    details that cover it. This only decides when to ask; the engine still checks.
    """
    min_thread_messages = _coerce_advanced_settings(storage)["min_thread_messages"]
    selected = [
        export
        for export in exports
        if export.channel.type != 4
        and not (
            export.is_thread
            and (storage.get("skip_threads") or export.message_count < min_thread_messages)
        )
    ]
    if any(export.is_thread for export in selected):
        return True
    if storage.get("dry_run"):
        return False
    meta = read_cached_metadata(
        _selected_output_dir(storage),
        export_guild_ids={export.guild.id for export in exports},
        configured_guild_id=storage.get("discord_server_id") or None,
    ).meta
    return meta is None or bool(
        validate_permission_source(meta, frozenset(export.channel.id for export in selected))
    )


def _should_auto_export(cached: dict[str, int] | None) -> bool:
    """True when the /export page should auto-launch DCE on load.

    Only auto-launch when there is no cached export. When a cache exists the
    cached-export card's buttons drive the decision (Use Cached / Re-export),
    so the auto-launch must NOT fire (it would race the click and overwrite the
    cached JSON). See Batch 8 / F8a.
    """
    return cached is None


def _log_path_hint() -> None:
    """Show where the log file lives, for a user who has just hit a dead end.

    This is the only place the path surfaces in the GUI, and deliberately so:
    a persistent footer would be a new feature, which a patch release should
    not add. Here it appears exactly where someone needs it.
    """
    path = configure_logging()
    if path is not None:
        ui.label(f"Details in {path}").classes("text-xs text-gray-500")


def _render_step_indicator(active_step: int) -> None:
    """Render a 4-step visual indicator (1-indexed). Call inside a ui.column."""
    with ui.row().classes("w-full justify-center items-center gap-0 mb-6"):
        for i, label in enumerate(_STEP_LABELS, start=1):
            is_active = i == active_step
            is_done = i < active_step
            # Circle
            colour = "amber-400" if is_active else ("green-500" if is_done else "gray-300")
            text_col = "white" if (is_active or is_done) else "gray-400"
            with ui.element("div").classes(
                f"w-8 h-8 rounded-full flex items-center justify-center bg-{colour}"
            ):
                if is_done:
                    ui.icon("check", size="16px").classes(f"text-{text_col}")
                else:
                    ui.label(str(i)).classes(f"text-{text_col} text-sm font-semibold")
            ui.label(label).classes(
                f"text-xs ml-1 {'font-semibold text-gray-800' if is_active else 'text-gray-400'}"
            )
            # Connector line (except after last step)
            if i < len(_STEP_LABELS):
                line_col = "green-500" if is_done else "gray-200"
                ui.element("div").classes(f"flex-grow h-0.5 bg-{line_col} mx-2")


# ---------------------------------------------------------------------------
# Screen 1: Setup
# ---------------------------------------------------------------------------


@ui.page("/")
def setup_page() -> None:
    """Setup screen — collect connection details and migration options."""
    ui.add_head_html(_HEAD_HTML)
    storage = app.storage.user
    # Scrub any token a pre-fix version persisted to .nicegui/storage-user.json.
    # Tokens now live only in memory (app.storage.tab); see Batch 8 / F8b.
    _clear_tokens(storage, _SESSION_TOKEN_KEYS)

    def _rate_label(value: float) -> str:
        return f"{value:.1f}s/msg ({_msgs_per_hour(value):,} msg/hr)"

    async def _on_browse() -> None:
        # app.native.main_window is NiceGUI's proxy to the window process; it is None
        # in browser mode. Do not reach for webview.windows here -- the window lives
        # in another process, so that list is always empty on this side.
        window = getattr(app.native, "main_window", None)
        if window is None:
            ui.notify("Folder picker requires native mode (pywebview window)")
            return
        folder = await _pick_folder(window)
        if folder:
            export_dir_input.set_value(folder)

    with ui.column().classes("w-full items-center min-h-screen bg-gray-50 py-10"):
        # Step indicator
        with ui.element("div").classes("w-full max-w-xl fade-in"):
            _render_step_indicator(active_step=1)

        # Pre-flight checklist banner
        with ui.card().classes("w-full max-w-xl mb-4 fade-in").props("flat bordered"):
            with ui.row().classes("items-center gap-2 mb-2"):
                ui.icon("info", color="blue").classes("text-lg")
                ui.label("Before you start").classes("font-semibold text-gray-700")
            for icon, text, link, link_text in [
                (
                    "o_check_circle",
                    "Discord credentials (token + server ID) or a DCE export folder",
                    None,
                    None,
                ),
                (
                    "o_check_circle",
                    "A Stoat server where you have admin access",
                    None,
                    None,
                ),
                (
                    "o_check_circle",
                    "A Stoat user token from your browser ",
                    "https://developers.stoat.chat",
                    "(how?)",
                ),
            ]:
                with ui.row().classes("items-center gap-2 pl-2"):
                    ui.icon(icon, color="green").classes("text-base")
                    if link and link_text:
                        with ui.row().classes("items-baseline gap-0"):
                            ui.label(text).classes("text-sm text-gray-600")
                            ui.link(link_text, link, new_tab=True).classes("text-sm text-blue-600")
                    else:
                        ui.label(text).classes("text-sm text-gray-600")

        # Main form card
        with ui.card().classes("w-full max-w-xl shadow-md fade-in").tight():
            # Dark header
            with ui.element("div").classes("w-full bg-[#0f172a] px-6 py-5 rounded-t-lg"):
                ui.label("Discord Ferry").classes("text-2xl font-bold text-white")
                ui.label("Migrate a Discord export to your Stoat server").classes(
                    "text-slate-400 text-sm mt-1"
                )

            # Form body
            with ui.column().classes("w-full px-6 py-5 gap-4"):
                # Mode selection
                ui.label("Migration mode").classes("text-sm font-medium text-gray-700 -mb-2")
                mode_toggle = ui.toggle(
                    {
                        "orchestrated": "1-Click Migration",
                        "offline": "I already have exports",
                    },
                    value=storage.get("mode", "orchestrated"),
                ).classes("w-full")

                # Discord credentials (orchestrated mode)
                with (
                    ui.column()
                    .classes("w-full gap-4")
                    .bind_visibility_from(mode_toggle, "value", value="orchestrated")
                ):
                    discord_token_input = ui.input(
                        label="Discord token",
                        placeholder="Paste your Discord user token",
                        password=True,
                        password_toggle_button=True,
                        value="",  # never pre-fill a token from disk (Batch 8 / F8b)
                        validation={"Enter your Discord token": lambda value: bool(value.strip())},
                    ).classes("w-full")

                    discord_server_input = ui.input(
                        label="Discord server ID",
                        placeholder="Right-click server > Copy Server ID",
                        value=str(storage.get("discord_server_id", "")),
                        validation={
                            "Enter the Discord server ID": lambda value: bool(value.strip())
                        },
                    ).classes("w-full")

                    with ui.dialog() as help_dialog, ui.card().classes("max-w-lg"):
                        ui.label("How to find your Discord credentials").classes(
                            "text-lg font-bold mb-2"
                        )
                        ui.label("Discord Token").classes("text-sm font-bold mt-2")
                        ui.html(
                            "<ol class='text-sm text-gray-700 pl-4 list-decimal'>"
                            "<li>Open Discord in your browser (not the desktop app)</li>"
                            "<li>Press F12 to open Developer Tools</li>"
                            "<li>Go to Network tab, type /api in the filter</li>"
                            "<li>Click any channel, then click a request in the list</li>"
                            "<li>Headers tab \u2192 copy the Authorization value</li>"
                            "</ol>"
                        )
                        ui.label("Server ID").classes("text-sm font-bold mt-3")
                        ui.html(
                            "<ol class='text-sm text-gray-700 pl-4 list-decimal'>"
                            "<li>Discord Settings \u2192 Advanced \u2192 enable Developer Mode</li>"
                            "<li>Right-click your server name \u2192 Copy Server ID</li>"
                            "</ol>"
                        )
                        with ui.row().classes("w-full justify-end mt-4"):
                            ui.button("Got it", on_click=help_dialog.close).props("flat")

                    with ui.row().classes("items-center gap-1 -mt-2"):
                        ui.icon("help_outline", size="16px").classes("text-gray-400")
                        ui.label("How to find your Discord token and server ID").classes(
                            "text-xs text-blue-600 cursor-pointer"
                        ).on("click", lambda: help_dialog.open())

                    tos_checkbox = ui.checkbox(
                        "I acknowledge that using a user token may violate Discord's ToS"
                    ).classes("text-sm")

                # Export folder (offline mode)
                with (  # noqa: SIM117
                    ui.column()
                    .classes("w-full gap-2")
                    .bind_visibility_from(mode_toggle, "value", value="offline")
                ):

                    async def _export_folder_error(value: str) -> str | None:
                        folder = (value or "").strip()
                        if not folder:
                            return "Choose the export folder"
                        # NiceGUI 4.1 drops an async result once a newer value has been
                        # validated, so a superseded value can return anything (#1668).
                        await asyncio.sleep(_FOLDER_CHECK_PAUSE_SECONDS)
                        if (export_dir_input.value or "").strip() != folder:
                            return None
                        return await asyncio.to_thread(_export_folder_problem, Path(folder))

                    with ui.input(  # noqa: SIM117
                        label="Export folder path",
                        placeholder="/path/to/your/dce-export",
                        value=str(storage.get("export_dir", "")),
                        validation=_export_folder_error,
                    ).classes("w-full") as export_dir_input:
                        with export_dir_input.add_slot("append"):
                            browse_btn = ui.button(icon="folder_open", on_click=_on_browse).props(
                                "flat dense"
                            )
                            if not _native_controls_available():
                                browse_btn.disable()
                                browse_btn.tooltip("Install pywebview for folder picker")

                # Hosted / self-hosted toggle
                ui.label("Stoat instance").classes("text-sm font-medium text-gray-700 -mb-2")
                server_toggle = ui.toggle(
                    {"official": "Official Stoat (stoat.chat)", "self-hosted": "Self-hosted"},
                    value=storage.get("server_toggle", "official"),
                ).classes("w-full")

                custom_url_input = (
                    ui.input(
                        label="Stoat API URL",
                        placeholder="https://your-instance.example.com",
                        value=str(storage.get("custom_stoat_url", "")),
                        validation=_stoat_address_field_error,
                    )
                    .classes("w-full")
                    .bind_visibility_from(server_toggle, "value", value="self-hosted")
                )

                # Token
                token_input = ui.input(
                    label="Stoat user token",
                    placeholder="Paste your session token here",
                    password=True,
                    password_toggle_button=True,
                    value="",  # never pre-fill a token from disk (Batch 8 / F8b)
                    validation={"Enter your Stoat token": lambda value: bool(value.strip())},
                ).classes("w-full")

                with ui.column().classes("gap-0 -mt-2"):
                    ui.label(
                        "F12 \u2192 Application \u2192 IndexedDB \u2192 localforage"
                        " \u2192 keyvaluepairs \u2192 auth \u2192 session.token"
                    ).classes("text-xs text-gray-500")
                    with ui.row().classes("items-center gap-1"):
                        ui.icon("help_outline", size="16px").classes("text-gray-400")
                        ui.link(
                            "How to find your user token",
                            "https://developers.stoat.chat",
                            new_tab=True,
                        ).classes("text-xs text-blue-600")

                # Advanced options
                with ui.expansion("Advanced Options", icon="settings").classes("w-full"):
                    server_id_input = ui.input(
                        label="Existing server ID (optional)",
                        placeholder="Leave blank to create a new server",
                        value=str(storage.get("server_id", "")),
                    ).classes("w-full")

                    server_name_input = ui.input(
                        label="Server name (optional)",
                        placeholder="Defaults to Discord server name",
                        value=str(storage.get("server_name", "")),
                    ).classes("w-full")

                    stored_rate = float(storage.get("rate_limit", 1.0))
                    rate_slider_label = ui.label(_rate_label(stored_rate)).classes(
                        "text-sm text-gray-600 mt-3"
                    )
                    rate_slider = ui.slider(min=0.5, max=3.0, value=stored_rate, step=0.1).classes(
                        "w-full"
                    )
                    rate_slider.on(
                        "update:model-value",
                        lambda e: rate_slider_label.set_text(_rate_label(e.args)),
                    )

                    skip_messages_cb = ui.checkbox(
                        "Skip messages (structure only)",
                        value=bool(storage.get("skip_messages", False)),
                    )
                    skip_emoji_cb = ui.checkbox(
                        "Skip emoji upload",
                        value=bool(storage.get("skip_emoji", False)),
                    )
                    skip_reactions_cb = ui.checkbox(
                        "Skip reactions",
                        value=bool(storage.get("skip_reactions", False)),
                    )
                    skip_threads_cb = ui.checkbox(
                        "Skip threads and forum posts",
                        value=bool(storage.get("skip_threads", False)),
                    )
                    thread_strategy_select = ui.select(
                        label="Thread strategy",
                        options=["flatten", "merge", "archive"],
                        value=storage.get("thread_strategy", "flatten"),
                    ).classes("w-48")
                    dry_run_check = ui.checkbox(
                        "Dry run (no API calls)",
                        value=bool(storage.get("dry_run", False)),
                    ).classes("mt-2")

                    adv_stored = _coerce_advanced_settings(storage)

                    ui.label("Speed").classes("text-xs font-bold text-gray-500 mt-4")
                    max_channels_num = ui.number(
                        label="Concurrent channels",
                        value=adv_stored["max_concurrent_channels"],
                        min=1,
                        step=1,
                        precision=0,
                    ).classes("w-48")
                    max_requests_num = ui.number(
                        label="Concurrent API requests",
                        value=adv_stored["max_concurrent_requests"],
                        min=1,
                        step=1,
                        precision=0,
                    ).classes("w-48")
                    dce_parallel_num = ui.number(
                        label="Discord export workers",
                        value=adv_stored["dce_parallel"],
                        min=DCE_PARALLEL_MIN,
                        max=DCE_PARALLEL_MAX,
                        step=1,
                        precision=0,
                    ).classes("w-48")

                    ui.label("Content").classes("text-xs font-bold text-gray-500 mt-4")
                    reaction_mode_select = ui.select(
                        label="Reaction mode",
                        options=["text", "native", "skip"],
                        value=adv_stored["reaction_mode"],
                    ).classes("w-48")
                    min_thread_num = ui.number(
                        label="Min thread messages",
                        value=adv_stored["min_thread_messages"],
                        min=0,
                        step=1,
                        precision=0,
                    ).classes("w-48")
                    skip_avatars_cb = ui.checkbox(
                        "Skip author pictures (migrated messages show no author picture)",
                        value=adv_stored["skip_avatars"],
                    )

                    ui.label("Safety").classes("text-xs font-bold text-gray-500 mt-4")
                    checkpoint_num = ui.number(
                        label="Checkpoint interval (messages)",
                        value=adv_stored["checkpoint_interval"],
                        min=1,
                        step=1,
                        precision=0,
                    ).classes("w-48")
                    validate_after_cb = ui.checkbox(
                        "Validate after migration (verify entities by ID)",
                        value=adv_stored["validate_after"],
                    )
                    incremental_cb = ui.checkbox(
                        "Incremental (reuse channels and roles, send only new messages)",
                        value=adv_stored["incremental"],
                    )
                    force_unlock_cb = ui.checkbox(
                        "Force unlock (continue even if the server lock cannot be taken; "
                        "this run only)",
                        # Always starts unticked: a value left by an abandoned run
                        # must not carry the override into the next one.
                        value=False,
                    )

                error_label = ui.label("").classes("text-red-500 text-sm")

                async def _on_validate_click() -> None:
                    mode = mode_toggle.value or "orchestrated"
                    toggle_val = server_toggle.value or "official"
                    stoat_url = _resolve_stoat_url(toggle_val, custom_url_input.value)
                    token = token_input.value.strip()

                    missing: list[str] = []

                    if mode == "orchestrated":
                        discord_token = discord_token_input.value.strip()
                        discord_server = discord_server_input.value.strip()
                        if not discord_token:
                            missing.append("Discord token")
                        if not discord_server:
                            missing.append("Discord server ID")
                        if not tos_checkbox.value:
                            error_label.set_text("You must acknowledge the Discord ToS disclaimer")
                            return
                    else:
                        discord_token = ""
                        discord_server = ""
                        export_dir = export_dir_input.value.strip()
                        if not export_dir:
                            missing.append("Export folder")

                    if toggle_val == "self-hosted" and not stoat_url:
                        missing.append("Stoat API URL")
                    elif (
                        toggle_val == "self-hosted"
                        and (problem := stoat_address_problem(stoat_url)) is not None
                    ):
                        error_label.set_text(problem)
                        return
                    if not token:
                        missing.append("Stoat user token")
                    if missing:
                        error_label.set_text(f"Required: {', '.join(missing)}")
                        return

                    # Store values. Tokens go to the memory-only tab store (never to
                    # disk); tab access needs a connected client — the await is a no-op
                    # during a live click but guarantees access. See Batch 8 / F8b.
                    await ui.context.client.connected(timeout=_CLIENT_CONNECT_TIMEOUT)
                    _store_session_tokens(app.storage.tab, stoat=token, discord=discord_token)
                    storage["mode"] = mode
                    storage["discord_server_id"] = discord_server
                    if mode == "offline":
                        storage["export_dir"] = export_dir_input.value.strip()
                    else:
                        output_dir = _selected_output_dir(storage)
                        storage["export_dir"] = str(Path(output_dir) / "dce_cache" / discord_server)
                    storage["stoat_url"] = stoat_url
                    storage["server_toggle"] = toggle_val
                    storage["custom_stoat_url"] = custom_url_input.value.strip()
                    storage["server_id"] = server_id_input.value.strip()
                    storage["server_name"] = server_name_input.value.strip()
                    storage["rate_limit"] = rate_slider.value
                    storage["skip_messages"] = skip_messages_cb.value
                    storage["skip_emoji"] = skip_emoji_cb.value
                    storage["skip_reactions"] = skip_reactions_cb.value
                    storage["skip_threads"] = skip_threads_cb.value
                    storage["thread_strategy"] = thread_strategy_select.value
                    storage["dry_run"] = dry_run_check.value
                    storage["reaction_mode"] = reaction_mode_select.value
                    storage["min_thread_messages"] = min_thread_num.value
                    storage["checkpoint_interval"] = checkpoint_num.value
                    storage["max_concurrent_channels"] = max_channels_num.value
                    storage["max_concurrent_requests"] = max_requests_num.value
                    storage["dce_parallel"] = dce_parallel_num.value
                    storage["skip_avatars"] = skip_avatars_cb.value
                    storage["validate_after"] = validate_after_cb.value
                    storage["incremental"] = incremental_cb.value
                    storage["force_unlock"] = bool(force_unlock_cb.value)
                    storage["skip_export"] = mode == "offline"

                    adv_chosen = _coerce_advanced_settings(storage)
                    host = urlparse(stoat_url).hostname if stoat_url else None
                    if host == "api.stoat.chat" and (
                        adv_chosen["max_concurrent_channels"] > 3
                        or adv_chosen["max_concurrent_requests"] > 5
                    ):
                        ui.notify(
                            "Raising concurrency on the official Stoat service usually makes "
                            "runs slower (rate-limit backoff). Intended for self-hosted "
                            "instances.",
                            type="warning",
                        )

                    if mode == "orchestrated":
                        ui.navigate.to("/export")
                    else:
                        ui.navigate.to("/validate")

                def _connection_values() -> tuple[str, str, str, str, str]:
                    orchestrated = (mode_toggle.value or "orchestrated") == "orchestrated"
                    return (
                        _resolve_stoat_url(
                            server_toggle.value or "official", custom_url_input.value or ""
                        ),
                        (token_input.value or "").strip(),
                        (server_id_input.value or "").strip(),
                        (discord_token_input.value or "").strip() if orchestrated else "",
                        (discord_server_input.value or "").strip() if orchestrated else "",
                    )

                async def _on_check_click() -> None:
                    # Test and set before the first await: two clicks, or two tabs, schedule
                    # two handler tasks, and only this process-wide flag stops the second.
                    if _CHECK_IN_FLIGHT["value"]:
                        check_results.clear()
                        with check_results:
                            ui.label("A check is already running").classes("text-sm")
                        return
                    _CHECK_IN_FLIGHT["value"] = True
                    check_btn.disable()
                    check_btn.props("loading")
                    check_results.clear()  # never show an old result while re-checking
                    try:
                        await _run_check()
                    except Exception as exc:  # noqa: BLE001 -- every press must report
                        logger.warning("connection check failed", exc_info=True)
                        check_results.clear()
                        with check_results:
                            ui.label(f"The check could not run ({type(exc).__name__})").classes(
                                "text-sm text-red-600"
                            )
                    finally:
                        _CHECK_IN_FLIGHT["value"] = False
                        check_btn.enable()
                        check_btn.props(remove="loading")

                async def _run_check() -> None:
                    started_with = _connection_values()
                    stoat_url, token, server_id, discord_token, discord_server = started_with
                    # Own names: the registry keeps one value per name, so reusing "stoat"
                    # or "discord" would unregister a running migration's token.
                    if token:
                        register_secret("setup-check-stoat", token)
                    if discord_token:
                        register_secret("setup-check-discord", discord_token)
                    results = await check_connection(
                        stoat_url,
                        token,
                        server_id or None,
                        discord_token or None,
                        discord_server or None,
                    )
                    if _connection_values() != started_with:
                        # Never show results for old values; say why the area is empty.
                        check_results.clear()
                        with check_results:
                            ui.label(
                                "Settings changed during the check. Press Check connection again."
                            ).classes("text-sm")
                        return
                    _render_check_results(check_results, results)

                check_btn = ui.button("Check connection", on_click=_on_check_click).props("outline")
                check_results = ui.column().classes("w-full gap-0")
                for connection_field in (
                    mode_toggle,
                    server_toggle,
                    custom_url_input,
                    token_input,
                    server_id_input,
                    discord_token_input,
                    discord_server_input,
                ):
                    connection_field.on_value_change(lambda _event: check_results.clear())

                ui.button("Continue", on_click=_on_validate_click).classes("w-full mt-2").props(
                    "color=amber-7 text-color=white unelevated"
                ).classes("font-semibold")

        render_feedback_action(
            FeedbackGuiContext(
                interface=FeedbackInterface.GUI,
                stage="setup",
                last_error=None,
                log_path=Path.home() / ".discord-ferry" / "logs" / "ferry.log",
            )
        )


# ---------------------------------------------------------------------------
# Screen 2: Export (orchestrated mode only)
# ---------------------------------------------------------------------------


@ui.page("/export")
async def export_page() -> None:
    """Export screen — run DCE subprocess, show per-channel progress.

    ``async def`` deliberately, mirroring :func:`migrate_page`. The client and the
    tab-store tokens MUST be resolved here in the page builder, never inside the
    ``background_tasks.create`` coroutine below: NiceGUI keys its slot stack by
    ``id(asyncio.current_task())``, so a child task starts with an empty stack and
    every ``ui.context`` lookup raises ``RuntimeError``. That is issue #123 — it
    made this screen hang forever, silently, from v2.6.14 to v2.11.0.
    """
    from discord_ferry.core.events import MigrationEvent as _MigrationEvent

    ui.add_head_html(_HEAD_HTML)

    storage = app.storage.user
    if storage.get("mode") != "orchestrated":
        ui.navigate.to("/validate")
        return

    # Resolve the client once, in the builder where the slot stack is live. Every
    # background task below re-enters it with `with client:` so its UI calls work.
    client = ui.context.client
    try:
        await client.connected(timeout=_CLIENT_CONNECT_TIMEOUT)
    except ClientConnectionTimeout:
        ui.label("Browser did not connect — reload this page.").classes("m-8 text-red-600")
        _log_path_hint()
        return

    # Session-expired bounce lives HERE, not in the task: it needs tab access, and
    # bouncing from the builder is what /migrate already does (see migrate_page).
    if not app.storage.tab.get("discord_token"):
        ui.notify("Session expired — re-enter your token", type="warning")
        ui.navigate.to("/")
        return

    # Check for cached exports
    export_dir = Path(str(storage.get("export_dir", "")))
    cached = _detect_cached_exports(export_dir) if export_dir.exists() else None

    # --- Cached export card (shown only when cached exports found) ---
    if cached is not None:
        size_mb = cached["total_size"] / 1_000_000
        with ui.column().classes(
            "w-full items-center min-h-screen bg-gray-50 py-10"
        ) as cached_view:
            with ui.element("div").classes("w-full max-w-2xl fade-in"):
                _render_step_indicator(active_step=2)
            with ui.card().classes("w-full max-w-2xl shadow-md fade-in"):
                ui.label("Found cached exports").classes("text-xl font-bold text-center mt-2")
                ui.label(f"{cached['file_count']} files \u00b7 {size_mb:.1f} MB").classes(
                    "text-sm text-gray-500 text-center mb-4"
                )
                with ui.row().classes("w-full justify-center gap-4 mt-2"):
                    # Use Cached: skip export. Both tokens stay in the memory-only tab
                    # store, because the migration reads permissions from Discord (#1837).
                    def _use_cached() -> None:
                        if refresh_running:
                            return
                        refresh_token_input.set_value("")
                        ui.navigate.to("/validate")

                    use_cached_btn = ui.button("Use Cached", on_click=_use_cached).props(
                        "color=green"
                    )

                    # export_view / _run_export are defined below; closures are only
                    # invoked on click.
                    def _re_export() -> None:
                        if refresh_running:
                            return
                        # Re-read the token at CLICK time, not from a value captured
                        # in the builder. A previous run's `finally` clears it, so a
                        # captured value would be stale on a second Re-export and we
                        # would silently export with a dead token instead of bouncing.
                        token_now = str(app.storage.tab.get("discord_token", ""))
                        if not token_now:
                            ui.notify("Session expired — re-enter your token", type="warning")
                            ui.navigate.to("/")
                            return
                        # S8: one export at a time. Without this, repeated clicks stack
                        # concurrent tasks writing into the same export directory.
                        reexport_btn.disable()
                        refresh_btn.disable()
                        use_cached_btn.disable()
                        cached_view.set_visibility(False)
                        export_view.set_visibility(True)
                        background_tasks.create(_run_export(token_now))

                    reexport_btn = ui.button("Re-export", on_click=_re_export).props("color=grey")

                refresh_running = False
                with ui.expansion("Source permission evidence").classes("w-full mt-4"):
                    ui.label(
                        "Refresh replaces only discord_metadata.json in the selected output "
                        "directory. Existing exports, migration state and Stoat are unchanged."
                    ).classes("text-sm text-gray-600")

                    def _refresh_selection_ready() -> bool:
                        output = str(refresh_output_input.value or "").strip()
                        selected = str(storage.get("export_dir") or "").strip()
                        return bool(
                            not refresh_running
                            and str(storage.get("discord_server_id") or "").strip()
                            and selected
                            and Path(selected).is_dir()
                            and output
                            and Path(output).is_dir()
                            and str(refresh_token_input.value or "").strip()
                        )

                    def _sync_refresh_selection() -> None:
                        refresh_btn.set_enabled(_refresh_selection_ready())

                    refresh_output_input = ui.input(
                        "Metadata output directory",
                        value=str(storage.get("output_dir") or ""),
                        on_change=_sync_refresh_selection,
                    ).classes("w-full")
                    refresh_token_input = ui.input(
                        "Source Discord token",
                        value=str(app.storage.tab.get("discord_token") or ""),
                        password=True,
                        password_toggle_button=True,
                        on_change=_sync_refresh_selection,
                    ).classes("w-full")
                    refresh_status = ui.label("").classes("text-sm")

                    async def _refresh_selected() -> None:
                        nonlocal refresh_running
                        if refresh_running:
                            return
                        if not _refresh_selection_ready():
                            refresh_status.set_text(
                                "Select source, export and output context first"
                            )
                            return
                        tab = app.storage.tab
                        refresh_running = True
                        for control in (
                            refresh_btn,
                            use_cached_btn,
                            reexport_btn,
                            refresh_output_input,
                            refresh_token_input,
                        ):
                            control.disable()
                        refresh_status.set_text("Refreshing source permissions")
                        try:
                            register_secret("discord", str(refresh_token_input.value or "").strip())
                            selected_exports = parse_export_directory(
                                Path(str(storage["export_dir"])), metadata_only=True
                            )
                            await _run_permission_refresh(
                                refresh_token_input,
                                str(storage["discord_server_id"]).strip(),
                                selected_exports,
                                Path(str(refresh_output_input.value).strip()),
                            )
                            refresh_status.set_text("Source permission metadata refreshed")
                        except asyncio.CancelledError:
                            refresh_status.set_text("Source permission refresh cancelled")
                        except (MigrationError, OSError) as exc:
                            refresh_status.set_text(
                                "Source permission refresh failed: " + sanitize_secrets(str(exc))
                            )
                        finally:
                            _clear_tokens(tab, ("discord_token",))
                            refresh_token_input.set_value("")
                            refresh_running = False
                            for control in (
                                use_cached_btn,
                                reexport_btn,
                                refresh_output_input,
                                refresh_token_input,
                            ):
                                control.enable()
                            _sync_refresh_selection()

                    refresh_btn = ui.button(
                        "Refresh source permissions", on_click=_refresh_selected
                    )
                    _sync_refresh_selection()

    # --- Normal export UI ---
    with ui.column().classes("w-full items-center min-h-screen bg-gray-50 py-10") as export_view:
        if cached is not None:
            export_view.set_visibility(False)

        with ui.element("div").classes("w-full max-w-2xl fade-in"):
            _render_step_indicator(active_step=2)

        with ui.card().classes("w-full max-w-2xl shadow-md fade-in"):
            ui.label("Exporting from Discord").classes("text-2xl font-bold text-center mt-2")
            ui.label("Running DiscordChatExporter...").classes(
                "text-sm text-gray-500 text-center mb-4"
            )

            progress_bar = ui.linear_progress(value=0).classes("w-full")
            progress_bar.props("stripe animated color=blue")

            channel_label = ui.label("Preparing...").classes("text-sm text-gray-600 mt-2")
            log_display = ui.log(max_lines=200).classes("w-full h-48 font-mono text-xs mt-4")

            cancel_event = asyncio.Event()

            with ui.row().classes("w-full justify-end gap-2 mt-4"):
                ui.button(
                    "Cancel",
                    on_click=lambda: cancel_event.set(),
                ).classes("bg-red-600 text-white")

    def on_export_event(event: _MigrationEvent) -> None:
        with contextlib.suppress(Exception):
            if event.phase != "export":
                return
            log_display.push(f"[{event.status}] {event.message}")
            if event.status == "progress":
                if event.total > 0:
                    progress_bar.set_value(event.current / event.total)
                # The parser controls the label format. event.message is set
                # for PerChannel ("<ch> (<pct>%)" or "Finished <ch>") and Phase
                # ("Fetching channels...", etc.) events. Fall back to channel_name
                # only if message is somehow empty.
                if event.message:
                    channel_label.set_text(event.message)
                elif event.channel_name:
                    channel_label.set_text(event.channel_name)
            elif event.status == "completed":
                channel_label.set_text("Export complete!")
                progress_bar.set_value(1.0)
            elif event.status == "warning":
                # Warnings (e.g. "DCE reports N of M channels...") deserve label
                # surface time, not just the log panel.
                channel_label.set_text(event.message)
            elif event.status == "error":
                channel_label.set_text(f"Error: {event.message}")
            elif event.status == "cancelled":
                channel_label.set_text(event.message)
            elif event.status == "heartbeat":
                # Heartbeat events surface in the log only; do not touch
                # progress_bar or channel_label (which represent real progress
                # and should not be perturbed by liveness pings).
                pass  # log_display.push() already happened above

    async def _run_export(discord_token: str) -> None:
        """Run the export. Receives the token as a plain value.

        The whole body runs inside ``with client:`` so ``ui.notify`` and
        ``ui.navigate.to`` resolve, and inside a single ``try`` so nothing can
        fail before the first event reaches the log panel — the failure mode that
        made #123 invisible.
        """
        from discord_ferry.errors import DiscordAuthError
        from discord_ferry.exporter import (
            download_dce,
            get_dce_path,
            run_dce_export,
            validate_discord_token,
        )

        exported = False
        with client:
            try:
                # Before any network call: the first three (validate_discord_token,
                # get_dce_path's download fallback, run_dce_export) all run outside
                # run_migration, so its preflight notice never reaches this screen.
                for line in _proxy_notice_lines():
                    log_display.push(line)

                # Inside the try: a missing export_dir used to raise KeyError out
                # here, above the handler, and vanish without a trace.
                discord_server = str(storage.get("discord_server_id", ""))
                export_dir = Path(str(storage.get("export_dir", "")))
                if not str(export_dir):
                    raise MigrationError("No export directory configured — restart setup.")

                on_export_event(
                    _MigrationEvent(
                        phase="export",
                        status="started",
                        message="Validating Discord token...",
                    )
                )
                await validate_discord_token(discord_token)

                on_export_event(
                    _MigrationEvent(
                        phase="export",
                        status="progress",
                        message="Checking for DCE binary...",
                    )
                )
                dce_path = get_dce_path()
                if dce_path is None:
                    on_export_event(
                        _MigrationEvent(
                            phase="export",
                            status="progress",
                            message="Downloading DCE...",
                        )
                    )
                    dce_path = await download_dce(on_export_event)

                config = FerryConfig(
                    export_dir=export_dir,
                    stoat_url=str(storage.get("stoat_url", "")),
                    token=str(app.storage.tab.get("token", "")),
                    discord_token=discord_token,
                    discord_server_id=discord_server,
                    dce_parallel=_coerce_advanced_settings(storage)["dce_parallel"],
                    cancel_event=cancel_event,
                )

                on_export_event(
                    _MigrationEvent(
                        phase="export",
                        status="progress",
                        message="Launching DiscordChatExporter...",
                    )
                )
                await run_dce_export(config, dce_path, on_export_event)
                exported = True

                on_export_event(
                    _MigrationEvent(
                        phase="export",
                        status="completed",
                        message="Export complete!",
                    )
                )

                # Auto-navigate to validate
                await asyncio.sleep(1)
                ui.navigate.to("/validate")

            except DiscordAuthError as exc:
                on_export_event(_MigrationEvent(phase="export", status="error", message=str(exc)))
                ui.notify(f"Discord auth failed: {exc}", type="negative")
            except asyncio.CancelledError:
                on_export_event(
                    _MigrationEvent(
                        phase="export",
                        status="cancelled",
                        message="Export cancelled.",
                    )
                )
                ui.notify("Export cancelled.", type="warning")
            except Exception as exc:
                on_export_event(_MigrationEvent(phase="export", status="error", message=str(exc)))
                ui.notify(f"Export failed: {exc}", type="negative")
            finally:
                # A finished export keeps both tokens for /migrate, which reads the
                # server's permissions from Discord and then clears them (#1837). Tokens
                # live in the memory-only tab store; suppress in case the task is
                # cancelled before connected() (the tab access would otherwise raise
                # and mask the original exception).
                if not exported:
                    with contextlib.suppress(Exception):
                        _clear_tokens(app.storage.tab, ("discord_token",))

    if _should_auto_export(cached):
        background_tasks.create(_run_export(str(app.storage.tab.get("discord_token", ""))))


# ---------------------------------------------------------------------------
# Screen 3: Validate
# ---------------------------------------------------------------------------


@ui.page("/validate")
def validate_page() -> None:
    """Validate screen — show parsed export summary, warnings, and ETA."""
    ui.add_head_html(_HEAD_HTML)

    storage = app.storage.user
    # Guard on the non-secret setup-complete signal (export_dir + stoat_url are
    # written in the same validate pass as the token). The token itself now lives
    # in the memory-only tab store and is re-checked at /migrate. See Batch 8 / F8b.
    if not storage.get("export_dir") or not storage.get("stoat_url"):
        ui.navigate.to("/")
        return

    export_dir = Path(storage["export_dir"])
    rate_limit: float = float(storage.get("rate_limit", 1.0))

    with ui.column().classes("w-full items-center min-h-screen bg-gray-50 py-10"):
        with ui.element("div").classes("w-full max-w-2xl fade-in"):
            _render_step_indicator(active_step=3)

        with ui.card().classes("w-full max-w-2xl shadow-md fade-in"):
            # Parse export — these are fast synchronous operations
            try:
                exports = parse_export_directory(export_dir)
            except Exception as exc:
                ui.label(f"Failed to parse export: {exc}").classes("text-red-500 font-bold")
                ui.button("Back", on_click=lambda: ui.navigate.to("/")).classes("mt-4")
                return

            if not exports:
                ui.label("No valid DCE JSON files found in the selected folder.").classes(
                    "text-red-500 font-bold"
                )
                ui.button("Back", on_click=lambda: ui.navigate.to("/")).classes("mt-4")
                return

            warnings = validate_export(exports, export_dir)
            status = _validate_status(warnings)

            guild_name = exports[0].guild.name
            ui.label(f"Export: {guild_name}").classes("text-2xl font-bold text-center mt-2")

            ui.chip(status.text, color=status.colour).classes("mx-auto my-2")

            # Summary table
            summary = _compute_summary(exports)
            columns = [
                {"name": "item", "label": "Item", "field": "item", "align": "left"},
                {"name": "count", "label": "Count", "field": "count", "align": "right"},
            ]
            rows = [
                {"item": "Channels", "count": f"{summary['channels']:,}"},
                {"item": "Categories", "count": f"{summary['categories']:,}"},
                {"item": "Roles", "count": f"{summary['roles']:,}"},
                {"item": "Messages", "count": f"{summary['messages']:,}"},
                {"item": "Attachments", "count": f"{summary['attachments']:,}"},
                {
                    "item": "Total attachment size",
                    "count": _format_bytes(int(summary["attachment_bytes"])),
                },
                {"item": "Custom Emoji", "count": f"{summary['custom_emoji']:,}"},
                {"item": "Threads / Forums", "count": f"{summary['threads']:,}"},
            ]
            ui.table(columns=columns, rows=rows).classes("w-full mt-2")

            # ETA estimate
            total_messages = int(summary["messages"])
            eta = _format_eta(total_messages, rate_limit)
            msg_hr = _msgs_per_hour(rate_limit)
            ui.label(f"ETA at {rate_limit:.1f}s/msg ({msg_hr:,} msg/hr): {eta}").classes(
                "text-sm text-gray-600 mt-3"
            )

            # Warnings section
            if warnings:
                with ui.expansion(f"Warnings ({len(warnings)})", icon="warning").classes(
                    "w-full mt-2"
                ):
                    for w in warnings:
                        colour = "red" if w["type"] in _ACKNOWLEDGEABLE_TYPES else "orange"
                        ui.label(w["message"]).classes(f"text-{colour}-600 text-sm py-1")

            if status.reason is not None:
                ui.label(status.reason).classes("text-red-600 text-sm mt-4")
                ack = ui.checkbox("I understand, migrate anyway")
            else:
                ack = None

            # Shown by Start Migration when the engine would stop without a token (#1837).
            needs_token = _needs_discord_token(storage, exports)
            with ui.column().classes("w-full gap-1 mt-4") as token_request:
                ui.label("Ferry needs your Discord token").classes("font-bold text-red-600")
                ui.label(
                    "Ferry will not start yet, because this export does not say who can see "
                    "each channel or thread. Paste your Discord token so Ferry can read that "
                    "from Discord, then press Start Migration again."
                ).classes("text-sm")
                token_input = ui.input(
                    "Discord token", password=True, password_toggle_button=True
                ).classes("w-full")
                ui.label(
                    "Using a user token may violate Discord's ToS. Ferry keeps it in memory "
                    "and clears it when the migration ends. To see how to find it, press Back "
                    "and choose 1-Click Migration."
                ).classes("text-xs text-gray-600")
            token_request.set_visibility(False)

            def _start() -> None:
                # Tab access is safe here: the client is connected during a click.
                tab = app.storage.tab
                entered = str(token_input.value or "").strip()
                if entered:
                    register_secret("discord", entered)
                    tab["discord_token"] = entered
                    storage["discord_server_id"] = exports[0].guild.id
                    token_input.set_value("")
                elif needs_token and not tab.get("discord_token"):
                    token_request.set_visibility(True)
                    return
                ui.navigate.to("/migrate")

            # Navigation buttons
            with ui.row().classes("w-full justify-between mt-6"):
                ui.button("Back", on_click=lambda: ui.navigate.to("/")).classes(
                    "bg-gray-200 text-gray-800"
                )
                start_btn = (
                    ui.button("Start Migration", on_click=_start)
                    .props("color=amber-7 text-color=white unelevated")
                    .classes("font-semibold")
                )
                if ack is not None:
                    # A binding, not an on_change callback: a callback body is more
                    # logic in the one place this design cannot make testable.
                    # bind_from propagates at bind time, so the button starts
                    # disabled without an explicit disable() call.
                    start_btn.bind_enabled_from(ack, "value")

        render_feedback_action(gui_feedback_context("review", storage.get("export_dir")))


# ---------------------------------------------------------------------------
# Screen 3: Migrate
# ---------------------------------------------------------------------------


@ui.page("/migrate")
async def migrate_page() -> None:
    """Migration screen — run the engine, show live phase/progress/log."""
    global _active_migration_task

    ui.add_head_html(_HEAD_HTML)

    storage = app.storage.user
    if not storage.get("export_dir") or not storage.get("stoat_url"):
        ui.navigate.to("/")
        return

    # Tokens live in the memory-only tab store; need a connected client to read it.
    # `client` is captured here so the background tasks below can re-enter its slot;
    # they cannot resolve `ui.context` themselves (issue #123).
    client = ui.context.client
    await client.connected(timeout=_CLIENT_CONNECT_TIMEOUT)

    if _active_migration_task is not None and not _active_migration_task.done():
        with (
            ui.column().classes("w-full items-center min-h-screen bg-gray-50 py-10"),
            ui.card().classes("w-full max-w-xl shadow-md"),
        ):
            ui.label("Migration already running").classes(
                "text-2xl font-bold text-center mt-2 mb-4"
            )
            ui.label(
                "Another page started a migration in this Ferry process. "
                "Wait for it to finish before starting another."
            ).classes("text-gray-600")
            ui.button("Back", on_click=lambda: ui.navigate.to("/")).classes(
                "bg-gray-200 text-gray-800"
            )
        return

    if not app.storage.tab.get("token"):
        # Restart edge: stale non-secret keys on disk but a fresh tab, no token.
        ui.notify("Session expired — re-enter your token", type="warning")
        ui.navigate.to("/")
        return

    # Check for a previous migration state — offer resume or fresh start.
    output_dir = _selected_output_dir(storage)
    previous_state, load_problem = _read_previous_state(output_dir)

    # Flag to gate migration start behind the resume/fresh choice.
    resume_choice_made = asyncio.Event()
    needs_resume_choice = previous_state is not None and not previous_state.is_dry_run
    resume_choice_card: ui.card | None = None

    with ui.column().classes("w-full items-center"):  # noqa: SIM117
        with ui.element("div").classes("w-full max-w-3xl fade-in mt-10 mb-0"):
            _render_step_indicator(active_step=4)

    if load_problem is not None:
        # Saved progress exists but cannot be used. Never start on our own: a fresh
        # start overwrites state.json, so the operator must choose it knowingly.
        with ui.card().classes(
            "w-full max-w-2xl mx-auto mb-4 bg-red-50 border-red-300"
        ) as resume_choice_card:
            ui.label("Saved progress could not be read").classes("text-lg font-bold text-red-800")
            ui.label(load_problem).classes("text-red-700")
            ui.label(
                f"Starting fresh replaces the saved progress in {output_dir / 'state.json'}. "
                "Copy that file somewhere safe first if you may need it."
            ).classes("text-red-700")

            def _start_fresh_anyway() -> None:
                storage["resume"] = False
                resume_choice_made.set()

            ui.button("Start Fresh", on_click=_start_fresh_anyway).classes("bg-gray-400 text-white")
    elif needs_resume_choice:
        with ui.card().classes(
            "w-full max-w-2xl mx-auto mb-4 bg-amber-50 border-amber-300"
        ) as resume_choice_card:
            msgs_done = len(previous_state.message_map)  # type: ignore[union-attr]
            phase = previous_state.current_phase or "unknown"  # type: ignore[union-attr]
            ui.label("Previous migration found").classes("text-lg font-bold text-amber-800")
            ui.label(
                f"Phase: {phase} | Messages: {msgs_done:,} | Errors: {len(previous_state.errors)}"  # type: ignore[union-attr]
            ).classes("text-amber-700")
            with ui.row():

                def _set_resume(val: bool) -> None:
                    storage["resume"] = val
                    resume_choice_made.set()

                ui.button("Resume", on_click=lambda: _set_resume(True)).classes(
                    "bg-amber-600 text-white"
                )
                ui.button("Start Fresh", on_click=lambda: _set_resume(False)).classes(
                    "bg-gray-400 text-white"
                )
    else:
        storage["resume"] = False
        resume_choice_made.set()  # No previous state — start immediately.

    # Build FerryConfig from stored values
    pause_event = asyncio.Event()
    pause_event.set()  # start unpaused
    cancel_event = asyncio.Event()

    config = FerryConfig(
        export_dir=Path(storage["export_dir"]),
        stoat_url=storage["stoat_url"],
        token=app.storage.tab["token"],
        server_id=storage.get("server_id") or None,
        server_name=storage.get("server_name") or None,
        dry_run=bool(storage.get("dry_run", False)),
        message_rate_limit=float(storage.get("rate_limit", 1.0)),
        skip_messages=bool(storage.get("skip_messages", False)),
        skip_emoji=bool(storage.get("skip_emoji", False)),
        skip_reactions=bool(storage.get("skip_reactions", False)),
        skip_threads=bool(storage.get("skip_threads", False)),
        thread_strategy=str(storage.get("thread_strategy", "flatten")),
        output_dir=output_dir,
        resume=bool(storage.get("resume", False)),
        pause_event=pause_event,
        cancel_event=cancel_event,
        skip_export=True,  # Export already done by this point (via /export or offline mode)
        discord_token=app.storage.tab.get("discord_token") or None,
        discord_server_id=storage.get("discord_server_id") or None,
        force_unlock=bool(storage.get("force_unlock", False)),
        **_coerce_advanced_settings(storage),
    )

    # ---------------------------------------------------------------------------
    # Mutable state shared between the UI and the on_event callback
    # ---------------------------------------------------------------------------
    phase_status: dict[str, str] = {p: "pending" for p in PHASE_ORDER}
    phase_chips: dict[str, ui.chip] = {}
    progress_bar: ui.linear_progress
    log_display: ui.log
    messages_sent_label: ui.label
    errors_label: ui.label
    warnings_label: ui.label
    eta_label: ui.label
    pause_btn: ui.button
    cancel_btn: ui.button
    rollback_btn: ui.button
    controls_row: ui.row
    completion_card: ui.card

    messages_sent = 0
    messages_partial = 0
    messages_unresolved = 0
    failed_records = 0
    error_count = 0
    warning_count = 0
    total_messages = 0
    report_completed = False
    report_path: list[Path] = []  # mutable container so the closure can write to it
    feedback_context = gui_feedback_context("setup", storage.get("export_dir"))

    with ui.column().classes("w-full items-center min-h-screen bg-gray-50 py-10"):  # noqa: SIM117
        with ui.card().classes("w-full max-w-xl shadow-md") as migration_conflict_card:
            ui.label("Migration already running").classes(
                "text-2xl font-bold text-center mt-2 mb-4"
            )
            ui.label(
                "Another page started a migration in this Ferry process. "
                "Wait for it to finish before starting another."
            ).classes("text-gray-600")
            ui.button("Back", on_click=lambda: ui.navigate.to("/")).classes(
                "bg-gray-200 text-gray-800"
            )
        migration_conflict_card.set_visibility(False)

        with ui.card().classes("w-full max-w-3xl shadow-md") as migration_card:
            ui.label("Migration Running").classes("text-2xl font-bold text-center mt-2 mb-4")

            # Phase indicator row
            with ui.row().classes("w-full flex-wrap gap-2 justify-center mb-4"):
                for phase in PHASE_ORDER:
                    chip = ui.chip(_PHASE_LABELS.get(phase, phase), color="grey").classes("text-xs")
                    phase_chips[phase] = chip

            # Progress bar
            progress_bar = ui.linear_progress(value=0).classes("w-full")
            progress_bar.props("stripe animated color=blue")

            # Stats row
            with ui.row().classes("w-full justify-between text-sm text-gray-600 mt-2"):
                messages_sent_label = ui.label(
                    "Verified: 0  Partial: 0  Unresolved: 0  Failed records: 0"
                )
                errors_label = ui.label("Errors: 0")
                warnings_label = ui.label("Warnings: 0")
                eta_label = ui.label("ETA: —")

            # Log
            log_display = ui.log(max_lines=500).classes("w-full h-64 font-mono text-xs mt-4")

            # Controls
            with ui.row().classes("w-full justify-end gap-2 mt-4") as controls_row:
                pause_btn = ui.button("Pause", on_click=lambda: _toggle_pause())
                cancel_btn = ui.button("Cancel", on_click=lambda: _confirm_cancel()).classes(
                    "bg-red-600 text-white"
                )

            # Completion card (hidden initially)
            with ui.card().classes("w-full mt-4 hidden") as completion_card:
                completion_title = ui.label("Migration Complete").classes(
                    "text-xl font-bold text-green-600"
                )
                ui.label("").classes("text-sm text-gray-500").bind_text_from(errors_label, "text")
                native_fidelity_label = ui.label("").classes("text-sm text-gray-500")
                native_fidelity_label.set_visibility(False)
                with ui.row().classes("gap-2 mt-2"):
                    open_report_btn = ui.button(
                        "Open Report", on_click=lambda: _open_report()
                    ).classes("bg-green-600 text-white")
                    rollback_btn = ui.button(
                        "Rollback this migration",
                        on_click=lambda: _start_rollback(),
                    ).classes("bg-red-600 text-white")
                    ui.button("Verify", on_click=lambda: _open_tool("/tools/check")).classes(
                        "bg-blue-600 text-white"
                    )
                    ui.button("Repair", on_click=lambda: _open_tool("/tools/repair")).classes(
                        "bg-blue-600 text-white"
                    )

            render_feedback_action(feedback_context)

    # ---------------------------------------------------------------------------
    # Cancel confirmation dialog
    # ---------------------------------------------------------------------------
    with ui.dialog() as cancel_dialog, ui.card():
        ui.label("Are you sure you want to cancel the migration?").classes("font-bold")
        ui.label("Progress has been saved and can be resumed later.").classes(
            "text-sm text-gray-500"
        )
        with ui.row().classes("justify-end gap-2 mt-4"):
            ui.button("Keep running", on_click=cancel_dialog.close)
            ui.button(
                "Cancel migration",
                on_click=lambda: _do_cancel(cancel_dialog),
            ).classes("bg-red-600 text-white")

    # ---------------------------------------------------------------------------
    # Control helpers
    # ---------------------------------------------------------------------------

    def _toggle_pause() -> None:
        if pause_event.is_set():
            # Currently running — pause it
            pause_event.clear()
            pause_btn.set_text("Resume")
            pause_btn.classes(add="bg-amber-500 text-white")
            log_display.push("-- Migration paused --")
        else:
            # Currently paused — resume
            pause_event.set()
            pause_btn.set_text("Pause")
            pause_btn.classes(remove="bg-amber-500 text-white")
            log_display.push("-- Migration resumed --")

    def _confirm_cancel() -> None:
        cancel_dialog.open()

    def _do_cancel(dialog: ui.dialog) -> None:
        dialog.close()
        cancel_event.set()
        cancel_btn.disable()
        log_display.push("-- Cancellation requested, finishing current operation... --")

    def _open_report() -> None:
        if report_path:
            try:
                _open_path(report_path[0])  # report_path[0] is already a Path
            except Exception as exc:
                ui.notify(f"Could not open report: {exc}", type="negative")

    def _show_review_dialog(detail: dict[str, object]) -> None:
        """Show a blocking review dialog with migration summary."""
        with ui.dialog() as review_dialog, ui.card().classes("w-96"):
            ui.label("Pre-Migration Review").classes("text-xl font-bold mb-4")

            with ui.column().classes("gap-1 w-full"):
                ui.label(f"Server: {detail.get('server_name', '')}").classes("font-medium")
                ui.separator()
                items = [
                    ("Roles", detail.get("roles", 0)),
                    ("Categories", detail.get("categories", 0)),
                    ("Channels", detail.get("channels", 0)),
                    ("Emoji", detail.get("emoji", 0)),
                    ("Messages", f"{detail.get('messages', 0):,}"),
                    ("Threads", detail.get("threads", 0)),
                ]
                for label, value in items:
                    with ui.row().classes("justify-between w-full"):
                        ui.label(label)
                        ui.label(str(value)).classes("font-medium")

                perm_text = "Yes" if detail.get("has_permissions") else "No"
                with ui.row().classes("justify-between w-full"):
                    ui.label("Permissions")
                    ui.label(perm_text).classes("font-medium")

                nsfw = detail.get("nsfw_channels", 0)
                if nsfw:
                    with ui.row().classes("justify-between w-full"):
                        ui.label("NSFW Channels")
                        ui.label(str(nsfw)).classes("font-medium")

                warnings_list = detail.get("warnings", [])
                if isinstance(warnings_list, list) and warnings_list:
                    ui.separator()
                    for w in warnings_list:
                        ui.label(f"⚠ {w}").classes("text-amber-600 text-sm")

            ui.separator()
            with ui.row().classes("justify-end gap-2 mt-2"):

                def _cancel() -> None:
                    cancel_event.set()
                    pause_event.set()  # Unblock engine so it can check cancel
                    review_dialog.close()

                def _proceed() -> None:
                    pause_event.set()  # Unblock engine
                    review_dialog.close()

                ui.button("Cancel", on_click=_cancel).classes("bg-gray-400 text-white")
                ui.button("Proceed", on_click=_proceed).classes("bg-blue-600 text-white")

        review_dialog.open()

    def _show_rollback_dialog(summary: object) -> None:
        """Show a blocking rollback confirmation dialog (issue #10).

        ``summary`` is a ``RollbackSummary`` dataclass (passed through
        ``event.detail["summary"]``). Per-suspect checkboxes set
        ``UntrackedSuspectChannel.opted_in``; engine reads that field
        when building the channel-delete task list. Confirm releases
        ``pause_event``; Cancel sets ``cancel_event`` and releases the
        gate so the engine's cancel-check fires.
        """
        # Pull fields off the dataclass with getattr so this works even if
        # the import fails (defensive — the engine should always send a
        # well-formed RollbackSummary).
        suspects = list(getattr(summary, "untracked_ferry_suspect", []) or [])

        with ui.dialog() as rollback_dialog, ui.card().classes("w-[36rem]"):
            ui.label("Pre-Rollback Review").classes("text-xl font-bold mb-2")
            server_name = getattr(summary, "stoat_server_name", "")
            server_id = getattr(summary, "stoat_server_id", "")
            ui.label(f"Server: {server_name} ({server_id})").classes("font-medium")
            ui.separator()

            with ui.column().classes("gap-1 w-full"):
                items = [
                    ("Channels to delete", len(getattr(summary, "channels_to_delete", []))),
                    ("Roles to delete", len(getattr(summary, "roles_to_delete", []))),
                    ("Emoji to delete", len(getattr(summary, "emoji_to_delete", []))),
                    ("Categories to clean", getattr(summary, "categories_to_clean", 0)),
                ]
                for label, value in items:
                    with ui.row().classes("justify-between w-full"):
                        ui.label(label)
                        ui.label(str(value)).classes("font-medium")

                orphans = getattr(summary, "autumn_orphan_count", 0)
                if orphans:
                    with ui.row().classes("justify-between w-full"):
                        ui.label("Autumn orphan uploads (NOT deleted)")
                        ui.label(str(orphans)).classes("font-medium text-amber-600")

                if getattr(summary, "has_failures_from_prior_run", False):
                    ui.label("⚠ Prior-run failures present in state.json").classes(
                        "text-amber-600 text-sm"
                    )

            # Per-item opt-in for untracked-Ferry-suspect channels.
            checkbox_widgets: list[tuple[Any, Any]] = []
            if suspects:
                ui.separator()
                ui.label("Untracked-Ferry-suspect channels").classes("font-bold mt-2")
                ui.label(
                    "Present on Stoat, absent from state.json. "
                    "Opt in per channel to delete; leave unchecked to keep."
                ).classes("text-sm text-gray-600 mb-2")

                # Header row.
                with ui.row().classes("w-full text-xs font-bold text-gray-700"):
                    ui.label("").classes("w-8")
                    ui.label("Name").classes("flex-1")
                    ui.label("Created (UTC)").classes("w-48")
                    ui.label("Stoat ID").classes("w-64")

                for suspect in suspects:
                    name = getattr(suspect, "name", "") or "(no name)"
                    # Display-layer translation: None → "unknown" so users don't see literal "None".
                    created = getattr(suspect, "created_at_iso", None) or "unknown"
                    stoat_id = getattr(suspect, "stoat_id", "")
                    with ui.row().classes("w-full items-center"):
                        cb = ui.checkbox(value=False)
                        ui.label(name).classes("flex-1")
                        ui.label(created).classes("w-48 text-xs")
                        ui.label(stoat_id).classes("w-64 text-xs font-mono")
                        checkbox_widgets.append((cb, suspect))

            ui.separator()
            with ui.row().classes("justify-end gap-2 mt-2"):

                def _cancel() -> None:
                    cancel_event.set()
                    pause_event.set()
                    rollback_dialog.close()

                def _proceed() -> None:
                    # Sync checkbox state back into the suspect dataclasses
                    # so the engine reads opted_in=True when building tasks.
                    for cb_widget, suspect_obj in checkbox_widgets:
                        with contextlib.suppress(Exception):
                            suspect_obj.opted_in = bool(cb_widget.value)
                    pause_event.set()
                    rollback_dialog.close()

                ui.button("Cancel", on_click=_cancel).classes("bg-gray-400 text-white")
                ui.button("Roll back", on_click=_proceed).classes("bg-red-600 text-white")

        rollback_dialog.open()

    # ---------------------------------------------------------------------------
    # Event callback (called from the async engine, on the NiceGUI event loop)
    # ---------------------------------------------------------------------------

    def on_event(event: MigrationEvent) -> None:
        nonlocal messages_sent, error_count, warning_count, total_messages

        phase_status[event.phase] = event.status

        # Guard: if user navigated away, UI elements may be stale.
        with contextlib.suppress(Exception):
            _update_ui(event)

    def _update_ui(event: MigrationEvent) -> None:
        nonlocal messages_sent, messages_partial, messages_unresolved, failed_records
        nonlocal error_count, warning_count, total_messages, report_completed

        if event.phase == "messages" and isinstance(event.detail, dict):
            delivery = event.detail.get("delivery")
            if isinstance(delivery, dict) and all(
                type(delivery.get(key)) is int and delivery[key] >= 0
                for key in ("verified", "partial", "unresolved")
            ):
                messages_sent = delivery["verified"]
                messages_partial = delivery["partial"]
                messages_unresolved = delivery["unresolved"]
        if (
            event.phase in ("messages", "report")
            and event.status == "completed"
            and isinstance(event.detail, dict)
        ):
            remaining = event.detail.get("remaining_failed")
            if type(remaining) is int and remaining >= 0:
                failed_records = remaining
        messages_sent_label.set_text(
            f"Verified: {messages_sent:,}  Partial: {messages_partial:,}  "
            f"Unresolved: {messages_unresolved:,}  Failed records: {failed_records:,}"
        )

        feedback_context.stage = event.phase
        if event.status == "error":
            feedback_context.last_error = event.message

        # Update phase chip colour and text indicator (WCAG 1.4.1)
        chip = phase_chips.get(event.phase)
        if chip is not None:
            colour = _STATUS_COLOUR.get(event.status, "grey")
            chip.props(f"color={colour}")
            base_label = _PHASE_LABELS.get(event.phase, event.phase)
            indicator = {
                "completed": " ✓",
                "error": " ✗",
                "skipped": " —",
                "started": " ●",
                "progress": " ●",
                "warning": " ⚠",
                "confirm": " ?",
            }.get(event.status, "")
            chip.set_text(f"{base_label}{indicator}")

        # Update stats
        match event.status:
            case "progress":
                if event.phase == "messages" and event.total > 0:
                    total_messages = event.total
                    progress = event.current / event.total
                    progress_bar.set_value(progress)
                    remaining = event.total - event.current
                    rate = config.message_rate_limit
                    eta_secs = int(remaining * rate)
                    h, rem = divmod(eta_secs, 3600)
                    m = rem // 60
                    eta_str = f"~{h}h {m}m" if h > 0 else f"~{m}m"
                    eta_label.set_text(f"ETA: {eta_str}")
            case "error":
                error_count += 1
                errors_label.set_text(f"Errors: {error_count}")
            case "warning":
                warning_count += 1
                warnings_label.set_text(f"Warnings: {warning_count}")
            case "completed":
                if event.phase == "report":
                    report_completed = True
                else:
                    # Post-pipeline phases (e.g. "validate_migration") have no
                    # progress slot; _phase_progress returns None for them rather
                    # than crashing on PHASE_ORDER.index().
                    frac = _phase_progress(event.phase)
                    if frac is not None:
                        progress_bar.set_value(frac)
            case "confirm":
                if event.detail:
                    _show_review_dialog(event.detail)
            case "confirm_rollback":
                # Without this arm the GUI silently ignores the confirmation event
                # and the rollback hangs forever on pause_event. Guarded by SC-31.
                if event.detail and "summary" in event.detail:
                    _show_rollback_dialog(event.detail["summary"])

        log_display.push(f"[{event.phase}] {event.status}: {event.message}")

    def _open_tool(route: str) -> None:
        # Stash this migration's output dir so the tool page defaults to it, then
        # jump there. The session token was cleared on completion; #524 lets the
        # tool page take a token when the session store is empty.
        _stash_output_dir(app.storage.user, config.output_dir)
        ui.navigate.to(route)

    def _on_migration_complete() -> None:
        controls_row.classes(add="hidden")
        completion_card.classes(remove="hidden")
        # Find the report file
        report_dir = config.output_dir
        report_file = report_dir / "migration_report.json"
        if report_file.exists():
            report_path.append(report_file)
            open_report_btn.enable()
            try:
                report = json.loads(report_file.read_text(encoding="utf-8"))
                nf = report.get("native_fidelity") or {}
                if nf:
                    native_fidelity_label.set_visibility(True)
                    native_fidelity_label.set_text(
                        f"Native fidelity: slowmode={nf.get('slowmode', 0)}, "
                        f"user_limit={nf.get('user_limit', 0)}, "
                        f"role_icons={nf.get('role_icons', 0)}"
                    )
            except (OSError, ValueError):
                pass
        else:
            open_report_btn.disable()
        progress_bar.set_value(1.0)
        if messages_partial or messages_unresolved or failed_records:
            completion_title.set_text("Migration finished with unresolved messages")
            completion_title.classes(remove="text-green-600", add="text-amber-700")
            ui.notify("Migration finished. Some messages remain unresolved.", type="warning")
        else:
            ui.notify("Migration complete!", type="positive")

    def _on_migration_cancelled() -> None:
        controls_row.classes(add="hidden")
        completion_card.classes(remove="hidden")
        completion_title.set_text("Migration Cancelled")
        completion_title.classes(remove="text-green-600", add="text-yellow-600")
        open_report_btn.disable()
        ui.notify("Migration cancelled. You can roll back the partial migration.", type="warning")

    def _start_rollback() -> None:
        """Launch a rollback in a background task.

        Reuses the page's config + on_event handler. Creates fresh pause/cancel
        events so the rollback's lifecycle is independent of the prior
        migration's. The engine emits ``confirm_rollback`` before any DELETE;
        the existing on_event match arm routes that to ``_show_rollback_dialog``.
        """
        # Fresh events for the rollback's lifecycle.
        new_pause = asyncio.Event()
        new_cancel = asyncio.Event()
        config.pause_event = new_pause
        config.cancel_event = new_cancel
        # Update the closure-captured locals so the dialog's cancel button
        # writes to the rollback's cancel_event, not the migration's.
        nonlocal pause_event, cancel_event
        pause_event = new_pause
        cancel_event = new_cancel

        rollback_btn.disable()

        async def _run() -> None:
            with client:
                # Re-enter the client's slot: ui.notify below needs it, and a
                # background task starts with an empty slot stack (issue #123).
                try:
                    state = load_state(config.output_dir)
                    await run_rollback(config, state, exports=[], on_event=on_event)
                    ui.notify("Rollback complete!", type="positive")
                except (MigrationError, StateError) as exc:
                    log_display.push(f"[ERROR] Rollback failed: {exc}")
                    ui.notify(f"Rollback failed: {exc}", type="negative")
                except Exception as exc:
                    log_display.push(f"[ERROR] Unexpected error: {exc}")
                    ui.notify(f"Unexpected error: {exc}", type="negative")
                finally:
                    rollback_btn.enable()

        background_tasks.create(_run())

    # ---------------------------------------------------------------------------
    # Start migration in background
    # ---------------------------------------------------------------------------

    async def _run() -> None:
        global _active_migration_task

        # Wait for the user to choose Resume or Start Fresh before starting.
        await resume_choice_made.wait()

        current_task = asyncio.current_task()
        assert current_task is not None
        if _active_migration_task is not None and not _active_migration_task.done():
            with client:
                if resume_choice_card is not None:
                    resume_choice_card.set_visibility(False)
                migration_card.set_visibility(False)
                migration_conflict_card.set_visibility(True)
            return
        _active_migration_task = current_task

        with client:
            # Same slot re-entry as the rollback task above: ui.notify is
            # unreachable from a bare background task (issue #123).
            # Rebuild config with the final resume choice.
            config.resume = bool(storage.get("resume", False))

            if _resume_incremental_conflict(storage):
                log_display.push(
                    "[ERROR] Resume and incremental cannot both be set. Uncheck one and re-run."
                )
                ui.notify("Resume and incremental cannot both be set.", type="negative")
                _clear_tokens(app.storage.tab, _SESSION_TOKEN_KEYS)
                return

            try:
                await run_migration(config, on_event=on_event)
                if config.cancel_event and config.cancel_event.is_set():
                    _on_migration_cancelled()
                elif report_completed:
                    _on_migration_complete()
            except PermissionSafetyError as exc:
                message = sanitize_secrets(str(exc))
                feedback_context.last_error = message
                log_display.push(f"[ERROR] {message}")
                for problem in exc.outcome.problems:
                    log_display.push(sanitize_secrets(problem.guidance))
                completion_card.classes(add="hidden")
                pause_btn.disable()
                cancel_btn.disable()
                errors_label.set_text(f"Errors: {error_count} (FAILED)")
                ui.notify(message, type="negative")
            except StateError as exc:
                storage["resume"] = False
                feedback_context.last_error = str(exc)
                log_display.push(
                    f"[ERROR] Could not load previous state: {exc}. "
                    "The resume flag has been cleared. "
                    "Re-run to start a fresh migration."
                )
                ui.notify(
                    f"State error: {exc}. Re-run to start fresh.",
                    type="negative",
                )
            except MigrationError as exc:
                feedback_context.last_error = str(exc)
                log_display.push(f"[ERROR] Migration failed: {exc}")
                errors_label.set_text(f"Errors: {error_count} (FAILED)")
                ui.notify(f"Migration failed: {exc}", type="negative")
            except Exception as exc:
                feedback_context.last_error = str(exc)
                log_display.push(f"[ERROR] Unexpected error: {exc}")
                ui.notify(f"Unexpected error: {exc}", type="negative")
            finally:
                # Terminal owner of session-token cleanup, for BOTH offline and
                # orchestrated modes, on success AND error. (Offline mode never
                # visits /export, so its finally is the only cleanup point.) Tokens
                # live in the memory-only tab store; clearing here is good hygiene
                # (immediate, rather than waiting for the tab to close). Safe because
                # this runs AFTER run_migration returns: config already holds its own
                # token copy (a plain str), the engine never reads app.storage, and
                # the only in-_run storage read (config.resume, above) has already
                # completed. Do NOT move token reads below this. Suppress for parity
                # with the export finally: if the tab closed during a long migration,
                # this background task's tab access would otherwise raise on the now-
                # disconnected client (the token is memory-only — never on disk).
                with contextlib.suppress(Exception):
                    _clear_tokens(app.storage.tab, _SESSION_TOKEN_KEYS)
                # Force unlock lasts one run: clear it from the persisted user store.
                with contextlib.suppress(Exception):
                    storage.pop("force_unlock", None)

    task = background_tasks.create(_run())

    def _release_guard(done_task: asyncio.Task[Any]) -> None:
        global _active_migration_task
        if _active_migration_task is done_task:
            _active_migration_task = None

    task.add_done_callback(_release_guard)

    def _cancel_abandoned_before_start() -> None:
        if not resume_choice_made.is_set():
            task.cancel()

    client.on_delete(_cancel_abandoned_before_start)


# ---------------------------------------------------------------------------
# Native window lifecycle
# ---------------------------------------------------------------------------

# Each rung of the teardown ladder waits at most this long. A healthy teardown was
# measured at ~16ms; this budget only bites when a child is wedged, and it must stay
# small because macOS escalates a force-quit SIGTERM to SIGKILL within seconds.
_TEARDOWN_JOIN_TIMEOUT = 0.5


def _terminate_children(
    children: Sequence[Any],
    window: Any | None,
    join_timeout: float = _TEARDOWN_JOIN_TIMEOUT,
) -> None:
    """Tear down the native window child: destroy -> terminate -> kill, all bounded.

    Idempotent: returns immediately when no child is alive, *without touching the
    window proxy*. That precondition matters because NiceGUI's ``check_shutdown``
    thread closes the proxy's method queues as soon as the server stops, so an
    unconditional ``destroy()`` would raise on every healthy shutdown.

    ``children`` and ``window`` are injected so the ladder is testable without a real
    window; :func:`_teardown_native_window` supplies the production values.
    """
    alive = [child for child in children if child.is_alive()]
    if not alive:
        return

    # Rung 1: the supported path. NiceGUI's own app.shutdown() closes the window this
    # way, and the child's method-executor thread keeps polling every 16ms even while
    # its Cocoa main thread is parked.
    if window is not None:
        try:
            window.destroy()
        except Exception:  # noqa: BLE001 - a closed queue must not abort the ladder
            logger.debug("native window destroy() failed", exc_info=True)
        for child in alive:
            child.join(timeout=join_timeout)
        alive = [child for child in alive if child.is_alive()]
        if not alive:
            return

    # Rung 2: SIGTERM, which is sufficient in practice (measured: child gone in 16ms).
    for child in alive:
        try:
            child.terminate()
        except Exception:  # noqa: BLE001 - best effort; rung 3 is the backstop
            logger.debug("terminate() failed for pid %s", child.pid, exc_info=True)
    for child in alive:
        child.join(timeout=join_timeout)
    alive = [child for child in alive if child.is_alive()]
    if not alive:
        return

    # Rung 3: SIGKILL. A belt rather than a measured necessity -- but a child that
    # outlives this ladder would hang the interpreter in multiprocessing's atexit
    # join, which has no timeout at all.
    for child in alive:
        try:
            child.kill()
        except Exception:  # noqa: BLE001 - nothing left to escalate to
            logger.debug("kill() failed for pid %s", child.pid, exc_info=True)
    for child in alive:
        child.join(timeout=join_timeout)

    survivors = [child.pid for child in alive if child.is_alive()]
    if survivors:
        logger.warning("native window child(ren) survived teardown: %s", survivors)


def _teardown_native_window() -> None:
    """Tear down everything alive at shutdown -- today, only the native window child.

    ``active_children()`` is deliberately broad: NiceGUI's native mode creates exactly one
    ``mp.Process`` (the window), and ``nicegui.run``'s process pool spawns workers only on
    the first ``run.cpu_bound`` call, which Ferry never makes. If that ever changes, this
    must filter, or pool workers will be killed ahead of NiceGUI's own ``run.tear_down()``.


    Never raises. Both call sites are shutdown paths -- ``app.on_shutdown`` (where an
    exception would propagate into uvicorn's lifespan shutdown and skip NiceGUI's
    remaining handlers) and the ``finally:`` in :func:`_run_gui` (where it would mask
    whatever exception was already unwinding). The inner ladder guards the calls it
    makes on the window and the children; this guards everything else, including
    ``active_children()``, ``is_alive()`` and ``join()``.
    """
    try:
        _terminate_children(
            multiprocessing.active_children(),
            getattr(app.native, "main_window", None),
        )
    except Exception:  # noqa: BLE001 - a shutdown path must not raise
        logger.warning("native window teardown failed", exc_info=True)


async def _teardown_native_window_async() -> None:
    """Async wrapper for ``app.on_shutdown``, so the joins never block the event loop."""
    await asyncio.to_thread(_teardown_native_window)


def _folder_dialog_type() -> int:
    """Resolve pywebview's folder-dialog constant.

    Resolved lazily, never at import time: ``webview`` is an unbound name when the
    optional dependency is missing. Prefers ``FileDialog.FOLDER``; falls back to the
    deprecated ``FOLDER_DIALOG`` because pyproject floors pywebview at >=5.0.
    """
    file_dialog = getattr(webview, "FileDialog", None)
    if file_dialog is not None:
        return int(file_dialog.FOLDER)
    return int(webview.FOLDER_DIALOG)


async def _pick_folder(window: Any | None) -> str | None:
    """Ask the native window for a folder; None when unavailable or cancelled.

    Must go through NiceGUI's ``WindowProxy`` (``app.native.main_window``), which
    marshals the call to the child over the method queue. ``webview.windows`` is always
    empty in this process -- the window is created in another one -- so the previous
    ``webview.windows[0]`` could only ever raise IndexError.
    """
    if window is None:
        return None
    try:
        result = await window.create_file_dialog(_folder_dialog_type())
    except Exception:  # noqa: BLE001 - a dead window must not break the page
        logger.debug("native folder dialog failed", exc_info=True)
        return None
    if not result:
        return None
    return str(result[0])


# ---------------------------------------------------------------------------
# Renderer fallback (issue #128)
# ---------------------------------------------------------------------------

# One source for the address, so the fallback cannot point somewhere the server is not.
_HOST = "127.0.0.1"
_PORT = 8765
_URL = f"http://{_HOST}:{_PORT}"
# The loopback names a local page or the native window can use. The port is read at
# call time from _PORT, which the native-startup harness and tests patch.
_LOOPBACK_NAMES: frozenset[str] = frozenset({_HOST, "127.0.0.1", "localhost", "[::1]"})

_RENDERER_DEAD_ROUTE = "/_ferry/renderer-dead"

# NiceGUI's interface is built from ES modules. When the window's engine cannot run them
# the app never starts, and the user gets a blank window with no way out (#128).
#
# Two things still work in that engine, and they are what this uses:
#   - plain HTML and CSS render, so we can say what happened;
#   - ordinary (non-module) JavaScript runs, so the page can tell us it is broken.
#
# A link is NOT enough: measured against a real window, clicking one navigates the dead
# window itself rather than reaching the system browser. So the page reports itself and
# Python opens the browser.
_FALLBACK_BODY = f"""
<div id="ferry-no-window">
  <div style="max-width:34rem">
    <h1 style="font-size:1.5rem;margin:0 0 .75rem">Ferry could not draw its window</h1>
    <p style="margin:0 0 .75rem">This computer could not start the display Ferry uses for
       its own window. Ferry itself is running normally.</p>
    <p style="margin:0">Opening it in your browser instead. If nothing happens, go to
       <strong>{_URL}</strong></p>
  </div>
</div>
"""

# The classic script is deliberately written in old JavaScript: `var`, `function` and
# XMLHttpRequest, all of which predate ES modules by about a decade. `fetch` and arrow
# functions would defeat the point, because the engine that fails here is the old one.
#
# The module script cancels both. A working window therefore reports nothing and shows
# nothing, and a slow window cancels as soon as it starts, so there is no timer to tune
# and no way to fire on a machine that was merely slow.
_FALLBACK_HEAD = f"""
<style>
  #ferry-no-window {{
    position: fixed; inset: 0; z-index: 2147483647;
    display: flex; justify-content: center; align-items: center; text-align: center;
    background: #fff; color: #222; font-family: system-ui, sans-serif; padding: 2rem;
    opacity: 0; animation: ferry-no-window-reveal 0s 1s forwards;
    /* Invisible for its first second, and full-screen, so it would otherwise swallow an
       early click on a window that is about to work. Interactive only once revealed. */
    pointer-events: none;
  }}
  @keyframes ferry-no-window-reveal {{ to {{ opacity: 1; pointer-events: auto; }} }}
  /* NiceGUI's own wording ("does not support ES modules") means nothing to a Ferry
     user, who is not in a browser and cannot choose one. Hide it, but leave the element
     in place: its `#esm-fallback ~ *` rule is what keeps the broken app hidden. */
  #esm-fallback {{ visibility: hidden !important; }}
</style>
<script>
  window.__ferryRendererCheck = setTimeout(function () {{
    var x = new XMLHttpRequest();
    x.open("GET", "{_RENDERER_DEAD_ROUTE}", true);
    x.send();
  }}, 1000);
</script>
<script type="module">
  clearTimeout(window.__ferryRendererCheck);
  document.getElementById("ferry-no-window")?.remove();
</script>
"""

_active_native_launcher: ScopedNativeLauncher | None = None


def _native_enabled() -> bool:
    """Whether Ferry should draw its own window.

    ``FERRY_NO_NATIVE`` is the escape hatch for a machine whose window renderer is
    broken. It has to be an environment variable rather than a command-line flag: a
    double-clicked frozen executable has no arguments to read (see ``core/entry.py``).
    """
    return _HAS_WEBVIEW and not os.environ.get("FERRY_NO_NATIVE")


def _native_controls_available() -> bool:
    """Whether a live native window still accepts folder-picker calls."""
    return _native_enabled() and (
        _active_native_launcher is None or _active_native_launcher.native_controls_available
    )


def _install_renderer_fallback(fallback: BrowserFallback) -> None:
    """Teach every page to report a renderer that cannot run the interface."""

    @app.get(_RENDERER_DEAD_ROUTE)
    def _renderer_dead() -> dict[str, str]:
        if fallback.request("The native window could not run Ferry's interface"):
            return {"status": "ok"}
        return {"status": "already-opened"}

    ui.add_body_html(_FALLBACK_BODY, shared=True)
    ui.add_head_html(_FALLBACK_HEAD, shared=True)


# ---------------------------------------------------------------------------
# Host header allowlist (issue #964)
# ---------------------------------------------------------------------------


def _allowed_host_headers() -> frozenset[str]:
    """Every Host value a local page or the native window can legitimately send."""
    return frozenset(
        value for name in _LOOPBACK_NAMES for value in (name.lower(), f"{name.lower()}:{_PORT}")
    )


def _allowed_origins() -> frozenset[str]:
    """Origins Ferry's own page and native window send: http, a loopback name, the GUI port.

    A port-less origin is a page on port 80 of this machine, never Ferry (#1700).
    """
    return frozenset(f"http://{name.lower()}:{_PORT}" for name in _LOOPBACK_NAMES)


class _LoopbackHostGuard:
    """Reject any HTTP or websocket request whose Host or Origin is not Ferry's own.

    DNS rebinding: a hostile site re-resolves its own name to 127.0.0.1, and the browser
    then sends requests to this listener with ``Host: evil.example:8765``. Binding to
    loopback does not stop that, because the browser itself is the local peer.

    Starlette's ``TrustedHostMiddleware`` is not used here: it compares only the text
    before the first colon, so it ignores the port and cannot match ``[::1]:8765``. This
    matches the whole header against an exact set instead.
    """

    def __init__(self, asgi_app: Any) -> None:
        self.app = asgi_app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        kind = scope["type"]
        if kind not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        host = b""
        origin: bytes | None = None
        for key, value in scope.get("headers", ()):
            if key == b"host":
                host = value
            elif key == b"origin":
                origin = value
        host_ok = host.decode("latin-1").lower() in _allowed_host_headers()
        # No Origin: same-origin navigations and non-browser clients. `null` and any
        # other site are refused (#1295): NiceGUI's Socket.IO server allows any origin.
        origin_ok = origin is None or origin.decode("latin-1").lower() in _allowed_origins()
        if host_ok and origin_ok:
            await self.app(scope, receive, send)
            return
        if kind == "websocket":
            # Closing before accept makes the server answer the handshake with a 403.
            await send({"type": "websocket.close", "code": 1008})
            return
        body = b"Invalid host header" if not host_ok else b"Invalid origin header"
        await send(
            {
                "type": "http.response.start",
                "status": 400,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def _install_host_guard() -> None:
    """Put the Host and Origin allowlists in front of every route, outermost.

    NiceGUI adds its session and request-tracking middleware inside ``Server.run``,
    after this call, and Starlette puts the last-added middleware outermost. The
    request-tracking layer writes a session id on every request, so a guard left
    inside it would still hand a refused request a cookie and a user storage entry.
    Starlette builds the stack once, on the first ASGI call, so the guard is moved
    to the front at that moment. A startup hook would be too late: the first call
    is the lifespan scope, and the stack already exists when startup handlers run.
    """
    # `Middleware.cls` is typed as a factory, so compare it as a plain object.
    registered: list[object] = [m.cls for m in app.user_middleware]
    if _LoopbackHostGuard not in registered:
        app.add_middleware(_LoopbackHostGuard)
    if getattr(app.build_middleware_stack, "_ferry_guard_first", False):
        return
    original = app.build_middleware_stack

    def build_with_guard_first() -> Any:
        # Read the list now: tests rebind it. Move, never insert.
        current = app.user_middleware
        classes: list[object] = [m.cls for m in current]
        if _LoopbackHostGuard in classes:
            guard = current[classes.index(_LoopbackHostGuard)]
            current[:] = [
                guard,
                *(m for m, c in zip(current, classes, strict=True) if c is not _LoopbackHostGuard),
            ]
        return original()

    build_with_guard_first._ferry_guard_first = True  # type: ignore[attr-defined]  # marks the wrapper so a second install is a no-op
    app.build_middleware_stack = build_with_guard_first  # type: ignore[method-assign]  # Starlette calls it through the instance


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _run_gui(secret: str | None = None) -> None:
    """Start the UI and guarantee native cleanup and scoped launcher restoration."""
    global _active_native_launcher
    if secret is None:
        secret = os.environ.get("FERRY_STORAGE_SECRET", secrets.token_hex(32))
    native_requested = _native_enabled()
    _install_host_guard()
    fallback: BrowserFallback | None = None
    launcher: ScopedNativeLauncher | None = None
    native = native_requested
    show = True

    if native_requested:
        fallback = BrowserFallback(_URL, app, webbrowser.open)
        launcher = ScopedNativeLauncher(app, _URL, fallback)
        _active_native_launcher = launcher
        native = launcher.native_requested
        show = False
        _install_renderer_fallback(fallback)
        app.on_startup(fallback.on_startup)
        app.on_startup(launcher.on_startup)
        app.on_shutdown(fallback.on_shutdown)
        app.on_shutdown(launcher.on_shutdown)
        app.on_shutdown(_teardown_native_window_async)

    activation = launcher.activation() if launcher is not None else contextlib.nullcontext()
    try:
        with activation:
            ui.run(
                title="Discord Ferry",
                host=_HOST,
                port=_PORT,
                native=native,
                show=show,
                reload=False,
                storage_secret=secret,
                reconnect_timeout=10.0,
                timeout_graceful_shutdown=1,
                proxy_headers=False,
            )
    finally:
        # Covers what the lifespan hook cannot: uvicorn's force_exit path (double
        # Ctrl-C) and a failure during startup. Without it a surviving daemon child
        # would hang the interpreter in multiprocessing's atexit join, which has no
        # timeout -- a hung Ferry still holding port 8765, worse than an orphan.
        if native_requested:
            if fallback is not None:
                fallback.stop()
            _teardown_native_window()
        if launcher is not None:
            launcher.close()
        _active_native_launcher = None


def main() -> None:
    """Launch the NiceGUI local web UI."""
    # MUST be the first statement. PyInstaller's rthook only rebinds
    # multiprocessing.freeze_support(); the diversion to spawn_main happens when it is
    # called, and NiceGUI only calls it deep inside ui.run(). Without this, the frozen
    # window child re-runs everything above ui.run() before diverting.
    multiprocessing.freeze_support()

    # Immediately after freeze_support(), which has already diverted the pywebview
    # spawn child. Arguments reach the CLI only when this process is frozen AND a
    # console is available. See core/entry.py for why both.
    if entry.should_run_cli(sys.argv):
        entry.run_cli()  # never returns

    # AFTER freeze_support(), never before. In the FROZEN build the PyInstaller
    # bootloader re-runs this entry script for the native-window child process, so
    # main() executes from the top and freeze_support() is what exits early -- put
    # configure_logging() above it and both processes open the same
    # RotatingFileHandler, which on Windows is a file lock. (In a non-frozen run the
    # spawn child never reaches main() at all, so the ordering is merely inert
    # there, not wrong.)
    configure_logging()
    layout = _configure_gui_storage()
    lock = _acquire_gui_storage_lock(layout.root)

    try:
        _ensure_gui_port_available()
        _scrub_historical_gui_records(layout.root)
        _cleanup_default_gui_storage(layout.root / "default-session")
        _run_gui(layout.secret)
    except KeyboardInterrupt:
        # Two routine sources, not just a stray Ctrl-C: uvicorn re-raises a captured
        # SIGINT after restoring the default handler, and NiceGUI's check_shutdown thread
        # calls _thread.interrupt_main() ~0-100ms after the window closes -- so even a
        # clean window close can land here. Measured behaviour today is that neither
        # surfaces as a KeyboardInterrupt (the app exits 0); this is the defensive path
        # for when one does, and 130 is the conventional SIGINT status.
        raise SystemExit(130) from None
    finally:
        _release_gui_storage_lock(lock)


if __name__ == "__main__":
    main()
