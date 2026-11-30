"""Dataclasses for Discord REST API responses."""

from dataclasses import dataclass, field


def normalize_channel_position(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


@dataclass
class PermissionOverwrite:
    """A single permission overwrite entry from a Discord channel."""

    id: str
    type: int  # 0 = role, 1 = member
    allow: int  # Discord permission bitfield
    deny: int  # Discord permission bitfield


@dataclass
class DiscordRole:
    """A Discord guild role with permission bitfield."""

    id: str
    name: str
    permissions: int
    position: int = 0
    color: int = 0
    hoist: bool = False
    managed: bool = False
    icon: str = ""
    unicode_emoji: str = ""
    # The extra colours of a gradient or holographic role (#1247), as Discord's 0 to 0xFFFFFF
    # integers. Set together by _parse_role_colours: both None, or a secondary colour with an
    # optional tertiary one.
    secondary_color: int | None = None
    tertiary_color: int | None = None
    capture_fields: frozenset[str] = frozenset()


@dataclass
class DiscordChannel:
    """A Discord guild channel with NSFW flag and permission overwrites."""

    id: str
    name: str
    type: int
    guild_id: str | None = None
    parent_id: str | None = None
    thread_archived: bool | None = None
    thread_locked: bool | None = None
    nsfw: bool = False
    position: int | None = None
    rate_limit_per_user: int = 0  # slowmode seconds (text channels)
    user_limit: int = 0  # voice channel capacity cap (0 = unlimited)
    permission_overwrites: list[PermissionOverwrite] = field(default_factory=list)
    capture_fields: frozenset[str] = frozenset()
