"""Setup page connection check and field validation (#1668)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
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
