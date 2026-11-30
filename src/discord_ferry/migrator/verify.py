"""Verify a finished migration against a live Stoat server.

Modelled on :mod:`discord_ferry.migrator.probe`: read-only, reports through an
``on_event`` callback so nothing here imports a shell, and takes an injectable
session so tests drive it without a network.

Two check families. Structure compares every entity recorded in
:class:`~discord_ferry.state.MigrationState` against the server **by id**, in
two requests regardless of how many entities exist. The tail check asks each
channel for its newest 100 messages and confirms the message state records as
that channel's last is still present among them.

The existing ``validate_after`` block in ``run_migration`` compares two
cardinalities and sets ``passed`` on them alone, so two channels created with
each other's names pass it. It also swallows every exception into a warning and
leaves ``validation_results`` empty, which makes a check that failed
indistinguishable from one that passed. Neither is repeated here: a failure to
check is a recorded result, not the absence of one.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Final, Literal, get_args
from urllib.parse import urlsplit

from discord_ferry.core.credential_transport import credential_transport_allowed
from discord_ferry.core.events import MigrationEvent
from discord_ferry.core.http import new_session
from discord_ferry.core.permissions import (
    PermissionCell,
    PermissionOutcome,
    PermissionProblem,
    PermissionReadback,
    PermissionRuntime,
    TargetChannel,
    TargetLayout,
    TargetRole,
    common_index_plan,
    compile_permission_plan,
)
from discord_ferry.core.security import scrub_document, strip_control
from discord_ferry.discord.metadata import validate_permission_source
from discord_ferry.errors import CheckError, FerryError, PermissionSafetyError
from discord_ferry.migrator.api import (
    api_fetch_channel,
    api_fetch_emoji_list,
    api_fetch_messages,
    api_fetch_server,
    api_fetch_server_view,
)
from discord_ferry.state import is_stoat_id

if TYPE_CHECKING:
    import aiohttp

    from discord_ferry.config import FerryConfig
    from discord_ferry.core.events import EventCallback
    from discord_ferry.discord.metadata import DiscordMetadata
    from discord_ferry.state import MigrationState


def _permission_object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("Permission response must be an object")
    return value


def _permission_id(value: object) -> str:
    if not isinstance(value, str) or not is_stoat_id(value):
        raise ValueError("Permission response must contain a target identity")
    return value


def _permission_service(value: str) -> str:
    if not isinstance(value, str) or not credential_transport_allowed(value):
        raise ValueError("Permission service must satisfy the credential transport policy")
    parsed = urlsplit(value)
    if parsed.username is not None or parsed.query or parsed.fragment:
        raise ValueError("Permission service must be an API base URL")
    return value.rstrip("/")


def _permission_mask(value: object) -> int:
    # Pinned OverrideField/server masks are i64, cast to u64 by the backend.
    if type(value) is not int or not -(1 << 63) <= value < (1 << 63):
        raise ValueError("Permission mask must be a signed 64-bit integer")
    return value & ((1 << 64) - 1)


def _permission_cell(value: object) -> PermissionCell:
    raw = _permission_object(value)
    if set(raw) != {"a", "d"}:
        raise ValueError("Permission override must contain actual allow and deny fields")
    return PermissionCell(_permission_mask(raw["a"]), _permission_mask(raw["d"]))


def _permission_server(
    value: object, server_id: str
) -> tuple[int, tuple[TargetRole, ...], frozenset[str]]:
    raw = _permission_object(value)
    if _permission_id(raw.get("_id")) != server_id:
        raise ValueError("Permission server identity differs")
    channel_ids = raw.get("channels")
    if not isinstance(channel_ids, list):
        raise ValueError("Complete server channel membership is required")
    members = frozenset(_permission_id(cid) for cid in channel_ids)
    if len(members) != len(channel_ids):
        raise ValueError("Server channel membership must be unique")
    roles = []
    # Empty roles are omitted by the pinned server serializer.
    for role_id, value in _permission_object(raw.get("roles", {})).items():
        role = _permission_object(value)
        if _permission_id(role_id) != _permission_id(role.get("_id")):
            raise ValueError("Permission role identity differs")
        rank = role.get("rank")
        if type(rank) is not int or not 0 <= rank < (1 << 63):
            raise ValueError("Permission role rank must be observed and representable")
        roles.append(TargetRole(role_id, _permission_cell(role.get("permissions")), rank))
    return (
        _permission_mask(raw.get("default_permissions")),
        tuple(sorted(roles, key=lambda role: role.id)),
        members,
    )


def _permission_unverified(guidance: str, *ids: str) -> PermissionReadback:
    return PermissionReadback(
        problems=(PermissionProblem("unverified", tuple(ids), None, guidance),)
    )


def decode_permission_readback(
    before: object,
    channels: tuple[object, ...],
    after: object,
    state: MigrationState,
    *,
    service: str = "",
    channel_ids: tuple[str, ...] | None = None,
) -> PermissionReadback:
    """Decode complete observed facts from the pinned backend, without expected values."""
    try:
        service = _permission_service(service)
        server_id = _permission_id(state.stoat_server_id)
        if not isinstance(channel_ids, tuple) or not isinstance(channels, tuple):
            raise ValueError("Explicit requested channel scope is required")
        requested = frozenset(_permission_id(cid) for cid in channel_ids)
        if len(requested) != len(channel_ids) or len(channels) != len(requested):
            raise ValueError("Requested channel scope must be unique and complete")
        first, last = _permission_server(before, server_id), _permission_server(after, server_id)
        if first[:2] != last[:2] or not requested <= first[2] & last[2]:
            raise ValueError("Relevant server permission facts changed or are incomplete")
        observed = {}
        for value in channels:
            raw = _permission_object(value)
            cid = _permission_id(raw.get("_id"))
            if (
                cid not in requested
                or cid in observed
                or _permission_id(raw.get("server")) != server_id
                or raw.get("channel_type") != "TextChannel"
            ):
                raise ValueError("Channel response is outside its bound scope")
            # None defaults and empty role cells are omitted, never serialized as null.
            default = _permission_cell(raw.get("default_permissions", {"a": 0, "d": 0}))
            roles = tuple(
                sorted(
                    (_permission_id(rid), _permission_cell(cell))
                    for rid, cell in _permission_object(raw.get("role_permissions", {})).items()
                )
            )
            # Keep absent-role cells: the complete inventory proves them inactive.
            observed[cid] = TargetChannel(cid, default, roles)
        layout = TargetLayout(
            service=service,
            server_id=server_id,
            roles=first[1],
            server_default=first[0],
            channels=tuple(observed[cid] for cid in sorted(observed)),
        )
        fingerprint = sha256(
            json.dumps(asdict(layout), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return PermissionReadback(replace(layout, fingerprint=fingerprint))
    except (ValueError, TypeError):
        return _permission_unverified(
            "Read complete, matching target permission facts before continuing"
        )


async def read_permission_context(
    session: aiohttp.ClientSession,
    config: FerryConfig,
    state: MigrationState,
    channel_ids: tuple[str, ...],
) -> PermissionReadback:
    """Bracket channel evidence through the existing transport and supplied session."""
    if config.server_id is not None and config.server_id != state.stoat_server_id:
        return _permission_unverified("Target permission context could not be read and bound")
    return await _read_permission_context(
        session, config.stoat_url, config.token, state, channel_ids
    )


async def _read_permission_context(
    session: aiohttp.ClientSession,
    stoat_url: str,
    token: str,
    state: MigrationState,
    channel_ids: tuple[str, ...],
) -> PermissionReadback:
    """Share bracketed readback with read-only checks that do not own a migration config."""
    try:
        service = _permission_service(stoat_url)
        server_id = _permission_id(state.stoat_server_id)
        if not isinstance(channel_ids, tuple) or len(set(channel_ids)) != len(channel_ids):
            raise ValueError("Requested permission scope must be unique")
        for cid in channel_ids:
            _permission_id(cid)
        before = await api_fetch_server(session, service, token, server_id)
        channels = []
        for cid in channel_ids:
            try:
                channels.append(await api_fetch_channel(session, service, token, cid))
            except (FerryError, ValueError, TimeoutError):
                try:
                    view = await api_fetch_server_view(session, service, token, server_id)
                    if cid not in view.all_channel_ids:
                        return _permission_unverified(
                            "Channel is missing; inspect the target before explicit repair", cid
                        )
                    if cid not in view.visible_channels:
                        return _permission_unverified(
                            "Channel is hidden; complete permission evidence is unavailable", cid
                        )
                except (FerryError, ValueError, TimeoutError):
                    pass
                return _permission_unverified(
                    "Channel permission read failed; obtain fresh target evidence", cid
                )
        after = await api_fetch_server(session, service, token, server_id)
        return decode_permission_readback(
            before, tuple(channels), after, state, service=service, channel_ids=channel_ids
        )
    except (FerryError, ValueError, TypeError, TimeoutError):
        return _permission_unverified("Target permission context could not be read and bound")


async def verify_permission_channel(
    session: aiohttp.ClientSession,
    config: FerryConfig,
    state: MigrationState,
    target_id: str,
) -> PermissionReadback:
    """Replace channel authority only after a fresh read matches the bound plan."""
    runtime = state.permission_runtime
    if runtime is None:
        raise PermissionSafetyError(PermissionOutcome("recheck", "unverified", "none_confirmed"))
    runtime.channel_plan(target_id)
    runtime.invalidate_channel(target_id)
    observed = await read_permission_context(session, config, state, (target_id,))
    return runtime.verify(target_id, observed)


#: Every status the tool can report.
#:
#: A ``Literal`` rather than a bare ``str`` so ``mypy --strict`` rejects a typo at
#: the call site. This is not fussiness: a status of ``"faild"`` would leave
#: :attr:`CheckReport.has_failures` False and the command exiting 0 while a real
#: failure sat in the report. A runtime guard would catch it too, but only once
#: the line actually runs, and the wrong branch may be the rare one.
CheckStatus = Literal["ok", "warn", "fail", "unverifiable"]

#: The same four, as a tuple, DERIVED from the type rather than restated beside
#: it. A hand-maintained parallel list is how this project once let every
#: extension of a permission map leave its expansion behind.
#:
#: ``warn`` exists for a cosmetic difference on an entity whose content is
#: intact. It has exactly **four** producers, all name comparisons, and they are
#: enumerated here rather than left implicit because a design review once found
#: ``warn`` promised in two acceptance criteria and produced by no code path at
#: all:
#:
#: * ``category_title_mismatch``, since v2.16.0
#: * ``channel_renamed`` and ``role_renamed``, since 2.17.0, once
#:   ``created_channel_names`` and ``created_role_names`` gave the check an
#:   expected name to compare against
#: * ``emoji_renamed``, since 2.33.0, once ``created_emoji_names`` gave the
#:   check an expected name to compare against
#:
#: The tail check emits no ``warn`` at all, which
#: ``test_the_tail_check_never_emits_warn`` pins across every tail scenario.
STATUSES: tuple[CheckStatus, ...] = get_args(CheckStatus)

#: Machine-readable ``CheckReport`` contract version. Increment for any field,
#: data type, status, kind, or meaning change. Ordinary result values and free-form
#: detail text do not change the contract.
CHECK_REPORT_SCHEMA_VERSION: Final[int] = 2


@dataclass
class CheckResult:
    """One entity's verdict.

    Carries more than :class:`~discord_ferry.migrator.probe.ProbeCheck` on
    purpose. This report is the contract the repair tool consumes, and a status
    plus a sentence is not actionable: a repair needs the entity's ids and an
    enumerable defect category it can dispatch on, not prose to parse.

    The complete ``kind`` vocabulary lives here rather than only in the design
    document, because that directory is gitignored and this is the contract
    another batch will be written against:

    ==================  ====================================================
    Family              Kinds
    ==================  ====================================================
    Channel identity    ``channel_present``, ``channel_missing``,
                        ``channel_not_visible``, ``channel_renamed``
    Role identity       ``role_present``, ``role_missing``, ``role_renamed``
    Category identity   ``category_present``, ``category_missing``,
                        ``category_title_mismatch``, ``category_title_unknown``
    Emoji identity      ``emoji_present``, ``emoji_missing``, ``emoji_renamed``
    Tail                ``nothing_expected``, ``tail_present``,
                        ``channel_empty``,
                        ``tail_absent``, ``tail_and_after_absent``,
                        ``tail_not_recorded``, ``tail_window_exhausted``
    Failure to look     ``check_error``
    Permissions         ``permission_verified``, ``permission_mismatch``,
                        ``permission_unverified``, ``permission_unsupported``
    ==================  ====================================================

    Two pairs are deliberately NOT collapsed, both for the same reason.
    ``tail_absent`` against ``tail_and_after_absent``: one message gone, against
    everything from that point on. ``tail_not_recorded`` against
    ``tail_window_exhausted``: Ferry recorded no id and can never confirm it,
    against the id being merely out of a 100-message window's reach, which a
    tool willing to page further back could resolve. Collapsing either pair
    forces a repair to parse the prose detail, which is what a ``kind`` exists
    to avoid.
    """

    name: str
    status: CheckStatus
    kind: str
    detail: str
    discord_id: str | None = None
    stoat_id: str | None = None
    expected: str | None = None
    found: str | None = None


#: Warning types that leave the migration not whole, so repair exits non-zero while
#: any remains. The dividing line is ADR-036: a failed operation or an unrepaired
#: defect goes in; a completed fix, a degradation whose remedy is a re-run, and a
#: Stoat limitation stay out. merge_thread_content_not_restored and
#: no_discord_metadata sit on the excluded side: the first names a partial restore
#: of something repair DID fix, and failing every merge repair on it would make the
#: code useless; the second is a degradation rather than an unrepaired defect.
#: Shared by the CLI repair exit code and the GUI repair page so they cannot diverge.
UNREPAIRED_WARNING_TYPES = frozenset(
    {
        "no_recorded_name",
        "not_in_export",
        "forum_index_not_repairable",
        # A forum index whose forum category is itself gone: repair recreates the
        # index (#311) but has nowhere to attach it, so this names a real
        # unrepaired gap and forces a non-zero exit like the others here.
        "forum_index_category_missing",
        # A forum-index rebuild that failed during repair (the send raised). The helper
        # tags it phase="repair" for a repair caller, so it reaches outcome.declined; it
        # forces a non-zero exit rather than a silent empty index. A REPORT-phase rebuild
        # failure is tagged phase="report" and never reaches the repair exit code.
        "forum_index_rebuild_failed",
        # An extra pinned forum index copy that repair found but could not remove (#1142),
        # or could not look for. The duplicate is still on the server.
        "forum_index_duplicate_remove_failed",
        # A missing emoji repair could not recreate (its image is not in the
        # export). emoji_rewrite_failed too: a reference edit failed, so a message
        # still points at the dead id and the resume record stays open. Both leave
        # something failing. emoji_in_split_tail is deliberately absent, like a
        # merge partial restore: the emoji WAS recreated and its addressable
        # reference fixed; only an unaddressable later send of a split message
        # keeps the old id (#307).
        "emoji_missing_media",
        "emoji_rewrite_failed",
        # Repair TRIED to restore a recreated role's colour, hoist or icon and the
        # Stoat/Autumn API call FAILED, so the role's appearance is left incomplete.
        # Same shape as emoji_rewrite_failed: attempted, failed, something remains
        # broken. These fire with phase == "repair" only via apply_role_attributes'
        # repair caller; a migration-time failure carries phase == "roles" and the
        # exit code scans this run's repair-phase warnings only, so it is unaffected.
        # role_attributes_not_restored is deliberately ABSENT, like no_discord_metadata:
        # it names the no-metadata degradation (the role was recreated, there was no
        # source for its appearance), whose documented remedy is an --incremental
        # re-run, not a failed operation (#344).
        "role_colour_failed",
        "role_attributes_failed",
        "role_icon_download_failed",
        "role_icon_upload_failed",
        # role_gradient_refused is deliberately ABSENT, like emoji_in_split_tail: Stoat refused
        # the gradient but the role's flat colour WAS applied, so the role is coloured and
        # nothing is left failing (#1247). A flat edit that also fails is role_colour_failed,
        # which is listed above.
        # ADR-036 case 1: repair tried to restore slowmode or the voice user limit
        # and the edit failed, leaving the recreated channel incomplete (#1062).
        "channel_attributes_failed",
        # The #957 server-default convergence step, where repair read the stored
        # default and then either could not act or could not read. Both entries
        # are failed operations, not degradations a re-run cures.
        # server_default_manual: the floor is still merged in but the value
        # differs from the recorded mask, so repair deliberately writes nothing.
        # The remedy is an owner edit in Stoat server settings, which no re-run
        # performs, so an outstanding owner action must not exit 0.
        # server_default_check_failed: the GET raised or the stored value was not
        # an integer, so repair never learned whether the server is whole. The
        # same shape as role_icon_download_failed, and exiting 0 on it would
        # report a whole server whose state was never read (#344's false green).
        # server_default_reset is deliberately ABSENT: it records a convergence
        # repair COMPLETED, so gating on it would fail the successful path (#1060).
        "server_default_manual",
        "server_default_check_failed",
        # ADR-036: refused, unreadable or failed permission work is not completed repair.
        "permission_unsupported",
        "permission_unverified",
        "permission_write_rejected",
        "permission_write_uncertain",
        "permission_readback_mismatch",
        "permission_interrupted",
    }
)


@dataclass
class CheckReport:
    """Every verdict from one run."""

    results: list[CheckResult] = field(default_factory=list)

    def add(
        self,
        *,
        name: str,
        status: CheckStatus,
        kind: str,
        detail: str,
        discord_id: str | None = None,
        stoat_id: str | None = None,
        expected: str | None = None,
        found: str | None = None,
    ) -> None:
        """Append a verdict. Mirrors ``ProbeReport.add``."""
        self.results.append(
            CheckResult(
                name=name,
                status=status,
                kind=kind,
                detail=detail,
                discord_id=discord_id,
                stoat_id=stoat_id,
                expected=expected,
                found=found,
            )
        )

    def counts(self) -> dict[str, int]:
        """Count results per status, with **every** status present.

        Seeded from :data:`STATUSES` rather than counting what happens to be
        there, so a summary line can always say "0 failed" out loud. A reader
        most wants that stated when it is zero.
        """
        # Annotated dict[str, int] rather than inferred: dict.fromkeys over a
        # Literal tuple infers dict[CheckStatus, int], which callers formatting a
        # summary line would have to satisfy with literals. CheckStatus is a str,
        # so the widening is free and the increment below still type-checks.
        tally: dict[str, int] = dict.fromkeys(STATUSES, 0)
        for result in self.results:
            tally[result.status] += 1
        return tally

    @property
    def has_failures(self) -> bool:
        """True only when something is genuinely wrong.

        ``warn`` and ``unverifiable`` do not count. Treating either as a failure
        would exit non-zero on every merge migration and on every renamed
        category, which is the fastest way to teach people to ignore the tool.
        """
        return any(r.status == "fail" for r in self.results)

    def to_dict(self) -> dict[str, Any]:
        """Sanitized, JSON-ready dict matching the ``ferry check --json`` contract."""
        return {
            "schema_version": CHECK_REPORT_SCHEMA_VERSION,
            "results": [
                {
                    "name": strip_control(r.name),
                    "status": r.status,
                    "kind": r.kind,
                    "detail": strip_control(r.detail),
                    "discord_id": (strip_control(r.discord_id) if r.discord_id else r.discord_id),
                    "stoat_id": (strip_control(r.stoat_id) if r.stoat_id else r.stoat_id),
                    "expected": (strip_control(r.expected) if r.expected is not None else None),
                    "found": (strip_control(r.found) if r.found is not None else None),
                }
                for r in self.results
            ],
            "counts": self.counts(),
        }


@dataclass
class RepairOutcome:
    """Everything one ``run_repair`` did, plus what it could not.

    Sibling of :class:`CheckReport`: the machine-readable contract for the repair
    side, consumed by ``ferry repair --json`` (#308). ``run_repair`` returns one
    of these on every path, including its early returns.

    The post-repair ``check`` section is deliberately NOT stored here. The CLI
    attaches it, because a check measured against the live server after the
    writes is the shell's concern, and ``run_check`` refuses a dry-run state, so
    only the shell knows whether to run it at all.
    """

    dry_run: bool = False
    recreated_channels: list[dict[str, Any]] = field(default_factory=list)
    recreated_roles: list[dict[str, Any]] = field(default_factory=list)
    recreated_categories: list[dict[str, Any]] = field(default_factory=list)
    restored_tails: list[dict[str, Any]] = field(default_factory=list)
    recreated_emoji: list[dict[str, Any]] = field(default_factory=list)
    #: Extra pinned forum index messages left by migrations before v2.41.30 (#1142).
    #: ``removed`` is False for a dry-run preview.
    removed_duplicate_indexes: list[dict[str, Any]] = field(default_factory=list)
    dead_letter: dict[str, int] = field(default_factory=lambda: {"drained": 0, "remaining": 0})
    declined: list[dict[str, Any]] = field(default_factory=list)
    failed_messages: list[dict[str, Any]] = field(default_factory=list)
    permissions: PermissionOutcome = field(default_factory=PermissionOutcome.unverified)

    def _clean(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Strip control characters from every string value, matching CheckReport."""
        return [
            {k: (strip_control(v) if isinstance(v, str) else v) for k, v in row.items()}
            for row in rows
        ]

    def to_dict(self) -> dict[str, Any]:
        """Sanitized, JSON-ready dict. Every free-text field goes through strip_control."""
        permissions = scrub_document({"permissions": self.permissions.to_dict()})["permissions"]
        for problem in permissions["problems"]:
            problem["guidance"] = strip_control(problem["guidance"])
        return {
            "dry_run": self.dry_run,
            "permissions": scrub_document({"permissions": permissions})["permissions"],
            "actions": {
                "recreated_channels": self._clean(self.recreated_channels),
                "recreated_roles": self._clean(self.recreated_roles),
                "recreated_categories": self._clean(self.recreated_categories),
                "restored_tails": self._clean(self.restored_tails),
                "recreated_emoji": self._clean(self.recreated_emoji),
                "removed_duplicate_indexes": self._clean(self.removed_duplicate_indexes),
                "dead_letter": dict(self.dead_letter),
            },
            "declined": self._clean(self.declined),
            "failed_messages": self._clean(self.failed_messages),
        }


async def run_check(
    stoat_url: str,
    token: str,
    state: MigrationState,
    on_event: EventCallback,
    *,
    session: aiohttp.ClientSession | None = None,
    permission_metadata: DiscordMetadata | None = None,
) -> CheckReport:
    """Verify a finished migration against a live Stoat server.

    Takes an already-loaded :class:`~discord_ferry.state.MigrationState` rather
    than an output directory, so every test drives it with no filesystem. Takes
    ``stoat_url`` and ``token`` directly and reports through ``on_event``,
    matching ``run_probe``, so nothing here needs a ``FerryConfig`` and nothing
    under ``migrator/`` imports a shell.

    Both preconditions raise before any request is made. That ordering is the
    behaviour under test: checking after the first fetch would spend a request
    and, on a dry-run state, would go looking for ``dry-ch-`` sentinels that
    name channels nobody ever created.

    Raises:
        CheckError: the state is from a dry run, or records no server.
    """
    if state.is_dry_run:
        raise CheckError(
            "Cannot check a dry-run state. A dry run records placeholder ids for "
            "channels and messages that were never created, so there is nothing on "
            "the server to verify against. Run a real migration first."
        )
    if not state.stoat_server_id:
        raise CheckError(
            "This state records no Stoat server id, so there is nothing to check "
            "against. The migration may not have reached the structure phase."
        )

    report = CheckReport()
    own_session = session is None
    sess = session or new_session()
    try:
        verified: set[str] = set()
        await _check_structure(sess, stoat_url, token, state, report, on_event, verified)
        await _check_permissions(sess, stoat_url, token, state, report, permission_metadata)
        await _check_tails(sess, stoat_url, token, state, report, on_event, verified)
    finally:
        if own_session:
            await sess.close()
    return report


async def _check_permissions(
    sess: aiohttp.ClientSession,
    stoat_url: str,
    token: str,
    state: MigrationState,
    report: CheckReport,
    metadata: DiscordMetadata | None,
) -> None:
    """Diagnose exact mapped access without correction or installing operation authority."""

    def problems(
        items: tuple[PermissionProblem, ...], source: str | None = None, target: str | None = None
    ) -> None:
        for problem in items:
            report.add(
                name=f"permission:{source}" if source else "permissions",
                status=(
                    "fail"
                    if problem.reason in {"readback_mismatch", "unsupported"}
                    else "unverifiable"
                ),
                kind=(
                    "permission_mismatch"
                    if problem.reason == "readback_mismatch"
                    else "permission_unsupported"
                    if problem.reason == "unsupported"
                    else "permission_unverified"
                ),
                detail=problem.guidance,
                discord_id=source,
                stoat_id=target,
            )

    if metadata is None or not state.channel_map:
        problems(
            (
                PermissionProblem(
                    "unverified",
                    (),
                    None,
                    "Provide bound source permission evidence and recorded channels",
                ),
            )
        )
        return
    indexes: dict[str, tuple[str, ...]] = {}
    for key, index_target in state.channel_map.items():
        if not key.startswith("forum-index-"):
            continue
        group = key.removeprefix("forum-index-")
        members = state.forum_channel_members.get(group, [])
        expected = {
            source for source, category in state.channel_categories.items() if category == group
        }
        if not members or len(set(members)) != len(members) or set(members) != expected:
            problems(
                (
                    PermissionProblem(
                        "unverified",
                        (),
                        None,
                        "Reconcile complete generated-index source membership",
                    ),
                ),
                key,
                index_target,
            )
            return
        indexes[key] = tuple(sorted(members))
    source_ids = frozenset(state.channel_map.keys() - indexes.keys()).union(
        source for members in indexes.values() for source in members
    )
    issues = validate_permission_source(metadata, source_ids)
    if issues:
        problems(issues)
        return
    observed = await _read_permission_context(
        sess, stoat_url, token, state, tuple(sorted(set(state.channel_map.values())))
    )
    if observed.problems:
        problems(observed.problems)
        return
    layout = replace(
        observed.layout,
        planned_roles=tuple(sorted(state.role_map.items())),
        planned_channels=tuple((sid, state.channel_map.get(sid)) for sid in sorted(source_ids)),
    )
    assert (
        metadata.permission_source is not None
    )  # Source validation established complete evidence.
    plan = compile_permission_plan(metadata.permission_source, layout)
    if plan.problems:
        problems(plan.problems)
        return
    layout = replace(
        layout,
        planned_channels=tuple(
            sorted({**dict(layout.planned_channels), **state.channel_map}.items())
        ),
    )
    channels = tuple(replace(channel, target_layout=layout) for channel in plan.channels)
    by_source = {channel.source_key: channel for channel in channels}
    for key, sources in indexes.items():
        index = common_index_plan(key, sources, tuple(by_source[source] for source in sources))
        if index.problems:
            problems(index.problems, key, state.channel_map[key])
            return
        channels += (index,)
    plan = replace(plan, target_layout=layout, channels=channels)
    for channel in channels:
        target = state.channel_map.get(channel.source_key)
        if target is None:
            continue  # Proof-only source membership does not invent a destination channel.
        try:
            PermissionRuntime(plan).verify(target, observed)
        except PermissionSafetyError as error:
            problems(error.outcome.problems, channel.source_key, target)
        else:
            report.add(
                name=f"permission:{channel.source_key}",
                status="ok",
                kind="permission_verified",
                detail="Mapped channel access matches the bound source evidence",
                discord_id=channel.source_key,
                stoat_id=target,
            )


async def _check_structure(
    sess: aiohttp.ClientSession,
    stoat_url: str,
    token: str,
    state: MigrationState,
    report: CheckReport,
    on_event: EventCallback,
    verified: set[str],
) -> None:
    """Compare every recorded entity against the server, by id.

    ``verified`` is filled with the channel keys that came back readable. The
    tail check consults it and skips the rest, so one deleted channel yields one
    finding rather than two.

    Three requests for the whole family, whatever the entity count: plain and
    expanded server reads separate membership from visibility, while emoji
    need their own read because ``Server`` has no emoji field.
    """
    on_event(
        MigrationEvent(
            phase="check",
            status="started",
            message="Checking server structure...",
        )
    )
    view = await api_fetch_server_view(sess, stoat_url, token, state.stoat_server_id)
    emoji = await api_fetch_emoji_list(sess, stoat_url, token, state.stoat_server_id)

    # Channel objects use _id, categories use id, and roles use their map key.
    # The plain server list retains hidden ids; expanded objects retain names.
    all_channel_ids = view.all_channel_ids
    # Collection identities are validated before any absence classification.
    visible_names = {
        identity: _readable_name(channel) for identity, channel in view.visible_channels.items()
    }
    visible_ids = set(visible_names)

    for discord_id, stoat_id in state.channel_map.items():
        # `discord_id` is not always a Discord snowflake: the forum index writer
        # stores a synthetic `forum-index-{key}`. Only the VALUE is sent to the
        # server, so identity checking is valid for those entries too.
        if stoat_id in visible_ids:
            verified.add(discord_id)
            # The rename comparison lives INSIDE this arm, which has already
            # decided the channel is present. That satisfies "one cause, one
            # result" structurally rather than by a guard: a channel taking
            # either arm below cannot reach this code, so a missing or invisible
            # channel can never also be reported as renamed.
            #
            # A channel with no recorded name skips the comparison entirely and
            # keeps `channel_present`. That is what makes a state file written
            # before 2.17.0 honest rather than noisy, and it is a documented
            # limit rather than a missing check.
            recorded = state.created_channel_names.get(discord_id)
            found_name = visible_names.get(stoat_id)
            # `found_name is not None` is doing real work: an object Ferry could
            # not read a name from must not be compared, or every such channel
            # reports a rename nobody made.
            if recorded is not None and found_name is not None and recorded != found_name:
                report.add(
                    name=f"channel:{discord_id}",
                    status="warn",
                    kind="channel_renamed",
                    detail=(
                        "the channel exists and its content is intact, but it has "
                        "been renamed on the server since the migration"
                    ),
                    discord_id=discord_id,
                    stoat_id=stoat_id,
                    expected=recorded,
                    found=found_name,
                )
                continue
            report.add(
                name=f"channel:{discord_id}",
                status="ok",
                kind="channel_present",
                detail="channel exists under its recorded id",
                discord_id=discord_id,
                stoat_id=stoat_id,
            )
        elif stoat_id in all_channel_ids:
            report.add(
                name=f"channel:{discord_id}",
                status="unverifiable",
                kind="channel_not_visible",
                detail=(
                    "the server lists this channel but did not return it, which "
                    "means this token cannot view it. Its contents cannot be checked."
                ),
                discord_id=discord_id,
                stoat_id=stoat_id,
            )
        else:
            report.add(
                name=f"channel:{discord_id}",
                status="fail",
                kind="channel_missing",
                detail="the server does not list this channel at all",
                discord_id=discord_id,
                stoat_id=stoat_id,
            )

    # No branch for a `dry-ch-` value. It is written only under config.dry_run,
    # and the same run sets state.is_dry_run, which run_check refuses above. The
    # branch is unreachable by construction, so it is not written.

    # Roles arrive as a map keyed by role id, so membership is a key lookup.
    # There is no second list and no permission filter here, unlike channels, so
    # an absence is unambiguous and reports fail rather than unverifiable.
    # set() over the MAP, so these are its KEYS. Roles are keyed by id upstream;
    # each Role object also carries an inner "_id", which is deliberately not
    # what is read here. See the three-conventions note above.
    #
    # Kept whole rather than collapsed straight to its keys, because the rename
    # comparison needs the Role objects the values hold. `set()` over a dict
    # takes its keys, so `role_ids` is exactly what the previous one-liner
    # produced.
    roles_map = view.roles
    role_ids = set(roles_map)
    for discord_id, stoat_id in state.role_map.items():
        present = stoat_id in role_ids
        if present:
            recorded_role = state.created_role_names.get(discord_id)
            # A valid role may have no readable name, so skip that comparison.
            found_role_name = _readable_name(roles_map.get(stoat_id))
            if (
                recorded_role is not None
                and found_role_name is not None
                and recorded_role != found_role_name
            ):
                report.add(
                    name=f"role:{discord_id}",
                    status="warn",
                    kind="role_renamed",
                    detail=(
                        "the role exists and its permissions are intact, but it "
                        "has been renamed on the server since the migration"
                    ),
                    discord_id=discord_id,
                    stoat_id=stoat_id,
                    expected=recorded_role,
                    found=found_role_name,
                )
                continue
        report.add(
            name=f"role:{discord_id}",
            status="ok" if present else "fail",
            kind="role_present" if present else "role_missing",
            detail=(
                "role exists under its recorded id"
                if present
                else "the server does not list this role"
            ),
            discord_id=discord_id,
            stoat_id=stoat_id,
        )

    # A legitimately omitted category collection was normalized to empty.
    found_titles = {c["id"]: c["title"] for c in view.categories}
    for discord_id, stoat_id in state.category_map.items():
        if stoat_id not in found_titles:
            report.add(
                name=f"category:{discord_id}",
                status="fail",
                kind="category_missing",
                detail="the server does not list this category",
                discord_id=discord_id,
                stoat_id=stoat_id,
            )
            continue
        expected_title = state.category_names.get(discord_id)
        actual_title = found_titles[stoat_id]
        if expected_title is None:
            # The category exists, but nothing records what it should be called,
            # so the title half of this check cannot be answered. Reporting ok
            # would claim more than was verified.
            #
            # Unreachable for a state written by a current Ferry: structure.py
            # writes category_map and category_names on the same line, twice
            # over, and the only unpaired writes are the dry-run ones the
            # precondition refuses. It IS reachable for a state.json written
            # before category_names existed, which is exactly the population
            # the degrade-rather-than-refuse rule exists for.
            report.add(
                name=f"category:{discord_id}",
                status="unverifiable",
                kind="category_title_unknown",
                detail=(
                    "the category exists, but this state records no expected title "
                    "for it, so the title cannot be compared"
                ),
                discord_id=discord_id,
                stoat_id=stoat_id,
                found=actual_title,
            )
        elif expected_title != actual_title:
            # warn, not fail. The category exists and its channels are intact;
            # only a heading differs. This is the single reachable warn in the
            # tool, and it is why the status exists at all: a design review
            # found warn promised in two acceptance criteria and produced by no
            # code path.
            report.add(
                name=f"category:{discord_id}",
                status="warn",
                kind="category_title_mismatch",
                detail="the category exists but its title differs from the recorded one",
                discord_id=discord_id,
                stoat_id=stoat_id,
                expected=expected_title,
                found=actual_title,
            )
        else:
            report.add(
                name=f"category:{discord_id}",
                status="ok",
                kind="category_present",
                detail="category exists under its recorded id",
                discord_id=discord_id,
                stoat_id=stoat_id,
            )

    emoji_names = {e["_id"]: _readable_name(e) for e in emoji}
    for discord_id, stoat_id in state.emoji_map.items():
        present = stoat_id in emoji_names
        if present:
            recorded_name = state.created_emoji_names.get(discord_id)
            found_name = emoji_names.get(stoat_id)
            if recorded_name is not None and found_name is not None and recorded_name != found_name:
                report.add(
                    name=f"emoji:{discord_id}",
                    status="warn",
                    kind="emoji_renamed",
                    detail=(
                        "the emoji exists under its recorded id, but it has "
                        "been renamed on the server since the migration"
                    ),
                    discord_id=discord_id,
                    stoat_id=stoat_id,
                    expected=recorded_name,
                    found=found_name,
                )
                continue
            report.add(
                name=f"emoji:{discord_id}",
                status="ok",
                kind="emoji_present",
                detail="emoji exists under its recorded id",
                discord_id=discord_id,
                stoat_id=stoat_id,
            )
        else:
            report.add(
                name=f"emoji:{discord_id}",
                status="fail",
                kind="emoji_missing",
                detail="the server does not list this emoji",
                discord_id=discord_id,
                stoat_id=stoat_id,
            )


#: How many channels the tail check reads at once.
#:
#: Matches the default `init_request_semaphore` uses for a migration. The
#: per-channel bucket allows 15 requests per 10 seconds EACH, so this is
#: nowhere near a limit; it exists to avoid opening 200 sockets at once.
_MAX_CONCURRENT_TAILS = 5


#: The prefix `structure.py` puts on a forum index channel's synthetic
#: `channel_map` key. Its message id lives under the BARE key in
#: `forum_index_message_ids`, so one of the two has to be translated.
_FORUM_INDEX_PREFIX = "forum-index-"


#: How many messages the tail check asks for per channel.
#:
#: 100 is the upstream maximum and costs exactly what 1 costs, because the rate
#: bucket counts REQUESTS. Asking for the whole window rather than the single
#: newest message is what lets a merge parent, a forum index channel, and a
#: channel someone posted in since all report ok instead of unverifiable.
_WINDOW = 100


async def _check_tails(
    sess: aiohttp.ClientSession,
    stoat_url: str,
    token: str,
    state: MigrationState,
    report: CheckReport,
    on_event: EventCallback,
    verified: set[str],
) -> None:
    """Confirm each channel still holds the last message Ferry recorded sending.

    One request per channel, whatever the channel's size. Reads land in the
    ``channels`` bucket, 15 per 10 seconds keyed per channel id, because
    upstream routes to ``messaging`` only on POST, so separate channels do not
    contend with each other.
    """
    on_event(
        MigrationEvent(
            phase="check",
            status="started",
            message="Checking each channel's most recent messages...",
        )
    )
    # Fanned out, not sequential. The rate-limit bucket is keyed
    # ("channels", channel_id), so separate channels never contend with each
    # other, and 200 channels in series would be 200 round trips of pure
    # latency for no reason.
    #
    # Bounded by a LOCAL semaphore rather than the module-level one in api.py.
    # That one is initialised by whoever drives a migration, and a caller using
    # this module directly may not have done so, in which case it is None and
    # imposes no limit at all. A local bound cannot be forgotten.
    #
    # `_one_tail` is written so it CANNOT raise, which is what makes gather safe
    # here. The recorded hazard is `gather(..., return_exceptions=True)`
    # discarding what it collected; a coroutine with nothing to throw leaves
    # gather nothing to swallow, and the ordinary form preserves input order so
    # the report stays deterministic.
    limiter = asyncio.Semaphore(_MAX_CONCURRENT_TAILS)
    targets = [
        (discord_id, stoat_id)
        for discord_id, stoat_id in state.channel_map.items()
        # The structure pass could not read these, and has already said so.
        # Fetching them would fail for the same cause and report it twice,
        # doubling the apparent damage and sending a repair after a channel
        # that may not exist.
        if discord_id in verified
    ]
    results = await asyncio.gather(
        *(
            _one_tail(sess, stoat_url, token, state, discord_id, stoat_id, limiter)
            for discord_id, stoat_id in targets
        )
    )
    for result in results:
        report.results.append(result)


async def _one_tail(
    sess: aiohttp.ClientSession,
    stoat_url: str,
    token: str,
    state: MigrationState,
    discord_id: str,
    stoat_id: str,
    limiter: asyncio.Semaphore,
) -> CheckResult:
    """One channel's tail verdict. Never raises, by construction.

    Every failure becomes a result. That is what lets the caller use a plain
    ``gather`` without ``return_exceptions``, and it is the deliberate contrast
    with the ``validate_after`` block in ``run_migration``, whose blanket
    handler leaves its result dict empty so a check that failed reads exactly
    like one that passed.
    """
    expected = _expected_tail(state, discord_id)
    async with limiter:
        try:
            window = await api_fetch_messages(
                sess, stoat_url, token, stoat_id, limit=_WINDOW, sort="Latest"
            )
        except FerryError as exc:
            # unverifiable, not fail: Ferry could not look, which is not the
            # same as finding something wrong. Only FerryError is caught, so a
            # programming error still surfaces as a crash rather than being
            # filed as a server problem.
            return CheckResult(
                name=f"tail:{discord_id}",
                status="unverifiable",
                kind="check_error",
                detail=f"could not read this channel's messages: {exc}",
                discord_id=discord_id,
                stoat_id=stoat_id,
            )
    window_ids = [m["_id"] for m in window]
    status, kind, detail = _classify_tail(
        expected=expected,
        window_ids=window_ids,
        recorded_count=state.channel_message_counts.get(discord_id, 0),
        thread_strategy=state.thread_strategy,
    )
    return CheckResult(
        name=f"tail:{discord_id}",
        status=status,
        kind=kind,
        detail=detail,
        discord_id=discord_id,
        stoat_id=stoat_id,
        expected=expected,
    )


def _expected_tail(state: MigrationState, discord_id: str) -> str | None:
    """The Stoat id of the last message Ferry believes it sent to this channel.

    TWO hops, and both can miss without either being an error.

    ``channel_high_water`` is keyed by DISCORD channel id and holds a DISCORD
    message id, so it must be resolved through ``message_map`` to become a Stoat
    id. Comparing without that hop compares a Discord id against a Stoat one and
    never matches.

    A missing high-water entry means the channel sent nothing, which is ordinary
    for an empty Discord channel. A missing map entry means the send returned
    409 DuplicateNonce, where batch 7 deliberately records no id. Neither may
    raise: an unconditional lookup reports the commonest correct case as a
    crash.
    """
    # A forum index channel's newest message is the index itself, posted by
    # _rebuild_forum_indexes AFTER the messages phase, and recorded in its own
    # map rather than in message_map.
    #
    # The two maps are keyed differently, which is the trap: channel_map holds
    # `forum-index-{key}` while forum_index_message_ids holds the bare `{key}`.
    # Looking the prefixed key up in the second map never matches and drops
    # every forum index channel into unverifiable.
    if discord_id.startswith(_FORUM_INDEX_PREFIX):
        forum_key = discord_id[len(_FORUM_INDEX_PREFIX) :]
        return state.forum_index_message_ids.get(forum_key)

    high_water = state.channel_high_water.get(discord_id)
    if high_water is None:
        return None
    return state.message_map.get(high_water)


def _readable_name(obj: object) -> str | None:
    """The ``name`` of an entity object, or None when it cannot be read.

    None means "no name found", which is NOT the same as an empty name and must
    not be compared against a recorded one. A malformed entry, or an object with
    no ``name`` key, would otherwise read as ``""`` and differ from every
    recorded name, reporting a rename nobody made on a response Ferry simply
    could not parse.

    The isinstance guards are hand-written because ``mypy --strict`` cannot help
    here: the payload arrives as ``dict[str, Any]``, so every value off it is
    ``Any``. The channel and category branches guard the same way.
    """
    if not isinstance(obj, dict):
        return None
    name = obj.get("name")
    return name if isinstance(name, str) else None


def _tail_not_recorded_detail(thread_strategy: str) -> str:
    """Word the one unverifiable case whose cause Ferry can sometimes name.

    ``thread_strategy`` is ``""`` for every migration that predates the field,
    and that is the only case where the possibilities have to be listed rather
    than named. Keeping the v2.16.0 wording there is deliberate: naming an empty
    or unknown strategy would read as a defect rather than as an old state file.

    Under ``merge`` the cause is usually structural rather than a failure.
    ``_merge_threads`` never writes ``message_map``, so a parent channel that
    absorbed thread content legitimately has no recorded last message.
    """
    if not thread_strategy:
        return (
            "Ferry recorded no id for this channel's last message, which happens "
            "when a send was accepted as a duplicate. Its delivery cannot be "
            "confirmed here (see issue #240)."
        )
    if thread_strategy == "merge":
        return (
            "Ferry recorded no id for this channel's last message. The migration "
            "ran with --thread-strategy=merge, under which a parent channel that "
            "absorbed thread content records no id for what it sent, so this is "
            "expected rather than a failure. A duplicate send produces the same "
            "result (see issue #240)."
        )
    return (
        "Ferry recorded no id for this channel's last message. The migration ran "
        f"with --thread-strategy={thread_strategy}, which does not produce this "
        "on its own, so a send was accepted as a duplicate (see issue #240)."
    )


def _classify_tail(
    *,
    expected: str | None,
    window_ids: list[str],
    recorded_count: int,
    thread_strategy: str,
) -> tuple[CheckStatus, str, str]:
    """Decide one channel's verdict. A pure function, deliberately.

    Order matters and is not arbitrary. The zero-count rule runs FIRST so a
    channel that legitimately received nothing is never dragged through the
    lookups below it.
    """
    if recorded_count == 0 and expected is None:
        return (
            "ok",
            "nothing_expected",
            "no messages were migrated to this channel, and none were expected",
        )
    # The `and expected is None` half is not belt-and-braces. A forum index
    # channel has NO channel_message_counts entry, because that map is keyed by
    # real export channels and the index channel is synthetic. Its expected
    # message is nonetheless known, from forum_index_message_ids. Firing the
    # zero-count rule on count alone would report "nothing expected" for a
    # channel whose one message Ferry can actually verify, and would leave the
    # forum branch of _expected_tail permanently unreachable.
    if not window_ids:
        return (
            "fail",
            "channel_empty",
            "state records messages for this channel but the server returned none",
        )
    if expected is None:
        return ("unverifiable", "tail_not_recorded", _tail_not_recorded_detail(thread_strategy))
    if expected in set(window_ids):
        return ("ok", "tail_present", "the last message Ferry recorded is still present")

    # The tail is absent. Two very different reasons, and telling them apart is
    # what makes this check worth running.
    #
    # Stoat message ids are ULIDs, whose leading 48 bits are a millisecond
    # timestamp in Crockford base32, so lexicographic order on equal-length ids
    # IS time order. That lets the window's position be compared against the
    # expected tail without any timestamps.
    #
    # min() and max(), never window[0] or window[-1]. MessageSort::Latest is
    # doc!{"_id": -1} upstream and the vector is not reversed, so element zero
    # is the NEWEST. Reading it as the oldest inverts both verdicts below: real
    # loss would report unverifiable while ordinary post-migration activity
    # would report fail. Taking the extremes by value also makes this
    # independent of whatever order the server chooses to send.
    newest = max(window_ids)
    oldest = min(window_ids)
    if newest < expected:
        # Everything on the server predates the tail, so the tail and every
        # message after it is gone while older content survives. Stronger
        # evidence of loss than the branch below, where only the tail itself is
        # missing, and separated because a repair would treat them differently.
        return (
            "fail",
            "tail_and_after_absent",
            "every recent message predates the last one Ferry recorded, so that "
            "message and everything after it is missing",
        )
    if oldest < expected:
        # The window spans the tail's own position in time and the tail is not
        # in it. It was deleted.
        return (
            "fail",
            "tail_absent",
            "the last message Ferry recorded is missing, though messages from "
            "both before and after it are present",
        )
    # The whole window is newer than the tail: more than the window's worth of
    # messages arrived since. Not evidence of loss. This is the branch that
    # keeps a large merge, and a busy channel, off the failure list.
    # A DIFFERENT kind from the `expected is None` branch above, and the two are
    # separated for the same reason the two fail kinds are. That one is
    # permanently unanswerable: Ferry recorded no id, so no amount of looking
    # will ever confirm it. This one is merely out of reach of a 100-message
    # window, and a repair tool willing to page further back could resolve it.
    # Collapsing them would force that tool to parse the prose detail, which is
    # what having a kind exists to avoid.
    return (
        "unverifiable",
        "tail_window_exhausted",
        f"more than {_WINDOW} messages have arrived since the last one Ferry "
        "recorded, so the window does not reach far enough back to confirm it",
    )
