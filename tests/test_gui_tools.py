"""Tests for the GUI tool pages and their shared runner (issue #484 and children)."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from nicegui.testing import User

    from discord_ferry.core.events import MigrationEvent
    from discord_ferry.parser.models import DCEExport

# The User-fixture tests below need the routes re-registered inside the
# simulation; nicegui_app.py reloads both gui and gui_tools for that.
pytestmark = pytest.mark.nicegui_main_file("tests/nicegui_app.py")

# A realistic-length opaque Stoat token, so the redaction test can actually fail
# (a token too short to trigger the mask would pass a broken implementation).
_TOKEN = "01F8MECHZX3TBDFGH4JKLMNPQR_opaque_base64url_like_secret_value"


@pytest.mark.parametrize("dry_run", [False, True])
def test_repair_verdict_requires_real_permission_evidence_but_preserves_preview(dry_run):
    from discord_ferry import gui_tools
    from discord_ferry.migrator.verify import RepairOutcome
    from discord_ferry.state import MigrationState

    failed, label, colour = gui_tools._repair_verdict(
        RepairOutcome(dry_run=dry_run), MigrationState()
    )
    assert failed is not dry_run
    assert colour != "text-green-600"
    assert "Repair complete" not in label


@pytest.mark.parametrize("effects", ["none_confirmed", "changes_confirmed", "changes_possible"])
async def test_repair_page_keeps_actual_actions_and_permission_effects_after_stop(
    user, tmp_path, user_store, tab_store, monkeypatch, effects
):
    from discord_ferry import gui_tools
    from discord_ferry.core.events import MigrationEvent
    from discord_ferry.core.permissions import PermissionOutcome, PermissionProblem
    from discord_ferry.migrator.verify import RepairOutcome
    from discord_ferry.state import MigrationState

    exports = tmp_path / "exports"
    exports.mkdir()
    user_store.update({"stoat_url": "https://api.test", "output_dir": str(tmp_path)})
    tab_store["token"] = _TOKEN
    outcome = RepairOutcome(
        permissions=PermissionOutcome(
            "recheck",
            "readback_mismatch",
            effects,
            (PermissionProblem("readback_mismatch", (), None, "Review source access " + _TOKEN),),
        ),
        recreated_channels=[{"discord_id": "333", "stoat_id": "synthetic-confirmed-id"}],
    )

    async def stopped(config, state, selected, on_event):
        on_event(MigrationEvent(phase="repair", status="error", message="Permission safety stop"))
        return outcome

    monkeypatch.setattr(gui_tools, "run_repair", stopped)
    monkeypatch.setattr(gui_tools, "parse_export_directory", lambda path: [])
    monkeypatch.setattr(gui_tools, "load_state", lambda path: MigrationState())
    await user.open("/tools/repair")
    await user.should_see("Run repair")
    user.find("Export directory").elements.pop().set_value(str(exports))
    user.find("Dry run").elements.pop().set_value(False)
    user.find("Run repair").click()
    await user.should_see("Recreated 1 channels")
    await user.should_see(effects)
    await user.should_see("readback_mismatch")
    await user.should_not_see("nothing changed")
    await user.should_not_see("Repair complete.")
    await user.should_not_see("Review source access " + _TOKEN)


async def test_check_page_passes_cached_source_evidence_without_refresh(
    user, tmp_path, user_store, tab_store, monkeypatch
):
    from unittest.mock import AsyncMock

    from discord_ferry import discord, gui_tools
    from discord_ferry.discord.metadata import save_discord_metadata
    from discord_ferry.migrator.verify import CheckReport
    from discord_ferry.state import MigrationState
    from tests.test_metadata_refresh import valid_metadata

    metadata = valid_metadata()
    save_discord_metadata(metadata, tmp_path)
    user_store.update({"stoat_url": "https://api.test", "output_dir": str(tmp_path)})
    tab_store["token"] = _TOKEN
    check = AsyncMock(return_value=CheckReport())
    refresh = AsyncMock(side_effect=AssertionError("Read-only check refreshed source evidence"))
    monkeypatch.setattr(gui_tools, "run_check", check)
    monkeypatch.setattr(gui_tools, "load_state", lambda path: MigrationState())
    monkeypatch.setattr(discord, "refresh_permission_metadata", refresh)
    await user.open("/tools/check")
    await user.should_see("Run check")
    user.find("Run check").click()
    await user.should_see("Check passed.")
    assert check.await_args.kwargs["permission_metadata"] == metadata
    refresh.assert_not_called()


def test_repair_failure_set_is_shared_and_exact() -> None:
    """SC-1.8: the repair pass-or-fail set is one shared constant, exact."""
    from discord_ferry.migrator.verify import UNREPAIRED_WARNING_TYPES

    assert (
        frozenset(
            {
                "no_recorded_name",
                "not_in_export",
                "forum_index_not_repairable",
                # #311 forum-index repair: a missing forum index is now recreated,
                # but a gone forum category leaves it unrepairable and forces exit 1.
                "forum_index_category_missing",
                # #311: a forum-index rebuild that failed during repair (phase="repair").
                "forum_index_rebuild_failed",
                # #1142: an extra pinned forum index repair found but could not remove.
                "forum_index_duplicate_remove_failed",
                # #307 emoji repair: could-not-recreate and failed-rewrite both
                # leave something failing. emoji_in_split_tail is excluded (partial
                # restore of a recreated emoji), matching the CLI comment.
                "emoji_missing_media",
                "emoji_rewrite_failed",
                # #344 role attribute repair: an attempted-and-failed colour, hoist
                # or icon edit leaves the role's appearance broken. role_attributes_not_restored
                # is excluded (the no-metadata degradation, no_discord_metadata shape).
                "role_colour_failed",
                "role_attributes_failed",
                "role_icon_download_failed",
                "role_icon_upload_failed",
                # #1062: restoring a recreated channel's slowmode or voice limit failed.
                "channel_attributes_failed",
                # #1060 server-default convergence: an owner edit is outstanding,
                # or the check could not read the stored default. Both are failed
                # operations. server_default_reset is excluded because it records
                # a convergence repair completed, matching the CLI comment.
                "server_default_manual",
                "server_default_check_failed",
                "permission_unsupported",
                "permission_unverified",
                "permission_write_rejected",
                "permission_write_uncertain",
                "permission_readback_mismatch",
                "permission_interrupted",
            }
        )
        == UNREPAIRED_WARNING_TYPES
    )


def test_a_refused_gradient_does_not_fail_a_repair() -> None:
    """SC-6.8 (#1247): the flat colour was applied, so nothing is left failing.

    role_gradient_refused is absent on purpose, like emoji_in_split_tail. role_colour_failed,
    which means no colour was set at all, is still a repair failure.
    """
    from discord_ferry.migrator.verify import UNREPAIRED_WARNING_TYPES

    assert "role_gradient_refused" not in UNREPAIRED_WARNING_TYPES
    assert "role_colour_failed" in UNREPAIRED_WARNING_TYPES


def test_prepare_registers_secret_before_semaphore(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """SC-1.2: the token is registered before anything else the helper does."""
    from discord_ferry import gui_tools

    calls: list[str] = []
    api = gui_tools._api
    monkeypatch.setattr(gui_tools, "register_secret", lambda *a, **k: calls.append("secret"))
    monkeypatch.setattr(api, "init_request_semaphore", lambda *a, **k: calls.append("sem"))
    monkeypatch.setattr(gui_tools, "_semaphore_is_set", lambda: False)
    monkeypatch.setattr(gui_tools, "format_proxy_notices", lambda: calls.append("proxy") or [])

    gui_tools.prepare_tool_call("tok")

    assert calls[0] == "secret"


def test_prepare_inits_semaphore_only_when_unset(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """SC-1.4: a read-only page must not swap the semaphore mid-flight."""
    from discord_ferry import gui_tools

    monkeypatch.setattr(gui_tools, "register_secret", lambda *a, **k: None)
    monkeypatch.setattr(gui_tools, "format_proxy_notices", lambda: [])

    inited: list[int] = []
    api = gui_tools._api
    monkeypatch.setattr(api, "init_request_semaphore", lambda *a, **k: inited.append(1))

    monkeypatch.setattr(gui_tools, "_semaphore_is_set", lambda: True)
    gui_tools.prepare_tool_call("tok")
    assert inited == []  # already set: not re-inited

    monkeypatch.setattr(gui_tools, "_semaphore_is_set", lambda: False)
    gui_tools.prepare_tool_call("tok")
    assert inited == [1]  # unset: inited once


def test_prepare_returns_proxy_notices(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """SC-1.5: the helper surfaces proxy notices for the page to render."""
    from discord_ferry import gui_tools

    monkeypatch.setattr(gui_tools, "register_secret", lambda *a, **k: None)
    monkeypatch.setattr(gui_tools, "_semaphore_is_set", lambda: True)
    monkeypatch.setattr(gui_tools, "format_proxy_notices", lambda: ["proxy: on"])

    assert gui_tools.prepare_tool_call("tok") == ["proxy: on"]


def test_token_source_resolve_returns_session_when_present() -> None:
    """SC-1.1: session token wins, no field involved."""
    from discord_ferry.gui_tools import _TokenSource

    src = _TokenSource(session="tok", field=None)
    assert src.resolve() == "tok"


def test_token_source_resolve_returns_field_value_when_no_session() -> None:
    """SC-1.2: with no session, the field's value is used."""
    from types import SimpleNamespace

    from discord_ferry.gui_tools import _TokenSource

    src = _TokenSource(session=None, field=SimpleNamespace(value="typed-tok"))
    assert src.resolve() == "typed-tok"


def test_token_source_resolve_none_for_empty_or_whitespace() -> None:
    """SC-1.3: empty, whitespace, or None field resolves to None (refuse the run)."""
    from types import SimpleNamespace

    from discord_ferry.gui_tools import _TokenSource

    for bad in ("", "   ", None):
        src = _TokenSource(session=None, field=SimpleNamespace(value=bad))
        assert src.resolve() is None


def test_tab_token_returns_none_with_no_nicegui_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    """A direct resolver call has no client slot from which tab storage can resolve."""
    from nicegui import core
    from nicegui.slot import Slot, get_task_id

    from discord_ferry.gui_tools import _tab_token

    task_id = get_task_id()
    previous_stack = Slot.stacks.pop(task_id, None)
    monkeypatch.setattr(core, "script_mode", True)
    try:
        assert _tab_token() is None
    finally:
        if previous_stack is not None:
            Slot.stacks[task_id] = previous_stack


def test_token_source_resolve_strips_surrounding_whitespace() -> None:
    """SC-1.4: a pasted trailing newline is stripped; internal token is intact."""
    from types import SimpleNamespace

    from discord_ferry.gui_tools import _TokenSource

    src = _TokenSource(session=None, field=SimpleNamespace(value="  tok\n"))
    assert src.resolve() == "tok"


def test_safe_push_masks_token() -> None:
    """SC-1.3: a token in a log-widget line is masked at the push site.

    register_secret alone protects the Python-logging sink; the ui.log widget is
    a separate sink the formatter never sees, and check/probe do no redaction of
    their own. Proven by scratchpad/proto_redaction.py.
    """
    from discord_ferry import gui_tools
    from discord_ferry.core.security import register_secret, reset_secret_registry

    reset_secret_registry()
    register_secret("stoat", _TOKEN)
    pushed: list[str] = []

    gui_tools._safe_push(pushed.append, f"[ERROR] boom: {_TOKEN}")

    assert _TOKEN not in pushed[0]  # masked at the push site
    assert _TOKEN in f"[ERROR] boom: {_TOKEN}"  # control: an unsanitized push would leak it
    reset_secret_registry()


def test_run_tool_error_path_sanitizes_and_reports_none(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """run_tool routes an exception to a sanitized log line and hands the callback None."""
    from discord_ferry import gui_tools
    from discord_ferry.core.security import register_secret, reset_secret_registry

    reset_secret_registry()
    register_secret("stoat", _TOKEN)

    # Run the background coroutine synchronously instead of scheduling it.
    monkeypatch.setattr(gui_tools.background_tasks, "create", lambda coro: asyncio.run(coro))

    pushed: list[str] = []
    done: list[object] = []

    async def _boom() -> None:
        raise RuntimeError(f"failed with {_TOKEN}")

    gui_tools.run_tool(contextlib.nullcontext(), pushed.append, _boom, done.append)

    assert done == [None]  # callback got None on error
    assert pushed and _TOKEN not in pushed[0]  # error line was sanitized
    reset_secret_registry()


def test_run_tool_permission_stop_preserves_masked_guidance_and_effects(monkeypatch):
    from discord_ferry import gui_tools
    from discord_ferry.core.permissions import PermissionOutcome, PermissionProblem
    from discord_ferry.core.security import register_secret
    from discord_ferry.errors import PermissionSafetyError

    register_secret("stoat", _TOKEN)
    monkeypatch.setattr(gui_tools.background_tasks, "create", lambda coro: asyncio.run(coro))
    pushed, done = [], []

    async def stopped():
        raise PermissionSafetyError(
            PermissionOutcome(
                "recheck",
                "readback_mismatch",
                "changes_possible",
                (PermissionProblem("readback_mismatch", (), None, "Review access " + _TOKEN),),
            )
        )

    gui_tools.run_tool(contextlib.nullcontext(), pushed.append, stopped, done.append)
    assert done == [None]
    assert any("changes_possible" in line for line in pushed)
    assert any("Review access" in line for line in pushed)
    assert all(_TOKEN not in line for line in pushed)


async def test_tools_landing_lists_tools(user: User) -> None:
    """SC-1.1: /tools is reachable and lists every tool."""
    await user.open("/tools")
    for name in (
        "Check",
        "Repair",
        "Retry",
        "Probe",
        "Blueprint export",
        "Build",
        "Validate",
        "Stats",
        "TLS check",
    ):
        await user.should_see(name)


def test_status_colour_covers_every_check_status() -> None:
    """SC-1.7: every CheckReport status maps to a colour, none falls through."""
    from discord_ferry import gui_tools
    from discord_ferry.migrator.verify import STATUSES

    for status in STATUSES:
        assert status in gui_tools._STATUS_COLOURS
    # probe uses ok/warn/fail, a subset already covered above
    for status in ("ok", "warn", "fail"):
        assert gui_tools._status_colour(status)
    # an unknown status resolves to a defined default, never a crash
    assert gui_tools._status_colour("nonsense")


def test_check_rows_one_per_result_with_status_and_detail() -> None:
    """SC-2.1: the check table has a row per result carrying status and detail."""
    from discord_ferry import gui_tools
    from discord_ferry.migrator.verify import CheckReport

    report = CheckReport()
    report.add(name="general", status="ok", kind="channel_present", detail="present")
    report.add(name="mods", status="fail", kind="channel_missing", detail="missing on target")

    rows = gui_tools._check_rows(report)

    assert len(rows) == 2
    assert rows[0]["name"] == "general"
    assert rows[0]["status"] == "ok"
    assert rows[0]["detail"] == "present"
    assert rows[1]["colour"] == gui_tools._status_colour("fail")
    assert report.counts()["fail"] == 1


async def test_check_page_shows_token_field_when_session_empty(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
) -> None:
    """SC-1.5: no session token -> a token field, not the dead-end message."""
    user_store["stoat_url"] = "https://example.invalid"
    tab_store.pop("token", None)

    await user.open("/tools/check")
    await user.should_see("Stoat token")
    await user.should_see("Run check")
    await user.should_not_see("Session expired")


async def test_check_page_refuses_run_with_empty_token(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
) -> None:
    """SC-1.7: empty field -> the engine is never called."""
    user_store["stoat_url"] = "https://example.invalid"
    tab_store.pop("token", None)

    called = False

    async def spy_check(*a, **k):  # type: ignore[no-untyped-def]
        nonlocal called
        called = True
        raise AssertionError("run_check must not be reached with an empty token")

    with patch("discord_ferry.gui_tools.run_check", new=spy_check):
        await user.open("/tools/check")
        user.find("Run check").click()
    assert called is False


async def test_check_page_uses_entered_token_when_session_empty(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """SC-1.6: a filled field flows into run_check as the token arg."""
    user_store["stoat_url"] = "https://example.invalid"
    user_store["output_dir"] = str(tmp_path)
    tab_store.pop("token", None)

    seen: dict[str, object] = {}

    async def fake_check(  # type: ignore[no-untyped-def]
        stoat_url, token, state, on_event, *, session=None, permission_metadata=None
    ):
        seen["token"] = token
        from discord_ferry.migrator.verify import CheckReport

        return CheckReport()

    with (
        patch("discord_ferry.gui_tools.load_state", return_value=object()),
        patch("discord_ferry.gui_tools.run_check", new=fake_check),
    ):
        await user.open("/tools/check")
        user.find("Stoat token").elements.pop().set_value(_TOKEN)
        user.find("Run check").click()
        await user.should_see("passed")  # verdict rendered after the run
    assert seen["token"] == _TOKEN


async def test_check_page_streams_banners_and_renders_table(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """SC-2.2: the two banners reach the log, then the table renders."""
    from discord_ferry.core.events import MigrationEvent
    from discord_ferry.migrator.verify import CheckReport

    user_store["stoat_url"] = "https://example.invalid"
    user_store["output_dir"] = str(tmp_path)
    tab_store["token"] = _TOKEN

    report = CheckReport()
    report.add(name="general", status="ok", kind="channel_present", detail="present")

    async def fake_check(  # type: ignore[no-untyped-def]
        stoat_url, token, state, on_event, *, session=None, permission_metadata=None
    ):
        on_event(
            MigrationEvent(phase="check", status="started", message="Checking server structure...")
        )
        on_event(
            MigrationEvent(phase="check", status="started", message="Checking each channel...")
        )
        return report

    with (
        patch("discord_ferry.gui_tools.load_state", return_value=object()),
        patch("discord_ferry.gui_tools.run_check", new=fake_check),
    ):
        await user.open("/tools/check")
        user.find("Run check").click()
        await user.should_see("Checking server structure")  # first banner streamed
        await user.should_see("1 ok")  # the report's counts line rendered after the run


def test_check_verdict_matches_has_failures() -> None:
    """SC-2.4 / SC-I1: the GUI verdict tracks report.has_failures, same as the CLI."""
    from discord_ferry import gui_tools
    from discord_ferry.migrator.verify import CheckReport

    clean = CheckReport()
    clean.add(name="general", status="ok", kind="channel_present", detail="present")
    failing = CheckReport()
    failing.add(name="mods", status="fail", kind="channel_missing", detail="missing")

    clean_label, _ = gui_tools._check_verdict(clean)
    fail_label, _ = gui_tools._check_verdict(failing)

    assert clean.has_failures is False
    assert failing.has_failures is True
    assert clean_label != fail_label
    # parity: the verdict is a pure function of has_failures
    assert ("problem" in fail_label.lower()) and ("passed" in clean_label.lower())


async def test_check_page_shows_cannot_check_on_checkerror(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """SC-2.3: a CheckError (dry-run or server-less state) shows a clear message."""
    from discord_ferry.errors import CheckError

    user_store["stoat_url"] = "https://example.invalid"
    user_store["output_dir"] = str(tmp_path)
    tab_store["token"] = _TOKEN

    async def raises_check_error(*a, **k):  # type: ignore[no-untyped-def]
        raise CheckError("state is a dry run, nothing was migrated")

    with (
        patch("discord_ferry.gui_tools.load_state", return_value=object()),
        patch("discord_ferry.gui_tools.run_check", new=raises_check_error),
    ):
        await user.open("/tools/check")
        user.find("Run check").click()
        await user.should_see("Cannot check this migration")


def test_check_rows_sanitizes_server_controlled_text() -> None:
    """Chunk-2 review: the table is a rendered sink, so name/detail are sanitized.

    A token in a server-controlled field would otherwise reach the table, which
    the logging formatter does not cover (same class as the log-widget sink).
    """
    from discord_ferry import gui_tools
    from discord_ferry.core.security import register_secret, reset_secret_registry
    from discord_ferry.migrator.verify import CheckReport

    reset_secret_registry()
    register_secret("stoat", _TOKEN)
    report = CheckReport()
    report.add(
        name=f"chan-{_TOKEN}",
        status="fail",
        kind="channel_missing",
        detail=f"detail with {_TOKEN} in it",
    )

    rows = gui_tools._check_rows(report)

    assert _TOKEN not in rows[0]["name"]
    assert _TOKEN not in rows[0]["detail"]
    # control: the token really was in the source fields
    assert _TOKEN in report.results[0].detail
    reset_secret_registry()


def test_probe_rows_one_per_check_with_status_and_detail() -> None:
    """Chunk 6 Task 13: the probe table has a row per check carrying status and detail."""
    from discord_ferry import gui_tools
    from discord_ferry.migrator.probe import ProbeReport

    report = ProbeReport()
    report.add("autumn_reachable", "ok", "https://autumn (version 1)")
    report.add("voice_channel", "warn", "voice unsupported on this instance")

    rows = gui_tools._probe_rows(report)

    assert len(rows) == 2
    assert rows[0]["name"] == "autumn_reachable"
    assert rows[0]["status"] == "ok"
    assert rows[0]["detail"] == "https://autumn (version 1)"
    assert rows[1]["colour"] == gui_tools._status_colour("warn")


def test_probe_rows_sanitizes_server_controlled_text() -> None:
    """The probe detail is instance-controlled text, so it is sanitized at the sink."""
    from discord_ferry import gui_tools
    from discord_ferry.core.security import register_secret, reset_secret_registry
    from discord_ferry.migrator.probe import ProbeReport

    reset_secret_registry()
    register_secret("stoat", _TOKEN)
    report = ProbeReport()
    report.add("rate_limit", "ok", f"headers leaked {_TOKEN}")

    rows = gui_tools._probe_rows(report)

    assert _TOKEN not in rows[0]["detail"]
    assert _TOKEN in report.checks[0].detail  # control: the token really was in the source
    reset_secret_registry()


def test_probe_report_summary_counts_by_status() -> None:
    """render_probe_report's summary line counts ok/warn/fail from the checks."""
    from discord_ferry import gui_tools
    from discord_ferry.migrator.probe import ProbeReport

    report = ProbeReport()
    report.add("a", "ok", "x")
    report.add("b", "warn", "y")
    report.add("c", "fail", "z")

    assert gui_tools._probe_counts(report) == {"ok": 1, "warn": 1, "fail": 1}


async def test_probe_page_bounces_without_token(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
) -> None:
    """SC-2.2: probe shows a token field, not the session-expired dead end (#524)."""
    user_store["stoat_url"] = "https://example.invalid"
    tab_store.pop("token", None)

    await user.open("/tools/probe")
    await user.should_see("Stoat token")
    await user.should_not_see("Session expired")


async def test_probe_page_requires_test_server_id(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
) -> None:
    """Chunk 6 Task 14: probe refuses to run with no test server id; run_probe not called."""
    from unittest.mock import AsyncMock

    user_store["stoat_url"] = "https://example.invalid"
    tab_store["token"] = _TOKEN

    with patch("discord_ferry.gui_tools.run_probe", new=AsyncMock()) as probe_mock:
        await user.open("/tools/probe")
        # URL and token defaulted from storage; test-server-id left blank.
        user.find("Run probe").click()
        await user.should_see("throwaway test server ID")
        assert probe_mock.await_count == 0


async def test_probe_page_deep_requires_confirmation(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
) -> None:
    """Chunk 6 Task 14: deep shows the orphan warning and blocks the call until confirmed."""
    from unittest.mock import AsyncMock

    user_store["stoat_url"] = "https://example.invalid"
    tab_store["token"] = _TOKEN

    with patch("discord_ferry.gui_tools.run_probe", new=AsyncMock()) as probe_mock:
        await user.open("/tools/probe")
        user.find("Throwaway test server ID").elements.pop().set_value("srv-throwaway")
        user.find("Deep probe").elements.pop().set_value(True)
        await user.should_see("leaves orphaned files")  # warning shown before any call
        user.find("Run probe").click()
        await user.should_see("Confirm the deep-probe warning")
        assert probe_mock.await_count == 0  # blocked until confirmed


async def test_probe_page_deep_confirm_resets_when_toggled_off(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
) -> None:
    """Whole-branch review: turning deep off then on again must not carry a stale confirm.

    Binding only the confirm box's visibility would hide it while keeping value True,
    so a re-tick of deep could run a deep probe without a fresh acknowledgement.
    """
    from unittest.mock import AsyncMock

    user_store["stoat_url"] = "https://example.invalid"
    tab_store["token"] = _TOKEN

    with patch("discord_ferry.gui_tools.run_probe", new=AsyncMock()) as probe_mock:
        await user.open("/tools/probe")
        user.find("Throwaway test server ID").elements.pop().set_value("srv-throwaway")
        deep = user.find("Deep probe").elements.pop()
        deep.set_value(True)  # confirm box is now visible, so it can be found
        confirm = user.find("I understand the deep probe").elements.pop()
        confirm.set_value(True)
        deep.set_value(False)  # toggling deep off resets the confirmation
        assert confirm.value is False
        deep.set_value(True)  # re-enabling deep still shows an unconfirmed box
        assert confirm.value is False
        user.find("Run probe").click()
        await user.should_see("Confirm the deep-probe warning")
        assert probe_mock.await_count == 0  # blocked: the stale tick did not carry


async def test_probe_page_registers_token_and_renders(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    """Chunk 6 Task 14: a valid run registers the token via the runner and renders the table."""
    from discord_ferry import gui_tools
    from discord_ferry.migrator.probe import ProbeReport

    user_store["stoat_url"] = "https://example.invalid"
    tab_store["token"] = _TOKEN

    registered: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui_tools, "register_secret", lambda name, value: registered.append((name, value))
    )

    report = ProbeReport()
    report.add("autumn_reachable", "ok", "https://autumn (version 1)")

    async def fake_probe(stoat_url, token, server_id, on_event, *, deep=False, session=None):  # type: ignore[no-untyped-def]
        return report

    with patch("discord_ferry.gui_tools.run_probe", new=fake_probe):
        await user.open("/tools/probe")
        user.find("Throwaway test server ID").elements.pop().set_value("srv-throwaway")
        user.find("Run probe").click()
        await user.should_see("1 ok, 0 warn, 0 fail")  # the table's summary rendered

    assert ("stoat", _TOKEN) in registered  # the runner registered the token before the call


def _one_export():  # type: ignore[no-untyped-def]
    """A single parsed export with one text channel, for the blueprint page."""
    from discord_ferry.parser.models import DCEChannel, DCEExport, DCEGuild

    return DCEExport(
        guild=DCEGuild(id="g1", name="My Guild"),
        channel=DCEChannel(id="general", type=0, name="general", category="Text"),
    )


async def test_blueprint_export_page_writes_file(
    user: User,
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """Chunk 7 Task 15b: a valid run writes the blueprint file and reports it."""
    output = tmp_path / "bp.json"

    with patch("discord_ferry.gui_tools.parse_export_directory", return_value=[_one_export()]):
        await user.open("/tools/blueprint-export")
        user.find("Export directory").elements.pop().set_value(str(tmp_path))
        user.find("Output path").elements.pop().set_value(str(output))
        user.find("Export blueprint").click()
        await user.should_see("Blueprint written")

    assert output.exists()


async def test_blueprint_export_page_no_dce_json_error(
    user: User,
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """Chunk 7 Task 15b: an empty parse shows a clear error, not a crash."""
    with patch("discord_ferry.gui_tools.parse_export_directory", return_value=[]):
        await user.open("/tools/blueprint-export")
        user.find("Export directory").elements.pop().set_value(str(tmp_path))
        user.find("Export blueprint").click()
        await user.should_see("No valid DCE JSON files found")


async def test_blueprint_export_page_confirms_before_overwrite(
    user: User,
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """Chunk 7 Task 15b: an existing output is not overwritten until confirmed."""
    output = tmp_path / "bp.json"
    output.write_text("OLD", encoding="utf-8")

    with patch("discord_ferry.gui_tools.parse_export_directory", return_value=[_one_export()]):
        await user.open("/tools/blueprint-export")
        user.find("Export directory").elements.pop().set_value(str(tmp_path))
        user.find("Output path").elements.pop().set_value(str(output))
        user.find("Export blueprint").click()
        await user.should_see("already exists")
        assert output.read_text(encoding="utf-8") == "OLD"  # not overwritten without confirmation

        user.find("Overwrite the output file").elements.pop().set_value(True)
        user.find("Export blueprint").click()
        await user.should_see("Blueprint written")

    assert output.read_text(encoding="utf-8") != "OLD"  # overwritten after ticking Overwrite


def _gui_voice_export() -> DCEExport:
    export = _one_export()
    export.guild.id = "111"
    export.channel.id = "201"
    export.channel.type = 2
    return export


def _write_gui_voice_metadata(folder: Path, *, guild_id: str = "111") -> None:
    from discord_ferry.discord.metadata import ChannelMeta, DiscordMetadata, save_discord_metadata

    save_discord_metadata(
        DiscordMetadata(
            guild_id=guild_id,
            fetched_at="t",
            server_default_permissions=0,
            role_permissions={},
            channel_metadata={"201": ChannelMeta(nsfw=False, user_limit=5)},
        ),
        folder,
    )


async def test_blueprint_export_metadata_cap_offline(user: User, tmp_path: Path) -> None:
    import json

    from aioresponses import aioresponses

    metadata = tmp_path / "metadata"
    _write_gui_voice_metadata(metadata)
    output = tmp_path / "bp.json"
    with (
        patch("discord_ferry.gui_tools.parse_export_directory", return_value=[_gui_voice_export()]),
        aioresponses() as requests,
    ):
        await user.open("/tools/blueprint-export")
        user.find("Export directory").elements.pop().set_value(str(tmp_path))
        user.find("Output path").elements.pop().set_value(str(output))
        user.find("Metadata folder").elements.pop().set_value(str(metadata))
        user.find("Export blueprint").click()
        await user.should_see("Blueprint written")
        assert not requests.requests
    assert json.loads(output.read_text())["categories"][0]["channels"][0]["user_limit"] == 5


@pytest.mark.parametrize("failure", ["missing", "malformed", "wrong-guild", "bad-cap"])
async def test_blueprint_export_metadata_error_preserves_output(
    user: User,
    tmp_path: Path,
    failure: str,
) -> None:
    import json

    metadata = tmp_path / "metadata"
    metadata.mkdir()
    if failure == "wrong-guild":
        _write_gui_voice_metadata(metadata, guild_id="222")
    elif failure == "malformed":
        (metadata / "discord_metadata.json").write_text("{")
    elif failure == "bad-cap":
        _write_gui_voice_metadata(metadata)
        cache = metadata / "discord_metadata.json"
        raw = json.loads(cache.read_text())
        raw["channel_metadata"]["201"]["user_limit"] = "bad-cap-marker"
        cache.write_text(json.dumps(raw))
    output = tmp_path / "bp.json"
    output.write_text("OLD")
    with patch(
        "discord_ferry.gui_tools.parse_export_directory", return_value=[_gui_voice_export()]
    ):
        await user.open("/tools/blueprint-export")
        user.find("Export directory").elements.pop().set_value(str(tmp_path))
        user.find("Output path").elements.pop().set_value(str(output))
        user.find("Metadata folder").elements.pop().set_value(str(metadata))
        user.find("Overwrite the output file").elements.pop().set_value(True)
        user.find("Export blueprint").click()
        await user.should_see("Could not export blueprint")
        await user.should_not_see("bad-cap-marker")
    assert output.read_text() == "OLD"


async def test_build_page_bounces_without_token(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
) -> None:
    """SC-2.2: the build page shows a token field, not the session-expired dead end (#524)."""
    user_store["stoat_url"] = "https://example.invalid"
    tab_store.pop("token", None)

    await user.open("/tools/build")
    await user.should_see("Stoat token")
    await user.should_not_see("Session expired")


async def test_build_page_shows_no_rollback_notice(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
) -> None:
    """Chunk 8 Task 16: the page states the built server cannot be rolled back."""
    user_store["stoat_url"] = "https://example.invalid"
    tab_store["token"] = _TOKEN

    await user.open("/tools/build")
    await user.should_see("rollback tool cannot undo it")


async def test_build_page_requires_exactly_one_source(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """Chunk 8 Task 16: neither and both are rejected; run_build is not called."""
    from unittest.mock import AsyncMock

    user_store["stoat_url"] = "https://example.invalid"
    tab_store["token"] = _TOKEN

    with patch("discord_ferry.gui_tools.run_build", new=AsyncMock()) as build_mock:
        await user.open("/tools/build")
        # Neither a template nor a blueprint file.
        user.find("Build server").click()
        await user.should_see("exactly one source")

        # Both a template and a blueprint file.
        user.find("Template").elements.pop().set_value("gaming")
        user.find("Blueprint file").elements.pop().set_value(str(tmp_path / "bp.json"))
        user.find("Build server").click()
        await user.should_see("exactly one source")

        assert build_mock.await_count == 0


async def test_build_page_runs_and_soft_role_warning_still_succeeds(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    """Chunk 8 Task 17: a build with a role-ordering warning still reports success.

    The role-ordering failure is a warning event inside run_build, not a raise,
    so the page renders the success label rather than the error path. The token is
    registered via the runner before the call.
    """
    from discord_ferry import gui_tools
    from discord_ferry.core.events import MigrationEvent

    user_store["stoat_url"] = "https://example.invalid"
    tab_store["token"] = _TOKEN

    registered: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui_tools, "register_secret", lambda name, value: registered.append((name, value))
    )

    async def fake_build(stoat_url, token, bp, on_event, *, session=None):  # type: ignore[no-untyped-def]
        on_event(MigrationEvent(phase="build", status="warning", message="Role ordering failed: x"))
        return "srv-123"

    with patch("discord_ferry.gui_tools.run_build", new=fake_build):
        await user.open("/tools/build")
        user.find("Template").elements.pop().set_value("gaming")
        user.find("Build server").click()
        await user.should_see("Server built (srv-123)")
        await user.should_not_see("Build failed")

    assert ("stoat", _TOKEN) in registered  # token registered before the build


class _StubState:
    """Minimal stand-in for MigrationState for the repair verdict and page."""

    stoat_server_id = "srv"

    def __init__(self, failed_messages: list) -> None:  # type: ignore[type-arg]
        self.failed_messages = failed_messages


def test_repair_verdict_matches_cli_failure_set() -> None:
    """SC-3.4 / SC-I2: verdict uses state.failed_messages + declined in the shared set."""
    from discord_ferry import gui_tools
    from discord_ferry.core.permissions import PermissionOutcome
    from discord_ferry.migrator.verify import RepairOutcome

    # These shell-only records do not grant operation authority.
    verified = PermissionOutcome("recheck", "verified", "none_confirmed")
    # An unrepaired type -> fail.
    failed, _, _ = gui_tools._repair_verdict(
        RepairOutcome(permissions=verified, declined=[{"type": "no_recorded_name"}]), _StubState([])
    )
    assert failed is True

    # An excluded type (partial merge restore) -> pass, matching the CLI.
    ok, _, _ = gui_tools._repair_verdict(
        RepairOutcome(
            permissions=verified, declined=[{"type": "merge_thread_content_not_restored"}]
        ),
        _StubState([]),
    )
    assert ok is False

    # Leftover failed messages -> fail.
    failed2, _, _ = gui_tools._repair_verdict(
        RepairOutcome(permissions=verified), _StubState([{"id": "1"}])
    )
    assert failed2 is True

    # Nothing wrong -> pass.
    clean, _, _ = gui_tools._repair_verdict(RepairOutcome(permissions=verified), _StubState([]))
    assert clean is False


async def test_repair_page_dry_run_defaults_on(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
) -> None:
    """SC-3.2: the dry-run toggle defaults on."""
    user_store["stoat_url"] = "https://example.invalid"
    tab_store["token"] = _TOKEN

    await user.open("/tools/repair")
    await user.should_see("Dry run")
    checkbox = user.find("Dry run").elements.pop()
    assert checkbox.value is True


async def test_repair_page_refuses_without_export_dir(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
) -> None:
    """SC-3.1: repair refuses to run with no export directory; run_repair not called."""
    user_store["stoat_url"] = "https://example.invalid"
    tab_store["token"] = _TOKEN

    from unittest.mock import AsyncMock

    with patch("discord_ferry.gui_tools.run_repair", new=AsyncMock()) as run_repair_mock:
        await user.open("/tools/repair")
        # export dir left blank
        user.find("Run repair").click()
        await user.should_see("valid export directory")
        assert run_repair_mock.await_count == 0


async def test_repair_page_surfaces_rolled_back_refusal(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """SC-3.3: a rolled-back-state refusal is shown and no success is reported."""
    from discord_ferry.core.events import MigrationEvent
    from discord_ferry.migrator.verify import RepairOutcome

    export_dir = tmp_path / "export"
    export_dir.mkdir()
    user_store["stoat_url"] = "https://example.invalid"
    user_store["output_dir"] = str(tmp_path)
    tab_store["token"] = _TOKEN

    async def refusing_repair(config, state, exports, on_event, **k):  # type: ignore[no-untyped-def]
        on_event(
            MigrationEvent(phase="repair", status="error", message="records a rollback. Refusing.")
        )
        return RepairOutcome()

    with (
        patch("discord_ferry.gui_tools.parse_export_directory", return_value=[]),
        patch("discord_ferry.gui_tools.load_state", return_value=_StubState([])),
        patch("discord_ferry.gui_tools.run_repair", new=refusing_repair),
    ):
        await user.open("/tools/repair")
        user.find("Export directory").elements.pop().set_value(str(export_dir))
        user.find("Run repair").click()
        await user.should_see("Refusing")
        await user.should_see("Repair refused")
        await user.should_not_see("Repair complete.")


async def test_retry_page_refuses_without_export_dir(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
) -> None:
    """SC-4.1: retry refuses without a valid export dir; run_retry_failed not called."""
    from unittest.mock import AsyncMock

    user_store["stoat_url"] = "https://example.invalid"
    tab_store["token"] = _TOKEN

    with patch("discord_ferry.gui_tools.run_retry_failed", new=AsyncMock()) as retry_mock:
        await user.open("/tools/retry")
        user.find("Run retry").click()
        await user.should_see("valid export directory")
        assert retry_mock.await_count == 0


async def test_retry_page_reports_succeeded_and_failed(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """SC-4.2: the page shows N succeeded, M still failed from state.failed_messages."""
    export_dir = tmp_path / "export"
    export_dir.mkdir()
    user_store["stoat_url"] = "https://example.invalid"
    user_store["output_dir"] = str(tmp_path)
    tab_store["token"] = _TOKEN

    async def fake_retry(config, state, exports, on_event, **k):  # type: ignore[no-untyped-def]
        state.failed_messages.clear()  # two were pending; both now succeed

    with (
        patch("discord_ferry.gui_tools.parse_export_directory", return_value=[object()]),
        patch(
            "discord_ferry.gui_tools.load_state",
            return_value=_StubState([{"id": "1"}, {"id": "2"}]),
        ),
        patch("discord_ferry.gui_tools.run_retry_failed", new=fake_retry),
    ):
        await user.open("/tools/retry")
        user.find("Export directory").elements.pop().set_value(str(export_dir))
        user.find("Run retry").click()
        await user.should_see("2 succeeded, 0 still failed")


async def test_retry_page_handles_no_failures(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """SC-4.3: with nothing failed, the page reports 0 and 0 without erroring."""
    export_dir = tmp_path / "export"
    export_dir.mkdir()
    user_store["stoat_url"] = "https://example.invalid"
    user_store["output_dir"] = str(tmp_path)
    tab_store["token"] = _TOKEN

    async def fake_retry(config, state, exports, on_event, **k):  # type: ignore[no-untyped-def]
        return None  # early return: nothing to do

    with (
        patch("discord_ferry.gui_tools.parse_export_directory", return_value=[object()]),
        patch("discord_ferry.gui_tools.load_state", return_value=_StubState([])),
        patch("discord_ferry.gui_tools.run_retry_failed", new=fake_retry),
    ):
        await user.open("/tools/retry")
        user.find("Export directory").elements.pop().set_value(str(export_dir))
        user.find("Run retry").click()
        await user.should_see("0 succeeded, 0 still failed")


async def test_no_tool_page_renders_a_raw_token(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """SC-I4: a token in an engine exception never reaches a tool page's rendered output.

    The page registers the token (prepare_tool_call) before the run, and run_tool
    sanitizes the error at the log-widget push site. Each page is exercised; the
    error label is the positive control (proving the flow ran) so should_not_see
    is not vacuous for the rendered label/table surface.
    """
    export_dir = tmp_path / "export"
    export_dir.mkdir()
    user_store["stoat_url"] = "https://example.invalid"
    user_store["output_dir"] = str(tmp_path)
    tab_store["token"] = _TOKEN

    async def boom(*a, **k):  # type: ignore[no-untyped-def]
        raise RuntimeError(f"upstream said {_TOKEN}")

    # Check page: run_check raises with the token in its message.
    with (
        patch("discord_ferry.gui_tools.load_state", return_value=_StubState([])),
        patch("discord_ferry.gui_tools.run_check", new=boom),
    ):
        await user.open("/tools/check")
        user.find("Run check").click()
        await user.should_see("Check failed")  # positive control: the error path ran
        await user.should_not_see(_TOKEN)

    # Repair and retry pages: same, with the export dir filled in.
    for route, button, target, label in (
        ("/tools/repair", "Run repair", "run_repair", "Repair failed"),
        ("/tools/retry", "Run retry", "run_retry_failed", "Retry failed"),
    ):
        with (
            patch("discord_ferry.gui_tools.parse_export_directory", return_value=[object()]),
            patch("discord_ferry.gui_tools.load_state", return_value=_StubState([])),
            patch(f"discord_ferry.gui_tools.{target}", new=boom),
        ):
            await user.open(route)
            user.find("Export directory").elements.pop().set_value(str(export_dir))
            user.find(button).click()
            await user.should_see(label)  # positive control: the error path ran
            await user.should_not_see(_TOKEN)


async def test_check_page_shows_cannot_check_on_migration_error(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """Whole-branch review: a MigrationError (rate limit / breaker) is caught like the CLI."""
    from discord_ferry.errors import MigrationError

    user_store["stoat_url"] = "https://example.invalid"
    user_store["output_dir"] = str(tmp_path)
    tab_store["token"] = _TOKEN

    async def raises_migration_error(*a, **k):  # type: ignore[no-untyped-def]
        raise MigrationError("circuit breaker open")

    with (
        patch("discord_ferry.gui_tools.load_state", return_value=_StubState([])),
        patch("discord_ferry.gui_tools.run_check", new=raises_migration_error),
    ):
        await user.open("/tools/check")
        user.find("Run check").click()
        await user.should_see("Cannot check this migration")
        await user.should_not_see("Check failed")  # not the generic error path


# ---------------------------------------------------------------------------
# Phase 3: validate (#492), stats (#493), tls-check (#494)
# ---------------------------------------------------------------------------


async def test_validate_page_no_dce_json_error(
    user: User,
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """#492: an empty parse shows a clear error, not a crash."""
    with patch("discord_ferry.gui_tools.parse_export_directory", return_value=[]):
        await user.open("/tools/validate")
        user.find("Export directory").elements.pop().set_value(str(tmp_path))
        user.find("Validate export").click()
        await user.should_see("No valid DCE JSON files found")


async def test_validate_page_reports_a_refused_export_file(
    user: User,
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """#988: a refused channel file stops the scan, and the page says why."""
    (tmp_path / "chan.json").write_text("[" * 200_000 + "]" * 200_000, encoding="utf-8")
    await user.open("/tools/validate")
    user.find("Export directory").elements.pop().set_value(str(tmp_path))
    user.find("Validate export").click()
    await user.should_see("chan.json is nested too deeply to load")


async def test_validate_page_renders_warnings_and_ack_reason(
    user: User,
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """#492: warnings render, and the plain-text-mentions acknowledgement reason shows."""
    warnings = [
        {"type": "rendered_markdown", "message": "3 mentions written as plain text", "count": "3"}
    ]

    with (
        patch("discord_ferry.gui_tools.parse_export_directory", return_value=[object()]),
        patch("discord_ferry.gui_tools.validate_export", return_value=warnings),
        patch(
            "discord_ferry.gui_tools.acknowledgement_required",
            return_value="3 message(s) have mentions written as plain text.",
        ),
    ):
        await user.open("/tools/validate")
        user.find("Export directory").elements.pop().set_value(str(tmp_path))
        user.find("Validate export").click()
        await user.should_see("mentions written as plain text")
        await user.should_see("1 warning(s)")


async def test_validate_page_clean_export(
    user: User,
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """#492: a clean export reports no warnings."""
    with (
        patch("discord_ferry.gui_tools.parse_export_directory", return_value=[object()]),
        patch("discord_ferry.gui_tools.validate_export", return_value=[]),
    ):
        await user.open("/tools/validate")
        user.find("Export directory").elements.pop().set_value(str(tmp_path))
        user.find("Validate export").click()
        await user.should_see("Export looks good")


def _fake_summary(last_error: str | None = None):  # type: ignore[no-untyped-def]
    """A StateSummary-shaped stub for the stats row-builder test."""
    from types import SimpleNamespace

    fidelity = SimpleNamespace(
        overall=98.5, messages=99.0, attachments=100.0, embeds=None, replies=50.0, reactions=None
    )
    return SimpleNamespace(
        channels=3,
        roles=2,
        categories=1,
        emojis=0,
        messages=1234,
        attachments_uploaded=10,
        attachments_skipped=1,
        pins_applied=2,
        reactions_applied=5,
        replies_linked=4,
        replies_total=8,
        embeds_total=0,
        embeds_dropped=0,
        failed_messages=0,
        prior_messages_total=0,
        error_count=1 if last_error else 0,
        warning_count=0,
        last_error=last_error,
        last_warning=None,
        fidelity=fidelity,
        rollback=None,
        channel_breakdown={},
        is_dry_run=False,
        stoat_server_id="01SRV",
        duration_seconds=12.0,
        duration_state="complete",
        current_phase="report",
    )


def test_stats_rows_maps_summary_and_sanitizes_last_error() -> None:
    """#493: the stats rows carry the counters and mask a token in last_error."""
    from discord_ferry import gui_tools
    from discord_ferry.core.security import register_secret, reset_secret_registry

    reset_secret_registry()
    register_secret("stoat", _TOKEN)
    rows = gui_tools._stats_rows(_fake_summary(last_error=f"boom {_TOKEN}"))

    by_item = {r["item"]: r["value"] for r in rows}
    assert by_item["Channels"] == "3"
    assert by_item["Messages migrated"] == "1,234"
    assert by_item["Fidelity embeds"] == "n/a"  # None denominator, not 0%
    assert by_item["Elapsed"] == "00:00:12"  # timing parity with the CLI (12.0s complete)
    errors_row = next(r["value"] for r in rows if r["item"] == "Errors")
    assert _TOKEN not in errors_row  # the last-error preview was sanitized
    reset_secret_registry()


def test_stats_rows_elapsed_states() -> None:
    """#493: the Elapsed row mirrors the CLI's trinary duration handling."""
    from discord_ferry import gui_tools

    def elapsed_for(state: str, seconds: float | None):  # type: ignore[no-untyped-def]
        summary = _fake_summary()
        summary.duration_state = state
        summary.duration_seconds = seconds
        rows = gui_tools._stats_rows(summary)  # type: ignore[arg-type]
        return next(r["value"] for r in rows if r["item"] == "Elapsed")

    assert elapsed_for("in_progress", None) == "in progress"
    assert elapsed_for("unknown", None) == "unknown"
    assert elapsed_for("complete", 3661.0) == "01:01:01"


async def test_stats_page_renders_summary(
    user: User,
    user_store: dict[str, object],
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """#493: a valid state renders the summary (the server-id label is the positive control)."""
    user_store["output_dir"] = str(tmp_path)

    with (
        patch("discord_ferry.gui_tools.load_state", return_value=object()),
        patch("discord_ferry.gui_tools.summarize_state", return_value=_fake_summary()),
    ):
        await user.open("/tools/stats")
        user.find("Show stats").click()
        await user.should_see("Stoat server 01SRV")  # label, not a table cell


async def test_stats_page_missing_state_error(
    user: User,
    user_store: dict[str, object],
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """#493: a missing or invalid state file shows a clear error."""
    from discord_ferry.errors import StateError

    user_store["output_dir"] = str(tmp_path)

    with patch("discord_ferry.gui_tools.load_state", side_effect=StateError("no state.json found")):
        await user.open("/tools/stats")
        user.find("Show stats").click()
        await user.should_see("Cannot read this migration")


async def test_tls_check_page_renders_both_groups(
    user: User,
) -> None:
    """#494: the TLS trust and proxy groups both render from the describe functions."""
    with (
        patch(
            "discord_ferry.gui_tools.describe_trust",
            return_value={"trust-source": "certifi+system"},
        ),
        patch("discord_ferry.gui_tools.describe_proxy", return_value={"proxy-source": "none"}),
    ):
        await user.open("/tools/tls-check")
        await user.should_see("TLS trust")
        await user.should_see("certifi+system")
        await user.should_see("Proxy")
        await user.should_see("proxy-source")


@pytest.mark.parametrize(
    "route",
    ["/tools/check", "/tools/repair", "/tools/retry", "/tools/probe", "/tools/build"],
)
async def test_token_pages_open_with_real_tab_storage(user: User, route: str) -> None:
    """The five token pages render before NiceGUI's tab store is connected (#1194)."""
    await user.open(route)
    await user.should_see("Stoat token")


async def test_check_page_uses_real_tab_token_after_connect(user: User, tmp_path: Path) -> None:
    """An empty field falls back to the connected tab's session token (#1194)."""
    from nicegui import app

    from discord_ferry.migrator.verify import CheckReport

    seen: dict[str, str] = {}

    async def fake_check(
        stoat_url: str,
        token: str,
        state: object,
        on_event: Callable[[MigrationEvent], None],
        *,
        session: object | None = None,
        permission_metadata: object | None = None,
    ) -> CheckReport:
        seen["token"] = token
        return CheckReport()

    with (
        patch("discord_ferry.gui_tools.load_state", return_value=object()),
        patch("discord_ferry.gui_tools.run_check", new=fake_check),
    ):
        await user.open("/tools/check")
        with user.client:
            app.storage.tab["token"] = _TOKEN
        user.find("Output directory").elements.pop().set_value(str(tmp_path))
        user.find("Stoat URL").elements.pop().set_value("https://api.test")
        user.find("Run check").click()
        await user.should_see("Check passed.")

    assert seen["token"] == _TOKEN


async def test_check_page_prefers_entered_token_to_real_tab_token(
    user: User,
    tmp_path: Path,
) -> None:
    """A newly entered token overrides the connected tab's fallback token (#1194)."""
    from nicegui import app

    from discord_ferry.migrator.verify import CheckReport

    entered = "entered-token"
    seen: dict[str, str] = {}

    async def fake_check(
        stoat_url: str,
        token: str,
        state: object,
        on_event: Callable[[MigrationEvent], None],
        *,
        session: object | None = None,
        permission_metadata: object | None = None,
    ) -> CheckReport:
        seen["token"] = token
        return CheckReport()

    with (
        patch("discord_ferry.gui_tools.load_state", return_value=object()),
        patch("discord_ferry.gui_tools.run_check", new=fake_check),
    ):
        await user.open("/tools/check")
        with user.client:
            app.storage.tab["token"] = _TOKEN
        user.find("Output directory").elements.pop().set_value(str(tmp_path))
        user.find("Stoat URL").elements.pop().set_value("https://api.test")
        user.find("Stoat token").elements.pop().set_value(entered)
        user.find("Run check").click()
        await user.should_see("Check passed.")

    assert seen["token"] == entered


@pytest.mark.parametrize(
    "route",
    ["/tools/check", "/tools/repair", "/tools/retry", "/tools/probe", "/tools/build"],
)
async def test_every_token_page_shows_field_when_session_empty(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    route: str,
) -> None:
    """SC-2.1: the extracted _token_source helper reaches all five token pages."""
    user_store["stoat_url"] = "https://example.invalid"
    tab_store.pop("token", None)

    await user.open(route)
    await user.should_see("Stoat token")
    await user.should_not_see("Session expired")


async def test_check_page_defaults_dir_from_stashed_output_dir(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """SC-I1: arriving from the completion card (empty session, stashed dir) recovers."""
    user_store["stoat_url"] = "https://example.invalid"
    user_store["output_dir"] = str(tmp_path)  # written by the #518 button
    tab_store.pop("token", None)

    await user.open("/tools/check")
    await user.should_see("Stoat token")  # field shown, not a dead end
    await user.should_see(str(tmp_path))  # dir input defaulted from the stash


@pytest.mark.parametrize(
    "route",
    ["/tools/check", "/tools/repair", "/tools/retry", "/tools/probe", "/tools/build"],
)
async def test_token_pages_show_page_local_stoat_url(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    route: str,
) -> None:
    """Each live tool accepts a one-run Stoat URL without changing the saved value."""
    saved_url = "https://saved.example"
    user_store["stoat_url"] = saved_url
    tab_store["token"] = _TOKEN

    await user.open(route)

    url_input = user.find("Stoat URL").elements.pop()
    assert url_input.value == saved_url
    url_input.set_value("https://one-run.example")
    assert user_store["stoat_url"] == saved_url


async def test_check_page_uses_entered_stoat_url(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    tmp_path: Path,
) -> None:
    """Check sends the URL entered for this run, not the saved default."""
    from discord_ferry.migrator.verify import CheckReport

    user_store.update({"stoat_url": "https://saved.example", "output_dir": str(tmp_path)})
    tab_store["token"] = _TOKEN
    seen: dict[str, str] = {}

    async def fake_check(stoat_url, *args, **kwargs):  # type: ignore[no-untyped-def]
        seen["url"] = stoat_url
        return CheckReport()

    with (
        patch("discord_ferry.gui_tools.load_state", return_value=object()),
        patch("discord_ferry.gui_tools.run_check", new=fake_check),
    ):
        await user.open("/tools/check")
        user.find("Stoat URL").elements.pop().set_value("https://one-run.example")
        user.find("Run check").click()
        await user.should_see("Check passed.")

    assert seen["url"] == "https://one-run.example"


async def test_repair_page_uses_entered_stoat_url(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    tmp_path: Path,
) -> None:
    """Repair carries the page-local URL into its run configuration."""
    from discord_ferry.migrator.verify import RepairOutcome

    export_dir = tmp_path / "export"
    export_dir.mkdir()
    user_store.update({"stoat_url": "https://saved.example", "output_dir": str(tmp_path)})
    tab_store["token"] = _TOKEN
    seen: dict[str, str] = {}

    async def fake_repair(config, *args, **kwargs):  # type: ignore[no-untyped-def]
        seen["url"] = config.stoat_url
        return RepairOutcome(dry_run=True)

    with (
        patch("discord_ferry.gui_tools.parse_export_directory", return_value=[]),
        patch("discord_ferry.gui_tools.load_state", return_value=_StubState([])),
        patch("discord_ferry.gui_tools.run_repair", new=fake_repair),
    ):
        await user.open("/tools/repair")
        user.find("Stoat URL").elements.pop().set_value("https://one-run.example")
        user.find("Export directory").elements.pop().set_value(str(export_dir))
        user.find("Run repair").click()
        await user.should_see("Repair preview.")

    assert seen["url"] == "https://one-run.example"


async def test_retry_page_uses_entered_stoat_url(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    tmp_path: Path,
) -> None:
    """Retry carries the page-local URL into its run configuration."""
    export_dir = tmp_path / "export"
    export_dir.mkdir()
    user_store.update({"stoat_url": "https://saved.example", "output_dir": str(tmp_path)})
    tab_store["token"] = _TOKEN
    seen: dict[str, str] = {}

    async def fake_retry(config, state, *args, **kwargs):  # type: ignore[no-untyped-def]
        seen["url"] = config.stoat_url
        state.failed_messages.clear()

    with (
        patch("discord_ferry.gui_tools.parse_export_directory", return_value=[object()]),
        patch("discord_ferry.gui_tools.load_state", return_value=_StubState([{"id": "1"}])),
        patch("discord_ferry.gui_tools.run_retry_failed", new=fake_retry),
    ):
        await user.open("/tools/retry")
        user.find("Stoat URL").elements.pop().set_value("https://one-run.example")
        user.find("Export directory").elements.pop().set_value(str(export_dir))
        user.find("Run retry").click()
        await user.should_see("1 succeeded, 0 still failed")

    assert seen["url"] == "https://one-run.example"


async def test_probe_page_uses_entered_stoat_url(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
) -> None:
    """Probe sends the URL entered for this run, not the saved default."""
    from discord_ferry.migrator.probe import ProbeReport

    user_store["stoat_url"] = "https://saved.example"
    tab_store["token"] = _TOKEN
    seen: dict[str, str] = {}

    async def fake_probe(stoat_url, *args, **kwargs):  # type: ignore[no-untyped-def]
        seen["url"] = stoat_url
        return ProbeReport()

    with patch("discord_ferry.gui_tools.run_probe", new=fake_probe):
        await user.open("/tools/probe")
        user.find("Stoat URL").elements.pop().set_value("https://one-run.example")
        user.find("Throwaway test server ID").elements.pop().set_value("srv-throwaway")
        user.find("Run probe").click()
        await user.should_see("0 ok, 0 warn, 0 fail")

    assert seen["url"] == "https://one-run.example"


async def test_build_page_uses_entered_stoat_url(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
) -> None:
    """Build sends the URL entered for this run, not the saved default."""
    user_store["stoat_url"] = "https://saved.example"
    tab_store["token"] = _TOKEN
    seen: dict[str, str] = {}

    async def fake_build(stoat_url, *args, **kwargs):  # type: ignore[no-untyped-def]
        seen["url"] = stoat_url
        return "srv-123"

    with patch("discord_ferry.gui_tools.run_build", new=fake_build):
        await user.open("/tools/build")
        user.find("Stoat URL").elements.pop().set_value("https://one-run.example")
        user.find("Template").elements.pop().set_value("gaming")
        user.find("Build server").click()
        await user.should_see("Server built (srv-123)")

    assert seen["url"] == "https://one-run.example"


async def _render_tables(user: User, route: str, render: Callable[[], None]) -> list[object]:
    """Render ``render`` on a throwaway page and return every ui.table on it."""
    from nicegui import ElementFilter, ui

    found: list[object] = []

    @ui.page(route)
    def _page() -> None:
        render()
        found.extend(ElementFilter(kind=ui.table, only_visible=False))

    await user.open(route)
    return found


def _check_report_with(count: int):  # type: ignore[no-untyped-def]
    from discord_ferry.migrator.verify import CheckReport

    report = CheckReport()
    for i in range(count):
        report.add(name=f"chan-{i}", status="ok", kind="channel_present", detail="present")
    return report


def _repair_outcome_with(count: int):  # type: ignore[no-untyped-def]
    from discord_ferry.migrator.verify import RepairOutcome

    return RepairOutcome(
        declined=[{"type": "channel_gone", "detail": f"chan-{i}"} for i in range(count)]
    )


# 25 rows or fewer keep today's table: NiceGUI's default {"rowsPerPage": 0} shows all rows
# with no controls. Above 25, the table pages at 25 rows. The boundary is part of #1670.
_PAGING_CASES = [(3, 0), (25, 0), (26, 25), (30, 25)]


@pytest.mark.parametrize(("count", "rows_per_page"), _PAGING_CASES)
async def test_check_table_pages_only_above_25_rows(
    user: User, count: int, rows_per_page: int
) -> None:
    """#1670: the check results table pages at 25 rows only when it is longer than 25."""
    from nicegui import ui

    from discord_ferry import gui_tools

    tables = await _render_tables(
        user,
        f"/_t_check_{count}",
        lambda: gui_tools.render_check_report(_check_report_with(count)),
    )
    assert len(tables) == 1
    table = tables[0]
    assert isinstance(table, ui.table)
    assert table.pagination == {"rowsPerPage": rows_per_page}
    assert len(table.rows) == count


@pytest.mark.parametrize(("count", "rows_per_page"), _PAGING_CASES)
async def test_repair_declined_table_pages_only_above_25_rows(
    user: User, count: int, rows_per_page: int
) -> None:
    """#1670: the "Could not fix" table pages at 25 rows only when it is longer than 25."""
    from nicegui import ui

    from discord_ferry import gui_tools

    tables = await _render_tables(
        user,
        f"/_t_repair_{count}",
        lambda: gui_tools.render_repair_outcome(_repair_outcome_with(count)),
    )
    assert len(tables) == 1
    table = tables[0]
    assert isinstance(table, ui.table)
    assert table.pagination == {"rowsPerPage": rows_per_page}
    assert len(table.rows) == count


_Q_MESSAGE = "The Stoat address must not contain '?'. Remove it and everything after it."
_PROBE_SERVER = "01HZY3J5Q8K7M2N4P6R8T0V2W4"


@pytest.mark.parametrize(
    ("route", "button", "worker", "needs"),
    [
        ("/tools/check", "Run check", "run_check", None),
        ("/tools/repair", "Run repair", "run_repair", "export"),
        ("/tools/retry", "Run retry", "run_retry_failed", "export"),
        ("/tools/probe", "Run probe", "run_probe", "server"),
        ("/tools/build", "Build server", "run_build", "template"),
    ],
)
async def test_tool_page_refuses_an_unusable_address(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    button: str,
    worker: str,
    needs: str | None,
) -> None:
    from discord_ferry import gui_tools

    calls: list[object] = []
    monkeypatch.setattr(gui_tools, worker, lambda *a, **_k: calls.append(a))
    user_store.update({"stoat_url": "https://s.example/api?x=1", "output_dir": str(tmp_path)})
    tab_store["token"] = _TOKEN
    await user.open(route)
    if needs == "export":
        field = user.find("Export directory (the original DCE export)").elements.pop()
        field.set_value(str(tmp_path))
    elif needs == "server":
        user.find("Throwaway test server ID").elements.pop().set_value(_PROBE_SERVER)
    elif needs == "template":
        user.find("Template").elements.pop().set_value("gaming")
    user.find(button).click()
    await user.should_see(_Q_MESSAGE)
    assert calls == []


async def test_tool_page_trims_a_usable_address(
    user: User,
    user_store: dict[str, object],
    tab_store: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from discord_ferry import gui_tools

    received: list[str] = []

    async def _fake(stoat_url: str, *_a: object, **_k: object) -> None:
        received.append(stoat_url)

    monkeypatch.setattr(gui_tools, "run_probe", _fake)
    user_store["stoat_url"] = "  https://stoat.chat/api  "
    tab_store["token"] = _TOKEN
    await user.open("/tools/probe")
    user.find("Throwaway test server ID").elements.pop().set_value(_PROBE_SERVER)
    user.find("Run probe").click()
    for _ in range(50):
        if received:
            break
        await asyncio.sleep(0.02)
    assert received == ["https://stoat.chat/api"]
