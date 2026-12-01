"""Tests for the setup page's read-only connection checks (#1668)."""

from __future__ import annotations

import asyncio
import socket
import time
from typing import Any

import aiohttp
import pytest
from aioresponses import CallbackResult, aioresponses

from discord_ferry.core.lock_marker import (
    description_too_long_message,
    lock_marker_text,
    with_lock_marker,
)
from discord_ferry.migrator import api as api_module
from discord_ferry.migrator import connection_check
from discord_ferry.migrator.api import SERVER_DESCRIPTION_MAX_CHARS
from discord_ferry.migrator.connection_check import CHECK_ORDER, CheckResult, check_connection

STOAT_URL = "https://api.test"
TOKEN = "stoat-secret-token-value"
SERVER = "01HZY3J5Q8K7M2N4P6R8T0V2W4"
ROOT = {"features": {"autumn": {"enabled": True, "url": "https://autumn.test"}}}


def _by_name(results: list[CheckResult]) -> dict[str, CheckResult]:
    return {result.name: result for result in results}


def _requested(mocked: aioresponses) -> list[tuple[str, str]]:
    return [(method, str(url)) for (method, url) in mocked.requests]


async def test_address_and_token_pass_and_the_rest_are_skipped() -> None:
    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/", payload=ROOT)
        mocked.get(f"{STOAT_URL}/users/@me", payload={"_id": "U1"})
        results = await check_connection(STOAT_URL, TOKEN, None, None, None)
    assert [result.name for result in results] == list(CHECK_ORDER)
    found = _by_name(results)
    assert found["stoat_address"].status == "passed"
    assert found["stoat_token"].status == "passed"
    for name in ("stoat_server", "stoat_rights", "stoat_description"):
        assert found[name].status == "skipped"


async def test_dead_address_fails_and_skips_the_token() -> None:
    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/", exception=aiohttp.ClientConnectionError("refused"))
        results = await check_connection(STOAT_URL, TOKEN, None, None, None)
    found = _by_name(results)
    assert found["stoat_address"].status == "failed"
    assert found["stoat_address"].reason.startswith("Couldn't reach https://api.test")
    assert found["stoat_token"].status == "skipped"


async def test_rejected_token_never_echoes_the_body() -> None:
    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/", payload=ROOT)
        mocked.get(f"{STOAT_URL}/users/@me", status=401, body=f"bad token {TOKEN}")
        results = await check_connection(STOAT_URL, TOKEN, None, None, None)
    found = _by_name(results)
    assert found["stoat_token"] == CheckResult(
        "stoat_token", "failed", "Stoat didn't accept this token"
    )
    assert all(TOKEN not in result.reason for result in results)


@pytest.mark.parametrize(
    ("status", "outcome", "start"),
    [
        (302, "failed", "The address redirected elsewhere"),
        (429, "warning", "The server asked us to slow down"),
        (503, "warning", "The server had a temporary problem"),
        (418, "failed", "Unexpected problem (HTTP 418)"),
    ],
)
async def test_token_status_mapping(status: int, outcome: str, start: str) -> None:
    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/", payload=ROOT)
        mocked.get(
            f"{STOAT_URL}/users/@me", status=status, headers={"Location": "https://evil.test/"}
        )
        mocked.get("https://evil.test/", payload={"_id": "U1"})
        results = await check_connection(STOAT_URL, TOKEN, None, None, None)
        requested = _requested(mocked)
    found = _by_name(results)
    assert found["stoat_token"].status == outcome
    assert found["stoat_token"].reason.startswith(start)
    assert not any("evil.test" in url for (_method, url) in requested)
    assert all(method == "GET" for (method, _url) in requested)


async def test_plain_http_token_request_is_refused() -> None:
    with aioresponses() as mocked:
        mocked.get("http://example.com/", payload=ROOT)
        results = await check_connection("http://example.com", TOKEN, None, None, None)
        requested = _requested(mocked)
    assert _by_name(results)["stoat_token"].status == "failed"
    assert not any(url.endswith("/users/@me") for (_method, url) in requested)


async def test_silent_server_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connection_check, "CHECK_TIMEOUT_SECONDS", 0.2)

    async def _hang(_url: Any, **_kwargs: Any) -> CallbackResult:
        await asyncio.sleep(5)
        return CallbackResult(payload={"_id": "U1"})

    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/", payload=ROOT)
        mocked.get(f"{STOAT_URL}/users/@me", callback=_hang)
        results = await asyncio.wait_for(check_connection(STOAT_URL, TOKEN, None, None, None), 2)
    found = _by_name(results)
    assert found["stoat_address"].status == "passed"
    assert found["stoat_token"] == CheckResult(
        "stoat_token", "warning", "No answer within 0.2 seconds"
    )


async def test_failed_presses_leave_the_circuit_breaker_alone() -> None:
    before = api_module._circuit_state.consecutive_failures
    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/", status=503, repeat=True)
        for _ in range(3):
            await check_connection(STOAT_URL, TOKEN, None, None, None)
    assert api_module._circuit_state.consecutive_failures == before


def _server_mocks(mocked: aioresponses, server: dict[str, Any] | None, status: int = 200) -> None:
    mocked.get(f"{STOAT_URL}/", payload=ROOT)
    mocked.get(f"{STOAT_URL}/users/@me", payload={"_id": "U1"})
    if server is None:
        mocked.get(f"{STOAT_URL}/servers/{SERVER}", status=status)
    else:
        mocked.get(f"{STOAT_URL}/servers/{SERVER}", payload=server)


async def test_owner_with_room_passes_all_server_checks() -> None:
    with aioresponses() as mocked:
        _server_mocks(mocked, {"_id": SERVER, "owner": "U1", "description": "Hello"})
        found = _by_name(await check_connection(STOAT_URL, TOKEN, SERVER, None, None))
    for name in ("stoat_server", "stoat_rights", "stoat_description"):
        assert found[name].status == "passed"


async def test_non_owner_gets_the_rights_warning() -> None:
    with aioresponses() as mocked:
        _server_mocks(mocked, {"_id": SERVER, "owner": "U2", "description": ""})
        found = _by_name(await check_connection(STOAT_URL, TOKEN, SERVER, None, None))
    assert found["stoat_rights"] == CheckResult(
        "stoat_rights",
        "warning",
        "Can't confirm this account's rights here; owning the server is the supported setup",
    )


@pytest.mark.parametrize(
    ("status", "reason"),
    [(404, "No server with this ID"), (403, "This account can't see that server")],
)
async def test_missing_or_hidden_server(status: int, reason: str) -> None:
    with aioresponses() as mocked:
        _server_mocks(mocked, None, status)
        found = _by_name(await check_connection(STOAT_URL, TOKEN, SERVER, None, None))
    assert found["stoat_server"] == CheckResult("stoat_server", "failed", reason)
    assert found["stoat_rights"].status == "skipped"
    assert found["stoat_description"].status == "skipped"


def _fitting_length() -> int:
    marker = lock_marker_text(int(time.time()), socket.gethostname())
    return SERVER_DESCRIPTION_MAX_CHARS - len(marker) - 1


@pytest.mark.parametrize(("extra", "outcome"), [(0, "passed"), (1, "failed")])
async def test_description_room_boundary(extra: int, outcome: str) -> None:
    description = "x" * (_fitting_length() + extra)
    with aioresponses() as mocked:
        _server_mocks(mocked, {"_id": SERVER, "owner": "U1", "description": description})
        found = _by_name(await check_connection(STOAT_URL, TOKEN, SERVER, None, None))
    assert found["stoat_description"].status == outcome
    if outcome == "failed":
        assert found["stoat_description"].reason == description_too_long_message(
            len(description), SERVER_DESCRIPTION_MAX_CHARS
        )


async def test_expired_marker_is_removed_before_measuring() -> None:
    old = lock_marker_text(int(time.time()) - 90000, "old-host")
    description = with_lock_marker("x" * (_fitting_length() - 5), old)
    with aioresponses() as mocked:
        _server_mocks(mocked, {"_id": SERVER, "owner": "U1", "description": description})
        found = _by_name(await check_connection(STOAT_URL, TOKEN, SERVER, None, None))
    assert found["stoat_description"].status == "passed"


async def test_live_marker_reports_another_migration() -> None:
    live = lock_marker_text(int(time.time()) - 60, "other-host")
    with aioresponses() as mocked:
        _server_mocks(mocked, {"_id": SERVER, "owner": "U1", "description": f"Hi {live}"})
        found = _by_name(await check_connection(STOAT_URL, TOKEN, SERVER, None, None))
    assert found["stoat_description"].status == "warning"
    assert found["stoat_description"].reason.startswith("Another migration is using this server")


async def test_no_server_id_sends_no_server_request() -> None:
    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/", payload=ROOT)
        mocked.get(f"{STOAT_URL}/users/@me", payload={"_id": "U1"})
        await check_connection(STOAT_URL, TOKEN, None, None, None)
        requested = _requested(mocked)
    assert not any("/servers/" in url for (_method, url) in requested)


async def test_a_malformed_server_id_is_refused_without_a_request() -> None:
    pasted = "a-token-pasted-into-the-server-field"
    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/", payload=ROOT)
        mocked.get(f"{STOAT_URL}/users/@me", payload={"_id": "U1"})
        found = _by_name(await check_connection(STOAT_URL, TOKEN, pasted, None, None))
        requested = _requested(mocked)
    assert found["stoat_server"] == CheckResult(
        "stoat_server", "failed", "This doesn't look like a Stoat server ID"
    )
    assert not any("/servers/" in url for (_method, url) in requested)
    assert all(pasted not in result.reason for result in found.values())


async def test_failure_reason_names_only_the_host(monkeypatch: pytest.MonkeyPatch) -> None:
    # Force the proxy-hint branch so the test fails if a full URL ever reaches it.
    monkeypatch.setattr(connection_check, "proxy_hint", lambda _exc, *, target: f" via {target}")
    with aioresponses() as mocked:
        mocked.get(f"{STOAT_URL}/", payload=ROOT)
        mocked.get(f"{STOAT_URL}/users/@me", payload={"_id": "U1"})
        mocked.get(
            f"{STOAT_URL}/servers/{SERVER}", exception=aiohttp.ClientConnectionError("reset")
        )
        found = _by_name(await check_connection(STOAT_URL, TOKEN, SERVER, None, None))
    assert found["stoat_server"].reason == "Couldn't reach https://api.test via https://api.test"
