"""Setup page connection check and field validation (#1668)."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest
from nicegui import ui
from nicegui.elements.input import Input

from discord_ferry.migrator.connection_check import CHECK_ORDER, CheckResult, CheckStatus

if TYPE_CHECKING:
    from nicegui.testing import User

pytestmark = pytest.mark.nicegui_main_file("tests/nicegui_app.py")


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
    assert order == ["stoat", "discord", "check"]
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
