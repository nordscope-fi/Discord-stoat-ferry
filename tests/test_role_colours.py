"""Tests for the gradient colour builder and the port of Stoat's colour rule (#1247)."""

from __future__ import annotations

import pytest

from discord_ferry.migrator.role_colours import build_role_gradient, is_valid_stoat_colour

_HOLOGRAPHIC = ("#a9c9ff", "#ffbbec", "#ffc3a0")

# The Python form of Stoat's RE_COLOUR (stoatchat/stoatchat at bd2417cd, server_members.rs),
# typed out here separately so a change to the port has to change this too.
_QUOTED_PATTERN = (
    r"(?:[a-z ]+|var\(--[a-z\d-]+\)|rgba?\([\d, ]+\)|#[a-f0-9]+|(repeating-)?"
    r"(linear|conic|radial)-gradient\(([a-z ]+|var\(--[a-z\d-]+\)|rgba?\([\d, ]+\)|"
    r"#[a-f0-9]+|\d+deg)([ ]+in[ ]+[a-z-]+([ ]+(shorter|longer|increasing|decreasing)"
    r"[ ]+hue)?)?([ ]+(\d{1,3}%|0))?(,[ ]*([a-z ]+|var\(--[a-z\d-]+\)|rgba?\([\d, ]+\)|"
    r"#[a-f0-9]+)([ ]+(\d{1,3}%|0))?)+\))"
)


def _gradient_of_length(length: int) -> str:
    """A string the rule accepts apart from its length, exactly ``length`` characters long."""
    head = "linear-gradient(90deg, #112233, #445566, #"
    return head + "a" * (length - len(head) - 1) + ")"


def test_two_and_three_colour_strings() -> None:
    """SC-5.1."""
    assert (
        build_role_gradient("#112233", "#445566", "") == "linear-gradient(90deg, #112233, #445566)"
    )
    assert build_role_gradient(*_HOLOGRAPHIC) == "linear-gradient(90deg, #a9c9ff, #ffbbec, #ffc3a0)"


@pytest.mark.parametrize(
    ("primary", "secondary", "tertiary"),
    [
        pytest.param("#112233", "#445566", "", id="two-colour"),
        pytest.param("#112233", "#445566", "#778899", id="three-colour"),
        pytest.param("#A9C9FF", "#FFBBEC", "#FFC3A0", id="upper-case-input"),
        pytest.param(*_HOLOGRAPHIC, id="holographic"),
    ],
)
def test_every_built_string_passes_stoats_rule(primary: str, secondary: str, tertiary: str) -> None:
    """SC-5.2: the rule and the 1 to 128 length, and the output is lower-case."""
    built = build_role_gradient(primary, secondary, tertiary)
    assert built is not None
    assert is_valid_stoat_colour(built)
    assert 1 <= len(built) <= 128
    assert built == built.lower()


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("linear-gradient(#112233)", id="no-stop-after-the-first-colour"),
        pytest.param("linear-gradient(red; x)", id="not-a-gradient"),
        pytest.param("", id="empty"),
        pytest.param(_gradient_of_length(129), id="one-over-the-length-limit"),
        pytest.param("linear-gradient(90deg, #112233, #445566)\n", id="trailing-newline"),
    ],
)
def test_the_rule_check_rejects_what_stoat_rejects(value: str) -> None:
    """SC-5.3."""
    assert not is_valid_stoat_colour(value)


def test_the_rule_check_accepts_the_longest_allowed_length() -> None:
    value = _gradient_of_length(128)
    assert len(value) == 128
    assert is_valid_stoat_colour(value)


def test_the_rule_accepts_an_angle_and_one_stop_as_stoat_does() -> None:
    """Pins the port against the real pattern: `90deg` is a first item, so one stop is enough."""
    assert is_valid_stoat_colour("linear-gradient(90deg, #112233)")


def test_the_ported_rule_is_the_quoted_stoat_pattern() -> None:
    from discord_ferry.migrator.role_colours import _STOAT_COLOUR

    assert _STOAT_COLOUR.pattern == _QUOTED_PATTERN


@pytest.mark.parametrize(
    ("primary", "secondary"),
    [("", "#445566"), ("#112233", ""), ("", "")],
)
def test_no_gradient_without_a_primary_or_secondary_colour(primary: str, secondary: str) -> None:
    """SC-5.4: the caller falls back to the flat colour."""
    assert build_role_gradient(primary, secondary, "#778899") is None
