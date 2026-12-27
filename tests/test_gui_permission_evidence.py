"""The desktop app must carry Discord permission evidence into the migration (issue #1837).

The migration refuses to create channels without knowing who could see them on Discord.
The app dropped the Discord token after the export, so a first migration always stopped
there. These tests drive the real pages and the real engine up to that check.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from aioresponses import aioresponses
from nicegui import ui

from discord_ferry.discord.client import DISCORD_API
from discord_ferry.discord.metadata import load_discord_metadata, save_discord_metadata
from discord_ferry.state import MigrationState, save_state
from tests.test_metadata_refresh import (
    BASE,
    CHANNEL,
    GUILD,
    channel_payload,
    role_payload,
    valid_metadata,
)

if TYPE_CHECKING:
    from nicegui.testing import User

pytestmark = pytest.mark.nicegui_main_file("tests/nicegui_app.py")

DISCORD = "synthetic-discord-value"
STOAT = "synthetic-stoat-value"
ASK = "Ferry needs your Discord token"
MISSING = "no permission details"
FIXTURE = Path(__file__).parent / "fixtures" / "simple_channel.json"


def _write_export(folder: Path, **channel: Any) -> None:
    data = json.loads(FIXTURE.read_text())
    data["guild"]["id"], data["channel"]["id"] = GUILD, CHANNEL
    data["channel"].update(channel)
    folder.mkdir(exist_ok=True)
    (folder / "channel.json").write_text(json.dumps(data))


def _seed(store: dict[str, object], tmp_path: Path, mode: str) -> Path:
    output = tmp_path / "output"
    output.mkdir()
    store.update(
        {
            "mode": mode,
            "export_dir": str(tmp_path / "export"),
            "output_dir": str(output),
            "discord_server_id": GUILD if mode == "orchestrated" else "",
            "stoat_url": "https://stoat.invalid",
        }
    )
    return output


def _discord(remote: aioresponses) -> None:
    remote.get(BASE, payload={"id": GUILD, "name": "source"}, repeat=True)
    remote.get(BASE + "/roles", payload=role_payload(), repeat=True)
    remote.get(BASE + "/channels", payload=channel_payload(), repeat=True)
    facts = {"name": "x", "guild_id": GUILD, "nsfw": False, "permission_overwrites": []}
    remote.get(f"{DISCORD_API}/channels/{CHANNEL}", payload={**facts, "id": CHANNEL, "type": 0})
    remote.get(
        f"{DISCORD_API}/channels/444",
        payload={
            **facts,
            "id": "444",
            "type": 11,
            "parent_id": CHANNEL,
            "thread_metadata": {"archived": False, "locked": False},
        },
    )


async def _migrate_from_validate(user: User) -> None:
    """Start the migration and accept the review every fresh run asks for."""
    await user.should_see("Start Migration", retries=20)
    user.find(kind=ui.button, content="Start Migration").click()
    await user.should_see("Pre-Migration Review", retries=20)
    user.find("Proceed").click()
    # Nothing answers for Stoat here, so an accepted source still ends in a failure.
    await user.should_see("(FAILED)", retries=20)


@pytest.mark.parametrize("route", ["fresh export", "cached export"])
async def test_one_click_migration_reads_permissions_from_discord(
    user: User,
    tmp_path: Path,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    route: str,
) -> None:
    output = _seed(user_store, tmp_path, "orchestrated")
    tab_store.update({"token": STOAT, "discord_token": DISCORD})
    export = tmp_path / "export"
    if route == "cached export":
        _write_export(export)

    async def dce(*_args: object) -> None:
        _write_export(export)

    with (
        patch("discord_ferry.exporter.validate_discord_token", new=AsyncMock()),
        patch("discord_ferry.exporter.get_dce_path", return_value=tmp_path / "dce"),
        patch("discord_ferry.exporter.run_dce_export", new=dce),
        aioresponses() as remote,
    ):
        _discord(remote)
        await user.open("/export")
        if route == "cached export":
            await user.should_see("Found cached exports")
            user.find("Use Cached").click()
        await _migrate_from_validate(user)

    await user.should_not_see(MISSING)
    saved = load_discord_metadata(output)
    assert saved is not None
    assert saved.permission_source is not None
    assert tab_store == {}


async def test_refreshed_permissions_let_a_cached_export_continue(
    user: User,
    tmp_path: Path,
    user_store: dict[str, object],
    tab_store: dict[str, object],
) -> None:
    """The recovery route: refresh clears the token, and the saved evidence is enough."""
    _seed(user_store, tmp_path, "orchestrated")
    tab_store.update({"token": STOAT, "discord_token": DISCORD})
    _write_export(tmp_path / "export")
    with aioresponses() as remote:
        _discord(remote)
        await user.open("/export")
        await user.should_see("Refresh source permissions")
        user.find("Refresh source permissions").click()
        await user.should_see("Source permission metadata refreshed")
        user.find("Use Cached").click()
        await _migrate_from_validate(user)

    await user.should_not_see(MISSING)


@pytest.mark.parametrize("content", ["channel", "thread"])
async def test_own_export_asks_for_the_token_before_the_migration_starts(
    user: User,
    tmp_path: Path,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    content: str,
) -> None:
    """An export made outside Ferry has no saved permissions, so the page asks first."""
    output = _seed(user_store, tmp_path, "offline")
    tab_store.update({"token": STOAT})
    _write_export(tmp_path / "export")
    if content == "thread":
        # Saved channel permissions are not enough for a thread: its facts are read live.
        save_discord_metadata(valid_metadata(), output)
        _write_export(tmp_path / "export", id="444", type=11, name="a thread", categoryId=CHANNEL)
    with aioresponses() as remote:
        _discord(remote)
        await user.open("/validate")
        user.find(kind=ui.button, content="Start Migration").click()
        await user.should_see(ASK)
        await user.should_not_see("Migration Running")
        assert remote.requests == {}

        user.find(kind=ui.input, content="Discord token").type(DISCORD)
        await _migrate_from_validate(user)

    await user.should_not_see(MISSING)
    await user.should_not_see("with a Discord token")
    saved = load_discord_metadata(output)
    assert saved is not None
    assert saved.permission_source is not None
    assert ("444" in saved.permission_source.covered_channel_ids) is (content == "thread")
    assert DISCORD not in json.dumps(user_store)
    assert tab_store == {}


@pytest.mark.parametrize("case", ["saved permissions", "dry run", "skipped threads"])
async def test_start_does_not_ask_when_no_token_is_needed(
    user: User,
    tmp_path: Path,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    output = _seed(user_store, tmp_path, "offline")
    tab_store.update({"token": STOAT})
    _write_export(tmp_path / "export")
    if case == "dry run":
        user_store["dry_run"] = True
    else:
        save_discord_metadata(valid_metadata(), output)
    if case == "skipped threads":
        user_store["skip_threads"] = True
        _write_export(tmp_path / "export", id="444", type=11, name="a thread", categoryId=CHANNEL)
    monkeypatch.setattr("discord_ferry.gui.run_migration", AsyncMock())
    await user.open("/validate")
    user.find(kind=ui.button, content="Start Migration").click()
    await user.should_see("Migration Running")


async def test_saved_permissions_of_another_server_do_not_count(
    user: User,
    tmp_path: Path,
    user_store: dict[str, object],
    tab_store: dict[str, object],
) -> None:
    output = _seed(user_store, tmp_path, "offline")
    tab_store.update({"token": STOAT})
    save_discord_metadata(valid_metadata(), output)
    _write_export(tmp_path / "export")
    file = output / "discord_metadata.json"
    file.write_text(file.read_text().replace(f'"{GUILD}"', '"999"'))
    await user.open("/validate")
    user.find(kind=ui.button, content="Start Migration").click()
    await user.should_see(ASK)
    await user.should_not_see("Migration Running")


async def test_refused_resume_with_incremental_clears_both_tokens(
    user: User,
    tmp_path: Path,
    user_store: dict[str, object],
    tab_store: dict[str, object],
) -> None:
    """This early exit never reaches the engine, so it clears the kept tokens itself."""
    output = _seed(user_store, tmp_path, "orchestrated")
    tab_store.update({"token": STOAT, "discord_token": DISCORD})
    user_store["incremental"] = True
    save_state(MigrationState(), output)
    await user.open("/migrate")
    await user.should_see("Previous migration found")
    user.find(kind=ui.button, content="Resume").click()
    await user.should_see("Resume and incremental cannot both be set")
    assert tab_store == {}
