"""Tests for migration report generator."""

import json
from pathlib import Path

import pytest

from discord_ferry.config import FerryConfig
from discord_ferry.core.security import SecureTokenStore, register_secret
from discord_ferry.discord.metadata import (
    DiscordMetadata,
    PermissionPair,
    save_discord_metadata,
)
from discord_ferry.parser.models import DCEChannel, DCEExport, DCEGuild
from discord_ferry.reporter import compute_fidelity_score, generate_markdown_report, generate_report
from discord_ferry.state import JOIN_NOTICE_WORDING, FailedMessage, MigrationState


def _make_config(tmp_path: Path) -> FerryConfig:
    return FerryConfig(
        export_dir=tmp_path,
        stoat_url="https://api.test",
        token="test-token",
        output_dir=tmp_path,
    )


@pytest.mark.parametrize("mode", ["absent", "verified", "unsupported", "confirmed", "uncertain"])
def test_permission_reports_follow_real_runtime_outcome_not_metadata(
    tmp_path: Path, mode: str
) -> None:
    from dataclasses import replace

    from discord_ferry.core.permissions import PermissionProblem
    from tests.test_core_permissions import runtime_case

    config = replace(_make_config(tmp_path), token_store=SecureTokenStore({"proxy": "123"}))
    state = MigrationState(message_map={"123-source": "target-message"})
    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="today",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={},
    )
    save_discord_metadata(meta, tmp_path)
    if mode != "absent":
        _, runtime, _, actual = runtime_case()
        if mode == "verified":
            runtime.verify("c-222", actual)
        else:
            if mode in {"confirmed", "uncertain"}:
                runtime.note_write()
                if mode == "confirmed":
                    runtime.note_write_confirmed()
            reason = "unsupported" if mode == "unsupported" else "write_uncertain"
            runtime.stop(
                reason,
                stage="application",
                problems=(PermissionProblem(reason, ("123-entity",), 20, "Inspect 123"),),
            )
        state.permission_runtime = runtime
    report = generate_report(config, state, [_make_export()])
    generate_markdown_report(config, state, [_make_export()])
    expected = mode == "verified"
    assert report["permissions"]["verified"] is expected
    assert report["summary"]["messages_imported"] == 1
    assert (
        any("Review migrated role permissions" in item["task"] for item in report["checklist"])
        is expected
    )
    stored = json.loads((tmp_path / "migration_report.json").read_text())
    markdown = (tmp_path / "migration_report.md").read_text()
    assert "## Permissions" in markdown
    assert ("**Verified:** yes" in markdown) is expected
    if mode not in {"absent", "verified"}:
        assert stored["permissions"]["problems"][0]["guidance"] == "Inspect ****"
        assert stored["permissions"]["problems"][0]["entity_ids"] == ["123-entity"]
        assert "Inspect 123" not in markdown and "Inspect ****" in markdown
    if mode in {"confirmed", "uncertain"}:
        effects = "changes_confirmed" if mode == "confirmed" else "changes_possible"
        assert stored["permissions"]["effects"] == effects and effects in markdown


def _make_export(
    guild_id: str = "111",
    guild_name: str = "Test Guild",
    channel_id: str = "222",
    channel_name: str = "general",
    message_count: int = 0,
    is_thread: bool = False,
) -> DCEExport:
    guild = DCEGuild(id=guild_id, name=guild_name)
    channel = DCEChannel(id=channel_id, type=0, name=channel_name)
    return DCEExport(
        guild=guild,
        channel=channel,
        messages=[],
        message_count=message_count,
        is_thread=is_thread,
    )


def test_generate_report_structure(tmp_path: Path) -> None:
    """Report contains all required top-level keys."""
    config = _make_config(tmp_path)
    state = MigrationState()
    exports = [_make_export()]

    report = generate_report(config, state, exports)

    assert "started_at" in report
    assert "completed_at" in report
    assert "duration_seconds" in report
    assert "source_guild" in report
    assert "target_server_id" in report
    assert "summary" in report
    assert "warnings" in report
    assert "errors" in report
    assert "maps" in report


def test_report_includes_native_fidelity(tmp_path: Path) -> None:
    """generate_report surfaces native_fidelity_counts under report['native_fidelity']."""
    config = _make_config(tmp_path)
    state = MigrationState()
    state.native_fidelity_counts = {"slowmode": 1}
    exports = [_make_export()]

    report = generate_report(config, state, exports)

    native_fidelity = report["native_fidelity"]
    assert isinstance(native_fidelity, dict)
    assert native_fidelity["slowmode"] == 1

    # The markdown report carries a matching ## Native Fidelity section.
    generate_markdown_report(config, state, exports)
    md = (tmp_path / "migration_report.md").read_text()
    assert "## Native Fidelity" in md
    assert "Slowmode set on 1 channel(s)" in md


def test_report_surfaces_structural_roles(tmp_path: Path) -> None:
    """The markdown report credits recovered structural roles when counted."""
    config = _make_config(tmp_path)
    state = MigrationState()
    state.native_fidelity_counts = {"structural_roles": 3}
    exports = [_make_export()]

    generate_markdown_report(config, state, exports)
    md = (tmp_path / "migration_report.md").read_text()
    assert "## Native Fidelity" in md
    assert "Recovered 3 structural role(s)" in md


def test_generate_report_summary_keys(tmp_path: Path) -> None:
    """Summary dict contains all required keys."""
    config = _make_config(tmp_path)
    state = MigrationState()
    exports = [_make_export()]

    report = generate_report(config, state, exports)
    summary = report["summary"]

    assert isinstance(summary, dict)
    assert "channels_created" in summary
    assert "roles_created" in summary
    assert "categories_created" in summary
    assert "messages_imported" in summary
    assert "messages_skipped" in summary
    assert "attachments_uploaded" in summary
    assert "attachments_skipped" in summary
    assert "emoji_created" in summary
    assert "reactions_added" in summary
    assert "pins_restored" in summary
    assert "threads_flattened" in summary
    assert "errors" in summary
    assert "warnings" in summary


def test_generate_report_counts(tmp_path: Path) -> None:
    """Summary counts match state data."""
    config = _make_config(tmp_path)
    state = MigrationState(
        channel_map={"d1": "s1", "d2": "s2"},
        role_map={"r1": "sr1"},
        category_map={"c1": "sc1", "c2": "sc2", "c3": "sc3"},
        message_map={"m1": "sm1", "m2": "sm2", "m3": "sm3"},
        upload_cache={"file1": "autumn1"},
        attachments_uploaded=1,
        emoji_map={"e1": "se1"},
        pending_pins=[("ch1", "msg1"), ("ch2", "msg2")],
        reactions_applied=5,
        pins_applied=2,
        errors=[{"phase": "messages", "context": "x", "message": "err"}],
        warnings=[{"phase": "structure", "context": "y", "message": "warn"}],
    )
    # total messages = 10, imported = 3, so skipped = 7
    exports = [_make_export(message_count=10)]

    report = generate_report(config, state, exports)
    summary = report["summary"]

    assert summary["channels_created"] == 2
    assert summary["roles_created"] == 1
    assert summary["categories_created"] == 3
    assert summary["messages_imported"] == 3
    assert summary["messages_skipped"] == 7
    assert summary["attachments_uploaded"] == 1
    assert summary["emoji_created"] == 1
    assert summary["reactions_added"] == 5
    assert summary["pins_restored"] == 2
    assert summary["errors"] == 1
    assert summary["warnings"] == 1


def test_generate_report_writes_file(tmp_path: Path) -> None:
    """Report file is written to output_dir."""
    config = _make_config(tmp_path)
    state = MigrationState()
    exports = [_make_export()]

    report = generate_report(config, state, exports)

    report_path = tmp_path / "migration_report.json"
    assert report_path.exists()

    with report_path.open(encoding="utf-8") as f:
        on_disk = json.load(f)

    assert on_disk["started_at"] == report["started_at"]
    assert on_disk["completed_at"] == report["completed_at"]
    assert on_disk["summary"] == report["summary"]


def test_generate_report_duration(tmp_path: Path) -> None:
    """Duration calculated from started_at and completed_at."""
    config = _make_config(tmp_path)
    state = MigrationState(
        started_at="2024-01-01T10:00:00",
        completed_at="2024-01-01T10:01:00",
    )
    exports = [_make_export()]

    report = generate_report(config, state, exports)

    assert report["duration_seconds"] == 60


def test_generate_report_duration_zero_when_missing(tmp_path: Path) -> None:
    """Duration is 0 when started_at or completed_at is empty."""
    config = _make_config(tmp_path)
    state = MigrationState(started_at="", completed_at="")
    exports = [_make_export()]

    report = generate_report(config, state, exports)

    assert report["duration_seconds"] == 0


def test_generate_report_duration_zero_when_only_started(tmp_path: Path) -> None:
    """Duration is 0 when only started_at is set."""
    config = _make_config(tmp_path)
    state = MigrationState(started_at="2024-01-01T10:00:00", completed_at="")
    exports = [_make_export()]

    report = generate_report(config, state, exports)

    assert report["duration_seconds"] == 0


def test_generate_report_empty_exports(tmp_path: Path) -> None:
    """Report handles empty exports list gracefully."""
    config = _make_config(tmp_path)
    state = MigrationState()
    exports: list[DCEExport] = []

    report = generate_report(config, state, exports)

    assert report["source_guild"] == {"id": "", "name": ""}


def test_generate_report_source_guild_from_first_export(tmp_path: Path) -> None:
    """source_guild reflects the first export's guild metadata."""
    config = _make_config(tmp_path)
    state = MigrationState()
    exports = [
        _make_export(guild_id="999", guild_name="My Server"),
        _make_export(guild_id="888", guild_name="Other Server"),
    ]

    report = generate_report(config, state, exports)

    assert report["source_guild"] == {"id": "999", "name": "My Server"}


def test_generate_report_threads_counted(tmp_path: Path) -> None:
    """threads_flattened counts exports with is_thread=True."""
    config = _make_config(tmp_path)
    state = MigrationState()
    exports = [
        _make_export(channel_id="1", is_thread=False),
        _make_export(channel_id="2", is_thread=True),
        _make_export(channel_id="3", is_thread=False),
    ]

    report = generate_report(config, state, exports)

    assert report["summary"]["threads_flattened"] == 1


def test_generate_report_messages_skipped_multiple_exports(tmp_path: Path) -> None:
    """messages_skipped sums message_count across all exports."""
    config = _make_config(tmp_path)
    state = MigrationState(
        message_map={"m1": "sm1", "m2": "sm2"},
    )
    exports = [
        _make_export(channel_id="1", message_count=5),
        _make_export(channel_id="2", message_count=8),
    ]

    report = generate_report(config, state, exports)

    # total = 13, imported = 2, skipped = 11
    assert report["summary"]["messages_skipped"] == 11


def test_generate_report_maps_structure(tmp_path: Path) -> None:
    """maps dict contains channels, roles, and emoji keys."""
    config = _make_config(tmp_path)
    state = MigrationState(
        channel_map={"d1": "s1"},
        role_map={"r1": "sr1"},
        emoji_map={"e1": "se1"},
    )
    exports = [_make_export()]

    report = generate_report(config, state, exports)
    maps = report["maps"]

    assert isinstance(maps, dict)
    assert maps["channels"] == {"d1": "s1"}
    assert maps["roles"] == {"r1": "sr1"}
    assert maps["emoji"] == {"e1": "se1"}


def test_generate_report_target_server_id(tmp_path: Path) -> None:
    """target_server_id comes from state.stoat_server_id."""
    config = _make_config(tmp_path)
    state = MigrationState(stoat_server_id="stoat-abc-123")
    exports = [_make_export()]

    report = generate_report(config, state, exports)

    assert report["target_server_id"] == "stoat-abc-123"


def test_generate_report_creates_output_dir(tmp_path: Path) -> None:
    """output_dir is created if it does not exist."""
    nested = tmp_path / "nested" / "output"
    config = FerryConfig(
        export_dir=tmp_path,
        stoat_url="https://api.test",
        token="test-token",
        output_dir=nested,
    )
    state = MigrationState()
    exports = [_make_export()]

    generate_report(config, state, exports)

    assert (nested / "migration_report.json").exists()


def test_generate_report_reactions_added(tmp_path: Path) -> None:
    """reactions_added equals state.reactions_applied counter."""
    config = _make_config(tmp_path)
    state = MigrationState(reactions_applied=3)
    exports = [_make_export()]

    report = generate_report(config, state, exports)

    assert report["summary"]["reactions_added"] == 3


def test_generate_report_attachments_uploaded_uses_counter(tmp_path: Path) -> None:
    """attachments_uploaded uses state.attachments_uploaded counter, not upload_cache length."""
    config = _make_config(tmp_path)
    state = MigrationState(
        attachments_uploaded=10,
        upload_cache={"file1": "autumn1", "file2": "autumn2"},
    )
    exports = [_make_export()]

    report = generate_report(config, state, exports)

    # Should use the counter, not len(upload_cache)
    assert report["summary"]["attachments_uploaded"] == 10


def test_generate_report_has_nonzero_duration(tmp_path: Path) -> None:
    """Report has positive duration when completed_at is set before generate_report."""
    config = _make_config(tmp_path)
    state = MigrationState(
        started_at="2024-01-01T10:00:00+00:00",
        completed_at="2024-01-01T10:05:00+00:00",
    )
    exports = [_make_export()]

    report = generate_report(config, state, exports)

    assert report["completed_at"] != ""
    assert report["duration_seconds"] == 300


def test_checklist_with_permissions(tmp_path: Path) -> None:
    """Checklist includes permission review items after actual runtime verification."""
    from tests.test_core_permissions import runtime_case

    config = _make_config(tmp_path)
    state = MigrationState()
    exports = [_make_export()]

    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="2024-01-01T00:00:00",
        server_default_permissions=0,
        role_permissions={"r1": PermissionPair(allow=0, deny=0)},
        channel_metadata={},
    )
    save_discord_metadata(meta, tmp_path)

    _, runtime, _, actual = runtime_case()
    runtime.verify("c-222", actual)
    state.permission_runtime = runtime

    report = generate_report(config, state, exports)

    checklist = report["checklist"]
    assert isinstance(checklist, list)
    tasks = [item["task"] for item in checklist]  # type: ignore[index]
    assert any("Review migrated role permissions" in t for t in tasks)
    assert any("Verify channel permission overrides" in t for t in tasks)
    assert not any("Set up role permissions manually" in t for t in tasks)


def test_checklist_ignores_another_servers_metadata_file(tmp_path: Path) -> None:
    """#971 review: the report bound the file to the configured server only."""
    config = _make_config(tmp_path)
    save_discord_metadata(
        DiscordMetadata(
            guild_id="555",
            fetched_at="2024-01-01T00:00:00",
            server_default_permissions=0,
            role_permissions={"r1": PermissionPair(allow=0, deny=0)},
            channel_metadata={},
        ),
        tmp_path,
    )

    report = generate_report(config, MigrationState(), [_make_export(guild_id="111")])

    tasks = [item["task"] for item in report["checklist"]]  # type: ignore[index,union-attr]
    assert any("Set up role permissions manually" in t for t in tasks)
    assert not any("Review migrated role permissions" in t for t in tasks)


def test_checklist_without_permissions(tmp_path: Path) -> None:
    """Checklist includes manual permission setup item when discord_metadata.json is absent."""
    config = _make_config(tmp_path)
    state = MigrationState()
    exports = [_make_export()]

    report = generate_report(config, state, exports)

    checklist = report["checklist"]
    assert isinstance(checklist, list)
    tasks = [item["task"] for item in checklist]  # type: ignore[index]
    assert any("Set up role permissions manually" in t for t in tasks)
    assert not any("Review migrated role permissions" in t for t in tasks)


def test_checklist_with_warnings(tmp_path: Path) -> None:
    """Checklist includes a warnings review item when state.warnings is non-empty."""
    config = _make_config(tmp_path)
    state = MigrationState(
        warnings=[
            {"phase": "messages", "context": "ch1", "message": "warn1"},
            {"phase": "messages", "context": "ch2", "message": "warn2"},
        ]
    )
    exports = [_make_export()]

    report = generate_report(config, state, exports)

    checklist = report["checklist"]
    assert isinstance(checklist, list)
    tasks = [item["task"] for item in checklist]  # type: ignore[index]
    assert any("Review 2 warning(s)" in t for t in tasks)


def test_checklist_with_emoji(tmp_path: Path) -> None:
    """Checklist includes an emoji verification item when state.emoji_map is non-empty."""
    config = _make_config(tmp_path)
    state = MigrationState(emoji_map={"e1": "se1", "e2": "se2"})
    exports = [_make_export()]

    report = generate_report(config, state, exports)

    checklist = report["checklist"]
    assert isinstance(checklist, list)
    tasks = [item["task"] for item in checklist]  # type: ignore[index]
    assert any("Verify custom emoji" in t for t in tasks)


def test_report_includes_user_override_channels(tmp_path: Path) -> None:
    """Report includes user_override_channels when warnings exist."""
    from discord_ferry.discord.metadata import ChannelMeta

    config = _make_config(tmp_path)
    state = MigrationState(
        warnings=[
            {
                "phase": "review",
                "type": "user_override_skipped",
                "message": "Channel general has 3 user-specific permission overrides",
            },
        ]
    )
    exports = [_make_export()]

    # Save metadata with user overrides so report can read it
    meta = DiscordMetadata(
        guild_id="111",
        fetched_at="t",
        server_default_permissions=0,
        role_permissions={},
        channel_metadata={"ch1": ChannelMeta(nsfw=False)},
        user_override_channels=[
            {"channel_id": "ch1", "channel_name": "general", "override_count": 3},
        ],
    )
    save_discord_metadata(meta, tmp_path)

    report = generate_report(config, state, exports)

    checklist = report["checklist"]
    assert isinstance(checklist, list)
    tasks = [item["task"] for item in checklist]  # type: ignore[index]
    assert any("user-specific permission" in t.lower() for t in tasks)


def test_report_no_user_override_checklist_when_none(tmp_path: Path) -> None:
    """Report does not include user override checklist item when no overrides."""
    config = _make_config(tmp_path)
    state = MigrationState()
    exports = [_make_export()]

    report = generate_report(config, state, exports)

    checklist = report["checklist"]
    assert isinstance(checklist, list)
    tasks = [item["task"] for item in checklist]  # type: ignore[index]
    assert not any("user-specific permission" in t.lower() for t in tasks)


# ---------------------------------------------------------------------------
# Orphan upload tracking (S5)
# ---------------------------------------------------------------------------


def test_report_zero_orphans_no_warning(tmp_path: Path) -> None:
    """When all uploads are referenced, report shows orphaned_uploads=0, no orphaned_ids."""
    config = _make_config(tmp_path)
    state = MigrationState(
        autumn_uploads={"autumn1": "att1", "autumn2": "att2"},
        referenced_autumn_ids={"autumn1", "autumn2"},
    )
    exports = [_make_export()]

    report = generate_report(config, state, exports)

    assert report["orphaned_uploads"] == 0
    assert "orphaned_ids" not in report


def test_report_lists_orphaned_ids(tmp_path: Path) -> None:
    """When uploads are not referenced, report includes orphaned_uploads count and IDs."""
    config = _make_config(tmp_path)
    state = MigrationState(
        autumn_uploads={"autumn1": "att1", "autumn2": "att2", "autumn3": "att3"},
        referenced_autumn_ids={"autumn1"},  # only autumn1 was used
    )
    exports = [_make_export()]

    report = generate_report(config, state, exports)

    assert report["orphaned_uploads"] == 2
    assert set(report["orphaned_ids"]) == {"autumn2", "autumn3"}  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Failed message reporting (S1)
# ---------------------------------------------------------------------------


def test_report_includes_failed_message_count_and_ids(tmp_path: Path) -> None:
    """Report includes failed_messages count and failed_message_ids list."""
    config = _make_config(tmp_path)
    state = MigrationState(
        failed_messages=[
            FailedMessage(
                discord_msg_id="msg1",
                stoat_channel_id="ch1",
                error="API timeout",
            ),
            FailedMessage(
                discord_msg_id="msg2",
                stoat_channel_id="ch2",
                error="Rate limited",
                content_preview="hello",
            ),
        ],
    )
    exports = [_make_export()]

    report = generate_report(config, state, exports)

    assert report["failed_messages"] == 2
    assert set(report["failed_message_ids"]) == {"msg1", "msg2"}  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Post-migration validation results (S7)
# ---------------------------------------------------------------------------


def test_report_includes_validation_results(tmp_path: Path) -> None:
    """Report includes 'validation' key when state has validation_results."""
    config = _make_config(tmp_path)
    state = MigrationState(
        validation_results={
            "schema_version": 1,
            "results": [],
            "counts": {"ok": 0, "warn": 0, "fail": 0, "unverifiable": 0},
            "has_failures": False,
        }
    )
    exports = [_make_export()]

    report = generate_report(config, state, exports)

    assert report["validation"] == state.validation_results
    assert report["validation"]["schema_version"] == 1
    assert "schema_version" not in report


def test_report_no_validation_when_empty(tmp_path: Path) -> None:
    """Report does not include 'validation' key when validation_results is empty."""
    config = _make_config(tmp_path)
    state = MigrationState()  # validation_results defaults to {}
    exports = [_make_export()]

    report = generate_report(config, state, exports)

    assert "validation" not in report


# ---------------------------------------------------------------------------
# Markdown migration report (S6)
# ---------------------------------------------------------------------------


def test_markdown_report_file_created(tmp_path: Path) -> None:
    """generate_markdown_report writes migration_report.md to output_dir."""
    config = _make_config(tmp_path)
    state = MigrationState()
    exports = [_make_export()]

    generate_markdown_report(config, state, exports)

    assert (tmp_path / "migration_report.md").exists()


def test_markdown_report_contains_summary(tmp_path: Path) -> None:
    """Markdown report contains key summary table rows."""
    config = _make_config(tmp_path)
    state = MigrationState(
        channel_map={"d1": "s1", "d2": "s2"},
        message_map={"m1": "sm1"},
    )
    exports = [_make_export()]

    generate_markdown_report(config, state, exports)

    content = (tmp_path / "migration_report.md").read_text(encoding="utf-8")
    assert "Channels created" in content
    assert "Messages imported" in content
    assert "| 2 |" in content  # 2 channels
    assert "| 1 |" in content  # 1 message


def test_markdown_report_lists_failed_messages(tmp_path: Path) -> None:
    """Markdown report lists each failed message ID and error."""
    config = _make_config(tmp_path)
    state = MigrationState(
        failed_messages=[
            FailedMessage(discord_msg_id="msg_aaa", stoat_channel_id="ch1", error="Timeout"),
            FailedMessage(discord_msg_id="msg_bbb", stoat_channel_id="ch2", error="Rate limited"),
        ],
    )
    exports = [_make_export()]

    generate_markdown_report(config, state, exports)

    content = (tmp_path / "migration_report.md").read_text(encoding="utf-8")
    assert "msg_aaa" in content
    assert "msg_bbb" in content
    assert "Timeout" in content
    assert "Rate limited" in content


_HOSTILE_PARTS = {
    "author": "Ev\x1b[31mil\r\nAuthor",
    "attachment": "scr\x00een\x07shot\t.png",
    "channel": "gen\neral\r",
}


def _markdown_state(author: str, attachment: str, channel: str, msg_id: str) -> MigrationState:
    return MigrationState(
        warnings=[
            {
                "phase": "avatars",
                "type": "avatar_upload_failed",
                "message": f"Failed to upload avatar for {author}: boom",
            },
            {
                "phase": "messages",
                "type": "attachment_skipped",
                "message": f"Attachment {attachment} skipped in {channel}",
            },
        ],
        failed_messages=[
            FailedMessage(discord_msg_id=msg_id, stoat_channel_id="ch1", error=f"bad {channel}"),
        ],
    )


def test_markdown_report_strips_control_characters_from_free_text(tmp_path: Path) -> None:
    """No control character from a warning or error reaches migration_report.md (#1080).

    The markdown writer applies secret masking only, so an author name, file name or
    channel name carrying an escape byte, NUL, BEL, CR or LF would land in the file
    as written. The structure must also survive: a newline inside a value must not
    add a line or break a list item.
    """
    hostile = _markdown_state(
        _HOSTILE_PARTS["author"], _HOSTILE_PARTS["attachment"], _HOSTILE_PARTS["channel"], "m\n1"
    )
    clean = _markdown_state("EvilAuthor", "screenshot.png", "general", "m1")
    generate_markdown_report(_make_config(tmp_path / "hostile"), hostile, [_make_export()])
    generate_markdown_report(_make_config(tmp_path / "clean"), clean, [_make_export()])

    text = (tmp_path / "hostile" / "migration_report.md").read_text(encoding="utf-8")
    baseline = (tmp_path / "clean" / "migration_report.md").read_text(encoding="utf-8")
    stray = [ch for ch in text if ch != "\n" and (ord(ch) < 0x20 or ord(ch) == 0x7F)]
    assert stray == [], f"control characters reached the report: {stray!r}"
    assert len(text.splitlines()) == len(baseline.splitlines()), "a value changed the structure"
    bullets = [line for line in text.splitlines() if line.startswith("- ")]
    assert len(bullets) == 3, bullets  # one error and two warnings, one line each


def test_markdown_report_keeps_ordinary_names_verbatim(tmp_path: Path) -> None:
    """A normal author, file and channel name appears unchanged (#1080)."""
    state = _markdown_state("Cafe Nordscope", "holiday photo (1).png", "general-chat", "m1")

    generate_markdown_report(_make_config(tmp_path), state, [_make_export()])

    text = (tmp_path / "migration_report.md").read_text(encoding="utf-8")
    assert "Failed to upload avatar for Cafe Nordscope: boom" in text
    assert "Attachment holiday photo (1).png skipped in general-chat" in text
    assert "- Message `m1`: bad general-chat" in text


def test_markdown_report_empty_state(tmp_path: Path) -> None:
    """Markdown report handles empty state gracefully with 'No errors.' text."""
    config = _make_config(tmp_path)
    state = MigrationState()
    exports = [_make_export()]

    generate_markdown_report(config, state, exports)

    content = (tmp_path / "migration_report.md").read_text(encoding="utf-8")
    assert "No errors." in content
    assert "No warnings." in content


# ---------------------------------------------------------------------------
# S18: Migration fidelity scoring
# ---------------------------------------------------------------------------


def test_fidelity_perfect_score() -> None:
    """Perfect migration: all messages imported, no attachments skipped."""
    score = compute_fidelity_score(
        total_messages=100,
        failed_count=0,
        attachments_uploaded=50,
        attachments_skipped=0,
    )
    # All categories at 100% (embed/reply/reaction default to 1.0 when totals are 0).
    assert score["overall"] == 100.0
    assert score["messages"] == 100.0
    assert score["attachments"] == 100.0
    assert score["embeds"] == 100.0
    assert score["replies"] == 100.0
    assert score["reactions"] == 100.0


def test_fidelity_zero_messages() -> None:
    """Zero total messages and zero attachments: msg and att ratios are 0.0."""
    score = compute_fidelity_score(
        total_messages=0,
        failed_count=0,
        attachments_uploaded=0,
        attachments_skipped=0,
    )
    # msg_ratio = 0.0, att_ratio = 0.0; embed/reply/reaction default to 1.0.
    # overall = 0*0.40 + 0*0.25 + 1.0*0.15 + 1.0*0.10 + 1.0*0.10 = 0.35
    assert score["messages"] == 0.0
    assert score["attachments"] == 0.0
    assert score["overall"] == 35.0


def test_fidelity_partial_messages_no_attachments() -> None:
    """50% message success, no attachments: embed/reply/react default to 1.0."""
    score = compute_fidelity_score(
        total_messages=100,
        failed_count=50,
        attachments_uploaded=0,
        attachments_skipped=0,
    )
    # msg_ratio=0.5, att_ratio=0.0, embed/reply/react=1.0
    # overall = 0.5*0.40 + 0*0.25 + 1.0*0.15 + 1.0*0.10 + 1.0*0.10 = 0.55
    assert score["messages"] == 50.0
    assert score["attachments"] == 0.0
    assert score["overall"] == 55.0


def test_fidelity_partial_attachments() -> None:
    """All messages imported, 50% attachments uploaded."""
    score = compute_fidelity_score(
        total_messages=100,
        failed_count=0,
        attachments_uploaded=5,
        attachments_skipped=5,
    )
    # msg_ratio=1.0, att_ratio=0.5, embed/reply/react=1.0
    # overall = 1.0*0.40 + 0.5*0.25 + 1.0*0.15 + 1.0*0.10 + 1.0*0.10 = 0.875
    assert score["messages"] == 100.0
    assert score["attachments"] == 50.0
    assert score["overall"] == 87.5


def test_fidelity_worst_case() -> None:
    """All messages failed, no attachments uploaded: msg and att scores are zero."""
    score = compute_fidelity_score(
        total_messages=100,
        failed_count=100,
        attachments_uploaded=0,
        attachments_skipped=10,
    )
    # msg_ratio=0.0, att_ratio=0.0, embed/reply/react=1.0
    # overall = 0*0.40 + 0*0.25 + 1.0*0.15 + 1.0*0.10 + 1.0*0.10 = 0.35
    assert score["messages"] == 0.0
    assert score["attachments"] == 0.0
    assert score["overall"] == 35.0


def test_fidelity_included_in_json_report(tmp_path: Path) -> None:
    """generate_report includes 'fidelity' key with all 5 category scores."""
    config = _make_config(tmp_path)
    state = MigrationState(
        message_map={"m1": "sm1", "m2": "sm2"},  # 2 imported
        attachments_uploaded=3,
        attachments_skipped=1,
    )
    exports = [_make_export(message_count=4)]

    report = generate_report(config, state, exports)

    assert "fidelity" in report
    fidelity = report["fidelity"]
    assert isinstance(fidelity, dict)
    assert "overall" in fidelity
    assert "messages" in fidelity
    assert "attachments" in fidelity
    assert "embeds" in fidelity
    assert "replies" in fidelity
    assert "reactions" in fidelity


def test_fidelity_included_in_markdown_report(tmp_path: Path) -> None:
    """generate_markdown_report includes fidelity section."""
    config = _make_config(tmp_path)
    state = MigrationState(attachments_uploaded=10, attachments_skipped=0)
    exports = [_make_export(message_count=0)]

    generate_markdown_report(config, state, exports)

    content = (tmp_path / "migration_report.md").read_text(encoding="utf-8")
    assert "Fidelity Score" in content
    assert "Overall:" in content
    assert "Messages:" in content
    assert "Attachments:" in content


def test_fidelity_reactions_partial_state_not_inflated(tmp_path: Path) -> None:
    """Partial migration: reactions sub-score reflects applied/(applied+pending), not >100%.

    Regression for #46: previously reactions_total was len(pending_reactions) alone,
    giving 10/5 = 200% for this state. Correct formula yields 10/15 ≈ 66.7%.
    """
    config = _make_config(tmp_path)
    state = MigrationState(
        reactions_applied=10,
        pending_reactions=[{"channel_id": "c", "message_id": str(i)} for i in range(5)],
    )
    exports = [_make_export(message_count=0)]

    report = generate_report(config, state, exports)
    fidelity = report["fidelity"]
    assert isinstance(fidelity, dict)
    reactions = fidelity["reactions"]
    assert isinstance(reactions, float)
    assert 60.0 <= reactions <= 70.0, f"expected 60-70%, got {reactions}"


def test_fidelity_reactions_completed_state_is_100_percent(tmp_path: Path) -> None:
    """Completed migration: pending_reactions drained, reactions sub-score is 100%.

    Regression for #46: previously this case relied on the zero-denominator
    short-circuit (reactions_total=0 → ratio=1.0). Now it computes 200/200=1.0
    via the corrected formula.
    """
    config = _make_config(tmp_path)
    state = MigrationState(reactions_applied=200, pending_reactions=[])
    exports = [_make_export(message_count=0)]

    report = generate_report(config, state, exports)
    fidelity = report["fidelity"]
    assert isinstance(fidelity, dict)
    assert fidelity["reactions"] == 100.0


def test_fidelity_rounding() -> None:
    """Fidelity scores are rounded to one decimal place."""
    score = compute_fidelity_score(
        total_messages=3,
        failed_count=1,
        attachments_uploaded=2,
        attachments_skipped=1,
    )
    # msg_ratio = 2/3, att_ratio = 2/3, embed/reply/react default to 1.0
    # overall = (2/3)*0.40 + (2/3)*0.25 + 1.0*0.15 + 1.0*0.10 + 1.0*0.10
    #         = (2/3)*0.65 + 0.35 ≈ 0.7833 → 78.3
    assert score["overall"] == 78.3
    assert score["messages"] == round((2 / 3) * 100, 1)


def test_report_includes_invite_block(tmp_path: Path) -> None:
    config = _make_config(tmp_path)
    state = MigrationState(invite_code="inv_X", invite_url="https://app.test/invite/inv_X")
    report = generate_report(config, state, exports=[])
    assert report["invite"]["code"] == "inv_X"
    assert report["invite"]["url"] == "https://app.test/invite/inv_X"


def test_report_omits_invite_when_absent(tmp_path: Path) -> None:
    config = _make_config(tmp_path)
    state = MigrationState()
    report = generate_report(config, state, exports=[])
    assert not report.get("invite", {}).get("code")


# ---------------------------------------------------------------------------
# S3: stats==JSON equality — reporter and summarize_state share denominator
# ---------------------------------------------------------------------------


def test_report_messages_matches_stats(tmp_path: Path) -> None:
    """generate_report fidelity.messages equals summarize_state fidelity.messages (S3).

    Divergence scenario: source_messages_total (100) != sum(export.message_count)
    (80) simulates post-filter divergence.  With 10 failures the two denominators
    produce different percentages:
      old reporter (sum=80): (80-10)/80 = 87.5%
      stats / new reporter (source_total=100): (100-10)/100 = 90.0%
    The test is RED on pre-fix code and GREEN after reporter adopts source_messages_total.
    """
    from discord_ferry.stats import summarize_state

    # exports total = 80, but engine recorded 100 source messages before filtering
    exports = [
        _make_export(channel_id="c1", message_count=50),
        _make_export(channel_id="c2", message_count=30),
    ]
    config = _make_config(tmp_path)
    state = MigrationState(
        source_messages_total=100,
        message_map={f"m{i}": f"sm{i}" for i in range(90)},  # 90 imported
        failed_messages=[
            FailedMessage(discord_msg_id=f"fail{i}", stoat_channel_id="c1", error="err")
            for i in range(10)
        ],
        reactions_applied=5,
        pending_reactions=[],  # cleared — reactions sub-score = 100%
    )

    report = generate_report(config, state, exports)
    summary = summarize_state(state)

    # Core assertion: both surfaces agree on message fidelity %
    assert report["fidelity"]["messages"] == summary.fidelity.messages
    # Reactions: pending cleared → 100% on both surfaces
    assert report["fidelity"]["reactions"] == 100.0


# ---------------------------------------------------------------------------
# Batch 4 (D1): capped + dropped reactions lower the reaction fidelity %
# ---------------------------------------------------------------------------


def test_fidelity_reactions_capped_lowers_score() -> None:
    """SC-16: capped reactions in the denominator drop the reaction ratio below 100%."""
    score = compute_fidelity_score(
        total_messages=10,
        failed_count=0,
        attachments_uploaded=0,
        attachments_skipped=0,
        reactions_applied=20,
        reactions_total=25,  # 20 applied + 5 capped, assembled by the caller
    )
    assert score["reactions"] == 80.0


def test_generate_report_reactions_dropped_lowers_score(tmp_path: Path) -> None:
    """SC-18: dropped reactions enter the call-site denominator → ratio < 100% in the report."""
    config = _make_config(tmp_path)
    exports = [_make_export(channel_id="c1", message_count=1)]
    state = MigrationState(reactions_applied=3, reactions_dropped=1)  # pending empty
    report = generate_report(config, state, exports)
    assert report["fidelity"]["reactions"] == 75.0  # 3 / (3 + 1)


# ---------------------------------------------------------------------------
# Batch 7 S3 — clamp fidelity ratios to [0, 1]
# ---------------------------------------------------------------------------


def test_fidelity_messages_clamped_when_failed_exceeds_total() -> None:
    """SC-20: failed_count > total_messages -> messages == 0.0 (not negative)."""
    score = compute_fidelity_score(
        total_messages=50, failed_count=80, attachments_uploaded=10, attachments_skipped=0
    )
    assert score["messages"] == 0.0


def test_fidelity_all_subscores_in_bounds_for_overscope() -> None:
    """SC-21: all sub-scores + overall stay within [0, 100] for over-scope inputs."""
    score = compute_fidelity_score(
        total_messages=50,
        failed_count=80,
        attachments_uploaded=10,
        attachments_skipped=0,
        embeds_total=5,
        embeds_dropped=9,
        replies_total=5,
        replies_linked=9,
        reactions_total=5,
        reactions_applied=9,
    )
    for key in ("messages", "attachments", "embeds", "replies", "reactions", "overall"):
        assert 0.0 <= score[key] <= 100.0


def test_fidelity_in_range_is_identity() -> None:
    """SC-22: a fully in-range vector is unchanged by the clamp (no-op non-regression)."""
    score = compute_fidelity_score(
        total_messages=100,
        failed_count=5,
        attachments_uploaded=90,
        attachments_skipped=10,
        embeds_total=10,
        embeds_dropped=2,
        replies_total=10,
        replies_linked=7,
        reactions_total=5,
        reactions_applied=4,
    )
    assert score["messages"] == 95.0
    assert score["attachments"] == 90.0
    assert score["embeds"] == 80.0
    assert score["replies"] == 70.0
    assert score["reactions"] == 80.0


def test_fidelity_total_zero_clamps() -> None:
    """SC-23: total_messages=0 with failures -> messages clamped to 0.0, no error."""
    score = compute_fidelity_score(
        total_messages=0, failed_count=3, attachments_uploaded=0, attachments_skipped=0
    )
    assert score["messages"] == 0.0


def test_fidelity_overall_not_depressed_by_clamped_messages() -> None:
    """SC-25: a clamped (0) messages term contributes 0, no negative drag on overall."""
    score = compute_fidelity_score(
        total_messages=50,
        failed_count=80,
        attachments_uploaded=100,
        attachments_skipped=0,
        embeds_total=10,
        embeds_dropped=0,
        replies_total=10,
        replies_linked=10,
        reactions_total=10,
        reactions_applied=10,
    )
    # messages=0 (*0.40); att/embed/reply/reaction = 1.0 -> 0.25+0.15+0.10+0.10 = 0.60
    assert score["overall"] == 60.0


# ---------------------------------------------------------------------------
# Writer-level redaction -- issue #140, ADR-014
# ---------------------------------------------------------------------------


def test_report_masks_a_registered_secret_in_a_warning(tmp_path: Path) -> None:
    """report.json is the file the bug template asks users to attach."""
    register_secret("proxy_password", "hunter2horse")
    config = _make_config(tmp_path)
    state = MigrationState()
    state.warnings.append(
        {"type": "role_colour_failed", "phase": "structure", "message": "proxy: hunter2horse"}
    )

    generate_report(config, state, [])

    written = json.loads((tmp_path / "migration_report.json").read_text(encoding="utf-8"))
    assert "hunter2horse" not in written["warnings"][0]["message"]
    assert written["warnings"][0]["type"] == "role_colour_failed"


def test_report_masks_the_error_key_not_just_message(tmp_path: Path) -> None:
    """The engine's catch-all phase handler stores exception text under "error".

    Scrubbing only "message" would miss the single most general error capture in
    the codebase.
    """
    register_secret("proxy_password", "hunter2horse")
    config = _make_config(tmp_path)
    state = MigrationState()
    state.errors.append(
        {"phase": "structure", "type": "phase_failed", "error": "boom hunter2horse"}
    )

    generate_report(config, state, [])

    written = json.loads((tmp_path / "migration_report.json").read_text(encoding="utf-8"))
    assert "hunter2horse" not in written["errors"][0]["error"]


def test_report_masks_the_source_guild_name(tmp_path: Path) -> None:
    """The guild name is user-supplied text carried straight from the export."""
    register_secret("proxy_password", "hunter2horse")
    config = _make_config(tmp_path)
    export = _make_export(guild_name="Guild hunter2horse")

    generate_report(config, MigrationState(), [export])

    written = json.loads((tmp_path / "migration_report.json").read_text(encoding="utf-8"))
    assert "hunter2horse" not in written["source_guild"]["name"]
    assert written["source_guild"]["id"] == "111"


def test_report_masks_a_value_held_only_by_the_config_store(tmp_path: Path) -> None:
    """The config store holds the API tokens; the registry holds the proxy secrets.

    Neither is a superset of the other, so a writer consulting only one of them
    leaks whatever the other holds. Nothing is registered here on purpose.
    """
    sentinel = "aaaa_bbbb_cccc_dddd"
    config = FerryConfig(
        export_dir=tmp_path,
        stoat_url="https://api.test",
        token=sentinel,
        output_dir=tmp_path,
        token_store=SecureTokenStore({"stoat": sentinel}),
    )
    state = MigrationState()
    state.warnings.append({"type": "x", "message": "rejected " + sentinel})

    generate_report(config, state, [])

    written = json.loads((tmp_path / "migration_report.json").read_text(encoding="utf-8"))
    assert sentinel not in written["warnings"][0]["message"]


def test_report_masks_the_channel_name_of_a_validation_warning(tmp_path: Path) -> None:
    """Issue #154: `channel_name` is free text from the export, masked like `message`.

    Both secret stores are exercised, since neither is a superset of the other: the
    registry (proxy password) and the config's token store (API token).
    """
    sentinel = "aaaa_bbbb_cccc_dddd"
    register_secret("proxy_password", "hunter2horse")
    config = FerryConfig(
        export_dir=tmp_path,
        stoat_url="https://api.test",
        token=sentinel,
        output_dir=tmp_path,
        token_store=SecureTokenStore({"stoat": sentinel}),
    )
    state = MigrationState()
    state.warnings.append(
        {
            "type": "empty_export",
            "message": "Channel 'x' has no messages",
            "channel_name": f"hunter2horse-{sentinel}\x1b[31m",
        }
    )

    generate_report(config, state, [])

    written = json.loads((tmp_path / "migration_report.json").read_text(encoding="utf-8"))
    name = written["warnings"][0]["channel_name"]
    assert "hunter2horse" not in name
    assert sentinel not in name
    assert name.endswith("\x1b[31m")  # positive control: masked, not dropped
    assert written["warnings"][0]["type"] == "empty_export"


def _picture_state() -> MigrationState:
    base = "https://cdn.discordapp.com/avatars"
    return MigrationState(
        author_avatar_links={f"{n}": f"{base}/{n}/a.png" for n in (1, 2, 3)},
        author_avatar_reasons={"4": "lookup_failed", "5": "no_picture", "6": "no_picture"},
    )


def test_report_counts_authors_by_picture_outcome(tmp_path: Path) -> None:
    """SC-4.1: report.json carries the count with a picture and each reason's total."""
    report = generate_report(_make_config(tmp_path), _picture_state(), [_make_export()])

    expected = {"total": 6, "with_picture": 3, "no_picture": 2, "lookup_failed": 1}
    assert report["author_pictures"] == expected
    assert (
        json.loads((tmp_path / "migration_report.json").read_text())["author_pictures"] == expected
    )


def test_report_records_pictures_as_skipped_when_skip_avatars_is_set(tmp_path: Path) -> None:
    """SC-1.3: skip_avatars is reported as skipped, not as zero pictures."""
    from dataclasses import replace

    config = replace(_make_config(tmp_path), skip_avatars=True)
    report = generate_report(config, _picture_state(), [_make_export()])
    generate_markdown_report(config, _picture_state(), [_make_export()])

    assert report["author_pictures"] == {"skipped": True}
    text = (tmp_path / "migration_report.md").read_text(encoding="utf-8")
    assert "## Author Pictures" in text
    assert "Skipped. Migrated messages show no author picture." in text


def test_markdown_report_lists_author_pictures_by_outcome(tmp_path: Path) -> None:
    generate_markdown_report(_make_config(tmp_path), _picture_state(), [_make_export()])

    text = (tmp_path / "migration_report.md").read_text(encoding="utf-8")
    assert "## Author Pictures" in text
    assert "| Authors | 6 |" in text
    assert "| With a picture | 3 |" in text
    assert "| no Discord picture | 2 |" in text
    assert "| lookup failed | 1 |" in text
    assert "| token rejected |" not in text


def test_report_author_pictures_for_an_empty_state(tmp_path: Path) -> None:
    report = generate_report(_make_config(tmp_path), MigrationState(), [_make_export()])
    assert report["author_pictures"] == {"total": 0, "with_picture": 0}


def test_report_leaves_state_warnings_raw_in_memory(tmp_path: Path) -> None:
    """Redaction happens on the way out, so in-memory assertions elsewhere still hold."""
    register_secret("proxy_password", "hunter2horse")
    config = _make_config(tmp_path)
    state = MigrationState()
    state.warnings.append({"type": "x", "message": "proxy: hunter2horse"})

    generate_report(config, state, [])

    assert state.warnings[0]["message"] == "proxy: hunter2horse"


# ---------------------------------------------------------------------------
# The report.json field guard -- issue #140, ADR-014
# ---------------------------------------------------------------------------
#
# The state.json half of this guard lives in tests/test_state.py. This is the half the
# first implementation missed, caught by the whole-branch review: report.json is the
# file the bug report template actually asks users to attach, and it was the member of
# the pair left without the safety net the whole feature exists to provide.

# Every top-level key generate_report can emit. Do not add one without deciding whether
# it can hold free text: if it can, add it to _TEXT_MEMBERS in core/security.py at the
# same time, or it is written unredacted into a file users attach to public issues.
_KNOWN_REPORT_FIELDS = frozenset(
    {
        "started_at",
        "completed_at",
        "duration_seconds",
        "source_guild",
        "target_server_id",
        "summary",
        "delta",
        "fidelity",
        "warnings",
        "errors",
        "maps",
        "validation",
        "failed_messages",
        "failed_message_ids",
        "orphaned_uploads",
        "orphaned_ids",
        "checklist",
        "invite",
        "native_fidelity",
        "author_pictures",  # Integers keyed by fixed reason codes, so no free text (#1208).
        "join_notice",  # One of ten fixed outcome codes, or "", so no free text (#1249).
        "role_colours",  # Two integer counts keyed by fixed codes, so no free text (#1247).
        "permissions",  # Only problems[].guidance is free text, classified by the writer.
    }
)


def test_report_document_has_no_unclassified_fields(tmp_path: Path) -> None:
    """A new top-level field in report.json fails here until it is classified.

    Driven through the fully-populated path so the optional keys appear: validation
    results, failed messages and orphaned uploads are all conditional in
    generate_report, and a guard that only saw the minimal report would miss them.
    """
    config = _make_config(tmp_path)
    state = MigrationState()
    state.validation_results = {"passed": True}
    state.failed_messages.append(
        FailedMessage(
            discord_msg_id="1",
            stoat_channel_id="01A",
            error="boom",
            retry_count=0,
            content_preview="hi",
        )
    )
    state.autumn_uploads = ["orphan-1"]
    state.invite_code = "abc"

    report = generate_report(config, state, [_make_export()])

    emitted = set(report)
    assert emitted - _KNOWN_REPORT_FIELDS == set(), (
        "a new report.json field appeared. Decide whether it can hold free text: if it "
        "can, add it to _TEXT_MEMBERS in core/security.py, then list it here"
    )
    # Every optional key must actually be exercised, or the guard is weaker than it reads.
    for optional in ("validation", "failed_message_ids", "orphaned_ids", "invite"):
        assert optional in emitted, f"the fixture no longer exercises {optional!r}"


def test_markdown_report_masks_a_registered_secret(tmp_path: Path) -> None:
    """migration_report.md carries the same free text as report.json.

    Found by the whole-branch review. The markdown report is written into the same
    output directory and is what a user is most likely to read, yet it interpolated
    warnings and failed-message errors with no redaction at all.
    """
    register_secret("proxy_password", "hunter2horse")
    config = _make_config(tmp_path)
    state = MigrationState()
    state.warnings.append({"type": "x", "message": "proxy: hunter2horse"})
    state.failed_messages.append(
        FailedMessage(
            discord_msg_id="1123456789012345678",
            stoat_channel_id="01A",
            error="send failed: hunter2horse",
            retry_count=1,
            content_preview="",
        )
    )

    generate_markdown_report(config, state, [_make_export()])

    written = (tmp_path / "migration_report.md").read_text(encoding="utf-8")
    assert "hunter2horse" not in written
    # the identifier beside it must survive: masking is substring replacement
    assert "1123456789012345678" in written


def test_markdown_report_masks_a_secret_split_by_a_control_character(tmp_path: Path) -> None:
    """Stripping runs before masking, so a control byte inside a secret cannot hide it (#1080).

    Masking first would miss ``hunter2<NUL>horse``, and the display step would then
    join it back into the registered secret in migration_report.md.
    """
    register_secret("proxy_password", "hunter2horse")
    config = _make_config(tmp_path)
    state = MigrationState()
    state.warnings.append(
        {"type": "role_colour_failed", "phase": "structure", "message": "proxy: hunter2\x00horse"}
    )

    generate_markdown_report(config, state, [_make_export()])

    text = (tmp_path / "migration_report.md").read_text(encoding="utf-8")
    assert "hunter2horse" not in text
    assert "proxy:" in text


def test_markdown_report_masks_a_secret_that_contains_a_tab(tmp_path: Path) -> None:
    """The opposite order fails too: cleaning first turns the tab into a space, and the
    secret no longer matches its mask. Masking on both sides of the cleaning covers
    a secret split by a control byte and a secret that holds one (#1080).
    """
    register_secret("proxy_password", "hunter2\thorse")
    config = _make_config(tmp_path)
    state = MigrationState()
    state.warnings.append(
        {"type": "role_colour_failed", "phase": "structure", "message": "proxy: hunter2\thorse"}
    )

    generate_markdown_report(config, state, [_make_export()])

    text = (tmp_path / "migration_report.md").read_text(encoding="utf-8")
    assert "hunter2" not in text
    assert "proxy:" in text


def test_report_names_the_join_notice_outcome(tmp_path: Path) -> None:
    """SC-4.6: report.json carries the code and the markdown carries its fixed wording."""
    config = _make_config(tmp_path)
    state = MigrationState(join_notice_outcome="set")

    report = generate_report(config, state, [_make_export()])
    generate_markdown_report(config, state, [_make_export()])

    assert report["join_notice"] == "set"
    stored = json.loads((tmp_path / "migration_report.json").read_text(encoding="utf-8"))
    assert stored["join_notice"] == "set"
    text = (tmp_path / "migration_report.md").read_text(encoding="utf-8")
    assert "## Join Notice Channel" in text
    assert JOIN_NOTICE_WORDING["set"] in text


@pytest.mark.parametrize("outcome", ["", "boom hunter2horse"])
def test_report_for_a_join_notice_that_was_never_decided(tmp_path: Path, outcome: str) -> None:
    """SC-4.6: an empty or unknown outcome reports "" and the not-recorded sentence."""
    config = _make_config(tmp_path)
    state = MigrationState(join_notice_outcome=outcome)

    report = generate_report(config, state, [_make_export()])
    generate_markdown_report(config, state, [_make_export()])

    assert report["join_notice"] == ""
    text = (tmp_path / "migration_report.md").read_text(encoding="utf-8")
    assert "No join channel decision was recorded for this migration." in text
    assert "hunter2horse" not in text


def test_report_counts_role_colours(tmp_path: Path) -> None:
    """SC-7.1 (#1247): report.json carries both counts and the markdown has the section."""
    config = _make_config(tmp_path)
    state = MigrationState(
        role_colour_outcomes={"1": "gradient", "2": "gradient", "3": "gradient_refused"}
    )

    report = generate_report(config, state, [_make_export()])
    generate_markdown_report(config, state, [_make_export()])

    expected = {"gradient": 2, "gradient_refused": 1}
    assert report["role_colours"] == expected
    stored = json.loads((tmp_path / "migration_report.json").read_text(encoding="utf-8"))
    assert stored["role_colours"] == expected
    text = (tmp_path / "migration_report.md").read_text(encoding="utf-8")
    assert "## Role Colours" in text
    assert "| Given a gradient | 2 |" in text
    assert "| Fell back to the flat colour | 1 |" in text


def test_report_has_no_role_colours_when_nothing_happened(tmp_path: Path) -> None:
    """SC-7.2 (#1247): the key and the section are absent when both counts are zero."""
    config = _make_config(tmp_path)
    state = MigrationState()

    report = generate_report(config, state, [_make_export()])
    generate_markdown_report(config, state, [_make_export()])

    assert "role_colours" not in report
    text = (tmp_path / "migration_report.md").read_text(encoding="utf-8")
    assert "## Role Colours" not in text


def test_report_ignores_a_role_colour_outcome_that_is_not_a_known_code(tmp_path: Path) -> None:
    """A value from a hand-edited state held in memory never becomes a key or a count."""
    state = MigrationState(role_colour_outcomes={"1": "boom hunter2horse", "2": "gradient"})

    report = generate_report(_make_config(tmp_path), state, [_make_export()])

    assert report["role_colours"] == {"gradient": 1, "gradient_refused": 0}
