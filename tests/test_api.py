"""Tests for the Stoat REST API wrapper."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import ssl
import time
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from aioresponses import aioresponses

from discord_ferry.config import FerryConfig
from discord_ferry.core.http import new_session
from discord_ferry.errors import DuplicateSendError, MessageSendFailure, MigrationError
from discord_ferry.migrator import api as api_module
from discord_ferry.migrator.api import (
    _api_request,
    _BucketState,
    _circuit_state,
    _headers,
    _reset_circuit_state,
    _reset_rate_state,
    api_add_reaction,
    api_create_channel,
    api_create_emoji,
    api_create_invite,
    api_create_role,
    api_create_server,
    api_create_webhook,
    api_delete_channel,
    api_delete_emoji,
    api_delete_role,
    api_delete_webhook,
    api_edit_channel,
    api_edit_role,
    api_edit_role_ranks,
    api_edit_server,
    api_execute_webhook,
    api_fetch_channel,
    api_fetch_emoji_list,
    api_fetch_messages,
    api_fetch_server,
    api_fetch_server_with_channels,
    api_pin_message,
    api_send_message,
    api_set_channel_default_permissions,
    api_set_channel_role_permissions,
    api_set_role_permissions,
    api_set_server_default_permissions,
    api_upsert_categories,
    get_rate_multiplier,
    init_request_semaphore,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

BASE_URL = "https://api.test"
TOKEN = "test-session-token"

_CAPTURE_ROOT = Path(__file__).parent / "fixtures" / "stoat_0_15_7"
_CAPTURE_SERVER = "01M4T13BVE9P80WR51EWTAWMKQ"
_CAPTURE_VISIBLE = "01M4T13BVED8EKJ4KAHZ7HJDKT"
_CAPTURE_HIDDEN = "01M4T13BVTR4JFT1QM7QN1GFSG"


async def test_server_view_retains_hidden_membership(mock_aiohttp: aioresponses) -> None:
    fetch_view = getattr(api_module, "api_fetch_server_view", None)
    assert callable(fetch_view), "A validated server read must retain membership and visibility"
    mock_aiohttp.get(
        f"{BASE_URL}/servers/{_CAPTURE_SERVER}",
        body=(_CAPTURE_ROOT / "member-plain.json").read_bytes(),
    )
    mock_aiohttp.get(
        f"{BASE_URL}/servers/{_CAPTURE_SERVER}?include_channels=true",
        body=(_CAPTURE_ROOT / "member-expanded.json").read_bytes(),
    )
    async with aiohttp.ClientSession() as session:
        view = await fetch_view(session, BASE_URL, TOKEN, _CAPTURE_SERVER)
    assert view.server_id == _CAPTURE_SERVER
    assert view.all_channel_ids == frozenset({_CAPTURE_VISIBLE, _CAPTURE_HIDDEN})
    assert set(view.visible_channels) == {_CAPTURE_VISIBLE}
    assert set(view.roles) == {"01M4T13BVX18ECH3D281K6NGAC"}
    assert [c["id"] for c in view.categories] == ["fixture-visible", "fixture-hidden"]
    assert view.channel_names == {"General"}
    assert [(method, str(url)) for method, url in mock_aiohttp.requests] == [
        ("GET", f"{BASE_URL}/servers/{_CAPTURE_SERVER}"),
        ("GET", f"{BASE_URL}/servers/{_CAPTURE_SERVER}?include_channels=true"),
    ]


def test_capture_bytes_and_duplicate_channels_are_preserved() -> None:
    provenance = json.loads((_CAPTURE_ROOT / "provenance.json").read_text())
    assert provenance["version"] == "0.15.7"
    assert len(provenance["responses"]) == 7
    for response in provenance["responses"]:
        body = (_CAPTURE_ROOT / response["file"]).read_bytes()
        assert hashlib.sha256(body).hexdigest() == response["sha256"]
    for name, visible_count in [("owner-expanded.json", 2), ("member-expanded.json", 1)]:
        pairs = json.loads((_CAPTURE_ROOT / name).read_bytes(), object_pairs_hook=list)
        arrays = [value for key, value in pairs if key == "channels"]
        assert len(arrays) == 2
        assert arrays[0] == [_CAPTURE_VISIBLE, _CAPTURE_HIDDEN]
        assert len(arrays[1]) == visible_count
        decoded = json.loads((_CAPTURE_ROOT / name).read_bytes())
        assert isinstance(decoded["channels"][0], dict)
        assert "server" not in decoded
    created = json.loads((_CAPTURE_ROOT / "create-wrapped.json").read_bytes())
    assert isinstance(created["server"], dict)
    assert isinstance(created["channels"], list)


@pytest.mark.parametrize(
    "mutation",
    [
        "root",
        "identity_missing",
        "identity_type",
        "identity_wrong",
        "channels_missing",
        "channels_type",
        "channel_id_type",
        "channel_id_empty",
        "channel_duplicate",
        "visible_root",
        "visible_identity",
        "visible_channels",
        "visible_entry",
        "visible_id_missing",
        "visible_id_type",
        "visible_duplicate",
        "visible_outside",
        "roles_null",
        "roles_array",
        "role_value",
        "role_key_empty",
        "roles_disagree",
        "categories_null",
        "categories_map",
        "category_entry",
        "category_id_missing",
        "category_title",
        "category_channels_missing",
        "category_channels_type",
        "category_channel_type",
        "category_duplicate",
        "categories_disagree",
    ],
)
async def test_server_view_rejects_unreadable_evidence(
    mock_aiohttp: aioresponses, mutation: str
) -> None:
    fetch_view = getattr(api_module, "api_fetch_server_view", None)
    assert callable(fetch_view), "Server evidence must be validated before use"
    plain = json.loads((_CAPTURE_ROOT / "owner-plain.json").read_bytes())
    expanded = json.loads((_CAPTURE_ROOT / "owner-expanded.json").read_bytes())
    secret_marker = "payload-secret-marker"
    if mutation == "root":
        plain = []
    elif mutation == "identity_missing":
        plain.pop("_id")
    elif mutation == "identity_type":
        plain["_id"] = 7
    elif mutation == "identity_wrong":
        plain["_id"] = secret_marker
    elif mutation == "channels_missing":
        plain.pop("channels")
    elif mutation == "channels_type":
        plain["channels"] = {}
    elif mutation == "channel_id_type":
        plain["channels"] = [7]
    elif mutation == "channel_id_empty":
        plain["channels"] = [""]
    elif mutation == "channel_duplicate":
        plain["channels"].append(plain["channels"][0])
    elif mutation == "visible_root":
        expanded = []
    elif mutation == "visible_identity":
        expanded["_id"] = secret_marker
    elif mutation == "visible_channels":
        expanded["channels"] = None
    elif mutation == "visible_entry":
        expanded["channels"].append(secret_marker)
    elif mutation == "visible_id_missing":
        expanded["channels"][0].pop("_id")
    elif mutation == "visible_id_type":
        expanded["channels"][0]["_id"] = 7
    elif mutation == "visible_duplicate":
        expanded["channels"].append(copy.deepcopy(expanded["channels"][0]))
    elif mutation == "visible_outside":
        expanded["channels"][0]["_id"] = secret_marker
    elif mutation == "roles_null":
        plain["roles"] = None
    elif mutation == "roles_array":
        plain["roles"] = []
    elif mutation == "role_value":
        plain["roles"] = {"s-role": secret_marker}
    elif mutation == "role_key_empty":
        plain["roles"] = {"": {}}
    elif mutation == "roles_disagree":
        expanded["roles"] = {}
    elif mutation == "categories_null":
        plain["categories"] = None
    elif mutation == "categories_map":
        plain["categories"] = {}
    elif mutation == "category_entry":
        plain["categories"].append(secret_marker)
    elif mutation == "category_id_missing":
        plain["categories"][0].pop("id")
    elif mutation == "category_title":
        plain["categories"][0]["title"] = None
    elif mutation == "category_channels_missing":
        plain["categories"][0].pop("channels")
    elif mutation == "category_channels_type":
        plain["categories"][0]["channels"] = {}
    elif mutation == "category_channel_type":
        plain["categories"][0]["channels"] = [7]
    elif mutation == "category_duplicate":
        plain["categories"].append(copy.deepcopy(plain["categories"][0]))
    elif mutation == "categories_disagree":
        expanded["categories"][0]["title"] = secret_marker
    mock_aiohttp.get(f"{BASE_URL}/servers/{_CAPTURE_SERVER}", payload=plain)
    mock_aiohttp.get(
        f"{BASE_URL}/servers/{_CAPTURE_SERVER}?include_channels=true", payload=expanded
    )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError) as error:
            await fetch_view(session, BASE_URL, TOKEN, _CAPTURE_SERVER)
    assert secret_marker not in str(error.value)
    assert TOKEN not in str(error.value)
    assert sum(len(calls) for calls in mock_aiohttp.requests.values()) == 2


@pytest.mark.parametrize("omitted", [True, False])
async def test_server_view_accepts_empty_optional_collections(
    mock_aiohttp: aioresponses, omitted: bool
) -> None:
    fetch_view = getattr(api_module, "api_fetch_server_view", None)
    assert callable(fetch_view), "Optional collections must have a validated empty representation"
    payload: dict[str, object] = {"_id": _CAPTURE_SERVER, "channels": []}
    if not omitted:
        payload.update(roles={}, categories=[])
    mock_aiohttp.get(f"{BASE_URL}/servers/{_CAPTURE_SERVER}", payload=payload)
    mock_aiohttp.get(f"{BASE_URL}/servers/{_CAPTURE_SERVER}?include_channels=true", payload=payload)
    async with aiohttp.ClientSession() as session:
        view = await fetch_view(session, BASE_URL, TOKEN, _CAPTURE_SERVER)
    assert view.roles == {}
    assert view.categories == []
    assert view.all_channel_ids == frozenset()
    assert view.visible_channels == {}


async def test_server_view_normalizes_category_order_and_role_keys(
    mock_aiohttp: aioresponses,
) -> None:
    fetch_view = getattr(api_module, "api_fetch_server_view", None)
    assert callable(fetch_view), "Server metadata must use category and role identity"
    plain = json.loads((_CAPTURE_ROOT / "owner-plain.json").read_bytes())
    expanded = json.loads((_CAPTURE_ROOT / "owner-expanded.json").read_bytes())
    plain["roles"] = expanded["roles"] = {"s-role-key": {"name": "keyed"}}
    expanded["categories"].reverse()
    mock_aiohttp.get(f"{BASE_URL}/servers/{_CAPTURE_SERVER}", payload=plain)
    mock_aiohttp.get(
        f"{BASE_URL}/servers/{_CAPTURE_SERVER}?include_channels=true", payload=expanded
    )
    async with aiohttp.ClientSession() as session:
        view = await fetch_view(session, BASE_URL, TOKEN, _CAPTURE_SERVER)
    assert set(view.roles) == {"s-role-key"}
    assert [c["id"] for c in view.categories] == ["fixture-visible", "fixture-hidden"]


@pytest.mark.parametrize(
    "entry",
    [None, "payload-secret-marker", {}, {"id": "s-kept"}, {"_id": 7}, {"_id": ""}, {"_id": None}],
)
@pytest.mark.parametrize("family", ["messages", "emoji"])
async def test_read_collection_entry_rejected(
    mock_aiohttp: aioresponses, entry: object, family: str
) -> None:
    if family == "messages":
        url = f"{BASE_URL}/channels/s-channel/messages?limit=100&sort=Latest"
    else:
        url = f"{BASE_URL}/servers/s-server/emojis"
    mock_aiohttp.get(url, payload=[{"_id": "s-before"}, entry, {"_id": "s-after"}])
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError, match=f"Invalid response field {family}") as error:
            if family == "messages":
                await api_fetch_messages(
                    session, BASE_URL, TOKEN, "s-channel", limit=100, sort="Latest"
                )
            else:
                await api_fetch_emoji_list(session, BASE_URL, TOKEN, "s-server")
    assert "payload-secret-marker" not in str(error.value)
    assert TOKEN not in str(error.value)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _assert_api_runtime_defaults() -> None:
    assert api_module._circuit_state.consecutive_failures == 0
    assert list(api_module._rate_429_window) == []
    assert api_module._rate_multiplier == 1.0
    assert api_module._bucket_state == {}
    assert api_module._url_to_bucket == {}
    assert api_module._request_semaphore is None


def test_shared_fixture_resets_api_runtime_state_after_dirty_test() -> None:
    _assert_api_runtime_defaults()
    api_module._circuit_state.consecutive_failures = 6
    api_module._rate_429_window.append(1.0)
    api_module._rate_multiplier = 2.0
    api_module._bucket_state["dirty"] = _BucketState(remaining=0, limit=1, reset_at=1.0)
    api_module._url_to_bucket["https://api.test/dirty"] = "dirty"
    api_module._request_semaphore = asyncio.Semaphore(1)


def test_shared_fixture_resets_api_runtime_state_before_next_test() -> None:
    _assert_api_runtime_defaults()


# ---------------------------------------------------------------------------
# _headers — auth header construction (Task 1)
# ---------------------------------------------------------------------------


def test_headers_with_token_includes_session_token() -> None:
    """A real token yields the x-session-token header (regression guard)."""
    h = _headers(TOKEN)
    assert h["x-session-token"] == TOKEN
    assert h["Content-Type"] == "application/json"


def test_headers_none_omits_session_token() -> None:
    """token=None produces headers WITHOUT x-session-token (auth-less webhook path)."""
    h = _headers(None)
    assert "x-session-token" not in h
    assert h["Content-Type"] == "application/json"


# ---------------------------------------------------------------------------
# api_create_invite (Task 2)
# ---------------------------------------------------------------------------


async def test_api_create_invite_reads_id(mock_aiohttp: aioresponses) -> None:
    """POST /channels/{id}/invites returns the invite; code read from _id."""
    mock_aiohttp.post(
        f"{BASE_URL}/channels/ch1/invites", payload={"_id": "inv_AB", "type": "Server"}
    )
    async with aiohttp.ClientSession() as session:
        result = await api_create_invite(session, BASE_URL, TOKEN, "ch1")
    assert result["_id"] == "inv_AB"


async def test_api_create_invite_reads_code_fallback(mock_aiohttp: aioresponses) -> None:
    """Some responses carry `code` instead of `_id`; both must be accessible."""
    mock_aiohttp.post(f"{BASE_URL}/channels/ch1/invites", payload={"code": "inv_CD"})
    async with aiohttp.ClientSession() as session:
        result = await api_create_invite(session, BASE_URL, TOKEN, "ch1")
    assert result.get("_id", result.get("code")) == "inv_CD"


# ---------------------------------------------------------------------------
# Webhook + channel-fetch wrappers (Task 3, probe-support)
# ---------------------------------------------------------------------------


async def test_api_create_webhook_reads_id_and_token(mock_aiohttp: aioresponses) -> None:
    """Webhook id comes from `id` (NOT _id); token from `token`."""
    mock_aiohttp.post(
        f"{BASE_URL}/channels/ch1/webhooks",
        payload={"id": "wh1", "token": "tok_w", "name": "Discord Ferry"},
    )
    async with aiohttp.ClientSession() as session:
        result = await api_create_webhook(session, BASE_URL, TOKEN, "ch1", name="Discord Ferry")
    assert result["id"] == "wh1"
    assert result["token"] == "tok_w"


async def test_api_fetch_channel_returns_type(mock_aiohttp: aioresponses) -> None:
    """GET /channels/{id} returns the channel object for the voice support check."""
    mock_aiohttp.get(
        f"{BASE_URL}/channels/ch_tmp", payload={"_id": "ch_tmp", "channel_type": "Text"}
    )
    async with aiohttp.ClientSession() as session:
        result = await api_fetch_channel(session, BASE_URL, TOKEN, "ch_tmp")
    assert result["channel_type"] == "Text"


async def test_api_delete_webhook_404_ok(mock_aiohttp: aioresponses) -> None:
    """DELETE /webhooks/{id} treats 404 as success (idempotent teardown)."""
    mock_aiohttp.delete(f"{BASE_URL}/webhooks/wh1", status=404)
    async with aiohttp.ClientSession() as session:
        await api_delete_webhook(session, BASE_URL, TOKEN, "wh1")  # must not raise


# ---------------------------------------------------------------------------
# api_execute_webhook — auth-leak-safe (Task 4)
# ---------------------------------------------------------------------------


async def test_api_execute_webhook_sends_no_session_token(mock_aiohttp: aioresponses) -> None:
    """Execute auths via the URL token only — NO x-session-token; Idempotency-Key passes through."""
    captured: dict[str, str] = {}

    def cap(url: object, **kwargs: object) -> None:
        captured.update(kwargs.get("headers") or {})  # type: ignore[arg-type]

    mock_aiohttp.post(f"{BASE_URL}/webhooks/wh1/tok_w", payload={"_id": "m1"}, callback=cap)
    async with aiohttp.ClientSession() as session:
        await api_execute_webhook(
            session, BASE_URL, "wh1", "tok_w", content="hi", idempotency_key="k1"
        )
    assert "x-session-token" not in captured
    assert captured.get("Idempotency-Key") == "k1"


async def test_api_send_message_still_authenticated(mock_aiohttp: aioresponses) -> None:
    """Ordinary sends keep their session token but carry no structural audit label."""
    captured: dict[str, str] = {}

    def cap(url: object, **kwargs: object) -> None:
        captured.update(kwargs.get("headers") or {})  # type: ignore[arg-type]

    mock_aiohttp.post(f"{BASE_URL}/channels/ch1/messages", payload={"_id": "m1"}, callback=cap)
    async with aiohttp.ClientSession() as session:
        await api_send_message(session, BASE_URL, TOKEN, "ch1", content="hi")
    assert captured.get("x-session-token") == TOKEN
    assert "X-Audit-Log-Reason" not in captured


async def test_api_execute_webhook_retries_429(mock_aiohttp: aioresponses) -> None:
    """A 429 (retry_after in ms) is retried; the second attempt succeeds."""
    mock_aiohttp.post(f"{BASE_URL}/webhooks/wh1/tok_w", status=429, payload={"retry_after": 50})
    mock_aiohttp.post(f"{BASE_URL}/webhooks/wh1/tok_w", payload={"_id": "m9"})
    async with aiohttp.ClientSession() as session:
        result = await api_execute_webhook(session, BASE_URL, "wh1", "tok_w", content="hi")
    assert result["_id"] == "m9"


@pytest.fixture
def mock_aiohttp() -> aioresponses:
    with aioresponses() as m:
        yield m


# ---------------------------------------------------------------------------
# api_create_server
# ---------------------------------------------------------------------------


async def test_api_create_server_wrapped_response(mock_aiohttp: aioresponses) -> None:
    """SC-1.1. The live shape nests the server beside the channels created with it.

    Regression guard for #265: every fixture in the suite used to mock a bare
    ``{"_id": ...}``, which no current Stoat returns.
    """
    mock_aiohttp.post(
        f"{BASE_URL}/servers/create",
        payload={
            "server": {"_id": "srv123", "name": "Test"},
            "channels": [{"_id": "ch_default"}],
        },
    )
    async with aiohttp.ClientSession() as session:
        server_id = await api_create_server(session, BASE_URL, TOKEN, "Test")
    assert server_id == "srv123"


async def test_api_create_server_reports_default_channel_ids(mock_aiohttp: aioresponses) -> None:
    """#1203 SC-1.1. Only Stoat-shaped ids from object entries reach the caller's list."""
    from tests.stoat_ids import stoat_id

    general = stoat_id(1)
    mock_aiohttp.post(
        f"{BASE_URL}/servers/create",
        payload={
            "server": {"_id": "srv123", "name": "Test"},
            "channels": [{"_id": general}, {"_id": "../servers/x"}, "junk", {"name": "x"}],
        },
    )
    found: list[str] = []
    async with aiohttp.ClientSession() as session:
        server_id = await api_create_server(
            session, BASE_URL, TOKEN, "Test", default_channels=found
        )
    assert server_id == "srv123"
    assert found == [general]


@pytest.mark.parametrize("extra", [{"channels": []}, {}, {"channels": "nope"}])
async def test_api_create_server_without_default_channels(
    mock_aiohttp: aioresponses, extra: dict[str, object]
) -> None:
    """#1203 SC-1.2. A missing, empty or odd channels member never fails the create."""
    mock_aiohttp.post(f"{BASE_URL}/servers/create", payload={"server": {"_id": "srv123"}, **extra})
    found: list[str] = []
    async with aiohttp.ClientSession() as session:
        server_id = await api_create_server(
            session, BASE_URL, TOKEN, "Test", default_channels=found
        )
    assert server_id == "srv123"
    assert found == []


async def test_api_create_server_sends_nsfw_in_create_body(mock_aiohttp: aioresponses) -> None:
    """POST /servers/create carries the NSFW flag, which edits cannot apply (#1168)."""
    bodies: list[dict[str, object]] = []
    headers: list[dict[str, str]] = []

    def capture_request(url: object, **kwargs: object) -> None:
        bodies.append(kwargs.get("json", {}))  # type: ignore[arg-type]
        headers.append(kwargs.get("headers", {}))  # type: ignore[arg-type]

    mock_aiohttp.post(
        f"{BASE_URL}/servers/create",
        payload={"server": {"_id": "srv123", "name": "Test"}, "channels": []},
        callback=capture_request,
    )
    async with aiohttp.ClientSession() as session:
        await api_create_server(session, BASE_URL, TOKEN, "Test", nsfw=True)
    assert bodies == [{"name": "Test", "nsfw": True}]
    assert "X-Audit-Log-Reason" not in headers[0]


async def test_api_create_server_array_body(mock_aiohttp: aioresponses) -> None:
    """SC-2.1. A JSON array is named by type, and its elements never reach the message.

    ``sorted()`` on a list sorts its contents, so a single shared ``sorted(raw)``
    would put response data into the error text.
    """
    mock_aiohttp.post(f"{BASE_URL}/servers/create", payload=[{"_id": "srv123"}])
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError) as exc:
            await api_create_server(session, BASE_URL, TOKEN, "Test")
    assert "list" in str(exc.value)
    assert "srv123" not in str(exc.value)


async def test_api_create_server_no_server_member(mock_aiohttp: aioresponses) -> None:
    """SC-2.2. The flat pre-2023 shape is rejected, naming the top-level keys."""
    mock_aiohttp.post(f"{BASE_URL}/servers/create", payload={"id": "srv123", "name": "Test"})
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError) as exc:
            await api_create_server(session, BASE_URL, TOKEN, "Test")
    assert "servers/create" in str(exc.value)
    assert "'id'" in str(exc.value)
    assert "'name'" in str(exc.value)


async def test_api_create_server_server_not_an_object(mock_aiohttp: aioresponses) -> None:
    """SC-2.3. A non-object 'server' member is named by type, not by value."""
    mock_aiohttp.post(f"{BASE_URL}/servers/create", payload={"server": "srv1", "channels": []})
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError) as exc:
            await api_create_server(session, BASE_URL, TOKEN, "Test")
    assert "str" in str(exc.value)
    assert "srv1" not in str(exc.value)


async def test_api_create_server_renamed_id_names_nested_keys(
    mock_aiohttp: aioresponses,
) -> None:
    """SC-2.4. If upstream renamed _id, the message must name the NESTED keys.

    The top level still reads ``{"server": ..., "channels": ...}``, exactly what Ferry
    expects, so a message naming only the top-level keys would describe a body that
    looks healthy while the parse had in fact failed.
    """
    mock_aiohttp.post(
        f"{BASE_URL}/servers/create",
        payload={"server": {"id": "srv1", "name": "Test"}, "channels": []},
    )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError) as exc:
            await api_create_server(session, BASE_URL, TOKEN, "Test")
    message = str(exc.value)
    assert "'id'" in message
    assert "'name'" in message
    assert "channels" not in message


async def test_api_create_server_empty_id(mock_aiohttp: aioresponses) -> None:
    """SC-2.5. An empty id would become a GET /servers/ URL on the next resume."""
    mock_aiohttp.post(f"{BASE_URL}/servers/create", payload={"server": {"_id": ""}, "channels": []})
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError):
            await api_create_server(session, BASE_URL, TOKEN, "Test")


# ---------------------------------------------------------------------------
# api_create_server / api_fetch_messages: URL redaction in error messages (#276)
# ---------------------------------------------------------------------------

_STOAT_URL_WITH_AUTH = "https://ferryuser:hunter2@api.test"


async def test_api_create_server_error_redacts_url_userinfo(
    mock_aiohttp: aioresponses,
) -> None:
    """Issue #276. A credential embedded in stoat_url as userinfo must not reach
    the error message. ``ferry build`` registers no secret, so redaction has to
    happen before the URL is interpolated. The redacted URL still names the route.
    """
    mock_aiohttp.post(
        f"{_STOAT_URL_WITH_AUTH}/servers/create",
        payload=[{"_id": "srv123"}],
    )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError) as exc:
            await api_create_server(session, _STOAT_URL_WITH_AUTH, TOKEN, "Test")
    message = str(exc.value)
    assert "hunter2" not in message
    assert "ferryuser" not in message
    assert "api.test/servers/create" in message


async def test_message_fetch_error_redacts_url_userinfo(
    mock_aiohttp: aioresponses,
) -> None:
    """Issue #276, the array-shape path. Same redaction must hold on the
    api_fetch_messages route, which builds its URL the same way."""
    mock_aiohttp.get(
        f"{_STOAT_URL_WITH_AUTH}/channels/ch1/messages?limit=5&sort=Oldest",
        payload={"messages": [], "users": []},
    )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError) as exc:
            await api_fetch_messages(
                session, _STOAT_URL_WITH_AUTH, TOKEN, "ch1", limit=5, sort="Oldest"
            )
    message = str(exc.value)
    assert "hunter2" not in message
    assert "ferryuser" not in message
    assert "api.test/channels/ch1/messages" in message


# ---------------------------------------------------------------------------
# api_fetch_server
# ---------------------------------------------------------------------------


async def test_api_fetch_server(mock_aiohttp: aioresponses) -> None:
    """GET /servers/abc123 returns the server info dict."""
    mock_aiohttp.get(
        f"{BASE_URL}/servers/abc123",
        payload={"_id": "abc123", "name": "My Server"},
    )
    async with aiohttp.ClientSession() as session:
        result = await api_fetch_server(session, BASE_URL, TOKEN, "abc123")
    assert result["_id"] == "abc123"
    assert result["name"] == "My Server"


# ---------------------------------------------------------------------------
# api_create_role
# ---------------------------------------------------------------------------


async def test_api_create_role(mock_aiohttp: aioresponses) -> None:
    """POST /servers/srv1/roles returns the new role dict including id."""
    mock_aiohttp.post(
        f"{BASE_URL}/servers/srv1/roles",
        payload={"id": "role99", "name": "Moderator"},
        status=200,
    )
    async with aiohttp.ClientSession() as session:
        result = await api_create_role(session, BASE_URL, TOKEN, "srv1", "Moderator")
    assert result["id"] == "role99"
    assert result["name"] == "Moderator"


# ---------------------------------------------------------------------------
# api_edit_role
# ---------------------------------------------------------------------------


async def test_api_edit_role(mock_aiohttp: aioresponses) -> None:
    """PATCH /servers/srv1/roles/role1 sends colour in the JSON body."""
    mock_aiohttp.patch(
        f"{BASE_URL}/servers/srv1/roles/role1",
        payload={"id": "role1", "colour": "#FF0000"},
    )
    async with aiohttp.ClientSession() as session:
        result = await api_edit_role(
            session, BASE_URL, TOKEN, "srv1", "role1", colour="#FF0000", hoist=True
        )
    assert result["colour"] == "#FF0000"


_ROLE_URL = f"{BASE_URL}/servers/srv1/roles/role1"


async def test_a_final_4xx_raises_stoat_refused_error_with_its_status(
    mock_aiohttp: aioresponses,
) -> None:
    """SC-4.1 (#1247): a subclass of MigrationError, same message text, status attached."""
    from discord_ferry.errors import StoatRefusedError

    mock_aiohttp.patch(_ROLE_URL, status=422, payload={"type": "InvalidOperation"})
    async with aiohttp.ClientSession() as session:
        with pytest.raises(StoatRefusedError) as excinfo:
            await api_edit_role(session, BASE_URL, TOKEN, "srv1", "role1", colour="#112233")
    assert isinstance(excinfo.value, MigrationError)
    assert excinfo.value.status == 422
    assert str(excinfo.value).startswith("API error 422:")


async def test_a_4xx_with_a_body_that_is_not_utf8_is_still_a_refusal(
    mock_aiohttp: aioresponses,
) -> None:
    """SC-4.2 (#1247): the body is read with errors="replace", so no UnicodeDecodeError."""
    from discord_ferry.errors import StoatRefusedError

    mock_aiohttp.patch(_ROLE_URL, status=400, body=b"\xff")
    async with aiohttp.ClientSession() as session:
        with pytest.raises(StoatRefusedError) as excinfo:
            await api_edit_role(session, BASE_URL, TOKEN, "srv1", "role1", colour="#112233")
    assert excinfo.value.status == 400


@pytest.mark.parametrize(
    "failure", ["bad-gateway", "connection-error", "non-json-200", "server-error-500"]
)
async def test_transient_failures_are_not_refusals(
    mock_aiohttp: aioresponses, failure: str
) -> None:
    """SC-4.3 (#1247): retries exhausted, a lost connection, an unreadable 200 and a 500 all
    stay plain MigrationError, so a caller never reads them as Stoat saying no."""
    from discord_ferry.errors import StoatRefusedError

    for _ in range(3):
        if failure == "bad-gateway":
            mock_aiohttp.patch(_ROLE_URL, status=502, body="Bad Gateway")
        elif failure == "connection-error":
            mock_aiohttp.patch(_ROLE_URL, exception=aiohttp.ClientError("Connection refused"))
        elif failure == "non-json-200":
            mock_aiohttp.patch(_ROLE_URL, status=200, body="not json", content_type="text/plain")
        else:
            mock_aiohttp.patch(_ROLE_URL, status=500, body="boom")
    with patch("discord_ferry.migrator.api.asyncio.sleep", new_callable=AsyncMock):
        async with aiohttp.ClientSession() as session:
            with pytest.raises(MigrationError) as excinfo:
                await api_edit_role(session, BASE_URL, TOKEN, "srv1", "role1", colour="#112233")
    assert not isinstance(excinfo.value, StoatRefusedError)


# ---------------------------------------------------------------------------
# api_edit_role_ranks
# ---------------------------------------------------------------------------


async def test_api_edit_role_ranks_sends_ordered_list(mock_aiohttp: aioresponses) -> None:
    """SC-1.1. PATCH /servers/srv1/roles/ranks sends the ordered id list and returns the Server."""
    bodies: list[dict[str, object]] = []
    mock_aiohttp.patch(
        f"{BASE_URL}/servers/srv1/roles/ranks",
        payload={"_id": "srv1", "roles": {}},
        callback=lambda url, **kwargs: bodies.append(kwargs.get("json", {})),  # type: ignore[misc]
    )
    async with aiohttp.ClientSession() as session:
        result = await api_edit_role_ranks(session, BASE_URL, TOKEN, "srv1", ["r3", "r1", "r2"])
    assert bodies == [{"ranks": ["r3", "r1", "r2"]}]
    assert result["_id"] == "srv1"


async def test_api_edit_role_ranks_incomplete_list_raises(mock_aiohttp: aioresponses) -> None:
    """SC-1.2. A 400 InvalidOperation surfaces as MigrationError carrying status and type.

    The attempt count is asserted, not assumed: 400 is absent from
    ``_RETRYABLE_STATUSES``, and a silent retry here would burn the budget on a
    request that can never succeed.
    """
    attempts: list[str] = []
    mock_aiohttp.patch(
        f"{BASE_URL}/servers/srv1/roles/ranks",
        status=400,
        payload={"type": "InvalidOperation"},
        repeat=True,
        callback=lambda url, **kwargs: attempts.append("hit"),  # type: ignore[misc]
    )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError) as exc_info:
            await api_edit_role_ranks(session, BASE_URL, TOKEN, "srv1", ["r1"])
    assert "400" in str(exc_info.value)
    assert "InvalidOperation" in str(exc_info.value)
    assert attempts == ["hit"]


@pytest.mark.parametrize(
    "body",
    [
        {"type": "NotElevated"},
        {"type": "MissingPermission", "permission": "ManageRole"},
    ],
)
async def test_api_edit_role_ranks_forbidden_is_identifiable(
    mock_aiohttp: aioresponses, body: dict[str, str]
) -> None:
    """SC-1.3. A 403 keeps its type in the message so the call site can classify it.

    On the ``--server-id`` path this is the ordinary outcome rather than an exotic
    one, so it must fail fast and stay identifiable.
    """
    attempts: list[str] = []
    mock_aiohttp.patch(
        f"{BASE_URL}/servers/srv1/roles/ranks",
        status=403,
        payload=body,
        repeat=True,
        callback=lambda url, **kwargs: attempts.append("hit"),  # type: ignore[misc]
    )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError) as exc_info:
            await api_edit_role_ranks(session, BASE_URL, TOKEN, "srv1", ["r1", "r2"])
    assert "403" in str(exc_info.value)
    assert body["type"] in str(exc_info.value)
    assert attempts == ["hit"]


# ---------------------------------------------------------------------------
# api_upsert_categories
# ---------------------------------------------------------------------------


async def test_api_upsert_categories(mock_aiohttp: aioresponses) -> None:
    """PATCH /servers/srv1 with categories array in the body."""
    categories = [
        {"id": "cat1", "title": "General", "channels": ["ch1", "ch2"]},
        {"id": "cat2", "title": "Off-Topic", "channels": []},
    ]
    mock_aiohttp.patch(
        f"{BASE_URL}/servers/srv1",
        payload={"_id": "srv1", "categories": categories},
    )
    async with aiohttp.ClientSession() as session:
        result = await api_upsert_categories(session, BASE_URL, TOKEN, "srv1", categories)
    assert result["categories"] == categories


# ---------------------------------------------------------------------------
# api_create_channel
# ---------------------------------------------------------------------------


async def test_api_create_channel(mock_aiohttp: aioresponses) -> None:
    """POST /servers/srv1/channels sends name and type and returns the channel dict."""
    mock_aiohttp.post(
        f"{BASE_URL}/servers/srv1/channels",
        payload={"_id": "ch99", "name": "general", "channel_type": "Text"},
        status=201,
    )
    async with aiohttp.ClientSession() as session:
        result = await api_create_channel(
            session, BASE_URL, TOKEN, "srv1", name="general", channel_type="Text"
        )
    assert result["_id"] == "ch99"
    assert result["name"] == "general"


# ---------------------------------------------------------------------------
# api_edit_server
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "channel_type, cap", [("Voice", 5), ("Voice", 0), ("Voice", None), ("Text", 0)]
)
async def test_api_create_channel_cap_body(
    mock_aiohttp: aioresponses,
    channel_type: str,
    cap: int | None,
) -> None:
    mock_aiohttp.post(f"{BASE_URL}/servers/srv1/channels", payload={"_id": "ch"})
    async with aiohttp.ClientSession() as session:
        await api_create_channel(
            session,
            BASE_URL,
            TOKEN,
            "srv1",
            name="channel",
            channel_type=channel_type,
            user_limit=cap,
        )
    requests = [call for calls in mock_aiohttp.requests.values() for call in calls]
    assert len(requests) == 1
    body = requests[0].kwargs["json"]
    if cap:
        assert body["voice"] == {"max_users": cap}
    else:
        assert "voice" not in body


@pytest.mark.parametrize(
    "channel_type, cap",
    [
        ("Voice", -1),
        ("Voice", True),
        ("Voice", "bad-cap-marker"),
        ("Voice", 1.5),
        ("Text", 5),
        (None, 5),
    ],
)
async def test_api_create_channel_rejects_bad_cap(
    mock_aiohttp: aioresponses,
    channel_type: str | None,
    cap: object,
) -> None:
    async with aiohttp.ClientSession() as session:
        with pytest.raises(ValueError, match="user_limit") as error:
            await api_create_channel(
                session,
                BASE_URL,
                TOKEN,
                "srv1",
                name="channel",
                channel_type=channel_type,
                user_limit=cap,  # type: ignore[arg-type]  # Deliberately test invalid runtime input.
            )
    assert not mock_aiohttp.requests
    assert "bad-cap-marker" not in str(error.value)


async def test_api_create_channel_default_omits_cap(mock_aiohttp: aioresponses) -> None:
    mock_aiohttp.post(f"{BASE_URL}/servers/srv1/channels", payload={"_id": "ch"})
    async with aiohttp.ClientSession() as session:
        await api_create_channel(
            session, BASE_URL, TOKEN, "srv1", name="voice", channel_type="Voice"
        )
    request = next(iter(mock_aiohttp.requests.values()))[0]
    assert "voice" not in request.kwargs["json"]


async def test_api_edit_server(mock_aiohttp: aioresponses) -> None:
    """PATCH /servers/srv1 passes kwargs as the JSON body."""
    mock_aiohttp.patch(
        f"{BASE_URL}/servers/srv1",
        payload={"_id": "srv1", "name": "Renamed Server"},
    )
    async with aiohttp.ClientSession() as session:
        result = await api_edit_server(session, BASE_URL, TOKEN, "srv1", name="Renamed Server")
    assert result["name"] == "Renamed Server"


async def test_structural_writes_include_ferry_audit_reason(mock_aiohttp: aioresponses) -> None:
    """Structural changes identify Ferry in Stoat's audit log (#1248)."""
    mock_aiohttp.patch(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1"}, repeat=True)
    mock_aiohttp.post(f"{BASE_URL}/channels/channel1/invites", payload={"code": "invite1"})
    mock_aiohttp.post(f"{BASE_URL}/servers/srv1/roles", payload={"id": "role1"})
    mock_aiohttp.patch(f"{BASE_URL}/servers/srv1/roles/role1", payload={"id": "role1"})
    mock_aiohttp.patch(f"{BASE_URL}/servers/srv1/roles/ranks", payload={"_id": "srv1"})
    mock_aiohttp.delete(f"{BASE_URL}/servers/srv1/roles/role1", status=204)
    mock_aiohttp.post(f"{BASE_URL}/servers/srv1/channels", payload={"_id": "channel1"})
    mock_aiohttp.patch(f"{BASE_URL}/channels/channel1", payload={"_id": "channel1"})
    mock_aiohttp.delete(f"{BASE_URL}/channels/channel1", status=204)
    mock_aiohttp.put(f"{BASE_URL}/custom/emoji/emoji1", payload={"_id": "emoji1", "name": "party"})
    mock_aiohttp.delete(f"{BASE_URL}/custom/emoji/emoji1", status=204)
    mock_aiohttp.put(f"{BASE_URL}/servers/srv1/permissions/role1", payload={})
    mock_aiohttp.put(f"{BASE_URL}/servers/srv1/permissions/default", payload={})
    mock_aiohttp.put(f"{BASE_URL}/channels/channel1/permissions/role1", payload={})
    mock_aiohttp.put(f"{BASE_URL}/channels/channel1/permissions/default", payload={})

    async with aiohttp.ClientSession() as session:
        await api_edit_server(session, BASE_URL, TOKEN, "srv1", name="server")
        await api_upsert_categories(session, BASE_URL, TOKEN, "srv1", [])
        await api_create_invite(session, BASE_URL, TOKEN, "channel1")
        await api_create_role(session, BASE_URL, TOKEN, "srv1", "role")
        await api_edit_role(session, BASE_URL, TOKEN, "srv1", "role1", name="role")
        await api_edit_role_ranks(session, BASE_URL, TOKEN, "srv1", ["role1"])
        await api_delete_role(session, BASE_URL, TOKEN, "srv1", "role1")
        await api_create_channel(session, BASE_URL, TOKEN, "srv1", name="channel")
        await api_edit_channel(session, BASE_URL, TOKEN, "channel1", name="channel")
        await api_delete_channel(session, BASE_URL, TOKEN, "channel1")
        await api_create_emoji(session, BASE_URL, TOKEN, "emoji1", "party", "srv1")
        await api_delete_emoji(session, BASE_URL, TOKEN, "emoji1")
        await api_set_role_permissions(session, BASE_URL, TOKEN, "srv1", "role1", allow=1, deny=0)
        await api_set_server_default_permissions(session, BASE_URL, TOKEN, "srv1", permissions=1)
        await api_set_channel_role_permissions(
            session, BASE_URL, TOKEN, "channel1", "role1", allow=1, deny=0
        )
        await api_set_channel_default_permissions(
            session, BASE_URL, TOKEN, "channel1", allow=1, deny=0
        )

    requests = [request for calls in mock_aiohttp.requests.values() for request in calls]
    assert len(requests) == 16
    assert {request.kwargs["headers"].get("X-Audit-Log-Reason") for request in requests} == {
        "Discord Ferry migration"
    }


# ---------------------------------------------------------------------------
# Error and retry tests
# ---------------------------------------------------------------------------


async def test_api_error_403(mock_aiohttp: aioresponses) -> None:
    """A 403 response raises MigrationError immediately (not retried)."""
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", status=403, body="Forbidden")
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError, match="API error 403"):
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")


# ---------------------------------------------------------------------------
# api_create_emoji
# ---------------------------------------------------------------------------


async def test_api_create_emoji(mock_aiohttp: aioresponses) -> None:
    """PUT /custom/emoji/{autumn_id} sends name and parent object in the body."""
    captured_body: dict[str, object] = {}

    def capture_callback(url: object, **kwargs: object) -> None:
        body = kwargs.get("json") or {}
        captured_body.update(body)  # type: ignore[arg-type]

    mock_aiohttp.put(
        f"{BASE_URL}/custom/emoji/autumn123",
        payload={"_id": "autumn123", "name": "party"},
        callback=capture_callback,
    )
    async with aiohttp.ClientSession() as session:
        result = await api_create_emoji(session, BASE_URL, TOKEN, "autumn123", "party", "srv1")
    assert result["_id"] == "autumn123"
    assert captured_body["name"] == "party"
    assert captured_body["parent"] == {"type": "Server", "id": "srv1"}


# ---------------------------------------------------------------------------
# api_send_message
# ---------------------------------------------------------------------------


async def test_api_send_message(mock_aiohttp: aioresponses) -> None:
    """POST /channels/ch1/messages sends content with idempotency_key header."""
    mock_aiohttp.post(
        f"{BASE_URL}/channels/ch1/messages",
        payload={"_id": "msg99", "content": "Hello"},
        status=200,
    )
    async with aiohttp.ClientSession() as session:
        result = await api_send_message(
            session,
            BASE_URL,
            TOKEN,
            "ch1",
            content="Hello",
            idempotency_key="ferry-discord123",
        )
    assert result["_id"] == "msg99"
    assert result["content"] == "Hello"


async def test_api_send_message_idempotency_key_header(mock_aiohttp: aioresponses) -> None:
    """api_send_message sends idempotency_key as Idempotency-Key HTTP header, not in body."""
    captured_headers: dict[str, str] = {}
    captured_body: dict[str, object] = {}

    def capture_callback(url: object, **kwargs: object) -> None:
        hdrs = kwargs.get("headers") or {}
        captured_headers.update(hdrs)  # type: ignore[arg-type]
        body = kwargs.get("json") or {}
        captured_body.update(body)  # type: ignore[arg-type]

    mock_aiohttp.post(
        f"{BASE_URL}/channels/ch1/messages",
        payload={"_id": "msg99"},
        callback=capture_callback,
    )
    async with aiohttp.ClientSession() as session:
        await api_send_message(
            session,
            BASE_URL,
            TOKEN,
            "ch1",
            content="Hello",
            idempotency_key="ferry-discord123",
        )

    assert captured_headers.get("Idempotency-Key") == "ferry-discord123"
    assert "nonce" not in captured_body


async def test_api_send_message_excludes_none_fields(mock_aiohttp: aioresponses) -> None:
    """api_send_message does not include None-valued optional fields in the request body."""
    captured_body: dict[str, object] = {}

    def capture_callback(url: object, **kwargs: object) -> None:
        body = kwargs.get("json") or {}
        captured_body.update(body)  # type: ignore[arg-type]

    mock_aiohttp.post(
        f"{BASE_URL}/channels/ch1/messages",
        payload={"_id": "msg1"},
        callback=capture_callback,
    )
    async with aiohttp.ClientSession() as session:
        await api_send_message(session, BASE_URL, TOKEN, "ch1", content="Hi")

    assert "content" in captured_body
    assert "attachments" not in captured_body
    assert "embeds" not in captured_body
    assert "masquerade" not in captured_body
    assert "replies" not in captured_body


async def test_api_send_message_suppresses_notifications_by_default(
    mock_aiohttp: aioresponses,
) -> None:
    """api_send_message sends Stoat's notification-suppression wire flag by default."""
    captured_body: dict[str, object] = {}

    def capture_callback(url: object, **kwargs: object) -> None:
        body = kwargs.get("json") or {}
        captured_body.update(body)  # type: ignore[arg-type]

    mock_aiohttp.post(
        f"{BASE_URL}/channels/ch1/messages",
        payload={"_id": "msg1"},
        callback=capture_callback,
    )
    async with aiohttp.ClientSession() as session:
        await api_send_message(session, BASE_URL, TOKEN, "ch1", content="Hello")

    assert captured_body.get("flags") == 2
    assert "silent" not in captured_body


async def test_api_send_message_silent_false_omits_field(mock_aiohttp: aioresponses) -> None:
    """api_send_message with silent=False omits notification suppression."""
    captured_body: dict[str, object] = {}

    def capture_callback(url: object, **kwargs: object) -> None:
        body = kwargs.get("json") or {}
        captured_body.update(body)  # type: ignore[arg-type]

    mock_aiohttp.post(
        f"{BASE_URL}/channels/ch1/messages",
        payload={"_id": "msg1"},
        callback=capture_callback,
    )
    async with aiohttp.ClientSession() as session:
        await api_send_message(session, BASE_URL, TOKEN, "ch1", content="Hello", silent=False)

    assert "flags" not in captured_body
    assert "silent" not in captured_body


# ---------------------------------------------------------------------------
# api_add_reaction
# ---------------------------------------------------------------------------


async def test_api_add_reaction(mock_aiohttp: aioresponses) -> None:
    """PUT /channels/ch1/messages/msg1/reactions/:emoji returns empty dict on 204."""
    mock_aiohttp.put(
        f"{BASE_URL}/channels/ch1/messages/msg1/reactions/%F0%9F%91%8D",
        status=204,
    )
    async with aiohttp.ClientSession() as session:
        result = await api_add_reaction(session, BASE_URL, TOKEN, "ch1", "msg1", "\U0001f44d")
    assert result == {}


async def test_api_add_reaction_custom_emoji(mock_aiohttp: aioresponses) -> None:
    """PUT with a custom emoji ID (no URL encoding needed for plain ASCII)."""
    mock_aiohttp.put(
        f"{BASE_URL}/channels/ch1/messages/msg1/reactions/customEmojiId",
        status=204,
    )
    async with aiohttp.ClientSession() as session:
        result = await api_add_reaction(session, BASE_URL, TOKEN, "ch1", "msg1", "customEmojiId")
    assert result == {}


# ---------------------------------------------------------------------------
# api_pin_message
# ---------------------------------------------------------------------------


async def test_api_pin_message(mock_aiohttp: aioresponses) -> None:
    """POST /channels/ch1/messages/msg1/pin returns empty dict on 204."""
    mock_aiohttp.post(
        f"{BASE_URL}/channels/ch1/messages/msg1/pin",
        status=204,
    )
    async with aiohttp.ClientSession() as session:
        result = await api_pin_message(session, BASE_URL, TOKEN, "ch1", "msg1")
    assert result == {}


# ---------------------------------------------------------------------------
# Error and retry tests
# ---------------------------------------------------------------------------


async def test_api_429_retry(mock_aiohttp: aioresponses) -> None:
    """A 429 response triggers a retry; the subsequent 200 returns the result."""
    # First response: 429 with 100 ms retry_after
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1",
        status=429,
        payload={"retry_after": 100},
    )
    # Second response: success
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1",
        payload={"_id": "srv1", "name": "Recovered"},
    )
    async with aiohttp.ClientSession() as session:
        result = await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert result["_id"] == "srv1"


async def test_api_network_error_retry_recovers(mock_aiohttp: aioresponses) -> None:
    """A transient ClientError on attempt 1 is retried; success on attempt 2."""
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1",
        exception=aiohttp.ClientError("Connection reset"),
    )
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1",
        payload={"_id": "srv1", "name": "Recovered"},
    )
    async with aiohttp.ClientSession() as session:
        result = await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert result["_id"] == "srv1"


async def test_api_network_error_exhausted(mock_aiohttp: aioresponses) -> None:
    """Three consecutive ClientErrors exhaust retries and raise MigrationError."""
    for _ in range(3):
        mock_aiohttp.get(
            f"{BASE_URL}/servers/srv1",
            exception=aiohttp.ClientError("Connection refused"),
        )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError, match="Network error after 3 retries"):
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")


async def test_certificate_error_does_not_prime_the_circuit_breaker(
    mock_aiohttp: aioresponses,
) -> None:
    """SC-134-26.

    Placing the short-circuit below either increment would let five
    short-circuited channels open the breaker and add a 30s sleep. Patching
    asyncio.sleep and asserting it is never awaited catches a guard moved
    below `await asyncio.sleep(delay)`: on this single-attempt call, that
    placement would still let the sleep run before the guard raises, and the
    assertion would catch it.
    """
    _reset_circuit_state()
    key = aiohttp.client_reqrep.ConnectionKey("api.stoat.chat", 443, True, True, None, None, None)
    cert_error = aiohttp.ClientConnectorCertificateError(key, ssl.SSLCertVerificationError("bad"))

    mock_aiohttp.get(f"{BASE_URL}/servers/x", exception=cert_error)
    with patch("asyncio.sleep", new_callable=AsyncMock) as slept:
        async with aiohttp.ClientSession() as session:
            with pytest.raises(MigrationError) as caught:
                await _api_request(session, "GET", f"{BASE_URL}/servers/x", TOKEN)

    assert "SSL_CERT_FILE" in str(caught.value)
    assert _circuit_state.consecutive_failures == 0
    assert slept.await_count == 0, "a certificate error must not pay the backoff sleep"


async def test_api_502_retry_exhaustion(mock_aiohttp: aioresponses) -> None:
    """Three consecutive 502 responses exhaust retries and raise MigrationError."""
    for _ in range(3):
        mock_aiohttp.get(
            f"{BASE_URL}/servers/srv1",
            status=502,
            body="Bad Gateway",
        )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError, match="API request failed after 3 retries"):
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")


async def test_api_503_retry_success(mock_aiohttp: aioresponses) -> None:
    """A 503 on attempt 1 is retried; success on attempt 2."""
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1",
        status=503,
        body="Service Unavailable",
    )
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1",
        payload={"_id": "srv1", "name": "Recovered"},
    )
    async with aiohttp.ClientSession() as session:
        result = await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert result["_id"] == "srv1"


# ---------------------------------------------------------------------------
# api_set_role_permissions
# ---------------------------------------------------------------------------


async def test_api_set_role_permissions(mock_aiohttp: aioresponses) -> None:
    """PUT /servers/srv1/permissions/role1 sends allow/deny permission pair."""
    mock_aiohttp.put(f"{BASE_URL}/servers/srv1/permissions/role1", payload={})
    async with aiohttp.ClientSession() as session:
        await api_set_role_permissions(
            session, BASE_URL, TOKEN, "srv1", "role1", allow=4194304, deny=0
        )


# ---------------------------------------------------------------------------
# api_set_server_default_permissions
# ---------------------------------------------------------------------------


async def test_api_set_server_default_permissions(mock_aiohttp: aioresponses) -> None:
    """PUT /servers/srv1/permissions/default sends a single permissions integer."""
    mock_aiohttp.put(f"{BASE_URL}/servers/srv1/permissions/default", payload={})
    async with aiohttp.ClientSession() as session:
        await api_set_server_default_permissions(
            session, BASE_URL, TOKEN, "srv1", permissions=1048576
        )


# ---------------------------------------------------------------------------
# api_set_channel_role_permissions
# ---------------------------------------------------------------------------


async def test_api_set_channel_role_permissions(mock_aiohttp: aioresponses) -> None:
    """PUT /channels/ch1/permissions/role1 sends allow/deny permission pair."""
    mock_aiohttp.put(f"{BASE_URL}/channels/ch1/permissions/role1", payload={})
    async with aiohttp.ClientSession() as session:
        await api_set_channel_role_permissions(
            session, BASE_URL, TOKEN, "ch1", "role1", allow=4194304, deny=8388608
        )


# ---------------------------------------------------------------------------
# api_set_channel_default_permissions
# ---------------------------------------------------------------------------


async def test_api_set_channel_default_permissions(mock_aiohttp: aioresponses) -> None:
    """PUT /channels/ch1/permissions/default sends allow/deny permission pair."""
    mock_aiohttp.put(f"{BASE_URL}/channels/ch1/permissions/default", payload={})
    async with aiohttp.ClientSession() as session:
        await api_set_channel_default_permissions(
            session, BASE_URL, TOKEN, "ch1", allow=4194304, deny=0
        )


# ---------------------------------------------------------------------------
# Exponential backoff tests
# ---------------------------------------------------------------------------


async def test_exponential_backoff_timing(mock_aiohttp: aioresponses) -> None:
    """5xx retries use exponential delays: ~1, ~2, then fail (3 attempts)."""
    for _ in range(3):
        mock_aiohttp.get(f"{BASE_URL}/servers/srv1", status=502, body="Bad Gateway")

    sleep_calls: list[float] = []
    original_sleep = AsyncMock(side_effect=lambda d: sleep_calls.append(d))

    with patch("discord_ferry.migrator.api.asyncio.sleep", original_sleep):
        async with aiohttp.ClientSession() as session:
            with pytest.raises(MigrationError, match="API request failed after 3 retries"):
                await api_fetch_server(session, BASE_URL, TOKEN, "srv1")

    # Two sleeps (attempts 0 and 1 — attempt 2 raises immediately).
    assert len(sleep_calls) == 2
    # Attempt 0: 2^0 + jitter = ~1.1–1.5
    assert 1.0 <= sleep_calls[0] <= 1.6
    # Attempt 1: 2^1 + jitter = ~2.1–2.5
    assert 2.0 <= sleep_calls[1] <= 2.6


async def test_429_uses_retry_after(mock_aiohttp: aioresponses) -> None:
    """429 uses retry_after from response body, not exponential backoff."""
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", status=429, payload={"retry_after": 200})
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1", "name": "OK"})

    sleep_calls: list[float] = []
    original_sleep = AsyncMock(side_effect=lambda d: sleep_calls.append(d))

    with patch("discord_ferry.migrator.api.asyncio.sleep", original_sleep):
        async with aiohttp.ClientSession() as session:
            result = await api_fetch_server(session, BASE_URL, TOKEN, "srv1")

    assert result["_id"] == "srv1"
    # Should have slept for retry_after ms converted to seconds (0.2s).
    assert len(sleep_calls) == 1
    assert sleep_calls[0] == pytest.approx(0.2, abs=0.01)


# ---------------------------------------------------------------------------
# Circuit breaker tests
# ---------------------------------------------------------------------------


async def test_circuit_opens_after_consecutive_failures(
    mock_aiohttp: aioresponses, caplog: pytest.LogCaptureFixture
) -> None:
    """Circuit breaker opens after _CIRCUIT_THRESHOLD consecutive failures."""
    # Pre-load the circuit state just below threshold.
    _circuit_state.consecutive_failures = 4

    # This request will fail (502 x3), pushing failures to 5+ before next call.
    for _ in range(3):
        mock_aiohttp.get(f"{BASE_URL}/servers/srv1", status=502, body="Bad Gateway")

    with patch("discord_ferry.migrator.api.asyncio.sleep", new_callable=AsyncMock):
        async with aiohttp.ClientSession() as session:
            with pytest.raises(MigrationError):
                await api_fetch_server(session, BASE_URL, TOKEN, "srv1")

    # Failures were incremented: 4 + 2 retries + 1 final = 7
    assert _circuit_state.consecutive_failures >= 5

    # Next call should trigger circuit breaker warning.
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1", "name": "OK"})
    with (
        patch("discord_ferry.migrator.api.asyncio.sleep", new_callable=AsyncMock),
        caplog.at_level(logging.WARNING, logger="discord_ferry.migrator.api"),
    ):
        async with aiohttp.ClientSession() as session:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")

    assert "Circuit breaker open" in caplog.text


async def test_circuit_resets_on_success(mock_aiohttp: aioresponses) -> None:
    """A successful request resets the circuit failure counter to zero."""
    _circuit_state.consecutive_failures = 4

    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1", "name": "OK"})
    async with aiohttp.ClientSession() as session:
        await api_fetch_server(session, BASE_URL, TOKEN, "srv1")

    assert _circuit_state.consecutive_failures == 0


async def test_429_not_counted_as_circuit_failure(mock_aiohttp: aioresponses) -> None:
    """429 rate-limited responses do not increment circuit failure counter."""
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", status=429, payload={"retry_after": 10})
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1", "name": "OK"})

    with patch("discord_ferry.migrator.api.asyncio.sleep", new_callable=AsyncMock):
        async with aiohttp.ClientSession() as session:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")

    # Counter should be 0: 429 doesn't increment, success resets.
    assert _circuit_state.consecutive_failures == 0


# ---------------------------------------------------------------------------
# Semaphore tests
# ---------------------------------------------------------------------------


async def test_semaphore_not_initialized(mock_aiohttp: aioresponses) -> None:
    """Requests work correctly without initializing the semaphore."""
    import discord_ferry.migrator.api as _api_mod

    assert _api_mod._request_semaphore is None

    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1", "name": "OK"})
    async with aiohttp.ClientSession() as session:
        result = await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert result["_id"] == "srv1"


async def test_max_concurrent_zero_clamped(mock_aiohttp: aioresponses) -> None:
    """init_request_semaphore(0) clamps to 1 and still works."""
    init_request_semaphore(0)

    import discord_ferry.migrator.api as _api_mod

    assert _api_mod._request_semaphore is not None
    # Semaphore value should be 1 (clamped from 0)
    assert _api_mod._request_semaphore._value == 1  # type: ignore[attr-defined]

    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1", "name": "OK"})
    async with aiohttp.ClientSession() as session:
        result = await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert result["_id"] == "srv1"


async def test_semaphore_initialized_limits_concurrency(mock_aiohttp: aioresponses) -> None:
    """When semaphore is initialized, requests flow through it."""
    init_request_semaphore(3)

    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1", "name": "OK"})
    async with aiohttp.ClientSession() as session:
        result = await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert result["_id"] == "srv1"


async def test_network_error_exponential_backoff(mock_aiohttp: aioresponses) -> None:
    """Network errors also use exponential backoff with jitter."""
    for _ in range(3):
        mock_aiohttp.get(
            f"{BASE_URL}/servers/srv1",
            exception=aiohttp.ClientError("Connection refused"),
        )

    sleep_calls: list[float] = []
    original_sleep = AsyncMock(side_effect=lambda d: sleep_calls.append(d))

    with patch("discord_ferry.migrator.api.asyncio.sleep", original_sleep):
        async with aiohttp.ClientSession() as session:
            with pytest.raises(MigrationError, match="Network error after 3 retries"):
                await api_fetch_server(session, BASE_URL, TOKEN, "srv1")

    # Two sleeps (attempts 0 and 1 — attempt 2 raises immediately).
    assert len(sleep_calls) == 2
    # Attempt 0: 2^0 + jitter = ~1.1–1.5
    assert 1.0 <= sleep_calls[0] <= 1.6
    # Attempt 1: 2^1 + jitter = ~2.1–2.5
    assert 2.0 <= sleep_calls[1] <= 2.6


# ---------------------------------------------------------------------------
# Adaptive 429 rate multiplier tests
# ---------------------------------------------------------------------------


async def test_rate_multiplier_increases_after_429_burst(mock_aiohttp: aioresponses) -> None:
    """Multiplier increases above 1.0 after more than 3 recent 429 responses."""
    import time as _time

    import discord_ferry.migrator.api as _api_mod

    # Pre-seed window with 3 recent timestamps (within 60 s).
    now = _time.monotonic()
    for _ in range(3):
        _api_mod._rate_429_window.append(now)

    # One more 429 → total recent = 4 → should ramp up multiplier.
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", status=429, payload={"retry_after": 10})
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1", "name": "OK"})

    with patch("discord_ferry.migrator.api.asyncio.sleep", new_callable=AsyncMock):
        async with aiohttp.ClientSession() as session:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")

    assert get_rate_multiplier() > 1.0


async def test_rate_multiplier_does_not_increase_below_threshold(
    mock_aiohttp: aioresponses,
) -> None:
    """Multiplier stays at 1.0 with 3 or fewer recent 429s (threshold is >3)."""
    # 1 429, then success.
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", status=429, payload={"retry_after": 10})
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1", "name": "OK"})

    with patch("discord_ferry.migrator.api.asyncio.sleep", new_callable=AsyncMock):
        async with aiohttp.ClientSession() as session:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")

    assert get_rate_multiplier() == pytest.approx(1.0)


async def test_rate_multiplier_caps_at_5x(mock_aiohttp: aioresponses) -> None:
    """Multiplier never exceeds 5.0 regardless of 429 burst size."""
    import time as _time

    import discord_ferry.migrator.api as _api_mod

    # Pre-seed window far above threshold and set multiplier near ceiling.
    now = _time.monotonic()
    for _ in range(20):
        _api_mod._rate_429_window.append(now)
    _api_mod._rate_multiplier = 4.0

    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", status=429, payload={"retry_after": 10})
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1", "name": "OK"})

    with patch("discord_ferry.migrator.api.asyncio.sleep", new_callable=AsyncMock):
        async with aiohttp.ClientSession() as session:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")

    assert get_rate_multiplier() <= 5.0


async def test_rate_multiplier_decreases_after_clear_period(mock_aiohttp: aioresponses) -> None:
    """Multiplier decays toward 1.0 on successful requests with no recent 429s."""
    import discord_ferry.migrator.api as _api_mod

    # Set multiplier high; window holds only a stale (>30 s old) timestamp.
    _api_mod._rate_multiplier = 3.0
    _api_mod._rate_429_window.append(0.0)  # epoch — far in the past

    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1", "name": "OK"})

    async with aiohttp.ClientSession() as session:
        await api_fetch_server(session, BASE_URL, TOKEN, "srv1")

    # Should have decayed: 3.0 * 0.75 = 2.25
    assert get_rate_multiplier() == pytest.approx(2.25, rel=1e-3)


async def test_rate_multiplier_does_not_decay_with_recent_429(
    mock_aiohttp: aioresponses,
) -> None:
    """Multiplier stays high when there is a very recent 429 in the window."""
    import time as _time

    import discord_ferry.migrator.api as _api_mod

    _api_mod._rate_multiplier = 3.0
    # Recent timestamp — within 30 s.
    _api_mod._rate_429_window.append(_time.monotonic())

    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1", "name": "OK"})

    async with aiohttp.ClientSession() as session:
        await api_fetch_server(session, BASE_URL, TOKEN, "srv1")

    # Multiplier should NOT have decayed.
    assert get_rate_multiplier() == pytest.approx(3.0)


async def test_reset_rate_state() -> None:
    """_reset_rate_state clears window and resets multiplier to 1.0."""
    import time as _time

    import discord_ferry.migrator.api as _api_mod

    _api_mod._rate_multiplier = 4.5
    _api_mod._rate_429_window.append(_time.monotonic())

    _reset_rate_state()

    assert get_rate_multiplier() == pytest.approx(1.0)
    assert len(_api_mod._rate_429_window) == 0


# ---------------------------------------------------------------------------
# Rollback DELETE wrappers + expected_404_ok (SC-3, SC-6, SC-7)
# ---------------------------------------------------------------------------


async def test_api_delete_channel_204(mock_aiohttp: aioresponses) -> None:
    """SC-3: DELETE /channels/<id> returns 204 — wrapper returns cleanly."""
    mock_aiohttp.delete(f"{BASE_URL}/channels/ch01", status=204)
    async with aiohttp.ClientSession() as session:
        result = await api_delete_channel(session, BASE_URL, TOKEN, "ch01")
    assert result is None
    assert _circuit_state.consecutive_failures == 0


async def test_api_delete_role_204(mock_aiohttp: aioresponses) -> None:
    """SC-3: DELETE /servers/<id>/roles/<id> returns 204 — wrapper returns cleanly."""
    mock_aiohttp.delete(f"{BASE_URL}/servers/srv01/roles/role01", status=204)
    async with aiohttp.ClientSession() as session:
        result = await api_delete_role(session, BASE_URL, TOKEN, "srv01", "role01")
    assert result is None
    assert _circuit_state.consecutive_failures == 0


async def test_api_delete_emoji_204(mock_aiohttp: aioresponses) -> None:
    """SC-3: DELETE /custom/emoji/<id> returns 204 — wrapper returns cleanly."""
    mock_aiohttp.delete(f"{BASE_URL}/custom/emoji/em01", status=204)
    async with aiohttp.ClientSession() as session:
        result = await api_delete_emoji(session, BASE_URL, TOKEN, "em01")
    assert result is None
    assert _circuit_state.consecutive_failures == 0


async def test_expected_404_ok_resets_circuit_state(mock_aiohttp: aioresponses) -> None:
    """SC-6: 404+expected_404_ok resets consecutive_failures AND decays rate_multiplier."""
    import discord_ferry.migrator.api as _api_mod

    _circuit_state.consecutive_failures = 3
    _api_mod._rate_multiplier = 2.5

    mock_aiohttp.delete(f"{BASE_URL}/channels/ch01", status=404)
    async with aiohttp.ClientSession() as session:
        result = await api_delete_channel(session, BASE_URL, TOKEN, "ch01")

    assert result is None
    assert _circuit_state.consecutive_failures == 0
    # 2.5 * 0.75 = 1.875, above the 1.0 floor.
    assert get_rate_multiplier() == pytest.approx(1.875)


async def test_expected_404_ok_false_still_raises(mock_aiohttp: aioresponses) -> None:
    """SC-7: default (expected_404_ok=False) — 404 still raises MigrationError."""
    mock_aiohttp.get(
        f"{BASE_URL}/servers/missing",
        status=404,
        payload={"type": "NotFound"},
    )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError, match="API error 404"):
            await _api_request(session, "GET", f"{BASE_URL}/servers/missing", TOKEN)


async def test_expected_404_ok_with_real_404_body_discarded(
    mock_aiohttp: aioresponses,
) -> None:
    """Edge: 404 body present but discarded by expected_404_ok path."""
    mock_aiohttp.delete(
        f"{BASE_URL}/channels/ch01",
        status=404,
        payload={"type": "NotFound"},
    )
    async with aiohttp.ClientSession() as session:
        result = await api_delete_channel(session, BASE_URL, TOKEN, "ch01")
    assert result is None  # body discarded, just like 204.


async def test_expected_404_ok_with_204_unchanged_behaviour(
    mock_aiohttp: aioresponses,
) -> None:
    """Sanity: 204 still works with expected_404_ok=True — no regression."""
    mock_aiohttp.delete(f"{BASE_URL}/channels/ch01", status=204)
    async with aiohttp.ClientSession() as session:
        result = await _api_request(
            session,
            "DELETE",
            f"{BASE_URL}/channels/ch01",
            TOKEN,
            expected_404_ok=True,
        )
    assert result == {}
    assert _circuit_state.consecutive_failures == 0


@pytest.mark.asyncio
async def test_api_edit_channel_patches_body():
    with aioresponses() as m:
        m.patch("https://stoat.test/channels/ch1", payload={"_id": "ch1"})
        async with aiohttp.ClientSession() as s:
            from discord_ferry.migrator.api import api_edit_channel

            result = await api_edit_channel(
                s,
                "https://stoat.test",
                "tok",
                "ch1",
                slowmode=30,
                voice={"max_users": 5},
            )
    assert result["_id"] == "ch1"


@pytest.mark.asyncio
async def test_api_fetch_root_returns_config():
    from discord_ferry.migrator.api import api_fetch_root

    with aioresponses() as m:
        m.get(
            "https://stoat.test/",
            payload={"features": {"limits": {"global": {"server_roles": 200}}}},
        )
        async with aiohttp.ClientSession() as s:
            root = await api_fetch_root(s, "https://stoat.test")
    assert root["features"]["limits"]["global"]["server_roles"] == 200


@pytest.mark.asyncio
async def test_api_fetch_root_returns_empty_on_error():
    from discord_ferry.migrator.api import api_fetch_root

    with aioresponses() as m:
        m.get("https://stoat.test/", status=500)
        async with aiohttp.ClientSession() as s:
            assert await api_fetch_root(s, "https://stoat.test") == {}


@pytest.mark.asyncio
async def test_api_fetch_root_returns_empty_on_client_error():
    from discord_ferry.migrator.api import api_fetch_root

    with aioresponses() as m:
        m.get("https://stoat.test/", exception=aiohttp.ClientError())
        async with aiohttp.ClientSession() as s:
            assert await api_fetch_root(s, "https://stoat.test") == {}


@pytest.mark.asyncio
async def test_api_fetch_root_returns_empty_on_malformed_json():
    from discord_ferry.migrator.api import api_fetch_root

    with aioresponses() as m:
        m.get(
            "https://stoat.test/",
            body="not json",
            status=200,
            content_type="application/json",
        )
        async with aiohttp.ClientSession() as s:
            assert await api_fetch_root(s, "https://stoat.test") == {}


# ---------------------------------------------------------------------------
# Batch 6 — S1 (non-JSON 429 + Retry-After + breaker invariant) + S2 (non-JSON 2xx)
# ---------------------------------------------------------------------------


def _sleep_capture() -> tuple[list[float], AsyncMock]:
    calls: list[float] = []
    return calls, AsyncMock(side_effect=lambda d: calls.append(d))


async def test_429_non_json_body_honors_header_no_breaker(
    mock_aiohttp: aioresponses,
) -> None:  # SC-1
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1",
        status=429,
        body="<html>rl</html>",
        content_type="text/html",
        headers={"Retry-After": "2"},
    )
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1", "name": "OK"})
    calls, sleep = _sleep_capture()
    with patch("discord_ferry.migrator.api.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            result = await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert result["_id"] == "srv1"
    assert _circuit_state.consecutive_failures == 0  # breaker NOT primed by a non-JSON 429
    assert calls[0] == pytest.approx(2.0, abs=0.05)  # header seconds honored


async def test_429_non_json_no_header_default_no_breaker(
    mock_aiohttp: aioresponses,
) -> None:  # SC-2
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1", status=429, body="<html>rl</html>", content_type="text/html"
    )
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1"})
    calls, sleep = _sleep_capture()
    with patch("discord_ferry.migrator.api.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert _circuit_state.consecutive_failures == 0
    assert calls[0] == pytest.approx(1.0, abs=0.05)  # default fallback


async def test_429_header_beats_body(mock_aiohttp: aioresponses) -> None:  # SC-3
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1",
        status=429,
        payload={"retry_after": 5000},
        headers={"Retry-After": "2"},
    )
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1"})
    calls, sleep = _sleep_capture()
    with patch("discord_ferry.migrator.api.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert calls[0] == pytest.approx(2.0, abs=0.05)  # header, not body 5.0s


async def test_429_x_ratelimit_reset_after(mock_aiohttp: aioresponses) -> None:  # SC-4
    """A non-JSON 429 still honours the header rather than the default delay.

    The advertised value is MILLISECONDS (1500 -> 1.5s). This test previously sent
    "1.5" and asserted 1.5s, which codified the unit bug fixed in v2.7.2 — the
    header was being read as seconds. Value corrected; the test's original intent
    (header honoured even when the body is unparseable HTML) is unchanged.
    """
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1",
        status=429,
        body="<html>",
        content_type="text/html",
        headers={"X-RateLimit-Reset-After": "1500"},
    )
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1"})
    calls, sleep = _sleep_capture()
    with patch("discord_ferry.migrator.api.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert calls[0] == pytest.approx(1.5, abs=0.05)


async def test_429_http_date_header_ignored(mock_aiohttp: aioresponses) -> None:  # SC-5
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1",
        status=429,
        payload={"retry_after": 300},
        headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"},
    )
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1"})
    calls, sleep = _sleep_capture()
    with patch("discord_ferry.migrator.api.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert calls[0] == pytest.approx(0.3, abs=0.05)  # HTTP-date ignored → body 300ms


async def test_429_delay_capped(mock_aiohttp: aioresponses) -> None:  # SC-6
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1",
        status=429,
        body="<html>",
        content_type="text/html",
        headers={"Retry-After": "9999"},
    )
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1"})
    calls, sleep = _sleep_capture()
    with patch("discord_ferry.migrator.api.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert calls[0] == 60  # _MAX_RETRY_DELAY_SECONDS


async def test_429_exhausted_does_not_prime_breaker(mock_aiohttp: aioresponses) -> None:  # SC-7
    for _ in range(3):
        mock_aiohttp.get(
            f"{BASE_URL}/servers/srv1", status=429, body="<html>", content_type="text/html"
        )
    with patch("discord_ferry.migrator.api.asyncio.sleep", new_callable=AsyncMock):
        async with aiohttp.ClientSession() as session:
            with pytest.raises(MigrationError, match="after 3 retries: 429"):
                await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert _circuit_state.consecutive_failures == 0  # 429 never primes, even exhausted


async def test_502_exhausted_primes_breaker(mock_aiohttp: aioresponses) -> None:  # SC-8 (contrast)
    for _ in range(3):
        mock_aiohttp.get(f"{BASE_URL}/servers/srv1", status=502, body="Bad Gateway")
    with patch("discord_ferry.migrator.api.asyncio.sleep", new_callable=AsyncMock):
        async with aiohttp.ClientSession() as session:
            with pytest.raises(MigrationError, match="after 3 retries: 502"):
                await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert _circuit_state.consecutive_failures == 3  # 5xx DOES prime (contrast SC-7)


async def test_429_empty_body_falls_back(mock_aiohttp: aioresponses) -> None:  # SC-9
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", status=429, body="", content_type="text/html")
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1"})
    calls, sleep = _sleep_capture()
    with patch("discord_ferry.migrator.api.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert _circuit_state.consecutive_failures == 0
    assert calls[0] == pytest.approx(1.0, abs=0.05)


async def test_non_json_200_clear_error(mock_aiohttp: aioresponses) -> None:  # SC-10
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1", status=200, body="<html>nope</html>", content_type="text/html"
    )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError) as exc:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert "Network error after 3 retries" not in str(exc.value)
    assert "text/html" in str(exc.value)


async def test_non_json_201_clear_error(mock_aiohttp: aioresponses) -> None:  # SC-11
    mock_aiohttp.post(
        f"{BASE_URL}/servers/create",
        status=201,
        body="<html>nope</html>",
        content_type="text/html",
    )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError) as exc:
            await api_create_server(session, BASE_URL, TOKEN, "My Server")
    assert "Network error after 3 retries" not in str(exc.value)
    assert "text/html" in str(exc.value)


async def test_invalid_utf8_200_is_a_migration_error(mock_aiohttp: aioresponses) -> None:
    """A 200 body that is not valid UTF-8 is reported like any other unreadable reply (#1760).

    Before, the raw UnicodeDecodeError escaped, so a phase that catches MigrationError stopped.
    """
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1", status=200, body=b"\xff", content_type="application/json"
    )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError) as exc:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert not isinstance(exc.value, UnicodeDecodeError)
    assert "application/json" in str(exc.value)
    assert _circuit_state.consecutive_failures == 0


async def test_json_200_unaffected(mock_aiohttp: aioresponses) -> None:  # SC-12
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1", "name": "OK"})
    async with aiohttp.ClientSession() as session:
        result = await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert result == {"_id": "srv1", "name": "OK"}


async def test_genuine_client_error_still_network_error(
    mock_aiohttp: aioresponses,
) -> None:  # SC-13
    for _ in range(3):
        mock_aiohttp.get(f"{BASE_URL}/servers/srv1", exception=aiohttp.ClientError("reset"))
    with patch("discord_ferry.migrator.api.asyncio.sleep", new_callable=AsyncMock):
        async with aiohttp.ClientSession() as session:
            with pytest.raises(MigrationError, match="Network error after 3 retries"):
                await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert _circuit_state.consecutive_failures >= 1


async def test_malformed_json_200_clear_error(mock_aiohttp: aioresponses) -> None:  # SC-14
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1",
        status=200,
        body="{not valid json",
        content_type="application/json",
    )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError) as exc:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert "Network error after 3 retries" not in str(exc.value)


async def test_429_null_retry_after_falls_back(
    mock_aiohttp: aioresponses,
) -> None:  # SC-9b (review M2)
    """A 429 body with retry_after=null must not crash; falls back to the default delay."""
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", status=429, payload={"retry_after": None})
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1"})
    calls, sleep = _sleep_capture()
    with patch("discord_ferry.migrator.api.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert _circuit_state.consecutive_failures == 0
    assert calls[0] == pytest.approx(1.0, abs=0.05)


@pytest.mark.asyncio
async def test_429_boolean_body_retry_after_falls_back(
    mock_aiohttp: aioresponses,
) -> None:
    """A JSON `true` is not a delay of 1 ms (#386).

    bool is a subclass of int, so float(True) gives 1.0 ms and float(False)
    gives 0.0 ms.  Both must fall back to the 1 s default.
    """
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", status=429, payload={"retry_after": True})
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1"})
    calls, sleep = _sleep_capture()
    with patch("discord_ferry.migrator.api.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert calls[0] == pytest.approx(1.0, abs=0.05)


@pytest.mark.asyncio
async def test_429_nan_body_retry_after_falls_back(
    mock_aiohttp: aioresponses,
) -> None:
    """A NaN retry_after must not produce a 0 s delay (#386).

    max/min propagate NaN in a way that resolves to 0.0 under the old clamp,
    defeating backoff entirely.  The guard rejects non-finite values.
    """
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1",
        status=429,
        body='{"retry_after": NaN}',
        content_type="application/json",
    )
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1"})
    calls, sleep = _sleep_capture()
    with patch("discord_ferry.migrator.api.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert calls[0] == pytest.approx(1.0, abs=0.05)


# ---------------------------------------------------------------------------
# Rate-limit header units (batch 1)
#
# Stoat documents X-RateLimit-Reset-After as MILLISECONDS:
#   developers.stoat.chat/developers/api/ratelimits
#   "Milliseconds left until calls are replenished"
# Discord's identically-named header is delta-SECONDS. Before batch 1 both were
# parsed by same-named, same-bodied functions in migrator/api.py and
# discord/client.py — one correct, one not.
#
# The header branch was not merely untested: test_429_x_ratelimit_reset_after
# above ASSERTED the wrong unit ("1.5" -> 1.5s), so the suite actively locked the
# bug in. Anyone who suspected it would have seen a red test and backed off. That
# test's value is corrected to milliseconds; the cases below pin the semantics
# that actually distinguish the two services.
# ---------------------------------------------------------------------------


async def test_429_reset_after_header_is_milliseconds(mock_aiohttp: aioresponses) -> None:
    """SC-1: X-RateLimit-Reset-After is MILLISECONDS — 10000 means 10s, not 10000s.

    Read as seconds it becomes 10000, which the 60s cap clamps to a full minute:
    a 6x over-sleep on every rate-limit hit, worst in the message phase.
    """
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1",
        status=429,
        headers={"X-RateLimit-Reset-After": "10000"},
    )
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1", "name": "OK"})

    calls, sleep = _sleep_capture()
    with patch("discord_ferry.migrator.api.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            result = await api_fetch_server(session, BASE_URL, TOKEN, "srv1")

    assert result["name"] == "OK"
    assert calls[0] == pytest.approx(10.0, abs=0.05)


async def test_429_retry_after_header_is_seconds(mock_aiohttp: aioresponses) -> None:
    """SC-2: Retry-After is RFC 9110 delta-seconds even in front of Stoat.

    Stoat itself never sends it, but a proxy or CDN in front of Stoat may.
    """
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", status=429, headers={"Retry-After": "5"})
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1"})

    calls, sleep = _sleep_capture()
    with patch("discord_ferry.migrator.api.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")

    assert calls[0] == pytest.approx(5.0, abs=0.05)


async def test_429_header_takes_precedence_over_body(mock_aiohttp: aioresponses) -> None:
    """SC-4: the header wins over the body, and is still converted from ms."""
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1",
        status=429,
        headers={"X-RateLimit-Reset-After": "10000"},
        payload={"retry_after": 250},
    )
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1"})

    calls, sleep = _sleep_capture()
    with patch("discord_ferry.migrator.api.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")

    assert calls[0] == pytest.approx(10.0, abs=0.05)


async def test_429_retry_after_beats_reset_after(mock_aiohttp: aioresponses) -> None:
    """SC-2b: with BOTH headers present, Retry-After wins — and keeps its own unit.

    Pins the precedence inside _stoat_rate_delay_seconds: a proxy's delta-seconds
    Retry-After is authoritative over Stoat's millisecond header, and must not be
    divided by 1000 on the way out.
    """
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1",
        status=429,
        headers={"Retry-After": "3", "X-RateLimit-Reset-After": "10000"},
    )
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1"})

    calls, sleep = _sleep_capture()
    with patch("discord_ferry.migrator.api.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")

    assert calls[0] == pytest.approx(3.0, abs=0.05)


async def test_429_http_date_retry_after_falls_through(mock_aiohttp: aioresponses) -> None:
    """SC-5: a non-numeric Retry-After (HTTP-date) is ignored, not crashed on."""
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1",
        status=429,
        headers={"Retry-After": "Wed, 01 Aug 2026 12:00:00 GMT"},
        payload={"retry_after": 300},
    )
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1"})

    calls, sleep = _sleep_capture()
    with patch("discord_ferry.migrator.api.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")

    assert calls[0] == pytest.approx(0.3, abs=0.05)


async def test_429_negative_advertised_delay_is_floored(mock_aiohttp: aioresponses) -> None:
    """SC-6b: a negative advertised delay is floored at 0, never passed through.

    A negative value parses fine as a float, and asyncio.sleep() of a negative
    number returns immediately — so without the floor a hostile or buggy header
    would disable backoff and turn the retry loop hot.
    """
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1",
        status=429,
        headers={"X-RateLimit-Reset-After": "-5000"},
    )
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1"})

    calls, sleep = _sleep_capture()
    with patch("discord_ferry.migrator.api.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")

    assert calls[0] == 0.0


async def test_429_reset_after_is_capped(mock_aiohttp: aioresponses) -> None:
    """SC-6: an absurd advertised delay is still clamped to the 60s cap."""
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1",
        status=429,
        headers={"X-RateLimit-Reset-After": "999999999"},
    )
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1", payload={"_id": "srv1"})

    calls, sleep = _sleep_capture()
    with patch("discord_ferry.migrator.api.asyncio.sleep", sleep):
        async with aiohttp.ClientSession() as session:
            await api_fetch_server(session, BASE_URL, TOKEN, "srv1")

    assert calls[0] == pytest.approx(60.0, abs=0.05)


async def test_get_session_prefers_the_config_session() -> None:
    """SC-134-5: the config branch must survive the factory swap."""
    from discord_ferry.core.http import new_session
    from discord_ferry.migrator.api import get_session

    async with new_session() as shared:
        config = FerryConfig(export_dir=Path("."), stoat_url="https://x.invalid", token="t")
        config.session = shared
        async with get_session(config) as yielded:
            assert yielded is shared
        assert not shared.closed


# ---------------------------------------------------------------------------
# #135 — a refusing proxy must name itself at api.py:300
# ---------------------------------------------------------------------------


async def test_a_refused_proxy_names_the_proxy(fake_proxy, proxy_env, os_proxy) -> None:
    """SC-135-28. Killing: proxy_hint defined and never called at api.py:300.

    A real socket, because aioresponses patches ClientSession._request and the
    request object -- the only thing that carries a proxy -- is never built.

    The circuit-breaker assertion is last on purpose: the proxy assertions above
    it are what grade the wiring, and they must be the ones that fail first.
    """
    _reset_circuit_state()
    make, _ = fake_proxy
    server = await make(b"403 Forbidden")
    port = server.sockets[0].getsockname()[1]
    async with server:
        with os_proxy({}), proxy_env(HTTPS_PROXY=f"http://127.0.0.1:{port}"):
            async with new_session() as session:
                with pytest.raises(MigrationError) as caught:
                    await api_fetch_server(session, BASE_URL, TOKEN, "srv1")

    message = str(caught.value)
    assert "Network error" in message
    assert f"The request to api.test went through the proxy at 127.0.0.1:{port}" in message
    assert "FERRY_DISABLE_PROXY" in message
    # A 403 from the proxy is permanent, so the short-circuit sits above both
    # consecutive_failures increments, exactly as the certificate case does.
    assert _circuit_state.consecutive_failures == 0


async def test_a_proxy_502_still_retries(fake_proxy, proxy_env, os_proxy) -> None:
    """SC-135-37 at api.py. Killing: wiring proxy_hint here without the
    permanence gate, i.e. `if hint is not None:` alone.

    A 502 from the proxy is NOT permanent, so it must keep the retries it had
    before proxy support existed. The captured-request count is the FIRST
    assertion, so it is the one that fails under the ungated mutant; the message
    assertion below it is reached only when the retries actually happened.
    """
    from discord_ferry.migrator.api import MAX_API_RETRIES

    _reset_circuit_state()
    make, captured = fake_proxy
    server = await make(b"502 Bad Gateway")
    port = server.sockets[0].getsockname()[1]
    async with server:
        with (
            os_proxy({}),
            proxy_env(HTTPS_PROXY=f"http://127.0.0.1:{port}"),
            patch("discord_ferry.migrator.api.asyncio.sleep", new_callable=AsyncMock),
        ):
            async with new_session() as session:
                with pytest.raises(MigrationError) as caught:
                    await api_fetch_server(session, BASE_URL, TOKEN, "srv1")

    assert len(captured) == MAX_API_RETRIES, "the 502 was treated as permanent and never retried"
    message = str(caught.value)
    # The exhaustion message still names the proxy: the hint is computed either
    # way, only the short-circuit is gated.
    assert f"Network error after {MAX_API_RETRIES} retries" in message
    assert f"The request to api.test went through the proxy at 127.0.0.1:{port}" in message


async def test_a_certificate_error_against_an_https_proxy_names_the_proxy_not_the_bundle(
    mock_aiohttp: aioresponses, proxy_env, os_proxy
) -> None:
    """SC-135-52, integration half. Killing: concatenating the two hints.

    The eight site tests all use an http:// proxy, where tls_hint is None, so a
    site written as `proxy_hint(...) + (tls_hint(...) or "")` passes every one
    of them. Only an https:// proxy makes both fire, and only then does the
    precedence rule have an observable consequence: SSL_CERT_FILE advice for a
    host the user never configured as a certificate authority.

    aioresponses injects the exception rather than a socket serving it, which is
    the same technique test_certificate_error_does_not_prime_the_circuit_breaker
    uses. The scan is warmed through resolve_proxy, not by assigning the global.
    """
    from discord_ferry.core import http

    _reset_circuit_state()
    key = aiohttp.client_reqrep.ConnectionKey("secure-proxy", 8443, True, True, None, None, None)
    cert_error = aiohttp.ClientConnectorCertificateError(key, ssl.SSLCertVerificationError("bad"))
    mock_aiohttp.get(f"{BASE_URL}/servers/x", exception=cert_error)

    with os_proxy({}), proxy_env(HTTPS_PROXY="https://secure-proxy:8443"):
        assert http.resolve_proxy(f"{BASE_URL}/servers/x") is not None
        with patch("asyncio.sleep", new_callable=AsyncMock):
            async with aiohttp.ClientSession() as session:
                with pytest.raises(MigrationError) as caught:
                    await _api_request(session, "GET", f"{BASE_URL}/servers/x", TOKEN)

    message = str(caught.value)
    assert "went through the proxy at secure-proxy:8443" in message
    assert "SSL_CERT_FILE" not in message, (
        "proxy wins and REPLACES the certificate hint; appending both sends the "
        "user to a CA bundle for a host they never configured"
    )


# ---------------------------------------------------------------------------
# DuplicateNonce 409 (#107 batch 7, chunk #195, task #201)
# ---------------------------------------------------------------------------


async def test_duplicate_nonce_raises_duplicate_send_error(mock_aiohttp: aioresponses) -> None:
    """SC-1.1: a DuplicateNonce body raises the distinct subclass.

    Body shape read from revoltchat/backend crates/core/result/src/lib.rs: ErrorType
    carries serde(tag = "type") and Error.error_type carries serde(flatten), so the
    variant tag is a top-level key.
    """
    mock_aiohttp.post(
        f"{BASE_URL}/channels/c1/messages",
        status=409,
        payload={"type": "DuplicateNonce", "location": "crates/x/src/lib.rs:12:3"},
    )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(DuplicateSendError) as ei:
            await api_send_message(
                session, BASE_URL, TOKEN, "c1", content="x", idempotency_key="ferry-1"
            )
    assert isinstance(ei.value, MigrationError), (
        "must subclass MigrationError so an uncatching call site is unaffected"
    )
    assert "already on the server" not in str(ei.value)


async def test_other_409_variant_raises_generic_error(mock_aiohttp: aioresponses) -> None:
    """SC-1.2: a different 409 variant is NOT a duplicate. Kills mutant M6."""
    mock_aiohttp.post(
        f"{BASE_URL}/channels/c1/messages",
        status=409,
        payload={"type": "SomethingElse", "location": "x.rs:1:1"},
    )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError) as ei:
            await api_send_message(
                session, BASE_URL, TOKEN, "c1", content="x", idempotency_key="ferry-1"
            )
    assert not isinstance(ei.value, DuplicateSendError)
    assert "409" in str(ei.value)
    # The 409 branch calls resp.json() before falling through to resp.text(). aiohttp
    # caches the body on first read, so the catch-all still reports it. Asserted rather
    # than assumed: if the stream were consumed the message would end at "409: ".
    assert "SomethingElse" in str(ei.value), (
        "the response body was lost, so resp.json() consumed the stream and the "
        "catch-all now reports an empty body"
    )


@pytest.mark.parametrize("payload", [["not", "an", "object"], 42, "bare string"])
async def test_non_object_409_body_does_not_crash(payload: object) -> None:
    """SC-1.3: a JSON 409 body that is not a dict must not raise AttributeError.

    Kills mutant M5, dropping the isinstance guard the 429 branch already applies.
    """
    with aioresponses() as m:
        m.post(f"{BASE_URL}/channels/c1/messages", status=409, payload=payload)
        async with aiohttp.ClientSession() as session:
            with pytest.raises(MigrationError) as ei:
                await api_send_message(
                    session, BASE_URL, TOKEN, "c1", content="x", idempotency_key="ferry-1"
                )
    assert not isinstance(ei.value, DuplicateSendError)


async def test_409_with_no_idempotency_key_is_unchanged(mock_aiohttp: aioresponses) -> None:
    """SC-1.4: an endpoint that sends no key still sees the generic error.

    A DuplicateNonce is only reachable when a key was sent, which is what makes the
    opt-in flag redundant. This pins that an unrelated 409 elsewhere is untouched.
    """
    mock_aiohttp.post(
        f"{BASE_URL}/servers/srv1/roles", status=409, payload={"type": "AlreadyInGroup"}
    )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError) as ei:
            await api_create_role(session, BASE_URL, TOKEN, "srv1", "role")
    assert not isinstance(ei.value, DuplicateSendError)


async def test_duplicate_path_resets_the_circuit_breaker(mock_aiohttp: aioresponses) -> None:
    """SC-1.5: a duplicate is a delivered message, so it must not prime the breaker.

    No functional test would notice if this bookkeeping were dropped, which is why it
    gets its own test.
    """
    _circuit_state.consecutive_failures = 3
    try:
        mock_aiohttp.post(
            f"{BASE_URL}/channels/c1/messages",
            status=409,
            payload={"type": "DuplicateNonce", "location": "x.rs:1:1"},
        )
        async with aiohttp.ClientSession() as session:
            with pytest.raises(DuplicateSendError):
                await api_send_message(
                    session, BASE_URL, TOKEN, "c1", content="x", idempotency_key="ferry-1"
                )
        assert _circuit_state.consecutive_failures == 0
    finally:
        _reset_circuit_state()


async def test_uncatching_call_site_still_sees_a_migration_error(
    mock_aiohttp: aioresponses,
) -> None:
    """SC-1.6: the property that removes the need for an opt-in flag.

    A caller written before this class existed catches MigrationError or Exception.
    Both must still catch a duplicate.
    """
    mock_aiohttp.post(
        f"{BASE_URL}/channels/c1/messages",
        status=409,
        payload={"type": "DuplicateNonce", "location": "x.rs:1:1"},
    )
    caught: str = ""
    async with aiohttp.ClientSession() as session:
        try:
            await api_send_message(
                session, BASE_URL, TOKEN, "c1", content="x", idempotency_key="ferry-1"
            )
        except MigrationError as exc:  # the pre-existing handler shape
            caught = type(exc).__name__
    assert caught == "DuplicateSendError"


# ---------------------------------------------------------------------------
# api_fetch_messages (#107 batch 9, task #247)
# ---------------------------------------------------------------------------


async def test_message_recovery_after_created_response_loss_uses_free_slot(
    mock_aiohttp: aioresponses,
) -> None:
    from tests.stoat_ids import stoat_id

    init_request_semaphore(1)
    channel = stoat_id(40)
    created = {"_id": stoat_id(41), "nonce": "test-key", "channel": channel}
    remote: list[dict[str, str]] = []

    async def create_then_drop(url, **kwargs):
        remote.append(created)
        await asyncio.sleep(0)
        raise aiohttp.ServerDisconnectedError("lost response")

    mock_aiohttp.post(f"{BASE_URL}/channels/{channel}/messages", callback=create_then_drop)
    mock_aiohttp.get(
        f"{BASE_URL}/channels/{channel}/messages?limit=100&sort=Latest", payload=[created]
    )
    failures = []
    async with aiohttp.ClientSession() as session:

        async def recover(failure):
            failures.append(failure)
            rows = await api_fetch_messages(
                session, BASE_URL, TOKEN, channel, limit=100, sort="Latest"
            )
            return rows[0]

        result = await asyncio.wait_for(
            api_send_message(
                session,
                BASE_URL,
                TOKEN,
                channel,
                content="one",
                idempotency_key="test-key",
                message_recovery=recover,
            ),
            timeout=1,
        )
    assert result == created
    assert remote == [created]
    assert len(failures) == 1
    assert failures[0].disposition == "uncertain"
    assert failures[0].http_status is None
    assert [method for method, _ in mock_aiohttp.requests] == ["POST", "GET"]


async def test_message_slowmode_wait_uses_seconds_and_reuses_idempotency_key(
    mock_aiohttp: aioresponses,
) -> None:
    """A typed slowmode response waits in seconds and retries the same delivery."""
    from tests.stoat_ids import stoat_id

    url = f"{BASE_URL}/channels/ch1/messages"
    mock_aiohttp.post(
        url,
        status=429,
        payload={"type": "InSlowmode", "retry_after": 29},
    )
    mock_aiohttp.post(url, payload={"_id": stoat_id(9)})
    wait = AsyncMock()

    async with aiohttp.ClientSession() as session:
        result = await api_send_message(
            session,
            BASE_URL,
            TOKEN,
            "ch1",
            content="one",
            idempotency_key="test-key",
            message_recovery=AsyncMock(),
            on_slowmode_wait=wait,
        )

    assert result == {"_id": stoat_id(9)}
    wait.assert_awaited_once_with(29)
    requests = [
        call.kwargs["headers"] for calls in mock_aiohttp.requests.values() for call in calls
    ]
    assert [headers["Idempotency-Key"] for headers in requests] == ["test-key", "test-key"]


@pytest.mark.parametrize("retry_after", [0, 29.5, "29", 21_601, 10**400])
async def test_message_slowmode_wait_rejects_invalid_seconds(
    mock_aiohttp: aioresponses, retry_after: object
) -> None:
    """Unsafe typed cooldown values must not enter the generic 429 retry path."""
    mock_aiohttp.post(
        f"{BASE_URL}/channels/ch1/messages",
        status=429,
        payload={"type": "InSlowmode", "retry_after": retry_after},
    )
    wait = AsyncMock()

    async with aiohttp.ClientSession() as session:
        with pytest.raises(MessageSendFailure) as caught:
            await api_send_message(
                session,
                BASE_URL,
                TOKEN,
                "ch1",
                idempotency_key="test-key",
                message_recovery=AsyncMock(),
                on_slowmode_wait=wait,
            )

    assert caught.value.disposition == "confirmed_rejected"
    assert caught.value.http_status == 429
    assert caught.value.error_type == "InSlowmode"
    wait.assert_not_awaited()


async def test_message_slowmode_wait_releases_request_slot(
    mock_aiohttp: aioresponses,
) -> None:
    """The visible slowmode wait does not hold the message-request semaphore."""
    from tests.stoat_ids import stoat_id

    init_request_semaphore(1)
    wait_started = asyncio.Event()
    release_wait = asyncio.Event()
    mock_aiohttp.post(
        f"{BASE_URL}/channels/slow/messages",
        status=429,
        payload={"type": "InSlowmode", "retry_after": 29},
    )
    mock_aiohttp.post(f"{BASE_URL}/channels/slow/messages", payload={"_id": stoat_id(9)})
    mock_aiohttp.post(f"{BASE_URL}/channels/other/messages", payload={"_id": stoat_id(10)})

    async def wait(seconds: int) -> None:
        assert seconds == 29
        wait_started.set()
        await release_wait.wait()

    async with aiohttp.ClientSession() as session:
        slow_send = asyncio.create_task(
            api_send_message(
                session,
                BASE_URL,
                TOKEN,
                "slow",
                idempotency_key="slow-key",
                message_recovery=AsyncMock(),
                on_slowmode_wait=wait,
            )
        )
        await wait_started.wait()
        other = await asyncio.wait_for(
            api_send_message(
                session,
                BASE_URL,
                TOKEN,
                "other",
                idempotency_key="other-key",
                message_recovery=AsyncMock(),
            ),
            timeout=1,
        )
        release_wait.set()
        slow = await slow_send

    assert other == {"_id": stoat_id(10)}
    assert slow == {"_id": stoat_id(9)}


async def test_message_slowmode_wait_rejects_second_cooldown(
    mock_aiohttp: aioresponses,
) -> None:
    """One delivery may wait for slowmode once, then must stop safely."""
    url = f"{BASE_URL}/channels/ch1/messages"
    mock_aiohttp.post(
        url,
        status=429,
        payload={"type": "InSlowmode", "retry_after": 29},
    )
    mock_aiohttp.post(
        url,
        status=429,
        payload={"type": "InSlowmode", "retry_after": 29},
    )
    wait = AsyncMock()

    async with aiohttp.ClientSession() as session:
        with pytest.raises(MessageSendFailure) as caught:
            await api_send_message(
                session,
                BASE_URL,
                TOKEN,
                "ch1",
                idempotency_key="test-key",
                message_recovery=AsyncMock(),
                on_slowmode_wait=wait,
            )

    assert caught.value.disposition == "confirmed_rejected"
    assert caught.value.http_status == 429
    assert caught.value.error_type == "InSlowmode"
    wait.assert_awaited_once_with(29)


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (502, {"type": "InternalError"}),
        (409, {"type": "DuplicateNonce"}),
        (403, {"type": "MissingPermission", "permission": "ManageMessages"}),
        (403, {"type": "MissingPermission", "permission": "MentionRoles", "extra": True}),
        (403, {"type": "MissingPermission", "permission": "MentionRoles", "location": 1}),
        (403, {"type": "MissingPermission", "permission": "MentionEveryone", "extra": True}),
        (403, {"type": "MissingPermission", "permission": "MentionEveryone", "location": 1}),
        (403, {"type": "MissingPermission", "permission": {}}),
        (403, {"type": "MissingPermission", "permission": []}),
        (403, {"type": "Other", "permission": "MentionRoles"}),
        (400, {"type": "UnknownError"}),
        (200, {"unexpected": "success"}),
        (201, {"_id": "invalid"}),
        (204, None),
    ],
)
async def test_message_recovery_uncertain_response_never_reposts(
    mock_aiohttp: aioresponses, status: int, body: object
) -> None:
    from tests.stoat_ids import stoat_id

    recovered = {"_id": stoat_id(9)}
    mock_aiohttp.post(f"{BASE_URL}/channels/ch1/messages", status=status, payload=body)
    hook = AsyncMock(return_value=recovered)
    async with aiohttp.ClientSession() as session:
        result = await api_send_message(
            session,
            BASE_URL,
            TOKEN,
            "ch1",
            content="one",
            idempotency_key="test-key",
            message_recovery=hook,
        )
    assert result == recovered
    hook.assert_awaited_once()
    failure = hook.call_args.args[0]
    assert failure.disposition == "uncertain"
    assert failure.http_status == status
    assert sum(len(calls) for calls in mock_aiohttp.requests.values()) == 1


@pytest.mark.parametrize("permission", ["SendMessage", "MentionRoles", "MentionEveryone"])
async def test_message_recovery_confirmed_message_permission_rejection(
    mock_aiohttp: aioresponses, permission: str
) -> None:
    mock_aiohttp.post(
        f"{BASE_URL}/channels/ch1/messages",
        status=403,
        payload={"type": "MissingPermission", "permission": permission},
    )
    hook = AsyncMock()
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError) as caught:
            await api_send_message(
                session,
                BASE_URL,
                TOKEN,
                "ch1",
                content="one",
                idempotency_key="test-key",
                message_recovery=hook,
            )
    assert caught.value.disposition == "confirmed_rejected"
    assert caught.value.http_status == 403
    assert caught.value.error_type == "MissingPermission"
    assert str(caught.value) == f"{permission} permission was rejected before creation"
    assert TOKEN not in str(caught.value)
    hook.assert_not_awaited()


async def test_message_recovery_unavailable_lookup_propagates_without_post_retry(
    mock_aiohttp: aioresponses,
) -> None:
    mock_aiohttp.post(f"{BASE_URL}/channels/ch1/messages", status=503)
    hook = AsyncMock(side_effect=MigrationError("history unavailable"))
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError, match="history unavailable"):
            await api_send_message(
                session,
                BASE_URL,
                TOKEN,
                "ch1",
                content="one",
                idempotency_key="test-key",
                message_recovery=hook,
            )
    assert sum(len(calls) for calls in mock_aiohttp.requests.values()) == 1


@pytest.mark.parametrize("status", [200, 409, 503])
async def test_message_recovery_html_is_uncertain(mock_aiohttp: aioresponses, status: int) -> None:
    from tests.stoat_ids import stoat_id

    mock_aiohttp.post(
        f"{BASE_URL}/channels/ch1/messages",
        status=status,
        body=f"<html>private {TOKEN}</html>",
        content_type="text/html",
    )
    hook = AsyncMock(return_value={"_id": stoat_id(9)})
    async with aiohttp.ClientSession() as session:
        result = await api_send_message(
            session,
            BASE_URL,
            TOKEN,
            "ch1",
            content="one",
            idempotency_key="test-key",
            message_recovery=hook,
        )
    assert result["_id"] == stoat_id(9)
    failure = hook.call_args.args[0]
    assert failure.disposition == "uncertain"
    assert TOKEN not in str(failure)
    hook.assert_awaited_once()


async def test_message_recovery_final_attempt_after_429_retains_budget(
    mock_aiohttp: aioresponses,
) -> None:
    from tests.stoat_ids import stoat_id

    url = f"{BASE_URL}/channels/ch1/messages"
    for _ in range(api_module.MAX_API_RETRIES - 1):
        mock_aiohttp.post(url, status=429, headers={"Retry-After": "0"})
    mock_aiohttp.post(url, exception=aiohttp.ServerDisconnectedError("last response lost"))
    hook = AsyncMock(return_value={"_id": stoat_id(9)})
    async with aiohttp.ClientSession() as session:
        with patch("discord_ferry.migrator.api.asyncio.sleep", new_callable=AsyncMock):
            result = await api_send_message(
                session,
                BASE_URL,
                TOKEN,
                "ch1",
                idempotency_key="test-key",
                message_recovery=hook,
            )
    assert result["_id"] == stoat_id(9)
    hook.assert_awaited_once()
    assert sum(len(calls) for calls in mock_aiohttp.requests.values()) == api_module.MAX_API_RETRIES
    assert len(api_module._rate_429_window) == api_module.MAX_API_RETRIES - 1
    assert api_module._circuit_state.consecutive_failures == 1


async def test_message_recovery_429_exhaustion_does_not_open_circuit(
    mock_aiohttp: aioresponses,
) -> None:
    mock_aiohttp.post(
        f"{BASE_URL}/channels/ch1/messages",
        status=429,
        headers={"Retry-After": "0"},
        repeat=True,
    )
    hook = AsyncMock()
    async with aiohttp.ClientSession() as session:
        with (
            patch("discord_ferry.migrator.api.asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(MigrationError) as caught,
        ):
            await api_send_message(
                session,
                BASE_URL,
                TOKEN,
                "ch1",
                idempotency_key="test-key",
                message_recovery=hook,
            )
    assert caught.value.disposition == "confirmed_rejected"
    assert caught.value.http_status == 429
    assert api_module._circuit_state.consecutive_failures == 0
    assert sum(len(calls) for calls in mock_aiohttp.requests.values()) == api_module.MAX_API_RETRIES
    hook.assert_not_awaited()


async def test_message_recovery_rejects_invalid_recovered_identifier(
    mock_aiohttp: aioresponses,
) -> None:
    mock_aiohttp.post(f"{BASE_URL}/channels/ch1/messages", status=503)
    hook = AsyncMock(return_value={"_id": "invalid"})
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError, match="recovery"):
            await api_send_message(
                session,
                BASE_URL,
                TOKEN,
                "ch1",
                idempotency_key="test-key",
                message_recovery=hook,
            )


@pytest.mark.parametrize("status", [200, 403])
async def test_message_recovery_invalid_response_encoding_is_uncertain(
    mock_aiohttp: aioresponses,
    status: int,
) -> None:
    from tests.stoat_ids import stoat_id

    mock_aiohttp.post(
        f"{BASE_URL}/channels/ch1/messages",
        status=status,
        body=b"\xff",
        content_type="application/json",
    )
    hook = AsyncMock(return_value={"_id": stoat_id(9)})
    async with aiohttp.ClientSession() as session:
        result = await api_send_message(
            session,
            BASE_URL,
            TOKEN,
            "ch1",
            idempotency_key="test-key",
            message_recovery=hook,
        )
    assert result["_id"] == stoat_id(9)
    assert hook.call_args.args[0].disposition == "uncertain"
    hook.assert_awaited_once()


@pytest.mark.parametrize("exception", [aiohttp.ClientConnectionError("lost"), TimeoutError("lost")])
async def test_message_recovery_refunds_pacer_before_lookup(
    mock_aiohttp: aioresponses, exception: BaseException
) -> None:
    from tests.stoat_ids import stoat_id

    url = f"{BASE_URL}/channels/ch1/messages"
    bucket = _BucketState(remaining=4, limit=10, reset_at=time.monotonic() + 10)
    api_module._url_to_bucket[url] = "message-test-bucket"
    api_module._bucket_state["message-test-bucket"] = bucket
    mock_aiohttp.post(url, exception=exception)
    observations = []

    async def recover(failure):
        observations.append((bucket.remaining, _circuit_state.consecutive_failures))
        return {"_id": stoat_id(9)}

    async with aiohttp.ClientSession() as session:
        result = await api_send_message(
            session,
            BASE_URL,
            TOKEN,
            "ch1",
            idempotency_key="test-key",
            message_recovery=recover,
        )
    assert result["_id"] == stoat_id(9)
    assert observations == [(4, 1)]
    assert sum(len(calls) for calls in mock_aiohttp.requests.values()) == 1


async def test_message_recovery_success_keeps_headers_and_request_limit(
    mock_aiohttp: aioresponses,
) -> None:
    from aioresponses import CallbackResult

    from tests.stoat_ids import stoat_id

    init_request_semaphore(1)
    active = 0
    peak = 0

    async def respond(url, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        assert kwargs["headers"]["x-session-token"] == TOKEN
        assert kwargs["headers"]["Idempotency-Key"].startswith("test-key-")
        assert kwargs["allow_redirects"] is False
        await asyncio.sleep(0.01)
        active -= 1
        return CallbackResult(payload={"_id": stoat_id(9)})

    mock_aiohttp.post(f"{BASE_URL}/channels/ch1/messages", callback=respond, repeat=True)
    hook = AsyncMock()
    async with aiohttp.ClientSession() as session:
        results = await asyncio.gather(
            *(
                api_send_message(
                    session,
                    BASE_URL,
                    TOKEN,
                    "ch1",
                    content="one",
                    idempotency_key=f"test-key-{index}",
                    message_recovery=hook,
                )
                for index in range(3)
            )
        )
    assert results == [{"_id": stoat_id(9)}] * 3
    assert peak == 1
    assert active == 0
    hook.assert_not_awaited()


async def test_history_before_cursor_reaches_existing_reader(mock_aiohttp: aioresponses) -> None:
    from tests.stoat_ids import stoat_id

    cursor = stoat_id(42)
    rows = [{"_id": stoat_id(41), "nonce": "ferry-v2-" + "a" * 40}]
    url = f"{BASE_URL}/channels/ch1/messages?limit=100&sort=Latest&before={cursor}"
    mock_aiohttp.get(url, payload=rows)
    async with aiohttp.ClientSession() as session:
        result = await api_fetch_messages(
            session, BASE_URL, TOKEN, "ch1", limit=100, sort="Latest", before=cursor
        )
    assert result == rows
    assert sum(len(calls) for calls in mock_aiohttp.requests.values()) == 1


@pytest.mark.parametrize("cursor", ["", "../escape", "A" * 25, "A" * 27, "A" * 26 + "?x=1"])
async def test_history_before_rejects_invalid_cursor_without_http(
    mock_aiohttp: aioresponses, cursor: str
) -> None:
    async with aiohttp.ClientSession() as session:
        with pytest.raises(ValueError, match="before"):
            await api_fetch_messages(
                session, BASE_URL, TOKEN, "ch1", limit=100, sort="Latest", before=cursor
            )
    assert not mock_aiohttp.requests


async def test_message_fetch_rejects_a_limit_below_the_range() -> None:
    """Kills an implementation that forwards the limit and lets Stoat reject it.

    Upstream validates the query as range(min = 1, max = 100). Ferry rejects it
    locally so a caller never spends a request on an opaque 400. No route is
    registered here, so an attempted request would raise a different error and
    the test could not pass by accident.
    """
    with aioresponses():
        async with aiohttp.ClientSession() as session:
            with pytest.raises(ValueError, match="limit"):
                await api_fetch_messages(session, BASE_URL, TOKEN, "ch1", limit=0, sort="Latest")


async def test_message_fetch_rejects_a_limit_above_the_range() -> None:
    """The upper half of the same guard. Upstream caps limit at 100."""
    with aioresponses():
        async with aiohttp.ClientSession() as session:
            with pytest.raises(ValueError, match="limit"):
                await api_fetch_messages(session, BASE_URL, TOKEN, "ch1", limit=101, sort="Latest")


async def test_message_fetch_rejects_an_unknown_sort() -> None:
    """Stoat's MessageSort is Relevance, Latest, Oldest, and this route REJECTS
    Relevance. Ferry only ever sends the two the route accepts."""
    with aioresponses():
        async with aiohttp.ClientSession() as session:
            with pytest.raises(ValueError, match="sort"):
                await api_fetch_messages(
                    session, BASE_URL, TOKEN, "ch1", limit=10, sort="Relevance"
                )


async def test_message_fetch_sends_limit_and_sort_and_no_include_users(
    mock_aiohttp: aioresponses,
) -> None:
    """Pins the exact query string.

    aioresponses matches on the full URL, so registering it with exactly
    ``?limit=100&sort=Latest`` means an implementation that omits sort, or that
    adds include_users, fails to match and errors rather than passing.

    include_users matters because BulkMessageResponse is an UNTAGGED enum:
    omitting it yields a bare array, sending it yields {messages, users}. An
    implementation that sends it and then indexes ["messages"] works against a
    mock built the same wrong way and fails against the real server.
    """
    mock_aiohttp.get(
        f"{BASE_URL}/channels/ch1/messages?limit=100&sort=Latest",
        payload=[{"_id": "01JSTOATMSG000000000000AA"}],
    )
    async with aiohttp.ClientSession() as session:
        out = await api_fetch_messages(session, BASE_URL, TOKEN, "ch1", limit=100, sort="Latest")
    assert isinstance(out, list)
    assert out[0]["_id"] == "01JSTOATMSG000000000000AA"


async def test_message_fetch_reads_the_underscore_id_key(
    mock_aiohttp: aioresponses,
) -> None:
    """Stoat serialises a message id as ``_id`` (serde rename on Message).

    Ferry's WEBHOOK id field is ``id``, so the two are inconsistent upstream and
    copying the working webhook code is the likeliest way this gets written
    wrong. The fixture carries NO ``id`` key at all, so a wrong read cannot pass
    by accident.
    """
    mock_aiohttp.get(
        f"{BASE_URL}/channels/ch1/messages?limit=1&sort=Latest",
        payload=[{"_id": "01JSTOATMSG000000000000AA", "content": "hi"}],
    )
    async with aiohttp.ClientSession() as session:
        out = await api_fetch_messages(session, BASE_URL, TOKEN, "ch1", limit=1, sort="Latest")
    assert "id" not in out[0]
    assert out[0]["_id"] == "01JSTOATMSG000000000000AA"


async def test_message_fetch_raises_on_403_rather_than_returning_empty(
    mock_aiohttp: aioresponses,
) -> None:
    """The route requires ReadMessageHistory, so 403 is the realistic failure.

    It must RAISE. Returning an empty list would turn a permission problem into
    a false "this channel is empty" verdict in the check tool downstream, which
    is the worst possible way for this to fail.
    """
    mock_aiohttp.get(
        f"{BASE_URL}/channels/ch1/messages?limit=100&sort=Latest",
        status=403,
        payload={"type": "MissingPermission"},
    )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError):
            await api_fetch_messages(session, BASE_URL, TOKEN, "ch1", limit=100, sort="Latest")


async def test_message_fetch_rejects_a_non_list_body(
    mock_aiohttp: aioresponses,
) -> None:
    """_api_request is declared -> dict[str, Any] but returns whatever JSON
    arrived. This route returns an array, so the narrowing is what keeps the
    declared return type honest rather than a cast that lies."""
    mock_aiohttp.get(
        f"{BASE_URL}/channels/ch1/messages?limit=5&sort=Oldest",
        payload={"messages": [], "users": []},
    )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError, match="JSON array"):
            await api_fetch_messages(session, BASE_URL, TOKEN, "ch1", limit=5, sort="Oldest")


# ---------------------------------------------------------------------------
# api_fetch_server_with_channels (#107 batch 9, task #248)
# ---------------------------------------------------------------------------


async def test_server_with_channels_requests_channel_objects(
    mock_aiohttp: aioresponses,
) -> None:
    """The expanded wrapper returns flat fields and decoded visible objects."""
    mock_aiohttp.get(
        f"{BASE_URL}/servers/{_CAPTURE_SERVER}?include_channels=true",
        body=(_CAPTURE_ROOT / "member-expanded.json").read_bytes(),
    )
    async with aiohttp.ClientSession() as session:
        out = await api_fetch_server_with_channels(session, BASE_URL, TOKEN, _CAPTURE_SERVER)
    assert out["_id"] == _CAPTURE_SERVER
    assert "server" not in out
    assert out["channels"] == [
        {
            "channel_type": "TextChannel",
            "_id": _CAPTURE_VISIBLE,
            "server": _CAPTURE_SERVER,
            "name": "General",
        }
    ]


async def test_api_fetch_server_still_sends_no_include_channels(
    mock_aiohttp: aioresponses,
) -> None:
    """Regression. The pre-existing api_fetch_server must not gain the parameter.

    Adding include_channels to it instead of adding a new function would change
    the response shape under two callers this batch does not touch: the
    --validate-after block in run_migration, and rollback. aioresponses matches
    the full URL, so a query string appearing here fails to match and errors.
    """
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1",
        payload={"_id": "srv1", "name": "My Server"},
    )
    async with aiohttp.ClientSession() as session:
        out = await api_fetch_server(session, BASE_URL, TOKEN, "srv1")
    assert out["_id"] == "srv1"
    assert "channels" not in out


# ---------------------------------------------------------------------------
# api_fetch_emoji_list (#107 batch 9, task #249)
# ---------------------------------------------------------------------------


async def test_emoji_list_reads_the_server_emoji_route(
    mock_aiohttp: aioresponses,
) -> None:
    """Emoji are their own route because the Server model carries no emoji field.

    GET /servers/{id}/emojis returns Vec<Emoji> and needs only server
    membership, unlike the message route which needs ReadMessageHistory.
    """
    mock_aiohttp.get(
        f"{BASE_URL}/servers/srv1/emojis",
        payload=[{"_id": "01JAUTUMNEMOJI000000000A", "name": "party"}],
    )
    async with aiohttp.ClientSession() as session:
        out = await api_fetch_emoji_list(session, BASE_URL, TOKEN, "srv1")
    assert isinstance(out, list)
    assert out[0]["name"] == "party"


async def test_emoji_list_raises_on_403(mock_aiohttp: aioresponses) -> None:
    """A non-member gets 404 or 403. Either must raise rather than reporting an
    empty emoji set, which the check tool would read as "every emoji is gone"."""
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1/emojis", status=403, payload={})
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError):
            await api_fetch_emoji_list(session, BASE_URL, TOKEN, "srv1")


async def test_emoji_list_rejects_a_non_list_body(mock_aiohttp: aioresponses) -> None:
    """Same narrowing as the message fetch, for the same reason: _api_request is
    declared -> dict[str, Any] and this route returns an array."""
    mock_aiohttp.get(f"{BASE_URL}/servers/srv1/emojis", payload={"emoji": []})
    async with aiohttp.ClientSession() as session:
        with pytest.raises(MigrationError, match="JSON array"):
            await api_fetch_emoji_list(session, BASE_URL, TOKEN, "srv1")


# ---------------------------------------------------------------------------
# Proactive pacer — _parse_ratelimit_headers (Task 2)
# ---------------------------------------------------------------------------


def test_pacer_parses_headers_from_response() -> None:
    """_parse_ratelimit_headers extracts remaining, limit, bucket, reset_at."""
    from discord_ferry.migrator.api import _parse_ratelimit_headers

    headers = {
        "X-RateLimit-Remaining": "3",
        "X-RateLimit-Limit": "5",
        "X-RateLimit-Bucket": "hash123",
        "X-RateLimit-Reset-After": "8000",
    }
    result = _parse_ratelimit_headers(headers)
    assert result is not None
    bucket, state = result
    assert bucket == "hash123"
    assert state.remaining == 3
    assert state.limit == 5
    assert state.reset_at - time.monotonic() == pytest.approx(8.0, rel=0.1)


def test_pacer_missing_headers_returns_none() -> None:
    """Missing X-RateLimit headers return None, no crash."""
    from discord_ferry.migrator.api import _parse_ratelimit_headers

    assert _parse_ratelimit_headers({}) is None
    assert _parse_ratelimit_headers({"X-RateLimit-Remaining": "3"}) is None
    assert (
        _parse_ratelimit_headers(
            {
                "X-RateLimit-Bucket": "b1",
                "X-RateLimit-Remaining": "x",
                "X-RateLimit-Limit": "5",
                "X-RateLimit-Reset-After": "1000",
            }
        )
        is None
    )


def test_pacer_update_returns_the_published_state() -> None:
    from discord_ferry.migrator.api import _bucket_state, _update_pacer_state

    url = f"{BASE_URL}/servers/srv1"
    headers = {
        "X-RateLimit-Remaining": "0",
        "X-RateLimit-Limit": "5",
        "X-RateLimit-Bucket": "b1",
        "X-RateLimit-Reset-After": "10000",
    }
    state = _update_pacer_state(url, headers)

    assert state is _bucket_state["b1"]
    assert _update_pacer_state(url, {}) is None


# ---------------------------------------------------------------------------
# Proactive pacer — pacing logic in _api_request_inner (Task 3)
# ---------------------------------------------------------------------------


async def test_pacer_pauses_on_remaining_zero(mock_aiohttp: aioresponses) -> None:
    """A response with Remaining: 0 causes the next request to wait."""
    url = f"{BASE_URL}/servers/srv1"
    mock_aiohttp.get(
        url,
        payload={"id": "srv1"},
        headers={
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Limit": "5",
            "X-RateLimit-Bucket": "b1",
            "X-RateLimit-Reset-After": "100",  # 0.1s in ms
        },
    )
    mock_aiohttp.get(
        url,
        payload={"id": "srv1"},
        headers={
            "X-RateLimit-Remaining": "5",
            "X-RateLimit-Limit": "5",
            "X-RateLimit-Bucket": "b1",
            "X-RateLimit-Reset-After": "10000",
        },
    )

    with patch("discord_ferry.migrator.api.asyncio.sleep", new_callable=AsyncMock) as slept:
        async with new_session() as session:
            await _api_request(session, "GET", url, TOKEN)
            await _api_request(session, "GET", url, TOKEN)

    slept.assert_awaited_once()
    assert slept.await_args.args[0] == pytest.approx(0.1, abs=0.02)


async def test_pacer_no_pause_on_remaining_positive(mock_aiohttp: aioresponses) -> None:
    """Remaining: 4 does not trigger a pause."""
    url = f"{BASE_URL}/servers/srv1"
    mock_aiohttp.get(
        url,
        payload={"id": "srv1"},
        headers={
            "X-RateLimit-Remaining": "4",
            "X-RateLimit-Limit": "5",
            "X-RateLimit-Bucket": "b1",
            "X-RateLimit-Reset-After": "10000",
        },
    )
    mock_aiohttp.get(
        url,
        payload={"id": "srv1"},
        headers={
            "X-RateLimit-Remaining": "4",
            "X-RateLimit-Limit": "5",
            "X-RateLimit-Bucket": "b1",
            "X-RateLimit-Reset-After": "10000",
        },
    )

    with patch("discord_ferry.migrator.api.asyncio.sleep", new_callable=AsyncMock) as slept:
        async with new_session() as session:
            await _api_request(session, "GET", url, TOKEN)
            await _api_request(session, "GET", url, TOKEN)

    slept.assert_not_awaited()


async def test_pacer_bucket_state_updated_from_response(
    mock_aiohttp: aioresponses,
) -> None:
    """After a 200, _bucket_state has the response's bucket info."""
    from discord_ferry.migrator.api import _bucket_state, _url_to_bucket

    url = f"{BASE_URL}/servers/srv1"
    mock_aiohttp.get(
        url,
        payload={"id": "srv1"},
        headers={
            "X-RateLimit-Remaining": "3",
            "X-RateLimit-Limit": "5",
            "X-RateLimit-Bucket": "hash123",
            "X-RateLimit-Reset-After": "8000",
        },
    )

    async with new_session() as session:
        await _api_request(session, "GET", url, TOKEN)

    assert "hash123" in _bucket_state
    assert _bucket_state["hash123"].remaining == 3
    assert _bucket_state["hash123"].limit == 5
    assert url in _url_to_bucket
    assert _url_to_bucket[url] == "hash123"


async def test_pacer_first_request_not_delayed(mock_aiohttp: aioresponses) -> None:
    """A URL with no prior state sends immediately."""
    url = f"{BASE_URL}/servers/srv1"
    mock_aiohttp.get(
        url,
        payload={"id": "srv1"},
        headers={
            "X-RateLimit-Remaining": "5",
            "X-RateLimit-Limit": "5",
            "X-RateLimit-Bucket": "b1",
            "X-RateLimit-Reset-After": "10000",
        },
    )

    with patch("discord_ferry.migrator.api.asyncio.sleep", new_callable=AsyncMock) as slept:
        async with new_session() as session:
            await _api_request(session, "GET", url, TOKEN)

    slept.assert_not_awaited()


async def test_pacer_shadow_decrement(mock_aiohttp: aioresponses) -> None:
    """The shadow counter decrements before the request, then the response overwrites it."""
    from discord_ferry.migrator.api import _bucket_state

    url = f"{BASE_URL}/servers/srv1"
    mock_aiohttp.get(
        url,
        payload={"id": "srv1"},
        headers={
            "X-RateLimit-Remaining": "2",
            "X-RateLimit-Limit": "5",
            "X-RateLimit-Bucket": "b1",
            "X-RateLimit-Reset-After": "10000",
        },
    )
    mock_aiohttp.get(
        url,
        payload={"id": "srv1"},
        headers={
            "X-RateLimit-Remaining": "1",
            "X-RateLimit-Limit": "5",
            "X-RateLimit-Bucket": "b1",
            "X-RateLimit-Reset-After": "10000",
        },
    )

    async with new_session() as session:
        await _api_request(session, "GET", url, TOKEN)
        await _api_request(session, "GET", url, TOKEN)
        # After the second response, _update_pacer_state overwrites the shadow
        # with the server's actual value. The shadow decrement happened before
        # the request (protecting against concurrency), but the response
        # refreshes it. So remaining == 1 (from the header), not 0 (from the
        # decrement).
        assert _bucket_state["b1"].remaining == 1


async def test_pacer_5xx_retries_refund_decrement(mock_aiohttp: aioresponses) -> None:
    """A request that exhausts retries on 502 burns only one rate-limit unit, not one per retry."""
    from discord_ferry.migrator.api import _bucket_state

    url = f"{BASE_URL}/servers/srv1"
    # Prime the pacer so the bucket has a known remaining count.
    mock_aiohttp.get(
        url,
        payload={"id": "srv1"},
        headers={
            "X-RateLimit-Remaining": "3",
            "X-RateLimit-Limit": "5",
            "X-RateLimit-Bucket": "b1",
            "X-RateLimit-Reset-After": "10000",
        },
    )
    for _ in range(3):
        mock_aiohttp.get(
            url,
            status=502,
            body="Bad Gateway",
        )

    async with new_session() as session:
        await _api_request(session, "GET", url, TOKEN)
        with pytest.raises(MigrationError, match="API request failed after 3 retries"):
            await _api_request(session, "GET", url, TOKEN)
        # Three 502 retries refunded the first two decrements; the last attempt
        # (which raises) left exactly one unit consumed. Before the refund fix
        # this was 0 (three decrements, no refresh).
        assert _bucket_state["b1"].remaining == 2


# ---------------------------------------------------------------------------
# Proactive pacer — remaining scenario tests (Task 4)
# ---------------------------------------------------------------------------


async def test_pacer_429_fires_when_stale(mock_aiohttp: aioresponses) -> None:
    """The 429 retry path fires if the pacer's shadow was stale."""
    url = f"{BASE_URL}/servers/srv1"
    mock_aiohttp.get(
        url,
        payload={"id": "srv1"},
        headers={
            "X-RateLimit-Remaining": "1",
            "X-RateLimit-Limit": "5",
            "X-RateLimit-Bucket": "b1",
            "X-RateLimit-Reset-After": "10000",
        },
    )
    mock_aiohttp.get(
        url,
        status=429,
        payload={"retry_after": 100},
        headers={
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Limit": "5",
            "X-RateLimit-Bucket": "b1",
            "X-RateLimit-Reset-After": "100",
        },
    )
    mock_aiohttp.get(
        url,
        payload={"id": "srv1"},
        headers={
            "X-RateLimit-Remaining": "5",
            "X-RateLimit-Limit": "5",
            "X-RateLimit-Bucket": "b1",
            "X-RateLimit-Reset-After": "10000",
        },
    )
    async with new_session() as session:
        await _api_request(session, "GET", url, TOKEN)
        await _api_request(session, "GET", url, TOKEN)  # gets 429, retries, succeeds


async def test_pacer_429_publishes_state_before_its_delay(
    mock_aiohttp: aioresponses,
) -> None:
    url = f"{BASE_URL}/servers/srv1"
    headers = {
        "X-RateLimit-Remaining": "0",
        "X-RateLimit-Limit": "5",
        "X-RateLimit-Bucket": "b1",
        "X-RateLimit-Reset-After": "10000",
    }
    mock_aiohttp.get(
        url,
        payload={"_id": "srv1"},
        headers={**headers, "X-RateLimit-Remaining": "1"},
    )
    mock_aiohttp.get(url, status=429, payload={"retry_after": 0}, headers=headers)
    mock_aiohttp.get(
        url,
        payload={"_id": "srv1"},
        headers={**headers, "X-RateLimit-Remaining": "5"},
    )
    events: list[str] = []
    real_update = api_module._update_pacer_state

    def record_update(
        request_url: str,
        response_headers: Mapping[str, str],
    ) -> _BucketState | None:
        events.append("state")
        return real_update(request_url, response_headers)

    async def record_sleep(delay: float) -> None:
        events.append("sleep")

    with (
        patch(
            "discord_ferry.migrator.api._update_pacer_state",
            side_effect=record_update,
        ),
        patch("discord_ferry.migrator.api.asyncio.sleep", side_effect=record_sleep),
    ):
        async with new_session() as session:
            await _api_request(session, "GET", url, TOKEN)
            events.clear()
            await _api_request(session, "GET", url, TOKEN)
    assert events[:2] == ["state", "sleep"]


async def test_pacer_429_retry_uses_one_matching_window_sleep(
    mock_aiohttp: aioresponses,
) -> None:
    url = f"{BASE_URL}/servers/srv1"
    headers = {
        "X-RateLimit-Remaining": "0",
        "X-RateLimit-Limit": "5",
        "X-RateLimit-Bucket": "b1",
        "X-RateLimit-Reset-After": "10000",
    }
    mock_aiohttp.get(
        url,
        payload={"_id": "srv1"},
        headers={**headers, "X-RateLimit-Remaining": "1"},
    )
    mock_aiohttp.get(
        url,
        status=429,
        payload={"retry_after": 0},
        headers={**headers, "Retry-After": "10"},
    )
    mock_aiohttp.get(
        url,
        payload={"_id": "srv1"},
        headers={**headers, "X-RateLimit-Remaining": "5"},
    )
    calls, sleep = _sleep_capture()
    with patch("discord_ferry.migrator.api.asyncio.sleep", sleep):
        async with new_session() as session:
            await _api_request(session, "GET", url, TOKEN)
            await _api_request(session, "GET", url, TOKEN)
    assert calls == [10.0]


async def test_pacer_429_retry_keeps_later_request_waiting(
    mock_aiohttp: aioresponses,
) -> None:
    url = f"{BASE_URL}/servers/srv1"
    headers = {
        "X-RateLimit-Limit": "5",
        "X-RateLimit-Bucket": "b1",
        "X-RateLimit-Reset-After": "10000",
    }
    mock_aiohttp.get(
        url,
        payload={"_id": "srv1"},
        headers={**headers, "X-RateLimit-Remaining": "1"},
    )
    mock_aiohttp.get(
        url,
        status=429,
        payload={"retry_after": 0},
        headers={**headers, "X-RateLimit-Remaining": "0", "Retry-After": "3"},
    )
    mock_aiohttp.get(
        url,
        payload={"_id": "srv1"},
        headers={
            **headers,
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset-After": "7000",
        },
    )
    mock_aiohttp.get(
        url,
        payload={"_id": "srv1"},
        headers={**headers, "X-RateLimit-Remaining": "5"},
    )
    now = [0.0]
    calls: list[float] = []

    async def advance(delay: float) -> None:
        calls.append(delay)
        now[0] += delay

    with (
        patch("discord_ferry.migrator.api.time.monotonic", side_effect=lambda: now[0]),
        patch("discord_ferry.migrator.api.asyncio.sleep", side_effect=advance),
    ):
        async with new_session() as session:
            await _api_request(session, "GET", url, TOKEN)
            await _api_request(session, "GET", url, TOKEN)
            await _api_request(session, "GET", url, TOKEN)
    assert calls == [3.0, 7.0]


async def test_pacer_429_retry_does_not_bypass_replacement_state(
    mock_aiohttp: aioresponses,
) -> None:
    limited_url = f"{BASE_URL}/servers/srv1"
    replacement_url = f"{BASE_URL}/servers/srv2"
    headers = {
        "X-RateLimit-Limit": "5",
        "X-RateLimit-Bucket": "b1",
        "X-RateLimit-Reset-After": "10000",
    }
    mock_aiohttp.get(
        limited_url,
        payload={"_id": "srv1"},
        headers={**headers, "X-RateLimit-Remaining": "1"},
    )
    mock_aiohttp.get(
        limited_url,
        status=429,
        payload={"retry_after": 0},
        headers={**headers, "X-RateLimit-Remaining": "0", "Retry-After": "3"},
    )
    mock_aiohttp.get(
        limited_url,
        payload={"_id": "srv1"},
        headers={**headers, "X-RateLimit-Remaining": "5"},
    )
    mock_aiohttp.get(
        replacement_url,
        payload={"_id": "srv2"},
        headers={**headers, "X-RateLimit-Remaining": "5"},
    )
    mock_aiohttp.get(
        replacement_url,
        payload={"_id": "srv2"},
        headers={
            **headers,
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset-After": "2000",
        },
    )
    limited_sleeping = asyncio.Event()
    release_limited = asyncio.Event()
    calls: list[tuple[str, float]] = []

    async def controlled_sleep(delay: float) -> None:
        task = asyncio.current_task()
        assert task is not None
        calls.append((task.get_name(), delay))
        if task.get_name() == "limited" and delay == pytest.approx(3.0):
            limited_sleeping.set()
            await release_limited.wait()

    with patch("discord_ferry.migrator.api.asyncio.sleep", side_effect=controlled_sleep):
        async with new_session() as session:
            await _api_request(session, "GET", limited_url, TOKEN)
            await _api_request(session, "GET", replacement_url, TOKEN)
            limited = asyncio.create_task(
                _api_request(session, "GET", limited_url, TOKEN),
                name="limited",
            )
            await limited_sleeping.wait()
            replacement = asyncio.create_task(
                _api_request(session, "GET", replacement_url, TOKEN),
                name="replacement",
            )
            await replacement
            release_limited.set()
            await limited

    limited_waits = [delay for name, delay in calls if name == "limited"]
    replacement_waits = [delay for name, delay in calls if name == "replacement"]
    assert limited_waits == pytest.approx([3.0, 2.0], abs=0.1)
    assert replacement_waits == pytest.approx([10.0], abs=0.1)


async def test_pacer_429_retry_still_charges_matching_state(
    mock_aiohttp: aioresponses,
) -> None:
    from discord_ferry.migrator.api import _bucket_state

    url = f"{BASE_URL}/servers/srv1"
    headers = {
        "X-RateLimit-Limit": "5",
        "X-RateLimit-Bucket": "b1",
        "X-RateLimit-Reset-After": "10000",
    }
    mock_aiohttp.get(
        url,
        payload={"_id": "srv1"},
        headers={**headers, "X-RateLimit-Remaining": "1"},
    )
    mock_aiohttp.get(
        url,
        status=429,
        payload={"retry_after": 0},
        headers={**headers, "X-RateLimit-Remaining": "1", "Retry-After": "10"},
    )
    mock_aiohttp.get(
        url,
        payload={"_id": "srv1"},
        headers={**headers, "X-RateLimit-Remaining": "5", "X-Test-Retry": "1"},
    )
    remaining_before_refresh: list[int] = []
    real_update = api_module._update_pacer_state

    def capture_retry_charge(
        request_url: str,
        response_headers: Mapping[str, str],
    ) -> _BucketState | None:
        if response_headers.get("X-Test-Retry") == "1":
            remaining_before_refresh.append(_bucket_state["b1"].remaining)
        return real_update(request_url, response_headers)

    with (
        patch("discord_ferry.migrator.api.asyncio.sleep", new_callable=AsyncMock),
        patch(
            "discord_ferry.migrator.api._update_pacer_state",
            side_effect=capture_retry_charge,
        ),
    ):
        async with new_session() as session:
            await _api_request(session, "GET", url, TOKEN)
            await _api_request(session, "GET", url, TOKEN)
    assert remaining_before_refresh == [0]


async def test_pacer_429_incomplete_headers_bypass_only_the_charged_state(
    mock_aiohttp: aioresponses,
) -> None:
    from discord_ferry.migrator.api import _bucket_state, _url_to_bucket

    url = f"{BASE_URL}/servers/srv1"
    unprimed_url = f"{BASE_URL}/servers/srv2"
    headers = {
        "X-RateLimit-Limit": "5",
        "X-RateLimit-Bucket": "b1",
        "X-RateLimit-Reset-After": "10000",
    }
    mock_aiohttp.get(
        url,
        payload={"_id": "srv1"},
        headers={**headers, "X-RateLimit-Remaining": "1"},
    )
    mock_aiohttp.get(
        url,
        status=429,
        payload={"retry_after": 0},
        headers={"Retry-After": "3"},
    )
    mock_aiohttp.get(url, payload={"_id": "srv1"})
    mock_aiohttp.get(
        unprimed_url,
        status=429,
        payload={"retry_after": 0},
        headers={"Retry-After": "3"},
    )
    mock_aiohttp.get(unprimed_url, payload={"_id": "srv2"})
    now = [0.0]
    calls: list[float] = []

    async def advance(delay: float) -> None:
        calls.append(delay)
        now[0] += delay

    with (
        patch("discord_ferry.migrator.api.time.monotonic", side_effect=lambda: now[0]),
        patch("discord_ferry.migrator.api.asyncio.sleep", side_effect=advance),
    ):
        async with new_session() as session:
            await _api_request(session, "GET", url, TOKEN)
            await _api_request(session, "GET", url, TOKEN)
            await _api_request(session, "GET", unprimed_url, TOKEN)
    assert calls == [3.0, 3.0]
    assert unprimed_url not in _url_to_bucket
    assert _bucket_state["b1"].remaining == 0


async def test_pacer_429_cancellation_preserves_shared_state(
    mock_aiohttp: aioresponses,
) -> None:
    url = f"{BASE_URL}/servers/srv1"
    headers = {
        "X-RateLimit-Limit": "5",
        "X-RateLimit-Bucket": "b1",
        "X-RateLimit-Reset-After": "10000",
    }
    mock_aiohttp.get(
        url,
        payload={"_id": "srv1"},
        headers={**headers, "X-RateLimit-Remaining": "1"},
    )
    mock_aiohttp.get(
        url,
        status=429,
        payload={"retry_after": 0},
        headers={**headers, "X-RateLimit-Remaining": "0", "Retry-After": "3"},
    )
    mock_aiohttp.get(
        url,
        payload={"_id": "srv1"},
        headers={**headers, "X-RateLimit-Remaining": "5"},
    )
    async with new_session() as session:
        await _api_request(session, "GET", url, TOKEN)
        with (
            patch(
                "discord_ferry.migrator.api.asyncio.sleep",
                side_effect=asyncio.CancelledError(),
            ),
            pytest.raises(asyncio.CancelledError),
        ):
            await _api_request(session, "GET", url, TOKEN)
        calls, sleep = _sleep_capture()
        with patch("discord_ferry.migrator.api.asyncio.sleep", sleep):
            await _api_request(session, "GET", url, TOKEN)
    assert calls[0] == pytest.approx(10.0, abs=0.1)


async def test_pacer_429_repeated_limits_keep_recovery_rules(
    mock_aiohttp: aioresponses,
) -> None:
    normal_url = f"{BASE_URL}/servers/srv1"
    recovery_url = f"{BASE_URL}/channels/ch1/messages"
    mock_aiohttp.get(normal_url, status=429, headers={"Retry-After": "0"}, repeat=True)
    mock_aiohttp.post(recovery_url, status=429, headers={"Retry-After": "0"}, repeat=True)
    hook = AsyncMock()
    async with new_session() as session:
        with patch("discord_ferry.migrator.api.asyncio.sleep", new_callable=AsyncMock):
            with pytest.raises(MigrationError, match="after 3 retries"):
                await _api_request(session, "GET", normal_url, TOKEN)
            with pytest.raises(MigrationError) as caught:
                await api_send_message(
                    session,
                    BASE_URL,
                    TOKEN,
                    "ch1",
                    idempotency_key="test-key",
                    message_recovery=hook,
                )
    assert caught.value.disposition == "confirmed_rejected"
    assert caught.value.http_status == 429
    assert api_module._circuit_state.consecutive_failures == 0
    assert get_rate_multiplier() > 1.0
    hook.assert_not_awaited()


async def test_pacer_two_live_requests_do_not_share_the_bypass(
    mock_aiohttp: aioresponses,
) -> None:
    from discord_ferry.migrator.api import _url_to_bucket

    limited_url = f"{BASE_URL}/servers/srv1"
    later_url = f"{BASE_URL}/servers/srv2"
    headers = {
        "X-RateLimit-Limit": "5",
        "X-RateLimit-Bucket": "b1",
        "X-RateLimit-Reset-After": "10000",
    }
    mock_aiohttp.get(
        limited_url,
        payload={"_id": "srv1"},
        headers={**headers, "X-RateLimit-Remaining": "1"},
    )
    mock_aiohttp.get(
        limited_url,
        status=429,
        payload={"retry_after": 0},
        headers={**headers, "X-RateLimit-Remaining": "0", "Retry-After": "3"},
    )
    mock_aiohttp.get(
        limited_url,
        payload={"_id": "srv1"},
        headers={**headers, "X-RateLimit-Remaining": "5"},
    )
    mock_aiohttp.get(later_url, payload={"_id": "srv2"})
    limited_sleeping = asyncio.Event()
    release_limited = asyncio.Event()
    calls: list[tuple[str, float]] = []

    async def controlled_sleep(delay: float) -> None:
        task = asyncio.current_task()
        assert task is not None
        calls.append((task.get_name(), delay))
        if task.get_name() == "limited" and delay == 3.0:
            limited_sleeping.set()
            await release_limited.wait()

    with patch("discord_ferry.migrator.api.asyncio.sleep", side_effect=controlled_sleep):
        async with new_session() as session:
            await _api_request(session, "GET", limited_url, TOKEN)
            limited = asyncio.create_task(
                _api_request(session, "GET", limited_url, TOKEN),
                name="limited",
            )
            await limited_sleeping.wait()
            _url_to_bucket[later_url] = "b1"
            later = asyncio.create_task(
                _api_request(session, "GET", later_url, TOKEN),
                name="later",
            )
            await later
            release_limited.set()
            await limited

    limited_waits = [delay for name, delay in calls if name == "limited"]
    later_waits = [delay for name, delay in calls if name == "later"]
    assert limited_waits == [3.0]
    assert later_waits == pytest.approx([10.0], abs=0.1)


async def test_pacer_shadow_clamps_negative(mock_aiohttp: aioresponses) -> None:
    """Shadow counter going negative clamps to 0, not left negative."""
    from discord_ferry.migrator.api import _bucket_state, _url_to_bucket

    url = f"{BASE_URL}/servers/srv1"
    _url_to_bucket[url] = "b1"
    _bucket_state["b1"] = _BucketState(remaining=1, limit=5, reset_at=time.monotonic() + 100)

    mock_aiohttp.get(
        url,
        payload={"id": "srv1"},
        headers={
            "X-RateLimit-Remaining": "5",
            "X-RateLimit-Limit": "5",
            "X-RateLimit-Bucket": "b1",
            "X-RateLimit-Reset-After": "10000",
        },
    )

    async with new_session() as session:
        await _api_request(session, "GET", url, TOKEN)
        assert _bucket_state["b1"].remaining >= 0


async def test_pacer_different_bucket_not_delayed(mock_aiohttp: aioresponses) -> None:
    """An exhausted bucket does not delay a request to a different bucket."""
    from discord_ferry.migrator.api import _bucket_state, _url_to_bucket

    _bucket_state["bucket_A"] = _BucketState(remaining=0, limit=5, reset_at=time.monotonic() + 100)
    _url_to_bucket[f"{BASE_URL}/servers/srv1"] = "bucket_A"

    url2 = f"{BASE_URL}/channels/ch1"
    mock_aiohttp.get(
        url2,
        payload={"_id": "ch1"},
        headers={
            "X-RateLimit-Remaining": "15",
            "X-RateLimit-Limit": "15",
            "X-RateLimit-Bucket": "bucket_B",
            "X-RateLimit-Reset-After": "10000",
        },
    )
    with patch("discord_ferry.migrator.api.asyncio.sleep", new_callable=AsyncMock) as slept:
        async with new_session() as session:
            await _api_request(session, "GET", url2, TOKEN)

    slept.assert_not_awaited()


async def test_pacer_reset_after_expiry(mock_aiohttp: aioresponses) -> None:
    """After the reset time passes, a previously-exhausted bucket sends immediately."""
    from discord_ferry.migrator.api import _bucket_state, _url_to_bucket

    url = f"{BASE_URL}/servers/srv1"
    _url_to_bucket[url] = "b1"
    _bucket_state["b1"] = _BucketState(remaining=0, limit=5, reset_at=time.monotonic() - 0.01)

    mock_aiohttp.get(
        url,
        payload={"id": "srv1"},
        headers={
            "X-RateLimit-Remaining": "5",
            "X-RateLimit-Limit": "5",
            "X-RateLimit-Bucket": "b1",
            "X-RateLimit-Reset-After": "10000",
        },
    )
    with patch("discord_ferry.migrator.api.asyncio.sleep", new_callable=AsyncMock) as slept:
        async with new_session() as session:
            await _api_request(session, "GET", url, TOKEN)

    slept.assert_not_awaited()


async def test_pacer_debug_log_on_pace(
    mock_aiohttp: aioresponses,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A paced pause produces a debug log line with the bucket hash."""
    url = f"{BASE_URL}/servers/srv1"
    mock_aiohttp.get(
        url,
        payload={"id": "srv1"},
        headers={
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Limit": "5",
            "X-RateLimit-Bucket": "b1",
            "X-RateLimit-Reset-After": "100",
        },
    )
    mock_aiohttp.get(
        url,
        payload={"id": "srv1"},
        headers={
            "X-RateLimit-Remaining": "5",
            "X-RateLimit-Limit": "5",
            "X-RateLimit-Bucket": "b1",
            "X-RateLimit-Reset-After": "10000",
        },
    )
    with caplog.at_level(logging.DEBUG, logger="discord_ferry.migrator.api"):
        async with new_session() as session:
            await _api_request(session, "GET", url, TOKEN)
            await _api_request(session, "GET", url, TOKEN)
    assert any("Pacer" in r.message and "b1" in r.message for r in caplog.records)


async def test_pacer_no_debug_log_when_not_paced(
    mock_aiohttp: aioresponses,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A non-paced request produces no pacing log line."""
    url = f"{BASE_URL}/servers/srv1"
    mock_aiohttp.get(
        url,
        payload={"id": "srv1"},
        headers={
            "X-RateLimit-Remaining": "5",
            "X-RateLimit-Limit": "5",
            "X-RateLimit-Bucket": "b1",
            "X-RateLimit-Reset-After": "10000",
        },
    )
    mock_aiohttp.get(
        url,
        payload={"id": "srv1"},
        headers={
            "X-RateLimit-Remaining": "5",
            "X-RateLimit-Limit": "5",
            "X-RateLimit-Bucket": "b1",
            "X-RateLimit-Reset-After": "10000",
        },
    )
    with caplog.at_level(logging.DEBUG, logger="discord_ferry.migrator.api"):
        async with new_session() as session:
            await _api_request(session, "GET", url, TOKEN)
            await _api_request(session, "GET", url, TOKEN)
    assert not any("Pacer" in r.message for r in caplog.records)
