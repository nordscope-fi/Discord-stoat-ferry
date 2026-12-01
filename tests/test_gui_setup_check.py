"""Setup page connection check and field validation (#1668)."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from aioresponses import aioresponses
from nicegui import ui
from nicegui.elements.input import Input

from discord_ferry.migrator.connection_check import CHECK_ORDER, CheckResult, CheckStatus

if TYPE_CHECKING:
    from nicegui.testing import User

pytestmark = pytest.mark.nicegui_main_file("tests/nicegui_app.py")


@pytest.fixture(autouse=True)
def _no_check_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    """The in-flight flag is process-wide, so every test starts and ends with it clear."""
    monkeypatch.setattr("discord_ferry.gui._CHECK_IN_FLIGHT", {"value": False})


def _input(user: User, label: str) -> Input:
    for element in user.find(label).elements:
        if isinstance(element, Input):
            return element
    raise AssertionError(f"no Input with label {label!r}")


def _all(status: CheckStatus, reason: str = "ok") -> list[CheckResult]:
    return [CheckResult(name, status, reason) for name in CHECK_ORDER]


async def test_button_renders_every_result(user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fake(*_args: Any) -> list[CheckResult]:
        return _all("passed", "fine")

    monkeypatch.setattr("discord_ferry.gui.check_connection", _fake)
    await user.open("/")
    user.find("Check connection").click()
    await user.should_see("Stoat address: fine")
    await user.should_see("Discord server access: fine")


async def test_failed_check_leaves_continue_enabled(
    user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _fake(*_args: Any) -> list[CheckResult]:
        return _all("failed", "bad")

    monkeypatch.setattr("discord_ferry.gui.check_connection", _fake)
    await user.open("/")
    user.find("Check connection").click()
    await user.should_see("Stoat token: bad")
    assert all(element.enabled for element in user.find("Continue").elements)


async def test_tokens_registered_before_the_check(
    user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    monkeypatch.setattr(
        "discord_ferry.gui.register_secret", lambda name, _value, **_kw: order.append(name)
    )

    async def _fake(*_args: Any) -> list[CheckResult]:
        order.append("check")
        return _all("passed")

    monkeypatch.setattr("discord_ferry.gui.check_connection", _fake)
    await user.open("/")
    _input(user, "Stoat user token").set_value("stoat-secret")
    _input(user, "Discord token").set_value("discord-secret")
    user.find("Check connection").click()
    await user.should_see("Stoat address: ok")
    assert order == ["setup-check-stoat", "setup-check-discord", "check"]
    labels = [element.text for element in user.find(kind=ui.label).elements]
    assert labels
    assert not any("stoat-secret" in text or "discord-secret" in text for text in labels)


async def test_two_rapid_presses_start_one_check(
    user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0
    release = asyncio.Event()

    async def _fake(*_args: Any) -> list[CheckResult]:
        nonlocal calls
        calls += 1
        await release.wait()
        return _all("passed")

    monkeypatch.setattr("discord_ferry.gui.check_connection", _fake)
    await user.open("/")
    button = user.find("Check connection")
    button.click()
    button.click()
    await asyncio.sleep(0.05)
    release.set()
    await user.should_see("Stoat address: ok")
    assert calls == 1


async def test_results_cleared_when_a_field_changes(
    user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _fake(*_args: Any) -> list[CheckResult]:
        return _all("passed")

    monkeypatch.setattr("discord_ferry.gui.check_connection", _fake)
    await user.open("/")
    user.find("Check connection").click()
    await user.should_see("Stoat address: ok")
    _input(user, "Stoat user token").set_value("changed")
    await user.should_not_see("Stoat address: ok")


async def test_late_result_for_old_values_is_discarded(
    user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = asyncio.Event()

    async def _fake(*_args: Any) -> list[CheckResult]:
        await release.wait()
        return _all("passed")

    monkeypatch.setattr("discord_ferry.gui.check_connection", _fake)
    await user.open("/")
    user.find("Check connection").click()
    await asyncio.sleep(0.05)
    _input(user, "Stoat user token").set_value("changed")
    release.set()
    await asyncio.sleep(0.1)
    await user.should_not_see("Stoat address: ok")


async def test_cleared_required_field_shows_a_message(user: User) -> None:
    await user.open("/")
    token = _input(user, "Stoat user token")
    token.set_value("abc")
    token.set_value("")
    assert token.error == "Enter your Stoat token"
    token.set_value("abc")
    assert token.error is None


def _offline_mode(user: User) -> None:
    for element in user.find(kind=ui.toggle).elements:
        if "offline" in element.options:
            element.set_value("offline")
            return
    raise AssertionError("no migration mode toggle")


FIXTURES = Path(__file__).parent / "fixtures"


async def _folder_error(user: User, path: str) -> str | None:
    await user.open("/")
    _offline_mode(user)
    field = _input(user, "Export folder path")
    field.set_value(path)
    await asyncio.sleep(0.8)
    return field.error


async def test_missing_folder(user: User, tmp_path: Path) -> None:
    assert await _folder_error(user, str(tmp_path / "nope")) == "This folder doesn't exist"


async def test_empty_folder(user: User, tmp_path: Path) -> None:
    assert await _folder_error(user, str(tmp_path)) == "This folder has no usable Discord export"


async def test_malformed_folder_names_the_file_without_its_contents(
    user: User, tmp_path: Path
) -> None:
    (tmp_path / "bad.json").write_text(
        '{"guild": {"id": "1"}, "channel": PRIVATE-TEXT-abc123, "messages": []}',
        encoding="utf-8",
    )
    error = await _folder_error(user, str(tmp_path))
    assert error == "Could not read 'bad.json' as a Discord export"


async def test_duplicate_channel_exports_name_the_old_file(user: User, tmp_path: Path) -> None:
    source = FIXTURES / "simple_channel.json"
    shutil.copy(source, tmp_path / "old-name.json")
    shutil.copy(source, tmp_path / "new-name.json")
    error = await _folder_error(user, str(tmp_path))
    assert error is not None
    assert "Remove the older file" in error
    assert "old-name.json" in error


async def test_valid_export_folder(user: User, tmp_path: Path) -> None:
    source = FIXTURES / "simple_channel.json"  # a real DCE channel export
    shutil.copy(source, tmp_path / source.name)
    assert await _folder_error(user, str(tmp_path)) is None


async def test_burst_of_edits_scans_once(
    user: User, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scans: list[Path] = []

    def _record(folder: Path) -> None:
        scans.append(folder)

    monkeypatch.setattr("discord_ferry.gui._export_folder_problem", _record)
    await user.open("/")
    _offline_mode(user)
    field = _input(user, "Export folder path")
    for suffix in ("a", "ab", "abc"):
        field.set_value(str(tmp_path / suffix))
    await asyncio.sleep(0.8)
    assert scans == [tmp_path / "abc"]


async def test_offline_checks_send_nothing(user: User, tmp_path: Path) -> None:
    with aioresponses() as mocked:
        await _folder_error(user, str(tmp_path))
        _input(user, "Stoat user token").set_value("x")
        _input(user, "Stoat user token").set_value("")
        assert not mocked.requests


async def test_a_new_press_clears_the_old_results_while_it_runs(
    user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = asyncio.Event()
    calls = 0

    async def _fake(*_args: Any) -> list[CheckResult]:
        nonlocal calls
        calls += 1
        if calls == 2:
            await release.wait()
        return _all("passed", f"run {calls}")

    monkeypatch.setattr("discord_ferry.gui.check_connection", _fake)
    await user.open("/")
    user.find("Check connection").click()
    await user.should_see("Stoat address: run 1")
    user.find("Check connection").click()
    await asyncio.sleep(0.05)
    await user.should_not_see("Stoat address: run 1")
    release.set()
    await user.should_see("Stoat address: run 2")


async def test_an_unexpected_error_is_reported_on_the_page(
    user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _boom(*_args: Any) -> list[CheckResult]:
        raise RuntimeError("socket setup exploded")

    monkeypatch.setattr("discord_ferry.gui.check_connection", _boom)
    await user.open("/")
    user.find("Check connection").click()
    await user.should_see("The check could not run (RuntimeError)")
    assert all(element.enabled for element in user.find("Check connection").elements)


async def test_rendered_reasons_are_scrubbed_of_registered_secrets(
    user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "stoat-secret-value-0123456789abcdef"

    async def _leaky(*_args: Any) -> list[CheckResult]:
        return _all("failed", f"server said {secret}")

    monkeypatch.setattr("discord_ferry.gui.check_connection", _leaky)
    await user.open("/")
    _input(user, "Stoat user token").set_value(secret)
    user.find("Check connection").click()
    await user.should_see("Stoat address: server said")
    labels = [element.text for element in user.find(kind=ui.label).elements]
    assert not any(secret in text for text in labels)


async def test_a_second_tab_does_not_start_a_second_check(
    user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0
    release = asyncio.Event()

    async def _fake(*_args: Any) -> list[CheckResult]:
        nonlocal calls
        calls += 1
        await release.wait()
        return _all("passed")

    monkeypatch.setattr("discord_ferry.gui.check_connection", _fake)
    await user.open("/")
    user.find("Check connection").click()
    await asyncio.sleep(0.05)
    await user.open("/")  # the same user opening the setup page again, like a second tab
    user.find("Check connection").click()
    await user.should_see("A check is already running")
    release.set()
    await asyncio.sleep(0.2)
    assert calls == 1
    import discord_ferry.gui as gui_module

    assert gui_module._CHECK_IN_FLIGHT["value"] is False  # the first check finished and let go


async def test_an_unexpected_error_is_logged(
    user: User, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def _boom(*_args: Any) -> list[CheckResult]:
        raise RuntimeError("socket setup exploded")

    monkeypatch.setattr("discord_ferry.gui.check_connection", _boom)
    await user.open("/")
    user.find("Check connection").click()
    await user.should_see("The check could not run (RuntimeError)")
    assert "connection check failed" in caplog.text
    assert "socket setup exploded" in caplog.text


async def test_a_check_never_unregisters_a_running_migrations_token(
    user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    from discord_ferry.core.security import register_secret, sanitize_secrets

    migration_token = "migration-token-value-0123456789abcdef"
    register_secret("stoat", migration_token)

    async def _fake(*_args: Any) -> list[CheckResult]:
        return _all("passed")

    monkeypatch.setattr("discord_ferry.gui.check_connection", _fake)
    await user.open("/")
    _input(user, "Stoat user token").set_value("a-different-setup-token-0123456789")
    user.find("Check connection").click()
    await user.should_see("Stoat address: ok")
    assert migration_token not in sanitize_secrets(f"log line {migration_token}")


async def test_a_mid_check_edit_says_to_press_again(
    user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = asyncio.Event()

    async def _fake(*_args: Any) -> list[CheckResult]:
        await release.wait()
        return _all("passed")

    monkeypatch.setattr("discord_ferry.gui.check_connection", _fake)
    await user.open("/")
    user.find("Check connection").click()
    await asyncio.sleep(0.05)
    _input(user, "Stoat user token").set_value("changed")
    release.set()
    await user.should_see("Settings changed during the check. Press Check connection again.")
    await user.should_not_see("Stoat address: ok")


def test_every_check_and_outcome_has_a_label_and_icon() -> None:
    from typing import get_args

    import discord_ferry.gui as gui_module
    from discord_ferry.migrator.connection_check import CheckName

    assert set(gui_module._CHECK_LABELS) == set(get_args(CheckName))
    assert set(gui_module._CHECK_ICONS) == set(get_args(CheckStatus))


async def test_an_unreadable_file_name_is_scrubbed(user: User, tmp_path: Path) -> None:
    from discord_ferry.core.security import register_secret

    secret = "registered-secret-in-a-file-name-0123456789"
    register_secret("test-file-name-secret", secret)
    (tmp_path / f"{secret}.json").write_text("{not json", encoding="utf-8")
    error = await _folder_error(user, str(tmp_path))
    assert error is not None
    assert error.startswith("Could not read '")
    assert secret not in error


_Q_MESSAGE = "The Stoat address must not contain '?'. Remove it and everything after it."


def _self_hosted(user: User) -> None:
    for element in user.find(kind=ui.toggle).elements:
        if "self-hosted" in element.options:
            element.set_value("self-hosted")
            return
    raise AssertionError("no Stoat instance toggle")


async def test_address_field_shows_the_rule_while_typing(user: User) -> None:
    await user.open("/")
    _self_hosted(user)
    field = _input(user, "Stoat API URL")
    field.set_value("https://s.example/api#x")
    assert field.error == (
        "The Stoat address must not contain '#'. Remove it and everything after it."
    )
    field.set_value("https://stoat.chat/api")
    assert field.error is None
    field.set_value("")
    assert field.error == "Enter your Stoat address"


async def test_continue_refuses_an_unusable_address(user: User) -> None:
    await user.open("/")
    _self_hosted(user)
    _input(user, "Stoat API URL").set_value("https://s.example/api?x=1")
    user.find("I acknowledge").click()
    user.find("Continue").click()
    await user.should_see(_Q_MESSAGE)
    await user.should_see("Check connection")


async def test_check_button_shows_the_refusal(user: User) -> None:
    await user.open("/")
    _self_hosted(user)
    _input(user, "Stoat API URL").set_value("https://s.example/api?x=1")
    with aioresponses():
        user.find("Check connection").click()
        await user.should_see(f"Stoat address: {_Q_MESSAGE}")
        await user.should_see("Stoat token: Needs a usable Stoat address")
