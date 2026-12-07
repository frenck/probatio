"""Tests for the mapping-key classification both encoders read."""

from __future__ import annotations

import collections
from enum import Enum
from typing import Any

import pytest

from probatio import (
    Alias,
    Exclusive,
    Extra,
    Forbidden,
    Inclusive,
    Msg,
    Optional,
    Remove,
    Required,
    Secret,
)
from probatio import Any as AnyOf
from probatio._compile import CompileCtx, _candidates
from probatio.codecs._mapping_keys import KeyKind, classify_mapping
from probatio.codecs._shared import may_match_a_name
from probatio.schema import PREVENT_EXTRA


class _Color(Enum):
    """A plain enum: its members keep ``object``'s identity equality."""

    RED = "red"


@pytest.mark.parametrize(
    ("key", "kind"),
    [
        ("a", KeyKind.NAME),
        (Required("a"), KeyKind.NAME),
        (Optional(Secret("a")), KeyKind.NAME),
        (AnyOf("a", "b"), KeyKind.NAMES),
        (Remove(AnyOf("a", "b")), KeyKind.NAMES),
        (AnyOf("a", str), KeyKind.SHAPE),
        (str, KeyKind.SHAPE),
        (Extra, KeyKind.SHAPE),
        (Msg(str, "m"), KeyKind.SHAPE),
        (collections.UserString("a"), KeyKind.SHAPE),
        (1, KeyKind.NAMELESS),
        (None, KeyKind.NAMELESS),
        (_Color.RED, KeyKind.NAMELESS),
    ],
)
def test_each_key_is_sorted_into_its_kind(key: Any, kind: KeyKind) -> None:
    """A key's kind is read off the bare key under its markers."""
    (entry,) = classify_mapping({key: int}, required_default=False).entries

    assert entry.kind is kind


def test_names_are_the_ones_a_key_spells() -> None:
    """A literal spells its own name, an ``Any`` its deduplicated list, the rest none."""
    keys = classify_mapping(
        {"a": int, AnyOf("b", "c", "b"): int, str: int, 1: int},
        required_default=False,
    )

    assert [entry.names for entry in keys.entries] == [["a"], ["b", "c"], [], []]


@pytest.mark.parametrize(
    ("key", "required_default", "demands"),
    [
        ("a", False, False),
        ("a", True, True),
        (Required("a"), False, True),
        (Required("a", default=1), False, False),
        (Optional("a"), True, False),
        (Inclusive("a", "group"), True, False),
        (Remove("a"), True, False),
        (Forbidden("a"), True, False),
        (Alias("a", "b", required=True), True, False),
        (Extra, True, False),
        (Required(Extra), False, True),
    ],
)
def test_demands_follows_the_marker_and_the_policy(
    key: Any,
    required_default: bool,  # noqa: FBT001
    demands: bool,  # noqa: FBT001
) -> None:
    """Only a key the document can demand counts, and a raw ``Extra`` never does."""
    (entry,) = classify_mapping({key: int}, required_default=required_default).entries

    assert entry.demands is demands


def test_tried_keys_follow_the_engine_order() -> None:
    """The keys the encoders treat as tried are the engine's, in the engine's order."""
    node = {
        "a": int,
        Extra: int,
        str: int,
        Optional(int): str,
        Remove(AnyOf("b", "c")): int,
        collections.UserString("d"): int,
        Msg(str, "m"): int,
        Remove(str): int,
    }
    engine = [
        candidate.key_schema
        for candidate in _candidates(node, CompileCtx(PREVENT_EXTRA, False))
        if not candidate.is_literal
    ]

    keys = classify_mapping(node, required_default=False)

    assert [entry.name for entry in keys.tried] == engine


def test_mapping_facts_are_read_across_every_key() -> None:
    """Contested, claimed, literal and abandoned names come from all keys together."""
    keys = classify_mapping(
        {
            "a": int,
            Optional(AnyOf("a", "b")): int,
            Alias("c", "d", accept_canonical=False): int,
            Exclusive("e", "kept"): int,
            Exclusive(AnyOf("b", "f"), "dropped"): int,
            Inclusive(str, "shape"): int,
        },
        required_default=False,
    )

    # The literal "a" beside an ``Any`` listing it, and every name an ``Any``
    # lists once a key that matches by shape is there to take it first.
    assert keys.contested == {"a", "b", "f"}
    assert keys.claimed_names == {"c"}
    # An ``Alias`` is a literal key under its canonical name too.
    assert keys.literal_names == {"a", "c", "e"}
    assert keys.abandoned_groups == {"dropped", "shape"}


def test_a_literal_key_never_matches_an_undeclared_name() -> None:
    """A literal key is found by lookup, so it takes no name the object leaves out."""
    assert not may_match_a_name("a")


def test_a_literal_of_unknown_equality_may_match_an_undeclared_name() -> None:
    """``UserString("a")`` is found under a name only its own ``__eq__`` knows."""
    assert may_match_a_name(collections.UserString("a"))
    assert not may_match_a_name(1)


def test_a_literal_of_unknown_equality_takes_its_name_before_any_try() -> None:
    """The lookup that finds such a key runs before the engine tries any key."""
    listed = Optional(AnyOf("b", "c"))
    unknown = collections.UserString("d")
    keys = classify_mapping(
        {listed: int, "a": int, unknown: int, 1: int}, required_default=False
    )

    assert [entry.key for entry in keys.takers] == [unknown, listed]
    # It may take a listed name before the ``Any`` key is tried.
    assert keys.handed_elsewhere == {"b", "c"}
