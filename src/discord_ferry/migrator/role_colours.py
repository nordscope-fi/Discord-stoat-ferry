"""Build and check the CSS gradient sent as a role's colour (#1247).

Pure functions, no network. ``apply_role_attributes`` sends what ``build_role_gradient``
returns, after ``is_valid_stoat_colour`` agrees Stoat would accept it.
"""

from __future__ import annotations

import re

# Stoat's RE_COLOUR, copied from stoatchat/stoatchat at
# bd2417cd5306a7f7f4b76eefd4d25475f4733a3f, crates/core/models/src/v0/server_members.rs.
_RE_COLOUR = (
    r"(?i)^(?:[a-z ]+|var\(--[a-z\d-]+\)|rgba?\([\d, ]+\)|#[a-f0-9]+|(repeating-)?"
    r"(linear|conic|radial)-gradient\(([a-z ]+|var\(--[a-z\d-]+\)|rgba?\([\d, ]+\)|"
    r"#[a-f0-9]+|\d+deg)([ ]+in[ ]+[a-z-]+([ ]+(shorter|longer|increasing|decreasing)"
    r"[ ]+hue)?)?([ ]+(\d{1,3}%|0))?(,[ ]*([a-z ]+|var\(--[a-z\d-]+\)|rgba?\([\d, ]+\)|"
    r"#[a-f0-9]+)([ ]+(\d{1,3}%|0))?)+\))$"
)
# Rust anchors with ^ and $. Python's $ also accepts a trailing newline, so the anchors are
# dropped here and fullmatch supplies them.
_STOAT_COLOUR = re.compile(_RE_COLOUR.removeprefix("(?i)^").removesuffix("$"), re.IGNORECASE)

# DataEditRole.colour in servers.rs: validate(length(min = 1, max = 128), regex = "RE_COLOUR").
_MAX_COLOUR_LENGTH = 128


def is_valid_stoat_colour(value: str) -> bool:
    """Whether Stoat's role ``colour`` rule would accept ``value``."""
    return 1 <= len(value) <= _MAX_COLOUR_LENGTH and _STOAT_COLOUR.fullmatch(value) is not None


def build_role_gradient(primary: str, secondary: str, tertiary: str) -> str | None:
    """``linear-gradient(90deg, <primary>, <secondary>[, <tertiary>])``, lower-case.

    ``90deg`` draws left to right, as Discord shows a name gradient. Returns None when the
    primary or the secondary colour is empty, so the caller sends the flat colour instead.
    """
    if not primary or not secondary:
        return None
    stops = [primary, secondary, *([tertiary] if tertiary else [])]
    return f"linear-gradient(90deg, {', '.join(stops).lower()})"
